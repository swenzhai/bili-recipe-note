import json

import pytest

from bili_recipe_notes import creator_lists as lists


PROFILE = "https://space.bilibili.com/123/video"
FIRST, SECOND, THIRD = "BV1xx411c7mD", "BV13p411d7oQ", "BV1ab411c7mE"


@pytest.fixture
def previous(tmp_path, monkeypatch):
    monkeypatch.setenv("BILI_RECIPE_DATA_DIR", str(tmp_path / "data"))
    folder = tmp_path / "data/creators/123-厨师"
    videos = [{"bvid": k, "title": "原题", "url": f"https://www.bilibili.com/video/{k}"} for k in (SECOND, THIRD)]
    lists.save_creator_list(folder, {"uid": "123", "complete": True, "video_count": 2, "videos": videos})
    return folder


def snapshot(folder):
    return {name: (folder / name).read_bytes() for name in ("creator.json", "video_links.txt")}


def test_checked_increment_preserves_order_and_does_not_duplicate_a_retry(previous, tmp_path):
    original = snapshot(previous)
    checked = lists.CheckedUploads(uploader="新名字", total=3, video_ids=[FIRST, SECOND])
    saved = lists.archive_checked_uploads(tmp_path, PROFILE, checked)
    assert saved["overlap_count"] == 1 and saved["video_count"] == 3
    assert saved["videos"][1:] == json.loads(original["creator.json"])["videos"]
    assert (previous / "video_links.txt.bak").read_bytes() == original["video_links.txt"]
    again = lists.archive_checked_uploads(tmp_path, PROFILE, checked)
    assert again["videos"] == saved["videos"]
    assert (previous / "video_links.txt").read_text().splitlines() == [v["url"] for v in saved["videos"]]


@pytest.mark.parametrize("total,ids", [(3, [FIRST]), (3, [FIRST, THIRD]), (4, [FIRST, SECOND]),
                                        (3, [THIRD, SECOND]), (3, [FIRST, FIRST]), (1, [SECOND]),
                                        (3, ["https://example.org/1", SECOND])])
def test_checked_increment_rejects_mismatch_without_writing(previous, tmp_path, total, ids):
    original = snapshot(previous)
    with pytest.raises(ValueError):
        lists.archive_checked_uploads(tmp_path, PROFILE, lists.CheckedUploads(uploader="厨师", total=total, video_ids=ids))
    assert snapshot(previous) == original


def test_checked_increment_detects_modified_text_list(previous, tmp_path):
    (previous / "video_links.txt").write_text("manual\n")
    original = snapshot(previous)
    with pytest.raises(ValueError, match="旧清单"):
        lists.archive_checked_uploads(tmp_path, PROFILE, lists.CheckedUploads(
            uploader="厨师", total=3, video_ids=[FIRST, SECOND]))
    assert snapshot(previous) == original


def test_checked_increment_rejects_noncanonical_links_in_both_files(previous, tmp_path):
    manifest = json.loads(snapshot(previous)["creator.json"])
    manifest["videos"][0]["url"] += "?tracking=example"
    lists.save_creator_list(previous, manifest)
    original = snapshot(previous)
    with pytest.raises(ValueError, match="旧清单"):
        lists.archive_checked_uploads(tmp_path, PROFILE, lists.CheckedUploads(
            uploader="厨师", total=3, video_ids=[FIRST, SECOND]))
    assert snapshot(previous) == original


@pytest.mark.parametrize("complete", [False, True])
def test_empty_or_partial_crawl_cannot_replace_the_saved_list(previous, complete):
    original = snapshot(previous)
    manifest = json.loads(original["creator.json"])
    manifest.update(complete=complete, videos=[] if complete else manifest["videos"][:1])
    manifest["video_count"] = len(manifest["videos"])
    with pytest.raises(ValueError, match="已保留原清单"):
        lists.save_creator_list(previous, manifest)
    assert snapshot(previous) == original


def test_checked_douyin_profile_keeps_titles_on_subsequent_updates(tmp_path):
    url = "https://www.douyin.com/user/MS4test"
    old = lists.CheckedUploads(uploader="厨师", total=2, video_ids=["2", "1"],
                               titles={"2": "蒸蛋"}, excluded={"1": "预告"})
    lists.archive_checked_uploads(tmp_path, url, old)
    new = lists.CheckedUploads(uploader="厨师新名字", total=3, video_ids=["3", "2", "1"],
                               titles={"3": "凉面"}, excluded={"1": "预告"})
    saved = lists.archive_checked_uploads(tmp_path, url, new)
    assert [row["title"] for row in saved["videos"]] == ["凉面", "蒸蛋"]


def test_creator_list_restores_links_if_manifest_write_fails(previous, tmp_path, monkeypatch):
    original = snapshot(previous)

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(lists, "atomic_write_json", fail)
    with pytest.raises(OSError, match="disk full"):
        lists.archive_checked_uploads(tmp_path, PROFILE, lists.CheckedUploads(
            uploader="厨师", total=3, video_ids=[FIRST, SECOND]))
    assert snapshot(previous) == original


@pytest.mark.parametrize("profile", ["https://www.douyin.com/user/MS4test?token=1",
                                     "https://space.bilibili.com/123/video#extra",
                                     "https://www.douyin.com.evil/user/MS4test"])
def test_checked_profiles_reject_tracking_or_unknown_hosts(profile):
    with pytest.raises(ValueError, match="主页"):
        lists.CheckedUploads(uploader="厨师", total=1, video_ids=["123"]).identify(profile)


DOUYIN = "https://www.douyin.com/user/MS4cook"
SERIES = "https://www.douyin.com/collection/123456/1"


def series_data():
    return {
        "uploader": "家常厨房", "total": 50, "video_ids": ["5", "4", "3"],
        "titles": {"5": "家宴", "4": "蒸鱼", "3": "煲汤"},
        "collection": {"name": "开饭", "url": SERIES, "total": 2, "episodes": ["3", "4"],
                       "chapters": {"3": {"duration": 65, "start": 5}, "5": {"duration": 60, "start": 0}}},
    }


def test_public_player_requires_unique_checked_collection_and_duration(tmp_path, monkeypatch):
    monkeypatch.setenv("BILI_RECIPE_DATA_DIR", str(tmp_path / "data"))
    upload = lists.CheckedUploads(**series_data())
    lists.archive_checked_uploads(tmp_path, DOUYIN, upload)
    video = "https://www.douyin.com/video/"
    assert lists.checked_collection_video(video + "3") == {
        "duration": 65, "uploader": "家常厨房", "uploader_id": "MS4cook"}
    assert lists.checked_collection_video(video + "4") is None  # Missing duration
    assert lists.checked_collection_video(video + "5")["duration"] == 60  # Supplement
    assert lists.checked_collection_video(video + "6") is None
    lists.archive_checked_uploads(tmp_path, DOUYIN + "other", upload)
    assert lists.checked_collection_video(video + "3") is None
    for path in (tmp_path / "data/creators").glob("*/video_links.txt"):
        path.write_text(video + "3\n", encoding="utf8")
    assert lists.checked_collection_video(video + "3") is None


def test_collection_can_grow_and_promote_supplements_without_losing_cues(tmp_path, monkeypatch):
    monkeypatch.setenv("BILI_RECIPE_DATA_DIR", str(tmp_path / "data"))
    data = series_data()
    first = lists.archive_checked_uploads(tmp_path, DOUYIN, lists.CheckedUploads(**data))
    assert first["profile_complete"] is False and first["profile_total"] == 50
    assert first["method"] == "checked_collection" and first["video_count"] == 3
    urls = [row["url"] for row in first["videos"]]
    guide = lists.douyin_guide(first, urls)
    assert [v["episode"] for v in guide["videos"]] == [None, 2, 1]
    assert guide["videos"][0]["chapter"]["start"] == 0
    assert lists.douyin_guide(first, list(reversed(urls))) is None
    assert lists.douyin_guide({**first, "profile_url": "javascript:bad"}, urls) is None
    assert lists.douyin_guide({**first, "collection": {**first["collection"], "url": "https://example.org/"}}, urls) is None
    data.update(titles={"6": "面条"}, video_ids=["6", "5", "4", "3"], total=51)
    data["collection"].update(episodes=["3", "4", "5"], total=3, chapters={"6": {"duration": 30, "start": 7}})
    for _ in range(2):
        saved = lists.archive_checked_uploads(tmp_path, DOUYIN, lists.CheckedUploads(**data))
        guide = lists.douyin_guide(saved, [row["url"] for row in saved["videos"]])
        assert [v["episode"] for v in guide["videos"]] == [None, 3, 2, 1]
        assert guide["videos"][1]["chapter"]["start"] == 0
        assert guide["videos"][1]["title"] == "家宴"
        assert guide["videos"][0]["chapter"]["start"] == 7
        assert (tmp_path / "data/creators/douyin-MS4cook--家常厨房/video_links.txt").read_text().splitlines() == [
            "https://www.douyin.com/video/6", *urls]


@pytest.mark.parametrize("series", [
    {"url": SERIES + "?junk"}, {"url": "https://www.douyin.com.evil/collection/1/1"},
    {"episodes": ["3", "3"]}, {"episodes": ["4", "9"]}, {"episodes": ["3"]},
    {"total": 1}, {"name": " "}, {"chapters": {"7": {"duration": 8, "start": 1}}},
    {"chapters": {"3": {"duration": 5, "start": 5}}}, {"chapters": {"3": {"duration": 9, "start": -1}}},
])
def test_collection_rejects_wrong_scope_and_invalid_timestamps(series):
    data = series_data()
    data["collection"].update(series)
    with pytest.raises(ValueError):
        lists.CheckedUploads(**data).identify(DOUYIN)


def test_collection_cannot_override_another_scope_or_remove_episodes(tmp_path, monkeypatch):
    monkeypatch.setenv("BILI_RECIPE_DATA_DIR", str(tmp_path / "data"))
    data = series_data()
    full = dict(uploader=data["uploader"], total=3, video_ids=data["video_ids"], titles=data["titles"])
    for uid, initial, conflicts in [
        ("MS4test", full, [data]),
        ("MS4cook", data, [
            full, {**data, "collection": {**data["collection"], "episodes": ["4", "3"]}},
            {**data, "collection": {**data["collection"], "url": SERIES.replace("123456", "987")}},
            {**data, "titles": {"4": "蒸鱼", "3": "煲汤"}, "video_ids": ["4", "3"],
             "collection": {**data["collection"], "chapters": {}}},
        ]),
    ]:
        url = f"https://www.douyin.com/user/{uid}"
        folder = tmp_path / "data/creators" / f"douyin-{uid}--家常厨房"
        lists.archive_checked_uploads(tmp_path, url, lists.CheckedUploads(**initial))
        before = snapshot(folder)
        for change in conflicts:
            with pytest.raises(ValueError):
                lists.archive_checked_uploads(tmp_path, url, lists.CheckedUploads(**change))
            assert snapshot(folder) == before
    with pytest.raises(ValueError):
        lists.CheckedUploads(**{**data, "video_ids": [FIRST], "titles": {}}).identify(PROFILE)
    with pytest.raises(ValueError):
        lists.CheckedUploads(**{**data, "excluded": {"5": "排除"}}).identify(DOUYIN)
    with pytest.raises(ValueError):
        lists.archive_checked_uploads(tmp_path, DOUYIN + "more", lists.CheckedUploads(**{**data, "titles": {}}))
    with pytest.raises(ValueError):
        lists.archive_checked_uploads(tmp_path, DOUYIN + "more", lists.CheckedUploads(**{**full, "total": 10}))
