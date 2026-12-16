# Limitations and future work

## Current constraints

| Area | Constraint |
| --- | --- |
| Agent control | A player requests each Agent decision. The planner suggests a bounded route and the engine attempts one action at a time. |
| World variety | Evaluation uses one fixed reference dungeon, Forgotten Vault, with two playable routes. |
| Objective interpretation | The planner recognizes a small set of objective patterns. Other objectives use generic investigation. The Groq proposal can still use the original objective. |
| State persistence | Sessions, run memory, and action and operation receipts are process-local. Exiting or reloading the process loses them. The MVP is intended for one worker and has no API authentication or session expiry. |
| Legacy Manual HTTP restart | A previously unseen Manual action from an old run can execute after restart if its expected turn matches the new run. Previously processed IDs still replay safely. Supervised Agent proposals carry a server-side run identity at submission. [Release notes](../releases/v0.1.0.md) |
| Live evidence | The pilot sampled one decision per configuration at two scripted states in one dungeon. It provides no estimate of full-game live reliability. It ran with a dirty checkout and exported derived progress without complete post-action public snapshots. |
| Inference cost | Mean input tokens per observed pilot call were 966.5 for A, 1,135 for B, and 1,233.5 for C. This measures the cost of added context at the two tested checkpoints. [Evaluation](evaluation.md) |

## Optional future directions

- Add an explicit run identifier to the legacy Manual HTTP action contract and test delayed requests across restart.
- Evaluate additional checkpoints and dungeons with a preregistered call budget. Include a full-dungeon study if the question is live completion reliability.
- Add procedurally generated dungeons with connectivity and solvability validation for each generated level.
- Explore bounded autonomous play with explicit budgets and interruption controls. Explore voice objectives or image perception as optional interfaces, while preserving server-authoritative actions and public observation boundaries.
