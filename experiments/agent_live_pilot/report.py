"""Durable call reservations and regenerable public pilot reports."""

import csv
import io
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def json_line(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n"


def sync_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def reserve(path: Path, record: dict) -> bool:
    """Claim a slot before inference. Even an incomplete file burns the slot."""
    try:
        stream = path.open("x", encoding="utf-8", newline="\n")
    except FileExistsError:
        return False
    with stream:
        stream.write(json_line(record))
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(path.parent)
    return True


def publish(path: Path, content: str) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8", newline="") as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink()
            raise
    try:
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def write_reports(root: Path) -> None:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    ledger = []
    results = []
    rows = []
    for repeat in (1, 2):
        for cell in manifest["matrix"]:
            slot = f"{repeat}-{cell['scenario']}-{cell['configuration']}"
            reservation = root / f"{slot}.started.jsonl"
            result_path = root / f"{slot}.result.json"
            base = {"slot": slot, "round": repeat, "experiment_id": manifest["experiment_id"], **cell}
            if reservation.exists():
                try:
                    started = json.loads(reservation.read_text(encoding="utf-8"))
                except (ValueError, UnicodeError):
                    started = {**base, "event": "reservation_incomplete"}
                ledger.append(started)
            result = json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() else None
            if result:
                results.append(result)
            elif repeat == 2 and not reservation.exists():
                continue
            usage = (result or {}).get("usage") or {}
            metric = (result or {}).get("score", {})
            rows.append({
                "slot": slot, "scenario": cell["scenario"], "configuration": cell["configuration"],
                "checkpoint_turn": cell["scripted_prefix_length"],
                "state": "recorded" if result else "indeterminate" if reservation.exists() else "not_started",
                "outcome": (result or {}).get("outcome"), "useful": metric.get("useful"),
                "category": metric.get("category"), "latency_ms": (result or {}).get("latency_ms"),
                **{key: usage.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens")},
            })

    publish(root / "ledger.jsonl", "".join(map(json_line, ledger)))
    publish(root / "results.jsonl", "".join(map(json_line, results)))
    csv_stream = io.StringIO(newline="")
    writer = csv.DictWriter(csv_stream, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    publish(root / "comparison.csv", csv_stream.getvalue())

    report = [
        "# Stage 2.5-B Groq pilot", "",
        f"Batch `{manifest['experiment_id']}` at `{manifest['git_sha']}` "
        f"(dirty checkout: {manifest['git_dirty']}).", "",
        f"Inference settings: `{json.dumps(manifest['inference'])}`.", "",
        "Each cell replays its scripted prefix with FakeProvider in a fresh session. "
        "S01 uses two blocked north moves. S02 discovers the alert guard, collects the Toolkit, "
        "Bronze Key, and Decoy, then returns to the guard. Exact moves and scoring rules are in the pilot README.", "",
        "Checkpoint fingerprints match across A/B/C within each scenario. A has no memory or plan, "
        "B and C share the same memory payload, and C adds planner advice. The recovery hint is "
        "present only for S01 with memory enabled.", "",
        "| Slot | Checkpoint turn | State | Engine/controller outcome | Score | Tokens (in/out/total) | Latency (ms) |",
        "| --- | ---: | --- | --- | --- | --- | ---: |",
    ]
    for row in rows:
        tokens = "/".join(str(row[key]) if row[key] is not None else "—"
                          for key in ("prompt_tokens", "completion_tokens", "total_tokens"))
        latency = f"{row['latency_ms']:.1f}" if row["latency_ms"] is not None else "—"
        report.append(f"| {row['slot']} | {row['checkpoint_turn']} | {row['state']} | "
                      f"{row['outcome'] or '—'} | {row['category'] or '—'} | {tokens} | {latency} |")
    for result in results:
        report.extend(["", f"## {result['slot']}", "", "```json", json.dumps({
            key: result.get(key) for key in ("action", "explanation", "failure", "score")
        }, ensure_ascii=False, indent=2).replace("`", "\\u0060"), "```"])
    report.extend(["", "An indeterminate slot is spent. Missing usage is left blank in CSV. "
                   "This matched pilot samples one immediate decision per cell per round. "
                   "It cannot establish full-game completion rates or a causal planning benefit.", ""])
    publish(root / "report.md", "\n".join(report))
