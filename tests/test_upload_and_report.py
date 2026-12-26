import gzip
import json

import pytest
from conftest import MARKER, REPORT, TOOL

import upload_and_report


@pytest.fixture
def work(runner, monkeypatch):
    directory = runner.root / "work"
    directory.mkdir()
    monkeypatch.setenv("WORK_DIR", str(directory))

    def write(**changes):
        state = {
            "config_path": "mcph.yaml", "skip": None, "doctor_exit": 0, "names": {}, "failures": [],
            "event": {"name": "pull_request", "head_sha": "b" * 40, "pr_number": 7},
        } | changes
        (directory / "state.json").write_text(json.dumps(state))
        (directory / "payload.json.gz").write_bytes(gzip.compress(b'{"schema_version": 1}'))

    write()
    return write


def test_reports_a_pull_request(runner, work, fake):
    assert upload_and_report.main() == 1
    assert runner.outputs() == {"status": "fail", "breaking-changes": "1"}
    [post] = fake.of("POST", "/v1/analyze")
    assert post["headers"]["Authorization"] == "Bearer oidc-jwt"
    assert "audience=https%3A%2F%2Fapi.mcph.cloud" in fake.of("GET", "/oidc")[0]["path"]
    [comment] = fake.of("POST", "/repos/acme/orders/issues/7/comments")
    assert comment["body"]["body"] == REPORT["comment_markdown"]
    [check] = fake.of("POST", "/repos/acme/orders/check-runs")
    assert check["body"]["head_sha"] == "b" * 40 and check["body"]["conclusion"] == "failure"


def test_updates_only_its_own_comment(work, fake):
    fake.comments = [
        {"id": 1, "body": MARKER, "user": {"type": "User"}},
        {"id": 2, "body": f"{MARKER}\nold", "user": {"type": "Bot"}},
    ]
    upload_and_report.main()
    assert [r["path"] for r in fake.of("PATCH", "/")] == ["/repos/acme/orders/issues/comments/2"]
    assert not fake.of("POST", "/repos/acme/orders/issues")


def test_names_are_resolved_for_github_only(runner, work, fake):
    work(names={TOOL: "get_order"}, failures=["`get_order`: arguments do not match schema"])
    upload_and_report.main()
    body = fake.of("POST", "/repos/acme/orders/issues")[0]["body"]["body"]
    assert "changed `get_order`" in body and "**Trace failures**" in body
    assert "get_order" not in (runner.root / "summary").read_text()
    assert "get_order" not in json.dumps(fake.of("POST", "/v1/analyze")[0]["body"])


def test_names_cannot_break_the_table():
    assert upload_and_report.localize(f"`{TOOL}`", {TOOL: "a`|<b>\n"}, []) == "`a   b  `"


def test_fail_on_breaking_off(work, monkeypatch):
    monkeypatch.setenv("INPUT_FAIL_ON_BREAKING", "false")
    assert upload_and_report.main() == 0


@pytest.mark.parametrize("answer", [(503, {}), (429, {}), (200, ["not a report"])])
def test_unavailable_backend_does_not_fail(runner, work, fake, answer):
    fake.api = answer
    assert upload_and_report.main() == 0
    assert runner.outputs()["status"] == "diff_unavailable"
    assert not fake.of("POST", "/repos")


def test_unreachable_backend_does_not_fail(runner, work, monkeypatch):
    monkeypatch.setenv("INPUT_API_URL", "http://127.0.0.1:1/v1/analyze")
    assert upload_and_report.main() == 0
    assert runner.outputs()["status"] == "diff_unavailable"


def test_rejected_request_fails(work, fake, capsys):
    fake.api = (400, {"message": "/modules: different key_id"})
    assert upload_and_report.main() == 1
    assert "different key_id" in capsys.readouterr().out


def test_redirect_is_not_followed(work, fake, monkeypatch):
    monkeypatch.setenv("INPUT_API_URL", f"{fake.url}/redirect")
    assert upload_and_report.main() == 1
    assert not fake.of("POST", "/v1/analyze") and not fake.of("GET", "/v1/analyze")


def test_token_is_not_sent_over_http(work, fake, monkeypatch):
    monkeypatch.setenv("INPUT_API_URL", "http://example.com/v1/analyze")
    assert upload_and_report.main() == 1
    assert fake.requests == []


def test_missing_permission_to_mint_a_token(work, monkeypatch, capsys):
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_URL")
    assert upload_and_report.main() == 1
    assert "id-token: write" in capsys.readouterr().out


def test_quota_exhausted_posts_the_comment_and_passes(runner, work, fake):
    fake.api = (200, REPORT | {"status": "quota_exhausted", "breaking_changes": 0})
    assert upload_and_report.main() == 0
    assert fake.of("POST", "/repos/acme/orders/issues")


def test_github_refusal_is_a_warning(work, fake, capsys):
    fake.github_status = 403
    fake.api = (200, REPORT | {"status": "pass", "breaking_changes": 0})
    assert upload_and_report.main() == 0
    assert "pull-requests: write" in capsys.readouterr().out


def test_push_stores_the_baseline(runner, work, fake):
    fake.api = (200, {"status": "pass", "mode": "baseline_updated", "breaking_changes": 0})
    assert upload_and_report.main() == 0
    assert not fake.of("POST", "/repos")


@pytest.mark.parametrize("api_status", [200, 503])
def test_strict_doctor_failure_is_kept(work, fake, monkeypatch, api_status):
    monkeypatch.setenv("INPUT_DOCTOR_STRICT", "true")
    fake.api = (api_status, REPORT | {"status": "pass", "breaking_changes": 0})
    work(doctor_exit=1)
    assert upload_and_report.main() == 1
    assert fake.of("POST", "/v1/analyze")


@pytest.mark.parametrize("skip", ["skipped_fork", "skipped_upload"])
def test_skipped(runner, work, fake, skip):
    work(skip=skip)
    assert upload_and_report.main() == 0
    assert runner.outputs() == {"status": skip, "breaking-changes": "0"}
    assert fake.requests == []
