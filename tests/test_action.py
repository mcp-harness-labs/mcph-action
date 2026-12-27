"""Runs the steps of action.yml as a runner would, with the mock mcph and the local server."""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parent.parent
ACTION = yaml.safe_load((ROOT / "action.yml").read_text())


def run_action(runner, **inputs):
    assert not set(inputs) - set(ACTION["inputs"])
    values = {name: spec["default"] for name, spec in ACTION["inputs"].items()} | inputs
    steps: dict[str, dict] = {}

    def evaluate(text):
        def value(found):
            expression = found[1]
            if expression.startswith("inputs."):
                return values[expression.removeprefix("inputs.")]
            if step := re.fullmatch(r"steps\.(\w+)\.outputs\.([\w-]+)", expression):
                return steps.get(step[1], {}).get(step[2], "")
            return {"github.action_path": str(ROOT), "github.token": "github-token"}[expression]

        return re.sub(r"\$\{\{ (.+?) \}\}", value, text)

    failed = False
    for index, step in enumerate(ACTION["runs"]["steps"]):
        condition = step.get("if", "")
        linking = bool(values["link-members"] or values["member-of"])
        if condition.startswith("${{ always()"):  # The cleanup: it holds once there is a directory.
            if not steps.get("collect", {}).get("work-dir"):
                continue
        elif failed or (condition and linking == ("== ''" in condition)):
            continue
        output = runner.root / f"step-{index}"
        output.write_text("")
        env = os.environ | {name: evaluate(value) for name, value in step["env"].items()} | {"GITHUB_OUTPUT": str(output)}
        result = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]], env=env)
        steps[step.get("id", str(index))] = dict(line.split("=", 1) for line in output.read_text().splitlines())
        failed = failed or result.returncode != 0
    outputs = {name: evaluate(spec["value"]) for name, spec in ACTION["outputs"].items()}
    return failed, outputs, steps


def test_pull_request(runner, fake):
    failed, outputs, steps = run_action(runner, **{"api-url": f"{fake.url}/v1/analyze", "resolve-names": "true"})
    assert failed and outputs == {"status": "fail", "breaking-changes": "1"}
    assert fake.of("POST", "/repos/acme/orders/issues/7/comments") and fake.of("POST", "/repos/acme/orders/check-runs")
    assert not Path(steps["collect"]["work-dir"]).exists()


def test_without_upload(runner, fake):
    failed, outputs, _ = run_action(runner, upload="false")
    assert not failed and outputs == {"status": "skipped_upload", "breaking-changes": "0"}
    assert fake.requests == []


def test_linking_runs_no_checks(runner, fake):
    fake.users, fake.link = {"acme": 1}, (200, {"member_of": "1", "status": "linked"})
    failed, _, _ = run_action(runner, **{"api-url": f"{fake.url}/v1/analyze", "member-of": "acme"})
    assert not failed and fake.of("POST", "/v1/link")
    assert runner.commands() == [] and not fake.of("POST", "/v1/analyze")


@pytest.mark.parametrize("name", ["eval-args", "trace-glob"])
def test_inputs_are_not_shell_code(runner, fake, name):
    run_action(runner, upload="false", **{name: "$(touch pwned)", "run-evals": "true"})
    assert not Path("pwned").exists()
