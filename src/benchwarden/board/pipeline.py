"""The six steps: read, plan, set up, run, analyse, report.

The model proposes (test basis, plan, hypotheses); deterministic code decides (testability,
guards, verdicts); BenchWarden executes under its policy and audit. Every bench interaction goes
through BenchWarden's MCP tools as an agent principal.

Exit codes: 0 every tested requirement passed; 1 at least one FAIL; 2 bad input or setup;
3 stopped before running (model answer refused by the guards, model error); 4 bench or run error.
"""

from __future__ import annotations

import functools
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio

from benchwarden.board import analyse as an
from benchwarden.board import guards, planyaml, server, wiring
from benchwarden.board.bench import (
    DEFAULT_CALL_TIMEOUT_S,
    BenchClient,
    BenchError,
    BenchInfo,
    BenchTimeout,
    connect,
    parse_describe,
)
from benchwarden.board.console import Console
from benchwarden.board.documents import Document, DocumentError
from benchwarden.board.evidence import EvidenceError, RunEvidence, read_steps
from benchwarden.board.llm import Model, ModelError
from benchwarden.board.models import PlanSpec, RequirementResult, TestBasis, Verdict
from benchwarden.board.report import ReportData, save_context, write
from benchwarden.board.revisions import (
    Revision,
    docs_digest,
    find_revision,
    load_basis,
    load_documents,
    simulator_name,
    store_basis,
)

FINAL = {"completed", "aborted", "deadline_exceeded", "error", "rejected"}
# Why a run ended without running, in words, for the error codes a person can act on.
RUN_ERROR_HINTS = {
    "APPROVAL_EXPIRED": "the plan approval expired before a human approved it (approvals.plan_ttl "
    "in the policy); keep the machine awake and approve while the job waits",
}
EXIT_OK, EXIT_FAIL, EXIT_INPUT, EXIT_STOPPED, EXIT_BENCH = 0, 1, 2, 3, 4
RUN_LIST_LIMIT = 100  # the most run_list returns in one page


class Stop(Exception):
    """End the pipeline early with an exit code and a one-sentence reason."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Options:
    board_dir: Path
    bench: Path
    policy: Path
    out_dir: Path
    data_dir: Path
    auto_approve: bool = False
    poll_s: float = 0.5
    approval_timeout_s: float = 3600.0
    run_timeout_s: float = 3600.0
    # the longest wait for the answer to one bench tool call; then the job fails (Ruling 42)
    call_timeout_s: float = DEFAULT_CALL_TIMEOUT_S
    # the revision whose documents are read; None: the latest of `board_dir`
    revision: Revision | None = None
    # reuse and keep the test basis in the revision's folder (the console's boards)
    cache_basis: bool = False
    # the simulated SN-B board's variant for the pipeline's own server (`serve --sim-variant`),
    # from the revision's simulator.json; None: the bench file's
    sim_variant: str | None = None


@dataclass
class State:
    docs: list[Document] = field(default_factory=list)
    bench: BenchInfo | None = None
    basis: TestBasis | None = None
    spec: PlanSpec | None = None
    plan: dict[str, Any] = field(default_factory=dict)
    plan_yaml: str = ""
    plan_hash: str | None = None
    guard: dict[str, Any] = field(default_factory=dict)
    run_id: str | None = None
    run_status: str | None = None
    approval: dict[str, Any] = field(default_factory=dict)
    report: dict[str, Any] = field(default_factory=dict)
    results: list[RequirementResult] = field(default_factory=list)
    evidence_source: str = "report"
    wiring: list[wiring.WiringItem] = field(default_factory=list)


def _short(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


class Pipeline:
    def __init__(
        self,
        opts: Options,
        model: Model,
        console: Console,
        bench_server: server.BenchServer | None = None,
    ) -> None:
        """`bench_server`: an already running bench to use (the console's own, ADR-0031); without
        it the pipeline starts and stops its own `benchwarden serve` subprocess."""
        self.o, self.m, self.c = opts, model, console
        self.s = State()
        self.srv: server.BenchServer | None = bench_server
        self._owns_server = bench_server is None
        self.rev: Revision | None = opts.revision
        self.digest: str | None = None  # of the revision's documents, hashed before reading

    # -------------------------------------------------------------- entry point
    def run(self) -> int:
        c = self.c
        t0 = time.monotonic()
        tag = (
            c.word("FAKE MODEL") + " (canned answers for SN-B; no API call)"
            if self.m.fake
            else f"{self.m.label} (Anthropic API)"
        )
        revision = f" · revision {self.rev.label}" if self.rev is not None else ""
        variant = self.o.sim_variant
        simulator = f" · simulator {variant}" if variant else ""
        c.banner(
            "BenchWarden Validator: AI validation engineer (prototype)",
            f"board {self.o.board_dir}{revision} · bench {self.o.bench.name}{simulator} · "
            f"model {tag}",
        )
        if variant and self.rev is not None:
            c.line(f"simulated board: variant {variant}, from {simulator_name(self.rev)}", 0)
        if self.m.fake:
            c.line(c.word("FAKE MODEL") + ": test basis, plan and hypotheses are canned.", 0)
            c.out()
        try:
            self._load()
        except DocumentError as exc:
            c.out(f"error: {exc}")
            return EXIT_INPUT
        if self.srv is None:
            try:
                self.srv = server.start(
                    self.o.bench, self.o.policy, self.o.data_dir, sim_variant=self.o.sim_variant
                )
            except server.ServerError as exc:  # a bench or server problem (docs/reference/cli.md)
                c.out(f"error: {exc}")
                return EXIT_BENCH
        c.line(c.dim(f"BenchWarden serving at {self.srv.mcp_url} · agent {self.srv.agent}"), 0)
        c.out()
        try:
            code = anyio.run(self._steps)
        except Stop as exc:
            c.out(f"stopped: {exc}")
            code = exc.code
        except KeyboardInterrupt:
            c.out("interrupted: stopping BenchWarden (it puts the bench into its safe state).")
            code = EXIT_BENCH
        finally:
            if self._owns_server:
                self.srv.stop()
        stopped = " · BenchWarden server stopped" if self._owns_server else ""
        c.line(c.dim(f"total {time.monotonic() - t0:.1f} s{stopped}"), 0)
        return code

    def _load(self) -> None:
        """The chosen revision's documents. Raises DocumentError."""
        if self.rev is None:
            if not self.o.board_dir.is_dir():
                raise DocumentError(f"The board directory {self.o.board_dir} does not exist.")
            self.rev = find_revision(self.o.board_dir, None)
        if self.o.cache_basis:
            try:  # first: a later edit only makes the next run extract again
                self.digest = docs_digest(self.rev)
            except OSError as exc:
                raise DocumentError(
                    f"The documents of revision {self.rev.label} can't be read ({exc})."
                ) from None
        self.s.docs = load_documents(self.rev)

    def _server(self) -> server.BenchServer:
        if self.srv is None:
            raise Stop(EXIT_BENCH, "internal: the BenchWarden server is not running")
        return self.srv

    async def _steps(self) -> int:
        srv = self._server()
        stop: Stop | None = None
        try:
            async with connect(
                srv.mcp_url, srv.agent_token, timeout_s=self.o.call_timeout_s
            ) as bench:
                try:
                    await self._read(bench)
                    await self._plan(bench)
                    self._setup()
                    await self._run(bench)
                    await self._analyse(bench)
                except Stop as exc:  # raised outside the MCP task group, not wrapped in a group
                    stop = exc
                except BenchError as exc:  # a call that failed or got no answer in time
                    stop = Stop(EXIT_BENCH, str(exc))
        except BenchTimeout as exc:  # the connection handshake got no answer
            stop = Stop(EXIT_BENCH, str(exc))
        if stop is not None:
            raise stop
        self._report()
        fails = sum(r.verdict is Verdict.FAIL for r in self.s.results)
        return EXIT_FAIL if fails else EXIT_OK

    async def _model(self, fn: Callable[[], Any]) -> Any:
        try:
            return await anyio.to_thread.run_sync(fn)
        except ModelError as exc:
            raise Stop(EXIT_STOPPED, str(exc)) from None

    # -------------------------------------------------------------- 1. read
    async def _read(self, bench: BenchClient) -> None:
        c, s = self.c, self.s
        with c.step(1, "READ", "board documents, datasheets and the bench"):
            for d in s.docs:
                c.line(f"{d.name}  {c.dim(f'{len(d.text):,} chars')}")
            try:
                s.bench = parse_describe(await bench.expect("bench_describe"))
            except BenchError as exc:
                raise Stop(EXIT_BENCH, str(exc)) from None
            kinds = ", ".join(f"{d.id} ({d.type})" for d in s.bench.devices.values() if d.type)
            c.line(f"bench {s.bench.name}: {kinds}")
            info = s.bench
            basis = await self._basis(info)
            overrides = guards.check_testability(basis, info)
            s.basis = basis
            rows = []
            for r in basis.requirements:
                crit = "; ".join(an.criterion_limits(x) for x in r.criteria[:2])
                if len(r.criteria) > 2:
                    crit += f"; +{len(r.criteria) - 2}"
                rows.append(
                    [r.id, _short(r.title, 24), _short(crit, 44), "yes" if r.testable else "NO"]
                )
            c.out()
            c.table(["Requirement", "Title", "Criteria", "Testable"], rows)
            overridden = {rid for rid, _ in overrides}
            for r in basis.requirements:
                if not r.testable:
                    src = " (bench check)" if r.id in overridden else ""
                    c.line(f"{c.word('NOT TESTED')} {r.id}{src}: {r.untestable_reason}")
            n_crit = sum(len(r.criteria) for r in basis.requirements)
            n_test = sum(r.testable for r in basis.requirements)
            exposed = [a for a in basis.absolute_maximums if a.exposed_to_supply]
            c.line(
                f"test basis: {len(basis.requirements)} requirements, {n_crit} criteria, "
                f"{n_test} testable on this bench; {len(basis.absolute_maximums)} absolute "
                f"maximum ratings, {len(exposed)} on the supply path"
            )
            for a in exposed:
                c.line(
                    f"  supply path: {a.part} ({a.ref}) {a.parameter}, abs max {a.max:.1f} {a.unit}"
                    if a.max is not None
                    else f"  supply path: {a.part}"
                )

    async def _basis(self, info: BenchInfo) -> TestBasis:
        """The revision's stored test basis if its documents are unchanged, else a new one
        from the model (stored before the bench checks change it)."""
        c, s, rev, digest = self.c, self.s, self.rev, self.digest
        source = "fake" if self.m.fake else self.m.label  # a canned basis never feeds a real run
        cached = (
            load_basis(rev, source=source, digest=digest)
            if rev is not None and digest is not None
            else None
        )
        if rev is not None and cached is not None:
            c.line(f"reusing the test basis of revision {rev.label}")
            self.m.use_documents(s.docs)  # the plan and hypotheses still read the documents
            return cached
        c.line(f"{self._who()} extracting the test basis …")
        basis: TestBasis = await self._model(lambda: self.m.extract(s.docs, info))
        twice = basis.repeated_criterion_ids()
        if twice:  # a finding's id is <criterion id>:<kind>: they would share decisions
            raise Stop(
                EXIT_STOPPED,
                f"The test basis uses criterion id {', '.join(twice)} more than once, so their "
                "findings and decisions would mix. Nothing was kept, planned or run. Validate "
                "again.",
            )
        if rev is not None and digest is not None:
            try:
                store_basis(rev, basis, source=source, digest=digest)
            except OSError as exc:
                c.line(c.dim(f"the test basis is not kept for the next run ({exc})"))
        return basis

    # -------------------------------------------------------------- 2. plan
    async def _plan(self, bench: BenchClient) -> None:
        c, s = self.c, self.s
        if s.basis is None or s.bench is None:
            raise Stop(EXIT_INPUT, "internal: step 2 before step 1")
        basis, info = s.basis, s.bench
        psus = info.of_type("psu")
        if not psus:
            raise Stop(EXIT_INPUT, "The bench has no power supply.")
        lim = guards.supply_limit(basis, info, psus[0].id)
        if lim.voltage_max is None or lim.abs_max is None:
            raise Stop(
                EXIT_STOPPED,
                "No absolute maximum rating on the supply path was found in the datasheets, so "
                "no supply voltage can be proven safe. Nothing was planned or run.",
            )
        limits = {
            "vmax": f"{lim.voltage_max:g}",
            "vsrc": lim.voltage_source,
            "imax": f"{lim.current_max:g}" if lim.current_max is not None else "none",
            "isrc": lim.current_source,
        }
        s.guard.update(
            vmax=f"{lim.voltage_max:g} V",
            vsrc=f"the lower of: {lim.abs_max.part} {lim.abs_max.parameter} absolute maximum "
            f"{lim.abs_max.max:g} V (datasheet)"
            + (f", policy maximum {lim.policy_voltage_max:g} V" if lim.policy_voltage_max else ""),
            imax=f"{lim.current_max:g} A" if lim.current_max is not None else "—",
            isrc=lim.current_source,
        )
        with c.step(2, "PLAN", "test plan from the test basis and the bench limits"):
            c.line(
                f"supply ceiling {lim.voltage_max:g} V ({lim.voltage_source}); "
                f"current limit ≤ {limits['imax']} A ({lim.current_source})"
            )
            c.line(f"{self._who()} writing the plan …")
            spec: PlanSpec = await self._model(lambda: self.m.plan(basis, info, limits))
            for attempt in (1, 2):
                problems = [str(v) for v in guards.check_plan(spec, basis, info)]
                if not problems:
                    self._print_guards(spec, lim)
                    problems = await self._validate(bench, spec)
                if not problems:
                    break
                c.line(f"{c.word('REJECTED')} plan attempt {attempt}: {len(problems)} problems")
                for p in problems[:12]:
                    c.line(f"  {p}")
                s.guard.setdefault("rejections", []).append(problems)
                if attempt == 2:
                    s.guard["result"] = "rejected twice: stopped before running"
                    raise Stop(
                        EXIT_STOPPED,
                        "The plan broke the guards again after one re-ask. Nothing was run.",
                    )
                c.line("re-asking the model once, with the problems listed …")
                spec = await self._model(functools.partial(self.m.replan, problems))
            s.spec = spec
            rejected = len(s.guard.get("rejections", []))
            s.guard["result"] = (
                "passed first time" if not rejected else f"passed after {rejected} re-ask"
            )
            out = self.o.out_dir
            out.mkdir(parents=True, exist_ok=True)
            (out / "test-basis.json").write_text(basis.model_dump_json(indent=2), encoding="utf-8")
            (out / "plan.yaml").write_text(s.plan_yaml, encoding="utf-8")
            c.line(f"plan saved: {out / 'plan.yaml'}")

    async def _validate(self, bench: BenchClient, spec: PlanSpec) -> list[str]:
        s, c = self.s, self.c
        if s.basis is None:
            raise Stop(EXIT_INPUT, "internal: no test basis")
        s.plan = planyaml.to_plan(spec, board=s.basis.board, revision=s.basis.revision)
        s.plan_yaml = planyaml.to_yaml(s.plan)
        r = await bench.call("plan_validate", {"plan_yaml": s.plan_yaml, "unattended": True})
        data = r.data
        if not data:
            return [f"[PLAN_VALIDATE] {r.text or 'plan_validate returned no data'}"]
        problems = [
            f"[PLAN_VALIDATE] {e.get('path', '')}: {e.get('message', '')}"
            + (f" (hint: {e['hint']})" if e.get("hint") else "")
            for e in data.get("errors") or []
        ]
        for d in data.get("denied_steps") or []:
            reasons = "; ".join(str(x.get("message", x)) for x in d.get("reasons") or [])
            problems.append(f"[DENIED] {d.get('step_ref')}: {reasons}")
        if data.get("valid") and not problems:
            s.plan_hash = data.get("plan_hash")
            exp = data.get("expanded") or {}
            approvals = data.get("approvals_needed") or []
            s.guard["plan_validate"] = (
                f"valid: {exp.get('cases', '?')} cases, {exp.get('steps', '?')} steps, "
                f"about {data.get('estimated_duration_s', '?')} s"
            )
            c.line(
                f"plan_validate → {c.word('OK')} {exp.get('cases', '?')} cases, "
                f"{exp.get('steps', '?')} steps, about {data.get('estimated_duration_s', '?')} s"
                + (", needs a human approval" if approvals or data.get("needs_approval") else "")
            )
            return []
        if not problems:
            problems = ["[PLAN_VALIDATE] the plan is not valid (no detail given)"]
        return problems

    def _print_guards(self, spec: PlanSpec, lim: guards.SupplyLimit) -> None:
        c = self.c
        sets = [st for case in spec.cases for st in case.steps if st.op == "psu.set"]
        volts = sorted({st.voltage for st in sets if st.voltage is not None})
        amps = sorted({st.current_limit for st in sets if st.current_limit is not None})
        checks = sum(1 for case in spec.cases for st in case.steps if st.criterion_id)
        used = sorted(
            {
                f"{st.device}.{st.channel or st.point}" if (st.channel or st.point) else st.device
                for case in spec.cases
                for st in case.steps
                if st.device
            }
        )
        a = lim.abs_max
        ok = c.word("OK")
        c.line("safety guards (deterministic, before anything runs):")
        c.line(
            f"  {ok} psu.set {', '.join(f'{v:.1f}' for v in volts)} V ≤ "
            f"{lim.voltage_max:.1f} V (policy {lim.policy_voltage_max:.1f} V; {a.part} "
            f"{a.parameter} abs max {a.max:.1f} V)"
            if a
            and a.max is not None
            and lim.voltage_max is not None
            and lim.policy_voltage_max is not None
            else f"  {ok} psu.set {volts} V within {lim.voltage_max} V"
        )
        c.line(
            f"  {ok} current limit {', '.join(f'{x:g}' for x in amps)} A ≤ "
            f"{lim.current_max:g} A ({lim.current_source})"
            if lim.current_max is not None
            else f"  {ok} current limit {amps} A"
        )
        c.line(f"  {ok} every device, channel and test point exists: {', '.join(used)}")
        c.line(
            f"  {ok} traceability: {len(spec.cases)} cases, {checks} checks, every testable "
            "criterion covered"
        )

    # -------------------------------------------------------------- 3. set up
    def _setup(self) -> None:
        c, s = self.c, self.s
        if not (s.spec and s.basis and s.bench):
            raise Stop(EXIT_INPUT, "internal: no plan to run")
        s.wiring = wiring.checklist(s.spec, s.basis, s.bench)
        with c.step(3, "SET UP", "wiring checklist"):
            for w in s.wiring:
                c.line(f"[ ] {w.instrument:<16} → {w.connect_to}")
                if w.note:
                    c.line(f"    {'':<16}   {c.dim(w.note)}")
            if all(d.driver.startswith("sim.") for d in s.bench.devices.values()):
                c.line(c.dim("simulated bench: the wiring is virtual, nothing to connect"))

    # -------------------------------------------------------------- 4. run
    async def _run(self, bench: BenchClient) -> None:
        c, s, srv = self.c, self.s, self._server()
        with c.step(4, "RUN", "through BenchWarden (policy, safety runtime, audit)"):
            before = await self._run_ids(bench)  # the runs this job did not start
            try:
                r = await bench.call("run_start", {"plan_yaml": s.plan_yaml, "unattended": True})
            except BenchTimeout:  # the bench may still create and start the run
                await self._abort_new_runs(bench, before)
                raise
            if not r.ok and not r.data.get("run_id"):
                raise Stop(EXIT_BENCH, f"run_start was refused: {r.text}")
            s.run_id = str(r.data["run_id"])
            status = str(r.data.get("status"))
            c.line(f"run_start → {s.run_id} {status}")
            approval = r.data.get("approval_id") or r.envelope.get("approval_id")
            if status == "pending_approval" and approval:
                s.approval = {"id": approval}
                c.line(f"{c.word('APPROVAL NEEDED')} {approval}: a human approves the plan once")
                c.line(f"approve with: {srv.approve_command(approval)}")
                if self.o.auto_approve:
                    await anyio.to_thread.run_sync(
                        lambda: srv.admin_approve(
                            approval, "benchwarden board: auto-approved (demo)"
                        )
                    )
                    s.approval["how"] = "demo: auto-approved through the admin API"
                    c.line(f"{c.word('APPROVED')} demo: auto-approved through the admin API")
                else:
                    s.approval["how"] = "approved by a human admin"
                    c.line("waiting for the approval …")
            elif status == "pending_approval":
                raise Stop(
                    EXIT_BENCH, "The run waits for an approval but no approval id came back."
                )
            else:
                s.approval = {"how": "no plan approval required by the policy"}
            await self._poll(bench)

    async def _run_ids(self, bench: BenchClient) -> set[str]:
        """The ids of the newest runs on the bench (run_list, newest first)."""
        data = await bench.expect("run_list", {"limit": RUN_LIST_LIMIT})
        return {str(row.get("run_id")) for row in data.get("runs") or [] if row.get("run_id")}

    async def _abort_new_runs(self, bench: BenchClient, before: set[str]) -> None:
        """After run_start got no answer: abort every run that is new since `before`, not final,
        started by this job's agent and of this job's plan. The server may finish the abandoned
        call on its own thread, and this job has no run id to watch or abort. Each call waits at
        most the call timeout; a failure is logged and the job keeps its own error."""
        c, s, agent = self.c, self.s, self._server().agent
        try:
            data = await bench.expect("run_list", {"limit": RUN_LIST_LIMIT})
        except BenchError as exc:
            c.line(f"run_list: {exc} A run of this job may still be going.")
            return
        for row in data.get("runs") or []:
            run_id = str(row.get("run_id") or "")
            if not run_id or run_id in before or str(row.get("status")) in FINAL:
                continue
            try:
                st = await bench.expect("run_status", {"run_id": run_id})
            except BenchError as exc:
                c.line(f"run_status {run_id}: {exc} It is not aborted.")
                continue
            if st.get("started_by") != agent or (
                s.plan_hash is not None and st.get("plan_hash") != s.plan_hash
            ):
                continue  # another job's run
            await self._abort(bench, run_id, "benchwarden board: run_start got no answer")

    async def _poll(self, bench: BenchClient) -> None:
        """Poll run_status until the run is final; one line per finished case."""
        c, s = self.c, self.s
        if not (s.run_id and s.spec):
            raise Stop(EXIT_BENCH, "internal: no run to wait for")
        names = [case.id for case in s.spec.cases]
        start = time.monotonic()
        done_before = 0
        counts: dict[str, int] = {}
        case_t0 = time.monotonic()
        announced = False
        while True:
            try:
                st = await bench.expect("run_status", {"run_id": s.run_id})
            except BenchTimeout:  # the job ends; the run should not go on unwatched
                await self._abort(bench, s.run_id, "benchwarden board: the bench stopped answering")
                raise
            status = str(st.get("status"))
            limit = (
                self.o.approval_timeout_s if status == "pending_approval" else self.o.run_timeout_s
            )
            if time.monotonic() - start > limit:
                await self._abort(bench, s.run_id, "benchwarden board: timeout")
                raise Stop(EXIT_BENCH, f"The run did not finish in time (status {status}).")
            if status not in ("pending_approval", "queued", *FINAL) and not announced:
                announced = True
                case_t0 = time.monotonic()
                c.line(f"{c.word('RUNNING')} {s.run_id}: {len(names)} cases")
            new_counts = {k: int(v) for k, v in (st.get("counts") or {}).items()}
            finished = [
                k
                for k in ("passed", "failed", "flaky", "error", "skipped", "aborted")
                for _ in range(max(0, new_counts.get(k, 0) - counts.get(k, 0)))
            ]
            for j, kind in enumerate(finished):
                i = done_before + j
                name = names[i] if i < len(names) else "?"
                took = time.monotonic() - case_t0
                c.line(
                    f"  [{i + 1:>2}/{len(names)}] {name:<12} {c.word(kind.upper())}"
                    + " " * (8 - len(kind))
                    + c.dim(f"{took:.1f} s")
                )
                case_t0 = time.monotonic()
            done_before += len(finished)
            counts = new_counts
            if status in FINAL:
                s.run_status = status
                safety = st.get("safety") or {}
                code = st.get("error_code")
                ran = ", ".join(f"{v} {k}" for k, v in new_counts.items() if v)
                c.line(
                    f"run {status}"
                    + (f" ({code})" if code else "")
                    + f": {ran or 'no case ran'}"
                    + f" · commands denied {safety.get('denied', 0)}"
                )
                if code in RUN_ERROR_HINTS:
                    c.line(f"  {RUN_ERROR_HINTS[str(code)]}")
                return
            await anyio.sleep(self.o.poll_s)

    async def _abort(self, bench: BenchClient, run_id: str, reason: str) -> None:
        """Ask the bench once to abort the run before the job stops waiting for it. The call
        waits at most the call timeout too, and its failure does not change why the job ends."""
        try:
            r = await bench.call("run_abort", {"run_id": run_id, "reason": reason})
        except BenchError as exc:
            self.c.line(f"run_abort {run_id}: {exc}")
            return
        self.c.line(f"run_abort {run_id}: " + ("sent" if r.ok else f"refused ({r.text})"))

    # -------------------------------------------------------------- 5. analyse
    async def _analyse(self, bench: BenchClient) -> None:
        c, s, srv = self.c, self.s, self._server()
        if not (s.run_id and s.basis and s.spec):
            raise Stop(EXIT_BENCH, "internal: no run to analyse")
        with c.step(5, "ANALYSE", "measurements against the requirements"):
            summary = await bench.expect("run_report", {"run_id": s.run_id, "format": "summary"})
            s.report = await self._report_json(bench, s.run_id)
            s.report["summary"] = summary
            await bench.expect("run_failures", {"run_id": s.run_id, "group": False})
            evidence: RunEvidence | None
            try:
                evidence = read_steps(srv.data_dir, s.run_id)
                s.evidence_source = "BenchWarden step results (state.db, read-only)"
            except EvidenceError as exc:
                evidence = None
                s.evidence_source = "BenchWarden run report (case level only)"
                c.line(f"step evidence unavailable ({exc}); using the case-level report")
            s.results = an.analyse(s.basis, s.spec, s.report, evidence)
            failed = [r for r in s.results if r.verdict is Verdict.FAIL]
            if failed:
                c.line(f"{self._who()} writing hypotheses for {len(failed)} failures …")
                brief = an.failure_brief(s.results)
                hyps = await self._model(lambda: self.m.hypotheses(brief))
                by_id = {h.requirement_id: h for h in hyps.hypotheses}
                for r in failed:
                    r.hypothesis = by_id.get(r.requirement.id)
            rows = []
            for r in s.results:
                first = next(
                    (x for x in r.criteria if x.verdict is r.verdict),
                    r.criteria[0] if r.criteria else None,
                )
                measured = first.measured if first else "—"
                limits = first.limits if first else ""
                if r.verdict is Verdict.NOT_TESTED:
                    measured, limits = "—", _short(r.reason or "", 40)
                rows.append([r.requirement.id, _short(limits, 40), measured, r.verdict.value])
            c.out()
            c.table(["Requirement", "Limit", "Measured", "Verdict"], rows, verdict_col=3)
            for r in failed:
                if r.hypothesis:
                    c.out()
                    c.line(f"AI hypothesis, {r.requirement.id} ({self.m.label}, not verified):")
                    for chunk in _wrap(_first_sentences(r.hypothesis.text, 2), 88):
                        c.line("  " + chunk)

    async def _report_json(self, bench: BenchClient, run_id: str) -> dict[str, Any]:
        text, cursor = "", None
        for _ in range(200):
            args: dict[str, Any] = {"run_id": run_id, "format": "json"}
            if cursor:
                args["cursor"] = cursor
            page = await bench.expect("run_report", args)
            text += str(page.get("text") or "")
            cursor = page.get("next_cursor")
            if not cursor:
                break
        try:
            data = json.loads(text)
        except ValueError:
            raise Stop(EXIT_BENCH, "run_report returned JSON that can't be parsed.") from None
        return dict(data) if isinstance(data, dict) else {}

    # -------------------------------------------------------------- 6. report
    def _report(self) -> None:
        c, s = self.c, self.s
        if not (s.basis and s.spec and s.bench):
            raise Stop(EXIT_INPUT, "internal: nothing to report")
        safety = dict((s.report.get("summary") or {}).get("safety") or s.report.get("safety") or {})
        run = s.report.get("run") or {}
        data = ReportData(
            generated_at=datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
            model_label=self.m.label,
            fake=self.m.fake,
            basis=s.basis,
            documents=[{"name": d.name, "sha256": d.sha256} for d in s.docs],
            bench_name=s.bench.name,
            bench_file=str(self.o.bench),
            policy_file=str(self.o.policy),
            results=s.results,
            wiring=s.wiring,
            plan_name=s.spec.name,
            plan_yaml=s.plan_yaml,
            plan_hash=s.plan_hash,
            run_id=s.run_id,
            run_status=s.run_status,
            approval=s.approval,
            safety=safety,
            guard=s.guard,
            evidence_source=s.evidence_source,
            audit=dict(s.report.get("audit") or {}),
            duration_s=run.get("duration_s"),
        )
        with c.step(6, "REPORT", "validation report"):
            html, md = write(data, self.o.out_dir)
            save_context(data, self.o.out_dir, docs=s.docs)  # for the revision report, later
            (self.o.out_dir / "results.json").write_text(
                json.dumps([r.model_dump(mode="json") for r in s.results], indent=2),
                encoding="utf-8",
            )
            counts = data.counts
            c.line(
                f"{counts['total']} requirements: {counts['PASS']} {c.word('PASS')}, "
                f"{counts['FAIL']} {c.word('FAIL')}, {counts['NOT TESTED']} {c.word('NOT TESTED')}"
            )
            c.line(data.safety_statement)
            for t in data.tickets:
                c.line(f"draft ticket: {_short(t.title, 90)}")
            c.line(f"HTML report:     {html}")
            c.line(f"Markdown report: {md}")

    def _who(self) -> str:
        return self.c.word("FAKE MODEL") if self.m.fake else self.m.label


def _first_sentences(text: str, n: int) -> str:
    """The first n sentences (the console shows the start; the report has the full text)."""
    import re

    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text.strip())
    head = " ".join(parts[:n])
    return head + (" …" if len(parts) > n else "")


def _wrap(text: str, width: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > width:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        lines.append(cur)
    return lines
