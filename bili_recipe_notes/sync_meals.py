from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any
from .sync_common import SCHEMA_VERSION, ValidationError, utc_now, _canonical_json


class MealOperations:
    @staticmethod
    def _order_payload(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "id": str(row["id"]),
            "status": str(row["status"]),
            "phase": str(row["phase"]),
            "chef_device_id": row["chef_device_id"],
            "version": int(row["version"]),
            "epoch": int(row["epoch"]),
            "created_at": str(row["created_at"]),
            "completed_at": row["completed_at"],
        }

    @staticmethod
    def _selection_payload(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "order_id": str(row["order_id"]),
            "device_id": str(row["device_id"]),
            "device_name": str(row["device_name"]),
            "recipe_id": str(row["recipe_id"]),
            "quantity": float(row["quantity"]),
            "note": str(row["note"]),
            "updated_at": str(row["updated_at"]),
        }

    @staticmethod
    def _dish_state_payload(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "order_id": str(row["order_id"]),
            "recipe_id": str(row["recipe_id"]),
            "sort_order": int(row["sort_order"]),
            "prep_completed": bool(row["prep_completed"]),
            "cook_completed": bool(row["cook_completed"]),
            "served": bool(row["served"]),
            "completed": bool(row["cook_completed"]),
            "updated_at": str(row["updated_at"]),
        }

    def _active_order_row(self, connection: sqlite3.Connection) -> sqlite3.Row | None:
        return connection.execute("SELECT * FROM meal_orders WHERE status='active' LIMIT 1").fetchone()

    def _create_order(self, connection: sqlite3.Connection) -> sqlite3.Row:
        order_id = str(uuid.uuid4())
        now = utc_now()
        connection.execute(
            "INSERT INTO meal_orders(id,status,version,epoch,created_at,completed_at,phase) "
            "VALUES (?, 'active', 1, 1, ?, NULL, 'ordering')",
            (order_id, now),
        )
        row = connection.execute("SELECT * FROM meal_orders WHERE id=?", (order_id,)).fetchone()
        self._record_change(connection, "meal_order", order_id, "upsert", self._order_payload(row))
        return row

    def current_meal_order(self, *, create: bool = True) -> dict[str, Any] | None:
        with self._write_connection() as connection:
            order = self._active_order_row(connection)
            if order is None and create:
                order = self._create_order(connection)
            if order is None:
                return None
            return self._meal_snapshot(connection, order)

    def _meal_snapshot(self, connection: sqlite3.Connection, order: sqlite3.Row) -> dict[str, Any]:
        selections = connection.execute(
            "SELECT s.*,d.name AS device_name FROM meal_selections s JOIN devices d ON d.id=s.device_id "
            "WHERE s.order_id=? ORDER BY s.updated_at,s.recipe_id",
            (order["id"],),
        ).fetchall()
        states = connection.execute(
            "SELECT * FROM meal_dish_states WHERE order_id=? ORDER BY sort_order,recipe_id",
            (order["id"],),
        ).fetchall()
        return {
            "order": self._order_payload(order),
            "selections": [self._selection_payload(row) for row in selections],
            "dish_states": [self._dish_state_payload(row) for row in states],
        }

    def _validate_meal_target(
        self, connection: sqlite3.Connection, operation: dict[str, Any]
    ) -> tuple[sqlite3.Row | None, dict[str, Any] | None]:
        active = self._active_order_row(connection)
        requested_id = str(operation.get("order_id") or "")
        try:
            requested_epoch = int(operation.get("epoch"))
        except (TypeError, ValueError):
            raise ValidationError("Meal operations require an integer epoch")
        if active is None:
            return None, {"status": "conflict", "reason": "order_completed", "message": "本餐已结束"}
        if requested_id != str(active["id"]) or requested_epoch != int(active["epoch"]):
            requested = connection.execute("SELECT status FROM meal_orders WHERE id=?", (requested_id,)).fetchone()
            if requested is not None and str(requested["status"]) == "completed":
                return None, {
                    "status": "conflict", "reason": "order_completed",
                    "message": "本餐已结束，请在新本餐中重新选择",
                    "current_order": self._order_payload(active),
                }
            return None, {
                "status": "conflict",
                "reason": "stale_order",
                "message": "本餐已清空或结束，请刷新后重新选择",
                "current_order": self._order_payload(active),
            }
        requested_phase = operation.get("phase")
        if requested_phase is not None and str(requested_phase) != str(active["phase"]):
            return None, {
                "status": "conflict",
                "reason": "meal_phase_changed",
                "message": "本餐已进入下一阶段，请刷新后继续",
                "current_order": self._order_payload(active),
            }
        return active, None

    def _meal_selection_row(
        self, connection: sqlite3.Connection, order_id: str, device_id: str, recipe_id: str
    ) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT s.*,d.name AS device_name FROM meal_selections s JOIN devices d ON d.id=s.device_id "
            "WHERE s.order_id=? AND s.device_id=? AND s.recipe_id=?",
            (order_id, device_id, recipe_id),
        ).fetchone()

    def _record_selection_delete(
        self, connection: sqlite3.Connection, order_id: str, device_id: str, recipe_id: str
    ) -> None:
        entity_id = f"{order_id}:{device_id}:{recipe_id}"
        self._record_change(
            connection,
            "meal_selection",
            entity_id,
            "delete",
            {"order_id": order_id, "device_id": device_id, "recipe_id": recipe_id},
        )

    def _ensure_dish_state(self, connection: sqlite3.Connection, order_id: str, recipe_id: str) -> None:
        if connection.execute(
            "SELECT 1 FROM meal_dish_states WHERE order_id=? AND recipe_id=?", (order_id, recipe_id)
        ).fetchone():
            return
        next_order = int(connection.execute(
            "SELECT COALESCE(MAX(sort_order),-1)+1 FROM meal_dish_states WHERE order_id=?", (order_id,)
        ).fetchone()[0])
        now = utc_now()
        connection.execute(
            "INSERT INTO meal_dish_states("
            "order_id,recipe_id,sort_order,completed,updated_at,prep_completed,cook_completed,served"
            ") VALUES (?,?,?,?,?,?,?,?)",
            (order_id, recipe_id, next_order, 0, now, 0, 0, 0),
        )
        row = connection.execute(
            "SELECT * FROM meal_dish_states WHERE order_id=? AND recipe_id=?", (order_id, recipe_id)
        ).fetchone()
        self._record_change(
            connection, "meal_dish_state", f"{order_id}:{recipe_id}", "upsert", self._dish_state_payload(row)
        )

    def _apply_meal_operation(
        self, connection: sqlite3.Connection, device_id: str, operation: dict[str, Any], op_id: str
    ) -> dict[str, Any]:
        action = str(operation.get("action") or "")
        allowed = {
            "add_quantity", "set_quantity", "set_note", "remove_selection",
            "set_dish_completed", "set_dish_stage_completed", "advance_meal_phase",
            "clear_order", "complete_order", "load_plan",
        }
        if action not in allowed:
            raise ValidationError(f"Unsupported meal action: {action}")
        order, conflict = self._validate_meal_target(connection, operation)
        if conflict:
            return {"op_id": op_id, **conflict}
        assert order is not None
        order_id = str(order["id"])
        epoch = int(order["epoch"])
        phase = str(order["phase"])
        chef_device_id = str(order["chef_device_id"] or "")
        now = utc_now()

        if action == "advance_meal_phase":
            next_phase = {
                "ordering": "prep",
                "prep": "cooking",
                "cooking": "serving",
            }.get(phase)
            if next_phase is None:
                return {
                    "op_id": op_id, "status": "conflict", "reason": "meal_phase_changed",
                    "message": "当前阶段不能继续推进",
                }
            if phase != "ordering" and chef_device_id != device_id:
                return {
                    "op_id": op_id, "status": "conflict", "reason": "chef_only",
                    "message": "只有本餐主厨可以推进烹饪阶段",
                }
            dish_count = int(connection.execute(
                "SELECT COUNT(DISTINCT recipe_id) FROM meal_selections WHERE order_id=?", (order_id,)
            ).fetchone()[0])
            if dish_count == 0:
                return {
                    "op_id": op_id, "status": "conflict", "reason": "meal_empty",
                    "message": "请先选择至少一道菜",
                }
            completion_column = {"prep": "prep_completed", "cooking": "cook_completed"}.get(phase)
            if completion_column is not None:
                incomplete = int(connection.execute(
                    f"SELECT COUNT(*) FROM (SELECT DISTINCT recipe_id FROM meal_selections WHERE order_id=?) s "
                    f"LEFT JOIN meal_dish_states d ON d.order_id=? AND d.recipe_id=s.recipe_id "
                    f"WHERE COALESCE(d.{completion_column},0)=0",
                    (order_id, order_id),
                ).fetchone()[0])
                if incomplete:
                    return {
                        "op_id": op_id, "status": "conflict", "reason": "phase_incomplete",
                        "message": f"还有 {incomplete} 道菜未完成当前阶段",
                    }
            if phase == "ordering":
                connection.execute(
                    "UPDATE meal_orders SET phase=?,chef_device_id=?,version=version+1 WHERE id=?",
                    (next_phase, device_id, order_id),
                )
            else:
                connection.execute(
                    "UPDATE meal_orders SET phase=?,version=version+1 WHERE id=?", (next_phase, order_id)
                )
            updated = connection.execute("SELECT * FROM meal_orders WHERE id=?", (order_id,)).fetchone()
            payload = self._order_payload(updated)
            self._record_change(connection, "meal_order", order_id, "upsert", payload)
            return {"op_id": op_id, "status": "accepted", "order": payload}

        if action == "clear_order":
            if phase != "ordering":
                return {
                    "op_id": op_id, "status": "conflict", "reason": "meal_phase_locked",
                    "message": "烹饪已经开始，不能再清空本餐",
                }
            old_selections = connection.execute(
                "SELECT device_id,recipe_id FROM meal_selections WHERE order_id=?", (order_id,)
            ).fetchall()
            old_states = connection.execute(
                "SELECT recipe_id FROM meal_dish_states WHERE order_id=?", (order_id,)
            ).fetchall()
            for row in old_selections:
                self._record_selection_delete(connection, order_id, str(row["device_id"]), str(row["recipe_id"]))
            for row in old_states:
                recipe_id = str(row["recipe_id"])
                self._record_change(
                    connection, "meal_dish_state", f"{order_id}:{recipe_id}", "delete",
                    {"order_id": order_id, "recipe_id": recipe_id},
                )
            connection.execute("DELETE FROM meal_selections WHERE order_id=?", (order_id,))
            connection.execute("DELETE FROM meal_dish_states WHERE order_id=?", (order_id,))
            connection.execute(
                "UPDATE meal_orders SET epoch=epoch+1,version=version+1,phase='ordering',chef_device_id=NULL "
                "WHERE id=?", (order_id,)
            )
            updated = connection.execute("SELECT * FROM meal_orders WHERE id=?", (order_id,)).fetchone()
            self._record_change(connection, "meal_order", order_id, "upsert", self._order_payload(updated))
            return {"op_id": op_id, "status": "accepted", "order": self._order_payload(updated)}

        if action == "complete_order":
            if chef_device_id != device_id:
                return {
                    "op_id": op_id, "status": "conflict", "reason": "chef_only",
                    "message": "只有本餐主厨可以完成并归档本餐",
                }
            if phase != "serving":
                return {
                    "op_id": op_id, "status": "conflict", "reason": "meal_phase_locked",
                    "message": "请按顺序完成备餐、烹饪和上桌",
                }
            incomplete = int(connection.execute(
                "SELECT COUNT(*) FROM (SELECT DISTINCT recipe_id FROM meal_selections WHERE order_id=?) s "
                "LEFT JOIN meal_dish_states d ON d.order_id=? AND d.recipe_id=s.recipe_id "
                "WHERE COALESCE(d.served,0)=0",
                (order_id, order_id),
            ).fetchone()[0])
            if incomplete:
                return {
                    "op_id": op_id, "status": "conflict", "reason": "phase_incomplete",
                    "message": f"还有 {incomplete} 道菜未上桌",
                }
            connection.execute(
                "UPDATE meal_orders SET status='completed',version=version+1,completed_at=? WHERE id=?", (now, order_id)
            )
            updated = connection.execute("SELECT * FROM meal_orders WHERE id=?", (order_id,)).fetchone()
            self._record_change(connection, "meal_order", order_id, "upsert", self._order_payload(updated))
            return {"op_id": op_id, "status": "accepted", "order": self._order_payload(updated)}

        if phase != "ordering" and action in {
            "add_quantity", "set_quantity", "set_note", "remove_selection", "load_plan",
        }:
            return {
                "op_id": op_id, "status": "conflict", "reason": "meal_phase_locked",
                "message": "本餐已开始烹饪，点餐内容已经锁定",
            }

        if action == "load_plan":
            plan_id = str(operation.get("plan_id") or "")
            plan = connection.execute(
                "SELECT payload_json FROM meal_plans WHERE id=? AND deleted_at IS NULL", (plan_id,)
            ).fetchone()
            if plan is None:
                return {
                    "op_id": op_id, "status": "conflict", "reason": "plan_unavailable",
                    "message": "套餐已删除或不可用",
                }
            items = json.loads(str(plan["payload_json"])).get("items") or []
            loaded = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                recipe_id = str(item.get("recipe_id") or "")
                if not recipe_id:
                    continue
                recipe = connection.execute(
                    "SELECT 1 FROM recipes WHERE id=? AND deleted_at IS NULL AND published=1", (recipe_id,)
                ).fetchone()
                if recipe is None:
                    continue
                try:
                    quantity = max(0.25, min(20.0, float(item.get("servings_multiplier") or 1)))
                except (TypeError, ValueError):
                    continue
                note = str(item.get("note") or "")[:500]
                connection.execute(
                    "INSERT INTO meal_selections VALUES (?,?,?,?,?,?) ON CONFLICT(order_id,device_id,recipe_id) "
                    "DO UPDATE SET quantity=excluded.quantity,note=excluded.note,updated_at=excluded.updated_at",
                    (order_id, device_id, recipe_id, quantity, note, now),
                )
                row = self._meal_selection_row(connection, order_id, device_id, recipe_id)
                self._record_change(
                    connection, "meal_selection", f"{order_id}:{device_id}:{recipe_id}", "upsert",
                    self._selection_payload(row),
                )
                self._ensure_dish_state(connection, order_id, recipe_id)
                loaded += 1
            skipped = len(items) - loaded
            return {
                "op_id": op_id, "status": "accepted", "loaded": loaded, "skipped": skipped,
                "message": f"已跳过 {skipped} 道下架或失效菜品" if skipped else None,
                "order_id": order_id, "epoch": epoch,
            }

        recipe_id = str(operation.get("recipe_id") or "")
        recipe_row = connection.execute(
            "SELECT published FROM recipes WHERE id=? AND deleted_at IS NULL", (recipe_id,)
        ).fetchone() if recipe_id else None
        target_device = str(operation.get("device_id") or device_id)
        target = connection.execute(
            "SELECT revoked_at FROM devices WHERE id=?", (target_device,)
        ).fetchone()
        if target is None:
            return {
                "op_id": op_id, "status": "conflict", "reason": "device_unavailable",
                "message": "点餐设备已不存在",
            }
        existing = self._meal_selection_row(connection, order_id, target_device, recipe_id)
        if target["revoked_at"] and existing is None:
            return {
                "op_id": op_id, "status": "conflict", "reason": "device_unavailable",
                "message": "点餐设备已被撤销",
            }
        dish_selected = connection.execute(
            "SELECT 1 FROM meal_selections WHERE order_id=? AND recipe_id=? LIMIT 1", (order_id, recipe_id)
        ).fetchone() is not None
        if recipe_row is None:
            can_manage_existing = dish_selected and action in {
                "set_dish_completed", "set_dish_stage_completed", "remove_selection",
            }
            if not can_manage_existing and existing is None:
                return {
                    "op_id": op_id, "status": "conflict", "reason": "recipe_unavailable",
                    "message": "这道菜已被删除，没有提交该操作",
                }
        if (
            recipe_row is not None
            and not bool(recipe_row["published"])
            and existing is None
            and action in {"add_quantity", "set_quantity"}
        ):
            return {
                "op_id": op_id, "status": "conflict", "reason": "recipe_unpublished",
                "message": "这道菜已下架，没有加入本餐",
            }

        if action in {"set_dish_completed", "set_dish_stage_completed"}:
            if chef_device_id != device_id:
                return {
                    "op_id": op_id, "status": "conflict", "reason": "chef_only",
                    "message": "只有本餐主厨可以更新烹饪进度",
                }
            stage = "cooking" if action == "set_dish_completed" else str(operation.get("stage") or "")
            stage_column = {
                "prep": "prep_completed",
                "cooking": "cook_completed",
                "serving": "served",
            }.get(stage)
            if stage_column is None:
                raise ValidationError("Dish stage must be prep, cooking, or serving")
            if phase != stage:
                return {
                    "op_id": op_id, "status": "conflict", "reason": "meal_phase_changed",
                    "message": "只能更新本餐当前阶段的进度",
                }
            if connection.execute(
                "SELECT 1 FROM meal_selections WHERE order_id=? AND recipe_id=? LIMIT 1",
                (order_id, recipe_id),
            ).fetchone() is None:
                return {
                    "op_id": op_id, "status": "conflict", "reason": "selection_missing",
                    "message": "这道菜已不在本餐中",
                }
            completed = bool(operation.get("completed"))
            self._ensure_dish_state(connection, order_id, recipe_id)
            if stage == "cooking":
                connection.execute(
                    "UPDATE meal_dish_states SET cook_completed=?,completed=?,updated_at=? "
                    "WHERE order_id=? AND recipe_id=?",
                    (int(completed), int(completed), now, order_id, recipe_id),
                )
            else:
                connection.execute(
                    f"UPDATE meal_dish_states SET {stage_column}=?,updated_at=? "
                    "WHERE order_id=? AND recipe_id=?",
                    (int(completed), now, order_id, recipe_id),
                )
            row = connection.execute(
                "SELECT * FROM meal_dish_states WHERE order_id=? AND recipe_id=?", (order_id, recipe_id)
            ).fetchone()
            payload = self._dish_state_payload(row)
            self._record_change(connection, "meal_dish_state", f"{order_id}:{recipe_id}", "upsert", payload)
            return {"op_id": op_id, "status": "accepted", "dish_state": payload}

        if action == "remove_selection":
            if existing:
                connection.execute(
                    "DELETE FROM meal_selections WHERE order_id=? AND device_id=? AND recipe_id=?",
                    (order_id, target_device, recipe_id),
                )
                self._record_selection_delete(connection, order_id, target_device, recipe_id)
            remaining = connection.execute(
                "SELECT 1 FROM meal_selections WHERE order_id=? AND recipe_id=? LIMIT 1", (order_id, recipe_id)
            ).fetchone()
            if not remaining:
                connection.execute(
                    "DELETE FROM meal_dish_states WHERE order_id=? AND recipe_id=?", (order_id, recipe_id)
                )
                self._record_change(
                    connection, "meal_dish_state", f"{order_id}:{recipe_id}", "delete",
                    {"order_id": order_id, "recipe_id": recipe_id},
                )
            return {"op_id": op_id, "status": "accepted", "removed": bool(existing)}

        current_quantity = float(existing["quantity"]) if existing else 0.0
        if action == "add_quantity":
            quantity = current_quantity + float(operation.get("quantity") or 0)
        elif action == "set_quantity":
            quantity = float(operation.get("quantity") or 0)
        else:
            quantity = current_quantity
        if action == "set_note" and existing is None:
            return {
                "op_id": op_id, "status": "conflict", "reason": "selection_missing",
                "message": "对应点餐已不存在，备注没有提交",
            }
        if quantity <= 0 and action != "set_note":
            return self._apply_meal_operation(
                connection, device_id,
                {**operation, "action": "remove_selection", "device_id": target_device}, op_id,
            )
        if quantity > 20:
            return {
                "op_id": op_id, "status": "conflict", "reason": "invalid_quantity",
                "message": "单人单道菜最多为 20 份",
            }
        note = str(operation.get("note") if action == "set_note" else (existing["note"] if existing else ""))[:500]
        connection.execute(
            "INSERT INTO meal_selections VALUES (?,?,?,?,?,?) ON CONFLICT(order_id,device_id,recipe_id) "
            "DO UPDATE SET quantity=excluded.quantity,note=excluded.note,updated_at=excluded.updated_at",
            (order_id, target_device, recipe_id, quantity, note, now),
        )
        row = self._meal_selection_row(connection, order_id, target_device, recipe_id)
        payload = self._selection_payload(row)
        self._record_change(
            connection, "meal_selection", f"{order_id}:{target_device}:{recipe_id}", "upsert", payload
        )
        self._ensure_dish_state(connection, order_id, recipe_id)
        return {"op_id": op_id, "status": "accepted", "selection": payload}

    def _apply_meal_plan_operation(
        self, connection: sqlite3.Connection, device_id: str, operation: dict[str, Any], op_id: str
    ) -> dict[str, Any]:
        del device_id
        action = str(operation.get("action") or "")
        if action not in {"upsert", "delete"}:
            raise ValidationError("Meal plan action must be upsert or delete")
        payload = dict(operation.get("payload") or {})
        entity_id = str(payload.get("id") or operation.get("entity_id") or "").strip()
        if not entity_id or len(entity_id) > 80:
            raise ValidationError("Meal plan id is required")
        existing = connection.execute("SELECT * FROM meal_plans WHERE id=?", (entity_id,)).fetchone()
        base_version = int(operation.get("base_version") or 0)
        if existing is not None and int(existing["version"]) != base_version:
            return {
                "op_id": op_id, "status": "conflict", "reason": "version_mismatch",
                "server": json.loads(str(existing["payload_json"])),
            }
        if existing is None and base_version:
            return {"op_id": op_id, "status": "conflict", "reason": "missing_server_record"}
        now = utc_now()
        version = base_version + 1
        if action == "delete":
            if existing is None:
                return {"op_id": op_id, "status": "accepted", "entity_id": entity_id, "version": 0}
            deleted = {**json.loads(str(existing["payload_json"])), "version": version, "deleted_at": now}
            connection.execute(
                "UPDATE meal_plans SET payload_json=?,version=?,updated_at=?,deleted_at=? WHERE id=?",
                (_canonical_json(deleted), version, now, now, entity_id),
            )
            self._record_change(connection, "meal_plan", entity_id, "delete", deleted)
            return {"op_id": op_id, "status": "accepted", "entity_id": entity_id, "version": version}
        name = str(payload.get("name") or "").strip()
        items = payload.get("items")
        if not name or not isinstance(items, list) or not items:
            raise ValidationError("Meal plan requires a name and at least one item")
        created_at = str(existing["created_at"]) if existing else now
        clean = {
            **payload, "id": entity_id, "name": name[:120], "items": items,
            "version": version, "created_at": created_at, "updated_at": now, "deleted_at": None,
        }
        connection.execute(
            "INSERT INTO meal_plans VALUES (?,?,?,?,?,NULL) ON CONFLICT(id) DO UPDATE SET "
            "payload_json=excluded.payload_json,version=excluded.version,updated_at=excluded.updated_at,deleted_at=NULL",
            (entity_id, _canonical_json(clean), version, created_at, now),
        )
        self._record_change(connection, "meal_plan", entity_id, "upsert", clean)
        return {"op_id": op_id, "status": "accepted", "entity_id": entity_id, "version": version}


    def list_meal_plans(self, include_deleted: bool = False) -> list[dict[str, Any]]:
        where = "" if include_deleted else "WHERE deleted_at IS NULL"
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT payload_json FROM meal_plans {where} ORDER BY updated_at DESC"
            ).fetchall()
        return [json.loads(str(row["payload_json"])) for row in rows]

    def list_meal_history(self, limit: int = 20) -> list[dict[str, Any]]:
        safe_limit = max(1, min(100, int(limit)))
        with self._connect() as connection:
            orders = connection.execute(
                "SELECT * FROM meal_orders WHERE status='completed' "
                "ORDER BY completed_at DESC,created_at DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
            return [self._meal_snapshot(connection, order) for order in orders]
