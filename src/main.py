import os
import gzip
import io
import logging
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from fastapi import FastAPI, HTTPException, Query, Depends, Request, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
import json
from typing import Optional, List, Tuple, Dict
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.models import App, DeployRequest, RepositoryCreate, PortainerConfigRequest, ArcaneConfigRequest
from src.git_sync import GitSync
from src.portainer import PortainerClient
from src.portainer.mock import MockPortainerClient
from src.arcane import ArcaneClient
from src.arcane.mock import MockArcaneClient
from src.db import init_db, get_db
from src.db.models import (
    Repository as RepositoryModel,
    PortainerConfig,
    ArcaneConfig,
    FavoriteApp,
    GitHubImportedApp,
    CatalogSnapshot,
    BackupState,
)
from src.github_import import (
    GitHubAppImporter,
    GitHubImportError,
    deserialize_imported_app,
    load_persisted_imported_apps,
    serialize_imported_app,
)
from src.dockerhub_import import (
    DockerHubAppImporter,
    DockerHubImportError,
    load_persisted_dockerhub_apps,
)
from src.parsers.compose_schema import ComposeSchema
from src.security import get_encryption_manager
from src.models import GitHubImportRequest, FrontendSnapshotRequest


# Load environment
load_dotenv()

# Logging setup
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Manage application startup and shutdown lifecycle."""
    await startup_event()
    try:
        yield
    finally:
        await shutdown_event()


# App FastAPI
app = FastAPI(
    title="Container AppStore API",
    description="API bridge for managing and deploying container apps via Portainer or Arcane",
    version="1.2.0",
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Global state
git_sync: GitSync = None
portainer_client: PortainerClient = None
arcane_client: ArcaneClient = None
scheduler: BackgroundScheduler = None
active_backend: str = "portainer"  # "portainer" | "arcane"


def load_config_repositories() -> list:
    """Load repository configuration from DB"""
    try:
        from src.db import get_db_sync
        db = get_db_sync()
        repos = db.query(RepositoryModel).filter(
            RepositoryModel.enabled == True
        ).order_by(RepositoryModel.priority.desc()).all()
        db.close()
        return repos
    except Exception as e:
        logger.error(f"Error loading repositories from DB: {e}")
        # Fallback: load from env
        repos_json = os.getenv('REPOSITORIES', '[]')
        try:
            repos_data = json.loads(repos_json)
            # Returns dicts, not ORM models (will be handled by init_repositories)
            return repos_data
        except Exception as e2:
            logger.error(f"Error parsing REPOSITORIES env: {e2}")
            return []


def init_repositories():
    """Populate DB with repositories from env on first startup"""
    try:
        from src.db import get_db_sync
        db = get_db_sync()
        
        # If there are already repos in DB, update base fields from env (e.g. branch/url)
        count = db.query(RepositoryModel).count()
        if count > 0:
            repos_json = os.getenv('REPOSITORIES', '[]')
            try:
                repos_data = json.loads(repos_json)
            except Exception as e:
                logger.error(f"Error parsing REPOSITORIES env: {e}")
                db.close()
                return

            updates = 0
            for repo_data in repos_data:
                name = repo_data.get('name')
                if not name:
                    continue
                repo = db.query(RepositoryModel).filter(RepositoryModel.name == name).first()
                if not repo:
                    continue

                new_branch = repo_data.get('branch')
                new_url = repo_data.get('url')
                if new_branch and repo.branch != new_branch:
                    repo.branch = new_branch
                    updates += 1
                if new_url and repo.url != new_url:
                    repo.url = new_url
                    updates += 1

            if updates > 0:
                db.commit()
                logger.info(f"Updated {updates} repository fields from env")
            else:
                logger.info(f"Database already has {count} repositories (no env updates applied)")

            db.close()
            return
        
        # Read from env
        repos_json = os.getenv('REPOSITORIES', '[]')
        try:
            repos_data = json.loads(repos_json)
        except Exception as e:
            logger.error(f"Error parsing REPOSITORIES env: {e}")
            db.close()
            return
        
        # Add to DB
        for idx, repo_data in enumerate(repos_data):
            repo = RepositoryModel(
                name=repo_data.get('name'),
                url=repo_data.get('url'),
                branch=repo_data.get('branch', 'main'),
                enabled=repo_data.get('enabled', True),
                priority=100 - idx  # Sort by env order
            )
            db.add(repo)
        
        db.commit()
        logger.info(f"Initialized {len(repos_data)} repositories in database")
        db.close()
    except Exception as e:
        logger.error(f"Error initializing repositories: {e}")


def init_sync():
    """Periodic synchronization task"""
    global git_sync
    if git_sync:
        repositories = load_config_repositories()
        result = git_sync.sync_all(repositories)
        logger.info(f"Sync task executed: {result}")


def load_imported_apps_into_memory():
    """Load persisted GitHub-imported apps into the in-memory catalog."""
    global git_sync
    if not git_sync:
        return

    from src.db import get_db_sync

    db = get_db_sync()
    try:
        records = load_persisted_imported_apps(db)
        imported_apps = {}
        for record in records:
            app = deserialize_imported_app(record.payload_json)
            imported_apps[app.app_id] = app
        git_sync.set_imported_apps(imported_apps)
        logger.info(f"Loaded {len(imported_apps)} GitHub-imported apps into memory")
    finally:
        db.close()


BACKUP_FORMAT = "container-appstore-imports-v1"
BACKUP_JSON_NAME = "github-imports-backup.json"
BACKUP_ARCHIVE_NAME = "github-imports-backup.tar.gz"
# Safety cap against zip-bombs on restore (decompressed JSON).
MAX_BACKUP_BYTES = 50 * 1024 * 1024


def build_backup_archive(payload: dict) -> bytes:
    """Pack a backup payload as a reproducible tar.gz archive.

    The archive contains a single entry (``github-imports-backup.json``)
    with the JSON payload unchanged, so the data format is identical to
    the legacy ``.json`` backup — only compressed.
    """
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    buf = io.BytesIO()
    # mtime=0 on both layers keeps builds reproducible
    # (same payload -> same bytes). GzipFile is used explicitly because
    # the `mtime` keyword of tarfile.open() is not portable across versions.
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tar:
            info = tarfile.TarInfo(name=BACKUP_JSON_NAME)
            info.size = len(raw)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def parse_backup_bytes(raw: bytes) -> dict:
    """Parse backup bytes in either format (tar.gz archive or legacy JSON).

    Raises:
        ValueError: if the bytes are neither a valid backup archive
            nor valid JSON.
    """
    if len(raw) > MAX_BACKUP_BYTES + 1024 * 1024:
        raise ValueError("Backup file is too large")
    # gzip magic bytes -> try tar.gz first.
    if raw[:2] == b"\x1f\x8b":
        try:
            buf = io.BytesIO(raw)
            with tarfile.open(fileobj=buf, mode="r:gz") as tar:
                member = None
                try:
                    member = tar.getmember(BACKUP_JSON_NAME)
                except KeyError:
                    # Fall back to the first JSON member for archives
                    # produced by older/future tooling.
                    for candidate in tar.getmembers():
                        if candidate.isfile() and candidate.name.endswith(".json"):
                            member = candidate
                            break
                if member is None:
                    raise ValueError("Backup archive contains no JSON file")
                if member.size > MAX_BACKUP_BYTES:
                    raise ValueError("Backup file is too large")
                extracted = tar.extractfile(member)
                if extracted is None:
                    raise ValueError("Could not read backup archive entry")
                data = json.loads(extracted.read().decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("Backup file is not valid JSON")
                return data
        except (tarfile.TarError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Backup archive is not a valid tar.gz backup") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Backup file is not valid JSON (nor tar.gz)") from exc
    if not isinstance(data, dict):
        raise ValueError("Backup file is not valid JSON")
    return data


def _default_backup_path() -> Optional[Path]:
    """Locate the bundled default imports backup file (.tar.gz preferred)."""
    for candidate in (
        Path(__file__).parent.parent / BACKUP_ARCHIVE_NAME,
        Path("/app") / BACKUP_ARCHIVE_NAME,
        Path(__file__).parent.parent / BACKUP_JSON_NAME,
        Path("/app") / BACKUP_JSON_NAME,
    ):
        if candidate.is_file():
            return candidate
    return None


def _load_default_backup() -> Optional[dict]:
    """Load and validate the bundled default imports backup."""
    path = _default_backup_path()
    if not path:
        logger.info("No bundled default backup found, skipping default restore")
        return None
    try:
        data = parse_backup_bytes(path.read_bytes())
    except (OSError, ValueError):
        logger.exception("Could not read default backup %s", path)
        return None
    if data.get("format") != BACKUP_FORMAT:
        logger.warning("Default backup %s has an unsupported format", path)
        return None
    return data


def sync_seed_imports(reason: str = "startup"):
    """Seed fresh installs and merge newer bundled backups on redeploy.

    - Empty catalog: restores the full bundled backup snapshot
      (``github-imports-backup.tar.gz``, legacy ``.json`` also accepted)
      (compose content, images, metadata included) so no GitHub calls are made.
    - Existing catalog: compares the bundled backup's ``generated_at`` with the
      last applied one (``BackupState``). On mismatch the backup is applied in
      *merge* mode — new apps are added, matching ones updated, nothing is ever
      deleted (manual imports are safe). This is what updates the app list when
      a redeploy ships a new backup file.
    """
    global git_sync
    if not git_sync:
        return

    from src.db import get_db_sync

    db = get_db_sync()
    try:
        data = _load_default_backup()
        if not data:
            return
        entries = data.get("imports") or []
        if not isinstance(entries, list) or not entries:
            logger.info(f"Default import seed ({reason}): backup is empty, skipping")
            return
        backup_generated_at = data.get("generated_at")

        import_count = db.query(GitHubImportedApp).count()
        state = db.query(BackupState).filter(BackupState.id == 1).first()

        if import_count == 0:
            action = "seed"
        elif state is None:
            # Upgrade path: catalog predates backup-state tracking.
            action = "catch-up merge"
        elif state.generated_at != backup_generated_at:
            action = "merge"
        else:
            logger.info(
                f"Bundled backup ({reason}): already applied "
                f"(generated_at={backup_generated_at}), skipping"
            )
            return

        restored, updated, skipped, imported_apps = _apply_import_backup_entries(
            db, entries, replace_existing=False
        )
        if state is None:
            state = BackupState(id=1)
            db.add(state)
        state.generated_at = backup_generated_at
        state.app_count = len(entries)
        state.applied_at = datetime.utcnow()
        db.commit()

        existing_apps = git_sync.imported_apps.copy()
        existing_apps.update(imported_apps)
        git_sync.set_imported_apps(existing_apps)
        logger.info(
            f"Bundled backup {action} ({reason}) complete: "
            f"restored={restored} updated={updated} skipped={skipped}"
        )
    finally:
        db.close()


_seed_sync_in_progress = False
_seed_sync_lock = threading.Lock()


def _run_seed_sync(reason: str):
    """Run a seed sync unless one is already running (scheduler overlap guard)."""
    global _seed_sync_in_progress
    with _seed_sync_lock:
        if _seed_sync_in_progress:
            logger.info(f"GitHub seed sync ({reason}) already running, skipping")
            return
        _seed_sync_in_progress = True
    try:
        sync_seed_imports(reason)
    finally:
        with _seed_sync_lock:
            _seed_sync_in_progress = False


def _seed_defaults_background():
    """Start default import seed without blocking API startup."""
    thread = threading.Thread(
        target=_run_seed_sync, args=("startup",), name="github-seed", daemon=True
    )
    thread.start()


def _app_runtime_metadata(app: App) -> dict:
    host_architecture = app.host_architecture or GitHubAppImporter.host_architecture()
    architectures = list(dict.fromkeys(app.architectures or []))
    compatible_with_host = app.compatible_with_host
    compatibility_status = app.compatibility_status
    compatibility_warning = app.compatibility_warning

    if compatible_with_host is None and architectures:
        compatible_with_host = host_architecture in architectures
        compatibility_status = "compatible" if compatible_with_host else "warning"
        if not compatible_with_host and not compatibility_warning:
            compatibility_warning = f"This app does not list support for {host_architecture}."
    elif compatibility_status is None:
        compatibility_status = "unknown"

    return {
        "host_architecture": host_architecture,
        "architectures": architectures,
        "compatible_with_host": compatible_with_host,
        "compatibility_status": compatibility_status,
        "compatibility_warning": compatibility_warning,
        "unsupported_services": app.unsupported_services,
    }


def _app_summary(app: App) -> dict:
    runtime = _app_runtime_metadata(app)
    return {
        "app_id": app.app_id,
        "title": app.title,
        "description": app.description,
        "icon": app.icon,
        "developer": app.developer,
        "category": app.category,
        "repository_source": app.repository_source,
        "tags": app.tags,
        "source_url": app.source_url,
        "homepage": app.homepage,
        "source_type": app.source_type,
        "import_debug": app.import_debug,
        **runtime,
    }


def _app_detail_payload(app: App) -> dict:
    runtime = _app_runtime_metadata(app)
    return {
        "app_id": app.app_id,
        "title": app.title,
        "description": app.description,
        "icon": app.icon,
        "developer": app.developer,
        "category": app.category,
        "port_map": app.port_map,
        "index": app.index,
        "main_service": app.main_service,
        "screenshot_links": app.screenshot_links,
        "thumbnail": app.thumbnail,
        "repository_source": app.repository_source,
        "tags": app.tags,
        "compose_content": app.compose_content,
        "source_url": app.source_url,
        "homepage": app.homepage,
        "source_type": app.source_type,
        "import_debug": app.import_debug,
        **runtime,
        "services": {
            name: {
                "container_name": svc.container_name,
                "image": svc.image,
                "ports": svc.ports,
                "volumes": svc.volumes,
                "environment": svc.environment,
                "architectures": svc.architectures,
            }
            for name, svc in app.services.items()
        }
    }


def canonical_source_url(repository_url: str) -> str:
    """Canonicalize a GitHub or Docker Hub source URL for duplicate detection."""
    try:
        return GitHubAppImporter.normalize_repository_url(repository_url)
    except GitHubImportError:
        pass
    try:
        return DockerHubAppImporter.normalize_repository_url(repository_url)
    except DockerHubImportError:
        return repository_url


def is_dockerhub_source_url(source_url: str) -> bool:
    """True when the source URL is a Docker Hub page (not a GitHub repo)."""
    try:
        DockerHubAppImporter.normalize_repository_url(source_url)
    except DockerHubImportError:
        return False
    return True


def _persist_imported_app_record(
    db: Session,
    record: Optional[GitHubImportedApp],
    repository_url: str,
    app: App,
    source: dict,
) -> GitHubImportedApp:
    payload_json = serialize_imported_app(app)

    canonical_url = canonical_source_url(repository_url)

    if not record:
        record = GitHubImportedApp(
            source_url=canonical_url,
            repo_full_name=source["repo_full_name"],
            app_id=app.app_id,
            payload_json=payload_json,
        )
        db.add(record)
    else:
        record.source_url = canonical_url
        record.repo_full_name = source["repo_full_name"]
        record.app_id = app.app_id
        record.payload_json = payload_json
        record.enabled = True
        record.last_imported_at = datetime.utcnow()

    return record


async def startup_event():
    """Startup: initialize components and scheduler"""
    global git_sync, portainer_client, arcane_client, scheduler, active_backend
    
    logger.info("Starting AppStore Bridge API v1.2.0...")
    
    # Initialize database
    init_db()
    logger.info("Database initialized")
    
    # Initialize repositories in DB from env (if not already present)
    init_repositories()
    
    # Git Sync
    cache_dir = os.getenv('CACHE_DIR', '/tmp/container-appstore-cache')
    git_sync = GitSync(cache_dir)
    logger.info(f"GitSync initialized with cache dir: {cache_dir}")
    
    # Initialize both clients
    portainer_client = _init_portainer()
    arcane_client = _init_arcane()
    
    # Determine active backend
    active_backend = _resolve_active_backend()
    logger.info(f"Active backend: {active_backend}")
    
    # Scheduler
    scheduler = BackgroundScheduler()
    sync_interval = int(os.getenv('GIT_SYNC_INTERVAL', '3600'))
    scheduler.add_job(init_sync, 'interval', seconds=sync_interval)
    scheduler.start()
    logger.info(f"Sync scheduler started (interval: {sync_interval}s)")

    # Initial sync
    init_sync()
    load_imported_apps_into_memory()
    # Reconcile DB with the seed list (commit -> redeploy picks up list changes)
    _seed_defaults_background()

    logger.info("Startup complete")


def _init_portainer():
    """Initialize Portainer client (real or mock)"""
    mode = os.getenv('PORTAINER_MODE', 'auto')
    url = os.getenv('PORTAINER_BASE_URL')
    key = os.getenv('PORTAINER_API_KEY')
    force_mock = False
    
    logger.info("=== Portainer Configuration Debug ===")
    logger.info(f"PORTAINER_MODE: {mode}")
    logger.info(f"PORTAINER_BASE_URL: {url}")
    logger.info(f"PORTAINER_API_KEY: {'***' if key else 'NOT SET'}")
    
    try:
        from src.db import get_db_sync
        db = get_db_sync()
        config = db.query(PortainerConfig).first()
        db.close()
        if config:
            force_mock = config.force_mock_mode
    except Exception as e:
        logger.warning(f"Could not load Portainer config from DB: {e}")
    
    should_use_mock = (mode == 'mock' or force_mock or not url or not key)
    
    if should_use_mock:
        client = MockPortainerClient()
        logger.info("Portainer client (MOCK mode) initialized")
        return client
    
    client = PortainerClient(url, key)
    if client.validate_connection():
        logger.info("Portainer client (REAL) initialized and validated")
        return client
    
    logger.warning("Portainer connection failed - using mock")
    return MockPortainerClient()


def _init_arcane():
    """Initialize Arcane client (real or mock)"""
    mode = os.getenv('ARCANE_MODE', 'auto')
    url = os.getenv('ARCANE_BASE_URL')
    key = os.getenv('ARCANE_API_KEY')
    env_id = 0
    force_mock = False
    
    logger.info("=== Arcane Configuration Debug ===")
    logger.info(f"ARCANE_MODE: {mode}")
    logger.info(f"ARCANE_BASE_URL: {url}")
    logger.info(f"ARCANE_API_KEY: {'***' if key else 'NOT SET'}")
    
    env_id_env = os.getenv('ARCANE_ENVIRONMENT_ID')
    if env_id_env:
        try:
            env_id = int(env_id_env)
        except ValueError:
            logger.warning("Invalid ARCANE_ENVIRONMENT_ID, using default 0")
    
    try:
        from src.db import get_db_sync
        db = get_db_sync()
        config = db.query(ArcaneConfig).first()
        db.close()
        if config:
            force_mock = config.force_mock_mode
    except Exception as e:
        logger.warning(f"Could not load Arcane config from DB: {e}")
    
    should_use_mock = (mode == 'mock' or force_mock or not url or not key)
    
    if should_use_mock:
        client = MockArcaneClient()
        logger.info("Arcane client (MOCK mode) initialized")
        return client
    
    client = ArcaneClient(url, key, env_id)
    if client.validate_connection():
        logger.info("Arcane client (REAL) initialized and validated")
        return client
    
    logger.warning("Arcane connection failed - using mock")
    return MockArcaneClient()


def _resolve_active_backend():
    """Resolve which backend to use as active"""
    backend_env = os.getenv('ACTIVE_BACKEND', 'auto')
    
    if backend_env in ('portainer', 'arcane'):
        return backend_env
    
    # Auto-detect: prefer Arcane if configured and connected, else Portainer
    try:
        from src.db import get_db_sync
        db = get_db_sync()
        config = db.query(ArcaneConfig).first()
        if config and config.active_backend:
            return config.active_backend
        db.close()
    except Exception:
        pass
    
    # Check which real clients are available
    if isinstance(arcane_client, ArcaneClient) and arcane_client.validate_connection():
        return "arcane"
    if isinstance(portainer_client, PortainerClient) and portainer_client.validate_connection():
        return "portainer"
    
    return "portainer"


async def shutdown_event():
    """Shutdown: clean up resources"""
    global scheduler
    if scheduler:
        scheduler.shutdown()
        logger.info("Scheduler shut down")
    logger.info("AppStore Bridge API stopped")


# Health endpoints
@app.get("/health")
async def health_check() -> dict:
    """Health check endpoint"""
    
    portainer_ok = True
    if portainer_client:
        portainer_ok = portainer_client.validate_connection()
    
    arcane_ok = True
    if arcane_client:
        arcane_ok = arcane_client.validate_connection()
    
    overall_ok = portainer_ok or arcane_ok
    
    return {
        "status": "ok" if overall_ok else "degraded",
        "service": "AppStore Bridge API",
        "version": "1.2.0",
        "active_backend": active_backend,
        "portainer_connected": portainer_ok,
        "arcane_connected": arcane_ok,
        "apps_loaded": len(git_sync.get_all_apps()) if git_sync else 0
    }


@app.get("/status")
async def sync_status() -> dict:
    """Synchronization status"""
    
    if not git_sync:
        return {"error": "AppStore not initialized"}
    
    all_apps = git_sync.get_all_apps()
    repos = set(a.repository_source for a in all_apps.values()) if all_apps else set()
    
    return {
        "last_sync": git_sync.last_sync,
        "apps_loaded": len(all_apps),
        "repositories_synced": len(repos),
        "healthy": len(all_apps) > 0
    }


# App endpoints
@app.get("/apps")
async def list_apps(
    category: Optional[str] = Query(None),
    repository: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=10000),
    offset: int = Query(0, ge=0),
    random: bool = Query(False)) -> dict:
    """
    List apps with optional filters
    """
    
    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")
    
    apps = git_sync.get_all_apps()
    
    # Filter
    filtered = list(apps.values())
    
    if category:
        filtered = [a for a in filtered if a.category and a.category.lower() == category.lower()]
    
    if repository:
        filtered = [a for a in filtered if a.repository_source.lower() == repository.lower()]
    
    # Randomize if requested
    if random:
        import random as rnd
        rnd.shuffle(filtered)
    
    # Paginate
    total = len(filtered)
    results = filtered[offset:offset + limit]
    
    # Return summary (without compose content for performance)
    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "apps": [_app_summary(a) for a in results]
    }


@app.get("/api/categories")
async def get_categories() -> dict:
    """
    Get all available categories with app count per category
    """
    
    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")
    
    apps = git_sync.get_all_apps()
    
    # Collect unique categories with count
    categories_dict = {}
    for app in apps.values():
        if app.category:
            cat = app.category
            categories_dict[cat] = categories_dict.get(cat, 0) + 1
    
    # Sort alphabetically
    sorted_categories = sorted(categories_dict.items())
    
    return {
        "total": len(sorted_categories),
        "categories": [
            {
                "name": cat,
                "count": count
            }
            for cat, count in sorted_categories
        ]
    }


@app.get("/apps/search")
async def search_apps(q: str = Query(..., min_length=1, max_length=200)) -> dict:
    """
    Search apps by title/description
    """
    
    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")
    
    apps = git_sync.get_all_apps()
    q_lower = q.lower()
    
    # Simple FTS: match on title, description, tags
    results = [
        a for a in apps.values()
        if (q_lower in a.title.lower() or 
            q_lower in a.description.lower() or
            any(q_lower in tag.lower() for tag in a.tags))
    ]
    
    return {
        "query": q,
        "results_count": len(results),
        "apps": [_app_summary(a) for a in results]
    }


@app.get("/apps/{app_id}")
async def get_app_detail(app_id: str) -> dict:
    """
    Complete app details (includes compose)
    """
    
    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")
    
    app = git_sync.get_app(app_id)
    
    if not app:
        raise HTTPException(status_code=404, detail="App not found")
    
    return _app_detail_payload(app)


@app.get("/apps/{app_id}/schema")
async def get_app_schema(app_id: str) -> dict:
    """
    Schema of environment parameters that can be customized
    Useful for frontend form generation
    """
    
    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")
    
    app = git_sync.get_app(app_id)
    if not app:
        raise HTTPException(status_code=404, detail="App not found")
    
    # Parse schema
    schema = ComposeSchema.extract_schema(app.compose_content)
    volumes = ComposeSchema.extract_volumes(app.compose_content)
    
    return {
        "app_id": app_id,
        "parameters": [p.to_dict() for p in schema],
        "volumes": [v.to_dict() for v in volumes]
    }


@app.post("/apps/{app_id}/deploy-mock")
async def deploy_app_mock(app_id: str, request: DeployRequest) -> dict:
    """
    Mock deploy (for testing)
    Uses the mock client of the active or specified backend
    """
    
    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")
    
    app = git_sync.get_app(app_id)
    if not app:
        raise HTTPException(status_code=404, detail="App not found")
    
    request.app_id = app_id
    backend = request.backend or active_backend
    
    if backend == "arcane":
        if isinstance(arcane_client, MockArcaneClient):
            response = arcane_client.deploy_project(
                project_name=request.stack_name,
                compose_content=app.compose_content,
                env_overrides=request.env_overrides,
                volume_overrides=request.volume_overrides
            )
            return response.model_dump()
        else:
            return await _deploy_to_arcane(app, request)
    else:
        if isinstance(portainer_client, MockPortainerClient):
            response = portainer_client.deploy_stack(
                stack_name=request.stack_name,
                endpoint_id=request.portainer_endpoint_id,
                compose_content=app.compose_content,
                env_overrides=request.env_overrides,
                volume_overrides=request.volume_overrides,
                namespace=request.portainer_namespace
            )
            return response.model_dump()
        else:
            return await _deploy_to_portainer(app, request)


@app.get("/api/repositories")
async def list_repositories(db: Session = Depends(get_db)) -> dict:
    """List all repositories"""
    repos = db.query(RepositoryModel).order_by(RepositoryModel.priority.desc()).all()
    return {
        "total": len(repos),
        "repositories": [
            {
                "id": r.id,
                "name": r.name,
                "url": r.url,
                "branch": r.branch,
                "enabled": r.enabled,
                "priority": r.priority,
                "last_synced": r.last_synced.isoformat() if r.last_synced else None
            }
            for r in repos
        ]
    }


@app.post("/api/repositories")
async def create_repository(
    repo_data: RepositoryCreate,
    db: Session = Depends(get_db)
) -> dict:
    """Create new repository accepting JSON body"""
    
    # Validation
    if not repo_data.name or not repo_data.url:
        raise HTTPException(status_code=400, detail="name and url are required")
    
    if not repo_data.url.startswith('http'):
        raise HTTPException(status_code=400, detail="Invalid URL format")
    
    # Check for duplicate
    existing = db.query(RepositoryModel).filter(RepositoryModel.name == repo_data.name).first()
    if existing:
        raise HTTPException(status_code=409, detail=f"Repository '{repo_data.name}' already exists")
    
    try:
        repo = RepositoryModel(
            name=repo_data.name,
            url=repo_data.url,
            branch=repo_data.branch,
            enabled=True,
            priority=repo_data.priority
        )
        db.add(repo)
        db.commit()
        db.refresh(repo)
        
        logger.info(f"Repository created: {repo_data.name}")
        
        return {
            "id": repo.id,
            "name": repo.name,
            "url": repo.url,
            "branch": repo.branch,
            "priority": repo.priority,
            "enabled": repo.enabled,
            "message": "Repository created"
        }
    except Exception:
        db.rollback()
        logger.exception("Error creating repository")
        raise HTTPException(status_code=500, detail="Failed to create repository")


@app.put("/api/repositories/{repo_id}")
async def update_repository(
    repo_id: int,
    request: Request,
    db: Session = Depends(get_db)
) -> dict:
    """Update repository (enabled, priority)"""
    
    # Parse body
    import json
    body = await request.body()
    data = json.loads(body)
    enabled = data.get('enabled')
    priority = data.get('priority')
    
    repo = db.query(RepositoryModel).filter(RepositoryModel.id == repo_id).first()
    if not repo:
        raise HTTPException(status_code=404, detail="Repository not found")
    
    if enabled is not None:
        repo.enabled = enabled
    if priority is not None:
        repo.priority = priority
    
    db.commit()
    db.refresh(repo)
    
    logger.info(f"Repository updated: {repo.name} - enabled={repo.enabled}")
    
    return {
        "id": repo.id,
        "name": repo.name,
        "url": repo.url,
        "branch": repo.branch,
        "enabled": repo.enabled,
        "priority": repo.priority,
        "last_synced": repo.last_synced.isoformat() if repo.last_synced else None
    }


@app.delete("/api/repositories/{repo_id}")
async def delete_repository(repo_id: int, db: Session = Depends(get_db)) -> dict:
    """Delete repository"""
    
    repo = db.query(RepositoryModel).filter(RepositoryModel.id == repo_id).first()
    if not repo:
        raise HTTPException(status_code=404, detail="Repository not found")
    
    name = repo.name
    db.delete(repo)
    db.commit()
    
    logger.info(f"Repository deleted: {name}")
    
    return {"message": f"Repository '{name}' deleted"}


@app.post("/api/repositories/{repo_id}/sync")
async def sync_repository(repo_id: int, db: Session = Depends(get_db)) -> dict:
    """Force sync of a specific repository"""
    
    global git_sync
    
    repo = db.query(RepositoryModel).filter(RepositoryModel.id == repo_id).first()
    if not repo:
        raise HTTPException(status_code=404, detail="Repository not found")
    
    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")
    
    # Refresh repository state from database to get latest enabled status
    db.refresh(repo)
    
    if not repo.enabled:
        raise HTTPException(status_code=400, detail="Repository is disabled")
    
    # Sync
    success = git_sync.clone_or_update(repo)
    
    if success:
        repo.last_synced = datetime.utcnow()
        db.commit()
        
        # Scan apps
        apps_dir = Path(git_sync.cache_dir) / repo.name / "Apps"
        if apps_dir.exists():
            from src.parsers import AppsDirectory
            apps_found = AppsDirectory.scan_apps(str(apps_dir), repo.name)
            git_sync.apps.update(apps_found)
            logger.info(f"Synced {len(apps_found)} apps from {repo.name}")
        
        return {"status": "success", "message": f"Repository '{repo.name}' synced"}
    else:
        return {"status": "error", "message": f"Failed to sync repository '{repo.name}'"}


@app.get("/api/imports/github")
async def list_github_imports(db: Session = Depends(get_db)) -> dict:
    """List persisted GitHub-imported apps."""
    records = load_persisted_imported_apps(db)
    imports = [
        _serialize_import_record(record)
        for record in records
        if not is_dockerhub_source_url(record.source_url)
    ]

    return {
        "total": len(imports),
        "imports": imports,
    }


@app.post("/api/imports/github")
async def import_github_repositories(
    request: GitHubImportRequest,
    db: Session = Depends(get_db)
) -> dict:
    """Import GitHub repositories with docker-compose or Dockerfile into the app catalog."""
    global git_sync

    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")

    repositories = [repo.strip() for repo in request.repositories if repo.strip()]
    if not repositories:
        raise HTTPException(status_code=400, detail="At least one repository URL is required")

    importer = GitHubAppImporter()
    imported_apps = git_sync.imported_apps.copy()
    results = []

    canonical_to_record = {}
    for record in db.query(GitHubImportedApp).all():
        canonical_to_record.setdefault(canonical_source_url(record.source_url), record)

    seen_canonical = set()
    for repository_url in repositories:
        try:
            canonical_url = GitHubAppImporter.normalize_repository_url(repository_url)
        except GitHubImportError as exc:
            logger.warning("GitHub import skipped for %s: %s", repository_url, exc)
            results.append(
                {
                    "repository": repository_url,
                    "status": "skipped",
                    "message": "Import failed for this repository. Check server logs for details.",
                }
            )
            continue

        if canonical_url in seen_canonical:
            results.append(
                {
                    "repository": repository_url,
                    "status": "skipped",
                    "message": "Duplicate repository URL in this request; already processed.",
                }
            )
            continue
        seen_canonical.add(canonical_url)

        try:
            app, source = importer.import_repository(repository_url)

            record = canonical_to_record.get(canonical_url)
            old_app_id = record.app_id if record else None
            _persist_imported_app_record(db, record, canonical_url, app, source)

            if old_app_id and old_app_id != app.app_id:
                imported_apps.pop(old_app_id, None)
            imported_apps[app.app_id] = app
            results.append(
                {
                    "repository": repository_url,
                    "status": "imported",
                    "app_id": app.app_id,
                    "title": app.title,
                    "message": "Imported successfully",
                }
            )
        except GitHubImportError as exc:
            logger.warning("GitHub import skipped for %s: %s", repository_url, exc)
            results.append(
                {
                    "repository": repository_url,
                    "status": "skipped",
                    "message": "Import failed for this repository. Check server logs for details.",
                }
            )
        except Exception as exc:
            logger.exception("GitHub import failed for %s", repository_url)
            results.append(
                {
                    "repository": repository_url,
                    "status": "skipped",
                    "message": "Unexpected error while importing this repository.",
                }
            )

    db.commit()
    git_sync.set_imported_apps(imported_apps)

    return {
        "total": len(results),
        "imported": len([result for result in results if result["status"] == "imported"]),
        "skipped": len([result for result in results if result["status"] != "imported"]),
        "results": results,
    }


@app.get("/api/imports/github/export")
async def export_github_imports(
    format: str = Query("json", pattern="^(json|urls|full)$"),
    db: Session = Depends(get_db)
):
    """Export imported GitHub repositories as a distributable list."""
    records = load_persisted_imported_apps(db)
    repositories = [record.source_url for record in records]

    if format == "urls":
        return PlainTextResponse(
            "\n".join(repositories),
            headers={"Content-Disposition": 'attachment; filename="github-imports.txt"'},
        )

    if format == "full":
        all_records = db.query(GitHubImportedApp).all()
        payload = {
            "format": BACKUP_FORMAT,
            "generated_at": datetime.utcnow().isoformat(),
            "host_architecture": GitHubAppImporter.host_architecture(),
            "count": len(all_records),
            "imports": [
                {
                    "source_url": record.source_url,
                    "repo_full_name": record.repo_full_name,
                    "app_id": record.app_id,
                    "enabled": record.enabled,
                    "last_imported_at": record.last_imported_at.isoformat() if record.last_imported_at else None,
                    "app": deserialize_imported_app(record.payload_json).model_dump(),
                }
                for record in all_records
            ],
        }
        archive = build_backup_archive(payload)
        return Response(
            content=archive,
            media_type="application/gzip",
            headers={"Content-Disposition": f'attachment; filename="{BACKUP_ARCHIVE_NAME}"'},
        )

    apps = [deserialize_imported_app(record.payload_json).model_dump() for record in records]
    payload = {
        "generated_at": datetime.utcnow().isoformat(),
        "host_architecture": GitHubAppImporter.host_architecture(),
        "repositories": repositories,
        "apps": apps,
    }
    return JSONResponse(
        payload,
        headers={"Content-Disposition": 'attachment; filename="github-imports.json"'},
    )


@app.post("/api/imports/github/restore")
async def restore_github_imports(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> dict:
    """Restore a full GitHub-import backup without contacting GitHub.

    Accepts both the current ``.tar.gz`` archive and legacy ``.json`` backups.
    """
    global git_sync

    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")

    raw = await file.read()
    try:
        data = parse_backup_bytes(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if data.get("format") != BACKUP_FORMAT:
        raise HTTPException(
            status_code=400,
            detail='Unsupported backup format. Expected "container-appstore-imports-v1".',
        )

    entries = data.get("imports") or []
    if not isinstance(entries, list):
        raise HTTPException(status_code=400, detail="Backup imports field must be a list")

    restored, updated, skipped, backup_apps = _apply_import_backup_entries(db, entries, replace_existing=False)

    imported_apps = git_sync.imported_apps.copy()
    imported_apps.update(backup_apps)

    db.commit()
    git_sync.set_imported_apps(imported_apps)

    return {
        "status": "success",
        "message": f"Restored {restored} apps, updated {updated}, skipped {skipped}.",
        "restored": restored,
        "updated": updated,
        "skipped": skipped,
        "total": len(entries),
    }


def _apply_import_backup_entries(
    db: Session,
    entries: List[dict],
    replace_existing: bool,
) -> Tuple[int, int, int, Dict[str, App]]:
    """Apply full-backup entries to the DB and catalog.

    Args:
        db: Database session.
        entries: List of backup entries (``{source_url, repo_full_name, app_id, enabled, app}``).
        replace_existing: If True, delete all current GitHub imports before applying
            (used by the full-reset flow).

    Returns:
        Tuple of ``(restored, updated, skipped, imported_apps)``.
    """
    if replace_existing:
        db.query(GitHubImportedApp).delete()
        canonical_to_record: Dict[str, GitHubImportedApp] = {}
    else:
        canonical_to_record: Dict[str, GitHubImportedApp] = {}
        for record in db.query(GitHubImportedApp).all():
            canonical_to_record.setdefault(canonical_source_url(record.source_url), record)

    restored = 0
    updated = 0
    skipped = 0
    imported_apps: Dict[str, App] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            skipped += 1
            continue
        try:
            app_data = entry.get("app")
            if not isinstance(app_data, dict):
                skipped += 1
                continue
            app = App.model_validate(app_data)
            source_url = entry.get("source_url") or app.source_url
            if not source_url:
                skipped += 1
                continue
            canonical = canonical_source_url(source_url)

            fallback_full_name = source_url
            try:
                owner, repo = GitHubAppImporter.parse_repository_url(source_url)
                fallback_full_name = f"{owner}/{repo}"
            except GitHubImportError:
                try:
                    namespace, repo_name = DockerHubAppImporter.parse_repository_url(source_url)
                    fallback_full_name = f"{namespace}/{repo_name}"
                except DockerHubImportError:
                    pass

            last_imported_at = entry.get("last_imported_at")
            parsed_last_imported = None
            if last_imported_at:
                try:
                    parsed_last_imported = datetime.fromisoformat(str(last_imported_at))
                except (TypeError, ValueError):
                    parsed_last_imported = None

            record = canonical_to_record.get(canonical)
            if record:
                record.source_url = canonical
                record.app_id = app.app_id
                record.payload_json = serialize_imported_app(app)
                record.enabled = bool(entry.get("enabled", True))
                if parsed_last_imported:
                    record.last_imported_at = parsed_last_imported
                updated += 1
            else:
                record = GitHubImportedApp(
                    source_url=canonical,
                    repo_full_name=entry.get("repo_full_name") or fallback_full_name,
                    app_id=app.app_id,
                    payload_json=serialize_imported_app(app),
                    enabled=bool(entry.get("enabled", True)),
                )
                if parsed_last_imported:
                    record.last_imported_at = parsed_last_imported
                db.add(record)
                canonical_to_record[canonical] = record
                restored += 1

            imported_apps[app.app_id] = app
        except Exception:
            logger.exception("GitHub import backup skipped an entry")
            skipped += 1

    return restored, updated, skipped, imported_apps


@app.post("/api/imports/github/reset")
async def reset_github_imports(db: Session = Depends(get_db)) -> dict:
    """Reset GitHub imports to the bundled default backup (no GitHub calls)."""
    global git_sync

    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")

    backup_path = _default_backup_path()
    if not backup_path:
        raise HTTPException(status_code=404, detail="Default backup file not found")

    try:
        data = parse_backup_bytes(backup_path.read_bytes())
    except (OSError, ValueError):
        logger.exception("Could not read default backup file %s", backup_path)
        raise HTTPException(status_code=500, detail="Could not read the default backup file")

    if data.get("format") != BACKUP_FORMAT:
        raise HTTPException(
            status_code=400,
            detail='Default backup file has an unsupported format. Expected "container-appstore-imports-v1".',
        )

    entries = data.get("imports") or []
    if not isinstance(entries, list):
        raise HTTPException(status_code=400, detail="Default backup imports field must be a list")

    restored, updated, skipped, imported_apps = _apply_import_backup_entries(
        db, entries, replace_existing=True
    )

    db.commit()
    git_sync.set_imported_apps(imported_apps)
    _realign_snapshots_after_reset(db)

    return {
        "status": "success",
        "message": f"Reset to default: restored {restored} apps, skipped {skipped}.",
        "restored": restored,
        "updated": updated,
        "skipped": skipped,
        "total": len(entries),
    }


@app.post("/api/imports/github/{import_id}/resync")
async def resync_github_import(import_id: int, db: Session = Depends(get_db)) -> dict:
    """Re-import a persisted GitHub repository."""
    global git_sync

    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")

    record = db.query(GitHubImportedApp).filter(GitHubImportedApp.id == import_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Imported app not found")

    return _do_resync_github_import(record, db)


@app.post("/api/imports/github/by-app/{app_id}/resync")
async def resync_github_import_by_app(app_id: str, db: Session = Depends(get_db)) -> dict:
    """Re-import a persisted GitHub repository looked up by app_id.

    Used by the app detail page, which only knows the app_id.
    """
    global git_sync

    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")

    record = db.query(GitHubImportedApp).filter(GitHubImportedApp.app_id == app_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Imported app not found")

    return _do_resync_github_import(record, db)


def _serialize_import_record(record: GitHubImportedApp) -> dict:
    """List-view payload shared by the GitHub and Docker Hub import listings."""
    app = deserialize_imported_app(record.payload_json)
    return {
        "id": record.id,
        "source_url": record.source_url,
        "repo_full_name": record.repo_full_name,
        "app_id": record.app_id,
        "title": app.title,
        "description": app.description,
        "icon": app.icon,
        "homepage": app.homepage,
        "source_type": app.source_type,
        "import_debug": app.import_debug,
        "architectures": app.architectures,
        "host_architecture": app.host_architecture,
        "compatible_with_host": app.compatible_with_host,
        "compatibility_status": app.compatibility_status,
        "compatibility_warning": app.compatibility_warning,
        "repo_status": record.repo_status,
        "last_check_status_code": record.last_check_status_code,
        "last_check_error": record.last_check_error,
        "last_checked_at": record.last_checked_at.isoformat() if record.last_checked_at else None,
        "last_imported_at": record.last_imported_at.isoformat() if record.last_imported_at else None,
    }


def _do_resync_github_import(record: GitHubImportedApp, db: Session) -> dict:
    """Shared resync core: re-import from the record's source URL.

    Dispatches to the GitHub or Docker Hub importer based on the record's
    source URL (both share the same persistence table).
    """
    global git_sync

    if is_dockerhub_source_url(record.source_url):
        importer = DockerHubAppImporter()
        try:
            app, source = importer.import_image(record.source_url)
        except DockerHubImportError as exc:
            logger.warning("Docker Hub resync failed for %s: %s", record.source_url, exc)
            raise HTTPException(status_code=400, detail=str(exc))
    else:
        importer = GitHubAppImporter()
        try:
            app, source = importer.import_repository(record.source_url)
        except GitHubImportError as exc:
            logger.warning("GitHub resync failed for %s: %s", record.source_url, exc)
            raise HTTPException(status_code=400, detail=str(exc))

    old_app_id = record.app_id
    _persist_imported_app_record(db, record, record.source_url, app, source)
    db.commit()

    imported_apps = git_sync.imported_apps.copy()
    if old_app_id and old_app_id != app.app_id:
        imported_apps.pop(old_app_id, None)
    imported_apps[app.app_id] = app
    git_sync.set_imported_apps(imported_apps)

    return {
        "status": "success",
        "message": f"Re-imported {record.repo_full_name}",
        "app_id": app.app_id,
        "title": app.title,
    }


def _check_single_github_repo(source_url: str) -> dict:
    """Thread-safe wrapper creating a per-thread GitHubAppImporter session."""
    importer = GitHubAppImporter()
    return importer.check_repository_status(source_url)


@app.get("/api/imports/github/not-found")
async def list_github_not_found_imports(db: Session = Depends(get_db)) -> dict:
    """List persisted GitHub-imported apps whose repository returned 404."""
    records = load_persisted_imported_apps(db)
    github_records = [r for r in records if not is_dockerhub_source_url(r.source_url)]
    not_found_records = [r for r in github_records if r.repo_status == "not_found"]
    ok_count = sum(1 for r in github_records if r.repo_status == "ok")
    error_count = sum(1 for r in github_records if r.repo_status == "error")
    unchecked_count = sum(1 for r in github_records if r.repo_status is None)
    checked_dates = [r.last_checked_at for r in github_records if r.last_checked_at is not None]
    latest_checked = max(checked_dates) if checked_dates else None

    return {
        "total": len(not_found_records),
        "total_github_imports": len(github_records),
        "ok_count": ok_count,
        "error_count": error_count,
        "unchecked_count": unchecked_count,
        "last_checked_at": latest_checked.isoformat() if latest_checked else None,
        "apps": [_serialize_import_record(record) for record in not_found_records],
    }


@app.post("/api/imports/github/check-404")
async def check_github_imports_404(db: Session = Depends(get_db)) -> dict:
    """Manually check all persisted GitHub repositories for HTTP 404."""
    records = load_persisted_imported_apps(db)
    github_records = [r for r in records if not is_dockerhub_source_url(r.source_url)]
    checked_at = datetime.utcnow()

    results_by_id: Dict[int, dict] = {}
    if github_records:
        max_workers = min(6, len(github_records))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_id = {
                executor.submit(_check_single_github_repo, record.source_url): record.id
                for record in github_records
            }
            for future in as_completed(future_to_id):
                record_id = future_to_id[future]
                try:
                    results_by_id[record_id] = future.result()
                except Exception as exc:
                    logger.warning("404 check failed for import_id=%s: %s", record_id, exc)
                    results_by_id[record_id] = {
                        "status": "error",
                        "http_status": None,
                        "error": "Unexpected error while checking repository",
                    }

    ok_count = 0
    error_count = 0
    not_found_apps = []

    for record in github_records:
        res = results_by_id.get(record.id, {"status": "error", "http_status": None, "error": "Check skipped"})
        record.repo_status = res["status"]
        record.last_check_status_code = res.get("http_status")
        record.last_check_error = res.get("error")
        record.last_checked_at = checked_at

        if res["status"] == "ok":
            ok_count += 1
        elif res["status"] == "not_found":
            not_found_apps.append(_serialize_import_record(record))
        else:
            error_count += 1

    db.commit()

    return {
        "checked": len(github_records),
        "ok": ok_count,
        "not_found": len(not_found_apps),
        "errors": error_count,
        "checked_at": checked_at.isoformat(),
        "apps": not_found_apps,
    }


@app.post("/api/imports/github/check-404/stream")
def check_github_imports_404_stream(
    scope: str = Query("all"),
    limit: int = Query(0, ge=0, le=5000),
    db: Session = Depends(get_db),
):
    """Stream NDJSON progress events while checking GitHub repositories for HTTP 404.

    Supports ``scope`` (``"all"``, ``"pending"`` for unchecked+errors, or ``"errors"``)
    and ``limit`` (chunk size, ``0`` for all matching), gentle concurrency (2 workers)
    with request pacing, incremental DB commits every 20 items, and early stop on
    sustained GitHub 429 rate-limiting.
    """
    if scope not in ("all", "pending", "errors"):
        raise HTTPException(status_code=400, detail="scope must be 'all', 'pending', or 'errors'")

    records = load_persisted_imported_apps(db)
    github_records = [r for r in records if not is_dockerhub_source_url(r.source_url)]

    if scope == "pending":
        # Check never-checked repos first, then previously errored ones
        filtered = [r for r in github_records if r.repo_status is None] + [
            r for r in github_records if r.repo_status == "error"
        ]
    elif scope == "errors":
        filtered = [r for r in github_records if r.repo_status == "error"]
    else:
        filtered = github_records

    if limit > 0:
        filtered = filtered[:limit]

    targets = [(r.id, r.source_url) for r in filtered]
    total = len(targets)
    db_bind = db.get_bind()
    checked_at = datetime.utcnow()

    def _paced_check(source_url: str, pace_seconds: float) -> dict:
        res = _check_single_github_repo(source_url)
        if pace_seconds > 0:
            time.sleep(pace_seconds)
        return res

    def event_stream():
        yield json.dumps({"type": "start", "total": total}) + "\n"

        if total == 0:
            stream_db = Session(bind=db_bind)
            try:
                all_gh = [
                    r for r in load_persisted_imported_apps(stream_db)
                    if not is_dockerhub_source_url(r.source_url)
                ]
                not_found_apps = [
                    _serialize_import_record(r) for r in all_gh if r.repo_status == "not_found"
                ]
                yield json.dumps({
                    "type": "done",
                    "checked": 0,
                    "ok": 0,
                    "not_found": 0,
                    "errors": 0,
                    "rate_limited": False,
                    "checked_at": checked_at.isoformat(),
                    "total_github_imports": len(all_gh),
                    "ok_count": sum(1 for r in all_gh if r.repo_status == "ok"),
                    "error_count": sum(1 for r in all_gh if r.repo_status == "error"),
                    "unchecked_count": sum(1 for r in all_gh if r.repo_status is None),
                    "apps": not_found_apps,
                }) + "\n"
            finally:
                stream_db.close()
            return

        checked_count = 0
        ok_count = 0
        not_found_count = 0
        error_count = 0
        consecutive_429 = 0
        rate_limited = False
        pace_seconds = 0.15 if total > 10 else 0.0
        chunk_size = 20

        stream_db = Session(bind=db_bind)
        try:
            with ThreadPoolExecutor(max_workers=min(2, total)) as executor:
                for start_idx in range(0, total, chunk_size):
                    chunk = targets[start_idx:start_idx + chunk_size]
                    future_to_id = {
                        executor.submit(_paced_check, source_url, pace_seconds): record_id
                        for record_id, source_url in chunk
                    }
                    chunk_results: Dict[int, dict] = {}
                    for future in as_completed(future_to_id):
                        record_id = future_to_id[future]
                        try:
                            res = future.result()
                        except Exception as exc:
                            logger.warning("404 check failed for import_id=%s: %s", record_id, exc)
                            res = {
                                "status": "error",
                                "http_status": None,
                                "error": "Unexpected error while checking repository",
                            }

                        chunk_results[record_id] = res
                        checked_count += 1
                        if res["status"] == "ok":
                            ok_count += 1
                            consecutive_429 = 0
                        elif res["status"] == "not_found":
                            not_found_count += 1
                            consecutive_429 = 0
                        else:
                            error_count += 1
                            if res.get("http_status") == 429:
                                consecutive_429 += 1
                            else:
                                consecutive_429 = 0

                        if checked_count % 3 == 0 or res["status"] == "not_found" or checked_count == total:
                            yield json.dumps({
                                "type": "progress",
                                "checked": checked_count,
                                "total": total,
                                "ok": ok_count,
                                "not_found": not_found_count,
                                "errors": error_count,
                            }) + "\n"

                    if chunk_results:
                        persisted_chunk = (
                            stream_db.query(GitHubImportedApp)
                            .filter(GitHubImportedApp.id.in_(list(chunk_results.keys())))
                            .all()
                        )
                        for record in persisted_chunk:
                            res = chunk_results[record.id]
                            record.repo_status = res["status"]
                            record.last_check_status_code = res.get("http_status")
                            record.last_check_error = res.get("error")
                            record.last_checked_at = checked_at
                        stream_db.commit()

                    if consecutive_429 >= 5:
                        rate_limited = True
                        logger.warning(
                            "GitHub 404 check paused early due to sustained 429 rate-limiting after %s/%s repos",
                            checked_count,
                            total,
                        )
                        break

            all_gh = [
                r for r in load_persisted_imported_apps(stream_db)
                if not is_dockerhub_source_url(r.source_url)
            ]
            not_found_apps = [
                _serialize_import_record(r) for r in all_gh if r.repo_status == "not_found"
            ]

            yield json.dumps({
                "type": "done",
                "checked": checked_count,
                "ok": ok_count,
                "not_found": not_found_count,
                "errors": error_count,
                "rate_limited": rate_limited,
                "checked_at": checked_at.isoformat(),
                "total_github_imports": len(all_gh),
                "ok_count": sum(1 for r in all_gh if r.repo_status == "ok"),
                "error_count": sum(1 for r in all_gh if r.repo_status == "error"),
                "unchecked_count": sum(1 for r in all_gh if r.repo_status is None),
                "apps": not_found_apps,
            }) + "\n"
        finally:
            stream_db.close()

    return StreamingResponse(
        event_stream(),
        media_type="application/x-ndjson",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/imports/github/{import_id}/check-404")
async def check_single_github_import_404(import_id: int, db: Session = Depends(get_db)) -> dict:
    """Re-check a single GitHub-imported repository for HTTP 404."""
    record = db.query(GitHubImportedApp).filter(GitHubImportedApp.id == import_id).first()
    if not record or is_dockerhub_source_url(record.source_url):
        raise HTTPException(status_code=404, detail="GitHub imported app not found")

    res = _check_single_github_repo(record.source_url)
    record.repo_status = res["status"]
    record.last_check_status_code = res.get("http_status")
    record.last_check_error = res.get("error")
    record.last_checked_at = datetime.utcnow()
    db.commit()

    return {
        "status": "success",
        "import": _serialize_import_record(record),
    }


@app.delete("/api/imports/github/not-found")
async def delete_all_github_not_found_imports(db: Session = Depends(get_db)) -> dict:
    """Manually delete all persisted GitHub imports currently flagged as 404."""
    global git_sync

    records = (
        db.query(GitHubImportedApp)
        .filter(GitHubImportedApp.repo_status == "not_found")
        .all()
    )
    target_records = [r for r in records if not is_dockerhub_source_url(r.source_url)]
    if not target_records:
        return {"status": "success", "deleted": 0, "deleted_app_ids": []}

    deleted_app_ids = [r.app_id for r in target_records]
    db.query(FavoriteApp).filter(FavoriteApp.app_id.in_(deleted_app_ids)).delete(
        synchronize_session=False
    )
    for record in target_records:
        db.delete(record)
    db.commit()

    if git_sync:
        imported_apps = git_sync.imported_apps.copy()
        for app_id in deleted_app_ids:
            imported_apps.pop(app_id, None)
        git_sync.set_imported_apps(imported_apps)

    return {
        "status": "success",
        "deleted": len(deleted_app_ids),
        "deleted_app_ids": deleted_app_ids,
    }


@app.delete("/api/imports/github/{import_id}")
async def delete_github_import(import_id: int, db: Session = Depends(get_db)) -> dict:
    """Delete a persisted GitHub import."""
    global git_sync

    record = db.query(GitHubImportedApp).filter(GitHubImportedApp.id == import_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Imported app not found")

    app_id = record.app_id
    repo_full_name = record.repo_full_name
    db.query(FavoriteApp).filter(FavoriteApp.app_id == app_id).delete(
        synchronize_session=False
    )
    db.delete(record)
    db.commit()

    if git_sync:
        imported_apps = git_sync.imported_apps.copy()
        imported_apps.pop(app_id, None)
        git_sync.set_imported_apps(imported_apps)

    return {"status": "success", "message": f"Deleted import for {repo_full_name}"}


@app.get("/api/imports/dockerhub")
async def list_dockerhub_imports(db: Session = Depends(get_db)) -> dict:
    """List persisted Docker Hub-imported apps."""
    records = load_persisted_dockerhub_apps(db)
    imports = [_serialize_import_record(record) for record in records]

    return {
        "total": len(imports),
        "imports": imports,
    }


@app.post("/api/imports/dockerhub")
async def import_dockerhub_images(
    request: GitHubImportRequest,
    db: Session = Depends(get_db)
) -> dict:
    """Import Docker Hub repositories into the app catalog."""
    global git_sync

    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")

    image_urls = [url.strip() for url in request.repositories if url.strip()]
    if not image_urls:
        raise HTTPException(status_code=400, detail="At least one Docker Hub URL is required")

    importer = DockerHubAppImporter()
    imported_apps = git_sync.imported_apps.copy()
    results = []

    canonical_to_record = {}
    for record in db.query(GitHubImportedApp).all():
        canonical_to_record.setdefault(canonical_source_url(record.source_url), record)

    seen_canonical = set()
    for image_url in image_urls:
        try:
            canonical_url = DockerHubAppImporter.normalize_repository_url(image_url)
        except DockerHubImportError as exc:
            logger.warning("Docker Hub import skipped for %s: %s", image_url, exc)
            results.append(
                {
                    "repository": image_url,
                    "status": "skipped",
                    "message": "Import failed for this image. Check server logs for details.",
                }
            )
            continue

        if canonical_url in seen_canonical:
            results.append(
                {
                    "repository": image_url,
                    "status": "skipped",
                    "message": "Duplicate Docker Hub URL in this request; already processed.",
                }
            )
            continue
        seen_canonical.add(canonical_url)

        try:
            app, source = importer.import_image(image_url)

            record = canonical_to_record.get(canonical_url)
            old_app_id = record.app_id if record else None
            _persist_imported_app_record(db, record, canonical_url, app, source)

            if old_app_id and old_app_id != app.app_id:
                imported_apps.pop(old_app_id, None)
            imported_apps[app.app_id] = app
            results.append(
                {
                    "repository": image_url,
                    "status": "imported",
                    "app_id": app.app_id,
                    "title": app.title,
                    "message": "Imported successfully",
                }
            )
        except DockerHubImportError as exc:
            logger.warning("Docker Hub import skipped for %s: %s", image_url, exc)
            results.append(
                {
                    "repository": image_url,
                    "status": "skipped",
                    "message": "Import failed for this image. Check server logs for details.",
                }
            )
        except Exception as exc:
            logger.exception("Docker Hub import failed for %s", image_url)
            results.append(
                {
                    "repository": image_url,
                    "status": "skipped",
                    "message": "Unexpected error while importing this image.",
                }
            )

    db.commit()
    git_sync.set_imported_apps(imported_apps)

    return {
        "total": len(results),
        "imported": len([result for result in results if result["status"] == "imported"]),
        "skipped": len([result for result in results if result["status"] != "imported"]),
        "results": results,
    }


@app.post("/api/imports/dockerhub/{import_id}/resync")
async def resync_dockerhub_import(import_id: int, db: Session = Depends(get_db)) -> dict:
    """Re-import a persisted Docker Hub image."""
    global git_sync

    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")

    record = db.query(GitHubImportedApp).filter(GitHubImportedApp.id == import_id).first()
    if not record or not is_dockerhub_source_url(record.source_url):
        raise HTTPException(status_code=404, detail="Imported app not found")

    return _do_resync_github_import(record, db)


@app.post("/api/imports/dockerhub/by-app/{app_id}/resync")
async def resync_dockerhub_import_by_app(app_id: str, db: Session = Depends(get_db)) -> dict:
    """Re-import a persisted Docker Hub image looked up by app_id."""
    global git_sync

    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")

    record = db.query(GitHubImportedApp).filter(GitHubImportedApp.app_id == app_id).first()
    if not record or not is_dockerhub_source_url(record.source_url):
        raise HTTPException(status_code=404, detail="Imported app not found")

    return _do_resync_github_import(record, db)


@app.delete("/api/imports/dockerhub/{import_id}")
async def delete_dockerhub_import(import_id: int, db: Session = Depends(get_db)) -> dict:
    """Delete a persisted Docker Hub import."""
    global git_sync

    record = db.query(GitHubImportedApp).filter(GitHubImportedApp.id == import_id).first()
    if not record or not is_dockerhub_source_url(record.source_url):
        raise HTTPException(status_code=404, detail="Imported app not found")

    db.delete(record)
    db.commit()

    if git_sync:
        imported_apps = git_sync.imported_apps.copy()
        imported_apps.pop(record.app_id, None)
        git_sync.set_imported_apps(imported_apps)

    return {"status": "success", "message": f"Deleted import for {record.repo_full_name}"}


def _live_import_app_ids(db: Session) -> List[str]:
    """App IDs of the currently enabled GitHub imports (the live catalog)."""
    records = load_persisted_imported_apps(db)
    return [record.app_id for record in records]


def _snapshots_newest_first(db: Session) -> List[CatalogSnapshot]:
    """All catalog snapshots, newest first."""
    return (
        db.query(CatalogSnapshot)
        .order_by(CatalogSnapshot.created_at.desc(), CatalogSnapshot.id.desc())
        .all()
    )


def _snapshot_app_ids(snapshot: CatalogSnapshot) -> List[str]:
    try:
        data = json.loads(snapshot.app_ids_json or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    return [app_id for app_id in data if isinstance(app_id, str)]


def _new_import_app_ids(db: Session) -> Tuple[List[str], Optional[str], Optional[str]]:
    """Diff the live catalog against the previous version snapshot.

    Returns ``(new_app_ids, current_version, previous_version)``. The current
    version is the newest snapshot; the previous one is the newest snapshot
    with a different version. With fewer than two snapshots there is no
    baseline to diff against, so the result is empty (fresh installs don't
    mark the whole seeded catalog as new).
    """
    snapshots = _snapshots_newest_first(db)
    if len(snapshots) < 2:
        current = snapshots[0].frontend_version if snapshots else None
        return [], current, None

    current_snapshot = snapshots[0]
    previous_snapshot = next(
        (snap for snap in snapshots[1:] if snap.frontend_version != current_snapshot.frontend_version),
        None,
    )
    if not previous_snapshot:
        return [], current_snapshot.frontend_version, None

    previous_ids = set(_snapshot_app_ids(previous_snapshot))
    new_ids = [app_id for app_id in _live_import_app_ids(db) if app_id not in previous_ids]
    return new_ids, current_snapshot.frontend_version, previous_snapshot.frontend_version


@app.post("/api/imports/github/snapshot")
async def record_catalog_snapshot(
    request: FrontendSnapshotRequest,
    db: Session = Depends(get_db),
) -> dict:
    """Record the GitHub-import catalog baseline for a frontend version.

    Idempotent: creates the snapshot on the first call for a given version
    and leaves it untouched afterwards, so the "new since previous version"
    delta stays stable for the whole lifetime of that version. Call this
    once at frontend boot with the version from ``package.json``.
    """
    version = (request.frontend_version or "").strip()
    if not version or len(version) > 50:
        raise HTTPException(status_code=400, detail="A valid frontend_version is required")

    existing = (
        db.query(CatalogSnapshot)
        .filter(CatalogSnapshot.frontend_version == version)
        .first()
    )
    if existing:
        return {
            "status": "success",
            "frontend_version": version,
            "created": False,
            "app_count": len(_snapshot_app_ids(existing)),
            "message": f"Snapshot for v{version} already exists",
        }

    backup_generated_at = None
    backup = _load_default_backup()
    if backup:
        backup_generated_at = backup.get("generated_at")

    live_ids = _live_import_app_ids(db)
    if db.query(CatalogSnapshot).count() == 0:
        # Cold start (upgrade from a version without snapshotting): record the
        # current catalog as the "previous version" baseline too, so the whole
        # existing catalog is not reported as new. Truncated to the column size
        # since "pre-" prefix adds 4 chars to an already-validated version.
        baseline_version = f"pre-{version}"[:50]
        db.add(
            CatalogSnapshot(
                frontend_version=baseline_version,
                backup_generated_at=backup_generated_at,
                app_ids_json=json.dumps(live_ids),
            )
        )

    snapshot = CatalogSnapshot(
        frontend_version=version,
        backup_generated_at=backup_generated_at,
        app_ids_json=json.dumps(live_ids),
    )
    db.add(snapshot)
    try:
        db.commit()
    except IntegrityError:
        # Concurrent boot (e.g. multiple tabs): another request won the race
        # on the unique version column. Fall back to the existing snapshot
        # instead of 500ing.
        db.rollback()
        existing = (
            db.query(CatalogSnapshot)
            .filter(CatalogSnapshot.frontend_version == version)
            .first()
        )
        if existing is None:
            raise
        logger.info(f"Catalog snapshot for frontend v{version} already recorded (race)")
        return {
            "status": "success",
            "frontend_version": version,
            "created": False,
            "app_count": len(_snapshot_app_ids(existing)),
            "message": f"Snapshot for v{version} already exists",
        }

    logger.info(f"Catalog snapshot recorded for frontend v{version}")

    return {
        "status": "success",
        "frontend_version": version,
        "created": True,
        "app_count": len(_snapshot_app_ids(snapshot)),
        "message": f"Snapshot recorded for v{version}",
    }


@app.get("/api/imports/github/new")
async def list_new_github_imports(db: Session = Depends(get_db)) -> dict:
    """List GitHub-imported apps that are new since the previous version."""
    global git_sync

    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")

    new_ids, current_version, previous_version = _new_import_app_ids(db)
    wanted = set(new_ids)
    apps = [
        _app_summary(app)
        for app_id, app in git_sync.get_all_apps().items()
        if app_id in wanted
    ]
    # Keep a stable order (by title) since the diff itself is unordered.
    apps.sort(key=lambda item: (item.get("title") or "").lower())

    return {
        "current_version": current_version,
        "previous_version": previous_version,
        "total": len(apps),
        "apps": apps,
    }


@app.get("/api/imports/github/new-ids")
async def list_new_github_import_ids(db: Session = Depends(get_db)) -> dict:
    """Lightweight set of app IDs considered new (for NEW badges)."""
    new_ids, current_version, previous_version = _new_import_app_ids(db)
    return {
        "current_version": current_version,
        "previous_version": previous_version,
        "ids": new_ids,
    }


def _realign_snapshots_after_reset(db: Session) -> None:
    """Collapse snapshots into a single post-reset baseline.

    A full reset replaces the whole catalog with the bundled backup, which is
    not "new" content — without realignment the next version diff would flag
    unrelated apps as NEW. A single ``reset-baseline`` snapshot makes both
    ``/new`` and ``/new-ids`` report empty until genuinely new imports arrive.
    """
    db.query(CatalogSnapshot).delete()
    db.add(
        CatalogSnapshot(
            frontend_version="reset-baseline",
            backup_generated_at=None,
            app_ids_json=json.dumps(_live_import_app_ids(db)),
        )
    )
    db.commit()
    logger.info("Catalog snapshots realigned after reset (reset-baseline)")


@app.post("/apps/{app_id}/deploy")
async def deploy_app(app_id: str, request: DeployRequest) -> dict:
    """
    Deploy app to active backend (Portainer or Arcane)
    """
    
    if not git_sync:
        raise HTTPException(status_code=503, detail="AppStore not initialized")
    
    app = git_sync.get_app(app_id)
    if not app:
        raise HTTPException(status_code=404, detail="App not found")
    
    request.app_id = app_id
    backend = request.backend or active_backend
    
    if backend == "arcane":
        return await _deploy_to_arcane(app, request)
    else:
        return await _deploy_to_portainer(app, request)


async def _deploy_to_portainer(app, request):
    """Deploy app via Portainer"""
    global portainer_client
    
    if not portainer_client:
        raise HTTPException(status_code=503, detail="Portainer client not configured")
    
    endpoint_id = os.getenv('PORTAINER_ENDPOINT_ID')
    if endpoint_id:
        try:
            endpoint_id = int(endpoint_id)
        except ValueError:
            endpoint_id = request.portainer_endpoint_id or 1
    else:
        endpoint_id = request.portainer_endpoint_id or 1
    
    response = portainer_client.deploy_stack(
        stack_name=request.stack_name,
        endpoint_id=endpoint_id,
        compose_content=app.compose_content,
        env_overrides=request.env_overrides,
        volume_overrides=request.volume_overrides,
        namespace=request.portainer_namespace
    )
    
    return response.model_dump()


async def _deploy_to_arcane(app, request):
    """Deploy app via Arcane"""
    global arcane_client
    
    if not arcane_client:
        raise HTTPException(status_code=503, detail="Arcane client not configured")
    
    env_id = os.getenv('ARCANE_ENVIRONMENT_ID')
    if env_id:
        try:
            env_id = int(env_id)
        except ValueError:
            env_id = request.arcane_environment_id or 0
    else:
        env_id = request.arcane_environment_id or 0
    
    # Temporarily set environment_id on the client for this deployment
    original_env_id = arcane_client.environment_id
    arcane_client.environment_id = env_id
    
    try:
        response = arcane_client.deploy_project(
            project_name=request.stack_name,
            compose_content=app.compose_content,
            env_overrides=request.env_overrides,
            volume_overrides=request.volume_overrides
        )
    finally:
        arcane_client.environment_id = original_env_id
    
    return response.model_dump()


@app.get("/api/settings/portainer")
async def get_portainer_config() -> dict:
    """Get Portainer configuration from env (API key masked)"""
    
    base_url = os.getenv('PORTAINER_BASE_URL')
    api_key = os.getenv('PORTAINER_API_KEY')
    endpoint_id = os.getenv('PORTAINER_ENDPOINT_ID')
    
    try:
        endpoint_id_value = int(endpoint_id) if endpoint_id else 1
    except ValueError:
        endpoint_id_value = 1
    
    is_mock = isinstance(portainer_client, MockPortainerClient)
    
    return {
        "mode": "mock" if is_mock else "real",
        "base_url": base_url or "",
        "endpoint_id": endpoint_id_value,
        "is_configured": bool(base_url and api_key),
        "last_validated": None,
        "api_key": "***" if api_key else None,
        "read_only": True,
        "config_source": "env"
    }


@app.post("/api/settings/portainer")
async def set_portainer_config(
    request: PortainerConfigRequest,
    db: Session = Depends(get_db)
) -> dict:
    """Portainer configuration managed via env (docker-compose)"""
    raise HTTPException(
        status_code=403,
        detail="Portainer configuration is managed via docker-compose.yml env vars. Update PORTAINER_BASE_URL/API_KEY and restart."
    )


@app.get("/api/settings/portainer-mode")
async def get_portainer_mode(db: Session = Depends(get_db)) -> dict:
    """Get current Portainer mode (mock or real)"""
    global portainer_client
    
    try:
        config = db.query(PortainerConfig).first()
        
        base_url = os.getenv('PORTAINER_BASE_URL')
        api_key = os.getenv('PORTAINER_API_KEY')
        configured = bool(base_url and api_key)
        
        is_mock = isinstance(portainer_client, MockPortainerClient)
        force_mock = config.force_mock_mode if config else False
        
        return {
            "current_mode": "mock" if is_mock else "real",
            "force_mock_mode": force_mock,
            "can_switch_to_real": configured,
            "portainer_configured": configured
        }
    except Exception as e:
        logger.error(f"Error getting portainer mode: {e}")
        return {
            "current_mode": "mock",
            "force_mock_mode": False,
            "can_switch_to_real": False,
            "portainer_configured": False
        }


@app.post("/api/settings/portainer-mode/toggle")
async def toggle_portainer_mode(db: Session = Depends(get_db)) -> dict:
    """Toggle between mock and real mode (requires restart for full effect)"""
    global portainer_client
    
    try:
        config = db.query(PortainerConfig).first()
        if not config:
            config = PortainerConfig(
                base_url="",
                api_key_encrypted="",
                force_mock_mode=True
            )
            db.add(config)
        
        # Toggle the preference
        new_force_mock = not config.force_mock_mode
        config.force_mock_mode = new_force_mock
        config.updated_at = datetime.utcnow()
        db.commit()
        
        is_mock = isinstance(portainer_client, MockPortainerClient)
        
        return {
            "success": True,
            "message": f"Mode preference saved to {('mock' if new_force_mock else 'real')}. Restart the app for changes to take effect.",
            "force_mock_mode": new_force_mock,
            "current_mode": "mock" if is_mock else "real",
            "note": "Restart required for full effect"
        }
    except Exception:
        db.rollback()
        logger.exception("Error toggling portainer mode")
        raise HTTPException(status_code=500, detail="Failed to toggle Portainer mode")


# --- Favorites ---

@app.get("/api/favorites")
async def list_favorites(db: Session = Depends(get_db)) -> dict:
    """List all favorite app IDs"""
    favorites = db.query(FavoriteApp).order_by(FavoriteApp.created_at.desc()).all()
    return {
        "favorites": [
            {
                "app_id": f.app_id,
                "created_at": f.created_at.isoformat() if f.created_at else None
            }
            for f in favorites
        ]
    }


@app.get("/api/favorites/ids")
async def get_favorite_ids(db: Session = Depends(get_db)) -> dict:
    """Get set of favorite app IDs (for UI to check which are favorited)"""
    ids = [f.app_id for f in db.query(FavoriteApp).all()]
    return {"ids": ids}


@app.post("/api/favorites/{app_id}")
async def add_favorite(app_id: str, db: Session = Depends(get_db)) -> dict:
    """Add an app to favorites"""
    existing = db.query(FavoriteApp).filter(FavoriteApp.app_id == app_id).first()
    if existing:
        return {"success": True, "message": "Already in favorites"}

    favorite = FavoriteApp(app_id=app_id)
    db.add(favorite)
    db.commit()
    logger.info(f"App {app_id} added to favorites")
    return {"success": True, "message": "Added to favorites"}


@app.delete("/api/favorites/{app_id}")
async def remove_favorite(app_id: str, db: Session = Depends(get_db)) -> dict:
    """Remove an app from favorites"""
    favorite = db.query(FavoriteApp).filter(FavoriteApp.app_id == app_id).first()
    if not favorite:
        return {"success": True, "message": "Not in favorites"}

    db.delete(favorite)
    db.commit()
    logger.info(f"App {app_id} removed from favorites")
    return {"success": True, "message": "Removed from favorites"}


# --- Backend Selection ---

@app.get("/api/settings/backend")
async def get_backend_status(db: Session = Depends(get_db)) -> dict:
    """Get current backend status"""
    global portainer_client, arcane_client, active_backend

    portainer_real = isinstance(portainer_client, PortainerClient)
    arcane_real = isinstance(arcane_client, ArcaneClient)

    portainer_configured = bool(os.getenv('PORTAINER_BASE_URL') and os.getenv('PORTAINER_API_KEY'))
    arcane_configured = bool(os.getenv('ARCANE_BASE_URL') and os.getenv('ARCANE_API_KEY'))

    try:
        config = db.query(ArcaneConfig).first()
        db_preference = config.active_backend if config else None
    except Exception:
        db_preference = None

    return {
        "active_backend": active_backend,
        "available_backends": {
            "portainer": {
                "configured": portainer_configured,
                "connected": portainer_real and portainer_client.validate_connection(),
                "mode": "real" if portainer_real else "mock"
            },
            "arcane": {
                "configured": arcane_configured,
                "connected": arcane_real and arcane_client.validate_connection(),
                "mode": "real" if arcane_real else "mock"
            }
        },
        "db_preference": db_preference
    }


@app.post("/api/settings/backend/select")
async def select_backend(request: Request, db: Session = Depends(get_db)) -> dict:
    """Select active backend (portainer or arcane)"""
    global active_backend

    import json
    body = await request.body()
    data = json.loads(body)
    backend = data.get('backend', 'portainer')

    if backend not in ('portainer', 'arcane'):
        raise HTTPException(status_code=400, detail="Backend must be 'portainer' or 'arcane'")

    active_backend = backend

    # Persist preference to DB
    try:
        config = db.query(ArcaneConfig).first()
        if not config:
            config = ArcaneConfig(base_url="", api_key_encrypted="")
            db.add(config)
        config.active_backend = backend
        config.updated_at = datetime.utcnow()
        db.commit()
    except Exception as e:
        logger.warning(f"Could not persist backend preference: {e}")

    logger.info(f"Active backend switched to: {backend}")
    return {
        "success": True,
        "active_backend": backend,
        "message": f"Active backend set to {backend.upper()}"
    }


# --- Arcane Settings ---

@app.get("/api/settings/arcane")
async def get_arcane_config() -> dict:
    """Get Arcane configuration from env"""
    base_url = os.getenv('ARCANE_BASE_URL')
    api_key = os.getenv('ARCANE_API_KEY')
    env_id = os.getenv('ARCANE_ENVIRONMENT_ID')

    try:
        env_id_value = int(env_id) if env_id else 0
    except ValueError:
        env_id_value = 0

    is_mock = isinstance(arcane_client, MockArcaneClient)

    return {
        "mode": "mock" if is_mock else "real",
        "base_url": base_url or "",
        "environment_id": env_id_value,
        "is_configured": bool(base_url and api_key),
        "last_validated": None,
        "api_key": "***" if api_key else None,
        "read_only": True,
        "config_source": "env"
    }


@app.post("/api/settings/arcane")
async def set_arcane_config(
    request: ArcaneConfigRequest,
    db: Session = Depends(get_db)
) -> dict:
    """Arcane configuration managed via env vars"""
    raise HTTPException(
        status_code=403,
        detail="Arcane configuration is managed via docker-compose.yml env vars. Update ARCANE_BASE_URL/API_KEY and restart."
    )


@app.get("/api/settings/arcane-mode")
async def get_arcane_mode(db: Session = Depends(get_db)) -> dict:
    """Get current Arcane mode (mock or real)"""
    global arcane_client

    try:
        config = db.query(ArcaneConfig).first()
        base_url = os.getenv('ARCANE_BASE_URL')
        api_key = os.getenv('ARCANE_API_KEY')
        configured = bool(base_url and api_key)

        is_mock = isinstance(arcane_client, MockArcaneClient)
        force_mock = config.force_mock_mode if config else False

        return {
            "current_mode": "mock" if is_mock else "real",
            "force_mock_mode": force_mock,
            "can_switch_to_real": configured,
            "arcane_configured": configured
        }
    except Exception as e:
        logger.error(f"Error getting arcane mode: {e}")
        return {
            "current_mode": "mock",
            "force_mock_mode": False,
            "can_switch_to_real": False,
            "arcane_configured": False
        }


@app.post("/api/settings/arcane-mode/toggle")
async def toggle_arcane_mode(db: Session = Depends(get_db)) -> dict:
    """Toggle between mock and real mode for Arcane"""
    global arcane_client

    try:
        config = db.query(ArcaneConfig).first()
        if not config:
            config = ArcaneConfig(base_url="", api_key_encrypted="", force_mock_mode=True)
            db.add(config)

        new_force_mock = not config.force_mock_mode
        config.force_mock_mode = new_force_mock
        config.updated_at = datetime.utcnow()
        db.commit()

        is_mock = isinstance(arcane_client, MockArcaneClient)

        return {
            "success": True,
            "message": f"Arcane mode preference saved to {('mock' if new_force_mock else 'real')}. Restart the app for changes to take effect.",
            "force_mock_mode": new_force_mock,
            "current_mode": "mock" if is_mock else "real",
            "note": "Restart required for full effect"
        }
    except Exception:
        db.rollback()
        logger.exception("Error toggling arcane mode")
        raise HTTPException(status_code=500, detail="Failed to toggle Arcane mode")


# --- Arcane Mock Endpoints ---

@app.get("/api/mock/arcane/projects")
async def list_arcane_mock_projects() -> dict:
    """List projects in mock Arcane (only if in mock mode)"""
    if not isinstance(arcane_client, MockArcaneClient):
        raise HTTPException(status_code=400, detail="Arcane not in mock mode")

    projects = arcane_client.list_projects()
    stats = arcane_client.get_stats()

    return {
        "mode": "mock",
        "backend": "arcane",
        "stats": stats,
        "projects": projects
    }


@app.post("/api/mock/arcane/projects/{project_id}/force-error")
async def arcane_mock_force_error(project_id: str, error_message: Optional[str] = None) -> dict:
    """Force error on next deploy for Arcane mock testing"""
    if not isinstance(arcane_client, MockArcaneClient):
        raise HTTPException(status_code=400, detail="Arcane not in mock mode")

    arcane_client.force_error(error_message)
    return {"message": f"Arcane mock error forced: {error_message or 'default'}"}


@app.post("/api/mock/arcane/reset")
async def arcane_mock_reset() -> dict:
    """Reset mock Arcane state"""
    if not isinstance(arcane_client, MockArcaneClient):
        raise HTTPException(status_code=400, detail="Arcane not in mock mode")

    arcane_client.reset()
    return {"message": "Mock Arcane state reset"}


@app.post("/api/settings/cache/clear")
async def clear_cache_endpoint() -> dict:
    """Empty the cache and reload from repositories"""
    global git_sync
    
    try:
        if not git_sync:
            raise HTTPException(status_code=503, detail="GitSync not initialized")
        
        # Clear the cache
        clear_result = git_sync.clear_cache()
        
        if clear_result['success']:
            # Synchronize repositories to reload apps
            repositories = load_config_repositories()
            sync_result = git_sync.sync_all(repositories)
            
            return {
                "success": True,
                "message": "Cache cleared and repositories resynced successfully",
                "cache_cleared": clear_result,
                "repositories_resynced": sync_result,
                "timestamp": datetime.utcnow().isoformat()
            }
        else:
            return {
                "success": False,
                "message": "Failed to clear cache. Check server logs for details.",
                "cache_cleared": clear_result,
                "timestamp": datetime.utcnow().isoformat()
            }
    except Exception:
        logger.exception("Error clearing cache")
        raise HTTPException(status_code=500, detail="Internal error while clearing cache")


@app.get("/api/settings/cache/status")
async def get_cache_status() -> dict:
    """Get information about cache state"""
    global git_sync
    
    try:
        if not git_sync:
            return {
                "initialized": False,
                "cache_dir": None,
                "cache_size": "unknown",
                "apps_loaded": 0,
                "last_sync": None
            }
        
        cache_dir = git_sync.cache_dir
        cache_size = git_sync._get_cache_size()
        apps_count = len(git_sync.get_all_apps())
        last_sync = git_sync.last_sync
        
        return {
            "initialized": True,
            "cache_dir": str(cache_dir),
            "cache_size": cache_size,
            "apps_loaded": apps_count,
            "last_sync": last_sync,
            "cache_path_exists": cache_dir.exists()
        }
    except Exception:
        logger.exception("Error getting cache status")
        raise HTTPException(status_code=500, detail="Failed to get cache status")


@app.get("/api/mock/stacks")
async def list_mock_stacks() -> dict:
    """List stacks in mock Portainer (only if in mock mode)"""
    
    if not isinstance(portainer_client, MockPortainerClient):
        raise HTTPException(status_code=400, detail="Not in mock mode")
    
    stacks = portainer_client.list_stacks()
    stats = portainer_client.get_stats()
    
    return {
        "mode": "mock",
        "stats": stats,
        "stacks": stacks
    }


@app.post("/api/mock/stacks/{stack_id}/force-error")
async def mock_force_error(stack_id: int, error_message: Optional[str] = None) -> dict:
    """Force error on next deploy for testing (mock only)"""
    
    if not isinstance(portainer_client, MockPortainerClient):
        raise HTTPException(status_code=400, detail="Not in mock mode")
    
    portainer_client.force_error(1, error_message)  # Set error for endpoint 1
    
    return {"message": f"Error forced: {error_message or 'default'}"}


@app.post("/api/mock/reset")
async def mock_reset() -> dict:
    """Reset mock Portainer state"""
    
    if not isinstance(portainer_client, MockPortainerClient):
        raise HTTPException(status_code=400, detail="Not in mock mode")
    
    portainer_client.reset()
    
    return {"message": "Mock Portainer state reset"}


# Mount static files (Vue frontend) with SPA fallback
class SPAStaticFiles(StaticFiles):
    """StaticFiles che fa fallback a index.html per i percorsi sconosciuti
    (necessario per il routing client-side del frontend Vue in history mode)."""

    @staticmethod
    def _is_api_path(path: str) -> bool:
        return path == "api" or path.startswith("api/")

    async def get_response(self, path: str, scope):
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if self._is_api_path(path):
                raise exc
            response = None

        if response is None or (response.status_code == 404 and not self._is_api_path(path)):
            return await super().get_response("index.html", scope)

        return response


public_dir = Path(__file__).parent.parent / "public"
if public_dir.exists():
    app.mount("/", SPAStaticFiles(directory=str(public_dir), html=True), name="static")
    logger.info(f"Static files mounted from {public_dir} (SPA fallback enabled)")
else:
    logger.warning(f"Static files directory not found: {public_dir}")


if __name__ == "__main__":
    import uvicorn
    
    port = int(os.getenv('PORT', '8000'))
    host = os.getenv('HOST', '0.0.0.0')
    
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="info"
    )
