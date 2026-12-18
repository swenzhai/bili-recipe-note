from __future__ import annotations

import argparse
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import uuid
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .data_paths import DATA_DIR_ENV, data_root
from . import backup_volumes
from .database_backup import verify_database
from .deployment import DeploymentBundleResult, export_deployment_bundle, stream_sha256, validate_deployment_bundle
from .stop_ui import read_process, server_label
from .storage import StorageError, file_lock
from .sync_common import DATABASE_FILE_NAME


PROJECT = Path(__file__).resolve().parents[1]
BACKUP_NAME = re.compile(r"recipe-backup-\d{8}T\d{12}Z-[0-9a-f]{8}\.zip")
LOCAL_SETTINGS = ("access-control.json", "admin-setup-token", "cover-generation.json", "automation.json", "maintenance.json")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid.uuid4().hex[:8]


def _backups(directory: Path) -> list[Path]:
    complete = []
    for path in directory.glob("recipe-backup-*.zip"):
        if not BACKUP_NAME.fullmatch(path.name):
            continue
        if all(item.is_file() and not item.is_symlink() for item in (path, path.with_suffix(".zip.sha256"))):
            complete.append(path)
    return sorted(complete, reverse=True)


def backup(project: Path, directory: Path, keep: int, *, incremental=False, volume_mib=None) -> DeploymentBundleResult:
    root = data_root(project)
    database = root / "state" / DATABASE_FILE_NAME
    if not database.is_file() or database.is_symlink() or not (root / "recipes").is_dir():
        raise ValueError(f"请确认数据根目录下有同步数据库及 recipes 目录（{root}）")
    if keep < 0:
        raise ValueError("--keep 不能为负数")
    directory = directory.expanduser().resolve()
    if any(directory.is_relative_to(root / name) for name in ("state", "recipes", "sources", "creators", "exports/obsidian-vault")):
        raise ValueError("备份目录不能放在待打包的目录内")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock(directory / ".rotation", timeout=0, stale_after=86400):
        if volume_mib is not None or incremental:
            return backup_volumes.create(project, root, directory, _stamp(), keep, incremental,
                                         4096 if volume_mib is None else volume_mib)
        previous = _backups(directory)
        result = export_deployment_bundle(root / "recipes", directory / f"recipe-backup-{_stamp()}.zip",
                                          project_root=project, private=True)
        if keep:
            for obsolete in previous[keep - 1:]:
                obsolete.unlink()
                obsolete.with_suffix(".zip.sha256").unlink()
    return result


def _unpack(source: Path, staged: Path) -> None:
    if source.suffix == '.json':
        backup_volumes.verify(source, staged)
    else:
        _unpack_zip(source, staged)
    database = staged / "state" / DATABASE_FILE_NAME
    if not database.is_file():
        raise ValueError("数据包缺少同步数据库")
    with closing(sqlite3.connect(database)) as connection:
        verify_database(connection)
        with connection:
            connection.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('restore_epoch',?)", (uuid.uuid4().hex,))


def _unpack_zip(source: Path, staged: Path) -> None:
    checksum = source.with_suffix(source.suffix + ".sha256")
    if not checksum.is_file():
        raise ValueError(f"缺少同名校验文件 {checksum}")
    with checksum.open(encoding="utf-8") as sidecar:
        expected = sidecar.readline(4096).split(maxsplit=1)
    with source.open("rb") as stream:
        if not expected or stream_sha256(stream) != expected[0].lower():
            raise ValueError("整包 SHA-256 校验失败")
        stream.seek(0)
        validate_deployment_bundle(stream, extract_to=staged)


def _check_destination(project: Path, target: Path, replace: bool) -> None:
    configured = Path(os.environ.get(DATA_DIR_ENV, "").strip() or "data").expanduser()
    if ((project / configured).is_symlink() or project.is_relative_to(target) or target == Path.home()
            or (target / ".git").exists() or target.is_mount()):
        raise ValueError(f"拒绝替换该目录 {target}")
    if not target.exists() or not any(target.iterdir()):
        return
    if not replace:
        raise ValueError(f"目标目录非空 {target}，请改用空目录或停服后指定 --replace")
    if not any((target / name).is_dir() for name in ("recipes", "creators", "state")):
        raise ValueError(f"无法识别目标数据目录 {target}")
    if Path("/proc").is_dir():
        for path in Path("/proc").iterdir():
            if not path.name.isdecimal() or int(path.name) == os.getpid():
                continue
            process = read_process(int(path.name))
            if not process or process.cwd != project:
                continue
            if server_label(process.argv, project, project) or any(arg.startswith("bili_recipe_notes") for arg in process.argv):
                raise ValueError(f"请先停止本项目的服务和后台任务（PID {process.pid}）")


def _keep_local_settings(target: Path, staged: Path) -> None:
    for name in (*LOCAL_SETTINGS, "household.json"):
        if name == "household.json" and (staged / "state" / name).exists():
            continue
        for suffix in ("", ".bak"):
            source = target / "state" / (name + suffix)
            destination = staged / "state" / source.name
            destination.unlink(missing_ok=True)
            if source.is_symlink():
                raise ValueError(f"无法自动迁移本机配置的符号链接 {source}")
            if source.is_file():
                shutil.copy2(source, destination)
    for name in ("state/cookies", "sources/videos"):
        source = target / name
        if source.is_dir() and not source.is_symlink():
            shutil.copytree(source, staged / name, dirs_exist_ok=True, symlinks=True)


def restore(project: Path, source: Path, *, verify_only: bool = False, replace: bool = False) -> Path | None:
    target = data_root(project)
    if verify_only:
        with tempfile.TemporaryDirectory(prefix="recipe-verify-") as temporary:
            _unpack(source, Path(temporary) / "data")
        return None
    _check_destination(project, target, replace)
    target.parent.mkdir(parents=True, exist_ok=True)
    with (
        file_lock(target.with_name(f".{target.name}.restore"), timeout=0, stale_after=86400),
        tempfile.TemporaryDirectory(prefix=f".{target.name}.restore-", dir=target.parent) as temporary,
    ):
        staged = Path(temporary) / "data"
        _unpack(source, staged)
        _keep_local_settings(target, staged)
        _check_destination(project, target, replace)
        previous = None
        if target.exists() and any(target.iterdir()):
            previous = target.with_name(f".{target.name}.before-restore-{_stamp()}")
            target.rename(previous)
        try:
            staged.replace(target)
        except BaseException:
            if previous is not None:
                previous.rename(target)
            raise
        return previous


def main() -> int:
    root = data_root(PROJECT)
    directory = root / "exports" / "backups"
    parser = argparse.ArgumentParser(description="菜谱数据备份与恢复")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("backup", prog="./backup.sh", help="创建并校验私有备份")
    create.add_argument("directory", nargs="?", type=Path, default=directory, help="目标目录，默认 exports/backups/")
    create.add_argument("--keep", type=int, default=3, help="保留最近几份脚本备份，默认 3，0 表示全部保留")
    create.add_argument('--volume-mib', type=int, help='分卷备份，每卷上限 1 至 4096 MiB')
    create.add_argument('--incremental', action='store_true', help='增量分卷，复用前次数据块，默认每卷 4096 MiB')
    load = commands.add_parser("restore", prog="./restore.sh", help="校验或恢复可信的私有备份")
    load.add_argument("archive", nargs="?", type=Path, help="ZIP 或分卷 JSON 清单，默认选用最近一份脚本备份")
    flags = load.add_mutually_exclusive_group()
    flags.add_argument("--verify-only", action="store_true", help="在临时目录试解压和校验，不切换数据")
    flags.add_argument("--replace", action="store_true", help="已停服，保留原数据目录并切换到恢复结果")
    args = parser.parse_args()
    try:
        if args.command == "backup":
            print(f"正在备份 {root}", flush=True)
            result = backup(PROJECT, args.directory, args.keep, incremental=args.incremental, volume_mib=args.volume_mib)
            print(f"已校验 {result.file_count} 个文件，本次写入 {result.archive_size_bytes:,} 字节")
            print(result.path, result.checksum_path, sep="\n")
        else:
            source = args.archive
            if source is None:
                available = _backups(directory) + backup_volumes.snapshots(directory)
                if not available:
                    raise ValueError(f"{directory} 中没有备份，请指定 ZIP 文件或分卷清单")
                source = max(available)
            print(f"正在校验 {source}", flush=True)
            previous = restore(PROJECT, source.expanduser(), verify_only=args.verify_only, replace=args.replace)
            print("校验通过，未切换数据" if args.verify_only else f"已恢复至 {root}")
            if previous:
                print(f"原数据和历史备份保留在 {previous}")
    except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile, StorageError) as error:
        print(f"操作失败，{error}", file=sys.stderr)
        if args.command == 'backup' and not args.incremental and not args.volume_mib and '超过安全上限' in str(error):
            print('大库可使用 ./backup.sh --incremental 创建分卷备份', file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
