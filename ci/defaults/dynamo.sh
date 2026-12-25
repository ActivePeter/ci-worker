#!/usr/bin/env bash
# Legacy default entry for goodputai/dynamo, used while the tested SHA has no
# .github/ci/public-unit.sh: the pure-CPU KVBM shared-host lifecycle checks
# (port of kvbm-shared-pool-lifecycle.yml), split into independent cargo/
# maturin jobs. rust-toolchain.toml in the checkout selects the toolchain.
# `rcommu` is planned iff `rcommu-lite` is a Cargo workspace member (moved out in release/1.8.0).
set -euo pipefail

case "${1:-}" in
  plan)
    /usr/bin/python3 -I - <<'PY'
import json, pathlib, sys, tomllib
root = pathlib.Path.cwd().resolve()
def resolve_in_root(path, label):
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f"dynamo plan: failed to resolve {label}: {exc}")
    if not resolved.is_relative_to(root): sys.exit(f"dynamo plan: path escapes workspace root: {label}")
    return resolved
def load_toml(path):
    path = resolve_in_root(path, path)
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        sys.exit(f"dynamo plan: failed to load {path}: {exc}")
def expand(pat, allow_glob=True):
    p = pathlib.Path(pat)
    if p.is_absolute() or ".." in p.parts: sys.exit(f"dynamo plan: workspace path not allowed: {pat!r}")
    is_glob = allow_glob and any(c in pat for c in "*?[")
    try: paths = sorted(root.glob(pat)) if is_glob else [root / pat]
    except (OSError, ValueError) as exc: sys.exit(f"dynamo plan: invalid workspace pattern {pat!r}: {exc}")
    return is_glob, [resolve_in_root(item, pat) for item in paths]
ws = load_toml(root / "Cargo.toml").get("workspace")
raw_members, raw_exclude = (ws.get("members"), ws.get("exclude", [])) if isinstance(ws, dict) else (None, None)
if not isinstance(raw_members, list) or not raw_members or not all(isinstance(p, str) and p for p in raw_members):
    sys.exit("dynamo plan: Cargo.toml missing non-empty [workspace].members")
if not isinstance(raw_exclude, list) or not all(isinstance(p, str) and p for p in raw_exclude):
    sys.exit("dynamo plan: Cargo.toml has invalid [workspace].exclude")
excluded = {p for pat in raw_exclude for p in expand(pat, False)[1]}
members = set()
for pat in raw_members:
    is_glob, dirs = expand(pat)
    if not dirs: sys.exit(f"dynamo plan: workspace member pattern matched nothing: {pat!r}")
    for d in dirs:
        if is_glob and any(d == ex or ex in d.parents for ex in excluded): continue
        crate_toml = d / "Cargo.toml"
        if not (d.is_dir() and (crate_toml.is_file() or crate_toml.is_symlink())):
            if is_glob: continue
            sys.exit(f"dynamo plan: explicit member missing Cargo.toml: {pat!r}")
        pkg = load_toml(crate_toml).get("package")
        if pkg is None and is_glob: continue
        if not (isinstance(pkg, dict) and isinstance(pkg.get("name"), str) and pkg["name"]):
            sys.exit(f"dynamo plan: invalid [package].name in {crate_toml}")
        members.add(pkg["name"])
missing = [c for c in ("kvbm-host", "kvbm-logical") if c not in members]
if missing: sys.exit(f"dynamo plan: workspace missing required crates: {', '.join(missing)}")
jobs = ([{"id": "rcommu", "timeout": 20, "rust_cache": True}] if "rcommu-lite" in members else []) + [
    {"id": j, "timeout": 25, "rust_cache": True, **({"python": "3.12"} if j == "python" else {})} for j in ("kvbm-lib", "kvbm-ipc", "kvbm-logical", "python")
]
print(json.dumps({"version": 1, "report": False, "jobs": jobs}))
PY
    ;;
  setup)
    sudo apt-get update -qq && sudo apt-get install -y -qq libclang-dev
    ;;
  run)
    case "${2:-}" in
      rcommu) cargo test --locked -p rcommu-lite ;;
      kvbm-lib)
        cargo test --locked -p kvbm-host --lib -- --test-threads=1
        cargo test --locked -p kvbm-host --doc
        ;;
      kvbm-ipc)
        cargo test --locked --release -p kvbm-host --test confirm_ipc -- --test-threads=1
        cargo test --locked --release -p kvbm-host --test multiprocess -- --test-threads=1
        ;;
      kvbm-logical)
        cargo test --locked -p kvbm-logical -- --test-threads=4
        cargo test --locked -p kvbm-logical --doc
        ;;
      python)
        python3 -m pip install 'maturin>=1.8,<2' pytest pytest-timeout
        python3 -m maturin build --locked --manifest-path lib/kvbm-host/Cargo.toml --out "$RUNNER_TEMP/wheels"
        python3 -m pip install --no-deps "$RUNNER_TEMP"/wheels/dynamo_hicache-*.whl
        python3 -m dynamo_hicache config
        python3 -c 'from dynamo_hicache import _native; assert len(_native.page_key(list(range(16)))) == 16'
        python3 -m pytest -v lib/kvbm-host/tests/test_sharing.py lib/kvbm-host/tests/test_numa.py
        ;;
      *) echo "unknown job ${2:-}" >&2; exit 2 ;;
    esac
    ;;
  *) echo "usage: $0 plan|setup <id>|run <id>|report" >&2; exit 2 ;;
esac
