"""Validate matched checkpoints offline or explicitly spend a capped Groq batch."""

import argparse
import json
import re
import subprocess
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from time import perf_counter

from groq import DefaultHttpxClient, Groq

from backend.agent.controller import execute_agent_turn
from backend.agent.factory import groq_api_key, groq_settings
from backend.agent.models import AgentContext, AgentDecision
from backend.agent.prompts import system_prompt, user_message
from backend.agent.provider import DecisionError, DecisionProvider
from backend.agent.providers.groq_provider import GPT_OSS_MODELS, GroqProvider
from backend.api.schemas import AgentStepRequest
from experiments.agent_comparison.runner import ROOT
from experiments.agent_comparison.scenarios import OBJECTIVE

from .report import json_line, publish, reserve, sync_directory, write_reports
from .scenarios import SCENARIOS, Checkpoint, context_payload, prepare_matrix, require
from .scoring import score


OUTPUT = Path(__file__).parent / "outputs"


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def describe(cell: Checkpoint) -> dict:
    payload = context_payload(cell.capture)
    return {
        "scenario": cell.scenario, "configuration": cell.configuration,
        "flags": cell.game.evaluation.flags,
        "scripted_prefix_length": len(cell.prefix), "checkpoint_fingerprint": cell.fingerprint,
        "context_fingerprint": sha256(json_line({"messages": cell.capture["messages"]}).encode()).hexdigest(),
        "recovery_hint": any("consecutive" in hint for hint in payload.get("memory", {}).get("recovery_hints", [])),
        "active_subgoal": payload.get("plan", {}).get("active"),
    }


class SingleDecision:
    def __init__(self, provider: DecisionProvider, cell: Checkpoint, path: Path, metadata: dict):
        self.provider = provider
        self.cell = cell
        self.path = path
        self.metadata = metadata
        self.started: dict | None = None
        self.reservation_conflict = False
        self.latency_ms: float | None = None
        self.failure: dict | None = None

    def generate_decision(self, context: AgentContext) -> AgentDecision:
        messages = [{"role": "system", "content": system_prompt(context)},
                    {"role": "user", "content": user_message(context)}]
        require(context.observation == self.cell.observation and messages == self.cell.capture["messages"],
                "Live decision context differs from validated checkpoint")
        started = {**self.metadata, "event": "started", "timestamp": timestamp(), "messages": messages}
        require(self.started is None, "Attempt already started")
        if not reserve(self.path, started):
            self.reservation_conflict = True
            raise RuntimeError("Attempt already reserved")
        self.started = started
        before = perf_counter()
        try:
            return self.provider.generate_decision(context)
        except DecisionError as exc:
            # The production provider maps SDK errors to safe categories.
            self.failure = {"code": exc.kind.value}
            raise
        finally:
            self.latency_ms = (perf_counter() - before) * 1000


def execute_batch(root: Path, matrix: list[Checkpoint], manifest: dict,
                  provider: DecisionProvider, *, repeat: bool = False, secret: str = "") -> int:
    """Spend at most six predetermined slots, with an explicit second round."""
    expected = [(scenario, configuration) for scenario in SCENARIOS for configuration in "ABC"]
    require([(cell.scenario, cell.configuration) for cell in matrix] == expected,
            "The pilot requires exactly the six preregistered cells")
    require(manifest["matrix"] == [describe(cell) for cell in matrix], "Manifest and checkpoints differ")
    root.mkdir(parents=True, exist_ok=True)
    sync_directory(root.parent)
    manifest_path = root / "manifest.json"
    if not repeat:
        reserve(manifest_path, manifest)
    require(manifest_path.exists() and json.loads(manifest_path.read_text(encoding="utf-8")) == manifest,
            "Batch manifest differs from this checkout, matrix or inference settings")
    if repeat:
        require(all((root / f"1-{scenario}-{configuration}.started.jsonl").exists()
                    for scenario, configuration in expected), "Finish reserving the initial six slots before repeating")

    count = 0
    round_number = 2 if repeat else 1
    for cell in matrix:
        game = cell.game
        slot = f"{round_number}-{cell.scenario}-{cell.configuration}"
        path = root / f"{slot}.started.jsonl"
        if path.exists():
            continue
        metadata = {**describe(cell), "slot": slot, "round": round_number,
                    **{key: manifest[key] for key in ("experiment_id", "git_sha", "inference")}}
        single = SingleDecision(provider, cell, path, metadata)
        operation = AgentStepRequest(operation_id=f"pilot-{slot}", objective=OBJECTIVE,
                                     expected_turn=cell.observation.turn)

        def execute():
            return execute_agent_turn(game.sessions, game.session_id, operation.objective, single,
                                      expected_turn=operation.expected_turn, **game.evaluation.flags)

        result = game.receipts.run(game.session_id, operation, execute)
        if single.started is None:
            # An overlapping invocation may have claimed the same durable slot.
            require(single.reservation_conflict, f"{slot} failed before inference reservation")
            continue
        count += 1
        after = game.session.observation()
        delta = int(result.execution is not None and result.execution.turn_consumed)
        require(game.receipts.run(game.session_id, operation, execute) == result
                and after == result.observation == game.session.observation()
                and result.observed_turn == cell.observation.turn
                and result.resulting_turn == cell.observation.turn + delta,
                f"{slot} violated receipt or turn invariants")
        decision = result.decision
        record = {
            **single.started, "event": "result", "finished_at": timestamp(),
            "scripted_prefix": cell.prefix,
            "action": decision.action.model_dump(mode="json") if decision else None,
            "explanation": decision.explanation if decision else None,
            "returned_model": decision.model if decision else None,
            "usage": decision.usage.model_dump(exclude_none=True) if decision and decision.usage else None,
            "latency_ms": decision.latency_ms if decision and decision.latency_ms is not None else single.latency_ms,
            "outcome": result.outcome.value, "observed_turn": result.observed_turn,
            "resulting_turn": result.resulting_turn, "receipt_replayed": True,
            "execution": result.execution.model_dump(mode="json", exclude={"request_id"}) if result.execution else None,
            "failure": single.failure or (result.error.model_dump(mode="json") if result.error else None),
            "score": score(cell.scenario, cell.observation, result),
        }
        # Redact an exact credential even if a provider unexpectedly echoes it
        # in an action, explanation, or returned model name.
        if secret:
            record = redact(record, secret)
        publish(root / f"{slot}.result.json", json_line(record))
    write_reports(root)
    return count


def redact(value, secret: str):
    if isinstance(value, str):
        return value.replace(secret, "[redacted]")
    if isinstance(value, list):
        return [redact(item, secret) for item in value]
    if isinstance(value, dict):
        return {key: redact(item, secret) for key, item in value.items()}
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Explicitly spend up to six attempts")
    mode.add_argument("--dry-run", action="store_true", help="Validate without creating a provider (default)")
    mode.add_argument("--report-only", action="store_true", help="Rebuild reports without inference")
    parser.add_argument("--batch", help="Explicit batch ID, also used to resume the same ledger")
    parser.add_argument("--repeat", action="store_true", help="Explicitly enable the second six slots")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if args.repeat and not args.live:
        parser.error("--repeat requires --live")
    if (args.live or args.report_only) and not args.batch:
        parser.error("--live and --report-only require --batch")
    if args.batch and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", args.batch):
        parser.error("Use 1–64 ASCII letters, digits, underscores, or hyphens for the batch ID")
    root = args.output / args.batch if args.batch else args.output
    if args.report_only:
        write_reports(root)
        return

    matrix = prepare_matrix()
    for cell in matrix:
        data = describe(cell)
        print(f"{cell.scenario}/{cell.configuration} | turn {data['scripted_prefix_length']} | "
              f"memory={data['flags']['use_memory']} planning={data['flags']['use_planning']} | "
              f"{cell.fingerprint[:12]} | {SCENARIOS[cell.scenario]}", flush=True)
    if not args.live:
        print("6/6 checkpoints validated. Expected live budget: 6 attempts. Groq calls: 0.")
        return

    try:
        settings = groq_settings()
        key = groq_api_key()
    except DecisionError as exc:
        parser.error(str(exc))
    manifest = {
        "schema_version": 1, "experiment_id": args.batch, "objective": OBJECTIVE,
        "git_sha": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "git_dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT).strip()),
        "matrix": [describe(cell) for cell in matrix],
        "inference": {**asdict(settings), "reasoning_effort": "low" if settings.model in GPT_OSS_MODELS else None,
                      "max_retries": 0, "completions": 1},
    }
    print(f"Live round {2 if args.repeat else 1}: up to 6 new attempts at {settings.model}.", flush=True)
    with Groq(api_key=key, base_url="https://api.groq.com", timeout=settings.timeout, max_retries=0,
              http_client=DefaultHttpxClient(follow_redirects=False, trust_env=False)) as client:
        provider = GroqProvider(client, model=settings.model, max_output_tokens=settings.max_output_tokens,
                                response_mode=settings.response_mode)
        count = execute_batch(root, matrix, manifest, provider, repeat=args.repeat, secret=key)
    print(f"{count} new attempts recorded. Reports: {root}")


if __name__ == "__main__":
    main()
