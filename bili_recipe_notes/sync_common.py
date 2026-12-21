from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any
from . import link_only


SCHEMA_VERSION = 1
DATABASE_SCHEMA_VERSION = 10
PROTOCOL_VERSION = 2
MAX_SYNC_OPERATIONS = 100
MAX_SYNC_CHANGES = 200
MAX_PRACTICE_PHOTO_BYTES = 5 * 1024 * 1024
PAIRING_TTL_MINUTES = 10
DEVICE_SEEN_INTERVAL_SECONDS = 60
DATABASE_FILE_NAME = "mobile-sync.sqlite3"
MEDIA_DIR_NAME = "mobile-media"
SYNC_META_FILE_NAME = "sync-meta.json"
RECIPE_NAMESPACE = uuid.UUID("f7e7b2d5-96dd-43c6-a769-83e95f72bd39")
ALLOWED_OUTCOMES = {"", "success", "partial", "failed"}
LEGACY_CAPABILITIES = {"recipe", "practice_log"}
SUPPORTED_CAPABILITIES = LEGACY_CAPABILITIES | {
    "meal_plan", "meal_order", "meal_selection", "meal_dish_state"
}


class MobileSyncError(RuntimeError):
    pass


class AuthenticationError(MobileSyncError):
    pass


class ValidationError(MobileSyncError):
    pass


class VisibilityStateError(MobileSyncError):
    """Display decisions could not be read safely; do not assume visibility."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


normalize_source_url = link_only.source_key
