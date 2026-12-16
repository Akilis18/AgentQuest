# AgentQuest

A turn-based pixel-art dungeon adventure for a Generative AI course. Explore Forgotten Vault in Manual mode or supervise a Groq-powered Agent one turn at a time. Both modes share a deterministic engine, public fog-of-war observations, and server-authoritative action outcomes.

## Quickstart

```powershell
uv sync --locked --python 3.11
uv run uvicorn backend.main:app
```

Open the game in Manual mode at [http://127.0.0.1:8000/](http://127.0.0.1:8000/). For Agent mode, configure an ignored local `.env` using `.env.example` and launch with `uv run --env-file .env uvicorn backend.main:app`. Memory and planning can be enabled separately, with memory required for planning. Run backend checks with `uv run pytest -v -W error`.

## Final documentation

- [Technical architecture](docs/final/architecture.md)
- [Evaluation report](docs/final/evaluation.md)
- [Demonstration runbook](docs/final/demonstration.md)
- [Limitations and future work](docs/final/limitations.md)
- [Course presentation outline](docs/final/presentation.md)

The deterministic A/B/C comparison passed **24/24** checks and included a scripted **53-turn** victory. The live Groq pilot returned **six valid and applied decisions**, with **five** meeting the immediate usefulness rubric across two checkpoints. Full-game live reliability was unmeasured. [Offline comparison guide](experiments/agent_comparison/README.md) · [Live pilot guide](experiments/agent_live_pilot/README.md)

> Milestone 1 is complete. See the [v0.1.0 release notes](docs/releases/v0.1.0.md) and the [reproducible Forgotten Vault demo](docs/milestone-1-demo.md).

## Development setup (Windows PowerShell)

### Prerequisites
- Git (optional but recommended)
- Python 3.11 or 3.12 (recommended)
- [uv](https://docs.astral.sh/uv/getting-started/installation/) package manager
- VS Code (optional)

### Recommended: uv

Open PowerShell in the project folder (the folder containing `pyproject.toml`).

```powershell
# Confirm uv is available
uv --version

# Create a virtual environment using Python 3.11 (uv may install this Python if needed)
uv python install 3.11
uv venv --python 3.11

# Resolve dependency versions and create uv.lock
uv lock

# Install runtime + dev dependencies into .venv
uv sync

# Show installed packages without needing to activate the environment
uv pip list --python .venv\Scripts\python.exe
```

`uv.lock` should be committed to Git after `uv lock`, giving collaborators the same resolved dependency versions. Do not commit `.venv`.

To activate the virtual environment when desired:

```powershell
.\.venv\Scripts\Activate.ps1
```

If PowerShell blocks script activation, **you can skip activation entirely** and use `uv run` commands. There is no need to modify execution policy.

### Alternative: standard pip

If `uv` cannot be installed, use an existing Python 3.11/3.12 installation:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

If the Python launcher does not have 3.11, use your installed Python's matching version. `requirements.txt` is a manually maintained compatibility file, not a lockfile.

## Running the game and tests

Start the server from the project root and open [the game](http://127.0.0.1:8000/).

```powershell
uv run uvicorn backend.main:app --reload
```

Use the arrow buttons, arrow keys, or WASD to move. In Move mode, you can
also click an adjacent tile. For other actions, choose the action, select an
item or target where needed, and press **Execute action**. Clicking a visible
target on the map can select it. Find the treasure and bring it to the exit.
**Restart** resets the current session. **New game** creates a separate session.
If a connection drops, **Reconnect** checks the last action with its original
request ID before refreshing the current session.

The terminal runner and the test suite can be started separately.

```powershell
uv run python -m backend.cli
uv run pytest -v
```

Type `n`, `e`, `s`, or `w` to move one tile. Enter other actions as JSON,
one per line. The runner prints an action result and the public observation
after each request. Use `restart` to reset the session or `quit` to exit.

```json
{"type":"interact","target":"entrance_plaque"}
{"type":"inspect","target":[4,6]}
{"type":"pickup","item_id":"decoy"}
{"type":"use_item","item_id":"decoy","target":"vault_guard"}
```

If uv cannot access its cache and the existing `.venv` already has the
dependencies, use `uv --no-cache run --no-sync` in place of `uv run`.

### Browser integration tests

Start the game server and leave it running. In a second terminal, use Node.js
22 or later and an installed Chromium browser:

```powershell
node --test tests/browser/game.test.mjs
```

The browser tests use Node's built-in test runner and Chromium DevTools.
They create independent games through the UI and cover both routes, viewport
layout, and request recovery. Set `AGENTQUEST_CHROME` to the browser executable
if it is installed in a custom location, or `AGENTQUEST_URL` if the game is
running on a different port. In a restricted test environment where Chromium
cannot start with its sandbox, set `AGENTQUEST_CHROME_NO_SANDBOX=1` only for
the trusted local test server.

## Running the API

Start the server from the project root.

```powershell
uv run uvicorn backend.main:app --reload
```

Open [Swagger UI](http://127.0.0.1:8000/docs), or run these examples from
another PowerShell window.

```powershell
$base = "http://127.0.0.1:8000/api"
Invoke-RestMethod "$base/health"
$game = Invoke-RestMethod -Method Post -Uri "$base/games"
$gameUrl = "$base/games/$($game.session_id)"
$current = Invoke-RestMethod $gameUrl

$payload = @{
    request_id = [guid]::NewGuid().ToString()
    expected_turn = $current.observation.turn
    action = @{ type = "move"; direction = "east" }
} | ConvertTo-Json -Depth 4

Invoke-RestMethod -Method Post -Uri "$gameUrl/actions" -ContentType "application/json" -Body $payload
Invoke-RestMethod $gameUrl
Invoke-RestMethod -Method Post -Uri "$gameUrl/restart"
```

Creation returns HTTP 201. Creation, retrieval, and restart return the session
ID and public observation. Actions return the action result. An applied or
blocked action returns HTTP 200 and consumes one turn. Unknown sessions return
404, malformed action requests return 422, and rejected actions return 409.

For a retry, resend the same request ID, expected turn, and action to receive
the original result. Reusing an ID with changed arguments returns 409.
Restart resets gameplay, exploration memory, and action history. Retry receipts
remain valid for the life of that session, so use fresh IDs for new actions
after a restart. Fetch the current observation before retrying a stale action
as a new request.

Sessions and receipts live in one server process and are lost when it exits
or reloads. Run the MVP with one worker. The API has no authentication or
session expiry.

## Agent decision smoke test

Milestone 2.1 proposes a single action from a public observation. The smoke
command uses the initial Forgotten Vault observation and prints the proposed
action, a short explanation, the model, latency, and available token counts.
The provider uses synchronous calls because each invocation waits for one
decision. The CLI exits after the proposal.

```powershell
uv sync --locked
Copy-Item .env.example .env
# Edit .env locally and set GROQ_API_KEY.
uv run --env-file .env python -m backend.agent.smoke --live --objective "Explore safely and find the treasure."
```

The default model is `openai/gpt-oss-20b` in strict JSON Schema mode.
`AGENT_RESPONSE_MODE=json_object` explicitly selects JSON Object mode for a
compatible model. Both modes apply the same engine action schema locally.
Each smoke invocation sends at most one inference request, with SDK retries
disabled. Provider errors return a category and a short message.

Run the offline agent tests with `uv run pytest tests/agent -v -W error`.
They use deterministic fixtures and the SDK's mocked HTTP transport. A live
Groq key is only needed for the opt-in smoke command.

## Supervised Agent gameplay

Use the configured Groq provider to play one turn each time you enter `step`.
Use `objective <text>` to change the goal, `observe` to display the public
observation, `restart` to reset the game, or `quit` to exit. The original
manual CLI remains available.

```powershell
uv run --env-file .env python -m backend.agent.cli --live --objective "Find the treasure and return safely."
```

To smoke-test one live inference and one action attempt, run:

```powershell
uv run --env-file .env python -m backend.agent.cli --live --once --objective "Explore safely and find the treasure."
```

The output shows the decision and inference metadata, the engine's execution
result, and the current public observation. Applied and blocked attempts each
consume one turn. Failed inference and stale decisions consume no turns.

The controller snapshots the current run and observed turn, releases the session
lock during inference, then checks the snapshot and submits the action under
the same lock. Restart invalidates outstanding Agent decisions even at turn
zero. This guard applies to supervised Agent submissions. The existing HTTP
action contract still has the delayed-request limitation described in the
[v0.1.0 notes](docs/releases/v0.1.0.md).

### Browser Agent mode

After configuring your Groq key in the local `.env`, launch the local server:

```powershell
uv run --env-file .env uvicorn backend.main:app --reload
```

Open [AgentQuest](http://127.0.0.1:8000/), switch **Control mode** to **Agent**,
enter a mission objective, and click **Agent Step**. Wait for the proposal and
the engine outcome. The map and turn counter refresh from the server. A blocked
action still consumes one turn. Click again for another supervised turn or
switch to **Manual** to continue the same game. The objective stays in the
browser tab across steps and refreshes.

The browser disables other action controls while a step is pending. Clicking
**Restart** during inference queues the reset until the step settles, and
the prior result is discarded from the display. If the connection drops, use
**Reconnect** to check the same operation before taking another step.

`POST /api/games/{session_id}/agent/step` takes `operation_id`, `expected_turn`,
and an `objective` of 1–500 characters. It returns the public Agent turn result
with the proposal, execution, observation, error, and model metadata as available.
An identical retry returns the original result, including after a restart.
While the original is pending, the server returns HTTP 409 with
`agent_operation_pending`. A changed payload or indeterminate result also
returns HTTP 409 with a distinct code. Clients should refresh the current game
after reading a historical receipt. Operation receipts are stored in the
same server process as the game sessions.

### Behavioral baseline

The [baseline protocol and collection guide](experiments/agent_baseline/README.md)
describe five supervised runs, the trace export format, and offline analysis.
The five-run behavioral baseline and the six-attempt live pilot use separate protocols. The final evaluation summarizes the recorded pilot. [Evaluation report](docs/final/evaluation.md)

The [offline comparison harness](experiments/agent_comparison/README.md)
replays eight scripted scenarios under the baseline, memory-only, and
memory-plus-planning configurations without contacting Groq.

### Agent memory and recovery hints

Memory is disabled by default. To enable it for supervised CLI or browser
Agent steps, set `AGENT_MEMORY_ENABLED=true` in your local `.env`, then start
the desired runner. Set it to `false` and relaunch to disable it.

```powershell
# Browser Agent
uv run --env-file .env uvicorn backend.main:app
# Or launch the supervised terminal Agent
uv run --env-file .env python -m backend.agent.cli --live
```

Each run keeps a process-local record of observed visits, discovered tiles
and objects, and up to 12 authoritative Agent action attempts. Restart
creates a fresh memory. Manual turns between Agent steps break recovery
patterns, and the Agent does not reconstruct a manual path it did not observe.
Two consecutive identical blocked attempts or a four-position alternating
movement pattern can produce a short advisory hint. The Agent still
proposes one action per step and the engine determines its outcome.

To keep the added prompt compact, the summary includes up to eight recent
visited positions, four recent action outcomes, and four observed movement
obstacles. It omits oversized action entries and uses counts for discoveries
already described by the public observation. The original pre-memory baseline
requires `AGENT_MEMORY_ENABLED=false` and records the setting in its trace.

### Agent subgoals

Set `AGENT_MEMORY_ENABLED=true` and `AGENT_PLANNING_ENABLED=true` in the local
`.env` and relaunch the browser server or supervised CLI to enable planning.
Setting planning to `false` retains memory-only behavior. Both settings default
to `false`. Planning without memory produces a configuration error.

The planner keeps one active subgoal and its most recent transition per run.
It recognizes affirmative treasure missions, explicit exploration requests,
and inspection of a named known object. Other objectives stay intact and
receive a generic investigation subgoal. Completed, repeatedly blocked, or
invalidated goals are reconsidered from current public evidence and bounded
memory. A changed objective invalidates the previous active goal.

Any suggested route covers discovered tiles and avoids last-known locks,
alert guards, and armed traps. The prompt includes at most four route steps,
two subgoal records, and a short reason. A remembered route can become stale.
The planner supplies advice to the existing decision call and leaves action
selection and execution to the supervised Agent and engine.

When planning is enabled, look for `plan` in the terminal Agent result or in
the browser's `POST /api/games/{session_id}/agent/step` response in DevTools.
It reports the active subgoal, previous status, replanning reason, and any
known route prefix. The original baseline requires both flags to be off and
records both values in its metadata.

## Target project structure

```text
agentquest/
├── AGENTS.md
├── README.md
├── pyproject.toml
├── uv.lock                 # Generated by `uv lock`
├── requirements.txt       # Optional pip fallback
├── .gitignore
├── backend/
│   ├── main.py
│   ├── api/
│   │   ├── routes.py
│   │   └── schemas.py
│   ├── engine/
│   │   ├── models.py
│   │   ├── world.py
│   │   ├── actions.py
│   │   ├── rules.py
│   │   ├── observations.py
│   │   └── session.py
│   └── data/forgotten_vault.json
├── frontend/
│   ├── index.html
│   ├── css/style.css
│   ├── js/{api,game,renderer,controls}.js
│   └── assets/sprites/
└── tests/
    ├── test_world.py
    ├── test_actions.py
    ├── test_rules.py
    ├── test_observations.py
    └── test_api.py
```

## Milestone 1 development order

1. Implement typed world and runtime state models.
2. Build a validated Forgotten Vault grid, guaranteeing two distinct routes to the Vault.
3. Implement and test the five deterministic actions and terminal rules.
4. Add FastAPI sessions and a one-action-per-request endpoint.
5. Build Canvas map rendering, action selector and click-to-act controls.
6. Add browser-level manual playthrough tests and stabilize.

## Forgotten Vault

`backend.engine.world.load_world()` loads the 17×13 level and validates area
connections, entity placement, and both routes. The diagram labels each floor
tile by area.

```text
#################
#################
#################
#######GGGGGGG###
#######G#####G###
#######G#####VVV#
#XEEEJJJ#####VVV#
#####S#T#####VVV#
###SSS#T#####T###
###SSS#TTTTTTT###
#################
#################
#################
```

`E` Entrance, `J` Junction, `S` Storage, `G` Guard Post, `T` Service
Tunnel, `V` Vault, `X` Exit, `#` wall.

Storage holds the Bronze Key, Toolkit, and Decoy. The Guard Post requires
the Decoy. The Service Tunnel requires the Bronze Key, and the Toolkit
allows a damage-free crossing of its pressure plate. Both routes reach
the treasure and allow a return to Exit. Use `interact` on the optional
Entrance plaque to read its clue.

## Design commitments

- World definitions are immutable. Each in-memory `GameSession` owns its state, exploration memory, and action history.
- Coordinates use `[x, y]` in JSON, with the origin at the top left and tile lookup as `tiles[y][x]`.
- Each request carries a request ID, expected turn, and one typed action. Applied and blocked results consume a turn. Rejected results preserve the current turn.
- The history records accepted attempts, including blocked actions, with their arguments and results. Restart clears the history and exploration memory.
- Public observations show the current tile and its cardinal neighbors, plus last-seen tiles and objects. Inspection requires current visibility.

- One action per turn; failed but well-formed attempts also consume a turn.
- Four-direction movement; no pathfinding from a single map click.
- Server-authoritative deterministic rules and partial observations.
- Same action contract for manual UI and future LLM tool calls.
- Return to the Exit with the treasure to win.

See [AGENTS.md](AGENTS.md) for the detailed repository instructions for coding agents and collaborators.
