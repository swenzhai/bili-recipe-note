from __future__ import annotations

import http.client
from types import SimpleNamespace

import pytest

from bili_recipe_notes import douyin, video_sources


POST = 'https://www.douyin.com/video/7123456789012345678'
CDN = 'https://v3.douyinvod.com/movie.mp4?token=example'
SOURCE = video_sources.douyin_source(POST)


def response(data=b'abcd', *, url=CDN, kind='media', status=200, headers=None):
    return SimpleNamespace(url=url, request=SimpleNamespace(resource_type=kind), status=status, ok=True,
        headers=headers or {'content-type': 'video/mp4', 'content-length': str(len(data)), 'etag': 'v1'})


class Stream:
    def __init__(self, data=b'abcd', status=200, headers=None):
        self.data = data
        self.status = status
        self.headers = headers or {'content-type': 'video/mp4', 'content-length': str(len(data)), 'etag': 'v1'}
        self.read_sizes = []

    def read(self, size):
        self.read_sizes.append(size)
        result, self.data = self.data[:size], self.data[size:]
        return result


@pytest.fixture
def public(monkeypatch, tmp_path):
    media = dict(embedded=True, restricted=False, src=CDN, duration=1, width=16, height=16)
    page, player = SimpleNamespace(url=douyin._embed_url(SOURCE)), object()
    stream = Stream()
    requests, checks, closed = [], [], []
    class Connection:
        def __init__(self, host, timeout):
            assert host == 'v3.douyinvod.com' and timeout == 25
        def request(self, *args, **kwargs):
            requests.append((args, kwargs))
        def getresponse(self):
            return stream
        def close(self):
            closed.append(True)
    monkeypatch.setattr(http.client, 'HTTPSConnection', Connection)
    monkeypatch.setattr(douyin, '_check_player', lambda *args: checks.append('player'))
    monkeypatch.setattr(douyin, '_check_landing', lambda *args: checks.append('landing'))
    monkeypatch.setattr(douyin, '_validate_public_file', lambda path, info: checks.append(path.read_bytes()))
    monkeypatch.setattr(douyin.shutil, 'disk_usage', lambda _: SimpleNamespace(free=2**40))
    return SimpleNamespace(media=media, page=page, player=player, stream=stream, requests=requests,
                           checks=checks, closed=closed, dest=tmp_path/'out.mp4')


def run(public, resp=None):
    douyin._stream_public_file(public.page, public.player, SOURCE, public.media,
                               resp or response(), public.dest)


def test_public_stream_is_chunked_checked_and_anonymous(public):
    run(public)
    assert public.dest.read_bytes() == b'abcd'
    assert public.requests == [(('GET', '/movie.mp4?token=example'), {})]
    assert public.stream.read_sizes == [4, 1]
    assert public.checks.count('player') >= 3 and public.checks.count('landing') >= 3
    assert b'abcd' in public.checks and public.closed == [True]


def test_stream_only_a_full_initial_range_in_bounded_reads(public):
    data = b'x' * (2 * 1024**2 + 8)
    public.stream.data = data
    public.stream.headers['content-length'] = str(len(data))
    resp = response(data, status=206)
    resp.headers['content-range'] = f'bytes 0-{len(data) - 1}/{len(data)}'
    run(public, resp)
    assert public.stream.read_sizes == [1024**2, 1024**2, 8, 1]
    assert public.dest.read_bytes() == data


@pytest.mark.parametrize('case', ['no_version', 'partial', 'invalid_range', 'malformed_length'])
def test_invalid_player_response_is_never_retrieved(public, case):
    resp = response(status=206)
    resp.headers['content-range'] = 'bytes 0-3/4'
    if case == 'no_version':
        del resp.headers['etag']
    if case == 'partial':
        resp.headers['content-range'] = 'bytes 0-3/40'
    if case == 'invalid_range':
        resp.status = 200
    if case == 'malformed_length':
        resp.headers['content-length'] = '9' * 5000
    with pytest.raises(ValueError):
        run(public, resp)
    assert not public.requests and not public.dest.exists()


def test_stream_network_failure_does_not_log_url_or_save_partial_file(public, monkeypatch):
    def fail(size):
        raise OSError(CDN)

    monkeypatch.setattr(public.stream, 'read', fail)
    with pytest.raises(RuntimeError) as failure:
        run(public)
    assert 'example' not in str(failure.value)
    assert not public.dest.exists() and public.closed == [True]


@pytest.mark.parametrize('change', ['not_embed', 'restricted', 'other_url', 'fetch', 'http', 'foreign', 'userinfo', 'fragment'])
def test_public_stream_refuses_unchecked_sources_before_request(public, change):
    resp = response()
    if change == 'not_embed': public.media['embedded'] = False
    if change == 'restricted': public.media['restricted'] = True
    if change == 'other_url': resp.url += 'x'
    if change == 'fetch': resp.request.resource_type = 'fetch'
    if change in {'http', 'foreign', 'userinfo', 'fragment'}:
        url = {'http':'http://v3.douyinvod.com/movie.mp4', 'foreign':'https://other.example/movie.mp4',
               'userinfo':'https://user@v3.douyinvod.com/movie.mp4', 'fragment':CDN+'#frag'}[change]
        resp.url = public.media['src'] = url
    with pytest.raises(ValueError): run(public, resp)
    assert not public.requests and not public.dest.exists()


@pytest.mark.parametrize('case', ['redirect', 'length', 'version', 'short', 'extra', 'wrong_type', 'encoding'])
def test_public_stream_refuses_changed_or_incomplete_response(public, case):
    if case == 'redirect': public.stream.status = 302
    if case == 'length': public.stream.headers['content-length'] = '3'
    if case == 'version': public.stream.headers['etag'] = 'v2'
    if case == 'short': public.stream.data = b'abc'
    if case == 'extra': public.stream.data = b'abcde'
    if case == 'wrong_type': public.stream.headers['content-type'] = 'text/html'
    if case == 'encoding': public.stream.headers['content-encoding'] = 'gzip'
    with pytest.raises(ValueError): run(public)
    assert not public.dest.exists() and public.closed == [True]
    assert list(public.dest.parent.iterdir()) == []


@pytest.mark.parametrize('check', ['page', 'login'])
def test_public_stream_aborts_if_page_or_access_changes(public, monkeypatch, check):
    calls = []
    def fail_later(*args):
        calls.append(1)
        if len(calls) == 2: raise ValueError('changed')
    monkeypatch.setattr(douyin, '_check_player' if check == 'page' else '_check_landing', fail_later)
    with pytest.raises(ValueError, match='changed'): run(public)
    assert not public.dest.exists() and list(public.dest.parent.iterdir()) == []


def test_public_stream_long_file_limit_and_space(public, monkeypatch):
    monkeypatch.setattr(douyin, 'MAX_TRACK_BYTES', 8)
    monkeypatch.setattr(douyin, 'MAX_VIDEO_BYTES', 2)
    run(public)  # Larger than individual buffered response cap, below total cap.
    assert public.dest.read_bytes() == b'abcd'
    public.dest.unlink()
    monkeypatch.setattr(douyin, 'MAX_TRACK_BYTES', 3)
    with pytest.raises(ValueError, match='限制'): run(public)
    assert not public.dest.exists()
    monkeypatch.setattr(douyin, 'MAX_TRACK_BYTES', 8)
    monkeypatch.setattr(douyin.shutil, 'disk_usage', lambda _: SimpleNamespace(free=4))
    with pytest.raises(ValueError, match='空间'): run(public)


@pytest.mark.parametrize('case', ['success', 'missing', 'duplicate', 'author', 'restricted', 'redirect'])
def test_read_player_streams_only_unique_checked_embed(tmp_path, monkeypatch, case):
    pytest.importorskip('playwright.sync_api')
    embed = dict(uploader_id='author', uploader='作者', title='菜', duration=1, width=16, height=16)
    media = dict(src=CDN, duration=1, width=16, height=16, restricted=case == 'restricted',
                 ended=False, error=False, cues=[])
    player = SimpleNamespace(evaluate=lambda script, *args: False if script == 'video => video.paused'
                             else True if args else dict(media))
    seen = []
    records = [] if case == 'missing' else [response()]
    if case == 'duplicate': records.append(response())
    def register(name, listener):
        for item in records: listener(item)
    page = SimpleNamespace(on=register, url=POST if case == 'redirect' else douyin._embed_url(SOURCE),
        goto=lambda *a, **k: SimpleNamespace(status=200), wait_for_function=lambda *a, **k: player,
        evaluate=lambda script: {'id': 'other' if case == 'author' else 'author'} if '/user/' in script else 'hidden',
        title=lambda: '菜')
    monkeypatch.setattr(douyin, '_stream_public_file', lambda *args: seen.append(args))
    monkeypatch.setattr(douyin, '_check_player', lambda *args: None)
    if case == 'success':
        info = douyin._read_player(page, SOURCE, tmp_path/'out.mp4', embed=embed)
        assert info['id'] == SOURCE.video_id and len(seen) == 1
        assert seen[0][3]['embedded'] is True and seen[0][4] is records[0]
    else:
        with pytest.raises(ValueError):
            douyin._read_player(page, SOURCE, tmp_path/'out.mp4', embed=embed)
        assert seen == []
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('case', [
    'success', 'small', 'duplicate', 'wrong_author', 'unknown', 'duration', 'ratio', 'redirect',
    'no_version', 'partial', 'inaccessible', 'metadata_error',
])
def test_large_post_needs_matching_checked_collection_and_public_metadata(monkeypatch, public, case):
    pytest.importorskip('playwright.sync_api')
    from bili_recipe_notes import creator_lists

    item = dict(uploader_id='MS4cook', uploader='作者', duration=4 if case == 'duration' else 1)
    details = dict(**item, title='菜', width=32 if case == 'ratio' else 16, height=16)
    observed = []

    def metadata(source, checked):
        assert checked is item and source == SOURCE
        observed.append('metadata')
        if case == 'metadata_error':
            raise RuntimeError('no public embed')
        return details

    monkeypatch.setattr(creator_lists, 'checked_collection_video',
                        lambda url: item if url == POST and case != 'unknown' else None)
    monkeypatch.setattr(douyin, '_embed_details', metadata)
    monkeypatch.setattr(douyin, 'MAX_VIDEO_BYTES', 4 if case == 'small' else 2)
    if case == 'inaccessible':
        def deny(*args):
            raise RuntimeError('login')
        monkeypatch.setattr(douyin, '_check_landing', deny)
    resp = response()
    resp.body = lambda: b'abcd' if case == 'small' else pytest.fail('buffered a large file')
    if case == 'no_version':
        del resp.headers['etag']
    if case == 'partial':
        resp.status = 206
        resp.headers['content-range'] = 'bytes 0-3/40'
    records = [resp, response()] if case == 'duplicate' else [resp]
    data = dict(public.media, cues=[])
    del data['embedded']
    player = SimpleNamespace(evaluate=lambda script, *args: data)

    def wait(script, **kwargs):
        if 'buffered' in script:
            assert case == 'small'
            observed.append('buffer')
        return player

    page = SimpleNamespace(url=POST + '?extra=1' if case == 'redirect' else POST,
        on=lambda name, cb: [cb(r) for r in records], title=lambda: '作品页',
        goto=lambda *args, **kw: SimpleNamespace(status=200), wait_for_function=wait,
        evaluate=lambda script: {'id': 'MS4other' if case == 'wrong_author' else 'MS4cook'})
    if case in ('success', 'small'):
        info = douyin._read_player(page, SOURCE, public.dest)
        assert public.dest.read_bytes() == b'abcd'
        assert info['uploader_id'] == 'MS4cook'
        if case == 'success':
            assert observed == ['metadata'] and info['title'] == '菜'
            assert public.requests == [(('GET', '/movie.mp4?token=example'), {})]
        else:
            assert observed == ['buffer'] and not public.requests
    else:
        with pytest.raises((ValueError, RuntimeError)):
            douyin._read_player(page, SOURCE, public.dest)
        assert not public.requests and not list(public.dest.parent.iterdir())
        assert observed == (['metadata'] if case in ('ratio', 'metadata_error') else [])


def test_validate_real_local_mp4_audio_video_and_dimensions(tmp_path):
    av = pytest.importorskip('av')
    np = pytest.importorskip('numpy')
    p = tmp_path / 'small.mp4'
    with av.open(str(p), 'w', format='mp4') as out:
        video = out.add_stream('mpeg4', rate=10)
        video.width = video.height = 16
        video.pix_fmt = 'yuv420p'
        audio = out.add_stream('aac', rate=48000)
        audio.layout = 'mono'
        for _ in range(10):
            frame = av.VideoFrame.from_ndarray(np.zeros((16, 16, 3), dtype=np.uint8), format='rgb24')
            for packet in video.encode(frame): out.mux(packet)
        frame = av.AudioFrame.from_ndarray(np.zeros((1, 48000), dtype=np.int16), format='s16', layout='mono')
        frame.sample_rate = 48000
        for packet in audio.encode(frame): out.mux(packet)
        for packet in video.encode(): out.mux(packet)
        for packet in audio.encode(): out.mux(packet)
    info = dict(duration=1, width=16, height=16)
    douyin._validate_public_file(p, info)
    with pytest.raises(ValueError, match='尺寸'):
        douyin._validate_public_file(p, {**info, 'width': 32})
