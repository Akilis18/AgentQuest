"""Run supervised Agent turns against a local game session."""

from argparse import ArgumentParser

from backend.engine.session import GameSessions
from backend.engine.world import load_world

from .controller import execute_agent_turn
from .factory import create_provider
from .models import AgentTurnOutcome
from .provider import DecisionError


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Enable Groq inference.")
    parser.add_argument("--once", action="store_true", help="Run one supervised turn and exit.")
    parser.add_argument("--objective", default="Find the treasure and return to the exit safely.")
    args = parser.parse_args()
    if not args.live:
        parser.error("--live is required to enable inference")
    objective = args.objective.strip()
    if not objective:
        parser.error("--objective cannot be empty")
    try:
        provider = create_provider()
    except DecisionError as exc:
        parser.exit(1, f"{exc.kind}: {exc}\n")

    sessions = GameSessions(load_world())
    session_id, session = sessions.create()

    def step() -> AgentTurnOutcome:
        result = execute_agent_turn(sessions, session_id, objective, provider)
        print(result.model_dump_json(indent=2, exclude_none=True))
        return result.outcome

    if args.once:
        if step() not in {AgentTurnOutcome.APPLIED, AgentTurnOutcome.BLOCKED}:
            parser.exit(1)
        return

    print("Commands: step, objective <text>, observe, restart, quit.")
    print(f"Objective: {objective}")
    print(session.observation().model_dump_json())
    while True:
        try:
            command = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if command == "quit":
            return
        if command == "step":
            step()
        elif command == "restart":
            print(session.restart().model_dump_json())
        elif command == "observe":
            print(session.observation().model_dump_json())
        elif command.startswith("objective ") and (updated := command[10:].strip()):
            objective = updated
            print(f"Objective: {objective}")
        elif command:
            print("Use step, objective <text>, observe, restart, or quit.")


if __name__ == "__main__":
    main()
