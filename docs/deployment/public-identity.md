# DEP-C1 public session contract

`backend.public_main.create_public_app()` builds an isolated FastAPI application for offline contract tests. The local game continues to use `backend.main:app`. The public factory mounts only Manual gameplay and session identity. The future Agent settings, credential and step schemas are defined in `backend/api/public_schemas.py` for review.

## Requests

Use `/api/v1/games` as the collection and `/api/v1/games/{session_id}` as the game path. Send JSON bodies with `Content-Type: application/json`. All game requests require a single `Authorization: Bearer <access_token>` header. Keep the token in browser memory. Never put it in a URL, a game field, a log or persistent browser storage.

| Method and path | Request | Response |
| --- | --- | --- |
| POST collection | `{}` | 201 with server-generated ID, access token, expiry, run version 1, public observation and initial Agent settings. |
| GET game | No body | 200 with ID, run version and public observation. |
| POST game `/actions` | `X-Run-Version` and the existing `request_id`, `expected_turn`, `action` body | 200 with the authoritative action result for applied or blocked attempts. An engine rejection returns the same result shape with 409. |
| POST game `/restart` | `X-Run-Version`, `Idempotency-Key` and `{}` | 200 with the reset game and incremented run version. |
| POST game `/access/renew` | `{}` | 200 with the replacement token and expiry. |
| DELETE game | No body | 204 and immediate termination. |

All responses carry `Cache-Control: no-store`. Requests reject query strings, duplicate JSON fields, extra fields and bodies exceeding 16 KiB. Operation IDs use 1–128 ASCII letters, digits, dots, underscores, hyphens or colons, starting with a letter or digit. Keep the `aq1_` token prefix out of game fields.

## Ownership and state transitions

1. Creation issues a UUIDv4 session ID and a separate token with 256 random bits. The server retains a SHA-256 verifier and compares it in constant time. Token material is returned only at creation or renewal.
2. A protected request checks the header and session binding before parsing a body, then rechecks ownership and deadlines under the session lock before execution. The lock remains held for the short local operation. Missing, malformed, revoked or mismatched access returns a generic 401. A matching expired grant returns 401 with `access_expired`. Unauthorized requests cannot refresh activity, read receipts or change gameplay.
3. A successful renewal immediately replaces the verifier. Each grant lasts at most 20 minutes, capped by the original two-hour session deadline. The session idle limit is 30 minutes. Since a grant expires sooner, an inactive visitor loses access at the token deadline. Expired entries are removed on access or the next creation.
4. If a renewal response is lost, the old token cannot recover its replacement. Start a fresh session. A full page refresh also loses a memory-only token. A reconnect within the same page can use the current grant. A new session is independent. A client replacing a game should terminate the previous session first.
5. Restart keeps access and advances the run version. A delayed action with a new ID and an old version fails even when the reset turn matches. Identical retries of previously processed actions or restarts return their original result. Reusing an ID with different arguments or version returns 409. Refresh the game after a historical replay.
6. Termination removes the session, its verifier and receipts. Future credential disconnect will clear only provider access and preserve the game. It is distinct from termination.

Each session serializes its ownership checks, Manual operations, renewal and termination. The process-local registry loses all sessions on exit. See the [DEP-C2 controls](public-security.md) for lock order, resource limits and the mocked admission boundary.

## Integration boundary

The error envelope uses fixed `code` and `message` fields for transport and access failures. Rate-limit errors also include `retry_after` in seconds. The app does not log request values. Hosting must also suppress or redact access logs, headers, query strings and request bodies. An application cannot prevent a client from placing sensitive text in a URL before an upstream proxy sees it.

Run the focused suite from the repository root with `uv run pytest tests/test_public_identity.py -v -W error`. Tests use isolated ASGI applications and synthetic identities.
