"""SQLAlchemy ORM models per AppStore database"""

from datetime import datetime
from sqlalchemy import Column, Integer, String, Boolean, DateTime, Text, Float
from sqlalchemy.ext.declarative import declarative_base
from src.security.crypto import get_encryption_manager

Base = declarative_base()


class Repository(Base):
    """Model for repository (Container AppStore, custom sources)"""
    __tablename__ = "repositories"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), unique=True, index=True, nullable=False)
    url = Column(String(500), nullable=False)
    branch = Column(String(50), default="main")
    enabled = Column(Boolean, default=True)
    priority = Column(Integer, default=0)  # Search order (higher = priority)
    last_synced = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    def __repr__(self):
        return f"<Repository(name={self.name}, enabled={self.enabled}, priority={self.priority})>"


class PortainerConfig(Base):
    """Portainer configuration"""
    __tablename__ = "portainer_config"
    
    id = Column(Integer, primary_key=True)
    base_url = Column(String(500), nullable=False)
    api_key_encrypted = Column(Text, nullable=False)  # Encrypted
    endpoint_id = Column(Integer, default=1)
    is_configured = Column(Boolean, default=False)
    force_mock_mode = Column(Boolean, default=False)  # Override to force mock mode from UI
    last_validated = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    @property
    def api_key(self) -> str:
        """Decrypt and return the API key"""
        if not self.api_key_encrypted:
            return None
        try:
            cipher = get_encryption_manager()
            return cipher.decrypt(self.api_key_encrypted)
        except Exception:
            return None
    
    @api_key.setter
    def api_key(self, plaintext: str):
        """Encrypt and save the API key"""
        if plaintext:
            cipher = get_encryption_manager()
            self.api_key_encrypted = cipher.encrypt(plaintext)
        else:
            self.api_key_encrypted = None
    
    def __repr__(self):
        return f"<PortainerConfig(base_url={self.base_url}, configured={self.is_configured})>"


class ArcaneConfig(Base):
    """Arcane configuration"""
    __tablename__ = "arcane_config"
    
    id = Column(Integer, primary_key=True)
    base_url = Column(String(500), nullable=False)
    api_key_encrypted = Column(Text, nullable=False)  # Encrypted
    environment_id = Column(Integer, default=0)
    is_configured = Column(Boolean, default=False)
    force_mock_mode = Column(Boolean, default=False)
    last_validated = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    active_backend = Column(String(20), default="portainer")  # "portainer" | "arcane"
    
    @property
    def api_key(self) -> str:
        """Decrypt and return the API key"""
        if not self.api_key_encrypted:
            return None
        try:
            cipher = get_encryption_manager()
            return cipher.decrypt(self.api_key_encrypted)
        except Exception:
            return None
    
    @api_key.setter
    def api_key(self, plaintext: str):
        """Encrypt and save the API key"""
        if plaintext:
            cipher = get_encryption_manager()
            self.api_key_encrypted = cipher.encrypt(plaintext)
        else:
            self.api_key_encrypted = None
    
    def __repr__(self):
        return f"<ArcaneConfig(base_url={self.base_url}, configured={self.is_configured})>"


class DeployLog(Base):
    """Deployment logs"""
    __tablename__ = "deploy_logs"
    
    id = Column(Integer, primary_key=True, index=True)
    app_id = Column(String(100), nullable=False)
    stack_name = Column(String(200), nullable=False)
    status = Column(String(50), nullable=False)  # success, pending, error
    backend = Column(String(20), default="portainer")  # portainer, arcane
    portainer_stack_id = Column(Integer, nullable=True)
    arcane_project_id = Column(String(100), nullable=True)
    error_message = Column(Text, nullable=True)
    deployed_at = Column(DateTime, default=datetime.utcnow)
    
    def __repr__(self):
        return f"<DeployLog(app_id={self.app_id}, status={self.status})>"


class FavoriteApp(Base):
    """User's favorite apps"""
    __tablename__ = "favorite_apps"

    id = Column(Integer, primary_key=True, index=True)
    app_id = Column(String(100), unique=True, index=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f"<FavoriteApp(app_id={self.app_id})>"


class GitHubImportedApp(Base):
    """Persisted GitHub-imported app snapshot"""
    __tablename__ = "github_imported_apps"

    id = Column(Integer, primary_key=True, index=True)
    source_url = Column(String(500), unique=True, index=True, nullable=False)
    repo_full_name = Column(String(255), unique=True, index=True, nullable=False)
    app_id = Column(String(150), unique=True, index=True, nullable=False)
    enabled = Column(Boolean, default=True)
    payload_json = Column(Text, nullable=False)
    repo_status = Column(String(30), nullable=True, index=True)  # None | "ok" | "not_found" | "error"
    last_check_status_code = Column(Integer, nullable=True)
    last_check_error = Column(String(500), nullable=True)
    last_checked_at = Column(DateTime, nullable=True)
    last_imported_at = Column(DateTime, default=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f"<GitHubImportedApp(repo_full_name={self.repo_full_name}, app_id={self.app_id})>"


class CatalogSnapshot(Base):
    """Per-frontend-version snapshot of the GitHub-import catalog.

    Used to compute the "new apps" delta: apps present in the snapshot of
    version N but absent from the snapshot of version N-1 are new in N.
    """
    __tablename__ = "catalog_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    frontend_version = Column(String(50), unique=True, index=True, nullable=False)
    backup_generated_at = Column(String(100), nullable=True)
    app_ids_json = Column(Text, nullable=False, default="[]")
    created_at = Column(DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f"<CatalogSnapshot(frontend_version={self.frontend_version})>"


class BackupState(Base):
    """Tracks which bundled backup was already applied to the catalog.

    Single-row table (``id=1``). Lets startup detect a new bundled
    backup (``github-imports-backup.tar.gz``, e.g. after a redeploy) and
    merge it instead of ignoring it.
    """
    __tablename__ = "backup_state"

    id = Column(Integer, primary_key=True)
    generated_at = Column(String(100), nullable=True)
    app_count = Column(Integer, default=0)
    applied_at = Column(DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f"<BackupState(generated_at={self.generated_at}, app_count={self.app_count})>"
