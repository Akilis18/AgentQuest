import json
from asyncio import create_task
from pathlib import Path
from threading import Event
from uuid import uuid4

import anyio
import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent.provider import DecisionError, ErrorKind
from backend.agent.providers.fake_provider import FakeProvider
from backend.api.routes import agent_provider
from backend.main import create_app
from experiments.agent_baseline.analyze import aggregate, analyze, write_report


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def collector(monkeypatch):
    monkeypatch.setenv("AGENT_MEMORY_ENABLED", "false")
    monkeypatch.setenv("AGENT_PLANNING_ENABLED", "false")
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        yield app, client


class SavedTrace:
    """Use an already writable workspace location on managed Windows."""

    def __init__(self, content):
        self.path = Path("experiments/agent_baseline/runs") / f"test-{uuid4()}.jsonl"
        self.content = content

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(self.content, encoding="utf-8")
        return self.path

    def __exit__(self, *exc):
        self.path.unlink()


async def start(client):
    response = await client.post("/api/baseline/runs")
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


async def trace(client, session_id):
    response = await client.get(f"/api/baseline/runs/{session_id}/trace")
    assert response.status_code == 200
    return response.text


async def step(client, session_id, turn, operation):
    response = await client.post(f"/api/games/{session_id}/agent/step", json={
        "operation_id": operation, "expected_turn": turn, "objective": "Find the treasure and return safely.",
    })
    assert response.status_code == 200, response.text
    return response.json()


def use_fake(app, direction):
    action = {"type": "move", "direction": direction}
    proposal = json.dumps({"action": action, "explanation": "Synthetic test."})
    app.dependency_overrides[agent_provider] = lambda: FakeProvider(proposal)


async def test_pre_memory_baseline_records_disabled_mode_and_never_sends_memory(collector, monkeypatch):
    app, client = collector
    monkeypatch.setenv("AGENT_MEMORY_ENABLED", "true")
    denied = await client.post("/api/baseline/runs")
    assert denied.status_code == 409
    assert "AGENT_MEMORY_ENABLED=false" in denied.json()["detail"]
    monkeypatch.setenv("AGENT_MEMORY_ENABLED", "false")
    session_id = await start(client)
    header = json.loads((await trace(client, session_id)).splitlines()[0])
    assert header["metadata"]["inference"]["memory_enabled"] is False
    assert header["metadata"]["inference"]["planning_enabled"] is False
    # An already admitted baseline stays frozen even if the environment changes.
    monkeypatch.setenv("AGENT_MEMORY_ENABLED", "true")
    monkeypatch.setenv("AGENT_PLANNING_ENABLED", "true")
    contexts = []

    class Provider(FakeProvider):
        def generate_decision(self, context):
            contexts.append(context)
            return super().generate_decision(context)

    provider = Provider('{"action":{"type":"move","direction":"east"},"explanation":"Synthetic."}')
    app.dependency_overrides[agent_provider] = lambda: provider
    await step(client, session_id, 0, "first")
    await step(client, session_id, 1, "second")
    assert len(contexts) == 2
    assert all(context.memory is None for context in contexts)
    assert all(context.plan is None for context in contexts)
    rows = [json.loads(line) for line in (await trace(client, session_id)).splitlines()]
    assert all("plan" not in row for row in rows)


async def test_pre_memory_baseline_refuses_planning_enabled_start(collector, monkeypatch):
    _, client = collector
    monkeypatch.setenv("AGENT_PLANNING_ENABLED", "true")
    response = await client.post("/api/baseline/runs")
    assert response.status_code == 409
    assert "AGENT_PLANNING_ENABLED=false" in response.json()["detail"]


@pytest.mark.parametrize(("outcome", "engine_status", "turn", "has_decision", "diagnostic"), [
    ("applied", None, 0, False, "applied requires an authoritative engine result"),
    ("blocked", None, 0, False, "blocked requires an authoritative engine result"),
    ("applied", "applied", 0, True, "applied must consume 1 game turn"),
    ("blocked", "blocked", 0, True, "blocked must consume 1 game turn"),
    ("applied", "blocked", 1, True, "controller outcome applied contradicts engine status blocked"),
    ("stale", "rejected", 0, True, "controller outcome stale contradicts engine status rejected"),
    ("applied", "applied", 1, False, "consumed turn has no canonical proposed action"),
])
async def test_analyzer_rejects_contradictory_execution(
    collector, outcome, engine_status, turn, has_decision, diagnostic
):
    app, client = collector
    session_id = await start(client)
    use_fake(app, "east")
    await step(client, session_id, 0, "contradictory")
    header, row = map(json.loads, (await trace(client, session_id)).splitlines())
    row["outcome"] = outcome
    row["resulting_turn"] = row["observation"]["turn"] = turn
    if not turn:
        row["observation"] = row["before"]
    if not has_decision:
        row["decision"] = None
    if engine_status is None:
        row["execution"] = None
        row["inference_attempt"] = None
    else:
        row["execution"].update(status=engine_status, turn=turn)
    with SavedTrace("\n".join(map(json.dumps, (header, row)))) as path:
        with pytest.raises(ValueError, match=f"Operation contradictory: {diagnostic}"):
            analyze(path)


async def test_baseline_rejects_changed_objective_without_inference_or_action(collector):
    app, client = collector
    session_id = await start(client)
    before = (await client.get(f"/api/games/{session_id}")).json()["observation"]
    objective = (await client.get(f"/api/baseline/runs/{session_id}")).json()["objective"]
    assert objective == "Find the treasure and return safely."

    class UncalledProvider(FakeProvider):
        def generate_decision(self, context):
            pytest.fail("A changed objective must not reach the provider.")

    app.dependency_overrides[agent_provider] = lambda: UncalledProvider()
    response = await client.post(f"/api/games/{session_id}/agent/step", json={
        "operation_id": "changed", "expected_turn": 0, "objective": "Find a shortcut instead.",
    })
    assert response.status_code == 409
    assert response.json()["detail"] == "baseline_objective_locked"
    assert (await client.get(f"/api/games/{session_id}")).json()["observation"] == before
    assert (await client.get(f"/api/baseline/runs/{session_id}")).json()["objective"] == objective
    assert len((await trace(client, session_id)).splitlines()) == 1


async def test_analyzer_accepts_stale_operation_without_execution(collector):
    _, client = collector
    session_id = await start(client)
    assert (await step(client, session_id, 1, "stale"))["outcome"] == "stale"
    with SavedTrace(await trace(client, session_id)) as path:
        _, summary = analyze(path)
    assert summary["stale_operations"] == 1
    assert summary["consumed_turns"] == summary["inference_attempts"] == 0


async def test_export_deduplicates_and_keeps_observations_public(collector):
    app, client = collector
    first = await start(client)
    game = f"/api/games/{first}"
    assert (await client.post(game + "/restart")).status_code == 409
    assert (await client.post(game + "/actions", json={
        "request_id": "manual", "expected_turn": 0, "action": {"type": "move", "direction": "east"},
    })).status_code == 409
    assert (await client.post("/api/baseline/runs")).status_code == 409
    for turn, direction in enumerate(("east", "west", "east", "north", "north")):
        use_fake(app, direction)
        await step(client, first, turn, f"op-{turn}")
    await step(client, first, 4, "op-4")
    app.dependency_overrides[agent_provider] = lambda: FakeProvider("malformed")
    assert (await step(client, first, 5, "invalid"))["outcome"] == "invalid_decision"
    app.dependency_overrides[agent_provider] = lambda: FakeProvider(
        error=DecisionError(ErrorKind.SERVICE, "private provider diagnostic"),
    )
    assert (await step(client, first, 5, "failure"))["outcome"] == "provider_failure"
    exported = await trace(client, first)
    assert not any(key in exported for key in ("GROQ_API_KEY", "ground_items", "vault_treasure", "private provider diagnostic"))
    rows = exported.splitlines()
    assert len(rows) == 9
    # An exact duplicate imported from an exported stream also counts once.
    with SavedTrace("\n".join([*rows[:-1], rows[-2], rows[-1]])) as saved:
        record = analyze(saved)
    _, measured = record
    assert (measured["inference_attempts"], measured["consumed_turns"]) == (7, 5)
    assert (measured["applied_actions"], measured["blocked_actions"]) == (3, 2)
    assert (measured["repeated_actions"], measured["repeated_blocked_actions"], measured["movement_loops"]) == (1, 1, 1)
    assert (measured["visited_positions"], measured["discovered_tiles"]) == (2, 8)
    assert (measured["invalid_decisions"], measured["provider_errors"]) == (1, 1)
    assert measured["outcome"] == "technical_error" and measured["trace_complete"]
    assert measured["total_tokens"] is None and measured["average_latency_ms"] is None

    next_run = await start(client)
    assert next_run != first
    with SavedTrace(await trace(client, next_run)) as saved:
        incomplete = analyze(saved)
    assert not incomplete[1]["trace_complete"]
    assert incomplete[1]["outcome"] == "technical_error"
    totals = aggregate([record, incomplete])
    assert totals["missing_slots"] == [3, 4, 5]
    assert totals["completion_rate_over_planned"] == 0
    assert totals["mean_turns_by_outcome_complete_traces"]["technical_error"] == 5
    directory = Path("experiments/agent_baseline/summaries") / f"test-{uuid4()}"
    try:
        write_report([incomplete, record], directory)
        assert (directory / "aggregate.csv").read_text(encoding="utf-8").count("\n") == 3
        assert "Diagnostic indicators" in (directory / "aggregate.md").read_text(encoding="utf-8")
    finally:
        for artifact in directory.glob("*"):
            artifact.unlink()
        if directory.exists():
            directory.rmdir()


async def test_budget_counts_blocked_turns_and_stops_before_new_inference(collector):
    app, client = collector
    session_id = await start(client)
    use_fake(app, "north")
    for turn in range(80):
        result = await step(client, session_id, turn, str(turn))
        assert result["outcome"] == "blocked"
        if turn == 39:
            progress = (await client.get(f"/api/baseline/runs/{session_id}")).json()
            assert progress["outcome"] is None
            assert (progress["diagnostic_checkpoint_turn"], progress["max_game_turns"]) == (40, 80)
            app.dependency_overrides[agent_provider] = lambda: FakeProvider("invalid JSON")
            invalid = await step(client, session_id, 40, "invalid-at-checkpoint")
            assert (invalid["outcome"], invalid["resulting_turn"]) == ("invalid_decision", 40)
            use_fake(app, "north")
    assert (await step(client, session_id, 80, "over-limit"))["outcome"] == "terminal"
    assert (await step(client, session_id, 79, "79"))["outcome"] == "blocked"
    with SavedTrace(await trace(client, session_id)) as saved:
        header, summary = analyze(saved)
    assert (header["protocol"]["diagnostic_checkpoint_turn"], header["protocol"]["max_game_turns"]) == (40, 80)
    assert summary["outcome"] == "turn_limit"
    assert summary["consumed_turns"] == summary["blocked_actions"] == 80
    assert summary["inference_attempts"] == 81
    assert summary["checkpoint"]["inference_attempts"] == 40
    assert summary["checkpoint"]["position"] == (3, 6)
    assert aggregate([(header, summary)])["checkpoint_reached_runs"] == 1


async def test_documented_guard_route_wins_within_amended_budget(collector):
    app, client = collector
    session_id = await start(client)
    route = [
        *"ddssaas", {"type": "pickup", "item_id": "decoy"}, *"wddwwddwwwdd", "d",
        {"type": "use_item", "item_id": "decoy", "target": "vault_guard"}, *"ddddsssdd",
        {"type": "pickup", "item_id": "vault_treasure"}, *"aawwwaaaaaasssaaaaaa",
    ]
    directions = dict(w="north", a="west", s="south", d="east")
    for turn, instruction in enumerate(route):
        action = {"type": "move", "direction": directions[instruction]} if isinstance(instruction, str) else instruction
        provider = FakeProvider(json.dumps({"action": action, "explanation": "Deterministic fixture."}))
        app.dependency_overrides[agent_provider] = lambda: provider
        result = await step(client, session_id, turn, f"route-{turn}")
        assert result["outcome"] == ("blocked" if turn == 20 else "applied")
    with SavedTrace(await trace(client, session_id)) as saved:
        _, summary = analyze(saved)
    assert (summary["outcome"], summary["consumed_turns"]) == ("victory", 52)
    assert summary["checkpoint"]["game_status"] == "in_progress"
    assert summary["checkpoint"]["treasure_observed"] is True


async def test_pending_retry_does_not_add_an_inference_attempt(collector):
    app, client = collector
    session_id = await start(client)
    started, release = Event(), Event()

    class WaitingProvider(FakeProvider):
        def generate_decision(self, context):
            started.set()
            assert release.wait(5)
            return super().generate_decision(context)

    provider = WaitingProvider('{"action":{"type":"move","direction":"east"},"explanation":"Synthetic."}')
    app.dependency_overrides[agent_provider] = lambda: provider
    operation = create_task(step(client, session_id, 0, "pending"))
    try:
        assert await anyio.to_thread.run_sync(started.wait, 5)
        retry = await client.post(f"/api/games/{session_id}/agent/step", json={
            "operation_id": "pending", "expected_turn": 0, "objective": "Find the treasure and return safely.",
        })
        assert retry.status_code == 409 and retry.json()["detail"] == "agent_operation_pending"
    finally:
        release.set()
        await operation
    with SavedTrace(await trace(client, session_id)) as saved:
        _, summary = analyze(saved)
    assert summary["inference_attempts"] == summary["consumed_turns"] == 1
    assert not summary["trace_complete"]


@pytest.mark.parametrize("status", ["victory", "defeat"])
async def test_analyzer_classifies_synthetic_public_terminal_states(collector, status):
    app, client = collector
    session_id = await start(client)
    use_fake(app, "east")
    await step(client, session_id, 0, "one")
    rows = [json.loads(line) for line in (await trace(client, session_id)).splitlines()]
    rows[1]["observation"]["status"] = status
    rows.append({
        "kind": "run_end", "run_id": rows[0]["run_id"], "outcome": status,
        "complete": True, "final_turn": 1, "final_status": status,
    })
    with SavedTrace("".join(json.dumps(row) + "\n" for row in rows)) as saved:
        result = analyze(saved)
    assert result[1]["outcome"] == status
    assert aggregate([result])["completion_rate_over_planned"] == (0.2 if status == "victory" else 0)
