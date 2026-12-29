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

The request windows count validated, authorized requests, including receipt replays. A matching replay uses no additional action, restart or inference allocation. Engine rejections that require a receipt count toward the retention bound. A newly rejected admission does not reserve an operation. A full operation history returns 409 `operation_limit` for new work. Existing receipts remain retrievable. Create a new session to continue. This preserves exact replay behavior and the engine's full current-run history without evicting records needed for correctness.

The app checks deadlines on access and creation. Its lifespan task sweeps every 30 seconds. Cleanup takes the session lock and rechecks current deadlines before revoking access. Shutdown disables admission, cancels and awaits the task, and releases session state. Expired sessions lose their receipts and verifier. A disconnected client cannot recover a session after its token expires.

The default source is the ASGI peer address. The app ignores incoming forwarding headers. For DEP-C7, configure the trusted reverse proxy to strip visitor-supplied forwarding headers and set the client address from the actual connection. Restrict the backend to that proxy and configure the ASGI server to trust only its specific addresses. Never trust all proxies. A direct deployment should disable proxy header processing. Network buckets are a resource control and do not identify people.

## Admission and synchronization

1. Authenticate, check the operation receipt and validate the game, turn and run. A matching completed receipt is replayed. A pending operation, changed payload or different concurrent operation is rejected before dispatch.
2. Admit at most one active operation per session and four globally. Allow four attempts per rolling minute and 30 per session across restarts and credential changes. Reject excess immediately.
3. Reserve a durable attempt before calling the supplied mock. Recheck ownership, run, turn, settings version, credential generation and shutdown generation. No registry or session lock is held during the callback or SQLite I/O.
4. Validate the proposed action and repeat the checks at commit. Use the engine's guarded submission against the original run identity. Manual actions and restarts can invalidate an outstanding proposal. Renewal waits for the operation to settle by returning `agent_busy`. Termination invalidates access immediately.
5. Record the result or a sanitized failure. A timeout or interruption remains charged. No automatic retries occur. An emergency shutdown invalidates pending proposals even if admission is enabled again before they return.

The registry lock protects membership and creation limits. Release it before waiting on a session. While holding a session lock, the code may briefly acquire the registry lock for removal or the admission gate for a check. The engine lock comes last. No code waits for a session while holding the gate. Future credential changes must use the session lock and advance the credential generation. DEP-C3 must keep its final authorization checks and authoritative commit in the same critical section.

## Durable accounting

`ReservationStore.initialize(path)` creates an empty SQLite ledger once. Normal startup uses `ReservationStore(path)` against the existing file. Missing or unusable storage fails closed for inference. Use a writable, persistent, access-restricted local filesystem outside the source checkout. The ledger stores only a random ID, UTC start timestamp, lease deadline and status. Counts are derived from the reservations. No user identifiers, token verifiers, keys, prompts, game data or provider payloads are written.

An immediate SQLite transaction checks the 300-attempt UTC-day limit and the four active leases before inserting a pending record. A successful reservation remains charged across restarts, failures and uncertain outcomes. A two-minute lease limits the time a crashed process occupies a slot. Expired pending rows become uncertain on the next successful reservation. Previous-day records are pruned once their leases expire. A failed finalization leaves the original charge intact. The in-process gate continues to count a running callback even after its lease expires.

Use one process and replica. A second worker would have a separate session registry and could not safely resolve ownership or future process-local credentials. A lease is a crash-recovery bound, not a provider timeout. DEP-C3 must impose a shorter provider deadline and retain the explicit no-retry policy.

## HTTP and logging

The production browser origin is `https://akilis18.github.io`. Development origins must be explicitly configured loopback origins. Only GET, POST and DELETE are allowed through preflight, with the authorization, JSON and operation headers needed by the current routes. No cookie credentials or wildcard origins are enabled. Requests without an Origin still require ownership. The app rejects disallowed origins, redirects, unexpected query strings, invalid JSON media types, duplicate keys and bodies over 16 KiB. It sets no-store, no-sniff, no-referrer, framing restrictions and an API content security policy.

The application logger emits the fixed event `public_request`, numeric status and elapsed milliseconds. Use a formatter that allowlists those fields. Do not log request or response objects, raw paths, IPs, headers, bodies, tokens, objectives, credentials, game traces or underlying exception messages. DEP-C7 must disable or redact Uvicorn access logs, proxy and platform logs, tracing, crash collection and diagnostics separately. Confirm the actual hosted output with synthetic canaries.

Run offline checks with `uv run pytest -v -W error`. The public tests use isolated applications and synthetic identities. The admission tests inject local callbacks and temporary SQLite ledgers.
