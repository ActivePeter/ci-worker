#!/usr/bin/env bash
# Legacy default entry for goodputai/dynamo, used while the tested SHA has no
# .github/ci/public-unit.sh: the pure-CPU KVBM shared-host lifecycle checks
# (port of kvbm-shared-pool-lifecycle.yml), split into independent cargo/
# maturin jobs. rust-toolchain.toml in the checkout selects the toolchain.
# `rcommu` is planned only when `rcommu-lite` is a Cargo workspace member
# (from release/1.8.0 onward it lives in goodput-infer-ext / ext-unit).
set -euo pipefail

case "$1" in
  plan)
    /usr/bin/python3 -I - <<'PY'
import json, pathlib, sys, tomllib

root = pathlib.Path.cwd().resolve()

def load_toml(path):
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        sys.exit(f"dynamo plan: failed to load {path}: {exc}")

ws = load_toml(root / "Cargo.toml").get("workspace")
raw_members = ws.get("members") if isinstance(ws, dict) else None
raw_exclude = ws.get("exclude", []) if isinstance(ws, dict) else None
if not isinstance(raw_members, list) or not raw_members or not all(isinstance(p, str) and p for p in raw_members):
    sys.exit("dynamo plan: Cargo.toml missing non-empty [workspace].members")
if not isinstance(raw_exclude, list) or not all(isinstance(p, str) and p for p in raw_exclude):
    sys.exit("dynamo plan: Cargo.toml has invalid [workspace].exclude")

def expand(patterns):
    out = []
    for pat in patterns:
        if pathlib.Path(pat).is_absolute():
            sys.exit(f"dynamo plan: absolute workspace path not allowed: {pat!r}")
        out.extend(sorted(root.glob(pat)) if any(c in pat for c in "*?[") else [root / pat])
    return [p.resolve() for p in out]

excluded = set(expand(raw_exclude))
members = set()
for member_dir in expand(raw_members):
    crate_toml = member_dir / "Cargo.toml"
    if any(member_dir == ex or ex in member_dir.parents for ex in excluded) or not (member_dir.is_dir() and crate_toml.is_file()):
        continue
    pkg = load_toml(crate_toml).get("package")
    if isinstance(pkg, dict) and isinstance(pkg.get("name"), str) and pkg["name"]:
        members.add(pkg["name"])

missing = [crate for crate in ("kvbm-host", "kvbm-logical") if crate not in members]
if missing:
    sys.exit(f"dynamo plan: workspace missing required crates: {', '.join(missing)}")

jobs = [{"id": "rcommu", "timeout": 20, "rust_cache": True}] if "rcommu-lite" in members else []
jobs.extend([
    {"id": "kvbm-lib", "timeout": 25, "rust_cache": True},
    {"id": "kvbm-ipc", "timeout": 25, "rust_cache": True},
    {"id": "kvbm-logical", "timeout": 25, "rust_cache": True},
    {"id": "python", "timeout": 25, "rust_cache": True, "python": "3.12"},
])
print(json.dumps({"version": 1, "report": False, "jobs": jobs}))
PY
    ;;
  setup)
    sudo apt-get update -qq && sudo apt-get install -y -qq libclang-dev
    ;;
  run)
    case "$2" in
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
      *) echo "unknown job $2" >&2; exit 2 ;;
    esac
    ;;
  *) echo "usage: $0 plan|setup <id>|run <id>|report" >&2; exit 2 ;;
esac
