import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import sglang
from plan import MAX_JOBS, normalize


class SGLangBridgeTest(unittest.TestCase):
    def test_plan_preserves_distinct_suites_and_upstream_job_timeout(self):
        stage = {
            "timeout-minutes": 240,
            "steps": [{"uses": "actions/setup-python@v5", "with": {"python-version": "3.10"}}],
        }
        layouts = {"cpu": {"size": 2, "arr": [0, 1]}, "cpu-extra": {"size": 1, "arr": [0]}}
        output = io.StringIO()
        with patch.object(sglang, "partitions", return_value=layouts), redirect_stdout(output):
            sglang.plan(stage, {"cpu": 15, "cpu-extra": 21})
        plan = json.loads(output.getvalue())
        jobs, _ = normalize(plan, sglang_bridge=True)
        self.assertEqual(
            [(job["id"], job["sglang_partition_size"], job["timeout"]) for job in jobs],
            [("cpu-p0", 2, 240), ("cpu-p1", 2, 240), ("cpu-extra-p0", 1, 240)],
        )
        self.assertEqual(normalize(plan)[0][0]["timeout"], 60)
        too_many = {"cpu": {"size": MAX_JOBS + 1, "arr": list(range(MAX_JOBS + 1))}}
        with patch.object(sglang, "partitions", return_value=too_many):
            with self.assertRaisesRegex(ValueError, "exceeds MAX_JOBS"):
                sglang.plan(stage, {"cpu": 15})

    def test_run_retains_upstream_flags_and_distinct_step_timeout(self):
        step = {
            "timeout-minutes": "${{ fromJson(inputs.run_timeout_minutes) }}",
            "env": {
                "CONTINUE_ON_ERROR_FLAG": (
                    "${{ fromJson(inputs.check_changes).continue_on_error == 'true' "
                    "&& '--continue-on-error' || '' }}"
                )
            },
            "run": (
                "cd test/\n"
                "python3 run_suite.py --hw cpu --suite ${{ inputs.self_name }} "
                "--auto-partition-id ${{ matrix.partition }} "
                "--auto-partition-size ${{ fromJson(inputs.partitions)[inputs.self_name].size }} "
                "--fork-worker-batch-size 37 $CONTINUE_ON_ERROR_FLAG\n"
            ),
        }
        stage = {"steps": [step]}
        with patch.dict(sglang.os.environ, {"CI_SGLANG_PARTITION_SIZE": "4"}):
            with patch.object(sglang.os, "execvpe") as execute:
                sglang.run({"cpu": 21}, sglang.run_step(stage), "cpu-p2")
        _, args, env = execute.call_args.args
        self.assertEqual(args[:2], ["timeout", "21m"])
        self.assertIn("--suite cpu --auto-partition-id 2 --auto-partition-size 4", args[-1])
        self.assertIn("--fork-worker-batch-size 37", args[-1])
        self.assertEqual(env["CONTINUE_ON_ERROR_FLAG"], "")
        step["run"] = "python3 run_suite.py"
        with self.assertRaisesRegex(ValueError, "does not wire --suite"):
            sglang.run_step(stage)
