"""Orchestrate an increment-only OCI relay with crane and GitHub Packages."""
import argparse
from contextlib import contextmanager, nullcontext, suppress
import csv
import errno
from functools import partial
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib
from urllib.parse import quote


DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
BASE_UNAVAILABLE = re.compile(r"no such image|no such object", re.I)
MANIFEST_ABSENT = re.compile(r"\b(?:MANIFEST_UNKNOWN|NAME_UNKNOWN):")
HTTP_STATUS = re.compile(r"\b(?:HTTP|unexpected status code) (\d{3})\b")
KEEP_TAG = "keep"
CONFIG_FIELDS = ("Env", "Labels", "WorkingDir", "User", "Entrypoint", "Cmd")
SCHEMA_VERSION = 1
REGISTRY_ENV = (
    "ACR_REGISTRY_USERNAME", "ACR_REGISTRY_PASSWORD", "GHCR_RELAY_USERNAME",
    "GHCR_RELAY_PUSH_TOKEN", "GHCR_RELAY_PULL_TOKEN", "GHCR_RELAY_DELETE_TOKEN",
)


class RelayError(ValueError):
    pass


class CommandError(RelayError):
    def __init__(self, label, result):
        self.result = result
        error = result.get("error") or f'exit {result["returncode"]}'
        details = result.get("stderr", "")
        super().__init__(f'{label}: {error}' + (f' ({details})' if details else ''))


def manifest_absent(result):
    message = result.get("stderr", "")
    return bool(MANIFEST_ABSENT.search(message)) and all(
        status == "404" for status in HTTP_STATUS.findall(message)
    )


def check_digest(value):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise RelayError("expected a sha256 digest")
    return value


def hash_stream(stream):
    checksum = hashlib.sha256()
    for chunk in iter(partial(stream.read, 1024 * 1024), b""):
        checksum.update(chunk)
    return "sha256:" + checksum.hexdigest()


def layer_record(path):
    with path.open("rb") as raw:
        compressed = hash_stream(raw)
    with gzip.open(path, "rb") as raw:
        diff_id = hash_stream(raw)
    return {"digest": compressed, "diff_id": diff_id, "size": path.stat().st_size}


def repository(ref):
    ref = ref.partition("@")[0]
    if ":" in ref.rsplit("/", 1)[-1]:
        ref = ref.rsplit(":", 1)[0]
    return ref


def registry(ref):
    host, sep, path = repository(ref).partition("/")
    if not sep or not path or (":" not in host and "." not in host and host != "localhost"):
        raise RelayError("image ref must specify its registry and repository")
    return host


def tag_ref(ref):
    identifier = ref.rsplit("/", 1)[-1]
    if "@" in ref or ":" not in identifier or not identifier.rsplit(":", 1)[-1]:
        raise RelayError("a tagged image reference is required")
    registry(ref)
    return ref


def image_digest_ref(ref, value):
    return f"{repository(ref)}@{check_digest(value)}"


def write_json(path, value):
    if path is None:
        return
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".acr-relay-", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def read_json(path):
    return json.loads(path.read_bytes())


class Commands:
    def __init__(self, args, env=None):
        self.args = args
        self.env = {k: v for k, v in (os.environ if env is None else env).items() if k not in REGISTRY_ENV}

    def run(self, command, label, *, output=None, input_bytes=None, retry=True, sensitive=False, deadline=None):
        """Run a command with bounded attempts and optionally stream stdout to a file."""
        attempts, start = [], time.monotonic()
        limit = max(1, self.args.max_retries) if retry else 1
        for index in range(limit):
            started = time.monotonic()
            remaining = deadline - started if deadline is not None else self.args.timeout
            if remaining <= 0:
                raise RelayError(f"{label}: wait deadline exceeded")
            try:
                with (output.open("wb") if output else nullcontext()) as stream:
                    with subprocess.Popen(
                        command, env=self.env, start_new_session=True,
                        stdout=stream if output else subprocess.PIPE, stderr=subprocess.PIPE,
                        stdin=subprocess.PIPE if input_bytes is not None else None,
                    ) as process:
                        try:
                            stdout, stderr = process.communicate(
                                input=input_bytes, timeout=min(self.args.timeout, remaining),
                            )
                        except (subprocess.TimeoutExpired, KeyboardInterrupt):
                            with suppress(ProcessLookupError):
                                os.killpg(process.pid, signal.SIGKILL)
                            process.wait()
                            raise
                result = {"returncode": process.returncode}
                # Login output may contain authorization diagnostics.
                if process.returncode and not sensitive:
                    result["stderr"] = stderr.decode(errors="replace").strip()[-1500:]
            except subprocess.TimeoutExpired:
                result = {"returncode": None, "error": f"timeout after {min(self.args.timeout, remaining):g}s"}
            result["duration_ms"] = round((time.monotonic() - started) * 1000)
            attempts.append(result)
            print(json.dumps({"operation": label, "attempt": index + 1,
                              **{k: v for k, v in result.items() if k != "stderr"}}), file=sys.stderr)
            if result["returncode"] == 0:
                return stdout, {
                    "attempts": len(attempts), "duration_ms": round((time.monotonic() - start) * 1000),
                    "attempt_log": [{k: v for k, v in entry.items() if k != "stderr"} for entry in attempts],
                }
            if index + 1 == limit or manifest_absent(result):
                raise CommandError(label, result)
            delay = min(60, self.args.retry_backoff * (2 ** min(index, 16)))
            if deadline is not None:
                delay = min(delay, max(0, deadline - time.monotonic()))
            time.sleep(delay)

    def crane(self, label, *values, **kwargs):
        flags = ["--insecure"] if self.args.insecure else []
        return self.run([self.args.crane_bin, *flags, *map(str, values)], label, **kwargs)

    @contextmanager
    def authenticated(self, ref, user_var, token_var):
        """Use a separate Docker config for each explicitly authenticated registry."""
        username, secret = os.getenv(user_var), os.getenv(token_var)
        if not username and not secret:
            yield self
            return
        if not username or not secret:
            raise RelayError(f"{user_var} and {token_var} must be set together")
        with tempfile.TemporaryDirectory(prefix="acr-relay-auth-") as docker_config:
            scoped = Commands(self.args, {**self.env, "DOCKER_CONFIG": docker_config})
            scoped.crane("registry login", "auth", "login", registry(ref), "--username",
                         username, "--password-stdin", input_bytes=secret.encode() + b"\n",
                         sensitive=True)
            yield scoped

    def digest(self, ref, *, deadline=None):
        raw, _ = self.crane("read registry digest", "digest", ref, deadline=deadline)
        return check_digest(raw.decode().strip())

    def config(self, ref, *, deadline=None):
        raw, _ = self.crane("read registry config", "config", ref, deadline=deadline)
        return raw, json.loads(raw)

    def manifest(self, ref, *, deadline=None):
        raw, _ = self.crane("read registry manifest", "manifest", ref, deadline=deadline)
        return raw, json.loads(raw)


def is_whiteout(info):
    return stat.S_ISCHR(info.st_mode) and os.major(info.st_rdev) == os.minor(info.st_rdev) == 0


def overlay_opaque(path):
    for scope in ("trusted", "user"):
        try:
            if os.getxattr(path, f"{scope}.overlay.opaque", follow_symlinks=False) == b"y":
                return True
        except OSError as exc:
            if exc.errno not in (errno.ENODATA, errno.ENOTSUP):
                raise
    return False


def pax_xattrs(path):
    try:
        names = os.listxattr(path, follow_symlinks=False)
    except OSError as exc:
        if exc.errno == errno.ENOTSUP:
            return {}
        raise
    result = {}
    for name in names:
        if name.startswith(("trusted.overlay.", "user.overlay.")):
            if name.rsplit(".", 1)[1] in ("metacopy", "redirect"):
                raise RelayError(f"overlay upperdir entry requires data from a lower layer: {path}")
            continue
        value = os.getxattr(path, name, follow_symlinks=False)
        result[f"SCHILY.xattr.{name}"] = os.fsdecode(value)
    return result


def pack_overlay_diff_to_targz(source, output, *, lstat=Path.lstat, opaque=overlay_opaque):
    """Pack one upperdir, translating overlayfs whiteouts into OCI tar entries."""
    source, output = Path(source), Path(output)
    with output.open("wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT) as archive:
            def marker(name, info):
                if (source / name).exists() or (source / name).is_symlink():
                    raise RelayError(f"whiteout collides with existing overlay entry: {name}")
                entry = tarfile.TarInfo(name.as_posix())
                entry.mode, entry.mtime = 0o600, info.st_mtime
                entry.uid, entry.gid = info.st_uid, info.st_gid
                archive.addfile(entry)

            def visit(path, relative):
                info = lstat(path)
                if is_whiteout(info):
                    marker(relative.with_name(".wh." + relative.name), info)
                    return
                if relative != Path("."):
                    entry = archive.gettarinfo(str(path), relative.as_posix())
                    if entry is None:
                        raise RelayError(f"unsupported entry in overlay diff: {relative}")
                    entry.pax_headers.update(pax_xattrs(path))
                    if entry.isreg():
                        with path.open("rb") as contents:
                            archive.addfile(entry, contents)
                    else:
                        archive.addfile(entry)
                if stat.S_ISDIR(info.st_mode):
                    if opaque(path):
                        marker(relative / ".wh..wh..opq", info)
                    for child in sorted(path.iterdir()):
                        visit(child, relative / child.name)

            if not source.is_dir() or source.is_symlink():
                raise RelayError("overlay diff must be a directory")
            visit(source, Path("."))


def chain_ids(diff_ids):
    previous = None
    for digest in diff_ids:
        check_digest(digest)
        if previous is None:
            previous = digest
        else:
            digest_input = f"{previous} {digest}".encode()
            previous = "sha256:" + hashlib.sha256(digest_input).hexdigest()
        yield previous


def collect_overlay_layers(docker_root, diff_ids, base_count, folder):
    paths = []
    for index, (diff, chain) in enumerate(zip(diff_ids, chain_ids(diff_ids))):
        if index < base_count:
            continue
        entry = docker_root / "image" / "overlay2" / "layerdb" / "sha256" / chain.split(":")[1]
        if (entry / "diff").read_text().strip() != diff:
            raise RelayError(f"overlay layerdb diff mismatch at index {index}")
        cache = (entry / "cache-id").read_text().strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", cache):
            raise RelayError(f"invalid overlay cache-id at index {index}")
        target = folder / f"delta_{index - base_count}.tar.gz"
        pack_overlay_diff_to_targz(docker_root / "overlay2" / cache / "diff", target)
        paths.append(target)
    return paths


def image_config(config):
    out = {}
    for field in CONFIG_FIELDS:
        value = config.get(field)
        if field == "Labels":
            defaults = {}
        elif field in ("WorkingDir", "User"):
            defaults = ""
        else:
            defaults = []
        if value is not None and not isinstance(value, type(defaults)):
            raise RelayError(f"image config has invalid {field}")
        out[field] = defaults if value is None else value
    return out


def inspect_local(commands, ref, expected, override):
    if override is not None:
        raw = override.read_bytes()
        if check_digest(expected) != "sha256:" + hashlib.sha256(raw).hexdigest():
            raise RelayError("local image ID does not match the offline config bytes")
        data = json.loads(raw)
        return data["rootfs"]["diff_ids"], image_config(data["config"])
    raw, _ = commands.run(["docker", "image", "inspect", ref], "inspect local built image", retry=False)
    image, = json.loads(raw)
    if image["Id"] != check_digest(expected):
        raise RelayError("local image ID does not match the verified build")
    return image["RootFS"]["Layers"], image_config(image["Config"])


def get_base_diff_ids(commands, args):
    if args.base_diff_ids_json:
        return read_json(args.base_diff_ids_json)
    try:
        raw, _ = commands.run(["docker", "image", "inspect", args.base_ref, "--format",
                               "{{json .RootFS.Layers}}"], "inspect local base", retry=False)
        result = json.loads(raw)
        if result:
            return result
    except CommandError as exc:
        if not BASE_UNAVAILABLE.search(exc.result.get("stderr", "")):
            raise
    return commands.config(args.base_ref)[1]["rootfs"]["diff_ids"]


def crane_csv(values):
    # pflag StringSlice consumes RFC 4180 for each argument.
    output = io.StringIO(newline="")
    csv.writer(output, lineterminator="\r\n", quoting=csv.QUOTE_ALL).writerow(values)
    return output.getvalue()[:-2]


def ensure_keep(commands, relay_ref, folder):
    keep = f"{repository(relay_ref)}:{KEEP_TAG}"
    if check_target(commands, keep, allow_existing=True):
        return
    path = folder / "empty.tar.gz"
    with path.open("wb") as raw, gzip.GzipFile(filename=path.name, fileobj=raw, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT):
            pass
    commands.crane("push GHCR keep sentinel", "append", "--oci-empty-base",
                   "-f", crane_csv([str(path)]), "-t", keep)


def stage1(args):
    commands = Commands(args)
    if tag_ref(args.relay_ref).rsplit(":", 1)[1] == KEEP_TAG:
        raise RelayError(":keep is reserved for the GHCR package sentinel")
    registry(args.base_ref)
    images = {}
    for role in ("runtime", "frontend"):
        local, expected, target, config_file = (
            getattr(args, f"local_{role}_ref"), getattr(args, f"{role}_image_id"),
            getattr(args, f"target_{role}_ref"), getattr(args, f"{role}_config_json"),
        )
        if not any((local, expected, target, config_file)):
            continue
        if not all((local, expected, target)):
            raise RelayError(f"{role} requires its local ref, image ID and target ref")
        tag_ref(target)
        if registry(target) != registry(args.base_ref):
            raise RelayError("ACR targets must be in the base registry")
        diff_ids, config = inspect_local(commands, local, expected, config_file)
        images[role] = {"image": local, "target": target, "local_image_id": expected,
                        "config": config, "local_diff_ids": diff_ids}
    if not images:
        raise RelayError("at least one publication is required")
    local_diffs = next(iter(images.values()))["local_diff_ids"]
    for value in local_diffs:
        check_digest(value)
    if any(value["local_diff_ids"] != local_diffs for value in images.values()):
        raise RelayError("frontend must have exactly the runtime filesystem layers")

    with commands.authenticated(args.base_ref, "ACR_REGISTRY_USERNAME", "ACR_REGISTRY_PASSWORD") as acr:
        base = get_base_diff_ids(acr, args)
    with commands.authenticated(args.relay_ref, "GHCR_RELAY_USERNAME", "GHCR_RELAY_PUSH_TOKEN") as ghcr, \
            tempfile.TemporaryDirectory(prefix="acr-relay-s1-") as tmp:
        if not base or not isinstance(base, list) or local_diffs[:len(base)] != base or len(local_diffs) <= len(base):
            raise RelayError("local image does not extend the expected base diff IDs")
        paths = args.delta_tar or collect_overlay_layers(args.docker_root, local_diffs, len(base), Path(tmp))
        if len(paths) != len(local_diffs) - len(base):
            raise RelayError("delta tar count differs from local diff ID suffix")
        layers = [layer_record(path) for path in paths]
        for image in images.values():
            del image["local_diff_ids"]
        command = ["append", "--oci-empty-base", "-t", args.relay_ref]
        for path in paths:
            command += ["-f", crane_csv([str(path)])]
        ensure_keep(ghcr, args.relay_ref, Path(tmp))
        _, upload = ghcr.crane("push GHCR delta", *command)
        digest = ghcr.digest(args.relay_ref)
        _, manifest = ghcr.manifest(image_digest_ref(args.relay_ref, digest))
        check_layers(manifest, layers)
        handoff = {
            "schema_version": SCHEMA_VERSION, "base_ref": args.base_ref, "base_diff_ids": base,
            "delta_diff_ids": [layer["diff_id"] for layer in layers], "layers": layers,
            "relay_ref": args.relay_ref, "relay_digest": digest, "images": images,
            "run": args.github_run_url, "stage1": upload,
        }
        write_json(args.handoff_out, handoff)
        return handoff


def check_layers(manifest, layers):
    expected = [(layer["digest"], layer["size"]) for layer in layers]
    actual = [(layer["digest"], layer["size"]) for layer in manifest["layers"]]
    if actual != expected:
        raise RelayError("GHCR manifest layers do not match the recorded delta")

def open_handoff(path):
    handoff = read_json(path)
    if handoff["schema_version"] != SCHEMA_VERSION or not handoff["images"]:
        raise RelayError("invalid relay handoff")
    if not set(handoff["images"]) <= {"runtime", "frontend"}:
        raise RelayError("invalid publication role")
    registry(handoff["base_ref"])
    tag_ref(handoff["relay_ref"])
    check_digest(handoff["relay_digest"])
    base, delta, layers = (handoff[field] for field in ("base_diff_ids", "delta_diff_ids", "layers"))
    if not base or not delta or delta != [layer["diff_id"] for layer in layers]:
        raise RelayError("incomplete base or delta inventory")
    for value in [*base, *delta, *(layer["digest"] for layer in layers)]:
        check_digest(value)
    for layer in layers:
        if not isinstance(layer["size"], int) or layer["size"] <= 0:
            raise RelayError("invalid delta size")
    for image in handoff["images"].values():
        check_digest(image["local_image_id"])
        tag_ref(image["target"])
        image_config(image["config"])
    return handoff


def env_values(config):
    env = {}
    for value in config["Env"]:
        key, separator, val = value.partition("=")
        if not separator or not key or key in env:
            raise RelayError("invalid or duplicate image environment key")
        env[key] = val
    return env


def mutate_settings(before, after):
    flags = []
    old_env, new_env = env_values(before), env_values(after)
    if old_env.keys() - new_env.keys() or before["Labels"].keys() - after["Labels"].keys():
        raise RelayError("crane mutate cannot remove inherited environment variables or labels")
    for key, value in new_env.items():
        if old_env.get(key) != value:
            flags += ["--env", f"{key}={value}"]
    for key, value in after["Labels"].items():
        if before["Labels"].get(key) != value:
            if not value:
                raise RelayError(f"crane mutate cannot set an empty label: {key}")
            pair = f"{key}={value}"
            # pflag handles a single '=' without CSV parsing. Quoted fields
            # are required when the value itself contains another '='.
            if pair.count("=") > 1:
                pair = crane_csv([pair])
            elif value.endswith('"'):
                pair = crane_csv([pair, pair])
            flags += ["--label", pair]
    for field, flag in (("WorkingDir", "--workdir"), ("User", "--user")):
        if after[field] != before[field]:
            if not after[field]:
                raise RelayError(f"crane mutate cannot clear inherited {field}")
            flags += [flag, after[field]]

    change_entrypoint = (after["Entrypoint"] != before["Entrypoint"] or
                         (before["Cmd"] and not after["Cmd"]))
    if change_entrypoint:
        # Setting an entrypoint explicitly resets an inherited command.
        if not after["Entrypoint"]:
            raise RelayError("crane mutate cannot clear an inherited entrypoint or CMD without an entrypoint")
        flags += ["--entrypoint", crane_csv(after["Entrypoint"])]
    if after["Cmd"] and (change_entrypoint or after["Cmd"] != before["Cmd"]):
        flags += ["--cmd", crane_csv(after["Cmd"])]
    return flags


def check_publication(commands, ref, image, handoff, *, deadline=None):
    digest = commands.digest(ref, deadline=deadline)
    pinned = image_digest_ref(ref, digest)
    raw_manifest, manifest = commands.manifest(pinned, deadline=deadline)
    if "sha256:" + hashlib.sha256(raw_manifest).hexdigest() != digest:
        raise RelayError("registry manifest bytes do not match the reported digest")
    raw_config, config = commands.config(pinned, deadline=deadline)
    config_digest = "sha256:" + hashlib.sha256(raw_config).hexdigest()
    if manifest["config"]["digest"] != config_digest:
        raise RelayError("registry config bytes do not match the manifest config digest")
    if config["rootfs"]["diff_ids"] != handoff["base_diff_ids"] + handoff["delta_diff_ids"]:
        raise RelayError("registry rootfs diff IDs do not match the handoff")
    actual, expected = image_config(config["config"]), image_config(image["config"])
    if env_values(actual) != env_values(expected):
        raise RelayError("registry image config field Env differs from the handoff")
    for field in CONFIG_FIELDS[1:]:
        if actual[field] != expected[field]:
            raise RelayError(f"registry image config field {field} differs from the handoff")
    return config_digest, digest


def check_target(commands, ref, allow_existing):
    try:
        commands.digest(ref)
    except CommandError as exc:
        if manifest_absent(exc.result):
            return False
        raise RelayError(f"cannot establish target tag absence: {exc}") from exc
    if not allow_existing:
        raise RelayError(f"immutable target already exists: {ref}")
    return True


def make_receipt(role, ref, image, ident, handoff, metrics):
    local = image["local_image_id"]
    return {
        "image": image["image"] if role == "frontend" else ref,
        "registry_image": ref, "image_id": ident[0], "local_image_id": local,
        "published": True, "registry_digest": ident[1], "run": handoff["run"],
        "relay": {"ref": handoff["relay_ref"], "digest": handoff["relay_digest"], **metrics},
    }


def stage2(args):
    handoff = open_handoff(args.handoff_file)
    relay_ref = args.relay_ref or handoff["relay_ref"]
    registry(relay_ref)
    if "@" in relay_ref and not relay_ref.endswith("@" + handoff["relay_digest"]):
        raise RelayError("relay override must reference the recorded manifest digest")
    pinned_relay = image_digest_ref(relay_ref, handoff["relay_digest"])
    base = handoff["base_ref"]
    images = handoff["images"]
    targets = {role: tag_ref(getattr(args, f"target_{role}_ref") or img["target"])
               for role, img in images.items()}
    if len(set(targets.values())) != len(targets) or any(registry(ref) != registry(base) for ref in targets.values()):
        raise RelayError("targets must be distinct tags in the base registry")
    commands = Commands(args)
    with commands.authenticated(base, "ACR_REGISTRY_USERNAME", "ACR_REGISTRY_PASSWORD") as acr, \
            commands.authenticated(relay_ref, "GHCR_RELAY_USERNAME", "GHCR_RELAY_PULL_TOKEN") as ghcr, \
            tempfile.TemporaryDirectory(prefix="acr-relay-s2-") as folder:
        existing = {role: check_publication(acr, ref, images[role], handoff)
                    for role, ref in targets.items() if check_target(acr, ref, args.allow_existing)}
        _, manifest = ghcr.manifest(pinned_relay)
        check_layers(manifest, handoff["layers"])
        paths, downloads = [], []
        if len(existing) != len(targets):
            for index, layer in enumerate(handoff["layers"]):
                path = Path(folder) / f"delta_{index}.tar.gz"
                _, metrics = ghcr.crane("download GHCR delta", "blob",
                                            image_digest_ref(relay_ref, layer["digest"]), output=path)
                error = f"downloaded delta integrity mismatch at index {index}"
                try:
                    actual = layer_record(path)
                except (OSError, EOFError, zlib.error) as exc:
                    raise RelayError(error) from exc
                if actual != layer:
                    raise RelayError(error)
                downloads.append({**layer, **metrics})
                paths.append(path)

        result = {}
        runtime_ref = None
        for role in ("runtime", "frontend"):
            if role not in images:
                continue
            ref, image = targets[role], images[role]
            metrics = {"layers": downloads, "attempts": 0, "duration_ms": 0}
            if role not in existing:
                effective = runtime_ref or image_digest_ref(base, acr.digest(base))
                _, original = acr.config(effective)
                expected_diff_ids = handoff["base_diff_ids"]
                if runtime_ref:
                    expected_diff_ids = expected_diff_ids + handoff["delta_diff_ids"]
                if original["rootfs"]["diff_ids"] != expected_diff_ids:
                    raise RelayError("effective base image differs from the handoff")
                settings = mutate_settings(image_config(original["config"]), image["config"])
                if args.seed_base_repo and not runtime_ref:
                    short = effective.rsplit(":", 1)[1][:12]
                    seed = f"{repository(ref)}:_base-cache-{short}"
                    acr.crane("seed base repository", "copy", effective, seed)
                    effective = image_digest_ref(seed, effective.rsplit("@", 1)[1])
                command = ["mutate", effective, "-t", ref, *settings]
                if not runtime_ref:
                    for path in paths:
                        command += ["--append", crane_csv([str(path)])]
                _, upload = acr.crane(f"publish {role}", *command)
                metrics.update(upload)
            ident = existing.get(role) or check_publication(acr, ref, image, handoff)
            if role == "runtime":
                runtime_ref = image_digest_ref(ref, ident[1])
            receipt = make_receipt(role, ref, image, ident, handoff, metrics)
            result[role] = receipt
            write_json(getattr(args, f"{role}_receipt_out"), receipt)
        return result


def package_path(relay_ref, org, package):
    registry(relay_ref)
    owner, sep, name = repository(relay_ref).partition("/")[2].partition("/")
    if not sep or not owner or not name:
        raise RelayError("relay ref must identify an organization and package")
    return f"/orgs/{quote(org or owner, safe='')}/packages/container/{quote(package or name, safe='')}/versions"


def version_tags(version):
    return ((version.get("metadata") or {}).get("container") or {}).get("tags") or []


def gh_delete(commands, args, relay_ref, digest):
    scope = package_path(relay_ref, args.org, args.package)
    digest = check_digest(digest) if digest else None
    suffix = relay_ref.rsplit("/", 1)[-1]
    if digest is None and "@" in suffix:
        digest = check_digest(suffix.rsplit("@", 1)[1])
    tag = suffix.rsplit(":", 1)[-1]
    if tag == KEEP_TAG:
        raise RelayError("refusing to delete the GHCR :keep sentinel")
    if digest is None:
        tag_ref(relay_ref)
    token = os.getenv("GHCR_RELAY_DELETE_TOKEN") or os.getenv("GHCR_RELAY_PUSH_TOKEN")
    if token:
        commands = Commands(args, {**commands.env, "GH_TOKEN": token})
    gh = args.gh_bin
    versions, _ = commands.run([gh, "api", "--paginate", "--slurp", f"{scope}?per_page=100"],
                               "list GHCR package versions")
    versions = [version for page in json.loads(versions) for version in page]
    matches = [version for version in versions if
               (version["name"] == digest if digest else
                tag in version_tags(version))]
    if not matches:
        return {"deleted": False}
    if len(matches) != 1 or not isinstance(matches[0]["id"], int) or matches[0]["id"] <= 0:
        raise RelayError("GHCR package version match is ambiguous")
    if KEEP_TAG in version_tags(matches[0]):
        raise RelayError("refusing to delete the GHCR :keep sentinel")
    version = matches[0]["id"]
    try:
        commands.run([gh, "api", "-X", "DELETE", f"{scope}/{version}"], "delete GHCR package version", retry=False)
    except CommandError as exc:
        message = exc.result.get("stderr", "")
        if "400" in HTTP_STATUS.findall(message) and "last version" in message.lower():
            raise RelayError("GHCR rejected deletion of the last package version (HTTP 400): missing :keep sentinel") from exc
        raise
    remaining, _ = commands.run([gh, "api", "--paginate", "--slurp", f"{scope}?per_page=100"],
                                "verify GHCR package version deletion")
    if any(row["id"] == version for page in json.loads(remaining) for row in page):
        raise RelayError("GHCR package version remains after deletion")
    return {"deleted": True, "version": version}


def cleanup_selection(args, handoff):
    overrides = {"runtime": args.verify_acr_ref, "frontend": args.verify_frontend_acr_ref}
    if not handoff:
        if any(overrides.values()):
            raise RelayError("ACR cleanup guards require --handoff-file")
        return {}
    # A handoff guards every image that must have published before deletion.
    images = handoff["images"]
    if any(ref and role not in images for role, ref in overrides.items()):
        raise RelayError("cleanup guard refers to an image absent from the handoff")
    refs = {role: tag_ref(overrides[role] or image["target"]) for role, image in images.items()}
    if any(registry(ref) != registry(handoff["base_ref"]) for ref in refs.values()):
        raise RelayError("cleanup guard must check the base ACR instance")
    return refs


def cleanup(args, *, wait=False):
    handoff = open_handoff(args.handoff_file) if args.handoff_file else None
    refs = cleanup_selection(args, handoff)
    if wait and not refs:
        raise RelayError("waiting requires a handoff with ACR publications")
    relay_ref = args.relay_ref or (handoff and handoff["relay_ref"])
    if not relay_ref:
        raise RelayError("cleanup requires --relay-ref or --handoff-file")
    digest = args.relay_digest or (handoff and handoff["relay_digest"])
    if handoff and (digest != handoff["relay_digest"] or
                    repository(relay_ref) != repository(handoff["relay_ref"])):
        raise RelayError("cleanup ref and digest must match the guarded handoff")
    commands = Commands(args)
    if refs:
        auth = (handoff["base_ref"], "ACR_REGISTRY_USERNAME", "ACR_REGISTRY_PASSWORD")
        with commands.authenticated(*auth) as acr:
            if wait:
                deadline = time.monotonic() + args.wait_timeout
                while True:
                    try:
                        receipts = {role: make_receipt(
                            role, ref, handoff["images"][role],
                            check_publication(acr, ref, handoff["images"][role], handoff, deadline=deadline),
                            handoff, {},
                        ) for role, ref in refs.items()}
                    except RelayError as exc:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise RelayError(f"ACR wait/cleanup guard: {exc}") from exc
                        time.sleep(min(remaining, args.poll_interval))
                    else:
                        for role, receipt in receipts.items():
                            write_json(getattr(args, f"{role}_receipt_out"), receipt)
                        break
            else:
                for role, ref in refs.items():
                    try:
                        check_publication(acr, ref, handoff["images"][role], handoff)
                    except RelayError as exc:
                        raise RelayError(f"ACR cleanup guard: {exc}") from exc
    return gh_delete(commands, args, relay_ref, digest)


def positive(value):
    val = float(value)
    if not 0 < val < float("inf"):
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return val


def nonnegative(value):
    val = int(value)
    if val < 0:
        raise argparse.ArgumentTypeError("must be a nonnegative integer")
    return val


def parser():
    root = argparse.ArgumentParser(description=__doc__)
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--crane-bin", default="crane")
    shared.add_argument("--insecure", action="store_true")
    shared.add_argument("--timeout", type=positive, default=120)
    shared.add_argument("--max-retries", type=nonnegative, default=3,
                        help="maximum attempts per operation (0 or 1 disables retry)")
    shared.add_argument("--retry-backoff", type=nonnegative, default=2)

    sub = root.add_subparsers(dest="command", required=True)
    stage = sub.add_parser("stage1-push-delta", parents=[shared])
    stage.add_argument("--base-ref", required=True)
    stage.add_argument("--relay-ref", required=True)
    stage.add_argument("--handoff-out", type=Path, required=True)
    stage.add_argument("--docker-root", type=Path, default=Path("/build/docker"))
    stage.add_argument("--delta-tar", type=Path, action="append")
    stage.add_argument("--base-diff-ids-json", type=Path)
    stage.add_argument("--github-run-url", default="")
    for role in ("runtime", "frontend"):
        stage.add_argument(f"--local-{role}-ref")
        stage.add_argument(f"--{role}-image-id")
        stage.add_argument(f"--target-{role}-ref")
        stage.add_argument(f"--{role}-config-json", type=Path)

    stage = sub.add_parser("stage2-sync-acr", parents=[shared])
    stage.add_argument("--handoff-file", type=Path, required=True)
    stage.add_argument("--relay-ref")
    stage.add_argument("--seed-base-repo", action="store_true")
    stage.add_argument("--allow-existing", action="store_true")
    for role in ("runtime", "frontend"):
        stage.add_argument(f"--target-{role}-ref")
        stage.add_argument(f"--{role}-receipt-out", type=Path, default=Path(f"{role}-published.json"))

    for name in ("cleanup-ghcr", "wait-and-cleanup"):
        command = sub.add_parser(name, parents=[shared])
        command.add_argument("--gh-bin", default="gh")
        command.add_argument("--relay-ref")
        command.add_argument("--relay-digest")
        command.add_argument("--org")
        command.add_argument("--package")
        command.add_argument("--handoff-file", type=Path)
        command.add_argument("--verify-acr-ref", "--acr-ref", dest="verify_acr_ref")
        command.add_argument("--verify-frontend-acr-ref", "--frontend-acr-ref", dest="verify_frontend_acr_ref")
        if name == "wait-and-cleanup":
            command.add_argument("--poll-interval", type=positive, default=15)
            command.add_argument("--wait-timeout", type=positive, default=1800)
            for role in ("runtime", "frontend"):
                command.add_argument(f"--{role}-receipt-out", type=Path, default=Path(f"{role}-published.json"))
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "stage1-push-delta":
            result = stage1(args)
            result = {k: result[k] for k in ("relay_ref", "relay_digest", "stage1")}
        elif args.command == "stage2-sync-acr":
            result = stage2(args)
        else:
            result = cleanup(args, wait=args.command == "wait-and-cleanup")
    except (ValueError, KeyError, TypeError, OSError, EOFError) as exc:
        print(f"acr-relay: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


def interrupted(signum, _frame):
    raise KeyboardInterrupt(f"signal {signum}")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
