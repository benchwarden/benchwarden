# Security Policy

BenchWarden controls laboratory equipment on behalf of AI agents. We take vulnerabilities seriously,
especially anything that could bypass:
- the policy engine
- approvals
- the safe-state/latch runtime
- the audit chain
- the no-shell action rules

## Supported versions

| Version | Supported |
|---|---|
| Latest `0.x` release | Yes: security fixes are released as a new patch or minor version |
| Older `0.x` releases | No: please upgrade |
| Unreleased development versions (`*.dev*`) | Best effort |

Until 1.0, only the most recent release receives security fixes.

## Reporting a vulnerability

**Please do not report security vulnerabilities through public issues, discussions or pull requests.**

Report privately through GitHub's private vulnerability reporting:
1. Open the repository's **Security** tab.
2. Click **"Report a vulnerability"**.
3. Describe the issue. Include the affected version or commit, a description of the impact, steps
   to reproduce, and any proof of concept or logs. Remove secrets such as tokens before attaching
   anything.

You will receive a response through the private advisory thread.

## What to expect

| Step | Target time |
|---|---|
| Acknowledgement of your report | within 5 business days |
| Initial triage and severity assessment | within 10 business days |
| Fix for critical/high severity issues | within 30 days of triage |
| Fix for medium/low severity issues | within 90 days, or the next scheduled release |

We will keep you informed of progress and agree on a disclosure date with you. Our default is
coordinated disclosure once a fix is released, and at the latest 90 days after the report. We will
credit you in the advisory unless you ask us not to. We'll request a CVE for confirmed
vulnerabilities where appropriate.

## Scope

In scope are this repository's code, its default configuration, and the packaged device profiles
and templates. Examples include:
- policy bypass, or actuation outside limits
- approval forgery or self-approval
- latch reset without an admin
- audit tampering that `audit verify` does not detect
- secret leakage
- path traversal
- command injection through declared actions
- network exposure beyond what is documented

Out of scope:
- Vulnerabilities in third-party dependencies that are already publicly known. Please report those
  upstream. We track them with `pip-audit` in CI.
- Attacks that require a local OS user who already has write access to the BenchWarden data
  directory. The threat model trusts the local OS user (ARCHITECTURE §16).
- Physical attacks on the bench.

## Supply chain

- Dependencies are pinned in `uv.lock` and scanned with `pip-audit` in CI.
- Each release ships a CycloneDX SBOM.

BenchWarden is an operational guardrail, not a safety function. Keep the hardwired safety chain of
your bench in place regardless of any software issue.
