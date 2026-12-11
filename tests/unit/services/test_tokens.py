"""Tokens (SEC-1, SEC-2, INV-14): 256-bit, shown once, salted hashes at rest, revocable."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from benchwarden.clock import FakeClock
from benchwarden.core.audit import AuditWriter
from benchwarden.core.store import Store, state_db_path
from benchwarden.ids import IdFactory
from benchwarden.services.tokens import (
    BOOTSTRAP_IDS,
    BOOTSTRAP_LABEL,
    TokenError,
    TokenService,
    admin_token_path,
    create_offline,
    read_admin_token,
)
from tests.rig import T0
from tests.sim_project import SIM


@pytest.fixture
def svc(tmp_path: Path) -> Iterator[TokenService]:
    store = Store.open(state_db_path(tmp_path))
    audit = AuditWriter.open(tmp_path / "audit", FakeClock(T0), bench_name="b", version="0")
    yield TokenService(store, audit, FakeClock(T0), IdFactory())
    audit.close()
    store.close()


def test_create_and_verify(svc: TokenService, tmp_path: Path) -> None:
    issued = svc.create("claude-agent", label="laptop", by="lab-admin")
    prefix, short, secret = issued.value.split("_", 2)
    assert (prefix, f"tok_{short}") == ("bwt", issued.id)
    assert len(secret) >= 43  # 256 bits, base64url
    assert svc.verify(issued.value) == "claude-agent"
    listed = svc.list()
    assert listed[0]["token_id"] == issued.id and listed[0]["last_used_at"] is not None
    assert issued.value not in str(listed)


def test_only_a_salted_hash_is_stored(svc: TokenService, tmp_path: Path) -> None:
    a = svc.create("claude-agent", by="lab-admin")
    b = svc.create("claude-agent", by="lab-admin")
    rows = {r.id: r for r in svc._store.list_tokens()}
    scheme, salt_a, digest_a = rows[a.id].token_hash.split("$")
    assert scheme == "sha256" and len(salt_a) == 32 and len(digest_a) == 64
    assert rows[a.id].token_hash.split("$")[1] != rows[b.id].token_hash.split("$")[1]
    raw = state_db_path(tmp_path).read_bytes()
    wal = state_db_path(tmp_path).with_name("state.db-wal")
    raw += wal.read_bytes() if wal.exists() else b""
    for value in (a.value, b.value, a.value.split("_", 2)[2]):
        assert value.encode() not in raw


def test_tokens_never_reach_the_audit(svc: TokenService, tmp_path: Path) -> None:
    """INV-14: creation is audited with the id only."""
    issued = svc.create("claude-agent", by="lab-admin")
    svc.revoke(issued.id, by="lab-admin")
    svc._audit.flush()
    text = "".join(p.read_text() for p in (tmp_path / "audit").glob("*.jsonl"))
    assert issued.id in text and "token_created" in text and "token_revoked" in text
    assert issued.value not in text and issued.value.split("_", 2)[2] not in text


@pytest.mark.parametrize(
    "value",
    ["", "bwt", "bwt_", "bwt_12345678_", "xyz_12345678_abc", "bwt_zz_abc", "bwt_00000000_abc"],
)
def test_malformed_and_unknown_tokens(svc: TokenService, value: str) -> None:
    assert svc.verify(value) is None


def test_a_wrong_secret_and_a_revoked_token_fail(svc: TokenService) -> None:
    issued = svc.create("claude-agent", by="lab-admin")
    prefix, short, secret = issued.value.split("_", 2)
    assert svc.verify(f"{prefix}_{short}_{secret[:-1]}x") is None
    assert svc.revoke(issued.id, by="lab-admin") is True
    assert svc.revoke(issued.id, by="lab-admin") is False
    assert svc.verify(issued.value) is None
    assert svc.list() == [] and len(svc.list(include_revoked=True)) == 1
    with pytest.raises(TokenError, match="no token"):
        svc.revoke("tok_00000000", by="lab-admin")


def test_a_corrupt_stored_hash_never_verifies(svc: TokenService) -> None:
    issued = svc.create("claude-agent", by="lab-admin")
    with svc._store._lock:  # type: ignore[attr-defined]
        svc._store._conn.execute(  # type: ignore[attr-defined]
            "UPDATE tokens SET token_hash = 'garbage' WHERE id = ?", (issued.id,)
        )
    assert svc.verify(issued.value) is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes (SEC-2)")
def test_bootstrap_admin_token_file_is_private(svc: TokenService, tmp_path: Path) -> None:
    path = svc.bootstrap_admin(tmp_path, "lab-admin")
    assert path == admin_token_path(tmp_path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    token = read_admin_token(tmp_path)
    assert token is not None and svc.verify(token) == "lab-admin"
    assert svc.bootstrap_admin(tmp_path, "lab-admin") == path  # existing file: kept
    assert read_admin_token(tmp_path) == token


def test_no_bootstrap_without_a_human_admin(svc: TokenService, tmp_path: Path) -> None:
    assert svc.bootstrap_admin(tmp_path, None) is None
    assert read_admin_token(tmp_path) is None


def test_offline_creation(tmp_path: Path) -> None:
    issued = create_offline(tmp_path, SIM / "policy.yaml", "claude-agent", "ci", FakeClock(T0))
    store = Store.open(state_db_path(tmp_path))
    try:
        assert store.get_token(issued.id) is not None
    finally:
        store.close()
    with pytest.raises(TokenError, match="not a principal"):
        create_offline(tmp_path, SIM / "policy.yaml", "nobody", None, FakeClock(T0))
    with pytest.raises(TokenError, match="can't be loaded"):
        create_offline(tmp_path, tmp_path / "missing.yaml", "x", None, FakeClock(T0))


def _old_file(svc: TokenService, tmp_path: Path, value: str) -> None:
    """An admin.token from before BOOTSTRAP_IDS: the file exists and no id is marked."""
    path = admin_token_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n", encoding="utf-8")
    svc._store.set_runtime(BOOTSTRAP_IDS, [])


def test_the_real_bootstrap_token_in_an_old_file_is_marked(
    svc: TokenService, tmp_path: Path
) -> None:
    issued = svc.create("lab-admin", label=BOOTSTRAP_LABEL, by="system")
    _old_file(svc, tmp_path, issued.value)
    svc.bootstrap_admin(tmp_path, "lab-admin")
    assert svc.bootstrap_ids() == {issued.id}
    actor = svc.lookup(issued.value)
    assert actor is not None and actor.bootstrap is True


def test_a_named_token_in_admin_token_is_not_marked(svc: TokenService, tmp_path: Path) -> None:
    """Ruling 31: only the bootstrap record is shared. A person's token copied into the file
    stays theirs, so it can still sign."""
    named = svc.create("lab-admin", label="Ada Lovelace", by="lab-admin")
    _old_file(svc, tmp_path, named.value)
    svc.bootstrap_admin(tmp_path, "lab-admin")
    assert svc.bootstrap_ids() == frozenset()
    actor = svc.lookup(named.value)
    assert actor is not None and actor.bootstrap is False


@pytest.mark.parametrize("junk", ["not a token", "bwt_00000000_abc", "wrong-secret", "revoked"])
def test_junk_in_admin_token_is_not_marked(svc: TokenService, tmp_path: Path, junk: str) -> None:
    """The id in the file is never trusted on its own: the secret must match an unrevoked
    bootstrap record."""
    real = svc.create("lab-admin", label=BOOTSTRAP_LABEL, by="system")
    prefix, short, secret = real.value.split("_", 2)
    value = {"wrong-secret": f"{prefix}_{short}_{secret[:-1]}x", "revoked": real.value}.get(
        junk, junk
    )
    if junk == "revoked":
        svc.revoke(real.id, by="lab-admin")
    _old_file(svc, tmp_path, value)
    svc.bootstrap_admin(tmp_path, "lab-admin")
    assert svc.bootstrap_ids() == frozenset()


def test_a_new_bootstrap_token_is_marked(svc: TokenService, tmp_path: Path) -> None:
    svc.bootstrap_admin(tmp_path, "lab-admin")
    token = read_admin_token(tmp_path)
    assert token is not None
    actor = svc.lookup(token)
    assert actor is not None and actor.bootstrap is True and actor.label == BOOTSTRAP_LABEL
    svc.bootstrap_admin(tmp_path, "lab-admin")  # the next start: still marked
    assert svc.bootstrap_ids() == {actor.token_id}
