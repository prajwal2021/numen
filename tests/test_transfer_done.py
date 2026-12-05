"""Twilio's callback after a transfer's <Dial> ends (server.py /transfer/done)."""

import pytest

server = pytest.importorskip("server")
from fastapi.testclient import TestClient  # noqa: E402

from twilio.request_validator import RequestValidator  # noqa: E402

from numen.models import Agent, RoutingConfig, Settings  # noqa: E402

TOKEN, BASE = "test-auth-token", "https://example.test/numen-voice"


def signed(client, path, data, token=TOKEN):
    """POST the way Twilio does: signed with the auth token over the public URL."""
    sig = RequestValidator(token).compute_signature(BASE + path, data)
    return client.post(path, data=data, headers={"X-Twilio-Signature": sig})


@pytest.fixture
def client(monkeypatch):
    noted, audited = [], []

    async def note(*a):
        noted.append(a)

    agent = Agent(name="T", routing=RoutingConfig(transfer_unavailable_message="Nobody home & sorry. Goodbye."))
    monkeypatch.setattr(server, "_note_transfer", note)
    monkeypatch.setattr(server.audit, "record", lambda *a, **k: audited.append(a))
    monkeypatch.setattr(server.store, "get", lambda cls, id: agent if id == agent.id else None)
    monkeypatch.setattr(server.store, "get_settings", lambda: Settings(twilio_auth_token=TOKEN, public_base_url=BASE))
    monkeypatch.setattr(server, "SIGNATURE_CHECK", True)
    c = TestClient(server.app)
    c.noted, c.audited, c.agent = noted, audited, agent
    return c


def test_busy_line_gets_the_agents_message(client):
    r = signed(client, f"/transfer/done?agent_id={client.agent.id}", {"CallSid": "CA1", "DialCallStatus": "busy"})
    assert r.status_code == 200
    assert "<Say>Nobody home &amp; sorry. Goodbye.</Say><Hangup/>" in r.text
    assert client.noted == [("CA1", "busy", None, False)]
    assert client.audited and "busy" in client.audited[0][1]


def test_unknown_agent_falls_back_to_the_default_message(client):
    r = signed(client, "/transfer/done?agent_id=nope", {"CallSid": "CA2", "DialCallStatus": "no-answer"})
    assert RoutingConfig().transfer_unavailable_message.split(",")[0] in r.text and "<Hangup/>" in r.text


def test_answered_transfer_just_ends(client):
    r = signed(client, "/transfer/done", {"CallSid": "CA3", "DialCallStatus": "completed", "DialCallDuration": "42"})
    assert "<Say>" not in r.text and "<Hangup/>" in r.text
    assert client.noted == [("CA3", "completed", 42.0, True)]
    assert not client.audited


def test_requests_not_signed_by_twilio_are_refused(client):
    data = {"CallSid": "CA4", "DialCallStatus": "busy"}
    assert client.post("/transfer/done", data=data).status_code == 403
    assert signed(client, "/transfer/done", data, token="someone-elses-token").status_code == 403
    assert client.post("/incoming", data={"CallSid": "CA5", "From": "+1555", "To": "+1888"}).status_code == 403
    assert client.post("/incoming/hold?ticket=x").status_code == 403
    assert client.noted == []
