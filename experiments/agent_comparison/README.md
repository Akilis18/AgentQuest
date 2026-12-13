# Stage 2.5-A deterministic Agent comparison

Run from the project root:

```powershell
uv run python -m experiments.agent_comparison.runner
```

For an existing environment with a restricted uv cache, use
`uv --no-cache run --no-sync python -m experiments.agent_comparison.runner`.
Use `--output <directory>` to change the output destination. The default
`outputs/` directory is ignored by Git. An assertion failure produces
reports with diagnostics and a nonzero exit code.

## Method

The comparison uses the existing controller, session manager, operation receipts,
canonical actions, and FakeProvider. For each scenario, fresh Forgotten Vault
sessions receive identical scripted prefixes and proposals. A turns memory and
planning off, B enables memory only, and C enables both. The harness passes the
flags directly to the controller so the local `.env` cannot change the study
condition. No Groq requests are made. The original five-run baseline remains
a separate experiment.

The default objective is “Find the treasure and return safely.” S07 explicitly
changes the objective to test invalidation. A fixture label records which inputs
are scripted setup, measured transitions, or context-only probes. Some probes
deliberately return invalid JSON to expose provider context without consuming an
additional game turn.

| Scenario | Evidence collected |
|---|---|
| S01 · Initial exploration | Public spawn observation, one legal move, initial visits and subgoal. |
| S02 · Repeated blocked movement | Two blocked turns, the repeated-block hint, and an identical receipt replay without a second update. |
| S03 · Movement loop | Observed A–B–A as a negative control and A–B–A–B as the loop. |
| S04 · Discovery | Scripted route reveals the guard, then returns to discover items and check subgoal revision. |
| S05 · Obstacle resolution | Scripted pickups and guard approach, followed by one approved Decoy use and the public state change. |
| S06 · Return | Scripted exit discovery, treasure acquisition, and exit traversal with identical final state. |
| S07 · Revision | A real objective edit, then two **synthetic public snapshots** that test route invalidation without executing fixture actions. Forgotten Vault has no closing-door mechanic. |
| S08 · Restart | A FakeProvider pauses on turn zero, the session restarts, and the pending proposal is rejected. A context probe checks the fresh run. |

## Outputs and interpretation

- `scenario_results.json` includes the checked-out Git SHA and dirty flag,
  per-cell flags, assertions, observed and resulting turns, canonical proposals,
  public observations before and after actions, engine statuses, and plan
  transitions. Provider captures contain the application’s actual serialized
  system and user message content, including recovery hints where enabled.
  Random session and engine request IDs are omitted.
- `comparison.csv` has one row per scenario/configuration cell, including
  consumed, applied, blocked, stale and replay counts, final turn and game
  state, FakeProvider calls, valid decisions, and UTF-8 message content bytes.
  Fixture-only calls count as provider calls but consume no engine turns.
- `report.md` shows the A/B/C pass matrix and diagnostic failures. A disabled
  feature's checks appear as “not applicable” in JSON.

Matched engine outcomes demonstrate functional parity under prescribed
actions. A scripted win confirms integration. The runs do not measure live
decision quality, latency, tokens, or mission reliability. Message byte counts
measure serialized content size and should not be read as token estimates.
The separately proposed live pilot still requires review and an explicit
call cap before implementation.
