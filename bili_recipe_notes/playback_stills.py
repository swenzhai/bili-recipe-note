"""Small, source-bound playback citations kept inside the independent AI review."""
from __future__ import annotations

import base64
import hashlib
import io
import math
from pathlib import Path

from PIL import Image

from . import preceding_evidence, split_evidence
from .review_policy import fingerprint_review_content, read_review_inputs
from .video_sources import parse_source


_MAX_STILLS = 24
_MAX_BYTES = 160 * 1024
# Keep the previous total image budget even for short, caption-dense clips.
_MAX_TOTAL_BYTES = 12 * _MAX_BYTES


def check_budget(frames):
    """Check both new selections and complete evidence sets on load/save."""
    count = total = 0
    for frame in frames:
        if 'playback_still' not in frame:
            continue
        count += 1
        if count > _MAX_STILLS:
            raise ValueError(f'每份整理稿最多保留 {_MAX_STILLS} 个原片回看时间点')
        value = frame['playback_still']
        if not isinstance(value, str) or len(value) > 4 * ((_MAX_BYTES + 2) // 3):
            raise ValueError('回看证据图片过大或无效')
        # Only estimate size here. image_bytes still verifies every JPEG.
        total += (len(value) // 4) * 3 - int(value.endswith('=')) - int(value.endswith('=='))
        if total > _MAX_TOTAL_BYTES:
            raise ValueError('原片回看图片总大小超过限制，请只保留必要的证据')


def _source(inputs):
    original = inputs['source'].get('source_url')
    url = inputs['recipe'].get('source_url') if inputs['recipe'] else original
    source = parse_source(url or '')
    if source.platform == 'douyin':
        if not (source.video_id and original and parse_source(original).url == source.url):
            raise ValueError('回看证据须对应本菜的抖音作品编号')
    elif (source.platform != 'bilibili' or not (source.video_id or '').startswith('BV')
          or (original and parse_source(original).url != source.url)):
        raise ValueError('回看证据须对应本菜的 B 站或抖音原片')
    return source.url


def _check_time(inputs, when):
    from .frame_selection_service import _in_ranges, _recipe_time_ranges
    duration = inputs['source'].get('duration')
    if (type(when) not in (int, float) or not math.isfinite(when) or when < 0
            or (type(duration) in (int, float) and duration > 0 and when >= duration)
            or not _in_ranges(when, _recipe_time_ranges(inputs['recipe']))):
        raise ValueError('回看时间超出本菜对应片段')


def _binding(inputs, frame):
    fields = {k: v for k, v in frame.items() if k not in ('playback_still', 'binding')}
    return fingerprint_review_content([fingerprint_review_content(inputs), fields])


def image_bytes(frame):
    value = frame['playback_still']
    if not isinstance(value, str) or len(value) > 4 * ((_MAX_BYTES + 2) // 3):
        raise ValueError('回看证据图片过大或无效')
    raw = base64.b64decode(value, validate=True)
    if (len(raw) > _MAX_BYTES or hashlib.sha256(raw).hexdigest() != frame['sha256']
            or not raw.startswith(b'\xff\xd8') or not raw.endswith(b'\xff\xd9')):
        raise ValueError('回看证据图片已改变')
    with Image.open(io.BytesIO(raw), formats=['JPEG']) as picture:
        if max(picture.size) > 960:
            raise ValueError('回看证据图片尺寸无效')
        picture.verify()
    return raw


def checked_line(inputs, frame, *, transcript_archive=None, folder=None, scope_cache=None):
    fields = {'playback_still', 'sha256', 'time', 'frame_pts', 'text', 'url', 'binding'}
    marker = {'observation': True} if frame.get('observation') is True else {}
    if 'preceding' in frame:
        fields.add('preceding')
    elif 'continuity' in frame:
        fields.add('continuity')
    if (set(frame) != fields | set(marker) or frame['url'] != _source(inputs)
            or not isinstance(frame['text'], str) or not 0 < len(frame['text'].strip()) <= 250
            or type(frame['frame_pts']) is not int or frame['binding'] != _binding(inputs, frame)):
        raise ValueError('回看证据的来源、内容或位置已改变')
    if 'preceding' in frame:
        if folder is None or transcript_archive is not None:
            raise ValueError('前序画面不能跨目录或与存档混用')
        scope = preceding_evidence.restore(folder, inputs, frame['preceding'],
                                           scope_cache if scope_cache is not None else {})
        preceding_evidence.check(scope, frame['time'], None if marker else frame['text'])
        marker['preceding'] = True
    elif 'continuity' in frame:
        if folder is None or transcript_archive is not None:
            raise ValueError('同片证据不能跨目录或与存档混用')
        scope = split_evidence.restore(folder, inputs, frame['continuity'],
                                       scope_cache if scope_cache is not None else {})
        split_evidence.check(scope, frame['time'], frame['text'], observation=bool(marker))
        marker['continuity'] = {**scope[0]['selection'], 'original_count': len(inputs['transcript'])}
    else:
        _check_time(inputs, frame['time'])
    if transcript_archive is not None:
        # The picture belongs to the local recipe. The transcript may supply
        # an additional duration or source URL missing from the local folder.
        if _source(transcript_archive) != frame['url']:
            raise ValueError('回看证据与同源存档的原片不一致')
        _check_time(transcript_archive, frame['time'])
    image_bytes(frame)
    return {'playback_still': True, 'sha256': frame['sha256'], 'text': frame['text'],
            'start': frame['time'], 'end': frame['time'], **marker}


def _playback(ctx, folder, inputs, positions, *, media_batch=None):
    from . import douyin, link_only, step_media

    url = _source(inputs)
    source = parse_source(url)
    if media_batch is not None and source.platform != 'douyin':
        raise ValueError('仅支持复用已核对的抖音原片')
    if source.platform != 'douyin':
        yield from step_media._playback_frames(ctx, url, positions)
        return
    if link_only.reason_for(link_only.records(ctx.root), url):
        raise ValueError('仅保留链接的来源不能预览')
    duration = inputs['source'].get('duration')
    if type(duration) not in (float, int) or not math.isfinite(duration) or duration <= 0:
        raise ValueError('缺少可核对的原片时长')
    if media_batch is not None:
        from .file_cache import file_sha256

        video = step_media.source_video(ctx, media_batch, url)
        expected = inputs['source'].get('video_sha256')
        if expected and file_sha256(video) != expected:
            raise ValueError('回看原片与来源校验值不一致')
        douyin._validate_media(video, duration)
        yield from step_media._frames(video, {}, None, positions=positions)
        step_media.source_video(ctx, media_batch, url)
        return
    saved = douyin.saved_video(folder, url)
    if saved:
        yield from step_media._frames(saved, {}, None, positions=positions)
        return
    with douyin.workspace(url) as video:
        info = douyin.download(url, video)
        if (info.get('id') != source.video_id or not math.isfinite(info['duration'])
                or abs(info['duration'] - duration) > .5):
            raise ValueError('抖音作品编号或正片时长已改变')
        yield from step_media._frames(video, {}, None, positions=positions)


def sample(ctx, folder: Path, times: list[float], *, raw_source: bool = False, media_batch=None,
           preceding=None, continuity=None) -> dict:
    """Return unlabelled candidates for inspection. These are not evidence yet."""
    folder = Path(folder).absolute()
    if (folder.resolve() != folder or ctx.root not in folder.parents
            or not isinstance(times, list) or not 1 <= len(times) <= 48):
        raise ValueError('请指定库内菜谱和 1 至 48 个候选时间点')
    if raw_source:
        from .source_recovery import _check_source
        _check_source(folder)
        if not all((folder / name).is_file() for name in ('job.json', 'source.json', 'transcript.json')):
            raise ValueError('请指定已采集的原始来源')
    elif not (folder / 'recipe.json').is_file():
        raise ValueError('请指定库内菜谱')
    inputs = read_review_inputs(folder)
    if raw_source and (inputs['recipe'] or not inputs['transcript'] or inputs['source'].get('dish_id')):
        raise ValueError('请指定未分菜且有字幕的原始来源')
    url = _source(inputs)
    scope = None
    if preceding is not None or continuity is not None:
        from .file_cache import file_sha256
        from .step_media import source_video
        if raw_source or media_batch is None or preceding is not None and continuity is not None:
            raise ValueError('分段补充须使用已校验的原片批次并指定一种范围')
        evidence = preceding_evidence if preceding is not None else split_evidence
        scope = evidence.context(folder, inputs, preceding if preceding is not None else continuity)
        if file_sha256(source_video(ctx, media_batch, url)) != scope[2]:
            raise ValueError('补充画面与原片校验值不一致')

    def check_time(when):
        if scope is not None:
            evidence.check(scope, when)
        else:
            _check_time(inputs, when)

    for when in times:
        check_time(when)
    if len(set(times)) != len(times):
        raise ValueError('同一时间点只能引用一次')
    positions = sorted(times)
    results = {}
    selection = {'media_batch': media_batch} if media_batch is not None else {}
    for image, entry in _playback(ctx, folder, inputs, positions, **selection):
        with image:
            requested = positions[len(results)]
            if not requested <= entry['time'] < requested + .5:
                raise ValueError('原片回看位置与请求不一致')
            check_time(entry['time'])
            stream = io.BytesIO()
            image.thumbnail((960, 960))
            image.save(stream, format='JPEG', quality=82, optimize=True)
        raw = stream.getvalue()
        # A JSON client can round-trip 164.0 as 164. Bind whole seconds in
        # that representation from the start, without rounding fractional PTS
        # or changing the verifier for evidence that is already on disk.
        when = entry['time']
        if isinstance(when, float) and when.is_integer():
            when = int(when)
        frame = {'playback_still': base64.b64encode(raw).decode('ascii'),
                 'sha256': hashlib.sha256(raw).hexdigest(), 'time': when, 'url': url,
                 'frame_pts': entry['pts']}
        if scope is not None:
            frame['preceding' if preceding is not None else 'continuity'] = scope[0]
        frame['binding'] = _binding(inputs, frame)
        results[requested] = frame
    if len(results) != len(times):
        raise ValueError('不能定位所有请求的证据时间点')
    return {'fingerprint': fingerprint_review_content(inputs), 'candidates': [results[t] for t in times],
            **({'raw_source': True} if raw_source else {})}


def _check_labels(labels):
    if not isinstance(labels, list) or not 1 <= len(labels) <= _MAX_STILLS:
        raise ValueError(f'请指定 1 至 {_MAX_STILLS} 个回看时间点')
    for item in labels:
        if (not isinstance(item, dict) or set(item) - {'index', 'text', 'observation'}
                or not isinstance(item.get('text'), str) or not 0 < len(item['text'].strip()) <= 250
                or type(item.get('observation', False)) is not bool):
            raise ValueError('请给出原片字幕或明确标为画面观察')


def cite(folder: Path, sampled: dict, labels: list[dict]) -> dict:
    """Bind selected candidate indices to checked captions or visible actions."""
    _check_labels(labels)
    folder = Path(folder).absolute()
    if folder.resolve() != folder or not (folder / 'recipe.json').is_file():
        raise ValueError('引用前必须先有正式菜谱')
    inputs = read_review_inputs(folder)
    captured = inputs
    if sampled.get('raw_source') is True:
        # A raw preview precedes the first recipe. Recheck the original inputs,
        # then bind each selected frame to the final recipe and its time ranges.
        if (inputs['recipe'].get('dish_id') or inputs['source'].get('dish_id')
                or any((folder / f).is_symlink() for f in ('source.json', 'transcript.json', 'recipe.json'))):
            raise ValueError('原始来源候选不可跨菜谱引用')
        captured = {**inputs, 'recipe': {}}
        if _source(captured) != _source(inputs):
            raise ValueError('原片来源已改变')
    if sampled.get('fingerprint') != fingerprint_review_content(captured):
        raise ValueError('菜谱或原片来源已改变')
    candidates = sampled.get('candidates')
    frames = []
    used = set()
    scope_cache = {}
    for item in labels:
        index = item.get('index')
        if (not isinstance(candidates, list) or type(index) is not int or not 0 <= index < len(candidates)):
            raise ValueError('回看候选序号无效')
        original = candidates[index]
        fields = {'playback_still', 'sha256', 'time', 'url', 'frame_pts', 'binding'}
        if isinstance(original, dict) and not sampled.get('raw_source'):
            fields.update({'preceding', 'continuity'}.intersection(original))
        if (not isinstance(original, dict)
                or set(original) != fields
                or original['binding'] != _binding(captured, original) or original['time'] in used):
            raise ValueError('回看候选已改变或重复')
        used.add(original['time'])
        frame = {**original, 'text': item['text'].strip()}
        if item.get('observation'):
            frame['observation'] = True
        frame['binding'] = _binding(inputs, frame)
        checked_line(inputs, frame, folder=folder, scope_cache=scope_cache)
        frames.append(frame)
    check_budget(frames)
    return {'fingerprint': fingerprint_review_content(inputs), 'frames': frames}


def capture(ctx, folder: Path, samples: list[dict]) -> dict:
    """Supply known captions upfront. Check the returned images before submission."""
    if (not isinstance(samples, list) or any(not isinstance(item, dict) or 'index' in item for item in samples)):
        raise ValueError('请指定原片字幕或画面观察')
    labels = [{k: v for k, v in item.items() if k != 'time'} | {'index': n} for n, item in enumerate(samples)]
    _check_labels(labels)
    sampled = sample(ctx, folder, [item.get('time') for item in samples])
    return cite(folder, sampled, labels)
