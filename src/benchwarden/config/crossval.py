"""Cross-document validation (POLICY_SPEC §9, CFG-3): one function per rule, plus extra checks.

Rule 3 (relays declare `safe`) and the op restriction of rule 4 are enforced by the models
themselves (a missing `safe`, or an energizing op in `safe_state`, is a load error). Their
functions here cover the parts that need more than one document. Every function yields
`ConfigIssue`s located in the document they concern.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from benchwarden.config.bench import (
    SENSOR_NODE_TEST_POINTS,
    Bench,
    FileParam,
    FloatParam,
    IntParam,
    SafeCanStopAll,
    SafePsuOutput,
    SafeRelaySetSafe,
    ScpiPsuDevice,
    SimEcuDevice,
    SimFirmware,
    SimSensorNodeDevice,
    _DmmBase,
    _PsuBase,
    _RelayBase,
    param_problem,
)
from benchwarden.config.issues import ConfigError, ConfigIssue, SourceMap, YamlPath
from benchwarden.config.loader import (
    LoadedDocument,
    ProfileSet,
    load_file,
    load_profiles,
)
from benchwarden.config.ops import (
    BUILTIN_ACTION_PLACEHOLDERS,
    OPS,
    RESERVED_DEVICE_IDS,
    DeviceType,
)
from benchwarden.config.plan import (
    ActionRunStep,
    AssertStep,
    CanPeriodicStartStep,
    CanPeriodicStopStep,
    DmmMeasureStep,
    Placeholder,
    Plan,
    _Step,
)
from benchwarden.config.policy import (
    ActionRunRule,
    CanPeriodicStartRule,
    CanSendRule,
    Condition,
    DmmMeasureRule,
    Policy,
    PsuSetRule,
    RelaySetRule,
    _ChannelRule,
)
from benchwarden.config.profile import DeviceProfile
from benchwarden.config.types import CanIdRange

STANDARD_CAN_ID_MAX = 0x7FF
_WHOLE_PLACEHOLDER = re.compile(r"^\{([A-Za-z_][A-Za-z0-9_]*)\}$")


@dataclass
class Context:
    """The documents being cross-validated."""

    bench: LoadedDocument[Bench]
    policy: LoadedDocument[Policy] | None
    profiles: ProfileSet
    plans: list[LoadedDocument[Plan]] = field(default_factory=list)
    bench_dir: Path | None = None

    @property
    def b(self) -> Bench:
        return self.bench.model


def _suggest(word: str, options: Iterable[str]) -> str | None:
    match = difflib.get_close_matches(word, list(options), n=1, cutoff=0.6)
    return f"Did you mean '{match[0]}'?" if match else None


def _err(
    src: SourceMap, rule: int | str, path: YamlPath, message: str, hint: str | None = None
) -> ConfigIssue:
    return src.issue("error", message, path, hint=hint, rule=f"crossval.{rule}")


def _warn(
    src: SourceMap, rule: int | str, path: YamlPath, message: str, hint: str | None = None
) -> ConfigIssue:
    return src.issue("warning", message, path, hint=hint, rule=f"crossval.{rule}")


def _type_name(t: DeviceType | None) -> str:
    return "simulated world" if t is None else t.value


# ============================================================================ rule 1
def rule_01_policy_references(ctx: Context) -> Iterator[ConfigIssue]:
    """Policy references only existing devices, channels, relays and actions; no sim.ecu."""
    if ctx.policy is None:
        return
    src = ctx.policy.source
    bench = ctx.b
    for dev_id, dev_rules in ctx.policy.model.devices.items():
        base: YamlPath = ("devices", dev_id)
        rules = dev_rules.rules()
        if dev_id == "actions":
            for op in rules:
                if op != "action.run":
                    yield _err(
                        src,
                        1,
                        (*base, op),
                        f"The reserved 'actions' device only supports action.run, not {op}.",
                    )
            continue
        device = bench.devices.get(dev_id)
        if device is None:
            yield _err(
                src,
                1,
                base,
                f"Policy references device {dev_id!r}, which is not in the bench.",
                _suggest(dev_id, bench.devices) or "Add it to bench.yaml or remove the rule.",
            )
            continue
        if device.device_type is None:
            yield _err(
                src,
                1,
                base,
                f"{dev_id!r} is a simulated world device ({device.driver}) and cannot be "
                "referenced by policy.",
                "Write rules for the PSU, relay, CAN, serial and meter devices instead.",
            )
            continue
        for op, rule in rules.items():
            want = OPS[op].device_type
            if want is not device.device_type:
                yield _err(
                    src,
                    1,
                    (*base, op),
                    f"{op} applies to {_type_name(want)} devices, but {dev_id} is a "
                    f"{_type_name(device.device_type)} device.",
                )
                continue
            if (
                isinstance(rule, _ChannelRule)
                and rule.channels is not None
                and isinstance(device, _PsuBase)
            ):
                for i, ch in enumerate(rule.channels):
                    if ch not in device.channels:
                        yield _err(
                            src,
                            1,
                            (*base, op, "channels", i),
                            f"{dev_id} has no channel {ch!r}.",
                            _suggest(ch, device.channels),
                        )
            if (
                isinstance(rule, DmmMeasureRule)
                and rule.points is not None
                and isinstance(device, _DmmBase)
            ):
                for i, point in enumerate(rule.points):
                    if point not in device.points:
                        yield _err(
                            src,
                            1,
                            (*base, op, "points", i),
                            f"{dev_id} has no test point {point!r}.",
                            _suggest(point, device.points),
                        )
            if isinstance(rule, RelaySetRule) and isinstance(device, _RelayBase):
                if rule.relays is None:
                    if rule.allow:
                        yield _warn(
                            src,
                            1,
                            (*base, op),
                            "relay.set has no 'relays' map, so it allows no relay.",
                            "List the relays the agent may switch under 'relays'.",
                        )
                else:
                    for relay in rule.relays:
                        if relay not in device.relays:
                            yield _err(
                                src,
                                1,
                                (*base, op, "relays", relay),
                                f"{dev_id} has no relay {relay!r}.",
                                _suggest(relay, device.relays),
                            )
            if isinstance(rule, CanSendRule | CanPeriodicStartRule):
                yield from _check_can_ids(src, (*base, op), rule)
    # actions pseudo-device
    actions_rules = ctx.policy.model.devices.get("actions")
    run_rule = actions_rules.rule("action.run") if actions_rules else None
    if isinstance(run_rule, ActionRunRule):
        path: YamlPath = ("devices", "actions", "action.run")
        if run_rule.actions is None:
            if run_rule.allow:
                yield _warn(
                    src,
                    1,
                    path,
                    "action.run has no 'actions' map, so it allows no action.",
                    "List the declared actions under 'actions'.",
                )
        else:
            for name in run_rule.actions:
                if name not in bench.actions:
                    yield _err(
                        src,
                        1,
                        (*path, "actions", name),
                        f"Action {name!r} is not declared in bench.yaml.",
                        _suggest(name, bench.actions),
                    )


def _check_can_ids(
    src: SourceMap, path: YamlPath, rule: CanSendRule | CanPeriodicStartRule
) -> Iterator[ConfigIssue]:
    if rule.ids is None:
        if rule.allow:
            yield _warn(
                src,
                1,
                path,
                f"{rule.op} has no 'ids', so it allows no CAN id.",
                "List the allowed ids or ranges under 'ids'.",
            )
        return
    if not rule.extended:
        for i, entry in enumerate(rule.ids):
            top = entry.to if isinstance(entry, CanIdRange) else entry
            if top > STANDARD_CAN_ID_MAX:
                yield _err(
                    src,
                    1,
                    (*path, "ids", i),
                    f"CAN id {top:#x} needs extended (29-bit) ids, but extended is false.",
                    "Set extended: true or use ids up to 0x7FF.",
                )
    if isinstance(rule, CanSendRule):
        for i, pr in enumerate(rule.payload_rules):
            if not any(pr.id == e if isinstance(e, int) else pr.id in e for e in rule.ids):
                yield _warn(
                    src,
                    1,
                    (*path, "payload_rules", i, "id"),
                    f"payload rule id {pr.id:#x} is outside the allowed 'ids', so it never "
                    "matches.",
                )


# ============================================================================ rule 2
def rule_02_limits_within_ratings(ctx: Context) -> Iterator[ConfigIssue]:
    """Policy limits ≤ profile ratings (INV-9). min ≤ max and max_step > 0 are model checks."""
    if ctx.policy is None:
        return
    src = ctx.policy.source
    for dev_id, dev_rules in ctx.policy.model.devices.items():
        device = ctx.b.devices.get(dev_id)
        if not isinstance(device, _PsuBase):
            continue
        profile = ctx.profiles.get(device.profile)
        if profile is None:
            continue  # reported by rule 5
        rule = dev_rules.rule("psu.set")
        if not isinstance(rule, PsuSetRule):
            continue
        ratings = {
            "voltage": profile.ratings.voltage_max,
            "current_limit": profile.ratings.current_max,
        }
        units = {"voltage": "V", "current_limit": "A"}
        for param, rating in ratings.items():
            limit = rule.limits.get(param)
            path: YamlPath = ("devices", dev_id, "psu.set", "limits", param)
            if limit is None or limit.max is None:
                if rule.allow:  # default deny: every allowed psu.set is bounded (ADR-0022)
                    yield _err(
                        src,
                        2,
                        path,
                        f"psu.set on {dev_id} has no {param} max; an allowed psu.set needs one.",
                        f"Add limits.{param}.max for your DUT (at most the {profile.id} rating "
                        f"of {rating} {units[param]}).",
                    )
                continue
            if limit.max > rating:
                yield _err(
                    src,
                    2,
                    (*path, "max"),
                    f"{dev_id} {param} max {limit.max} {units[param]} is above the {profile.id} "
                    f"rating of {rating} {units[param]}.",
                    f"Lower the limit to at most {rating} {units[param]}, or use a profile for a "
                    "larger instrument.",
                )
            if limit.min is not None and limit.min < 0:
                yield _err(
                    src, 2, (*path, "min"), f"{param} min must not be negative; got {limit.min}."
                )
        yield from _protection_headroom(ctx, dev_id, device, profile, rule)


def _protection_headroom(
    ctx: Context, dev_id: str, device: _PsuBase, profile: DeviceProfile, rule: PsuSetRule
) -> Iterator[ConfigIssue]:
    """Warn when OVP/OCP (policy max + margin) would be programmed above the rating.

    Many instruments refuse protection levels above their range; the device would then be
    disabled at its first actuation (fail closed, ADR-0016). Better to say so at load time.
    """
    np = device.native_protection
    if np.mode != "required" or ctx.policy is None:
        return
    checks = (
        (
            "voltage",
            "OVP",
            np.ovp_margin_v,
            profile.ratings.voltage_max,
            "V",
            "ovp_margin_v",
            profile.native_protection.ovp,
        ),
        (
            "current_limit",
            "OCP",
            np.ocp_margin_a,
            profile.ratings.current_max,
            "A",
            "ocp_margin_a",
            profile.native_protection.ocp,
        ),
    )
    for param, name, margin, rating, unit, margin_key, capable in checks:
        limit = rule.limits.get(param)
        top = limit.max if limit is not None and limit.max is not None else rating
        if not capable or top > rating or top + margin <= rating + 1e-9:
            continue  # (a max above the rating is already an error)
        yield _warn(
            ctx.policy.source,
            2,
            ("devices", dev_id, "psu.set", "limits", param),
            f"{dev_id} {name} would be programmed to {top + margin:g} {unit} ({param} max "
            f"{top:g} + {margin_key} {margin:g}), above the {profile.id} rating of "
            f"{rating:g} {unit}; the instrument may refuse it and {dev_id} would be disabled.",
            f"Lower {param} max or {margin_key} so their sum stays within the rating.",
        )


# ============================================================================ rule 3
def rule_03_relays_declare_safe(ctx: Context) -> Iterator[ConfigIssue]:
    """Every relay declares `safe: open|closed`. Enforced by the Bench model (required field)."""
    return iter(())


# ============================================================================ rule 4
def rule_04_safe_state(ctx: Context) -> Iterator[ConfigIssue]:
    """safe_state references existing devices of the right type and covers every PSU channel and
    relay device (warning if not). The op restriction itself is a model check (INV-8)."""
    src = ctx.bench.source
    bench = ctx.b
    covered_channels: set[tuple[str, str]] = set()
    covered_relays: dict[str, set[str] | None] = {}
    has_cancel = False
    for i, step in enumerate(bench.safe_state.steps):
        path: YamlPath = ("safe_state", "steps", i)
        device_id = getattr(step, "device", None)
        if device_id is not None:
            device = bench.devices.get(device_id)
            want = OPS[step.op].device_type
            if device is None:
                yield _err(
                    src,
                    4,
                    (*path, "device"),
                    f"safe_state references unknown device {device_id!r}.",
                    _suggest(device_id, bench.devices),
                )
                continue
            if device.device_type is not want:
                yield _err(
                    src,
                    4,
                    (*path, "device"),
                    f"{step.op} needs a {_type_name(want)} device, but {device_id} is "
                    f"{_type_name(device.device_type)}.",
                )
                continue
        if isinstance(step, SafePsuOutput) and isinstance(
            device := bench.devices[step.device], _PsuBase
        ):
            if step.channel not in device.channels:
                yield _err(
                    src, 4, (*path, "channel"), f"{step.device} has no channel {step.channel!r}."
                )
            covered_channels.add((step.device, step.channel))
        elif isinstance(step, SafeRelaySetSafe) and isinstance(
            rdev := bench.devices[step.device], _RelayBase
        ):
            relay = step.params.relay
            if relay is None:
                covered_relays[step.device] = None
            elif relay not in rdev.relays:
                yield _err(
                    src, 4, (*path, "params", "relay"), f"{step.device} has no relay {relay!r}."
                )
            else:
                current = covered_relays.setdefault(step.device, set())
                if current is not None:
                    current.add(relay)
        elif isinstance(step, SafeCanStopAll):
            pass
        elif step.op == "action.cancel_all":
            has_cancel = True
    for dev_id, device in bench.devices.items():
        if isinstance(device, _PsuBase):
            for ch in device.channels:
                if (dev_id, ch) not in covered_channels:
                    yield _warn(
                        src,
                        4,
                        ("safe_state", "steps"),
                        f"safe_state does not switch off {dev_id}.{ch}.",
                        f"Add {{op: psu.output, device: {dev_id}, channel: {ch}, "
                        "params: {enabled: false}}.",
                    )
        if isinstance(device, _RelayBase):
            covered = covered_relays.get(dev_id, set())
            missing = [] if covered is None else [r for r in device.relays if r not in covered]
            if missing:
                yield _warn(
                    src,
                    4,
                    ("safe_state", "steps"),
                    f"safe_state does not return {dev_id} relays {', '.join(missing)} to their "
                    "safe position.",
                    f"Add {{op: relay.set_safe, device: {dev_id}}}.",
                )
    if bench.actions and not has_cancel:
        yield _warn(
            src,
            4,
            ("safe_state", "steps"),
            "safe_state does not cancel running actions.",
            "Add {op: action.cancel_all}.",
        )


# ============================================================================ rule 5
def rule_05_native_protection(ctx: Context) -> Iterator[ConfigIssue]:
    """PSU profiles exist; `native_protection.mode: required` needs profile `ovp: true`;
    scpi.psu needs SCPI templates; bench channels exist in the profile."""
    src = ctx.bench.source
    for dev_id, device in ctx.b.devices.items():
        if not isinstance(device, _PsuBase):
            continue
        base: YamlPath = ("devices", dev_id)
        profile: DeviceProfile | None = ctx.profiles.get(device.profile)
        if profile is None:
            yield _err(
                src,
                5,
                (*base, "profile"),
                f"Unknown device profile {device.profile!r}.",
                _suggest(device.profile, ctx.profiles.profiles)
                or "Add it under profiles/ in the bench project.",
            )
            continue
        if device.native_protection.mode == "required" and not profile.native_protection.ovp:
            yield _err(
                src,
                5,
                (*base, "native_protection", "mode"),
                f"native_protection is required, but profile {profile.id} cannot program OVP.",
                "Use a profile with ovp: true, or set mode: unsupported (actuation then runs "
                "without a hardware backstop).",
            )
        if device.native_protection.mode == "unsupported":
            yield _warn(
                src,
                5,
                (*base, "native_protection", "mode"),
                f"{dev_id} runs without instrument-native OVP/OCP; limits are enforced in software "
                "only.",
            )
        if isinstance(device, ScpiPsuDevice) and profile.scpi is None:
            yield _err(
                src,
                5,
                (*base, "profile"),
                f"Profile {profile.id} has no SCPI templates, so it cannot be used with scpi.psu.",
            )
        for ch in device.channels:
            if ch not in profile.channels:
                yield _err(
                    src,
                    5,
                    (*base, "channels", ch),
                    f"Profile {profile.id} has no channel {ch!r} (it has "
                    f"{', '.join(profile.channels)}).",
                )


# ============================================================================ rule 6
def rule_06_principals(ctx: Context) -> Iterator[ConfigIssue]:
    """Agent principals cannot be admin; at least one human admin should exist (warning)."""
    if ctx.policy is None:
        return
    src = ctx.policy.source
    principals = ctx.policy.model.principals
    for name, p in principals.items():
        if p.kind == "agent" and p.role == "admin":
            yield _err(
                src,
                6,
                ("principals", name, "role"),
                f"Agent principal {name!r} cannot have the admin role.",
                "Agents may be observer or operator; approvals and resets are for humans only.",
            )
    if not any(p.kind == "human" and p.role == "admin" for p in principals.values()):
        yield _warn(
            src,
            6,
            ("principals",),
            "There is no human admin principal, so nobody can approve, reset or change the mode.",
            "Add one, e.g. lab-admin: {kind: human, role: admin}.",
        )


# ============================================================================ rule 7
_PSU_KEYS = {
    "output": "bool",
    "voltage": "number",
    "current_limit": "number",
    "voltage_meas": "number",
    "current_meas": "number",
}


def state_key_type(bench: Bench, key: str) -> str | None:
    """Type of a bench state key (POLICY_SPEC §5): bool, number, relay, int; None if unknown."""
    parts = key.split(".")
    if key == "bench.energized":
        return "bool"
    if key in ("actions.running", "actions.energizing"):
        return "int"
    if len(parts) == 2:
        device = bench.devices.get(parts[0])
        if isinstance(device, _RelayBase) and parts[1] in device.relays:
            return "relay"
        if (
            device is not None
            and device.device_type is DeviceType.CAN
            and parts[1] == "periodic_tasks"
        ):
            return "int"
    if len(parts) == 3:
        device = bench.devices.get(parts[0])
        if isinstance(device, _PsuBase) and parts[1] in device.channels and parts[2] in _PSU_KEYS:
            return _PSU_KEYS[parts[2]]
    return None


def _value_ok(kind: str, op: str, value: Any) -> bool:
    values = value if op == "in" else [value]
    if op in ("lt", "le", "gt", "ge") and kind not in ("number", "int"):
        return False
    for v in values:
        if kind == "bool" and not isinstance(v, bool):
            return False
        if kind == "relay" and v not in ("open", "closed"):
            return False
        if kind in ("number", "int") and (isinstance(v, bool) or not isinstance(v, int | float)):
            return False
    return True


def rule_07_interlocks(ctx: Context) -> Iterator[ConfigIssue]:
    """Interlock state keys exist for this bench and comparison values match the key type."""
    if ctx.policy is None:
        return
    src = ctx.policy.source
    for i, interlock in enumerate(ctx.policy.model.interlocks):
        groups: list[tuple[YamlPath, list[Condition]]] = []
        if interlock.forbid is not None:
            groups.append((("interlocks", i, "forbid", "all"), interlock.forbid.all_))
        if interlock.require is not None:
            groups.append((("interlocks", i, "require", "when"), interlock.require.when))
            groups.append((("interlocks", i, "require", "then"), interlock.require.then))
        for base, conditions in groups:
            for j, cond in enumerate(conditions):
                kind = state_key_type(ctx.b, cond.state)
                if kind is None:
                    yield _err(
                        src,
                        7,
                        (*base, j, "state"),
                        f"Interlock {interlock.id} uses unknown state key {cond.state!r}.",
                        "Keys look like psu1.ch1.output, relays.K1, can0.periodic_tasks, "
                        "actions.running, actions.energizing or bench.energized.",
                    )
                    continue
                op, value = cond.comparison
                if not _value_ok(kind, op, value):
                    expected = {
                        "bool": "true or false",
                        "relay": "'open' or 'closed'",
                        "number": "a number",
                        "int": "a whole number",
                    }[kind]
                    yield _err(
                        src,
                        7,
                        (*base, j, op),
                        f"{cond.state} is {expected}; {op} {value!r} does not match that type.",
                        "Use lt/le/gt/ge only with numeric keys."
                        if op in ("lt", "le", "gt", "ge")
                        else None,
                    )


# ============================================================================ rule 8
def rule_08_windows(ctx: Context) -> Iterator[ConfigIssue]:
    """Window names referenced in runs.windows and op rules exist."""
    if ctx.policy is None:
        return
    src = ctx.policy.source
    policy = ctx.policy.model
    known = policy.time_windows.windows
    for i, name in enumerate(policy.runs.windows):
        if name not in known:
            yield _err(
                src,
                8,
                ("runs", "windows", i),
                f"Unknown time window {name!r}.",
                _suggest(name, known) or "Define it under time_windows.windows.",
            )
    for dev_id, dev_rules in policy.devices.items():
        for op, rule in dev_rules.rules().items():
            for i, name in enumerate(rule.windows):
                if name not in known:
                    yield _err(
                        src,
                        8,
                        ("devices", dev_id, op, "windows", i),
                        f"Unknown time window {name!r}.",
                        _suggest(name, known),
                    )


# ============================================================================ rule 9
BATCH_SUFFIXES = (".bat", ".cmd")  # run through cmd.exe on Windows: never as actions (ADR-0022)


def rule_09_actions(ctx: Context) -> Iterator[ConfigIssue]:
    """Action argv placeholders are declared params or built-ins, as whole elements only;
    `allowed_executables` non-empty and contains argv[0]."""
    src = ctx.bench.source
    for name, action in ctx.b.actions.items():
        base: YamlPath = ("actions", name)
        declared = set(action.params) | BUILTIN_ACTION_PLACEHOLDERS
        used: set[str] = set()
        for i, element in enumerate(action.argv):
            if "{" not in element and "}" not in element:
                continue
            match = _WHOLE_PLACEHOLDER.match(element)
            if match is None:
                yield _err(
                    src,
                    9,
                    (*base, "argv", i),
                    f"argv element {element!r} mixes text and a placeholder; placeholders must be "
                    "whole elements.",
                    'Split it into separate elements, e.g. ["--image", "{image}"].',
                )
                continue
            var = match.group(1)
            used.add(var)
            if var not in declared:
                yield _err(
                    src,
                    9,
                    (*base, "argv", i),
                    "argv placeholder {{{var}}} is neither a declared param nor a built-in "
                    f"({', '.join(sorted(BUILTIN_ACTION_PLACEHOLDERS))}).",
                    _suggest(var, declared),
                )
        if not action.allowed_executables:
            yield _err(
                src,
                9,
                (*base, "allowed_executables"),
                "allowed_executables must not be empty.",
                f'Add the executable of argv[0], e.g. allowed_executables: ["{action.argv[0]}"].',
            )
        elif action.argv[0] not in action.allowed_executables:
            yield _err(
                src,
                9,
                (*base, "argv", 0),
                f"argv[0] {action.argv[0]!r} is not listed in allowed_executables.",
            )
        for i, exe in enumerate(action.allowed_executables):
            if exe.lower().endswith(BATCH_SUFFIXES):
                yield _err(
                    src,
                    9,
                    (*base, "allowed_executables", i),
                    f"{exe!r} is a Windows batch file; cmd.exe would parse its parameters as "
                    "shell syntax (INV-11).",
                    "Call the tool's own executable, or a Python script through the "
                    "interpreter, instead of a .bat/.cmd wrapper.",
                )
        for param, spec in action.params.items():
            if param not in used:
                yield _warn(
                    src,
                    9,
                    (*base, "params", param),
                    f"Param {param!r} is declared but not used in argv.",
                )
            elif isinstance(spec, IntParam | FloatParam) and (spec.min is None or spec.min < 0):
                # A placeholder is a whole argv element, so "-5" lands there on its own and
                # the called tool may parse it as an option.
                yield _warn(
                    src,
                    9,
                    (*base, "params", param),
                    f"Param {param!r} allows negative numbers, which become their own argv "
                    "element and can be read as a command-line option.",
                    "Set min: 0, or call a wrapper script that passes the value safely "
                    "(for example as --name=value).",
                )
        if ctx.bench_dir is not None:
            for pname, p in action.params.items():
                if isinstance(p, FileParam):
                    for j, d in enumerate(p.allowed_dirs):
                        if not (ctx.bench_dir / d).is_dir():
                            yield _warn(
                                src,
                                9,
                                (*base, "params", pname, "allowed_dirs", j),
                                f"Allowed directory {d!r} does not exist in the bench project.",
                            )


# ============================================================================ rule 10
@dataclass
class _Scope:
    path: YamlPath
    steps: list[tuple[YamlPath, _Step]]
    matrix: set[str]


def _plan_scopes(plan: Plan) -> list[_Scope]:
    scopes = [_Scope(("setup",), [(("setup", i), s) for i, s in enumerate(plan.setup)], set())]
    for ci, case in enumerate(plan.cases):
        steps: list[tuple[YamlPath, _Step]] = [
            (("cases", ci, "steps", i), s) for i, s in enumerate(case.steps)
        ]
        if case.on_failure is not None:
            steps += [
                (("cases", ci, "on_failure", "recover", i), s)
                for i, s in enumerate(case.on_failure.recover)
            ]
        scopes.append(_Scope(("cases", ci), steps, set(case.matrix)))
    scopes.append(
        _Scope(("teardown",), [(("teardown", i), s) for i, s in enumerate(plan.teardown)], set())
    )
    return scopes


def _placeholders(model: BaseModel, path: YamlPath) -> Iterator[tuple[YamlPath, str]]:
    for name, info in type(model).model_fields.items():
        value = getattr(model, name)
        key = info.alias or name
        if isinstance(value, Placeholder):
            yield (*path, key), value.var
        elif isinstance(value, dict):
            for k, v in value.items():
                if isinstance(v, str) and (m := _WHOLE_PLACEHOLDER.match(v)):
                    yield (*path, key, k), m.group(1)


def _check_action_args(
    src: SourceMap, path: YamlPath, step: ActionRunStep, ctx: Context
) -> Iterator[ConfigIssue]:
    args = step.action_run
    action = ctx.b.actions.get(args.name)
    if action is None:
        yield _err(
            src,
            10,
            (*path, "name"),
            f"Action {args.name!r} is not declared in bench.yaml.",
            _suggest(args.name, ctx.b.actions),
        )
        return
    for pname, declared in action.params.items():
        if declared.required and pname not in args.params:
            yield _err(src, 10, (*path, "params"), f"Action {args.name} needs param {pname!r}.")
    for pname, value in args.params.items():
        ppath = (*path, "params", pname)
        spec = action.params.get(pname)
        if spec is None:
            yield _err(
                src,
                10,
                ppath,
                f"Action {args.name} has no param {pname!r}.",
                _suggest(pname, action.params),
            )
            continue
        if isinstance(value, str) and _WHOLE_PLACEHOLDER.match(value):
            continue  # checked as a placeholder
        problem = _param_problem(spec, value, ctx.bench_dir)
        if problem:
            yield _err(src, 10, ppath, problem)


def _param_problem(spec: Any, value: Any, bench_dir: Path | None) -> str | None:
    problem = param_problem(spec, value)
    if (
        problem is None
        and isinstance(spec, FileParam)
        and spec.must_exist
        and bench_dir is not None
        and not (bench_dir / value).is_file()
    ):
        return f"{value!r} does not exist in the bench project."
    return problem


def _check_step_device(
    src: SourceMap, path: YamlPath, step: _Step, ctx: Context
) -> Iterator[ConfigIssue]:
    args = step.args
    op_key = step.op
    device_id = getattr(args, "device", None)
    if device_id is None:
        return
    want = OPS[op_key].device_type
    device = ctx.b.devices.get(device_id)
    if device is None:
        yield _err(
            src,
            10,
            (*path, op_key, "device"),
            f"Unknown device {device_id!r}.",
            _suggest(device_id, ctx.b.devices),
        )
        return
    if device.device_type is not want:
        yield _err(
            src,
            10,
            (*path, op_key, "device"),
            f"{op_key} needs a {_type_name(want)} device, but {device_id} is "
            f"{_type_name(device.device_type)}.",
        )
        return
    channel = getattr(args, "channel", None)
    if channel is not None and isinstance(device, _PsuBase) and channel not in device.channels:
        yield _err(
            src,
            10,
            (*path, op_key, "channel"),
            f"{device_id} has no channel {channel!r}.",
            _suggest(channel, device.channels),
        )
    point = getattr(args, "point", None)
    if point is not None and isinstance(device, _DmmBase) and point not in device.points:
        yield _err(
            src,
            10,
            (*path, op_key, "point"),
            f"{device_id} has no test point {point!r}.",
            _suggest(point, device.points),
        )
    relay = getattr(args, "relay", None)
    if relay is not None and isinstance(device, _RelayBase) and relay not in device.relays:
        yield _err(
            src,
            10,
            (*path, op_key, "relay"),
            f"{device_id} has no relay {relay!r}.",
            _suggest(relay, device.relays),
        )


def _check_plan(ctx: Context, doc: LoadedDocument[Plan]) -> Iterator[ConfigIssue]:
    src = doc.source
    plan = doc.model
    for scope in _plan_scopes(plan):
        saved: dict[str, str] = {}  # save_as → op
        step_ids: set[str] = set()
        periodic_ids: set[str] = set()
        used_vars: set[str] = set()
        for path, step in scope.steps:
            yield from _check_step_device(src, path, step, ctx)
            if isinstance(step, ActionRunStep):
                yield from _check_action_args(src, (*path, "action.run"), step, ctx)
            for ph_path, var in _placeholders(step.args, (*path, step.op)):
                used_vars.add(var)
                if var not in scope.matrix:
                    where = (
                        "this case's matrix"
                        if scope.matrix
                        else "a matrix (setup and teardown have none)"
                    )
                    yield _err(
                        src,
                        10,
                        ph_path,
                        f"Placeholder {{{var}}} is not a variable of {where}.",
                        _suggest(var, scope.matrix) or "Declare it under the case's matrix.",
                    )
            if step.id is not None:
                if step.id in step_ids:
                    yield _err(
                        src, 10, (*path, "id"), f"Step id {step.id!r} is used twice in this scope."
                    )
                step_ids.add(step.id)
            if (
                isinstance(step, CanPeriodicStopStep)
                and step.can_periodic_stop.task_id not in periodic_ids
            ):
                yield _err(
                    src,
                    10,
                    (*path, step.op, "task_id"),
                    f"task_id {step.can_periodic_stop.task_id!r} is not the id of an earlier "
                    "can.periodic_start step.",
                )
            if isinstance(step, CanPeriodicStartStep) and step.id is not None:
                periodic_ids.add(step.id)
            if isinstance(step, AssertStep):
                prefix, _, fld = step.assert_.var.partition(".")
                if prefix not in saved:
                    yield _err(
                        src,
                        10,
                        (*path, "assert", "var"),
                        f"assert uses {prefix!r}, which no earlier step in this scope saved.",
                        _suggest(prefix, saved) or "Add save_as to the step that measures it.",
                    )
                elif fld not in OPS[saved[prefix]].save_fields:
                    yield _err(
                        src,
                        10,
                        (*path, "assert", "var"),
                        f"{saved[prefix]} saves {', '.join(OPS[saved[prefix]].save_fields)}, not "
                        f"{fld!r}.",
                    )
            save_as = getattr(step.args, "save_as", None)
            save_key: YamlPath = (step.op, "save_as")
            if isinstance(step, DmmMeasureStep):  # saves under its id unless save_as is given
                save_as = step.saved_as
                save_key = (step.op, "save_as") if step.dmm_measure.save_as else ("id",)
            if save_as is not None:
                if save_as in saved:
                    yield _err(
                        src,
                        10,
                        (*path, *save_key),
                        f"save_as {save_as!r} is used twice in this scope.",
                    )
                saved[save_as] = step.op
        for var in sorted(scope.matrix - used_vars):
            yield _warn(
                src, 10, (*scope.path, "matrix", var), f"Matrix variable {var!r} is never used."
            )
    # captures
    for i, can in enumerate(plan.capture.can):
        dev = ctx.b.devices.get(can)
        if dev is None or dev.device_type is not DeviceType.CAN:
            yield _err(
                src, 10, ("capture", "can", i), f"{can!r} is not a CAN device of this bench."
            )
    for i, cap in enumerate(plan.capture.psu):
        dev = ctx.b.devices.get(cap.device)
        if not isinstance(dev, _PsuBase):
            yield _err(
                src,
                10,
                ("capture", "psu", i, "device"),
                f"{cap.device!r} is not a PSU of this bench.",
            )
        elif cap.channel not in dev.channels:
            yield _err(
                src,
                10,
                ("capture", "psu", i, "channel"),
                f"{cap.device} has no channel {cap.channel!r}.",
            )
    # policy-dependent checks
    if ctx.policy is not None:
        policy = ctx.policy.model
        if plan.deadline is not None and plan.deadline > policy.runs.max_duration:
            yield _err(
                src,
                10,
                ("deadline",),
                f"deadline {plan.deadline} is longer than the policy's runs.max_duration of "
                f"{policy.runs.max_duration}.",
            )
        if plan.case_instance_count > policy.limits.max_cases:
            yield _err(
                src,
                10,
                ("cases",),
                f"The plan expands to {plan.case_instance_count} case instances; the policy allows "
                f"{policy.limits.max_cases}.",
            )
        if (
            plan.on_infrastructure_error == "continue"
            and policy.runs.on_infrastructure_error == "abort"
        ):
            yield _warn(
                src,
                10,
                ("on_infrastructure_error",),
                "on_infrastructure_error: continue is ignored because the policy is stricter "
                "(abort).",
            )


def rule_10_plans(ctx: Context) -> Iterator[ConfigIssue]:
    """Plans reference existing ops/devices; placeholders, save_as, asserts, actions are valid."""
    for doc in ctx.plans:
        yield from _check_plan(ctx, doc)


# ============================================================================ extras
def _reports_identity(ctx: Context, device: object) -> bool:
    """Whether the device's driver can answer an identity query (ARCHITECTURE §8.5)."""
    if not isinstance(device, _PsuBase):
        return False
    profile = ctx.profiles.get(device.profile)
    return profile is None or profile.identity is not None  # a missing profile is rule 5's


def extra_bench_references(ctx: Context) -> Iterator[ConfigIssue]:
    """Reserved ids, connection endpoints, sim.ecu references, identity pins and dbc files.

    ADR-0013; the identity-pin check is ADR-0016.
    """
    src = ctx.bench.source
    bench = ctx.b
    for dev_id in bench.devices:
        if dev_id in RESERVED_DEVICE_IDS:
            yield _err(
                src,
                "bench",
                ("devices", dev_id),
                f"Device id {dev_id!r} is reserved.",
                "Pick another id; 'actions', 'bench' and 'dut' have special meanings.",
            )
    endpoints = {"dut", *bench.devices}
    for dev_id, device in bench.devices.items():
        if isinstance(device, _PsuBase):
            endpoints |= {f"{dev_id}.{ch}" for ch in device.channels}
        if isinstance(device, _RelayBase):
            endpoints |= {f"{dev_id}.{r}" for r in device.relays}
        if isinstance(device, _DmmBase):
            endpoints |= {f"{dev_id}.{p}" for p in device.points}
    for i, conn in enumerate(bench.connections):
        for end, key in ((conn.from_, "from"), (conn.to, "to")):
            if end not in endpoints:
                yield _err(
                    src,
                    "bench",
                    ("connections", i, key),
                    f"Unknown connection endpoint {end!r}.",
                    _suggest(end, endpoints)
                    or "Use a device, device.channel, device.relay or dut.",
                )
    for dev_id, device in bench.devices.items():
        if isinstance(device, SimEcuDevice):
            sim = device.sim
            base: YamlPath = ("devices", dev_id, "sim")
            refs: list[tuple[str, YamlPath, DeviceType]] = [
                (sim.can, (*base, "can"), DeviceType.CAN),
                (sim.power.psu, (*base, "power", "psu"), DeviceType.PSU),
            ]
            if sim.serial is not None:
                refs.append((sim.serial, (*base, "serial"), DeviceType.SERIAL))
            for ref, path, want in refs:
                target = bench.devices.get(ref)
                if target is None or target.device_type is not want:
                    yield _err(
                        src, "bench", path, f"{ref!r} is not a {want.value} device of this bench."
                    )
            psu = bench.devices.get(sim.power.psu)
            if isinstance(psu, _PsuBase) and sim.power.channel not in psu.channels:
                yield _err(
                    src,
                    "bench",
                    (*base, "power", "channel"),
                    f"{sim.power.psu} has no channel {sim.power.channel!r}.",
                )
            rdev, _, relay = sim.power.relay.partition(".")
            target = bench.devices.get(rdev)
            if not isinstance(target, _RelayBase) or relay not in target.relays:
                yield _err(
                    src,
                    "bench",
                    (*base, "power", "relay"),
                    f"{sim.power.relay!r} is not a relay of this bench.",
                )
        if isinstance(device, SimSensorNodeDevice):
            yield from _check_sensor_node(src, dev_id, device, bench)
        if getattr(device, "expect_identity", None) is not None and not _reports_identity(
            ctx, device
        ):
            yield _err(
                src,
                "bench",
                ("devices", dev_id, "expect_identity"),
                f"{dev_id} sets expect_identity, but the {device.driver} driver cannot report "
                "an identity.",
                "Remove expect_identity; only sim.psu and scpi.psu (with an identity query in "
                "the profile) report one (ADR-0016).",
            )
        dbc = getattr(device, "dbc", None)
        if dbc is not None and ctx.bench_dir is not None and not (ctx.bench_dir / dbc).is_file():
            yield _err(
                src, "bench", ("devices", dev_id, "dbc"), f"DBC file {dbc!r} does not exist."
            )


def _check_sensor_node(
    src: SourceMap, dev_id: str, device: SimSensorNodeDevice, bench: Bench
) -> Iterator[ConfigIssue]:
    """A sim.sensor_node is wired to an existing PSU channel, relay, serial port and meter."""
    sim = device.sim
    base: YamlPath = ("devices", dev_id, "sim")
    refs: list[tuple[str, YamlPath, DeviceType]] = [
        (sim.power.psu, (*base, "power", "psu"), DeviceType.PSU)
    ]
    if sim.serial is not None:
        refs.append((sim.serial, (*base, "serial"), DeviceType.SERIAL))
    if sim.dmm is not None:
        refs.append((sim.dmm, (*base, "dmm"), DeviceType.DMM))
    for ref, path, want in refs:
        target = bench.devices.get(ref)
        if target is None or target.device_type is not want:
            yield _err(src, "bench", path, f"{ref!r} is not a {want.value} device of this bench.")
    psu = bench.devices.get(sim.power.psu)
    if isinstance(psu, _PsuBase) and sim.power.channel not in psu.channels:
        yield _err(
            src,
            "bench",
            (*base, "power", "channel"),
            f"{sim.power.psu} has no channel {sim.power.channel!r}.",
        )
    if sim.power.relay is not None:
        rdev, _, relay = sim.power.relay.partition(".")
        target = bench.devices.get(rdev)
        if not isinstance(target, _RelayBase) or relay not in target.relays:
            yield _err(
                src,
                "bench",
                (*base, "power", "relay"),
                f"{sim.power.relay!r} is not a relay of this bench.",
            )
    meter = bench.devices.get(sim.dmm) if sim.dmm is not None else None
    if isinstance(meter, _DmmBase):
        for point in meter.points:
            if point not in SENSOR_NODE_TEST_POINTS:
                yield _warn(
                    src,
                    "bench",
                    ("devices", sim.dmm or "", "points", point),
                    f"The simulated board {dev_id} has no test point {point!r}, so reading it "
                    "fails.",
                    f"The board offers {', '.join(SENSOR_NODE_TEST_POINTS)}.",
                )
    if sim.firmware is not None:
        yield from _check_firmware(src, dev_id, sim.firmware)


# Chips each emulator can run (ADR-0029): Espressif's QEMU fork and esp-emu, per their docs.
EMULATOR_CHIPS: dict[str, tuple[str, ...]] = {
    "qemu": ("esp32", "esp32s3", "esp32c3"),
    "esp-emu": ("esp32c3", "esp32c5", "esp32c6", "esp32h2", "esp32p4", "esp32s3"),
}


def _check_firmware(src: SourceMap, dev_id: str, fw: SimFirmware) -> Iterator[ConfigIssue]:
    """The emulated firmware's image exists next to the bench file and the chip is one the
    emulator runs. The executable is checked by `benchwarden doctor` (it depends on the host)."""
    base: YamlPath = ("devices", dev_id, "sim", "firmware")
    bench_dir = Path(src.file).resolve().parent if src.file else Path.cwd()
    image = bench_dir / fw.image
    if not image.is_file():
        yield _err(
            src,
            "bench",
            (*base, "image"),
            f"firmware image {fw.image!r} was not found (looked for {image}).",
        )
    elif not fw.image.endswith((".bin", ".bin.gz")):
        yield _warn(
            src,
            "bench",
            (*base, "image"),
            f"firmware image {fw.image!r} is not a .bin or .bin.gz flash image.",
            "Build it with ESP-IDF: idf.py build, then esptool merge_bin (docs/EMULATION.md).",
        )
    chips = EMULATOR_CHIPS[fw.emulator]
    if fw.chip not in chips:
        yield _warn(
            src,
            "bench",
            (*base, "chip"),
            f"{fw.emulator} is not known to emulate {fw.chip!r}.",
            f"Known chips: {', '.join(chips)}. A custom argv may still work.",
        )


RULES: tuple[Callable[[Context], Iterator[ConfigIssue]], ...] = (
    rule_01_policy_references,
    rule_02_limits_within_ratings,
    rule_03_relays_declare_safe,
    rule_04_safe_state,
    rule_05_native_protection,
    rule_06_principals,
    rule_07_interlocks,
    rule_08_windows,
    rule_09_actions,
    rule_10_plans,
    extra_bench_references,
)


def cross_validate(ctx: Context) -> list[ConfigIssue]:
    """Run every cross-validation rule. Reads files only to check existence under bench_dir."""
    issues: list[ConfigIssue] = list(ctx.profiles.issues)
    for rule in RULES:
        issues.extend(rule(ctx))
    return issues


# ============================================================================ files
@dataclass
class ValidationReport:
    """Outcome of validating a bench project (`benchwarden validate`)."""

    bench: LoadedDocument[Bench] | None = None
    policy: LoadedDocument[Policy] | None = None
    plans: list[LoadedDocument[Plan]] = field(default_factory=list)
    issues: list[ConfigIssue] = field(default_factory=list)

    @property
    def errors(self) -> list[ConfigIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> list[ConfigIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def documents(self) -> list[LoadedDocument[Any]]:
        docs: list[LoadedDocument[Any]] = [d for d in (self.bench, self.policy) if d is not None]
        return [*docs, *self.plans]


def validate_files(
    bench_path: Path,
    policy_path: Path | None,
    plan_paths: Iterable[Path] = (),
) -> ValidationReport:
    """Load and cross-validate a bench project. Config problems are returned as issues."""
    report = ValidationReport()

    def _load(path: Path, model: type[Any]) -> LoadedDocument[Any] | None:
        try:
            doc: LoadedDocument[Any] = load_file(path, model)
        except ConfigError as exc:
            report.issues.extend(exc.issues)
            return None
        report.issues.extend(doc.warnings)
        return doc

    report.bench = _load(bench_path, Bench)
    report.policy = _load(policy_path, Policy) if policy_path is not None else None
    for p in plan_paths:
        doc = _load(p, Plan)
        if doc is not None:
            report.plans.append(doc)
    if report.bench is None:
        return report
    bench_dir = bench_path.resolve().parent
    ctx = Context(report.bench, report.policy, load_profiles(bench_dir), report.plans, bench_dir)
    report.issues.extend(cross_validate(ctx))
    return report
