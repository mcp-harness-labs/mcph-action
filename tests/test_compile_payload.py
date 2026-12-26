import gzip
import json
from pathlib import Path

import pytest

import compile_payload

TOOL = "b" * 64


def compile_in(runner):
    exit_code = compile_payload.main()
    work = Path(runner.outputs()["work-dir"])
    state = work / "state.json"
    payload = work / "payload.json.gz"
    return (
        exit_code,
        json.loads(state.read_text()) if state.exists() else None,
        json.loads(gzip.decompress(payload.read_bytes())) if payload.exists() else None,
        work,
    )


def test_payload_of_a_pull_request(runner):
    exit_code, state, payload, work = compile_in(runner)
    assert exit_code == 0
    assert payload["config_path"] == "mcph.yaml"
    assert payload["event"] == {"name": "pull_request", "head_sha": "b" * 40, "pr_number": 7}
    assert set(payload["modules"]) == {"doctor", "inspect"}
    assert state["names"] == {} and state["failures"] == []
    assert not list(work.glob("lookup-*"))
    assert str(runner.root) not in json.dumps(payload)


def test_push_has_no_pull_request_number(runner, monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    assert compile_in(runner)[2]["event"] == {"name": "push", "head_sha": "a" * 40}


def test_every_command_that_is_uploaded_is_redacted(runner, monkeypatch):
    monkeypatch.setenv("INPUT_RUN_EVALS", "true")
    monkeypatch.setenv("MOCK_SCENARIO", '{"suites": true}')
    _, _, payload, _ = compile_in(runner)
    assert set(payload["modules"]) == {"doctor", "inspect", "eval", "eval_estimate"}
    for command in runner.commands():
        redacted = command["args"][:2] != ["eval", "run"]
        assert ("--redact" in command["args"]) == redacted
        # Only redacting commands get the key, which mcph removes before it starts a server.
        assert ("MCPH_REDACTION_KEY" in command["env"]) == redacted
        assert not [name for name in command["env"] if name.startswith(("ACTIONS_", "INPUT_", "GITHUB_TOKEN"))]


def test_eval_output_is_not_logged(runner, monkeypatch, capfd):
    monkeypatch.setenv("INPUT_RUN_EVALS", "true")
    compile_in(runner)
    assert "private" not in capfd.readouterr().out


@pytest.mark.parametrize("servers, target", [(1, "orders"), (2, "gateway")])
def test_inspect_target(runner, monkeypatch, servers, target):
    monkeypatch.setenv("MOCK_SCENARIO", json.dumps({"servers": servers}))
    compile_in(runner)
    assert [c["args"][2] for c in runner.commands() if c["args"][:2] == ["server", "inspect"]] == [target]


def test_traces_send_counts_and_keep_reasons_local(runner, monkeypatch):
    Path("run.jsonl").write_text(json.dumps({"method": "tools/call", "seq": 6, "payload": {"params": {"name": "get_order"}}}))
    monkeypatch.setenv("INPUT_TRACE_GLOB", "*.jsonl")
    monkeypatch.setenv("INPUT_RESOLVE_NAMES", "true")
    _, state, payload, _ = compile_in(runner)
    assert payload["modules"]["traces"]["data"] == {"files_checked": 1, "files_passed": 0, "files_failed": 1}
    assert state["failures"] == ["`get_order`: arguments do not match schema"]
    assert "secret-value" not in json.dumps([state, payload])
    assert state["names"][TOOL] == "get_order"


@pytest.mark.parametrize("setting, value, skip", [("INPUT_UPLOAD", "false", "skipped_upload"), (None, None, "skipped_fork")])
def test_skipped_upload_runs_locally_without_a_key(runner, monkeypatch, setting, value, skip):
    if setting:
        monkeypatch.setenv(setting, value)
    else:
        runner.set_pull_request_head("someone/orders")
    monkeypatch.delenv("MCPH_REDACTION_KEY")
    exit_code, state, payload, _ = compile_in(runner)
    assert exit_code == 0 and state["skip"] == skip and payload is None
    assert [c["args"] for c in runner.commands()] == [["doctor", "run"]]


def test_missing_key_stops_before_mcph_runs(runner, monkeypatch, capsys):
    monkeypatch.delenv("MCPH_REDACTION_KEY")
    assert compile_in(runner)[0] == 1
    assert "MCPH_REDACTION_KEY" in capsys.readouterr().out
    assert runner.commands() == []


def test_broken_config_keeps_doctor_exit_code(runner, monkeypatch):
    monkeypatch.setenv("MOCK_SCENARIO", '{"doctor_broken": true}')
    exit_code, state, payload, _ = compile_in(runner)
    assert exit_code == 2 and state is None and payload is None


@pytest.mark.parametrize("value", ["../mcph.yaml", "/etc/hosts", "missing.yaml", ".hidden.yaml"])
def test_config_outside_the_rules(runner, value):
    with pytest.raises(compile_payload.ActionError):
        compile_payload.config_path(value)


def test_config_path_is_normalized(runner):
    assert compile_payload.config_path("./mcph.yaml") == "mcph.yaml"
    assert compile_payload.config_path(str(Path("mcph.yaml").resolve())) == "mcph.yaml"
