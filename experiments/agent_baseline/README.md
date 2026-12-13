# Supervised Agent behavioral baseline

The [fixed protocol](config/baseline.json) predeclares five Forgotten Vault
runs with Groq `openai/gpt-oss-20b`, strict structured output, and the
objective “Find the treasure and return safely.” The tooling records the
existing decisions and authoritative game outcomes without changing the prompt,
provider, or gameplay.

**Status** — Live baseline data has not been collected.

**Amended budget** — The primary cutoff is 80 consumed turns. The documented
[Guard Post route](../../docs/milestone-1-demo.md#guard-post-walkthrough) wins
in 52 consumed turns with 3 health in the deterministic engine. Turn 40
remains a diagnostic checkpoint. Play continues after that checkpoint unless
a separate stopping condition applies.

## Collect the five runs

1. Use a clean checkout of the agreed baseline revision. Record the output
   of `git rev-parse HEAD` and `git status --short`. The trace records both
   the checked-out SHA and whether the tree was dirty.
2. In the local `.env`, configure the key and confirm
   `AGENT_PROVIDER=groq`, `AGENT_MODEL=openai/gpt-oss-20b`, and
   `AGENT_RESPONSE_MODE=strict`, `AGENT_MEMORY_ENABLED=false`, and
   `AGENT_PLANNING_ENABLED=false`. The baseline rejects starts with memory
   or planning enabled to preserve the original decision context.
   Use the same token limit and timeout
   throughout. Start one server process without hot reload.

   ```powershell
   uv sync --locked
   uv run --env-file .env uvicorn backend.main:app
   ```

3. Open [AgentQuest](http://127.0.0.1:8000/). Expand **Behavioral baseline**
   and click **Start baseline run**. This creates a fresh session in Agent
   mode. Confirm its locked objective and run number on screen.
4. Click **Agent Step** manually once per decision and wait for the result.
   Avoid manual gameplay. Blocked actions use a turn. Invalid decisions
   count as attempts and leave the turn unchanged. Reconnect with the same
   operation if a response is lost.
5. The collector stops on victory, defeat, 80 consumed turns, or a provider
   failure or synchronization error. To stop early, choose **Aborted** or
   **Technical interruption** and click **Stop run**.
6. Click **Download trace** and place the JSONL file in
   `experiments/agent_baseline/runs/`. Repeat from **Start baseline run**
   until all five independent slots are complete. Keep one server process
   running throughout the batch.

### Recover a lost start response

Keep the original server running and avoid clicking **Start baseline run**
again while the first request's outcome is unknown. Find the assigned session
and inspect its slot and outcome before taking another step.

```powershell
$runsUrl = "http://127.0.0.1:8000/api/baseline/runs"
foreach ($id in (Invoke-RestMethod $runsUrl)) {
    [pscustomobject]@{ Session = $id; Run = Invoke-RestMethod "$runsUrl/$id" }
}
```

If the browser never learned the assigned session ID, there is no browser
resume control. Use the matching session ID to preserve the trace. If the
run is still active and cannot be resumed, finish it as a technical
interruption first. A completed run keeps its original outcome.

```powershell
$id = "<assigned session ID>"
$run = Invoke-RestMethod "$runsUrl/$id"
if (-not $run.outcome) {
    $run = Invoke-RestMethod -Method Post "${runsUrl}/$id/finish?reason=technical_error"
}
$tracePath = "experiments/agent_baseline/runs/$($run.run_id).jsonl"
New-Item -ItemType Directory -Force (Split-Path $tracePath) | Out-Null
Invoke-WebRequest "$runsUrl/$id/trace" -OutFile $tracePath
```

An export without a run-end record is incomplete. If the server exited or
restarted before export, its process-local data may be gone. Leave an
unrecoverable slot missing in the original batch and keep any partial export.
Continue to the next slot only after accounting for the assigned run.

## Validate and analyze

From the repository root, run:

```powershell
$traces = @(Get-ChildItem experiments/agent_baseline/runs -Filter '*.jsonl' | Select-Object -ExpandProperty FullName)
uv run python -m experiments.agent_baseline.analyze --require-complete @traces
```

The command validates the records and writes one JSON summary per run,
`aggregate.csv`, and `aggregate.md` to `experiments/agent_baseline/summaries/`.
Use `--output <directory>` to select another destination. Omit
`--require-complete` for a partial batch report. Missing slots remain in the
predeclared denominator. Git ignores the standard run and summary directories.

### JSON Lines format, version 1

| Record | Fields |
|---|---|
| `run_start` | `kind`, `schema_version`, `batch_id`, `run_id`, `session_id`, `slot`, UTC `timestamp`, fixed `protocol` including `max_game_turns` and `diagnostic_checkpoint_turn`, `metadata`, and initial public `initial` observation |
| `step` | `kind`, `run_id`, `operation_id`, UTC `timestamp`, nullable one-based `inference_attempt`, public `before` observation, and the public Agent turn result fields `session_id`, `outcome`, `observed_turn`, `resulting_turn`, `decision`, `execution`, `observation`, `error` |
| `run_end` | `kind`, `run_id`, UTC `timestamp`, `outcome`, `complete`, `final_turn`, `final_status` |

`metadata` records the Git SHA and dirty state, SHA-256 hashes of the world
file and system prompt, experiment start time, and configured provider, model,
response mode, reasoning effort, timeout, output limit, choices, memory and
planning settings, and SDK
retries. There is no model-side seed in the current provider call.
`decision` carries the canonical action, explanation, provider, actual model
ID, latency, and reported token counts where available. For a request rejected
before inference, the before observation is the admission snapshot and the
attempt index is null. No credential, authorization header, or private map
state enters the export.

### Counting rules

- Applied and blocked engine results each consume one turn. Failed or invalid
  inference and stale proposals consume none. The attempt counter counts calls
  to the provider interface, which can include configuration failures before
  an actual Groq request.
- A repeated action matches the preceding consumed action's type and arguments.
  Repeated blocked actions get their own count. Exact duplicate operation
  records are counted once. Conflicting duplicates fail validation.
- Movement loops are sliding four-position windows matching A → B → A → B.
  Consecutive stationary positions are collapsed. Overlapping windows count.
  These indicators alone establish no cause or mistake.
- Visited positions and discovered tile coordinates come from public
  observations. Treasure acquisition is counted when `vault_treasure`
  appears in the public inventory.
- The checkpoint summary captures public position, health, game status,
  inference attempts, visited positions, discovered tiles, and treasure
  acquisition as of the action that consumed turn 40. It is null if the run
  ends earlier. The aggregate report counts how many traces reached it.
- Latency and token totals use available fields only. Sample counts show how
  much metadata was present. Zero available samples produce null totals.
- Victory rate uses five predeclared slots. Engine defeats, turn limits,
  technical interruptions, aborts, and missing slots are reported separately.
  Mean turns are reported by outcome for complete traces.

### Synthetic example

The offline fixture in [test_baseline.py](../../tests/test_baseline.py) walks
east, west, east, hits the same wall twice, returns invalid JSON, then
simulates a provider failure. Its summary has **5 turns**, **7 attempts**,
**2 blocked actions**, **1 repeated blocked action**, **1 movement loop**,
and **2 visited positions**. Its outcome is `technical_error` and token
usage is null. Run it with `uv run pytest tests/test_baseline.py -v -W error`.

## Limits

The server keeps append-only records in memory and exports snapshots as JSONL.
Download a trace after each run. A server crash or reload can lose unexported
records and starts a separate batch. An export without a footer is incomplete
and analyzed as a technical interruption. An assigned slot with no export
remains missing. Keep partial exports for evidence and avoid pooling different
batches. LLM sampling can vary across runs even under the same configuration.
