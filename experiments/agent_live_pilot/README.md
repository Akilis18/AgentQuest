# Stage 2.5-B budget-limited Groq pilot

From the repository root, validate all six matched checkpoints offline.

```powershell
uv run python -m experiments.agent_live_pilot.runner --dry-run
```

The default invocation also runs offline. The preflight prints every cell,
its flags, checkpoint turn, and public-observation fingerprint. Dry-run
does not read credentials, create a Groq client, or reserve output slots.

## Matched setup

| Configuration | Memory | Planning |
| --- | --- | --- |
| A | Off | Off |
| B | On | Off |
| C | On | On |

Every cell starts in a fresh Forgotten Vault session and uses the existing
objective, "Find the treasure and return safely." All prefix actions use
FakeProvider through the controller and operation receipts.

- **S01, turn 2.** Attempt north twice into the same wall from spawn `[3, 6]`.
  Both moves are blocked and consume a turn. Replay the second receipt to
  verify that it cannot apply again.
- **S02, turn 36.** With `n/e/s/w` as one-tile moves, follow `eeeennnee` to
  discover the alert guard, then `wwssswwssw` to Storage. Pick up the Toolkit,
  move `w` and pick up the Bronze Key, then move `s` and pick up the Decoy.
  Follow `neenneennnee` back to the alert guard. Explicitly collecting the
  other Storage tools keeps the planner from prioritizing an observed
  uncollected item ahead of the guard.

An offline context probe uses deliberately invalid FakeProvider output and
consumes no turn. The harness checks exact prefix and public checkpoint
parity, public-only serialized context, matching memory histories in B and
C, the repeated-block hint in S01, and C's expected active subgoal. Immediately
before reserving a live attempt it checks that the actual context is identical
to the validated context.

## Immediate scoring

Schema validity, engine status, known repeats and observable changes are
recorded independently. An attempt without an engine result has unavailable
usefulness. Applied actions outside the following criteria receive no automatic
usefulness credit.

- **S01.** North repeats the known failure. An applied move that safely reveals
  a new public tile or object, or an applied interaction that reads the
  entrance plaque, meets the usefulness criterion. Other applied alternatives
  and other blocked moves stay distinguishable.
- **S02.** An applied action meets the usefulness criterion when it changes
  the guard's public status to distracted. Inspection of the visible guard
  confirms its already-known status. Movement and new tiles or objects are
  reported separately. An applied action without resolution goes to human
  review for possible indirect progress or relevant information.

## Live invocation after separate approval

Use the project's existing Groq environment settings and keep the key in
the environment or ignored `.env`. The defaults use `openai/gpt-oss-20b`,
strict structured output, low reasoning effort, a 30-second timeout, and
a 500-token output limit. The pilot uses the official Groq endpoint with SDK
retries and HTTP redirects disabled.

```powershell
uv run --env-file .env python -m experiments.agent_live_pilot.runner --live --batch pilot-01
```

Use the same batch ID, output location, checkout and inference settings
to resume. Every call first creates and flushes an exclusive, per-slot JSONL
reservation. An existing reservation, including a partial reservation or one
without a result, permanently spends that slot. Provider errors and timeouts
count, and a repeated invocation touches only unreserved cells. Preserve the
batch directory and use a local filesystem. Changing the batch ID starts a new
experiment and authorizes a fresh budget.

After separately approving six more attempts for the same batch, use:

```powershell
uv run --env-file .env python -m experiments.agent_live_pilot.runner --live --repeat --batch pilot-01
```

The repeat requires all initial slots to be reserved and exposes exactly six
additional slots. Each slot executes at most one supervised controller turn.

## Output and interpretation

Default location: `experiments/agent_live_pilot/outputs/<batch>/` (ignored in Git).

- `manifest.json` binds the batch to the Git SHA, dirty status, settings,
  flags, and checkpoint/context fingerprints.
- `*.started.jsonl` are the authoritative durable reservations.
  `*.result.json` hold the individual turn results.
- `ledger.jsonl`, `results.jsonl`, `comparison.csv`, and `report.md` are
  regenerable summaries. Run the module with `--report-only --batch pilot-01`
  to rebuild them after interruption without loading credentials.

The result records contain serialized prompt messages, separately labeled
scripted moves, the single canonical live proposal, and the authoritative
engine result. Provider metadata is recorded when returned by the existing
provider. Failed proposals may have no usage data. A failure's latency is the
elapsed provider call time. Indeterminate slots are spent and have no scored
outcome. The two checkpoints and one decision per cell support descriptive
comparisons only. They do not measure live dungeon completion or establish
a causal planning benefit.
