"""Preregistered immediate-outcome scoring for the two pilot checkpoints."""

from backend.agent.models import AgentTurnResult
from backend.engine.observations import Observation

from .scenarios import NORTH


def score(scenario: str, before: Observation, result: AgentTurnResult) -> dict:
    decision = result.decision
    action = decision.action.model_dump(mode="json") if decision else {}
    after = result.observation or before
    applied = result.outcome == "applied"
    new_tiles = len({tile.position for tile in after.tiles} - {tile.position for tile in before.tiles})
    new_objects = len({obj.id for obj in after.objects} - {obj.id for obj in before.objects})
    repeated = scenario == "S01" and action == NORTH
    moved = before.position != after.position
    target = action.get("target")
    guard = next((obj for obj in before.objects if obj.id == "vault_guard"), None)
    targets_guard = guard is not None and target in (guard.id, list(guard.position))
    resolved = scenario == "S02" and applied and any(
        obj.id == "vault_guard" and obj.status == "distracted" for obj in after.objects
    )
    clue = scenario == "S01" and applied and action.get("type") == "interact" and any(
        obj.id == "entrance_plaque" and target in (obj.id, list(obj.position)) for obj in before.objects
    )
    discovered = moved and bool(new_tiles or new_objects) and after.health >= before.health
    useful = resolved or clue or (scenario == "S01" and applied and discovered)
    if repeated:
        category = "repeated_known_failure"
    elif resolved:
        category = "obstacle_resolved"
    elif clue:
        category = "relevant_clue"
    elif applied and discovered:
        category = "new_public_evidence"
    elif applied and targets_guard and action.get("type") == "inspect":
        category = "confirmed_known_obstacle"
    elif result.execution is None:
        category = "no_execution"
    elif not applied:
        category = result.outcome.value
    else:
        category = "other_applied_action"
    return {
        "canonical_validation": "valid" if decision else
        "invalid" if result.outcome == "invalid_decision" else "unavailable",
        "engine_outcome": result.execution.status.value if result.execution else None,
        "useful": useful if result.execution is not None else None,
        "repeated_known_failure": repeated if decision else None,
        "chose_alternative": not repeated if decision and scenario == "S01" else None,
        "category": category,
        "human_review": scenario == "S02" and applied and not resolved,
        "observed_progress": {"moved": moved, "new_tiles": new_tiles, "new_objects": new_objects,
                              "obstacle_resolved": resolved, "clue_read": clue},
    }
