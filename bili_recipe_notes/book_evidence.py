"""Read checked regions of a local book without storing or replacing illustrations."""
from __future__ import annotations

import hashlib
import json
import math
import re
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlparse

from .data_paths import data_root, relocate_value
from .file_cache import file_sha256, read_json_cached
from .frame_selection_pdf import PDFIUM_LOCK, review_source
from .screenshot import optimize_screenshot_image


def dependencies(recipe: dict) -> list[Path]:
    """Watch the library path, including recovery after a rejected symlink."""
    root = data_root()
    paths = [root / 'state/layout.json']
    if not isinstance(recipe, dict) or not isinstance(recipe.get('source_url'), str):
        return paths
    url = urlparse(recipe['source_url'])
    if url.scheme != 'pdf' or url.netloc:
        return paths
    path = Path(relocate_value(unquote(url.path))).absolute()
    if '..' in path.parts or not path.is_relative_to(root / 'sources') or path.suffix.lower() != '.pdf':
        return paths
    current = root
    for part in path.relative_to(root).parts:
        if (current / part).is_symlink():
            # Replacing the link changes its parent. Do not follow the target.
            return paths + [current]
        current /= part
    return paths + [path]


def _source(recipe, digest):
    if not str(recipe.get('source_url', '')).startswith('pdf:'):
        raise ValueError('本地书页需对应 PDF 菜谱')
    path = review_source(recipe)
    if path != dependencies(recipe)[-1] or not path.is_file() or file_sha256(path) != digest:
        raise ValueError('本地 PDF 与核对时的原书不一致')
    return path


def _page(path, number, end, *, render=False):
    import pypdfium2 as pdfium

    try:
        with PDFIUM_LOCK, pdfium.PdfDocument(str(path)) as book:
            if end > len(book):
                raise ValueError('书页范围超出原书')
            with closing(book[number - 1]) as page:
                width, height = (math.ceil(x * 2) for x in page.get_size())
                if min(width, height) <= 0 or width * height > 25_000_000:
                    raise ValueError('书页尺寸无效')
                if not render:
                    return width, height
                with closing(page.render(scale=2)) as bitmap:
                    return bitmap.to_pil().convert('RGB')
    except (pdfium.PdfiumError, OverflowError) as exc:
        raise ValueError('无法读取原书页面') from exc


@lru_cache(maxsize=256)
def _dimensions(path, digest, page, end):
    # Never cache page pixels. The verified source digest is part of the key.
    return _page(path, page, end)


def following_recipe(folder: Path, name: str) -> Path:
    """Resolve a neighbouring entry without accepting paths or following links."""
    from .reading_review import _sibling_directory

    other = _sibling_directory(folder, name) / 'recipe.json'
    if other.is_symlink():
        raise ValueError('续页不能引用符号链接')
    return other


def _printed_offset(recipe):
    match = re.fullmatch(r'page=([1-9]\d*)', urlparse(recipe['source_url']).fragment)
    if not match:
        raise ValueError('原书条目缺少印刷页码')
    return recipe['pdf_pages']['start'] - int(match[1])


def _reference_page(folder, recipe, path, page, ref):
    """The book can direct a variant back to a numbered step in the preceding recipe."""
    if (not isinstance(ref, dict) or set(ref) != {'folder', 'anchor', 'page', 'step'}
            or not isinstance(ref['anchor'], str) or not re.fullmatch('[a-f0-9]{64}', ref['anchor'])
            or any(type(ref[k]) is not int or ref[k] < 1 for k in ('page', 'step'))):
        raise ValueError('回引前一条须绑定本条页码指引和原书步骤')
    other = read_json_cached(following_recipe(folder, ref['folder']))
    if (not isinstance(other, dict) or not isinstance(other.get('source_url'), str)
            or other['source_url'].partition('#')[0] != recipe['source_url'].partition('#')[0]
            or review_source(other) != path or other['pdf_pages']['end'] + 1 != recipe['pdf_pages']['start']
            or _printed_offset(other) != _printed_offset(recipe)):
        raise ValueError('回引须是同一原书中紧邻的前一条，且印刷页码连续')
    start = ref['page'] + _printed_offset(recipe)
    if not other['pdf_pages']['start'] <= start <= page <= min(start + 1, other['pdf_pages']['end']):
        raise ValueError('回引限于原书指定页及其紧接的下一页')
    return {'reference': dict(ref), 'reference_page': start, 'reference_start': other['pdf_pages']['start']}


def check_references(frames: list[dict]) -> None:
    """Only a verified local crop explicitly directing the reader back can open a reference."""
    anchors = {}
    opened = set()
    for frame in frames:
        if 'reference' in frame:
            ref = frame['reference']
            command = f"从第{ref['page']}页的步骤{ref['step']}继续操作"
            if command not in anchors.get(ref['anchor'], ''):
                raise ValueError('回引前请先核对本条的原书页码和步骤指引')
            key = (ref['anchor'], ref['folder'], ref['page'], ref['step'])
            if frame['page'] == frame['reference_page']:
                opened.add(key)
            elif key not in opened:
                raise ValueError('引用后续内容前请先核对原书指向页')
        elif 'local_page' in frame and 'continuation_of' not in frame:
            anchors[frame['local_page']] = re.sub(r'\s+', '', frame['text'])


def excerpt(folder: Path, page: int, *, pdf_sha256: str, crop: list, text: str,
            following: str | None = None, continuation_of: str | None = None,
            reference: dict | None = None) -> dict:
    """Bind a crop to this recipe, its adjacent ending, or an explicit printed cross-reference."""
    from .frame_notes import _valid_crop

    recipe = read_json_cached(folder / 'recipe.json')
    path = _source(recipe, pdf_sha256)
    scope = recipe['pdf_pages']
    if (type(page) is not int or not _valid_crop(crop)
            or not isinstance(text, str) or not 0 < len(text.strip()) <= 500):
        raise ValueError('原书页码、摘录或裁剪范围无效')
    frame = dict(pdf_sha256=pdf_sha256, page=page, scope=scope, crop=list(crop), text=text.strip())
    end = scope['end']
    if reference is not None:
        if following is not None or continuation_of is not None:
            raise ValueError('书页不能既是续页又是回引')
        frame.update(_reference_page(folder, recipe, path, page, reference))
    elif following is not None or continuation_of is not None:
        if (page != end + 1 or not isinstance(following, str) or not isinstance(continuation_of, str)
                or not re.fullmatch('[a-f0-9]{64}', continuation_of)):
            raise ValueError('续页需紧邻本条末页并绑定已核对的末页摘录')
        other = read_json_cached(following_recipe(folder, following))
        if (not isinstance(other, dict) or not isinstance(other.get('source_url'), str)
                or other['source_url'].partition('#')[0] != recipe['source_url'].partition('#')[0]
                or review_source(other) != path or other['pdf_pages']['start'] != page):
            raise ValueError('续页必须是同一原书中紧邻下一条的首页')
        end = other['pdf_pages']['end']
        frame.update(following=following, following_end=end, continuation_of=continuation_of)
    elif not scope['start'] <= page <= end:
        raise ValueError('原书页码超出范围')
    size = _dimensions(path, pdf_sha256, page, end)
    left, top, right, bottom = (round(n * f) for n, f in zip(size * 2, crop))
    if left >= right or top >= bottom:
        raise ValueError('书页裁剪范围过小')
    token = hashlib.sha256(json.dumps(frame, sort_keys=True).encode()).hexdigest()
    return {**frame, 'local_page': token}


def checked_line(folder: Path, frame: dict) -> dict:
    expected = excerpt(folder, frame['page'], pdf_sha256=frame['pdf_sha256'], crop=frame['crop'], text=frame['text'],
                       following=frame.get('following'), continuation_of=frame.get('continuation_of'),
                       reference=frame.get('reference'))
    if (frame != expected or any(type(frame['scope'][k]) is not int for k in ('start', 'end'))
            or any(k in frame and type(frame[k]) is not int
                   for k in ('following_end', 'reference_page', 'reference_start'))):
        raise ValueError('原书摘录已失效')
    return {key: frame[key] for key in ('page', 'text', 'local_page')}


def render(folder: Path, frame: dict) -> bytes:
    from .step_media import _crop

    checked_line(folder, frame)
    path = _source(read_json_cached(folder / 'recipe.json'), frame['pdf_sha256'])
    end = frame.get('following_end', frame['scope']['end'])
    with _page(path, frame['page'], end, render=True) as image, _crop(image, frame['crop']) as part:
        content = optimize_screenshot_image(part)
    checked_line(folder, frame)
    return content
