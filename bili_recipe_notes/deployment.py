from __future__ import annotations

import hashlib
import csv
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import zipfile
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Iterator
from urllib.parse import quote

from .data_paths import creators_dir, data_root, exports_dir, relocate_value, state_dir
from .database_backup import verify_database
from .storage import atomic_write_text, backup_path, read_json


DEPLOYMENT_FORMAT = "bili-recipe-notes-deployment"
DEPLOYMENT_VERSION = 3
DEPLOYMENT_ROOT = "bili-recipe-notes"
DATA_ROOT = "data"
MAX_DEPLOYMENT_FILES = 200_000
MAX_DEPLOYMENT_TOTAL_SIZE = 20 * 1024**3
MAX_MANIFEST_SIZE = 128 * 1024**2

APP_ROOT_FILES = {
    ".gitignore",
    ".gitkeep",
    "README.md",
    "TODO.md",
    "requirements.txt",
    "requirements-dev.txt",
    "start-ui-linux.sh",
    "start-ui-mac.command",
    "start-ui-windows.bat",
    "package-ui-mac.command",
    "package-ui-windows.bat",
    "bili-recipe-notes.spec",
    "bili-recipe-notes-ui.spec",
}
APP_DIRECTORIES = {
    ".github",
    "bili_recipe_notes",
    "contracts",
    "examples",
    "mobile",
    "tests",
    "web",
}
EXCLUDED_DIRECTORY_NAMES = {
    ".dart_tool",
    ".git",
    ".idea",
    ".next",
    ".pytest_cache",
    ".venv",
    ".vscode",
    "Pods",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
}
EXCLUDED_OUTPUT_DIRECTORIES = {"deployments", "handoffs", "exports", ".recycle-bin"}
EXCLUDED_OUTPUT_SUFFIXES = {
    ".bak",
    ".lock",
    ".m4a",
    ".mp3",
    ".mp4",
    ".tmp",
    ".wav",
    ".webm",
    ".zip",
}
SENSITIVE_FILE_NAMES = {
    ".env",
    ".env.local",
    "cookies.txt",
    "credentials.json",
    "service-account.json",
}
PATH_KEYS = {"output_folder", "source_path", "transcript_path", "recipe_path", "note_path", "job_path"}


@dataclass(frozen=True)
class DeploymentBundleResult:
    path: Path
    checksum_path: Path
    sha256: str
    app_file_count: int
    output_file_count: int
    state_file_count: int
    file_count: int
    source_size_bytes: int
    archive_size_bytes: int


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _safe_file(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    if any(part in EXCLUDED_DIRECTORY_NAMES for part in path.parts):
        return False
    lowered = path.name.lower()
    if lowered in SENSITIVE_FILE_NAMES or lowered.startswith(".env."):
        return False
    if lowered.endswith((".pyc", ".pyo", ".bak", ".tmp", ".lock", ".pem", ".key")):
        return False
    return True


def _application_files(project_root: Path) -> list[tuple[Path, PurePosixPath]]:
    files: list[tuple[Path, PurePosixPath]] = []
    for name in sorted(APP_ROOT_FILES):
        path = project_root / name
        if _safe_file(path):
            files.append((path, PurePosixPath(name)))
    for directory_name in sorted(APP_DIRECTORIES):
        directory = project_root / directory_name
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*")):
            if _safe_file(path):
                files.append((path, PurePosixPath(path.relative_to(project_root).as_posix())))
    return files


def _output_files(output_root: Path) -> list[tuple[Path, PurePosixPath]]:
    files: list[tuple[Path, PurePosixPath]] = []
    if not output_root.is_dir():
        return files
    for path in sorted(output_root.rglob("*")):
        if not _safe_file(path):
            continue
        relative = path.relative_to(output_root)
        if relative.parts[:2] == (".frame-selection", "tmp"):
            continue
        if relative.parts[:2] == (".frame-selection", "runs") and path.suffix.lower() in {".log", ".json"}:
            continue
        if relative.parts and relative.parts[0] in EXCLUDED_OUTPUT_DIRECTORIES:
            continue
        if path.suffix.lower() in EXCLUDED_OUTPUT_SUFFIXES:
            continue
        prefix = "creators" if relative.parts[0] == "creators" else "recipes"
        if prefix == "creators":
            relative = Path(*relative.parts[1:])
        files.append((path, PurePosixPath(prefix) / PurePosixPath(relative.as_posix())))
    return files


def _read_object(path: Path) -> dict[str, Any]:
    return read_json(path, expected_type=dict)


def _basename(value: Any) -> str:
    text = str(value or "").rstrip("/\\")
    if not text:
        return ""
    return re.split(r"[/\\]", text)[-1]


def _portable_recipe_path(value: Any, output_root: Path, project_root: Path) -> str | None:
    value = relocate_value(value, project_root)
    text = str(value or "").replace("\\", "/").rstrip("/")
    if not text:
        return None
    root_text = output_root.as_posix().rstrip("/")
    if text == root_text:
        return "data/recipes"
    if text.startswith(root_text + "/"):
        relative = text[len(root_text) + 1:]
    else:
        parts = PurePosixPath(text).parts
        markers = {"outputs", "recipes", output_root.name}
        indices = [index for index, part in enumerate(parts) if part in markers]
        relative = "/".join(parts[indices[-1] + 1:]) if indices else _basename(text)
    return (PurePosixPath("data/recipes") / relative).as_posix()


def _portable_value(value: Any, output_root: Path, project_root: Path, *, key: str = "") -> Any:
    lowered = key.casefold()
    if "cookie" in lowered:
        return None
    if isinstance(value, dict):
        return {
            str(item_key): _portable_value(item, output_root, project_root, key=str(item_key))
            for item_key, item in value.items()
        }
    if isinstance(value, list):
        return [_portable_value(item, output_root, project_root, key=key) for item in value]
    if key in {"out", "out_dir", "source_output_dir"}:
        return "data/recipes"
    if key in PATH_KEYS:
        return _portable_recipe_path(value, output_root, project_root)
    if key == "obsidian_vault_dir":
        return "data/exports/obsidian-vault"
    return value


def _portable_batch(path: Path, output_root: Path, project_root: Path) -> bytes:
    return _json_bytes(_portable_value(_read_object(path), output_root, project_root))


def _portable_config(path: Path, output_root: Path, project_root: Path) -> bytes:
    value = _portable_value(_read_object(path), output_root, project_root)
    value["out_dir"] = "data/recipes"
    value["cookies"] = None
    value["obsidian_vault_dir"] = "data/exports/obsidian-vault"
    return _json_bytes(value)


def _portable_output(path: Path, relative: PurePosixPath, output_root: Path, project_root: Path) -> bytes | Path:
    if path.name == "job.json":
        value = _portable_value(_read_object(path), output_root, project_root)
        folder = PurePosixPath(DATA_ROOT) / relative.parent
        for key in PATH_KEYS:
            if key not in value:
                continue
            if key == "output_folder":
                value[key] = folder.as_posix()
            else:
                filename = _basename(value.get(key))
                value[key] = (folder / filename).as_posix() if filename else None
        return _json_bytes(value)
    if relative.as_posix() == "recipes/curation-review/recipe-review.json":
        return _json_bytes(_portable_value(_read_object(path), output_root, project_root))
    if relative.as_posix() == "recipes/curation-review/recipe-review.csv":
        reader = csv.DictReader(StringIO(path.read_text(encoding="utf-8-sig")))
        rows = [_portable_value(row, output_root, project_root) for row in reader]
        buffer = StringIO()
        writer = csv.DictWriter(buffer, fieldnames=list(reader.fieldnames or []))
        writer.writeheader()
        writer.writerows(rows)
        return ("\ufeff" + buffer.getvalue()).encode("utf-8")
    if relative.parts[:2] == ("recipes", ".ai-review") and path.suffix == ".json":
        return _json_bytes(_portable_value(_read_object(path), output_root, project_root))
    return path


@contextmanager
def _sqlite_snapshot(path: Path, output_root: Path, project_root: Path, *, private: bool) -> Iterator[Path]:
    # SQLite backup includes committed WAL pages without copying live sidecars.
    with tempfile.TemporaryDirectory(prefix="bili-recipe-snapshot-") as temporary:
        snapshot_path = Path(temporary) / path.name
        uri = "file:" + quote(str(path.resolve()), safe="/") + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=15)) as source:
            with closing(sqlite3.connect(snapshot_path)) as snapshot:
                source.backup(snapshot)
                snapshot.execute("PRAGMA journal_mode=DELETE")
                tables = {row[0] for row in snapshot.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for table in ("recipes", "admin_recipe_cards"):
                    if path.name != "mobile-sync.sqlite3" or table not in tables:
                        continue
                    for recipe_id, folder in snapshot.execute(f"SELECT id,output_folder FROM {table}").fetchall():
                        snapshot.execute(
                            f"UPDATE {table} SET output_folder=? WHERE id=?",
                            (_portable_recipe_path(folder, output_root, project_root), recipe_id),
                        )
                if path.name == "mobile-sync.sqlite3" and "assets" in tables:
                    for digest, asset_path in snapshot.execute("SELECT sha256,path FROM assets").fetchall():
                        asset = str(relocate_value(asset_path, project_root)).replace("\\", "/")
                        media_marker = "/mobile-media/"
                        if media_marker in asset:
                            mapped = "data/state/mobile-media/" + asset.split(media_marker, 1)[1]
                        else:
                            mapped = _portable_recipe_path(asset, output_root, project_root)
                        snapshot.execute("UPDATE assets SET path=? WHERE sha256=?", (mapped, digest))
                snapshot.commit()
                if path.name == "mobile-sync.sqlite3":
                    snapshot.execute("VACUUM")
                    if private:
                        verify_database(snapshot)
        yield snapshot_path


def _state_paths(project_root: Path, *, private: bool) -> list[tuple[Path, Path]]:
    config_root = state_dir(project_root)
    if not private and not config_root.is_dir():
        config_root = project_root / ".bili-recipe-notes"
    files = []
    for path in sorted(config_root.rglob("*")):
        relative = path.relative_to(config_root)
        if relative.parts[0] in {'database-backups', 'resource-locks'}:
            continue
        if path.name.startswith(('automation.json', 'maintenance.json', 'cover-generation.json')):
            continue
        if path.name.startswith('household.json') and not private:
            continue
        # Access is initialized separately on the destination. Exporting live
        # sessions or the first-owner setup token would clone server access.
        if path.name.startswith(("access-control.json", "admin-setup-token")):
            continue
        if "cookies" in relative.parts or path.name.endswith(("-wal", "-shm", "-journal", ".run-lock")):
            continue
        # Keep recoverable JSON backups; transient locks and exports are omitted.
        is_backup = (
            path.name.endswith(".json.bak") and path.is_file() and not path.is_symlink()
            and path.name[:-4].lower() not in SENSITIVE_FILE_NAMES
            and not any(part in EXCLUDED_DIRECTORY_NAMES for part in path.parts)
        )
        if not _safe_file(path) and not is_backup:
            continue
        files.append((path, relative))
    return files


def _state_files(project_root: Path, output_root: Path, *, private: bool = False,
                 paths: list[tuple[Path, Path]] | None = None) -> Iterator[tuple[str, bytes | Path]]:
    for path, relative in paths if paths is not None else _state_paths(project_root, private=private):
        name = (PurePosixPath("state") / relative.as_posix()).as_posix()
        if path.name in {"config.json", "config.json.bak"}:
            data = _portable_config(path, output_root, project_root)
        elif relative.parts[0] == "batches" and path.name.endswith((".json", ".json.bak")):
            data = _portable_batch(path, output_root, project_root)
        elif path.suffix.lower() in {".sqlite", ".sqlite3", ".db"}:
            with _sqlite_snapshot(path, output_root, project_root, private=private and len(relative.parts) == 1) as snapshot:
                yield name, snapshot
            continue
        else:
            data = path if path.stat().st_size > 1024 * 1024 else path.read_bytes()
        yield name, data


def _support_files(project_root: Path) -> list[tuple[Path, PurePosixPath]]:
    files: list[tuple[Path, PurePosixPath]] = []
    directories = (
        (creators_dir(project_root), PurePosixPath("creators")),
        (data_root(project_root) / "sources", PurePosixPath("sources")),
        (exports_dir(project_root) / "obsidian-vault", PurePosixPath("exports/obsidian-vault")),
    )
    for root, prefix in directories:
        files.extend(
            (path, prefix / path.relative_to(root).as_posix())
            for path in sorted(root.rglob("*"))
            if _safe_file(path) and path.suffix.lower() not in EXCLUDED_OUTPUT_SUFFIXES
        )
    return files


def _deployment_guide() -> bytes:
    return """# Bili Recipe Notes 数据迁移包

本包包含菜谱数据、字幕、图片、UP 主链接清单、知识库、批次和整理记录，以及移动同步 SQLite 的一致快照、实践照片、JSON 备份、sources 原资料和默认 Obsidian 归档。
移动数据库含设备凭证、套餐、本餐、实践记录和人工上下架决定，请将本包作为私有备份保存。
应用源码、运行环境、Git 历史、Cookie、缓存和原始音视频不会写入本包。

## 恢复数据

在目标电脑先从 Git 获取同版本应用，再将本包解压到临时目录；包内统一的 `data/` 目录包含全部可迁移数据。将整个 `data/` 放到 Git 项目根目录即可；也可将其放到独立磁盘并设置 `BILI_RECIPE_DATA_DIR` 指向该目录。
新布局包含 `recipes/`、`creators/`、`state/`；启动应用后会更新移动菜谱索引。

如果目标项目已有同名数据，解压前请先备份；批次、任务、整理报告和移动数据库中的运行路径会在导出副本中转换为可移植路径，原数据不受影响。
""".encode("utf-8")


def _archive_info(name: str, executable: bool = False) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = ((0o755 if executable else 0o644) & 0xFFFF) << 16
    return info


def _write_member(
    archive: zipfile.ZipFile,
    relative: PurePosixPath,
    data: bytes | Path,
    records: list[dict[str, Any]],
    *,
    kind: str,
    executable: bool = False,
    stored: bool = False,
) -> None:
    name = (PurePosixPath(DEPLOYMENT_ROOT) / relative).as_posix()
    info = _archive_info(name, executable=executable)
    if stored:
        info.compress_type = zipfile.ZIP_STORED
    if isinstance(data, Path):
        info.file_size = data.stat().st_size
        with data.open("rb") as stream, archive.open(info, "w") as output:
            digest = stream_sha256(stream, output)
    else:
        archive.writestr(info, data)
        digest = hashlib.sha256(data).hexdigest()
    records.append(
        {
            "path": relative.as_posix(),
            "kind": kind,
            "size": info.file_size,
            "sha256": digest,
        }
    )


def deployment_paths(root: Path, output_root: Path, private: bool):
    output_files = _output_files(output_root)
    seen = {relative: path for path, relative in output_files}
    for path, relative in _support_files(root):
        if relative in seen:
            if seen[relative].read_bytes() != path.read_bytes():
                raise ValueError(f"UP 主清单在新旧数据目录中冲突：{relative}")
            continue
        output_files.append((path, relative))
        seen[relative] = path
    state_files = _state_paths(root, private=private)
    if private and not any(relative == Path("mobile-sync.sqlite3") for _, relative in state_files):
        raise ValueError("备份清单缺少同步数据库")
    return output_files, state_files


def private_sources(root, output_root):
    outputs, state = deployment_paths(root, output_root, True)
    for path, relative in outputs:
        yield relative.as_posix(), _portable_output(path, relative, output_root, root)
    yield from _state_files(root, output_root, private=True, paths=state)


def export_deployment_bundle(
    out_dir: str | Path,
    destination: str | Path | None = None,
    *,
    project_root: str | Path | None = None,
    private: bool = False,
) -> DeploymentBundleResult:
    root = Path(project_root or Path.cwd()).expanduser().resolve()
    output_path = Path(out_dir).expanduser()
    output_root = (output_path if output_path.is_absolute() else root / output_path).resolve()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = Path(destination).expanduser() if destination else exports_dir(root) / "deployments"
    if target.suffix.lower() != ".zip":
        target = target / f"bili-recipe-notes-{stamp}.deployment.zip"
    target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)

    output_files, state_files = deployment_paths(root, output_root, private)
    estimated = sum(path.stat().st_size for files in (output_files, state_files) for path, _ in files)
    _check_limits(len(output_files) + len(state_files) + 2, estimated)
    if private and shutil.disk_usage(target.parent).free < estimated:
        raise ValueError('备份盘可用空间不足，请改用其他目录或增量备份')
    records: list[dict[str, Any]] = []
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        with zipfile.ZipFile(temporary_path, "w", allowZip64=True) as archive:
            for path, relative in output_files:
                _write_member(
                    archive,
                    PurePosixPath(DATA_ROOT) / relative,
                    _portable_output(path, relative, output_root, root),
                    records,
                    kind="output",
                    stored=path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"},
                )
            for name, data in _state_files(root, output_root, private=private, paths=state_files):
                _write_member(archive, PurePosixPath(DATA_ROOT) / PurePosixPath(name), data, records, kind="state")
            _write_member(
                archive,
                PurePosixPath("DATA-MIGRATION.md"),
                _deployment_guide(),
                records,
                kind="guide",
            )
            manifest = {
                "format": DEPLOYMENT_FORMAT,
                "version": DEPLOYMENT_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "root": DEPLOYMENT_ROOT,
                "app_file_count": 0,
                "data_only": True,
                "data_root": DATA_ROOT,
                "output_file_count": len(output_files),
                "state_file_count": len(state_files),
                "source_size_bytes": sum(record["size"] for record in records),
                "files": records,
            }
            archive.writestr(
                _archive_info(f"{DEPLOYMENT_ROOT}/deployment-manifest.json"),
                _json_bytes(manifest),
            )
        validate_deployment_bundle(temporary_path)
        with temporary_path.open("rb") as stream:
            archive_sha256 = stream_sha256(stream)
        if target.exists():
            shutil.copy2(target, backup_path(target))
        os.replace(temporary_path, target)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise
    checksum_path = target.with_suffix(f"{target.suffix}.sha256")
    atomic_write_text(
        checksum_path,
        f"{archive_sha256}  {target.name}\n",
        backup=False,
    )
    return DeploymentBundleResult(
        path=target,
        checksum_path=checksum_path,
        sha256=archive_sha256,
        app_file_count=0,
        output_file_count=len(output_files),
        state_file_count=len(state_files),
        file_count=len(records),
        source_size_bytes=sum(record["size"] for record in records),
        archive_size_bytes=target.stat().st_size,
    )


def stream_sha256(stream: BinaryIO, destination: BinaryIO | None = None) -> str:
    digest = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
        if destination is not None:
            destination.write(chunk)
    return digest.hexdigest()


def _check_limits(count: int, size: int) -> None:
    if count > MAX_DEPLOYMENT_FILES:
        raise ValueError(f"部署包文件数量超过安全上限（{count} / {MAX_DEPLOYMENT_FILES}）")
    if size > MAX_DEPLOYMENT_TOTAL_SIZE:
        raise ValueError(f"部署包解压后大小超过安全上限（{size} / {MAX_DEPLOYMENT_TOTAL_SIZE} 字节）")


def _safe_member_name(info: zipfile.ZipInfo) -> str:
    path = PurePosixPath(info.filename)
    if (not path.parts or path.is_absolute() or ".." in path.parts or "\\" in info.filename
            or ":" in info.filename or info.orig_filename != path.as_posix()):
        raise ValueError(f"部署包包含不安全路径：{info.filename!r}")
    mode = (info.external_attr >> 16) & 0xFFFF
    if stat.S_IFMT(mode) not in {0, stat.S_IFREG}:
        raise ValueError(f"部署包不允许符号链接和特殊文件：{info.filename!r}")
    return path.as_posix()


def validate_deployment_bundle(path: str | Path | BinaryIO, *, extract_to: Path | None = None) -> dict[str, Any]:
    source = Path(path).expanduser() if isinstance(path, (str, Path)) else path
    with zipfile.ZipFile(source) as archive:
        infos = archive.infolist()
        _check_limits(len(infos), sum(info.file_size for info in infos))
        names = {_safe_member_name(info): info for info in infos}
        if len(names) != len(infos):
            raise ValueError("部署包包含重复文件名")
        manifest_name = f"{DEPLOYMENT_ROOT}/deployment-manifest.json"
        if manifest_name not in names:
            raise ValueError("部署包缺少 deployment-manifest.json")
        if names[manifest_name].file_size > MAX_MANIFEST_SIZE:
            raise ValueError("部署包清单过大")
        manifest = json.loads(archive.read(manifest_name))
        if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
            raise ValueError("部署包清单格式错误")
        if manifest.get("format") != DEPLOYMENT_FORMAT or manifest.get("version") not in (2, DEPLOYMENT_VERSION):
            raise ValueError("不支持的部署包格式或版本")
        if manifest.get("data_only") is not True:
            raise ValueError("部署包不是数据迁移包")
        if manifest.get("data_root") != DATA_ROOT:
            raise ValueError("部署包缺少统一 data 数据根目录")
        if extract_to is not None:
            extract_to.mkdir(mode=0o700)
        expected_names = {manifest_name}
        for record in manifest["files"]:
            if not isinstance(record, dict):
                raise ValueError("部署包清单记录格式错误")
            relative = str(record.get("path") or "")
            name = f"{DEPLOYMENT_ROOT}/{relative}"
            if name in expected_names or name not in names:
                raise ValueError(f"部署包清单不一致：{relative}")
            expected_names.add(name)
            if record.get("kind") == "app" or not (relative.startswith("data/") or relative == "DATA-MIGRATION.md"):
                raise ValueError("数据迁移包不应包含应用文件")
            if names[name].file_size != record.get("size"):
                raise ValueError(f"部署包文件大小校验失败：{relative}")
            target = None
            if extract_to is not None and relative.startswith("data/"):
                target = extract_to / relative.removeprefix("data/")
                target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(name) as stream, (target.open("xb") if target else nullcontext()) as output:
                digest = stream_sha256(stream, output)
            if digest != record.get("sha256"):
                raise ValueError(f"部署包文件哈希校验失败：{relative}")
        if set(names) != expected_names:
            raise ValueError("部署包包含未登记文件")
        return manifest
