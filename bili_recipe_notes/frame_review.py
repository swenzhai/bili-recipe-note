"""Two-pass visual assessment of source footage using the installed selector."""
from __future__ import annotations

import hashlib
import io
import re
import shutil
from contextlib import contextmanager, suppress
from importlib import import_module
from pathlib import Path

from PIL import Image

from . import frame_selection_service as selection
from .cover_policy import has_manually_approved_cover
from .data_paths import data_root
from .downloader import download_cover_video
from .file_cache import file_sha256, read_json_cached
from .frame_selection_eligibility import frame_selection_eligibility
from .storage import atomic_write_bytes, atomic_write_json, read_json, try_operation_lock
from .video_sources import parse_source

PARAMETERS = ('interval', 'coarse_limit', 'fine_fps', 'top_k', 'fine_limit', 'requirement')


def _selector():
    try:
        return import_module('external.video-frame-choose.video_frame_choose.pipeline')
    except ImportError as exc:
        raise selection.FrameSelectionConfigurationError('请安装视频选帧子模块及其采样依赖') from exc


def _stage(key, batch, project_root=None):
    if any(not isinstance(value, str) or not re.fullmatch('[a-f0-9]{32}', value) for value in (batch, key)):
        raise ValueError('无效的画面核对批次')
    path = data_root(project_root) / 'tmp' / 'frame-review' / batch / key
    if path.resolve() != path:
        raise ValueError('画面核对目录不允许符号链接')
    return path


@contextmanager
def _review_lock(stage):
    # Full video extraction can take longer than a stale lock file timeout.
    handle = try_operation_lock(stage / 'index.json')
    if handle is None:
        raise RuntimeError('此菜谱正在核对画面')
    with handle:
        yield


def start_review_batch(ctx, identities, **options):
    from .admin_settings import start_settings_operation

    if set(options) - set(PARAMETERS):
        raise ValueError('请仅传入采样参数与选图要求')
    values = selection.normalize_frame_options(options)
    if values['requirement'] != selection.frame_selection.DEFAULT_REQUIREMENT:
        raise ValueError('分轮核对仅支持菜品成品图')
    items = [{'recipe_id': identity} for identity in dict.fromkeys(identities)]
    if not items:
        raise ValueError('请先选择菜谱')
    _selector()
    return start_settings_operation(ctx, 'frame_review', {key: values[key] for key in PARAMETERS}, items=items)


def _context(inputs):
    pipeline = _selector()
    context = pipeline.validate_dish_context(selection._dish_context(inputs))
    ranges = selection._recipe_time_ranges(inputs['recipe'])
    context['segments'] = pipeline.scoped_segments(context['segments'], ranges)
    return context


def _previews(stage, phase, samples, inputs):
    pipeline = _selector()
    context = _context(inputs)
    rows = []
    for index, candidate in enumerate(samples):
        image = candidate.image
        with io.BytesIO() as stream:
            image.save(stream, 'PNG')
            atomic_write_bytes(stage / f'{phase}-{index}.png', stream.getvalue(), backup=False)
        rows.append({**pipeline.describe(candidate), 'pixels': hashlib.sha256(image.tobytes()).hexdigest(),
                     'context': pipeline.frame_context(context, candidate.relative_timestamp)})
    return rows


def prepare(ctx, batch, folder, **parameters):
    visibility = ctx.store.recipe_visibility_states([folder])[str(folder)]
    if not visibility['visible']:
        raise ValueError('菜谱不可见或已下架')
    recipe = read_json_cached(folder / 'recipe.json')
    if has_manually_approved_cover(recipe) or frame_selection_eligibility(folder, parameters['requirement'], visibility):
        raise ValueError('已确认封面或非成品菜谱，跳过选图')
    if str(recipe.get('source_url', '')).startswith('pdf:'):
        raise ValueError('分轮核对仅支持视频')
    _, _, _, key = selection._locations(ctx.root, folder)
    stage = _stage(key, batch, ctx.store.project_root)
    fingerprint, inputs = selection._fingerprint(folder)
    stage.mkdir(exist_ok=True, parents=True)
    with _review_lock(stage):
        video = selection._existing_video(folder)
        if video is None:
            url = parse_source(inputs['recipe'].get('source_url', '')).url
            work = stage / 'download'
            if work.is_symlink():
                raise ValueError('选图下载目录不允许符号链接')
            work.mkdir(exist_ok=True)
            video = selection._inside(download_cover_video(url, work, cookies=ctx.config().cookies), work)
        digest = file_sha256(video)
        pipeline = _selector()
        rows = _previews(stage, 'coarse', pipeline.coarse_samples(
            video, parameters['interval'], parameters['coarse_limit'], selection._recipe_time_ranges(inputs['recipe'])), inputs)
        if not rows or file_sha256(video) != digest or selection._fingerprint(folder)[0] != fingerprint:
            raise ValueError('无可用画面，或来源在选帧时被修改')
        manifest = {'fingerprint': fingerprint, 'parameters': parameters, 'video_sha256': digest, 'coarse': rows,
                    'download': video.name if video.parent == stage / 'download' else None}
        atomic_write_json(stage / 'index.json', manifest, backup=False)
    return {'count': len(rows)}


def _load(stage, fingerprint):
    manifest = read_json(stage / 'index.json', expected_type=dict)
    if manifest['fingerprint'] != fingerprint:
        raise ValueError('核对期间菜谱、字幕或来源发生变化')
    return manifest


def _video(folder, stage, manifest):
    name = manifest['download']
    video = selection._inside(stage / 'download' / name, stage) if name else selection._existing_video(folder)
    if video is None or file_sha256(video) != manifest['video_sha256']:
        raise ValueError('核对期间原视频已改变或丢失')
    return video


def previews(ctx, batch, identity, phase):
    folder = ctx.folder(identity)
    stage = _stage(selection._locations(ctx.root, folder)[-1], batch, ctx.store.project_root)
    manifest = _load(stage, selection._fingerprint(folder)[0])
    if phase not in ('coarse', 'fine') or phase not in manifest:
        raise ValueError('尚未生成本轮画面')
    result = []
    for index, row in enumerate(manifest[phase]):
        path = selection._inside(stage / f'{phase}-{index}.png', stage)
        with Image.open(path) as image:
            if hashlib.sha256(image.tobytes()).hexdigest() != row['pixels']:
                raise ValueError('选帧预览已失效')
        result.append({**row, 'path': path})
    return result


def _candidate(row):
    return _selector().Candidate(row['frame_index'], row['pts'], row['time_base'], row['timestamp_seconds'],
                                 row['relative_timestamp_seconds'], None, row['sharpness'],
                                 row['extreme_exposure_fraction'], row['judgment'])


def assess(ctx, batch, identity, phase, assessments):
    """Validate each visual decision before refining or passing it to the export queue."""
    folder = ctx.folder(identity)
    stage = _stage(selection._locations(ctx.root, folder)[-1], batch, ctx.store.project_root)
    pipeline = _selector()
    judging = import_module('external.video-frame-choose.video_frame_choose.judging')
    with _review_lock(stage):
        fingerprint, inputs = selection._fingerprint(folder)
        manifest = _load(stage, fingerprint)
        rows = previews(ctx, batch, identity, phase)
        if set(assessments) != set(range(len(rows))):
            raise ValueError('请逐帧提供核对结论')
        for index, row in enumerate(rows):
            judgment = assessments[index]
            if judgment.get('pixels') != row['pixels'] or judgment.get('pts') != row['pts']:
                raise ValueError('核对意见与画面不一致')
            result = judging.dish_judgment(judgment, judgment['observation'], row['context'])
            manifest[phase][index]['judgment'] = pipeline.validate_judgment(result)
        if phase == 'coarse':
            settings = manifest['parameters']
            samples = pipeline.refinement_samples(_video(folder, stage, manifest),
                [_candidate(row) for row in manifest['coarse']], settings['fine_fps'], settings['top_k'],
                settings['fine_limit'], selection._recipe_time_ranges(inputs['recipe']))
            manifest['fine'] = _previews(stage, 'fine', samples, inputs)
        atomic_write_json(stage / 'index.json', manifest, backup=False)
        return {'coarse': len(manifest['coarse']), 'fine': len(manifest['fine'])}


def reviewed_video(folder, key, fingerprint, options):
    stage = _stage(key, options['review_batch'])
    manifest = _load(stage, fingerprint)
    if (manifest['parameters'] != {name: options[name] for name in PARAMETERS} or 'fine' not in manifest
            or any(not row.get('judgment') for phase in ('coarse', 'fine') for row in manifest[phase])):
        raise ValueError('采样设置已变化或两轮核对尚未完成')
    return _video(folder, stage, manifest), manifest


def select(video, output, inputs, manifest, reporter):
    pipeline = _selector()
    assessed = manifest['coarse'] + manifest['fine']

    class ReviewedFrames:
        position = 0

        def judge_frame(self, image, requirement, *, context):
            row = assessed[self.position]
            if row['pixels'] != hashlib.sha256(image.tobytes()).hexdigest() or context != row['context']:
                raise ValueError('实际帧或字幕上下文与已核对的画面不一致')
            self.position += 1
            coarse = len(manifest['coarse'])
            phase = 'coarse' if self.position <= coarse else 'fine'
            reporter.emit(phase, row['judgment']['reason'], frames_completed=self.position, frames_total=len(assessed),
                          phase_completed=self.position if phase == 'coarse' else self.position - coarse,
                          phase_total=len(manifest[phase]), timestamp=row['relative_timestamp_seconds'])
            return row['judgment']

    result = pipeline.select(video, output, ReviewedFrames(), **manifest['parameters'], model_id='reviewed-frames',
                             dish_context=selection._dish_context(inputs), review_uncertain=True,
                             time_ranges=selection._recipe_time_ranges(inputs['recipe']))
    def frame_ids(rows):
        return [(row['frame_index'], row['pts'], row['time_base']) for row in rows]

    if (frame_ids(result['candidates']) != frame_ids(assessed)
            or manifest['video_sha256'] != file_sha256(video)):
        raise ValueError('导出的原片或候选 PTS 与已核对结果不符')
    return 2 if result['status'] == 'not_found' else 0


def discard(ctx, batch, identity):
    key = selection._locations(ctx.root, ctx.folder(identity))[-1]
    stage = _stage(key, batch, ctx.store.project_root)
    if stage.exists():
        shutil.rmtree(stage)
        with suppress(OSError):
            stage.parent.rmdir()
