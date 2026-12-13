"""Validate exported JSONL traces and summarize observed Agent behavior."""

import argparse
import csv
import json
from collections import Counter
from pathlib import Path
from statistics import mean

from backend.agent.models import AgentTurnResult
from backend.engine.observations import Observation


OUTCOMES = {"victory", "defeat", "turn_limit", "technical_error", "aborted"}


def analyze(path: Path) -> tuple[dict, dict]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not rows or rows[0]["kind"] != "run_start" or rows[0]["schema_version"] != 1:
        raise ValueError("Expected a version 1 run header.")
    header, *events = rows
    budget = header["protocol"]["max_game_turns"]
    checkpoint_turn = header["protocol"].get("diagnostic_checkpoint_turn")
    if checkpoint_turn is not None and not 0 < checkpoint_turn < budget:
        raise ValueError("Diagnostic checkpoint must come before the primary cutoff.")
    current = Observation.model_validate(header["initial"])
    if current.turn != 0 or header["protocol"]["manual_intervention"] != "prohibited":
        raise ValueError("Expected a fresh Agent-only session.")
    positions = [current.position]
    discovered = {tile.position for tile in current.tiles}
    seen: dict[str, dict] = {}
    counts: Counter = Counter()
    blocked_commands: Counter = Counter()
    token_fields = ("prompt_tokens", "completion_tokens", "total_tokens")
    tokens = {key: [] for key in token_fields}
    latencies = []
    previous_action = None
    treasure = "vault_treasure" in current.inventory
    footer = None
    checkpoint = None

    for row in events:
        if footer is not None or row["run_id"] != header["run_id"]:
            raise ValueError("Unexpected record after run end or for another run.")
        if row["kind"] == "run_end":
            footer = row
            continue
        if row["kind"] != "step" or row["session_id"] != header["session_id"]:
            raise ValueError("Unexpected record or session ID.")
        operation = row["operation_id"]
        if operation in seen:
            if seen[operation] != row:
                raise ValueError(f"Conflicting duplicate operation: {operation}")
            continue
        seen[operation] = row
        before = Observation.model_validate(row["before"])
        result = AgentTurnResult.model_validate({
            key: value for key, value in row.items()
            if key not in {"kind", "run_id", "operation_id", "timestamp", "inference_attempt", "before"}
        })
        after = result.observation
        engine = result.execution
        outcome = result.outcome.value
        if engine is None and outcome in {"applied", "blocked", "rejected"}:
            raise ValueError(f"Operation {operation}: {outcome} requires an authoritative engine result.")
        if engine is not None and engine.status.value != outcome:
            raise ValueError(
                f"Operation {operation}: controller outcome {outcome} contradicts engine status {engine.status.value}."
            )
        consumed = bool(engine and engine.turn_consumed)
        if consumed and result.decision is None:
            raise ValueError(f"Operation {operation}: consumed turn has no canonical proposed action.")
        if (before != current or after is None or result.observed_turn != before.turn
                or result.resulting_turn != after.turn or (engine and engine.turn != after.turn)
                or after.turn > budget):
            raise ValueError(f"Inconsistent public state transition for operation {operation}.")
        if after.turn != before.turn + int(consumed):
            raise ValueError(f"Operation {operation}: {outcome} must consume {int(consumed)} game turn(s).")
        current = after
        if row["inference_attempt"] is not None:
            counts["inference_attempts"] += 1
            if row["inference_attempt"] != counts["inference_attempts"]:
                raise ValueError("Inference attempt indexes are discontinuous.")
        elif result.decision or consumed or result.outcome.value in {"provider_failure", "invalid_decision"}:
            raise ValueError("Missing inference attempt index.")
        if consumed:
            counts[engine.status.value] += 1
            action = result.decision.action.model_dump(mode="json")
            if engine.status.value == "blocked":
                blocked_commands[json.dumps(action, sort_keys=True, separators=(",", ":"))] += 1
            if action == previous_action:
                counts["repeated_actions"] += 1
                if engine.status.value == "blocked":
                    counts["repeated_blocked_actions"] += 1
            previous_action = action
        else:
            counts[outcome] += 1
        if current.position != positions[-1]:
            positions.append(current.position)
            if len(positions) >= 4:
                a, b, c, d = positions[-4:]
                counts["movement_loops"] += int(a == c and b == d)
        discovered.update(tile.position for tile in current.tiles)
        treasure |= "vault_treasure" in current.inventory
        if consumed and current.turn == checkpoint_turn:
            checkpoint = {
                "position": current.position, "health": current.health,
                "game_status": current.status.value, "inference_attempts": counts["inference_attempts"],
                "visited_positions": len(set(positions)), "discovered_tiles": len(discovered),
                "treasure_observed": treasure,
            }
        if result.decision:
            if result.decision.latency_ms is not None:
                latencies.append(result.decision.latency_ms)
            if result.decision.usage is not None:
                for key in token_fields:
                    if (value := getattr(result.decision.usage, key)) is not None:
                        tokens[key].append(value)

    complete = bool(footer and footer["complete"])
    outcome = footer["outcome"] if footer else "technical_error"
    if outcome not in OUTCOMES or (not complete and outcome != "technical_error"):
        raise ValueError("Invalid run classification.")
    if complete:
        if footer["final_turn"] != current.turn or footer["final_status"] != current.status.value:
            raise ValueError("Run footer disagrees with the public trace.")
        automatic = current.status.value if current.status.value in {"victory", "defeat"} else (
            "turn_limit" if current.turn == budget else None
        )
        if (automatic and outcome != automatic) or (not automatic and outcome not in {"aborted", "technical_error"}):
            raise ValueError("Run outcome disagrees with engine status or turn budget.")

    summary = {
        "run_id": header["run_id"], "slot": header["slot"], "outcome": outcome,
        "trace_complete": complete, "consumed_turns": current.turn,
        "max_game_turns": budget, "diagnostic_checkpoint_turn": checkpoint_turn,
        "checkpoint": checkpoint,
        "inference_attempts": counts["inference_attempts"], "applied_actions": counts["applied"],
        "blocked_actions": counts["blocked"], "invalid_decisions": counts["invalid_decision"],
        "provider_errors": counts["provider_failure"], "stale_operations": counts["stale"],
        "repeated_actions": counts["repeated_actions"], "repeated_blocked_actions": counts["repeated_blocked_actions"],
        "movement_loops": counts["movement_loops"], "visited_positions": len(set(positions)),
        "discovered_tiles": len(discovered), "treasure_observed": treasure,
        "latency_samples": len(latencies), "total_latency_ms": sum(latencies) if latencies else None,
        "average_latency_ms": mean(latencies) if latencies else None,
        "blocked_commands": dict(sorted(blocked_commands.items())),
    }
    for key, values in tokens.items():
        summary[key] = sum(values) if values else None
        summary[f"{key}_samples"] = len(values)
    return header, summary


def aggregate(runs: list[tuple[dict, dict]]) -> dict:
    if not runs:
        raise ValueError("Supply at least one trace.")
    first = runs[0][0]
    planned = first["protocol"]["planned_runs"]
    slots = set()
    for header, summary in runs:
        if any(header[key] != first[key] for key in ("batch_id", "protocol", "metadata")):
            raise ValueError("Traces must come from the same frozen baseline batch.")
        if summary["slot"] in slots or not 1 <= summary["slot"] <= planned:
            raise ValueError("Duplicate or out-of-range run slot.")
        slots.add(summary["slot"])
    if len({header["session_id"] for header, _ in runs}) != len(runs):
        raise ValueError("Baseline runs must use independent sessions.")
    outcomes = Counter(summary["outcome"] for _, summary in runs)
    turns = {}
    for outcome in sorted(OUTCOMES):
        group = [row["consumed_turns"] for _, row in runs if row["outcome"] == outcome and row["trace_complete"]]
        turns[outcome] = mean(group) if group else None
    return {
        "batch_id": first["batch_id"], "planned_runs": planned, "provided_runs": len(runs),
        "missing_slots": sorted(set(range(1, planned + 1)) - slots),
        "max_game_turns": first["protocol"]["max_game_turns"],
        "diagnostic_checkpoint_turn": first["protocol"].get("diagnostic_checkpoint_turn"),
        "checkpoint_reached_runs": sum(row["checkpoint"] is not None for _, row in runs),
        "outcomes": dict(sorted(outcomes.items())),
        "completion_rate_over_planned": outcomes["victory"] / planned,
        "mean_turns_by_outcome_complete_traces": turns,
    }


def write_report(runs: list[tuple[dict, dict]], directory: Path) -> None:
    totals = aggregate(runs)
    directory.mkdir(parents=True, exist_ok=True)
    rows = sorted((summary for _, summary in runs), key=lambda row: row["slot"])
    for row in rows:
        # Use the validated run slot in filenames. Imported IDs remain data.
        (directory / f"run-{row['slot']}.json").write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
    with (directory / "aggregate.csv").open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(row | {
            "blocked_commands": json.dumps(row["blocked_commands"]),
            "checkpoint": json.dumps(row["checkpoint"]) if row["checkpoint"] is not None else None,
        } for row in rows)
    facts = [
        f"- Supplied traces: {totals['provided_runs']} of {totals['planned_runs']} planned runs.",
        f"- Primary cutoff: {totals['max_game_turns']} consumed turns.",
        f"- Victories per planned run: {totals['completion_rate_over_planned']:.1%}.",
        f"- Missing slots: {totals['missing_slots'] or 'none'}.",
    ]
    if totals["diagnostic_checkpoint_turn"] is not None:
        facts.append(
            f"- Diagnostic turn {totals['diagnostic_checkpoint_turn']} reached in "
            f"{totals['checkpoint_reached_runs']} supplied traces."
        )
    for outcome, count in totals["outcomes"].items():
        facts.append(f"- {outcome}: {count}.")
    for outcome, average in totals["mean_turns_by_outcome_complete_traces"].items():
        if average is not None:
            facts.append(f"- Mean consumed turns for {outcome} with a complete trace: {average:.2f}.")
    diagnostics = [
        f"- Run {row['slot']}: {row['repeated_blocked_actions']} repeated blocked actions, "
        f"{row['movement_loops']} movement loops, {row['invalid_decisions']} invalid decisions, "
        f"{row['provider_errors']} provider errors."
        for row in rows
    ]
    recurring: Counter = Counter()
    for row in rows:
        recurring.update(row["blocked_commands"])
    diagnostics.extend(
        f"- Blocked command `{action}` occurred {count} times across supplied traces."
        for action, count in sorted(recurring.items()) if count > 1
    )
    report = [
        "# Baseline analysis", "", "## Measured facts", "", *facts,
        "", "## Diagnostic indicators", "", *diagnostics,
        "", "Backtracking and repetition can be deliberate. Technical interruptions and missing traces "
        "remain separate from engine defeats.", "", "## Human interpretations and hypotheses", "",
        "No causes were inferred automatically. Review the original sequence before attributing a failure.",
    ]
    (directory / "aggregate.md").write_text("\n".join(report) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("traces", nargs="+", type=Path)
    parser.add_argument("--output", type=Path, default=Path(__file__).parent / "summaries")
    parser.add_argument("--require-complete", action="store_true", help="Require all planned slots and complete traces.")
    args = parser.parse_args()
    try:
        runs = [analyze(path) for path in args.traces]
        totals = aggregate(runs)
        if args.require_complete and (totals["missing_slots"] or not all(row["trace_complete"] for _, row in runs)):
            raise ValueError("Missing run slots or incomplete traces.")
        write_report(runs, args.output)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        parser.exit(1, f"Invalid baseline input: {exc}\n")
    print(json.dumps(totals, indent=2))


if __name__ == "__main__":
    main()
