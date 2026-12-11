# BenchWarden: the bench API v1 (admin API)

The bench console (`/admin/ui`, ADR-0038) and the admin CLI talk to the bench through this API.
It lives under `/admin` on the server that `benchwarden serve` starts. This page lists every
route, what it takes, what it returns, what it writes to the audit log and what it changes.
The code is `src/benchwarden/admin/api.py` and the services it calls
(`services/admin.py`, `services/console.py`, `services/boards.py`).

## 1. Who may call it

- Every route needs `Authorization: Bearer <token>` with the token of a **human admin**: a
  principal with `kind: human` and `role: admin` in `policy.yaml`.
- No token, an unknown token or a revoked token: 401. A valid token of any other principal (an
  agent, an observer): 403 with code `ROLE_FORBIDS`.
- The two exceptions hold no bench data and need no token: the console page `GET /admin/ui` and
  its files `GET /admin/ui/static/{name}`.
- The bootstrap admin token (`<data_dir>/secrets/admin.token`) works on every route except the
  sign-off (section 7.9). Give each engineer a named token:
  `benchwarden token create --principal <admin> --label "Your Name"`.
- After upgrading to this version, revoke any older bootstrap admin token, never the live one.
  The live one is the token in `secrets/admin.token`. Its record id is `tok_` plus the 8 hex
  characters after `bwt_`: the file `bwt_35add943_…` is record `tok_35add943`. List the tokens
  with `benchwarden token list` and revoke each other one labelled `bootstrap admin token`
  (`benchwarden token revoke <token_id>`). The server marks the token in that file as the
  bootstrap token at start, but only when the file's value verifies (the right secret, not
  revoked) and its record carries the label `bootstrap admin token`. A person's own token copied
  into that file is never marked. The server can't recognise an older bootstrap token whose file
  is gone, so that one could still sign.

### Not reachable from MCP (INV-5)

No MCP tool reaches any route on this page. Admin tokens are refused on `/mcp` (403), and agent
tokens are refused here (403). Approvals, latch reset, mode, policy reload, finding decisions
and sign-offs exist only in this API and the CLI. Contract tests in
`tests/contract/test_tools_contract.py` check that no tool has a counterpart for the console's
routes (bench, overview, insights, decisions, revision report, tickets, sign-off).

## 2. Requests and responses

- Bodies are JSON objects. An empty body counts as `{}`. A body that is not JSON, or not an
  object, gets 400 `INVALID_PARAMS`.
- Answers are JSON unless a route says otherwise (reports, tickets, the event stream, the page).
- Times are ISO 8601. Fields named `*_at` carry an offset (`+00:00`). The console's own reads
  (`/overview`, `/insights`) write UTC with `Z`.
- Routes that read files, wait on a lock or drive the bench run on worker threads, off the
  event loop that also serves MCP. A slow one, such as a safe-state that waits for its pass,
  never holds up `/status` or the MCP calls. On worker threads:
  - bench: `/bench`, `/reset`, `/safe-state`, `/policy/reload`, `POST /runs/{id}/report`,
    `/audit`;
  - console reads: `/overview`, `/insights`, and the event stream's token check and tick;
  - boards: `GET /boards`, `POST /boards` (register), `GET /boards/{id}`, `/boards/example`,
    `/boards/{id}/validate`,
    `/boards/{id}/revisions`, `/boards/{id}/findings`, `GET /boards/{id}/jobs/{job}`, the
    job's report download, the finding decision, the revision report, the ticket download and
    the sign-off.
- The other routes run on the loop: `/status`, `/approvals` and their decisions, `/mode`,
  `/lock/release`, `/runs`, `/runs/{id}`, the abort and the tokens. They read the store or
  memory, and may append one small synced audit record.

### Errors

Every refusal is one JSON object:

```json
{"error": "A decision needs a reason of 1 to 500 characters.", "code": "INVALID_PARAMS", "hint": "Say why the finding is accepted as known."}
```

`error` is one sentence. `code` is a reason code. `hint` says what to do, or is `null`.

| Status | Code | When |
|---|---|---|
| 400 | `INVALID_PARAMS` | a bad parameter, an unknown board, revision, job, finding or format, a bad body |
| 401 | `UNAUTHENTICATED` | no token, an unknown or a revoked token |
| 403 | `ROLE_FORBIDS` | the token is not a human admin's |
| 404 | `APPROVAL_INVALID` | an unknown, expired or already decided approval, or your own request |
| 404 | `NOT_FOUND` | a console file that is not on the allow-list |
| 409 | `NOT_ALLOWED` and others | not possible now: a job already running, a signed draft, a sign-off rule |
| 413 | | a request body over 1 MiB |
| 421 | | a `Host` header that is not one of the bind address's names |
| 503 | `AUDIT_UNAVAILABLE` | the audit record could not be written, so nothing was changed |

A path the API does not have gets 404, and a wrong method 405, from the router.

### Headers

- Every answer carries `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`, errors
  included. The console's static files are the one exception: `Cache-Control: no-cache`.
- The console page carries this Content Security Policy, with no inline script or style:
  `default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self';
  connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`.
- Report pages (HTML) carry their own policy, because a report is one self-contained file:
  `default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:`. No script runs.

### Versioning

`GET /admin/status` returns `api_version`, now `"1.0"` (`src/benchwarden/api_version.py`). The
console reads it when it starts and after sign-in. It runs only when the major version is `1`.
Any other value, or none, shows only a line that asks to update BenchWarden. A minor
version adds fields or routes. A major version removes or changes one.

## 3. The console page

| Method and path | Answer |
|---|---|
| `GET /admin/ui` | the console page (HTML), no token, the CSP above |
| `GET /admin/ui/static/{name}` | `app.js`, `app.css`, the design tokens and components, the fonts, `mark.svg`, `favicon.svg`; any other name gets 404 |

The page holds no data. The person signs in by pasting an admin token into the page. The token
stays in that browser tab's session storage, goes only to this server in the `Authorization`
header, and never goes into an address. Downloads (CSV, tickets) are fetched with the same header
and saved from memory.

## 4. Bench status and control

### `GET /admin/status`

The runtime status. No audit record. The console's top bar, latch banner and readouts use it.

```json
{"api_version": "1.0", "bench": "sensor-node-bench", "safety_state": "NORMAL",
 "trigger": "run_end", "reason": "run run_752082c6 completed", "mode": "assisted",
 "energized": false, "lock_holder": null,
 "sessions": [{"principal": "claude-agent", "session_id": "ses_…", "lease_expires_in_s": 41.2}],
 "disabled_devices": {}, "pending_approvals": 0, "warnings": [],
 "state": {"psu1.ch1.voltage": {"value": 12.0, "unknown": false, "updated_at": "2026-12-07T09:01:01.082828+00:00"}}}
```

`safety_state` is `BOOTING`, `NORMAL`, `SAFING`, `LATCHED` or `SAFE_STATE_FAILED`. `state` holds
every key of the bench state model, each with `value`, `unknown` and `updated_at`.

### `GET /admin/bench`

The bench as the policy sees it, read only. No audit record.

```json
{"bench": "sensor-node-bench",
 "devices": [{"id": "psu1", "driver": "sim.psu", "type": "psu",
              "channels": [{"id": "ch1",
                            "limits": {"voltage_min": 0.0, "voltage_max": 16.5, "current_min": 0.01, "current_max": 0.25},
                            "protection": {"ovp": 17.0, "ocp": 0.3}}]},
             {"id": "dmm1", "driver": "sim.dmm", "type": "dmm"},
             {"id": "snb", "driver": "sim.sensor_node", "type": null, "sim_variant": "rev-c"}],
 "approval_rules": [{"rule": "0x7e0 02 11", "op": "can.send", "device": "can0"}],
 "agent_can": ["psu.set on psu1", "psu.output on psu1"],
 "agent_cannot": ["Edit the policy or raise a limit.", "Reset a latch.", "Change the mode.", "Switch off the watchdog or the e-stop."],
 "model_available": true}
```

Limits are those of the running policy, in V and A. `protection` holds the OVP and OCP levels
the executor programmed, or `null` when the device has none. Only power supplies have
`channels`. `approval_rules` lists each rule that always needs an approval, as
`{"rule", "op", "device"}`. A CAN payload rule is named by its id and data prefix
(`0x7e0 02 11`). `agent_can` lists the operations the policy allows an agent.

- `sim_variant`: only on a simulated SN-B board (`sim.sensor_node`). It is the variant the
  board behaves as now, `rev-b` or `rev-c`. A validation can switch it (7.6).
- `model_available`: `true` when this server can build the real model now, so a validation
  without `fake` can start. It is the same check that validation makes: Anthropic credentials
  are found (`ANTHROPIC_API_KEY` in the environment or the `.env` file, or the SDK's own
  sources) and the SDK is installed. The key, or any part of it, is never in the answer.

### `POST /admin/reset`

Body `{"force": false}`. Clears a latch: `LATCHED`, or `SAFE_STATE_FAILED` with `force: true`.
Devices disabled by a failed check are enabled again and checked before their next use.
Returns `{"safety_state": "NORMAL"}`. Audit: `admin` / `reset` with `from`, `force` and
`trigger`. 409 when there is nothing to reset.

### `POST /admin/safe-state`

Body `{"reason": "…"}` (default `manual safe-state by <principal>`). Runs the declared safe
state now (trigger `manual_admin`, no latch) and waits for it. Returns
`{"triggers": [...], "steps": [{"index", "op", "device", "ok", "attempts", "error"}],
"confirmed": true, "safety_state": "NORMAL", "duration_s": 0.412}` (`duration_s` in seconds).
When the pass does not end in time: `{"safety_state": …, "confirmed": false, "steps": []}`.
Audit: the pass's `safe_state` records. It runs on a worker thread, so the wait holds up no
other route.

### `POST /admin/mode`

Body `{"mode": "observe" | "assisted" | "autonomous"}`. Returns `{"mode", "previous"}`. Kept
across restarts. Audit first: `mode_change` with `from` and `to`. Any other mode: 400.

### `POST /admin/policy/reload`

No body. Reads `policy.yaml` again, validates it and swaps it in one step. Returns
`{"changed": false, "policy_hash"}` when nothing changed, else
`{"changed": true, "old_hash", "policy_hash"}`. Audit: `policy_change` with `old_hash` and
`new_hash`, only when it changed. An invalid file keeps the running policy and gets 400. When
`bench.yaml` changed since the server started, the policy is not reloaded: 409 (restart the
server instead).

### `POST /admin/lock/release`

No body. Force-releases the control lock. Returns `{"released", "previous_holder", "warnings"}`.
Audit first: `lock` / `force_released` with the previous `holder`.

## 5. Approvals

| Method and path | Body | Answer |
|---|---|---|
| `GET /admin/approvals?status=pending` | | a list of approval rows; `status` is optional |
| `GET /admin/approvals/{id}` | | one approval row, or 404 |
| `POST /admin/approvals/{id}/approve` | `{"note": "…"}` (optional) | the row after the decision |
| `POST /admin/approvals/{id}/deny` | `{"note": "…"}` (optional) | the row after the decision |

An approval row:

```json
{"approval_id": "apr_5749960a", "kind": "plan", "status": "pending",
 "summary": {"plan": "snb-revB-validation", "cases": 11, "steps": 126, "text": "run of plan …"},
 "request_hash": null, "requested_by": "claude-agent",
 "created_at": "2026-12-07T09:00:22.048065+00:00", "expires_at": "2026-12-07T10:00:22.048065+00:00",
 "decided_by": null, "decision_note": null}
```

- `kind` is `command` or `plan`. A command approval carries `request_hash`, the exact request it
  is bound to.
- Only a pending approval can be decided, and never by the principal that asked for it: 404
  `APPROVAL_INVALID` otherwise.
- Approving a plan approval queues its run at once.
- Audit: `approval` / `approved` or `denied`, with the note. The run's own records follow.
- The console labels the two buttons **Approve once** and **Reject**. The API verb stays `deny`.

## 6. Runs

| Method and path | Body | Answer |
|---|---|---|
| `GET /admin/runs?status=…` | | the newest 100 runs, newest first: `run_id`, `plan_name`, `status`, `started_at`, `finished_at`, `counts` |
| `GET /admin/runs/{id}` | | the run (below) |
| `POST /admin/runs/{id}/abort` | `{"reason": "…"}` (optional) | `{"run_id", "status"}`, status `aborting` or final |
| `POST /admin/runs/{id}/report` | | writes the run's report files again and returns its JSON |

`POST /admin/runs/{id}/report` writes `runs/<id>/report.json`, `report.md` and `report.html`
into the data directory. The console offers it as **Write report** on Live run for a run that
ended, and lets the person save the JSON it returns as a file.

`GET /admin/runs/{id}` is the MCP `run_status` answer plus three console fields:

```json
{"run_id": "run_752082c6", "status": "completed", "error_code": null,
 "plan_hash": "sha256:…", "approval_id": "apr_762b3f21",
 "progress": {"elapsed_s": 18.375, "eta_s": null},
 "counts": {"passed": 10, "failed": 1, "flaky": 0, "error": 0, "skipped": 0},
 "safety": {"denied": 0, "safe_states": 1},
 "deadline_at": "2026-12-07T09:30:42.929219+00:00", "started_by": "claude-agent",
 "audit_seq_first": 194, "audit_seq_last": 384, "audit_head": 386,
 "cases": [{"idx": 1, "name": "REQ-PWR-01#1", "status": "passed", "classification": null, "attempts": 1}]}
```

`cases` are the test cases in plan order. Setup and teardown are phases and are left out.
`audit_seq_last` is `null` while the run goes on. `audit_head` is the last seq of the whole log.

Abort, by the state of the run:

- A run that has already ended: the answer is its status. No audit record.
- A run that is running: `run` / `abort_requested` with the reason, and the answer is
  `aborting`. The runner stops, tears down and runs the safe state. The run then ends with
  `run` / `finished` and `status: "aborted"`.
- A run that is queued, pending approval or validating: `run` / `abort_requested`, then
  `run` / `aborted`. The answer is `aborted`.

An unknown run gets 400.

## 7. Console reads and board routes (added for console v2)

### 7.1 `GET /admin/overview?since=<ISO 8601>`

The Today screen. The window runs from `since` to now. Without `since`: 18:00 UTC the day
before. A time without a zone is UTC. A `since` in the future, a window over 31 days or a text
that is not a time: 400. No audit record. It reads the audit log of the window and every board.

```json
{"since": "2026-12-06T18:00:00Z", "until": "2026-12-07T09:13:43Z",
 "runs_started": 2, "runs_finished": 2, "steps": 230,
 "commands": {"requested": 171, "allowed": 171, "denied": 0, "approval_required": 0},
 "limit_violations_reaching_hardware": 0, "bench_hours_busy": 0.01,
 "needs_you": [ … ], "boards": [ … ]}
```

- Each count is clipped to the window: runs started in it, runs finished in it, steps started
  in it, policy decisions written in it.
- `commands.requested` is `allowed + denied + approval_required`, one per decision record. A
  command called again after its approval counts as a second request.
- `limit_violations_reaching_hardware` uses the run report's rule over the records written in
  the window. A run wholly inside the window counts exactly its report's number. A run's
  records are cut in log order (seq), not sorted by time: its share is the count up to the
  first record after the window, minus the count up to the first record in it, never below 0.
  A record stamped earlier after a backward clock step stays where the log has it.
- `bench_hours_busy` is hours, from run start to run end, clipped to the window.

`needs_you` items, in this order: `latched`, `approval`, `fail` (new first), `near_limit`,
`flaky`, `not_tested`. Each has `type`, `new`, `title`, `detail`, `board_id`, `revision` and
`target` (the console address to open). An approval item adds `approval` (the row of
section 5). A finding item adds `finding_id`, `requirement_id`, `criterion_id` and `job_id`.
Fails come from every revision whose latest counting job finished in the window. Near limit,
flaky and not tested come from each board's latest revision. A finding with a decision that
applies is left out until a later job changes its verdict or value.

`boards`: one entry per board with `board_id`, `name`, `revision`, `job_id`, `finished_at`,
`counts` (`pass`, `near_limit`, `fail`, `not_tested` criteria of the latest revision), `error`
and `target`.

### 7.2 `GET /admin/insights?days=<1 to 365>`

The Insights screen for the last `days` days (default 28). Other values: 400. No audit record.

```json
{"since": "2026-11-30T09:13:43Z", "until": "2026-12-07T09:13:43Z", "days": 7,
 "hour_of_week": [[0.0, 0.0, …, null], …],
 "bench_hours_per_week": 0.01, "night_or_weekend_share": 0.0,
 "days_per_revision": [{"board_id": "sn-b", "revision": "rev-b", "days": 0.0, "ended": "last_job"}],
 "denied": 0, "denied_by_rule": [{"code": "LIMIT_EXCEEDED", "rule": "devices.psu1.psu.set.limits.voltage.max", "count": 3}]}
```

- `hour_of_week[d][h]`: Monday first, UTC. The share (0 to 1) of that hour inside the window
  during which at least one run was going. Overlapping runs count once. An hour the window
  never holds is `null`.
- `night_or_weekend_share`: the share of busy time from 18:00 to 07:00 UTC or on a Saturday or
  Sunday; `null` when nothing was busy.
- `days_per_revision`: from the earliest start of any stored job of the revision, to its
  released sign-off (`ended: "released"`) or else to its last finished job (`"last_job"`).
- `denied_by_rule`: deny decisions per reason code and rule id, most first. A decision with two
  reasons counts under both; `denied` counts it once. A denied `run.start` is not a bench
  command and is left out.

### 7.3 `GET /admin/audit?after=<seq>&limit=<1 to 500>&run=<run_id>`

Full audit records with `seq` greater than `after` (default 0), oldest first, at most `limit`
(default 200). `run` keeps the records of one run. Returns `{"records": [...], "last_seq": n}`.
`after` below 0: 400. `last_seq` is where the next call starts. A full page (`limit`
records) ends at the seq of its last record. A shorter page read the log up to its head, so
`last_seq` is the head's seq (at least `after`), even when the records after the last one
returned belong to another run. Records are redacted again on the way out (AUD-6): token
values, and any key that contains `token`. Device text in a record is untrusted: the console
shows it as text only, never as HTML. No audit record.

### 7.4 `GET /admin/events` (Server-Sent Events)

A `text/event-stream` for the console. Same token rules: 401 or 403 before the stream starts.

| Event | Data | When |
|---|---|---|
| `status` | the `/status` object | at the start, then only when it changed; checked once a second |
| `audit` | `{"records": [...]}`, redacted | new audit records, up to 200 per event |
| `approval` | `{"id", "status"}` | an approval record was written |
| `run` | `{"id", "status", "counters"}` | a run record was written |
| `error` | `{"message"}` | the stream stopped; it ends after this event |

The answer carries `Content-Type: text/event-stream`, `Cache-Control: no-store` and
`X-Accel-Buffering: no` (so a proxy passes each event on at once). A `: ping` comment goes out
every 15 s. The stream checks the token once a second and ends when the token is revoked. When
the token's principal is no human admin any more (a policy reload changed its role), the
stream sends one `error` event and ends; the server logs it at info. Each stream keeps its
place in the audit log (the day file and the byte offset of the next unread record), so a tick
reads only what was written since the last one. When the stream fails or ends, the console
reads `/status` every 2 s and tries the stream again every 15 s. No audit record.

### 7.5 Boards

| Method and path | Body | Answer |
|---|---|---|
| `GET /admin/boards` | | a list of boards |
| `POST /admin/boards` | `{"path": "/home/me/boards/my-board"}` | the board registered |
| `POST /admin/boards/example` | | the packaged SN-B example, copied |
| `GET /admin/boards/{id}` | | one board |

A board:

```json
{"id": "sn-b", "name": "SN-B Sensor Node, revision C: validation requirements",
 "path": "/…/boards/sn-b", "linked": false,
 "documents": [{"name": "revisions/rev-c/docs/requirements.md", "kind": "docs", "bytes": 1991}],
 "revisions": [{"label": "rev-b", "implicit": false}, {"label": "rev-c", "implicit": false}],
 "jobs": [ …job summaries, newest first… ], "last_job": { … }}
```

- `name` and `documents` come from the latest revision.
- A board folder without `revisions/` is one implicit revision named after the folder.
- Register needs a folder with `docs/` or `revisions/`. It adds a link under
  `<data_dir>/boards/`, so the files stay where they are. A folder that is not a board: 400. A
  folder inside the installed BenchWarden package: 409, hint "Use Add the SN-B example."
  Decisions and sign-offs are never written into the package.
- A linked board, or a revision folder under `revisions/` that is itself a symbolic link, is
  written at the link's target: `decisions.json`, the stored `test-basis.json` and `signed/`
  land in the folder the link points to, next to the engineer's files.
- The example import replaces an earlier copy of `sn-b`. It refuses with 409 when that copy
  holds decisions or a signed copy, because the import would delete them. It also refuses with
  409 while a validation of `sn-b` runs ("Wait for validation `<id>` to finish."), and no
  validation of `sn-b` starts while the import runs.
- The import is staged. The example is copied to a hidden folder next to the board, the old
  copy is renamed aside, the new one renamed in, then the old one is deleted. A failure leaves
  the old board as it was. A linked `sn-b` gets its link back.
- Each import first cleans up after an import that a crash stopped. It deletes every
  `.sn-b.tmp-*` folder. When `sn-b` is missing, it puts the newest `.sn-b.old-*` back in its
  place, then checks it as usual. It deletes the other `.sn-b.old-*` folders.
- The example import is audited first: `admin` / `board_imported` with `board`. Then the copy
  is replaced. If that fails: `admin` / `board_import_failed` with the error, and 409. The
  error is the error's class name and the system's text (`OSError: No space left on device`),
  never a path. If the first record can't be written, nothing changes (503). Listing and
  registering boards write no audit record.
- A `board_imported` record without a later change of the board, and without a
  `board_import_failed` record, means the server stopped between the record and the copy. It
  is not an import: read the board to see what is there.
- There is no route that imports a new revision from a path: the console shows the folder
  layout to create, then reads the board again.

### 7.6 Validation jobs

| Method and path | Body | Answer |
|---|---|---|
| `POST /admin/boards/{id}/validate` | `{"fake": false, "revision": "rev-b"}` | the new job |
| `GET /admin/boards/{id}/jobs/{job}?since=<line>` | | the job |
| `GET /admin/boards/{id}/jobs/{job}/report?format=html\|md\|plan` | | the job's report file |

- `revision` is a label, or omitted for the latest. `fake: true` uses the canned model, labelled
  FAKE MODEL. Without `fake` the server needs `ANTHROPIC_API_KEY`, else 400 with a hint.
- One running job per board: a second one gets 409.
- A server without an MCP URL (the stdio transport) can't run a job: 409. A validation needs
  `benchwarden serve --transport http`.
- A revision's `simulator.json` (`{"sensor_node_variant": "rev-b" | "rev-c"}`) first switches a
  simulated SN-B board to that variant. It is refused with 409 while a run or another job uses
  the bench. Audit: `admin` / `sim_variant` with the devices, `old` and `new`. When a run
  starts between that record and the switch, the board is not switched: `admin` /
  `sim_variant_aborted` with the reason, and 409. The switch stays when the job fails later:
  the board keeps the new variant until a later validation or a restart sets another one.
  `GET /admin/bench` shows the variant now (`sim_variant`).
- The job runs the six steps (READ, PLAN, SET UP, RUN, ANALYSE, REPORT) against this server, as
  the agent principal, with a token made for the job. Audit: `admin` / `token_created` for that
  token, then the run's own records. The token is revoked when the job ends, finished or
  failed: `admin` / `token_revoked`. Its plan approval is a real pending approval that a human
  admin decides (section 5). Nothing approves it for you.
- A job: `id`, `board_id`, `revision`, `status` (`running`, `finished`, `failed`),
  `exit_code`, `error`, `step`, `step_name`, `steps`, `model`, `fake`, `started_at`,
  `finished_at`, `out_dir`, `verdicts`, plus `log` (lines from `since`), `log_from`,
  `log_total`, `state` (documents, bench, basis, guard, plan, wiring, run, results) and
  `reports` (`{"html", "md", "plan"}`, true when the file exists).
- A stored job from an earlier server start has an empty `log`. Its `state` holds what its
  folder still tells: `documents` (`[{"name", "kind", "chars"}]`, from `report-data.json`) and
  `basis` (the same shape as a live job's, from `test-basis.json`), each only when its file
  reads. `kind` is `docs` or `datasheets`. `chars` is `null` for a job written before this
  version, which kept only the names. A job folder without either file has `state: {}`.
- `job.json` is written when the job ends, through a synced temporary file renamed in one step.
- The report file is served as it was written, with the report CSP. The console's Boards page
  offers the job's files that exist as downloads (HTML report, Markdown report, plan YAML),
  fetched with the token in the header and saved as files.

### 7.7 Revisions and findings

#### `GET /admin/boards/{id}/revisions`

The requirements by revisions grid. No audit record.

```json
{"revisions": [{"label": "rev-b", "doc_revision": "B", "job_id": "job_bc87964915a0", "verdicts": {"PASS": 7, "FAIL": 4, "NOT TESTED": 1}}],
 "rows": [{"requirement_id": "REQ-PWR-04", "title": "Idle input current",
           "criteria": [{"criterion_id": "REQ-PWR-04a",
                         "cells": [{"verdict": "PASS", "measured": "35.8 mA", "limits": "≤ 40.0 mA",
                                    "value": 0.0358, "unit": "A", "near_limit": false},
                                   {"verdict": "FAIL", "measured": "42.7 mA", "limits": "≤ 40.0 mA",
                                    "value": 0.0427, "unit": "A", "near_limit": false}]}]}]}
```

- One column per revision, in order, from its latest counting job: the newest finished job
  with at least one PASS or FAIL. A job that tested nothing never replaces a column.
- `job_id` is `null` for a revision not validated yet.
- A cell is `null` where the criterion is not in that revision.
- `doc_revision` is the revision the documents state. The console warns when it differs from
  the folder label.
- `value` and `unit` are the measured number in SI units, or `null` for text criteria.

#### `GET /admin/boards/{id}/findings?revision=<label>`

The findings of a revision (default: the latest). Derived on each request, never stored.

```json
{"revision": "rev-c", "job_id": "job_aa6478f4256e",
 "findings": [{"id": "REQ-PWR-04a:fail", "kind": "fail", "requirement_id": "REQ-PWR-04",
               "criterion_id": "REQ-PWR-04a", "title": "Idle input current",
               "quote": "At nominal input, in idle mode, the input current is at most 40 mA.",
               "limits": "≤ 40.0 mA", "measured": "42.7 mA", "verdict": "FAIL", "new": true,
               "reason": null, "hypothesis": "…", "next_check": "…", "job_id": "job_aa6478f4256e",
               "evidence_steps": ["i_idle_max"], "audit_seqs": [259], "decision": null,
               "limit_kind": "max"}]}
```

The top-level `job_id` is the revision's latest counting job, the draft the findings belong
to, or `null` when the revision has none. With `null`, an empty `findings` list means "not
validated yet", not "no findings". Send it back to sign (7.9).

`kind` is `fail`, `near_limit`, `flaky` or `not_tested`. The rules are in ADR-0038 and
`board/findings.py`. `limit_kind` is the near-limit rule of the criterion: `max`, `min`,
`band`, or `null` for a criterion without a limit. A text criterion with a time limit is
`max`. A revision whose counting job repeats a criterion id (a job stored before such
results were refused) answers 409 `NOT_ALLOWED` here, on its decisions and on its revision
report; the hint names the ids and says to validate again. The job's own report still opens.
Near a limit means within 10 % of the limit's size from it: at least
`max - 10 % of |max|`, at most `min + 10 % of |min|`, or within 10 % of the band width of
an edge. `hypothesis` and `next_check` come from the validator, on fails only; the
console labels them "Agent hypothesis, not verified". `decision` is the decision that applies
now (7.8), or `null`.

#### `GET /admin/boards/{id}/jobs/{job}/tickets/{requirement_id}`

A draft ticket for one requirement of a finished job, as Markdown, saved as an attachment
(`Content-Disposition: attachment; filename="sn-b-job_…-REQ-PWR-01-ticket.md"`). A job without
results, or a requirement not in them: 400. No audit record. The requirement id is the rest of
the path and may hold a `/`.

### 7.8 `POST /admin/boards/{id}/findings/{finding_id}/decision`

Accept a finding as known. The finding id holds a `:`; send it percent-encoded (`%3A`). It is
the rest of the path up to `/decision` and may hold a `/`.

Body:

```json
{"reason": "Known idle current change on rev C.", "revision": "rev-c", "decision": "accept_known",
 "expected": {"job_id": "job_aa6478f4256e", "verdict": "FAIL", "measured": "42.7 mA"}}
```

`revision` defaults to the latest; `decision` defaults to `accept_known`, the only kind.
`expected` is optional: the finding's `job_id`, `verdict` and `measured` as the caller read
them. When the current finding differs in any of them, the decision is refused with 409
`NOT_ALLOWED`, "The report changed since you loaded it.", hint "Read the findings again, then
decide.", before any audit record. An `expected` that is not an object with those three text
keys: 400. Without `expected` nothing is compared.

Returns `{"revision", "finding"}`. `finding` is the whole finding, as in 7.7, and its
`decision` field now holds the decision object:

```json
{"revision": "rev-c",
 "finding": {"id": "REQ-PWR-04a:fail", "kind": "fail", "requirement_id": "REQ-PWR-04",
             "criterion_id": "REQ-PWR-04a", "title": "Idle input current", "quote": "…",
             "limits": "≤ 40.0 mA", "measured": "42.7 mA", "verdict": "FAIL", "new": true,
             "reason": null, "hypothesis": "…", "next_check": "…", "job_id": "job_aa6478f4256e",
             "evidence_steps": ["i_idle_max"], "audit_seqs": [259],
             "decision": {"finding_id": "REQ-PWR-04a:fail", "verdict": "FAIL", "measured": "42.7 mA",
                          "decision": "accept_known", "reason": "Known idle current change on rev C.",
                          "by": "Engineer A", "token_id": "tok_35add943",
                          "at": "2026-12-07T09:14:02+00:00", "reason_bound": null},
             "limit_kind": "max"}}
```

- The reason is 1 to 500 characters after trimming: 400 otherwise.
- The finding must exist now: 400 otherwise.
- `decision.by` is the token's label (`null` for a token without one); `decision.token_id` is
  its record id.
- A decision binds to the finding's id, its verdict and its displayed measured text. A
  `not_tested` decision also binds to the not-tested reason: `decision.reason_bound` holds it
  (`""` when the finding gave none; `null` for the other kinds). When a later job changes the
  verdict, the value or that reason, the decision no longer applies and the finding asks again.
  A `not_tested` decision written before `reason_bound` existed has none, so it no longer
  applies and the finding asks again.
- Refused with 409 when the revision's current draft is signed (from its *validated*
  signature), when the board is the installed package's own folder, or when the folder can't be
  written.
- Audit first: `admin` / `finding_decision` with `board`, `revision`, `finding_id`, `decision`,
  `reason`, `by` (the token's label), `by_id` (the token id), `verdict`, `measured` and
  `reason_bound`. Then the decision is appended to `decisions.json` in the revision folder. If
  that write fails: `admin` / `finding_decision_failed` with the same details and the error
  (class name and system text, never a path), and 409. If the first audit record can't be
  written, nothing is written (503).
- A `finding_decision` record whose decision is not in `decisions.json`, and that no
  `finding_decision_failed` record follows, means the server stopped between the record and the
  write. It is not a decision: the finding still asks for one.

### 7.9 Revision report and sign-off

#### `GET /admin/boards/{id}/revisions/{label}/report?format=html|csv|json`

The report of a revision, rendered now from its latest counting job, its findings with the
decisions that apply and the signatures of its current draft. No audit record.

- `html`: a self-contained page with no script. Opened directly, it is shown under the report
  CSP. The console saves it as a file (for example `sn-b-rev-c-report.html`) instead of showing
  it, because the console's own page never embeds server HTML.
- `csv`: one row per criterion (`requirement_id`, `criterion_id`, `limits`, `measured`,
  `verdict`, `job_id`, `audit_seqs`). UTF-8 with a byte order mark. Cells that a spreadsheet
  would run as a formula start with `'`. Saved as an attachment, for example
  `sn-b-rev-c-results.csv`.
- `json`: what the console's Report screen draws: `board`, `revision`, `doc_revision`,
  `job_id`, `job_started_at`, `generated_at`, `model`, `fake`, `run_id`, `run_status`,
  `context_stored`, `documents`, `counts`, `requirements`, `findings`, `checklist`
  (`open` finding ids and `counts`), `sign_off`, `safety`, `hypothesis_label`.

`sign_off`:

```json
{"status": "released",
 "lines": ["Validated by Engineer A on 2026-12-07", "Released by Engineer B on 2026-12-07"],
 "signatures": [{"role": "validated", "by": "Engineer A", "token_id": "tok_35add943",
                 "at": "2026-12-07T09:14:02+00:00", "sha256": "96d0…", "number": 1,
                 "job_id": "job_aa6478f4256e", "decisions_sha256": "efc7…"}],
 "copy": 1, "copy_intact": true, "released_at": "2026-12-07T09:14:02+00:00", "other_copies": []}
```

`status` is `draft`, `validated` or `released`. `copy_intact` is `false` when the frozen copy no
longer has the recorded hashes; the page then shows a plain warning. A revision without a
counting job, or a damaged `decisions.json` or `signature.json`: 409.

#### `POST /admin/boards/{id}/revisions/{label}/sign`

Body `{"role": "validated" | "released", "job_id": "job_aa6478f4256e"}`. `job_id` is optional:
the job of the report the signer read (the findings' or the report's `job_id`). When it is not
the current draft's latest counting job, the sign-off is refused with 409 `NOT_ALLOWED`, "The
report changed since you loaded it.", hint "Read it again, then sign.", before any audit record.
A `job_id` that is not a job id: 400. Without `job_id` nothing is compared. Returns:

```json
{"revision": "rev-c", "draft": 1, "status": "validated",
 "signature": {"role": "validated", "by": "Engineer A", "token_id": "tok_35add943",
               "at": "2026-12-07T09:14:02+00:00", "sha256": "96d0…", "number": 1,
               "job_id": "job_aa6478f4256e", "decisions_sha256": "efc7…"}}
```

A `role` other than `validated` or `released`: 400. The rules. Each refusal is 409
`NOT_ALLOWED` with what to do:

- a named token: one with a label, and never the shared bootstrap admin token (it is known by
  its record id, not its label);
- a counting job in the revision;
- a decision on every `fail` and `not_tested` finding. On a draft that is already validated
  its decisions are read-only, so an undecided one (a decision that no longer applies) can
  only be decided on the next draft: the hint says "Run a new validation of revision
  `<label>` to start draft n+1, decide, then sign.";
- one signature per role and draft;
- *released* only after *validated* of the same draft, and by another person: another token id
  and another label (compared after trimming and ignoring case);
- *released* only while the frozen report and the frozen decisions still have the SHA-256
  values that *validated* recorded;
- for *validated*: no new counting job may finish while the report is rendered. If one does,
  nothing is signed (409): check the new report, then sign again.

What it does:

- *Validated* renders the report now, with the signing time, and freezes it with the
  decisions in `<revision folder>/signed/<n>/`: `report.html`, `decisions.json` and
  `signature.json`. The draft's decisions are read-only from then on.
- *Released* appends its entry to the same `signature.json`.
- A new counting job of the revision starts draft n+1. The signed copy stays as it was.
- Audit first: `admin` / `report_signed` with `board`, `revision`, `role`, `by`, `by_id` (the
  token id), `sha256`, `decisions_sha256`, `number` and `job_id`. If the copy then can't be
  written: `admin` / `report_sign_failed` with the error (class name and system text, never a
  path), and 409. If the first record can't be written, nothing is written (503).
- A `report_signed` record without its copy in `signed/<n>/`, and that no `report_sign_failed`
  record follows, means the server stopped between the record and the write. It is not a
  signature: the draft is as `signed/` shows it. Sign again.

The record is tamper-evident: the hashes are in the hash-chained audit log and in the signed
copy, so a changed copy shows. It is a sign-off within BenchWarden, not an electronic signature
under any standard.

Upgrading: revoke any older bootstrap admin token (section 1), so that only named tokens can sign.

## 8. Tokens

| Method and path | Body | Answer |
|---|---|---|
| `GET /admin/tokens?all=1` | | token records, never their values; `all=1` adds revoked ones |
| `POST /admin/tokens` | `{"principal": "lab-admin", "label": "Engineer A"}` | `{"token_id", "principal", "label", "token"}` |
| `POST /admin/tokens/{id}/revoke` | | `{"token_id", "revoked"}` |

- A record: `token_id`, `principal`, `label`, `created_at`, `revoked_at`, `last_used_at`.
- `token` is shown once, in the create answer only. The store keeps a salted hash.
- The principal must be in the policy, else 403. Revoking an unknown token id gets 400. An
  admin token works only here, never on `/mcp`.
- Audit: `admin` / `token_created` with `id`, `for` and `label`; `admin` / `token_revoked` with
  `id`. Token values never reach the audit.
- A revoked token stops working at once, including an open event stream.
