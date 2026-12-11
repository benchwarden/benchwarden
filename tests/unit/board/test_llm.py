"""The real-model path with a mocked Anthropic client: request shape (schema in the prompt,
adaptive thinking, refusal fallback, cached documents), refusal and max_tokens handling, schema
validation with one correction round, the API key lookup, and the one re-ask after a guard
violation."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from benchwarden.board import llm
from benchwarden.board.bench import BenchInfo, ToolResult
from benchwarden.board.console import Console
from benchwarden.board.documents import Document
from benchwarden.board.fake import snb_plan
from benchwarden.board.llm import ClaudeModel, ModelError, NoApiKey
from benchwarden.board.models import HypothesisSet, PlanSpec, TestBasis
from benchwarden.board.pipeline import EXIT_STOPPED, Options, Pipeline, Stop

DOCS = [Document("docs/requirements.md", "docs", "# SN-B requirements\nREQ-PWR-03 ...")]


def message(text: str | None, stop: str = "end_turn", details: Any = None) -> Any:
    content = [SimpleNamespace(type="thinking", thinking="", signature="sig1")]
    if text is not None:
        content.append(SimpleNamespace(type="text", text=text))
    usage = SimpleNamespace(
        input_tokens=100,
        output_tokens=50,
        cache_read_input_tokens=80,
        cache_creation_input_tokens=0,
    )
    return SimpleNamespace(
        stop_reason=stop,
        stop_details=details,
        content=content,
        usage=usage,
        model="claude-opus-5",
    )


class FakeClient:
    """Stands in for anthropic.Anthropic: records each request, replays canned messages."""

    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **kw: Any) -> Any:
        self.requests.append(json.loads(json.dumps(kw, default=lambda o: o.__dict__)))
        response = self.responses.pop(0)

        class _S:
            def __enter__(self) -> Any:
                return SimpleNamespace(get_final_message=lambda: response)

            def __exit__(self, *a: Any) -> None:
                return None

        return _S()


def model(*responses: Any) -> tuple[ClaudeModel, FakeClient]:
    client = FakeClient(*responses)
    return ClaudeModel(docs=DOCS, client=client, model="claude-opus-5", effort="high"), client


# ------------------------------------------------------------------ request shape
def test_extract_request_shape(basis: TestBasis, bench: BenchInfo) -> None:
    m, client = model(message(basis.model_dump_json()))
    got = m.extract(DOCS, bench)
    assert got == basis
    req = client.requests[0]
    assert req["model"] == "claude-opus-5"
    assert req["thinking"] == {"type": "adaptive"}
    assert req["betas"] == ["server-side-fallback-2026-07-01"]
    assert req["fallbacks"] == "default"
    # no structured outputs: their compiled grammar is too large for these schemas (11 Dec 2026)
    assert req["output_config"] == {"effort": "high"}
    task = req["messages"][0]["content"]
    assert task.endswith(llm.answer_format(TestBasis))
    assert json.dumps(TestBasis.model_json_schema(), separators=(",", ":")) in task
    # the documents are the cached prefix, after the frozen system prompt
    assert req["system"][0]["text"] == llm.prompts.SYSTEM
    assert req["system"][1]["cache_control"] == {"type": "ephemeral"}
    assert '<document name="docs/requirements.md">' in req["system"][1]["text"]
    assert "sensor-node-bench" in req["messages"][0]["content"]
    assert m.usage.calls == 1 and m.usage.cache_read_tokens == 80


def test_default_model_is_claude_opus_5_5(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BENCHWARDEN_MODEL", raising=False)
    m = ClaudeModel(docs=DOCS, client=FakeClient())
    assert m.model == "claude-opus-5-5" and m.label == "claude-opus-5-5"
    monkeypatch.setenv("BENCHWARDEN_MODEL", "claude-sonnet-5-5")
    assert ClaudeModel(docs=DOCS, client=FakeClient()).model == "claude-sonnet-5-5"


# ------------------------------------------------------------------ failure handling
def test_refusal_stops_with_the_category(bench: BenchInfo) -> None:
    details = SimpleNamespace(category="cyber", explanation="Declined.")
    m, _ = model(message(None, "refusal", details))
    with pytest.raises(ModelError, match=r"declined.*category cyber"):
        m.extract(DOCS, bench)


def test_max_tokens_stops(bench: BenchInfo) -> None:
    m, _ = model(message('{"board": "SN-', "max_tokens"))
    with pytest.raises(ModelError, match="cut off"):
        m.extract(DOCS, bench)


def test_schema_mismatch_gets_one_correction_round_then_stops(bench: BenchInfo) -> None:
    m, client = model(message('{"board": "SN-B"}'), message("not json at all"))
    with pytest.raises(ModelError, match="does not match the TestBasis schema"):
        m.extract(DOCS, bench)
    assert len(client.requests) == 2
    retry = client.requests[1]["messages"]
    assert [x["role"] for x in retry] == ["user", "assistant", "user"]
    assert retry[0] == client.requests[0]["messages"][0]  # the history is append-only
    assert retry[1]["content"][-1] == {"type": "text", "text": '{"board": "SN-B"}'}
    assert (
        "TestBasis schema" in retry[2]["content"]
        and "- revision: Field required" in (retry[2]["content"])
    )


def test_a_corrected_answer_is_used(basis: TestBasis, bench: BenchInfo) -> None:
    fenced = f"Here it is:\n```json\n{basis.model_dump_json()}\n```"
    m, client = model(message('{"board": "SN-B"}'), message(fenced))
    assert m.extract(DOCS, bench) == basis
    assert len(client.requests) == 2 and m.usage.calls == 2


def test_the_plan_conversation_keeps_the_correction_round(
    basis: TestBasis, bench: BenchInfo
) -> None:
    plan = snb_plan(basis, bench, 0.25).model_dump_json()
    m, client = model(message("{}"), message(plan), message(plan))
    m.plan(basis, bench, {"vmax": "14.0", "vsrc": "policy", "imax": "0.5", "isrc": "policy"})
    m.replan(["a problem"])
    roles = [x["role"] for x in client.requests[2]["messages"]]
    assert roles == ["user", "assistant", "user", "assistant", "user"]
    assert client.requests[2]["messages"][:3] == client.requests[1]["messages"]


def test_hypotheses_are_parsed() -> None:
    hs = {"hypotheses": [{"requirement_id": "REQ-PWR-03", "text": "t", "next_check": "n"}]}
    m, client = model(message(json.dumps(hs)))
    assert m.hypotheses("REQ-PWR-03: ...") == HypothesisSet.model_validate(hs)
    assert "REQ-PWR-03: ..." in client.requests[0]["messages"][0]["content"]


# ------------------------------------------------------------------ API key
class _NoCredentialsSdk:
    """An SDK whose client finds no credentials of its own (no env, no profile)."""

    class Anthropic:
        api_key = None
        auth_token = None

        def __init__(self, **kw: Any) -> None:
            self.kw = kw


class _ProfileSdk(_NoCredentialsSdk):
    """An SDK that signed in with `ant auth login`: the client carries credentials."""

    class Anthropic(_NoCredentialsSdk.Anthropic):
        credentials = object()


def test_the_sdk_own_credentials_are_enough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("BENCHWARDEN_ENV_FILE", str(tmp_path / ".env"))
    client = llm.make_client(_ProfileSdk())
    assert client.kw == {"max_retries": 3}  # no api_key passed: the SDK resolves its own
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")
    assert llm.make_client(_NoCredentialsSdk()).kw == {"api_key": "sk-ant-env", "max_retries": 3}


def test_missing_key_names_both_places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("BENCHWARDEN_ENV_FILE", str(tmp_path / ".env"))
    assert llm.resolve_api_key() is None
    with pytest.raises(NoApiKey) as exc:
        llm.make_client(_NoCredentialsSdk())
    assert "ANTHROPIC_API_KEY" in str(exc.value) and str(tmp_path / ".env") in str(exc.value)
    assert "--fake" in str(exc.value) and "ant auth login" in str(exc.value)


def test_key_from_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text("# key\nexport ANTHROPIC_API_KEY='sk-ant-test'\n", encoding="utf-8")
    monkeypatch.setenv("BENCHWARDEN_ENV_FILE", str(env))
    assert llm.resolve_api_key() == "sk-ant-test"


def test_an_undecodable_env_file_counts_as_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A .env that is not UTF-8 is treated like a missing one: no key, no exception."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_bytes(b"ANTHROPIC_API_KEY=\xff\xfe\x80secret\n")
    monkeypatch.setenv("BENCHWARDEN_ENV_FILE", str(env))
    assert llm.resolve_api_key() is None


def test_cli_without_key_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from benchwarden.board.run import run_board

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("BENCHWARDEN_ENV_FILE", str(tmp_path / ".env"))
    code = run_board(tmp_path, Path("b.yaml"), Path("p.yaml"), out=tmp_path / "out")
    assert code == 2
    assert "No Anthropic credentials found" in capsys.readouterr().err


# ------------------------------------------------------------------ the re-ask
class FakeBench:
    """A BenchClient stand-in: plan_validate says valid; anything else is recorded."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def call(self, tool: str, args: dict[str, Any] | None = None) -> ToolResult:
        self.calls.append(tool)
        data = {
            "valid": True,
            "plan_hash": "sha256:" + "c" * 64,
            "expanded": {"cases": 10, "steps": 120},
            "estimated_duration_s": 40,
        }
        return ToolResult(True, "OK", {"ok": True, "data": data})

    async def expect(self, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        return (await self.call(tool, args)).data


def _pipeline(tmp_path: Path, m: ClaudeModel, basis: TestBasis, bench: BenchInfo) -> Pipeline:
    opts = Options(
        tmp_path, tmp_path / "b.yaml", tmp_path / "p.yaml", tmp_path / "out", tmp_path / "data"
    )
    p = Pipeline(opts, m, Console(color=False))
    p.s.basis, p.s.bench = basis, bench
    return p


def _overvolted(spec: PlanSpec) -> PlanSpec:
    bad = spec.model_copy(deep=True)
    next(s for s in bad.cases[1].steps if s.op == "psu.set").voltage = 24.0
    return bad


def test_guard_violation_triggers_one_reask(
    tmp_path: Path, basis: TestBasis, bench: BenchInfo
) -> None:
    good = snb_plan(basis, bench, 0.25)
    m, client = model(message(_overvolted(good).model_dump_json()), message(good.model_dump_json()))
    p = _pipeline(tmp_path, m, basis, bench)
    fb = FakeBench()
    anyio.run(p._plan, fb)
    assert p.s.spec == good
    assert len(client.requests) == 2
    second = client.requests[1]["messages"]
    assert [x["role"] for x in second] == ["user", "assistant", "user"]
    assert second[1]["content"][0] == {"type": "thinking", "thinking": "", "signature": "sig1"}
    assert second[0] == client.requests[0]["messages"][0]  # append-only history
    assert "[ABS_MAX]" in second[2]["content"] and "24 V" in second[2]["content"]
    assert p.s.guard["result"] == "passed after 1 re-ask"
    assert fb.calls == ["plan_validate"]  # the bad plan never reached the server
    assert (tmp_path / "out" / "plan.yaml").read_text(encoding="utf-8").count("voltage: 24") == 0


def test_second_violation_fails_closed(tmp_path: Path, basis: TestBasis, bench: BenchInfo) -> None:
    bad = _overvolted(snb_plan(basis, bench, 0.25)).model_dump_json()
    m, client = model(message(bad), message(bad))
    p = _pipeline(tmp_path, m, basis, bench)
    fb = FakeBench()
    with pytest.raises(Stop) as exc:
        anyio.run(p._plan, fb)
    assert exc.value.code == EXIT_STOPPED
    assert len(client.requests) == 2 and fb.calls == []  # nothing validated, nothing run
    assert p.s.spec is None


def test_echo_keeps_thinking_and_text_and_respects_fallback_boundary() -> None:
    blocks = [
        SimpleNamespace(type="thinking", thinking="", signature="a"),
        SimpleNamespace(type="text", text="partial"),
        SimpleNamespace(type="fallback"),
        SimpleNamespace(type="thinking", thinking="", signature="b"),
        SimpleNamespace(type="text", text="{}", parsed_output={}),
    ]
    assert llm.echo_content(blocks) == [
        {"type": "text", "text": "partial"},
        {"type": "thinking", "thinking": "", "signature": "b"},
        {"type": "text", "text": "{}"},
    ]
