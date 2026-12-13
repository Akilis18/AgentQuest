"""Opt-in observation of supervised Agent turns."""

import json
import os
import subprocess
from datetime import UTC, datetime
from hashlib import sha256
from math import isfinite
from pathlib import Path
from threading import Lock
from uuid import uuid4

from backend.agent.controller import execute_agent_turn
from backend.agent.memory import memory_enabled
from backend.agent.planning import planning_enabled
from backend.agent.models import AgentContext, AgentDecision, AgentTurnError, AgentTurnOutcome, AgentTurnResult
from backend.agent.prompts import SYSTEM_PROMPT
from backend.agent.provider import DecisionProvider
from backend.engine.observations import Observation
from backend.engine.session import GameSession, GameSessions
from backend.engine.world import FORGOTTEN_VAULT_PATH


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "experiments/agent_baseline/config/baseline.json"


def timestamp() -> str:
    return datetime.now(UTC).isoformat()


def git_value(*args: str) -> str | None:
    try:
        return subprocess.check_output(
            ["git", *args], cwd=ROOT, stderr=subprocess.DEVNULL, text=True, timeout=3,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def inference_settings() -> dict:
    try:
        timeout = float(os.getenv("AGENT_TIMEOUT_SECONDS", "30"))
        max_tokens = int(os.getenv("AGENT_MAX_OUTPUT_TOKENS", "500"))
    except ValueError:
        raise ValueError("Baseline needs a numeric timeout and integer token limit.") from None
    if not isfinite(timeout) or timeout <= 0 or max_tokens <= 0:
        raise ValueError("Baseline needs a positive timeout and token limit.")
    return {
        "provider": os.getenv("AGENT_PROVIDER", "groq").strip(),
        "model": os.getenv("AGENT_MODEL", "openai/gpt-oss-20b").strip(),
        "response_mode": os.getenv("AGENT_RESPONSE_MODE", "strict").strip(),
        "timeout_seconds": timeout,
        "max_completion_tokens": max_tokens,
        "reasoning_effort": "low",
        "choices": 1,
        "sdk_retries": 0,
        "memory_enabled": memory_enabled(),
        "planning_enabled": planning_enabled(),
    }


class ObservedProvider:
    def __init__(self, provider: DecisionProvider):
        self.provider = provider
        self.before: Observation | None = None

    def generate_decision(self, context: AgentContext) -> AgentDecision:
        self.before = context.observation
        return self.provider.generate_decision(context)


class BaselineRun:
    def __init__(self, header: dict, session: GameSession):
        self.header = header
        self._session = session
        self._lock = Lock()
        self._steps: list[dict] = []
        self._end: dict | None = None
        self._attempts = 0

    def _finish(self, outcome: str, observation: Observation, *, complete: bool = True) -> None:
        self._end = {
            "kind": "run_end", "run_id": self.header["run_id"], "timestamp": timestamp(),
            "outcome": outcome, "complete": complete,
            "final_turn": observation.turn, "final_status": observation.status.value,
        }

    def finish(self, reason: str) -> dict:
        with self._lock:
            if self._end is None:
                self._finish(reason, self._session.observation())
            return self._progress()

    def _progress(self) -> dict:
        return {
            "run_id": self.header["run_id"], "slot": self.header["slot"],
            "planned_runs": self.header["protocol"]["planned_runs"],
            "max_game_turns": self.header["protocol"]["max_game_turns"],
            "diagnostic_checkpoint_turn": self.header["protocol"]["diagnostic_checkpoint_turn"],
            "objective": self.header["protocol"]["objective"],
            "outcome": self._end["outcome"] if self._end else None,
        }

    def progress(self) -> dict:
        with self._lock:
            return self._progress()

    def export(self) -> str:
        with self._lock:
            rows = [self.header, *self._steps]
            if self._end is not None:
                rows.append(self._end)
            return "".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n" for row in rows)

    def step(
        self, sessions: GameSessions, operation_id: str, expected_turn: int, provider: DecisionProvider
    ) -> AgentTurnResult:
        session_id = self.header["session_id"]
        with self._lock:
            before = self._session.observation()
            if self._end is not None:
                return AgentTurnResult(
                    session_id=session_id, outcome=AgentTurnOutcome.TERMINAL,
                    observed_turn=before.turn, resulting_turn=before.turn, observation=before,
                    error=AgentTurnError(code="baseline_finished", message="This baseline run has ended."),
                )
            measured = ObservedProvider(provider)
            started_at = timestamp()
            try:
                result = execute_agent_turn(
                    sessions, session_id, self.header["protocol"]["objective"], measured,
                    expected_turn=expected_turn, use_memory=False, use_planning=False,
                )
            except Exception:
                self._finish("technical_error", self._session.observation(), complete=False)
                raise
            if measured.before is not None:
                self._attempts += 1
            self._steps.append({
                "kind": "step", "run_id": self.header["run_id"], "operation_id": operation_id,
                "timestamp": started_at, "inference_attempt": self._attempts if measured.before else None,
                "before": (measured.before or before).model_dump(mode="json"),
                **result.model_dump(mode="json", exclude={"plan"}),
            })
            after = result.observation
            if after is None:
                self._finish("technical_error", before, complete=False)
            elif after.status.value in {"victory", "defeat"}:
                self._finish(after.status.value, after)
            elif after.turn >= self.header["protocol"]["max_game_turns"]:
                self._finish("turn_limit", after)
            elif result.outcome in {AgentTurnOutcome.PROVIDER_FAILURE, AgentTurnOutcome.STALE, AgentTurnOutcome.REJECTED}:
                self._finish("technical_error", after)
            return result


class Baselines:
    def __init__(self, sessions: GameSessions):
        self._sessions = sessions
        self._lock = Lock()
        self._runs: dict[str, BaselineRun] = {}
        self._batch_id = str(uuid4())
        self._protocol = json.loads(CONFIG.read_text(encoding="utf-8"))
        self._metadata: dict | None = None
        self._world_hash = sha256(FORGOTTEN_VAULT_PATH.read_bytes()).hexdigest()

    def start(self) -> BaselineRun:
        with self._lock:
            if len(self._runs) >= self._protocol["planned_runs"]:
                raise ValueError("All five baseline slots have been assigned.")
            if any(run.progress()["outcome"] is None for run in self._runs.values()):
                raise ValueError("Finish and export the current baseline run first.")
            settings = inference_settings()
            if settings["memory_enabled"]:
                raise ValueError("The pre-memory baseline requires AGENT_MEMORY_ENABLED=false.")
            if settings["planning_enabled"]:
                raise ValueError("The pre-memory baseline requires AGENT_PLANNING_ENABLED=false.")
            if any(settings[key] != self._protocol[key] for key in ("provider", "model", "response_mode")):
                raise ValueError("Baseline requires Groq, openai/gpt-oss-20b, and strict output.")
            if self._metadata is None:
                dirty = git_value("status", "--porcelain")
                self._metadata = {
                    "git_commit": git_value("rev-parse", "HEAD"), "git_dirty": None if dirty is None else bool(dirty),
                    "world_sha256": self._world_hash, "prompt_sha256": sha256(SYSTEM_PROMPT.encode()).hexdigest(),
                    "inference": settings, "experiment_started_at": timestamp(),
                }
            if settings != self._metadata["inference"]:
                raise ValueError("Inference configuration changed during this baseline batch.")
            session_id, session = self._sessions.create()
            run = BaselineRun({
                "kind": "run_start", "schema_version": 1, "batch_id": self._batch_id, "run_id": str(uuid4()),
                "session_id": session_id, "slot": len(self._runs) + 1, "timestamp": timestamp(),
                "protocol": self._protocol, "metadata": self._metadata,
                "initial": session.observation().model_dump(mode="json"),
            }, session)
            self._runs[session_id] = run
            return run

    def get(self, session_id: str) -> BaselineRun | None:
        with self._lock:
            return self._runs.get(session_id)

    def sessions(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._runs)
