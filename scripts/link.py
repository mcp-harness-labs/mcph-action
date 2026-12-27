"""Registers a link between GitHub owners, which shares one Scale subscription, through POST /v1/link."""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import urllib.error

from common import error, notice
from upload_and_report import Rejected, Unavailable, github_url, https_only, oidc_token, request

LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
STATUSES = {
    "linked": "linked",
    "waiting_for_member": "waiting: it still has to run this action with member-of",
    "waiting_for_payer": "waiting: the payer does not list it in link-members",
    "member_has_own_plan": "not linked: the member has its own paid plan",
    "payer_not_on_scale": "not linked: the payer is not on the Scale plan",
}


def owner_names(value: str, input_name: str) -> list[str]:
    """The names of an input, or none of them for `none`. Nothing is removed by accident."""
    names = [name for name in re.split(r"[\s,]+", value) if name]
    if names == ["none"]:
        return []
    if not names:
        raise Rejected(f"{input_name} is blank: give org names, or `none` to remove the link")
    if not all(LOGIN.fullmatch(name) for name in names):
        raise Rejected(f"{input_name} takes GitHub organization or user names")
    return names


def owner_id(name: str) -> str:
    """IDs, unlike names, survive a rename."""
    try:
        headers = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"}
        return str(request(f"{github_url()}/users/{name}", headers)["id"])
    except urllib.error.HTTPError as exc:
        reason = "there is no such organization or user" if exc.code == 404 else f"GitHub answered HTTP {exc.code}"
        raise Rejected(f"could not look up {name}: {reason}") from None
    except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
        raise Unavailable(f"could not look up {name} ({type(exc).__name__})") from None


def send(api_url: str, body: dict) -> dict:
    url = https_only(api_url).rsplit("/", 1)[0] + "/link"
    headers = {"Authorization": f"Bearer {oidc_token()}", "Content-Type": "application/json"}
    try:
        return request(url, headers, json.dumps(body).encode("utf-8"), "POST")
    except urllib.error.HTTPError as exc:
        raise Rejected(f"the API answered HTTP {exc.code}: {exc.read(500).decode('utf-8', 'replace')}") from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise Unavailable(f"the API could not be reached ({type(exc).__name__})") from None


def link(members: str, payer: str, api_url: str) -> list[str]:
    """Sends the declaration and returns what came of it, one line each."""
    if members and payer:
        raise Rejected("set link-members (on the paying org) or member-of (on a linked org), not both")
    if members:
        ids = {name: owner_id(name) for name in owner_names(members, "link-members")}
        answer = send(api_url, {"link_members": list(ids.values())})
        names = {found: name for name, found in ids.items()}
        lines = [f"{names[m['owner_id']]}: {STATUSES.get(m['status'], m['status'])}" for m in answer["members"]]
        return lines or ["No organization is linked to this subscription."]
    names = owner_names(payer, "member-of")
    if len(names) > 1:
        raise Rejected("member-of takes one organization or user name")
    status = send(api_url, {"member_of": owner_id(names[0]) if names else None})["status"]
    return [f"{names[0]}: {STATUSES.get(status, status)}" if names else "The link is removed."]


def main() -> int:
    try:
        lines = link(
            os.environ["INPUT_LINK_MEMBERS"].strip(" "), os.environ["INPUT_MEMBER_OF"].strip(" "), os.environ["INPUT_API_URL"]
        )
    except (Rejected, Unavailable) as exc:
        error(str(exc))
        return 1
    for line in lines:
        notice(line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write("".join(f"- {line}\n" for line in lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
