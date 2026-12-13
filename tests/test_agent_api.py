import json
from asyncio import create_task
from threading import Barrier, Event

import anyio
import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent.provider import DecisionError, ErrorKind
from backend.agent.providers.fake_provider import FakeProvider
from backend.api.routes import agent_provider
from backend.main import create_app


pytestmark = pytest.mark.anyio
SUFFIX = "/agent/step"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def proposal(direction):
    return json.dumps({
        "action": {"type": "move", "direction": direction}, "explanation": "Explore nearby.",
    })


class CountingProvider(FakeProvider):
    def __init__(self, response=None, *, error=None):
        super().__init__(response, error=error)
        self.contexts = []

    def generate_decision(self, context):
        self.contexts.append(context)
        return super().generate_decision(context)


@pytest.fixture
async def game():
    app = create_app()
    provider = CountingProvider(proposal("east"))
    app.dependency_overrides[agent_provider] = lambda: provider
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        created = (await client.post("/api/games")).json()
        yield app, client, f"/api/games/{created['session_id']}", provider


def payload(operation_id="agent-1", expected_turn=0, objective="Explore safely."):
    return {"operation_id": operation_id, "expected_turn": expected_turn, "objective": objective}


async def observe(client, url):
    return (await client.get(url)).json()["observation"]


@pytest.mark.parametrize(("direction", "outcome", "position"), [
    ("east", "applied", [4, 6]), ("north", "blocked", [3, 6]),
])
async def test_step_executes_once_and_returns_public_result(game, direction, outcome, position):
    app, client, url, _ = game
    provider = CountingProvider(proposal(direction))
    app.dependency_overrides[agent_provider] = lambda: provider
    response = await client.post(url + SUFFIX, json=payload())
    assert response.status_code == 200
    result = response.json()
    assert result["outcome"] == result["execution"]["status"] == outcome
    assert (result["observed_turn"], result["resulting_turn"]) == (0, 1)
    assert result["decision"]["action"] == {"type": "move", "direction": direction}
    assert result["observation"] == await observe(client, url)
    assert result["observation"]["position"] == position
    assert [obj["id"] for obj in result["observation"]["objects"]] == ["entrance_plaque"]
    for private in ("vault_treasure", "ground_items", "GROQ_API_KEY", '"run"', "expected_turn"):
        assert private not in response.text
    assert len(provider.contexts) == 1
    assert len(app.state.games.get(result["session_id"]).history()) == 1


@pytest.mark.parametrize(("provider", "outcome"), [
    (FakeProvider("malformed JSON"), "invalid_decision"),
    (FakeProvider(error=DecisionError(ErrorKind.RATE_LIMIT, "private diagnostic")), "provider_failure"),
])
async def test_failures_preserve_state(game, provider, outcome):
    app, client, url, _ = game
    app.dependency_overrides[agent_provider] = lambda: provider
    initial = await observe(client, url)
    response = await client.post(url + SUFFIX, json=payload())
    assert response.json()["outcome"] == outcome
    assert response.json()["execution"] is None
    assert "private diagnostic" not in response.text
    assert await observe(client, url) == initial


async def test_unknown_and_stale_requests_skip_inference(game):
    _, client, url, provider = game
    assert (await client.post("/api/games/missing" + SUFFIX, json=payload())).status_code == 404
    stale = await client.post(url + SUFFIX, json=payload(expected_turn=1))
    assert stale.json()["outcome"] == "stale"
    assert provider.contexts == []


@pytest.mark.parametrize("objective", [" ", "x" * 501])
async def test_invalid_objectives(game, objective):
    _, client, url, provider = game
    assert (await client.post(url + SUFFIX, json=payload(objective=objective))).status_code == 422
    assert provider.contexts == []


async def test_lost_response_retry_replays_receipt_even_after_restart(game):
    _, client, url, provider = game
    original = await client.post(url + SUFFIX, json=payload())
    assert original.status_code == 200  # Simulate the browser losing this response.
    retry = await client.post(url + SUFFIX, json=payload())
    assert retry.json() == original.json()
    conflict = await client.post(url + SUFFIX, json=payload(objective="Changed objective"))
    assert conflict.status_code == 409 and conflict.json()["detail"] == "agent_operation_conflict"
    await client.post(url + "/restart")
    assert (await client.post(url + SUFFIX, json=payload())).json() == original.json()
    assert (await observe(client, url))["turn"] == 0
    assert len(provider.contexts) == 1


async def test_memory_records_one_attempt_for_an_operation_retry(game, monkeypatch):
    _, client, url, provider = game
    monkeypatch.setenv("AGENT_MEMORY_ENABLED", "true")
    first = await client.post(url + SUFFIX, json=payload())
    assert first.json()["outcome"] == "applied"
    assert (await client.post(url + SUFFIX, json=payload())).json() == first.json()
    assert (await client.post(url + SUFFIX, json=payload("next", 1))).json()["outcome"] == "applied"
    assert len(provider.contexts) == 2
    memory = provider.contexts[-1].memory
    assert len(memory.recent_actions) == 1
    assert [(visit.position, visit.count) for visit in memory.visits] == [((3, 6), 1), ((4, 6), 1)]


async def test_planning_receipt_replays_without_advancing_plan(game, monkeypatch):
    _, client, url, provider = game
    monkeypatch.setenv("AGENT_MEMORY_ENABLED", "true")
    monkeypatch.setenv("AGENT_PLANNING_ENABLED", "true")
    first = await client.post(url + SUFFIX, json=payload())
    assert first.json()["outcome"] == "applied"
    assert first.json()["plan"]["active"]
    replay = await client.post(url + SUFFIX, json=payload())
    assert replay.json() == first.json()
    assert (await client.post(url + SUFFIX, json=payload("next", 1))).json()["outcome"] == "applied"
    assert len(provider.contexts) == 2
    assert provider.contexts[1].plan.model_dump(mode="json") == first.json()["plan"]


async def test_indeterminate_operation_stays_reserved(game, monkeypatch):
    _, client, url, provider = game

    def failed_after_admission(*args, **kwargs):
        raise RuntimeError("private diagnostic")

    monkeypatch.setattr("backend.api.routes.execute_agent_turn", failed_after_admission)
    for _ in range(2):
        response = await client.post(url + SUFFIX, json=payload())
        assert response.status_code == 409
        assert response.json() == {"detail": "agent_operation_indeterminate"}
    assert provider.contexts == []
    assert (await observe(client, url))["turn"] == 0


@pytest.mark.parametrize("interrupt", ["restart", "manual", "duplicate"])
async def test_operation_during_inference(game, interrupt):
    app, client, url, _ = game
    started, release = Event(), Event()

    class WaitingProvider(CountingProvider):
        def generate_decision(self, context):
            started.set()
            assert release.wait(timeout=5)
            return super().generate_decision(context)

    provider = WaitingProvider(proposal("east"))
    app.dependency_overrides[agent_provider] = lambda: provider
    task = create_task(client.post(url + SUFFIX, json=payload()))
    try:
        assert await anyio.to_thread.run_sync(started.wait, 5)
        if interrupt == "restart":
            assert (await client.post(url + "/restart")).status_code == 200
        elif interrupt == "manual":
            assert (await client.post(url + "/actions", json={
                "request_id": "manual", "expected_turn": 0,
                "action": {"type": "move", "direction": "west"},
            })).status_code == 200
        else:
            pending = await client.post(url + SUFFIX, json=payload())
            assert pending.status_code == 409 and pending.json()["detail"] == "agent_operation_pending"
    finally:
        release.set()
        result = (await task).json()
    assert result["outcome"] == ("applied" if interrupt == "duplicate" else "stale")
    assert result["resulting_turn"] == int(interrupt != "restart")
    assert len(provider.contexts) == 1


async def test_multiple_operation_ids_cannot_execute_same_turn(game):
    app, client, url, _ = game
    gate = Barrier(2)

    class ConcurrentProvider(CountingProvider):
        def generate_decision(self, context):
            gate.wait(timeout=5)
            return super().generate_decision(context)

    provider = ConcurrentProvider(proposal("east"))
    app.dependency_overrides[agent_provider] = lambda: provider
    first = create_task(client.post(url + SUFFIX, json=payload("first")))
    second = create_task(client.post(url + SUFFIX, json=payload("second")))
    results = [(await task).json() for task in (first, second)]
    assert {result["outcome"] for result in results} == {"applied", "stale"}
    assert (await observe(client, url))["turn"] == 1


async def test_terminal_session_skips_provider(game):
    _, client, url, provider = game
    directions = {"n": "north", "s": "south", "e": "east", "w": "west"}
    route = [
        *"eessww", {"type": "pickup", "item_id": "bronze_key"}, *"eenneessse",
        {"type": "use_item", "item_id": "bronze_key", "target": "bronze_door"}, *"eeewewe",
    ]
    for turn, step in enumerate(route):
        action = {"type": "move", "direction": directions[step]} if isinstance(step, str) else step
        response = await client.post(url + "/actions", json={
            "request_id": f"manual-{turn}", "expected_turn": turn, "action": action,
        })
        assert response.status_code == 200
    response = await client.post(url + SUFFIX, json=payload(expected_turn=len(route)))
    assert response.json()["outcome"] == "terminal"
    assert response.json()["observation"]["status"] == "defeat"
    assert provider.contexts == []
