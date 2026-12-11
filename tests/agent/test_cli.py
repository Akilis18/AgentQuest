import json
import sys

import pytest

from backend.agent import cli
from backend.agent.providers.fake_provider import FakeProvider


@pytest.mark.parametrize(("direction", "outcome"), [("east", "applied"), ("north", "blocked")])
def test_single_turn_smoke_prints_one_authoritative_result(monkeypatch, capsys, direction, outcome):
    payload = {"action": {"type": "move", "direction": direction}, "explanation": "Explore."}
    monkeypatch.setattr(cli, "create_provider", lambda: FakeProvider(json.dumps(payload)))
    monkeypatch.setattr(sys, "argv", ["agent", "--live", "--once"])
    cli.main()
    result = json.loads(capsys.readouterr().out)
    assert result["decision"]["action"] == payload["action"]
    assert result["outcome"] == result["execution"]["status"] == outcome
    assert result["resulting_turn"] == 1


def test_interactive_runner_infers_only_after_explicit_steps(monkeypatch, capsys):
    calls = []

    class RecordingProvider(FakeProvider):
        def generate_decision(self, context):
            calls.append((context.objective, context.observation.turn))
            return super().generate_decision(context)

    provider = RecordingProvider('{"action":{"type":"move","direction":"east"},"explanation":"Explore."}')
    commands = iter(["observe", "objective Scout.", "step", "observe", "restart", "step", "quit"])
    monkeypatch.setattr(cli, "create_provider", lambda: provider)
    monkeypatch.setattr(sys, "argv", ["agent", "--live"])
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    cli.main()
    assert calls == [("Scout.", 0), ("Scout.", 0)]
    assert capsys.readouterr().out.count('"outcome": "applied"') == 2


def test_cli_requires_opt_in_before_configuring_provider(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["agent", "--once"])
    monkeypatch.setattr(cli, "create_provider", lambda: pytest.fail("Provider must not be configured"))
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
