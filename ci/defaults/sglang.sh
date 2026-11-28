#!/usr/bin/env bash
# Bridge the tested SHA's PR CPU stage to the public worker entry contract.
set -euo pipefail

case "${1:-}" in
  plan)
    exec /usr/bin/python3 "$(dirname "$0")/../sglang.py" plan
    ;;
  setup)
    exec /usr/bin/python3 "$(dirname "$0")/../sglang.py" setup
    ;;
  run)
    exec /usr/bin/python3 "$(dirname "$0")/../sglang.py" run "${2:?missing partition job}"
    ;;
  report)
    # unit.yml reports the result of each suite job.
    ;;
  *)
    echo 'usage: sglang.sh {plan|setup <job>|run <job>|report}' >&2
    exit 2
    ;;
esac
