"""Bounded, public-only history keyed by the engine's run identity."""

import os
from collections import deque
from threading import Lock
from weakref import WeakKeyDictionary

from backend.engine.models import Action, ActionResult, ActionStatus, Coordinate, Definition, Direction, KnownObject, MoveAction
from backend.engine.observations import Observation, ObservedTile
from backend.engine.session import RunIdentity

from .planning import PlanState


VISIT_LIMIT = 64
TILE_LIMIT = 128
OBJECT_LIMIT = 32
HISTORY_LIMIT = 12
PROMPT_VISITS = 8
PROMPT_ACTIONS = 4
PROMPT_OBSTACLES = 4
PROMPT_ACTION_BYTES = 256

# These are public engine result messages.
_MOVE_BLOCKERS = {
    "Terrain blocks the way.": "terrain",
    "A locked door blocks the way.": "locked door",
    "An alert guard blocks the way.": "alert guard",
}


class Visit(Definition):
    position: Coordinate
    count: int


class Attempt(Definition):
    action: Action
    status: ActionStatus


class Obstacle(Definition):
    origin: Coordinate
    direction: Direction
    reported_blocker: str


class MemorySummary(Definition):
    visits: tuple[Visit, ...]
    remembered_tile_count: int
    remembered_object_count: int
    recent_actions: tuple[Attempt, ...]
    recent_obstacles: tuple[Obstacle, ...]
    recovery_hints: tuple[str, ...]


class RunMemory:
    def __init__(self, initial: Observation):
        self.position = initial.position
        self.turn = initial.turn
        self.visits = {initial.position: 1}
        self.recent: deque[Attempt] = deque(maxlen=HISTORY_LIMIT)
        self.obstacles: deque[Obstacle] = deque(maxlen=PROMPT_OBSTACLES)
        self.navigation: deque[Coordinate] = deque([initial.position], maxlen=4)
        self.block_streak = 0
        self.plan = PlanState()
        self.tiles: tuple[ObservedTile, ...]
        self.objects: tuple[KnownObject, ...]
        self._remember(initial)

    def _remember(self, observation: Observation) -> None:
        # The public observer already retains discovered tiles and last-seen
        # objects. Prioritize current visibility when keeping a bounded copy.
        visible = {tile.position for tile in observation.tiles if tile.visible}
        self.tiles = tuple(sorted(observation.tiles, key=lambda tile: (not tile.visible, tile.position))[:TILE_LIMIT])
        self.objects = tuple(sorted(
            observation.objects, key=lambda item: (item.position not in visible, item.id)
        )[:OBJECT_LIMIT])

    def _visit(self, position: Coordinate) -> None:
        self.visits[position] = self.visits.pop(position, 0) + 1
        if len(self.visits) > VISIT_LIMIT:
            del self.visits[next(iter(self.visits))]

    def record(
        self, before: Observation, after: Observation, action: Action, result: ActionResult,
    ) -> None:
        if not result.turn_consumed or result.turn <= self.turn or result.turn != after.turn:
            return
        if before.turn != self.turn:
            # Manual turns may have occurred. Do not infer their path.
            if before.position != self.position:
                self._visit(before.position)
            self.navigation.clear()
            self.navigation.append(before.position)
            self.block_streak = 0
        if after.position != before.position:
            self._visit(after.position)
            self.navigation.append(after.position)
        if result.status == ActionStatus.BLOCKED:
            repeated = self.block_streak > 0 and self.recent[-1].action == action
            self.block_streak = self.block_streak + 1 if repeated else 1
            blocker = _MOVE_BLOCKERS.get(result.message)
            if isinstance(action, MoveAction) and blocker:
                obstacle = Obstacle(origin=before.position, direction=action.direction, reported_blocker=blocker)
                if obstacle in self.obstacles:
                    self.obstacles.remove(obstacle)
                self.obstacles.append(obstacle)
        else:
            self.block_streak = 0
        self.recent.append(Attempt(action=action.model_copy(deep=True), status=result.status))
        self.position = after.position
        self.turn = after.turn
        self._remember(after)

    def summary(self, observation: Observation) -> MemorySummary:
        hints = []
        if observation.turn == self.turn and self.recent:
            last = self.recent[-1]
            if last.status == ActionStatus.BLOCKED and isinstance(last.action, MoveAction):
                hints.append(f"The previous move {last.action.direction.value} was blocked.")
            if self.block_streak >= 2:
                hints.append("The same action has been blocked on consecutive attempts.")
            if len(self.navigation) == 4:
                a, b, c, d = self.navigation
                if a == c and b == d:
                    hints.append("Recent movement alternated between two locations. Consider another known passage if progress has stalled.")
        recent = list(self.recent)[-PROMPT_ACTIONS:]
        return MemorySummary(
            visits=tuple(Visit(position=pos, count=self.visits[pos]) for pos in list(self.visits)[-PROMPT_VISITS:]),
            remembered_tile_count=len(self.tiles),
            remembered_object_count=len(self.objects),
            recent_actions=tuple(entry.model_copy(deep=True) for entry in recent
                                 if len(entry.action.model_dump_json().encode()) <= PROMPT_ACTION_BYTES),
            recent_obstacles=tuple(self.obstacles),
            recovery_hints=tuple(hints),
        )


# Controllers hold this lock only to capture a snapshot or submit and record
# one step. Neither provider inference nor manual actions hold this lock.
memory_lock = Lock()
run_memories: WeakKeyDictionary[RunIdentity, RunMemory] = WeakKeyDictionary()


def memory_enabled() -> bool:
    return os.getenv("AGENT_MEMORY_ENABLED", "false").strip().lower() == "true"
