"""The product disclaimer: one exact text for the server banner, the console and every report.

A leaf module with no imports, so the engine, core and board reports can use it under the import
contracts. `benchwarden.serve.DISCLAIMER` is the same object.
"""

DISCLAIMER = (
    "BenchWarden is a software tool that applies operational limits, approvals and audit to "
    "commands sent to laboratory equipment. It is not a safety function, not a safety "
    "component, and not certified to any functional-safety standard. Always keep the hardwired "
    "safety chain of your bench (fuses, emergency stops, interlocks, current-limited supplies) "
    "in place."
)

__all__ = ["DISCLAIMER"]
