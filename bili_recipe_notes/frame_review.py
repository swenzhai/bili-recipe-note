"""Two-pass visual assessment of source footage using the installed selector."""
from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import tempfile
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
from .frame_selection_pdf import is_pdf_source, prepare_pdf, review_source
from .storage import atomic_write_bytes, atomic_write_json, file_lock, read_json, try_operation_lock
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


def _acquire(stage):
    handle = try_operation_lock(stage / 'index.json')
    if handle is None:
        raise RuntimeError('此菜谱正在核对画面')
    return handle


@contextmanager
def _review_lock(stage):
    # Only hold the short gate while opening the native lock. Video decoding
    # can take much longer than a stale lock file timeout.
    with file_lock(stage):
        handle = _acquire(stage)
    with handle:
        yield


def start_review_batch(ctx, identities, *, media_batch=None, whole_source=False, **options):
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
    arguments = {key: values[key] for key in PARAMETERS}
    if media_batch is not None:
        arguments['media_batch'] = media_batch
    if whole_source:
        arguments['whole_source'] = True
    return start_settings_operation(ctx, 'frame_review', arguments, items=items)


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


def cover_inputs(folder, inputs, video_digest):
    """Only a complete single-dish recovery may include silent shots outside its captions."""
    recipe, source, lines = inputs['recipe'], inputs['source'], inputs['transcript']
    raw = read_json_cached(folder / 'recipe.json')
    metadata = read_json_cached(folder / 'source.json')
    spans = [{'start_index': 0, 'end_index': len(lines) - 1}]
    frames = metadata.get('caption_frames') if isinstance(metadata, dict) else None
    if (not isinstance(raw, dict) or type(raw.get('dish_count')) is not int or raw['dish_count'] != 1
            or type(raw.get('dish_index')) is not int or raw['dish_index'] != 1 or recipe.get('dish_id')
            or folder.parent.name == 'dishes' or (folder / 'dishes').exists()
            or source.get('dish_id') or source.get('source_time_ranges') or source.get('source_segment_ranges')
            or not lines or not recipe.get('source_url') or recipe['source_url'] != source.get('source_url')
            or not isinstance(frames, list) or len(frames) != len(lines)
            or any(not isinstance(frame, dict) or 'start' not in line or 'end' not in line
                   or frame.get('time') != line['start'] for frame, line in zip(frames, lines))
            or not re.fullmatch('[a-f0-9]{64}', str(metadata.get('recovery_fingerprint')))
            or metadata.get('transcript_source') != 'screen_captions'
            or not isinstance(video_digest, str) or not re.fullmatch('[a-f0-9]{64}', video_digest)
            or video_digest != metadata.get('video_sha256')
            or recipe.get('source_segment_ranges') != spans
            or selection._recipe_time_ranges(recipe) != [{'start': lines[0]['start'], 'end': lines[-1]['end']}]):
        raise ValueError('仅核实过完整原片、全部画面字幕均属于同一道菜的独立菜谱可以全片补选')
    return {**inputs, 'recipe': {**recipe, 'source_time_ranges': None}}


def _stage_pdf(recipe, work, project_root):
    source = review_source(recipe, project_root)
    digest = file_sha256(source)
    if work.is_symlink():
        raise ValueError('选图下载目录不允许符号链接')
    work.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as scratch:
        video, pages = prepare_pdf(source.as_uri(), recipe, Path(scratch))
        # Retain one lossless copy, plus the original size and RGB digest for each unpadded page.
        for page in pages:
            with Image.open(page.pop('path')) as image:
                page['rgb_sha256'] = hashlib.sha256(image.convert('RGB').tobytes()).hexdigest()
        if file_sha256(source) != digest:
            raise ValueError('选图期间 PDF 原文件发生变化')
        video = video.replace(work / video.name)
    return video, {'pdf_sha256': digest, 'pdf_pages': pages}


def _sampling(parameters, pages):
    if not pages:
        return parameters
    return dict(parameters, interval=1.0, coarse_limit=max(parameters['coarse_limit'], len(pages)))


def prepare(ctx, batch, folder, *, media_batch=None, whole_source=False, **parameters):
    visibility = ctx.store.recipe_visibility_states([folder])[str(folder)]
    if not visibility['visible']:
        raise ValueError('菜谱不可见或已下架')
    recipe = read_json_cached(folder / 'recipe.json')
    if has_manually_approved_cover(recipe) or frame_selection_eligibility(folder, parameters['requirement'], visibility):
        raise ValueError('已确认封面或非成品菜谱，跳过选图')
    _, _, _, key = selection._locations(ctx.root, folder)
    stage = _stage(key, batch, ctx.store.project_root)
    fingerprint, inputs = selection._fingerprint(folder)
    stage.mkdir(exist_ok=True, parents=True)
    with _review_lock(stage):
        pdf = {}
        if is_pdf_source(str(recipe.get('source_url', ''))):
            if media_batch or whole_source or selection._recipe_time_ranges(inputs['recipe']):
                raise ValueError('PDF 选图不能使用视频批次或视频时间范围')
            video, pdf = _stage_pdf(recipe, stage / 'download', ctx.store.project_root)
            parameters = _sampling(parameters, pdf['pdf_pages'])
        elif media_batch:
            import os
            from .step_media import source_video

            original = source_video(ctx, media_batch, inputs['recipe']['source_url'])
            work = stage / 'download'
            if work.is_symlink():
                raise ValueError('选图下载目录不允许符号链接')
            work.mkdir(exist_ok=True)
            video = work / original.name
            if not video.exists():
                os.link(original, video)
            if video.is_symlink() or not video.samefile(original):
                raise ValueError('任务关联的视频已更改')
        elif (video := selection._existing_video(folder)) is None:
            url = parse_source(inputs['recipe'].get('source_url', '')).url
            work = stage / 'download'
            if work.is_symlink():
                raise ValueError('选图下载目录不允许符号链接')
            work.mkdir(exist_ok=True)
            video = selection._inside(download_cover_video(url, work, cookies=ctx.config().cookies), work)
        digest = file_sha256(video)
        if whole_source:
            inputs = cover_inputs(folder, inputs, digest)
        pipeline = _selector()
        rows = _previews(stage, 'coarse', pipeline.coarse_samples(
            video, parameters['interval'], parameters['coarse_limit'], selection._recipe_time_ranges(inputs['recipe'])), inputs)
        if pdf:
            if [row['frame_index'] for row in rows] != list(range(len(pdf['pdf_pages']))):
                raise ValueError('PDF 选图未覆盖全部指定页')
            for row, page in zip(rows, pdf['pdf_pages']):
                row['page_number'] = page['page_number']
        if not rows or file_sha256(video) != digest or selection._fingerprint(folder)[0] != fingerprint:
            raise ValueError('无可用画面，或来源在选帧时被修改')
        manifest = {'fingerprint': fingerprint, 'parameters': parameters, 'video_sha256': digest, 'coarse': rows,
                    'whole_source': whole_source, **pdf,
                    'download': video.name if video.parent == stage / 'download' else None}
        _save_manifest(stage, manifest)
    return {'count': len(rows)}


def _manifest_digest(manifest):
    values = {key: value for key, value in manifest.items() if key != 'manifest_sha256'}
    return hashlib.sha256(json.dumps(values, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _save_manifest(stage, manifest):
    manifest['manifest_sha256'] = _manifest_digest(manifest)
    atomic_write_json(stage / 'index.json', manifest, backup=False)


def _load(stage, fingerprint):
    manifest = read_json(stage / 'index.json', expected_type=dict)
    if 'manifest_sha256' in manifest and manifest['manifest_sha256'] != _manifest_digest(manifest):
        raise ValueError('核对清单已更改，请重新采样')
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
            candidate = manifest[phase][index]
            candidate['judgment'] = pipeline.validate_judgment(result)
            candidate.pop('display_crop', None)
            if 'display_crop' in judgment:
                if 'pdf_pages' in manifest:
                    raise ValueError('PDF 选图仅支持完整原页')
                if not result['matches_requirement']:
                    raise ValueError('仅可给核实为成品的画面指定展示区域')
                candidate['display_crop'] = selection.validate_display_crop(judgment['display_crop'])
        if phase == 'coarse':
            settings = manifest['parameters']
            if manifest.get('whole_source'):
                inputs = cover_inputs(folder, inputs, manifest['video_sha256'])
            samples = pipeline.refinement_samples(_video(folder, stage, manifest),
                [_candidate(row) for row in manifest['coarse']], settings['fine_fps'], settings['top_k'],
                settings['fine_limit'], selection._recipe_time_ranges(inputs['recipe']))
            manifest['fine'] = _previews(stage, 'fine', samples, inputs)
        _save_manifest(stage, manifest)
        return {'coarse': len(manifest['coarse']), 'fine': len(manifest['fine'])}


@contextmanager
def staged_video(ctx, folder, batch):
    """Share the verified full video with step/caption sampling for this same recipe."""
    key = selection._locations(ctx.root, folder)[3]
    stage = _stage(key, batch, ctx.store.project_root)
    if not stage.is_dir():
        raise ValueError('未找到此菜谱的选图原片')
    with _review_lock(stage):
        fingerprint = selection._fingerprint(folder)[0]
        manifest = _load(stage, fingerprint)
        video = _video(folder, stage, manifest)
        yield video
        if selection._fingerprint(folder)[0] != fingerprint or file_sha256(video) != manifest['video_sha256']:
            raise ValueError('补图期间菜谱或原视频已更改')


@contextmanager
def reviewed_video(folder, key, fingerprint, options):
    stage = _stage(key, options['review_batch'])
    if not stage.is_dir():
        raise ValueError('未找到此菜谱的选图原片')
    with _review_lock(stage):
        manifest = _load(stage, fingerprint)
        expected = _sampling({name: options[name] for name in PARAMETERS}, manifest.get('pdf_pages'))
        if (manifest['parameters'] != expected or 'fine' not in manifest
                or any(not row.get('judgment') for phase in ('coarse', 'fine') for row in manifest[phase])):
            raise ValueError('采样设置已变化或两轮核对尚未完成')
        yield _video(folder, stage, manifest), manifest


def _replay(video, output, inputs, manifest, reporter):
    # Older unsealed batches must reproduce both sampling rounds before export.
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


def _verified_frame(video, inputs, assessed, selected):
    """Check every reviewed pixel, score and source timestamp in one full decode."""
    import av

    pipeline = _selector()
    context = _context(inputs)
    ranges = selection._recipe_time_ranges(inputs['recipe'])
    pending = {row['frame_index']: row for row in assessed}
    if len(pending) != len(assessed):
        raise ValueError('核对的画面编号重复')
    image = None
    with av.open(str(video)) as container:
        stream = pipeline.video_stream(container)
        stream.thread_count = 4
        origin = previous = None
        for index, frame in enumerate(container.decode(stream)):
            if frame.pts is None or frame.time_base is None:
                raise ValueError('视频帧缺少 PTS')
            timestamp = float(frame.pts * frame.time_base)
            if previous is not None and timestamp < previous:
                raise ValueError('视频帧时间戳不单调')
            previous = timestamp
            if origin is None:
                origin = timestamp
            row = pending.pop(index, None)
            if row is None:
                continue
            relative = timestamp - origin
            if (frame.pts != row['pts'] or str(frame.time_base) != row['time_base']
                    or timestamp != row['timestamp_seconds'] or relative != row['relative_timestamp_seconds']
                    or not selection._in_ranges(relative, ranges)):
                raise ValueError('候选画面与原片 PTS 或菜品范围不一致')
            full = frame.to_image()
            preview = full.copy()
            preview.thumbnail((448, 448))
            if (hashlib.sha256(preview.tobytes()).hexdigest() != row['pixels']
                    or pipeline.quality(preview) != (row['sharpness'], row['extreme_exposure_fraction'])
                    or pipeline.frame_context(context, relative) != row['context']
                    or row['judgment'].get('context') != row['context']):
                raise ValueError('实际帧或字幕上下文与已核对的画面不一致')
            if index == selected:
                image = full
    if pending or (selected is not None and image is None):
        raise ValueError('原片缺少已核对的画面')
    return image


def select(video, output, inputs, manifest, reporter):
    if 'manifest_sha256' not in manifest:
        return _replay(video, output, inputs, manifest, reporter)
    pipeline = _selector()
    settings = manifest['parameters']
    if manifest['manifest_sha256'] != _manifest_digest(manifest) or not manifest['coarse']:
        raise ValueError('核对清单已更改或没有粗选画面')
    image_path, metadata_path = pipeline.validate_output(output)
    assessed = manifest['coarse'] + manifest['fine']
    candidates = []
    for phase in ('coarse', 'fine'):
        rows = manifest[phase]
        if len(rows) > settings[phase + '_limit']:
            raise ValueError('候选数与采样参数不符')
        for row in rows:
            candidate = _candidate(row)
            candidate.judgment = pipeline.validate_judgment(candidate.judgment)
            candidates.append(candidate)
        reporter.emit(phase, '核实分轮判断', frames_completed=len(candidates), frames_total=len(assessed),
                      phase_completed=len(rows), phase_total=len(rows))
    best = max(candidates, key=pipeline.rank)
    status = ('ok' if pipeline.acceptable(best) else
              'needs_review' if pipeline.reviewable(best) else 'not_found')
    exported = status != 'not_found'
    reporter.emit('validating', '逐帧核对原片、时间戳和字幕')
    image = _verified_frame(video, inputs, assessed, best.index if exported else None)
    if file_sha256(video) != manifest['video_sha256']:
        raise ValueError('原片在导出过程中已更改')
    # The caller owns a private run directory. Only verified output is published by the service.
    result = dict(schema_version=1, model='reviewed-frames', status=status, fallback=False,
                  input=str(video.resolve()), metadata=str(metadata_path.resolve()), video=pipeline.inspect_video(video),
                  requirement=settings['requirement'], image=None, selected=None,
                  parameters={**{key: value for key, value in settings.items() if key != 'requirement'},
                              'time_ranges': selection._recipe_time_ranges(inputs['recipe']), 'review_uncertain': True},
                  candidates=[pipeline.describe(candidate) for candidate in candidates],
                  reason='没有符合要求的成品画面')
    if exported:
        chosen = next(row for row in assessed if row['frame_index'] == best.index)
        if 'pdf_pages' in manifest:
            page = manifest['pdf_pages'][best.index]
            image = image.crop((0, 0, *page['dimensions'])).convert('RGB')
            if hashlib.sha256(image.tobytes()).hexdigest() != page['rgb_sha256']:
                raise ValueError('导出像素与核对的 PDF 原页不一致')
            result.update(page_number=page['page_number'], source_type='pdf')
        if 'display_crop' in chosen and status == 'ok':
            result['display_crop'] = selection.validate_display_crop(chosen['display_crop'])
        with io.BytesIO() as buffer:
            image.save(buffer, 'PNG')
            atomic_write_bytes(image_path, buffer.getvalue(), backup=False)
        result.update(image=str(image_path.resolve()), selected=pipeline.describe(best), dimensions=list(image.size),
                      reason=best.judgment['reason'])
    atomic_write_json(metadata_path, result, backup=False)
    return 0 if exported else 2


def discard(ctx, batch, identity):
    key = selection._locations(ctx.root, ctx.folder(identity))[-1]
    stage = _stage(key, batch, ctx.store.project_root)
    if stage.exists():
        # Windows cannot unlink an open lock file. The gate prevents a reader
        # from reopening the native lock between the close and removal.
        with file_lock(stage):
            if stage.exists():
                _acquire(stage).close()
                shutil.rmtree(stage)
        with suppress(OSError):
            stage.parent.rmdir()
