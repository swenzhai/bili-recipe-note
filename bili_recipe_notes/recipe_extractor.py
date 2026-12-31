from __future__ import annotations

import re
from typing import Any, Callable, Iterable
from .recipe_models import (
    TranscriptSegment, RecipeIngredient, RecipeStep, Recipe, RECIPE_CATEGORIES, RECIPE_CUISINES,
    RATING_MIN, RATING_MAX, DIFFICULTY_RATING_LABELS, TIME_RATING_LABELS, CATEGORY_ALIASES,
    CUISINE_ALIASES, PASTRY_KEYWORDS, SOUP_KEYWORDS, DRINK_KEYWORDS, STAPLE_KEYWORDS, SNACK_KEYWORDS,
    WESTERN_KEYWORDS, JAPANESE_KEYWORDS, KOREAN_KEYWORDS, SOUTHEAST_ASIAN_KEYWORDS,
    COMPLEX_TECHNIQUE_KEYWORDS, CHINESE_KEYWORDS, COOKING_METHOD_TAGS, _clean_taxonomy_value,
    _clean_tags, _recipe_taxonomy_text, _infer_cuisine, _infer_category, _coerce_rating, rating_stars,
    _duration_minutes, infer_time_rating, infer_difficulty_rating, normalize_recipe_ratings,
    normalize_recipe_taxonomy,
)
from .recipe_parsing import (
    JSON_FENCE_RE, _parse_llm_json, _normalize_confidence, _normalize_timestamp,
    _normalize_optional_text, _source_dish_metadata, _validated_source_ranges, _inside_one_range,
    _validate_scoped_transcript, _validate_scoped_payload, _validate_scoped_raw_times,
    _normalize_recipe_payload, _resolve_segment_indices,
)
from .recipe_prompt import build_recipe_extraction_prompt, uses_indexed_captions


STEP_KEYWORDS = [
    "先",
    "然后",
    "接着",
    "随后",
    "最后",
    "下锅",
    "焯水",
    "翻炒",
    "腌制",
    "切",
    "剁",
    "炖",
    "煮",
    "蒸",
    "烤",
    "炸",
    "出锅",
]
INGREDIENT_KEYWORDS = {
    "鸡肉": ["鸡肉", "雞肉"],
    "鸡蛋": ["鸡蛋", "雞蛋", "蛋液"],
    "鸭肉": ["鸭肉", "鴨肉"],
    "牛肉": ["牛肉"],
    "羊肉": ["羊肉"],
    "猪肉": ["猪肉", "豬肉", "肉馅", "肉餡"],
    "排骨": ["排骨"],
    "鱼": ["鱼", "魚"],
    "虾": ["虾", "蝦"],
    "龙虾": ["龙虾", "龍蝦", "小青龙", "小青龍"],
    "蟹": ["螃蟹", "蟹"],
    "番茄": ["番茄", "西红柿", "西紅柿"],
    "土豆": ["土豆", "马铃薯", "馬鈴薯"],
    "洋葱": ["洋葱", "洋蔥"],
    "青椒": ["青椒"],
    "豆腐": ["豆腐"],
    "米饭": ["米饭", "米飯"],
    "面条": ["面条", "麵條", "面條"],
}
SEASONING_KEYWORDS = {
    "盐": ["盐", "鹽"],
    "糖": ["糖"],
    "鸡精": ["鸡精", "雞精"],
    "生抽": ["生抽"],
    "老抽": ["老抽"],
    "料酒": ["料酒", "黄酒", "黃酒"],
    "蚝油": ["蚝油", "蠔油"],
    "醋": ["醋"],
    "胡椒粉": ["胡椒粉", "胡椒"],
    "辣椒": ["辣椒"],
    "花椒": ["花椒"],
    "姜": ["姜", "薑"],
    "蒜": ["蒜"],
    "葱": ["葱", "蔥"],
}
TOOL_KEYWORDS = ["锅", "鍋", "炒锅", "炒鍋", "蒸锅", "蒸鍋", "烤箱", "空气炸锅", "空氣炸鍋"]
TRANSCRIPT_CHUNK_CHAR_LIMIT = 30_000
DEFAULT_MAX_RECIPE_STEPS = 10
MIN_RECIPE_STEPS = 4
COMPLETION_KEYWORDS = ("出锅", "装盘", "菜做好", "制作完成")
def _contains_keyword(text: str, keywords: Iterable[str]) -> bool:
    return any(k in text for k in keywords)


def _extract_named_items(
    transcript: list[TranscriptSegment],
    keywords: dict[str, list[str]],
) -> list[RecipeIngredient]:
    results: list[RecipeIngredient] = []
    for canonical, aliases in keywords.items():
        match = next((segment for segment in transcript if _contains_keyword(segment.text, aliases)), None)
        if match:
            results.append(
                RecipeIngredient(
                    name=canonical,
                    amount=None,
                    note="未说明",
                    evidence=match.text.strip(),
                    source_time=match.start,
                    confidence=0.45,
                )
            )
    return results


def extract_recipe_rule_based(
    transcript: list[TranscriptSegment],
    metadata: dict,
    max_steps: int = DEFAULT_MAX_RECIPE_STEPS,
) -> Recipe:
    scope = _validated_source_ranges(metadata.get("source_time_ranges"))
    if scope is not None:
        _validate_scoped_transcript(transcript, scope)
    ingredients = _extract_named_items(transcript, INGREDIENT_KEYWORDS)
    seasonings = _extract_named_items(transcript, SEASONING_KEYWORDS)
    tools_set = {k for k in TOOL_KEYWORDS if any(k in s.text for s in transcript)}

    steps: list[RecipeStep] = []
    for seg in transcript:
        text = seg.text.strip()
        if not text:
            continue
        if _contains_keyword(text, STEP_KEYWORDS) or metadata.get("transcript_source") == "ocr":
            idx = len(steps) + 1
            steps.append(
                RecipeStep(
                    title=f"步骤{idx}",
                    start_time=seg.start,
                    end_time=seg.end,
                    action=text,
                    evidence=text,
                    confidence=0.4,
                )
            )
        elif steps and (scope is None or _inside_one_range(steps[-1].start_time, seg.end, scope)):
            steps[-1].action = f"{steps[-1].action} {seg.text.strip()}".strip()
            steps[-1].end_time = seg.end
        elif scope is not None:
            steps.append(RecipeStep(title=f"步骤{len(steps) + 1}", start_time=seg.start, end_time=seg.end,
                                    action=text, evidence=text, confidence=0.2))

    if not steps and transcript:
        meaningful = [segment for segment in transcript if segment.text.strip()]
        if meaningful:
            combined = " ".join(segment.text.strip() for segment in meaningful)
            steps.append(
                RecipeStep(
                    title="待人工拆分",
                    start_time=meaningful[0].start,
                    end_time=meaningful[-1].end,
                    action=combined,
                    evidence=combined[:300],
                    confidence=0.2,
                )
            )

    recipe = Recipe(
        title=metadata.get("target_dish_title") or metadata.get("recipe_title") or metadata.get("video_title") or "未命名菜谱",
        source_url=metadata.get("source_url", ""),
        video_title=metadata.get("video_title"),
        uploader=metadata.get("uploader"),
        **_source_dish_metadata(metadata),
        ingredients=ingredients,
        seasonings=seasonings,
        tools=sorted(tools_set),
        steps=steps,
        summary_tips=["用量可能未在视频中明确说明，建议边看边记。"],
        uncertain_points=[
            *([] if ingredients else ["未能稳定识别食材，请手动补充"]),
            *([] if seasonings else ["未能稳定识别调料，请手动补充"]),
        ],
        extraction_method="rule",
    )
    return condense_recipe_steps(normalize_recipe_taxonomy(recipe), max_steps=max_steps)


def _trim_after_completion(steps: list[RecipeStep]) -> list[RecipeStep]:
    """Remove explicit tasting chatter, preserving cooking after an intermediate plating.

    A first removal from the pan can precede cooling, a second frying, or sauce
    preparation. Completion words therefore never establish a cutoff time.
    """
    chat_words = ("试吃", "尝一口", "尝一下", "尝尝", "口感", "点赞", "关注", "下期", "聊天", "太香", "好吃", "谢谢", "订阅")
    cooking_words = ("放入", "倒入", "加入", "下锅", "炒", "煮", "蒸", "煎", "炸", "烤", "焖", "炖", "浇", "拌", "切", "腌", "调味", "晾凉", "放凉", "装盘", "出锅", "关火")

    def is_chat(text: str) -> bool:
        return any(word in text for word in chat_words) and not any(word in text for word in cooking_words)

    retained: list[RecipeStep] = []
    completion_seen = False
    for step in steps:
        action = step.action or ""
        completed = any(keyword in action for keyword in COMPLETION_KEYWORDS)
        if completion_seen and is_chat(action):
            continue
        if completed:
            # Remove only unmistakable trailing chatter, never a cooking clause.
            clauses = re.split(r"[，,。；;！？!?\n]", action)
            while clauses and (not clauses[-1].strip() or is_chat(clauses[-1])):
                clauses.pop()
            if clauses:
                step.action = "，".join(clauses).strip(" ，。；")
        retained.append(step)
        completion_seen = completion_seen or completed
    return retained


def _merge_step_group(group: list[RecipeStep], index: int) -> RecipeStep:
    first, last = group[0], group[-1]
    actions = list(dict.fromkeys(step.action.strip() for step in group if step.action.strip()))
    evidence = "；".join(
        dict.fromkeys(step.evidence.strip() for step in group if step.evidence and step.evidence.strip())
    )
    confidences = [step.confidence for step in group if step.confidence is not None]
    titles = [step.title.strip() for step in group if step.title.strip() and not re.fullmatch(r"步骤\s*\d+", step.title)]
    return RecipeStep(
        title=titles[0] if titles else f"关键阶段 {index}",
        start_time=first.start_time,
        end_time=last.end_time,
        action="；".join(actions),
        heat=" / ".join(dict.fromkeys(step.heat for step in group if step.heat)) or None,
        duration=" / ".join(dict.fromkeys(step.duration for step in group if step.duration)) or None,
        tips="；".join(dict.fromkeys(step.tips for step in group if step.tips)) or None,
        evidence=evidence or None,
        confidence=min(confidences) if confidences else None,
    )


def condense_recipe_steps(recipe: Recipe, max_steps: int = DEFAULT_MAX_RECIPE_STEPS) -> Recipe:
    """Make recipe steps suitable for retrieval instead of mirroring subtitle fragments."""

    max_steps = max(MIN_RECIPE_STEPS, min(12, int(max_steps)))
    steps = _trim_after_completion(list(recipe.steps))
    if len(steps) <= max_steps:
        recipe.steps = steps
        return recipe

    if recipe.source_time_ranges is not None:
        # A combined step may not span another dish's intervening footage.
        groups = [[step for step in steps if _inside_one_range(step.start_time, step.end_time or step.start_time, [span])]
                  for span in recipe.source_time_ranges]
        groups = [group for group in groups if group]
        if sum(map(len, groups)) != len(steps):
            raise ValueError("菜谱步骤越过所属菜品的字幕时间范围")
        while len(groups) < max_steps and any(len(group) > 1 for group in groups):
            index = max(range(len(groups)), key=lambda item: len(groups[item]))
            group = groups[index]
            midpoint = len(group) // 2
            groups[index:index + 1] = [group[:midpoint], group[midpoint:]]
        recipe.steps = [_merge_step_group(group, index + 1) if len(group) > 1 else group[0]
                        for index, group in enumerate(groups)]
        return recipe

    condensed: list[RecipeStep] = []
    total = len(steps)
    for group_index in range(max_steps):
        start = round(group_index * total / max_steps)
        end = round((group_index + 1) * total / max_steps)
        group = steps[start:end]
        if group:
            condensed.append(_merge_step_group(group, len(condensed) + 1))
    recipe.steps = condensed
    return recipe


def _chunk_transcript(
    transcript: list[TranscriptSegment],
    char_limit: int | None = None,
) -> list[list[TranscriptSegment]]:
    char_limit = char_limit or TRANSCRIPT_CHUNK_CHAR_LIMIT
    chunks: list[list[TranscriptSegment]] = []
    current: list[TranscriptSegment] = []
    current_size = 0
    for segment in transcript:
        if not segment.text.strip():
            continue
        segment_size = len(segment.text) + 32
        if current and current_size + segment_size > char_limit:
            chunks.append(current)
            current = []
            current_size = 0
        current.append(segment)
        current_size += segment_size
    if current:
        chunks.append(current)
    return chunks


def _merge_recipe_payloads(payloads: list[dict[str, Any]], metadata: dict) -> dict[str, Any]:
    if not payloads:
        raise ValueError("No structured recipe payloads to merge")
    merged = _normalize_recipe_payload(payloads[0], metadata)
    for raw in payloads[1:]:
        incoming = _normalize_recipe_payload(raw, metadata)
        for key in ("servings", "total_time", "difficulty", "difficulty_rating", "time_rating"):
            if merged.get(key) in {None, ""} and incoming.get(key) not in {None, ""}:
                merged[key] = incoming[key]
        for key in ("category", "cuisine"):
            if merged.get(key) in {None, "", "未分类", "其他"} and incoming.get(key) not in {
                None,
                "",
                "未分类",
                "其他",
            }:
                merged[key] = incoming[key]
        for key in ("ingredients", "seasonings"):
            existing_by_name = {str(item.get("name") or "").strip(): item for item in merged[key]}
            for item in incoming[key]:
                name = str(item.get("name") or "").strip()
                old = existing_by_name.get(name)
                if old is None:
                    merged[key].append(item)
                    existing_by_name[name] = item
                    continue
                for field in ("amount", "note", "evidence", "source_time"):
                    if not old.get(field) and item.get(field):
                        old[field] = item[field]
                old_confidence = old.get("confidence")
                new_confidence = item.get("confidence")
                if isinstance(new_confidence, (int, float)) and (
                    not isinstance(old_confidence, (int, float)) or new_confidence > old_confidence
                ):
                    old["confidence"] = new_confidence
        for key in ("tools", "prep_items", "shopping_list", "summary_tips", "uncertain_points"):
            merged[key] = list(dict.fromkeys([*merged[key], *incoming[key]]))
        merged["tags"] = _clean_tags([*merged["tags"], *incoming["tags"]])
        merged["steps"].extend(incoming["steps"])

    seen_steps: set[tuple[int, str]] = set()
    unique_steps: list[dict[str, Any]] = []
    for step in sorted(merged["steps"], key=lambda item: item["start_time"]):
        key = (round(float(step["start_time"])), re.sub(r"\s+", "", step["action"])[:80])
        if key in seen_steps:
            continue
        seen_steps.add(key)
        unique_steps.append(step)
    merged["steps"] = unique_steps
    return merged


def extract_recipe_with_llm(
    transcript: list[TranscriptSegment],
    metadata: dict,
    *,
    provider: str = "opencode",
    openai_model: str = "gpt-5.5",
    local_llm_command: str | None = None,
    codex_model: str | None = None,
    codex_profile: str | None = None,
    cli_extra_instructions: str | None = None,
    max_steps: int = DEFAULT_MAX_RECIPE_STEPS,
    completion: Callable[[str], str | None] | None = None,
    target_dish_title: str | None = None,
    source_time_ranges: list[dict] | None = None,
) -> Recipe:
    if not any(segment.text.strip() for segment in transcript):
        raise ValueError("Cannot extract a recipe from an empty transcript")
    metadata = dict(metadata)
    if target_dish_title is not None:
        metadata["target_dish_title"] = target_dish_title
    if source_time_ranges is not None:
        metadata["source_time_ranges"] = source_time_ranges
    scope = _validated_source_ranges(metadata.get("source_time_ranges"))
    if scope is not None:
        metadata["source_time_ranges"] = scope
        _validate_scoped_transcript(transcript, scope)

    if completion is None:
        from .llm import complete_markdown_prompt, get_last_llm_error

        def _complete(prompt: str) -> str | None:
            return complete_markdown_prompt(
                prompt,
                provider=provider,
                openai_model=openai_model,
                local_llm_command=local_llm_command,
                codex_model=codex_model,
                codex_profile=codex_profile,
                cli_extra_instructions=cli_extra_instructions,
            )
    else:
        _complete = completion

    payloads: list[dict[str, Any]] = []
    for chunk in _chunk_transcript(transcript):
        raw = _complete(build_recipe_extraction_prompt(chunk, metadata))
        if not raw:
            detail = get_last_llm_error() if completion is None else None
            raise RuntimeError(detail or f"{provider} returned no structured recipe")
        parsed = _parse_llm_json(raw)
        if scope is not None:
            if uses_indexed_captions(metadata):
                _resolve_segment_indices(parsed, chunk)
            _validate_scoped_raw_times(parsed)
            _validate_scoped_payload(_normalize_recipe_payload(parsed, metadata), chunk, scope)
        payloads.append(parsed)

    payload = _merge_recipe_payloads(payloads, metadata)
    if not payload["steps"]:
        raise ValueError("LLM recipe extraction returned no usable cooking steps")
    recipe = Recipe.model_validate(payload) if hasattr(Recipe, "model_validate") else Recipe(**payload)
    return condense_recipe_steps(normalize_recipe_taxonomy(recipe), max_steps=max_steps)
