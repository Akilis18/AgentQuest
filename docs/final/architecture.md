# AgentQuest technical architecture

AgentQuest explores how a language model can act in a game governed by deterministic rules. The course project gives a player control over when the Agent acts, makes each decision and outcome visible, and lets researchers vary memory and planning while keeping the engine fixed.

## Components

```mermaid
flowchart LR
    UI["Browser · Canvas map, Manual and Agent controls"]
    API["FastAPI · /api/games and /api/baseline/runs"]
    Receipts["AgentOperations · operation receipts"]
    Controller["execute_agent_turn"]
    Context["Public context · optional memory and planner"]
    Provider["GroqProvider · one structured proposal"]
    Sessions["GameSessions / GameSession"]
    Engine["Deterministic actions, rules and observations"]
    World["Validated Forgotten Vault JSON"]
    UI -->|"Manual actions / Agent steps"| API
    API -->|"Manual action, observation, restart"| Sessions
    API -->|"Agent step"| Receipts --> Controller
    Controller -->|"Snapshot and guarded submission"| Sessions
    Controller --> Context --> Provider
    Provider -->|"Locally validated proposal"| Controller
    Sessions --> Engine
    World --> Engine
    API -->|"Public observation and outcome"| UI
```

| Component | Responsibility |
| --- | --- |
| `backend/main.py`, `backend/api/` | Serve the frontend, translate HTTP requests, and keep per-process sessions, Agent operation receipts, and optional baseline runs. |
| `backend/engine/`, `backend/data/forgotten_vault.json` | Validate the fixed world, apply rules, and project authoritative state into public observations. |
| `backend/agent/` | Build the prompt, request and validate one proposal, submit it against the observed run and turn, and optionally update memory and planning. |
| `frontend/` | Render the discovered map and keep Manual and Agent modes on the same session. Display the proposal, player-facing explanation, engine outcome, and available inference metadata. |

## Engine and public observations

The fixed 17-by-13 Forgotten Vault has seven logical areas and two playable routes. The Guard Post requires the Decoy. The Service Tunnel requires the Bronze Key, and the Toolkit can disarm its trap. The engine owns collision, inventory, health, turns, traps, obstacles, and victory. Each session starts with three health. Entering an armed trap costs one health. Victory requires picking up the treasure and entering the exit.

Coordinates use `[x,y]` from the top-left, with `tiles[y][x]` internally. The observation includes position, health, status, turn, inventory, visible tiles and objects, and last-seen information from discovered locations. Sight reaches the current tile and orthogonal neighbors. The Agent prompt projects the same public information, omits the turn field and synchronization identifiers, and can include the previous outcome and bounded summaries. Private game state and undiscovered tiles stay on the server.

## Canonical actions and HTTP

| Action type | Fields besides `type` | Rule |
| --- | --- | --- |
| `move` | `direction` | North, east, south, or west, one adjacent tile. |
| `inspect` | `target` | Inspect an observable object ID or coordinate. |
| `pickup` | `item_id` | Collect an item on the player's tile. |
| `use_item` | `item_id`, `target` | Apply a held item to an in-range object ID or coordinate. |
| `interact` | `target` | Operate a supported environmental object by ID or coordinate. |

`POST /api/games` creates a session. `GET /api/games/{session_id}` reads its public observation. `POST /api/games/{session_id}/actions` takes a canonical action inside an envelope with `request_id` and `expected_turn`. `POST /api/games/{session_id}/restart` resets the session. `POST /api/games/{session_id}/agent/step` takes `operation_id`, `expected_turn`, and a player objective of 1–500 characters. Its response includes the proposed action and explanation, execution outcome, public observation, and available diagnostics. The health check is at `/api/health`, and OpenAPI is available through `/docs`.

## One supervised Agent step

```mermaid
flowchart TD
    Click["Player clicks Agent Step"] --> Receipt{"Operation receipt exists?"}
    Receipt -->|Yes| Existing["Return original result or receipt conflict"]
    Receipt -->|No| Snap["Snapshot run identity, public observation and turn"]
    Snap --> Check{"Current turn and playable run?"}
    Check -->|No| Reject["Return status without consuming a turn"]
    Check -->|Yes| Prompt["Build context and ask Groq outside the session lock"]
    Prompt --> Valid{"Single canonical action and explanation validated?"}
    Valid -->|No| Reject
    Valid -->|Yes| Guard{"Same run and turn at submission?"}
    Guard -->|No| Reject
    Guard -->|Yes| Execute["Engine applies or blocks one action"]
    Execute --> Update["Record outcome and update enabled memory and plan"]
    Update --> Return["Store receipt and return public result"]
    Reject --> Return
```

Applied and blocked attempts each consume one turn. Invalid requests, rejected or stale proposals, and receipt replays consume zero new turns. A lost HTTP response can occur after an action has already executed, so the browser reconnects using the original ID. Each session serializes state changes. The controller releases its lock while the provider runs and rechecks run identity and turn under the session lock before submission.

Manual retries with the same ID and payload return the original result. Agent operation receipts distinguish completed, pending, conflicting, and indeterminate requests. Restart resets the state, history, and exploration and changes the run identity. The browser queues a restart behind a pending Agent step. Direct API restarts invalidate in-flight Agent proposals. The legacy Manual endpoint has a separate edge case described in the limitations. [Limitations](limitations.md)

## Memory, planning, and provider configuration

- Run-scoped memory tracks observed visits, discovered tiles and objects, recent authoritative Agent actions, and known movement blockers. Its prompt summary uses up to eight visits, four recent actions, and four obstacles. Two identical consecutive blocks or four observations alternating between two positions can produce advisory hints. Unobserved manual paths are never reconstructed.
- The planner keeps one active subgoal and its latest transition. It recognizes affirmative treasure missions, explicit exploration, and inspection of a named known object. Objectives outside those patterns receive a generic investigation subgoal. Changed objectives, resolved or invalidated goals, and repeated relevant blocks can prompt revision. Routes use discovered tiles, avoid known blocked positions, and expose up to four steps as advice.
- `AGENT_MEMORY_ENABLED` and `AGENT_PLANNING_ENABLED` default to `false`. Planning requires memory. The Groq provider reads `GROQ_API_KEY`, defaults to `openai/gpt-oss-20b` and strict JSON Schema output, and allows explicit `json_object` mode. Timeout and output-token limits are set by `AGENT_TIMEOUT_SECONDS` and `AGENT_MAX_OUTPUT_TOKENS`. The default model uses low reasoning effort, and SDK retries are disabled. Both output modes validate against the same canonical action schema.

The separate baseline instrumentation records supervised Agent steps and exports JSONL. Its five-run protocol keeps memory and planning off, records progress at turn 40, and stops at 80 consumed game turns or an earlier terminal outcome. [Baseline protocol](../../experiments/agent_baseline/README.md)
