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
