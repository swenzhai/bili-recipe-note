from __future__ import annotations

import hashlib
import json
import re
import socket
from pathlib import Path
from typing import Any


ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


FLASH_STATE_KEY = "_ui_flash_message"


def _clean_error(exc: Exception) -> str:
    return ANSI_RE.sub("", str(exc)).strip()


def _recipe_to_data(recipe_path: Path) -> dict:
    data = json.loads(recipe_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("recipe.json 顶层必须是 JSON 对象")
    return data


def _safe_recipe_to_data(recipe_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        return _recipe_to_data(recipe_path), None
    except Exception as exc:  # noqa: BLE001 - malformed user data must stay local to one record
        return None, _clean_error(exc) or exc.__class__.__name__


def _record_key(path: str | Path) -> str:
    """Return a stable, Streamlit-safe identity for record-scoped widgets."""

    return hashlib.sha256(str(Path(path).absolute()).encode("utf-8")).hexdigest()[:16]


def _clear_state_prefix(st, prefix: str) -> None:
    for key in list(st.session_state):
        if str(key).startswith(prefix):
            del st.session_state[key]


def _rerun_with_notice(st, message: str, *, level: str = "success", clear_prefix: str | None = None) -> None:
    if clear_prefix:
        _clear_state_prefix(st, clear_prefix)
    st.session_state[FLASH_STATE_KEY] = {"level": level, "message": message}
    st.rerun()


def _lan_ip_address() -> str:
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        return str(probe.getsockname()[0])
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"
    finally:
        probe.close()


def _open_frame_selection_page(st, *, folder: Path | None = None, batch_id: str | None = None) -> None:
    if folder is None:
        st.session_state.pop("_frame_selection_scope_folders", None)
    else:
        st.session_state["_frame_selection_scope_folders"] = [str(folder.resolve())]
    if batch_id:
        st.session_state["frame_selection_batch_select"] = batch_id
    st.session_state["_next_page"] = "AI 菜品选图"
    st.rerun()
