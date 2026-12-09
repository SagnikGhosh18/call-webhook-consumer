"""End-to-end tests against the running API and real Postgres (docker compose run --rm tests)."""
import asyncio
import itertools
import os
import uuid

import httpx
import pytest

API = os.environ.get("API_URL", "http://localhost:8000")
TS = {  # provider timestamps in lifecycle order
    "initiated": "2024-01-15T10:00:00Z",
    "ringing": "2024-01-15T10:00:05Z",
    "in-progress": "2024-01-15T10:00:10Z",
    "completed": "2024-01-15T10:05:00Z",
    "failed": "2024-01-15T10:05:01Z",
}


@pytest.fixture
def client():
    with httpx.Client(base_url=API) as c:
        yield c


def uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def event(call_id: str, status: str, event_id: str | None = None) -> dict:
    return {"event_id": event_id or uid("evt"), "call_id": call_id, "status": status,
            "timestamp": TS[status], "metadata": {}}


def post(client, ev: dict) -> dict:
    r = client.post("/webhooks/call-status", json=ev)
    assert r.status_code == 200, r.text
    return r.json()


def state(client, call_id: str) -> str:
    r = client.get(f"/calls/{call_id}")
    assert r.status_code == 200, r.text
    return r.json()["status"]


def events(client, call_id: str) -> list:
    return client.get(f"/calls/{call_id}/events").json()


def test_duplicate_event_is_stored_once_and_acked(client):
    call = uid("call")
    ev = event(call, "ringing")
    assert post(client, ev) == {"duplicate": False}
    assert post(client, ev) == {"duplicate": True}
    assert len(events(client, call)) == 1
    assert state(client, call) == "ringing"


@pytest.mark.parametrize("order", itertools.permutations(["initiated", "ringing", "in-progress", "completed"]))
def test_every_arrival_order_converges_to_completed(client, order):
    call = uid("call")
    for status in order:
        post(client, event(call, status))
    assert state(client, call) == "completed"


def test_completed_before_in_progress(client):
    call = uid("call")
    post(client, event(call, "completed"))
    post(client, event(call, "in-progress"))
    body = client.get(f"/calls/{call}").json()
    assert body["status"] == "completed"
    assert set(body["status_history"]) == {"completed", "in-progress"}


def test_late_ringing_does_not_regress_terminal_state(client):
    call = uid("call")
    for status in ["initiated", "ringing", "in-progress", "completed", "ringing"]:
        post(client, event(call, status))
    assert state(client, call) == "completed"
    assert len(events(client, call)) == 5  # late event is logged, just doesn't change state


@pytest.mark.parametrize("order", [("completed", "failed"), ("failed", "completed")])
def test_conflicting_terminal_states_resolve_deterministically(client, order):
    call = uid("call")
    for status in order:
        post(client, event(call, status))
    assert state(client, call) == "failed"  # later provider timestamp wins, whatever the arrival order


def test_concurrent_identical_deliveries_store_one_row(client):
    call = uid("call")
    ev = event(call, "initiated")

    async def blast():
        async with httpx.AsyncClient(base_url=API) as ac:
            return await asyncio.gather(*(ac.post("/webhooks/call-status", json=ev) for _ in range(20)))

    responses = asyncio.run(blast())
    assert all(r.status_code == 200 for r in responses)
    assert sum(not r.json()["duplicate"] for r in responses) == 1  # exactly one winner
    assert len(events(client, call)) == 1


def test_validation_and_unknown_call(client):
    call = uid("call")
    bad_status = event(call, "ringing") | {"status": "busy"}
    naive_ts = event(call, "ringing") | {"timestamp": "2024-01-15T10:00:00"}
    assert client.post("/webhooks/call-status", json=bad_status).status_code == 422
    assert client.post("/webhooks/call-status", json=naive_ts).status_code == 422
    assert client.get(f"/calls/{call}").status_code == 404
