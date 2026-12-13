from typing import Any

from pydantic import TypeAdapter

from backend.engine.observations import Observation

from .models import AgentContext


_PUBLIC_OBSERVATION = TypeAdapter(Observation)


def prompt_context(context: AgentContext) -> dict[str, Any]:
    observation = _PUBLIC_OBSERVATION.dump_python(
        context.observation, mode="json", exclude={"turn"}, exclude_none=True
    )
    tiles = observation.pop("tiles")
    observation["visible_tiles"] = [[*tile["position"], tile["tile"]] for tile in tiles if tile["visible"]]
    observation["remembered_tiles"] = [[*tile["position"], tile["tile"]] for tile in tiles if not tile["visible"]]
    payload = {"objective": context.objective, "observation": observation}
    if (last := context.last_action_result) is not None:
        payload["previous_outcome"] = {"status": last.status.value, "message": last.message}
    if context.memory is not None:
        payload["memory"] = context.memory.model_dump(mode="json")
    if context.plan is not None:
        # Public diagnostics keep evidence turns. They are unnecessary in the prompt.
        turns = {"created_turn", "evidence_turn"}
        payload["plan"] = context.plan.model_dump(mode="json", exclude_none=True, exclude={
            "active": turns, "previous": turns,
        })
    return payload
