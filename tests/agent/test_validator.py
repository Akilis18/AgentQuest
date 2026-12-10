import json

import pytest

from backend.agent.provider import DecisionError, ErrorKind
from backend.agent.validator import validate_proposal


@pytest.mark.parametrize("action", [
    {"type": "move", "direction": "north"},
    {"type": "inspect", "target": [0, 2]},
    {"type": "pickup", "item_id": "bronze_key"},
    {"type": "use_item", "item_id": "bronze_key", "target": "bronze_door"},
    {"type": "interact", "target": "entrance_plaque"},
])
def test_canonical_action_round_trip(action):
    decision = validate_proposal(json.dumps({"action": action, "explanation": "  Explore.  "}))
    assert decision.model_dump(mode="json") == {"action": action, "explanation": "Explore."}


@pytest.mark.parametrize("action", [
    {"type": "teleport", "target": [0, 0]},
    {"type": "move", "direction": "northeast"},
    {"type": "move", "direction": "north", "steps": 2},
    {"type": "move"},
    {"type": "inspect", "target": [True, 2]},
    {"type": "inspect", "target": ["0", 2]},
    {"type": "inspect", "target": [0, 1, 2]},
    {"type": "inspect", "target": [-1, 2]},
    {"type": "use_item", "item_id": "bronze key", "target": "bronze_door"},
    [{"type": "move", "direction": "north"}, {"type": "move", "direction": "east"}],
])
def test_rejects_invalid_action(action):
    with pytest.raises(DecisionError) as caught:
        validate_proposal(json.dumps({"action": action, "explanation": "Try this."}))
    assert caught.value.kind == ErrorKind.SCHEMA_VALIDATION


@pytest.mark.parametrize(("content", "kind"), [
    (None, ErrorKind.EMPTY_RESPONSE),
    (" ", ErrorKind.EMPTY_RESPONSE),
    ("not JSON", ErrorKind.MALFORMED_JSON),
    ('{"action": null, "action": null}', ErrorKind.MALFORMED_JSON),
    ('{"action": NaN}', ErrorKind.MALFORMED_JSON),
    ('{"action":{"type":"move","direction":"east"}}', ErrorKind.SCHEMA_VALIDATION),
    ('{"action":{"type":"move","direction":"east"},"explanation":" "}', ErrorKind.SCHEMA_VALIDATION),
    ('{"action":{"type":"move","direction":"east"},"explanation":"Go","turn":1}', ErrorKind.SCHEMA_VALIDATION),
    (json.dumps({"action": {"type": "move", "direction": "east"}, "explanation": "x" * 241}),
     ErrorKind.SCHEMA_VALIDATION),
])
def test_rejects_invalid_decision_envelope(content, kind):
    with pytest.raises(DecisionError) as caught:
        validate_proposal(content)
    assert caught.value.kind == kind
