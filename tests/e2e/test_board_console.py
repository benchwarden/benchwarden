"""The board validator from the console (ADR-0031), end to end against a real server: import
the SN-B example through the admin API, start a validation with the canned model, approve the
plan as a human admin, wait for the job, read the results and the report. Marked e2e."""

from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml

from benchwarden.board import server as board_server
from benchwarden.board.run import EXAMPLE_BENCH, EXAMPLE_POLICY

pytestmark = pytest.mark.e2e

EXPECTED = {
    "REQ-PWR-01": "FAIL",
    "REQ-PWR-02": "PASS",
    "REQ-PWR-03": "FAIL",
    "REQ-PWR-04": "PASS",
    "REQ-PWR-05": "PASS",
    "REQ-PWR-06": "FAIL",
    "REQ-PWR-07": "FAIL",
    "REQ-BOOT-01": "PASS",
    "REQ-SNS-01": "PASS",
    "REQ-SNS-02": "PASS",
    "REQ-FW-01": "PASS",
    "REQ-CLK-01": "NOT TESTED",
}


class Admin:
    def __init__(self, admin_url: str, token: str) -> None:
        self.url = admin_url.rstrip("/")
        self.token = token

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(  # noqa: S310 - loopback URL of the test server
            self.url + path,
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
            raw = resp.read()
            kind = resp.headers.get("Content-Type", "")
        return json.loads(raw) if "json" in kind else raw


def test_validate_a_board_from_the_console_api(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    srv = board_server.start(EXAMPLE_BENCH, EXAMPLE_POLICY, data_dir)
    try:
        token = (data_dir / "secrets" / "admin.token").read_text(encoding="utf-8").strip()
        admin = Admin(srv.admin_url, token)
        assert admin.call("GET", "/boards") == []
        board = admin.call("POST", "/boards/example")
        assert board["id"] == "sn-b" and board["last_job"] is None
        names = [d["name"] for d in board["documents"]]
        assert "revisions/rev-c/docs/requirements.md" in names  # the latest revision
        assert "datasheets/datasheets-extract.md" in names
        assert not any(d["name"].startswith("bench") for d in board["documents"])

        assert board["revisions"] == [
            {"label": "rev-b", "implicit": False},
            {"label": "rev-c", "implicit": False},
        ]
        for bad in ("rev-Z", "../sn-b", 7):  # an unknown or unsafe revision is refused
            with pytest.raises(urllib.error.HTTPError) as refused:
                admin.call("POST", "/boards/sn-b/validate", {"fake": True, "revision": bad})
            assert refused.value.code == 400
            assert json.loads(refused.value.read())["code"] == "INVALID_PARAMS"

        # rev-b: the bench's own variant, so the simulated board is not switched
        job = admin.call("POST", "/boards/sn-b/validate", {"fake": True, "revision": "rev-b"})
        assert job["status"] == "running" and job["fake"] is True
        assert job["revision"] == "rev-b"
        job_id = job["id"]
        with pytest.raises(urllib.error.HTTPError) as twice:
            admin.call("POST", "/boards/sn-b/validate", {"fake": True})
        assert twice.value.code == 409  # one running job per board

        # the plan approval is a real approval: made here as the human admin
        approval = None
        deadline = time.monotonic() + 120
        while approval is None and time.monotonic() < deadline:
            pending = admin.call("GET", "/approvals?status=pending")
            approval = pending[0]["approval_id"] if pending else None
            time.sleep(0.5)
        assert approval is not None, "no plan approval appeared"
        state = admin.call("GET", f"/boards/sn-b/jobs/{job_id}")
        assert state["step"] == 4 and state["state"]["run"]["approval"]["id"] == approval
        assert "APPROVAL NEEDED" in "\n".join(state["log"])
        admin.call("POST", f"/approvals/{approval}/approve", {"note": "console test"})

        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            state = admin.call("GET", f"/boards/sn-b/jobs/{job_id}?since=0")
            if state["status"] != "running":
                break
            time.sleep(1)
        assert state["status"] == "finished", state.get("error")
        assert not any("simulated board set to variant" in x for x in state["log"])
        assert state["exit_code"] == 1  # the example board has planted faults
        verdicts = {r["id"]: r["verdict"] for r in state["state"]["results"]}
        assert verdicts == EXPECTED
        assert state["reports"] == {"html": True, "md": True, "plan": True}
        html = admin.call("GET", f"/boards/sn-b/jobs/{job_id}/report?format=html")
        assert b"SN-B" in html and b"NOT TESTED" in html

        # the revision report: rendered again from the job's folder, complete (report-data.json)
        doc = admin.call("GET", "/boards/sn-b/revisions/rev-b/report?format=json")
        assert doc["job_id"] == job_id and doc["context_stored"] is True
        assert {r["requirement_id"]: r["verdict"] for r in doc["requirements"]} == EXPECTED
        assert doc["safety"]["statement"] and doc["sign_off"]["status"] == "draft"
        assert doc["safety"]["limit_violations_reaching_hardware"] is not None
        page = admin.call("GET", "/boards/sn-b/revisions/rev-b/report")
        assert b"Before you sign" in page
        assert b"Draft" in page.split(b'id="h-signoff"', 1)[1].split(b"</section>", 1)[0]
        ticket = admin.call("GET", f"/boards/sn-b/jobs/{job_id}/tickets/REQ-PWR-01")
        assert ticket.startswith(b"# [SN-B") and b"REQ-PWR-01" in ticket
        listed = admin.call("GET", "/boards")[0]["last_job"]
        assert listed["id"] == job_id and listed["verdicts"] == {
            "PASS": 7,
            "FAIL": 4,
            "NOT TESTED": 1,
        }
        assert "token" not in json.dumps(state)  # the job's agent token never leaves the server
        tokens = admin.call("GET", "/tokens?all=1")
        [job_token] = [t for t in tokens if t["label"] == "board validation sn-b"]
        assert job_token["revoked_at"] is not None  # it ended with the job
        # what the agent read, kept in the job folder for a stored job's state
        context = json.loads(
            (Path(state["out_dir"]) / "report-data.json").read_text(encoding="utf-8")
        )
        assert context["documents"] and all(
            d["kind"] in ("docs", "datasheets") and d["chars"] > 0 for d in context["documents"]
        )
    finally:
        srv.stop()


# rev-c: the idle current fails; the board runs at 9.0 V and its 3.3 V rail is in tolerance.
EXPECTED_C = {**{rid: "PASS" for rid in EXPECTED}, "REQ-PWR-04": "FAIL", "REQ-CLK-01": "NOT TESTED"}


def _pending_approval(admin: Admin) -> str:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        pending = admin.call("GET", "/approvals?status=pending")
        if pending:
            return str(pending[0]["approval_id"])
        time.sleep(0.5)
    raise AssertionError("no plan approval appeared")


def _finished(admin: Admin, job_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        state: dict[str, Any] = admin.call("GET", f"/boards/sn-b/jobs/{job_id}?since=0")
        if state["status"] != "running":
            return state
        time.sleep(1)
    raise AssertionError(f"the job {job_id} did not finish")


def _variant_records(data_dir: Path) -> list[dict[str, Any]]:
    text = "".join(
        p.read_text(encoding="utf-8") for p in sorted((data_dir / "audit").glob("*.jsonl"))
    )
    records = [json.loads(x) for x in text.splitlines() if x.strip()]
    return [r for r in records if r["kind"] == "admin" and r["event"] == "sim_variant"]


def test_rev_c_switches_the_served_simulator_and_rev_b_switches_back(tmp_path: Path) -> None:
    """The served bench starts as rev-b (its bench file). Validating rev-c through the admin API
    switches the running world to rev-c, audited, and gives the rev-c verdicts; a following rev-b
    job switches it back."""
    data_dir = tmp_path / "data"
    srv = board_server.start(EXAMPLE_BENCH, EXAMPLE_POLICY, data_dir)
    try:
        token = (data_dir / "secrets" / "admin.token").read_text(encoding="utf-8").strip()
        admin = Admin(srv.admin_url, token)
        principals = yaml.safe_load(EXAMPLE_POLICY.read_text(encoding="utf-8"))["principals"]
        who = next(
            n for n, p in principals.items() if p["kind"] == "human" and p["role"] == "admin"
        )
        admin.call("POST", "/boards/example")

        job = admin.call("POST", "/boards/sn-b/validate", {"fake": True})  # the latest: rev-c
        assert job["revision"] == "rev-c"
        admin.call("POST", f"/approvals/{_pending_approval(admin)}/approve", {"note": "rev-c"})
        state = _finished(admin, job["id"])
        assert state["status"] == "finished", state.get("error")
        assert state["log"][0] == "simulated board set to variant rev-c"
        assert {r["id"]: r["verdict"] for r in state["state"]["results"]} == EXPECTED_C
        rev_c_job = job["id"]
        [first] = _variant_records(data_dir)
        assert first["principal"] == who
        assert first["details"] == {"devices": ["snb"], "old": "rev-b", "new": "rev-c"}

        job = admin.call("POST", "/boards/sn-b/validate", {"fake": True, "revision": "rev-b"})
        admin.call("POST", f"/approvals/{_pending_approval(admin)}/deny", {"note": "enough"})
        state = _finished(admin, job["id"])
        assert state["log"][0] == "simulated board set to variant rev-b"
        second = _variant_records(data_dir)[1]
        assert second["principal"] == who
        assert second["details"] == {"devices": ["snb"], "old": "rev-c", "new": "rev-b"}

        # the grid and the findings read finished jobs with results: the denied rev-b job has
        # none, so rev-b has no job and rev-c's fail is not new
        grid = admin.call("GET", "/boards/sn-b/revisions")
        assert [(r["label"], r["job_id"]) for r in grid["revisions"]] == [
            ("rev-b", None),
            ("rev-c", rev_c_job),
        ]
        assert grid["revisions"][1]["verdicts"] == {"PASS": 10, "FAIL": 1, "NOT TESTED": 1}
        found = {f["id"]: f for f in admin.call("GET", "/boards/sn-b/findings")["findings"]}
        fail = found["REQ-PWR-04a:fail"]
        assert (fail["limits"], fail["new"]) == ("≤ 40.0 mA", False)
        rows = {r["requirement_id"]: r for r in grid["rows"]}
        [idle] = rows["REQ-PWR-04"]["criteria"]
        cell = idle["cells"][1]  # rev-c: 42.8 mA idle with the simulator's ± 1 mA noise
        assert cell["verdict"] == "FAIL" and cell["unit"] == "A"
        assert 0.0417 <= cell["value"] <= 0.0439
        assert fail["evidence_steps"] and fail["audit_seqs"]  # read from the bench's step rows
        assert found["REQ-PWR-05a:near_limit"]["verdict"] == "PASS"
        assert found["REQ-CLK-01a:not_tested"]["reason"]
        assert {f["kind"] for f in found.values()} <= {"fail", "near_limit", "not_tested"}
    finally:
        srv.stop()
