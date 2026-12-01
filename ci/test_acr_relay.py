import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from types import SimpleNamespace
import unittest

from ci import acr_relay


SCRIPT = Path(acr_relay.__file__)


def digest(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


class WhiteoutTests(unittest.TestCase):
    def test_pack_overlay_diff_preserves_metadata_and_converts_whiteouts(self):
        with tempfile.TemporaryDirectory(prefix="acr-relay-whiteout-") as folder:
            root = Path(folder) / "diff"
            root.mkdir()
            obsolete = root / "obsolete.txt"
            obsolete.touch()
            opaque = root / "opaque"
            opaque.mkdir()
            regular = opaque / "regular"
            regular.write_text("full contents\n")
            regular.chmod(0o751)
            os.setxattr(regular, "user.acr-relay", b"cap\xff\x00")
            os.utime(regular, (1700000000, 1700000000.125))
            hard = root / "same-inode"
            os.link(regular, hard)
            (root / "symlink").symlink_to("opaque/regular")
            fake = SimpleNamespace(st_mode=stat.S_IFCHR | 0o600, st_rdev=os.makedev(0, 0),
                                   st_uid=0, st_gid=0, st_mtime=1700000000)
            self.assertTrue(acr_relay.is_whiteout(fake))
            self.assertFalse(acr_relay.is_whiteout(SimpleNamespace(st_mode=stat.S_IFCHR,
                                                                   st_rdev=os.makedev(0, 1))))
            output = Path(folder) / "layer.tar.gz"
            acr_relay.pack_overlay_diff_to_targz(root, output, lstat=lambda p: fake if p == obsolete else p.lstat(),
                                                opaque=lambda p: p == opaque)
            with tarfile.open(output) as layer:
                entries = {item.name: item for item in layer}
                for marker in (".wh.obsolete.txt", "opaque/.wh..wh..opq"):
                    self.assertTrue(entries[marker].isreg())
                    self.assertEqual(0, entries[marker].size)
                self.assertNotIn("obsolete.txt", entries)
                entry = entries["opaque/regular"]
                self.assertEqual(0o751, entry.mode)
                self.assertEqual(regular.stat().st_uid, entry.uid)
                self.assertEqual(regular.stat().st_gid, entry.gid)
                self.assertEqual(1700000000.125, entry.mtime)
                self.assertEqual(b"cap\xff\x00", os.fsencode(entry.pax_headers["SCHILY.xattr.user.acr-relay"]))
                self.assertEqual(b"full contents\n", layer.extractfile(entry).read())
                self.assertTrue(entries["same-inode"].islnk())
                self.assertEqual("opaque/regular", entries["same-inode"].linkname)
                self.assertTrue(entries["symlink"].issym())
                self.assertEqual("opaque/regular", entries["symlink"].linkname)

    def test_overlay_layerdb_selects_only_delta_chain_ids(self):
        with tempfile.TemporaryDirectory(prefix="acr-relay-layerdb-") as folder:
            root = Path(folder)
            base, delta = digest(b"base"), digest(b"delta")
            chain = digest(f"{base} {delta}".encode())
            overlay = root / "overlay2" / "upper" / "diff"
            overlay.mkdir(parents=True)
            (overlay / "only-delta").write_text("payload")
            entry = root / "image" / "overlay2" / "layerdb" / "sha256" / chain.partition(":")[2]
            entry.mkdir(parents=True)
            (entry / "diff").write_text(delta)
            (entry / "cache-id").write_text("upper")
            layer, = acr_relay.collect_overlay_layers(root, [base, delta], 1, root)
            with tarfile.open(layer) as archive:
                self.assertEqual(["only-delta"], archive.getnames())
            (entry / "diff").write_text(base)
            with self.assertRaisesRegex(acr_relay.RelayError, "layerdb diff mismatch"):
                acr_relay.collect_overlay_layers(root, [base, delta], 1, root)


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.crane = shutil.which("crane")
        if not self.crane:
            self.skipTest("crane v0.20.2 is required for offline relay integration tests")
        tmp = tempfile.TemporaryDirectory(prefix="acr-relay-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        docker_config = self.root / "docker-config"
        docker_config.mkdir()
        self.env = {key: value for key, value in os.environ.items() if
                    not key.startswith(("ACR_REGISTRY_", "GHCR_RELAY_")) and key not in
                    {"GH_TOKEN", "GITHUB_TOKEN", "REGISTRY_AUTH_FILE", "XDG_RUNTIME_DIR"}}
        self.env.update(DOCKER_CONFIG=str(docker_config), NO_PROXY="127.0.0.1,localhost",
                        no_proxy="127.0.0.1,localhost")
        self.assertEqual(b"0.20.2", self.external([self.crane, "version"]).strip().removeprefix(b"v"))
        self.acr = self.registry("acr")
        self.ghcr = self.registry("ghcr")
        self.base = f"{self.acr}/goodputai/sglang:test"
        self.runtime = f"{self.acr}/goodputai/dynamo-sglang-runtime:test"
        self.frontend = f"{self.acr}/goodputai/dynamo-frontend:test"
        self.relay = f"{self.ghcr}/goodputai/acr-relay-delta:test"
        self.handoff = self.root / "relay-handoff.json"
        self.runtime_receipt = self.root / "runtime-published.json"
        self.frontend_receipt = self.root / "frontend-published.json"
        self.versions = self.root / "versions.json"
        self.gh = self.root / "gh-mock"
        self.executable(self.gh, f"""#!{sys.executable}
import json
from pathlib import Path
import sys
path = Path({str(self.versions)!r})
versions = json.loads(path.read_text())
route = sys.argv[-1]
assert sys.argv[1] == 'api'
if route == '/orgs/goodputai/packages/container/acr-relay-delta/versions?per_page=100':
    assert '--paginate' in sys.argv and '--slurp' in sys.argv
    print(json.dumps([versions]))
elif route == '/orgs/goodputai/packages/container/acr-relay-delta/versions/17':
    assert sys.argv[2:4] == ['-X', 'DELETE']
    path.write_text(json.dumps([v for v in versions if v['id'] != 17]))
else:
    sys.exit(22)
""")

        base_layers = [self.layer(f"base{i}") for i in range(3)]
        seed = f"{self.acr}/goodputai/sglang:seed"
        self.run_crane("append", "--oci-empty-base", "-f", ",".join(map(str, base_layers)), "-t", seed)
        self.run_crane("mutate", seed, "--set-platform", "linux/amd64", "--env", "BASE_ENV=1",
                       "--env", "PATH=/usr/bin:/bin", "--label", "base=yes", "--cmd", "base-cmd",
                       "--entrypoint", "base-entrypoint", "-t", self.base)
        _, base_config = self.image(self.base)
        self.base_diff_ids = base_config["rootfs"]["diff_ids"]
        self.assertEqual(3, len(self.base_diff_ids))
        self.delta = [self.layer("delta0", with_whiteouts=True), self.layer("delta1")]
        self.delta_diff_ids = [acr_relay.layer_record(path)["diff_id"] for path in self.delta]
        self.base_diff_path = self.root / "base-diffs.json"
        self.base_diff_path.write_text(json.dumps(self.base_diff_ids))
        self.runtime_config = {
            "Env": ["BASE_ENV=1", "PATH=/usr/lib/dynamo/venv/bin:/usr/bin:/bin", "FLAG=x=y,z"],
            "Labels": {"base": "yes", "runtime": "enabled=x,y"},
            "WorkingDir": "/workspace", "User": "root", "Entrypoint": ["base-entrypoint"],
            "Cmd": [],
        }
        self.frontend_config = {**self.runtime_config, "Labels": {**self.runtime_config["Labels"], "role": "frontend"},
                                "Entrypoint": ["python3", "-m", "dynamo.frontend", "arg=a,b"]}
        self.runtime_flags = self.local_flags("runtime", self.runtime, self.runtime_config)
        self.frontend_flags = self.local_flags("frontend", self.frontend, self.frontend_config)

    def executable(self, path, source):
        path.write_text(source)
        path.chmod(0o700)

    def registry(self, label):
        log = self.root / f"{label}.log"
        with log.open("wb") as output:
            process = subprocess.Popen([self.crane, "registry", "serve", "--address", "127.0.0.1:0"],
                                       env=self.env, stdout=output, stderr=output)
        self.addCleanup(self.stop_registry, process)
        limit = time.monotonic() + 5
        while time.monotonic() < limit and process.poll() is None:
            match = re.search(r"serving on port (\d+)", log.read_text())
            if match:
                host = "127.0.0.1:" + match[1]
                self.run_crane("catalog", host)
                return host
            time.sleep(0.02)
        self.fail(f"registry failed to start: {log.read_text()}")

    @staticmethod
    def stop_registry(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def external(self, args):
        command = subprocess.run(args, env=self.env, timeout=10, capture_output=True)
        self.assertEqual(command.returncode, 0, command.stderr.decode(errors="replace"))
        return command.stdout

    def run_crane(self, *args):
        return self.external([self.crane, "--insecure", *args])

    def image(self, ref):
        return (json.loads(self.run_crane("manifest", ref)), json.loads(self.run_crane("config", ref)))

    def layer(self, name, with_whiteouts=False):
        source, out = self.root / name, self.root / f"{name}.tar.gz"
        source.mkdir()
        (source / f"{name}-payload").write_text(name)
        opts = {}
        if with_whiteouts:
            gone = source / "obsolete.txt"
            gone.touch()
            hidden = source / "opaque"
            hidden.mkdir()
            fake = SimpleNamespace(st_mode=stat.S_IFCHR | 0o600, st_rdev=os.makedev(0, 0),
                                   st_uid=0, st_gid=0, st_mtime=1700000000)
            opts = {"lstat": lambda p: fake if p == gone else p.lstat(), "opaque": lambda p: p == hidden}
        acr_relay.pack_overlay_diff_to_targz(source, out, **opts)
        return out

    def local_flags(self, role, target, config):
        path = self.root / f"{role}-local-config.json"
        data = json.dumps({"config": config, "rootfs": {"type": "layers",
                            "diff_ids": self.base_diff_ids + self.delta_diff_ids}}).encode()
        path.write_bytes(data)
        return [f"--local-{role}-ref", f"local/{role}:test", f"--{role}-image-id", digest(data),
                f"--target-{role}-ref", target, f"--{role}-config-json", str(path)]

    def cli(self, args, *, crane=None, ok=True):
        result = subprocess.run([sys.executable, str(SCRIPT), *args, "--insecure", "--crane-bin",
                                 crane or self.crane, "--retry-backoff", "0"], env=self.env,
                                timeout=15, text=True, capture_output=True)
        if ok:
            self.assertEqual(0, result.returncode, result.stderr)
            return json.loads(result.stdout)
        self.assertNotEqual(0, result.returncode, result.stdout)
        return result.stderr

    def stage1(self, *, runtime=True, frontend=False):
        args = ["stage1-push-delta", "--base-ref", self.base, "--base-diff-ids-json", str(self.base_diff_path),
                "--relay-ref", self.relay, "--handoff-out", str(self.handoff),
                "--github-run-url", "https://example.test/run"]
        for layer in self.delta:
            args += ["--delta-tar", str(layer)]
        args += (self.runtime_flags if runtime else []) + (self.frontend_flags if frontend else [])
        self.cli(args)
        handoff = json.loads(self.handoff.read_bytes())
        self.versions.write_text(json.dumps([{"id": 17, "name": handoff["relay_digest"],
                                               "metadata": {"container": {"tags": ["test"]}}}]))
        return handoff

    def stage2(self, *extra, **kwargs):
        return self.cli(["stage2-sync-acr", "--handoff-file", str(self.handoff),
                         "--runtime-receipt-out", str(self.runtime_receipt),
                         "--frontend-receipt-out", str(self.frontend_receipt), *extra], **kwargs)

    def cleanup(self, *extra, **kwargs):
        return self.cli(["cleanup-ghcr", "--relay-ref", self.relay, "--gh-bin", str(self.gh),
                         "--handoff-file", str(self.handoff), *extra], **kwargs)

    def assert_image(self, ref, config, receipt):
        dig = self.run_crane("digest", ref).decode().strip()
        manifest, result = self.image(ref)
        raw = self.run_crane("config", ref)
        self.assertEqual(digest(raw), manifest["config"]["digest"])
        self.assertEqual(manifest["config"]["digest"], receipt["image_id"])
        self.assertNotEqual(receipt["image_id"], receipt["local_image_id"])
        self.assertEqual(dig, receipt["registry_digest"])
        self.assertEqual(self.base_diff_ids + self.delta_diff_ids, result["rootfs"]["diff_ids"])
        self.assertEqual(config, acr_relay.image_config(result["config"]))
        return manifest

    def test_e2e_pure_delta_relay_and_cleanup(self):
        handoff = self.stage1(frontend=True)
        gh_manifest = json.loads(self.run_crane("manifest", self.relay))
        base_manifest = json.loads(self.run_crane("manifest", self.base))
        relay_digests = [layer["digest"] for layer in gh_manifest["layers"]]
        self.assertEqual([layer["digest"] for layer in handoff["layers"]], relay_digests)
        self.assertEqual(2, len(relay_digests))
        self.assertTrue(set(relay_digests).isdisjoint(layer["digest"] for layer in base_manifest["layers"]))
        output = self.stage2()
        runtime = self.assert_image(self.runtime, self.runtime_config, output["runtime"])
        frontend = self.assert_image(self.frontend, self.frontend_config, output["frontend"])
        self.assertEqual(runtime["layers"], frontend["layers"])
        blob = self.run_crane("blob", f"{acr_relay.repository(self.runtime)}@{runtime['layers'][3]['digest']}")
        path = self.root / "published-delta.tar.gz"
        path.write_bytes(blob)
        with tarfile.open(path) as archive:
            self.assertIn(".wh.obsolete.txt", archive.getnames())
            self.assertIn("opaque/.wh..wh..opq", archive.getnames())
        self.assertEqual(output["runtime"], json.loads(self.runtime_receipt.read_bytes()))
        self.assertEqual(output["frontend"], json.loads(self.frontend_receipt.read_bytes()))
        self.assertTrue(self.cleanup("--verify-acr-ref", self.runtime, "--verify-frontend-acr-ref", self.frontend)["deleted"])
        self.assertEqual([], json.loads(self.versions.read_bytes()))

    def test_frontend_only_keeps_existing_runtime_tag(self):
        self.run_crane("copy", self.base, self.runtime)
        previous = self.run_crane("digest", self.runtime)
        handoff = self.stage1(runtime=False, frontend=True)
        self.assertEqual({"frontend"}, handoff["images"].keys())
        output = self.stage2("--seed-base-repo")
        self.assertEqual({"frontend"}, output.keys())
        self.assertFalse(self.runtime_receipt.exists())
        self.assertEqual(previous, self.run_crane("digest", self.runtime))
        self.assert_image(self.frontend, self.frontend_config, output["frontend"])
        waited = self.root / "waited.json"
        self.cli(["wait-and-cleanup", "--handoff-file", str(self.handoff), "--gh-bin", str(self.gh),
                  "--runtime-receipt-out", str(self.runtime_receipt), "--frontend-receipt-out", str(waited)])
        self.assertFalse(self.runtime_receipt.exists())
        self.assertEqual(output["frontend"]["image_id"], json.loads(waited.read_bytes())["image_id"])
        self.assertEqual([], json.loads(self.versions.read_bytes()))

    def blackhole(self):
        script, counter = self.root / "crane-blackhole", self.root / "mutate-attempts"
        self.executable(script, f"""#!{sys.executable}
import os
from pathlib import Path
import sys
args = sys.argv[1:]
if 'mutate' in args:
    path = Path({str(counter)!r})
    attempts = int(path.read_text()) + 1 if path.exists() else 1
    path.write_text(str(attempts))
    if attempts == 1:
        os.execlp('sleep', 'sleep', '10')
os.execv({self.crane!r}, [{self.crane!r}, *args])
""")
        return str(script), counter

    def test_stage2_timeout_triggers_retry_and_recovers(self):
        self.stage1()
        crane, counter = self.blackhole()
        started = time.monotonic()
        receipts = self.stage2("--timeout", "1", "--max-retries", "2", crane=crane)
        duration = time.monotonic() - started
        self.assertLess(duration, 6)
        self.assertGreaterEqual(duration, 1)
        self.assertEqual("2", counter.read_text())
        metrics = receipts["runtime"]["relay"]
        self.assertEqual(2, metrics["attempts"])
        self.assertIn("timeout", metrics["attempt_log"][0]["error"])
        self.assertEqual(0, metrics["attempt_log"][1]["returncode"])
        self.assert_image(self.runtime, self.runtime_config, receipts["runtime"])

    def test_stage2_no_retry_timeout_fails_and_blocks_cleanup(self):
        self.stage1()
        crane, counter = self.blackhole()
        started = time.monotonic()
        error = self.stage2("--timeout", "1", "--max-retries", "1", crane=crane, ok=False)
        self.assertIn("timeout after 1s", error)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual("1", counter.read_text())
        self.assertFalse(self.runtime_receipt.exists())
        self.assertIn("ACR cleanup guard", self.cleanup("--verify-acr-ref", self.runtime, ok=False))
        self.assertEqual(1, len(json.loads(self.versions.read_bytes())))

    def test_stage2_immutable_target_guard(self):
        self.stage1()
        self.run_crane("copy", self.base, self.runtime)
        previous = self.run_crane("digest", self.runtime)
        error = self.stage2(ok=False)
        self.assertIn("immutable target already exists", error)
        self.assertEqual(previous, self.run_crane("digest", self.runtime))
        self.assertFalse(self.runtime_receipt.exists())


if __name__ == "__main__":
    unittest.main()
