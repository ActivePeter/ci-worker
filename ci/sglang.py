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
    help_text = subprocess.check_output([*command, "--help"], text=True)
    if "--output-format" in help_text:
        flag = "--output-format"
    elif re.search(r"(?<!\S)--format(?:[\s=,{]|$)", help_text):
        flag = "--format"
    else:
        raise ValueError("SGLang compute_partitions.py has no supported JSON output option")
    return json.loads(subprocess.check_output(
        [*command, "--pr-test-yml", str(CALLER), flag, "json"],
        text=True,
    ))


def run_step(stage):
    steps = [
        step for step in stage["steps"]
        if re.search(r"(?m)^\s*python3\s+run_suite\.py(?:\s|$)", step.get("run", ""))
    ]
    if len(steps) != 1:
        raise ValueError("expected one SGLang CPU Run step invoking run_suite.py")
    step = steps[0]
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


def plan(stage, suites):
    setup = [
        step["with"]["python-version"] for step in stage["steps"]
        if step.get("uses", "").startswith("actions/setup-python@")
    ]
    if len(setup) != 1 or not isinstance(setup[0], str) or EXPRESSION.search(setup[0]):
        raise ValueError("expected one literal Python version in the SGLang CPU stage")
    timeout = minutes(stage["timeout-minutes"])
    layout = partitions()
    jobs = []
    for suite in suites:
        size, indices = layout[suite]["size"], layout[suite]["arr"]
        if type(size) is not int or size < 1:
            raise ValueError(f"invalid partition count for SGLang CPU suite {suite}")
        if len(jobs) + size > MAX_JOBS:
            raise ValueError(f"SGLang CPU plan exceeds MAX_JOBS={MAX_JOBS}")
        if indices != list(range(size)):
            raise ValueError(f"invalid partition indices for SGLang CPU suite {suite}")
        jobs.extend(
            {"id": f"{suite}-p{index}", "python": setup[0], "timeout": timeout,
             "sglang_partition_size": size}
            for index in indices
        )
    print(json.dumps({"version": 1, "jobs": jobs, "report": False}))


def run(suites, step, ident):
    suite, _, suffix = ident.rpartition("-p")
    if suite not in suites or not suffix.isdecimal():
        raise ValueError(f"invalid SGLang partition job {ident!r}")
    index = int(suffix)
    size = int(os.environ["CI_SGLANG_PARTITION_SIZE"])
    if not 0 <= index < size <= MAX_JOBS:
        raise ValueError(f"invalid index {index} for SGLang partition size {size}")
    # Public runs use the upstream PR defaults. The worker has no caller
    # change-detection outputs for a manually selected SHA.
    expressions = {
        "inputs.self_name": shlex.quote(suite),
        "matrix.partition": index,
        PARTITION_SIZE: size,
        "fromJson(inputs.check_changes).continue_on_error == 'true' && '--continue-on-error' || ''": "",
        "fromJson(inputs.check_changes).rust_workspace == 'true' && 'false' || 'true'": "true",
    }
    env = os.environ | {
        key: render(value, expressions) for key, value in step.get("env", {}).items()
    }
    command = render(step["run"], expressions)
    os.execvpe("timeout", [
        "timeout", f"{suites[suite]}m", "bash", "--noprofile", "--norc",
        "-eo", "pipefail", "-c", command,
    ], env)


def main():
    stage = workflow(STAGE)["jobs"]["run"]
    suites = cpu_suites()
    step = run_step(stage)
    if sys.argv[1] == "plan":
        plan(stage, suites)
    else:
        run(suites, step, sys.argv[2])


if __name__ == "__main__":
    main()
