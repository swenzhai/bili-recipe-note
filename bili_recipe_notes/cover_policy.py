from __future__ import annotations

from typing import Any

MANUALLY_APPROVED_COVER_STATUSES = frozenset(
    {"manual_video", "manual_step", "manual_timestamp", "manual_crop", "uploaded"}
)


def has_manually_approved_cover(recipe: dict[str, Any]) -> bool:
    return str(recipe.get("cover_image_status") or "").strip() in MANUALLY_APPROVED_COVER_STATUSES


def automatic_cover(folder, root=None):
    """Prefer an accepted source frame, otherwise the latest valid generated image."""
    from pathlib import Path
    from .frame_selection_service import _locations, _fingerprint, _read_object, _manifest_view
    folder = Path(folder).resolve()
    if root is None:
        root = next((p for p in folder.parents if (p / '.frame-selection').is_dir()), None)
    if root is None:
        return None
    try:
        root, folder, selection, key = _locations(root, folder)
        fingerprint, _ = _fingerprint(folder)
        candidates = []
        paths = [selection/'covers'/key/'best.json', selection/'candidates'/f'{key}.json', *(selection/'runs'/key).glob('*/candidate.json')]
        for path in paths:
            try:
                record = _read_object(path)
                if record.get('fingerprint') != fingerprint or record.get('folder') != folder.relative_to(root).as_posix():
                    continue
                generated = record.get('source_type') == 'generated'
                if not ((generated and record.get('status') == 'needs_review') or
                        (not generated and record.get('status') == 'ok' and not record.get('fallback'))):
                    continue
                candidates.append(record)
            except (OSError, ValueError, TypeError):
                continue
        for record in sorted(candidates, key=lambda r:(r.get('source_type') != 'generated', r.get('generated_at','')), reverse=True):
            try:
                return _manifest_view(record, selection)
            except (OSError, ValueError, TypeError):
                continue
    except (OSError, ValueError, TypeError):
        pass
    return None


def automatic_cover_inputs(folder, root):
    from .frame_selection_service import _locations
    _, _, selection, key = _locations(root, folder)
    directory = selection/'runs'/key
    paths = [selection/'covers'/key/'best.json', selection/'candidates'/f'{key}.json', directory]
    for run in directory.glob('*'):
        if run.is_dir():
            paths.extend([run, run/'candidate.json'])
    candidate = automatic_cover(folder, root)
    if candidate:
        from pathlib import Path
        paths.append(Path(candidate['image_path']))
    return paths, candidate
