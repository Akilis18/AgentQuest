# Course presentation outline

Use actual browser captures and saved evaluation artifacts. The visual suggestions below identify what to capture during rehearsal.

| Slide | Narrative | Suggested visual evidence |
| --- | --- | --- |
| 1. Motivation | Can an LLM act inside a deterministic game while the player retains control? | Actual spawn screen with the unexplored map. |
| 2. Forgotten Vault | Find the treasure, navigate one of two routes, and return to the exit. | Manual gameplay capture with map, health, turn, and inventory. |
| 3. Architecture | The browser and Agent use the same authoritative engine. | Architecture diagram from the technical documentation. |
| 4. Groq integration | A player objective and public observation produce one validated action and explanation. | Actual Agent result panel or a saved pilot decision row. |
| 5. Memory and recovery | Bounded history records repeated blocks and movement loops. | Captured S01 repeated-block hint from the saved pilot context. |
| 6. Subgoal planning | C adds advisory goals and a short route over discovered cells. | Saved S01 route to `[2,6]` or S02 `resolve vault_guard` plan. |
| 7. Deterministic evaluation | Eight matched scenarios passed under A, B, and C. A scripted route won in 53 turns. | The generated 24-cell pass matrix and S06 result. |
| 8. Live pilot | Six valid, applied proposals. Five met the immediate usefulness rubric. | The six-row evaluation table, highlighting S02's Decoy decisions and the baseline's west move. |
| 9. Limits | One fixed dungeon, two checkpoints, one live sample per cell, and additional input tokens for context. | A/B/C token totals from the pilot and a short sample-size annotation. |
| 10. Conclusion and demo | Show manual movement, one supervised turn if authorized, and the authoritative outcome. | Live browser, with the offline replay and recorded results ready as fallback. |

Rehearse the short demonstration and keep the saved pass matrix and pilot table locally available. Keep credentials out of screenshots and DevTools captures. State that full-game live completion was unmeasured. [Demo runbook](demonstration.md) · [Technical architecture](architecture.md) · [Evaluation](evaluation.md)
