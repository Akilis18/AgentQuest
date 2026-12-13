"""Replay fixed Agent proposals and compare the resulting public traces."""

import argparse
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from backend.agent.controller import execute_agent_turn
from backend.agent.memory import PROMPT_ACTIONS, PROMPT_OBSTACLES, PROMPT_VISITS
from backend.agent.models import AgentContext, AgentTurnResult
from backend.agent.planning import ROUTE_LIMIT
from backend.agent.prompts import SYSTEM_PROMPT, system_prompt, user_message
from backend.agent.providers.fake_provider import FakeProvider
from backend.api.agent_operations import AgentOperations
from backend.api.schemas import AgentStepRequest
from backend.engine.observations import Observation
from backend.engine.session import GameSessions
from backend.engine.world import load_world

from .report import write_reports
from .scenarios import OBJECTIVE, SCENARIOS


CONFIGURATIONS = {
    "A": {"use_memory": False, "use_planning": False},
    "B": {"use_memory": True, "use_planning": False},
    "C": {"use_memory": True, "use_planning": True},
}
DEFAULT_OUTPUT = Path(__file__).parent / "outputs"
ROOT = Path(__file__).resolve().parents[2]


@dataclass
class Evaluation:
    configuration: str
    checks: list[dict] = field(default_factory=list)
    captures: list[dict] = field(default_factory=list)
    steps: list[dict] = field(default_factory=list)

    @property
    def flags(self) -> dict[str, bool]:
        return CONFIGURATIONS[self.configuration]

    def check(self, name: str, passed: bool | None) -> None:
        status = "not applicable" if passed is None else "pass" if passed else "fail"
        self.checks.append({"assertion": name, "status": status})

    def capture(self, context: AgentContext, phase: str) -> dict:
        system, user = system_prompt(context), user_message(context)
        data = json.loads(user)
        obs = context.observation
        self.check("Original objective preserved in serialized context", data.get("objective") == context.objective)
        self.check("Only public observation fields serialized", data.get("observation") == public_projection(obs))
        expected_keys = {"objective", "observation"}
        if context.last_action_result:
            expected_keys.add("previous_outcome")
        if self.flags["use_memory"]:
            expected_keys.add("memory")
        if self.flags["use_planning"]:
            expected_keys.add("plan")
        self.check("Only configured context fields present", set(data) == expected_keys)
        self.check("Exact pre-memory system prompt", system == SYSTEM_PROMPT if self.configuration == "A" else None)
        self.check("Memory advice is present only when enabled",
                   ("Memory summarizes past public observations." in system) == self.flags["use_memory"])
        self.check("Planning advice is present only when enabled",
                   ("Use the supplied subgoal and known route as advisory context." in system) == self.flags["use_planning"])
        self.check("No synchronization fields in provider context", not (keys_in(data) & {
            "turn", "request_id", "expected_turn", "session_id", "run_id", "generation_id",
            "created_turn", "evidence_turn", "ground_items",
        }))
        memory = context.memory
        plan = context.plan
        self.check("Memory summary is bounded", (
            len(memory.visits) <= PROMPT_VISITS and len(memory.recent_actions) <= PROMPT_ACTIONS
            and len(memory.recent_obstacles) <= PROMPT_OBSTACLES
        ) if memory is not None else None)
        seen_positions = {obs.position} | {tuple(item["observation"]["position"]) for item in self.captures}
        seen_positions.update(tuple(step["after"]["position"]) for step in self.steps)
        self.check("Remembered visits have public position evidence", (
            all(visit.position in seen_positions for visit in memory.visits)
        ) if memory is not None else None)
        self.check("Plan target and route use public evidence", plan_is_public(context) if plan else None)
        capture = {
            "phase": phase, "observation": obs.model_dump(mode="json"),
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "serialized_message_bytes": len(system.encode("utf-8")) + len(user.encode("utf-8")),
            "valid_structured_decision": False,
        }
        self.captures.append(capture)
        return capture

    def summarize(self) -> dict:
        executions = [step["execution"] for step in self.steps if step["execution"]]
        statuses = [entry["status"] for entry in executions]
        sizes = [item["serialized_message_bytes"] for item in self.captures]
        return {
            "flags": self.flags, "checks": self.checks,
            "passed": all(check["status"] != "fail" for check in self.checks),
            "metrics": {
                "fake_provider_calls": len(self.captures),
                "structured_decisions": sum(item["valid_structured_decision"] for item in self.captures),
                "consumed_actions": statuses.count("applied") + statuses.count("blocked"),
                "applied_actions": statuses.count("applied"), "blocked_actions": statuses.count("blocked"),
                "stale_operations": sum(step["outcome"] == "stale" for step in self.steps),
                "replayed_operations": sum(step["receipt_replayed"] for step in self.steps),
                "final_turn": self.steps[-1]["resulting_turn"] if self.steps else None,
                "final_game_status": self.steps[-1]["after"]["status"] if self.steps else None,
                "max_serialized_message_bytes": max(sizes, default=0),
                "total_serialized_message_bytes": sum(sizes),
            },
            "steps": self.steps, "provider_contexts": self.captures,
        }


def public_projection(obs: Observation) -> dict:
    """Independently check the prompt's structural projection, including fog of war."""
    return {
        "position": list(obs.position), "health": obs.health, "status": obs.status.value,
        "inventory": list(obs.inventory),
        "objects": [obj.model_dump(mode="json", exclude_none=True) for obj in obs.objects],
        "visible_tiles": [[*tile.position, tile.tile.value] for tile in obs.tiles if tile.visible],
        "remembered_tiles": [[*tile.position, tile.tile.value] for tile in obs.tiles if not tile.visible],
    }


def keys_in(value: object) -> set[str]:
    if isinstance(value, list):
        return {key for item in value for key in keys_in(item)}
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in keys_in(item)}
    return set()


def plan_is_public(context: AgentContext) -> bool:
    obs, plan = context.observation, context.plan
    assert plan is not None
    tile_at = {tile.position: tile.tile.value for tile in obs.tiles}
    object_ids = {obj.id for obj in obs.objects}
    blockers = {obj.position for obj in obs.objects if obj.status in {"locked", "alert", "armed"}}
    goal = plan.active
    if goal is not None and goal.target is not None:
        if isinstance(goal.target, str) and goal.target not in object_ids:
            return False
        if isinstance(goal.target, tuple) and goal.target not in tile_at:
            return False
    if len(plan.known_route) > ROUTE_LIMIT:
        return False
    for here, there in zip((obs.position, *plan.known_route), plan.known_route):
        if there not in tile_at or tile_at[there] == "#" or there in blockers:
            return False
        if abs(here[0] - there[0]) + abs(here[1] - there[1]) != 1:
            return False
    return True


class RecordingProvider(FakeProvider):
    def __init__(self, evaluation: Evaluation, proposal: dict | None, phase: str,
                 interrupt: Callable[[], None] | None = None):
        super().__init__(json.dumps({"action": proposal, "explanation": "Scripted comparison step."})
                         if proposal else "intentionally invalid fixture")
        self.evaluation = evaluation
        self.phase = phase
        self.interrupt = interrupt
        self.calls = 0

    def generate_decision(self, context):
        self.calls += 1
        captured = self.evaluation.capture(context, self.phase)
        if self.interrupt is not None:
            self.interrupt()
        decision = super().generate_decision(context)
        captured["valid_structured_decision"] = True
        return decision


class Driver:
    def __init__(self, evaluation: Evaluation):
        self.evaluation = evaluation
        self.sessions = GameSessions(load_world())
        self.session_id, self.session = self.sessions.create()
        self.receipts = AgentOperations()

    def inspect_fixture(self, phase: str, context: AgentContext) -> None:
        provider = RecordingProvider(self.evaluation, {"type": "inspect", "target": [3, 6]}, phase)
        provider.generate_decision(context)

    def step(self, proposal: dict | None, *, phase: str = "scripted_prefix", objective: str = OBJECTIVE,
             expected: str = "applied", replay: bool = False,
             interrupt: Callable[[], None] | None = None) -> AgentTurnResult:
        before = self.session.observation()
        provider = RecordingProvider(self.evaluation, proposal, phase, interrupt)
        operation = AgentStepRequest(
            operation_id=f"fixture-{len(self.evaluation.steps) + 1}", expected_turn=before.turn, objective=objective,
        )

        def execute():
            return execute_agent_turn(
                self.sessions, self.session_id, operation.objective, provider,
                expected_turn=operation.expected_turn, **self.evaluation.flags,
            )

        result = self.receipts.run(self.session_id, operation, execute)
        after = self.session.observation()
        if replay:
            receipt = self.receipts.run(self.session_id, operation, execute)
            self.evaluation.check("Receipt replay returns original result and preserves state",
                                  receipt == result and self.session.observation() == after)
        self.evaluation.check(f"{operation.operation_id}: expected {expected}", result.outcome.value == expected)
        self.evaluation.check("One FakeProvider call including any replay", provider.calls == 1)
        self.evaluation.check("Reported observation matches engine", result.observation == after)
        delta = int(expected in {"applied", "blocked"})
        self.evaluation.check("Exactly the expected engine turn delta", (
            result.observed_turn == before.turn and result.resulting_turn == after.turn == before.turn + delta
            and (result.execution is not None) == bool(delta)
        ))
        action = result.decision.action.model_dump(mode="json") if result.decision else None
        self.evaluation.check("Canonical proposal kept unchanged", action == proposal)
        execution = result.execution.model_dump(mode="json", exclude={"request_id"}) if result.execution else None
        self.evaluation.steps.append({
            "operation_id": operation.operation_id, "phase": phase, "observed_turn": result.observed_turn,
            "resulting_turn": result.resulting_turn, "outcome": result.outcome.value, "action": action,
            "execution": execution, "before": before.model_dump(mode="json"), "after": after.model_dump(mode="json"),
            "plan": result.plan.model_dump(mode="json") if result.plan else None, "receipt_replayed": replay,
        })
        return result

    def walk(self, sequence: str, *, phase: str = "scripted_prefix") -> AgentTurnResult:
        directions = dict(n="north", e="east", s="south", w="west")
        for key in sequence:
            result = self.step({"type": "move", "direction": directions[key]}, phase=phase)
        return result


def compare(scenario_ids: tuple[str, ...] = tuple(SCENARIOS)) -> dict:
    scenarios = []
    for identifier in scenario_ids:
        title, scenario = SCENARIOS[identifier]
        evaluations = {}
        for configuration in CONFIGURATIONS:
            evaluation = Evaluation(configuration)
            try:
                scenario(evaluation, Driver(evaluation))
            except Exception as exc:
                evaluation.check(f"Scenario raised {type(exc).__name__}: {exc}", False)
            evaluations[configuration] = evaluation

        reference = evaluations["A"]
        trace = comparable_steps(reference)
        common = [comparable_message(item) for item in reference.captures]
        memory = [json.loads(item["messages"][1]["content"]).get("memory") for item in evaluations["B"].captures]
        for evaluation in evaluations.values():
            evaluation.check("Authoritative transition parity across configurations", comparable_steps(evaluation) == trace)
            evaluation.check("Exact serialized observation and objective parity", [
                comparable_message(item) for item in evaluation.captures
            ] == common)
            if evaluation.configuration == "C":
                evaluation.check("Planning preserves memory-only context exactly", [
                    json.loads(item["messages"][1]["content"]).get("memory") for item in evaluation.captures
                ] == memory)
        scenarios.append({
            "id": identifier, "title": title,
            "configurations": {key: value.summarize() for key, value in evaluations.items()},
        })
    return {"schema_version": 1, "evidence": "scripted_offline_comparison", "scenarios": scenarios}


def comparable_steps(evaluation: Evaluation) -> list[dict]:
    return [{key: value for key, value in step.items() if key != "plan"} for step in evaluation.steps]


def comparable_message(capture: dict) -> str:
    payload = json.loads(capture["messages"][1]["content"])
    payload.pop("memory", None)
    payload.pop("plan", None)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    state = compare()
    state["git_sha"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    state["git_dirty"] = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT).strip())
    write_reports(state, args.output)
    cells = [cell for scenario in state["scenarios"] for cell in scenario["configurations"].values()]
    passed = sum(cell["passed"] for cell in cells)
    print(f"{passed}/{len(cells)} scenario configurations passed. Reports: {args.output}")
    if passed != len(cells):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
