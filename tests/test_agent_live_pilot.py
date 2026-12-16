import csv
import json
import sys
from contextlib import contextmanager

import httpx
import pytest
from groq import Groq

from backend.agent.providers.groq_provider import GroqProvider
from experiments.agent_comparison.runner import keys_in
from experiments.agent_live_pilot import runner
from experiments.agent_live_pilot.report import write_reports
from experiments.agent_live_pilot.scenarios import context_payload, prepare_matrix


@pytest.fixture
def output(tmp_path):
    return tmp_path / "pilot"


def manifest(matrix):
    return {"experiment_id": "offline-test", "git_sha": "mock-sha", "git_dirty": False,
            "inference": {"model": "openai/gpt-oss-20b"}, "matrix": [runner.describe(cell) for cell in matrix]}


def read_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@contextmanager
def mocked_groq(handler):
    with Groq(api_key="test-only-key", max_retries=0,
              http_client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)) as client:
        yield GroqProvider(client, model="openai/gpt-oss-20b", max_output_tokens=500, response_mode="strict")


def completion(action):
    proposal = {"action": action, "explanation": "A test-only-key explanation."}
    return httpx.Response(200, json={
        "id": "mock", "object": "chat.completion", "created": 0, "model": "openai/gpt-oss-20b",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": json.dumps(proposal)}}],
    })


def test_default_dry_run_skips_provider_and_disk(monkeypatch, output, capsys):
    def prohibited(*args, **kwargs):
        pytest.fail("dry-run attempted to configure Groq")

    monkeypatch.setattr(runner, "Groq", prohibited)
    monkeypatch.setattr(runner, "groq_settings", prohibited)
    monkeypatch.setattr(sys, "argv", ["pilot", "--output", str(output)])
    runner.main()
    text = capsys.readouterr().out
    assert "6/6 checkpoints validated" in text and "Groq calls: 0" in text
    assert all(f"S0{scenario}/{config}" in text for scenario in (1, 2) for config in "ABC")
    assert not output.exists()


def test_public_checkpoint_equivalence_and_isolation(monkeypatch):
    monkeypatch.setenv("AGENT_MEMORY_ENABLED", "true")
    monkeypatch.setenv("AGENT_PLANNING_ENABLED", "true")
    matrix = prepare_matrix()
    for a, b, c in (matrix[:3], matrix[3:]):
        assert a.fingerprint == b.fingerprint == c.fingerprint
        assert len({cell.game.session_id for cell in (a, b, c)}) == 3
        payloads = [context_payload(cell.capture) for cell in (a, b, c)]
        assert "memory" not in payloads[0] and "plan" not in payloads[0]
        assert "plan" not in payloads[1]
        assert payloads[1]["memory"] == payloads[2]["memory"]
        for cell, payload in zip((a, b, c), payloads):
            assert not keys_in(payload) & {"session_id", "expected_turn", "request_id", "ground_items"}
            assert len(cell.game.session.history()) == len(cell.prefix) == cell.observation.turn
            assert "vault_treasure" not in json.dumps(payload)


def test_six_actual_attempts_receipts_failures_scores_and_reports(output):
    matrix = prepare_matrix()
    metadata = manifest(matrix)
    seen = []
    actions = [
        {"type": "move", "direction": "east"},
        {"type": "move", "direction": "north"},
        {"type": "move", "direction": "south"},
        {"type": "use_item", "item_id": "decoy", "target": "vault_guard"},
    ]

    def handle(request):
        index = len(seen)
        cell = matrix[index]
        started = read_lines(output / f"1-{cell.scenario}-{cell.configuration}.started.jsonl")
        body = json.loads(request.content)
        assert body["messages"] == started[0]["messages"] == cell.capture["messages"]
        assert body["n"] == 1 and body["reasoning_effort"] == "low"
        seen.append(body)
        if index == 4:
            raise httpx.ReadTimeout("private timeout detail", request=request)
        if index == 5:
            return httpx.Response(500, json={"error": "private failure detail"})
        return completion(actions[index])

    with mocked_groq(handle) as provider:
        assert runner.execute_batch(output, matrix, metadata, provider, secret="test-only-key") == 6
        assert runner.execute_batch(output, prepare_matrix(), metadata, provider) == 0
    assert len(seen) == len(read_lines(output / "ledger.jsonl")) == 6
    results = read_lines(output / "results.jsonl")
    assert [r["outcome"] for r in results] == ["applied", "blocked", "blocked", "applied",
                                               "provider_failure", "provider_failure"]
    assert [r["resulting_turn"] for r in results] == [3, 3, 3, 37, 36, 36]
    assert [r["score"]["useful"] for r in results] == [True, False, False, True, None, None]
    assert results[1]["score"]["repeated_known_failure"] is True
    assert results[2]["score"]["repeated_known_failure"] is False
    assert results[3]["score"]["observed_progress"]["obstacle_resolved"]
    assert [r["failure"]["code"] for r in results[4:]] == ["timeout", "service"]
    assert all(r["receipt_replayed"] and r["usage"] is None and r["latency_ms"] >= 0 for r in results)
    assert not any("request_id" in keys_in(record) for record in results)
    raw = (output / "results.jsonl").read_text(encoding="utf-8")
    assert "test-only-key" not in raw and "private failure detail" not in raw
    with (output / "comparison.csv").open(newline="", encoding="utf-8") as rows:
        assert all(row["total_tokens"] == "" for row in csv.DictReader(rows))
    assert "obstacle_resolved" in (output / "report.md").read_text(encoding="utf-8")


def test_interrupted_slots_are_spent_and_repeat_is_separately_bounded(output):
    matrix = prepare_matrix()
    metadata = manifest(matrix)
    calls = 0

    def handle(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise KeyboardInterrupt
        return completion({"type": "inspect", "target": [3, 6]})

    with mocked_groq(handle) as provider:
        with pytest.raises(KeyboardInterrupt):
            runner.execute_batch(output, matrix, metadata, provider)
        assert (output / "1-S01-A.started.jsonl").is_file()
        assert not (output / "1-S01-A.result.json").exists()
        write_reports(output)
        assert "indeterminate" in (output / "report.md").read_text(encoding="utf-8")
        with pytest.raises(RuntimeError, match="initial six slots"):
            runner.execute_batch(output, prepare_matrix(), metadata, provider, repeat=True)
        # A crash while writing another slot reservation must fail closed too.
        (output / "1-S01-B.started.jsonl").write_text("{", encoding="utf-8")
        assert runner.execute_batch(output, prepare_matrix(), metadata, provider) == 4
        assert runner.execute_batch(output, prepare_matrix(), metadata, provider, repeat=True) == 6
        assert runner.execute_batch(output, prepare_matrix(), metadata, provider, repeat=True) == 0
        with pytest.raises(RuntimeError, match="manifest differs"):
            runner.execute_batch(output, prepare_matrix(), metadata | {"inference": {}}, provider)
    assert calls == 11
    assert len(read_lines(output / "ledger.jsonl")) == 12
    assert len(read_lines(output / "results.jsonl")) == 10


def test_explicit_cli_preserves_settings_without_retries_or_redirects(monkeypatch, output):
    requests = []

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(307, headers={"Location": "https://example.invalid/redirect"})
        if len(requests) == 2:
            return completion({"type": "move", "direction": "diagonal"})
        body = completion({"type": "move", "direction": "east"}).json()
        body["usage"] = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
        return httpx.Response(200, json=body)

    def client(**kwargs):
        assert kwargs == {"follow_redirects": False, "trust_env": False}
        return httpx.Client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(runner, "DefaultHttpxClient", client)
    monkeypatch.setenv("GROQ_API_KEY", "test-only-key")
    monkeypatch.setenv("GROQ_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("AGENT_PROVIDER", "groq")
    monkeypatch.setenv("AGENT_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setenv("AGENT_RESPONSE_MODE", "strict")
    monkeypatch.setenv("AGENT_MAX_OUTPUT_TOKENS", "444")
    monkeypatch.setenv("AGENT_TIMEOUT_SECONDS", "10")
    monkeypatch.setattr(sys, "argv", ["pilot", "--live", "--batch", "mock", "--output", str(output)])
    runner.main()

    assert len(requests) == 6 and {str(r.url.host) for r in requests} == {"api.groq.com"}
    assert {json.loads(r.content)["max_completion_tokens"] for r in requests} == {444}
    assert all(r.extensions["timeout"]["read"] == 10 for r in requests)
    rows = read_lines(output / "mock" / "results.jsonl")
    assert rows[0]["outcome"] == "provider_failure"
    assert rows[1]["score"]["canonical_validation"] == "invalid"
    assert rows[1]["resulting_turn"] == rows[1]["observed_turn"]
    assert rows[2]["usage"]["total_tokens"] == 120


def test_reservation_write_failure_halts_before_inference(monkeypatch, output):
    write_reservation = runner.reserve

    def fail_on_call_reservation(path, record):
        if path.name.endswith(".started.jsonl"):
            path.touch(exist_ok=False)
            raise OSError("simulated durable write failure")
        return write_reservation(path, record)

    def unexpected_request(request):
        pytest.fail("provider contacted without a durable reservation")

    matrix = prepare_matrix()
    monkeypatch.setattr(runner, "reserve", fail_on_call_reservation)
    with mocked_groq(unexpected_request) as provider:
        with pytest.raises(RuntimeError, match="failed before inference reservation"):
            runner.execute_batch(output, matrix, manifest(matrix), provider)
    assert [path.name for path in output.glob("*.started.jsonl")] == ["1-S01-A.started.jsonl"]
