import asyncio
import json
from io import BytesIO

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import UploadFile

from src.db.models import Base, BackupState, CatalogSnapshot, GitHubImportedApp
from src.github_import import GitHubAppImporter, GitHubImportError, serialize_imported_app
from src.git_sync import GitSync
from src.models import App


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text="", headers=None):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self._json_data


class FakeSession:
    def __init__(self, responses):
        self.responses = responses
        self.headers = {}

    def get(self, url, **kwargs):
        params = kwargs.get("params")
        if params:
            query = "&".join(f"{key}={value}" for key, value in sorted(params.items()))
            lookup = f"{url}?{query}"
        else:
            lookup = url
        if lookup not in self.responses:
            raise AssertionError(f"Unexpected URL requested: {lookup}")
        return self.responses[lookup]


def test_parse_repository_url_accepts_git_suffix():
    owner, repo = GitHubAppImporter.parse_repository_url("https://github.com/example/demo.git")
    assert owner == "example"
    assert repo == "demo"


def test_parse_repository_url_rejects_non_github_and_invalid_urls():
    with pytest.raises(GitHubImportError):
        GitHubAppImporter.parse_repository_url("https://gitlab.com/owner/repo")
    with pytest.raises(GitHubImportError):
        GitHubAppImporter.parse_repository_url("https://github.com/onlyowner")


def test_normalize_repository_url_treats_url_variants_as_equivalent():
    variants = [
        "https://github.com/UnslothAI/Unsloth",
        "https://github.com/unslothai/unsloth.git",
        "https://github.com/unslothai/unsloth/",
        "https://github.com/unslothai/unsloth.git/",
        "https://github.com/unslothai/unsloth#readme",
        "https://github.com/unslothai/unsloth/tree/main",
        "https://github.com/unslothai/unsloth.git/",
    ]
    canonical = "https://github.com/unslothai/unsloth"
    for variant in variants:
        assert GitHubAppImporter.normalize_repository_url(variant) == canonical
    assert GitHubAppImporter.normalize_repository_url("https://github.com/unslothai/unsloth") == canonical


def test_select_compose_path_prefers_root_over_docs_and_tests():
    path = GitHubAppImporter._select_compose_path(
        [
            "docs/docker-compose.yml",
            "tests/docker-compose.yml",
            "docker-compose.yml",
            "docker/dev/docker-compose.yaml",
        ]
    )
    assert path == "docker-compose.yml"


def test_select_compose_path_accepts_nonstandard_compose_names():
    path = GitHubAppImporter._select_compose_path(
        [
            "deploy/stack.yaml",
            "docker-compose.dev.yaml",
            "docs/docker-compose.example.yaml",
        ]
    )
    assert path == "docker-compose.dev.yaml"


def test_select_compose_path_ignores_ci_workflows_and_substring_names():
    assert GitHubAppImporter._is_compose_candidate(".github/workflows/studio-composer-compatibility.yml") is False
    assert GitHubAppImporter._is_compose_candidate(".github/workflows/docker-build.yml") is False
    assert GitHubAppImporter._is_compose_candidate("studio/composer-settings.yml") is False

    path = GitHubAppImporter._select_compose_path(
        [
            "docker/Dockerfile",
            ".github/workflows/studio-composer-compatibility.yml",
            ".github/workflows/docker-build.yml",
        ]
    )
    assert path is None


def test_select_compose_path_falls_back_to_dockerfile_for_docker_only_repos():
    path = GitHubAppImporter._select_compose_path(["docker/Dockerfile"])
    assert path is None
    dockerfile_path = GitHubAppImporter._select_dockerfile_path(["docker/Dockerfile"])
    assert dockerfile_path == "docker/Dockerfile"


def test_select_dockerfile_path_accepts_variants_like_node_red_docker():
    files = [
        ".docker/Dockerfile.alpine",
        ".docker/Dockerfile.debian",
        ".docker/docker.sh",
        "docker-custom/Dockerfile.custom",
        "docker-custom/Dockerfile.debian",
        "README.md",
    ]
    assert GitHubAppImporter._select_compose_path(files) is None
    assert GitHubAppImporter._select_dockerfile_path(files) == ".docker/Dockerfile.alpine"


def test_docker_dir_fallback_finds_generic_compose_and_dockerfile():
    compose_path, dockerfile_path = GitHubAppImporter._select_docker_dir_fallback(
        ["README.md", "docker/app.yaml", "src/main.py"]
    )
    assert compose_path == "docker/app.yaml"
    assert dockerfile_path is None

    compose_path, dockerfile_path = GitHubAppImporter._select_docker_dir_fallback(
        ["README.md", "docker/my-dockerfile-prod", "src/main.py"]
    )
    assert compose_path is None
    assert dockerfile_path == "docker/my-dockerfile-prod"

    assert GitHubAppImporter._select_docker_dir_fallback(["README.md", "src/main.py"]) == (None, None)


def test_normalize_asset_url_handles_relative_and_blob_urls():
    relative = GitHubAppImporter._normalize_asset_url(
        "./assets/app.png",
        "owner",
        "repo",
        "main",
        "docs",
    )
    blob = GitHubAppImporter._normalize_asset_url(
        "https://github.com/owner/repo/blob/main/assets/app.png",
        "owner",
        "repo",
        "main",
        "",
    )
    backslash_path = GitHubAppImporter._normalize_asset_url(
        r".\frontend\public\logo.svg",
        "owner",
        "repo",
        "main",
        "",
    )

    assert relative == "https://raw.githubusercontent.com/owner/repo/main/docs/assets/app.png"
    assert blob == "https://raw.githubusercontent.com/owner/repo/main/assets/app.png"
    assert backslash_path == "https://raw.githubusercontent.com/owner/repo/main/frontend/public/logo.svg"


def test_import_repository_builds_app_from_compose_and_detects_architecture():
    repo_url = "https://github.com/example/demo-app"
    session = FakeSession(
        {
            "https://api.github.com/repos/example/demo-app": FakeResponse(
                json_data={
                    "name": "demo-app",
                    "full_name": "example/demo-app",
                    "default_branch": "main",
                    "description": "Self-hosted demo application",
                    "homepage": "https://demo.example.com",
                    "topics": ["self-hosted", "monitoring"],
                    "owner": {"login": "example", "avatar_url": "https://avatars.example.com/u/1"},
                }
            ),
            "https://api.github.com/repos/example/demo-app/git/trees/main?recursive=1": FakeResponse(
                json_data={
                    "tree": [
                        {"type": "blob", "path": "README.md"},
                        {"type": "blob", "path": "docker-compose.yml"},
                        {"type": "blob", "path": "assets/logo.svg"},
                    ]
                }
            ),
            "https://raw.githubusercontent.com/example/demo-app/main/README.md": FakeResponse(
                text="# Demo\n\n![Screenshot](./docs/demo.png)\n"
            ),
            "https://raw.githubusercontent.com/example/demo-app/main/docker-compose.yml": FakeResponse(
                text=(
                    "services:\n"
                    "  app:\n"
                    "    image: ghcr.io/example/demo-app:latest\n"
                    "    ports:\n"
                    "      - \"8080:8080\"\n"
                )
            ),
            "https://ghcr.io/v2/example/demo-app/manifests/latest": FakeResponse(
                json_data={
                    "manifests": [
                        {"platform": {"architecture": "amd64", "os": "linux"}},
                        {"platform": {"architecture": "arm64", "os": "linux"}},
                    ]
                }
            ),
        }
    )

    importer = GitHubAppImporter(session=session)
    app, source = importer.import_repository(repo_url)

    assert app.app_id == "github-example-demo-app"
    assert app.title == "demo-app"
    assert app.description == "Self-hosted demo application"
    assert app.category == "Monitoring"
    assert app.port_map == "8080"
    assert app.source_url == repo_url
    assert app.homepage == "https://demo.example.com"
    assert app.icon == "https://raw.githubusercontent.com/example/demo-app/main/assets/logo.svg"
    assert "github-import" in app.tags
    assert app.source_type == "compose"
    assert app.architectures == ["amd64", "arm64"]
    assert app.compatibility_status in {"compatible", "warning"}
    assert app.services["app"].architectures == ["amd64", "arm64"]
    assert source["compose_path"] == "docker-compose.yml"


def test_import_repository_marks_missing_host_architecture():
    repo_url = "https://github.com/example/amd64-only"
    session = FakeSession(
        {
            "https://api.github.com/repos/example/amd64-only": FakeResponse(
                json_data={
                    "name": "amd64-only",
                    "full_name": "example/amd64-only",
                    "default_branch": "main",
                    "description": "AMD64 only demo",
                    "homepage": "",
                    "topics": ["self-hosted"],
                    "owner": {"login": "example", "avatar_url": "https://avatars.example.com/u/1"},
                }
            ),
            "https://api.github.com/repos/example/amd64-only/git/trees/main?recursive=1": FakeResponse(
                json_data={
                    "tree": [
                        {"type": "blob", "path": "docker-compose.yml"},
                    ]
                }
            ),
            "https://raw.githubusercontent.com/example/amd64-only/main/docker-compose.yml": FakeResponse(
                text=(
                    "services:\n"
                    "  app:\n"
                    "    image: ghcr.io/example/amd64-only:latest\n"
                )
            ),
            "https://ghcr.io/v2/example/amd64-only/manifests/latest": FakeResponse(
                json_data={
                    "manifests": [
                        {"platform": {"architecture": "amd64", "os": "linux"}},
                    ]
                }
            ),
        }
    )

    importer = GitHubAppImporter(session=session)
    app, _ = importer.import_repository(repo_url)

    if app.host_architecture == "amd64":
        assert app.compatibility_status == "compatible"
    else:
        assert app.compatibility_status == "warning"
        assert app.compatibility_warning is not None
        assert app.unsupported_services == ["app"]


def test_import_repository_requires_docker_assets():
    repo_url = "https://github.com/example/no-docker"
    session = FakeSession(
        {
            "https://api.github.com/repos/example/no-docker": FakeResponse(
                json_data={
                    "name": "no-docker",
                    "full_name": "example/no-docker",
                    "default_branch": "main",
                    "description": "Missing compose and Dockerfile",
                    "homepage": "",
                    "topics": [],
                    "owner": {"login": "example", "avatar_url": "https://avatars.example.com/u/1"},
                }
            ),
            "https://api.github.com/repos/example/no-docker/git/trees/main?recursive=1": FakeResponse(
                json_data={"tree": [{"type": "blob", "path": "README.md"}]}
            ),
            "https://raw.githubusercontent.com/example/no-docker/main/README.md": FakeResponse(text="# README"),
        }
    )

    importer = GitHubAppImporter(session=session)

    try:
        importer.import_repository(repo_url)
    except GitHubImportError as exc:
        assert str(exc) == "No docker-compose file or Dockerfile found"
    else:
        raise AssertionError("Expected GitHubImportError")


def _make_test_app(app_id="github-unslothai-unsloth", title="unsloth"):
    return App(
        app_id=app_id,
        title=title,
        description="Unsloth",
        developer="unslothai",
        category="Utilities",
        main_service="unsloth",
        repository_source="GitHub Imports",
        source_url="https://github.com/unslothai/unsloth",
        compose_content="services:\n  unsloth:\n    image: unsloth/unsloth\n",
        services={},
    )


def test_export_full_and_restore_roundtrip(tmp_path, monkeypatch):
    import src.main as main

    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()

    session.add(
        GitHubImportedApp(
            source_url="https://github.com/unslothai/unsloth",
            repo_full_name="unslothai/unsloth",
            app_id="github-unslothai-unsloth",
            payload_json=serialize_imported_app(_make_test_app()),
            enabled=True,
        )
    )
    session.commit()

    monkeypatch.setattr(main, "git_sync", GitSync(str(tmp_path / "cache")))

    resp = asyncio.run(main.export_github_imports(format="full", db=session))
    assert resp.media_type == "application/gzip"
    assert "github-imports-backup.tar.gz" in resp.headers["content-disposition"]
    data = main.parse_backup_bytes(resp.body)
    assert data["format"] == "container-appstore-imports-v1"
    assert data["count"] == 1
    assert data["imports"][0]["source_url"] == "https://github.com/unslothai/unsloth"
    assert data["imports"][0]["app"]["title"] == "unsloth"

    session.query(GitHubImportedApp).delete()
    session.commit()

    upload = UploadFile(file=BytesIO(resp.body), filename="github-imports-backup.tar.gz")
    result = asyncio.run(main.restore_github_imports(file=upload, db=session))
    assert result["restored"] == 1
    assert result["skipped"] == 0

    restored = session.query(GitHubImportedApp).first()
    assert restored.app_id == "github-unslothai-unsloth"
    assert restored.source_url == "https://github.com/unslothai/unsloth"
    assert restored.enabled is True

    assert "github-unslothai-unsloth" in main.git_sync.imported_apps

    # Legacy plain-JSON backups remain accepted.
    session.query(GitHubImportedApp).delete()
    session.commit()
    legacy = UploadFile(file=BytesIO(json.dumps(data).encode("utf-8")), filename="backup.json")
    legacy_result = asyncio.run(main.restore_github_imports(file=legacy, db=session))
    assert legacy_result["restored"] == 1
    session.close()


def test_restore_updates_existing_record_by_canonical_url(tmp_path, monkeypatch):
    import src.main as main

    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()

    # Pre-existing record stored with a raw variant of the URL
    session.add(
        GitHubImportedApp(
            source_url="https://github.com/unslothai/unsloth.git",
            repo_full_name="unslothai/unsloth",
            app_id="github-unslothai-unsloth",
            payload_json=serialize_imported_app(_make_test_app(title="old-title")),
            enabled=True,
        )
    )
    session.commit()

    monkeypatch.setattr(main, "git_sync", GitSync(str(tmp_path / "cache")))

    backup = {
        "format": "container-appstore-imports-v1",
        "generated_at": "2026-09-19T00:00:00",
        "count": 1,
        "imports": [
            {
                "source_url": "https://github.com/unslothai/unsloth",
                "repo_full_name": "unslothai/unsloth",
                "app_id": "github-unslothai-unsloth",
                "enabled": True,
                "last_imported_at": "2026-09-19T12:00:00",
                "app": _make_test_app(title="new-title").model_dump(),
            }
        ],
    }
    upload = UploadFile(file=BytesIO(json.dumps(backup).encode("utf-8")), filename="backup.json")
    result = asyncio.run(main.restore_github_imports(file=upload, db=session))
    assert result["restored"] == 0
    assert result["updated"] == 1

    restored = session.query(GitHubImportedApp).first()
    assert restored.source_url == "https://github.com/unslothai/unsloth"
    app = App.model_validate(json.loads(restored.payload_json))
    assert app.title == "new-title"
    session.close()


def _make_import_session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'snap.db'}")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    return session


def _add_import_record(session, app_id, enabled=True):
    session.add(
        GitHubImportedApp(
            source_url=f"https://github.com/example/{app_id}",
            repo_full_name=f"example/{app_id}",
            app_id=app_id,
            payload_json=serialize_imported_app(_make_test_app(app_id=app_id, title=app_id)),
            enabled=enabled,
        )
    )
    session.commit()


def test_new_import_ids_diffs_live_catalog_vs_previous_snapshot(tmp_path):
    import src.main as main

    session = _make_import_session(tmp_path)
    _add_import_record(session, "github-example-old")
    _add_import_record(session, "github-example-new")

    session.add(
        CatalogSnapshot(
            frontend_version="1.1.1",
            app_ids_json=json.dumps(["github-example-old"]),
        )
    )
    session.add(
        CatalogSnapshot(
            frontend_version="1.1.2",
            app_ids_json=json.dumps(["github-example-old"]),
        )
    )
    session.commit()

    new_ids, current, previous = main._new_import_app_ids(session)
    assert current == "1.1.2"
    assert previous == "1.1.1"
    assert new_ids == ["github-example-new"]
    session.close()


def test_new_import_ids_empty_without_previous_snapshot(tmp_path):
    import src.main as main

    session = _make_import_session(tmp_path)
    _add_import_record(session, "github-example-only")

    # No snapshots at all (fresh install): nothing is reported as new.
    assert main._new_import_app_ids(session)[0] == []

    # Single snapshot (first version ever seen): still no baseline to diff.
    session.add(
        CatalogSnapshot(
            frontend_version="1.1.2",
            app_ids_json=json.dumps(["github-example-only"]),
        )
    )
    session.commit()
    assert main._new_import_app_ids(session)[0] == []
    session.close()


def test_reset_realigns_snapshots_so_no_spurious_new(tmp_path):
    import src.main as main

    session = _make_import_session(tmp_path)
    _add_import_record(session, "github-example-old")
    session.add(
        CatalogSnapshot(
            frontend_version="1.1.1",
            app_ids_json=json.dumps(["github-example-old"]),
        )
    )
    session.commit()

    # Call the realignment helper directly: going through the reset endpoint
    # would load and apply the full multi-hundred-app bundled backup, which is
    # irrelevant to the behavior asserted here.
    main._realign_snapshots_after_reset(session)

    snapshots = session.query(CatalogSnapshot).all()
    assert [snap.frontend_version for snap in snapshots] == ["reset-baseline"]
    assert json.loads(snapshots[0].app_ids_json) == ["github-example-old"]

    new_ids, _, _ = main._new_import_app_ids(session)
    assert new_ids == []
    session.close()


def _backup_payload(app_ids, generated_at):
    return {
        "format": "container-appstore-imports-v1",
        "generated_at": generated_at,
        "count": len(app_ids),
        "imports": [
            {
                "source_url": f"https://github.com/example/{app_id}",
                "repo_full_name": f"example/{app_id}",
                "app_id": app_id,
                "enabled": True,
                "last_imported_at": "2026-09-19T12:00:00",
                "app": _make_test_app(app_id=app_id, title=app_id).model_dump(),
            }
            for app_id in app_ids
        ],
    }


def test_bundled_backup_seeds_merges_and_skips_when_current(tmp_path, monkeypatch):
    import src.db as db_module
    import src.main as main

    engine = create_engine(f"sqlite:///{tmp_path / 'seed.db'}")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(db_module, "get_db_sync", lambda: Session())
    monkeypatch.setattr(main, "git_sync", GitSync(str(tmp_path / "cache")))

    # Fresh install: full seed + state recorded.
    monkeypatch.setattr(
        main, "_load_default_backup",
        lambda: _backup_payload(["github-example-a"], "2026-01-01T00:00:00"),
    )
    main.sync_seed_imports("test")
    session = Session()
    assert session.query(GitHubImportedApp).count() == 1
    state = session.query(BackupState).filter(BackupState.id == 1).first()
    assert state is not None and state.generated_at == "2026-01-01T00:00:00"
    session.close()

    # Same backup again: no-op, no duplicates.
    main.sync_seed_imports("test")
    session = Session()
    assert session.query(GitHubImportedApp).count() == 1
    session.close()

    # New backup (redeploy): merge adds only the delta, keeps existing.
    monkeypatch.setattr(
        main, "_load_default_backup",
        lambda: _backup_payload(
            ["github-example-a", "github-example-b"], "2026-02-01T00:00:00"
        ),
    )
    main.sync_seed_imports("test")
    session = Session()
    assert session.query(GitHubImportedApp).count() == 2
    state = session.query(BackupState).filter(BackupState.id == 1).first()
    assert state.generated_at == "2026-02-01T00:00:00"
    assert set(main.git_sync.imported_apps) == {"github-example-a", "github-example-b"}
    session.close()


def test_readme_images_rank_by_dimensions_and_exclude_logos():
    readme = """
    ![Project Logo](docs/logo.png)
    ![Build](https://img.shields.io/badge/build-passing-green)
    <img src="docs/small.png" width="120" height="120" alt="Tiny">
    <img src="docs/medium.png" width="640" height="480" alt="Settings">
    <img src="docs/large.png" width="1440" height="900" alt="Dashboard">
    ![App Icon](assets/icon.svg)
    """
    importer = GitHubAppImporter()
    candidates = importer._extract_readme_image_candidates(
        readme, "acme", "demo", "main", "README.md"
    )
    ranked = importer._rank_readme_screenshots(candidates)

    assert ranked == [
        "https://raw.githubusercontent.com/acme/demo/main/docs/large.png",
        "https://raw.githubusercontent.com/acme/demo/main/docs/medium.png",
    ]


def test_parse_image_dimensions_binary_headers():
    import struct

    # PNG 1920x1080
    png_data = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 1920, 1080) + b"\x08\x02\x00\x00\x00"
    assert GitHubAppImporter._parse_image_dimensions(png_data) == (1920, 1080)

    # GIF 800x600
    gif_data = b"GIF89a" + struct.pack("<HH", 800, 600)
    assert GitHubAppImporter._parse_image_dimensions(gif_data) == (800, 600)

    # WebP VP8 1024x768
    webp_data = b"RIFF\x00\x00\x00\x00WEBPVP8 \x00\x00\x00\x00" + b"\x00" * 6 + struct.pack("<HH", 1024, 768)
    assert GitHubAppImporter._parse_image_dimensions(webp_data) == (1024, 768)

    # JPEG SOF0 1280x720
    jpeg_data = b"\xff\xd8\xff\xc0\x00\x0b\x08" + struct.pack(">HH", 720, 1280) + b"\x03\x01\x11\x00"
    assert GitHubAppImporter._parse_image_dimensions(jpeg_data) == (1280, 720)


def test_probe_image_dimensions_ranks_markdown_images_with_fallback():
    import struct

    def _png(w, h):
        return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", w, h) + b"\x08\x02\x00\x00\x00"

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.headers = {"Content-Type": "image/png"}

        def iter_content(self, chunk_size=16384):
            if self._payload:
                yield self._payload

        def close(self):
            pass

    class FakeSession:
        headers = {}

        def get(self, url, **kwargs):
            if "wide.png" in url:
                return FakeResp(206, _png(1280, 720))
            if "smaller.png" in url:
                return FakeResp(206, _png(500, 400))
            return FakeResp(404, b"")

    importer = GitHubAppImporter(session=FakeSession())
    readme = """
    ![Smaller](docs/smaller.png)
    ![Offline](docs/offline.png)
    ![Wide](docs/wide.png)
    """
    candidates = importer._extract_readme_image_candidates(
        readme, "acme", "demo", "main", "README.md"
    )
    ranked = importer._rank_readme_screenshots(candidates)

    assert ranked[0] == "https://raw.githubusercontent.com/acme/demo/main/docs/wide.png"
    assert ranked[1] == "https://raw.githubusercontent.com/acme/demo/main/docs/smaller.png"
    assert "https://raw.githubusercontent.com/acme/demo/main/docs/offline.png" in ranked


def test_merge_image_candidates_keeps_logo_icon_and_fallback():
    readme_candidates = [
        {"url": "https://raw.githubusercontent.com/acme/demo/main/logo.png", "alt": "Logo"},
        {"url": "https://raw.githubusercontent.com/acme/demo/main/shot1.png", "alt": "UI"},
    ]
    readme_images = ["https://raw.githubusercontent.com/acme/demo/main/shot1.png"]
    tree_images = ["https://raw.githubusercontent.com/acme/demo/main/assets/logo.png"]

    merged = GitHubAppImporter._merge_image_candidates(readme_images, tree_images, readme_candidates)
    assert merged == [
        "https://raw.githubusercontent.com/acme/demo/main/assets/logo.png",
        "https://raw.githubusercontent.com/acme/demo/main/shot1.png",
    ]

    # When README has no images, logo from tree_images is kept as icon only (no extra tree screenshots)
    merged_no_readme = GitHubAppImporter._merge_image_candidates(
        [],
        [
            "https://raw.githubusercontent.com/acme/demo/main/assets/logo.png",
            "https://raw.githubusercontent.com/acme/demo/main/assets/other.png",
        ],
        [],
    )
    assert merged_no_readme == ["https://raw.githubusercontent.com/acme/demo/main/assets/logo.png"]


def test_ssrf_probe_blocks_private_ips_and_allows_github(monkeypatch):
    import socket

    assert GitHubAppImporter._is_safe_probe_url("https://raw.githubusercontent.com/acme/demo/main/a.png") is True
    assert GitHubAppImporter._is_safe_probe_url("http:///no-host.png") is False
    assert GitHubAppImporter._is_safe_probe_url("ftp://raw.githubusercontent.com/a.png") is False

    def fake_getaddrinfo_private(host, port, type=None):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo_private)
    assert GitHubAppImporter._is_safe_probe_url("https://internal.example.com/img.png") is False

    def fake_getaddrinfo_public(host, port, type=None):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo_public)
    assert GitHubAppImporter._is_safe_probe_url("https://cdn.example.com/img.png") is True


def test_cleanup_imported_app_screenshots_removes_logos_and_small_images():
    import struct
    from src.github_import.cleanup_images import cleanup_imported_app_screenshots

    def _png(w, h):
        return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", w, h) + b"\x08\x02\x00\x00\x00"

    class FakeResp:
        def __init__(self, payload):
            self.status_code = 206
            self._payload = payload
            self.headers = {"Content-Type": "image/png"}

        def iter_content(self, chunk_size=16384):
            yield self._payload

        def close(self):
            pass

    class FakeSession:
        headers = {}

        def get(self, url, **kwargs):
            if "tiny.png" in url:
                return FakeResp(_png(64, 64))
            return FakeResp(_png(1280, 720))

    app = _make_test_app()
    app.icon = None
    app.screenshot_links = [
        "https://raw.githubusercontent.com/acme/demo/main/logo.png",
        "https://raw.githubusercontent.com/acme/demo/main/tiny.png",
        "https://raw.githubusercontent.com/acme/demo/main/badge.svg",
        "https://raw.githubusercontent.com/acme/demo/main/dashboard.png",
    ]
    importer = GitHubAppImporter(session=FakeSession())
    changed = cleanup_imported_app_screenshots(importer, app)

    assert changed is True
    assert app.icon == "https://raw.githubusercontent.com/acme/demo/main/logo.png"
    assert app.screenshot_links == [
        "https://raw.githubusercontent.com/acme/demo/main/dashboard.png",
    ]


def test_check_repository_status_ok_and_404_via_web_head():
    class HeadSession:
        def __init__(self, status_by_url):
            self.headers = {}
            self.status_by_url = status_by_url

        def head(self, url, **kwargs):
            return FakeResponse(status_code=self.status_by_url[url])

    session = HeadSession({
        "https://github.com/acme/alive": 200,
        "https://github.com/acme/gone": 404,
    })
    importer = GitHubAppImporter(session=session)

    assert importer.check_repository_status("https://github.com/acme/alive") == {
        "status": "ok",
        "http_status": 200,
        "error": None,
    }
    res_404 = importer.check_repository_status("https://github.com/acme/gone")
    assert res_404["status"] == "not_found"
    assert res_404["http_status"] == 404


def test_check_repository_status_rate_limit_fallback_and_network_error():
    from urllib.parse import urlparse
    import requests as req_lib

    class FallbackSession:
        def __init__(self):
            self.headers = {"Authorization": "Bearer test-token"}

        def get(self, url, **kwargs):
            if urlparse(url).hostname == "api.github.com":
                return FakeResponse(status_code=403, headers={"X-RateLimit-Remaining": "0"})
            raise AssertionError(f"Unexpected GET {url}")

        def head(self, url, **kwargs):
            return FakeResponse(status_code=200)

    importer = GitHubAppImporter(session=FallbackSession())
    assert importer.check_repository_status("https://github.com/acme/demo") == {
        "status": "ok",
        "http_status": 200,
        "error": None,
    }

    class FailingSession:
        headers = {}

        def head(self, url, **kwargs):
            raise req_lib.Timeout("timed out")

    failing_importer = GitHubAppImporter(session=FailingSession())
    res_err = failing_importer.check_repository_status("https://github.com/acme/slow")
    assert res_err["status"] == "error"
    assert res_err["http_status"] is None
    assert res_err["error"] == "Repository check request failed"


def test_github_404_endpoints_flow(monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool
    import src.main as main_mod
    from src.db import get_db

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    # Seed two GitHub apps and one Docker Hub app (which must be ignored by 404 checks)
    db = TestingSessionLocal()
    for idx, (url, repo_name, app_id, title) in enumerate([
        ("https://github.com/acme/alive", "acme/alive", "github-acme-alive", "Alive App"),
        ("https://github.com/acme/gone", "acme/gone", "github-acme-gone", "Gone App"),
        ("https://hub.docker.com/r/library/nginx", "library/nginx", "dockerhub-library-nginx", "Nginx"),
    ], start=1):
        app_obj = App(
            app_id=app_id,
            title=title,
            description="Test",
            main_service="app",
            compose_content="services:\n  app:\n    image: alpine\n",
            repository_source="GitHub Imports",
            source_url=url,
        )
        db.add(
            GitHubImportedApp(
                id=idx,
                source_url=url,
                repo_full_name=repo_name,
                app_id=app_id,
                enabled=True,
                payload_json=serialize_imported_app(app_obj),
            )
        )
    db.commit()
    db.close()

    def fake_check(source_url: str) -> dict:
        if "gone" in source_url:
            return {"status": "not_found", "http_status": 404, "error": "Repository not found (404)"}
        return {"status": "ok", "http_status": 200, "error": None}

    monkeypatch.setattr(main_mod, "_check_single_github_repo", fake_check)
    main_mod.app.dependency_overrides[get_db] = override_get_db

    try:
        with TestClient(main_mod.app) as client:
            check_resp = client.post("/api/imports/github/check-404")
            assert check_resp.status_code == 200
            check_data = check_resp.json()
            assert check_data["checked"] == 2
            assert check_data["ok"] == 1
            assert check_data["not_found"] == 1
            assert check_data["errors"] == 0
            assert len(check_data["apps"]) == 1
            assert check_data["apps"][0]["app_id"] == "github-acme-gone"

            list_resp = client.get("/api/imports/github/not-found")
            assert list_resp.status_code == 200
            list_data = list_resp.json()
            assert list_data["total"] == 1
            assert list_data["total_github_imports"] == 2
            assert list_data["apps"][0]["repo_status"] == "not_found"

            recheck_resp = client.post("/api/imports/github/2/check-404")
            assert recheck_resp.status_code == 200
            assert recheck_resp.json()["import"]["repo_status"] == "not_found"

            del_all_resp = client.delete("/api/imports/github/not-found")
            assert del_all_resp.status_code == 200
            assert del_all_resp.json()["deleted"] == 1
            assert del_all_resp.json()["deleted_app_ids"] == ["github-acme-gone"]

            after_resp = client.get("/api/imports/github/not-found")
            assert after_resp.status_code == 200
            assert after_resp.json()["total"] == 0

            stream_resp = client.post("/api/imports/github/check-404/stream")
            assert stream_resp.status_code == 200
            events = [
                json.loads(line)
                for line in stream_resp.text.strip().splitlines()
                if line.strip()
            ]
            assert events[0]["type"] == "start"
            assert events[0]["total"] == 1
            assert events[-1]["type"] == "done"
            assert events[-1]["checked"] == 1
            assert events[-1]["ok"] == 1
            assert events[-1]["not_found"] == 0

            # Pending scope should find 0 repos once all have status 'ok'
            pending_resp = client.post("/api/imports/github/check-404/stream?scope=pending&limit=100")
            assert pending_resp.status_code == 200
            pending_events = [
                json.loads(line)
                for line in pending_resp.text.strip().splitlines()
                if line.strip()
            ]
            assert pending_events[0]["total"] == 0
            assert pending_events[-1]["type"] == "done"
            assert pending_events[-1]["ok_count"] == 1
    finally:
        main_mod.app.dependency_overrides.clear()


def test_scrape_repository_metadata_extracts_topics_and_homepage_from_sidebar_json():
    html = """
    <html><head>
      <meta property="og:title" content="GitHub - acme/demo" />
      <meta property="og:description" content="Demo app" />
      <meta property="og:image" content="https://avatars.githubusercontent.com/u/1" />
    </head><body>
      <script type="application/json">
        {"sidebarAbout":{"description":"Demo app","website":"https://demo.example.com","topics":[{"name":"docker"},{"name":"self-hosted"},{"name":"monitoring"}]}}
      </script>
    </body></html>
    """
    from types import SimpleNamespace
    importer = GitHubAppImporter()
    importer.session.get = lambda url, timeout=20: SimpleNamespace(status_code=200, text=html)
    meta = importer._scrape_repository_metadata("https://github.com/acme/demo")

    assert meta["homepage"] == "https://demo.example.com"
    assert meta["topics"] == ["docker", "self-hosted", "monitoring"]


def test_scrape_repository_metadata_extracts_topics_and_homepage_from_html_links():
    html = """
    <html><body>
      <span class="websiteLink__abc prc-Truncate" title="demo.example.org">
        <a class="text-bold" href="https://demo.example.org/docs" target="_blank">demo.example.org/docs</a>
      </span>
      <div class="prc-TopicTag-TopicTagGroup">
        <a class="prc-TopicTag" href="/topics/homelab">homelab</a>
        <a class="prc-TopicTag" href="/topics/docker">docker</a>
        <a class="prc-TopicTag" href="/topics/homelab">homelab</a>
      </div>
    </body></html>
    """
    from types import SimpleNamespace
    importer = GitHubAppImporter()
    importer.session.get = lambda url, timeout=20: SimpleNamespace(status_code=200, text=html)
    meta = importer._scrape_repository_metadata("https://github.com/acme/demo")

    assert meta["homepage"] == "https://demo.example.org/docs"
    assert meta["topics"] == ["homelab", "docker"]


def test_normalize_homepage_url():
    assert GitHubAppImporter._normalize_homepage_url("  uptime.kuma.pet ") == "https://uptime.kuma.pet"
    assert GitHubAppImporter._normalize_homepage_url("http://example.com") == "http://example.com"
    assert GitHubAppImporter._normalize_homepage_url("javascript:alert(1)") is None
    assert GitHubAppImporter._normalize_homepage_url("   ") is None
    assert GitHubAppImporter._normalize_homepage_url(None) is None


def test_extract_topics_from_html_handles_nested_json_and_adversarial_inputs():
    nested_html = (
        '<script type="application/json">'
        '{"sidebarAboutData":{"description":"App [v2]","owner":{"login":"acme"},'
        '"topics":[{"name":"docker"},{"name":"self-hosted"}]}}'
        "</script>"
    )
    assert GitHubAppImporter._extract_topics_from_html(nested_html) == ["docker", "self-hosted"]

    redos_payload = '"sidebarAbout":{{' * 5000 + '"topics":[' * 5000
    assert GitHubAppImporter._extract_topics_from_html(redos_payload) == []

    deep_payload = '"sidebarAbout":' + '{"a":' * 2000
    assert GitHubAppImporter._extract_topics_from_html(deep_payload) == []
