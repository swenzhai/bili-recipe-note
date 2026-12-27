"""PDF page adapter for the official visual selector (one lossless frame/page)."""
from contextlib import closing
from pathlib import Path
from threading import RLock
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request, urlopen
import shutil

from .data_paths import data_root, resolve_stored_path

# PDFium must not be called concurrently, even for different documents.
PDFIUM_LOCK = RLock()


def is_pdf_source(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == 'pdf' or parsed.path.lower().endswith('.pdf')


def review_source(recipe: dict, project_root=None) -> Path:
    """Restrict staged reviews to a bounded page range in the local library."""
    parsed = urlparse(recipe['source_url'])
    if parsed.scheme not in {'pdf', 'file'} or parsed.netloc:
        raise ValueError('分轮核对仅支持资料目录中的本地 PDF')
    path = resolve_stored_path(unquote(parsed.path), project_root)
    if not path.is_relative_to(data_root(project_root) / 'sources') or path.suffix.lower() != '.pdf':
        raise ValueError('分轮核对仅支持资料目录中的本地 PDF')
    scope = recipe.get('pdf_pages')
    if (not isinstance(scope, dict) or type(scope.get('start')) is not int or type(scope.get('end')) is not int
            or scope['start'] < 1 or not 0 <= scope['end'] - scope['start'] < 30):
        raise ValueError('请指定有效的 PDF 页码范围，每道菜最多 30 页')
    return path


def prepare_pdf(url: str, recipe: dict, work: Path) -> tuple[Path, list[dict]]:
    import av
    import pypdfium2 as pdfium
    from PIL import Image

    parsed = urlparse(url)
    if parsed.scheme in {'pdf', 'file', ''}:
        if parsed.netloc:
            raise ValueError('PDF 本地来源不能包含远端主机')
        source = resolve_stored_path(unquote(parsed.path))
    elif parsed.scheme in {'http', 'https'}:
        source = work / 'source.pdf'
        with urlopen(Request(url, headers={'User-Agent': 'bili-recipe-notes'}), timeout=60) as response, source.open('wb') as target:
            shutil.copyfileobj(response, target)
    else:
        raise ValueError('不支持的 PDF 来源协议')
    pages = []
    with PDFIUM_LOCK, pdfium.PdfDocument(str(source)) as document:
        scope = recipe.get('pdf_pages')
        if scope is not None:
            if not isinstance(scope, dict):
                raise ValueError('PDF 页码范围无效')
            start, end = scope.get('start'), scope.get('end')
        else:
            fragment = parse_qs(parsed.fragment).get('page')
            start = int(fragment[0]) if fragment else 1
            end = start if fragment else len(document)
        if type(start) is not int or type(end) is not int or not 1 <= start <= end <= len(document):
            raise ValueError('PDF 页码范围超出文档或格式无效')
        for number in range(start, end + 1):
            with closing(document[number - 1]) as page:
                bitmap = page.render(scale=150 / 72)
                try:
                    image = bitmap.to_pil().convert('RGB')
                    path = work / f'page-{number}.png'
                    image.save(path)
                    pages.append({'page_number': number, 'path': path, 'dimensions': list(image.size)})
                finally:
                    bitmap.close()
    # A lossless transport keeps the existing local/remote selector protocol.
    # Export uses the original rendered page, never a padded transport frame.
    width = max(row['dimensions'][0] for row in pages)
    height = max(row['dimensions'][1] for row in pages)
    video = work / 'pdf-pages.mkv'
    with av.open(str(video), 'w') as container:
        stream = container.add_stream('ffv1', rate=1)
        stream.width, stream.height, stream.pix_fmt = width, height, 'bgr0'
        for index, row in enumerate(pages):
            canvas = Image.new('RGB', (width, height), 'white')
            with Image.open(row['path']) as image:
                canvas.paste(image, (0, 0))
            frame = av.VideoFrame.from_image(canvas)
            frame.pts = index
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    return video, pages
