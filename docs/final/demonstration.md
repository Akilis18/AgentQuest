# Reproduce the AgentQuest demonstration

Use PowerShell from the repository root with Python 3.11 or 3.12 and uv installed. The local browser and backend run on the same server.

```powershell
uv sync --locked --python 3.11
uv run uvicorn backend.main:app
```

Open the game at [http://127.0.0.1:8000/](http://127.0.0.1:8000/). The API reference is available at [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs).

## Manual walkthrough

1. Click **New game**. Point out turn 0, three health, empty inventory, and the unexplored map.
2. Keep **Control mode** on **Manual**. Press the east arrow once and wait for the turn counter and visible map to update.
3. Click **Restart** to return to spawn. Attempt north using the on-screen arrow. Point out the blocked result and the consumed turn in **Recent actions**.
4. Select **Interact**, choose the entrance plaque, and click **Execute action** to read the clue. Other interactions use the same item or target selectors. If you want to verify an entire manual route before presenting, use the tagged Guard Post walkthrough. [Milestone 1 walkthrough](../milestone-1-demo.md)

## Optional live Agent segment

With live inference authorized for the presentation, stop the manual server. Create a local environment file if needed.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Edit the ignored `.env` locally. Set `GROQ_API_KEY` to your key and keep the editor out of the screen share. Set `AGENT_MEMORY_ENABLED=true` and `AGENT_PLANNING_ENABLED=true` to show the full configuration. For memory only, enable memory and disable planning. Both flags default to false, and planning requires memory. Relaunch after changing settings.

```powershell
uv run --env-file .env uvicorn backend.main:app
```

1. Open the game, click **New game**, and set **Control mode** to **Agent**.
2. Enter a mission such as “Explore the entrance, then find the treasure and return safely.” Edit the field to show the objective can change between steps.
3. Click **Agent Step** once. Point out the proposed action, its explanation, the actual engine outcome, and model metadata if available. Compare the turn and map before and after. An applied or blocked action consumes one turn. A provider failure consumes zero turns.
4. If planning is enabled, optionally show the public `plan` field in the response for `POST /api/games/{session_id}/agent/step` in DevTools. It is advisory. Switch to **Manual** to show that both modes share the same session.

Budget one decision for this segment and describe the observed result as it happens. The short demo fits in roughly three to five minutes.

## Offline fallback and verification

Use the Manual walkthrough, then show the recorded deterministic pass matrix and the saved S02 pilot actions from the evaluation document. The prior pilot rows are evidence from their original run. For a fresh offline replay, direct the output to a new directory.

```powershell
$comparisonOutput = Join-Path ([System.IO.Path]::GetTempPath()) ('agentquest-demo-' + [guid]::NewGuid())
uv run python -m experiments.agent_comparison.runner --output $comparisonOutput
uv run python -m experiments.agent_live_pilot.runner --dry-run
uv run pytest -v -W error
```

Open `report.md` and `comparison.csv` in the new comparison output directory. The normal deterministic output directory is `experiments/agent_comparison/outputs/`. The earlier live batch is under `experiments/agent_live_pilot/outputs/pilot-01/` in the collection workspace. The offline dry-run validates six matching checkpoints without needing a key. [Evaluation](evaluation.md)

For Chromium tests, leave the local server running without `.env`, and use Node.js 22+ and an installed Chromium browser in a second terminal.

```powershell
node --test tests/browser/game.test.mjs
```

| Symptom | What to check |
| --- | --- |
| Page fails to load | Run from the repository root and check the port in Uvicorn's output. Use `AGENTQUEST_URL` for browser tests on another port. |
| Groq configuration or authentication error | Check the local key, model, and response mode. Use the offline fallback if the live service is unavailable. |
| Browser connection interruption | Use **Reconnect** to settle the existing operation before taking another step. Create a new game if the server process restarted and lost the session. |
| Browser runner cannot find Chromium | Set `AGENTQUEST_CHROME` to the installed browser executable. |
| uv cache access fails | With dependencies already installed, use `uv --no-cache run --no-sync` for the run commands. |
