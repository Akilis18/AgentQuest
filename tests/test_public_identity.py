"""Offline tests for the isolated public API and its unmounted contracts."""

import asyncio
import base64
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from backend.api.access import PublicFailure
from backend.api.public_schemas import (
    AgentSettings, AgentSettingsUpdate, CredentialRequest, PublicActionRequest, PublicAgentStepRequest, PublicGame,
)
from backend.public_main import create_public_app


pytestmark = pytest.mark.anyio
GAMES = "/api/v1/games"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def clock():
    return [datetime(2026, 1, 1, tzinfo=timezone.utc)]


@pytest.fixture
def app(clock):
    return create_public_app(clock=lambda: clock[0])


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver") as http:
        yield http


async def create(client):
    response = await client.post(GAMES, json={})
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def url(game):
    return f"{GAMES}/{game['session_id']}"


def headers(game, version=1):
    return {"Authorization": "Bearer " + game["access_token"], "X-Run-Version": str(version)}


def move(request_id="step", turn=0, direction="east"):
    return {"request_id": request_id, "expected_turn": turn, "action": {"type": "move", "direction": direction}}


async def test_independent_ownership_and_public_projection(client, app, caplog):
    caplog.set_level(logging.DEBUG)
    first, second = await create(client), await create(client)
    assert first["session_id"] != second["session_id"]
    assert first["access_token"] != second["access_token"]
    assert UUID(first["session_id"]).version == 4
    assert len(base64.urlsafe_b64decode(first["access_token"][4:] + "=")) == 32
    assert first["settings"]["credential_state"] == "disconnected"
    assert first["observation"]["turn"] == 0
    state = await client.get(url(first), headers=headers(first))
    assert state.status_code == 200
    assert state.headers["cache-control"] == "no-store"
    assert PublicGame.model_validate(state.json()).observation.turn == 0
    assert "ground_items" not in state.text and "vault_treasure" not in state.text
    assert first["access_token"] not in state.text
    assert first["access_token"] not in repr(app.state.sessions._sessions)
    assert all(game["access_token"] not in caplog.text for game in (first, second))


@pytest.mark.parametrize(("method", "suffix", "body"), [
    ("GET", "", None), ("POST", "/actions", move()), ("POST", "/restart", {}),
    ("POST", "/access/renew", {}), ("DELETE", "", None),
])
async def test_cross_session_and_id_only_access_denied(client, method, suffix, body):
    owner, other = await create(client), await create(client)
    before = await client.get(url(owner), headers=headers(owner))
    for auth in ({}, headers(other)):
        response = await client.request(method, url(owner) + suffix, headers=auth, json=body)
        assert response.status_code == 401
        assert response.json() == {"code": "access_invalid", "message": "Access denied."}
        assert response.headers["cache-control"] == "no-store"
    assert (await client.get(url(owner), headers=headers(owner))).json() == before.json()


async def test_malformed_and_duplicated_authorization(client):
    game = await create(client)
    for value in ("Bearer bad", "Basic invalid", "Bearer " + "x" * 1000, ""):
        response = await client.get(url(game), headers={"Authorization": value})
        assert response.status_code == 401 and response.json()["code"] == "access_invalid"
    auth = list(headers(game).items())
    assert (await client.get(url(game), headers=auth + [auth[0]])).status_code == 401
    assert (await client.get(GAMES + "/bad-id", headers=headers(game))).status_code == 401


async def test_rotation_lost_response_and_termination(client, clock):
    game = await create(client)
    clock[0] += timedelta(minutes=10)
    endpoint = url(game) + "/access/renew"
    response = await client.post(endpoint, headers=headers(game), json={})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    new = game | response.json()
    assert new["access_token"] != game["access_token"]
    # A client that lost the response has only the previous token.
    for replay in (await client.post(endpoint, headers=headers(game), json={}),
                   await client.get(url(game), headers=headers(game))):
        assert replay.status_code == 401
        assert new["access_token"] not in replay.text
    assert (await client.get(url(new), headers=headers(new))).status_code == 200
    closed = await client.delete(url(new), headers=headers(new))
    assert closed.status_code == 204 and closed.headers["cache-control"] == "no-store"
    assert (await client.get(url(new), headers=headers(new))).status_code == 401
    assert (await client.post(endpoint, headers=headers(new), json={})).status_code == 401


async def test_expiry_and_absolute_deadline(client, clock):
    game = await create(client)
    start = clock[0]
    clock[0] += timedelta(minutes=20)
    response = await client.post(url(game) + "/access/renew", headers=headers(game), json={})
    assert response.status_code == 401 and response.json()["code"] == "access_expired"
    game = await create(client)
    deadline = clock[0] + timedelta(hours=2)
    for _ in range(7):
        clock[0] += timedelta(minutes=17)
        renewal = await client.post(url(game) + "/access/renew", headers=headers(game), json={})
        assert renewal.status_code == 200
        game.update(renewal.json())
    assert datetime.fromisoformat(game["expires_at"]) == deadline
    clock[0] = deadline
    assert (await client.get(url(game), headers=headers(game))).status_code == 401
    assert deadline == start + timedelta(minutes=140)


async def test_idle_cleanup_and_invalid_access_does_not_touch_session(client, app, clock):
    game = await create(client)
    session = app.state.sessions._sessions[game["session_id"]]
    start = clock[0]
    clock[0] += timedelta(minutes=10)
    assert (await client.get(url(game), headers=headers(await create(client)))).status_code == 401
    assert session.last_used == start
    assert not session.expired(start + timedelta(minutes=29))
    assert session.expired(start + timedelta(minutes=30))
    clock[0] = start + timedelta(minutes=30)
    await create(client)
    assert game["session_id"] not in app.state.sessions._sessions


async def test_turns_receipts_and_delayed_requests_after_restart(client):
    game = await create(client)
    action_url = url(game) + "/actions"
    original = await client.post(action_url, headers=headers(game), json=move())
    assert original.json()["status"] == "applied"
    blocked = await client.post(action_url, headers=headers(game), json=move("wall", 1, "north"))
    assert blocked.json()["status"] == "blocked" and blocked.json()["turn"] == 2
    restart = headers(game) | {"Idempotency-Key": "reset-1"}
    initial = await client.post(url(game) + "/restart", headers=restart, json={})
    assert initial.json()["run_version"] == 2 and initial.json()["observation"]["turn"] == 0
    delayed = await client.post(action_url, headers=headers(game), json=move("delayed"))
    assert delayed.status_code == 409 and delayed.json()["code"] == "stale_run"
    replay = await client.post(action_url, headers=headers(game), json=move())
    assert replay.json() == original.json()
    conflict = await client.post(action_url, headers=headers(game, 2), json=move())
    assert conflict.status_code == 409 and conflict.json()["code"] == "request_conflict"
    applied = await client.post(action_url, headers=headers(game, 2), json=move("fresh"))
    assert applied.json()["turn"] == 1
    assert (await client.post(url(game) + "/restart", headers=restart, json={})).json() == initial.json()
    current = (await client.get(url(game), headers=headers(game))).json()
    assert (current["run_version"], current["observation"]["turn"]) == (2, 1)


async def test_bad_bodies_are_sanitized_and_never_reserved(client, caplog):
    game = await create(client)
    auth = headers(game) | {"Content-Type": "application/json"}
    endpoint = url(game) + "/actions"
    caplog.set_level(logging.DEBUG)
    for payload in (move() | {"unknown": "private"}, move("bad id"), move("x" * 129),
                    move(turn="0"), move(turn=True), move(direction="diagonal"),
                    move(game["access_token"]), move() | {"action": {"type": "inspect", "target": [1]}}):
        result = await client.post(endpoint, headers=auth, json=payload)
        assert result.status_code == 422 and result.json()["code"] == "invalid_request"
        assert game["access_token"] not in result.text and "private" not in result.text
    for raw, status in [(b'{"private":', 422), (b'{"a":1,"a":2}', 422), (b" " * 16385, 413)]:
        result = await client.post(endpoint, headers=auth, content=raw)
        assert result.status_code == status and "private" not in result.text
    assert (await client.post(endpoint, headers=headers(game), content="{}")).status_code == 415
    assert (await client.post(GAMES, json={"session_id": game["session_id"]})).status_code == 422
    assert (await client.request("DELETE", url(game), headers=auth, json={"extra": 1})).status_code == 422
    assert (await client.get(url(game) + "?extra=1", headers=auth)).status_code == 422
    assert (await client.post(endpoint, headers=headers(game) | {"X-Run-Version": "0"}, json=move())).status_code == 422
    assert (await client.post(endpoint, headers=headers(game), json=move())).json()["turn"] == 1
    assert game["access_token"] not in caplog.text


async def test_public_surface_has_no_provider_or_research_routes(client, monkeypatch):
    def prohibited(*args, **kwargs):
        pytest.fail("The public API tried to create a provider.")

    monkeypatch.setattr("backend.agent.factory.create_provider", prohibited)
    game = await create(client)
    for path in ("/api/baseline/runs", "/api/v1/baseline/runs", "/api/games", "/docs", "/openapi.json",
                 url(game) + "/agent/settings", url(game) + "/agent/credential", url(game) + "/agent/step"):
        response = await client.get(path, headers=headers(game))
        assert response.status_code == 404 and response.headers["cache-control"] == "no-store"
    assert (await client.post(url(game) + "/agent/step", headers=headers(game), json={})).status_code == 404
    assert (await client.post(url(game) + "/actions", headers=headers(game), json=move())).status_code == 200


async def test_concurrent_rotation_and_restart(client):
    game = await create(client)
    auth = headers(game)
    renewals = await asyncio.gather(*(client.post(url(game) + "/access/renew", headers=auth, json={})
                                      for _ in range(2)))
    assert sorted(r.status_code for r in renewals) == [200, 401]
    game.update(next(r.json() for r in renewals if r.status_code == 200))
    requests = [client.post(url(game) + "/restart", headers=headers(game) | {"Idempotency-Key": key}, json={})
                for key in ("first", "second")]
    restarts = await asyncio.gather(*requests)
    assert sorted(r.status_code for r in restarts) == [200, 409]
    assert (await client.get(url(game), headers=headers(game))).json()["run_version"] == 2


def test_threaded_ownership_and_restart_are_atomic(app):
    sessions = app.state.sessions
    game = sessions.create()
    gate = Barrier(2)

    def restart():
        gate.wait(timeout=5)
        with sessions.authorize(game.session_id, game.access_token) as session:
            session.restart(1, "reset")

    def submit():
        gate.wait(timeout=5)
        try:
            with sessions.authorize(game.session_id, game.access_token) as session:
                session.submit(1, PublicActionRequest.model_validate(move()))
        except PublicFailure as exc:
            assert exc.code == "stale_run"

    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(restart), pool.submit(submit)]
        for task in tasks:
            task.result(timeout=5)
    with sessions.authorize(game.session_id, game.access_token) as session:
        assert session.run_version == 2 and session.game.observation().turn == 0


def test_future_contracts_reject_unsupported_settings_and_secret_echo():
    for data in ({"model": "other"}, {"provider": "other"}, {"base_url": "https://example.invalid"},
                 {"memory_enabled": 1}, {"planning_enabled": True}):
        with pytest.raises(ValidationError):
            AgentSettings.model_validate(data)
    with pytest.raises(ValidationError):
        PublicAgentStepRequest(operation_id="step", expected_turn=0, objective="a" * 501)
    with pytest.raises(ValidationError):
        PublicAgentStepRequest(operation_id="step", expected_turn=0, objective="Explore", api_key="synthetic")
    credential = CredentialRequest(provider="groq", api_key="synthetic-test-value")
    assert "synthetic-test-value" not in repr(credential)
    assert "synthetic-test-value" not in credential.model_dump_json()
    with pytest.raises(ValidationError):
        CredentialRequest(provider="groq", api_key="bad key")
    for change in ({}, {"memory_enabled": None}, {"proxy_url": "https://example.invalid"}):
        with pytest.raises(ValidationError):
            AgentSettingsUpdate.model_validate(change)
    with pytest.raises(ValidationError):
        AgentSettingsUpdate(planning_enabled=True).apply(AgentSettings())
    assert AgentSettingsUpdate(planning_enabled=True).apply(AgentSettings(memory_enabled=True)).planning_enabled
