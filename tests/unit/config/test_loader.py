"""Loader (CFG-1/2/6/9): positions, strict YAML handling, kind/version checks, profiles."""

from __future__ import annotations

from pathlib import Path

import pytest

from benchwarden.config.bench import Bench
from benchwarden.config.issues import ConfigError, ConfigIssue
from benchwarden.config.loader import (
    MAX_PLAN_BYTES,
    load_file,
    load_profiles,
    load_text,
    parse_yaml,
)
from benchwarden.config.plan import Plan
from benchwarden.config.policy import Policy

ROOT = Path(__file__).resolve().parents[3]
SIM = ROOT / "examples" / "sim-bench"
POLICY_TEXT = (SIM / "policy.yaml").read_text(encoding="utf-8")
BENCH_TEXT = (SIM / "bench.yaml").read_text(encoding="utf-8")
PLAN_TEXT = (SIM / "plans" / "startup-regression.yaml").read_text(encoding="utf-8")


def _issues(text: str, model: type[Bench] | type[Policy] | type[Plan]) -> list[ConfigIssue]:
    with pytest.raises(ConfigError) as exc:
        load_text(text, model, file="x.yaml")
    return exc.value.issues


def _line_of(text: str, needle: str) -> int:
    for i, line in enumerate(text.splitlines(), start=1):
        if needle in line:
            return i
    raise AssertionError(needle)


# ---------------------------------------------------------------- positions (CFG-6)
def test_error_points_at_value_line_and_column() -> None:
    text = POLICY_TEXT.replace("voltage: {min: 0.0, max: 14.5}", 'voltage: {min: 0.0, max: "14.5"}')
    (issue,) = _issues(text, Policy)
    assert issue.path == "devices.psu1.psu.set.limits.voltage.max"
    assert issue.line == _line_of(text, 'max: "14.5"')
    assert issue.col == text.splitlines()[issue.line - 1].index('"14.5"') + 1
    assert issue.file == "x.yaml"
    assert issue.format().startswith(f"x.yaml:{issue.line}:{issue.col}: devices.psu1")


def test_unknown_field_points_at_key_with_suggestion() -> None:
    text = POLICY_TEXT.replace("      max_step: {voltage: 6.0}", "      max_stp: {voltage: 6.0}")
    (issue,) = _issues(text, Policy)
    assert issue.path == "devices.psu1.psu.set.max_stp"
    assert issue.line == _line_of(text, "max_stp")
    assert issue.col == 7
    assert issue.hint == "Did you mean 'max_step'?"


def test_missing_field_points_at_parent() -> None:
    text = BENCH_TEXT.replace(
        '      K2: {label: "KL15 ignition line", safe: open, index: 1}',
        '      K2: {label: "KL15 ignition line", index: 1}',
    )
    (issue,) = _issues(text, Bench)
    assert issue.path == "devices.relays.relays.K2.safe"
    assert issue.line == _line_of(text, "KL15 ignition line")
    assert "safe position" in (issue.hint or "")


def test_union_tags_are_not_in_paths() -> None:
    text = BENCH_TEXT.replace(
        "    connection: {channel: bw-sim-can0}", "    connection: {chanel: x}"
    )
    issues = _issues(text, Bench)
    assert {i.path for i in issues} == {
        "devices.can0.connection.chanel",
        "devices.can0.connection.channel",
    }
    assert not any("§" in i.path for i in issues)


def test_list_indexes_in_paths() -> None:
    text = PLAN_TEXT.replace("wait: {duration: 1s}", "wait: {duration: 1}")
    (issue,) = _issues(text, Plan)
    assert issue.path == "cases[0].steps[3].wait.duration"
    assert "unit" in issue.message


# ---------------------------------------------------------------- YAML strictness
def test_duplicate_keys_rejected() -> None:
    text = "kind: Policy\nversion: 1\nname: a\nmode: observe\nmode: assisted\n"
    (issue,) = _issues(text, Policy)
    assert "Duplicate key 'mode'" in issue.message
    assert "line 4" in issue.message
    assert issue.line == 5


def test_aliases_rejected_in_plans_only() -> None:
    plan = PLAN_TEXT.replace(
        "  - id: startup\n", "  - id: startup\n    description: &d hello\n"
    ).replace("description: Power on, expect heartbeat within 500 ms, check idle current", "")
    plan += "\nteardown2: *d\n"
    issues = _issues(plan, Plan)
    assert any("anchors and aliases" in i.message for i in issues)
    policy = POLICY_TEXT.replace(
        "    psu.output:\n      allow: true\n      rate_limit: {max: 60, per: 60s}",
        "    psu.output:\n      allow: true\n      rate_limit: *rl",
    )
    policy = policy.replace(
        "      rate_limit: {max: 60, per: 60s}\n    psu.output",
        "      rate_limit: &rl {max: 60, per: 60s}\n    psu.output",
    )
    load_text(policy, Policy)


def test_merge_keys_rejected() -> None:
    text = "kind: Policy\nversion: 1\nbase: &b {name: a}\n<<: *b\nmode: observe\n"
    assert any("merge keys" in i.message for i in _issues(text, Policy))


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("", "empty"),
        ("kind: Policy\n---\nkind: Policy\n", "one YAML document"),
        ("- a\n- b\n", "mapping"),
        ("kind: Policy\n  bad: indent\n", "syntax"),
        ("kind: [unclosed\n", "syntax"),
    ],
)
def test_document_shape_errors(text: str, fragment: str) -> None:
    (issue,) = _issues(text, Policy)
    assert fragment in issue.message


def test_syntax_error_has_line() -> None:
    (issue,) = _issues("kind: Policy\nversion: 1\nname: [x\n", Policy)
    assert issue.line is not None


def test_plan_size_limit() -> None:
    big = PLAN_TEXT + "#" * (MAX_PLAN_BYTES + 1)
    (issue,) = _issues(big, Plan)
    assert "limit" in issue.message


def test_yaml_sexagesimal_time_gets_hint() -> None:
    # YAML 1.1 reads 18:00 (but not 08:00) as the sexagesimal integer 1080.
    text = POLICY_TEXT.replace('from: "18:00"', "from: 18:00", 1)
    (issue,) = _issues(text, Policy)
    assert "quote" in (issue.hint or "").lower()


# ---------------------------------------------------------------- kind / version
def test_wrong_kind_names_the_right_option() -> None:
    (issue,) = _issues(POLICY_TEXT, Bench)
    assert "Policy document" in issue.message
    assert issue.hint == "Pass it with --policy."


@pytest.mark.parametrize(
    ("replacement", "fragment"),
    [("version: 2", "Unsupported version 2"), ("version: '1'", "Unsupported version '1'")],
)
def test_version_checked(replacement: str, fragment: str) -> None:
    (issue,) = _issues(POLICY_TEXT.replace("version: 1", replacement, 1), Policy)
    assert fragment in issue.message


def test_unknown_kind() -> None:
    (issue,) = _issues(POLICY_TEXT.replace("kind: Policy", "kind: Polcy"), Policy)
    assert "Unknown kind" in issue.message


# ---------------------------------------------------------------- YAML 1.1 booleans (CFG-9)
def test_unquoted_on_in_free_metadata_warns() -> None:
    text = BENCH_TEXT.replace(
        "  name: Demo ECU (simulated)", "  name: Demo ECU (simulated)\n  power: on"
    )
    doc = load_text(text, Bench)
    (warning,) = doc.warnings
    assert warning.severity == "warning"
    assert warning.path == "dut.power"
    assert "'on'" in warning.message


def test_unquoted_on_in_bool_field_does_not_warn() -> None:
    text = PLAN_TEXT.replace(
        "        psu.output: {device: psu1, channel: ch1, enabled: true}",
        "        psu.output: {device: psu1, channel: ch1, enabled: on}",
    )
    assert load_text(text, Plan).warnings == ()


def test_unquoted_yes_in_string_field_errors_with_hint() -> None:
    text = PLAN_TEXT.replace("description: >\n", "description: yes\nx: >\n", 1)
    issues = _issues(text, Plan)
    desc = next(i for i in issues if i.path == "description")
    assert "boolean" in (desc.hint or "")


def test_unquoted_bool_key_warns() -> None:
    text = BENCH_TEXT.replace(
        "  name: Demo ECU (simulated)", "  name: Demo ECU (simulated)\n  off: x"
    )
    issues = _issues(text, Bench)
    assert any(i.severity == "warning" and "Unquoted key 'off'" in i.message for i in issues)


def test_quoted_on_does_not_warn() -> None:
    text = BENCH_TEXT.replace(
        "  name: Demo ECU (simulated)", '  name: Demo ECU (simulated)\n  power: "on"'
    )
    assert load_text(text, Bench).warnings == ()


# ---------------------------------------------------------------- files and profiles
def test_load_file_missing(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="File not found"):
        load_file(tmp_path / "nope.yaml", Bench)


def test_load_file_not_utf8(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_bytes(b"kind: \xff\xfe\n")
    with pytest.raises(ConfigError, match="UTF-8"):
        load_file(path, Bench)


def test_packaged_profiles() -> None:
    profiles = load_profiles()
    assert sorted(profiles.profiles) == ["generic_scpi_psu", "rigol_dp832", "sim_psu_30v5a"]
    assert profiles.issues == []
    sim = profiles.get("sim_psu_30v5a")
    assert sim is not None
    assert sim.verified is True


def test_project_profiles_override_with_warning(tmp_path: Path) -> None:
    (tmp_path / "profiles").mkdir()
    src = (ROOT / "examples" / "profiles" / "generic_scpi_psu.yaml").read_text(encoding="utf-8")
    (tmp_path / "profiles" / "mine.yaml").write_text(
        src.replace("current_max: 3.0", "current_max: 2.0"), encoding="utf-8"
    )
    profiles = load_profiles(tmp_path)
    generic = profiles.get("generic_scpi_psu")
    assert generic is not None
    assert generic.ratings.current_max == 2.0
    (warning,) = profiles.issues
    assert warning.severity == "warning"
    assert "overrides the packaged profile" in warning.message


def test_project_profile_duplicate_id_and_errors(tmp_path: Path) -> None:
    (tmp_path / "profiles").mkdir()
    src = (ROOT / "examples" / "profiles" / "sim_psu_30v5a.yaml").read_text(encoding="utf-8")
    new = src.replace("id: sim_psu_30v5a", "id: my_psu")
    (tmp_path / "profiles" / "a.yaml").write_text(new, encoding="utf-8")
    (tmp_path / "profiles" / "b.yaml").write_text(new, encoding="utf-8")
    (tmp_path / "profiles" / "c.yaml").write_text(
        "kind: DeviceProfile\nversion: 1\n", encoding="utf-8"
    )
    profiles = load_profiles(tmp_path)
    assert "my_psu" in profiles.profiles
    errors = [i for i in profiles.issues if i.severity == "error"]
    assert any("defined twice" in i.message for i in errors)
    assert any(i.file and i.file.endswith("c.yaml") for i in errors)


def test_parse_yaml_records_marks() -> None:
    parsed = parse_yaml("a:\n  b: [1, 2]\n", "f.yaml")
    assert parsed.source.marks[("a", "b", 1)] == (2, 10)
    assert parsed.source.key_marks[("a", "b")] == (2, 3)
