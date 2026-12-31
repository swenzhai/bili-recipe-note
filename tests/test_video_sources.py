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


@pytest.mark.parametrize('start,total', [(0, 8), (3, 8), (5, 8), (4, 9), (4, 5)])
def test_segment_rejects_overlap_gap_and_changed_lengths(tmp_path, start, total):
    tracks = {}
    douyin._append_segment(media_segment(0, b'init', 8), tracks, tmp_path)
    with pytest.raises(ValueError):
        douyin._append_segment(media_segment(start, b'abc', total), tracks, tmp_path)
    assert (tmp_path / 'track-0.mp4').read_bytes() == b'init'


def test_segment_limit_across_tracks_and_truncated_data(tmp_path, monkeypatch):
    tracks = {}
    monkeypatch.setattr(douyin, 'MAX_VIDEO_BYTES', 10)
    douyin._append_segment(media_segment(0, b'init', 8), tracks, tmp_path)
    audio = media_segment(0, b'abc', 3, 'audio')
    audio.body = lambda: pytest.fail('oversized track')
    with pytest.raises(ValueError, match='超过'):
        douyin._append_segment(audio, tracks, tmp_path)
    truncated = media_segment(4, b'data', 8)
    truncated.body = lambda: b'cut'
    with pytest.raises(ValueError, match='不完整'):
        douyin._append_segment(truncated, tracks, tmp_path)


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
