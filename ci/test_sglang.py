import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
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

    def test_plan_reuses_upstream_rust_cache_and_only_first_shard_saves(self):
        stage = {
            "timeout-minutes": 240,
            "steps": [
                {"uses": "actions/setup-python@v5", "with": {"python-version": "3.12"}},
                {"name": "Rust cache (rust/ workspace)", "uses": "Swatinem/rust-cache@v2",
                 "with": {"workspaces": "rust", "shared-key": "sglang-grpc-cpu",
                          "save-if": "${{ matrix.partition == 0 }}"}},
            ],
        }
        layouts = {"cpu": {"size": 2, "arr": [0, 1]}, "cpu-extra": {"size": 2, "arr": [0, 1]}}
        output = io.StringIO()
        with patch.object(sglang, "partitions", return_value=layouts), redirect_stdout(output):
            sglang.plan(stage, {"cpu": 15, "cpu-extra": 21})
        jobs, _ = normalize(json.loads(output.getvalue()), sglang_bridge=True)
        self.assertEqual(
            [(job["id"], job["rust_cache"], job["rust_workspace"], job["rust_cache_key"], job["rust_cache_save"])
             for job in jobs],
            [("cpu-p0", True, "src/rust", "sglang-grpc-cpu", True),
             ("cpu-p1", True, "src/rust", "sglang-grpc-cpu", False),
             ("cpu-extra-p0", True, "src/rust", "sglang-grpc-cpu", False),
             ("cpu-extra-p1", True, "src/rust", "sglang-grpc-cpu", False)],
        )

    def test_plan_without_rust_cache_stays_off_and_rejects_bad_config(self):
        layouts = {"cpu": {"size": 1, "arr": [0]}}
        stage = {"timeout-minutes": 240,
                 "steps": [{"uses": "actions/setup-python@v5", "with": {"python-version": "3.12"}}]}
        output = io.StringIO()
        with patch.object(sglang, "partitions", return_value=layouts), redirect_stdout(output):
            sglang.plan(stage, {"cpu": 15})
        jobs, _ = normalize(json.loads(output.getvalue()), sglang_bridge=True)
        self.assertFalse(jobs[0]["rust_cache"])
        cache = {"uses": "Swatinem/rust-cache@v2",
                 "with": {"workspaces": "rust", "shared-key": "sglang-grpc-cpu"}}
        bad_cases = (
            [{**cache, "with": {"workspaces": "../rust", "shared-key": "k"}}],
            [{**cache, "with": {"workspaces": "/rust", "shared-key": "k"}}],
            [{**cache, "with": {"workspaces": "rust", "shared-key": "${{ matrix.x }}"}}],
            [{**cache, "with": {"workspaces": "rust"}}],
            [cache, cache],
        )
        for steps in bad_cases:
            bad = {"timeout-minutes": 240, "steps": [
                {"uses": "actions/setup-python@v5", "with": {"python-version": "3.12"}}, *steps]}
            with self.subTest(cache=steps), self.assertRaises(ValueError):
                with patch.object(sglang, "partitions", return_value=layouts):
                    sglang.plan(bad, {"cpu": 15})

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
                sglang.run({"cpu": 21}, sglang.run_step(stage), "cpu-p2", {"USE_VENV": False})
        _, args, env = execute.call_args.args
        self.assertEqual(args[:2], ["timeout", "21m"])
        self.assertIn("--suite cpu --auto-partition-id 2 --auto-partition-size 4", args[-1])
        self.assertIn("--fork-worker-batch-size 37", args[-1])
        self.assertEqual(env["CONTINUE_ON_ERROR_FLAG"], "")
        self.assertEqual(env["USE_VENV"], "false")
        step["run"] = "python3 run_suite.py"
        with self.assertRaisesRegex(ValueError, "does not wire --suite"):
            sglang.run_step(stage)

    def test_setup_reuses_source_steps_and_scoped_environment(self):
        stage = {
            "steps": [
                {
                    "name": "Install protoc + Rust toolchain",
                    "if": "${{ steps.rust_ext.outcome != 'success' }}",
                    "timeout-minutes": 7,
                    "run": "bash scripts/upstream-protoc-install.sh",
                },
                {
                    "name": "Install dependencies",
                    "timeout-minutes": 29,
                    "env": {"UV_SYSTEM_PYTHON": "1", "SGLANG_BUILD_RUST_EXTS":
                            "${{ steps.rust_ext.outcome == 'success' && 'none' || '' }}"},
                    "run": 'uv pip install -e "python[dev]" --index-strategy first-index',
                },
            ],
        }
        with patch.object(sglang.subprocess, "run") as execute:
            sglang.setup(stage["steps"], {"SGLANG_IS_IN_CI": True})
        protoc, install = execute.call_args_list
        self.assertEqual(protoc.args[0][1], "7m")
        self.assertEqual(protoc.args[0][-1], "bash scripts/upstream-protoc-install.sh")
        self.assertEqual(install.args[0][1], "29m")
        self.assertEqual(install.args[0][-1], 'uv pip install -e "python[dev]" --index-strategy first-index')
        env = install.kwargs["env"]
        self.assertEqual(env["SGLANG_IS_IN_CI"], "true")
        self.assertEqual(env["UV_SYSTEM_PYTHON"], "1")
        self.assertEqual(env["SGLANG_BUILD_RUST_EXTS"], "")

    def test_executed_steps_reject_unknown_keys_and_name_them(self):
        for key in ("shell", "continue-on-error"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                sglang.source_step(
                    [{"name": "Install dependencies", "run": "uv pip install .", key: True}],
                    "dependencies install", "name", r"^Install dependencies$",
                )

    def test_stage_rejects_unknown_run_and_uses_before_suite(self):
        protoc = {"name": "Install protoc", "run": "bash protoc.sh", "timeout-minutes": 10}
        dependencies = {"name": "Install dependencies", "run": "uv pip install .", "timeout-minutes": 20}
        run = {
            "timeout-minutes": "${{ fromJson(inputs.run_timeout_minutes) }}",
            "run": (
                "python3 run_suite.py --suite ${{ inputs.self_name }} "
                "--auto-partition-id ${{ matrix.partition }} "
                "--auto-partition-size ${{ fromJson(inputs.partitions)[inputs.self_name].size }}"
            ),
        }
        before_run = [{"uses": "./.github/actions/check-maintenance"}, protoc, dependencies]
        self.assertEqual(sglang.stage_steps({"steps": [*before_run, run]}), ((protoc, dependencies), run))
        for unsupported in ({"name": "New preparation", "run": "echo prepare"},
                            {"uses": "example/new-action@v1"}):
            with self.subTest(step=unsupported), self.assertRaisesRegex(ValueError, "before Run"):
                sglang.stage_steps({"steps": [*before_run, unsupported, run]})

    def test_workflow_env_rejects_non_scalar_values(self):
        for value in (None, 2.5, [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, type(value).__name__):
                sglang.step_command({"run": "true"}, 1, {"BAD_ENV": value}, {})
        _, env, _ = sglang.step_command({"run": "true"}, 1, {"A": 7, "B": False, "C": "text"}, {})
        self.assertEqual([env[key] for key in ("A", "B", "C")], ["7", "false", "text"])

    def test_setup_propagates_github_env_and_path_across_steps(self):
        with tempfile.TemporaryDirectory() as directory:
            gh_env = Path(directory) / "github_env"
            gh_path = Path(directory) / "github_path"
            gh_env.write_text("", encoding="utf-8")
            gh_path.write_text("", encoding="utf-8")
            seen = []

            def fake_run(cmd, env, cwd, check):
                seen.append(dict(env))
                if len(seen) == 1:
                    gh_env.write_text("RUSTUP_TOOLCHAIN=1.92\n", encoding="utf-8")
                    gh_path.write_text("/opt/cargo/bin\n", encoding="utf-8")

            steps = [
                {
                    "name": "Install protoc + Rust toolchain",
                    "if": "${{ steps.rust_ext.outputs.hit != 'true' }}",
                    "timeout-minutes": 10,
                    "run": "bash scripts/ci/utils/install_rust_protoc.sh",
                },
                {
                    "name": "Install dependencies",
                    "timeout-minutes": 20,
                    "run": 'uv pip install -e "python[dev]"',
                },
            ]
            with patch.dict(
                os.environ,
                {"GITHUB_ENV": str(gh_env), "GITHUB_PATH": str(gh_path), "PATH": "/usr/bin"},
            ):
                with patch.object(sglang.subprocess, "run", side_effect=fake_run):
                    sglang.setup(steps, {})
            self.assertEqual(len(seen), 2)
            self.assertEqual(seen[1]["RUSTUP_TOOLCHAIN"], "1.92")
            self.assertTrue(seen[1]["PATH"].startswith("/opt/cargo/bin" + os.pathsep))
