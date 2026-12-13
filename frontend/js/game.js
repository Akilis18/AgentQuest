import { api, ApiError } from "./api.js";
import { bindControls, labelFor } from "./controls.js";
import { createRenderer } from "./renderer.js";

const $ = (id) => document.getElementById(id);
const storageKey = "agentquest-session";
const history = [];
let sessionId = null;
let pending = null;
let pendingAgent = null;
let queuedRestart = false;
let agentResult = null;
let agentNotice = "";
let objective = "Find the treasure and return safely.";
let observation = null;
let busy = false;
let disconnected = false;
let baseline = null;

try {
  const saved = JSON.parse(sessionStorage.getItem(storageKey));
  sessionId = saved?.sessionId ?? null;
  pending = saved?.pending ?? null;
  pendingAgent = saved?.pendingAgent ?? null;
  queuedRestart = saved?.queuedRestart ?? false;
  objective = saved?.objective ?? objective;
  baseline = saved?.baseline ?? null;
} catch {
  // A restricted browser can still play within the current page.
}

const renderer = createRenderer($("map"));
const showControls = bindControls(submit, $("map"), renderer.tileFromEvent);
$("agent-objective").value = baseline?.objective ?? objective;
if (pendingAgent || baseline) $("control-mode").value = "agent";
if (baseline) $("baseline-controls").open = true;

function saveSession() {
  try {
    sessionStorage.setItem(storageKey, JSON.stringify({ sessionId, pending, pendingAgent, queuedRestart, objective, baseline }));
  } catch {
    // State remains available for this page.
  }
}

function feedback(message, outcome = "") {
  $("feedback").textContent = message;
  $("feedback").dataset.outcome = outcome;
}

function render() {
  const status = observation?.status;
  const terminal = status === "victory" || status === "defeat";
  const statusLabels = { in_progress: "In progress", victory: "Victory", defeat: "Defeat" };
  $("game-status").textContent = statusLabels[status] ?? (busy ? "Connecting" : "No game");
  $("game-status").dataset.state = status ?? "";
  $("position").textContent = observation ? `[${observation.position.join(", ")}]` : "—";
  $("turn").textContent = observation?.turn ?? "—";
  $("health-value").textContent = observation ? `${observation.health} of 3 health` : "Health unavailable";
  $("health").replaceChildren(...Array.from({ length: 3 }, (_, index) => {
    const heart = document.createElement("span");
    heart.className = index < (observation?.health ?? 0) ? "heart" : "heart empty";
    return heart;
  }));
  const items = observation?.inventory ?? [];
  $("inventory").replaceChildren(...(items.length ? items : [null]).map((item) => {
    const entry = document.createElement("li");
    entry.textContent = item ? labelFor(item) : "Empty";
    if (item) entry.dataset.item = item;
    return entry;
  }));
  $("ending").hidden = !terminal;
  $("ending").dataset.state = status ?? "";
  $("ending-title").textContent = statusLabels[status] ?? "";
  $("ending-message").textContent = status === "victory" ? "You escaped with the treasure." : "Restart to try again.";
  $("new-game").disabled = busy || Boolean(baseline && !baseline.outcome);
  $("restart").disabled = Boolean(baseline) || !sessionId || disconnected || queuedRestart || (busy && !pendingAgent);
  $("recover").hidden = !disconnected;
  $("recover").disabled = busy;
  const active = Boolean(observation && !busy && !disconnected && !terminal);
  const agentMode = $("control-mode").value === "agent";
  $("control-mode").disabled = busy || Boolean(pendingAgent || baseline);
  $("manual-controls").hidden = agentMode;
  $("agent-controls").hidden = !agentMode;
  $("agent-objective").disabled = busy || Boolean(pendingAgent || baseline);
  $("agent-step").disabled = !active || !(baseline?.objective ?? objective).trim() || Boolean(pendingAgent || baseline?.outcome);
  $("baseline-start").disabled = busy || Boolean(pendingAgent || (baseline && !baseline.outcome));
  $("baseline-start").hidden = Boolean(baseline && baseline.slot >= baseline.planned_runs);
  $("baseline-run").hidden = !baseline;
  $("baseline-finish").disabled = busy || Boolean(baseline?.outcome);
  const checkpoint = baseline?.diagnostic_checkpoint_turn;
  const reachedCheckpoint = observation && observation.turn >= checkpoint;
  $("baseline-progress").textContent = baseline ?
    `Run ${baseline.slot} of ${baseline.planned_runs} · Turn ${observation?.turn ?? "—"} of ${baseline.max_game_turns} · ${baseline.outcome ? labelFor(baseline.outcome) : "In progress"} · Checkpoint ${checkpoint}${reachedCheckpoint ? " reached" : ""}` :
    "Start a fresh Agent-only run with the fixed objective and turn budget.";
  if (baseline) $("baseline-export").href = `/api/baseline/runs/${encodeURIComponent(sessionId)}/trace`;
  $("agent-step").textContent = busy && pendingAgent ? "Generating…" : "Agent Step";
  $("agent-status").textContent = queuedRestart ? "Restart queued while the Agent step settles." :
    busy && pendingAgent ? "Generating an Agent decision…" : agentNotice;
  $("agent-result").hidden = !agentResult;
  if (agentResult) {
    const { decision, execution, outcome, resulting_turn: turn } = agentResult;
    const action = decision?.action;
    const args = action ? [action.direction, action.item_id, action.target].filter((value) => value !== undefined) : [];
    $("agent-action").textContent = action ? `Proposed: ${labelFor(action.type)} ${args.map((arg) =>
      Array.isArray(arg) ? `[${arg.join(", ")}]` : labelFor(arg)).join(" ")}` : "";
    $("agent-explanation").textContent = decision?.explanation ?? "";
    $("agent-outcome").textContent = `${labelFor(execution?.status ?? outcome)} · Turn ${turn ?? "—"}`;
    $("agent-metadata").textContent = decision ? [decision.model,
      decision.latency_ms == null ? "" : `${Math.round(decision.latency_ms)} ms`].filter(Boolean).join(" · ") : "";
  }
  showControls(observation, active && !agentMode);
  renderer.render(observation);
}

function showHistory() {
  $("history").replaceChildren(...history.map(({ turn, status, message }) => {
    const entry = document.createElement("li");
    entry.textContent = `Turn ${turn} · ${labelFor(status)} · ${message}`;
    return entry;
  }));
}

function record(result) {
  history.unshift(result);
  history.length = Math.min(history.length, 6);
  showHistory();
  feedback(result.message ?? labelFor(result.status), result.status);
}

async function run(operation) {
  if (busy) return;
  busy = true;
  render();
  try {
    await operation();
    disconnected = false;
  } catch (error) {
    if (error instanceof ApiError && error.status === 404 && sessionId) {
      sessionId = pending = pendingAgent = observation = agentResult = null;
      queuedRestart = false;
      agentNotice = "";
      baseline = null;
      $("agent-objective").value = objective;
      saveSession();
      history.length = 0;
      showHistory();
      feedback("This session has expired. Start a new game.");
      disconnected = false;
    } else {
      disconnected = true;
      if (pendingAgent) agentNotice = error instanceof ApiError && error.code === "agent_operation_pending"
        ? "The Agent is still working. Reconnect to check the same step."
        : "Agent step status is unknown. Reconnect to check the same step.";
      feedback(pending ? "Connection interrupted. Reconnect to check the last action." :
        "Unable to reach the game. Reconnect to refresh.");
    }
  } finally {
    busy = false;
    render();
  }
}

async function synchronize() {
  let turnResult = null;
  if (pendingAgent) {
    try {
      turnResult = await api.agentStep(sessionId, pendingAgent);
    } catch (error) {
      const settled = error instanceof ApiError && (error.status === 422 ||
        ["agent_operation_conflict", "agent_operation_indeterminate"].includes(error.code));
      if (!settled) throw error;
      agentNotice = error.status === 422 ? error.message : "Agent step could not be confirmed. Refreshing game state.";
    }
    pendingAgent = null;
    saveSession();
  }
  if (queuedRestart) return restartGame();
  if (pending) {
    try {
      record(await api.act(sessionId, pending));
    } catch (error) {
      if (!(error instanceof ApiError) || error.status !== 422) throw error;
      feedback(error.message, "rejected");
    }
    pending = null;
    saveSession();
  }
  const refreshed = (await api.observe(sessionId)).observation;
  if (observation && refreshed.turn < observation.turn) {
    history.length = 0;
    showHistory();
  }
  observation = refreshed;
  if (baseline) {
    baseline = await api.baselineProgress(sessionId);
    saveSession();
  }
  if (turnResult && refreshed.turn >= turnResult.resulting_turn) {
    agentResult = turnResult;
    agentNotice = turnResult.error ? `${turnResult.error.message} (${labelFor(turnResult.error.code)})` : "";
    if (turnResult.execution) record(turnResult.execution);
  } else if (turnResult) {
    agentResult = null;
    agentNotice = "This Agent result was superseded by a newer game state.";
  }
}

function loadGame(game) {
  sessionId = game.session_id;
  observation = game.observation;
  baseline = game.run ?? null;
  $("agent-objective").value = baseline?.objective ?? objective;
  if (baseline) $("control-mode").value = "agent";
  pending = pendingAgent = agentResult = null;
  queuedRestart = false;
  agentNotice = "";
  saveSession();
  history.length = 0;
  showHistory();
  feedback("You enter the Forgotten Vault.");
}

async function newGame() {
  loadGame(await api.create());
}

function submit(action) {
  if ($("control-mode").value !== "manual" || busy || disconnected || observation?.status !== "in_progress") return;
  run(async () => {
    pending = { request_id: crypto.randomUUID(), expected_turn: observation.turn, action };
    saveSession();
    await synchronize();
  });
}

async function restartGame() {
  queuedRestart = false;
  saveSession();
  observation = (await api.restart(sessionId)).observation;
  agentResult = null;
  agentNotice = "";
  history.length = 0;
  showHistory();
  feedback("The dungeon has been reset.");
}

$("control-mode").addEventListener("change", render);
$("agent-objective").addEventListener("input", () => {
  objective = $("agent-objective").value;
  agentNotice = objective.trim() ? "Objective updated for the next Agent step." : "Enter a mission objective.";
  saveSession();
  render();
});
$("agent-step").addEventListener("click", (event) => {
  if (event.detail > 1 || $("agent-step").disabled) return;
  run(async () => {
    pendingAgent = { operation_id: crypto.randomUUID(), expected_turn: observation.turn,
      objective: (baseline?.objective ?? objective).trim() };
    agentResult = null;
    agentNotice = "";
    saveSession();
    render();
    await synchronize();
  });
});
$("new-game").addEventListener("click", () => run(newGame));
$("baseline-start").addEventListener("click", () => run(async () => {
  try {
    loadGame(await api.startBaseline());
  } catch (error) {
    if (!(error instanceof ApiError) || error.status !== 409 || typeof error.code !== "string") throw error;
    feedback(error.code, "rejected");
  }
}));
$("baseline-finish").addEventListener("click", () => run(async () => {
  baseline = await api.finishBaseline(sessionId, $("baseline-reason").value);
  pendingAgent = null;
  saveSession();
  await synchronize();
}));
$("restart").addEventListener("click", () => {
  if (pendingAgent) {
    queuedRestart = true;
    saveSession();
    render();
    return;
  }
  run(restartGame);
});
$("recover").addEventListener("click", () => run(async () => {
  if (!sessionId) return newGame();
  feedback("Reconnected to the dungeon.");
  await synchronize();
}));

run(async () => {
  if (!sessionId) return newGame();
  feedback("You return to the Forgotten Vault.");
  await synchronize();
});
