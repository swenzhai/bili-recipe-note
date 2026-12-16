from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from typing import Any
from .sync_common import SCHEMA_VERSION, ALLOWED_OUTCOMES, ValidationError, utc_now, _canonical_json


class PracticeOperations:
    @staticmethod
    def _practice_payload(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "id": str(row["id"]), "recipe_id": str(row["recipe_id"]),
            "cooked_on": str(row["cooked_on"]), "outcome": row["outcome"],
            "rating": row["rating"], "notes": str(row["notes"]),
            "photo_sha256": row["photo_sha256"], "version": int(row["version"]),
            "created_at": str(row["created_at"]), "updated_at": str(row["updated_at"]),
            "deleted_at": row["deleted_at"],
        }

    def _clean_practice(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            log_id = str(uuid.UUID(str(payload.get("id") or "")))
            recipe_id = str(uuid.UUID(str(payload.get("recipe_id") or "")))
        except ValueError as exc:
            raise ValidationError("Practice log id and recipe_id must be UUIDs") from exc
        cooked_on = str(payload.get("cooked_on") or "")
        try:
            datetime.strptime(cooked_on, "%Y-%m-%d")
        except ValueError as exc:
            raise ValidationError("cooked_on must use YYYY-MM-DD") from exc
        outcome = str(payload.get("outcome") or "")
        if outcome not in ALLOWED_OUTCOMES:
            raise ValidationError("Invalid practice outcome")
        rating = payload.get("rating")
        if rating is not None and (not isinstance(rating, int) or not 1 <= rating <= 5):
            raise ValidationError("rating must be between 1 and 5")
        notes = str(payload.get("notes") or "").strip()
        if not notes or len(notes) > 5000:
            raise ValidationError("notes must contain 1 to 5000 characters")
        photo = str(payload.get("photo_sha256") or "").lower() or None
        if photo and (len(photo) != 64 or any(char not in "0123456789abcdef" for char in photo)):
            raise ValidationError("photo_sha256 must be a SHA-256 digest")
        return {
            "id": log_id, "recipe_id": recipe_id, "cooked_on": cooked_on,
            "outcome": outcome or None, "rating": rating, "notes": notes, "photo_sha256": photo,
        }

    def _apply_practice_operation(self, connection: sqlite3.Connection, device_id: str, operation: dict[str, Any], op_id: str) -> dict[str, Any]:
        if operation.get("entity_type") != "practice_log":
            raise ValidationError("Unsupported entity_type")
        action = str(operation.get("action") or "")
        if action not in {"upsert", "delete", "resolve_conflict"}:
            raise ValidationError("action must be upsert, delete, or resolve_conflict")
        payload = dict(operation.get("payload") or {})
        try:
            entity_id = str(uuid.UUID(str(payload.get("id") or operation.get("entity_id") or "")))
        except ValueError as exc:
            raise ValidationError("entity_id must be a UUID") from exc
        if action == "resolve_conflict":
            try:
                conflict_id = str(uuid.UUID(str(payload.get("conflict_id") or "")))
            except ValueError as exc:
                raise ValidationError("conflict_id must be a UUID") from exc
            resolution = str(payload.get("resolution") or "")
            if resolution != "server":
                raise ValidationError("A resolve_conflict operation only accepts the server resolution")
            conflict = connection.execute(
                "SELECT device_id,entity_id,resolved_at FROM conflicts WHERE id=?",
                (conflict_id,),
            ).fetchone()
            if (
                conflict is None
                or str(conflict["device_id"]) != device_id
                or str(conflict["entity_id"]) != entity_id
            ):
                raise ValidationError("Conflict not found or owned by another device")
            connection.execute(
                "UPDATE conflicts SET resolved_at=?,resolution='server' "
                "WHERE id=? AND entity_id=? AND device_id=? AND resolved_at IS NULL",
                (utc_now(), conflict_id, entity_id, device_id),
            )
            result = {
                "op_id": op_id,
                "status": "accepted",
                "entity_id": entity_id,
                "conflict_id": conflict_id,
            }
            return result
        base_version = int(operation.get("base_version") or 0)
        existing = connection.execute("SELECT * FROM practice_logs WHERE id=?", (entity_id,)).fetchone()
        if existing is not None and int(existing["version"]) != base_version:
            conflict_id = str(uuid.uuid4())
            server = self._practice_payload(existing)
            incoming = {**payload, "id": entity_id, "action": action, "base_version": base_version}
            connection.execute(
                "INSERT INTO conflicts(id,entity_id,device_id,incoming_json,server_json,created_at) VALUES (?,?,?,?,?,?)",
                (conflict_id, entity_id, device_id, _canonical_json(incoming), _canonical_json(server), utc_now()),
            )
            result = {"op_id": op_id, "status": "conflict", "conflict_id": conflict_id, "server": server}
        elif existing is None and base_version != 0:
            result = {"op_id": op_id, "status": "conflict", "message": "Server record no longer exists"}
        elif action == "delete":
            if existing is None:
                result = {"op_id": op_id, "status": "accepted", "entity_id": entity_id, "version": 0}
            else:
                now = utc_now()
                version = int(existing["version"]) + 1
                connection.execute(
                    "UPDATE practice_logs SET version=?,updated_at=?,deleted_at=? WHERE id=?",
                    (version, now, now, entity_id),
                )
                row = connection.execute("SELECT * FROM practice_logs WHERE id=?", (entity_id,)).fetchone()
                self._record_change(connection, "practice_log", entity_id, "delete", self._practice_payload(row))
                result = {"op_id": op_id, "status": "accepted", "entity_id": entity_id, "version": version}
        else:
            clean = self._clean_practice({**payload, "id": entity_id})
            if connection.execute(
                "SELECT 1 FROM recipes WHERE id=? AND deleted_at IS NULL", (clean["recipe_id"],)
            ).fetchone() is None:
                raise ValidationError("Practice log references an unknown recipe")
            if clean["photo_sha256"] and connection.execute(
                "SELECT 1 FROM assets WHERE sha256=? AND kind='practice_photo'", (clean["photo_sha256"],)
            ).fetchone() is None:
                raise ValidationError("Practice photo must be uploaded before the log")
            now = utc_now()
            version = base_version + 1
            created = str(existing["created_at"]) if existing else now
            connection.execute(
                "INSERT INTO practice_logs VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL) ON CONFLICT(id) DO UPDATE SET "
                "recipe_id=excluded.recipe_id,device_id=excluded.device_id,cooked_on=excluded.cooked_on,"
                "outcome=excluded.outcome,rating=excluded.rating,notes=excluded.notes,photo_sha256=excluded.photo_sha256,"
                "version=excluded.version,updated_at=excluded.updated_at,deleted_at=NULL",
                (entity_id, clean["recipe_id"], device_id, clean["cooked_on"], clean["outcome"], clean["rating"],
                 clean["notes"], clean["photo_sha256"], version, created, now),
            )
            row = connection.execute("SELECT * FROM practice_logs WHERE id=?", (entity_id,)).fetchone()
            self._record_change(connection, "practice_log", entity_id, "upsert", self._practice_payload(row))
            result = {"op_id": op_id, "status": "accepted", "entity_id": entity_id, "version": version}
        resolved_conflict_id = str(payload.get("_resolved_conflict_id") or "")
        if result["status"] == "accepted" and resolved_conflict_id:
            try:
                resolved_conflict_id = str(uuid.UUID(resolved_conflict_id))
            except ValueError as exc:
                raise ValidationError("_resolved_conflict_id must be a UUID") from exc
            resolution = str(payload.get("_conflict_resolution") or "incoming")
            if resolution not in {"incoming", "merged"}:
                raise ValidationError("_conflict_resolution must be incoming or merged")
            conflict = connection.execute(
                "SELECT device_id,entity_id,resolved_at FROM conflicts WHERE id=?",
                (resolved_conflict_id,),
            ).fetchone()
            if (
                conflict is None
                or str(conflict["device_id"]) != device_id
                or str(conflict["entity_id"]) != entity_id
            ):
                raise ValidationError("Conflict not found or owned by another device")
            connection.execute(
                "UPDATE conflicts SET resolved_at=?,resolution=? "
                "WHERE id=? AND entity_id=? AND device_id=? AND resolved_at IS NULL",
                (utc_now(), resolution, resolved_conflict_id, entity_id, device_id),
            )
        return result

    def list_practice_logs(self, recipe_id: str | None = None, include_deleted: bool = False) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if recipe_id:
            clauses.append("recipe_id=?")
            params.append(recipe_id)
        if not include_deleted:
            clauses.append("deleted_at IS NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM practice_logs {where} ORDER BY cooked_on DESC,created_at DESC", params
            ).fetchall()
        return [self._practice_payload(row) for row in rows]


    def admin_update_practice(
        self, log_id: str, updates: dict[str, Any], *, delete: bool = False
    ) -> dict[str, Any]:
        with self._write_connection() as connection:
            existing = connection.execute("SELECT * FROM practice_logs WHERE id=?", (log_id,)).fetchone()
            if existing is None:
                raise ValidationError("Practice log not found")
            now = utc_now()
            version = int(existing["version"]) + 1
            if delete:
                connection.execute(
                    "UPDATE practice_logs SET version=?,updated_at=?,deleted_at=? WHERE id=?",
                    (version, now, now, log_id),
                )
                action = "delete"
            else:
                clean = self._clean_practice({**self._practice_payload(existing), **updates, "id": log_id})
                connection.execute(
                    "UPDATE practice_logs SET cooked_on=?,outcome=?,rating=?,notes=?,photo_sha256=?,"
                    "version=?,updated_at=?,deleted_at=NULL WHERE id=?",
                    (clean["cooked_on"], clean["outcome"], clean["rating"], clean["notes"],
                     clean["photo_sha256"], version, now, log_id),
                )
                action = "upsert"
            row = connection.execute("SELECT * FROM practice_logs WHERE id=?", (log_id,)).fetchone()
            payload = self._practice_payload(row)
            self._record_change(connection, "practice_log", log_id, action, payload)
            return payload


    def list_conflicts(self, open_only: bool = True) -> list[dict[str, Any]]:
        where = "WHERE resolved_at IS NULL" if open_only else ""
        with self._connect() as connection:
            rows = connection.execute(f"SELECT * FROM conflicts {where} ORDER BY created_at DESC").fetchall()
        return [
            {**dict(row), "incoming": json.loads(str(row["incoming_json"])), "server": json.loads(str(row["server_json"]))}
            for row in rows
        ]

    def admin_save_practice_log(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Save the current Mac-admin version without creating avoidable conflicts."""

        entity_id = str(payload.get("id") or "")
        with self._write_connection() as connection:
            current = connection.execute("SELECT version FROM practice_logs WHERE id=?", (entity_id,)).fetchone()
            operation = {
                "op_id": str(uuid.uuid4()),
                "entity_type": "practice_log",
                "entity_id": entity_id,
                "action": "upsert",
                "base_version": int(current["version"]) if current else 0,
                "payload": payload,
            }
            return self._apply_operation(connection, "mac-admin", operation)

    def admin_delete_practice_log(self, entity_id: str) -> dict[str, Any]:
        with self._write_connection() as connection:
            current = connection.execute("SELECT version FROM practice_logs WHERE id=?", (entity_id,)).fetchone()
            return self._apply_operation(
                connection,
                "mac-admin",
                {
                    "op_id": str(uuid.uuid4()),
                    "entity_type": "practice_log",
                    "entity_id": entity_id,
                    "action": "delete",
                    "base_version": int(current["version"]) if current else 0,
                    "payload": {"id": entity_id},
                },
            )

    def resolve_conflict(
        self, conflict_id: str, resolution: str, merged_payload: dict[str, Any] | None = None
    ) -> None:
        if resolution not in {"server", "incoming", "merged"}:
            raise ValidationError("resolution must be server, incoming, or merged")
        with self._write_connection() as connection:
            conflict = connection.execute(
                "SELECT * FROM conflicts WHERE id=? AND resolved_at IS NULL", (conflict_id,)
            ).fetchone()
            if conflict is None:
                raise ValidationError("Conflict not found or already resolved")
            if resolution in {"incoming", "merged"}:
                incoming = (
                    dict(merged_payload or {})
                    if resolution == "merged"
                    else json.loads(str(conflict["incoming_json"]))
                )
                current = connection.execute("SELECT * FROM practice_logs WHERE id=?", (conflict["entity_id"],)).fetchone()
                self._apply_operation(
                    connection,
                    str(conflict["device_id"]),
                    {
                        "op_id": str(uuid.uuid4()), "entity_type": "practice_log",
                        "entity_id": str(conflict["entity_id"]), "action": incoming.pop("action", "upsert"),
                        "base_version": int(current["version"]) if current else 0, "payload": incoming,
                    },
                )
            connection.execute(
                "UPDATE conflicts SET resolved_at=?,resolution=? WHERE id=?", (utc_now(), resolution, conflict_id)
            )
