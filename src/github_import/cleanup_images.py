"""One-shot CLI utility to clean up old/logo/small screenshots on existing imported apps."""

import argparse
import json
from typing import Dict, List

from src.db import get_db_sync, init_db
from src.db.models import GitHubImportedApp
from src.github_import import GitHubAppImporter, serialize_imported_app
from src.models import App


def cleanup_imported_app_screenshots(
    importer: GitHubAppImporter,
    app: App,
) -> bool:
    """Filter an App's existing screenshot_links, keeping at most 3 non-logo images."""
    existing = list(app.screenshot_links or [])
    if not existing:
        return False

    candidates = [
        {"url": url, "alt": "", "width": None, "height": None, "index": idx}
        for idx, url in enumerate(existing)
        if isinstance(url, str) and url.strip()
    ]
    cleaned_screenshots = importer._rank_readme_screenshots(candidates)[:3]

    changed = cleaned_screenshots != existing
    if not app.icon:
        fallback_icon = GitHubAppImporter._select_icon_candidate([], candidates, None)
        if fallback_icon:
            app.icon = fallback_icon
            if not app.thumbnail:
                app.thumbnail = fallback_icon
            changed = True

    if changed:
        app.screenshot_links = cleaned_screenshots
    return changed


def run_cleanup(
    dry_run: bool = False,
    limit: int = 0,
    probe: bool = True,
) -> Dict[str, int]:
    """Scan all persisted GitHubImportedApp rows and clean up stale screenshots."""
    init_db()
    db = get_db_sync()
    importer = GitHubAppImporter()
    probe_cache: Dict[str, object] = {}
    orig_probe = importer._probe_image_dimensions

    def cached_probe(url: str):
        if not probe:
            return None
        if url not in probe_cache:
            probe_cache[url] = orig_probe(url)
        return probe_cache[url]

    importer._probe_image_dimensions = cached_probe  # type: ignore[method-assign]
    stats = {"scanned": 0, "updated": 0, "removed_links": 0}

    try:
        query = db.query(GitHubImportedApp)
        if limit > 0:
            query = query.limit(limit)
        records: List[GitHubImportedApp] = query.all()
        total = len(records)
        for record in records:
            stats["scanned"] += 1
            app = App.model_validate(json.loads(record.payload_json))
            before_count = len(app.screenshot_links or [])
            if cleanup_imported_app_screenshots(importer, app):
                after_count = len(app.screenshot_links or [])
                stats["updated"] += 1
                stats["removed_links"] += max(0, before_count - after_count)
                if not dry_run:
                    record.payload_json = serialize_imported_app(app)
            if stats["scanned"] % 25 == 0 or stats["scanned"] == total:
                print(
                    f"Progress: {stats['scanned']}/{total} scanned, "
                    f"{stats['updated']} updated, {stats['removed_links']} links removed",
                    flush=True,
                )
        if not dry_run and stats["updated"] > 0:
            db.commit()
    finally:
        db.close()

    return stats


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Clean up old, logo, or small screenshots from persisted imported apps."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report how many apps would be updated without writing to the database.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Optional max number of apps to scan (0 = all).",
    )
    parser.add_argument(
        "--no-probe",
        action="store_true",
        help="Skip HTTP dimension probing and filter using URL/SVG/logo heuristics only.",
    )
    args = parser.parse_args()
    stats = run_cleanup(dry_run=args.dry_run, limit=args.limit, probe=not args.no_probe)
    mode = "DRY-RUN" if args.dry_run else "APPLIED"
    print(
        f"[{mode}] scanned={stats['scanned']} updated={stats['updated']} "
        f"removed_links={stats['removed_links']}",
        flush=True,
    )


if __name__ == "__main__":
    main()
