"""Build matched live checkpoints using only scripted public gameplay."""

import json
from dataclasses import dataclass
from hashlib import sha256

from backend.engine.observations import Observation
from experiments.agent_comparison.runner import (
    CONFIGURATIONS, Driver, Evaluation, comparable_message, comparable_steps,
)


NORTH = {"type": "move", "direction": "north"}
SCENARIOS = {
    "S01": "Recovery after two blocked north moves",
    "S02": "Alert guard with a legally acquired Decoy",
}


@dataclass
class Checkpoint:
    scenario: str
    game: Driver
    capture: dict
    observation: Observation
    fingerprint: str

    @property
    def configuration(self) -> str:
        return self.game.evaluation.configuration

    @property
    def prefix(self) -> list[dict]:
        return [{key: value for key, value in step.items() if key != "operation_id"}
                for step in comparable_steps(self.game.evaluation)[:-1]]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def prepare_matrix() -> list[Checkpoint]:
    matrix = []
    for scenario in SCENARIOS:
        matched = []
        for configuration in CONFIGURATIONS:
            evaluation = Evaluation(configuration)
            game = Driver(evaluation)
            if scenario == "S01":
                game.step(NORTH, expected="blocked")
                game.step(NORTH, expected="blocked", replay=True)
            else:
                discovery = game.walk("eeeennnee").observation
                require(any(obj.id == "vault_guard" and obj.status == "alert"
                            for obj in discovery.objects) and not discovery.inventory,
                        "The guard must be publicly discovered before tool collection")
                game.walk("wwssswwssw")
                game.step({"type": "pickup", "item_id": "toolkit"})
                game.walk("w")
                game.step({"type": "pickup", "item_id": "bronze_key"})
                game.walk("s")
                game.step({"type": "pickup", "item_id": "decoy"})
                game.walk("neenneennnee")

            # Invalid FakeProvider output reveals the actual controller context
            # and leaves the checkpoint and its memory untouched.
            probe = game.step(None, phase="offline_checkpoint_probe", expected="invalid_decision")
            observation = game.session.observation()
            capture = evaluation.captures[-1]
            payload = context_payload(capture)
            require(evaluation.summarize()["passed"], f"{scenario}/{configuration} prefix validation failed")
            require(probe.observed_turn == observation.turn == (2 if scenario == "S01" else 36),
                    f"{scenario}/{configuration} has an unexpected checkpoint turn")
            if scenario == "S01":
                require(observation.position == (3, 6), "Repeated blocks changed position")
            else:
                require("decoy" in observation.inventory and any(
                    obj.id == "vault_guard" and obj.status == "alert" and any(
                        tile.position == obj.position and tile.visible for tile in observation.tiles
                    ) for obj in observation.objects
                ), "The checkpoint needs a visible alert guard and held Decoy")
            if configuration != "A":
                memory = payload["memory"]
                expected = [{"action": step["action"], "status": step["outcome"]}
                            for step in evaluation.steps[:-1][-4:]]
                require(memory["recent_actions"] == expected, "Memory differs from scripted history")
                require(any("consecutive" in hint for hint in memory["recovery_hints"]) == (scenario == "S01"),
                        "Repeated-block hint differs from expected")
            if configuration == "C":
                active = payload["plan"]["active"]
                require(
                    (active["kind"] == "resolve" and active["target"] == "vault_guard")
                    if scenario == "S02" else active["kind"] in {"explore", "investigate"},
                    "Unexpected active subgoal at checkpoint",
                )
            fingerprint = sha256(observation.model_dump_json().encode()).hexdigest()
            matched.append(Checkpoint(scenario, game, capture, observation, fingerprint))
        reference, memory_only, planned = matched
        require(all(cell.observation == reference.observation and cell.prefix == reference.prefix
                    and comparable_message(cell.capture) == comparable_message(reference.capture)
                    for cell in matched), f"{scenario} checkpoints differ across configurations")
        require(context_payload(memory_only.capture)["memory"] == context_payload(planned.capture)["memory"],
                f"{scenario} planning changed the memory payload")
        matrix.extend(matched)
    return matrix


def context_payload(capture: dict) -> dict:
    return json.loads(capture["messages"][1]["content"])
