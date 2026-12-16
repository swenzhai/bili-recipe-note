from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from .data_paths import ensure_data_layout, relocate_value, state_dir
from .storage import CorruptDataError, atomic_write_json, file_lock, read_json


KNOWLEDGE_BASE_FILE_NAME = "knowledge_base.json"


KNOWLEDGE_CATEGORIES = ("技巧", "原理", "食材处理", "火候", "调味", "工具", "避坑", "其他")


@dataclass
class CookingKnowledgeEntry:
    id: str
    title: str
    category: str
    content: str
    rationale: str = ""
    applicable_to: list[str] = field(default_factory=list)
    evidence: str = ""
    tags: list[str] = field(default_factory=list)
    confidence: float | None = None
    source_title: str = ""
    source_url: str = ""
    source_output_folder: str = ""
    source_refs: list[dict[str, str]] = field(default_factory=list)
    source_kind: str = "video"
    source_excerpt: str = ""
    review_status: str = "draft"
    mastery: str = "new"
    review_count: int = 0
    last_reviewed_at: str = ""
    next_review_at: str = ""
    practice_records: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""


def knowledge_base_path(project_root: Path | None = None) -> Path:
    return state_dir(project_root) / KNOWLEDGE_BASE_FILE_NAME


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _clean_source_refs(value: Any) -> list[dict[str, str]]:
    refs: list[dict[str, str]] = []
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, dict):
                continue
            ref = {
                "title": str(item.get("title") or "").strip(),
                "url": str(item.get("url") or "").strip(),
                "output_folder": str(item.get("output_folder") or "").strip(),
                "evidence": str(item.get("evidence") or "").strip(),
                "excerpt": str(item.get("excerpt") or "").strip(),
            }
            if any(ref.values()):
                refs.append(ref)
    return refs


def _source_ref(entry: CookingKnowledgeEntry) -> dict[str, str] | None:
    ref = {
        "title": entry.source_title.strip(),
        "url": entry.source_url.strip(),
        "output_folder": entry.source_output_folder.strip(),
        "evidence": entry.evidence.strip(),
        "excerpt": entry.source_excerpt.strip(),
    }
    return ref if any(ref.values()) else None


def _merge_unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    merged: list[str] = []
    for item in items:
        cleaned = str(item).strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        merged.append(cleaned)
    return merged


def _merge_source_refs(entries: list[CookingKnowledgeEntry]) -> list[dict[str, str]]:
    refs: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for entry in entries:
        candidates = list(entry.source_refs)
        ref = _source_ref(entry)
        if ref:
            candidates.append(ref)
        for item in candidates:
            key = (item.get("title", ""), item.get("url", ""), item.get("output_folder", ""))
            if key in seen:
                continue
            seen.add(key)
            refs.append(item)
    return refs


def _entry_id(title: str, content: str, source_url: str) -> str:
    raw = "\n".join([title.strip(), content.strip(), source_url.strip()])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _entry_from_dict(data: dict[str, Any]) -> CookingKnowledgeEntry:
    title = str(data.get("title") or "").strip()
    content = str(data.get("content") or "").strip()
    source_url = str(data.get("source_url") or "").strip()
    entry_id = str(data.get("id") or "").strip() or _entry_id(title, content, source_url)
    return CookingKnowledgeEntry(
        id=entry_id,
        title=title,
        category=str(data.get("category") or "其他").strip() or "其他",
        content=content,
        rationale=str(data.get("rationale") or "").strip(),
        applicable_to=_clean_list(data.get("applicable_to")),
        evidence=str(data.get("evidence") or "").strip(),
        tags=_clean_list(data.get("tags")),
        confidence=float(data["confidence"]) if isinstance(data.get("confidence"), (int, float)) else None,
        source_title=str(data.get("source_title") or "").strip(),
        source_url=source_url,
        source_output_folder=str(data.get("source_output_folder") or "").strip(),
        source_refs=_clean_source_refs(data.get("source_refs")),
        source_kind=str(data.get("source_kind") or "video").strip() or "video",
        source_excerpt=str(data.get("source_excerpt") or "").strip(),
        review_status=(
            str(data.get("review_status") or "draft").strip()
            if str(data.get("review_status") or "draft").strip() in {"draft", "approved"}
            else "draft"
        ),
        mastery=str(data.get("mastery") or "new").strip() or "new",
        review_count=int(data.get("review_count") or 0),
        last_reviewed_at=str(data.get("last_reviewed_at") or "").strip(),
        next_review_at=str(data.get("next_review_at") or "").strip(),
        practice_records=data.get("practice_records") if isinstance(data.get("practice_records"), list) else [],
        created_at=str(data.get("created_at") or "").strip(),
        updated_at=str(data.get("updated_at") or "").strip(),
    )


def _load_knowledge_entries_from_path(path: Path) -> list[CookingKnowledgeEntry]:
    try:
        raw = read_json(path, expected_type=(dict, list))
    except CorruptDataError:
        raise
    if isinstance(raw, dict):
        if "entries" not in raw:
            raise CorruptDataError(f"Invalid knowledge base in {path}: missing entries field.")
        raw_entries = raw["entries"]
    else:
        raw_entries = raw
    if not isinstance(raw_entries, list):
        raise CorruptDataError(f"Invalid knowledge base in {path}: entries must be a list.")
    entries: list[CookingKnowledgeEntry] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(raw_entries):
        if not isinstance(item, dict):
            raise CorruptDataError(f"Invalid knowledge entry #{index + 1} in {path}: expected an object.")
        try:
            entry = _entry_from_dict(item)
        except (TypeError, ValueError) as exc:
            raise CorruptDataError(f"Invalid knowledge entry #{index + 1} in {path}: {exc}") from exc
        if not entry.title or not entry.content:
            raise CorruptDataError(
                f"Invalid knowledge entry #{index + 1} in {path}: title and content are required."
            )
        if entry.id in seen_ids:
            raise CorruptDataError(f"Duplicate knowledge entry id {entry.id!r} in {path}.")
        seen_ids.add(entry.id)
        entries.append(entry)
    return entries


def _relocate_document_url(value: str, project_root: Path | None) -> str:
    """Rebase known local document URLs without normalizing other sources."""

    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    if parsed.scheme != "file":
        return value
    source = unquote(parsed.path)
    if parsed.netloc and parsed.netloc != "localhost":
        source = f"//{parsed.netloc}{source}"
    elif re.match(r"^/[A-Za-z]:/", source):
        source = source[1:]
    relocated = relocate_value(source, project_root)
    if relocated == source:
        return value
    destination = urlsplit(Path(relocated).as_uri())
    return destination._replace(query=parsed.query, fragment=parsed.fragment).geturl()


def load_knowledge_entries(project_root: Path | None = None) -> list[CookingKnowledgeEntry]:
    path = knowledge_base_path(project_root)
    if not path.exists():
        return []
    entries = _load_knowledge_entries_from_path(path)
    for entry in entries:
        entry.source_url = _relocate_document_url(entry.source_url, project_root)
        entry.source_output_folder = relocate_value(entry.source_output_folder, project_root)
        for reference in entry.source_refs:
            if "url" in reference:
                reference["url"] = _relocate_document_url(reference["url"], project_root)
            if "output_folder" in reference:
                reference["output_folder"] = relocate_value(reference["output_folder"], project_root)
        for record in entry.practice_records:
            if "photo_path" in record:
                record["photo_path"] = relocate_value(record["photo_path"], project_root)
    return entries


def knowledge_quality_issues(entry: CookingKnowledgeEntry) -> list[str]:
    """Return actionable quality warnings without rejecting a valid draft."""
    issues: list[str] = []
    if not entry.source_url and not entry.source_output_folder:
        issues.append("缺少可回溯来源")
    if not entry.evidence:
        issues.append("缺少原文或视频依据")
    if len(entry.content) < 20:
        issues.append("可执行内容过短")
    if not entry.applicable_to:
        issues.append("未填写适用场景")
    if entry.confidence is not None and not 0 <= entry.confidence <= 1:
        issues.append("置信度应在 0 到 1 之间")
    return issues


def list_knowledge_backups(project_root: Path | None = None) -> list[Path]:
    path = knowledge_base_path(project_root)
    if not path.parent.exists():
        return []
    backups = list(path.parent.glob(f"{path.stem}.before-*{path.suffix}"))
    fixed = path.with_suffix(path.suffix + ".bak")
    if fixed.is_file():
        backups.append(fixed)
    return sorted((item for item in backups if item.is_file()), key=lambda item: item.stat().st_mtime, reverse=True)


def restore_knowledge_backup(backup: str | Path, project_root: Path | None = None) -> Path:
    backup_path = Path(backup).expanduser().resolve()
    path = knowledge_base_path(project_root)
    if not backup_path.is_file() or backup_path.parent != path.parent.resolve():
        raise ValueError("知识库备份路径无效")
    entries = _load_knowledge_entries_from_path(backup_path)
    return save_knowledge_entries(entries, project_root=project_root)


def _write_knowledge_entries(path: Path, entries: list[CookingKnowledgeEntry]) -> Path:
    ids = [entry.id for entry in entries]
    if len(ids) != len(set(ids)):
        raise ValueError("Knowledge entry ids must be unique.")
    if any(not entry.id or not entry.title or not entry.content for entry in entries):
        raise ValueError("Each knowledge entry requires a non-empty id, title, and content.")
    payload = {
        "version": 1,
        "updated_at": _now(),
        "entries": [asdict(entry) for entry in entries],
    }
    return atomic_write_json(path, payload)


def save_knowledge_entries(entries: list[CookingKnowledgeEntry], project_root: Path | None = None) -> Path:
    ensure_data_layout(project_root)
    path = knowledge_base_path(project_root)
    with file_lock(path):
        if path.exists():
            _load_knowledge_entries_from_path(path)
        return _write_knowledge_entries(path, entries)
