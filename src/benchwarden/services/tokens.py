"""Bearer tokens for HTTP principals and the bootstrap admin token (SEC-1, SEC-2, ADR-0018).

- A token is `bwt_<id>_<secret>`: `<id>` is the 8-hex part of the token record id `tok_<id>`, and
  `<secret>` is 256 random bits (base64url). It is shown once, at creation.
- `state.db` stores only `sha256$<salt>$<hex>` (a per-token random salt). Verification looks the
  record up by its id and compares in constant time; a revoked token never verifies.
- Every issued token value is registered with the audit writer's scrubber, so it can't appear in
  any later audit record (INV-14). Creation and revocation are audited (kind `admin`) with the
  token id and principal only.
- The bootstrap admin token is created at server start if `<data_dir>/secrets/admin.token` does
  not exist, for the first `kind: human, role: admin` principal of the policy. The file is created
  with mode 0600 on POSIX (exclusive create); on Windows the file inherits the data directory's
  ACL (documented, best effort).
- Its record id is kept in the store (runtime setting `bootstrap_token_ids`), so `lookup` marks
  it `Actor.bootstrap` by id, never by its label. It is a shared token, not a person: the
  sign-off refuses it (Ruling 31). A bootstrap token made before that setting existed is added
  from the admin.token file at the next start, only if the file's value verifies and its record
  carries the bootstrap label (the store keeps no creator). Labels can't be changed after
  creation.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchwarden.clock import Clock
from benchwarden.core.audit import AuditKind, AuditWriter
from benchwarden.core.store import Store, TokenRow
from benchwarden.errors import ReasonCode, StoreError
from benchwarden.ids import IdFactory, IdKind, is_id

log = logging.getLogger(__name__)

PREFIX = "bwt"
ADMIN_TOKEN_FILE = Path("secrets") / "admin.token"
BOOTSTRAP_IDS = "bootstrap_token_ids"  # runtime setting: the ids of the bootstrap tokens
BOOTSTRAP_LABEL = "bootstrap admin token"  # the label `bootstrap_admin` gives its token


class TokenError(Exception):
    """A token operation that is not possible (unknown principal, unknown token id)."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.code = ReasonCode.INVALID_PARAMS
        self.message = message
        self.hint = hint


@dataclass(frozen=True, slots=True)
class IssuedToken:
    """A newly created token. `value` is the secret: show it once, never store or log it."""

    id: str
    principal: str
    label: str | None
    value: str


@dataclass(frozen=True, slots=True)
class Actor:
    """Who a verified token stands for: the principal, the token record and its label.
    `bootstrap` is True for the shared bootstrap admin token (known by its record id)."""

    principal: str
    token_id: str
    label: str | None
    bootstrap: bool = False


def _digest(salt: str, secret: str) -> str:
    return hashlib.sha256(f"{salt}:{secret}".encode()).hexdigest()


def _stored_form(secret: str) -> str:
    salt = secrets.token_hex(16)
    return f"sha256${salt}${_digest(salt, secret)}"


def _matches(stored: str, secret: str) -> bool:
    try:
        scheme, salt, digest = stored.split("$")
    except ValueError:
        return False
    return scheme == "sha256" and hmac.compare_digest(digest, _digest(salt, secret))


def _parse(value: str) -> tuple[str, str] | None:
    """(token record id, secret) of a well-formed token, else None."""
    prefix, _, rest = value.partition("_")
    short, _, secret = rest.partition("_")
    token_id = f"{IdKind.TOKEN.value}_{short}"
    if prefix != PREFIX or not secret or not is_id(IdKind.TOKEN, token_id):
        return None
    return token_id, secret


def admin_token_path(data_dir: Path) -> Path:
    return data_dir / ADMIN_TOKEN_FILE


class TokenService:
    """Create, verify, list and revoke tokens. Thread-safe (the store and audit are)."""

    def __init__(self, store: Store, audit: AuditWriter, clock: Clock, ids: IdFactory) -> None:
        self._store = store
        self._audit = audit
        self._clock = clock
        self._ids = ids

    def create(self, principal: str, *, label: str | None = None, by: str) -> IssuedToken:
        """Issue a token for `principal` (it must exist in the policy; the caller checks).
        Side effects: a store row, an audit record. Raises AuditUnavailable/StoreError."""
        token_id = self._ids.token()
        secret = secrets.token_urlsafe(32)
        value = f"{PREFIX}_{token_id.removeprefix('tok_')}_{secret}"
        self._audit.add_secret(value)
        self._audit.add_secret(secret)
        row = TokenRow(token_id, principal, _stored_form(secret), self._clock.now_utc(), label)
        self._store.add_token(row)
        self._audit.append(
            AuditKind.ADMIN,
            event="token_created",
            principal=by,
            sync=True,
            # "token*" keys are redacted by the audit (AUD-6), so the record id goes under "id".
            details={"id": token_id, "for": principal, "label": label},
        )
        return IssuedToken(token_id, principal, label, value)

    def verify(self, value: str) -> str | None:
        """The principal a token belongs to, or None (malformed, unknown, revoked, wrong)."""
        actor = self.lookup(value)
        return actor.principal if actor else None

    def lookup(self, value: str, *, touch: bool = True) -> Actor | None:
        """The actor a token stands for, or None (malformed, unknown, revoked, wrong).

        `touch=False` is a read-only re-check: it does not record the use (no write)."""
        parsed = _parse(value)
        if parsed is None:
            return None
        token_id, secret = parsed
        try:
            row = self._store.get_token(token_id)
            if row is None or row.revoked_at is not None or not _matches(row.token_hash, secret):
                return None
            bootstrap = row.id in self.bootstrap_ids()
        except StoreError:
            log.exception("token lookup failed")
            return None
        if touch:
            try:
                self._store.touch_token(token_id, self._clock.now_utc())
            except StoreError:
                log.warning("could not record the use of token %s", token_id)
        return Actor(row.principal, row.id, row.label, bootstrap)

    def bootstrap_ids(self) -> frozenset[str]:
        """The record ids of the bootstrap admin tokens. Raises StoreError."""
        stored = self._store.get_runtime(BOOTSTRAP_IDS)
        if not isinstance(stored, list):
            return frozenset()
        return frozenset(i for i in stored if isinstance(i, str))

    def _mark_bootstrap(self, token_id: str) -> None:
        known = self.bootstrap_ids()
        if token_id not in known:
            self._store.set_runtime(BOOTSTRAP_IDS, sorted(known | {token_id}))

    def list(self, *, include_revoked: bool = False) -> list[dict[str, Any]]:
        """Token records without any secret material."""
        return [
            {
                "token_id": r.id,
                "principal": r.principal,
                "label": r.label,
                "created_at": r.created_at.isoformat(),
                "revoked_at": r.revoked_at.isoformat() if r.revoked_at else None,
                "last_used_at": r.last_used_at.isoformat() if r.last_used_at else None,
            }
            for r in self._store.list_tokens(include_revoked=include_revoked)
        ]

    def revoke(self, token_id: str, *, by: str) -> bool:
        """Revoke a token. False if it was already revoked. Raises TokenError if unknown."""
        if self._store.get_token(token_id) is None:
            raise TokenError(f"There is no token {token_id}.", hint="List them: token list")
        revoked = self._store.revoke_token(token_id, self._clock.now_utc())
        if revoked:
            self._audit.append(
                AuditKind.ADMIN,
                event="token_revoked",
                principal=by,
                sync=True,
                details={"id": token_id},
            )
        return revoked

    def bootstrap_admin(self, data_dir: Path, admin: str | None) -> Path | None:
        """Create `<data_dir>/secrets/admin.token` for `admin` if it doesn't exist (SEC-2).
        Returns the file path, or None when there is no human admin in the policy."""
        path = admin_token_path(data_dir)
        if path.exists():
            value = path.read_text(encoding="utf-8").strip()
            self._audit.add_secret(value)
            # A file from before BOOTSTRAP_IDS: its token is marked now, but only when the value
            # verifies (right secret, not revoked) and its record is the bootstrap one. The
            # store keeps no creator, so the bootstrap label stands in for "made by system".
            # A person's token copied into the file is never marked.
            actor = self.lookup(value, touch=False)
            if actor is not None and actor.label == BOOTSTRAP_LABEL:
                self._mark_bootstrap(actor.token_id)
            return path
        if admin is None:
            return None
        issued = self.create(admin, label=BOOTSTRAP_LABEL, by="system")
        self._mark_bootstrap(issued.id)  # before the file: a token in the file is always marked
        write_secret_file(path, issued.value + "\n")
        log.info("bootstrap admin token for %s written to %s", admin, path)
        return path


def write_secret_file(path: Path, text: str) -> None:
    """Create a new file only the owner can read (0600 on POSIX; exclusive create)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        path.parent.chmod(0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def read_admin_token(data_dir: Path) -> str | None:
    """The bootstrap admin token for the CLI, or None if the file is missing."""
    try:
        return admin_token_path(data_dir).read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None


def create_offline(
    data_dir: Path, policy_path: Path, principal: str, label: str | None, clock: Clock
) -> IssuedToken:
    """`token create` without a running server (the local OS user is trusted, ADR-0018).
    The principal must be in the policy file. Raises TokenError, AuditUnavailable, StoreError."""
    from benchwarden.config.issues import ConfigError
    from benchwarden.config.loader import load_file
    from benchwarden.config.policy import Policy
    from benchwarden.core.store import state_db_path

    try:
        policy = load_file(policy_path, Policy).model
    except (ConfigError, OSError) as exc:
        raise TokenError(f"The policy {policy_path} can't be loaded ({exc}).") from None
    if principal not in policy.principals:
        raise TokenError(
            f"{principal!r} is not a principal of this bench.",
            hint="Declare it under principals: in policy.yaml.",
        )
    data_dir.mkdir(parents=True, exist_ok=True)
    store = Store.open(state_db_path(data_dir))
    try:
        audit = AuditWriter.open(data_dir / "audit", clock, bench_name="offline", version="cli")
        try:
            return TokenService(store, audit, clock, IdFactory()).create(
                principal, label=label, by="cli (offline)"
            )
        finally:
            audit.close()
    finally:
        store.close()
