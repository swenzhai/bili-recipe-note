from __future__ import annotations

import re
from typing import Any

try:
    from pydantic import BaseModel, Field
except Exception:  # pragma: no cover
    def Field(*, default_factory):  # type: ignore[no-untyped-def]
        return default_factory()

    class BaseModel:  # type: ignore[override]
        def __init__(self, **data: Any):
            for k, v in data.items():
                setattr(self, k, v)

        def model_dump(self) -> dict[str, Any]:
            return self.__dict__

        def model_dump_json(self, indent: int | None = None) -> str:
            import json

            return json.dumps(self.model_dump(), ensure_ascii=False, indent=indent)


class TranscriptSegment(BaseModel):
    start: float
    end: float
    text: str


class RecipeIngredient(BaseModel):
    name: str
    amount: str | None = None
    note: str | None = None
    evidence: str | None = None
    source_time: float | None = None
    confidence: float | None = None


class RecipeStep(BaseModel):
    title: str
    start_time: float
    end_time: float | None = None
    action: str
    heat: str | None = None
    duration: str | None = None
    tips: str | None = None
    screenshot_path: str | None = None
    screenshot_time: float | None = None
    screenshot_status: str | None = None
    screenshot_score: float | None = None
    evidence: str | None = None
    confidence: float | None = None


class Recipe(BaseModel):
    title: str
    source_url: str
    video_title: str | None = None
    uploader: str | None = None
    creator_name: str | None = None
    dish_id: str = ""
    source_time_ranges: list[dict] | None = None
    source_segment_ranges: list[dict] | None = None
    dish_index: int | None = None
    dish_count: int | None = None
    cover_image_path: str | None = None
    cover_image_time: float | None = None
    cover_image_status: str | None = None
    cover_image_score: float | None = None
    cover_source_kind: str | None = None
    cover_source_label: str | None = None
    cover_source_url: str | None = None
    cover_source_step_index: int | None = None
    cover_original_size: dict[str, int] | None = None
    cover_crop_box: dict[str, int] | None = None
    cover_selected_at: str | None = None
    category: str = "未分类"
    cuisine: str = "未分类"
    tags: list[str] = Field(default_factory=list)
    servings: str | None = None
    total_time: str | None = None
    difficulty: str | None = None
    taste_rating: int | None = None
    difficulty_rating: int | None = None
    time_rating: int | None = None
    ingredients: list[RecipeIngredient]
    seasonings: list[RecipeIngredient]
    tools: list[str]
    prep_items: list[str] = Field(default_factory=list)
    shopping_list: list[str] = Field(default_factory=list)
    steps: list[RecipeStep]
    summary_tips: list[str]
    uncertain_points: list[str]
    extraction_method: str = "rule"
    review_status: str = "draft"


RECIPE_CATEGORIES = ("中餐", "汤羹", "西餐", "糕点", "主食", "小吃", "饮品", "其他")
RECIPE_CUISINES = ("中式", "西式", "日式", "韩式", "东南亚", "其他")
RATING_MIN = 1
RATING_MAX = 5
DIFFICULTY_RATING_LABELS = {
    1: "很简单",
    2: "较简单",
    3: "中等",
    4: "较难",
    5: "很难",
}
TIME_RATING_LABELS = {
    1: "很快",
    2: "较快",
    3: "中等",
    4: "较久",
    5: "很久",
}
CATEGORY_ALIASES = {
    "中式": "中餐",
    "中式菜": "中餐",
    "家常菜": "中餐",
    "汤": "汤羹",
    "汤品": "汤羹",
    "炖汤": "汤羹",
    "西式": "西餐",
    "西式菜": "西餐",
    "烘焙": "糕点",
    "甜点": "糕点",
    "甜品": "糕点",
    "面点": "糕点",
    "点心": "小吃",
    "饮料": "饮品",
}
CUISINE_ALIASES = {
    "中国菜": "中式",
    "中国": "中式",
    "中华": "中式",
    "中餐": "中式",
    "欧美": "西式",
    "西餐": "西式",
    "法式": "西式",
    "意式": "西式",
    "美式": "西式",
    "日本": "日式",
    "日韩": "日式",
    "韩国": "韩式",
    "韩餐": "韩式",
    "东南亚菜": "东南亚",
}
PASTRY_KEYWORDS = ("蛋糕", "糕点", "面包", "吐司", "曲奇", "饼干", "泡芙", "可颂", "马卡龙", "挞", "布丁")
SOUP_KEYWORDS = ("汤", "羹", "浓汤", "高汤", "煲汤")
DRINK_KEYWORDS = ("饮品", "饮料", "奶茶", "果汁", "咖啡", "茶饮", "冰沙")
STAPLE_KEYWORDS = ("炒饭", "焖饭", "盖饭", "拌面", "汤面", "面条", "水饺", "饺子", "馄饨")
SNACK_KEYWORDS = ("小吃", "煎饼", "肉夹馍", "串串", "炸串", "春卷")
WESTERN_KEYWORDS = ("西餐", "牛排", "意面", "意大利面", "披萨", "焗饭", "沙拉", "汉堡", "法式", "意式")
JAPANESE_KEYWORDS = ("日式", "寿司", "味噌", "照烧", "天妇罗", "拉面")
KOREAN_KEYWORDS = ("韩式", "韩国", "泡菜", "部队锅", "石锅拌饭")
SOUTHEAST_ASIAN_KEYWORDS = ("泰式", "越南", "冬阴功", "叻沙", "东南亚")
COMPLEX_TECHNIQUE_KEYWORDS = (
    "去骨",
    "拆骨",
    "熬糖",
    "打发",
    "发酵",
    "醒发",
    "裱花",
    "油炸",
    "复炸",
    "低温",
    "整形",
    "包裹",
    "挂糊",
    "上浆",
    "调胶",
    "两次",
    "反复",
)
CHINESE_KEYWORDS = (
    "中餐",
    "家常",
    "炒",
    "蒸",
    "炖",
    "焖",
    "红烧",
    "爆炒",
    "生抽",
    "老抽",
    "料酒",
    "花椒",
)
COOKING_METHOD_TAGS = ("红烧", "清蒸", "爆炒", "凉拌", "烘焙", "煎", "炒", "炸", "蒸", "炖", "焖", "烤", "煮", "腌")


def _clean_taxonomy_value(value: Any, *, max_length: int = 24) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value.strip().lstrip("#")).strip(" ,，;；")[:max_length]


def _clean_tags(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    tags: list[str] = []
    seen: set[str] = set()
    for value in values:
        tag = _clean_taxonomy_value(value)
        key = tag.casefold()
        if not tag or key in seen:
            continue
        seen.add(key)
        tags.append(tag)
        if len(tags) >= 12:
            break
    return tags


def _recipe_taxonomy_text(recipe: Recipe) -> str:
    parts = [recipe.title, recipe.video_title or ""]
    parts.extend(item.name for item in recipe.ingredients)
    parts.extend(item.name for item in recipe.seasonings)
    for step in recipe.steps:
        parts.extend((step.title, step.action, step.heat or "", step.tips or ""))
    return " ".join(parts)


def _infer_cuisine(text: str, category: str) -> str:
    if any(keyword in text for keyword in JAPANESE_KEYWORDS):
        return "日式"
    if any(keyword in text for keyword in KOREAN_KEYWORDS):
        return "韩式"
    if any(keyword in text for keyword in SOUTHEAST_ASIAN_KEYWORDS):
        return "东南亚"
    if category == "西餐" or any(keyword in text for keyword in WESTERN_KEYWORDS):
        return "西式"
    if any(keyword in text for keyword in CHINESE_KEYWORDS):
        return "中式"
    return "其他"


def _infer_category(text: str, cuisine: str) -> str:
    if any(keyword in text for keyword in PASTRY_KEYWORDS):
        return "糕点"
    if any(keyword in text for keyword in SOUP_KEYWORDS):
        return "汤羹"
    if any(keyword in text for keyword in DRINK_KEYWORDS):
        return "饮品"
    if any(keyword in text for keyword in STAPLE_KEYWORDS):
        return "主食"
    if any(keyword in text for keyword in SNACK_KEYWORDS):
        return "小吃"
    if cuisine == "西式" or any(keyword in text for keyword in WESTERN_KEYWORDS):
        return "西餐"
    if cuisine == "中式" or any(keyword in text for keyword in CHINESE_KEYWORDS):
        return "中餐"
    return "其他"


def _coerce_rating(value: Any) -> int | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    rounded = int(numeric)
    if numeric != rounded or not RATING_MIN <= rounded <= RATING_MAX:
        return None
    return rounded


def rating_stars(value: Any) -> str:
    """Render a portable five-star label for Markdown and UI previews."""

    rating = _coerce_rating(value)
    if rating is None:
        return "未评分"
    return f"{'★' * rating}{'☆' * (RATING_MAX - rating)}（{rating}/5）"


def _duration_minutes(value: Any) -> float | None:
    text = str(value or "").strip().lower()
    if not text:
        return None
    hours = [
        float(match)
        for match in re.findall(r"(\d+(?:\.\d+)?)\s*(?:小时|小時|hours?|hrs?|h)", text)
    ]
    minutes = [
        float(match)
        for match in re.findall(r"(\d+(?:\.\d+)?)\s*(?:分钟|分鐘|分|min(?:ute)?s?)", text)
    ]
    seconds = [
        float(match)
        for match in re.findall(r"(\d+(?:\.\d+)?)\s*(?:秒|sec(?:ond)?s?)", text)
    ]
    if hours or minutes or seconds:
        return sum(hours) * 60 + sum(minutes) + sum(seconds) / 60
    if re.fullmatch(r"\d{1,2}:\d{2}", text):
        hour_or_minute, minute_or_second = (int(part) for part in text.split(":"))
        # A recipe total such as 01:30 is normally one hour thirty minutes.
        return hour_or_minute * 60 + minute_or_second
    return None


def infer_time_rating(recipe: Recipe) -> int:
    minutes = _duration_minutes(recipe.total_time)
    if minutes is None:
        step_minutes = [
            parsed
            for parsed in (_duration_minutes(step.duration) for step in recipe.steps)
            if parsed is not None
        ]
        minutes = sum(step_minutes) if step_minutes else None
    if minutes is None:
        step_count = len(recipe.steps)
        return 1 if step_count <= 3 else 2 if step_count <= 5 else 3 if step_count <= 8 else 4 if step_count <= 12 else 5
    if minutes <= 15:
        return 1
    if minutes <= 30:
        return 2
    if minutes <= 60:
        return 3
    if minutes <= 120:
        return 4
    return 5


def infer_difficulty_rating(recipe: Recipe) -> int:
    difficulty = str(recipe.difficulty or "").strip().lower()
    explicit_labels = (
        (5, ("很难", "困难", "专业", "复杂", "hard", "expert")),
        (4, ("较难", "偏难", "进阶")),
        (3, ("中等", "适中", "medium", "moderate")),
        (2, ("较简单", "较易", "家常")),
        (1, ("很简单", "简单", "容易", "easy", "beginner")),
    )
    for rating, labels in explicit_labels:
        if any(label in difficulty for label in labels):
            return rating

    step_count = len(recipe.steps)
    rating = 1 if step_count <= 3 else 2 if step_count <= 5 else 3 if step_count <= 8 else 4 if step_count <= 12 else 5
    text = _recipe_taxonomy_text(recipe)
    technique_count = sum(1 for keyword in COMPLEX_TECHNIQUE_KEYWORDS if keyword in text)
    if technique_count >= 2:
        rating += 1
    if technique_count >= 5:
        rating += 1
    return min(RATING_MAX, max(RATING_MIN, rating))


def normalize_recipe_ratings(recipe: Recipe) -> Recipe:
    """Keep manual ratings and conservatively infer missing effort ratings."""

    recipe.taste_rating = _coerce_rating(recipe.taste_rating)
    recipe.difficulty_rating = _coerce_rating(recipe.difficulty_rating) or infer_difficulty_rating(recipe)
    recipe.time_rating = _coerce_rating(recipe.time_rating) or infer_time_rating(recipe)
    return recipe


def normalize_recipe_taxonomy(recipe: Recipe) -> Recipe:
    """Normalize user/LLM labels and infer conservative defaults for search and archiving."""

    text = _recipe_taxonomy_text(recipe)
    raw_category = _clean_taxonomy_value(recipe.category)
    category = CATEGORY_ALIASES.get(raw_category, raw_category)
    raw_cuisine = _clean_taxonomy_value(recipe.cuisine)
    cuisine = CUISINE_ALIASES.get(raw_cuisine, raw_cuisine)

    if not cuisine or cuisine == "未分类":
        cuisine = _infer_cuisine(text, category)
    if not category or category == "未分类":
        category = _infer_category(text, cuisine)

    # Preserve deliberate custom labels while keeping generated aliases stable.
    recipe.category = category or "其他"
    recipe.cuisine = cuisine or "其他"

    tags = _clean_tags(recipe.tags)
    candidates = [item.name for item in recipe.ingredients[:6]]
    candidates.extend(method for method in COOKING_METHOD_TAGS if method in text)
    recipe.tags = _clean_tags([*tags, *candidates])
    return normalize_recipe_ratings(recipe)
