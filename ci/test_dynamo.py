"""Verify dynamo legacy default plans rcommu strictly from Cargo workspace members."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import plan

ENTRY = (Path(__file__).parent / "defaults" / "dynamo.sh").resolve()
EXPECTED_BASE_JOBS = ["kvbm-lib", "kvbm-ipc", "kvbm-logical", "python"]


def write_crate(root: Path, rel_path: str, name: str | None) -> None:
    crate_dir = root / rel_path
    crate_dir.mkdir(parents=True, exist_ok=True)
    if name is not None:
        (crate_dir / "Cargo.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )


class DynamoPlanTests(unittest.TestCase):
    def run_plan(self, cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", str(ENTRY), "plan"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_release_161_and_140_workspace_plans_all_five_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_crate(root, "lib/kvbm-host", "kvbm-host")
            write_crate(root, "lib/kvbm-logical", "kvbm-logical")
            write_crate(root, "lib/rcommu-lite", "rcommu-lite")
            (root / "Cargo.toml").write_text(
                '[workspace]\nmembers = ["lib/kvbm-host", "lib/rcommu-lite", "lib/kvbm-logical"]\n',
                encoding="utf-8",
            )
            res = self.run_plan(root)
            self.assertEqual(res.returncode, 0, res.stderr)
            raw = json.loads(res.stdout)
            jobs, report = plan.normalize(raw)
            self.assertFalse(report)
            self.assertEqual([j["id"] for j in jobs], ["rcommu", *EXPECTED_BASE_JOBS])
            self.assertEqual(jobs[0]["timeout"], 20)
            self.assertTrue(all(j["rust_cache"] for j in jobs))
            self.assertEqual(jobs[-1]["python"], "3.12")

    def test_release_180_external_rcommu_dependency_plans_four_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_crate(root, "lib/kvbm-host", "kvbm-host")
            write_crate(root, "lib/kvbm-logical", "kvbm-logical")
            # Even if an unlisted directory exists on disk, only workspace members count.
            write_crate(root, "lib/rcommu-lite", "rcommu-lite")
            (root / "Cargo.toml").write_text(
                '[workspace]\n'
                'exclude = ["lib/parsers", "lib/parsers-v2"]\n'
                'members = ["lib/kvbm-logical", "lib/kvbm-host"]\n\n'
                '[workspace.dependencies]\n'
                'rcommu-lite = { git = "https://github.com/goodputai/goodput-infer-ext.git", rev = "abc" }\n',
                encoding="utf-8",
            )
            res = self.run_plan(root)
            self.assertEqual(res.returncode, 0, res.stderr)
            raw = json.loads(res.stdout)
            jobs, report = plan.normalize(raw)
            self.assertFalse(report)
            self.assertEqual([j["id"] for j in jobs], EXPECTED_BASE_JOBS)
            self.assertEqual([j["timeout"] for j in jobs], [25, 25, 25, 25])
            self.assertTrue(all(j["rust_cache"] for j in jobs))
            self.assertEqual(jobs[-1]["python"], "3.12")

    def test_glob_members_exclude_and_package_name_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_crate(root, "lib/kvbm-host", "kvbm-host")
            write_crate(root, "lib/kvbm-logical", "kvbm-logical")
            write_crate(root, "lib/rcommu-lite", "rcommu-lite")
            # Virtual / non-crate directory matched by glob must be ignored.
            write_crate(root, "lib/docs", None)
            (root / "lib/virtual-only").mkdir(parents=True)
            (root / "lib/virtual-only/Cargo.toml").write_text(
                "[workspace]\nmembers = []\n",
                encoding="utf-8",
            )

            # Without exclude: glob includes rcommu-lite -> 5 jobs.
            (root / "Cargo.toml").write_text(
                '[workspace]\nmembers = ["lib/*"]\n',
                encoding="utf-8",
            )
            included = self.run_plan(root)
            self.assertEqual(included.returncode, 0, included.stderr)
            jobs, _ = plan.normalize(json.loads(included.stdout))
            self.assertEqual([j["id"] for j in jobs], ["rcommu", *EXPECTED_BASE_JOBS])

            # With exclude: lib/rcommu-lite excluded -> 4 jobs.
            (root / "Cargo.toml").write_text(
                '[workspace]\nmembers = ["lib/*"]\nexclude = ["lib/rcommu-lite"]\n',
                encoding="utf-8",
            )
            excluded = self.run_plan(root)
            self.assertEqual(excluded.returncode, 0, excluded.stderr)
            jobs, _ = plan.normalize(json.loads(excluded.stdout))
            self.assertEqual([j["id"] for j in jobs], EXPECTED_BASE_JOBS)

        # Custom directory name whose [package].name is "rcommu-lite" must be recognized.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_crate(root, "crates/a", "kvbm-host")
            write_crate(root, "crates/b", "kvbm-logical")
            write_crate(root, "crates/custom-commu", "rcommu-lite")
            (root / "Cargo.toml").write_text(
                '[workspace]\nmembers = ["crates/*"]\n',
                encoding="utf-8",
            )
            res = self.run_plan(root)
            self.assertEqual(res.returncode, 0, res.stderr)
            jobs, _ = plan.normalize(json.loads(res.stdout))
            self.assertEqual([j["id"] for j in jobs], ["rcommu", *EXPECTED_BASE_JOBS])

    def test_fail_closed_on_missing_invalid_or_incomplete_workspace(self):
        cases = [
            ("missing_root_manifest", None, [], "failed to load"),
            ("invalid_toml", "[workspace\nmembers = [", [], "failed to load"),
            ("missing_workspace_members", "[workspace]\nresolver = '3'\n", [], "missing non-empty [workspace].members"),
            ("empty_workspace_members", "[workspace]\nmembers = []\n", [], "missing non-empty [workspace].members"),
            ("invalid_exclude_type", '[workspace]\nmembers = ["lib/a"]\nexclude = "lib/b"\n', [], "invalid [workspace].exclude"),
            (
                "missing_kvbm_host",
                '[workspace]\nmembers = ["lib/kvbm-logical", "lib/rcommu-lite"]\n',
                [("lib/kvbm-logical", "kvbm-logical"), ("lib/rcommu-lite", "rcommu-lite")],
                "missing required crates: kvbm-host",
            ),
            (
                "missing_kvbm_logical",
                '[workspace]\nmembers = ["lib/kvbm-host"]\n',
                [("lib/kvbm-host", "kvbm-host")],
                "missing required crates: kvbm-logical",
            ),
            (
                "absolute_member_path",
                '[workspace]\nmembers = ["/tmp/kvbm-host"]\n',
                [],
                "absolute workspace path not allowed",
            ),
        ]
        for label, root_toml, crates, expected_err in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for rel, name in crates:
                    write_crate(root, rel, name)
                if root_toml is not None:
                    (root / "Cargo.toml").write_text(root_toml, encoding="utf-8")
                res = self.run_plan(root)
                self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly succeeded: {res.stdout}")
                self.assertEqual(res.stdout.strip(), "")
                self.assertIn(expected_err, res.stderr)

        with self.subTest(case="invalid_member_toml"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_crate(root, "lib/kvbm-host", "kvbm-host")
            write_crate(root, "lib/kvbm-logical", "kvbm-logical")
            (root / "lib/broken").mkdir(parents=True)
            (root / "lib/broken/Cargo.toml").write_text("[package\nname =", encoding="utf-8")
            (root / "Cargo.toml").write_text(
                '[workspace]\nmembers = ["lib/*"]\n',
                encoding="utf-8",
            )
            res = self.run_plan(root)
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(res.stdout.strip(), "")
            self.assertIn("failed to load", res.stderr)

    def test_unknown_run_job_fails_closed(self):
        res = subprocess.run(
            ["/bin/bash", str(ENTRY), "run", "unknown"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("unknown job unknown", res.stderr)


if __name__ == "__main__":
    unittest.main()
