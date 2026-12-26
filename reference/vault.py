"""Minimal encrypted, non-recallable persona vault.

Reference only. It intentionally contains no FTS, vector, recall, profile,
summary, API authentication, or production key-management integration.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import heapq
import hmac
import json
import os
import re
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from reference.accountability import (
    AccountabilityConfigurationError,
    AccountabilityError,
    AccountabilityGuard,
    AccountabilityReceipt,
    AccountabilityReviewError,
    receipt_payload,
    validate_receipt,
)

SCHEMA = "ai-private-space-v1"
KEY_CHECK_PLAINTEXT = b"ai-private-space-key-check-v1"
KINDS = frozenset({"secret", "letter", "reflection", "unfinished", "whisper"})
REMINDERS = frozenset({"never", "date", "review"})
REMINDER_STATES = frozenset({"inactive", "pending", "delivered", "dismissed"})
MAX_TITLE_BYTES = 4 * 1024
MAX_CONTENT_BYTES = 1024 * 1024
MAX_LIST_LIMIT = 100
# Listing or scheduling should never materialize every encrypted body.
_METADATA_COLUMNS = (
    "id, entry_token, kind, reminder_mode, reminder_state, review_at, "
    "last_delivered_at, metadata_tag, created_at, updated_at"
)
_TIMESTAMP = re.compile(
    r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})[Tt ](?P<time>[0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:[.,][0-9]{1,6})?)?)(?P<zone>Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)"
)
_ENTRY_TOKEN = re.compile(r"[0-9a-f]{32}\Z")


class VaultError(Exception):
    """Base error for vault operations."""


class VaultKeyError(VaultError):
    """The supplied key cannot authenticate this vault."""


class VaultIntegrityError(VaultError):
    """Authenticated vault data was modified or is incomplete."""


def now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def generate_master_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")


def decode_master_key(value: str | bytes) -> bytes:
    """Decode a canonical 32-byte key.

    Text values are URL-safe base64. Byte values are treated as raw key bytes,
    never as encoded text, so configuration mistakes fail instead of silently
    deriving a different vault key.
    """
    if isinstance(value, bytes):
        material = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("master key is empty")
        try:
            encoded = text.encode("ascii")
            encoded += b"=" * (-len(encoded) % 4)
            material = base64.b64decode(encoded, altchars=b"-_", validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
            raise ValueError("master key must be valid URL-safe base64") from exc
    else:
        raise TypeError("master key must be URL-safe base64 text or 32 raw bytes")
    if len(material) != 32:
        raise ValueError("master key must contain exactly 32 random bytes")
    return material


def derive_key(material: bytes, salt: bytes) -> bytes:
    return Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(material)


def _canonical_utc(value: str, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty ISO 8601 timestamp")
    match = _TIMESTAMP.fullmatch(value.strip())
    if not match:
        raise ValueError(f"{field} must be an ISO 8601 timestamp with timezone")
    # Normalize the supported ISO forms consistently on Python 3.10 and up.
    zone = match["zone"]
    if zone == "Z":
        zone = "+00:00"
    elif len(zone) == 3:
        zone += ":00"
    elif len(zone) == 5:
        zone = zone[:3] + ":" + zone[3:]
    clock, dot, fraction = match["time"].replace(",", ".").partition(".")
    if dot:
        clock += "." + fraction.ljust(6, "0")
    try:
        parsed = datetime.fromisoformat(match["date"] + "T" + clock + zone)
        utc = parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError(f"{field} is outside the valid date range") from None
    return utc.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _validated_identifier(value: str, *, field: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be text")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field} is required")
    if len(normalized.encode("utf-8")) > 256:
        raise ValueError(f"{field} is too long")
    return normalized


def _validated_text(value: str, *, field: str, maximum_bytes: int) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be text")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field} is required")
    if len(normalized.encode("utf-8")) > maximum_bytes:
        raise ValueError(f"{field} exceeds the {maximum_bytes}-byte limit")
    return normalized


def _validated_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise TypeError("limit must be an integer")
    if limit < 0 or limit > MAX_LIST_LIMIT:
        raise ValueError(f"limit must be between 0 and {MAX_LIST_LIMIT}")
    return limit


class PrivateVault(AbstractContextManager["PrivateVault"]):
    def __init__(
        self,
        path: str | Path,
        *,
        master_key: str | bytes,
        user_id: str,
        persona_id: str,
        accountability_guard: AccountabilityGuard | None = None,
    ):
        self.path = Path(path)
        self.user_id = _validated_identifier(user_id, field="user_id")
        self.persona_id = _validated_identifier(persona_id, field="persona_id")
        self.accountability_guard = accountability_guard
        self.conn: sqlite3.Connection | None = None
        self._key: bytes | None = None
        self._metadata_key: bytes | None = None

        material = decode_master_key(master_key)
        self._prepare_path()
        try:
            self.conn = sqlite3.connect(self.path, timeout=5.0)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA busy_timeout=5000")
            # Serialize initialization. Schema changes, ownership checks and
            # a legacy upgrade must all succeed before any change is committed.
            with self._write_transaction():
                new, legacy = self._init_schema()
                salt_row = self.conn.execute(
                    "SELECT value FROM vault_meta WHERE key='salt'"
                ).fetchone()
                if (
                    salt_row is None
                    or not isinstance(salt_row[0], bytes)
                    or not salt_row[0]
                ):
                    raise VaultIntegrityError("vault salt is missing or invalid")
                self._key = derive_key(material, salt_row[0])
                self._metadata_key = hmac.new(
                    self._key,
                    b"ai-private-space-metadata-key-v1",
                    hashlib.sha256,
                ).digest()
                self._verify_or_initialize_key_check(new=new, legacy=legacy)
                self._secure_database_permissions()
        except Exception:
            self._close_connection()
            self._key = None
            self._metadata_key = None
            raise

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        self._key = None
        self._metadata_key = None
        self._close_connection()

    def _close_connection(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def _require_connection(self) -> sqlite3.Connection:
        if self.conn is None or self._key is None or self._metadata_key is None:
            raise VaultError("vault is closed")
        return self.conn

    def _prepare_path(self) -> None:
        if self.path.is_symlink():
            raise PermissionError("vault path must not be a symbolic link")
        parent_existed = self.path.parent.exists()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                if not parent_existed:
                    os.chmod(self.path.parent, 0o700)
                elif self.path.parent.stat().st_mode & 0o077:
                    raise PermissionError(
                        "an existing vault directory must be owner-only (0700)"
                    )
            except OSError as exc:
                raise PermissionError("cannot secure the vault directory") from exc

    def _secure_database_permissions(self) -> None:
        if os.name != "posix":
            return
        try:
            os.chmod(self.path, 0o600)
            if self.path.stat().st_mode & 0o077:
                raise PermissionError("vault database permissions are too broad")
        except OSError as exc:
            raise PermissionError("cannot secure the vault database") from exc

    @contextmanager
    def _write_transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.conn
        if conn is None:
            raise VaultError("vault is closed")
        if conn.in_transaction:
            raise VaultError("vault already has an active transaction")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def _init_schema(self) -> tuple[bool, bool]:
        """Return (new database, pre-authentication legacy schema)."""
        if self.conn is None:
            raise VaultError("vault connection is not available")
        tables = {
            row[0]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'"
            )
        }
        new = not tables
        if not new and not {"vault_meta", "private_entries"}.issubset(tables):
            raise VaultIntegrityError("vault schema is incomplete")
        # executescript() can implicitly commit an existing transaction.
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vault_meta (
              key TEXT PRIMARY KEY,
              value BLOB NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS private_entries (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              entry_token TEXT NOT NULL UNIQUE,
              kind TEXT NOT NULL,
              reminder_mode TEXT NOT NULL,
              reminder_state TEXT NOT NULL DEFAULT 'pending',
              review_at TEXT,
              last_delivered_at TEXT,
              nonce BLOB NOT NULL,
              ciphertext BLOB NOT NULL,
              metadata_tag BLOB,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );
            """
        )
        columns = {
            str(row["name"])
            for row in self.conn.execute("PRAGMA table_info(private_entries)")
        }
        required = {
            "id",
            "entry_token",
            "kind",
            "reminder_mode",
            "review_at",
            "nonce",
            "ciphertext",
            "created_at",
            "updated_at",
        }
        if not required.issubset(columns):
            raise VaultIntegrityError("vault entry schema is incomplete")
        migrations = {
            "reminder_state": (
                "ALTER TABLE private_entries "
                "ADD COLUMN reminder_state TEXT NOT NULL DEFAULT 'pending'"
            ),
            "last_delivered_at": (
                "ALTER TABLE private_entries ADD COLUMN last_delivered_at TEXT"
            ),
            "metadata_tag": (
                "ALTER TABLE private_entries ADD COLUMN metadata_tag BLOB"
            ),
        }
        legacy = not new and "metadata_tag" not in columns
        if not legacy and not columns.issuperset(migrations):
            raise VaultIntegrityError("vault reminder schema is incomplete")
        for column, statement in migrations.items():
            if column not in columns:
                self.conn.execute(statement)
        self.conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_private_due
            ON private_entries(reminder_state, reminder_mode, review_at)
            """
        )

        identity_hash = hashlib.sha256(
            f"{self.user_id}\0{self.persona_id}".encode()
        ).digest()
        if new:
            self.conn.executemany(
                "INSERT INTO vault_meta(key,value) VALUES(?,?)",
                [("salt", os.urandom(16)), ("identity_hash", identity_hash)],
            )
        else:
            row = self.conn.execute(
                "SELECT value FROM vault_meta WHERE key='identity_hash'"
            ).fetchone()
            if row is None or not isinstance(row[0], bytes):
                raise VaultIntegrityError("vault identity is missing or invalid")
            if not hmac.compare_digest(row[0], identity_hash):
                raise ValueError("vault belongs to another user/persona")
        return new, legacy

    def _key_check_aad(self) -> bytes:
        return (f"{SCHEMA}|key-check|{self.user_id}|{self.persona_id}").encode()

    def _verify_or_initialize_key_check(self, *, new: bool, legacy: bool) -> None:
        conn = self._require_connection()
        nonce_row = conn.execute(
            "SELECT value FROM vault_meta WHERE key='key_check_nonce'"
        ).fetchone()
        ciphertext_row = conn.execute(
            "SELECT value FROM vault_meta WHERE key='key_check_ciphertext'"
        ).fetchone()
        if (nonce_row is None) != (ciphertext_row is None):
            raise VaultIntegrityError("vault key-check metadata is incomplete")

        if nonce_row is not None and ciphertext_row is not None:
            if legacy or not all(
                isinstance(r[0], bytes) for r in (nonce_row, ciphertext_row)
            ):
                raise VaultIntegrityError("vault key-check metadata is inconsistent")
            try:
                plaintext = AESGCM(self._key).decrypt(
                    bytes(nonce_row[0]),
                    bytes(ciphertext_row[0]),
                    self._key_check_aad(),
                )
            except ValueError as exc:
                raise VaultIntegrityError("invalid key-check record") from exc
            except InvalidTag as exc:
                raise VaultKeyError("wrong master key or modified vault") from exc
            if not hmac.compare_digest(plaintext, KEY_CHECK_PLAINTEXT):
                raise VaultKeyError("wrong master key or modified vault")
            return

        if not new:
            if not legacy:
                raise VaultIntegrityError("vault key-check metadata is missing")
            first_entry = conn.execute(
                "SELECT * FROM private_entries ORDER BY id LIMIT 1"
            ).fetchone()
            if first_entry is None:
                raise VaultIntegrityError("empty legacy vault has no key proof")
            try:
                self._decrypt_row_raw(first_entry)
            except (InvalidTag, ValueError, TypeError) as exc:
                raise VaultKeyError(
                    "cannot authenticate a legacy vault with this master key"
                ) from exc
            self._migrate_metadata_tags(first_entry)

        nonce = os.urandom(12)
        ciphertext = AESGCM(self._key).encrypt(
            nonce,
            KEY_CHECK_PLAINTEXT,
            self._key_check_aad(),
        )
        conn.executemany(
            "INSERT INTO vault_meta(key,value) VALUES(?,?)",
            [("key_check_nonce", nonce), ("key_check_ciphertext", ciphertext)],
        )

    def _aad(self, token: str, kind: str) -> bytes:
        return (f"{SCHEMA}|{self.user_id}|{self.persona_id}|{token}|{kind}").encode()

    def _metadata_payload(self, values: dict[str, Any]) -> bytes:
        payload = {
            "schema": SCHEMA,
            "entry_token": values["entry_token"],
            "kind": values["kind"],
            "reminder_mode": values["reminder_mode"],
            "reminder_state": values["reminder_state"],
            "review_at": values.get("review_at"),
            "last_delivered_at": values.get("last_delivered_at"),
            "created_at": values["created_at"],
            "updated_at": values["updated_at"],
        }
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    def _metadata_tag_for(self, values: dict[str, Any]) -> bytes:
        if self._metadata_key is None:
            raise VaultError("vault is closed")
        return hmac.new(
            self._metadata_key,
            self._metadata_payload(values),
            hashlib.sha256,
        ).digest()

    def _verify_metadata(self, row: sqlite3.Row) -> None:
        if row["kind"] not in KINDS:
            raise VaultIntegrityError("entry kind is invalid")
        if row["reminder_mode"] not in REMINDERS:
            raise VaultIntegrityError("entry reminder mode is invalid")
        if row["reminder_state"] not in REMINDER_STATES:
            raise VaultIntegrityError("entry reminder state is invalid")
        stored = row["metadata_tag"]
        if not isinstance(stored, bytes):
            raise VaultIntegrityError(
                "entry metadata authentication is missing or invalid"
            )
        try:
            expected = self._metadata_tag_for(dict(row))
        except (TypeError, ValueError):
            raise VaultIntegrityError("invalid entry metadata") from None
        if not hmac.compare_digest(stored, expected):
            raise VaultIntegrityError("entry metadata authentication failed")

    def _migrate_metadata_tags(self, first_entry: sqlite3.Row) -> None:
        """Upgrade a verified legacy schema inside the opening transaction."""
        conn = self._require_connection()
        # Page by primary key so updates never alter an active scan. The first
        # entry was already authenticated as proof of ownership of this key.
        row = first_entry
        while row is not None:
            values = dict(row)
            if (
                values["kind"] not in KINDS
                or values["reminder_mode"] not in REMINDERS
                or values["reminder_state"] not in REMINDER_STATES
            ):
                raise VaultIntegrityError("invalid legacy entry metadata")
            try:
                if row is not first_entry:
                    self._decrypt_row_raw(row)
                if values["reminder_mode"] == "date":
                    values["review_at"] = _canonical_utc(
                        values["review_at"], field="review_at"
                    )
                else:
                    values["review_at"] = None
                if values["reminder_mode"] == "never":
                    values["reminder_state"] = "inactive"
                if values["last_delivered_at"] is not None:
                    values["last_delivered_at"] = _canonical_utc(
                        values["last_delivered_at"], field="last_delivered_at"
                    )
            except (InvalidTag, ValueError, TypeError) as exc:
                raise VaultIntegrityError("invalid legacy entry") from exc
            conn.execute(
                """
                UPDATE private_entries
                SET reminder_state=?,review_at=?,last_delivered_at=?,metadata_tag=?
                WHERE id=?
                """,
                (
                    values["reminder_state"],
                    values["review_at"],
                    values["last_delivered_at"],
                    self._metadata_tag_for(values),
                    row["id"],
                ),
            )
            row = conn.execute(
                "SELECT * FROM private_entries WHERE id > ? ORDER BY id LIMIT 1",
                (row["id"],),
            ).fetchone()

    def _validated_token(self, entry_id: str) -> str:
        if not isinstance(entry_id, str) or not _ENTRY_TOKEN.fullmatch(entry_id):
            raise ValueError("entry id must be an opaque 32-character token")
        return entry_id

    def _row_for(self, entry_id: str, *, with_body: bool = False) -> sqlite3.Row:
        conn = self._require_connection()
        token = self._validated_token(entry_id)
        columns = _METADATA_COLUMNS + (", nonce, ciphertext" if with_body else "")
        row = conn.execute(
            f"SELECT {columns} FROM private_entries WHERE entry_token=?",
            (token,),
        ).fetchone()
        if row is None:
            raise KeyError(entry_id)
        self._verify_metadata(row)
        return row

    def _decrypt_row_raw(self, row: sqlite3.Row) -> dict[str, Any]:
        if self._key is None:
            raise VaultError("vault is closed")
        if not isinstance(row["nonce"], bytes) or not isinstance(
            row["ciphertext"], bytes
        ):
            raise VaultIntegrityError("invalid stored entry")
        plaintext = AESGCM(self._key).decrypt(
            row["nonce"],
            row["ciphertext"],
            self._aad(str(row["entry_token"]), str(row["kind"])),
        )
        data = json.loads(plaintext.decode("utf-8"))
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("title"), str)
            or not isinstance(data.get("content"), str)
        ):
            raise VaultIntegrityError("entry plaintext has an invalid structure")
        accountability = data.get("accountability")
        if accountability is None:
            data["accountability"] = {
                "version": 0,
                "classification": "legacy_unreviewed",
                "correlation_id": None,
                "ordinary_record_ref": None,
            }
        elif not isinstance(accountability, dict):
            raise VaultIntegrityError("entry accountability receipt is invalid")
        else:
            try:
                correlation_id = accountability.get("correlation_id")
                if not isinstance(correlation_id, str):
                    raise AccountabilityReviewError(
                        "stored accountability correlation id is invalid"
                    )
                receipt = AccountabilityReceipt(
                    classification=accountability.get("classification"),
                    correlation_id=correlation_id,
                    ordinary_record_ref=accountability.get("ordinary_record_ref"),
                )
                validated = validate_receipt(
                    receipt,
                    expected_correlation_id=correlation_id,
                )
                if accountability.get("version") != 1:
                    raise AccountabilityReviewError(
                        "stored accountability receipt version is invalid"
                    )
                data["accountability"] = receipt_payload(validated)
            except AccountabilityError as exc:
                raise VaultIntegrityError(
                    "entry accountability receipt is invalid"
                ) from exc
        return data

    def _review_accountability(
        self,
        *,
        title: str,
        content: str,
        kind: str,
    ) -> dict[str, str | int | None]:
        guard = self.accountability_guard
        if guard is None:
            raise AccountabilityConfigurationError(
                "private writes require a trusted accountability guard"
            )
        correlation_id = uuid.uuid4().hex
        try:
            receipt = guard.review_and_record(
                correlation_id=correlation_id,
                title=title,
                content=content,
                kind=kind,
            )
        except Exception:  # noqa: BLE001, S110
            # Raise outside the handler so provider details are not chained
            # into tracebacks or retained as an exception context.
            pass
        else:
            return receipt_payload(
                validate_receipt(receipt, expected_correlation_id=correlation_id)
            )
        raise AccountabilityReviewError("accountability guard failed")

    def _make_envelope(
        self,
        row: sqlite3.Row,
        *,
        include_private_metadata: bool,
    ) -> dict[str, Any]:
        if not isinstance(include_private_metadata, bool):
            raise TypeError("include_private_metadata must be a boolean")
        envelope: dict[str, Any] = {
            "id": str(row["entry_token"]),
            "sealed": True,
        }
        if include_private_metadata:
            envelope.update(
                {
                    "kind": str(row["kind"]),
                    "reminder_mode": str(row["reminder_mode"]),
                    "reminder_state": str(row["reminder_state"]),
                    "review_at": row["review_at"],
                    "created_at": str(row["created_at"]),
                }
            )
        return envelope

    def create(
        self,
        *,
        title: str,
        content: str,
        kind: str = "secret",
        reminder_mode: str = "never",
        review_at: str | None = None,
    ) -> dict[str, Any]:
        conn = self._require_connection()
        title = _validated_text(
            title,
            field="title",
            maximum_bytes=MAX_TITLE_BYTES,
        )
        content = _validated_text(
            content,
            field="content",
            maximum_bytes=MAX_CONTENT_BYTES,
        )
        if kind not in KINDS:
            raise ValueError("unsupported kind")
        if reminder_mode not in REMINDERS:
            raise ValueError("unsupported reminder mode")
        if reminder_mode == "date":
            if review_at is None:
                raise ValueError("review_at is required for date reminders")
            review_at = _canonical_utc(review_at, field="review_at")
        elif review_at is not None:
            raise ValueError("review_at is only valid for date reminders")

        accountability = self._review_accountability(
            title=title,
            content=content,
            kind=kind,
        )
        token = uuid.uuid4().hex
        nonce = os.urandom(12)
        now = now_iso()
        reminder_state = "inactive" if reminder_mode == "never" else "pending"
        plaintext = json.dumps(
            {
                "title": title,
                "content": content,
                "accountability": accountability,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        ciphertext = AESGCM(self._key).encrypt(
            nonce,
            plaintext,
            self._aad(token, kind),
        )
        values: dict[str, Any] = {
            "entry_token": token,
            "kind": kind,
            "reminder_mode": reminder_mode,
            "reminder_state": reminder_state,
            "review_at": review_at,
            "last_delivered_at": None,
            "created_at": now,
            "updated_at": now,
        }
        metadata_tag = self._metadata_tag_for(values)
        with conn:
            conn.execute(
                """
                INSERT INTO private_entries(
                  entry_token,kind,reminder_mode,reminder_state,review_at,
                  last_delivered_at,nonce,ciphertext,metadata_tag,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    token,
                    kind,
                    reminder_mode,
                    reminder_state,
                    review_at,
                    None,
                    nonce,
                    ciphertext,
                    metadata_tag,
                    now,
                    now,
                ),
            )
        return self.envelope(token)

    def envelope(
        self,
        entry_id: str,
        *,
        include_private_metadata: bool = False,
    ) -> dict[str, Any]:
        row = self._row_for(entry_id)
        return self._make_envelope(
            row,
            include_private_metadata=include_private_metadata,
        )

    def list_envelopes(
        self,
        *,
        limit: int = 50,
        include_private_metadata: bool = False,
    ) -> list[dict[str, Any]]:
        conn = self._require_connection()
        limit = _validated_limit(limit)
        if limit == 0:
            return []
        rows = conn.execute(
            f"SELECT {_METADATA_COLUMNS} FROM private_entries ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        envelopes = []
        for row in rows:
            self._verify_metadata(row)
            envelopes.append(
                self._make_envelope(
                    row,
                    include_private_metadata=include_private_metadata,
                )
            )
        return envelopes

    def _due_rows(self, instant: str, limit: int) -> list[sqlite3.Row]:
        conn = self._require_connection()

        def pending() -> Iterator[sqlite3.Row]:
            for row in conn.execute(f"SELECT {_METADATA_COLUMNS} FROM private_entries"):
                # Check even excluded rows, including those beyond the limit.
                self._verify_metadata(row)
                if row["reminder_state"] != "pending":
                    continue
                if row["reminder_mode"] == "review" or (
                    row["reminder_mode"] == "date"
                    and row["review_at"] is not None
                    and row["review_at"] <= instant
                ):
                    yield row

        return heapq.nsmallest(
            limit, pending(), key=lambda row: (row["review_at"] or "", row["id"])
        )

    def list_due(
        self,
        *,
        instant: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        limit = _validated_limit(limit)
        if limit == 0:
            return []
        canonical_instant = (
            now_iso() if instant is None else _canonical_utc(instant, field="instant")
        )
        return [
            {**self._make_envelope(row, include_private_metadata=False), "due": True}
            for row in self._due_rows(canonical_instant, limit)
        ]

    def claim_due(
        self,
        *,
        instant: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Atomically mark due reminders delivered and return minimal envelopes."""
        conn = self._require_connection()
        limit = _validated_limit(limit)
        if limit == 0:
            return []
        canonical_instant = (
            now_iso() if instant is None else _canonical_utc(instant, field="instant")
        )
        with self._write_transaction():
            now = now_iso()
            due_rows = self._due_rows(canonical_instant, limit)
            claimed: list[dict[str, Any]] = []
            for row in due_rows:
                values = dict(row)
                values["reminder_state"] = "delivered"
                values["last_delivered_at"] = now
                values["updated_at"] = now
                tag = self._metadata_tag_for(values)
                conn.execute(
                    """
                    UPDATE private_entries
                    SET reminder_state='delivered',last_delivered_at=?,updated_at=?,metadata_tag=?
                    WHERE entry_token=? AND reminder_state='pending'
                    """,
                    (now, now, tag, row["entry_token"]),
                )
                claimed.append(
                    {
                        **self._make_envelope(
                            row,
                            include_private_metadata=False,
                        ),
                        "due": True,
                    }
                )
        return claimed

    def snooze_reminder(self, entry_id: str, *, review_at: str) -> None:
        self._update_reminder(
            entry_id, review_at=_canonical_utc(review_at, field="review_at")
        )

    def dismiss_reminder(self, entry_id: str) -> None:
        self._update_reminder(entry_id, review_at=None)

    def _update_reminder(self, entry_id: str, *, review_at: str | None) -> None:
        # The read and update must observe the same reminder state, including
        # when another worker claims or snoozes the reminder at the same time.
        with self._write_transaction() as conn:
            values = dict(self._row_for(entry_id))
            values["updated_at"] = now_iso()
            if review_at is None:
                values["reminder_state"] = "dismissed"
            else:
                values.update(
                    reminder_mode="date",
                    reminder_state="pending",
                    review_at=review_at,
                    last_delivered_at=None,
                )
            values["metadata_tag"] = self._metadata_tag_for(values)
            conn.execute(
                """
                UPDATE private_entries
                SET reminder_mode=:reminder_mode, reminder_state=:reminder_state,
                    review_at=:review_at, last_delivered_at=:last_delivered_at,
                    updated_at=:updated_at, metadata_tag=:metadata_tag
                WHERE entry_token=:entry_token
                """,
                values,
            )

    def open(self, entry_id: str) -> dict[str, Any]:
        row = self._row_for(entry_id, with_body=True)
        try:
            data = self._decrypt_row_raw(row)
        except (InvalidTag, ValueError, TypeError) as exc:
            raise VaultIntegrityError("entry authentication failed") from exc
        return {
            **self._make_envelope(row, include_private_metadata=True),
            **data,
            "sealed": False,
        }
