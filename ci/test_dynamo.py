"""Verify dynamo legacy default plans rcommu strictly from Cargo workspace members."""
import json
import os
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

    def assert_plan_fails(self, root: Path, expected_err: str, label: str) -> None:
        res = self.run_plan(root)
        self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly succeeded: {res.stdout}")
        self.assertEqual(res.stdout, "", f"{label} wrote unexpected stdout: {res.stdout!r}")
        self.assertIn(expected_err, res.stderr, f"{label} stderr={res.stderr!r}")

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
            self.assertIsNone(plan.normalize_shared(raw))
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
            self.assertIsNone(plan.normalize_shared(raw))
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
            # Virtual / non-crate directory and plain file matched by glob must be ignored.
            write_crate(root, "lib/docs", None)
            (root / "lib/README.md").write_text("docs\n", encoding="utf-8")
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
            raw = json.loads(included.stdout)
            jobs, _ = plan.normalize(raw)
            self.assertIsNone(plan.normalize_shared(raw))
            self.assertEqual([j["id"] for j in jobs], ["rcommu", *EXPECTED_BASE_JOBS])

            # With exact exclude: lib/rcommu-lite excluded -> 4 jobs.
            (root / "Cargo.toml").write_text(
                '[workspace]\nmembers = ["lib/*"]\nexclude = ["lib/rcommu-lite"]\n',
                encoding="utf-8",
            )
            excluded = self.run_plan(root)
            self.assertEqual(excluded.returncode, 0, excluded.stderr)
            raw = json.loads(excluded.stdout)
            jobs, _ = plan.normalize(raw)
            self.assertIsNone(plan.normalize_shared(raw))
            self.assertEqual([j["id"] for j in jobs], EXPECTED_BASE_JOBS)

            # Cargo 1.96.1 never glob-expands [workspace].exclude: literal wildcard
            # entries do not match lib/rcommu-lite (still 5 jobs) and invalid-glob
            # syntax like lib/**foo is accepted as a literal path (rc==0).
            for exclude_pat in ("lib/rcommu-*", "lib/**foo"):
                with self.subTest(exclude_literal=exclude_pat):
                    (root / "Cargo.toml").write_text(
                        f'[workspace]\nmembers = ["lib/*"]\nexclude = ["{exclude_pat}"]\n',
                        encoding="utf-8",
                    )
                    literal_res = self.run_plan(root)
                    self.assertEqual(literal_res.returncode, 0, literal_res.stderr)
                    raw = json.loads(literal_res.stdout)
                    jobs, _ = plan.normalize(raw)
                    self.assertIsNone(plan.normalize_shared(raw))
                    self.assertEqual([j["id"] for j in jobs], ["rcommu", *EXPECTED_BASE_JOBS])

        # Parent-directory exclude suppresses nested glob members.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_crate(root, "lib/kvbm-host", "kvbm-host")
            write_crate(root, "lib/kvbm-logical", "kvbm-logical")
            write_crate(root, "lib/legacy/rcommu-lite", "rcommu-lite")
            (root / "Cargo.toml").write_text(
                '[workspace]\n'
                'members = ["lib/kvbm-host", "lib/kvbm-logical", "lib/legacy/*"]\n'
                'exclude = ["lib/legacy"]\n',
                encoding="utf-8",
            )
            res = self.run_plan(root)
            self.assertEqual(res.returncode, 0, res.stderr)
            raw = json.loads(res.stdout)
            jobs, _ = plan.normalize(raw)
            self.assertIsNone(plan.normalize_shared(raw))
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
            raw = json.loads(res.stdout)
            jobs, _ = plan.normalize(raw)
            self.assertIsNone(plan.normalize_shared(raw))
            self.assertEqual([j["id"] for j in jobs], ["rcommu", *EXPECTED_BASE_JOBS])

    def test_explicit_members_override_exclude_and_glob_exclude_edge_cases(self):
        # Match Cargo 1.96.1 semantics: explicit members take precedence over exclude.
        override_cases = [
            (
                "exact_exclude",
                [("lib/kvbm-host", "kvbm-host"), ("lib/kvbm-logical", "kvbm-logical"), ("lib/rcommu-lite", "rcommu-lite")],
                '[workspace]\nmembers = ["lib/kvbm-host", "lib/kvbm-logical", "lib/rcommu-lite"]\nexclude = ["lib/rcommu-lite"]\n',
            ),
            (
                "parent_dir_exclude",
                [("lib/kvbm-host", "kvbm-host"), ("lib/kvbm-logical", "kvbm-logical"), ("lib/sub/rcommu-lite", "rcommu-lite")],
                '[workspace]\nmembers = ["lib/kvbm-host", "lib/kvbm-logical", "lib/sub/rcommu-lite"]\nexclude = ["lib/sub"]\n',
            ),
            (
                "glob_exclude",
                [("lib/kvbm-host", "kvbm-host"), ("lib/kvbm-logical", "kvbm-logical"), ("lib/rcommu-lite", "rcommu-lite")],
                '[workspace]\nmembers = ["lib/kvbm-host", "lib/kvbm-logical", "lib/rcommu-lite"]\nexclude = ["lib/*"]\n',
            ),
            (
                "glob_plus_explicit_override",
                [("lib/kvbm-host", "kvbm-host"), ("lib/kvbm-logical", "kvbm-logical"), ("lib/rcommu-lite", "rcommu-lite")],
                '[workspace]\nmembers = ["lib/*", "lib/rcommu-lite"]\nexclude = ["lib/rcommu-lite"]\n',
            ),
        ]
        for label, crates, root_toml in override_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for rel, name in crates:
                    write_crate(root, rel, name)
                (root / "Cargo.toml").write_text(root_toml, encoding="utf-8")
                res = self.run_plan(root)
                self.assertEqual(res.returncode, 0, f"{label}: {res.stderr}")
                raw = json.loads(res.stdout)
                jobs, report = plan.normalize(raw)
                self.assertIsNone(plan.normalize_shared(raw))
                self.assertFalse(report)
                self.assertEqual([j["id"] for j in jobs], ["rcommu", *EXPECTED_BASE_JOBS])

        # Glob matched paths that are all filtered out by exclude -> rc==0, 4 jobs (no rcommu).
        with self.subTest(case="glob_all_filtered_by_exclude"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_crate(root, "lib/kvbm-host", "kvbm-host")
            write_crate(root, "lib/kvbm-logical", "kvbm-logical")
            write_crate(root, "lib/rcommu-lite", "rcommu-lite")
            (root / "Cargo.toml").write_text(
                '[workspace]\n'
                'members = ["lib/kvbm-host", "lib/kvbm-logical", "lib/rcommu-*"]\n'
                'exclude = ["lib/rcommu-lite"]\n',
                encoding="utf-8",
            )
            res = self.run_plan(root)
            self.assertEqual(res.returncode, 0, res.stderr)
            raw = json.loads(res.stdout)
            jobs, report = plan.normalize(raw)
            self.assertIsNone(plan.normalize_shared(raw))
            self.assertFalse(report)
            self.assertEqual([j["id"] for j in jobs], EXPECTED_BASE_JOBS)

        # Unmatched exclude path and glob are permitted (matching Cargo).
        with self.subTest(case="unmatched_exclude_path_and_glob"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_crate(root, "lib/kvbm-host", "kvbm-host")
            write_crate(root, "lib/kvbm-logical", "kvbm-logical")
            (root / "Cargo.toml").write_text(
                '[workspace]\n'
                'members = ["lib/kvbm-host", "lib/kvbm-logical"]\n'
                'exclude = ["lib/missing", "lib/missing-*"]\n',
                encoding="utf-8",
            )
            res = self.run_plan(root)
            self.assertEqual(res.returncode, 0, res.stderr)
            raw = json.loads(res.stdout)
            jobs, report = plan.normalize(raw)
            self.assertIsNone(plan.normalize_shared(raw))
            self.assertFalse(report)
            self.assertEqual([j["id"] for j in jobs], EXPECTED_BASE_JOBS)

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
                "workspace path not allowed",
            ),
            (
                "traversal_explicit_member",
                '[workspace]\nmembers = ["lib/kvbm-host", "lib/kvbm-logical", "../outside/rcommu-lite"]\n',
                [("lib/kvbm-host", "kvbm-host"), ("lib/kvbm-logical", "kvbm-logical")],
                "workspace path not allowed",
            ),
            (
                "traversal_glob_member",
                '[workspace]\nmembers = ["lib/kvbm-host", "lib/kvbm-logical", "../outside/*"]\n',
                [("lib/kvbm-host", "kvbm-host"), ("lib/kvbm-logical", "kvbm-logical")],
                "workspace path not allowed",
            ),
            (
                "traversal_exclude_path",
                '[workspace]\nmembers = ["lib/kvbm-host", "lib/kvbm-logical"]\nexclude = ["../outside"]\n',
                [("lib/kvbm-host", "kvbm-host"), ("lib/kvbm-logical", "kvbm-logical")],
                "workspace path not allowed",
            ),
            (
                "explicit_member_missing_dir",
                '[workspace]\nmembers = ["lib/kvbm-host", "lib/kvbm-logical", "lib/missing"]\n',
                [("lib/kvbm-host", "kvbm-host"), ("lib/kvbm-logical", "kvbm-logical")],
                "explicit member missing Cargo.toml",
            ),
            (
                "explicit_member_missing_manifest",
                '[workspace]\nmembers = ["lib/kvbm-host", "lib/kvbm-logical", "lib/empty-dir"]\n',
                [("lib/kvbm-host", "kvbm-host"), ("lib/kvbm-logical", "kvbm-logical"), ("lib/empty-dir", None)],
                "explicit member missing Cargo.toml",
            ),
            (
                "unmatched_glob_member",
                '[workspace]\nmembers = ["lib/kvbm-host", "lib/kvbm-logical", "lib/nonexistent-*"]\n',
                [("lib/kvbm-host", "kvbm-host"), ("lib/kvbm-logical", "kvbm-logical")],
                "workspace member pattern matched nothing",
            ),
            (
                "invalid_glob_pattern",
                '[workspace]\nmembers = ["lib/kvbm-host", "lib/kvbm-logical", "lib/**foo"]\n',
                [("lib/kvbm-host", "kvbm-host"), ("lib/kvbm-logical", "kvbm-logical")],
                "dynamo plan: invalid workspace pattern",
            ),
        ]
        for label, root_toml, crates, expected_err in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for rel, name in crates:
                    write_crate(root, rel, name)
                if root_toml is not None:
                    (root / "Cargo.toml").write_text(root_toml, encoding="utf-8")
                self.assert_plan_fails(root, expected_err, label)

        invalid_package_cases = [
            ("invalid_member_toml", "[package\nname =", "failed to load"),
            ("package_missing_name", '[package]\nversion = "0.1.0"\n', "invalid [package].name"),
            ("package_empty_name", '[package]\nname = ""\n', "invalid [package].name"),
            ("package_non_string_name", "[package]\nname = 123\n", "invalid [package].name"),
            ("package_not_table", 'package = "bad"\n', "invalid [package].name"),
        ]
        for label, crate_toml_text, expected_err in invalid_package_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                write_crate(root, "lib/kvbm-host", "kvbm-host")
                write_crate(root, "lib/kvbm-logical", "kvbm-logical")
                (root / "lib/broken").mkdir(parents=True)
                (root / "lib/broken/Cargo.toml").write_text(crate_toml_text, encoding="utf-8")
                (root / "Cargo.toml").write_text('[workspace]\nmembers = ["lib/*"]\n', encoding="utf-8")
                self.assert_plan_fails(root, expected_err, label)

        explicit_missing_pkg_cases = [
            ("explicit_member_empty_manifest", ""),
            ("explicit_member_virtual_manifest", "[workspace]\nmembers = []\n"),
        ]
        for label, crate_toml_text in explicit_missing_pkg_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                write_crate(root, "lib/kvbm-host", "kvbm-host")
                write_crate(root, "lib/kvbm-logical", "kvbm-logical")
                (root / "lib/no-pkg").mkdir(parents=True)
                (root / "lib/no-pkg/Cargo.toml").write_text(crate_toml_text, encoding="utf-8")
                (root / "Cargo.toml").write_text(
                    '[workspace]\nmembers = ["lib/kvbm-host", "lib/kvbm-logical", "lib/no-pkg"]\n',
                    encoding="utf-8",
                )
                self.assert_plan_fails(root, "invalid [package].name", label)

    def test_fail_closed_on_symlink_escapes_and_loops(self):
        with self.subTest(case="dir_symlink_escape_explicit_and_glob"), tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside"
            root = base / "repo"
            write_crate(outside, "rcommu-lite", "rcommu-lite")
            write_crate(root, "lib/kvbm-host", "kvbm-host")
            write_crate(root, "lib/kvbm-logical", "kvbm-logical")
            os.symlink(outside / "rcommu-lite", root / "lib/rcommu-link")
            for members_toml in ('["lib/kvbm-host", "lib/kvbm-logical", "lib/rcommu-link"]', '["lib/*"]'):
                (root / "Cargo.toml").write_text(f"[workspace]\nmembers = {members_toml}\n", encoding="utf-8")
                self.assert_plan_fails(root, "path escapes workspace root", f"dir_symlink:{members_toml}")

        with self.subTest(case="cargo_toml_symlink_escape"), tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside"
            root = base / "repo"
            write_crate(outside, "rcommu-lite", "rcommu-lite")
            write_crate(root, "lib/kvbm-host", "kvbm-host")
            write_crate(root, "lib/kvbm-logical", "kvbm-logical")
            (root / "lib/linked-toml").mkdir(parents=True)
            os.symlink(outside / "rcommu-lite/Cargo.toml", root / "lib/linked-toml/Cargo.toml")
            (root / "Cargo.toml").write_text('[workspace]\nmembers = ["lib/*"]\n', encoding="utf-8")
            self.assert_plan_fails(root, "path escapes workspace root", "cargo_toml_symlink_escape")

        with self.subTest(case="root_cargo_toml_symlink_escape"), tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside"
            outside.mkdir()
            (outside / "Cargo.toml").write_text('[workspace]\nmembers = ["lib/a"]\n', encoding="utf-8")
            root = base / "repo"
            root.mkdir()
            os.symlink(outside / "Cargo.toml", root / "Cargo.toml")
            self.assert_plan_fails(root, "path escapes workspace root", "root_cargo_toml_symlink_escape")

        with self.subTest(case="dir_symlink_loop"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_crate(root, "lib/kvbm-host", "kvbm-host")
            write_crate(root, "lib/kvbm-logical", "kvbm-logical")
            os.symlink(root / "lib/loop-b", root / "lib/loop-a")
            os.symlink(root / "lib/loop-a", root / "lib/loop-b")
            (root / "Cargo.toml").write_text('[workspace]\nmembers = ["lib/*"]\n', encoding="utf-8")
            self.assert_plan_fails(root, "failed to resolve", "dir_symlink_loop")

        with self.subTest(case="cargo_toml_symlink_loop"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_crate(root, "lib/kvbm-host", "kvbm-host")
            write_crate(root, "lib/kvbm-logical", "kvbm-logical")
            (root / "lib/toml-loop").mkdir(parents=True)
            os.symlink(root / "lib/toml-loop/Cargo.toml", root / "lib/toml-loop/Cargo.toml")
            (root / "Cargo.toml").write_text('[workspace]\nmembers = ["lib/*"]\n', encoding="utf-8")
            self.assert_plan_fails(root, "failed to resolve", "cargo_toml_symlink_loop")

    def test_unknown_and_missing_args_fail_closed(self):
        for args, expected in (
            (["run", "unknown"], "unknown job unknown"),
            (["run"], "unknown job"),
            ([], "usage:"),
        ):
            with self.subTest(args=args):
                res = subprocess.run(
                    ["/bin/bash", str(ENTRY), *args],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(res.returncode, 2)
                self.assertEqual(res.stdout, "")
                self.assertIn(expected, res.stderr)


if __name__ == "__main__":
    unittest.main()
