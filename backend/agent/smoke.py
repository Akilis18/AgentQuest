"""Opt-in Groq smoke test using an initial public observation."""

from argparse import ArgumentParser

from backend.engine.session import GameSession
from backend.engine.world import load_world

from .factory import create_provider
from .models import AgentContext
from .provider import DecisionError


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Authorize one Groq inference request.")
    parser.add_argument("--objective", default="Find the treasure and return to the exit safely.")
    args = parser.parse_args()
    if not args.live:
        parser.error("--live is required to send an inference request")
    if not args.objective.strip():
        parser.error("--objective cannot be empty")

    context = AgentContext(objective=args.objective, observation=GameSession(load_world()).observation())
    try:
        decision = create_provider().generate_decision(context)
    except DecisionError as exc:
        parser.exit(1, f"{exc.kind}: {exc}\n")
    print(decision.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
