"""Bridge the tested SGLang commit's CPU workflow into ci-worker's matrix."""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import yaml

from plan import MAX_JOBS


WORKFLOWS = Path(".github/workflows")
CALLER = WORKFLOWS / "pr-test.yml"
STAGE = WORKFLOWS / "_pr-test-stage-cpu.yml"
COMPUTE_PARTITIONS = "scripts/ci/utils/compute_partitions.py"
EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")
RUN_TIMEOUT = "fromJson(inputs.run_timeout_minutes)"
PARTITION_SIZE = "fromJson(inputs.partitions)[inputs.self_name].size"

EXECUTED_STEP_KEYS = {"name", "id", "if", "run", "env", "timeout-minutes", "working-directory"}
# Each group corresponds to a row in the PR's upstream workflow differences.
# Identities are (name, id, uses); a missing uses denotes a shell step.
SKIPPED_BEFORE_RUN = {
    "公共 checkout 与工具安装": {
        ("Checkout code", None, "actions/checkout@v4"),
        ("Set up Python", None, "actions/setup-python@v5"),
        ("Install uv", None, "astral-sh/setup-uv@v5"),
    },
    "check-pr-test-health": {(None, None, "./.github/actions/check-pr-test-health")},
    "check-maintenance": {(None, None, "./.github/actions/check-maintenance")},
    # Skipped here: rust-cache is re-applied by unit.yml from the plan fields.
    "Rust 工件和缓存": {
        ("Download prebuilt Rust extensions", "rust_ext", "actions/download-artifact@v4"),
        (None, "rust_ext", "./.github/actions/download-rust-ext"),
        ("Rust cache (rust/ workspace)", None, "Swatinem/rust-cache@v2"),
    },
    "HF cache": {
        ("Cache HF hub", None, "actions/cache@v4"),
        ("Restore HF hub cache", None, "actions/cache/restore@v4"),
        ("Record restored HF cache size", "hf_cache_before", None),
    },
    "磁盘清理": {("Free disk space", None, None)},
    "实时分区模型": {("Fetch live partition model", None, None)},
}


def workflow(path):
    return yaml.safe_load(path.read_text())


def minutes(value):
    if not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise ValueError(f"expected a positive timeout in minutes, got {value!r}")
    return int(value)


def render(text, values):
    def substitute(match):
        key = match.group(1)
        if key not in values:
            raise ValueError(f"unsupported SGLang workflow expression {key!r}")
        return str(values[key])

    if not isinstance(text, (str, int, bool)):
        raise ValueError(f"SGLang workflow value must be str, int, or bool; got {type(text).__name__}")
    if isinstance(text, bool):
        return str(text).lower()
    return EXPRESSION.sub(substitute, str(text))


def cpu_suites():
    suites = {}
    for job in workflow(CALLER)["jobs"].values():
        if job.get("uses") != f"./{STAGE}":
            continue
        parameters = job["with"]
        matrix = job.get("strategy", {}).get("matrix", {})
        if matrix and set(matrix) != {"include"}:
            raise ValueError("SGLang CPU caller matrix must declare include rows")
        for row in matrix.get("include", [{}]):
            values = {f"matrix.{key}": value for key, value in row.items()}
            suite = render(parameters["self_name"], values)
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", suite) or suite in suites:
                raise ValueError(f"invalid or duplicate SGLang CPU suite {suite!r}")
            suites[suite] = minutes(render(parameters["run_timeout_minutes"], values))
    if not suites:
        raise ValueError("no PR CPU suites declared")
    return suites


def partitions():
    command = [sys.executable, "-I", COMPUTE_PARTITIONS]
    return json.loads(subprocess.check_output(
        [*command, "--pr-test-yml", str(CALLER), "--output-format", "json"],
        text=True,
    ))


def source_step(steps, name, field, pattern):
    steps = [
        step for step in steps
        if "run" in step and re.search(pattern, step.get(field, ""), re.M)
    ]
    if len(steps) != 1:
        raise ValueError(f"expected one SGLang CPU {name} step")
    step = steps[0]
    unexpected = set(step) - EXECUTED_STEP_KEYS
    if unexpected:
        raise ValueError(f"unsupported SGLang CPU {name} step keys: {', '.join(sorted(unexpected))}")
    return step


def run_step(stage):
    step = source_step(stage["steps"], "Run", "run", r"^\s*python3\s+run_suite\.py(?:\s|$)")
    source = step["run"].replace("\\\n", " ")
    command = next(line for line in source.splitlines()
                   if re.match(r"\s*python3\s+run_suite\.py(?:\s|$)", line))
    for argument, expression in (
        ("--suite", "inputs.self_name"),
        ("--auto-partition-id", "matrix.partition"),
        ("--auto-partition-size", PARTITION_SIZE),
    ):
        pattern = re.escape(argument) + r"\s+\$\{\{\s*" + re.escape(expression) + r"\s*\}\}"
        if not re.search(pattern, command):
            raise ValueError(f"SGLang CPU Run step does not wire {argument} to {expression}")
    if step.get("timeout-minutes", "").strip() != "${{ " + RUN_TIMEOUT + " }}":
        raise ValueError("SGLang CPU Run step must use the caller run_timeout_minutes")
    return step


def stage_steps(stage):
    test = run_step(stage)
    steps = stage["steps"]
    before_run = steps[:next(index for index, step in enumerate(steps) if step is test)]
    installs = (
        source_step(before_run, "protoc install", "name", r"^Install protoc\b"),
        source_step(before_run, "dependencies install", "name", r"^Install dependencies$"),
    )
    skipped = set().union(*SKIPPED_BEFORE_RUN.values())
    for step in before_run:
        if any(step is install for install in installs):
            continue
        identity = (step.get("name"), step.get("id"), step.get("uses"))
        if ("run" in step) == ("uses" in step) or identity not in skipped:
            raise ValueError(f"unrecognized SGLang CPU step before Run: {identity!r}")
    return installs, test


def rust_cache_config(stage):
    steps = [step for step in stage["steps"] if step.get("uses") == "Swatinem/rust-cache@v2"]
    if not steps:
        return None
    if len(steps) != 1:
        raise ValueError("expected at most one Swatinem/rust-cache@v2 step in the SGLang CPU stage")
    options = steps[0].get("with")
    if not isinstance(options, dict):
        raise ValueError("SGLang rust-cache step must declare workspaces and shared-key")
    workspace, key = options.get("workspaces"), options.get("shared-key")
    if not isinstance(workspace, str) or not isinstance(key, str):
        raise ValueError("SGLang rust-cache workspaces and shared-key must be strings")
    workspace, key = workspace.strip(), key.strip()
    if (not workspace or "${{" in workspace or "\\" in workspace
            or any(part in ("", ".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", part)
                   for part in workspace.split("/"))):
        raise ValueError(f"invalid SGLang rust-cache workspaces {workspace!r}")
    if "${{" in key or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", key):
        raise ValueError(f"invalid SGLang rust-cache shared-key {key!r}")
    return f"src/{workspace}", key


def plan(stage, suites):
    setup = [
        step["with"]["python-version"] for step in stage["steps"]
        if step.get("uses", "").startswith("actions/setup-python@")
    ]
    if len(setup) != 1 or not isinstance(setup[0], str) or EXPRESSION.search(setup[0]):
        raise ValueError("expected one literal Python version in the SGLang CPU stage")
    timeout = minutes(stage["timeout-minutes"])
    layout = partitions()
    cache, saved = rust_cache_config(stage), set()
    jobs = []
    for suite in suites:
        size, indices = layout[suite]["size"], layout[suite]["arr"]
        if type(size) is not int or size < 1:
            raise ValueError(f"invalid partition count for SGLang CPU suite {suite}")
        if len(jobs) + size > MAX_JOBS:
            raise ValueError(f"SGLang CPU plan exceeds MAX_JOBS={MAX_JOBS}")
        if indices != list(range(size)):
            raise ValueError(f"invalid partition indices for SGLang CPU suite {suite}")
        for index in indices:
            job = {"id": f"{suite}-p{index}", "python": setup[0], "timeout": timeout,
                   "sglang_partition_size": size}
            if cache:
                workspace, key = cache
                save = index == 0 and key not in saved
                if save:
                    saved.add(key)
                job.update(rust_cache=True, rust_workspace=workspace,
                           rust_cache_key=key, rust_cache_save=save)
            jobs.append(job)
    print(json.dumps({"version": 1, "jobs": jobs, "report": False}))


def public_expressions():
    # A SHA replay has no upstream change filters, PR bypass flags, or
    # downloaded Rust artifact. Resolve these source expressions accordingly.
    return {
        "github.workspace": str(Path.cwd()),
        "(fromJson(inputs.caller_inputs).skip_pr_test_health_check || "
        "fromJson(inputs.caller_inputs).test_parallel_dispatch || "
        "fromJson(inputs.caller_inputs).run_all_tests) && 'true' || 'false'": "false",
        "github.ref == 'refs/heads/main' && 'true' || 'false'": "false",
        "steps.rust_ext.outcome == 'success' && 'none' || ''": "",
        "steps.rust_ext.outcome != 'success'": "true",
        "steps.rust_ext.outputs.hit != 'true'": "true",
        "fromJson(inputs.check_changes).continue_on_error == 'true' && '--continue-on-error' || ''": "",
        "fromJson(inputs.check_changes).rust_workspace == 'true' && 'false' || 'true'": "true",
    }


def step_command(step, timeout, workflow_env, expressions, base_env=None):
    env = (os.environ if base_env is None else base_env) | {
        key: render(value, expressions)
        for key, value in (workflow_env | step.get("env", {})).items()
    }
    working_dir = render(step.get("working-directory", "."), expressions)
    return [
        "timeout", f"{timeout}m", "bash", "--noprofile", "--norc",
        "-eo", "pipefail", "-c", render(step["run"], expressions),
    ], env, working_dir


def _read_lines(path):
    if not path or not Path(path).is_file():
        return []
    return Path(path).read_text(encoding="utf-8").splitlines()


def _apply_github_step_files(env, env_file, env_offset, path_file, path_offset):
    new_paths = [line for line in _read_lines(path_file)[path_offset:] if line]
    if new_paths:
        current = env.get("PATH", "")
        env["PATH"] = os.pathsep.join(reversed(new_paths)) + (os.pathsep + current if current else "")
    lines = _read_lines(env_file)[env_offset:]
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if "<<" in line and ("=" not in line or line.index("<<") < line.index("=")):
            key, delim = line.split("<<", 1)
            body = []
            while i < len(lines) and lines[i] != delim:
                body.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            if key:
                env[key] = "\n".join(body)
        elif "=" in line:
            key, value = line.split("=", 1)
            if key:
                env[key] = value


def step_enabled(step, expressions):
    if "if" not in step:
        return True
    condition = step["if"].strip()
    if not EXPRESSION.fullmatch(condition):
        condition = "${{ " + condition + " }}"
    enabled = render(condition, expressions)
    if enabled not in {"true", "false"}:
        raise ValueError(f"invalid SGLang step condition {condition!r}")
    return enabled == "true"


def setup(steps, workflow_env):
    expressions = public_expressions()
    base_env = dict(os.environ)
    env_file = base_env.get("GITHUB_ENV")
    path_file = base_env.get("GITHUB_PATH")
    for step in steps:
        if step_enabled(step, expressions):
            env_offset = len(_read_lines(env_file))
            path_offset = len(_read_lines(path_file))
            command, env, cwd = step_command(
                step, minutes(step["timeout-minutes"]), workflow_env, expressions, base_env
            )
            subprocess.run(command, env=env, cwd=cwd, check=True)
            _apply_github_step_files(base_env, env_file, env_offset, path_file, path_offset)


def run(suites, step, ident, workflow_env):
    suite, _, suffix = ident.rpartition("-p")
    if suite not in suites or not suffix.isdecimal():
        raise ValueError(f"invalid SGLang partition job {ident!r}")
    index = int(suffix)
    size = int(os.environ["CI_SGLANG_PARTITION_SIZE"])
    if not 0 <= index < size <= MAX_JOBS:
        raise ValueError(f"invalid index {index} for SGLang partition size {size}")
    expressions = public_expressions() | {
        "inputs.self_name": shlex.quote(suite),
        "matrix.partition": index,
        PARTITION_SIZE: size,
    }
    if not step_enabled(step, expressions):
        raise ValueError("SGLang CPU Run condition skipped the test suite")
    command, env, cwd = step_command(step, suites[suite], workflow_env, expressions)
    os.chdir(cwd)
    os.execvpe(command[0], command, env)


def main():
    source = workflow(STAGE)
    stage = source["jobs"]["run"]
    workflow_env = source.get("env", {}) | stage.get("env", {})
    mode = sys.argv[1]
    installs, step = stage_steps(stage)
    if mode == "setup":
        setup(installs, workflow_env)
        return
    suites = cpu_suites()
    if mode == "plan":
        plan(stage, suites)
    else:
        run(suites, step, sys.argv[2], workflow_env)


if __name__ == "__main__":
    main()
