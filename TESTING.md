# Testing this yourself

Everything below needs **VS Code and nothing else**. No local Python, no manual
dependency install, no API keys. The tests themselves need no network access,
but setup does: the first container build pulls the base image, and
`./setup.sh` installs the pinned Python packages from PyPI.

---

## The quickest path: open in a Dev Container

1. Install the **Dev Containers** extension (`ms-vscode-remote.remote-containers`).
2. Open this folder in VS Code.
3. When prompted, choose **Reopen in Container** (or Command Palette →
   *Dev Containers: Reopen in Container*).

The container uses a Python 3.11 image and runs `./setup.sh` for you. When it
finishes, everything below works.

> **Not using containers?** You need Python 3.11+ on your machine; run
> `./setup.sh` once in a terminal. Everything else is identical.

---

## Run the tests

**Command Palette → Tasks: Run Task**, then pick one:

| Task | What it does |
| --- | --- |
| **Tests: ALL (doc check + 4 suites)** | Doc check + config check + tooling tests + all four suites, 911 service tests (~1.5 min) |
| Tests: Task 1 - MCP server | 62 tests (~20 s on four cores) |
| Tests: Task 2 - security gateway | 171 tests |
| Tests: Task 3 - PII redaction | 451 tests |
| Tests: Task 4 - rate limit router | 227 tests (~20 s) |
| Benchmarks: run all | Prints throughput and latency numbers (~6 s). Exits 1 only if a benchmark fails to run |
| Docs: coverage check | Enforces 100% docstring coverage on source, test support and test functions in `fde-assessment/`, `tools/` and `bench/` |
| **Assessment: run the 54-case matrix** | Runs every case from the assessment test-case document and writes `ASSESSMENT_RESULTS.md` |

*Tests: ALL (doc check + 4 suites)* is the default test task, so
<kbd>Ctrl/Cmd</kbd>+<kbd>Shift</kbd>+<kbd>P</kbd> → *Tasks: Run Test Task* runs
it directly.

**Testing panel.** VS Code's test explorer runs one project at a time (the four
cannot share a pytest process — see the root README). It is pointed at Task 4 by
default; change `python.testing.cwd` in `.vscode/settings.json` to explore
another, or just use the tasks above, which run each in its own process.

---

## Reproduce the assessment scorecard

**Tasks: Run Task → Assessment: run the 54-case matrix**, or:

```bash
.venv/bin/python tools/assessment/run_matrix.py
```

Use the virtualenv's interpreter: the matrix imports the project dependencies,
so a bare `python` without them fails with `ModuleNotFoundError`. A set
`ANTHROPIC_API_KEY` in your shell switches Task 3's live-server cases to the
real provider; for a reproducible run use
`env -u ANTHROPIC_API_KEY LLM_PROVIDER=mock .venv/bin/python tools/assessment/run_matrix.py`.

This executes all 54 cases from the assessment test-case document against the
real implementations — the MCP server as a subprocess over a real pipe, the HTTP
services on real sockets, the timeout cases with real wall-clock latency — and
writes the filled-in table to [`ASSESSMENT_RESULTS.md`](ASSESSMENT_RESULTS.md).
It takes about 20 seconds and exits non-zero if any case fails, or if the
recorded case numbers are not exactly the document's (one each of 1.1–1.16,
2.1–2.12, 3.1–3.12, 4.1–4.14: none missing, duplicated or extra), so it is safe
to run in CI. Verdicts are coerced to booleans, so a case that computes a falsy
non-bool counts as a failure rather than as neither. That bookkeeping has its
own tests in `tools/tests/`, which `./run_tests.sh` runs.

Current result: **54 / 54 passed**.

## See it actually work

**Tasks: Run Task → Demo: end-to-end walkthrough of all four.**

One command (`./tools/demo.sh`, about a minute) starts every service on its own
port, exercises the behaviour each task is assessed on, prints the result, and
shuts everything down. Nothing is left running. It uses ports 9000, 9001, 8000,
8080 and 9100, so stop any run tasks first. You should see:

- **Task 1** — a valid call, a `-32602` on a malformed id, a `-32000` on an
  unknown customer, and a `-32700` on a garbage frame; every stdout line valid
  JSON-RPC, with the log line on stderr.
- **Task 2** — a viewer blocked from `admin_reset_key` with `-32001`, an admin
  allowed through, and the downstream call log proving the blocked call never
  reached it.
- **Task 3** — an email, SSN and card redacted mid-stream even though the mock
  upstream splits each across chunk boundaries, with the ticket number, IP
  address and version string preserved.
- **Task 4** — a healthy call, a 429 triggering failover, both providers down
  yielding one sanitized error, and a token budget being exhausted into a clean
  429. The gateway applies each tenant's own quota, so the budget step uses an
  extra demo tenant, `key-budget`, capped at 150 tokens per window. Its first
  three requests return HTTP 200, the fourth returns 429, and the
  `rate_limit_exceeded` body that follows names the `tokens` limit.

---

## Run and debug the services

**Run and Debug** (<kbd>Ctrl/Cmd</kbd>+<kbd>Shift</kbd>+<kbd>D</kbd>) has a
launch configuration per service, with breakpoints working throughout:

- Task 1: MCP server (stdio)
- Task 2: gateway + downstream *(compound — starts both)*
- Task 3: PII redaction gateway (:8000)
- Task 4: router + providers *(compound — starts both)*

Or start them without the debugger from **Tasks: Run Task → Run: …**. Ports are
forwarded and labelled in the Ports view.

---

## Try the MCP server from an MCP client

The Task 1 server speaks MCP over stdio, so any MCP client can drive it.

### VS Code's built-in MCP client

`.vscode/mcp.json` is already configured. Command Palette → **MCP: List
Servers** → `fde-customer-ops` → **Start**. Then use it from Copilot Chat's
agent mode. Try:

- `get_customer_record` with `CUST-A1B2C` → a record
- `get_customer_record` with `cust-abcde` → rejected, `-32602`
- `get_customer_record` with `CUST-ZZZZZ` → `-32000`, distinct from validation
- `trigger_refund` with `amount: 0` or a 9-character `reason` → rejected

### MCP Inspector (a UI, no client needed)

**Tasks: Run Task → MCP Inspector: open Task 1 server.** Needs Node available
for `npx`; it opens a browser UI where you can list and call the tools directly.

### Claude Desktop

Copy the `mcpServers` block from `examples/claude_desktop_config.json` into your
own `claude_desktop_config.json`, replacing `ABSOLUTE_PATH_TO_REPO` with the full
path to this checkout, then restart Claude Desktop.

---

## Poke at the services by hand

With the run tasks started:

```bash
# Task 2 - mint a token, then get blocked
TOKEN=$(cd fde-assessment/task2-security-gateway && \
        GATEWAY_TOKEN_SECRET=dev-only-public-secret-never-use-in-production ../../.venv/bin/python tokens.py viewer)
curl -sX POST localhost:9000/mcp -H "Authorization: Bearer $TOKEN" \
     -H 'content-type: application/json' \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"admin_reset_key"}}'

# Task 3 - watch PII get redacted as it streams
curl -sN -X POST localhost:8000/v1/generate \
     -H 'content-type: application/json' -d '{"prompt":"summarise the customer"}'

# Task 4 - force a failover
curl -sX POST localhost:9100/_control/primary \
     -H 'content-type: application/json' -d '{"mode":"429"}'
curl -sX POST localhost:8080/v1/complete -H 'content-type: application/json' \
     -H 'X-API-Key: key-acme' -d '{"prompt":"hello","max_tokens":100}'
```

The fake providers expose `/_control/{primary,secondary}` with modes `ok`,
`429`, `500`, `400`, `garbage`, and `hang`, plus a `latency_seconds`, so you can
reproduce any failure path by hand.

---

## Continuous integration

`.github/workflows/ci.yml` runs the same commands on every pull request and
every push to `main` (a branch with no pull request can be run by hand from the
Actions tab, *Run workflow*): `./setup.sh`, then `./run_tests.sh` (docs gate, config check, tooling
tests and all four suites), then the 54-case matrix. It runs on Python 3.11
(the dev container's version), 3.12, 3.13 and 3.14, with Task 3 pinned to the
mock provider, so it needs no secrets. Before the workflow was added, the full
`./run_tests.sh` was run locally under Python 3.11 and passed; before 3.14 was
added to it, `./setup.sh`, `./run_tests.sh` and the matrix were run locally
under 3.14.6 and passed. A separate job runs `pip-audit` on every
requirements file, and another runs `ruff check .` against the rules in
`ruff.toml` (likely bugs, not style). To lint locally, from a throwaway
virtualenv so ruff stays out of the project's:

```bash
python3 -m venv /tmp/lint && /tmp/lint/bin/pip install -q ruff==0.17.7
/tmp/lint/bin/ruff check .
```

A fourth job type-checks each service's modules with mypy (`mypy.ini`,
`tools/typecheck.sh`). Locally, after `./setup.sh`:

```bash
python3 -m venv /tmp/mypy && /tmp/mypy/bin/pip install -q mypy==2.4.1
MYPY=/tmp/mypy/bin/mypy tools/typecheck.sh
```

---

## Audit the dependencies

Every requirement is pinned, so a known-vulnerable version stays installed
until someone bumps it. `pip-audit` checks the pins against the PyPA and OSV
advisory databases. Run it from a separate virtualenv so the audit tool's own
dependencies are not mixed into the project's:

```bash
python3 -m venv /tmp/audit && /tmp/audit/bin/pip install -q pip-audit
for r in fde-assessment/*/requirements.txt; do /tmp/audit/bin/pip-audit -r "$r"; done
```

Dependabot (`.github/dependabot.yml`) opens the bumps: weekly, minor and patch
releases grouped into one pull request, majors one at a time, plus updates to
the workflow's actions. `tools/check_configs.py` fails if a service's
requirements file is missing from its list.

Last run: no known vulnerabilities in any of the four requirement files, after
`mcp` was moved from 2.1.1 to 2.2.0 (2.1.1 had five advisories, in the HTTP/SSE
transports, OAuth and bearer-auth helpers and client-side schema validation;
Task 1's stdio-only server does not use those code paths).

---

## If something does not work

| Symptom | Cause |
| --- | --- |
| `no virtualenv at … run ./setup.sh first` | Setup has not run. Run the **Setup: install everything** task. |
| `SecretNotConfigured`, or `tokens.py` prints no token and exits 1 | `GATEWAY_TOKEN_SECRET` is unset or shorter than 32 bytes. There is no default; the Task 2 run tasks set a public dev value. |
| `ModuleNotFoundError` (e.g. `httpx`) | A command ran under a Python without the dependencies. Use `.venv/bin/python`, or `source .venv/bin/activate` first. |
| `Refusing to collect more than one project` | You ran `pytest` at the repo root. That is deliberate — use a per-project task; the root README explains why. |
| A port is already in use | A previous run task is still going. Kill it in the Terminal panel. |
| MCP server shows no tools | Check the interpreter path in `.vscode/mcp.json` resolves — it assumes `./setup.sh` has run. |
