"""Uploads the payload with a GitHub OIDC token and posts the returned report on the pull request."""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from common import error, flag, notice, set_output, warning

AUDIENCE = "https://api.mcph.cloud"
TRACE_FAILURES_MARKER = "<!-- mcph:trace-failures -->"
MAX_BODY = 65536
MAX_COMMENT_PAGES = 20


class Unavailable(Exception):
    """The comparison could not be made, through no fault of the pull request."""


class Rejected(Exception):
    """The request is wrong and would fail again."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would send the token along to wherever a redirect points."""

    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def request(url: str, headers: dict, data: bytes | None = None, method: str | None = None) -> object:
    headers = {"User-Agent": "mcph-action", **headers}
    with OPENER.open(urllib.request.Request(url, data=data, headers=headers, method=method), timeout=60) as response:
        return json.loads(response.read())


def oidc_token() -> str:
    url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    bearer = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not url or not bearer:
        raise Rejected("no OIDC token: give the job `permissions: id-token: write`")
    try:
        url = f"{url}&audience={urllib.parse.quote(AUDIENCE, safe='')}"
        return request(url, {"Authorization": f"Bearer {bearer}"})["value"]
    except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
        raise Unavailable(f"GitHub issued no OIDC token ({type(exc).__name__})") from None


def https_only(api_url: str) -> str:
    parts = urllib.parse.urlsplit(api_url)
    if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost"):
        raise Rejected("api-url must use https")
    return api_url


def upload(api_url: str, payload: bytes) -> dict:
    https_only(api_url)
    token = oidc_token()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Content-Encoding": "gzip"}
    try:
        response = request(api_url, headers, payload, "POST")
    except urllib.error.HTTPError as exc:
        if exc.code >= 500 or exc.code == 429:
            raise Unavailable(f"the API answered HTTP {exc.code}") from None
        detail = exc.read(500).decode("utf-8", "replace")
        raise Rejected(f"the API answered HTTP {exc.code}: {detail}") from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise Unavailable(f"the API could not be reached ({type(exc).__name__})") from None
    if not isinstance(response, dict) or "status" not in response:
        raise Unavailable("the API's answer was not understood")
    return response


def localize(report: str, names: dict, failures: list[str]) -> str:
    """Adds what only the runner knows: trace failure reasons, and names in place of IDs."""
    if failures:
        lines = ["", "**Trace failures** (added on the runner, not sent to mcph)", *failures[:10]]
        if len(failures) > 10:
            lines.append(f"and {len(failures) - 10} more")
        # One line, so that the table stays intact.
        report = report.replace(TRACE_FAILURES_MARKER, "<br>".join(lines))

    def name_of(found: re.Match) -> str:
        # A name must not break out of its code span or table cell. An unknown ID, such as a removed
        # tool's, stays as it is.
        return re.sub(r"[`|<>\r\n]", " ", names.get(found[0], found[0]))

    return re.sub(r"\b[0-9a-f]{64}\b", name_of, report)


def github_url() -> str:
    return os.environ.get("GITHUB_API_URL", "https://api.github.com")


def github(path: str, body: dict | None = None, method: str = "GET") -> object:
    url = f"{github_url()}/repos/{os.environ['GITHUB_REPOSITORY']}{path}"
    headers = {
        "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
        "Accept": "application/vnd.github+json",
    }
    return request(url, headers, None if body is None else json.dumps(body).encode("utf-8"), method)


def upsert_comment(pr_number: int, marker: str, body: str) -> None:
    for page in range(1, MAX_COMMENT_PAGES + 1):
        comments = github(f"/issues/{pr_number}/comments?per_page=100&page={page}")
        for comment in comments:
            # Only a bot's comment: a person may quote the marker, and their comment is not ours to edit.
            if (comment.get("body") or "").startswith(marker) and comment["user"]["type"] == "Bot":
                github(f"/issues/comments/{comment['id']}", {"body": body}, "PATCH")
                return
        if len(comments) < 100:
            break
    github(f"/issues/{pr_number}/comments", {"body": body}, "POST")


def publish(response: dict, state: dict) -> None:
    event = state["event"]
    markdown = localize(response["comment_markdown"], state["names"], state["failures"])[:MAX_BODY]
    check = response["check_run"]
    check_run = {
        "name": check["name"],
        "head_sha": event["head_sha"],
        "status": "completed",
        "conclusion": check["conclusion"],
        "output": {"title": check["title"], "summary": markdown},
    }
    for what, permission, post in (
        ("comment", "pull-requests: write", lambda: upsert_comment(event["pr_number"], response["comment_marker"], markdown)),
        ("check run", "checks: write", lambda: github("/check-runs", check_run, "POST")),
    ):
        try:
            post()
        except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
            status = f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
            warning(f"Could not post the {what} ({status}). Does the job have `{permission}`?")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        # As the API returned it: names are only for the comment and the check run.
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(response["comment_markdown"] + "\n")


def finish(status: str, breaking: int, exit_code: int) -> int:
    set_output("status", status)
    set_output("breaking-changes", breaking)
    print(f"status: {status}, breaking changes: {breaking}")
    return exit_code


def main() -> int:
    work = Path(os.environ["WORK_DIR"])
    state = json.loads((work / "state.json").read_text(encoding="utf-8"))
    # A strict Doctor failure fails the step whatever happens to the report.
    doctor_exit = state["doctor_exit"] if flag("INPUT_DOCTOR_STRICT") else 0
    if doctor_exit:
        error(f"Doctor failed in strict mode (exit code {doctor_exit}).")

    if state["skip"]:
        reason = {
            "skipped_fork": "Pull request from a fork: the checks ran locally and nothing was uploaded.",
            "skipped_upload": "Nothing was uploaded.",
        }[state["skip"]]
        notice(reason)
        return finish(state["skip"], 0, doctor_exit)

    try:
        response = upload(os.environ["INPUT_API_URL"], (work / "payload.json.gz").read_bytes())
    except Unavailable as exc:
        warning(f"No comparison this time: {exc}. This does not fail the build.")
        return finish("diff_unavailable", 0, doctor_exit)
    except Rejected as exc:
        error(str(exc))
        return doctor_exit or 1

    status, breaking = response["status"], response.get("breaking_changes", 0)
    if "comment_markdown" in response:
        publish(response, state)
    elif response.get("mode") == "baseline_updated":
        notice(f"Baseline for {state['config_path']} updated.")
    failed = status == "fail" and flag("INPUT_FAIL_ON_BREAKING")
    if failed:
        error("The mcph report failed: see the pull request comment or the job summary.")
    return finish(status, breaking, doctor_exit or int(failed))


if __name__ == "__main__":
    sys.exit(main())
