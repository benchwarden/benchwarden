"""The model behind steps 1, 2 and 5, and the real Claude implementation.

Three calls, all through the Messages API with adaptive thinking, streaming, and the
server-side refusal fallback (`fallbacks: "default"`). The system prompt and the board documents
form a cached prefix shared by the three calls.

The answer format is the pydantic model's JSON Schema, given in the prompt. It is not sent as
structured outputs (`output_config.format`): the API compiles those schemas into a grammar, and
the many nullable fields of TestBasis and PlanSpec exceed its size limits ("The compiled grammar
is too large", first real-model run, 11 Dec 2026). Every answer is validated with pydantic; an
answer that does not validate gets one correction round with the validation errors. A refusal, a
truncated output or a second invalid answer raises ModelError (fail closed: nothing is planned or
run on a bad answer).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from benchwarden.board import prompts
from benchwarden.board.bench import BenchInfo
from benchwarden.board.documents import Document, as_prompt
from benchwarden.board.models import HypothesisSet, PlanSpec, TestBasis

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "high"
DEFAULT_ENV_FILE = Path(".env")  # in the working directory
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 64000
FORMAT_RETRIES = 1  # correction rounds for an answer that does not validate

T = TypeVar("T", bound=BaseModel)


class ModelError(Exception):
    """The model did not return a usable answer (refusal, truncation, invalid output, API)."""


class NoApiKey(ModelError):
    """No Anthropic API key was found."""


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


class Model(Protocol):
    """What the pipeline needs from a model. `label` is shown on the console and in the report."""

    usage: Usage

    @property
    def label(self) -> str: ...

    @property
    def fake(self) -> bool: ...

    def extract(self, docs: list[Document], bench: BenchInfo) -> TestBasis: ...

    def use_documents(self, docs: list[Document]) -> None:
        """Read `docs` for the plan and the hypotheses without extracting a test basis (a
        stored basis is reused)."""
        ...

    def plan(self, basis: TestBasis, bench: BenchInfo, limits: dict[str, str]) -> PlanSpec: ...

    def replan(self, problems: list[str]) -> PlanSpec: ...

    def hypotheses(self, failures: str) -> HypothesisSet: ...


# ------------------------------------------------------------------ API key
def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return values  # unreadable or undecodable: treated as no file
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def env_file() -> Path:
    return Path(os.environ.get("BENCHWARDEN_ENV_FILE", str(DEFAULT_ENV_FILE))).resolve()


def resolve_api_key() -> str | None:
    """`ANTHROPIC_API_KEY` from the environment, else from the .env file, else None (the SDK then
    resolves its own sources: ANTHROPIC_AUTH_TOKEN or an `ant auth login` profile)."""
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if key:
        return key
    key = _read_env_file(env_file()).get("ANTHROPIC_API_KEY", "").strip()
    return key or None


def no_api_key() -> NoApiKey:
    return NoApiKey(
        "No Anthropic credentials found. Set the ANTHROPIC_API_KEY environment variable, put "
        f"the line ANTHROPIC_API_KEY=sk-ant-... in {env_file()}, or sign in with `ant auth "
        "login`. To try the pipeline without a key, add --fake."
    )


def make_client(sdk: Any) -> Any:
    """An Anthropic client from the key BenchWarden found, or from the SDK's own credential
    sources. Raises NoApiKey when there is nothing to authenticate with."""
    key = resolve_api_key()
    if key is not None:
        return sdk.Anthropic(api_key=key, max_retries=3)
    client = sdk.Anthropic(max_retries=3)
    sources = (getattr(client, name, None) for name in ("api_key", "auth_token", "credentials"))
    if all(source is None for source in sources):
        raise no_api_key()
    return client


# ------------------------------------------------------------------ Claude
def _sdk() -> Any:
    """The Anthropic SDK, an optional dependency (`pip install "benchwarden[board]"`)."""
    try:
        import anthropic
    except ImportError:
        raise ModelError(
            "The Anthropic SDK is not installed. Install it with: "
            'pip install "benchwarden[board]". To try the pipeline without it, add --fake.'
        ) from None
    return anthropic


def answer_format(out: type[BaseModel]) -> str:
    """The instruction that asks for one JSON object of `out`, with its JSON Schema."""
    schema = json.dumps(out.model_json_schema(), separators=(",", ":"), ensure_ascii=False)
    return prompts.ANSWER_FORMAT.format(name=out.__name__, schema=schema)


def json_text(text: str) -> str:
    """The JSON object in an answer: a code fence or words around it are dropped."""
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if 0 <= start < end else text.strip()


def format_problems(exc: ValidationError, limit: int = 12) -> str:
    """The validation errors as lines for the correction round."""
    lines = []
    for err in exc.errors()[:limit]:
        where = ".".join(str(part) for part in err["loc"]) or "(the whole answer)"
        lines.append(f"- {where}: {err['msg']}")
    if exc.error_count() > limit:
        lines.append(f"- ... and {exc.error_count() - limit} more")
    return "\n".join(lines)


@dataclass
class ClaudeModel:
    """Claude through the Anthropic Python SDK. `client` is injectable for tests."""

    docs: list[Document]
    model: str = field(default_factory=lambda: os.environ.get("BENCHWARDEN_MODEL", DEFAULT_MODEL))
    effort: str = field(
        default_factory=lambda: os.environ.get("BENCHWARDEN_EFFORT", DEFAULT_EFFORT)
    )
    client: Any = None
    fake: bool = False
    usage: Usage = field(default_factory=Usage)
    on_event: Callable[[str], None] | None = None
    _plan_messages: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.client is None:
            self.client = make_client(_sdk())

    @property
    def label(self) -> str:
        return self.model

    def use_documents(self, docs: list[Document]) -> None:
        self.docs = docs

    # -------------------------------------------------------------- the three calls
    def extract(self, docs: list[Document], bench: BenchInfo) -> TestBasis:
        self.docs = docs
        task = prompts.EXTRACT.format(bench=bench.summary())
        messages: list[dict[str, Any]] = [{"role": "user", "content": task}]
        basis, _ = self._ask(messages, TestBasis, "extract the test basis")
        return basis

    def plan(self, basis: TestBasis, bench: BenchInfo, limits: dict[str, str]) -> PlanSpec:
        task = prompts.PLAN.format(
            basis=basis.model_dump_json(indent=1),
            bench=bench.summary(),
            **limits,
        )
        self._plan_messages = [{"role": "user", "content": task}]
        spec, content = self._ask(self._plan_messages, PlanSpec, "plan the validation")
        self._plan_messages.append({"role": "assistant", "content": content})
        return spec

    def replan(self, problems: list[str]) -> PlanSpec:
        """Re-ask once with the guard violations, continuing the planning conversation."""
        if not self._plan_messages:
            raise ModelError("replan called before plan.")
        text = prompts.REASK.format(problems="\n".join(f"- {p}" for p in problems))
        self._plan_messages.append({"role": "user", "content": text})
        spec, content = self._ask(self._plan_messages, PlanSpec, "re-plan after the guards")
        self._plan_messages.append({"role": "assistant", "content": content})
        return spec

    def hypotheses(self, failures: str) -> HypothesisSet:
        messages: list[dict[str, Any]] = [
            {"role": "user", "content": prompts.HYPOTHESES.format(failures=failures)}
        ]
        result, _ = self._ask(messages, HypothesisSet, "write failure hypotheses")
        return result

    # -------------------------------------------------------------- one request
    def _system(self) -> list[dict[str, Any]]:
        return [
            {"type": "text", "text": prompts.SYSTEM},
            {
                "type": "text",
                "text": as_prompt(self.docs),
                "cache_control": {"type": "ephemeral"},
            },
        ]

    def _ask(self, messages: list[dict[str, Any]], out: type[T], what: str) -> tuple[T, Any]:
        """Ask for one `out` object; returns it with the assistant content of the answer (to
        continue the conversation). The format instruction goes on the last user message. An
        answer that does not validate is appended with a correction request (the history stays
        append-only) and asked again, FORMAT_RETRIES times. Raises ModelError."""
        last = messages[-1]
        if isinstance(last.get("content"), str):
            last["content"] = f"{last['content']}\n\n{answer_format(out)}"
        for attempt in range(FORMAT_RETRIES + 1):
            message = self._request(messages, what)
            text = next(
                (b.text for b in message.content if getattr(b, "type", None) == "text"),
                None,
            )
            if text is None:
                raise ModelError(f"The model returned no text while trying to {what}.")
            try:
                parsed = out.model_validate_json(json_text(text))
            except ValidationError as exc:
                if attempt == FORMAT_RETRIES:
                    raise ModelError(
                        f"The model's answer does not match the {out.__name__} schema "
                        f"({exc.error_count()} errors; first: {exc.errors()[0]['msg']})."
                    ) from None
                problems = format_problems(exc)
                messages.append({"role": "assistant", "content": echo_content(message.content)})
                messages.append(
                    {
                        "role": "user",
                        "content": prompts.FIX_FORMAT.format(name=out.__name__, problems=problems),
                    }
                )
                if self.on_event:
                    self.on_event(f"{what}: answer did not match the schema, asking once more")
                continue
            if self.on_event:
                served = getattr(message, "model", self.model)
                self.on_event(f"{what}: served by {served}")
            return parsed, echo_content(message.content)
        raise AssertionError("unreachable")  # pragma: no cover

    def _request(self, messages: list[dict[str, Any]], what: str) -> Any:
        """One streamed request; the final message after the refusal and truncation checks."""
        import anthropic

        try:
            with self.client.beta.messages.stream(
                model=self.model,
                max_tokens=MAX_TOKENS,
                betas=[FALLBACK_BETA],
                fallbacks="default",
                thinking={"type": "adaptive"},
                output_config={"effort": self.effort},
                system=self._system(),
                messages=messages,
            ) as stream:
                message = stream.get_final_message()
        except anthropic.AuthenticationError:
            raise ModelError(
                f"The Anthropic API rejected the key while trying to {what}. Check "
                f"ANTHROPIC_API_KEY or {env_file()}."
            ) from None
        except anthropic.RateLimitError:
            raise ModelError(f"The Anthropic API is rate limited; could not {what}.") from None
        except anthropic.APIStatusError as exc:
            raise ModelError(
                f"The Anthropic API returned {exc.status_code} while trying to {what}: "
                f"{exc.message}"
            ) from None
        except anthropic.APIConnectionError:
            raise ModelError(f"The Anthropic API can't be reached; could not {what}.") from None
        self._count(message)
        stop = getattr(message, "stop_reason", None)
        if stop == "refusal":
            details = getattr(message, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            explanation = getattr(details, "explanation", None) if details else None
            raise ModelError(
                f"The model declined to {what} (refusal, category {category or 'none'})"
                + (f": {explanation}" if explanation else ".")
            )
        if stop == "max_tokens":
            raise ModelError(
                f"The model's answer was cut off at {MAX_TOKENS} tokens while trying to {what}."
            )
        return message

    def _count(self, message: Any) -> None:
        usage = getattr(message, "usage", None)
        self.usage.calls += 1
        if usage is None:
            return
        self.usage.input_tokens += int(getattr(usage, "input_tokens", 0) or 0)
        self.usage.output_tokens += int(getattr(usage, "output_tokens", 0) or 0)
        self.usage.cache_read_tokens += int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        self.usage.cache_write_tokens += int(getattr(usage, "cache_creation_input_tokens", 0) or 0)


def echo_content(content: Any) -> list[dict[str, Any]]:
    """An assistant turn to send back, unchanged in substance: text and thinking blocks as API
    params (SDK-only fields such as `parsed_output` dropped). After a mid-output fallback, only
    the text blocks before the last `fallback` block are kept, as the API asks; the `fallback`
    markers themselves are dropped (they are ignored audit markers)."""
    blocks = list(content or [])
    types = [getattr(b, "type", None) for b in blocks]
    boundary = max((i for i, t in enumerate(types) if t == "fallback"), default=-1)
    out: list[dict[str, Any]] = []
    for i, b in enumerate(blocks):
        kind = types[i]
        if kind == "text":
            out.append({"type": "text", "text": b.text})
        elif i > boundary and kind == "thinking":
            out.append({"type": "thinking", "thinking": b.thinking, "signature": b.signature})
        elif i > boundary and kind == "redacted_thinking":
            out.append({"type": "redacted_thinking", "data": b.data})
    return out


def dump(model: BaseModel) -> str:
    return json.dumps(model.model_dump(mode="json"), indent=2, ensure_ascii=False)
