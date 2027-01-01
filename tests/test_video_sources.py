from __future__ import annotations

import json
import shutil
import struct
import subprocess
from types import SimpleNamespace

import pytest

from bili_recipe_notes import douyin, downloader, link_only, pipeline, video_ocr, video_sources
from bili_recipe_notes.batch_queue import load_batch_state
from bili_recipe_notes.creator_paths import creator_directory
from bili_recipe_notes.dish_recognition import _source_identity
from bili_recipe_notes.recipe_models import TranscriptSegment
from bili_recipe_notes.sync_index import RecipeIndex

VIDEO = "https://www.douyin.com/video/7123456789012345678"
SHARE = "https://v.douyin.com/Test-123_/"


@pytest.mark.skipif(shutil.which('node') is None, reason='requires JavaScript runtime')
def test_douyin_ignores_page_decoration_and_ambiguous_players():
    script = """
        const assert = require('node:assert/strict');
        const innerWidth = 1280, innerHeight = 720;
        const videos = [];
        const document = {querySelectorAll: () => videos};
        const findPlayer = """ + douyin._POST_PLAYER + """;
        const decoration = {
            paused:false, currentTime:1, videoWidth:1080, videoHeight:1920, duration:2.6,
            checkVisibility:()=>true, getBoundingClientRect:()=>({left:2,top:2,right:12,bottom:12})
        };
        videos.push(decoration);
        assert.equal(findPlayer(), null);
        const post = {...decoration, getBoundingClientRect:()=>({left:100,top:50,right:500,bottom:700})};
        videos.push(post, {...post, checkVisibility:()=>false}, {...post, paused:true},
            {...post, getBoundingClientRect:()=>({left:100,top:720,right:500,bottom:1320})});
        assert.equal(findPlayer(), post);
        videos.push({...post});
        assert.equal(findPlayer(), null);
    """
    subprocess.run(['node', '-e', script], check=True, timeout=10)


@pytest.mark.skipif(shutil.which('node') is None, reason='requires JavaScript runtime')
def test_resume_only_a_matching_unrestricted_paused_post(monkeypatch):
    from bili_recipe_notes import creator_lists

    source = video_sources.douyin_source(VIDEO)
    monkeypatch.setattr(creator_lists, 'checked_collection_video', lambda _: {'duration': 20})
    samples = []
    def evaluate(script, *args):
        if not args:
            return 'hidden'
        samples.append((script, args[0]))
        return True

    page = SimpleNamespace(url=VIDEO, evaluate=evaluate)
    assert douyin._resume_checked_player(page, source, None, None)
    assert len(samples) == 1
    fn, arg = samples[0]
    script = """
      const assert = require('node:assert/strict');
      const innerWidth = 720, innerHeight = 720;
      const run = """ + fn + """;
      const arg = """ + json.dumps(arg) + """;
      const location = {href:arg.address};
      let count = 0, videos = [];
      const document = {querySelectorAll:()=>videos};
      const post = {paused:true, duration:20, controlsList:{contains:()=>false}, play:async()=>count++,
          checkVisibility:()=>true, getBoundingClientRect:()=>({left:0,top:0,right:500,bottom:700})};
      for (const patch of [{paused:false}, {duration:22}, {ended:true}, {error:{}}, {mediaKeys:{}},
                           {controlsList:{contains:k=>k==='nodownload'}}, {checkVisibility:()=>false}]) {
          videos = [{...post, ...patch}];
          assert.equal(run(arg), false);
      }
      videos = [post, post];
      assert.equal(run(arg), false);
      videos = [post];
      assert.equal(run(arg), true);
      location.href += '1';
      assert.equal(run(arg), false);
      assert.equal(count, 1);
    """
    subprocess.run(['node', '-e', script], check=True, timeout=10)
    page.evaluate = lambda _: 'challenge'
    with pytest.raises(RuntimeError, match='验证'):
        douyin._resume_checked_player(page, source, None, None)
    page.url = VIDEO + '1'
    assert not douyin._resume_checked_player(page, source, None, None)


@pytest.mark.parametrize(('visible', 'expected'), [
    (None, '加载超时'), ([], '未显示主视频'), ([True], '处于暂停状态'), ([False, False], '不能确定唯一'),
])
def test_douyin_timeout_distinguishes_loading_and_player_state(visible, expected, tmp_path):
    api = pytest.importorskip('playwright.sync_api')

    def timeout(*args, **kwargs):
        raise api.TimeoutError('private media URL')

    page = SimpleNamespace(on=lambda *a: None, goto=timeout if visible is None else lambda *a, **kw: None,
                           wait_for_function=timeout, evaluate=lambda js: visible)
    with pytest.raises(RuntimeError, match=expected) as exc:
        douyin._read_player(page, video_sources.douyin_source(VIDEO), tmp_path / 'movie.mp4')
    assert 'private' not in str(exc.value)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(("state", "status", "expected"), [
    ("challenge", 200, "安全验证"), ("login", 200, "登录才能观看"),
    ("unavailable", 200, "暂不可见"), ("network", 200, "加载失败"),
    ("empty", 200, "未显示内容"), ("no_player", 200, "未加载播放器"),
    ("https://private.example/abc", 200, "未显示主视频"),
    ("challenge", 429, "HTTP 429"),
])
def test_douyin_missing_player_only_logs_known_reasons(state, status, expected):
    page = SimpleNamespace(evaluate=lambda js: state)
    reason = douyin._missing_player_reason(page, SimpleNamespace(status=status))
    assert expected in reason
    assert "private" not in reason


def test_douyin_mac_can_use_isolated_edge_only_when_chromium_is_missing(tmp_path, monkeypatch):
    api = pytest.importorskip("playwright.sync_api")
    edge = tmp_path / "Microsoft Edge"
    edge.touch()
    monkeypatch.setattr(douyin, "_MAC_EDGE", edge)
    monkeypatch.setattr(douyin, "sys", SimpleNamespace(platform="darwin", executable=str(tmp_path / "python")))
    monkeypatch.delenv("BILI_RECIPE_CHROMIUM", raising=False)
    calls = []

    def launch(*, executable_path):
        calls.append(executable_path)
        if executable_path != str(edge):
            raise api.Error("Executable doesn't exist at example")
        return "isolated"

    chromium = SimpleNamespace(launch=launch)
    assert douyin._launch_browser(chromium) == "isolated"
    assert calls == [None, str(edge)]
    calls.clear()
    monkeypatch.setenv("BILI_RECIPE_CHROMIUM", "configured")
    with pytest.raises(api.Error):
        douyin._launch_browser(chromium)
    assert calls == ["configured"]
    monkeypatch.delenv("BILI_RECIPE_CHROMIUM")
    monkeypatch.setattr(douyin.sys, "platform", "linux")
    with pytest.raises(api.Error):
        douyin._launch_browser(chromium)
    assert calls == ["configured", None]


def test_public_embed_matches_exact_post_and_never_navigates_to_api_supplied_urls(monkeypatch):
    import http.client

    source = video_sources.douyin_source(VIDEO)
    address = f"https://open.douyin.com/player/video?vid={source.video_id}&autoplay=0"
    data = dict(video_title="一桌菜", iframe_code=f'<iframe src="{address}"></iframe>',
                video_width=1080, video_height=1920)
    closed = []
    requests = []

    def client(host, timeout):
        assert host == "open.douyin.com" and timeout > 0
        return SimpleNamespace(
            request=lambda method, path: requests.append((method, path)),
            getresponse=lambda: SimpleNamespace(status=200,
                read=lambda size: json.dumps({"err_no": 0, "data": data}).encode()[:size]),
            close=lambda: closed.append(1))

    monkeypatch.setattr(http.client, "HTTPSConnection", client)
    item = dict(duration=66, uploader_id="MS4cook", uploader="家常厨房")
    assert douyin._embed_details(source, item) == {**item, "title": "一桌菜", "width": 1080, "height": 1920}
    assert requests == [("GET", "/api/douyin/v1/video/get_iframe_by_video?video_id=" + source.video_id)]
    assert douyin._same_post(address, source, {"embedded": True})
    assert not douyin._same_post(address, source, {})
    for other in (address.replace(source.video_id, "9"), address + "&vid=3",
                  address.replace("open.douyin.com", "example.org"), VIDEO):
        data["iframe_code"] = f'<iframe src="{other}"></iframe>'
        assert not douyin._same_post(other, source, {"embedded": True})
        with pytest.raises(RuntimeError, match="公开嵌入"):
            douyin._embed_details(source, item)
    assert len(closed) == len(requests) == 5


def test_public_embed_only_after_two_plain_landings(tmp_path, monkeypatch):
    from bili_recipe_notes import creator_lists

    source = video_sources.douyin_source(VIDEO)
    attempts = []
    page = SimpleNamespace(goto=lambda *a, **kw: None, wait_for_load_state=lambda *a, **kw: None,
                           wait_for_timeout=lambda _: None, evaluate=lambda _: "hidden", close=lambda: None)
    context = SimpleNamespace(new_page=lambda: page)
    item = dict(uploader_id="MS4cook", duration=66)
    monkeypatch.setattr(creator_lists, "checked_collection_video", lambda url: item if url == VIDEO else None)
    monkeypatch.setattr(douyin, "_embed_details", lambda requested, data: {**data, "id": requested.video_id})

    def read(tab, requested, destination, *, embed=None):
        assert tab is page and requested == source
        attempts.append(embed)
        if not embed:
            raise douyin._LandingPage("推荐页")
        return embed

    monkeypatch.setattr(douyin, "_read_player", read)
    assert douyin._public_player(context, source, tmp_path / "movie.mp4") == {**item, "id": source.video_id}
    assert attempts == [None, None, {**item, "id": source.video_id}]


@pytest.mark.parametrize("change, error", [
    ({"duration": 12}, "时长"), ({"height": 256}, "比例"), ({"restricted": True}, "受限"),
    ({"redirect": True}, "跳转"), ({"creator": "MS4other"}, "作者"), ({}, None),
])
def test_public_embed_checks_identity_and_media(tmp_path, change, error):
    pytest.importorskip("playwright.sync_api")
    source = video_sources.douyin_source(VIDEO)
    embed = dict(uploader_id="MS4cook", uploader="家庭厨房", title="煲汤", duration=60, width=1080, height=1920)
    address = douyin._embed_url(source)
    data = dict(src="https://cdn.example/video", width=540, height=960, duration=59.8, restricted=False,
                ended=False, error=False, cues=[])
    data.update(change)
    response = SimpleNamespace(ok=True, status=200, request=SimpleNamespace(resource_type="media"),
                               url=data["src"], headers={"content-type": "video/mp4", "content-length": "4"},
                               body=lambda: b"test")
    player = SimpleNamespace(evaluate=lambda script, *args: False if script == "video => video.paused"
                             else True if args else data)
    page = SimpleNamespace(
        on=lambda name, listener: listener(response), title=lambda: "播放器",
        url=VIDEO if change.get("redirect") else address,
        goto=lambda target, **kw: SimpleNamespace(status=200),
        wait_for_function=lambda *args, **kw: player,
        evaluate=lambda script: {"id": change.get("creator")} if "/user/" in script else "hidden",
    )
    movie = tmp_path / "movie.mp4"
    if error:
        with pytest.raises(ValueError, match=error):
            douyin._read_player(page, source, movie, embed=embed)
        assert not movie.exists()
    else:
        info = douyin._read_player(page, source, movie, embed=embed)
        assert info["id"] == source.video_id and info["uploader_id"] == "MS4cook"
        assert info["title"] == "煲汤" and movie.read_bytes() == b"test"


@pytest.mark.parametrize('covered', (False, True))
def test_public_embed_starts_once_through_visible_overlay(tmp_path, covered):
    pytest.importorskip("playwright.sync_api")
    source = video_sources.douyin_source(VIDEO)
    embed = dict(uploader_id="MS4cook", uploader="家庭厨房", title="煲汤", duration=60, width=1080, height=1920)
    data = dict(src="https://cdn.example/video", width=540, height=960, duration=60, restricted=False,
                ended=False, error=False, cues=[])
    clicks, waits = [], []
    response = SimpleNamespace(ok=True, status=200, request=SimpleNamespace(resource_type="media"),
                               url=data['src'], headers={"content-type": "video/mp4", "content-length": "4"},
                               body=lambda: b"test")
    def evaluate(script, *args):
        if script == 'video => video.paused':
            return True
        if 'elementFromPoint' in script:
            assert args == (douyin._embed_url(source),)
            return None if covered else dict(x=300, y=320)
        return data if not args else True
    player = SimpleNamespace(evaluate=evaluate)
    def wait(script, **kwargs):
        waits.append(script)
        return player
    page = SimpleNamespace(on=lambda name, listener: listener(response), title=lambda: "播放器",
        url=douyin._embed_url(source), goto=lambda *a, **kw: SimpleNamespace(status=200),
        wait_for_function=wait, evaluate=lambda script: {} if '/user/' in script else 'hidden',
        mouse=SimpleNamespace(click=lambda x, y: clicks.append((x, y))))
    if covered:
        with pytest.raises(ValueError, match='播放区域'):
            douyin._read_player(page, source, tmp_path / 'movie.mp4', embed=embed)
        assert not clicks and not list(tmp_path.iterdir())
        return
    douyin._read_player(page, source, tmp_path / 'movie.mp4', embed=embed)
    assert clicks == [(300, 320)]
    assert 'Number.isFinite(videos[0].duration)' in waits[0]


def test_public_embed_never_clicks_restricted_media(tmp_path):
    pytest.importorskip("playwright.sync_api")
    source = video_sources.douyin_source(VIDEO)
    embed = dict(uploader_id="MS4cook", duration=60, width=1080, height=1920)
    player = SimpleNamespace(evaluate=lambda *a: dict(restricted=True))
    page = SimpleNamespace(on=lambda *a: None, url=douyin._embed_url(source),
        goto=lambda *a, **kw: SimpleNamespace(status=200), wait_for_function=lambda *a, **kw: player,
        evaluate=lambda *a: 'hidden', mouse=SimpleNamespace(click=lambda *a: pytest.fail('clicked restricted video')))
    with pytest.raises(ValueError, match='受限'):
        douyin._read_player(page, source, tmp_path / 'movie.mp4', embed=embed)


def test_public_buffering_error_shares_size_without_private_url(tmp_path):
    api = pytest.importorskip("playwright.sync_api")
    source = video_sources.douyin_source(VIDEO)
    media = dict(src='https://cdn.example/file?secret', width=540, height=960, duration=600, restricted=False)
    response = SimpleNamespace(ok=True, request=SimpleNamespace(resource_type='media'), url=media['src'],
                               status=206, headers={'content-range': 'bytes 0-104857599/104857600'})
    player = SimpleNamespace(evaluate=lambda script, *args: True if args else media)

    def wait(script, **kwargs):
        if 'buffered' in script:
            raise api.TimeoutError('secret')
        return player

    page = SimpleNamespace(url=VIDEO, on=lambda name, listener: listener(response),
                           goto=lambda *a, **kw: SimpleNamespace(status=200),
                           wait_for_function=wait, evaluate=lambda script: {})
    with pytest.raises(RuntimeError, match=r'收到 1 个对应响应，100\.0 MiB') as failure:
        douyin._read_player(page, source, tmp_path / 'movie.mp4')
    assert 'secret' not in str(failure.value)
    assert 'cdn.example' not in str(failure.value)
    assert '作品页、其他媒体域、未核实完整长度、无版本' in str(failure.value)
    assert not list(tmp_path.iterdir())


def test_douyin_guest_landing_reopens_only_the_original_post(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    monkeypatch.setenv("BILI_RECIPE_DATA_DIR", str(tmp_path / "data"))
    source = video_sources.douyin_source(VIDEO)
    urls, closed = [], []
    def page():
        return SimpleNamespace(
            url="https://www.douyin.com/jingxuan?modal_id=7000000000000000000",
            on=lambda *args: None, remove_listener=lambda *args: None,
            wait_for_load_state=lambda *args, **kwargs: None, wait_for_timeout=lambda ms: None,
            goto=lambda url, **kw: urls.append(url),
            wait_for_function=lambda *args, **kw: True,
            evaluate=lambda js: "hidden",
            close=lambda: closed.append(True),
        )
    context = SimpleNamespace(new_page=page)
    with pytest.raises(RuntimeError, match="推荐页"):
        douyin._public_player(context, source, tmp_path / "video.mp4")
    assert urls == [VIDEO, "about:blank", VIDEO]
    assert len(closed) == 1 and not list(tmp_path.iterdir())
    urls.clear()
    monkeypatch.setattr(douyin, "_missing_player_reason", lambda *args: "作品页要求安全验证")
    with pytest.raises(RuntimeError, match="安全验证"):
        douyin._public_player(context, source, tmp_path / "video.mp4")
    assert urls == [VIDEO]
    assert len(closed) == 2
    urls.clear()
    reasons = iter(["作品页未显示内容", "作品页提示需要登录才能观看"])
    monkeypatch.setattr(douyin, "_missing_player_reason", lambda *args: next(reasons))
    with pytest.raises(RuntimeError, match="需要登录"):
        douyin._public_player(context, source, tmp_path / "video.mp4")
    assert urls == [VIDEO] and len(closed) == 3


def test_mixed_sources_and_share_text():
    urls = link_only.canonical_video_urls([
        f"#美食 复制打开抖音 {SHARE} 分享视频", SHARE.rstrip("/"), VIDEO + "?from=share",
        "https://www.iesdouyin.com/share/video/7123456789012345678/", "BV13p411d7oQ",
    ])
    assert urls == [SHARE, VIDEO, "https://www.bilibili.com/video/BV13p411d7oQ"]
    assert link_only.source_key(VIDEO + "?p=2") == link_only.source_key(VIDEO)


@pytest.mark.parametrize("invalid", [
    "https://www.douyin.com.fake.test/video/1", "https://user@www.douyin.com/video/1",
    "https://www.douyin.com:443/video/1", "https://v.douyin.com/abc/other", "https://www.douyin.com/note/1",
    "https://www.douyin.com/user/abc", "https://xhslink.com/o/test", "local-video://../../video.mp4",
    "file:///video.mp4", f"{VIDEO} {SHARE}",
])
def test_reject_unsupported_sources(invalid):
    with pytest.raises(ValueError):
        link_only.canonical_video_urls([invalid])


def test_short_link_only_resolves_to_supported_video(monkeypatch):
    target = "https://example.org/video/1"
    requests = []
    connection = SimpleNamespace(
        request=lambda method, path: requests.append((method, path)), close=lambda: None,
        getresponse=lambda: SimpleNamespace(status=302, getheader=lambda *args: target),
    )
    monkeypatch.setattr(video_sources, "HTTPSConnection", lambda host, timeout: connection)
    with pytest.raises(ValueError):
        video_sources.resolve_video_url(SHARE)
    assert requests == [("GET", "/Test-123_/")]
    target = VIDEO + "?from=feed"
    assert video_sources.resolve_video_url(SHARE) == VIDEO


def test_response_must_be_complete_and_bounded(monkeypatch):
    headers = {"content-type": "video/mp4", "content-length": "4", "content-range": "bytes 0-3/4"}
    response = SimpleNamespace(headers=headers, status=206, body=lambda: b"data")
    assert douyin._complete_media(response) == b"data"
    headers["content-range"] = "bytes 0-3/40"
    with pytest.raises(ValueError, match="部分视频"):
        douyin._complete_media(response)
    response.status = 200
    headers["content-length"] = "6"
    with pytest.raises(ValueError, match="不完整"):
        douyin._complete_media(response)
    monkeypatch.setattr(douyin, "MAX_VIDEO_BYTES", 2)
    response.body = lambda: pytest.fail("must not buffer oversized response")
    with pytest.raises(ValueError, match="超过"):
        douyin._complete_media(response)


def media_segment(start, content, total, track='picture'):
    end = start + len(content) - 1
    return SimpleNamespace(
        url=f'https://v26-web.douyinvod.com/{track}', status=206, request=SimpleNamespace(resource_type='fetch'),
        headers={'content-type': 'video/mp4', 'content-length': str(len(content)),
                 'content-range': f'bytes {start}-{end}/{total}'}, body=lambda: content,
    )


@pytest.mark.parametrize('scenario', [
    'third', 'length', 'unlisted', 'other_author', 'duration', 'challenge', 'restricted', 'embed_conflict',
])
def test_conflicting_public_tracks_are_discarded_before_one_verified_embed(tmp_path, monkeypatch, scenario):
    pytest.importorskip('playwright.sync_api')
    from bili_recipe_notes import creator_lists

    source = video_sources.douyin_source(VIDEO)
    item = dict(uploader_id='MS4cook', uploader='作者', duration=60)
    monkeypatch.setattr(creator_lists, 'checked_collection_video', lambda url: None if scenario == 'unlisted' else item)
    monkeypatch.setattr(douyin, '_embed_details', lambda *a: {**item, 'width': 540, 'height': 960, 'title': '煲汤'})
    listeners, opened = [], []
    page = SimpleNamespace(
        on=lambda _, fn: listeners.append(fn), remove_listener=lambda _, fn: listeners.remove(fn),
        wait_for_timeout=lambda _: None, wait_for_function=lambda *a, **kw: player,
        evaluate=lambda script: ({'id': 'other' if scenario == 'other_author' else 'MS4cook'}
                                 if '/user/' in script else 'challenge' if scenario == 'challenge' else 'hidden'),
        title=lambda: '煲汤',
    )

    def navigate(target, **kw):
        page.url = target
        if target == 'about:blank':
            assert not listeners and not list(tmp_path.iterdir())
            return
        opened.append(target)
        assert len(listeners) == 1
        if target == VIDEO or scenario == 'embed_conflict':
            segments = [media_segment(0, b'clip', 8), media_segment(0, b'a', 3, 'sound'),
                        media_segment(0, b'other', 10, 'extra')]
            if scenario == 'length':
                segments[2].headers['content-length'] = '3'
            for segment in segments:
                segment.ok = True
                listeners[0](segment)
        else:
            listeners[0](SimpleNamespace(request=SimpleNamespace(resource_type='media'), ok=True, status=200,
                                         url='https://cdn.example/ok', body=lambda: b'good',
                                         headers={'content-type': 'video/mp4', 'content-length': '4'}))
        return SimpleNamespace(status=200)

    def evaluate(script, *args):
        if args or script == 'video => video.paused':
            return script != 'video => video.paused'
        src = ('blob:https://www.douyin.com/test' if page.url == VIDEO else
               'blob:https://open.douyin.com/test' if scenario == 'embed_conflict' else 'https://cdn.example/ok')
        return dict(src=src, restricted=scenario == 'restricted', ended=False, error=False, duration=95 if scenario == 'duration' else 60,
                    width=540, height=960, cues=[])

    page.goto = navigate
    player = SimpleNamespace(evaluate=evaluate)
    destination = tmp_path / 'result.mp4'
    if scenario in ('length', 'third'):
        assert douyin._read_player(page, source, destination)['uploader_id'] == 'MS4cook'
        assert destination.read_bytes() == b'good'
        assert opened == [VIDEO, douyin._embed_url(source)]
    else:
        with pytest.raises((ValueError, RuntimeError)):
            douyin._read_player(page, source, destination)
        assert not list(tmp_path.iterdir())
        assert opened == ([VIDEO, douyin._embed_url(source)] if scenario == 'embed_conflict' else [VIDEO])


@pytest.mark.parametrize('version', [0, 1])
def test_complete_indexed_segments_exclude_only_unplayed_trailer(version):
    body = bytes([version]) + bytes(11) + bytes(16 if version else 8) + struct.pack('>HH', 0, 2)
    body += struct.pack('>IIIIII', 50, 100, 0, 40, 100, 0)
    header = struct.pack('>I4s', 8, b'ftyp') + struct.pack('>I4s', len(body) + 8, b'sidx') + body
    assert douyin._indexed_media_end(header, 1024) == len(header) + 90
    assert douyin._indexed_media_end(header[:-1], 1024) == 1024
    with pytest.raises(ValueError, match='索引'):
        douyin._indexed_media_end(header, len(header) + 89)


def test_reuse_saved_video_requires_matching_source_and_validation(tmp_path, monkeypatch):
    (tmp_path / 'media').mkdir()
    video = tmp_path / 'media/video.mp4'
    video.write_bytes(b'video')
    (tmp_path / 'source.json').write_text(json.dumps({'source_url': VIDEO, 'duration': 10}))
    checked = []
    monkeypatch.setattr(douyin, '_validate_media', lambda path, duration: checked.append((path, duration)))
    assert douyin.saved_video(tmp_path, VIDEO + '1') is None
    assert douyin.saved_video(tmp_path, VIDEO) == video
    assert checked == [(video, 10)]


def test_collect_only_complete_player_tracks(tmp_path):
    responses = [media_segment(0, b'init', 8), media_segment(0, b'sound', 5, 'audio'), media_segment(4, b'data', 8)]
    page = SimpleNamespace(url=VIDEO, wait_for_timeout=lambda delay: None)
    player = SimpleNamespace(evaluate=lambda *args: True)
    paths = douyin._collect_tracks(page, player, video_sources.douyin_source(VIDEO),
                                   {'src': 'blob:https://www.douyin.com/abc', 'duration': 3}, responses, tmp_path)
    assert [path.read_bytes() for path in paths] == [b'initdata', b'sound']
    player.evaluate = lambda *args: False
    with pytest.raises(ValueError, match='受限'):
        douyin._check_player(page, player, video_sources.douyin_source(VIDEO), {'src': 'blob:test'})


def test_collect_reordered_and_replayed_ranges_only_with_identical_overlap(tmp_path):
    responses = [
        media_segment(5, b'ata', 8), media_segment(0, b'init', 8),
        media_segment(0, b'init', 8), media_segment(2, b'itd', 8),
        media_segment(0, b'sound', 5, 'audio')]
    page = SimpleNamespace(url=VIDEO, wait_for_timeout=lambda delay: None)
    player = SimpleNamespace(evaluate=lambda *args: True)
    paths = douyin._collect_tracks(page, player, video_sources.douyin_source(VIDEO),
                                   {'src': 'blob:https://www.douyin.com/abc', 'duration': 3}, responses, tmp_path)
    assert [path.read_bytes() for path in paths] == [b'initdata', b'sound']
    assert not responses


def test_collection_cannot_finish_with_missing_first_segment(tmp_path, monkeypatch):
    responses = [media_segment(1, b'data', 5), media_segment(0, b'sound', 5, 'audio')]
    responses[0].body = lambda: pytest.fail("no buffering before a gap has been resolved")
    ticks = iter([0, 1, 60])
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    with pytest.raises(ValueError, match="缺失"):
        douyin._collect_tracks(SimpleNamespace(url=VIDEO, wait_for_timeout=lambda delay: None),
                               SimpleNamespace(evaluate=lambda *args: True), video_sources.douyin_source(VIDEO),
                               {"src": "blob:test", "duration": 3}, responses, tmp_path)
    assert not (tmp_path / 'track-0.mp4').exists()


@pytest.mark.parametrize('start,total', [(0, 8), (3, 8), (5, 8), (4, 9), (4, 5)])
def test_segment_rejects_overlap_gap_and_changed_lengths(tmp_path, start, total):
    tracks = {}
    douyin._append_segment(media_segment(0, b'init', 8), tracks, tmp_path)
    with pytest.raises(ValueError):
        douyin._append_segment(media_segment(start, b'abc', total), tracks, tmp_path)
    assert (tmp_path / 'track-0.mp4').read_bytes() == b'init'


def test_douyin_segment_requires_exact_bytes_even_without_content_length(tmp_path):
    response = media_segment(0, b"init", 8)
    del response.headers["content-length"]
    tracks = {}
    douyin._append_segment(response, tracks, tmp_path)
    trailing = media_segment(4, b"data", 8)
    trailing.headers["content-length"] = "3"
    with pytest.raises(ValueError, match="声明长度"):
        douyin._append_segment(trailing, tracks, tmp_path)
    del trailing.headers["content-length"]
    trailing.body = lambda: b"cut"
    with pytest.raises(ValueError, match="接收不完整"):
        douyin._append_segment(trailing, tracks, tmp_path)
    assert (tmp_path / "track-0.mp4").read_bytes() == b"init"


def test_segment_limit_across_tracks_and_truncated_data(tmp_path, monkeypatch):
    tracks = {}
    monkeypatch.setattr(douyin, 'MAX_TRACK_BYTES', 10)
    douyin._append_segment(media_segment(0, b'init', 8), tracks, tmp_path)
    audio = media_segment(0, b'abc', 3, 'audio')
    audio.body = lambda: pytest.fail('oversized track')
    with pytest.raises(ValueError, match='超过'):
        douyin._append_segment(audio, tracks, tmp_path)
    truncated = media_segment(4, b'data', 8)
    truncated.body = lambda: b'cut'
    with pytest.raises(ValueError, match='不完整'):
        douyin._append_segment(truncated, tracks, tmp_path)


def test_douyin_long_tracks_bound_each_segment_and_preflight_merge(tmp_path, monkeypatch):
    monkeypatch.setattr(douyin, "MAX_VIDEO_BYTES", 4)
    monkeypatch.setattr(douyin, "MAX_TRACK_BYTES", 10)
    tracks = {}
    douyin._append_segment(media_segment(0, b"init", 8), tracks, tmp_path)
    douyin._append_segment(media_segment(4, b"data", 8), tracks, tmp_path)
    assert (tmp_path / "track-0.mp4").read_bytes() == b"initdata"
    huge = media_segment(0, b"abcde", 5)
    huge.body = lambda: pytest.fail("oversize response must not be buffered")
    with pytest.raises(ValueError, match="分段超过"):
        douyin._append_segment(huge, {}, tmp_path)
    monkeypatch.setattr(douyin.shutil, "disk_usage", lambda directory: SimpleNamespace(free=0))
    audio = media_segment(0, b"ab", 2, "audio")
    audio.body = lambda: pytest.fail("check space before writing tracks")
    with pytest.raises(ValueError, match="空间不足"):
        douyin._append_segment(audio, tracks, tmp_path)
    assert len(tracks) == 1


def test_douyin_batch_reuses_one_video_and_skips_known_urls(tmp_path, monkeypatch):
    monkeypatch.setenv("BILI_RECIPE_DATA_DIR", str(tmp_path))
    downloads = []

    def download(url, destination):
        downloads.append(url)
        destination.write_bytes(b"movie")
        return {"platform": "douyin", "id": "7123456789012345678", "title": "炒鸡蛋", "duration": 3,
                "uploader_id": "123", "uploader": "小厨", "captions": [{"start": 0, "end": 2, "text": "鸡蛋下锅翻炒"}]}

    monkeypatch.setattr(douyin, "download", download)
    monkeypatch.setattr(downloader, "_base_ydl_opts", lambda *args: pytest.fail("unexpected Bilibili request"))
    monkeypatch.setattr(pipeline, "transcribe_audio", lambda *args, **kwargs: pytest.fail("subtitle takes priority"))
    monkeypatch.setattr(pipeline, "capture_step_screenshots", lambda video, *args, **kwargs: downloads.append(video.read_bytes()))
    monkeypatch.setattr(pipeline, "capture_finished_dish_cover", lambda *args, **kwargs: None)
    monkeypatch.setattr(video_sources, "HTTPSConnection", lambda *args, **kwargs: SimpleNamespace(
        request=lambda *args: None, close=lambda: None,
        getresponse=lambda: SimpleNamespace(status=302, getheader=lambda *args: VIDEO),
    ))
    options = pipeline.BatchJobOptions(urls=[SHARE, VIDEO], batch_id="mixed", llm_provider="none", cookies="bili.txt")
    result = pipeline.run_batch(options)
    assert len(result.items) == 1 and result.items[0].status == "done"
    assert downloads == [VIDEO, b"movie"]
    folder = result.items[0].output_folder
    assert folder.parent.name == "douyin-123--小厨"
    assert folder.name.endswith("--douyin-7123456789012345678")
    assert not list((tmp_path / "tmp/douyin").iterdir())
    source = json.loads((folder / "source.json").read_text())
    assert source["platform"] == "douyin" and "bvid" not in source and source["source_url"] == VIDEO
    assert source["transcript_source"] == "subtitle"
    assert _source_identity(source) == RecipeIndex()._video_identity({}, source) == "douyin:7123456789012345678"
    assert creator_directory(folder.parent.parent, {"uid": "123", "uploader": "小厨"}) != folder.parent
    link_only.mark(folder.parent.parent, VIDEO, "其他无菜谱内容")
    assert pipeline.run_batch(pipeline.BatchJobOptions(urls=[SHARE])).items[0].status == "non_recipe"
    assert downloader.download_cover_video(VIDEO, tmp_path).read_bytes() == b"movie"


def test_failed_short_link_does_not_stop_batch_and_retries(tmp_path, monkeypatch):
    monkeypatch.setenv("BILI_RECIPE_DATA_DIR", str(tmp_path))
    redirect = "https://example.org"
    monkeypatch.setattr(video_sources, "HTTPSConnection", lambda *args, **kwargs: SimpleNamespace(
        request=lambda *args: None, close=lambda: None,
        getresponse=lambda: SimpleNamespace(status=302, getheader=lambda *args: redirect),
    ))
    other = "https://www.douyin.com/video/42"
    link_only.mark(tmp_path / "recipes", other, "纯广告")
    options = pipeline.BatchJobOptions(urls=[SHARE, other], batch_id="retry")
    result = pipeline.run_batch(options)
    assert [item.status for item in result.items] == ["failed", "non_recipe"]
    assert load_batch_state("retry").items[0].stages["raw"].error
    redirect = VIDEO
    link_only.mark(tmp_path / "recipes", VIDEO, "纯广告")
    options.resume_mode = "retry-failed"
    assert pipeline.run_batch(options).items[0].status == "non_recipe"
    assert load_batch_state("retry").items[0].url == VIDEO


def test_ocr_fallback_keeps_times_and_discards_noise():
    assert not video_ocr.meaningful_segments([TranscriptSegment(start=0, end=2, text="字幕by测试")])
    samples = [(0.0, [("油热下鸡蛋", 0.72, False)]), (0.5, [("油热下鸡蛋", 0.82, False)]),
               (1.0, [("误字", 0.52, False)]), (1.5, [("放入番茄", 0.95, False)]), (2, [("白糖", 0.66, True)])]
    result = video_ocr._segments(samples, 2.5)
    assert [(item.start, item.end, item.text) for item in result] == [(0, 1, "油热下鸡蛋"), (1.5, 2, "放入番茄"), (2, 2.5, "白糖")]


def test_short_caption_confirmed_only_when_original_crop_matches():
    import av

    class Engine:
        def __call__(self, image):
            box = [[5, 5], [40, 5], [40, 20], [5, 20]]
            return [(box, "白糖", "0.66"), (box, "白塘", "0.66")], None

        def text_recognizer(self, images):
            assert images[0].shape == (15, 35, 3)
            return [("白糖", 0.61)], None

    frame = av.VideoFrame(64, 64, "bgr24")
    assert list(video_ocr._caption_lines(Engine(), frame)) == [("白糖", 0.66, True), ("白塘", 0.66, False)]


def test_collection_caption_overlay_keeps_spoken_words_times_and_silent_instructions():
    speech = [TranscriptSegment(start=1, end=3, text="炒花萝卜"),
              TranscriptSegment(start=6, end=7, text="出锅")]
    screen = [TranscriptSegment(start=1.2, end=3.1, text="炒花螺"),
              TranscriptSegment(start=3.5, end=4.6, text="倒入淀粉水"),
              TranscriptSegment(start=4.6, end=6.2, text="大火收汁"),
              TranscriptSegment(start=6.1, end=7, text="出锅"),
              TranscriptSegment(start=8, end=9, text="100")]
    rows = video_ocr.combine_captions(speech, screen)
    assert [(row["start"], row["end"]) for row in rows] == [(1, 3), (3.5, 4.6), (4.6, 6), (6, 7)]
    assert rows[0]["text"] == "炒花萝卜【画面识别】炒花螺"
    assert rows[0]["speech"] == speech[0].text == "炒花萝卜"
    assert rows[0]["screen"][0]["start"] == 1.2
    assert rows[2]["screen"][0]["end"] == 6.2
    assert rows[3]["text"] == "出锅"
    assert [TranscriptSegment.model_validate(row).text for row in rows][1:3] == [
        "【画面识别】倒入淀粉水", "【画面识别】大火收汁"]


@pytest.mark.parametrize("cut, end, old, new, first, second, cue_start, cue_end", [
    (314, 315, "蒸氣爐蒸三十分鐘", "魚也醃好了", "蒸汽炉蒸30分钟", "鱼也腌好了", 313.833, 315.033),
    (345.64, 347.64, "现在放入鲜鱼", "热水15分钟", "撒点葱", "现在把猪肝放进空气炸锅", 345.633, 348.033),
])
def test_early_caption_at_dish_change_stays_separate_from_previous_instruction(
        cut, end, old, new, first, second, cue_start, cue_end):
    speech = [TranscriptSegment(start=cut - 2, end=cut, text=old),
              TranscriptSegment(start=cut, end=end, text=new)]
    screen = [TranscriptSegment(start=cut - 1.9, end=cue_start, text=first),
              TranscriptSegment(start=cue_start, end=cue_end, text=second)]
    rows = video_ocr.combine_captions(speech, screen)
    assert [row["screen"] for row in rows] == [[cue.model_dump()] for cue in screen]
    assert [row["text"] for row in rows] == [old + "【画面识别】" + first, new + "【画面识别】" + second]
    assert [(row["start"], row["end"], row["speech"]) for row in rows] == [
        (cut - 2, cut, old), (cut, end, new)]


@pytest.mark.parametrize("following, label, stop, other", [
    (2, "撒葱", 3.25, None),          # Already present in the spoken words.
    (2, "撒 葱", 3.25, None),
    (2, "最后再撒葱花", 3.25, None),     # Similar speech with an inserted word.
    (2, "切成丝", 3.25, None),          # Minor OCR variation of the previous cue.
    (2, "切丝，摆盘", 3.25, None),     # Continuation of the previous caption.
    (2, "煎鱼", 2.25, None),          # Equal overlap.
    (2, "煎鱼", 7, None),             # No single utterance covers most of the caption.
    (2.1, "煎鱼", 3.25, None),        # Gap between utterances.
    (2, "煎鱼", 3.25, "鸡肉入锅"),   # The next utterance already has its own cue.
])
def test_ambiguous_boundary_does_not_reassign_or_duplicate_caption(following, label, stop, other):
    speech = [TranscriptSegment(start=0, end=2, text="最后撒葱"),
              TranscriptSegment(start=following, end=4, text="开始煎")]
    screen = [TranscriptSegment(start=.2, end=1.6, text="切丝"),
              TranscriptSegment(start=1.75, end=stop, text=label)]
    if other:
        screen.append(TranscriptSegment(start=3.3, end=3.9, text=other))
    rows = video_ocr.combine_captions(speech, screen)
    assert rows[0]["screen"] == [cue.model_dump() for cue in screen[:2]]
    assert rows[1].get("screen", []) == [cue.model_dump() for cue in screen[2:]]


@pytest.mark.parametrize("starts", [[1.8], [.2, 1.6]])
def test_single_or_well_established_caption_stays_with_its_first_utterance(starts):
    speech = [TranscriptSegment(start=0, end=2, text="用小火"),
              TranscriptSegment(start=2, end=4, text="翻面")]
    screen = [TranscriptSegment(start=t, end=1 if t < 1 else 4, text="倒油" if t < 1 else "鸡块下锅")
              for t in starts]
    first, second = video_ocr.combine_captions(speech, screen)
    assert first["screen"] == [cue.model_dump() for cue in screen]
    assert second == speech[1].model_dump()


@pytest.mark.parametrize("ocr_failure", [False, True])
def test_checked_collection_uses_speech_and_screen_without_replacing_the_original(
        monkeypatch, tmp_path, ocr_failure):
    from bili_recipe_notes import creator_lists
    monkeypatch.setenv("BILI_RECIPE_DATA_DIR", str(tmp_path / "data"))
    video_id = VIDEO.rsplit("/", 1)[-1]
    author = "MS4test"
    creator_lists.archive_checked_uploads(tmp_path, f"https://www.douyin.com/user/{author}",
        creator_lists.CheckedUploads(uploader="厨房", total=3, video_ids=[video_id], titles={video_id: "晚餐"},
            collection={"name": "家常菜", "url": "https://www.douyin.com/collection/123/1",
                        "episodes": [video_id], "total": 1}))

    def download(url, destination):
        destination.write_bytes(b"test footage")
        return dict(id=video_id, platform="douyin", title="晚餐", duration=8, uploader_id=author,
                    uploader="厨房认证徽章", captions=[])

    def screen(path, duration, *, supplement):
        assert path.read_bytes() == b"test footage" and duration == 8 and supplement
        if ocr_failure:
            raise ValueError("no OCR")
        return [TranscriptSegment(start=0.1, end=1.2, text="腌鸡肉"),
                TranscriptSegment(start=3, end=6, text="姜丝铺在表面")]

    monkeypatch.setattr(douyin, "download", download)
    monkeypatch.setattr(pipeline, "transcribe_audio", lambda *a, **kw: [
        TranscriptSegment(start=0, end=1.5, text="腌鸡肉")])
    monkeypatch.setattr(video_ocr, "read_captions", screen)
    captured = pipeline.capture_raw_material(pipeline.RecipeJobOptions(url=VIDEO))
    folder = captured.output_folder
    source = json.loads((folder / "source.json").read_text())
    import hashlib
    assert source["video_sha256"] == hashlib.sha256(b"test footage").hexdigest()
    assert source["uploader"] == "厨房" and source["creator_uid"] == author
    rows = json.loads((folder / "transcript.json").read_text())
    assert rows[0]["text"] == "腌鸡肉" and not list((tmp_path / "data/tmp/douyin").iterdir())
    if ocr_failure:
        assert source["transcript_source"] == "whisper" and len(rows) == 1
        assert "screen_captions" in captured.stage_errors[0]
    else:
        assert source["transcript_source"] == "whisper+ocr"
        assert rows[1]["text"] == "【画面识别】姜丝铺在表面"
        assert pipeline._load_transcript(folder / "transcript.json")[1].start == 3
