# Changelog

Changes that affect how the four services behave or are run. Test-only,
tooling and documentation changes are summarised at the end of each entry; the
commit messages carry the detail and the before/after measurements.

## Unreleased — hardening round 3

### Upgrade notes

Read these before deploying over an earlier version. Each one is a deliberate
change that makes a previously silent problem loud.

- **Task 2 and Task 4 refuse unusable settings at startup.** A limit that is
  zero, negative, non-numeric or (for durations) not finite now stops the
  service from loading with an error naming the variable, instead of turning
  every request into a 413 or a 429. An empty value counts as unset. Affected:
  `GATEWAY_MAX_BODY_BYTES`, `GATEWAY_MAX_BATCH_SIZE`, `GATEWAY_MAX_CONNECTIONS`,
  `GATEWAY_MAX_KEEPALIVE`, `GATEWAY_DOWNSTREAM_TIMEOUT_SECONDS`,
  `RATE_LIMIT_TOKENS`, `RATE_LIMIT_WINDOW_SECONDS`, `PROVIDER_MAX_CONNECTIONS`,
  `PROVIDER_MAX_KEEPALIVE` and `PROVIDER_TIMEOUT_MS`. The switches
  `GATEWAY_REQUIRE_AUTH_FOR_LIST` and `ANTHROPIC_FALLBACKS` accept only
  true/false, yes/no, on/off or 1/0, so a typo is an error rather than "off".
- **Task 2 refuses a `DOWNSTREAM_URL` that is not an absolute http(s) URL with a
  host** (for example `localhost:9001/mcp`). It used to load and then answer
  every request with a 502. The error never repeats the value.
- **Task 2 answers notification-only requests with `202`**, as MCP's Streamable
  HTTP transport specifies, instead of turning the downstream's empty `202` into
  a 502. Clients that send `notifications/initialized` now get a success.
- **Task 3's real provider defaults to `claude-opus-5-5`** (set `ANTHROPIC_MODEL`
  to choose another) and requests server-side refusal fallback for models that
  support it (`ANTHROPIC_FALLBACKS=0` turns it off). A refusal before any text is
  now a `422` with error type `request_refused`, not a normal-looking answer.
- **Task 1 rejects refund reasons with control characters** (escape sequences,
  NUL, bell, backspace, C1 controls; tab and line breaks are fine) and no longer
  counts zero-width characters toward the 10-character minimum.

### Task 1 — MCP server

- A refund `reason` must have at least 10 *visible* characters after trimming,
  and may not contain control characters other than tab, CR and LF. The stored
  value is otherwise unchanged, so emoji built with zero-width joiners survive.

### Task 2 — security gateway

- New: rotate the signing secret without logging clients out
  (`GATEWAY_TOKEN_SECRET_PREVIOUS` is accepted for verification only).
- New: revoke one subject's tokens from a file that reloads when it changes
  (`GATEWAY_REVOCATION_FILE`).
- New: `GATEWAY_REQUIRE_AUTH_FOR_LIST` makes `tools/list` require a token too
  (off by default, as before).
- New: `GATEWAY_DOWNSTREAM_TIMEOUT_SECONDS` sets the downstream deadline
  (default 5 s, as before).
- A rejected bearer token now gets `WWW-Authenticate: Bearer realm="mcp-gateway",
  error="invalid_token"` (RFC 6750); a request with no token keeps the bare
  challenge.
- Notifications are forwarded and answered with `202`; see the upgrade notes.

### Task 3 — PII redaction gateway

- Cards and SSNs written with an en dash, figure dash, Unicode hyphen or minus
  sign between groups are redacted. Ranges such as `1990–2020` are not.
- Zero-width and soft-hyphen characters inside a card, SSN or email no longer
  hide it (`4​111 1111 1111 1111`, `jo​hn@example.com`). Text with
  no invisible characters runs the original patterns, so the common path costs
  the same as before.
- Refusals are reported as `request_refused` (before any text) or end the stream
  like any other mid-stream failure (after it), with held-back PII masked.

### Task 4 — rate limit router

- A cancelled request (client disconnect, shutdown) hands its token reservation
  back instead of keeping it charged for the rest of the window, including a
  reservation whose batch was still being committed when the caller gave up.
- An admission batch that returns the wrong number of results fails every
  waiter instead of leaving some of them waiting forever.
- An admitted request that somehow carries no reservation is refused with
  `internal_error` before any provider is called, rather than routed uncharged.

### Tests, tooling and CI

- CI also lints with ruff (`ruff.toml`), type-checks each service with mypy
  (`mypy.ini`, `tools/typecheck.sh`) and runs on Python 3.14; Dependabot opens
  weekly bumps for the pinned requirements and the workflow's actions, and
  `tools/check_configs.py` keeps its directory list in step with the services.
- Task 1's suite overlaps server start-up (about 21 s instead of 51 s on four
  cores when it was measured); Task 4's no longer sits out sleeps it asserts
  nothing about (37 s to 20 s).
- 1,170 service tests in all (73 + 263 + 577 + 257), plus 24 tooling tests, and
  the 54-case assessment matrix passes.
