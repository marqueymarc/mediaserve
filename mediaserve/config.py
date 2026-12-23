"""Per-user configuration and schema management for mediaserve."""
from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 2
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
RESERVED_SLUGS = frozenset({"_admin", "_api", "_health", "static", "favicon.ico"})
VALID_CACHE_MODES = frozenset({"on_root", "ephemeral", "local"})
VALID_MOUNT_TYPES = frozenset({"local", "sparsebundle", "apfs_volume"})


def default_app_support_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "MediaServe"


def default_config_path() -> Path:
    env = os.environ.get("MEDIASERVE_CONFIG")
    if env:
        return Path(env).expanduser()
    return default_app_support_dir() / "config.json"


def default_local_cache_root() -> Path:
    env = os.environ.get("MEDIASERVE_CACHE_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / "Library" / "Caches" / "MediaServe"


def default_log_dir() -> Path:
    return Path.home() / "Library" / "Logs" / "MediaServe"


def validate_slug(slug: str) -> str:
    s = (slug or "").strip().lower()
    if not SLUG_RE.match(s) or s in RESERVED_SLUGS:
        raise ValueError(
            f"Invalid slug {slug!r}: use 1-48 lowercase letters, digits, '-' or '_', "
            f"and avoid reserved names."
        )
    return s


@dataclass
class MountConfig:
    """Auto-deduced storage metadata for locating, mounting, and unmounting a root."""

    type: str = "local"  # "local" | "sparsebundle" | "apfs_volume"
    image_path: str = ""  # For sparsebundle: configured path to .sparsebundle/.dmg
    image_name: str = ""  # Fallback bundle filename for /Volumes/* discovery
    host_volume_uuid: str = ""  # Backing disk UUID for sparsebundle
    host_rel_path: str = ""  # Path relative to host volume mount point
    volume_uuid: str = ""  # Target APFS/HFS+ volume UUID
    encrypted: bool = False  # Auto-deduced: whether mount requires a passphrase

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"type": self.type}
        if self.image_path:
            d["image_path"] = self.image_path
        if self.image_name:
            d["image_name"] = self.image_name
        if self.host_volume_uuid:
            d["host_volume_uuid"] = self.host_volume_uuid
        if self.host_rel_path:
            d["host_rel_path"] = self.host_rel_path
        if self.volume_uuid:
            d["volume_uuid"] = self.volume_uuid
        if self.encrypted:
            d["encrypted"] = True
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "MountConfig":
        if not isinstance(data, dict):
            return cls()
        mtype = str(data.get("type", "local")).strip().lower()
        if mtype not in VALID_MOUNT_TYPES:
            raise ValueError(f"Unsupported mount type: {mtype!r}")
        return cls(
            type=mtype,
            image_path=str(data.get("image_path", "") or ""),
            image_name=str(data.get("image_name", "") or ""),
            host_volume_uuid=str(data.get("host_volume_uuid", "") or ""),
            host_rel_path=str(data.get("host_rel_path", "") or ""),
            volume_uuid=str(data.get("volume_uuid", "") or ""),
            encrypted=bool(data.get("encrypted", False)),
        )


@dataclass
class RootConfig:
    """A single browsable directory root."""

    slug: str
    label: str
    path: str
    cache_mode: str = "on_root"  # "on_root" | "ephemeral" | "local"
    thumbs_enabled: bool = True
    video_autoplay: bool = True
    show_hidden_default: bool = False
    unlisted: bool = False
    allowed_users: list[str] = field(default_factory=list)
    hidden_paths: list[str] = field(default_factory=list)
    hidden_passcode_hash: str = ""
    access_passcode_hash: str = ""
    mount: MountConfig = field(default_factory=MountConfig)

    def __post_init__(self) -> None:
        self.slug = validate_slug(self.slug)
        self.label = (self.label or self.slug).strip()
        self.path = os.path.expanduser(str(self.path).strip())
        if not self.path:
            raise ValueError(f"Root {self.slug!r} must have a non-empty path.")
        if self.cache_mode not in VALID_CACHE_MODES:
            raise ValueError(f"Invalid cache_mode {self.cache_mode!r}; expected one of {sorted(VALID_CACHE_MODES)}.")
        self.allowed_users = [str(u).strip() for u in self.allowed_users if str(u).strip()]
        seen_h: set[str] = set()
        clean_h: list[str] = []
        for hp in self.hidden_paths:
            norm = str(hp).strip().strip("/")
            if norm and norm not in seen_h:
                seen_h.add(norm)
                clean_h.append(norm)
        self.hidden_paths = clean_h
        self.hidden_passcode_hash = str(self.hidden_passcode_hash or "").strip()
        self.access_passcode_hash = str(self.access_passcode_hash or "").strip()

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "slug": self.slug,
            "label": self.label,
            "path": self.path,
            "cache_mode": self.cache_mode,
            "thumbs_enabled": self.thumbs_enabled,
            "video_autoplay": self.video_autoplay,
            "show_hidden_default": self.show_hidden_default,
            "mount": self.mount.to_dict(),
        }
        if self.unlisted:
            d["unlisted"] = True
        if self.allowed_users:
            d["allowed_users"] = list(self.allowed_users)
        if self.hidden_paths:
            d["hidden_paths"] = list(self.hidden_paths)
        if self.hidden_passcode_hash:
            d["hidden_passcode_hash"] = self.hidden_passcode_hash
        if self.access_passcode_hash:
            d["access_passcode_hash"] = self.access_passcode_hash
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RootConfig":
        # Backward-compatible read of v1 exposure.allowed_users
        users = data.get("allowed_users")
        if users is None and isinstance(data.get("exposure"), dict):
            users = data["exposure"].get("allowed_users")
        return cls(
            slug=str(data.get("slug", "")),
            label=str(data.get("label", "")),
            path=str(data.get("path", "")),
            cache_mode=str(data.get("cache_mode", "on_root")),
            thumbs_enabled=bool(data.get("thumbs_enabled", True)),
            video_autoplay=bool(data.get("video_autoplay", True)),
            show_hidden_default=bool(data.get("show_hidden_default", False)),
            unlisted=bool(data.get("unlisted", False)),
            allowed_users=list(users or []),
            hidden_paths=list(data.get("hidden_paths") or []),
            hidden_passcode_hash=str(data.get("hidden_passcode_hash") or ""),
            access_passcode_hash=str(data.get("access_passcode_hash") or ""),
            mount=MountConfig.from_dict(data.get("mount")),
        )


ACCENT_PRESETS = ("brick", "ocean", "sage", "amber", "indigo", "slate")


@dataclass
class ServerConfig:
    """Top-level per-user mediaserve configuration (network/proxy agnostic)."""

    schema_version: int = SCHEMA_VERSION
    host: str = "127.0.0.1"
    port: int = 8770
    auth_user_header: str = "Remote-User"
    last_root: str = ""
    base_path: str = ""
    show_dock_icon: bool = True
    hide_empty_media_dirs: bool = True
    allow_remote_admin: bool = False
    auto_lock_on_background: bool = False
    accent_color: str = "brick"
    roots: list[RootConfig] = field(default_factory=list)

    def get_root(self, slug: str) -> RootConfig | None:
        for r in self.roots:
            if r.slug == slug:
                return r
        return None

    def upsert_root(self, root: RootConfig) -> None:
        for i, existing in enumerate(self.roots):
            if existing.slug == root.slug:
                self.roots[i] = root
                return
        self.roots.append(root)

    def remove_root(self, slug: str) -> bool:
        before = len(self.roots)
        self.roots = [r for r in self.roots if r.slug != slug]
        return len(self.roots) < before

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "schema_version": self.schema_version,
            "host": self.host,
            "port": self.port,
            "auth_user_header": self.auth_user_header,
            "show_dock_icon": self.show_dock_icon,
            "hide_empty_media_dirs": self.hide_empty_media_dirs,
            "allow_remote_admin": self.allow_remote_admin,
            "auto_lock_on_background": self.auto_lock_on_background,
            "accent_color": self.accent_color,
            "roots": [r.to_dict() for r in self.roots],
        }
        if self.base_path:
            d["base_path"] = self.base_path
        if self.last_root:
            d["last_root"] = self.last_root
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ServerConfig":
        if not isinstance(data, dict):
            return cls()
        roots: list[RootConfig] = []
        seen: set[str] = set()
        for item in data.get("roots") or []:
            rc = RootConfig.from_dict(item)
            if rc.slug in seen:
                raise ValueError(f"Duplicate root slug: {rc.slug!r}")
            seen.add(rc.slug)
            roots.append(rc)
        port = int(data.get("port", 8770))
        if not (1 <= port <= 65535):
            raise ValueError(f"Invalid port: {port}")
        host = str(data.get("host", "127.0.0.1") or "127.0.0.1").strip()
        auth_hdr = str(data.get("auth_user_header", "Remote-User") or "Remote-User").strip()
        last_root = str(data.get("last_root", "") or "").strip().lower()
        bp = str(data.get("base_path", "") or "").strip().rstrip("/")
        if bp and not bp.startswith("/"):
            bp = "/" + bp
        show_dock = bool(data.get("show_dock_icon", True))
        hide_empty = bool(data.get("hide_empty_media_dirs", True))
        allow_remote = bool(data.get("allow_remote_admin", False))
        auto_lock_bg = bool(data.get("auto_lock_on_background", False))
        accent = str(data.get("accent_color", "brick") or "brick").strip().lower()
        if accent not in ACCENT_PRESETS:
            accent = "brick"
        return cls(
            schema_version=int(data.get("schema_version", SCHEMA_VERSION)),
            host=host,
            port=port,
            auth_user_header=auth_hdr,
            last_root=last_root,
            base_path=bp,
            show_dock_icon=show_dock,
            hide_empty_media_dirs=hide_empty,
            allow_remote_admin=allow_remote,
            auto_lock_on_background=auto_lock_bg,
            accent_color=accent,
            roots=roots,
        )


def load_config(path: Path | None = None) -> ServerConfig:
    cfg_path = path or default_config_path()
    if not cfg_path.is_file():
        return ServerConfig()
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    return ServerConfig.from_dict(raw)


def save_config(cfg: ServerConfig, path: Path | None = None) -> Path:
    cfg_path = path or default_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cfg.to_dict(), indent=2, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(cfg_path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, str(cfg_path))
        os.chmod(str(cfg_path), 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return cfg_path
