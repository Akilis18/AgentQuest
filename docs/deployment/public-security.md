# DEP-C2 public backend security

The [public identity contract](public-identity.md) remains the entry point. The public factory exposes six Manual and identity routes. Passing an explicitly initialized `ReservationStore` provides an internal admission service for mocked operations. The default factory has no admission service. Neither configuration exposes Agent, credential, research, documentation or debug routes.

## Retention and request limits

| Scope | Policy |
| --- | --- |
| Session | 30 minutes idle, two hours absolute, token valid for at most 20 minutes. The earlier deadline controls access. |
| Registry | 200 active sessions maximum. `max_sessions` accepts 1–200. A full registry returns 429 with a 30-second retry suggestion. |
| Creation | Five per rolling minute and 30 per rolling hour per IPv4 address or IPv6 /64. At most 4,096 network buckets, with expired buckets pruned. |
| Protected requests | 60 per rolling minute per token and 30 per rolling minute per game. Token renewal resets the token window only. Termination remains available even at the limit. |
| Manual and restart | 20 new Manual attempts and three new restarts per rolling minute per game. |
| Retention | At most 1,000 operation records across Manual actions, restarts and Agent reservations per session. |

Creation and authenticated request windows charge before body parsing, including malformed bodies and receipt replays. Ownership is checked again after reading the body. Missing or invalid authorization, rejected origins and early HTTP framing errors require upstream traffic limits. A matching replay uses no additional action, restart or inference allocation. Engine rejections that require a receipt count toward the retention bound. A newly rejected admission does not reserve an operation. A full operation history returns 409 `operation_limit` for new work. Existing receipts remain retrievable. Create a new session to continue. This preserves exact replay behavior and the engine's full current-run history without evicting records needed for correctness.

The app checks deadlines on access and creation. Its lifespan task sweeps every 30 seconds. Cleanup takes the session lock and rechecks current deadlines before revoking access. Shutdown disables admission, cancels and awaits the task, and releases session state. Expired sessions lose their receipts and verifier. A disconnected client cannot recover a session after its token expires.

The default source is the ASGI peer address. The app ignores incoming forwarding headers. For DEP-C7, configure the trusted reverse proxy to strip visitor-supplied forwarding headers and set the client address from the actual connection. Restrict the backend to that proxy and configure the ASGI server to trust only its specific addresses. Never trust all proxies. A direct deployment should disable proxy header processing. Network buckets are a resource control and do not identify people.

## Admission and synchronization

The internal mock service requires an explicit synthetic credential binding and settings version. Under the authorized session lock, `connect_synthetic(expires_at)` assigns a session ID, generation and expiry. `disconnect()` clears the binding and increments the generation. No material for authenticating to a provider is present. These operations have no public HTTP routes.

1. **Admission.** Verify ownership, receipts, current run and turn, nonterminal state, approved settings and the exact unexpired binding. Missing, expired, disconnected, foreign or stale bindings fail before reservation. Enforce one active operation per session, four globally, four attempts per rolling minute and 30 per session. A retry replays a settled receipt or reports pending. New IDs cannot bypass the active slot.
2. **Reserved.** Persist the charge and verify the pending row. A reserved operation can be revoked before dispatch. No provider call follows a failed reservation.
3. **Dispatch authorized.** Under the session lock and admission gate, recheck the authorization, generations, settings, run, turn and deadline. Hand off once to a dedicated mock worker. A scheduled worker checks those conditions again before accepting the request as **in flight**. Revocation before acceptance prevents the callback. The transition into flight is the dispatch point. After that point the callback may still run and usage may already have occurred.
4. **Response received.** The worker receives only the prepared public context. It returns one proposal through a future. The caller validates the canonical decision and action. A redirect response is invalid. The mock service makes no retries or follow-up requests.
5. **Submission authorized.** Recheck ownership and all generations, including the emergency shutdown epoch, with the session lock, gate and memory lock held. The shared controller commit performs the engine's guarded submission and updates memory and planning. The same critical section records the result. Restart, disconnect, termination, expiry or shutdown winning this race prevents submission.
6. **Terminal state.** Completed operations replay the result. Failed and revoked operations retain a safe error. Timeouts and interruptions are indeterminate and stay charged. A delayed response cannot commit because only the waiting caller can submit. Shutdown followed by re-enabling cannot revive a pending operation.

The registry lock protects membership and creation limits. Release it before waiting on a session. The session lock precedes the registry lock for removal, or the admission gate for dispatch and commit. The memory lock precedes the engine lock. Never hold those locks across SQLite I/O or a provider callback. Renewal returns `agent_busy` while work is active. Manual actions and restarts can invalidate a pending proposal.

The 30-second attempt deadline uses monotonic time starting at entry. Dispatch, response waiting and submission share the same deadline. The callback wait is bounded by the remaining time. SQLite uses a separate one-second lock timeout. Finalization and local synchronization can add time to the caller's return. A timed-out thread cannot be forcibly stopped. The session and global slots stay occupied until the underlying callback settles, even past the durable lease. Four permanently hung callbacks can exhaust capacity until the process is replaced.

DEP-C3 must use a transport that accepts the authorized request and obtains its credential at the guarded handoff. A queued callback must never capture a key before authorization. A blocking SDK call cannot be treated as canceled when its caller stops waiting. Require a bounded transport deadline, disabled redirects and retries, and tests at the actual outbound request boundary before enabling live inference.

## Durable accounting

`ReservationStore.initialize(path)` creates an empty SQLite ledger once. Normal startup uses `ReservationStore(path)` against the existing file. Missing or unusable storage fails closed for inference. Use a writable, persistent, access-restricted local filesystem outside the source checkout. The ledger stores only a random ID, UTC start timestamp, lease deadline and status. Counts are derived from the reservations. No user identifiers, token verifiers, keys, prompts, game data or provider payloads are written.

An immediate SQLite transaction checks the 300-attempt UTC-day limit and the four active leases before inserting a pending record. A successful reservation remains charged across restarts, failures and uncertain outcomes. A two-minute lease limits the time a crashed process occupies a slot. Expired pending rows become uncertain on the next successful reservation. Previous-day records are pruned once their leases expire. The store checks file identity during its lifetime and refuses missing or replaced files. A missing, expired or already finalized reservation raises a sanitized storage error. Failed verification or finalization disables admission for operator review. The original receipt remains authoritative and the service never repeats the operation. A failed finalization leaves the original charge intact. The in-process gate continues to count a running callback even after its lease expires.

Never initialize a replacement ledger to recover a missing file. Keep inference disabled until the operator restores a trusted ledger with the current budget intact or establishes that the budget window has elapsed. File identity checks cannot detect a rollback in place or establish continuity across process replacement. Restrict access and prevent overlapping replicas or unattended ledger replacement.

Use one process and replica. A second worker would have a separate session registry and could not safely resolve ownership or future process-local credentials. A lease is a crash-recovery bound, not a provider timeout. The real provider must meet the same deadline and retry policy before release.

## HTTP and logging

The production browser origin is `https://akilis18.github.io`. Development origins must be explicitly configured loopback origins. Only GET, POST and DELETE are allowed through preflight, with the authorization, JSON and operation headers needed by the current routes. No cookie credentials or wildcard origins are enabled. Requests without an Origin still require ownership. The app rejects disallowed origins, redirects, unexpected query strings, invalid JSON media types, duplicate keys and bodies over 16 KiB. It sets no-store, no-sniff, no-referrer, framing restrictions and an API content security policy.

The application logger emits the fixed event `public_request`, numeric status and elapsed milliseconds. Ledger errors emit only the fixed categories `reservation_unavailable`, `reservation_invalid` or `reservation_finalize_failed`. Use a formatter that allowlists those fields. Do not log request or response objects, raw paths, IPs, headers, bodies, tokens, objectives, credentials, game traces or underlying exception messages. DEP-C7 must disable or redact Uvicorn access logs, proxy and platform logs, tracing, crash collection and diagnostics separately. Confirm the actual hosted output with synthetic canaries.

Run offline checks with `uv run pytest -v -W error`. The public tests use isolated applications and synthetic identities. The admission tests inject local callbacks and temporary SQLite ledgers.
