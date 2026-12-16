from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .data_paths import creators_dir, state_dir
from .storage import atomic_write_json, file_lock, read_json


class Automation(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    enabled: bool = False
    hour: int = Field(default=3, ge=0, le=23)
    minimum_free_gib: int = Field(default=5, ge=0, le=1024)
    backend: Literal['local', 'remote'] = 'local'
    remote_host: str = Field(default='', max_length=255)
    remote_engine: Literal['auto', 'transformers', 'vllm'] = 'vllm'
    generate_missing: bool = False
    introductions: bool = True
    download_slots: int = Field(default=2, ge=1, le=8)
    model_slots: int = Field(default=1, ge=1, le=8)
    gpu_slots: int = Field(default=1, ge=1, le=8)

    @model_validator(mode='after')
    def validate_host(self):
        if self.backend == 'remote' and not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*@[A-Za-z0-9][A-Za-z0-9_.-]*', self.remote_host):
            raise ValueError('请以 user@host 格式填写远端主机')
        return self

    def frame_options(self) -> dict:
        if self.backend == 'local':
            return {'backend': 'local', 'remote_host': None, 'remote_engine': 'auto'}
        return {'backend': 'remote', 'remote_host': self.remote_host, 'remote_engine': self.remote_engine}


def _path(root) -> Path:
    return state_dir(root) / 'automation.json'


def read_state(root) -> dict:
    path = _path(root)
    state = read_json(path, expected_type=dict) if path.is_file() else {}
    state['policy'] = Automation.model_validate(state.get('policy', {})).model_dump()
    return state


def configure(root, policy: Automation) -> dict:
    path = _path(root)
    with file_lock(path):
        state = read_state(root)
        state['policy'] = policy.model_dump()
        atomic_write_json(path, state)
        return state


@contextmanager
def resource_slot(resource: Literal['download', 'model', 'gpu'], *, timeout: float = 3600):
    from .storage import try_operation_lock

    path = _path(None)
    if not path.exists():
        yield
        return
    limit = read_state(None)['policy'][resource + '_slots']
    deadline = time.monotonic() + timeout
    while True:
        for index in range(limit):
            handle = try_operation_lock(path.parent / 'resource-locks' / f'{resource}-{index}')
            if handle:
                with handle:
                    yield
                return
        if time.monotonic() >= deadline:
            raise TimeoutError(f'{resource} 资源等待超时')
        time.sleep(0.5)


def _creators(root: Path) -> list[str]:
    result = set()
    for manifest in creators_dir(root).glob('*/creator.json'):
        if manifest.is_symlink() or manifest.parent.is_symlink():
            continue
        data = read_json(manifest, expected_type=dict)
        uid = str(data.get('uid') or manifest.parent.name.split('-')[0])
        if uid.isascii() and uid.isdigit():
            result.add(f'https://space.bilibili.com/{uid}/video')
    return sorted(result)


def tick(store, now=None):
    from .admin_creator_worker import list_creator_tasks, start_creator_task
    from .admin_full_refresh import list_tasks, start_task

    root = store.project_root
    path = _path(root)
    if not path.is_file():
        return
    now = now or datetime.now().astimezone()
    today = now.date().isoformat()
    with file_lock(path, stale_after=3600):
        state = read_state(root)
        policy = Automation.model_validate(state['policy'])
        if not policy.enabled or now.hour < policy.hour or state.get('finished_day') == today:
            return
        try:
            if shutil.disk_usage(root if not store.out_dir.exists() else store.out_dir).free < policy.minimum_free_gib * 2**30:
                raise ValueError('菜谱盘剩余空间低于预设阈值，已暂停自动更新')
            if state.get('day') != today:
                state.update(day=today, remaining=_creators(root), warnings=[], child=None, full_id=None)
            state['error'] = None
            if any(task['active'] for task in list_tasks(root)):
                state['current'] = '等待正在运行的完整更新'
            elif state.get('child'):
                child = next((item for item in list_creator_tasks(root) if item['batch_id'] == state['child']), None)
                if not child or not child['active']:
                    if not child or child['status'] != 'completed' or not child['items'][0].get('complete', True):
                        state['warnings'].append(f"{state['remaining'][0]} 清单更新失败或不完整")
                    state['remaining'].pop(0)
                    state['child'] = None
            elif state['remaining']:
                child = start_creator_task(root, state['remaining'][0])
                if not child.get('already_running'):
                    state['child'] = child['batch_id']
                state['current'] = f"更新 UP 主清单，剩余 {len(state['remaining'])} 个"
            else:
                task = start_task(root, store.out_dir)
                if not task.get('already_running'):
                    state.update(finished_day=today, full_id=task['id'], current='已提交完整更新')
        except Exception as error:
            state.update(error=str(error)[:500], current='自动更新失败，等待重试')
        atomic_write_json(path, state)


async def run_scheduler(store):
    while True:
        try:
            await asyncio.to_thread(tick, store)
        except Exception:
            logging.getLogger(__name__).exception('自动更新检查失败')
        await asyncio.sleep(60)
