from __future__ import annotations

import json
import mimetypes
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, urlparse

from . import catalog, index_checkpoint, index_queue, link_only, sync_identity
from .video_sources import platform_identity
from .cover_policy import has_manually_approved_cover
from .file_cache import file_fingerprint, file_sha256, read_json_cached
from .review_policy import get_review_state, kitchen_removal, resolve_recipe_visibility, resolve_record_visibility
from .output_layout import iter_output_folders, load_dish_plan, source_output_folder
from .storage import FileLockTimeout, atomic_write_json, database_index_lock
from .sync_assets import reconcile_assets
from .sync_common import (
    SCHEMA_VERSION, SYNC_META_FILE_NAME, RECIPE_NAMESPACE, ValidationError, utc_now, _canonical_json,
    normalize_source_url,
)


_UNCHECKED = object()


def _read_object(path: Path) -> dict[str, Any]:
    try:
        value = read_json_cached(path)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _sha256_file(path: Path) -> str:
    return file_sha256(path)


def _recipe_card(recipe_id: str, payload: dict, review: dict | None) -> dict:
    from .ai_cover_review import review_for_payload
    from .ai_cooking_review import review_for_payload as cooking_review_for_payload

    checked = review_for_payload((review or {}).get('ai_review'), payload)
    cooking = cooking_review_for_payload(review, payload)
    summary = {key: review[key] for key in ("manual_completed", "needs_confirmation")} if review else None
    # Leave old zero-correction cards byte-identical. Evidence stays in the private review.
    if review and review.get("ai_corrected_count"):
        summary["ai_corrected_count"] = review["ai_corrected_count"]
    removal = kitchen_removal((review or {}).get("record"))
    cover = payload.get("cover_image_sha256")
    if not cover and payload.get("cover_image_status") not in {"no_suitable", "unavailable"}:
        cover = next((
            step["image_sha256"] for step in reversed(payload.get("steps") or [])
            if isinstance(step, dict) and step.get("image_sha256")
        ), None)
    return {
        "title": str(payload.get("title") or recipe_id), "category": str(payload.get("category") or ""),
        "creator_name": str(payload.get("creator_name") or payload.get("uploader") or ""),
        "payload": {key: payload[key] for key in ("tags", "cuisine", "cover_image_status") if key in payload},
        "ingredients": str(payload.get("ingredients", [])),
        "cover_version": cover, "cover_image_path": payload.get("cover_image_path") if not payload.get("cover_image_sha256") else None,
        "review_state": summary,
        **({"kitchen_removal": removal} if removal else {}),
        **{k: payload[k] for k in ("taste_rating", "kitchen_edition", "kitchen_conflicts") if payload.get(k)},
        **(catalog.review_attention(review, payload if payload.get('reading_suggestion') else None) if review else {}),
        **({'cover_verdict': checked['verdict']} if checked else {}),
        **({'cooking_review': cooking} if cooking else {}),
    }


def _index_recipe_cards(connection, latest, chosen, retained_ids, scope='', rebuild=False):
    previous = {row["id"]: row for row in connection.execute("SELECT id,output_folder,hidden,card_json,score,source_hash FROM admin_recipe_cards" + scope)}
    changes = []
    for recipe_id, candidate in latest.items():
        if recipe_id in retained_ids:
            continue
        card = _canonical_json(_recipe_card(recipe_id, candidate.payload, candidate.review_state))
        folder = str(candidate.folder)
        hidden = recipe_id not in chosen
        old = previous.get(recipe_id)
        if rebuild or not old or tuple(old)[1:] != (folder, hidden, card, candidate.score, candidate.content_hash):
            changes.append((recipe_id, folder, hidden, card, candidate.payload, candidate.score, candidate.content_hash))
    for recipe_id in retained_ids:
        row = connection.execute("SELECT * FROM recipes WHERE id=?", (recipe_id,)).fetchone()
        if row is None:
            continue
        hidden = row["deleted_at"] is not None
        old = previous.get(recipe_id)
        if old is None:
            review = get_review_state(row["output_folder"])
            card = _recipe_card(recipe_id, json.loads(row["payload_json"]), review)
            changes.append((recipe_id, row["output_folder"], hidden, _canonical_json(card), json.loads(row['payload_json']), 0, ''))
        elif old["hidden"] != hidden:
            connection.execute('UPDATE admin_recipe_cards SET hidden=? WHERE id=?', (hidden, recipe_id))
    use_fts = catalog.has_search(connection)
    for change in changes:
        catalog.update_card(connection, *change, use_fts)
    removed = previous.keys() - latest.keys() - retained_ids
    if use_fts:
        connection.executemany('DELETE FROM recipe_search WHERE rowid=(SELECT search_id FROM recipe_search_keys WHERE recipe_id=?)',
                               ((recipe_id,) for recipe_id in removed))
    connection.executemany(
        "DELETE FROM admin_recipe_cards WHERE id=?",
        ((recipe_id,) for recipe_id in removed),
    )


class RecipeIndex:
    def _source_identity(self, recipe: dict[str, Any], job: dict[str, Any]) -> str | None:
        identity = self._video_identity(recipe, job)
        identities = [value for value in (recipe.get("dish_id"), job.get("dish_id")) if value is not None]
        if any(not isinstance(value, str) for value in identities):
            raise ValueError("菜品标识必须是字符串")
        identities = [value.strip() for value in identities if value.strip()]
        if len(set(identities)) > 1:
            raise ValueError("菜谱与任务的菜品标识不一致")
        dish_id = next(iter(identities), None)
        if dish_id and identity:
            return f"{identity}:dish:{dish_id.strip()}"
        return identity

    def _video_identity(self, recipe: dict[str, Any], job: dict[str, Any]) -> str | None:
        # Keep the persisted namespace for transfers and duplicate archives.
        # sync_identity separates distinct pages and case-sensitive BV codes.
        bvid = str(job.get("bvid") or "").strip().lower()
        cid = str(job.get("cid") or "").strip()
        part_id = str(job.get("part_id") or "").strip()
        part_label = str(job.get("part_label") or "").strip().lower()
        source_url = str(recipe.get("source_url") or job.get("source_url") or "").strip()
        # Parse inside the per-folder error boundary even when the video ID is known.
        parsed = urlparse(source_url)
        identity = platform_identity(job, source_url)
        if identity:
            return identity
        if bvid and cid:
            return f"bilibili:{bvid}:cid:{cid}"
        if bvid and part_id:
            label = part_label if part_label in {"p", "cid"} else "p"
            return f"bilibili:{bvid}:{label}:{part_id}"
        if bvid:
            page = (parse_qs(parsed.query).get("p") or [None])[0]
            return f"bilibili:{bvid}:p:{page}" if page else f"bilibili:{bvid}"
        if source_url:
            return f"url:{parsed._replace(fragment='').geturl().rstrip('/')}"
        return None

    def _recipe_id(self, folder: Path, recipe: dict[str, Any], job: dict[str, Any]) -> str:
        metadata_path = folder / SYNC_META_FILE_NAME
        metadata = _read_object(metadata_path)
        existing = str(metadata.get("recipe_id") or "").strip()
        identity = self._source_identity(recipe, job)
        if source_output_folder(folder) != folder and not (recipe.get("dish_id") or job.get("dish_id")):
            raise ValueError("子菜谱缺少稳定菜品标识，保留已有菜单并等待修复")
        if existing and source_output_folder(folder) != folder and metadata.get("source_identity") != identity:
            raise ValueError("子菜谱同步标识与来源不匹配，保留已有菜单并等待修复")
        try:
            if existing:
                return str(uuid.UUID(existing))
        except ValueError:
            pass
        recipe_id = str(uuid.uuid5(RECIPE_NAMESPACE, identity)) if identity else str(uuid.uuid4())
        atomic_write_json(
            metadata_path,
            {
                "schema_version": SCHEMA_VERSION,
                "recipe_id": recipe_id,
                "source_identity": identity or "persisted-random",
            },
        )
        return recipe_id

    def _assets_for_recipe(self, folder: Path, payload: dict[str, Any], recipe_id: str, *,
                           automatic=_UNCHECKED, extra_images=()) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        root = folder.resolve()
        payload.pop("cover_image_sha256", None)
        cover_raw = (
            str(payload.get("cover_image_path") or "").strip()
            if has_manually_approved_cover(payload)
            else ""
        )
        from .cover_policy import automatic_cover
        if has_manually_approved_cover(payload):
            automatic = None
        elif automatic is _UNCHECKED:
            automatic = automatic_cover(folder, self.out_dir)
        if automatic:
            cover_raw = automatic['image_path']
            generated = automatic.get('source_type') == 'generated'
            payload['cover_source_kind'] = 'ai_generated' if generated else 'video_frame'
            payload['cover_source_label'] = 'AI 生成示意图（非实拍）' if generated else 'AI 选取的成品图'
            payload['cover_image_time'] = automatic.get('timestamp')
        if cover_raw and "://" not in cover_raw:
            cover_path = (folder / cover_raw).resolve()
            try:
                cover_path.relative_to(self.out_dir / ".frame-selection" if automatic else root)
            except ValueError:
                cover_path = Path()
            if cover_path.is_file():
                digest = _sha256_file(cover_path)
                payload["cover_image_sha256"] = digest
                found.append(
                    {
                        "sha256": digest,
                        "recipe_id": recipe_id,
                        "kind": "recipe_cover",
                        "mime_type": mimetypes.guess_type(cover_path.name)[0] or "application/octet-stream",
                        "byte_size": cover_path.stat().st_size,
                        "_path": str(cover_path),
                    }
                )

        def add_image(index, path):
            path = path.resolve()
            if not path.is_relative_to(root) or not path.is_file():
                return None
            digest = _sha256_file(path)
            found.append(
                {
                    "sha256": digest,
                    "recipe_id": recipe_id,
                    "kind": "recipe_image",
                    "mime_type": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                    "byte_size": path.stat().st_size,
                    "step_index": index,
                    "_path": str(path),
                }
            )
            return digest

        for index, step in enumerate(payload.get("steps") or []):
            if not isinstance(step, dict):
                continue
            step.pop("image_sha256", None)
            raw = str(step.get("screenshot_path") or "").strip()
            if raw and "://" not in raw:
                digest = add_image(index, folder / raw)
                if digest:
                    step["image_sha256"] = digest
        for index, path in extra_images:
            add_image(index, path)
        return found


    @contextmanager
    def index_lock(self, *, blocking=True):
        if not self._index_lock.acquire(blocking=blocking):
            raise FileLockTimeout("数据库索引仍在使用中，请稍后重试")
        try:
            lock = (database_index_lock(self.database_path) if blocking
                    else database_index_lock(self.database_path, timeout=0))
            with lock:
                yield
        finally:
            self._index_lock.release()

    def scheduled_index(self, now) -> dict[str, Any]:
        """Check a new process or maintenance day against the last committed full scan."""
        with self._connect() as connection:
            current = index_checkpoint.current(connection, self.out_dir, now)
        if not current:
            return self.index_recipes()
        return self.index_recipes(pending_only=True, check_external=now)

    def index_recipes(self, *, pending_only=False, priority_folder=None, check_external=None,
                      wait_for_lock=True) -> dict[str, Any]:
        if pending_only and check_external is None:
            # An idle poll must not wait behind another process's full scan.
            # Re-read the actual tokens under the lock when there is work.
            with self._connect() as connection:
                if not connection.execute('SELECT 1 FROM index_queue LIMIT 1').fetchone():
                    return {'idle': True, 'errors': []}
        with self.index_lock(blocking=wait_for_lock):
            changes = None
            with self._connect() as connection:
                query = 'SELECT folder,token FROM index_queue ORDER BY (folder IS ?) DESC,rowid'
                limit = 100 if pending_only and check_external is None else -1
                pending = dict(connection.execute(query + ' LIMIT ?', (priority_folder, limit)))
                if check_external is not None:
                    if '*' not in pending and index_checkpoint.current(connection, self.out_dir, check_external):
                        changes = index_checkpoint.changes(connection, self.out_dir)
                    pending_only = changes is not None
                names = set(pending)
                if changes:
                    names.update(changes.folders)
                if pending_only and not names:
                    if changes is None:
                        return {'idle': True, 'errors': []}
                    if changes.discovery is not None:
                        with self._write_connection() as writer:
                            changes.discovery.save(writer)
                    return {'mode': 'startup', 'checked': changes.checked, 'rebuilt': 0, 'changed': 0,
                            'deleted': 0, 'errors': []}
                folders = index_queue.scoped_folders(connection, self.out_dir, names) if pending_only else None
                if folders and not changes and not connection.execute('SELECT 1 FROM index_folders LIMIT 1').fetchone():
                    folders = None
                if folders is None and len(pending) == limit:
                    # A collection or a root refresh already requires full discovery.
                    # Snapshot every token before that scan, so the same work isn't
                    # scheduled again in groups of 100. Writes during the scan get
                    # fresh tokens and survive the conditional deletion below.
                    pending = dict(connection.execute('SELECT folder,token FROM index_queue'))
            result = self._index_recipes(folders=folders, rebuild='*' in pending,
                                         discovery=changes.discovery if changes else None)
            if changes and result['mode'] == 'pending':
                result.update(mode='startup', checked=changes.checked)
            failed = {error['folder'] for error in result['errors']}
            with self._write_connection() as connection:
                connection.executemany('DELETE FROM index_queue WHERE folder=? AND token=?',
                                       ((name, token) for name, token in pending.items()
                                        if str(self.out_dir / name) not in failed and not (name == '*' and failed)))
                for path in failed:
                    index_queue.enqueue(connection, Path(path).relative_to(self.out_dir).as_posix())
            return result

    def _index_recipes(self, *, removed_source: str | None = None, folders=None, rebuild=False,
                       discovery=None, expanded=False) -> dict[str, Any]:
        partial = folders is not None
        candidates: dict[str, list[_RecipeCandidate]] = {}
        failed_folders: set[Path] = set()
        failed_collections: set[Path] = set()
        protected_ids: set[str] = set()
        errors: list[dict[str, str]] = []
        cache_hits = rebuilt = 0
        with self._connect() as connection:
            previously_indexed = connection.execute(
                "SELECT 1 FROM admin_recipe_cards UNION ALL SELECT 1 FROM recipes WHERE deleted_at IS NULL LIMIT 1"
            ).fetchone()
            replaced_root = previously_indexed and not index_checkpoint.same_root(connection, self.out_dir)
            if replaced_root:
                partial = False
            source_classifications = {} if partial else {
                str(row["source_key"]): str(row["classification"])
                for row in connection.execute(
                    "SELECT source_key,classification FROM video_sources"
                )
            }
        if self.out_dir.is_symlink():
            raise OSError("菜谱输出目录已被替换为符号链接，保留现有菜单")
        if not self.out_dir.is_dir():
            if previously_indexed:
                raise OSError("菜谱输出目录暂不可用，保留现有菜单")
            self.out_dir.mkdir(parents=True, exist_ok=True)
        root_identity = index_checkpoint.root_identity(self.out_dir)
        if not partial:
            discovery = index_checkpoint.Discovery(self.out_dir)
            folders = list(iter_output_folders(self.out_dir, observe=discovery.observe))
            if replaced_root and not any((folder / 'recipe.json').is_file() for folder in folders):
                raise OSError('菜谱根目录已被空目录替换，保留现有菜单')
        observed: set[Path] = set()
        for folder in folders:
            if source_output_folder(folder) != folder:
                continue
            try:
                plan = load_dish_plan(folder)
                if (folder / "dishes").is_dir() and plan is None:
                    raise ValueError("多菜来源缺少菜品计划，保留此前索引")
                if len((plan or {}).get("dishes", [])) > 1:
                    for dish in plan["dishes"]:
                        child = folder / "dishes" / dish["dish_id"]
                        if not (child / "recipe.json").is_file():
                            failed_folders.add(child)
                            if dish.get("status") == "done":
                                errors.append({"folder": str(child), "error": "已完成的子菜谱暂不可读，保留此前索引"})
            except (OSError, UnicodeError, ValueError, TypeError) as exc:
                failed_collections.add(folder)
                errors.append({"folder": str(folder), "error": f"{type(exc).__name__}: {exc}"})
        for folder in folders:
            if folder.name.startswith("."):
                continue
            try:
                try:
                    mode = folder.stat().st_mode
                except FileNotFoundError:
                    if partial:
                        continue
                    raise
                if not stat.S_ISDIR(mode):
                    continue
                observed.add(folder)
                recipe_path = folder / "recipe.json"
                if file_fingerprint(recipe_path) is None:
                    continue
                candidate, hit = self._candidate_for_folder(folder)
                cache_hits += int(hit)
                rebuilt += int(not hit)
                candidates.setdefault(candidate.recipe_id, []).append(candidate)
            except (OSError, UnicodeError, ValueError, TypeError) as exc:
                failed_folders.add(folder)
                errors.append({"folder": str(folder), "error": f"{type(exc).__name__}: {exc}"})
        with self._connect() as connection:
            candidates, new_owners = sync_identity.separate_sources(connection, candidates)
        if partial:
            with self._connect() as connection:
                scope_names = {folder.relative_to(self.out_dir).as_posix() for folder in folders}
                additional = set()
                for identity, group in candidates.items():
                    additional.update(row[0] for row in connection.execute(
                        'SELECT folder FROM index_folders WHERE recipe_id=?', (identity,)) if row[0] not in scope_names)
                    for item in group:
                        key = normalize_source_url(str(item.payload.get('source_url') or ''))
                        record = connection.execute('SELECT classification FROM video_sources WHERE source_key=?', (key,)).fetchone()
                        if record:
                            source_classifications[key] = record[0]
                if additional:
                    # A new archive may share an identity with an unchanged folder.
                    # Include all copies before choosing the latest version.
                    scope = None if expanded else index_queue.scoped_folders(
                        connection, self.out_dir, scope_names | additional)
                    return self._index_recipes(folders=scope, discovery=discovery, expanded=True)
                if failed_folders:
                    source_classifications.update(connection.execute('SELECT source_key,classification FROM video_sources'))
            for folder in folders:
                if folder not in failed_folders and not (folder / 'recipe.json').exists():
                    self._recipe_candidates.pop(folder, None)
        else:
            self._recipe_candidates = {folder: candidate for folder, candidate in self._recipe_candidates.items() if folder in observed}
        latest = {key: max(items, key=lambda item: item.modified_ns) for key, items in candidates.items()}
        # Apply the review after duplicate resolution so an older copy cannot
        # reappear when the current generated recipe is hidden.
        chosen = {}
        links = index_checkpoint.link_stamp(self.out_dir)
        only_links = link_only.records(self.out_dir)
        for recipe_id, candidate in latest.items():
            classification = source_classifications.get(normalize_source_url(str(candidate.payload.get("source_url") or "")))
            if link_only.reason_for(only_links, candidate.payload.get('source_url') or ''):
                classification = 'non_recipe'
            state = resolve_record_visibility(
                candidate.review_state["record"], candidate.review_state["ai_review"],
                source_classification=classification,
            )
            if state["content_visible"]:
                chosen[recipe_id] = candidate
        duplicates = [
            {"recipe_id": key, "folders": [str(item.folder) for item in items]}
            for key, items in candidates.items() if len(items) > 1
        ]
        changed = deleted = 0
        with self._write_connection() as connection:
            if not root_identity or index_checkpoint.root_identity(self.out_dir) != root_identity:
                raise OSError('索引过程中菜谱目录发生变化，保留现有菜单')
            connection.executemany('INSERT INTO meta(key,value) VALUES(?,?)', new_owners.items())
            # A dish hidden at its first scan has a card but no public payload.
            # It must stay available for admin recovery after a cold read error.
            for folder in failed_folders:
                # Only the committed index knows the resolved ID of a legacy copy.
                # The in-memory candidate still carries its original, possibly shared ID.
                protected_ids.update(row[0] for row in connection.execute(
                    'SELECT id FROM admin_recipe_cards WHERE output_folder=? UNION ALL '
                    'SELECT recipe_id FROM index_folders WHERE folder=?',
                    (str(folder), folder.relative_to(self.out_dir).as_posix())))
            scope = index_queue.set_scope(connection, self.out_dir, folders, candidates, failed_folders, partial)
            existing = {str(row["id"]): row for row in connection.execute(
                "SELECT id,output_folder,content_hash,published,recommended,deleted_at,revision FROM recipes" + scope)}
            protected_ids.update(
                recipe_id for recipe_id, row in existing.items()
                if Path(row["output_folder"]) in failed_folders
                or source_output_folder(Path(row["output_folder"])) in failed_collections
            )
            # A broken recipe must not erase its last good payload, but an
            # explicit human hide still applies to that retained payload.
            retained_cards = protected_ids.copy()
            for recipe_id in retained_cards:
                previous = existing.get(recipe_id)
                if previous is not None:
                    folder = Path(previous["output_folder"])
                    previous_payload = json.loads(connection.execute('SELECT payload_json FROM recipes WHERE id=?', (recipe_id,)).fetchone()[0])
                    previous_source = normalize_source_url(str(previous_payload.get("source_url") or ""))
                    if not resolve_recipe_visibility(
                        folder, source_classification=('non_recipe' if link_only.reason_for(only_links, previous_payload.get('source_url') or '') else source_classifications.get(previous_source)),
                    )["content_visible"]:
                        protected_ids.discard(recipe_id)
                        chosen.pop(recipe_id, None)
            now = utc_now()
            from .kitchen import project_menu
            project_menu(connection, chosen, latest)
            for recipe_id, candidate in chosen.items():
                if recipe_id in protected_ids:
                    continue
                folder, payload, content_hash = candidate.folder, candidate.payload, candidate.content_hash
                old = existing.get(recipe_id)
                source_url = str(payload.get("source_url") or "").strip()
                source_key = normalize_source_url(source_url)
                if (
                    old and old["content_hash"] == content_hash and old["deleted_at"] is None
                    and old["output_folder"] == str(folder) and (not source_key or source_key in source_classifications)
                ):
                    continue
                if source_key:
                    creator_name = str(payload.get("creator_name") or payload.get("uploader") or "").strip() or None
                    connection.execute(
                        "INSERT INTO video_sources(source_key,source_url,creator_name,title,classification,recipe_id,batch_id,created_at,updated_at) "
                        "VALUES (?,?,?,?, 'recipe', ?, NULL, ?, ?) ON CONFLICT(source_key) DO UPDATE SET "
                        "source_url=excluded.source_url,creator_name=COALESCE(excluded.creator_name,video_sources.creator_name),"
                        "title=excluded.title,recipe_id=excluded.recipe_id,updated_at=excluded.updated_at",
                        (source_key, source_url, creator_name, str(payload.get("video_title") or payload.get("title") or ""), recipe_id, now, now),
                    )
                published = bool(old["published"]) if old is not None else True
                recommended = bool(old["recommended"]) if old is not None else False
                public_payload = {**payload, "published": published, "recommended": recommended}
                revision = (
                    self._record_change(connection, "recipe", recipe_id, "upsert", public_payload)
                    if published else int(old["revision"])
                )
                connection.execute(
                    "INSERT INTO recipes("
                    "id,output_folder,payload_json,content_hash,updated_at,deleted_at,revision,published,recommended"
                    ") VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                    "output_folder=excluded.output_folder,payload_json=excluded.payload_json,"
                    "content_hash=excluded.content_hash,updated_at=excluded.updated_at,deleted_at=NULL,revision=excluded.revision",
                    (
                        recipe_id, str(folder), _canonical_json(payload), content_hash, now, revision,
                        int(published), int(recommended),
                    ),
                )
                changed += 1
            reconcile_assets(connection, chosen, protected_ids, now, self.out_dir, partial)
            if removed_source:
                connection.execute('DELETE FROM video_sources WHERE source_key=?', (normalize_source_url(removed_source),))
            for recipe_id, old in existing.items():
                if recipe_id in chosen or recipe_id in protected_ids or old["deleted_at"] is not None:
                    continue
                revision = int(old["revision"])
                if bool(old["published"]):
                    payload = {"schema_version": SCHEMA_VERSION, "id": recipe_id, "deleted_at": now}
                    revision = self._record_change(connection, "recipe", recipe_id, "delete", payload)
                connection.execute(
                    "UPDATE recipes SET deleted_at=?,updated_at=?,revision=? WHERE id=?",
                    (now, now, revision, recipe_id),
                )
                deleted += 1
            _index_recipe_cards(connection, latest, chosen, retained_cards, scope, rebuild)
            if not partial:
                # Older indexes retained names even after the last recipe stopped using them.
                connection.execute('DELETE FROM ingredients WHERE NOT EXISTS '
                                   '(SELECT 1 FROM recipe_ingredients WHERE name=ingredients.name)')
            index_checkpoint.save(connection, self.out_dir, candidates, retained_cards, discovery=discovery,
                                  full=not partial, errors=bool(errors), links=links,
                                  removed=partial and len(folders) > rebuilt + cache_hits + len(failed_folders))
        retained = sum(row["deleted_at"] is None for recipe_id, row in existing.items() if recipe_id in protected_ids)
        return {
            "mode": "pending" if partial else "full",
            "checked": len(folders),
            "indexed": len(chosen.keys() - protected_ids) + retained, "changed": changed, "deleted": deleted, "duplicates": duplicates,
            "errors": errors, "cache_hits": cache_hits, "rebuilt": rebuilt,
        }

    def known_non_recipe_urls(self, urls: Iterable[str]) -> set[str]:
        return self.known_video_urls(urls, classifications={"non_recipe", "technique"})

    def known_video_urls(
        self,
        urls: Iterable[str],
        *,
        classifications: set[str] | frozenset[str] | None = None,
    ) -> set[str]:
        keyed = {normalize_source_url(url): str(url) for url in urls if normalize_source_url(url)}
        if not keyed:
            return set()
        selected_classifications = classifications or {"non_recipe", "technique"}
        if not selected_classifications:
            return set()
        placeholders = ",".join("?" for _ in keyed)
        classification_placeholders = ",".join("?" for _ in selected_classifications)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT source_key FROM video_sources "
                f"WHERE classification IN ({classification_placeholders}) AND source_key IN ({placeholders})",
                (*selected_classifications, *keyed),
            ).fetchall()
        return {keyed[str(row["source_key"])] for row in rows}

    def set_video_classifications(
        self,
        urls: Iterable[str],
        classification: str,
        *,
        creator_name: str | None = None,
        batch_id: str | None = None,
    ) -> int:
        if classification not in {"recipe", "non_recipe", "technique"}:
            raise ValidationError("classification must be recipe, non_recipe, or technique")
        values = [(normalize_source_url(url), str(url).strip()) for url in urls]
        values = [(key, url) for key, url in values if key and url]
        now = utc_now()
        with self._write_connection() as connection:
            for source_key, source_url in values:
                connection.execute(
                    "INSERT INTO video_sources(source_key,source_url,creator_name,title,classification,recipe_id,batch_id,created_at,updated_at) "
                    "VALUES (?,?,?,NULL,?,NULL,?,?,?) ON CONFLICT(source_key) DO UPDATE SET "
                    "source_url=excluded.source_url,creator_name=COALESCE(excluded.creator_name,video_sources.creator_name),"
                    "classification=excluded.classification,batch_id=COALESCE(excluded.batch_id,video_sources.batch_id),"
                    "recipe_id=CASE WHEN excluded.classification='non_recipe' THEN NULL ELSE video_sources.recipe_id END,"
                    "updated_at=excluded.updated_at",
                    (source_key, source_url, creator_name, classification, batch_id, now, now),
                )
            if values:
                index_queue.enqueue(connection, '*')
        return len(values)

    def list_video_sources(self, classification: str | None = None) -> list[dict[str, Any]]:
        where = "WHERE classification=?" if classification else ""
        parameters = (classification,) if classification else ()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT video_sources.*, recipes.output_folder AS output_folder "
                "FROM video_sources LEFT JOIN recipes ON recipes.id = video_sources.recipe_id "
                f"{where} ORDER BY video_sources.updated_at DESC",
                parameters,
            ).fetchall()
        return [dict(row) for row in rows]

    def set_recipe_publications(self, updates: dict[str, bool]) -> int:
        return self.set_recipe_menu_states({recipe_id: {"published": value} for recipe_id, value in updates.items()})

    def set_recipe_recommendations(self, updates: dict[str, bool]) -> int:
        return self.set_recipe_menu_states({recipe_id: {"recommended": value} for recipe_id, value in updates.items()})

    def set_recipe_menu_states(self, updates: dict[str, dict[str, bool]]) -> int:
        changed = 0
        with self._write_connection() as connection:
            now = utc_now()
            for recipe_id, state in updates.items():
                row = connection.execute(
                    "SELECT * FROM recipes WHERE id=? AND deleted_at IS NULL", (str(recipe_id),)
                ).fetchone()
                if row is None:
                    continue
                published = bool(state.get("published", row["published"]))
                recommended = bool(state.get("recommended", row["recommended"]))
                if "published" in state and not published:
                    recommended = False
                elif recommended:
                    published = True
                if bool(row["published"]) == published and bool(row["recommended"]) == recommended:
                    continue
                payload = json.loads(str(row["payload_json"]))
                payload["published"] = published
                payload["recommended"] = recommended
                revision = self._record_change(connection, "recipe", str(recipe_id), "upsert", payload)
                connection.execute(
                    "UPDATE recipes SET published=?,recommended=?,updated_at=?,revision=? WHERE id=?",
                    (int(published), int(recommended), now, revision, str(recipe_id)),
                )
                changed += 1
        return changed

    # Binary assets


    def management_recipe_folder(self, recipe_id: str) -> Path | None:
        """Resolve one admin record without materializing the entire catalog."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT output_folder FROM admin_recipe_cards WHERE id=? UNION ALL "
                "SELECT output_folder FROM recipes WHERE id=? LIMIT 1", (recipe_id, recipe_id),
            ).fetchone()
        return Path(row["output_folder"]) if row else None

    def list_management_cards(self) -> list[dict[str, Any]]:
        """Read one committed browse snapshot, including hidden-only candidates and live menu flags."""
        with self._connect() as connection:
            records = connection.execute(
                "SELECT card.id,card.output_folder,card.hidden,card.card_json,"
                "COALESCE(recipe.published,1) AS published,COALESCE(recipe.recommended,0) AS recommended,"
                "COALESCE(recipe.updated_at,'') AS updated_at FROM admin_recipe_cards AS card "
                "LEFT JOIN recipes AS recipe ON recipe.id=card.id"
            ).fetchall()
            legacy = not records
            if legacy:
                records = connection.execute(
                    "SELECT id,output_folder,deleted_at IS NOT NULL AS hidden,payload_json,published,recommended,updated_at "
                    "FROM recipes"
                ).fetchall()
        result = []
        for row in records:
            folder = Path(row["output_folder"])
            if not folder.is_relative_to(self.out_dir) or ".." in folder.parts:
                continue
            if legacy:
                if row["hidden"] and not (folder / "recipe.json").is_file():
                    continue
                card = _recipe_card(row["id"], json.loads(row["payload_json"]), None)
            else:
                card = json.loads(row["card_json"])
            result.append({**card, "id": row["id"], "output_folder": str(folder), "updated_at": row["updated_at"],
                           "published": bool(row["published"]), "recommended": bool(row["recommended"]),
                           "hidden": bool(row["hidden"])})
        return result

    def list_management_recipes(self) -> list[dict[str, Any]]:
        """Read the existing index, including hidden candidates, without scanning.

        Hidden-on-first-scan recipes never enter the public sync table. Include
        the indexer's candidate snapshot so administrators can inspect/restore
        them too. A cold service exposes persisted records while its scan runs.
        """
        with self._connect() as connection:
            records = connection.execute("SELECT * FROM recipes").fetchall()
            owners = sync_identity.owners(connection)
            classifications = {
                str(row["source_key"]): str(row["classification"])
                for row in connection.execute("SELECT source_key,classification FROM video_sources")
            }
        catalog = {
            str(row["id"]): {**dict(row), "payload": json.loads(str(row["payload_json"]))}
            for row in records
        }
        latest: dict[str, _RecipeCandidate] = {}
        for item in dict(self._recipe_candidates).values():
            candidate = sync_identity.resolve_candidate(owners, item)
            if candidate.recipe_id not in latest or candidate.modified_ns > latest[candidate.recipe_id].modified_ns:
                latest[candidate.recipe_id] = candidate
        for recipe_id, candidate in latest.items():
            old = catalog.get(recipe_id, {})
            catalog[recipe_id] = {
                **old, "id": recipe_id, "output_folder": str(candidate.folder), "payload": candidate.payload,
                "published": old.get("published", True), "recommended": old.get("recommended", False),
                "updated_at": old.get("updated_at", ""), "deleted_at": old.get("deleted_at"),
                "review_state": candidate.review_state,
            }
        result = []
        only_links = link_only.records(self.out_dir)
        for row in catalog.values():
            folder = Path(row["output_folder"]).resolve()
            if not folder.is_relative_to(self.out_dir.resolve()) or not (folder / "recipe.json").is_file():
                continue
            payload = row["payload"]
            review = row.get("review_state") or get_review_state(folder)
            policy = resolve_record_visibility(
                review["record"], review["ai_review"], published=bool(row["published"]),
                source_classification=('non_recipe' if link_only.reason_for(only_links, payload.get('source_url') or '') else classifications.get(normalize_source_url(str(payload.get("source_url") or "")))),
            )
            result.append({
                "id": row["id"], "output_folder": str(folder), "payload": payload,
                "title": str(payload.get("title") or row["id"]), "category": str(payload.get("category") or ""),
                "creator_name": str(payload.get("creator_name") or payload.get("uploader") or ""),
                "published": bool(row["published"]), "recommended": bool(row["recommended"]),
                "updated_at": row["updated_at"], "deleted_at": row.get("deleted_at"),
                "hidden": policy["hidden"], "visibility": policy, "review_state": review,
            })
        return result

    def list_indexed_recipes(self, include_deleted: bool = False) -> list[dict[str, Any]]:
        where = "" if include_deleted else "WHERE deleted_at IS NULL"
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT id,payload_json,updated_at,deleted_at,published,recommended FROM recipes {where}"
            ).fetchall()
        result = []
        for row in rows:
            payload = json.loads(str(row["payload_json"]))
            result.append({
                "id": str(row["id"]),
                "title": str(payload.get("title") or row["id"]),
                "category": str(payload.get("category") or ""),
                "updated_at": str(row["updated_at"]),
                "deleted_at": row["deleted_at"],
                "published": bool(row["published"]),
                "recommended": bool(row["recommended"]),
            })
        return sorted(result, key=lambda item: item["title"])

    def list_recipe_cover_reviews(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id,output_folder,payload_json,published FROM recipes "
                "WHERE deleted_at IS NULL ORDER BY updated_at DESC"
            ).fetchall()
        reviews = []
        for row in rows:
            payload = json.loads(str(row["payload_json"]))
            if payload.get('reading_suggestion'):
                folder = Path(row['output_folder'])
                if folder.is_relative_to(self.out_dir) and '..' not in folder.parts:
                    payload['steps'] = _read_object(folder / 'recipe.json').get('steps', [])
            status = str(payload.get("cover_image_status") or "").strip()
            reviews.append(
                {
                    "id": str(row["id"]),
                    "title": str(payload.get("title") or row["id"]),
                    "output_folder": str(row["output_folder"]),
                    "published": bool(row["published"]),
                    "cover_status": status or "unreviewed",
                    "cover_image_path": str(payload.get("cover_image_path") or ""),
                    "cover_image_time": payload.get("cover_image_time"),
                    "cover_source_kind": payload.get("cover_source_kind"),
                    "cover_source_label": payload.get("cover_source_label"),
                    "cover_source_url": payload.get("cover_source_url"),
                    "cover_source_step_index": payload.get("cover_source_step_index"),
                    "cover_original_size": payload.get("cover_original_size"),
                    "cover_crop_box": payload.get("cover_crop_box"),
                    "cover_selected_at": payload.get("cover_selected_at"),
                    "source_url": str(payload.get("source_url") or ""),
                    "steps": payload.get("steps") if isinstance(payload.get("steps"), list) else [],
                }
            )
        return sorted(reviews, key=lambda item: item["title"])


    def list_recipes(self, include_deleted: bool = False) -> list[dict[str, Any]]:
        where = "" if include_deleted else "WHERE deleted_at IS NULL"
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT payload_json,published,recommended FROM recipes {where} ORDER BY updated_at DESC"
            ).fetchall()
        result = []
        for row in rows:
            payload = json.loads(str(row["payload_json"]))
            payload["published"] = bool(row["published"])
            payload["recommended"] = bool(row["recommended"])
            result.append(payload)
        return result
