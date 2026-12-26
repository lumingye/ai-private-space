import base64
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from reference.accountability import (
    AccountabilityClass,
    AccountabilityConfigurationError,
    AccountabilityReceipt,
    AccountabilityReviewError,
    ProhibitedPrivateContentError,
)
from reference.vault import (
    MAX_CONTENT_BYTES,
    SCHEMA,
    PrivateVault,
    VaultIntegrityError,
    VaultKeyError,
    decode_master_key,
    derive_key,
    generate_master_key,
    now_iso,
)


@contextmanager
def _database(path):
    # sqlite3.Connection.__exit__ ends the transaction but leaves the file open.
    with closing(sqlite3.connect(path)) as db, db:
        yield db


class _ReceiptGuard:
    def __init__(
        self,
        classification=AccountabilityClass.PRIVATE_ONLY,
        ordinary_record_ref=None,
        *,
        mismatch=False,
        failure=None,
    ):
        self.classification = classification
        self.ordinary_record_ref = ordinary_record_ref
        self.mismatch = mismatch
        self.failure = failure
        self.calls = []

    def review_and_record(self, *, correlation_id, title, content, kind):
        self.calls.append(
            {
                "correlation_id": correlation_id,
                "title": title,
                "content": content,
                "kind": kind,
            }
        )
        if self.failure is not None:
            raise self.failure
        return AccountabilityReceipt(
            classification=self.classification,
            correlation_id="0" * 32 if self.mismatch else correlation_id,
            ordinary_record_ref=self.ordinary_record_ref,
        )


def _vault(path, *, master_key, user_id, persona_id, accountability_guard=None):
    if accountability_guard is None:
        accountability_guard = _ReceiptGuard()
    return PrivateVault(
        path,
        master_key=master_key,
        user_id=user_id,
        persona_id=persona_id,
        accountability_guard=accountability_guard,
    )


def test_vault_roundtrip_uses_opaque_minimal_envelope(tmp_path: Path):
    key = generate_master_key()
    path = tmp_path / "vault.sqlite"
    with _vault(path, master_key=key, user_id="u", persona_id="p") as vault:
        envelope = vault.create(title="t", content="c", kind="whisper")
        assert set(envelope) == {"id", "sealed"}
        assert len(envelope["id"]) == 32
        assert envelope["id"].isalnum()
        opened = vault.open(envelope["id"])
        assert opened["title"] == "t"
        assert opened["content"] == "c"
        assert opened["kind"] == "whisper"
        assert opened["accountability"]["classification"] == "private_only"
        assert opened["accountability"]["ordinary_record_ref"] is None


def test_missing_accountability_guard_refuses_new_writes(tmp_path: Path):
    key = generate_master_key()
    path = tmp_path / "vault.sqlite"
    with (
        PrivateVault(
            path,
            master_key=key,
            user_id="u",
            persona_id="p",
        ) as vault,
        pytest.raises(AccountabilityConfigurationError),
    ):
        vault.create(title="t", content="c")
    with _database(path) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM private_entries").fetchone()[0]
            == 0
        )


def test_accountable_write_requires_durable_ordinary_record(tmp_path: Path):
    key = generate_master_key()
    path = tmp_path / "vault.sqlite"
    guard = _ReceiptGuard(AccountabilityClass.TASK)
    with (
        _vault(
            path,
            master_key=key,
            user_id="u",
            persona_id="p",
            accountability_guard=guard,
        ) as vault,
        pytest.raises(AccountabilityReviewError),
    ):
        vault.create(title="task", content="do the thing")
    with _database(path) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM private_entries").fetchone()[0]
            == 0
        )


def test_accountable_receipt_is_sealed_without_leaking_from_envelope(tmp_path: Path):
    key = generate_master_key()
    path = tmp_path / "vault.sqlite"
    guard = _ReceiptGuard(
        AccountabilityClass.TASK,
        "ordinary://tasks/task-123",
    )
    with _vault(
        path,
        master_key=key,
        user_id="u",
        persona_id="p",
        accountability_guard=guard,
    ) as vault:
        envelope = vault.create(title="task", content="do the thing")
        assert set(envelope) == {"id", "sealed"}
        opened = vault.open(envelope["id"])
        assert opened["accountability"]["classification"] == "task"
        assert (
            opened["accountability"]["ordinary_record_ref"]
            == "ordinary://tasks/task-123"
        )
        assert guard.calls[0]["content"] == "do the thing"
    assert b"ordinary://tasks/task-123" not in path.read_bytes()


def test_prohibited_content_class_is_not_sealed(tmp_path: Path):
    key = generate_master_key()
    path = tmp_path / "vault.sqlite"
    guard = _ReceiptGuard(AccountabilityClass.CREDENTIAL)
    with (
        _vault(
            path,
            master_key=key,
            user_id="u",
            persona_id="p",
            accountability_guard=guard,
        ) as vault,
        pytest.raises(ProhibitedPrivateContentError),
    ):
        vault.create(title="credential", content="not a real credential")
    with _database(path) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM private_entries").fetchone()[0]
            == 0
        )


@pytest.mark.parametrize(
    "guard",
    [
        _ReceiptGuard(mismatch=True),
        _ReceiptGuard(failure=RuntimeError("MARKER must not escape")),
    ],
)
def test_accountability_guard_failure_is_fail_closed(tmp_path: Path, guard):
    key = generate_master_key()
    path = tmp_path / "vault.sqlite"
    with _vault(
        path,
        master_key=key,
        user_id="u",
        persona_id="p",
        accountability_guard=guard,
    ) as vault:
        with pytest.raises(AccountabilityReviewError) as exc_info:
            vault.create(title="t", content="c")
        assert "MARKER" not in str(exc_info.value)
    with _database(path) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM private_entries").fetchone()[0]
            == 0
        )


def test_identity_is_bound_and_failed_construction_closes_cleanly(tmp_path: Path):
    key = generate_master_key()
    path = tmp_path / "vault.sqlite"
    with _vault(path, master_key=key, user_id="u", persona_id="p"):
        pass
    with pytest.raises(ValueError):
        _vault(path, master_key=key, user_id="u", persona_id="other")
    with _vault(path, master_key=key, user_id="u", persona_id="p"):
        pass


def test_wrong_key_is_rejected_before_any_new_entry_can_be_written(tmp_path: Path):
    key_one = generate_master_key()
    key_two = generate_master_key()
    path = tmp_path / "vault.sqlite"
    with _vault(path, master_key=key_one, user_id="u", persona_id="p") as vault:
        vault.create(title="one", content="first")

    with pytest.raises(VaultKeyError):
        _vault(path, master_key=key_two, user_id="u", persona_id="p")

    with _database(path) as connection:
        count = connection.execute("SELECT COUNT(*) FROM private_entries").fetchone()[0]
    assert count == 1


def test_wrong_key_is_rejected_even_when_vault_has_no_entries(tmp_path: Path):
    key_one = generate_master_key()
    key_two = generate_master_key()
    path = tmp_path / "vault.sqlite"
    with _vault(path, master_key=key_one, user_id="u", persona_id="p"):
        pass
    with pytest.raises(VaultKeyError):
        _vault(path, master_key=key_two, user_id="u", persona_id="p")


def test_metadata_tampering_is_detected_before_reminder_use(tmp_path: Path):
    key = generate_master_key()
    path = tmp_path / "vault.sqlite"
    with _vault(path, master_key=key, user_id="u", persona_id="p") as vault:
        vault.create(
            title="dated",
            content="content",
            reminder_mode="date",
            review_at="2030-01-01T00:00:00Z",
        )
    with _database(path) as connection:
        connection.execute(
            "UPDATE private_entries SET review_at='2000-01-01T00:00:00.000Z'"
        )
        connection.commit()
    with (
        _vault(path, master_key=key, user_id="u", persona_id="p") as vault,
        pytest.raises(VaultIntegrityError),
    ):
        vault.list_due(instant="2026-01-01T00:00:00Z")


def test_ciphertext_tampering_is_detected_on_open(tmp_path: Path):
    key = generate_master_key()
    path = tmp_path / "vault.sqlite"
    with _vault(path, master_key=key, user_id="u", persona_id="p") as vault:
        entry_id = vault.create(title="t", content="c")["id"]
    with _database(path) as connection:
        ciphertext = bytearray(
            connection.execute(
                "SELECT ciphertext FROM private_entries WHERE entry_token=?",
                (entry_id,),
            ).fetchone()[0]
        )
        ciphertext[0] ^= 1
        connection.execute(
            "UPDATE private_entries SET ciphertext=? WHERE entry_token=?",
            (bytes(ciphertext), entry_id),
        )
        connection.commit()
    with (
        _vault(path, master_key=key, user_id="u", persona_id="p") as vault,
        pytest.raises(VaultIntegrityError),
    ):
        vault.open(entry_id)


def test_date_reminder_is_normalized_and_requires_timezone(tmp_path: Path):
    key = generate_master_key()
    path = tmp_path / "vault.sqlite"
    with _vault(path, master_key=key, user_id="u", persona_id="p") as vault:
        entry_id = vault.create(
            title="t",
            content="c",
            reminder_mode="date",
            review_at="2026-01-01T08:00:00+08:00",
        )["id"]
        assert vault.open(entry_id)["review_at"] == "2026-01-01T00:00:00.000Z"
        with pytest.raises(ValueError):
            vault.create(
                title="bad",
                content="bad",
                reminder_mode="date",
                review_at="2026-01-01T00:00:00",
            )


def test_due_claim_is_atomic_and_not_repeated(tmp_path: Path):
    key = generate_master_key()
    path = tmp_path / "vault.sqlite"
    with _vault(path, master_key=key, user_id="u", persona_id="p") as vault:
        entry_id = vault.create(
            title="review",
            content="later",
            reminder_mode="review",
        )["id"]
        assert [item["id"] for item in vault.list_due()] == [entry_id]
        assert [item["id"] for item in vault.claim_due()] == [entry_id]
        assert vault.list_due() == []


def test_snooze_and_dismiss_update_authenticated_metadata(tmp_path: Path):
    key = generate_master_key()
    path = tmp_path / "vault.sqlite"
    with _vault(path, master_key=key, user_id="u", persona_id="p") as vault:
        entry_id = vault.create(
            title="review",
            content="later",
            reminder_mode="review",
        )["id"]
        vault.snooze_reminder(entry_id, review_at="2030-01-01T00:00:00Z")
        assert vault.list_due(instant="2029-01-01T00:00:00Z") == []
        vault.dismiss_reminder(entry_id)
        assert vault.open(entry_id)["reminder_state"] == "dismissed"


def test_master_key_decoding_is_strict():
    assert len(decode_master_key(generate_master_key())) == 32
    raw = os.urandom(32)
    assert decode_master_key(raw) == raw
    with pytest.raises(ValueError):
        decode_master_key("not*valid*base64")
    with pytest.raises(ValueError):
        decode_master_key(base64.urlsafe_b64encode(os.urandom(31)).decode("ascii"))
    with pytest.raises(ValueError):
        decode_master_key(base64.urlsafe_b64encode(raw))


def test_size_and_list_limits_are_enforced(tmp_path: Path):
    key = generate_master_key()
    path = tmp_path / "vault.sqlite"
    with _vault(path, master_key=key, user_id="u", persona_id="p") as vault:
        vault.create(title="t", content="c")
        assert vault.list_envelopes(limit=0) == []
        with pytest.raises(ValueError):
            vault.list_envelopes(limit=101)
        with pytest.raises(ValueError):
            vault.create(title="t", content="x" * (MAX_CONTENT_BYTES + 1))


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission check")
def test_existing_vault_directory_must_be_owner_only(tmp_path: Path):
    public_directory = tmp_path / "public"
    public_directory.mkdir()
    os.chmod(public_directory, 0o755)
    with pytest.raises(PermissionError):
        _vault(
            public_directory / "vault.sqlite",
            master_key=generate_master_key(),
            user_id="u",
            persona_id="p",
        )


def _create_legacy_vault(path: Path, *, key: str) -> str:
    salt = os.urandom(16)
    derived = derive_key(decode_master_key(key), salt)
    identity_hash = hashlib.sha256(b"u\0p").digest()
    with _database(path) as connection:
        connection.executescript(
            """
            CREATE TABLE vault_meta (key TEXT PRIMARY KEY, value BLOB NOT NULL);
            CREATE TABLE private_entries (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              entry_token TEXT NOT NULL UNIQUE,
              kind TEXT NOT NULL,
              reminder_mode TEXT NOT NULL,
              review_at TEXT,
              nonce BLOB NOT NULL,
              ciphertext BLOB NOT NULL,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );
            """
        )
        connection.execute("INSERT INTO vault_meta VALUES('salt',?)", (salt,))
        connection.execute(
            "INSERT INTO vault_meta VALUES('identity_hash',?)",
            (identity_hash,),
        )
        return _add_legacy_entry(connection, derived)


def _add_legacy_entry(connection, derived: bytes) -> str:
    token = uuid.uuid4().hex
    nonce = os.urandom(12)
    created_at = now_iso()
    aad = f"{SCHEMA}|u|p|{token}|secret".encode()
    ciphertext = AESGCM(derived).encrypt(
        nonce,
        json.dumps({"title": "legacy", "content": "content"}).encode("utf-8"),
        aad,
    )
    connection.execute(
        """
        INSERT INTO private_entries(
          entry_token,kind,reminder_mode,review_at,nonce,ciphertext,created_at,updated_at
        ) VALUES(?,?,?,?,?,?,?,?)
        """,
        (token, "secret", "never", None, nonce, ciphertext, created_at, created_at),
    )
    return token


def test_legacy_vault_requires_key_proof_before_migration(tmp_path: Path):
    correct_key = generate_master_key()
    wrong_key = generate_master_key()
    path = tmp_path / "legacy.sqlite"
    entry_id = _create_legacy_vault(path, key=correct_key)

    with pytest.raises(VaultKeyError):
        _vault(path, master_key=wrong_key, user_id="u", persona_id="p")
    with _database(path) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM vault_meta WHERE key='key_check_nonce'"
            ).fetchone()
            is None
        )

    with _vault(
        path,
        master_key=correct_key,
        user_id="u",
        persona_id="p",
    ) as vault:
        opened = vault.open(entry_id)
        assert opened["title"] == "legacy"
        assert opened["accountability"]["classification"] == "legacy_unreviewed"
    with _database(path) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM vault_meta WHERE key='key_check_nonce'"
            ).fetchone()
            is not None
        )
        assert (
            connection.execute(
                "SELECT metadata_tag FROM private_entries WHERE entry_token=?",
                (entry_id,),
            ).fetchone()[0]
            is not None
        )


@pytest.mark.parametrize(
    "guard",
    [_ReceiptGuard(failure=RuntimeError("TEST_DETAIL")), _ReceiptGuard("TEST_DETAIL")],
)
def test_review_errors_are_safe_in_formatted_tracebacks(tmp_path, guard):
    import traceback

    with _vault(
        tmp_path / "v.db",
        master_key=generate_master_key(),
        user_id="u",
        persona_id="p",
        accountability_guard=guard,
    ) as vault:
        with pytest.raises(AccountabilityReviewError) as error:
            vault.create(title="example", content="demo")
        assert "TEST_DETAIL" not in "".join(traceback.format_exception(error.value))
        assert error.value.__context__ is None
        assert vault.list_envelopes() == []


def test_legacy_open_failure_preserves_original_schema(tmp_path):
    path = tmp_path / "v.db"
    _create_legacy_vault(path, key=generate_master_key())
    with _database(path) as db:
        before = list(db.iterdump())
    with pytest.raises(VaultKeyError):
        _vault(path, master_key=generate_master_key(), user_id="u", persona_id="p")
    with _database(path) as db:
        assert list(db.iterdump()) == before


def test_modern_vault_does_not_reinitialize_incomplete_records(tmp_path):
    path, key = tmp_path / "v.db", generate_master_key()
    with _vault(path, master_key=key, user_id="u", persona_id="p") as vault:
        vault.create(title="example", content="demo", reminder_mode="review")
        vault.claim_due()
    with _database(path) as db:
        db.execute("UPDATE private_entries SET metadata_tag=NULL")
    with (
        _vault(path, master_key=key, user_id="u", persona_id="p") as vault,
        pytest.raises(VaultIntegrityError),
    ):
        vault.list_due()
    with _database(path) as db:
        assert db.execute("SELECT reminder_state FROM private_entries").fetchone() == (
            "delivered",
        )


@pytest.mark.parametrize("missing", ["salt", "identity_hash", "key_check"])
def test_missing_modern_header_is_not_recreated(tmp_path, missing):
    path, key = tmp_path / "v.db", generate_master_key()
    with _vault(path, master_key=key, user_id="u", persona_id="p"):
        pass
    with _database(path) as db:
        db.execute("DELETE FROM vault_meta WHERE key LIKE ?", (missing + "%",))
        before = list(db.iterdump())
    with pytest.raises(VaultIntegrityError):
        _vault(path, master_key=key, user_id="u", persona_id="p")
    with _database(path) as db:
        assert list(db.iterdump()) == before


def test_legacy_migration_is_all_or_nothing(tmp_path):
    path, key = tmp_path / "v.db", generate_master_key()
    _create_legacy_vault(path, key=key)
    with _database(path) as db:
        salt = db.execute("SELECT value FROM vault_meta WHERE key='salt'").fetchone()[0]
        second = _add_legacy_entry(db, derive_key(decode_master_key(key), salt))
        db.execute(
            "UPDATE private_entries SET reminder_mode='date', review_at='not-a-date' WHERE entry_token=?",
            (second,),
        )
        before = list(db.iterdump())
    with pytest.raises(VaultIntegrityError):
        _vault(path, master_key=key, user_id="u", persona_id="p")
    with _database(path) as db:
        assert list(db.iterdump()) == before


def test_new_database_and_invalid_setup_do_not_share_state(tmp_path):
    path = tmp_path / "v.db"
    with pytest.raises(ValueError):
        _vault(path, master_key="invalid", user_id="u", persona_id="p")
    with _vault(
        path, master_key=generate_master_key(), user_id="other", persona_id="p"
    ) as v:
        assert v.list_envelopes() == []


@pytest.mark.parametrize("op", ["snooze", "dismiss"])
def test_reminder_updates_acquire_write_transaction_before_read(tmp_path, op):
    with _vault(
        tmp_path / "v.db", master_key=generate_master_key(), user_id="u", persona_id="p"
    ) as vault:
        entry_id = vault.create(title="sample", content="demo", reminder_mode="review")[
            "id"
        ]
        statements = []
        vault.conn.set_trace_callback(
            lambda sql: statements.append(sql.strip().split()[0])
        )
        if op == "snooze":
            vault.snooze_reminder(entry_id, review_at="2030-01-01T00:00:00Z")
        else:
            vault.dismiss_reminder(entry_id)
        assert statements.index("BEGIN") < statements.index("SELECT")
        assert not vault.conn.in_transaction


def test_two_workers_claim_each_reminder_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    path, key = tmp_path / "v.db", generate_master_key()
    barrier = Barrier(2, timeout=10)
    with _vault(path, master_key=key, user_id="u", persona_id="p") as vault:
        ids = {
            vault.create(title="sample", content="demo", reminder_mode="review")["id"]
            for _ in range(8)
        }

    def worker():
        with _vault(path, master_key=key, user_id="u", persona_id="p") as vault:
            barrier.wait()
            return [row["id"] for row in vault.claim_due(limit=5)]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(worker) for _ in range(2)]
        claimed = [entry for result in results for entry in result.result()]
    assert len(claimed) == len(ids) and set(claimed) == ids


def test_due_limit_still_checks_remaining_metadata_and_rolls_back(tmp_path):
    with _vault(
        tmp_path / "v.db", master_key=generate_master_key(), user_id="u", persona_id="p"
    ) as vault:
        first = vault.create(title="first", content="demo", reminder_mode="review")[
            "id"
        ]
        last = vault.create(title="last", content="demo")["id"]
        with vault.conn:
            vault.conn.execute(
                "UPDATE private_entries SET kind='letter' WHERE entry_token=?", (last,)
            )
        with pytest.raises(VaultIntegrityError):
            vault.claim_due(limit=1)
        assert vault.open(first)["reminder_state"] == "pending"


@pytest.mark.parametrize(
    "stamp",
    [
        "2026-01-01T12:00:00+00:68",
        "2026-01-01T12:00:00+01:60",
        "0001-01-01T00:01:00+01:00",
        "9999-12-31T23:59:00-02:00",
    ],
)
def test_invalid_or_overflowing_dates_stop_before_review(tmp_path, stamp):
    guard = _ReceiptGuard()
    with _vault(
        tmp_path / "v.db",
        master_key=generate_master_key(),
        user_id="u",
        persona_id="p",
        accountability_guard=guard,
    ) as vault:
        with pytest.raises(ValueError):
            vault.create(
                title="sample", content="demo", reminder_mode="date", review_at=stamp
            )
        assert not guard.calls


def test_due_listing_orders_metadata_without_fetching_bodies(tmp_path):
    with _vault(
        tmp_path / "v.db", master_key=generate_master_key(), user_id="u", persona_id="p"
    ) as vault:

        def create(stamp):
            return vault.create(
                title="sample", content="demo", reminder_mode="date", review_at=stamp
            )["id"]

        later = create("2030-01-01T12:00:00.1+0800")
        earlier = create("2030-01-01T04:00:00Z")
        review = vault.create(title="sample", content="demo", reminder_mode="review")[
            "id"
        ]

        def only_metadata(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and column in {"nonce", "ciphertext"}:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        vault.conn.set_authorizer(only_metadata)
        assert vault.envelope(review) == {"id": review, "sealed": True}
        assert len(vault.list_envelopes()) == 3
        instant = "2031-01-01T00:00:00Z"
        assert [r["id"] for r in vault.list_due(instant=instant)] == [
            review,
            earlier,
            later,
        ]
        assert [r["id"] for r in vault.claim_due(instant=instant, limit=2)] == [
            review,
            earlier,
        ]
        assert [r["id"] for r in vault.list_due(instant=instant)] == [later]


def test_metadata_opt_in_requires_a_real_boolean(tmp_path):
    with _vault(
        tmp_path / "v.db", master_key=generate_master_key(), user_id="u", persona_id="p"
    ) as vault:
        token = vault.create(title="sample", content="demo")["id"]
        with pytest.raises(TypeError):
            vault.envelope(token, include_private_metadata="false")
        with pytest.raises(TypeError):
            vault.list_envelopes(include_private_metadata="false")
        assert vault.envelope(token, include_private_metadata=True)["kind"] == "secret"


def test_legacy_upgrade_preserves_delivered_state_and_checks_every_row(tmp_path):
    path, key = tmp_path / "v.db", generate_master_key()
    first = _create_legacy_vault(path, key=key)
    with _database(path) as db:
        salt = db.execute("SELECT value FROM vault_meta WHERE key='salt'").fetchone()[0]
        second = _add_legacy_entry(db, derive_key(decode_master_key(key), salt))
        db.execute(
            "ALTER TABLE private_entries ADD COLUMN reminder_state TEXT DEFAULT 'pending'"
        )
        db.execute("ALTER TABLE private_entries ADD COLUMN last_delivered_at TEXT")
        db.execute(
            """UPDATE private_entries
               SET reminder_mode='date', review_at='2025-12-31T20:00:00-04:00',
                   reminder_state='delivered', last_delivered_at='2026-01-01T00:00:10Z'
               WHERE entry_token=?""",
            (second,),
        )
    with _vault(path, master_key=key, user_id="u", persona_id="p") as vault:
        assert vault.open(first)["reminder_state"] == "inactive"
        assert vault.open(second)["reminder_state"] == "delivered"
        assert vault.open(second)["review_at"] == "2026-01-01T00:00:00.000Z"
        assert vault.list_due(instant="2027-01-01T00:00:00Z") == []
    with _vault(path, master_key=key, user_id="u", persona_id="p") as vault:
        assert len(vault.list_envelopes()) == 2
        assert (
            vault.open(second)["accountability"]["classification"]
            == "legacy_unreviewed"
        )


def test_empty_legacy_database_cannot_prove_its_key(tmp_path):
    path, key = tmp_path / "v.db", generate_master_key()
    _create_legacy_vault(path, key=key)
    with _database(path) as db:
        db.execute("DELETE FROM private_entries")
        before = list(db.iterdump())
    with pytest.raises(VaultIntegrityError):
        _vault(path, master_key=key, user_id="u", persona_id="p")
    with _database(path) as db:
        assert list(db.iterdump()) == before
