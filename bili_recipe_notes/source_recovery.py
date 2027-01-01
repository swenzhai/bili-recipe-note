"""Publish previously ungenerated videos as new outputs, preserving failed attempts."""
from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from . import dish_recognition, index_queue, link_only, reading_review, screenshot, step_media
from .creator_paths import creator_directory
from .data_paths import data_root
from .file_cache import file_sha256, read_json_cached
from .history import is_complete_output, is_raw_output
from .output_layout import iter_dish_output_folders, iter_source_output_folders, load_dish_plan
from .pipeline_generation import GenerationServices, generate_recipe_from_raw
from .pipeline_state import RecipeJobOptions, _dish_plan_fingerprint, _load_source_metadata, _now, _set_job_stage
from .recipe_models import Recipe, RecipeIngredient, RecipeStep, TranscriptSegment, normalize_recipe_taxonomy
from .review_policy import get_review_state
from .storage import atomic_write_json, file_lock, read_json
from .utils import build_output_folder_name
from .video_sources import parse_source


def _workspace(ctx):
    return data_root(ctx.store.project_root) / 'tmp' / 'source-recovery'


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=False).encode()).hexdigest()


def _check_source(folder, *, supplement=False):
    for name in ('source.json', 'job.json', 'transcript.json', 'recipe.ai-review.json', 'dish-plan.json',
                 'recipe.json', 'dishes'):
        if (folder / name).is_symlink():
            raise ValueError('来源不允许符号链接')
    if supplement:
        if ((folder / 'recipe.json').exists() or not (folder / 'dishes').is_dir()
                or not is_complete_output(folder)):
            raise ValueError('仅允许补充已完整分菜的来源')
    elif (folder / 'recipe.json').exists() or (folder / 'dishes').exists():
        raise ValueError('已有菜谱或分菜结果，不能重复生成')
    if (folder / 'recipe.ai-review.json').exists():
        state = get_review_state(folder)
        record = state['record']
        if (not record or not state['visible'] or record.get('classification_override') not in (None, 'recipe')
                or state['classification'] in ('technique', 'non_recipe')):
            raise ValueError('来源已有隐藏或分类决定，请先核实')


def _captions(stage, manifest, captions):
    lines, frames = [], []
    for position, text in captions:
        frame = step_media._candidate(manifest, position)
        step_media._verified_candidate(stage, frame)
        if (not isinstance(text, str) or not 0 < len(text.strip()) <= 250 or 'pts' not in frame
                or (lines and lines[-1]['start'] >= frame['time'])):
            raise ValueError('画面字幕无效或顺序不正确')
        # A sample proves the caption at that instant. Do not extend it to the next selected caption.
        next_sample = manifest['frames'][position + 1:position + 2]
        # A final isolated dish label still needs a nonempty, end-exclusive range.
        # Use the decoded frame's duration only, never a guessed frame rate.
        end = next_sample[0]['time'] if next_sample else frame.get('frame_end', frame['time'])
        if manifest.get('targeted'):
            # Widely spaced spot checks never imply a caption lasted until the next scene.
            end = min(end, frame['time'] + .5)
        lines.append(dict(start=frame['time'], end=end, text=text.strip()))
        frames.append({key: frame[key] for key in ('sha256', 'pts', 'time')})
    return lines, frames


def _source_revision(ctx, folder, *, supplement=False):
    if (folder.resolve() != folder or not folder.is_dir() or not any(
            base in folder.parents and not any(p.startswith('.') for p in folder.relative_to(base).parts)
            for base in (ctx.root, _workspace(ctx)))):
        raise ValueError('来源必须是库内或本次补采的独立目录')
    _check_source(folder, supplement=supplement)
    sources = [folder / name for name in ('source.json', 'transcript.json', 'recipe.ai-review.json', 'dish-plan.json')]
    if supplement:
        if ctx.root not in folder.parents:
            raise ValueError('仅能补充正式库中已分菜的来源')
        sources.append(folder / 'job.json')
        for child in iter_dish_output_folders(folder):
            for name in ('source.json', 'transcript.json', 'recipe.json', 'recipe.ai-review.json', 'recipe.review.json'):
                if (child / name).is_symlink():
                    raise ValueError('原菜谱不允许符号链接')
                sources.append(child / name)
    return [file_sha256(path) if path.is_file() else None for path in sources]


def _inputs(ctx, folder, media_batch, captions):
    metadata = _load_source_metadata(folder)
    source = parse_source(metadata.get('source_url') or '')
    if (source.platform == 'local' or metadata.get('dish_id') or metadata.get('source_time_ranges')
            or metadata.get('source_segment_ranges') or folder.parent.name == 'dishes'
            or link_only.reason_for(link_only.records(ctx.root), source.url)):
        raise ValueError('只支持未限制的完整视频来源')
    metadata['source_url'] = source.url
    if media_batch:
        video = step_media.source_video(ctx, media_batch, source.url)
        metadata['video_sha256'] = file_sha256(video)
    if captions:
        if not media_batch:
            raise ValueError('核对画面字幕需要原片批次')
        stage, manifest = step_media.candidates(ctx, media_batch, source.url)
        lines, frames = _captions(stage, manifest, captions)
        metadata.update(transcript_source='screen_captions', caption_frames=frames)
    else:
        lines = read_json(folder / 'transcript.json', expected_type=list)
    transcript = [TranscriptSegment.model_validate(line) for line in lines]
    if not transcript or not all(line.text.strip() for line in transcript):
        raise ValueError('字幕内容为空')
    return metadata, transcript


def _build_plan(dishes, transcript, metadata):
    lines = [line.model_dump() for line in transcript]
    entries, contents = [], []
    for dish in dishes:
        content = reading_review._validate(dish, lines)
        if (not content['ingredients'] or not content['steps'] or content['questions'] != dish['questions']
                or any(content[key] != dish[key] for key in ('ingredients', 'seasonings', 'steps'))):
            raise ValueError(f"{content['title']} 的用量、引用或做法需核对")
        spans = dish.get('ranges', [[0, len(lines) - 1]])
        indices = set()
        for start, end in spans:
            if type(start) is not int or type(end) is not int or not 0 <= start <= end < len(lines):
                raise ValueError('菜品范围不正确')
            indices.update(range(start, end + 1))
        refs = {i for key in ('ingredients', 'seasonings', 'steps') for _, _, rows in content[key] for i in rows}
        if not refs <= indices:
            raise ValueError('不能引用其他菜品的字幕')
        starts = [row[2][0] for row in content['steps']]
        if starts != sorted(starts):
            raise ValueError('步骤引用时间倒置')
        entry = dict(title=content['title'], confidence=dish['confidence'],
                     segment_ranges=[dict(start_index=a, end_index=b) for a, b in spans], evidence=[])
        for kind in ('identity', 'cooking'):
            for i in dish[kind]:
                if type(i) is not int or i not in indices:
                    raise ValueError('菜品证据超出范围')
                entry['evidence'].append(dict(kind=kind, segment_index=i, quote=transcript[i].text))
        entry['dish_id'] = dish_recognition._dish_identity(entry, transcript, metadata)
        entries.append(entry)
        contents.append(content)
    plan = dish_recognition._result('identified', '按核对过的字幕片段独立整理', entries)
    dish_recognition.validate_dish_plan(plan, transcript, metadata)
    for entry, content in zip(plan['dishes'], contents):
        for _, _, indices in content['steps']:
            if not any(span['start_index'] <= indices[0] <= indices[-1] <= span['end_index']
                       for span in entry['segment_ranges']):
                raise ValueError('制作步骤不能跨越分菜片段')
    return plan, contents


def checked_split(folder, metadata):
    """Verify parent transcript, original plan and every generated child's ranges."""
    if any((folder / name).is_symlink() for name in ('source.json', 'transcript.json')):
        raise ValueError('原片或字幕路径无效')
    original = read_json(folder / 'source.json', expected_type=dict)
    if (original.get('video_sha256') and original['video_sha256'] != metadata.get('video_sha256')):
        raise ValueError('补充菜品原片与原来源不一致')
    old_lines = [TranscriptSegment.model_validate(row) for row in read_json(folder / 'transcript.json', expected_type=list)]
    previous = dish_recognition.validate_dish_plan(load_dish_plan(folder), old_lines, original)
    if previous.get('input_fingerprint') != _dish_plan_fingerprint(old_lines, original):
        raise ValueError('原分菜计划已过期，请先核实原字幕')
    children = {child.name: child for child in iter_dish_output_folders(folder)}
    if len(children) < 2 or set(children) != {d['dish_id'] for d in previous['dishes']}:
        raise ValueError('原有分菜目录与计划不一致')
    taken, titles = [], set()
    for dish in previous['dishes']:
        child = children[dish['dish_id']]
        if (child / 'recipe.json').is_symlink():
            raise ValueError('分菜路径无效')
        recipe = read_json(child / 'recipe.json', expected_type=dict)
        spans = dish_recognition.dish_source_ranges(old_lines, dish)
        ranges = [dict(start=span['start'], end=span['end']) for span in spans]
        if (recipe.get('source_url') != metadata['source_url'] or recipe.get('source_time_ranges') != ranges
                or recipe.get('source_segment_ranges') != dish['segment_ranges']):
            raise ValueError('原菜谱与原片的范围不一致')
        taken.extend(ranges)
        titles.update((dish['title'], recipe['title']))
    return original, old_lines, previous, children, taken, titles


def _check_additions(folder, metadata, transcript, additions):
    """Only accept evidence in unassigned gaps of an intact, previously split video."""
    _, _, _, children, taken, titles = checked_split(folder, metadata)
    for child in children.values():
        reading = reading_review.load_reading(child)
        if reading:
            titles.add(reading['title'])
    for dish in additions['dishes']:
        if dish['dish_id'] in children or dish['title'] in titles:
            raise ValueError('补充菜品与原菜谱重复')
        for span in dish_recognition.dish_source_ranges(transcript, dish):
            if (not 0 <= span['start'] < span['end'] <= metadata['duration']
                    or any(span['start'] < old['end'] and old['start'] < span['end'] for old in taken)):
                raise ValueError('补充菜品的原片范围为空、越界或与原有菜品重叠')


def _bind(ctx, folder, dishes, media_batch, captions, *, supplement=False):
    # Include the old record even when a second transcription is used. An
    # intervening human decision or subtitle correction requires another look.
    if type(supplement) is not bool or (supplement and not (captions and media_batch and dishes)):
        raise ValueError('补充菜品必须有独立的画面字幕和原片批次')
    before = _source_revision(ctx, folder, supplement=supplement)
    metadata, transcript = _inputs(ctx, folder, media_batch, captions)
    if before != _source_revision(ctx, folder, supplement=supplement):
        raise ValueError('核对期间来源已更改')
    if dishes:
        if not media_batch:
            raise ValueError('生成菜谱前必须先核实原片')
        plan, _ = _build_plan(dishes, transcript, metadata)
        if supplement:
            _check_additions(folder, metadata, transcript, plan)
    elif not isinstance(dishes, list) or ctx.root in folder.parents:
        raise ValueError('仅新补采的字幕可以单独发布')
    payload = dict(folder=str(folder), url=metadata['source_url'], media_batch=media_batch,
                   captions=deepcopy(captions), dishes=deepcopy(dishes))
    if supplement:
        payload['supplement'] = True
    payload['fingerprint'] = _digest([payload, metadata, [line.model_dump() for line in transcript], before])
    return payload, metadata, transcript


def prepare_recovery(ctx, folder, dishes, *, media_batch=None, captions=None, supplement=False):
    """Bind the proposed dishes and line numbers to this exact source and optional video."""
    return _bind(ctx, Path(folder).absolute(), dishes, media_batch, captions, supplement=supplement)[0]


def start_recovery_batch(ctx, prepared):
    from .admin_settings import start_settings_operation

    items = [{'id': parse_source(entry['url']).url, 'prepared': entry} for entry in prepared]
    if not items or len({item['id'] for item in items}) != len(items):
        raise ValueError('请提供不重复的视频来源')
    return start_settings_operation(ctx, 'source_recovery', {}, items=items)


def _recipe(content, lines, source):
    def evidence(refs):
        return ''.join(lines[index].text for index in refs)

    def materials(section):
        return [RecipeIngredient(name=name, amount=amount or None, source_time=lines[refs[0]].start,
                                 evidence=evidence(refs)) for name, amount, refs in content[section]]

    steps = [RecipeStep(title=title, action=action, start_time=lines[refs[0]].start,
                        end_time=lines[refs[-1]].end, evidence=evidence(refs))
             for title, action, refs in content['steps']]
    return normalize_recipe_taxonomy(Recipe(
        title=content['title'], source_url=source['source_url'], video_title=source.get('video_title'),
        uploader=source.get('uploader'), ingredients=materials('ingredients'), seasonings=materials('seasonings'),
        tools=[], steps=steps, summary_tips=[], uncertain_points=content['questions'], extraction_method='llm',
    ))


def _generate(ctx, work, prepared, metadata, lines):
    url, batch = metadata['source_url'], prepared['media_batch']
    metadata['recovery_fingerprint'] = prepared['fingerprint']
    job = dict(source_url=url, status='raw_ready', started_at=_now(), title=metadata.get('video_title'))
    _set_job_stage(job, 'raw', 'done')
    if prepared['captions']:
        stage, _ = step_media.candidates(ctx, batch, url)
        for frame in metadata['caption_frames']:
            step_media._save_frame(work, stage, frame)
    for name, value in [('source', metadata), ('transcript', [line.model_dump() for line in lines]), ('job', job)]:
        atomic_write_json(work / (name + '.json'), value, backup=False)
    if not prepared['dishes']:
        return work
    plan, contents = _build_plan(prepared['dishes'], lines, metadata)
    services = GenerationServices(
        identify_dishes=lambda *args, **kwargs: plan,
        extract_recipe_with_llm=lambda transcript, source, **kwargs: _recipe(
            contents[source['dish_index'] - 1], lines, source),
        download_lowres_video=lambda *args, **kwargs: step_media.source_video(ctx, batch, url),
        capture_step_screenshots=screenshot.capture_step_screenshots,
        capture_finished_dish_cover=None,  # Separate full-resolution two-pass selection after publication.
    )
    result = generate_recipe_from_raw(services, work, RecipeJobOptions(
        url=url, require_llm=True, llm_provider='codex', require_screenshot=True,
        max_step_images=screenshot.MAX_SAVED_STEP_IMAGES))
    return result.output_folder


def _check_library(root, url, *, anchor=None):
    for folder in iter_source_output_folders(root):
        for name in ('source.json', 'job.json', 'recipe.json'):
            path = folder / name
            if path.is_symlink() or not path.is_file():
                continue
            try:
                info = read_json_cached(path)
                address = info.get('source_url') if isinstance(info, dict) else None
                if not address:
                    continue
                normalized = parse_source(address).url
            except (OSError, ValueError):
                continue
            if normalized == url:
                _check_source(folder, supplement=folder == anchor)
            break


def _retarget(output, target):
    for path in [output / 'job.json', *(output / 'dishes').glob('*/job.json')]:
        job = read_json(path, expected_type=dict)
        destination = target / path.parent.relative_to(output)
        job['output_folder'] = str(destination)
        for key, name in [('recipe_path', 'recipe.json'), ('note_path', 'note.md'), ('transcript_path', 'transcript.json')]:
            if (path.parent / name).is_file():
                job[key] = str(destination / name)
        atomic_write_json(path, job, backup=False)


def recover(ctx, operation_id, prepared):
    if not re.fullmatch('[a-f0-9]{32}', operation_id):
        raise ValueError('补采任务编号无效')
    folder, url = Path(prepared['folder']), prepared['url']
    batch, captions, dishes = prepared['media_batch'], prepared['captions'], prepared['dishes']
    workspace = _workspace(ctx) / operation_id
    if workspace.resolve() != workspace:
        raise ValueError('补采目录不允许符号链接')
    supplement = prepared.get('supplement', False)
    current, metadata, lines = _bind(ctx, folder, dishes, batch, captions, supplement=supplement)
    if current != prepared:
        raise ValueError('来源或整理内容已变化，请重新核实')
    title = '、'.join(item['title'] for item in dishes) or '补采字幕'
    name = build_output_folder_name(title, None, max_length=70,
                                    video_id=metadata.get('video_id') or metadata.get('bvid'),
                                    part_id=metadata.get('part_id'), part_label=metadata.get('part_label') or 'cid',
                                    source_url=url)
    target = creator_directory(ctx.root, metadata) / name
    if target.resolve() != target or ctx.root not in target.parents:
        raise ValueError('发布路径无效')
    valid = is_complete_output if dishes else is_raw_output
    result = dict(folder=target.relative_to(ctx.root).as_posix(), count=len(dishes))
    lock = workspace.parent / _digest(url)
    with file_lock(lock, stale_after=3600):
        if target.exists():
            if (valid(target) and not (target / 'source.json').is_symlink()
                    and read_json(target / 'source.json').get('recovery_fingerprint') == prepared['fingerprint']):
                index_queue.notify(target / 'source.json', {})
                return result
            raise ValueError('目标目录已存在，保留原始内容')
        anchor = folder if supplement else None
        _check_library(ctx.root, url, anchor=anchor)
        workspace.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=workspace) as tmp:
            output = _generate(ctx, Path(tmp) / 'raw', prepared, metadata, lines)
            _retarget(output, target)
            if not valid(output):
                raise ValueError('生成结果不完整')
            if prepare_recovery(ctx, folder, dishes, media_batch=batch, captions=captions,
                                supplement=supplement) != prepared:
                raise ValueError('生成期间来源已更改')
            _check_library(ctx.root, url, anchor=anchor)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.resolve() != target or target.exists():
                raise ValueError('发布路径已改变')
            output.rename(target)
            index_queue.notify(target / 'source.json', {})
    return result
