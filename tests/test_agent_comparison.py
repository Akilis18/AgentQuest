import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from backend.agent.prompts import SYSTEM_PROMPT
from experiments.agent_comparison.report import write_reports
from experiments.agent_comparison.runner import compare


@pytest.fixture(scope="module")
def comparison():
    return compare()


@pytest.mark.parametrize("index", range(8))
def test_scenario_passes_with_matching_engine_transitions(comparison, index):
    scenario = comparison["scenarios"][index]
    assert scenario["id"] == f"S{index + 1:02d}"
    cells = scenario["configurations"]
    assert set(cells) == {"A", "B", "C"}
    for name, cell in cells.items():
        assert cell["passed"], (name, [check for check in cell["checks"] if check["status"] == "fail"])
        assert [step | {"plan": None} for step in cell["steps"]] == [
            step | {"plan": None} for step in cells["A"]["steps"]
        ]


def test_initial_serialized_messages_differ_only_in_enabled_context(comparison):
    cells = comparison["scenarios"][0]["configurations"]
    captures = [cells[name]["provider_contexts"][0]["messages"] for name in ("A", "B", "C")]
    baseline, memory, planning = [json.loads(messages[1]["content"]) for messages in captures]
    assert captures[0][0]["content"] == SYSTEM_PROMPT
    assert set(memory) - set(baseline) == {"memory"}
    assert set(planning) - set(memory) == {"plan"}
    assert planning.pop("plan")["active"]["kind"] in {"explore", "investigate"}
    assert planning == memory
    assert memory.pop("memory")["visits"] == [{"position": [3, 6], "count": 1}]
    assert memory == baseline
    assert json.dumps(baseline, ensure_ascii=False, separators=(",", ":")) == captures[0][1]["content"]


def test_revision_fixture_has_no_gameplay_and_no_advice_through_new_blocker(comparison):
    scenario = comparison["scenarios"][6]
    cell = scenario["configurations"]["C"]
    assert cell["metrics"]["fake_provider_calls"] == 4
    assert cell["metrics"]["consumed_actions"] == 2
    assert len(cell["steps"]) == 2
    before, after = [json.loads(capture["messages"][1]["content"])["plan"]
                     for capture in cell["provider_contexts"] if capture["phase"].startswith("synthetic_route_")]
    assert before["known_route"] == [[4, 6], [5, 6]]
    assert after["previous"]["status"] == "invalidated"
    assert [4, 6] not in after["known_route"]


def test_reports_and_deterministic_replay(comparison):
    assert compare() == comparison
    result = comparison | {"git_sha": "fixture-sha", "git_dirty": False}
    scratch = Path(".pytest_cache").resolve()
    scratch.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=scratch, prefix="comparison-test-") as temporary:
        output = Path(temporary).resolve()
        assert output.parent == scratch
        write_reports(result, output)
        saved = json.loads((output / "scenario_results.json").read_text(encoding="utf-8"))
        assert saved == result
        with (output / "comparison.csv").open(encoding="utf-8", newline="") as file:
            rows = list(csv.DictReader(file))
        assert len(rows) == 24
        assert {"observed_turn", "resulting_turn"} <= set(saved["scenarios"][0]["configurations"]["A"]["steps"][0])
        markdown = (output / "report.md").read_text(encoding="utf-8")
        assert "| S08 Restart during inference | Pass | Pass | Pass |" in markdown
        assert "Live Groq decision quality" in markdown
