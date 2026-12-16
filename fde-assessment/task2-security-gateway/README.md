# Task 2 — MCP Security Gateway (Tool Filtering & Auth)

An HTTP/JSON-RPC reverse proxy that authenticates callers, enforces
role-based tool filtering, and forwards everything else to a downstream MCP
server. Unauthorized privileged calls are answered by the gateway itself — the
downstream server is never contacted.

## Files

| File | Purpose |
| --- | --- |
| `gateway.py` | The proxy: parsing, authorization, forwarding, upstream-error sanitisation. Entry point. |
| `tokens.py` | HMAC-signed bearer tokens — issue, verify, header parsing. Run as a script (`python tokens.py [role] [subject]`) it mints a token. |
| `revocation.py` | Per-subject token revocation from a file that reloads on change (`GATEWAY_REVOCATION_FILE`) |
| `downstream.py` | Mock MCP server with a call log and failure injection |
| `tests/conftest.py` | Wires the gateway to the mock downstream over an in-process ASGI transport |
| `tests/test_gateway.py` | Policy, auth failures, malformed payloads, batches, downstream failures |
| `tests/test_hardening.py` | Body-size and batch-size caps, settings validation, `tools/list` auth switch, key rotation |
| `tests/test_revocation.py` | Revocation file parsing, live reload, and refusal through the gateway |
| `tests/test_tokens.py` | The token scheme itself |
| `tests/test_correlation.py` | Request ids: generated or honoured, forwarded downstream, on every log line |
| `tests/test_hardening.py` | Every size and batch cap at, just under, and just over the boundary |
| `tests/test_token_cli.py` | The `mint-token` CLI the quickstart depends on |
| `tests/test_import_contract.py` | Importing the module builds no application |

See the [root README](../../README.md) for the per-function reference.

## Run it

All commands run from this directory.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# generate the signing secret ONCE and copy the output
python -c 'import secrets; print(secrets.token_urlsafe(32))'

# terminal 1 (this one) — the mock downstream MCP server (needs no secret)
uvicorn downstream:app --port 9001

# terminal 2 — the gateway
source .venv/bin/activate
export GATEWAY_TOKEN_SECRET='<the value generated above>'
DOWNSTREAM_URL=http://127.0.0.1:9001/mcp uvicorn gateway:app --port 9000
```

Already ran `../../setup.sh`? Skip the first two lines and use
`source ../../.venv/bin/activate` in every terminal instead.

Each new terminal needs the virtualenv activated. Without it, `uvicorn` and
`python` resolve to whatever is on your `PATH`, which may not have FastAPI or
httpx installed.

There is no default secret. The gateway refuses to start (uvicorn logs
`SecretNotConfigured` and `Application startup failed. Exiting.`) unless
`GATEWAY_TOKEN_SECRET` is set to at least 32 bytes, and `tokens.py` exits
non-zero without printing a token. Every terminal that starts the gateway or
mints a token must export the **same** value — an `export` in one shell does not
reach another.

Mint tokens with the built-in CLI, in a third terminal:

```bash
source .venv/bin/activate
export GATEWAY_TOKEN_SECRET='<the same value as terminal 2>'
python tokens.py admin   root@example.com
python tokens.py viewer  reader@example.com
```

Then, in that same terminal:

```bash
TOKEN=$(python tokens.py viewer)
curl -sX POST localhost:9000/mcp -H "Authorization: Bearer $TOKEN" \
     -H 'content-type: application/json' \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"admin_reset_key"}}'
# {"jsonrpc":"2.0","id":1,"error":{"code":-32001,"message":"Unauthorized Tool Call",...}}

curl -s localhost:9001/_control/stats
# {"count":0,"tool_calls":[]}   <- the downstream server never saw it
```

## Run the tests

```bash
pip install -r requirements.txt
pytest
```

263 tests. The gateway's httpx client is injectable, so the suite mounts the
downstream FastAPI app straight onto an `ASGITransport` — no ports bound, fully
deterministic, and the downstream call log stays inspectable, which is how
*"the downstream server was never called"* is asserted rather than assumed.
Real network faults (read timeout, connection refused) can't be produced by an
in-process mount, so those are injected with an `httpx.MockTransport`.

## Token scheme, and why

```
base64url(json_claims) "." base64url(hmac_sha256(secret, base64url_claims))
```

JWT-shaped, deliberately **not** JWT:

- The gateway is the only issuer *and* the only verifier, so there is no third
  party that needs to validate with a public key. A symmetric HMAC is the right
  primitive for that topology: no key distribution, no JWKS endpoint, no
  dependency beyond `hmac`.
- Real JWT drags `alg` negotiation along with it, and `alg: none` /
  algorithm-confusion is the single most common JWT vulnerability. This format
  has exactly one algorithm and no header field to lie in, so that entire class
  of attack does not exist.
- Signature comparison uses `hmac.compare_digest`; a byte-by-byte compare leaks
  the signature one byte at a time.
- Migrating to RS256 JWTs later means replacing `tokens.verify()` only —
  everything downstream of it consumes a `Principal`.

Claims: `sub`, `role`, `iat`, `exp`. Expiry is enforced (exclusive bound: a token
is dead *at* `exp`). Revocation is per subject, not per token (see below), so lifetime is capped too:
`verify()` rejects any token whose signed `exp - iat` exceeds
`MAX_TTL_SECONDS` (24 h), or whose `iat` is missing or more than 60 s in the
future, even when the signature is valid; `issue()` refuses to mint such a
token. A leaked token is therefore usable for at most a day.

### Rotating the signing secret

Set the new value as `GATEWAY_TOKEN_SECRET` and the outgoing one as
`GATEWAY_TOKEN_SECRET_PREVIOUS`, then restart. New tokens are signed only with
the new secret, but tokens signed with either secret verify, so no client is
logged out mid-rollover. After `MAX_TTL_SECONDS` (24 h) every old token has
expired, and you can unset `GATEWAY_TOKEN_SECRET_PREVIOUS`. The previous secret
needs at least 32 bytes too, and the gateway refuses to start if it is shorter.
To cut off old tokens *immediately* after a leak, rotate without setting the
previous secret.

### Revoking one subject

Rotation logs everyone out. To cut off a single identity (a leaked token, or
someone who has left), list its subject in a file and point
`GATEWAY_REVOCATION_FILE` at it:

```text
# one subject per line; blank lines and '#' comments are ignored
leaver@example.com
```

Tokens for a listed subject are refused with `401`, reason `token revoked`, and
nothing is forwarded. The file is re-read when its modification time or size
changes, so edits apply on the next request without a restart, and deleting a
line reinstates that subject. A configured file that is missing at startup
stops the gateway. If it disappears later, the last loaded list stays in force
and a warning is logged.

## Policy

| Method | Auth |
| --- | --- |
| `tools/list` | Forwarded transparently, token or not |
| `tools/call`, tool name starts with `admin_` | Requires `role == "admin"` |
| `tools/call`, any other tool | Requires a valid token, any known role |
| anything else | Requires a valid token, then forwarded |

## Error codes

| Condition | JSON-RPC | HTTP |
| --- | --- | --- |
| Body is not valid JSON | `-32700` Parse error | 400 |
| Body is not a JSON-RPC request/batch | `-32600` Invalid Request | 400 |
| `tools/call` with missing/non-string `name` | `-32602` Invalid params | 200 |
| Missing / malformed / expired / forged token | `-32002` Unauthorized | 401 |
| Valid token, insufficient role | `-32001` Unauthorized Tool Call | 200 |
| Downstream unreachable, slow, or unparseable | `-32003` Upstream server error | 502 |

Authentication (*who are you*) is an HTTP-layer failure, so it gets a 401 and a
`WWW-Authenticate` header. Following RFC 6750, a request with no bearer token
gets the bare challenge `Bearer realm="mcp-gateway"`, while a bearer token that
fails verification (expired, forged, malformed) also gets
`error="invalid_token"`, which tells the client to mint a new token rather than
retry the same one. Authorization (*you're known, but may not do this*)
is an application-layer failure, so it gets a normal 200 carrying a JSON-RPC
error — which is what an MCP client is actually equipped to parse.

## Documented decisions

- **Notifications are forwarded, never answered.** A JSON-RPC message without
  an `id` (for example `notifications/initialized`, which every MCP client sends
  after `initialize`) still needs a valid token. Once forwarded, the gateway
  accepts the downstream's `202 Accepted` with an empty body, as MCP's
  Streamable HTTP transport specifies, and returns `202` itself. In a batch,
  notifications get no entry in the response. A 202 or empty body for a
  message that *has* an `id` is still a `-32003` upstream error
  (`invalid_response`).
- **`tools/list` is unauthenticated.** Discovery returns static public metadata;
  refusing it breaks every client's bootstrap without protecting anything.
  Set `GATEWAY_REQUIRE_AUTH_FOR_LIST=true` (or pass `require_auth_for_list=True`
  to `create_app`) to require a token for it too. The variable accepts
  true/false, yes/no, on/off or 1/0. Any other value stops the gateway from
  loading, because a typo silently meaning "off" would be the unsafe direction.
- **The `admin_` prefix check runs on a canonical form of the name** — NFKC,
  then whitespace and invisible format characters (zero-width spaces/joiners,
  bidi controls, BOM) removed, then case-folded — and is still a *prefix*
  test. So:
  - `notadmin_reset`, `get_admin_report` and `administrator` are **not**
    privileged. They do not *start with* the prefix; a substring check here
    would be the bug, not the fix.
  - `Admin_Reset`, `ADMIN_RESET_KEY`, ` admin_reset_key` (leading space),
    `ad\u200bmin_reset_key` (zero-width space) and full-width `ａｄｍｉｎ_x` **are**
    privileged, so a viewer gets `-32001` and nothing is forwarded. All are
    covered by tests.
  - This errs in the fail-closed direction on purpose. The worst case is a
    viewer refused a tool whose name merely looks like an admin tool. The
    alternative, an exact case-sensitive match, was only safe if the
    downstream also matched names exactly; one that folds case or trims
    whitespace would have turned `Admin_reset_key` into privilege escalation.
  - Normalization feeds only the decision. The request is forwarded with the
    name unchanged, so an admin calling `Admin_Reset` still gets the
    downstream's own `-32601`.
  - What the gateway still cannot check: a privileged tool that does not carry
    the prefix at all (`reset_key`). Naming privileged tools `admin_*` is the
    downstream's side of the contract.
- **Roles fail closed.** Only the exact strings `admin` and `viewer` are
  accepted. `superadmin`, `ADMIN`, `null`, `1`, and an absent `role` are all
  rejected at token verification — even when the signature is valid. An unknown
  role is never quietly downgraded to "probably a viewer".
- **`params.name` missing.** Guarded explicitly (the `undefined.startsWith`
  case): an absent or non-string name is `-32602`, never a permitted call.
- **Batches are supported**, and each sub-call is authorized independently. The
  token is authenticated once per HTTP request (it is a property of the
  connection), but the `admin_` check runs per message — a batch mixing a
  permitted and a blocked call forwards only the permitted one.
- **Upstream failures are sanitized.** When the downstream call fails — a
  transport error (timeout, refused connection), an HTTP 4xx/5xx, or a body
  that is not JSON — the gateway never includes the downstream response body,
  the exception string, or the target host in what it returns; only a fixed
  `reason` enum (`timeout`, `unreachable`, `bad_status`, `invalid_response`).
  The full detail goes to the gateway's own logs. Tests assert that a planted
  stack trace, password, and internal hostname all fail to appear in the
  client-facing response.
- **JSON-RPC errors returned with HTTP 200 are sanitized too.** MCP servers
  usually report a failure as HTTP 200 with an `error` object, often with the
  exception text, or a whole traceback, in `message` and `data`. The gateway
  keeps each error's `code` and `id`, replaces `message` with the standard text
  for that code (`-32601` → `Method not found`, `-32603` → `Internal error`,
  `-32000`…`-32099` → `Server error`, anything else → `Upstream error`), drops
  `data`, and logs the original. This applies to single responses and to every
  element of a batch. A `result` is application data and passes through
  untouched, so a tool must still keep secrets out of its own output.

## Production hardening

- **No default signing secret.** `GATEWAY_TOKEN_SECRET` must be set to at least
  32 bytes (UTF-8); unset, empty, or shorter values raise `SecretNotConfigured`
  and the gateway fails at startup rather than signing with a value anyone
  could read in the repo. The error names the variable, never its value.
- **Request body cap** (`GATEWAY_MAX_BODY_BYTES`, default 1 MiB). `Content-Length`
  is rejected up front so an oversized request costs nothing, *and* the streamed
  read is capped independently — a chunked request has no length header and a
  malicious one can understate it. Over the cap returns HTTP 413 with a JSON-RPC
  error, before authentication and without touching the downstream server.
- **Batch size cap** (`GATEWAY_MAX_BATCH_SIZE`, default 100). Authorization is
  per message, so an unbounded batch is unbounded work for a single request.
- **Bounded downstream pool** (`GATEWAY_MAX_CONNECTIONS` / `GATEWAY_MAX_KEEPALIVE`,
  default 100/20), so a burst surfaces as queuing rather than exhausting file
  descriptors.
- **Downstream URL is checked at startup.** `DOWNSTREAM_URL` (default
  `http://127.0.0.1:9001/mcp`) must be an absolute `http://` or `https://` URL
  with a host. A value such as `localhost:9001/mcp` used to load and then fail
  every request with a 502; now the gateway refuses to start, and the error
  names the variable without repeating its value, which may hold credentials.
- **Downstream deadline** (`GATEWAY_DOWNSTREAM_TIMEOUT_SECONDS`, default 5).
  A downstream call that takes longer is abandoned and the client gets a prompt
  502 with `"reason": "timeout"`, so a hung tool server cannot hold connections
  open indefinitely. Fractions are allowed.
- **Limits are validated at startup.** A non-integer, or a value below 1 (below
  0 for keep-alive), stops the gateway from loading with an error naming the
  variable, instead of silently turning every request into a 413. The deadline
  must be a finite number of seconds above 0: zero would fail every call and
  `inf` would mean none. An empty value counts as unset.
- **Request ids.** Every response carries `X-Request-Id`, including 400s, 401s
  and 413s that return before any forwarding. A caller-supplied id is kept if
  it is 1–128 characters of `[A-Za-z0-9._:-]`, and otherwise replaced with a
  generated `req_…` id. The same id is forwarded to the downstream server and
  stamped on every gateway log line (`request_id=…`), so one id joins a
  client's error, the gateway's denial or upstream-failure log, and the
  downstream's own log. Covered by `tests/test_correlation.py`.

`tests/test_hardening.py` covers each cap at, just under, and just over the
limit, and asserts the downstream call count stays at zero for every rejection.

## Key design tradeoff

I authorize on the *parsed JSON-RPC envelope* rather than on the raw body, and I
forward only the messages that pass. That costs a full parse/re-serialize of
every request — the gateway can't be a transparent byte pipe — but it's the only
way to authorize each message of a batch independently and to guarantee that a
blocked call produces zero downstream traffic. The second tradeoff is
authenticating once per HTTP request while authorizing per message: a token is a
property of the connection, not of an individual call, so re-verifying an HMAC
for every element of a 100-message batch would be pure waste.
