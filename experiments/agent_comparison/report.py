"""Write offline comparison artifacts from a common result structure."""

import csv
import json
from pathlib import Path


def write_reports(result: dict, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    (output / "scenario_results.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
    )
    rows = [
        {"scenario": scenario["id"], "configuration": configuration, "passed": cell["passed"],
         **cell["flags"], **cell["metrics"]}
        for scenario in result["scenarios"]
        for configuration, cell in scenario["configurations"].items()
    ]
    with (output / "comparison.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)

    sha = result.get("git_sha", "unrecorded")
    dirty = "yes" if result.get("git_dirty") else "no"
    markdown = [
        "# Deterministic Agent comparison", "",
        f"- Git SHA: `{sha}`",
        f"- Working tree changes at evaluation: {dirty}",
        "- Provider: existing FakeProvider. All action choices were scripted.",
        "- A: memory off, planning off. B: memory on, planning off. C: memory on, planning on.",
        "",
        "| Scenario | A | B | C |",
        "|---|---|---|---|",
    ]
    for scenario in result["scenarios"]:
        statuses = ["Pass" if cell["passed"] else "Fail" for cell in scenario["configurations"].values()]
        markdown.append(f"| {scenario['id']} {scenario['title']} | " + " | ".join(statuses) + " |")
    markdown.extend(["", "## Diagnostics", ""])
    failures = [
        f"- {scenario['id']} {configuration}: {check['assertion']}"
        for scenario in result["scenarios"]
        for configuration, cell in scenario["configurations"].items()
        for check in cell["checks"]
        if check["status"] == "fail"
    ]
    markdown.extend(failures or ["No failed assertions."])
    markdown.extend([
        "", "## Evidence limits", "",
        "The matrix checks functional behavior under matched scripted actions. "
        "Stage-specific assertions are marked not applicable in JSON when the feature is off. "
        "S07 includes a synthetic public snapshot pair, separately labeled and never submitted to the engine. "
        "S06 victory is scripted. Live Groq decision quality, completion rates, latency, and token usage are unmeasured.",
    ])
    (output / "report.md").write_text("\n".join(markdown) + "\n", encoding="utf-8")
