"""Public lifecycle, HTTP and Manual admission tests with synthetic clients."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from backend.api.public_limits import CreationLimits, PublicFailure, network_bucket
from backend.api.public_schemas import PublicActionRequest
from backend.public_main import PRODUCTION_ORIGIN, create_public_app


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


def http(app, peer="192.0.2.1"):
    return AsyncClient(transport=ASGITransport(app=app, client=(peer, 1)), base_url="https://testserver")


async def create(client):
    response = await client.post(GAMES, json={})
    assert response.status_code == 201
    game = response.json()
    return f"{GAMES}/{game['session_id']}", {
        "Authorization": "Bearer " + game["access_token"], "X-Run-Version": "1",
    }


def move(number):
    return {"request_id": f"move-{number}", "expected_turn": number,
            "action": {"type": "move", "direction": "north"}}


def assert_limit(response, code, seconds):
    assert response.status_code == 429
    assert response.json()["code"] == code
    assert response.json()["retry_after"] == seconds
    assert response.headers["retry-after"] == str(seconds)
    assert response.headers["cache-control"] == "no-store"


async def test_concurrent_registry_capacity_and_recovery(clock):
    app = create_public_app(clock=lambda: clock[0], max_sessions=2)
    async with http(app) as client:
        results = await asyncio.gather(*(client.post(GAMES, json={}) for _ in range(4)))
        assert sorted(r.status_code for r in results) == [201, 201, 429, 429]
        for response in results:
            if response.status_code == 429:
                assert_limit(response, "session_capacity", 30)
        assert len(app.state.sessions._sessions) == 2
        clock[0] += timedelta(minutes=20)
        await create(client)
        assert len(app.state.sessions._sessions) == 1
    with pytest.raises(ValueError):
        create_public_app(max_sessions=201)


async def test_scheduled_cleanup_and_shutdown(app, clock, monkeypatch):
    cleanup = app.state.sessions.cleanup
    tick = asyncio.Event()

    def observed_cleanup():
        cleanup()
        tick.set()

    # Allow the real scheduled task to run one controlled tick without a 30-second sleep.
    from backend import public_main
    original_sleep = asyncio.sleep

    async def controlled_sleep(delay):
        if delay == 30 and not tick.is_set():
            await original_sleep(0)
        else:
            await original_sleep(delay)

    async with app.router.lifespan_context(app):
        sessions = app.state.sessions
        expired = sessions.create()
        clock[0] += timedelta(minutes=10)
        active = sessions.create()
        clock[0] += timedelta(minutes=10)
        monkeypatch.setattr(sessions, "cleanup", observed_cleanup)
        monkeypatch.setattr(public_main.asyncio, "sleep", controlled_sleep)
        await asyncio.wait_for(tick.wait(), timeout=1)
        assert expired.session_id not in sessions._sessions
        assert active.session_id in sessions._sessions
    assert app.state.cleanup_task.cancelled()
    assert not sessions._sessions and not sessions._creation.buckets
    with pytest.raises(PublicFailure, match="service_unavailable"):
        sessions.create()


async def test_creation_windows_ignore_untrusted_forwarding(app, clock):
    async with http(app) as client, http(app, "192.0.2.2") as other:
        for batch in range(6):
            for _ in range(5):
                await create(client)
            if batch == 0:
                response = await client.post(GAMES, json={}, headers={
                    "X-Forwarded-For": "192.0.2.2", "Forwarded": "for=192.0.2.3",
                })
                assert_limit(response, "rate_limited", 60)
                await create(other)
            clock[0] += timedelta(minutes=1)
        assert_limit(await client.post(GAMES, json={}), "rate_limited", 3240)
        clock[0] += timedelta(minutes=54)
        await create(client)
    assert network_bucket("2001:db8::1") == network_bucket("2001:db8::2")
    assert network_bucket("::ffff:192.0.2.1") == "192.0.2.1"


async def test_injected_source_is_explicit(clock):
    peers = iter(["192.0.2.1"] * 6 + ["192.0.2.2"])
    app = create_public_app(clock=lambda: clock[0], request_source=lambda request: next(peers))
    async with http(app) as client:
        for _ in range(5):
            await create(client)
        assert_limit(await client.post(GAMES, json={}), "rate_limited", 60)
        await create(client)


async def test_session_and_manual_windows_and_retries(app, clock):
    async with http(app) as client:
        url, auth = await create(client)
        for i in range(20):
            response = await client.post(url + "/actions", headers=auth, json=move(i))
            assert response.json()["turn"] == i + 1
        assert_limit(await client.post(url + "/actions", headers=auth, json=move(20)), "rate_limited", 60)
        retry = await client.post(url + "/actions", headers=auth, json=move(0))
        assert retry.json()["turn"] == 1
        for _ in range(8):
            assert (await client.get(url, headers=auth)).status_code == 200
        assert_limit(await client.get(url, headers=auth), "rate_limited", 60)
        clock[0] += timedelta(seconds=60)
        assert (await client.post(url + "/actions", headers=auth, json=move(20))).json()["turn"] == 21
        assert (await client.get(url, headers=auth)).json()["observation"]["turn"] == 21


async def test_restart_window_and_receipt_replay(app, clock):
    async with http(app) as client:
        url, auth = await create(client)
        for version in range(1, 5):
            request = auth | {"Idempotency-Key": f"restart-{version}", "X-Run-Version": str(version)}
            response = await client.post(url + "/restart", headers=request, json={})
            if version == 4:
                assert_limit(response, "rate_limited", 60)
            else:
                assert response.json()["run_version"] == version + 1
        replay = await client.post(url + "/restart", headers=auth | {"Idempotency-Key": "restart-1"}, json={})
        assert replay.json()["run_version"] == 2
        assert (await client.get(url, headers=auth)).json()["run_version"] == 4
        clock[0] += timedelta(seconds=60)
        assert (await client.post(url + "/restart", headers=request, json={})).json()["run_version"] == 5


def test_operation_bound_preserves_history_and_replay(app, clock):
    sessions = app.state.sessions
    game = sessions.create()
    token = game.access_token
    for number in range(1000):
        if number and number % 20 == 0:
            clock[0] += timedelta(minutes=1)
            if number % 200 == 0:
                token = sessions.renew(game.session_id, token).access_token
        with sessions.authorize(game.session_id, token) as session:
            session.submit(1, PublicActionRequest.model_validate(move(number)))
    with sessions.authorize(game.session_id, token) as session:
        assert len(session.actions) == len(session.game.history()) == 1000
        assert session.submit(1, PublicActionRequest.model_validate(move(0))).turn == 1
        with pytest.raises(PublicFailure, match="operation_limit"):
            session.restart(1, "reset")
        with pytest.raises(PublicFailure, match="operation_limit"):
            session.submit(1, PublicActionRequest.model_validate(move(1000)))
        assert session.game.observation().turn == 1000


async def test_cors_preflight_and_direct_authorization(app):
    async with http(app) as client:
        url, auth = await create(client)
        preflight = {"Origin": PRODUCTION_ORIGIN, "Access-Control-Request-Method": "POST",
                     "Access-Control-Request-Headers": "authorization,content-type,x-run-version"}
        result = await client.options(url + "/actions", headers=preflight)
        assert result.status_code == 200
        assert result.headers["access-control-allow-origin"] == PRODUCTION_ORIGIN
        assert "access-control-allow-credentials" not in result.headers
        assert "*" not in result.headers["access-control-allow-headers"]
        for change in ({"Access-Control-Request-Method": "PATCH"},
                       {"Access-Control-Request-Headers": "x-private"}):
            denied = await client.options(url, headers=preflight | change)
            assert denied.status_code == 400 and denied.json()["code"] == "preflight_denied"
        for origin in ("null", "https://evil.example", PRODUCTION_ORIGIN + "/AgentQuest/", "http://localhost:8000"):
            denied = await client.post(url + "/actions", headers=auth | {"Origin": origin}, json=move(0))
            assert denied.status_code == 403 and "access-control-allow-origin" not in denied.headers
        assert (await client.get(url, headers={"Origin": PRODUCTION_ORIGIN})).status_code == 401
        result = await client.get(url, headers=auth | {"Origin": PRODUCTION_ORIGIN})
        assert result.json()["observation"]["turn"] == 0
        assert result.headers["x-content-type-options"] == "nosniff"
        assert result.headers["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in result.headers["content-security-policy"]
        assert (await client.get(url + "/", headers=auth)).status_code == 404
    for bad in ("*", "https://evil.example", "http://localhost:8000/path"):
        with pytest.raises(ValueError):
            create_public_app(development_origins=(bad,))
    local = create_public_app(development_origins=("http://localhost:8000",))
    async with http(local) as client:
        assert (await client.post(GAMES, json={}, headers={"Origin": "http://localhost:8000"})).status_code == 201


async def test_streaming_body_and_safe_logs(app, caplog):
    caplog.set_level(logging.INFO, logger="agentquest.public")
    async with http(app) as client:
        url, auth = await create(client)
        canary = "synthetic-private-value"

        async def chunks():
            yield b" " * 16384
            yield b"x"

        headers = auth | {"Content-Type": "application/json"}
        oversized = await client.post(url + "/actions", headers=headers, content=chunks())
        assert oversized.status_code == 413
        malformed = await client.post(url + "/actions", headers=headers, json={"secret": canary})
        assert malformed.status_code == 422 and canary not in malformed.text
        records = [r for r in caplog.records if r.name == "agentquest.public"]
        assert records and all(r.event == "public_request" and r.duration_ms >= 0 for r in records)
        for value in (canary, auth["Authorization"], url, url.rsplit("/", 1)[1]):
            assert all(value not in repr(r.__dict__) for r in records)


async def test_malformed_bursts_are_limited_before_parsing(app):
    async with http(app) as client:
        url, auth = await create(client)
        headers = auth | {"Content-Type": "application/json"}
        for _ in range(4):
            assert (await client.post(GAMES, headers=headers, content="{")).status_code == 422
        assert_limit(await client.post(GAMES, headers=headers, content="{"), "rate_limited", 60)
        for _ in range(30):
            assert (await client.post(url + "/actions", headers=headers, content="{")).status_code == 422
        assert_limit(await client.post(url + "/actions", headers=headers, content="{"), "rate_limited", 60)
        assert (await client.delete(url, headers=auth)).status_code == 204
