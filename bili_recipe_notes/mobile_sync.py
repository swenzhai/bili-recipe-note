from __future__ import annotations

from .output_layout import DISH_PLAN_FILE_NAME, iter_output_folders, source_output_folder
import hashlib
import hmac
import ipaddress
import json
import secrets
import shutil
import sqlite3
import threading
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import quote
from .config import load_config
from .data_paths import state_dir, resolve_stored_path, relocate_value, relocation_key, ensure_data_layout
from . import link_only, sync_identity
from .cover_policy import has_manually_approved_cover
from .dish_info import DISH_INFO_FILE_NAME, READING_INFO_FILE_NAME, load_dish_info
from .file_cache import file_fingerprint, fingerprint_is_stable, read_json_cached
from .frame_notes import display_frame_notes
from .transcript_notes import display_transcript_notes
from .review_policy import AI_REVIEW_FILE_NAME, get_review_state, pending_item_ids, resolve_recipe_visibility
from .reading_review import reading_dependencies, reading_document
from .sync_common import (
    SCHEMA_VERSION, DATABASE_SCHEMA_VERSION, PROTOCOL_VERSION, MAX_SYNC_OPERATIONS, MAX_SYNC_CHANGES,
    MAX_PRACTICE_PHOTO_BYTES, PAIRING_TTL_MINUTES, DEVICE_SEEN_INTERVAL_SECONDS, DATABASE_FILE_NAME,
    MEDIA_DIR_NAME, SYNC_META_FILE_NAME, RECIPE_NAMESPACE, ALLOWED_OUTCOMES, LEGACY_CAPABILITIES,
    SUPPORTED_CAPABILITIES, MobileSyncError, AuthenticationError, ValidationError, VisibilityStateError,
    utc_now, _canonical_json, normalize_source_url,
)
from .sync_index import _read_object, _sha256_file, RecipeIndex
from .sync_meals import MealOperations
from .sync_practices import PracticeOperations


@dataclass(frozen=True)
class PairingCredential:
    server_id: str
    base_url: str
    pairing_token: str
    expires_at: str

    def qr_payload(self) -> str:
        return json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "server_id": self.server_id,
                "base_url": self.base_url.rstrip("/"),
                "pairing_token": self.pairing_token,
                "expires_at": self.expires_at,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_private_client(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return True  # ASGI test clients use a name instead of a numeric address.
    return bool(address.is_private or address.is_loopback or address.is_link_local)


@dataclass(frozen=True)
class _RecipeCandidate:
    folder: Path
    recipe_id: str
    payload: dict[str, Any]
    assets: list[dict[str, Any]]
    content_hash: str
    dependencies: tuple[Path, ...]
    fingerprint: tuple[Any, ...]
    review_state: dict[str, Any]
    modified_ns: int
    score: int


def _visibility_states(
    out_dir: Path,
    database_path: Path,
    folders: Iterable[str | Path] | None,
    project_root: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Read menu decisions without initializing, migrating, or writing a DB."""

    try:
        return _read_visibility_states(out_dir, database_path, folders, project_root)
    except (sqlite3.Error, OSError) as exc:
        raise VisibilityStateError(f"无法读取来源分类与菜单状态，已停止展示以避免误公开隐藏内容：{exc}") from exc


def _paths_current(connection: sqlite3.Connection, key: str) -> bool:
    return connection.execute("SELECT 1 FROM meta WHERE key='relocated_paths' AND value=?", (key,)).fetchone() is not None


def _read_visibility_states(
    out_dir: Path,
    database_path: Path,
    folders: Iterable[str | Path] | None,
    project_root: str | Path | None = None,
) -> dict[str, dict[str, Any]]:

    selected = [Path(folder).expanduser().resolve() for folder in folders] if folders is not None else [
        folder for folder in sorted(iter_output_folders(out_dir))
        if (folder / "recipe.json").is_file() and not (folder / "recipe.json").is_symlink()
    ]
    if not selected:
        return {}
    inputs = {}
    for folder in selected:
        source = str(_read_object(folder / "recipe.json").get("source_url") or "")
        identity = _read_object(folder / SYNC_META_FILE_NAME).get("recipe_id")
        inputs[str(folder)] = (source, identity)
    by_folder: dict[str, dict[str, Any]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    source_classes: dict[str, str] = {}
    if file_fingerprint(database_path) is not None:
        uri = "file:" + quote(str(database_path.resolve()), safe="/") + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")
            tables = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'meta' in tables:
                owners = sync_identity.owners(connection)
                if owners:
                    inputs = {path: (source, sync_identity.resolved_id(owners, identity, source))
                              for path, (source, identity) in inputs.items()}
            # Legacy and freshly moved libraries can still contain relative paths.
            # Only use the absolute-path index after their mappings have been applied.
            current = 'meta' in tables and _paths_current(connection, relocation_key(project_root))
            small = len(inputs) <= 250
            if "recipes" in tables:
                columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(recipes)")}
                publication = "published" if "published" in columns else "1 AS published"
                sql = f"SELECT id,output_folder,{publication} FROM recipes"
                params = []
                if current and small:
                    placeholders = ','.join('?' for _ in inputs)
                    sql += f" WHERE output_folder IN ({placeholders}) OR id IN ({placeholders})"
                    params = [*inputs, *(str(identity or '') for _, identity in inputs.values())]
                for row in connection.execute(sql, params):
                    state = dict(row)
                    path = state["output_folder"]
                    by_folder[path if current else str(resolve_stored_path(path, project_root))] = state
                    by_id[str(state["id"])] = state
            if "video_sources" in tables:
                sql = "SELECT source_key,classification FROM video_sources"
                params = []
                if small:
                    params = [normalize_source_url(url) for url, _ in inputs.values()]
                    sql += " WHERE source_key IN (" + ','.join('?' for _ in params) + ")"
                source_classes = {
                    str(row["source_key"]): str(row["classification"])
                    for row in connection.execute(sql, params)
                }
    only_links = link_only.records(out_dir)
    results = {}
    for folder in selected:
        source, identity = inputs[str(folder)]
        stored = by_folder.get(str(folder)) or by_id.get(str(identity or ""))
        published = bool(stored["published"]) if stored else True
        classification = source_classes.get(normalize_source_url(source))
        if link_only.reason_for(only_links, source):
            classification = 'non_recipe'
        state = resolve_recipe_visibility(folder, source_classification=classification, published=published)
        results[str(folder)] = {
            **state,
            "published": published,
            "source_classification": classification,
            "recipe_id": str(stored["id"]) if stored else identity,
        }
    return results


def recipe_visibility_states(
    out_dir: str | Path,
    folders: Iterable[str | Path] | None = None,
    project_root: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    root = Path(project_root or Path.cwd()).expanduser().resolve()
    outputs = Path(out_dir).expanduser()
    outputs = outputs.resolve() if outputs.is_absolute() else (root / outputs).resolve()
    return _visibility_states(outputs, state_dir(root) / DATABASE_FILE_NAME, folders, root)


class MobileSyncStore(RecipeIndex, MealOperations, PracticeOperations):
    """Server-side source of truth for mobile pairing and offline synchronization."""

    def __init__(
        self,
        project_root: str | Path | None = None,
        *,
        out_dir: str | Path | None = None,
        database_path: str | Path | None = None,
    ) -> None:
        self.project_root = Path(project_root or Path.cwd()).expanduser().resolve()
        configured_out = out_dir if out_dir is not None else load_config(self.project_root).out_dir
        output_path = Path(configured_out).expanduser()
        self.out_dir = output_path.resolve() if output_path.is_absolute() else (self.project_root / output_path).resolve()
        config_dir = state_dir(self.project_root)
        config_dir.mkdir(parents=True, exist_ok=True)
        self.database_path = Path(database_path).resolve() if database_path else config_dir / DATABASE_FILE_NAME
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.media_dir = config_dir / MEDIA_DIR_NAME
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._index_lock = threading.Lock()
        self._recipe_candidates: dict[Path, _RecipeCandidate] = {}
        ensure_data_layout(self.project_root)
        self._initialize()
        self._relocate_database_paths()

    def _relocate_database_paths(self) -> None:
        """Keep practice photos and unpublished items usable after moving data."""
        key = relocation_key(self.project_root)
        with self._connect() as connection:
            if _paths_current(connection, key):
                return
        with self._write_connection() as connection:
            if _paths_current(connection, key):
                return
            for table, column in (("recipes", "output_folder"), ("admin_recipe_cards", "output_folder"), ("assets", "path")):
                rows = connection.execute(f"SELECT rowid,{column} FROM {table}").fetchall()
                values = relocate_value([value for _, value in rows], self.project_root)
                for (rowid, value), updated in zip(rows, values):
                    if value != updated:
                        connection.execute(f"UPDATE {table} SET {column}=? WHERE rowid=?", (updated, rowid))
            connection.execute("INSERT OR REPLACE INTO meta VALUES('relocated_paths',?)", (key,))

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=15.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 15000")
        return connection

    @contextmanager
    def _write_connection(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def _initialize(self) -> None:
        with self._lock, self._connect() as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > DATABASE_SCHEMA_VERSION:
                raise MobileSyncError(f"Unsupported mobile sync database version: {version}")
            if 0 < version < DATABASE_SCHEMA_VERSION:
                timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                backup_path = self.database_path.with_name(
                    f"{self.database_path.stem}.before-v{version}-to-v{DATABASE_SCHEMA_VERSION}-{timestamp}.bak"
                )
                with sqlite3.connect(backup_path) as backup:
                    connection.backup(backup)
            connection.executescript(
                """
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, revoked_at TEXT
                );
                CREATE TABLE IF NOT EXISTS pairing_tokens (
                    token_hash TEXT PRIMARY KEY, expires_at TEXT NOT NULL, used_at TEXT
                );
                CREATE TABLE IF NOT EXISTS recipes (
                    id TEXT PRIMARY KEY, output_folder TEXT NOT NULL, payload_json TEXT NOT NULL,
                    content_hash TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT, revision INTEGER NOT NULL,
                    published INTEGER NOT NULL DEFAULT 1, recommended INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS admin_recipe_cards (
                    id TEXT PRIMARY KEY, output_folder TEXT NOT NULL, hidden INTEGER NOT NULL, card_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS video_sources (
                    source_key TEXT PRIMARY KEY, source_url TEXT NOT NULL,
                    creator_name TEXT, title TEXT, classification TEXT NOT NULL,
                    recipe_id TEXT, batch_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_video_sources_classification
                    ON video_sources(classification, updated_at DESC);
                CREATE TABLE IF NOT EXISTS assets (
                    sha256 TEXT PRIMARY KEY, recipe_id TEXT, path TEXT NOT NULL, mime_type TEXT NOT NULL,
                    byte_size INTEGER NOT NULL, kind TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS practice_logs (
                    id TEXT PRIMARY KEY, recipe_id TEXT NOT NULL, device_id TEXT NOT NULL,
                    cooked_on TEXT NOT NULL, outcome TEXT, rating INTEGER, notes TEXT NOT NULL,
                    photo_sha256 TEXT, version INTEGER NOT NULL, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, deleted_at TEXT
                );
                CREATE TABLE IF NOT EXISTS conflicts (
                    id TEXT PRIMARY KEY, entity_id TEXT NOT NULL, device_id TEXT NOT NULL,
                    incoming_json TEXT NOT NULL, server_json TEXT NOT NULL, created_at TEXT NOT NULL,
                    resolved_at TEXT, resolution TEXT
                );
                CREATE TABLE IF NOT EXISTS operation_receipts (
                    op_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, result_json TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS change_log (
                    revision INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL,
                    action TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_changes_entity ON change_log(entity_type, entity_id);
                CREATE INDEX IF NOT EXISTS idx_practice_recipe ON practice_logs(recipe_id, cooked_on DESC);
                CREATE INDEX IF NOT EXISTS idx_conflicts_open ON conflicts(resolved_at, created_at);
                CREATE TABLE IF NOT EXISTS meal_plans (
                    id TEXT PRIMARY KEY, payload_json TEXT NOT NULL, version INTEGER NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT
                );
                CREATE TABLE IF NOT EXISTS meal_orders (
                    id TEXT PRIMARY KEY, status TEXT NOT NULL, version INTEGER NOT NULL, epoch INTEGER NOT NULL,
                    created_at TEXT NOT NULL, completed_at TEXT, phase TEXT NOT NULL DEFAULT 'ordering',
                    chef_device_id TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_single_active_meal
                    ON meal_orders(status) WHERE status='active';
                CREATE TABLE IF NOT EXISTS meal_selections (
                    order_id TEXT NOT NULL, device_id TEXT NOT NULL, recipe_id TEXT NOT NULL,
                    quantity REAL NOT NULL, note TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY(order_id, device_id, recipe_id),
                    FOREIGN KEY(order_id) REFERENCES meal_orders(id),
                    FOREIGN KEY(device_id) REFERENCES devices(id)
                );
                CREATE TABLE IF NOT EXISTS meal_dish_states (
                    order_id TEXT NOT NULL, recipe_id TEXT NOT NULL, sort_order INTEGER NOT NULL,
                    completed INTEGER NOT NULL, updated_at TEXT NOT NULL,
                    prep_completed INTEGER NOT NULL DEFAULT 0,
                    cook_completed INTEGER NOT NULL DEFAULT 0,
                    served INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(order_id, recipe_id), FOREIGN KEY(order_id) REFERENCES meal_orders(id)
                );
                CREATE INDEX IF NOT EXISTS idx_meal_selections_order ON meal_selections(order_id, recipe_id);
                """
            )
            recipe_columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(recipes)")}
            if "published" not in recipe_columns:
                connection.execute("ALTER TABLE recipes ADD COLUMN published INTEGER NOT NULL DEFAULT 1")
            if "recommended" not in recipe_columns:
                connection.execute("ALTER TABLE recipes ADD COLUMN recommended INTEGER NOT NULL DEFAULT 0")
            order_columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(meal_orders)")}
            if "phase" not in order_columns:
                connection.execute("ALTER TABLE meal_orders ADD COLUMN phase TEXT NOT NULL DEFAULT 'ordering'")
            if "chef_device_id" not in order_columns:
                connection.execute("ALTER TABLE meal_orders ADD COLUMN chef_device_id TEXT")
            dish_state_columns = {
                str(row["name"]) for row in connection.execute("PRAGMA table_info(meal_dish_states)")
            }
            if "prep_completed" not in dish_state_columns:
                connection.execute(
                    "ALTER TABLE meal_dish_states ADD COLUMN prep_completed INTEGER NOT NULL DEFAULT 0"
                )
            if "cook_completed" not in dish_state_columns:
                connection.execute(
                    "ALTER TABLE meal_dish_states ADD COLUMN cook_completed INTEGER NOT NULL DEFAULT 0"
                )
                connection.execute("UPDATE meal_dish_states SET cook_completed=completed")
            if "served" not in dish_state_columns:
                connection.execute("ALTER TABLE meal_dish_states ADD COLUMN served INTEGER NOT NULL DEFAULT 0")
            from . import catalog, kitchen
            catalog.initialize(connection)
            kitchen.initialize(connection)
            connection.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('revision', '0')")
            connection.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('server_id', ?)", (str(uuid.uuid4()),))
            connection.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('self_join_enabled', '1')")
            self._install_recipe_log_compaction(connection)
            if version < 8:
                self._deduplicate_recipe_changes(connection)
            if version != DATABASE_SCHEMA_VERSION:
                connection.execute(f"PRAGMA user_version = {DATABASE_SCHEMA_VERSION}")
            if not connection.execute("SELECT 1 FROM meta WHERE key='canonical_sources_v1'").fetchone():
                rows = connection.execute('SELECT source_key,source_url,updated_at FROM video_sources ORDER BY updated_at').fetchall()
                for row in rows:
                    canonical = normalize_source_url(row['source_url'])
                    if canonical and canonical != row['source_key']:
                        connection.execute('DELETE FROM video_sources WHERE source_key=? AND updated_at<=?', (canonical, row['updated_at']))
                        connection.execute('UPDATE OR IGNORE video_sources SET source_key=? WHERE source_key=?', (canonical, row['source_key']))
                        connection.execute('DELETE FROM video_sources WHERE source_key=?', (row['source_key'],))
                connection.execute("INSERT INTO meta(key,value) VALUES ('canonical_sources_v1','1')")
        self._migrate_legacy_meal_plans()

    @staticmethod
    def _install_recipe_log_compaction(connection: sqlite3.Connection) -> None:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='compact_recipe_changes'").fetchone():
            return
        connection.execute("""
            CREATE TRIGGER compact_recipe_changes AFTER INSERT ON change_log
            WHEN NEW.entity_type = 'recipe'
            BEGIN
                DELETE FROM change_log WHERE entity_type='recipe' AND entity_id=NEW.entity_id
                    AND revision < NEW.revision;
            END
        """)
        connection.execute("""
            DELETE FROM change_log WHERE entity_type='recipe' AND revision NOT IN (
                SELECT MAX(revision) FROM change_log WHERE entity_type='recipe' GROUP BY entity_id
            )
        """)

    @staticmethod
    def _deduplicate_recipe_changes(connection: sqlite3.Connection) -> None:
        revisions = []
        for row in connection.execute("""
            SELECT change.revision, change.payload_json, recipe.payload_json AS recipe_json, recipe.recommended
            FROM change_log AS change JOIN recipes AS recipe
              ON recipe.id=change.entity_id AND recipe.revision=change.revision
            WHERE change.entity_type='recipe' AND change.action='upsert'
              AND recipe.published=1 AND recipe.deleted_at IS NULL
        """):
            payload = json.loads(row["recipe_json"])
            payload.update(published=True, recommended=bool(row["recommended"]))
            if _canonical_json(payload) == row["payload_json"]:
                revisions.append((row["revision"],))
        connection.executemany("UPDATE change_log SET payload_json='null' WHERE revision=?", revisions)

    @staticmethod
    def _change_payload(row: sqlite3.Row) -> dict[str, Any]:
        if row["payload_json"] != "null":
            return json.loads(row["payload_json"])
        if row["recipe_json"] is None:
            raise MobileSyncError(f"Missing recipe for change revision {row['revision']}")
        payload = json.loads(row["recipe_json"])
        payload.update(published=True, recommended=bool(row["recommended"]))
        return payload

    def _migrate_legacy_meal_plans(self) -> None:
        path = state_dir(self.project_root) / "meal-plans.json"
        if not path.is_file():
            return
        with self._write_connection() as connection:
            if connection.execute("SELECT 1 FROM meal_plans LIMIT 1").fetchone():
                return
            source = _read_object(path)
            plans = source.get("plans") if source.get("schema_version") == 1 else None
            if not isinstance(plans, list):
                return
            now = utc_now()
            migrated = 0
            for raw in plans:
                if not isinstance(raw, dict):
                    continue
                plan_id = str(raw.get("id") or "").strip()
                name = str(raw.get("name") or "").strip()
                if not plan_id or not name:
                    continue
                created_at = str(raw.get("created_at") or now)
                updated_at = str(raw.get("updated_at") or created_at)
                payload = {**raw, "id": plan_id, "version": 1, "deleted_at": None}
                connection.execute(
                    "INSERT INTO meal_plans VALUES (?,?,?,?,?,NULL)",
                    (plan_id, _canonical_json(payload), 1, created_at, updated_at),
                )
                self._record_change(connection, "meal_plan", plan_id, "upsert", payload)
                migrated += 1
        if migrated:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = path.with_name(f"meal-plans.migrated-{stamp}.json.bak")
            if not backup.exists():
                shutil.copy2(path, backup)

    @property
    def server_id(self) -> str:
        with self._connect() as connection:
            return str(connection.execute("SELECT value FROM meta WHERE key='server_id'").fetchone()[0])

    def current_revision(self) -> int:
        with self._connect() as connection:
            return int(connection.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0])

    def _record_change(
        self,
        connection: sqlite3.Connection,
        entity_type: str,
        entity_id: str,
        action: str,
        payload: dict[str, Any],
    ) -> int:
        revision = int(connection.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0]) + 1
        now = utc_now()
        connection.execute("UPDATE meta SET value=? WHERE key='revision'", (str(revision),))
        reference = entity_type == "recipe" and action == "upsert" and payload.get("published") is True
        connection.execute(
            "INSERT INTO change_log VALUES (?, ?, ?, ?, ?, ?)",
            (revision, entity_type, entity_id, action, "null" if reference else _canonical_json(payload), now),
        )
        return revision

    # Pairing and device management
    def self_join_enabled(self) -> bool:
        with self._connect() as connection:
            row = connection.execute("SELECT value FROM meta WHERE key='self_join_enabled'").fetchone()
        return row is None or str(row["value"]) == "1"

    def set_self_join_enabled(self, enabled: bool) -> None:
        with self._write_connection() as connection:
            connection.execute(
                "INSERT INTO meta(key,value) VALUES ('self_join_enabled',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("1" if enabled else "0",),
            )

    def _register_device(self, device_name: str, requested_device_id: str | None = None) -> dict[str, Any]:
        name = device_name.strip()[:80]
        if not name:
            raise ValidationError("device_name is required")
        device_id = requested_device_id.strip() if requested_device_id else str(uuid.uuid4())
        try:
            uuid.UUID(device_id)
        except ValueError as exc:
            raise ValidationError("device_id must be a UUID") from exc
        now = utc_now()
        access_token = secrets.token_urlsafe(48)
        with self._write_connection() as connection:
            connection.execute(
                "INSERT INTO devices VALUES (?, ?, ?, ?, ?, NULL) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name, token_hash=excluded.token_hash, "
                "last_seen_at=excluded.last_seen_at, revoked_at=NULL",
                (device_id, name, token_hash(access_token), now, now),
            )
        return {
            "schema_version": SCHEMA_VERSION,
            "server_id": self.server_id,
            "device_id": device_id,
            "device_name": name,
            "access_token": access_token,
        }

    def join_device(self, device_name: str, requested_device_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if not self.self_join_enabled():
                raise AuthenticationError("New device joining is currently disabled")
            return self._register_device(device_name, requested_device_id)

    def issue_pairing_credential(self, base_url: str) -> PairingCredential:
        token = secrets.token_urlsafe(32)
        expires = datetime.now(timezone.utc) + timedelta(minutes=PAIRING_TTL_MINUTES)
        with self._write_connection() as connection:
            connection.execute("DELETE FROM pairing_tokens WHERE expires_at < ? OR used_at IS NOT NULL", (utc_now(),))
            connection.execute(
                "INSERT INTO pairing_tokens VALUES (?, ?, NULL)", (token_hash(token), expires.isoformat())
            )
        return PairingCredential(self.server_id, base_url.rstrip("/"), token, expires.isoformat())

    def pair_device(self, pairing_token: str, device_name: str, requested_device_id: str | None = None) -> dict[str, Any]:
        if not device_name.strip():
            raise ValidationError("device_name is required")
        if requested_device_id:
            try:
                uuid.UUID(requested_device_id.strip())
            except ValueError as exc:
                raise ValidationError("device_id must be a UUID") from exc
        now = utc_now()
        with self._write_connection() as connection:
            row = connection.execute(
                "SELECT expires_at, used_at FROM pairing_tokens WHERE token_hash=?", (token_hash(pairing_token),)
            ).fetchone()
            if not row or row["used_at"] or str(row["expires_at"]) < now:
                raise AuthenticationError("Pairing token is invalid or expired")
            connection.execute("UPDATE pairing_tokens SET used_at=? WHERE token_hash=?", (now, token_hash(pairing_token)))
        return self._register_device(device_name, requested_device_id)

    def authenticate(self, access_token: str) -> dict[str, str]:
        candidate = token_hash(access_token)
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM devices WHERE revoked_at IS NULL").fetchall()
            row = next((item for item in rows if hmac.compare_digest(str(item["token_hash"]), candidate)), None)
            if row is None:
                raise AuthenticationError("Invalid or revoked device token")
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=DEVICE_SEEN_INTERVAL_SECONDS)).isoformat()
        if str(row["last_seen_at"]) < cutoff:
            self._touch_device(str(row["id"]), cutoff)
        return {"id": str(row["id"]), "name": str(row["name"])}

    def _touch_device(self, device_id: str, cutoff: str) -> None:
        """Update informational activity time without delaying menu/image reads."""
        if not self._lock.acquire(blocking=False):
            return
        try:
            with self._connect() as connection:
                connection.execute("PRAGMA busy_timeout = 0")
                connection.execute(
                    "UPDATE devices SET last_seen_at=? WHERE id=? AND revoked_at IS NULL AND last_seen_at<?",
                    (utc_now(), device_id, cutoff),
                )
        except sqlite3.OperationalError as exc:
            # Another application process may currently be indexing or saving
            # an order. The next request retries this nonessential timestamp.
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
        finally:
            self._lock.release()

    def list_devices(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT id,name,created_at,last_seen_at,revoked_at FROM devices ORDER BY created_at DESC"
            )]

    def revoke_device(self, device_id: str) -> None:
        with self._write_connection() as connection:
            connection.execute("UPDATE devices SET revoked_at=? WHERE id=?", (utc_now(), device_id))

    # Recipe indexing
    def _candidate_for_folder(self, folder: Path) -> tuple[_RecipeCandidate, bool]:
        from . import step_media

        cached = self._recipe_candidates.get(folder)
        if cached and all(fingerprint_is_stable(item) for item in cached.fingerprint) and tuple(file_fingerprint(path) for path in cached.dependencies) == cached.fingerprint:
            return cached, True
        recipe_path = folder / "recipe.json"
        recipe_fingerprint = file_fingerprint(recipe_path)
        recipe = read_json_cached(recipe_path)
        if not isinstance(recipe, dict) or not isinstance(recipe.get("steps"), list):
            raise ValueError("recipe.json 必须是包含 steps 数组的对象")
        try:
            job = read_json_cached(folder / "job.json")
        except FileNotFoundError:
            job = {}
        if not isinstance(job, dict):
            raise ValueError("job.json 必须是 JSON 对象")
        recipe_id = self._recipe_id(folder, recipe, job)
        dependencies = [folder / name for name in (
            "recipe.json", "source.json", "job.json", AI_REVIEW_FILE_NAME,
            "transcript.json", "note.md", SYNC_META_FILE_NAME, DISH_INFO_FILE_NAME, READING_INFO_FILE_NAME, "quality.json",
        )]
        dependencies.append(folder / ".step-media/steps.json")
        input_fingerprint = tuple(file_fingerprint(path) for path in dependencies)
        has_supplements = input_fingerprint[-1] is not None
        review_state = get_review_state(folder)
        if has_supplements:
            dependencies.extend(step_media.image_dependencies(folder))
        # A rejected symlink is not safe to follow. Watch the containing
        # directory as well so replacing it with the verified JPEG is noticed.
        dependencies.append(folder / '.step-media')
        dependencies.extend(reading_dependencies(folder, review_state))
        dependencies.extend([source_output_folder(folder) / DISH_PLAN_FILE_NAME, folder / 'dishes'])
        from .cover_policy import automatic_cover_inputs
        cover_paths, automatic = automatic_cover_inputs(folder, self.out_dir)
        dependencies.extend(cover_paths)
        images = [step.get("screenshot_path") for step in recipe["steps"] if isinstance(step, dict)]
        if has_manually_approved_cover(recipe):
            images.append(recipe.get("cover_image_path"))
        for image in images:
            raw = str(image or "").strip()
            if not raw or "://" in raw:
                continue
            path = (folder / raw).resolve()
            if path.is_relative_to(folder.resolve()):
                dependencies.append(path)
        dependencies = list(dict.fromkeys(dependencies))
        fingerprint = tuple(file_fingerprint(path) for path in dependencies)
        if fingerprint[0] != recipe_fingerprint or fingerprint[:len(input_fingerprint)] != input_fingerprint:
            raise OSError("菜谱在索引期间发生变化，保留上次可用版本")
        review = review_state["ai_review"]
        reading = reading_document(folder, recipe, review_state)
        payload = {**(reading or recipe), "id": recipe_id, "schema_version": SCHEMA_VERSION}
        for key in ("kitchen_edition", "kitchen_conflicts"):
            payload.pop(key, None)
        # Readings have their own layout. Never apply the original indexes to them.
        payload.pop("pending_item_ids", None)
        if not reading and (pending := pending_item_ids(review_state)):
            payload["pending_item_ids"] = pending
        payload.pop("frame_notes", None)
        if not reading and (notes := display_frame_notes(folder, review_state)):
            payload["frame_notes"] = notes
        payload.pop("transcript_notes", None)
        if not reading and (notes := display_transcript_notes(folder, review_state)):
            payload["transcript_notes"] = notes
        # Older book imports may use bare ingredient names, unlike the menu API.
        for section in ('ingredients', 'seasonings'):
            if isinstance(payload.get(section), list):
                payload[section] = [{'name': item} if isinstance(item, str) else item for item in payload[section]]
        extra_images = []
        if has_supplements:
            payload["steps"] = step_media.illustrated_steps(folder, payload, review_state["content_fingerprint"],
                                                             state=review_state, extra_images=extra_images)
        payload.pop("dish_info", None)
        dish_info = load_dish_info(folder, original=reading is None, for_display=True)
        if dish_info:
            payload["dish_info"] = {
                key: dish_info[key] for key in (
                    "summary", "method", "background", "origin", "sources", "search_status",
                    "generated_at", "match_status", "citations", "warnings", "based_on_reading", "checked_for_reading",
                ) if key in dish_info
            }
        if review:
            original_tags = payload.get("tags") if isinstance(payload.get("tags"), list) else []
            payload["tags"] = list(dict.fromkeys(
                tag.strip() for tag in [*original_tags, *review["tags"]]
                if isinstance(tag, str) and tag.strip()
            ))
        assets = self._assets_for_recipe(folder, payload, recipe_id, automatic=automatic, extra_images=extra_images)
        from .quality import browsing_quality
        score = browsing_quality(folder).score
        payload["assets"] = [{key: value for key, value in item.items() if key != "_path"} for item in assets]
        if tuple(file_fingerprint(path) for path in dependencies) != fingerprint:
            raise OSError("菜谱或配图在索引期间发生变化，保留上次可用版本")
        candidate = _RecipeCandidate(
            folder=folder, recipe_id=recipe_id, payload=payload, assets=assets,
            content_hash=hashlib.sha256(_canonical_json(payload).encode()).hexdigest(),
            dependencies=tuple(dependencies), fingerprint=fingerprint, review_state=review_state,
            modified_ns=recipe_fingerprint[3],
            score=score,
        )
        self._recipe_candidates[folder] = candidate
        return candidate, False

    def recipe_visibility_states(self, folders: Iterable[str | Path] | None = None) -> dict[str, dict[str, Any]]:
        return _visibility_states(self.out_dir, self.database_path, folders, self.project_root)

    def store_asset(self, digest: str, content: bytes, mime_type: str) -> dict[str, Any]:
        if len(content) > MAX_PRACTICE_PHOTO_BYTES:
            raise ValidationError("Practice photo exceeds 5 MiB")
        suffixes = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
        if mime_type not in suffixes:
            raise ValidationError("Unsupported practice photo type")
        actual = hashlib.sha256(content).hexdigest()
        if not hmac.compare_digest(actual, digest.lower()):
            raise ValidationError("Asset SHA-256 does not match content")
        path = self.media_dir / f"{actual}{suffixes[mime_type]}"
        if not path.exists():
            path.write_bytes(content)
        with self._write_connection() as connection:
            connection.execute(
                "INSERT INTO assets VALUES (?, NULL, ?, ?, ?, 'practice_photo', ?) ON CONFLICT(sha256) DO UPDATE SET "
                "recipe_id=NULL,path=excluded.path,mime_type=excluded.mime_type,byte_size=excluded.byte_size,kind='practice_photo'",
                (actual, str(path), mime_type, len(content), utc_now()),
            )
        return {"sha256": actual, "mime_type": mime_type, "byte_size": len(content)}

    def asset_path(self, digest: str) -> tuple[Path, str] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT path,mime_type FROM assets WHERE sha256=?", (digest.lower(),)).fetchone()
        if not row:
            return None
        path = resolve_stored_path(str(row["path"]), self.project_root)
        return (path, str(row["mime_type"])) if path.is_file() else None

    # Practice logs and synchronization
    def _apply_operation(self, connection: sqlite3.Connection, device_id: str, operation: dict[str, Any]) -> dict[str, Any]:
        try:
            op_id = str(uuid.UUID(str(operation.get("op_id") or "")))
        except ValueError as exc:
            raise ValidationError("op_id must be a UUID") from exc
        receipt = connection.execute(
            "SELECT device_id,result_json FROM operation_receipts WHERE op_id=?", (op_id,)
        ).fetchone()
        if receipt:
            if str(receipt["device_id"]) != device_id:
                raise ValidationError("op_id was already used by another device")
            return json.loads(str(receipt["result_json"]))
        entity_type = str(operation.get("entity_type") or "")
        if entity_type in {"meal_order", "meal_selection", "meal_dish_state"}:
            result = self._apply_meal_operation(connection, device_id, operation, op_id)
        elif entity_type == "meal_plan":
            result = self._apply_meal_plan_operation(connection, device_id, operation, op_id)
        elif entity_type == "practice_log":
            result = self._apply_practice_operation(connection, device_id, operation, op_id)
        else:
            raise ValidationError("Unsupported entity_type")
        connection.execute(
            "INSERT INTO operation_receipts VALUES (?,?,?,?)", (op_id, device_id, _canonical_json(result), utc_now())
        )
        return result

    @contextmanager
    def _sync_connection(self, *, writes: bool, needs_order: bool) -> Iterator[sqlite3.Connection]:
        if not writes:
            with self._connect() as connection:
                # WAL readers see one consistent revision while indexing and
                # other devices continue writing; a read must never upgrade a
                # stale snapshot to a write transaction.
                connection.execute("BEGIN")
                if not needs_order or self._active_order_row(connection) is not None:
                    yield connection
                    return
        # The first device creates the shared meal using a fresh write snapshot.
        with self._write_connection() as connection:
            yield connection

    def sync(
        self,
        device_id: str,
        cursor: int,
        operations: Iterable[dict[str, Any]],
        capabilities: Iterable[str] | None = None,
        *, menu_page: dict | None = None, restore_epoch: str | None = None, prefer_summaries: bool = False,
    ) -> dict[str, Any]:
        operation_list = list(operations)
        if len(operation_list) > MAX_SYNC_OPERATIONS:
            raise ValidationError(f"A sync request accepts at most {MAX_SYNC_OPERATIONS} operations")
        if cursor < 0:
            raise ValidationError("cursor cannot be negative")
        requested = set(capabilities) if capabilities is not None else set(LEGACY_CAPABILITIES)
        unknown = requested - SUPPORTED_CAPABILITIES
        if unknown:
            raise ValidationError(f"Unsupported capabilities: {', '.join(sorted(unknown))}")
        needs_order = bool(requested & {"meal_order", "meal_selection", "meal_dish_state"})
        with self._sync_connection(writes=bool(operation_list), needs_order=needs_order) as connection:
            restored = connection.execute("SELECT value FROM meta WHERE key='restore_epoch'").fetchone()
            epoch = restored[0] if restored else ''
            if capabilities is not None and 'recipe' in requested and restore_epoch is not None and restore_epoch != epoch:
                cursor, menu_page = 0, {}
            if requested & {"meal_order", "meal_selection", "meal_dish_state"}:
                if self._active_order_row(connection) is None:
                    self._create_order(connection)
            results = [self._apply_operation(connection, device_id, operation) for operation in operation_list]
            if requested & {"meal_order", "meal_selection", "meal_dish_state"}:
                if self._active_order_row(connection) is None:
                    self._create_order(connection)
            bootstrap = cursor == 0 and capabilities is not None and "recipe" in requested
            continuation = None
            if menu_page is not None and bootstrap:
                from .sync_snapshot import snapshot_page
                try:
                    visible, next_cursor, continuation = snapshot_page(connection, requested, menu_page, self._practice_payload)
                except ValueError as error:
                    raise ValidationError(str(error)) from error
                has_more = continuation is not None
                bootstrap = not menu_page
            elif bootstrap:
                revision = int(connection.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0])
                changes: list[dict[str, Any]] = []

                def add_snapshot(entity_type: str, payload: dict[str, Any]) -> None:
                    changes.append({
                        "revision": revision,
                        "entity_type": entity_type,
                        "entity_id": str(payload.get("id") or payload.get("order_id") or ""),
                        "action": "upsert",
                        "payload": payload,
                    })

                if "recipe" in requested:
                    for row in connection.execute(
                        "SELECT payload_json,published,recommended FROM recipes "
                        "WHERE deleted_at IS NULL ORDER BY updated_at DESC"
                    ):
                        payload = json.loads(str(row["payload_json"]))
                        payload["published"] = bool(row["published"])
                        payload["recommended"] = bool(row["recommended"])
                        add_snapshot("recipe", payload)
                if "practice_log" in requested:
                    for row in connection.execute("SELECT * FROM practice_logs WHERE deleted_at IS NULL ORDER BY cooked_on DESC,created_at DESC"):
                        add_snapshot("practice_log", self._practice_payload(row))
                if "meal_plan" in requested:
                    for row in connection.execute("SELECT payload_json FROM meal_plans WHERE deleted_at IS NULL ORDER BY updated_at DESC"):
                        add_snapshot("meal_plan", json.loads(str(row["payload_json"])))
                visible = changes
                has_more = False
                next_cursor = revision
            else:
                placeholders = ",".join("?" for _ in requested)
                rows = connection.execute(
                    "SELECT change.*,recipe.payload_json AS recipe_json,recipe.recommended "
                    "FROM change_log AS change LEFT JOIN recipes AS recipe ON change.payload_json='null' "
                    "AND change.entity_type='recipe' AND change.action='upsert' AND recipe.id=change.entity_id "
                    "AND recipe.revision=change.revision AND recipe.published=1 AND recipe.deleted_at IS NULL "
                    f"WHERE change.revision>? AND change.entity_type IN ({placeholders}) "
                    "ORDER BY change.revision LIMIT ?",
                    (cursor, *sorted(requested), MAX_SYNC_CHANGES + 1),
                ).fetchall() if requested else []
                visible = [
                    {
                        "revision": int(row["revision"]), "entity_type": str(row["entity_type"]),
                        "entity_id": str(row["entity_id"]), "action": str(row["action"]),
                        "payload": self._change_payload(row),
                    }
                    for row in rows[:MAX_SYNC_CHANGES]
                ]
                has_more = len(rows) > MAX_SYNC_CHANGES
                if prefer_summaries:
                    from .sync_snapshot import summary
                    for change in visible:
                        if change['entity_type'] == 'recipe' and change['action'] == 'upsert':
                            payload = change['payload']
                            change['payload'] = {**summary(payload), 'published': payload.get('published', True),
                                                 'recommended': payload.get('recommended', False),
                                                 'menu_revision': change['revision']}
                next_cursor = int(visible[-1]["revision"]) if visible else int(
                    connection.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0]
                )
            response = {
                "schema_version": SCHEMA_VERSION,
                "operation_results": results,
                "changes": visible,
                "next_cursor": next_cursor,
                "has_more": has_more,
                "capabilities": sorted(requested),
                "capability_key": hashlib.sha256(",".join(sorted(requested)).encode()).hexdigest()[:16],
            }
            if bootstrap:
                response["bootstrap"] = True
            if restore_epoch is not None:
                response['restore_epoch'] = epoch
            if continuation:
                response['next_page'] = continuation
            if requested & {"meal_order", "meal_selection", "meal_dish_state"}:
                order = self._active_order_row(connection)
                response["meal"] = self._meal_snapshot(connection, order) if order else None
            return response

    def recipe_details(self, ids: list[str]) -> list[dict]:
        from .sync_snapshot import recipe_details
        with self._connect() as connection:
            return recipe_details(connection, ids)
