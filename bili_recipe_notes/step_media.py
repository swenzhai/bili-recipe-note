"""Stage source frames independently of generated notes and publish checked step illustrations."""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import shutil
import tempfile
import uuid
from contextlib import closing, suppress
from pathlib import Path
from urllib.parse import unquote, urlparse

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .data_paths import data_root, resolve_stored_path
from .downloader import download_cover_video, download_lowres_video
from .file_cache import file_sha256, read_json_cached
from .frame_selection_pdf import PDFIUM_LOCK
from .frame_selection_service import _existing_video, _in_ranges, _recipe_time_ranges
from .recipe_models import RecipeStep
from .review_policy import fingerprint_review_content, get_review_state, list_review_history
from .screenshot import MAX_SAVED_STEP_IMAGES, optimize_screenshot_image, score_screenshot, step_candidate_timestamps
from .storage import atomic_write_bytes, atomic_write_json, file_lock, read_json
from .video_sources import parse_source


def start_step_media_batch(ctx, recipe_ids, *, interval: float | None = None, frame_batch=None) -> dict:
    from .admin_settings import start_settings_operation

    if interval is not None and (type(interval) not in (int, float) or not 0.25 <= interval <= 30):
        raise ValueError('画面字幕的采样间隔应在 0.25 到 30 秒之间')
    items = [{'recipe_id': identity} for identity in dict.fromkeys(recipe_ids)]
    if not items:
        raise ValueError('请先选择菜谱')
    arguments = {'interval': interval}
    if frame_batch is not None:
        arguments['frame_batch'] = frame_batch
    return start_settings_operation(ctx, 'step_media', arguments, items=items)


def _stage(ctx, operation_id, recipe_id):
    if not isinstance(operation_id, str) or not re.fullmatch('[a-f0-9]{32}', operation_id):
        raise ValueError('无效的补图任务')
    key = hashlib.sha256(recipe_id.encode()).hexdigest()
    path = data_root(ctx.store.project_root) / 'tmp' / 'step-media' / operation_id / key
    if path.resolve() != path:
        raise ValueError('补图任务目录不允许符号链接')
    return path


def start_source_media_batch(ctx, urls, *, interval: float | None = None, media_batch=None):
    """Retain original-resolution footage for new dishes until review and export finish."""
    from .admin_settings import start_settings_operation
    if interval is not None and (type(interval) not in (float, int) or not .25 <= interval <= 30):
        raise ValueError('画面字幕的采样间隔应在 0.25 到 30 秒之间')
    items = [{'id': url} for url in dict.fromkeys(parse_source(url).url for url in urls)]
    if not items:
        raise ValueError('请指定待核实的视频')
    return start_settings_operation(ctx, 'source_media', {'interval': interval, 'media_batch': media_batch}, items=items)


def prepare_source_media(ctx, operation_id, url, *, interval=None, media_batch=None):
    from . import link_only
    url = parse_source(url).url
    if link_only.reason_for(link_only.records(ctx.root), url):
        raise ValueError('仅保留链接的来源不能下载')
    stage = _stage(ctx, operation_id, url)
    stage.mkdir(parents=True, exist_ok=True)
    if media_batch:
        original = source_video(ctx, media_batch, url)
        path = stage / original.name
        if not path.exists():
            os.link(original, path)
        if path.is_symlink() or not path.samefile(original):
            raise ValueError('补采任务原片与已核实的视频不一致')
    else:
        path = download_cover_video(url, stage, cookies=ctx.config().cookies)
    return _index_source(stage, url, path, interval)


def stage_checked_source(ctx, folder, video, *, sha256, positions=None):
    """Reuse verified temporary Douyin footage for review without copying or keeping it in a recipe."""
    from . import douyin, link_only

    folder, video = Path(folder).absolute(), Path(video).absolute()
    if (folder.resolve() != folder or ctx.root not in folder.parents or folder.parent.name == 'dishes'
            or any(p.startswith('.') for p in folder.relative_to(ctx.root).parts)
            or any((folder / name).is_symlink() for name in ('source.json', 'job.json'))):
        raise ValueError('请指定库内原始视频来源')
    metadata = read_json(folder / 'source.json', expected_type=dict)
    job = read_json(folder / 'job.json', expected_type=dict)
    source = parse_source(metadata.get('source_url') or '')
    duration = metadata.get('duration')
    if (source.platform != 'douyin' or not source.video_id or metadata.get('dish_id')
            or any(row.get('video_id') != source.video_id or row.get('platform') != 'douyin'
                   or row.get('source_url') != source.url or row.get('duration') != duration
                   or row.get('creator_uid') != metadata.get('creator_uid') for row in (job, metadata))
            or type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0
            or link_only.reason_for(link_only.records(ctx.root), source.url)):
        raise ValueError('原片与采集任务不匹配或不允许回看')
    if (video.resolve() != video or (data_root(ctx.store.project_root) / 'tmp') not in video.parents
            or video.name != f'{source.video_id}.mp4' or not video.is_file()
            or file_sha256(video) != sha256 or metadata.get('video_sha256', sha256) != sha256
            or job.get('video_sha256', sha256) != sha256):
        raise ValueError('临时原片路径或校验值不一致')
    if positions is not None and (not isinstance(positions, list) or not 1 <= len(positions) <= 300
            or any(type(t) not in (int, float) or not 0 <= t < duration for t in positions)
            or positions != sorted(set(positions))):
        raise ValueError('原片采样时间须在片内且严格递增')
    douyin._validate_media(video, duration)
    operation_id = uuid.uuid4().hex
    stage = _stage(ctx, operation_id, source.url)
    stage.mkdir(parents=True)
    try:
        path = stage / video.name
        os.link(video, path)
        result = _index_source(stage, source.url, path, None, positions=positions)
        if result['video_sha256'] != sha256:
            raise ValueError('核对期间原片已更改')
    except BaseException:
        discard_candidates(ctx, operation_id, source.url)
        raise
    return {**result, 'id': operation_id, 'url': source.url}


def _index_source(stage, url, path, interval, *, positions=None):
    if path.parent != stage or path.is_symlink():
        raise ValueError('下载文件必须在任务目录中')
    digest = file_sha256(path)
    entries = []
    if interval is not None or positions is not None:
        for image, entry in _frames(path, {}, interval, positions=positions, record_frame_end=positions is not None):
            with image:
                if positions is not None and (not positions[len(entries)] <= entry['time'] < positions[len(entries)] + .5
                        or entries and entries[-1]['time'] >= entry['time']):
                    raise ValueError('原片回看位置与请求不一致')
                content = optimize_screenshot_image(image)
            key = hashlib.sha256(content).hexdigest()
            atomic_write_bytes(stage / f'{key}.jpg', content, backup=False)
            entries.append({**entry, 'sha256': key})
        if not entries or (positions is not None and len(entries) != len(positions)) or file_sha256(path) != digest:
            raise ValueError('原片已更改或没有可核对的画面')
    atomic_write_json(stage / 'index.json', {'recipe_id': url, 'video': path.name,
                      'video_sha256': digest, 'frames': entries,
                      **({'targeted': True} if positions is not None else {})}, backup=False)
    return {'count': len(entries), 'video_sha256': digest}


def source_video(ctx, operation_id, url):
    stage, manifest = candidates(ctx, operation_id, parse_source(url).url)
    path = stage / manifest['video']
    if path.resolve().parent != stage or path.is_symlink() or file_sha256(path) != manifest['video_sha256']:
        raise ValueError('任务原片已改变')
    return path


def _document(ctx, folder):
    from .reading_review import reading_document

    if not ctx.store.recipe_visibility_states([folder])[str(folder)]['visible']:
        raise ValueError('菜谱不可见或已下架')
    state = get_review_state(folder)
    if not state['content_fingerprint']:
        raise ValueError('菜谱来源无效')
    recipe = read_json_cached(folder / 'recipe.json')
    return reading_document(folder, recipe, state) or recipe, state['content_fingerprint']


def _signature(document, fingerprint):
    steps = [[step.get(key) for key in ('title', 'action', 'start_time', 'end_time')]
             for step in document.get('steps', [])]
    return hashlib.sha256(json.dumps([fingerprint, steps, document.get('pdf_pages')], sort_keys=True).encode()).hexdigest()


def _targets(document, interval, duration):
    ranges = _recipe_time_ranges(document)
    if interval is not None:
        spans = ranges or [{'start': 0, 'end': duration}]
        for span in spans:
            width = min(duration, span['end']) - span['start']
            if width > 0:
                stride = max(interval, width * len(spans) / 1500)
                for index in range(math.ceil(width / stride)):
                    yield span['start'] + stride * index, None
        return
    steps = document['steps']
    for index, step in enumerate(steps):
        if step.get('screenshot_path') or step.get('start_time') is None:
            continue
        following = steps[index + 1].get('start_time') if index + 1 < len(steps) else None
        for timestamp in step_candidate_timestamps(RecipeStep.model_validate(step), following,
                                                   time_ranges=ranges or [{'start': 0, 'end': duration}]):
            if timestamp < duration:
                yield timestamp, index


def _frames(video, document, interval, *, positions=None, record_frame_end=False, **open_options):
    import av

    with av.open(str(video), **open_options) as container:
        stream = container.streams.video[0]
        stream.thread_count = 2
        offset = stream.start_time or 0
        duration = float(stream.duration * stream.time_base) if stream.duration else container.duration / av.time_base
        ranges = _recipe_time_ranges(document)
        cursor = None
        current = -1
        frame = None
        targets = _targets(document, interval, duration) if positions is None else ((t, None) for t in positions)
        for target, index in sorted(targets):
            if cursor is None or target - current > 3:
                container.seek(offset + int(target / stream.time_base), stream=stream)
                cursor = container.decode(stream)
            if current < target:
                for frame in cursor:
                    if frame.pts is not None:
                        current = float((frame.pts - offset) * stream.time_base)
                        if current >= target:
                            break
                else:
                    return
            if _in_ranges(current, ranges) and current - target < 0.5:
                entry = {'step': index, 'time': current, 'pts': frame.pts}
                if record_frame_end and (getattr(frame, 'duration', None) or 0) > 0:
                    stop = min(duration, float((frame.pts - offset + frame.duration) * stream.time_base))
                    if stop > current:
                        entry['frame_end'] = stop
                yield frame.to_image(), entry


def _playback_frames(ctx, url, positions):
    import av
    from . import downloader, link_only
    from .automation import resource_slot

    source = parse_source(url)
    if source.platform != 'bilibili' or not (source.video_id or '').startswith('BV'):
        raise ValueError('请使用 Bilibili BV 视频链接')
    if link_only.reason_for(link_only.records(ctx.root), source.url):
        raise ValueError('仅保留链接的来源不能预览')
    info = downloader.fetch_video_info(source.url, cookies=ctx.config().cookies)
    if str(info.get('id') or '').split('_')[0] != source.video_id:
        raise ValueError('播放器返回的视频与请求不一致')
    choices = []
    for fmt in info.get('formats') or []:
        remote = urlparse(fmt.get('url') or '')
        edge = min(fmt.get('height') or 0, fmt.get('width') or 0)
        if (remote.scheme == 'https' and (remote.hostname or '').endswith(('.bilivideo.com', '.bilivideo.cn'))
                and not remote.username and not remote.password and fmt.get('ext') == 'mp4'
                and fmt.get('vcodec', '').startswith('avc1') and 0 < edge <= 720):
            choices.append((abs(edge - 480), fmt['url']))
    if not choices:
        raise ValueError('此视频暂无支持的播放格式')
    options = {'protocol_whitelist': 'https,tls,tcp', 'tls_verify': '1',
               'user_agent': downloader.BILIBILI_HEADERS['User-Agent'],
               'referer': downloader.BILIBILI_HEADERS['Referer']}
    positions = sorted(set(positions))
    with resource_slot('download'):
        try:
            for frame, entry in _frames(min(choices)[1], {}, None, positions=positions,
                                        timeout=(12, 12), options=options, format='mov'):
                yield frame, entry
        except (OSError, av.error.FFmpegError) as error:
            # Do not expose signed playback URLs in errors.
            raise ValueError(f'播放帧读取失败（{type(error).__name__}），请稍后重试') from None


def preview_source_frames(ctx, url, positions, *, width=384, columns=3, crop=None):
    """Read selected Bilibili playback frames in memory, without staging any media.

    This is a read-only aid for checking captions. A preview cannot be published
    as a step image, used to select a cover or passed off as a retained original.
    """
    if (type(width) is not int or type(columns) is not int or not 96 <= width <= 720
            or not 1 <= columns <= 8 or not 1 <= len(positions) <= 48
            or len(positions) * width ** 2 > 12_000_000
            or any(type(t) not in (float, int) or not math.isfinite(t) or t < 0 for t in positions)):
        raise ValueError('原片预览时间或尺寸无效')
    positions = sorted(set(positions))
    columns = min(columns, len(positions))
    height = round(width * (.45 if crop else 1))
    sheet = Image.new('RGB', (columns * width, (height + 20) * math.ceil(len(positions) / columns)))
    draw = ImageDraw.Draw(sheet)
    count = 0
    for frame, entry in _playback_frames(ctx, url, positions):
        with frame:
            preview = ImageOps.contain(_crop(frame, crop) if crop else frame, (width - 2, height))
            left, top = count % columns * width, count // columns * (height + 20)
            sheet.paste(preview, (left + (width - preview.width) // 2, top))
            draw.text((left + 4, top + height), f"{entry['time']:.2f}s", fill='white',
                      font=ImageFont.load_default(size=15))
            count += 1
    if count != len(positions):
        raise ValueError(f'仅定位到 {count}/{len(positions)} 个时间点，请检查视频时长')
    return sheet


def _pages(ctx, document):
    import pypdfium2 as pdfium

    url = urlparse(document['source_url'])
    path = resolve_stored_path(unquote(url.path), ctx.store.project_root)
    if url.netloc or not path.resolve().is_relative_to(data_root(ctx.store.project_root) / 'sources'):
        raise ValueError('仅支持资料目录中的本地 PDF')
    scope = document['pdf_pages']
    with PDFIUM_LOCK, pdfium.PdfDocument(str(path)) as book:
        if not 1 <= scope['start'] <= scope['end'] <= len(book) or scope['end'] - scope['start'] >= 30:
            raise ValueError('无效的菜谱页码范围')
        for number in range(scope['start'], scope['end'] + 1):
            with closing(book[number - 1]) as page, closing(page.render(scale=2)) as bitmap:
                yield bitmap.to_pil().convert('RGB'), {'page': number, 'step': None}


def _source_frames(ctx, folder, document, interval, work, frame_batch=None):
    if frame_batch is not None:
        from .frame_review import staged_video

        with staged_video(ctx, folder, frame_batch) as video:
            yield from _frames(video, document, interval)
        return
    if document['source_url'].startswith('pdf:'):
        yield from _pages(ctx, document)
        return
    video = _existing_video(folder)
    if video is None:
        source = parse_source(document['source_url'])
        video = download_lowres_video(source.url, work, cookies=ctx.config().cookies)
    yield from _frames(video, document, interval)


def prepare_candidates(ctx, operation_id, recipe_id, folder, *, interval=None, frame_batch=None):
    document, fingerprint = _document(ctx, folder)
    if interval is None and not document.get('steps'):
        return {'count': 0, 'reason': '缺少可定位的步骤'}
    stage = _stage(ctx, operation_id, recipe_id)
    stage.mkdir(parents=True, exist_ok=True)
    entries = []
    with tempfile.TemporaryDirectory(dir=stage) as work:
        for image, entry in _source_frames(ctx, folder, document, interval, Path(work), frame_batch):
            with image:
                content = optimize_screenshot_image(image)
            digest = hashlib.sha256(content).hexdigest()
            atomic_write_bytes(stage / f'{digest}.jpg', content, backup=False)
            entries.append({**entry, 'sha256': digest, 'score': score_screenshot(content)})
    if not entries:
        raise ValueError('没有可核对的来源画面')
    manifest = {'recipe_id': recipe_id, 'fingerprint': fingerprint, 'signature': _signature(document, fingerprint),
                'frames': entries}
    atomic_write_json(stage / 'index.json', manifest, backup=False)
    return {'count': len(entries), 'signature': manifest['signature']}


def candidates(ctx, operation_id, recipe_id):
    stage = _stage(ctx, operation_id, recipe_id)
    manifest = read_json(stage / 'index.json', expected_type=dict)
    if manifest['recipe_id'] != recipe_id:
        raise ValueError('补图任务与菜谱不一致')
    return stage, manifest


def contact_sheet(ctx, operation_id, recipe_id, *, start=0, count=40, columns=5, width=180, crop=None, positions=None):
    """Preview candidate numbers with their step and video time or book page."""
    stage, manifest = candidates(ctx, operation_id, recipe_id)
    if not (0 <= start < len(manifest['frames']) and 1 <= count <= 100 and 1 <= columns <= 10
            and 96 <= width <= 960 and count * width ** 2 <= 24_000_000):
        raise ValueError('预览范围无效')
    height = round(width * (0.26 if crop else 0.6))
    if positions is None:
        positions = range(start, min(start + count, len(manifest['frames'])))
    if not 1 <= len(positions) <= count:
        raise ValueError('预览数量无效')
    entries = [_candidate(manifest, position) for position in positions]
    sheet = Image.new('RGB', (min(columns, len(entries)) * width, (height + 18) * math.ceil(len(entries) / columns)))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=14)
    for offset, frame in enumerate(entries):
        source = _verified_candidate(stage, frame)
        left, top = offset % columns * width, offset // columns * (height + 18)
        with Image.open(source) as image:
            if crop:
                image = _crop(image, crop)
            preview = ImageOps.contain(image, (width - 2, height))
            sheet.paste(preview, (left + (width - preview.width) // 2, top))
        label = f"{positions[offset]}  "
        if 'page' in frame:
            label += f"page {frame['page']}"
        else:
            label += f"{frame['time']:.2f}s"
            if frame.get('step') is not None:
                label += f"  #{frame['step']}"
        draw.text((left + 4, top + height), label, font=font, fill='white')
    return sheet


def _crop(image, crop):
    if len(crop) != 4 or not (0 <= crop[0] < crop[2] <= 1 and 0 <= crop[1] < crop[3] <= 1):
        raise ValueError('裁剪范围无效')
    return image.crop(tuple(round(length * fraction) for fraction, length in zip(crop, image.size * 2)))


def _filename(digest):
    if not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest):
        raise ValueError('步骤图摘要无效')
    return f'{digest}.jpg'


def image_path(folder, digest):
    path = folder / '.step-media' / _filename(digest)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('步骤图不能使用符号链接')
    return path


def _verified_candidate(stage, frame):
    source = stage / _filename(frame['sha256'])
    if source.is_symlink() or file_sha256(source) != frame['sha256']:
        raise ValueError('候选图校验失败')
    return source


def _candidate(manifest, position):
    if type(position) is not int or not 0 <= position < len(manifest['frames']):
        raise ValueError('无效的候选编号')
    return manifest['frames'][position]


def _save_frame(folder, stage, frame, crop=None):
    source = _verified_candidate(stage, frame)
    content = source.read_bytes()
    if hashlib.sha256(content).hexdigest() != frame['sha256']:
        raise ValueError('候选图读取期间发生变化')
    with Image.open(io.BytesIO(content)) as image:
        if image.format != 'JPEG':
            raise ValueError('步骤图格式无效')
        image.verify()
    if crop is not None:
        if 'page' not in frame:
            raise ValueError('仅支持裁剪 PDF 页内示例')
        with Image.open(io.BytesIO(content)) as image:
            content = optimize_screenshot_image(_crop(image, crop))
        frame = {**frame, 'page_sha256': frame['sha256'], 'crop': crop, 'sha256': hashlib.sha256(content).hexdigest()}
    target = image_path(folder, frame['sha256'])
    if not target.exists():
        atomic_write_bytes(target, content, backup=False)
    if file_sha256(target) != frame['sha256']:
        raise ValueError('已存步骤图校验失败')
    return frame


def retain_captions(ctx, operation_id, recipe_id, captions, *, source_media=False):
    """Retain the exact original frame for each separately transcribed on-screen caption."""
    folder = ctx.folder(recipe_id)
    document, fingerprint = _document(ctx, folder)
    if source_media:
        url = parse_source(document['source_url']).url
        source = read_json_cached(folder / 'source.json')
        video = source_video(ctx, operation_id, url)
        stage, manifest = candidates(ctx, operation_id, url)
        if (source.get('source_url') != url or source.get('video_sha256') != manifest['video_sha256']
                or file_sha256(video) != manifest['video_sha256']):
            raise ValueError('画面字幕原片与菜谱不一致')
    else:
        stage, manifest = candidates(ctx, operation_id, recipe_id)
        if fingerprint != manifest['fingerprint']:
            raise ValueError('画面字幕来源已改变')
    evidence = []
    for position, text in captions:
        frame = _candidate(manifest, position)
        if (not isinstance(text, str) or not 0 < len(text.strip()) <= 250 or 'time' not in frame
                or not _in_ranges(frame['time'], _recipe_time_ranges(document))):
            raise ValueError('画面字幕无效')
        _save_frame(folder, stage, frame)
        evidence.append({'text': text.strip(), 'time': frame['time'], 'pts': frame['pts'], 'sha256': frame['sha256']})
    return {'fingerprint': fingerprint, 'frames': evidence}


def retain_page_excerpts(ctx, operation_id, recipe_id, excerpts, *, continuation_id=None):
    """Keep checked text with a cropped facsimile, independent of any video transcript."""
    folder = ctx.folder(recipe_id)
    document, fingerprint = _document(ctx, folder)
    stage, manifest = candidates(ctx, operation_id, recipe_id)
    if (not document.get('source_url', '').startswith('pdf:') or manifest['fingerprint'] != fingerprint
            or manifest['signature'] != _signature(document, fingerprint)):
        raise ValueError('书页与当前菜谱来源不一致')
    scope = document['pdf_pages']
    evidence = []
    continuation = None
    if continuation_id is not None:
        # Some books start the next recipe partway down a page. Only use the
        # first page of that entry as an explicit continuation of the last one.
        other, other_fp = _document(ctx, ctx.folder(continuation_id))
        other_stage, other_manifest = candidates(ctx, operation_id, continuation_id)
        head = _candidate(other_manifest, 0)
        if (other['source_url'].partition('#')[0] != document['source_url'].partition('#')[0]
                or other.get('pdf_pages', {}).get('start') != scope['end'] + 1
                or head.get('page') != scope['end'] + 1
                or other_manifest['fingerprint'] != other_fp
                or other_manifest['signature'] != _signature(other, other_fp)):
            raise ValueError('续页必须是同一来源的紧邻下一页')
        continuation = other_stage, head
    for position, crop, text in excerpts:
        extra = {}
        if continuation and type(position) is int and position == len(manifest['frames']):
            previous = next((item for item in evidence if item['page'] == scope['end']), None)
            if previous is None:
                raise ValueError('引用续页前请先核对本条末页')
            source, frame = continuation
            extra['continuation_of'] = previous['page_sha256']
        else:
            source, frame = stage, _candidate(manifest, position)
        page = frame.get('page')
        if (type(page) is not int or (not extra and not scope['start'] <= page <= scope['end']) or not crop
                or not isinstance(text, str) or not 0 < len(text.strip()) <= 500):
            raise ValueError('书页摘录无效')
        saved = _save_frame(folder, source, frame, crop)
        evidence.append({**{key: saved[key] for key in ('page', 'page_sha256', 'crop', 'sha256')},
                         'scope': scope, 'text': text.strip(), **extra})
    return {'fingerprint': fingerprint, 'frames': evidence}


def _manifest(folder):
    path = folder / '.step-media/steps.json'
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError('步骤图目录不能使用符号链接')
    value = read_json_cached(path)
    if not isinstance(value, dict) or not isinstance(value.get('images'), list) or len(value['images']) > MAX_SAVED_STEP_IMAGES:
        raise ValueError('步骤图记录无效')
    return value


def image_dependencies(folder):
    paths = []
    try:
        frames = _manifest(folder)['images']
    except (OSError, ValueError):
        return paths
    for frame in frames:
        with suppress(OSError, KeyError, ValueError, TypeError):
            paths.append(image_path(folder, frame['sha256']))
    return paths


def _check_step(document, index, frame, *, alongside_original=False):
    steps = document['steps']
    if type(index) is not int or not 0 <= index < len(steps):
        raise ValueError('步骤不存在')
    step = steps[index]
    if ((step.get('screenshot_path') and not alongside_original)
            or (frame.get('step') is not None and frame['step'] != index)):
        raise ValueError('不能替换原有配图或引用其他步骤')
    if document.get('source_url', '').startswith('pdf:'):
        scope = document['pdf_pages']
        if type(frame.get('page')) is not int or not scope['start'] <= frame['page'] <= scope['end']:
            raise ValueError('配图不在原书页码内')
        return
    start = step.get('start_time')
    end = step.get('end_time')
    if end is None and index + 1 < len(steps):
        end = steps[index + 1].get('start_time')
    when = frame.get('time')
    # The same source instant can differ by one float step after converting
    # subtitle milliseconds and video PTS separately. Keep the end exclusive.
    if (type(when) not in (float, int) or not math.isfinite(when) or type(frame.get('pts')) is not int
            or when < 0 or type(start) not in (float, int) or not math.isfinite(start)
            or (end is not None and (type(end) not in (float, int) or not math.isfinite(end) or end < start))
            or not (math.nextafter(start, -math.inf) <= when < (end if end is not None else start + 7)
                    or (when == end and frame['sha256'] in step.get('caption_frames', [])))
            or not _in_ranges(when, _recipe_time_ranges(document))):
        raise ValueError('截图不在步骤时间范围内')


def _reviewed_signature(manifest, document, fingerprint):
    return fingerprint_review_content({'manifest': manifest, 'steps': _signature(document, fingerprint)})


def _known_signature(folder, recipe, state, manifest):
    """The old illustrations must belong to this source, including after a previous revision."""
    from .reading_review import reading_document

    fingerprint = state['content_fingerprint']
    old = manifest['signature']
    if _signature(recipe, fingerprint) == old:
        return True
    current = state['ai_review']
    active = reading_document(folder, recipe, state)
    if active and (_signature(active, fingerprint) == old or
                   current['reading_suggestion'].get('checked_images_sha256') ==
                   _reviewed_signature(manifest, active, fingerprint)):
        return True
    for snapshot in list_review_history(folder):
        prior = snapshot['review']
        if prior.get('input_fingerprint') != current['input_fingerprint']:
            continue
        previous = reading_document(folder, recipe, {**state, 'ai_review': prior})
        if previous and _signature(previous, fingerprint) == old:
            return True
    return False


def checked_images_digest(folder, state, revision, *, expected):
    """Check all selected images against both their original source and the proposed steps."""
    from .reading_review import reading_document

    manifest = _manifest(folder)
    recipe = read_json_cached(folder / 'recipe.json')
    if not manifest['images'] or not _known_signature(folder, recipe, state, manifest):
        raise ValueError('未能确认步骤图的原始来源')
    review = {**state['ai_review'], 'reading_suggestion': revision}
    document = reading_document(folder, recipe, {**state, 'ai_review': review})
    if not document:
        raise ValueError('步骤图缺少有效的整理稿')
    checked = {}
    for frame in manifest['images']:
        index = frame['step']
        _check_step(document, index, frame)
        digest = frame['sha256']
        if index in checked or file_sha256(image_path(folder, digest)) != digest:
            raise ValueError('步骤图重复或已改变')
        checked[index] = digest
    binding = _reviewed_signature(manifest, document, state['content_fingerprint'])
    if expected != checked and expected != binding:
        raise ValueError('已核对的步骤图、清单或整理步骤已改变')
    return binding


def verified_images(folder, document, fingerprint):
    try:
        manifest = _manifest(folder)
        if not fingerprint:
            return {}
        if manifest.get('signature') != _signature(document, fingerprint):
            if not document.get('reading_suggestion'):
                return {}
            from .reading_review import reading_document

            state = get_review_state(folder)
            reading = (state['ai_review'] or {}).get('reading_suggestion') or {}
            if (fingerprint != state['content_fingerprint']
                    or reading.get('checked_images_sha256') != _reviewed_signature(manifest, document, fingerprint)):
                return {}
            active = reading_document(folder, read_json_cached(folder / 'recipe.json'), state)
            if not active or _signature(active, fingerprint) != _signature(document, fingerprint):
                return {}
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return {}
    images = {}
    for frame in manifest['images']:
        try:
            index = frame['step']
            _check_step(document, index, frame)
            if file_sha256(image_path(folder, frame['sha256'])) == frame['sha256']:
                images[index] = frame
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            continue
    return images


def _arrange_supplements(images, document, reading, moves, together=None):
    """Project verified video frames onto individually checked reading steps."""
    from .reading_review import _time, step_media_refs

    if not isinstance(moves, list) or not 0 < len(moves) <= len(images):
        raise ValueError('补充步骤图对应关系无效')
    if together is None:
        together = []
    if (not isinstance(together, list) or not all(type(i) is int for i in together)
            or len(set(together)) != len(together)):
        raise ValueError('同一步骤的配图分组无效')
    targets = {}
    for pair in moves:
        if not isinstance(pair, list) or len(pair) != 2 or not all(type(i) is int for i in pair):
            raise ValueError('补充步骤图的步骤编号无效')
        source, dest = pair
        if source not in images or source in targets or dest == source or not 0 <= dest < len(reading['steps']):
            raise ValueError('补充步骤图的来源或目标步骤无效')
        frame = images[source]
        if 'page' in frame:
            raise ValueError('不能调整书页摘图的步骤')
        _check_step(document, dest, {**frame, 'step': dest}, alongside_original=dest in together)
        when = frame['time']
        lines = (reading['lines'][index] for index in step_media_refs(reading, dest))
        if not any((line.get('image') == frame['sha256'] and _time(line, 'start') == when) or (
                'image' not in line and _time(line, 'start') is not None and _time(line, 'end') is not None
                and _time(line, 'start') <= when < _time(line, 'end')) for line in lines):
            raise ValueError('补充步骤图未命中目标步骤直接引用的字幕或画面')
        targets[source] = dest

    result = {}
    for index, frame in images.items():
        dest = targets.get(index, index)
        group = result.setdefault(dest, [])
        # Collapse only the exact same picture at the same source instant.
        previous = next((v for v in group if v['sha256'] == frame['sha256']), None)
        if previous and all(previous.get(k) == frame.get(k) for k in ('time', 'pts')):
            continue
        if previous or (group and dest not in together):
            raise ValueError('不能覆盖不同的补充步骤图')
        group.append({**frame, 'step': dest})
    for dest in together:
        group = result.get(dest, [])
        if not group or (len(group) < 2 and not document['steps'][dest].get('screenshot_path')):
            raise ValueError('同一步骤必须有多张不同配图')
        group.sort(key=lambda v: v['time'])
    return result


def _layout_digest(suggestion, moves, together, folder, document):
    from .reading_review import _frame_digest, _original_frame

    bindings = []
    for dest in together or []:
        step = document['steps'][dest]
        if step.get('screenshot_path'):
            index = step['original_step_index']
            bindings.append([dest, _original_frame(folder, index, _frame_digest(folder, index))])
    return fingerprint_review_content({
        'images': suggestion['checked_images_sha256'], 'steps': suggestion['content']['steps'],
        'frames': suggestion['source_captions'], 'moves': moves,
        **({'together': together, 'originals': bindings} if together else {}),
    })


def checked_supplement_layout(folder, state, revision, moves, together=None):
    from .reading_review import load_reading, reading_document

    if 'checked_images_sha256' not in revision:
        raise ValueError('请先核对完整步骤图清单')
    candidate = {**state, 'ai_review': {**state['ai_review'], 'reading_suggestion': revision}}
    reading = load_reading(folder, candidate)
    document = reading_document(folder, read_json_cached(folder / 'recipe.json'), candidate)
    if not reading or not document:
        raise ValueError('补充步骤图缺少有效的整理稿')
    manifest = _manifest(folder)
    if revision['checked_images_sha256'] != _reviewed_signature(manifest, document, state['content_fingerprint']):
        raise ValueError('补充步骤图或整理步骤已改变')
    _arrange_supplements({v['step']: v for v in manifest['images']}, document, reading, moves, together)
    return {'moves': moves, 'sha256': _layout_digest(revision, moves, together, folder, document),
            **({'together': together} if together else {})}


def display_image_groups(folder, document, state):
    """Keep the publication manifest unchanged, even on a subsequent publish_steps call."""
    from .reading_review import load_reading

    fingerprint = state['content_fingerprint']
    images = verified_images(folder, document, fingerprint)
    suggestion = (state.get('ai_review') or {}).get('reading_suggestion') or {}
    layout = suggestion.get('checked_supplements') if isinstance(suggestion, dict) else None
    if images and document.get('reading_suggestion') and isinstance(layout, dict):
        with suppress(OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            manifest = _manifest(folder)
            together = layout.get('together')
            if (len(images) == len(manifest['images'])
                    and suggestion['checked_images_sha256'] == _reviewed_signature(manifest, document, fingerprint)
                    and layout['sha256'] == _layout_digest(suggestion, layout['moves'], together, folder, document)):
                reading = load_reading(folder, state)
                if reading:
                    return _arrange_supplements(images, document, reading, layout['moves'], together)
    return {i: [v] for i, v in images.items()}


def illustrated_steps(folder, document, fingerprint, *, state=None, extra_images=None):
    steps = list(document['steps'])
    groups = (display_image_groups(folder, document, state) if state is not None else
              {i: [v] for i, v in verified_images(folder, document, fingerprint).items()})
    for index, frames in groups.items():
        original = steps[index].get('screenshot_path')
        if extra_images is not None:
            for frame in (frames if original else frames[1:]):
                extra_images.append((index, image_path(folder, frame['sha256'])))
        if original:
            continue
        frame = frames[0]
        path = image_path(folder, frame['sha256']).relative_to(folder).as_posix()
        steps[index] = {**steps[index], 'screenshot_path': path, 'screenshot_status': 'supplemental'}
        if 'page' in frame:
            steps[index]['screenshot_page'] = frame['page']
        else:
            steps[index]['screenshot_time'] = frame['time']
    return steps


def publish_steps(ctx, operation_id, recipe_id, choices, *, crops=None):
    folder = ctx.folder(recipe_id)
    stage, manifest = candidates(ctx, operation_id, recipe_id)
    if not choices or len(choices) > MAX_SAVED_STEP_IMAGES:
        raise ValueError('请选择一到四张步骤图')
    target = folder / '.step-media/steps.json'
    if target.parent.is_symlink() or target.is_symlink():
        raise ValueError('步骤图目录不能使用符号链接')
    with file_lock(target):
        document, fingerprint = _document(ctx, folder)
        signature = _signature(document, fingerprint)
        if (manifest['fingerprint'] != fingerprint or (manifest['signature'] != signature
                and any(frame['step'] is not None for frame in manifest['frames']))):
            raise ValueError('菜谱或来源已改变，请重新补图')
        images = verified_images(folder, document, fingerprint)
        if len(set(images) | set(choices)) > MAX_SAVED_STEP_IMAGES:
            raise ValueError('每道菜最多补充四张步骤图')
        selected = {}
        for index, position in choices.items():
            frame = _candidate(manifest, position)
            _check_step(document, index, frame)
            selected[index] = {**frame, 'step': index}
        for index, frame in selected.items():
            images[index] = _save_frame(folder, stage, frame, (crops or {}).get(index))
        if _signature(*_document(ctx, folder)) != signature:
            raise ValueError('保存期间菜谱已改变')
        ordered = [images[index] for index in sorted(images)]
        atomic_write_json(target, {'signature': signature, 'images': ordered}, backup=False)
    return ordered


def discard_candidates(ctx, operation_id, recipe_id):
    stage = _stage(ctx, operation_id, recipe_id)
    if stage.exists():
        shutil.rmtree(stage)
        with suppress(OSError):
            stage.parent.rmdir()
