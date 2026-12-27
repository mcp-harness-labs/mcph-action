import json

import pytest

import link


@pytest.fixture
def linking(runner, fake, monkeypatch):
    def set_inputs(members="", payer=""):
        monkeypatch.setenv("INPUT_LINK_MEMBERS", members)
        monkeypatch.setenv("INPUT_MEMBER_OF", payer)

    fake.users = {"acme": 1, "acme-labs": 2, "acme-tools": 3}
    set_inputs()
    return set_inputs


def sent(fake):
    return [r["body"] for r in fake.of("POST", "/v1/link")]


def test_links_members_by_name(runner, linking, fake):
    fake.link = (200, {"members": [{"owner_id": "2", "status": "linked"}, {"owner_id": "3", "status": "waiting_for_member"}]})
    linking(members="acme-labs\nacme-tools\n")
    assert link.main() == 0
    assert sent(fake) == [{"link_members": ["2", "3"]}]
    assert fake.of("POST", "/v1/link")[0]["headers"]["Authorization"] == "Bearer oidc-jwt"
    summary = (runner.root / "summary").read_text()
    assert "- acme-labs: linked\n- acme-tools: waiting" in summary


def test_member_of(linking, fake, capsys):
    fake.link = (200, {"member_of": "1", "status": "linked"})
    linking(payer="acme")
    assert link.main() == 0
    assert sent(fake) == [{"member_of": "1"}]
    assert "::notice::acme: linked" in capsys.readouterr().out


@pytest.mark.parametrize(
    "inputs, answer, body",
    [
        ({"members": "none"}, {"members": []}, {"link_members": []}),
        ({"payer": "none"}, {"member_of": None, "status": None}, {"member_of": None}),
    ],
)
def test_none_removes(linking, fake, inputs, answer, body):
    fake.link = (200, answer)
    linking(**inputs)
    assert link.main() == 0
    assert sent(fake) == [body]


@pytest.mark.parametrize(
    "inputs",
    [
        {"members": "acme-labs", "payer": "acme"},
        {"members": "\n"},
        {"members": "../../repos"},
        {"payer": "acme acme-labs"},
        {"payer": "nobody"},
    ],
)
def test_wrong_inputs_send_nothing(linking, fake, inputs):
    linking(**inputs)
    assert link.main() == 1
    assert sent(fake) == []


def test_refusal_fails(linking, fake, capsys):
    fake.link = (403, {"error": "links are accepted only from the owner's .github repository"})
    linking(payer="acme")
    assert link.main() == 1
    assert ".github repository" in capsys.readouterr().out
