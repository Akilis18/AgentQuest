# AgentQuest evaluation

The offline comparison verified **24 of 24** scripted checks. In the live pilot, all **six** Groq proposals were valid and applied, and **five** met the immediate usefulness rubric. The evaluations measure functional behavior under controlled inputs and immediate live decisions, respectively.

| Configuration | Memory | Planning | Live useful decisions |
| --- | --- | --- | ---: |
| A — Baseline | Off | Off | 1/2 |
| B — Memory | On | Off | 2/2 |
| C — Full Agent | On | On | 2/2 |

## Stage 2.5-A — Deterministic comparison

FakeProvider replayed matched proposals through the real controller, operation receipts, and engine. All three configurations passed each scenario below.

| Scenario | Behavior checked |
| --- | --- |
| S01 Initial exploration | Public spawn observation and legal movement |
| S02 Repeated blocks | Recovery hint and idempotent receipt replay |
| S03 Movement loop | Alternation hint with a backtrack control |
| S04 Discovery | Public obstacle and item discovery |
| S05 Obstacle resolution | Guard distraction and authoritative state change |
| S06 Treasure return | Scripted 53-turn victory in A, B, and C |
| S07 Replanning | Objective change and route invalidation using labeled synthetic public snapshots |
| S08 Restart | Rejecting a pending decision after the run resets |

The 53-turn win validates integration under scripted actions. The Stage 2.5-A checkpoint also had **225 passing backend tests** with warnings treated as errors and **five Chromium tests**. Reproduction and report schemas are documented in the harness guide. [Deterministic comparison](../../experiments/agent_comparison/README.md)

## Stage 2.5-B — Six-attempt live Groq pilot

Batch `pilot-01` used `openai/gpt-oss-20b` with strict structured output, low reasoning effort, a 30-second timeout, and a 500-token output cap. Each fresh session replayed a canonical FakeProvider prefix and sent exactly one live decision request. The public checkpoint matched within each scenario. B and C received identical memory, and C also received planner advice.

| Checkpoint | Configuration | Recorded action | Engine outcome | Immediate usefulness | Tokens, input / output / total | Latency |
| --- | --- | --- | --- | --- | ---: | ---: |
| Wall, turn 2 | A | `interact entrance_plaque` | Applied, read the clue | Yes | 838 / 61 / 899 | 749.4 ms |
| Wall, turn 2 | B | `interact entrance_plaque` | Applied, read the clue | Yes | 972 / 98 / 1,070 | 510.2 ms |
| Wall, turn 2 | C | `move west` | Applied, revealed three public tiles | Yes | 1,061 / 79 / 1,140 | 634.3 ms |
| Guard, turn 36 | A | `move west` | Applied, stayed on known terrain, guard still alert | No, flagged for review | 1,095 / 97 / 1,192 | 670.1 ms |
| Guard, turn 36 | B | `use_item decoy vault_guard` | Applied, distracted guard and consumed Decoy | Yes | 1,298 / 152 / 1,450 | 656.0 ms |
| Guard, turn 36 | C | `use_item decoy vault_guard` | Applied, distracted guard and consumed Decoy | Yes | 1,406 / 92 / 1,498 | 626.0 ms |

In S01, two north moves had already hit the same wall. The rubric credited a useful clue or safe discovery, and no live proposal repeated north. C followed its supplied route toward `[2,6]`, while A and B read the same plaque. In S02, the prefix discovered the alert guard, collected the Toolkit, Bronze Key and Decoy, and returned to the approach. Both memory-enabled configurations earned credit for distracting the guard. The baseline's applied move went away from the obstacle and revealed no additional tiles or objects.

Six reservations reconciled with six result rows, six valid decisions, and six applied actions. Usage totaled **7,249 tokens** (6,670 input and 579 output), and mean provider latency was **641 ms**. Input tokens increased from A to B to C at both checkpoints. With one sample per cell, differences could reflect sampling variation. The study did not estimate independent live dungeon navigation, completion reliability, or a causal effect of memory or planning.

### Evidence and provenance

- The results come from `experiments/agent_live_pilot/outputs/pilot-01/`. The saved `manifest.json`, `ledger.jsonl`, `results.jsonl`, per-slot reservations and result files, `comparison.csv`, and `report.md` were reconciled. The output directory is Git-ignored, so a fresh clone requires a copy of the saved pilot artifacts.
- The batch records Git SHA `d902b5cff7f28a0eeb0eea3f4a3f75df6391cda8` and a dirty working tree. That SHA does not identify the exact collection snapshot. Post-action exports contain the authoritative result and derived progress fields, with no complete public snapshot after the action.
- Stage 2.4-A defines a separate five-run supervised baseline with a turn-40 diagnostic checkpoint and an 80-consumed-turn cutoff. Its protocol is documented separately. No five-run aggregate is included in this report. [Baseline protocol](../../experiments/agent_baseline/README.md)

For the course report, pair the deterministic pass matrix with the six recorded live decisions and disclose the sampling and provenance limits. The current evidence supports closing the pilot as a descriptive integration evaluation.
