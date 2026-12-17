import ipaddress
import json
import logging
import platform
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse

import requests
import yaml

from src.db.models import GitHubImportedApp
from src.models import App
from src.parsers import DockerComposeParser


logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"
RAW_GITHUB_BASE = "https://raw.githubusercontent.com"
IMPORT_SOURCE_NAME = "GitHub Imports"

# Safe (linear-time) image patterns: avoid `[^>]+` / `[^\]]*` which allow
# `<` / `[` / `(` inside the match and backtrack quadratically on hostile
# inputs (CodeQL py/polynomial-redos). See dockerhub_import for rationale.
_MARKDOWN_IMAGE_RE = re.compile(r"!\[([^\[\]]*)\]\(([^()\s]+)\)")
_HTML_IMG_TAG_RE = re.compile(r"<img\b([^<>]*)>", re.IGNORECASE)
_HTML_ATTR_SRC_RE = re.compile(
    r"""\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""", re.IGNORECASE
)
_HTML_ATTR_ALT_RE = re.compile(
    r"""\balt\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE
)
_HTML_ATTR_WIDTH_RE = re.compile(
    r"""\bwidth\s*=\s*(?:"(\d+)(?:px)?"|'(\d+)(?:px)?'|(\d+))""", re.IGNORECASE
)
_HTML_ATTR_HEIGHT_RE = re.compile(
    r"""\bheight\s*=\s*(?:"(\d+)(?:px)?"|'(\d+)(?:px)?'|(\d+))""", re.IGNORECASE
)
_MAX_SCAN_CHARS = 50000
_MAX_PROBE_CANDIDATES = 15
_MAX_PROBE_BYTES = 65536
_PROBE_TIMEOUT_SECONDS = 3

_IGNORED_IMAGE_FRAGMENTS = (
    "shields.io",
    "badgen.net",
    "codecov.io",
    "coveralls.io",
    "star-history",
    "contrib.rocks",
    "opencollective.com",
    "buymeacoffee.com",
    "ko-fi.com",
    "patreon.com",
    "run-button",
    "railway.com/button",
    "vercel.com/button",
    "deploy-to-",
    "badge.svg",
    "/badge",
)

_LOGO_SUBSTRINGS = (
    "logo",
    "favicon",
    "avatar",
    "badge",
    "wordmark",
    "emblem",
    "sponsor",
    "buymeacoffee",
)
_LOGO_TOKENS = {"icon", "icons", "button", "logo", "badge", "avatar"}
_SCREENSHOT_SUBSTRINGS = (
    "screenshot",
    "preview",
    "dashboard",
    "showcase",
    "interface",
    "overview",
)
_SCREENSHOT_TOKENS = {"screen", "demo", "ui", "screenshot", "preview", "dashboard"}


class GitHubImportError(ValueError):
    """Raised when a repository cannot be imported."""


class GitHubAppImporter:
    """Imports GitHub repositories into App objects."""

    def __init__(self, session: Optional[requests.Session] = None):
        self.session = session or requests.Session()
        self._manifest_cache: Dict[str, List[str]] = {}
        token = self.session.headers.get("Authorization")
        if not token:
            import os

            github_token = os.getenv("GITHUB_TOKEN")
            if github_token:
                self.session.headers["Authorization"] = "Bearer " + github_token
        self.session.headers.setdefault("Accept", "application/vnd.github+json")
        self.session.headers.setdefault("User-Agent", "container-appstore-importer")

    def import_repository(self, repository_url: str) -> Tuple[App, Dict[str, Any]]:
        owner, repo = self.parse_repository_url(repository_url)
        repo_meta, metadata_source = self._get_repo_metadata_with_fallback(repository_url, owner, repo)
        default_branch = repo_meta["default_branch"]
        file_listing_source = "github-api"
        file_read_source = "raw-github"

        checkout_dir = None
        try:
            try:
                tree = self._get_json(f"/repos/{owner}/{repo}/git/trees/{default_branch}?recursive=1")
                file_paths = [
                    item["path"]
                    for item in tree.get("tree", [])
                    if item.get("type") == "blob" and isinstance(item.get("path"), str)
                ]

                def read_file(path: str) -> str:
                    return self._fetch_raw_file(owner, repo, default_branch, path)

            except GitHubImportError:
                checkout_dir = self._clone_repository_snapshot(repository_url, default_branch)
                file_paths = self._list_repository_files(checkout_dir)
                file_listing_source = "git-fallback"
                file_read_source = "git-fallback"

                def read_file(path: str) -> str:
                    return (checkout_dir / path).read_text(encoding="utf-8")

            compose_path = self._select_compose_path(file_paths)
            dockerfile_path = self._select_dockerfile_path(file_paths) if not compose_path else None
            readme_path = self._select_readme_path(file_paths)

            docker_dir_fallback = False
            if not compose_path and not dockerfile_path:
                # Explicit fallback: look inside the repo's docker/ folder.
                compose_path, dockerfile_path = self._select_docker_dir_fallback(file_paths)
                docker_dir_fallback = bool(compose_path or dockerfile_path)

            if not compose_path and not dockerfile_path:
                raise GitHubImportError("No docker-compose file or Dockerfile found")

            readme_content = read_file(readme_path) if readme_path else ""
            readme_candidates = self._extract_readme_image_candidates(
                readme_content, owner, repo, default_branch, readme_path
            )
            screenshot_links = self._rank_readme_screenshots(readme_candidates)[:3]
            tree_images = self._extract_tree_images(file_paths, owner, repo, default_branch)
            icon_url = self._select_icon_candidate(
                tree_images, readme_candidates, repo_meta["owner"].get("avatar_url")
            )

            metadata = self._build_metadata(
                repository_url,
                repo_meta,
                [],
                icon_override=icon_url,
                screenshot_links_override=screenshot_links,
            )

            if compose_path:
                compose_content = read_file(compose_path)
                compose_content = self._enrich_compose_metadata(compose_content, metadata)
            else:
                dockerfile_content = read_file(dockerfile_path)
                compose_content = self._build_compose_from_dockerfile(
                    repo_meta=repo_meta,
                    repository_url=repository_url,
                    dockerfile_path=dockerfile_path,
                    dockerfile_content=dockerfile_content,
                    metadata=metadata,
                )

            app_id = self._build_app_id(owner, repo)
            app = DockerComposeParser.parse_compose_content(
                compose_content=compose_content,
                app_id=app_id,
                repository_source=IMPORT_SOURCE_NAME,
                source_url=repository_url,
                homepage=metadata.get("homepage"),
            )
            if not app:
                raise GitHubImportError("Generated compose file could not be parsed")

            if not app.title:
                app.title = metadata["title"]
            if not app.description:
                app.description = metadata["description"]
            if not app.icon:
                app.icon = metadata["icon"]
            if not app.thumbnail:
                app.thumbnail = metadata["thumbnail"]
            if not app.developer or app.developer == "Unknown":
                app.developer = metadata["developer"]
            if not app.category or app.category == "Other":
                app.category = metadata["category"]
            app.screenshot_links = metadata["screenshot_links"]
            app.tags = list(dict.fromkeys((app.tags or []) + metadata["tags"]))
            app.source_url = repository_url
            app.homepage = metadata.get("homepage") or self._normalize_homepage_url(app.homepage)
            app.source_type = "dockerfile" if dockerfile_path and not compose_path else "compose"
            if docker_dir_fallback:
                import_strategy = "docker-dir-fallback"
            elif dockerfile_path and not compose_path:
                import_strategy = "dockerfile-fallback"
            elif file_listing_source == "git-fallback":
                import_strategy = "git-fallback"
            else:
                import_strategy = "github-api"
            app.import_debug = {
                "metadata_source": metadata_source,
                "file_listing_source": file_listing_source,
                "file_read_source": file_read_source,
                "compose_path": compose_path,
                "dockerfile_path": dockerfile_path,
                "docker_dir_fallback": docker_dir_fallback,
                "import_strategy": import_strategy,
            }
            self._populate_architecture_metadata(app)

            return app, {
                "source_url": repository_url,
                "repo_full_name": repo_meta["full_name"],
                "default_branch": default_branch,
                "compose_path": compose_path,
                "dockerfile_path": dockerfile_path,
            }
        finally:
            if checkout_dir:
                shutil.rmtree(checkout_dir, ignore_errors=True)

    @staticmethod
    def parse_repository_url(repository_url: str) -> Tuple[str, str]:
        parsed = urlparse(repository_url.strip())
        if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != "github.com":
            raise GitHubImportError("Only GitHub repository URLs are supported")

        parts = [part for part in parsed.path.strip("/").split("/") if part]
        if len(parts) < 2:
            raise GitHubImportError("Invalid GitHub repository URL")

        owner = parts[0]
        repo = parts[1]
        if repo.endswith(".git"):
            repo = repo[:-4]

        return owner, repo

    @staticmethod
    def normalize_repository_url(repository_url: str) -> str:
        """Return a canonical GitHub repository URL used for duplicate detection.

        Treats trailing slashes, ``.git`` suffixes, scheme/host case and
        query/fragment as equivalent so ``https://github.com/Owner/Repo``,
        ``https://github.com/owner/repo.git/`` and ``github.com/owner/repo``
        all resolve to the same key.
        """
        owner, repo = GitHubAppImporter.parse_repository_url(repository_url)
        return f"https://github.com/{owner.lower()}/{repo.lower()}"

    @staticmethod
    def _build_app_id(owner: str, repo: str) -> str:
        raw = f"github-{owner}-{repo}".lower()
        return re.sub(r"[^a-z0-9-]+", "-", raw).strip("-")

    @staticmethod
    def normalize_architecture(raw_architecture: Optional[str], variant: Optional[str] = None) -> Optional[str]:
        if not raw_architecture:
            return None

        arch = raw_architecture.lower().strip()
        variant_value = (variant or "").lower().strip()

        if arch in {"unknown", "n/a"}:
            return None

        if arch in {"x86_64", "amd64"}:
            return "amd64"
        if arch in {"aarch64", "arm64"}:
            return "arm64"
        if arch == "arm":
            if variant_value in {"v7", "7"}:
                return "arm/v7"
            if variant_value in {"v6", "6"}:
                return "arm/v6"
            return "arm"
        if arch in {"386", "i386"}:
            return "386"

        return arch

    @classmethod
    def host_architecture(cls) -> str:
        return cls.normalize_architecture(platform.machine()) or "amd64"

    def check_repository_status(self, repository_url: str, timeout: int = 10) -> Dict[str, Any]:
        """Check whether a GitHub repository exists or returns 404 Not Found.

        Uses the GitHub REST API when a token is configured (falling back to the
        web URL on 403/429 rate-limit responses), or ``HEAD https://github.com/...``
        when unauthenticated to avoid the 60 req/hr API rate limit.
        Only an explicit HTTP 404 is reported as ``not_found``; transient network
        errors, timeouts, or 403/429/5xx responses are reported as ``error``.
        """
        try:
            owner, repo = self.parse_repository_url(repository_url)
        except GitHubImportError as exc:
            logger.warning("Invalid GitHub repository URL %s: %s", repository_url, exc)
            return {"status": "error", "http_status": None, "error": "Invalid GitHub repository URL"}

        if self.session.headers.get("Authorization"):
            try:
                api_resp = self.session.get(
                    f"{GITHUB_API_BASE}/repos/{owner}/{repo}",
                    timeout=timeout,
                )
                if api_resp.status_code == 200:
                    return {"status": "ok", "http_status": 200, "error": None}
                if api_resp.status_code == 404:
                    return {
                        "status": "not_found",
                        "http_status": 404,
                        "error": "Repository not found (404)",
                    }
                if api_resp.status_code == 403:
                    remaining = api_resp.headers.get("X-RateLimit-Remaining")
                    message = ""
                    try:
                        message = (api_resp.json() or {}).get("message", "")
                    except Exception:
                        message = ""
                    is_rate_limited = remaining == "0" or "rate limit" in message.lower()
                    if not is_rate_limited:
                        return {
                            "status": "error",
                            "http_status": 403,
                            "error": "GitHub API returned 403 (forbidden); token may lack access to this repo",
                        }
                elif api_resp.status_code != 429:
                    return {
                        "status": "error",
                        "http_status": api_resp.status_code,
                        "error": f"GitHub API returned status {api_resp.status_code}",
                    }
            except requests.RequestException as exc:
                logger.warning("GitHub API status check failed for %s/%s: %s", owner, repo, exc)
                return {"status": "error", "http_status": None, "error": "GitHub API request failed"}

        web_url = f"https://github.com/{owner}/{repo}"
        try:
            for attempt in range(2):
                head_fn = getattr(self.session, "head", None)
                if callable(head_fn):
                    web_resp = head_fn(web_url, allow_redirects=True, timeout=timeout)
                else:
                    web_resp = None

                if web_resp is None or web_resp.status_code == 405:
                    web_resp = self.session.get(
                        web_url, allow_redirects=True, timeout=timeout, stream=True
                    )
                    close_fn = getattr(web_resp, "close", None)
                    if callable(close_fn):
                        close_fn()

                if web_resp.status_code == 200:
                    return {"status": "ok", "http_status": 200, "error": None}
                if web_resp.status_code == 404:
                    return {
                        "status": "not_found",
                        "http_status": 404,
                        "error": "Repository not found (404)",
                    }
                if web_resp.status_code in (429, 503) and attempt == 0:
                    retry_after_raw = (getattr(web_resp, "headers", None) or {}).get("Retry-After")
                    try:
                        delay = min(max(float(retry_after_raw), 1.0), 8.0) if retry_after_raw else 3.0
                    except (TypeError, ValueError):
                        delay = 3.0
                    time.sleep(delay)
                    continue

                return {
                    "status": "error",
                    "http_status": web_resp.status_code,
                    "error": f"GitHub returned status {web_resp.status_code}",
                }
        except requests.RequestException as exc:
            logger.warning("GitHub web status check failed for %s/%s: %s", owner, repo, exc)
            return {"status": "error", "http_status": None, "error": "Repository check request failed"}

    def _get_json(self, path: str) -> Dict[str, Any]:
        response = self.session.get(f"{GITHUB_API_BASE}{path}", timeout=20)
        if response.status_code == 404:
            raise GitHubImportError("GitHub repository or file metadata not found")
        if response.status_code >= 400:
            raise GitHubImportError(f"GitHub API request failed with status {response.status_code}")
        return response.json()

    def _get_repo_metadata_with_fallback(self, repository_url: str, owner: str, repo: str) -> Tuple[Dict[str, Any], str]:
        try:
            return self._get_json(f"/repos/{owner}/{repo}"), "github-api"
        except GitHubImportError as exc:
            logger.info(f"Falling back to git/html metadata for {repository_url}: {exc}")

        default_branch = self._git_default_branch(repository_url)
        html_metadata = self._scrape_repository_metadata(repository_url)
        return ({
            "name": repo,
            "full_name": f"{owner}/{repo}",
            "default_branch": default_branch,
            "description": html_metadata.get("description") or f"Imported from {owner}/{repo}",
            "homepage": html_metadata.get("homepage") or "",
            "topics": html_metadata.get("topics") or [],
            "owner": {
                "login": owner,
                "avatar_url": html_metadata.get("avatar_url"),
            },
        }, "html-fallback")

    @staticmethod
    def _git_default_branch(repository_url: str) -> str:
        try:
            result = subprocess.run(
                ["git", "ls-remote", "--symref", repository_url, "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            )
        except Exception:
            return "main"

        for line in result.stdout.splitlines():
            if line.startswith("ref: ") and "\tHEAD" in line:
                ref = line.split()[1]
                return ref.rsplit("/", 1)[-1]
        return "main"

    def _scrape_repository_metadata(self, repository_url: str) -> Dict[str, Any]:
        try:
            response = self.session.get(repository_url, timeout=20)
        except Exception:
            return {}

        if response.status_code >= 400:
            return {}

        html = response.text
        description = self._extract_meta_content(html, "og:description") or self._extract_meta_name(html, "description")
        title = self._extract_meta_content(html, "og:title")
        image = self._extract_meta_content(html, "og:image")
        homepage = self._extract_homepage_from_html(html) or ""
        topics = self._extract_topics_from_html(html)

        return {
            "title": title,
            "description": description,
            "avatar_url": image,
            "homepage": homepage,
            "topics": topics,
        }

    @staticmethod
    def _normalize_homepage_url(url: Optional[str]) -> Optional[str]:
        """Normalize and validate an external homepage URL."""
        if not url or not isinstance(url, str):
            return None
        cleaned = url.strip()
        if not cleaned:
            return None
        parsed = urlparse(cleaned)
        if parsed.scheme:
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
                return None
            return cleaned
        cleaned = f"https://{cleaned.lstrip('/')}"
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            return None
        return cleaned

    @classmethod
    def _extract_homepage_from_html(cls, html: str) -> Optional[str]:
        """Extract repository homepage URL from GitHub HTML About sidebar."""
        scan = html[:1_000_000]
        json_match = re.search(
            r'"sidebarAbout(?:Data)?"\s*:\s*\{[^{}]*?"website"\s*:\s*"((?:\\.|[^"\\])*)"',
            scan,
        )
        if json_match:
            try:
                raw_url = json.loads(f'"{json_match.group(1)}"')
            except json.JSONDecodeError:
                raw_url = json_match.group(1)
            normalized = cls._normalize_homepage_url(raw_url)
            if normalized:
                return normalized

        link_match = re.search(
            r'<span\b[^>]*\bclass=["\'][^"\']*\bwebsiteLink(?:__|\b)[^"\']*["\'][^>]*>.*?<a\b[^>]*\bhref=["\']([^"\']+)["\']',
            scan,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if link_match:
            return cls._normalize_homepage_url(link_match.group(1))
        return None

    @staticmethod
    def _extract_topics_from_html(html: str) -> List[str]:
        """Extract repository topic tags from GitHub HTML About sidebar."""
        scan = html[:1_000_000]
        topics: List[str] = []

        decoder = json.JSONDecoder()
        for match in re.finditer(r'"sidebarAbout(?:Data)?"\s*:\s*(?=\{)', scan):
            try:
                sidebar_obj, _ = decoder.raw_decode(scan, match.end())
            except (json.JSONDecodeError, RecursionError):
                continue
            if not isinstance(sidebar_obj, dict):
                continue
            parsed_topics = sidebar_obj.get("topics")
            if isinstance(parsed_topics, list):
                for item in parsed_topics:
                    if isinstance(item, dict) and isinstance(item.get("name"), str):
                        name = item["name"].strip()
                        if name:
                            topics.append(name)
                if topics:
                    break

        if not topics:
            for match in re.finditer(r'<a\b[^>]*\bhref=["\']/topics/([^"\'?#/]+)["\'][^>]*>', scan, flags=re.IGNORECASE):
                slug = match.group(1).strip()
                if slug:
                    topics.append(slug)

        return list(dict.fromkeys(topics))

    @staticmethod
    def _extract_meta_content(html: str, property_name: str) -> Optional[str]:
        pattern = rf'<meta\b[^<>]*?\bproperty=["\']{re.escape(property_name)}["\'][^<>]*?\bcontent=["\']([^"\']+)["\']'
        match = re.search(pattern, html[:_MAX_SCAN_CHARS], flags=re.IGNORECASE)
        return match.group(1).strip() if match else None

    @staticmethod
    def _extract_meta_name(html: str, name: str) -> Optional[str]:
        pattern = rf'<meta\b[^<>]*?\bname=["\']{re.escape(name)}["\'][^<>]*?\bcontent=["\']([^"\']+)["\']'
        match = re.search(pattern, html[:_MAX_SCAN_CHARS], flags=re.IGNORECASE)
        return match.group(1).strip() if match else None

    @staticmethod
    def _clone_repository_snapshot(repository_url: str, branch: str):
        checkout_dir = tempfile.mkdtemp(prefix="appstore-github-import-")
        try:
            subprocess.run(
                [
                    "git",
                    "clone",
                    "--depth",
                    "1",
                    "--branch",
                    branch,
                    repository_url,
                    checkout_dir,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as exc:
            shutil.rmtree(checkout_dir, ignore_errors=True)
            stderr = (exc.stderr or "").strip() or (exc.stdout or "").strip()
            # Log full git output server-side only; return a generic
            # user-facing message to avoid exposing internal paths/details.
            logger.warning("GitHub import clone failed for %s: %s", repository_url, stderr)
            raise GitHubImportError("Could not clone repository snapshot")

        from pathlib import Path

        return Path(checkout_dir)

    @staticmethod
    def _list_repository_files(checkout_dir) -> List[str]:
        files = []
        for entry in checkout_dir.rglob("*"):
            if not entry.is_file():
                continue
            relative = entry.relative_to(checkout_dir).as_posix()
            if relative == ".git" or relative.startswith(".git/"):
                continue
            files.append(relative)
        return files

    def _fetch_raw_file(self, owner: str, repo: str, branch: str, path: str) -> str:
        response = self.session.get(
            f"{RAW_GITHUB_BASE}/{owner}/{repo}/{branch}/{path}",
            timeout=20,
        )
        if response.status_code == 404:
            raise GitHubImportError(f"File not found: {path}")
        if response.status_code >= 400:
            raise GitHubImportError(f"Could not fetch {path} (status {response.status_code})")
        return response.text

    @staticmethod
    def _select_readme_path(file_paths: List[str]) -> Optional[str]:
        root_candidates = [path for path in file_paths if path.lower() in {"readme.md", "readme.mdx"}]
        if root_candidates:
            return sorted(root_candidates)[0]

        candidates = [path for path in file_paths if path.split("/")[-1].lower() in {"readme.md", "readme.mdx"}]
        if not candidates:
            return None

        return sorted(candidates, key=lambda path: (path.count("/"), path.lower()))[0]

    @staticmethod
    def _select_compose_path(file_paths: List[str]) -> Optional[str]:
        candidates = [path for path in file_paths if GitHubAppImporter._is_compose_candidate(path)]
        if not candidates:
            return None

        def score(path: str) -> Tuple[int, int, int, str]:
            lowered = path.lower()
            penalty = 0
            noisy_segments = ("test", "tests", "dev", "docs", "example", "examples", ".github")
            if any(segment in lowered.split("/") for segment in noisy_segments):
                penalty += 10
            basename = path.split("/")[-1].lower()
            preferred_names = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
            if basename in preferred_names:
                name_penalty = preferred_names.index(basename)
            elif "compose" in basename and basename.endswith((".yml", ".yaml")):
                name_penalty = 10
            elif basename.endswith((".yml", ".yaml")) and "docker" in basename:
                name_penalty = 20
            elif GitHubAppImporter._is_in_docker_dir(path):
                name_penalty = 25
            else:
                name_penalty = 30
            return (penalty, name_penalty, path.count("/"), lowered)

        return sorted(candidates, key=score)[0]

    @staticmethod
    def _is_in_docker_dir(path: str) -> bool:
        """True if the file lives inside a dedicated docker folder.

        Covers ``docker/``, ``.docker/``, ``docker-custom/``, etc. so repos
        like ``node-red/node-red-docker`` (Dockerfiles under ``.docker/`` and
        ``docker-custom/``) are detected even with non-standard file names.
        """
        docker_dirs = {"docker", ".docker", "docker-custom", "dockerfiles", "containers", "compose"}
        return any(segment in docker_dirs for segment in path.lower().split("/")[:-1])

    @staticmethod
    def _is_compose_candidate(path: str) -> bool:
        basename = path.split("/")[-1].lower()
        if basename in {"docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"}:
            return True
        if not basename.endswith((".yml", ".yaml")):
            return False
        if ".github" in [segment for segment in path.lower().split("/")]:
            return False
        extension = ".yaml" if basename.endswith(".yaml") else ".yml"
        stem = basename[: -len(extension)]
        tokens = {token for token in re.split(r"[._\-\s]+", stem) if token}
        if "compose" in tokens or "stack" in tokens:
            return True
        # Generic *.yml/*.yaml inside a dedicated docker folder (e.g.
        # ``docker/app.yml``) is treated as a compose candidate with lower
        # priority than standard names.
        if GitHubAppImporter._is_in_docker_dir(path):
            return True
        return False

    @staticmethod
    def _docker_dir_paths(file_paths: List[str]) -> List[str]:
        """Files living inside a folder literally named ``docker/``.

        Matches the segment case-insensitively at any depth (``docker/...``,
        ``some/nested/docker/...``) so repos that keep their containers under
        a dedicated ``docker`` directory are covered.
        """
        return [
            path
            for path in file_paths
            if "docker" in [segment.lower() for segment in path.split("/")[:-1]]
        ]

    @staticmethod
    def _select_docker_dir_fallback(file_paths: List[str]) -> Tuple[Optional[str], Optional[str]]:
        """Explicit fallback: search inside the repo's ``docker/`` folder.

        Used when the standard selectors find nothing. Inside ``docker/`` the
        naming net is wider on purpose:
        - compose: any ``*.yml``/``*.yaml`` (excluding ``.github``)
        - dockerfile: any file whose name contains ``dockerfile`` or
          ``containerfile`` (case-insensitive)
        """
        docker_files = GitHubAppImporter._docker_dir_paths(file_paths)
        if not docker_files:
            return None, None

        compose_candidates = [
            path
            for path in docker_files
            if path.split("/")[-1].lower().endswith((".yml", ".yaml"))
            and ".github" not in [segment.lower() for segment in path.split("/")]
        ]
        compose_path = GitHubAppImporter._select_compose_path(compose_candidates) if compose_candidates else None

        dockerfile_candidates = [
            path
            for path in docker_files
            if "dockerfile" in path.split("/")[-1].lower()
            or "containerfile" in path.split("/")[-1].lower()
        ]
        dockerfile_path = None
        if not compose_path and dockerfile_candidates:
            dockerfile_path = GitHubAppImporter._select_dockerfile_path(dockerfile_candidates)
            if dockerfile_path is None:
                # Widest net: basename contains dockerfile/containerfile but
                # with unusual separators — pick the shallowest one.
                dockerfile_path = sorted(dockerfile_candidates, key=lambda p: (p.count("/"), p.lower()))[0]

        return compose_path, dockerfile_path

    @staticmethod
    def _is_dockerfile_candidate(path: str) -> bool:
        basename_lower = path.split("/")[-1].lower()
        if basename_lower in {"dockerfile", "containerfile"}:
            return True
        for base in ("dockerfile", "containerfile"):
            if basename_lower.startswith((f"{base}.", f"{base}-", f"{base}_")):
                return True
            if basename_lower.endswith((f".{base}", f"-{base}", f"_{base}")):
                return True
        # Any file with "dockerfile" in the name inside a dedicated docker
        # folder (e.g. ``docker/Dockerfile.prod`` already covered above, but
        # also ``docker/build`` variants) — keep it conservative: the name
        # must still mention dockerfile/containerfile.
        return False

    @staticmethod
    def _select_dockerfile_path(file_paths: List[str]) -> Optional[str]:
        candidates = [
            path
            for path in file_paths
            if GitHubAppImporter._is_dockerfile_candidate(path)
        ]
        if not candidates:
            return None

        def score(path: str) -> Tuple[int, int, int, int, str]:
            lowered = path.lower()
            penalty = 0
            noisy_segments = ("test", "tests", "dev", "docs", "example", "examples", ".github")
            if any(segment in lowered.split("/") for segment in noisy_segments):
                penalty += 10
            basename_lower = path.split("/")[-1].lower()
            if basename_lower in {"dockerfile", "containerfile"}:
                name_penalty = 0
            elif basename_lower.startswith(("dockerfile", "containerfile")):
                name_penalty = 1
            else:
                name_penalty = 2
            containerfile_penalty = 1 if "containerfile" in basename_lower else 0
            return (penalty, name_penalty, containerfile_penalty, path.count("/"), lowered)

        return sorted(candidates, key=score)[0]

    @staticmethod
    def _extract_readme_image_candidates(
        readme_content: str,
        owner: str,
        repo: str,
        branch: str,
        readme_path: Optional[str],
    ) -> List[Dict[str, Any]]:
        if not readme_content:
            return []

        text = readme_content[:_MAX_SCAN_CHARS]
        base_dir = ""
        if readme_path and "/" in readme_path:
            base_dir = readme_path.rsplit("/", 1)[0]

        raw_matches: List[Tuple[int, str, str, Optional[int], Optional[int]]] = []
        for match in _MARKDOWN_IMAGE_RE.finditer(text):
            raw_matches.append((match.start(), match.group(2), match.group(1).strip(), None, None))

        for match in _HTML_IMG_TAG_RE.finditer(text):
            attrs = match.group(1)
            src_match = _HTML_ATTR_SRC_RE.search(attrs)
            if not src_match:
                continue
            src = next((g for g in src_match.groups() if g is not None), "")
            alt_match = _HTML_ATTR_ALT_RE.search(attrs)
            alt = next((g for g in alt_match.groups() if g is not None), "").strip() if alt_match else ""
            width_match = _HTML_ATTR_WIDTH_RE.search(attrs)
            width = int(next(g for g in width_match.groups() if g is not None)) if width_match else None
            height_match = _HTML_ATTR_HEIGHT_RE.search(attrs)
            height = int(next(g for g in height_match.groups() if g is not None)) if height_match else None
            raw_matches.append((match.start(), src, alt, width, height))

        raw_matches.sort(key=lambda item: item[0])

        candidates: List[Dict[str, Any]] = []
        seen_urls: Set[str] = set()
        for index, (_, image_url, alt, width, height) in enumerate(raw_matches):
            cleaned = GitHubAppImporter._normalize_asset_url(image_url, owner, repo, branch, base_dir)
            if not cleaned or cleaned in seen_urls:
                continue
            lowered = cleaned.lower()
            if any(fragment in lowered for fragment in _IGNORED_IMAGE_FRAGMENTS):
                continue
            seen_urls.add(cleaned)
            candidates.append(
                {
                    "url": cleaned,
                    "alt": alt,
                    "width": width,
                    "height": height,
                    "index": index,
                }
            )

        return candidates

    @staticmethod
    def _extract_readme_images(
        readme_content: str,
        owner: str,
        repo: str,
        branch: str,
        readme_path: Optional[str],
    ) -> List[str]:
        candidates = GitHubAppImporter._extract_readme_image_candidates(
            readme_content, owner, repo, branch, readme_path
        )
        return [item["url"] for item in candidates]

    @staticmethod
    def _is_logo_candidate(url: str, alt: str = "") -> bool:
        path = urlparse(url).path.lower()
        combined = f"{path} {alt.lower()}"
        if any(sub in combined for sub in _LOGO_SUBSTRINGS):
            return True
        tokens = set(re.split(r"[^a-z0-9]+", combined))
        return bool(tokens & _LOGO_TOKENS)

    @staticmethod
    def _has_screenshot_keyword(url: str, alt: str = "") -> bool:
        path = urlparse(url).path.lower()
        combined = f"{path} {alt.lower()}"
        if any(sub in combined for sub in _SCREENSHOT_SUBSTRINGS):
            return True
        tokens = set(re.split(r"[^a-z0-9]+", combined))
        return bool(tokens & _SCREENSHOT_TOKENS)

    @staticmethod
    def _parse_image_dimensions(data: bytes, content_type: str = "") -> Optional[Tuple[int, int]]:
        if not data:
            return None

        # PNG
        if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
            width, height = struct.unpack(">II", data[16:24])
            if width > 0 and height > 0:
                return width, height

        # GIF
        if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
            width, height = struct.unpack("<HH", data[6:10])
            if width > 0 and height > 0:
                return width, height

        # WebP
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
            chunk = data[12:16]
            if chunk == b"VP8 ":
                width, height = struct.unpack("<HH", data[26:30])
                width &= 0x3FFF
                height &= 0x3FFF
                if width > 0 and height > 0:
                    return width, height
            elif chunk == b"VP8L" and len(data) >= 25:
                b0, b1, b2, b3 = data[21:25]
                width = 1 + (((b1 & 0x3F) << 8) | b0)
                height = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
                if width > 0 and height > 0:
                    return width, height
            elif chunk == b"VP8X":
                width = 1 + int.from_bytes(data[24:27], "little")
                height = 1 + int.from_bytes(data[27:30], "little")
                if width > 0 and height > 0:
                    return width, height

        # JPEG
        if data.startswith(b"\xff\xd8"):
            pos = 2
            length = len(data)
            while pos + 4 <= length:
                if data[pos] != 0xFF:
                    pos += 1
                    continue
                while pos < length and data[pos] == 0xFF:
                    pos += 1
                if pos >= length:
                    break
                marker = data[pos]
                pos += 1
                if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                    continue
                if pos + 2 > length:
                    break
                seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
                if seg_len < 2:
                    break
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    if pos + 7 <= length:
                        height, width = struct.unpack(">HH", data[pos + 3 : pos + 7])
                        if width > 0 and height > 0:
                            return width, height
                    break
                pos += seg_len

        # SVG
        if "svg" in content_type.lower() or b"<svg" in data[:1024].lower():
            head = data[:2048].decode("utf-8", errors="ignore")
            vb_match = re.search(
                r'viewBox\s*=\s*["\']\s*[-0-9.]+\s+[-0-9.]+\s+([0-9.]+)\s+([0-9.]+)\s*["\']',
                head,
                re.IGNORECASE,
            )
            if vb_match:
                w = int(float(vb_match.group(1)))
                h = int(float(vb_match.group(2)))
                if w > 0 and h > 0:
                    return w, h
            w_match = _HTML_ATTR_WIDTH_RE.search(head)
            h_match = _HTML_ATTR_HEIGHT_RE.search(head)
            if w_match and h_match:
                w = int(next(g for g in w_match.groups() if g is not None))
                h = int(next(g for g in h_match.groups() if g is not None))
                if w > 0 and h > 0:
                    return w, h

        return None

    @staticmethod
    def _is_safe_probe_url(url: str) -> bool:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in {"http", "https"} or not host:
            return False
        if (
            host in {"raw.githubusercontent.com", "github.com", "githubusercontent.com"}
            or host.endswith(".githubusercontent.com")
        ):
            return True
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            addr_info = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            return False
        if not addr_info:
            return False
        for _, _, _, _, sockaddr in addr_info:
            ip_str = sockaddr[0].split("%")[0]
            try:
                ip = ipaddress.ip_address(ip_str)
            except ValueError:
                return False
            if (
                not ip.is_global
                or ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_multicast
                or ip.is_reserved
                or ip.is_unspecified
            ):
                return False
        return True

    def _probe_image_dimensions(self, url: str) -> Optional[Tuple[int, int]]:
        current_url = url
        for _ in range(3):
            if not self._is_safe_probe_url(current_url):
                return None

            try:
                response = self.session.get(
                    current_url,
                    headers={"Range": f"bytes=0-{_MAX_PROBE_BYTES - 1}"},
                    stream=True,
                    timeout=_PROBE_TIMEOUT_SECONDS,
                    allow_redirects=False,
                )
            except Exception:
                return None

            try:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")
                    if not location:
                        return None
                    current_url = urljoin(current_url, location)
                    continue
                if response.status_code not in (200, 206):
                    return None
                content_type = response.headers.get("Content-Type", "")
                chunks: List[bytes] = []
                total = 0
                for chunk in response.iter_content(chunk_size=16384):
                    if not chunk:
                        continue
                    chunks.append(chunk)
                    total += len(chunk)
                    if total >= _MAX_PROBE_BYTES:
                        break
                data = b"".join(chunks)[:_MAX_PROBE_BYTES]
                return self._parse_image_dimensions(data, content_type)
            except Exception:
                return None
            finally:
                response.close()

        return None

    def _rank_readme_screenshots(self, candidates: List[Dict[str, Any]]) -> List[str]:
        if not candidates:
            return []

        probed_count = 0
        scored: List[Tuple[float, str]] = []

        for item in candidates:
            url = item["url"]
            alt = item.get("alt") or ""
            lower_path = urlparse(url).path.lower()
            is_svg_or_ico = lower_path.endswith((".svg", ".ico"))
            is_logo = self._is_logo_candidate(url, alt)

            width = item.get("width")
            height = item.get("height")
            if (width is None or height is None) and not is_svg_or_ico and not is_logo and probed_count < _MAX_PROBE_CANDIDATES:
                probed_count += 1
                dims = self._probe_image_dimensions(url)
                if dims:
                    width, height = dims

            if is_svg_or_ico or is_logo:
                continue

            if width and height:
                area = width * height
                aspect = width / max(height, 1)
                if width < 300 or height < 150 or area < 60_000:
                    continue
                if aspect > 6.0 or aspect < 0.33:
                    continue
                score = min(area, 2_500_000) / 10_000.0
                if 1.1 <= aspect <= 2.8:
                    score += 25.0
            else:
                score = 10.0

            if self._has_screenshot_keyword(url, alt):
                score += 20.0
            if lower_path.endswith((".png", ".jpg", ".jpeg", ".webp")):
                score += 5.0

            score -= 0.01 * item.get("index", 0)
            scored.append((score, url))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [url for _, url in scored]

    @staticmethod
    def _extract_tree_images(
        file_paths: List[str],
        owner: str,
        repo: str,
        branch: str,
    ) -> List[str]:
        candidates = []
        ignored_segments = {"node_modules", ".github", "vendor", "dist", "build"}
        image_extensions = (".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif")

        for path in file_paths:
            lowered = path.lower()
            if not lowered.endswith(image_extensions):
                continue
            if any(segment in ignored_segments for segment in lowered.split("/")):
                continue
            if any(fragment in lowered for fragment in ("badge", "star-history", "contrib", "button", "favicon", "icons.")):
                continue

            score = 100
            if any(keyword in lowered for keyword in ("logo", "icon", "banner", "cover")):
                score -= 40
            if any(keyword in lowered for keyword in ("screenshot", "screen", "preview", "dashboard")):
                score -= 25
            if lowered.endswith(".svg"):
                score -= 5
            score += path.count("/")

            candidates.append(
                (
                    score,
                    f"{RAW_GITHUB_BASE}/{owner}/{repo}/{branch}/{path}",
                )
            )

        return [url for _, url in sorted(candidates, key=lambda item: (item[0], item[1]))[:8]]

    @staticmethod
    def _select_icon_candidate(
        tree_images: List[str],
        readme_candidates: List[Dict[str, Any]],
        owner_avatar: Optional[str] = None,
    ) -> Optional[str]:
        for url in tree_images:
            if GitHubAppImporter._is_logo_candidate(url):
                return url
        for item in readme_candidates:
            if GitHubAppImporter._is_logo_candidate(item["url"], item.get("alt") or ""):
                return item["url"]
            w = item.get("width")
            h = item.get("height")
            if w and h and (w < 300 or h < 150 or w * h < 60_000):
                return item["url"]
        if tree_images:
            return tree_images[0]
        return owner_avatar

    @staticmethod
    def _merge_image_candidates(
        readme_images: List[str],
        tree_images: List[str],
        readme_candidates: Optional[List[Dict[str, Any]]] = None,
    ) -> List[str]:
        icon_url = GitHubAppImporter._select_icon_candidate(
            tree_images, readme_candidates or [], None
        )
        merged: List[str] = []
        if icon_url:
            merged.append(icon_url)
        for image_url in readme_images[:3]:
            if image_url not in merged:
                merged.append(image_url)
        return merged

    @staticmethod
    def _normalize_asset_url(
        image_url: str,
        owner: str,
        repo: str,
        branch: str,
        base_dir: str,
    ) -> Optional[str]:
        cleaned = image_url.strip().strip("<>").strip().replace("\\", "/")
        if not cleaned:
            return None

        parsed = urlparse(cleaned)
        if parsed.scheme in {"http", "https"}:
            if parsed.netloc.lower() == "github.com" and "/blob/" in parsed.path:
                path_parts = parsed.path.strip("/").split("/")
                if len(path_parts) >= 5:
                    return f"{RAW_GITHUB_BASE}/{path_parts[0]}/{path_parts[1]}/{path_parts[3]}/{'/'.join(path_parts[4:])}"
            return cleaned

        relative_path = cleaned.lstrip("./")
        if relative_path.startswith("/"):
            relative_path = relative_path.lstrip("/")
            return f"{RAW_GITHUB_BASE}/{owner}/{repo}/{branch}/{relative_path}"

        if base_dir:
            relative_path = f"{base_dir}/{relative_path}"

        return f"{RAW_GITHUB_BASE}/{owner}/{repo}/{branch}/{relative_path}"

    @staticmethod
    def _build_metadata(
        repository_url: str,
        repo_meta: Dict[str, Any],
        image_links: List[str],
        icon_override: Optional[str] = None,
        screenshot_links_override: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        title = repo_meta["name"]
        description = repo_meta.get("description") or f"Imported from {repo_meta['full_name']}"
        icon = icon_override if icon_override is not None else (
            image_links[0] if image_links else repo_meta["owner"].get("avatar_url")
        )
        screenshot_links = (
            screenshot_links_override
            if screenshot_links_override is not None
            else (image_links[1:] if len(image_links) > 1 else [])
        )
        category = GitHubAppImporter._infer_category(repo_meta.get("topics", []), description)
        tags = list(dict.fromkeys((repo_meta.get("topics") or []) + ["github-import"]))

        return {
            "title": title,
            "description": description,
            "developer": repo_meta["owner"]["login"],
            "icon": icon,
            "thumbnail": icon,
            "category": category,
            "tags": tags,
            "screenshot_links": screenshot_links,
            "source_url": repository_url,
            "homepage": GitHubAppImporter._normalize_homepage_url(repo_meta.get("homepage")),
        }

    @staticmethod
    def _infer_category(topics: List[str], description: str) -> str:
        topics_lower = {topic.lower() for topic in topics}
        description_lower = description.lower()

        if {"monitoring", "uptime", "statuspage", "server-monitoring", "incident", "observability"} & topics_lower:
            return "Monitoring"
        if {"network", "networking", "dns", "reverse-proxy"} & topics_lower or "port monitoring" in description_lower:
            return "Networking"
        if {"note", "note-taking", "knowledge-base", "zettelkasten", "markdown"} & topics_lower:
            return "Productivity"
        if {"gallery", "images", "share-image"} & topics_lower:
            return "Media"
        if {"database", "postgres", "mysql", "mongodb", "redis"} & topics_lower:
            return "Databases"
        if {"personal-cloud", "cloud", "home-server", "self-hosted", "homelab"} & topics_lower:
            return "Self-hosting"
        if {"finance", "trading", "charting-library"} & topics_lower:
            return "Finance"
        if {"security", "mtls", "oidc"} & topics_lower or "certificate" in description_lower:
            return "Security"
        if {"api", "developer-tools", "sdk"} & topics_lower:
            return "Developer Tools"

        return "Utilities"

    @staticmethod
    def _enrich_compose_metadata(compose_content: str, metadata: Dict[str, Any]) -> str:
        compose = yaml.safe_load(compose_content)
        if not isinstance(compose, dict):
            raise GitHubImportError("Compose file is not a valid object")

        services = compose.get("services")
        if not isinstance(services, dict) or not services:
            raise GitHubImportError("Compose file does not declare any services")

        main_service = next(iter(services.keys()))
        port_map = GitHubAppImporter._extract_port_map(services.get(main_service, {}))

        x_casaos = compose.get("x-casaos") or {}
        defaults = {
            "main": main_service,
            "title": metadata["title"],
            "description": metadata["description"],
            "developer": metadata["developer"],
            "category": metadata["category"],
            "icon": metadata["icon"],
            "thumbnail": metadata["thumbnail"],
            "port_map": port_map,
            "index": "/",
            "architectures": ["amd64"],
            "tags": metadata["tags"],
            "source_url": metadata["source_url"],
        }
        if metadata.get("homepage"):
            defaults["homepage"] = metadata["homepage"]
        if metadata["screenshot_links"]:
            defaults["screenshot_link"] = metadata["screenshot_links"]

        for key, value in defaults.items():
            if not x_casaos.get(key):
                x_casaos[key] = value

        if metadata["screenshot_links"]:
            x_casaos["screenshot_link"] = metadata["screenshot_links"]
        else:
            x_casaos.pop("screenshot_link", None)

        compose["x-casaos"] = x_casaos
        return yaml.safe_dump(compose, sort_keys=False, allow_unicode=False)

    @staticmethod
    def _extract_port_map(service_config: Dict[str, Any]) -> str:
        ports = service_config.get("ports", [])
        if not ports:
            return "80"

        first_port = ports[0]
        if isinstance(first_port, int):
            return str(first_port)
        if isinstance(first_port, str):
            cleaned = first_port.split("/")[0]
            if ":" in cleaned:
                return cleaned.split(":", 1)[0]
            return cleaned
        if isinstance(first_port, dict):
            published = first_port.get("published") or first_port.get("target")
            if published:
                return str(published)
        return "80"

    @staticmethod
    def _build_compose_from_dockerfile(
        repo_meta: Dict[str, Any],
        repository_url: str,
        dockerfile_path: str,
        dockerfile_content: str,
        metadata: Dict[str, Any],
    ) -> str:
        service_name = re.sub(r"[^a-z0-9-]+", "-", repo_meta["name"].lower()).strip("-") or "app"
        ports = GitHubAppImporter._extract_exposed_ports(dockerfile_content)
        main_port = ports[0] if ports else "80"

        build_config: Dict[str, Any] = {
            "context": f"{repository_url}.git#{repo_meta['default_branch']}",
        }
        if dockerfile_path not in {"Dockerfile", "./Dockerfile"}:
            build_config["dockerfile"] = dockerfile_path

        compose: Dict[str, Any] = {
            "services": {
                service_name: {
                    "build": build_config,
                    "container_name": service_name,
                    "restart": "unless-stopped",
                }
            },
            "x-casaos": {
                "main": service_name,
                "title": metadata["title"],
                "description": metadata["description"],
                "developer": metadata["developer"],
                "category": metadata["category"],
                "icon": metadata["icon"],
                "thumbnail": metadata["thumbnail"],
                "port_map": main_port,
                "index": "/",
                "architectures": ["amd64"],
                "tags": metadata["tags"],
                "source_url": metadata["source_url"],
            },
        }
        if metadata.get("homepage"):
            compose["x-casaos"]["homepage"] = metadata["homepage"]
        if metadata["screenshot_links"]:
            compose["x-casaos"]["screenshot_link"] = metadata["screenshot_links"]
        if ports:
            compose["services"][service_name]["ports"] = [f"{port}:{port}" for port in ports]

        return yaml.safe_dump(compose, sort_keys=False, allow_unicode=False)

    @staticmethod
    def _extract_exposed_ports(dockerfile_content: str) -> List[str]:
        ports: List[str] = []
        for match in re.findall(r"^EXPOSE\s+(.+)$", dockerfile_content, flags=re.IGNORECASE | re.MULTILINE):
            for token in match.split():
                port = token.split("/")[0].strip()
                if port.isdigit():
                    ports.append(port)
        return list(dict.fromkeys(ports))

    def _populate_architecture_metadata(self, app: App) -> None:
        host_architecture = self.host_architecture()
        app.host_architecture = host_architecture

        if app.source_type == "dockerfile":
            app.compatible_with_host = True
            app.compatibility_status = "buildable"
            app.compatibility_warning = None
            app.unsupported_services = []
            return

        service_architectures: Dict[str, List[str]] = {}
        supported_sets: List[Set[str]] = []

        for service_name, service in app.services.items():
            if not service.image:
                continue
            architectures = self._detect_image_architectures(service.image)
            if architectures:
                service.architectures = architectures
                service_architectures[service_name] = architectures
                supported_sets.append(set(architectures))

        if supported_sets:
            shared_architectures = sorted(set.intersection(*supported_sets))
            if shared_architectures:
                app.architectures = shared_architectures

        unsupported_services = [
            service_name
            for service_name, architectures in service_architectures.items()
            if host_architecture not in architectures
        ]
        app.unsupported_services = unsupported_services

        if unsupported_services:
            app.compatible_with_host = False
            app.compatibility_status = "warning"
            app.compatibility_warning = (
                f"Some container images do not publish {host_architecture} builds: "
                f"{', '.join(unsupported_services)}."
            )
            return

        if service_architectures:
            app.compatible_with_host = True
            app.compatibility_status = "compatible"
            app.compatibility_warning = None
            return

        app.compatible_with_host = None
        app.compatibility_status = "unknown"
        app.compatibility_warning = "Image architecture could not be detected automatically."

    def _detect_image_architectures(self, image_reference: str) -> List[str]:
        if image_reference in self._manifest_cache:
            return self._manifest_cache[image_reference]

        try:
            registry, repository, reference = self._parse_image_reference(image_reference)
            manifest = self._fetch_registry_manifest(registry, repository, reference)
            architectures = self._extract_architectures_from_manifest(manifest)
        except Exception as exc:
            logger.info(f"Could not detect architectures for image {image_reference}: {exc}")
            architectures = []

        self._manifest_cache[image_reference] = architectures
        return architectures

    @staticmethod
    def _parse_image_reference(image_reference: str) -> Tuple[str, str, str]:
        raw = image_reference.strip()
        digest = None
        if "@" in raw:
            raw, digest = raw.rsplit("@", 1)

        tag = "latest"
        last_segment = raw.rsplit("/", 1)[-1]
        if ":" in last_segment:
            raw, tag = raw.rsplit(":", 1)

        parts = raw.split("/")
        if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
            registry = parts[0]
            repository = "/".join(parts[1:])
        else:
            registry = "registry-1.docker.io"
            repository = raw if "/" in raw else f"library/{raw}"

        if registry in {"docker.io", "index.docker.io"}:
            registry = "registry-1.docker.io"

        reference = digest or tag
        return registry, repository, reference

    def _fetch_registry_manifest(self, registry: str, repository: str, reference: str) -> Dict[str, Any]:
        url = f"https://{registry}/v2/{repository}/manifests/{reference}"
        headers = {
            "Accept": ", ".join(
                [
                    "application/vnd.oci.image.index.v1+json",
                    "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.oci.image.manifest.v1+json",
                    "application/vnd.docker.distribution.manifest.v2+json",
                ]
            )
        }

        response = self.session.get(url, headers=headers, timeout=20)
        if response.status_code == 401:
            token = self._registry_bearer_token(response.headers.get("WWW-Authenticate", ""))
            if not token:
                raise GitHubImportError(f"Unauthorized to inspect image manifest for {repository}")
            headers["Authorization"] = f"Bearer {token}"
            response = self.session.get(url, headers=headers, timeout=20)

        if response.status_code >= 400:
            raise GitHubImportError(f"Manifest lookup failed for {repository}:{reference}")

        return response.json()

    def _registry_bearer_token(self, challenge_header: str) -> Optional[str]:
        if not challenge_header.startswith("Bearer "):
            return None

        attributes = {}
        for part in challenge_header[len("Bearer "):].split(","):
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            attributes[key.strip()] = value.strip().strip('"')

        realm = attributes.get("realm")
        if not realm:
            return None

        params = {}
        if attributes.get("service"):
            params["service"] = attributes["service"]
        if attributes.get("scope"):
            params["scope"] = attributes["scope"]

        response = self.session.get(realm, params=params, timeout=20)
        if response.status_code >= 400:
            return None

        data = response.json()
        return data.get("token") or data.get("access_token")

    @classmethod
    def _extract_architectures_from_manifest(cls, manifest: Dict[str, Any]) -> List[str]:
        architectures = []
        manifests = manifest.get("manifests")
        if isinstance(manifests, list):
            for entry in manifests:
                platform_data = entry.get("platform", {})
                normalized = cls.normalize_architecture(
                    platform_data.get("architecture"),
                    platform_data.get("variant"),
                )
                if normalized:
                    architectures.append(normalized)
        else:
            normalized = cls.normalize_architecture(
                manifest.get("architecture"),
                manifest.get("variant"),
            )
            if normalized:
                architectures.append(normalized)

        return sorted(dict.fromkeys(architectures))


def serialize_imported_app(app: App) -> str:
    return app.model_dump_json()


def deserialize_imported_app(payload_json: str) -> App:
    return App.model_validate(json.loads(payload_json))


def load_persisted_imported_apps(db) -> List[GitHubImportedApp]:
    return (
        db.query(GitHubImportedApp)
        .filter(GitHubImportedApp.enabled == True)
        .order_by(GitHubImportedApp.updated_at.desc())
        .all()
    )
