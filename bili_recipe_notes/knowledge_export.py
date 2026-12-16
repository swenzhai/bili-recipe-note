from __future__ import annotations

import csv
import re
from dataclasses import asdict
from pathlib import Path
from .data_paths import exports_dir
from .knowledge_storage import CookingKnowledgeEntry, load_knowledge_entries


def _markdown_for_entries(entries: list[CookingKnowledgeEntry]) -> str:
    lines = ["# 个人厨艺知识库", ""]
    for entry in entries:
        lines.extend([f"## {entry.title}", "", f"- 分类：{entry.category}", f"- 掌握状态：{entry.mastery}"])
        if entry.tags:
            lines.append(f"- 标签：{', '.join(entry.tags)}")
        lines.extend(["", entry.content, ""])
        if entry.rationale:
            lines.extend(["### 原理", "", entry.rationale, ""])
        if entry.applicable_to:
            lines.extend(["### 适用场景", "", *[f"- {item}" for item in entry.applicable_to], ""])
        if entry.evidence:
            lines.extend(["### 视频依据", "", entry.evidence, ""])
        if entry.source_excerpt:
            lines.extend(["### 原文摘录", "", entry.source_excerpt, ""])
        if entry.source_refs:
            lines.extend(["### 来源", ""])
            for ref in entry.source_refs:
                label = ref.get("title") or ref.get("url") or ref.get("output_folder") or "来源"
                lines.append(f"- {label}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def _safe_export_suffix(value: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", value.strip())
    return cleaned.strip("_")


def export_knowledge_base(kind: str = "markdown", category: str = "", project_root: Path | None = None) -> Path:
    entries = load_knowledge_entries(project_root)
    if category.strip():
        entries = [entry for entry in entries if entry.category == category.strip()]
    out_dir = exports_dir(project_root) / "knowledge"
    out_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"_{_safe_export_suffix(category)}" if category.strip() else ""
    if kind == "anki":
        path = out_dir / f"knowledge_base{suffix}_anki.tsv"
        with path.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.writer(file, delimiter="\t")
            for entry in entries:
                front = f"{entry.title}（{entry.category}）"
                back_parts = [entry.content]
                if entry.rationale:
                    back_parts.append(f"原理：{entry.rationale}")
                if entry.applicable_to:
                    back_parts.append(f"适用场景：{'；'.join(entry.applicable_to)}")
                if entry.evidence:
                    back_parts.append(f"依据：{entry.evidence}")
                tags = " ".join(entry.tags + [entry.category])
                writer.writerow([front, "<br>".join(back_parts), tags])
        return path
    if kind == "csv":
        path = out_dir / f"knowledge_base{suffix}.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.DictWriter(
                file,
                fieldnames=[
                    "id",
                    "title",
                    "category",
                    "content",
                    "rationale",
                    "applicable_to",
                    "tags",
                    "source_title",
                    "source_url",
                    "source_kind",
                    "source_excerpt",
                    "mastery",
                ],
            )
            writer.writeheader()
            for entry in entries:
                row = asdict(entry)
                row["applicable_to"] = "；".join(entry.applicable_to)
                row["tags"] = "；".join(entry.tags)
                writer.writerow({key: row.get(key, "") for key in writer.fieldnames})
        return path
    path = out_dir / f"knowledge_base{suffix}.md"
    path.write_text(_markdown_for_entries(entries), encoding="utf-8")
    return path
