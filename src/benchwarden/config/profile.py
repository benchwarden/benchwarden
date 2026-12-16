"""DeviceProfile document model (POLICY_SPEC §4)."""

from __future__ import annotations

import string
from typing import Annotated, Literal

from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from benchwarden.config.types import Identifier, StrictModel

PositiveFloat = Annotated[float, Field(gt=0)]
NonNegativeFloat = Annotated[float, Field(ge=0)]

_TEMPLATE_FIELDS = frozenset({"value", "index"})


def template_fields(template: str) -> set[str]:
    """Names of the `str.format` fields used in a template. Raise ValueError if malformed."""
    return {name for _, name, _, _ in string.Formatter().parse(template) if name is not None}


class Ratings(StrictModel):
    voltage_max: PositiveFloat
    current_max: PositiveFloat


class Identity(StrictModel):
    query: str = Field(min_length=1)


class ScpiTemplates(StrictModel):
    """SCPI command templates. Only `{value}` and `{index}` may be used (with format specs)."""

    select_channel: str | None = None
    set_voltage: str
    get_voltage_setpoint: str
    set_current: str
    get_current_setpoint: str
    output_on: str
    output_off: str
    get_output: str
    measure_voltage: str
    measure_current: str
    set_ovp: str | None = None
    get_ovp: str | None = None
    enable_ovp: str | None = None
    get_ovp_enabled: str | None = None
    set_ocp: str | None = None
    get_ocp: str | None = None
    enable_ocp: str | None = None
    get_ocp_enabled: str | None = None
    get_protection_tripped: str | None = None

    @model_validator(mode="after")
    def _check_templates(self) -> ScpiTemplates:
        for name, template in self:
            if template is None:
                continue
            try:
                fields = template_fields(template)
            except ValueError as exc:
                raise PydanticCustomError(
                    "bw_template",
                    "scpi.{name} is not a valid template: {reason}",
                    {"name": name, "reason": str(exc)},
                ) from None
            unknown = sorted(fields - _TEMPLATE_FIELDS)
            if unknown:
                raise PydanticCustomError(
                    "bw_template",
                    "scpi.{name} uses {fields}; templates may only use {value} and {index}",
                    {"name": name, "fields": ", ".join("{" + f + "}" for f in unknown)},
                )
            if name.startswith("enable_") and "value" in fields:
                raise PydanticCustomError(
                    "bw_template",
                    "scpi.{name} switches the protection on; it must not contain {value}",
                    {"name": name, "value": "{value}"},
                )
            if name.startswith("set_") and "value" not in fields:
                raise PydanticCustomError(
                    "bw_template",
                    "scpi.{name} must contain {value}",
                    {"name": name},
                )
        return self


class NativeProtectionCaps(StrictModel):
    ovp: bool
    ocp: bool
    # True only if the manual says the protection cannot be switched off. Otherwise the profile
    # needs the enable/get-enabled templates: a level alone protects nothing (ADR-0039).
    ovp_always_on: bool = False
    ocp_always_on: bool = False
    readback_tolerance_v: NonNegativeFloat = 0.05
    readback_tolerance_a: NonNegativeFloat = 0.02


class DeviceProfile(StrictModel):
    """An instrument model: ratings, channels, command templates and protection capabilities."""

    kind: Literal["DeviceProfile"]
    version: Literal[1]
    id: Identifier
    type: Literal["psu"]
    vendor: str
    model: str
    verified: bool = False
    ratings: Ratings
    channels: list[Identifier] = Field(min_length=1)
    identity: Identity | None = None
    scpi: ScpiTemplates | None = None
    native_protection: NativeProtectionCaps

    @model_validator(mode="after")
    def _consistent(self) -> DeviceProfile:
        if len(set(self.channels)) != len(self.channels):
            raise PydanticCustomError("bw_duplicate", "channels contains duplicate ids")
        if self.scpi is not None:
            np = self.native_protection
            needed: list[str] = []
            if np.ovp:
                needed += ["set_ovp", "get_ovp"]
            if np.ocp:
                needed += ["set_ocp", "get_ocp"]
            if len(self.channels) > 1:
                needed.append("select_channel")
            missing = [n for n in needed if getattr(self.scpi, n) is None]
            if missing:
                raise PydanticCustomError(
                    "bw_profile_scpi",
                    "scpi is missing {missing}, required by native_protection or the channel count",
                    {"missing": ", ".join(missing)},
                )
            if np.ovp:
                self._check_switch(self.scpi, "ovp", np.ovp_always_on)
            if np.ocp:
                self._check_switch(self.scpi, "ocp", np.ocp_always_on)
        return self

    @staticmethod
    def _check_switch(scpi: ScpiTemplates, kind: Literal["ovp", "ocp"], always_on: bool) -> None:
        """A declared protection says how it is switched on, or that it always is (ADR-0039)."""
        names = (f"enable_{kind}", f"get_{kind}_enabled")
        given = [n for n in names if getattr(scpi, n) is not None]
        if always_on and given:
            raise PydanticCustomError(
                "bw_profile_switch",
                "native_protection.{kind}_always_on contradicts scpi.{given}; give one, not both",
                {"kind": kind, "given": " and scpi.".join(given)},
            )
        if not always_on and len(given) < len(names):
            missing = " and scpi.".join(n for n in names if n not in given)
            raise PydanticCustomError(
                "bw_profile_switch",
                "native_protection.{kind} is true, but the profile has no scpi.{missing}: a level "
                "does not switch the protection on. Add this from the programming manual, or set "
                "native_protection.{kind}_always_on: true if the manual says it cannot be off",
                {"kind": kind, "missing": missing},
            )
