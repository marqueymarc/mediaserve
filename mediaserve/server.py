"""Multi-root read-only HTTP media & file browser server for mediaserve."""
from __future__ import annotations

import html
import json
import mimetypes
import os
import posixpath
import re
import stat
import subprocess
import threading
import time
from datetime import datetime
from email.utils import formatdate
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import __version__
from .admin_ui import render_admin_html
from . import cache as cache_mod
from .cache import (
    ALL_THUMB_EXTS,
    CONVERT_IMAGE_EXTS,
    FFMPEG_INSTALL_HINT,
    LEGACY_VIDEO_EXTS,
    VIDEO_THUMB_EXTS,
    VIEWABLE_IMAGE_EXTS,
    RootCacheSet,
    is_heif_or_tiff_magic,
)
from .config import RootConfig, ServerConfig, default_config_path, load_config, save_config
from .mounts import MountProvider, create_mount_provider, inspect_path
from .privacy import (
    UNLOCK_TTL_SECS,
    UnlockManager,
    authenticate_local_owner,
    hash_passcode,
    is_path_hidden,
    normalize_hidden_path,
    verify_passcode,
)

_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
_FAVICON_PNG: bytes = (_ASSETS_DIR / "favicon.png").read_bytes() if (_ASSETS_DIR / "favicon.png").is_file() else b""
_FAVICON_SVG: bytes = (_ASSETS_DIR / "mediaserve.svg").read_bytes() if (_ASSETS_DIR / "mediaserve.svg").is_file() else b""
_APPLE_TOUCH_PNG: bytes = (_ASSETS_DIR / "apple-touch-icon.png").read_bytes() if (_ASSETS_DIR / "apple-touch-icon.png").is_file() else b""

HIDDEN_NAMES = frozenset({
    ".DS_Store",
    ".Spotlight-V100",
    ".Trashes",
    ".fseventsd",
    ".TemporaryItems",
    ".DocumentRevisions-V100",
    ".VolumeIcon.icns",
    ".apdisk",
    ".com.apple.timemachine.donotpresent",
    ".PKInstallSandboxManager",
    ".PKInstallSandboxManager-SystemSoftware",
    ".mediaserve-cache",
    ".fileserve-cache",
})

INLINE_MIME_PREFIXES = ("image/", "video/", "audio/", "text/")
INLINE_MIME_EXACT = frozenset({"application/pdf", "application/json", "application/xml"})
ALL_MEDIA_EXTS = VIEWABLE_IMAGE_EXTS | VIDEO_THUMB_EXTS


def _dir_has_media(
    target_dir: Path,
    root_real: str,
    show_hidden: bool,
    hidden_paths: list[str],
    unlocked: bool,
    budget_secs: float = 0.35,
) -> bool:
    """Fast short-circuit check: True as soon as any visible image or video is found in subtree."""
    deadline = time.monotonic() + budget_secs
    try:
        for cur_root, dirs, files in os.walk(str(target_dir)):
            if time.monotonic() > deadline:
                return True  # fail-open on huge trees so we don't accidentally hide valid media
            for fname in files:
                if fname in HIDDEN_NAMES or (not show_hidden and fname.startswith(".")):
                    continue
                _, ext = os.path.splitext(fname)
                if ext.lower() not in ALL_MEDIA_EXTS:
                    continue
                if hidden_paths and not unlocked:
                    rel = os.path.relpath(os.path.join(cur_root, fname), root_real).replace(os.sep, "/")
                    if is_path_hidden(rel, hidden_paths):
                        continue
                return True
            kept = []
            for d in dirs:
                if d in HIDDEN_NAMES or (not show_hidden and d.startswith(".")):
                    continue
                if hidden_paths and not unlocked:
                    d_rel = os.path.relpath(os.path.join(cur_root, d), root_real).replace(os.sep, "/")
                    if is_path_hidden(d_rel, hidden_paths):
                        continue
                kept.append(d)
            dirs[:] = kept
    except OSError:
        return False
    return False

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self' data: blob:; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "connect-src 'self'; "
        "font-src 'self' data:; "
        "frame-ancestors 'self'; "
        "object-src 'none'; "
        "base-uri 'self'"
    ),
}


def format_size(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024
    return f"{n} B"


def icon_for(name: str, is_dir: bool) -> str:
    if is_dir:
        return "📁"
    ext = Path(name).suffix.lower()
    if ext in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".svg", ".bmp", ".tif", ".tiff"}:
        return "🖼️"
    if ext in {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".wmv", ".asf", ".rm", ".rmvb", ".flv", ".mpg", ".mpeg", ".vob", ".3gp", ".ogv"}:
        return "🎬"
    if ext in {".mp3", ".m4a", ".wav", ".flac", ".aac", ".ogg"}:
        return "🎵"
    if ext in {".pdf"}:
        return "📕"
    if ext in {".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".dmg", ".sparsebundle"}:
        return "📦"
    if ext in {".txt", ".md", ".rtf", ".doc", ".docx", ".pages"}:
        return "📄"
    if ext in {".html", ".htm", ".css", ".js", ".json", ".py", ".sh", ".xml", ".yaml", ".yml"}:
        return "📝"
    return "📄"


class RootRuntime:
    """Live runtime state for a single configured root."""

    def __init__(self, config: RootConfig):
        self.config = config
        self.mount: MountProvider = create_mount_provider(config)
        self.caches: RootCacheSet = RootCacheSet(config)

    def resolve_safe_path(self, rel_path: str) -> Path | None:
        base = os.path.realpath(str(self.mount.mount_point))
        decoded = unquote(rel_path)
        norm = posixpath.normpath("/" + decoded).lstrip("/")
        if not norm:
            candidate = Path(base)
        else:
            parts = norm.split("/")
            if any(p in ("", ".", "..") for p in parts):
                return None
            candidate = Path(base, *parts)
        try:
            real = os.path.realpath(str(candidate))
        except OSError:
            return None
        if real != base and not real.startswith(base + os.sep):
            return None
        return Path(real)

    def cleanup(self) -> None:
        self.caches.purge_ephemeral()


class MediaServeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], config_path: Path | None = None, config: ServerConfig | None = None):
        super().__init__(server_address, MediaServeHandler)
        cache_mod.refresh_ffmpeg()
        self.config_path = config_path or default_config_path()
        self._state_lock = threading.RLock()
        self.unlock = UnlockManager()
        self.config: ServerConfig = config if config is not None else load_config(self.config_path)
        self.runtimes: dict[str, RootRuntime] = {}
        self._rebuild_runtimes()

    def _rebuild_runtimes(self) -> None:
        with self._state_lock:
            old = self.runtimes
            new_map: dict[str, RootRuntime] = {}
            for rc in self.config.roots:
                existing = old.get(rc.slug)
                if existing and existing.config.to_dict() == rc.to_dict():
                    new_map[rc.slug] = existing
                else:
                    if existing:
                        existing.cleanup()
                    new_map[rc.slug] = RootRuntime(rc)
            for slug, rt in old.items():
                if slug not in new_map:
                    rt.cleanup()
            self.runtimes = new_map

    def reload_config(self) -> None:
        with self._state_lock:
            self.config = load_config(self.config_path)
            self._rebuild_runtimes()

    def save_and_reload(self, cfg: ServerConfig) -> None:
        with self._state_lock:
            save_config(cfg, self.config_path)
            self.config = cfg
            self._rebuild_runtimes()

    def get_runtime(self, slug: str) -> RootRuntime | None:
        with self._state_lock:
            return self.runtimes.get(slug)

    def list_runtimes(self) -> list[RootRuntime]:
        with self._state_lock:
            return [self.runtimes[r.slug] for r in self.config.roots if r.slug in self.runtimes]

    def record_last_root(self, slug: str) -> None:
        with self._state_lock:
            if not slug or self.config.last_root == slug or slug not in self.runtimes:
                return
            self.config.last_root = slug
            try:
                save_config(self.config, self.config_path)
            except OSError:
                pass

    def server_close(self) -> None:
        with self._state_lock:
            for rt in self.runtimes.values():
                rt.cleanup()
        super().server_close()


def _offline_page(rt: RootRuntime, status_info: dict[str, Any], prefix: str, can_admin: bool = False, app_prefix: str = "") -> str:
    label = html.escape(rt.config.label)
    msg = html.escape(status_info.get("message") or "Volume is currently unmounted.")
    can_mount = bool(status_info.get("can_mount"))
    needs_pw = bool(status_info.get("needs_passphrase"))
    state = status_info.get("state") or "unmounted"
    is_perm = state == "permission_denied"
    heading = "Folder Access Blocked" if is_perm else f"{label} — Unmounted"
    ap = app_prefix.rstrip("/")
    nav_html = (
        f'<div class="nav-links"><a class="link-btn" href="{html.escape(ap)}/?roots=1">⊞ Roots</a>'
        f'<a class="link-btn" href="{html.escape(ap)}/_admin">⚙ Admin</a></div>'
        if can_admin
        else ""
    )
    perm_buttons = (
        '<button id="open-files-privacy" class="primary" type="button">Open Files &amp; Folders Settings…</button>'
        '<button id="open-fda-privacy" type="button">Open Full Disk Access…</button>'
        if (is_perm and can_admin)
        else ""
    )
    mount_btn_html = '<button id="request-mount" type="button">Request mount</button>' if can_mount else ""
    status_init = "Waiting for permission…" if is_perm else "Waiting for volume…"
    return f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{heading}</title>
<link rel="icon" type="image/png" href="{html.escape(prefix)}favicon.png">
<link rel="apple-touch-icon" href="{html.escape(prefix)}apple-touch-icon.png">
<style>
:root{{color-scheme:light dark;--paper:#faf8f3;--ink:#252019;--muted:#60554b;--accent:#873a30;--line:#ded6c9;--border:#b7a797;--field:#fffdf8}}
@media(prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--paper:#181512;--ink:#ece4d8;--muted:#a99d8e;--accent:#d97b6c;--line:#332c25;--border:#54493e;--field:#221e1a}}}}
:root[data-theme="light"]{{color-scheme:light;--paper:#faf8f3;--ink:#252019;--muted:#60554b;--accent:#873a30;--line:#ded6c9;--border:#b7a797;--field:#fffdf8}}
:root[data-theme="dark"]{{color-scheme:dark;--paper:#181512;--ink:#ece4d8;--muted:#a99d8e;--accent:#d97b6c;--line:#332c25;--border:#54493e;--field:#221e1a}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--paper);color:var(--ink);font:16px/1.55 Charter,Georgia,serif;padding:1.5rem}}
main{{max-width:34rem;width:100%;background:var(--field);border:1px solid var(--line);border-top:4px solid var(--accent);border-radius:6px;padding:1.75rem 2rem}}
.top-row{{display:flex;justify-content:space-between;align-items:flex-start;gap:.75rem;flex-wrap:wrap}}
.nav-links{{display:flex;gap:.45rem;font:14px/1.2 -apple-system,BlinkMacSystemFont,system-ui,sans-serif}}
.link-btn{{color:var(--ink);background:var(--paper);border:1px solid var(--border);border-radius:4px;padding:.3rem .62rem;text-decoration:none}}
.link-btn:hover{{border-color:var(--accent);color:var(--accent)}}
h1{{margin:0 0 .5rem;font-size:1.7rem;line-height:1.15;letter-spacing:-.02em}}
p{{margin:.6rem 0;color:var(--muted)}}
.actions{{display:flex;align-items:center;flex-wrap:wrap;gap:.75rem;margin-top:1.15rem}}
button{{cursor:pointer;font:inherit;color:var(--accent);background:var(--paper);border:1px solid var(--border);border-radius:4px;padding:.45rem .95rem;min-height:40px}}
button:hover:not(:disabled){{border-color:var(--accent)}}
button:disabled{{opacity:.6;cursor:default}}
button.primary{{background:var(--accent);color:var(--paper);border-color:var(--accent)}}
.mount-panel{{margin-top:1rem;padding-top:1rem;border-top:1px solid var(--line)}}
.mount-panel[hidden]{{display:none}}
.mount-row{{display:flex;flex-wrap:wrap;gap:.6rem;margin-top:.5rem}}
input[type="password"]{{flex:1 1 13rem;min-width:0;font:inherit;color:var(--ink);background:var(--paper);border:1px solid var(--border);border-radius:4px;padding:.45rem .65rem;min-height:40px}}
.note{{font-size:.85rem;margin-top:.65rem}}
output{{font-size:.9rem;color:var(--muted)}}
</style>
<script>(function(){{try{{var t=localStorage.getItem('ms.theme');if(t==='light'||t==='dark')document.documentElement.dataset.theme=t;}}catch(e){{}}}})();</script>
<main>
<div class="top-row"><h1>{heading}</h1>{nav_html}</div>
<p>{msg}</p>
<div class="actions">
{perm_buttons}
{mount_btn_html}
<output id="status" role="status" aria-live="polite">{status_init}</output>
</div>
<div id="mount-panel" class="mount-panel" hidden>
<label for="passphrase"><strong>Unlock volume</strong></label>
<div class="mount-row">
<input id="passphrase" type="password" name="ms_unlock_once" autocomplete="one-time-code" data-1p-ignore="true" data-lpignore="true" spellcheck="false" placeholder="Passphrase">
<button id="mount-submit" class="primary" type="button">Mount volume</button>
</div>
<p class="note">Passphrase is used once to unlock and is never saved or stored in Keychain.</p>
</div>
</main>
<script>
'use strict';
const PREFIX = {json.dumps(prefix)};
const NEEDS_PW = {json.dumps(needs_pw)};
const status = document.getElementById('status');
const requestBtn = document.getElementById('request-mount');
const panel = document.getElementById('mount-panel');
const passInput = document.getElementById('passphrase');
const mountBtn = document.getElementById('mount-submit');
const healthUrl = PREFIX + '_api/health';
const mountUrl = PREFIX + '_api/mount';
let busy = false;

async function check() {{
  try {{
    const resp = await fetch(healthUrl, {{cache: 'no-store'}});
    if (resp.ok) {{
      status.textContent = 'Volume mounted — reloading…';
      location.reload();
    }}
  }} catch {{}}
}}

async function submitMount(pw) {{
  if (busy) return;
  if (NEEDS_PW && !pw) {{
    status.textContent = 'Enter a passphrase.';
    passInput.focus();
    return;
  }}
  busy = true;
  if (mountBtn) mountBtn.disabled = true;
  status.textContent = 'Mounting volume…';
  try {{
    const resp = await fetch(mountUrl, {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{passphrase: pw || ''}}),
      cache: 'no-store',
    }});
    const data = await resp.json().catch(() => ({{}}));
    if (resp.ok) {{
      status.textContent = 'Mounted — reloading…';
      location.reload();
      return;
    }}
    status.textContent = data.error || 'Could not mount.';
  }} catch {{
    status.textContent = 'Could not reach server.';
  }} finally {{
    busy = false;
    if (mountBtn) mountBtn.disabled = false;
  }}
}}

if (requestBtn) {{
  requestBtn.addEventListener('click', () => {{
    if (NEEDS_PW) {{
      panel.hidden = false;
      passInput.focus();
    }} else {{
      submitMount('');
    }}
  }});
}}
if (mountBtn) {{
  mountBtn.addEventListener('click', () => {{
    const pw = passInput.value;
    passInput.value = '';
    submitMount(pw);
  }});
}}
if (passInput) {{
  passInput.addEventListener('keydown', (e) => {{
    if (e.key === 'Enter') {{
      e.preventDefault();
      const pw = passInput.value;
      passInput.value = '';
      submitMount(pw);
    }}
  }});
}}
const openFilesBtn = document.getElementById('open-files-privacy');
const openFdaBtn = document.getElementById('open-fda-privacy');
async function openPrivacyPane(pane) {{
  status.textContent = 'Opening System Settings…';
  try {{
    const resp = await fetch(PREFIX + '_api/open-privacy', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{pane}}),
    }});
    const data = await resp.json().catch(() => ({{}}));
    status.textContent = resp.ok
      ? 'Enable MediaServe in System Settings — this page will reload automatically.'
      : (data.error || 'Could not open System Settings.');
  }} catch {{
    status.textContent = 'Could not reach server.';
  }}
}}
if (openFilesBtn) openFilesBtn.addEventListener('click', () => openPrivacyPane('files'));
if (openFdaBtn) openFdaBtn.addEventListener('click', () => openPrivacyPane('all'));

setInterval(check, 3000);
</script>
</html>
"""


class MediaServeHandler(BaseHTTPRequestHandler):
    server: MediaServeHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        return

    def _send_headers_common(self) -> None:
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)

    def _send_bytes(self, status: int, content_type: str, body: bytes, head_only: bool = False, cache_control: str = "no-store") -> None:
        self.send_response(status)
        self._send_headers_common()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any], head_only: bool = False, extra_headers: list[tuple[str, str]] | None = None) -> None:
        body = (json.dumps(payload) + "\n").encode("utf-8")
        self.send_response(status)
        self._send_headers_common()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _is_hidden_unlocked(self, rt: RootRuntime) -> bool:
        h = rt.config.hidden_passcode_hash
        if not h:
            return False
        raw_cookie = self.headers.get("Cookie") or ""
        if not raw_cookie:
            return False
        jar = SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:
            return False
        morsel = jar.get(self.server.unlock.cookie_name(rt.config.slug))
        if not morsel:
            return False
        return self.server.unlock.verify_token(rt.config.slug, morsel.value, h)

    def _is_path_blocked(self, rt: RootRuntime, rel_path: str) -> bool:
        if not rt.config.hidden_paths:
            return False
        if self._is_hidden_unlocked(rt):
            return False
        return is_path_hidden(rel_path, rt.config.hidden_paths)

    def _read_json_body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length < 0 or length > 262144:
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _is_direct_localhost(self) -> bool:
        """True only for direct loopback requests (rejects any reverse-proxied request)."""
        peer = self.client_address[0] if self.client_address else ""
        if peer not in ("127.0.0.1", "::1"):
            return False
        for hdr in ("X-Forwarded-For", "X-Forwarded-Host", "Forwarded", "Tailscale-User-Login", "Tailscale-User-Name"):
            if self.headers.get(hdr):
                return False
        return True

    def _can_access_admin(self) -> bool:
        return self._is_direct_localhost() or bool(self.server.config.allow_remote_admin)

    def _strip_app_prefix(self, raw_path: str) -> tuple[str, str]:
        """If raw_path starts with configured base_path (e.g. /ms), strip it and return (app_prefix, internal_path)."""
        bp = (self.server.config.base_path or "").rstrip("/")
        if bp and (raw_path == bp or raw_path.startswith(bp + "/")):
            rest = raw_path[len(bp):] or "/"
            return bp, rest
        return "", raw_path

    def _check_root_acl(self, rt: RootRuntime) -> bool:
        allowed = rt.config.allowed_users
        if not allowed:
            return True
        if self._is_direct_localhost():
            return True
        hdr_name = self.server.config.auth_user_header or "Remote-User"
        user = (self.headers.get(hdr_name) or "").strip().lower()
        return bool(user and user in {u.lower() for u in allowed})

    def _detect_root_and_subpath(self, internal_path: str, app_prefix: str = "") -> tuple[RootRuntime | None, str, str]:
        """Returns (runtime, subpath_starting_with_slash, url_prefix_with_trailing_slash)."""
        clean = internal_path if internal_path.startswith("/") else "/" + internal_path
        parts = clean.lstrip("/").split("/", 1)
        slug = parts[0] if parts else ""
        if slug:
            rt = self.server.get_runtime(slug)
            if rt is not None:
                rest = "/" + parts[1] if len(parts) > 1 else "/"
                return rt, rest, f"{app_prefix}/{slug}/"
        return None, clean, f"{app_prefix}/"

    def do_HEAD(self) -> None:
        self._dispatch(head_only=True)

    def do_GET(self) -> None:
        self._dispatch(head_only=False)

    def do_OPTIONS(self) -> None:
        parsed = urlsplit(self.path)
        _, raw_path = self._strip_app_prefix(parsed.path)
        if raw_path == "/webdav" or raw_path.startswith("/webdav/"):
            self.send_response(200)
            self._send_headers_common()
            self.send_header("DAV", "1")
            self.send_header("Allow", "OPTIONS, GET, HEAD, PROPFIND")
            self.send_header("MS-Author-Via", "DAV")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self._send_headers_common()
        self.send_header("Allow", "OPTIONS, GET, HEAD, POST")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_PROPFIND(self) -> None:
        parsed = urlsplit(self.path)
        app_prefix, raw_path = self._strip_app_prefix(parsed.path)
        if raw_path != "/webdav" and not raw_path.startswith("/webdav/"):
            self._send_bytes(405, "text/plain; charset=utf-8", b"Method Not Allowed\n")
            return
        # Drain any request body cleanly
        try:
            clen = int(self.headers.get("Content-Length", "0"))
            if 0 < clen <= 262144:
                self.rfile.read(clen)
        except Exception:
            pass
        depth = (self.headers.get("Depth") or "1").strip().lower()
        self._handle_webdav_propfind(app_prefix, raw_path, depth)

    def _dav_response_xml(self, href: str, display_name: str, is_dir: bool, size: int = 0, mtime: float = 0.0, ctype: str = "") -> str:
        esc_href = html.escape(href, quote=False)
        esc_name = html.escape(display_name, quote=False)
        rtype = "<D:collection/>" if is_dir else ""
        lastmod = f"<D:getlastmodified>{formatdate(mtime or time.time(), usegmt=True)}</D:getlastmodified>"
        extra = ""
        if not is_dir:
            if not ctype:
                ctype = mimetypes.guess_type(display_name)[0] or "application/octet-stream"
            extra = (
                f"<D:getcontentlength>{size}</D:getcontentlength>"
                f"<D:getcontenttype>{html.escape(ctype, quote=False)}</D:getcontenttype>"
            )
        return (
            f"<D:response>"
            f"<D:href>{esc_href}</D:href>"
            f"<D:propstat><D:prop>"
            f"<D:displayname>{esc_name}</D:displayname>"
            f"<D:resourcetype>{rtype}</D:resourcetype>"
            f"{lastmod}{extra}"
            f"</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>"
            f"</D:response>"
        )

    def _handle_webdav_propfind(self, app_prefix: str, raw_path: str, depth: str) -> None:
        ap = app_prefix.rstrip("/")
        dav_rel = raw_path[len("/webdav"):] or "/"

        # Collection of all roots: /webdav/
        if dav_rel in ("", "/"):
            parts = [self._dav_response_xml(f"{ap}/webdav/", "MediaServe", True)]
            if depth != "0":
                for rt in self.server.list_runtimes():
                    if rt.config.unlisted or not self._check_root_acl(rt):
                        continue
                    if not rt.mount.is_available():
                        continue
                    parts.append(self._dav_response_xml(f"{ap}/webdav/{quote(rt.config.slug, safe='')}/", rt.config.label, True))
            xml = '<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:">' + "".join(parts) + "</D:multistatus>"
            self._send_bytes(207, "application/xml; charset=utf-8", xml.encode("utf-8"))
            return

        rt, sub_path, _ = self._detect_root_and_subpath(dav_rel, app_prefix)
        if rt is None:
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n")
            return
        if not self._check_root_acl(rt):
            self._send_bytes(403, "text/plain; charset=utf-8", b"Forbidden\n")
            return
        if not rt.mount.is_available():
            self._send_bytes(503, "text/plain; charset=utf-8", b"Volume unmounted\n")
            return
        if self._is_path_blocked(rt, sub_path):
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n")
            return

        target = rt.resolve_safe_path(sub_path)
        if target is None or not target.exists():
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n")
            return

        try:
            st_t = target.stat()
        except OSError:
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n")
            return

        decoded_rel = unquote(sub_path).strip("/")
        enc_rel = "/".join(quote(seg, safe="") for seg in decoded_rel.split("/") if seg)
        base_href = f"{ap}/webdav/{quote(rt.config.slug, safe='')}/" + (enc_rel + ("/" if target.is_dir() else "") if enc_rel else "")
        disp_name = target.name if decoded_rel else rt.config.label
        parts = [self._dav_response_xml(base_href, disp_name, target.is_dir(), 0 if target.is_dir() else st_t.st_size, st_t.st_mtime)]

        if target.is_dir() and depth != "0":
            unlocked = self._is_hidden_unlocked(rt)
            hidden_paths = rt.config.hidden_paths
            hide_empty_dirs = self.server.config.hide_empty_media_dirs
            root_real = os.path.realpath(str(rt.mount.mount_point))
            try:
                with os.scandir(target) as it:
                    entries = sorted(it, key=lambda e: e.name.lower())
            except OSError:
                entries = []
            for entry in entries:
                name = entry.name
                if name in HIDDEN_NAMES or name.startswith("."):
                    continue
                rel_clean = f"{decoded_rel}/{name}" if decoded_rel else name
                if hidden_paths and not unlocked and is_path_hidden(rel_clean, hidden_paths):
                    continue
                try:
                    st_e = entry.stat(follow_symlinks=True)
                except OSError:
                    continue
                is_dir = stat.S_ISDIR(st_e.st_mode)
                if not is_dir and not stat.S_ISREG(st_e.st_mode):
                    continue
                if is_dir and hide_empty_dirs:
                    if not _dir_has_media(Path(entry.path), root_real, False, hidden_paths, unlocked):
                        continue
                if (not is_dir) and hide_empty_dirs:
                    if Path(name).suffix.lower() not in ALL_MEDIA_EXTS:
                        continue
                child_href = base_href + quote(name, safe="") + ("/" if is_dir else "")
                parts.append(self._dav_response_xml(child_href, name, is_dir, 0 if is_dir else st_e.st_size, st_e.st_mtime))

        xml = '<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:">' + "".join(parts) + "</D:multistatus>"
        self._send_bytes(207, "application/xml; charset=utf-8", xml.encode("utf-8"))

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        app_prefix, raw_path = self._strip_app_prefix(parsed.path)

        if raw_path.startswith("/_admin"):
            self._handle_admin_post(raw_path)
            return

        rt, sub_path, prefix = self._detect_root_and_subpath(raw_path, app_prefix)
        if rt is None:
            self._send_json(404, {"error": "Unknown root."})
            return
        if not self._check_root_acl(rt):
            self._send_json(403, {"error": "Forbidden."})
            return

        if sub_path == "/_api/open-privacy":
            if not self._is_direct_localhost():
                self._send_json(403, {"error": "Opening System Settings is only available on the host Mac."})
                return
            data = self._read_json_body() or {}
            pane = str(data.get("pane") or "files")
            url = (
                "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"
                if pane == "all"
                else "x-apple.systempreferences:com.apple.preference.security?Privacy_FilesAndFolders"
            )
            try:
                subprocess.Popen(["/usr/bin/open", url])
                self._send_json(200, {"status": "ok"})
            except OSError as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if sub_path == "/_api/mount":
            data = self._read_json_body()
            if data is None:
                self._send_json(400, {"error": "Invalid JSON body."})
                return
            status, payload = rt.mount.mount(str(data.get("passphrase") or ""))
            self._send_json(status, payload)
            return

        if sub_path == "/_api/unmount":
            status, payload = rt.mount.unmount()
            if status == 200:
                rt.caches.purge_ephemeral()
            self._send_json(status, payload)
            return

        if sub_path == "/_api/unlock":
            if not rt.config.hidden_passcode_hash:
                self._send_json(400, {"error": "No hidden-items passcode is set for this root."})
                return
            data = self._read_json_body()
            if data is None:
                self._send_json(400, {"error": "Invalid JSON body."})
                return
            code, err = self.server.unlock.check_and_record_attempt(
                rt.config.slug,
                str(data.get("passcode") or ""),
                rt.config.hidden_passcode_hash,
            )
            if code != 200:
                self._send_json(code, {"error": err})
                return
            tok = self.server.unlock.make_token(rt.config.slug, rt.config.hidden_passcode_hash)
            cname = self.server.unlock.cookie_name(rt.config.slug)
            cookie = f"{cname}={tok}; HttpOnly; SameSite=Strict; Path={prefix}; Max-Age={UNLOCK_TTL_SECS}"
            self._send_json(200, {"status": "ok", "unlocked": True}, extra_headers=[("Set-Cookie", cookie)])
            return

        if sub_path == "/_api/init-passcode":
            if not self._can_access_admin():
                self._send_json(403, {"error": "Setting an initial passcode requires admin access."})
                return
            if rt.config.hidden_passcode_hash:
                self._send_json(409, {"error": "A passcode is already set for this root."})
                return
            data = self._read_json_body()
            if data is None:
                self._send_json(400, {"error": "Invalid JSON body."})
                return
            pw = str(data.get("passcode") or "")
            if len(pw) < 4:
                self._send_json(400, {"error": "Passcode must be at least 4 characters."})
                return
            cfg = load_config(self.server.config_path)
            rc = cfg.get_root(rt.config.slug)
            if rc is None:
                self._send_json(404, {"error": "Root not found."})
                return
            rc.hidden_passcode_hash = hash_passcode(pw)
            rel_hide = normalize_hidden_path(str(data.get("hide_path") or ""))
            if rel_hide and rel_hide not in rc.hidden_paths:
                rc.hidden_paths = sorted(rc.hidden_paths + [rel_hide])
            self.server.save_and_reload(cfg)
            tok = self.server.unlock.make_token(rc.slug, rc.hidden_passcode_hash)
            cname = self.server.unlock.cookie_name(rc.slug)
            cookie = f"{cname}={tok}; HttpOnly; SameSite=Strict; Path={prefix}; Max-Age={UNLOCK_TTL_SECS}"
            self._send_json(200, {"status": "ok", "unlocked": True}, extra_headers=[("Set-Cookie", cookie)])
            return

        if sub_path == "/_api/lock":
            cname = self.server.unlock.cookie_name(rt.config.slug)
            cookie = f"{cname}=; HttpOnly; SameSite=Strict; Path={prefix}; Max-Age=0"
            self._send_json(200, {"status": "ok", "unlocked": False}, extra_headers=[("Set-Cookie", cookie)])
            return

        if sub_path == "/_api/hide":
            data = self._read_json_body()
            if not data or not data.get("path"):
                self._send_json(400, {"error": "Path is required."})
                return
            want_hide = bool(data.get("hidden", True))
            unlocked = self._is_hidden_unlocked(rt)
            can_admin = self._can_access_admin()
            if want_hide:
                can_edit = unlocked or can_admin
            else:
                can_edit = unlocked or (not rt.config.hidden_passcode_hash and can_admin)
            if not can_edit:
                self._send_json(403, {"error": "Unlock hidden items first to change visibility."})
                return
            norm = normalize_hidden_path(str(data["path"]))
            if not norm:
                self._send_json(400, {"error": "Invalid path."})
                return
            cfg = load_config(self.server.config_path)
            rc = cfg.get_root(rt.config.slug)
            if rc is None:
                self._send_json(404, {"error": "Root not found."})
                return
            cur_list = [normalize_hidden_path(x) for x in rc.hidden_paths if normalize_hidden_path(x)]
            if want_hide:
                if norm not in cur_list:
                    cur_list.append(norm)
            else:
                cur_list = [x for x in cur_list if x != norm]
            rc.hidden_paths = sorted(cur_list)
            self.server.save_and_reload(cfg)
            self._send_json(200, {"status": "ok", "hidden_paths": rc.hidden_paths})
            return

        self._send_json(404, {"error": "Not found."})

    def do_DELETE(self) -> None:
        parsed = urlsplit(self.path)
        _, raw_path = self._strip_app_prefix(parsed.path)
        if raw_path.startswith("/_admin/api/roots/"):
            if not self._can_access_admin():
                self._send_json(403, {"error": "Admin API is localhost-only."})
                return
            slug = unquote(raw_path[len("/_admin/api/roots/"):]).strip("/")
            cfg = load_config(self.server.config_path)
            if not cfg.remove_root(slug):
                self._send_json(404, {"error": "Root not found."})
                return
            self.server.save_and_reload(cfg)
            self._send_json(200, {"status": "ok"})
            return
        self._send_json(404, {"error": "Not found."})

    def _handle_admin_get(self, raw_path: str, head_only: bool, app_prefix: str = "") -> None:
        if not self._can_access_admin():
            self._send_bytes(403, "text/plain; charset=utf-8", b"Admin UI is localhost-only.\n", head_only=head_only)
            return
        if raw_path in ("/_admin", "/_admin/"):
            body = render_admin_html(str(self.server.config_path), bool(cache_mod.FFMPEG_BIN), app_prefix=app_prefix).encode("utf-8")
            self._send_bytes(200, "text/html; charset=utf-8", body, head_only=head_only)
            return
        if raw_path == "/_admin/api/roots":
            items = []
            for rt in self.server.list_runtimes():
                d = rt.config.to_dict()
                d.pop("hidden_passcode_hash", None)
                has_pw = bool(rt.config.hidden_passcode_hash)
                d["has_passcode"] = has_pw
                d["hidden_count"] = len(rt.config.hidden_paths)
                if has_pw:
                    d["hidden_paths"] = []
                items.append({"config": d, "status": rt.mount.status()})
            self._send_json(
                200,
                {
                    "roots": items,
                    "version": __version__,
                    "show_dock_icon": self.server.config.show_dock_icon,
                    "hide_empty_media_dirs": self.server.config.hide_empty_media_dirs,
                    "allow_remote_admin": self.server.config.allow_remote_admin,
                    "ffmpeg_available": bool(cache_mod.FFMPEG_BIN),
                    "ffmpeg_install_hint": FFMPEG_INSTALL_HINT,
                },
                head_only=head_only,
            )
            return
        self._send_json(404, {"error": "Not found."}, head_only=head_only)

    def _handle_admin_post(self, raw_path: str) -> None:
        if not self._can_access_admin():
            self._send_json(403, {"error": "Admin API is localhost-only."})
            return
        if raw_path == "/_admin/api/inspect":
            data = self._read_json_body()
            if not data or not data.get("path"):
                self._send_json(400, {"error": "Path is required."})
                return
            self._send_json(200, inspect_path(str(data["path"])))
            return
        if raw_path == "/_admin/api/pick":
            data = self._read_json_body() or {}
            kind = str(data.get("kind") or "folder")
            script = (
                'POSIX path of (choose file with prompt "Select a .sparsebundle or .dmg")'
                if kind == "file"
                else 'POSIX path of (choose folder with prompt "Select a root folder to serve")'
            )
            try:
                proc = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=120)
                if proc.returncode != 0 or not proc.stdout.strip():
                    self._send_json(400, {"error": "Selection cancelled."})
                    return
                picked = proc.stdout.strip().rstrip("/") or "/"
                self._send_json(200, {"path": picked})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return
        if raw_path == "/_admin/api/roots":
            data = self._read_json_body()
            if not data:
                self._send_json(400, {"error": "Invalid JSON body."})
                return
            cfg = load_config(self.server.config_path)
            existing = cfg.get_root(str(data.get("slug") or "").strip().lower())
            if existing is not None:
                data.setdefault("hidden_passcode_hash", existing.hidden_passcode_hash)
                if "hidden_paths" not in data:
                    data["hidden_paths"] = list(existing.hidden_paths)
            try:
                rc = RootConfig.from_dict(data)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            cfg.upsert_root(rc)
            self.server.save_and_reload(cfg)
            out = rc.to_dict()
            out.pop("hidden_passcode_hash", None)
            out["has_passcode"] = bool(rc.hidden_passcode_hash)
            self._send_json(200, {"status": "ok", "root": out})
            return
        if raw_path.startswith("/_admin/api/roots/") and raw_path.endswith("/passcode"):
            slug = unquote(raw_path[len("/_admin/api/roots/"):-len("/passcode")]).strip("/")
            data = self._read_json_body()
            if data is None:
                self._send_json(400, {"error": "Invalid JSON body."})
                return
            cfg = load_config(self.server.config_path)
            rc = cfg.get_root(slug)
            if rc is None:
                self._send_json(404, {"error": "Root not found."})
                return
            cur_pw = str(data.get("current_passcode") or "")
            new_pw = str(data.get("new_passcode") or "")
            if rc.hidden_passcode_hash and not verify_passcode(cur_pw, rc.hidden_passcode_hash):
                self._send_json(403, {"error": "Incorrect current passcode."})
                return
            if new_pw and len(new_pw) < 4:
                self._send_json(400, {"error": "Passcode must be at least 4 characters."})
                return
            rc.hidden_passcode_hash = hash_passcode(new_pw) if new_pw else ""
            self.server.save_and_reload(cfg)
            self._send_json(200, {"status": "ok", "has_passcode": bool(rc.hidden_passcode_hash)})
            return
        if raw_path.startswith("/_admin/api/roots/") and raw_path.endswith("/reset-passcode"):
            slug = unquote(raw_path[len("/_admin/api/roots/"):-len("/reset-passcode")]).strip("/")
            data = self._read_json_body() or {}
            cfg = load_config(self.server.config_path)
            rc = cfg.get_root(slug)
            if rc is None:
                self._send_json(404, {"error": "Root not found."})
                return
            new_pw = str(data.get("new_passcode") or "")
            if new_pw and len(new_pw) < 4:
                self._send_json(400, {"error": "Passcode must be at least 4 characters."})
                return
            ok, err = authenticate_local_owner(f"reset the hidden-items passcode for {rc.label}")
            if not ok:
                self._send_json(403, {"error": err or "Touch ID / Mac password authentication failed."})
                return
            rc.hidden_passcode_hash = hash_passcode(new_pw) if new_pw else ""
            self.server.save_and_reload(cfg)
            self._send_json(200, {"status": "ok", "has_passcode": bool(rc.hidden_passcode_hash)})
            return
        if raw_path.startswith("/_admin/api/roots/") and raw_path.endswith("/unhide"):
            slug = unquote(raw_path[len("/_admin/api/roots/"):-len("/unhide")]).strip("/")
            data = self._read_json_body()
            if not data or not data.get("path"):
                self._send_json(400, {"error": "Path is required."})
                return
            cfg = load_config(self.server.config_path)
            rc = cfg.get_root(slug)
            if rc is None:
                self._send_json(404, {"error": "Root not found."})
                return
            if rc.hidden_passcode_hash:
                self._send_json(403, {"error": "Passcode is set — unlock in the browse view to unhide items."})
                return
            norm = normalize_hidden_path(str(data["path"]))
            rc.hidden_paths = [x for x in rc.hidden_paths if normalize_hidden_path(x) != norm]
            self.server.save_and_reload(cfg)
            self._send_json(200, {"status": "ok", "hidden_paths": rc.hidden_paths})
            return
        if raw_path == "/_admin/api/settings":
            data = self._read_json_body()
            if not data:
                self._send_json(400, {"error": "Invalid JSON body."})
                return
            cfg = load_config(self.server.config_path)
            if "show_dock_icon" in data:
                cfg.show_dock_icon = bool(data["show_dock_icon"])
            if "hide_empty_media_dirs" in data:
                cfg.hide_empty_media_dirs = bool(data["hide_empty_media_dirs"])
            if "allow_remote_admin" in data:
                cfg.allow_remote_admin = bool(data["allow_remote_admin"])
            self.server.save_and_reload(cfg)
            self._send_json(
                200,
                {
                    "status": "ok",
                    "show_dock_icon": cfg.show_dock_icon,
                    "hide_empty_media_dirs": cfg.hide_empty_media_dirs,
                    "allow_remote_admin": cfg.allow_remote_admin,
                },
            )
            return
        if raw_path == "/_admin/api/reload":
            self.server.reload_config()
            self._send_json(200, {"status": "ok"})
            return
        self._send_json(404, {"error": "Not found."})

    def _serve_index(self, head_only: bool, app_prefix: str = "") -> None:
        can_admin = self._can_access_admin()
        ap = app_prefix.rstrip("/")
        cards = []
        for rt in self.server.list_runtimes():
            if rt.config.unlisted or not self._check_root_acl(rt):
                continue
            st = rt.mount.status()
            badge = "Mounted" if st["mounted"] else st["state"].replace("_", " ").title()
            cls = "ok" if st["mounted"] else ""
            cards.append(
                f'<a class="card" href="{html.escape(ap)}/{html.escape(rt.config.slug)}/">'
                f'<div class="top"><strong>{html.escape(rt.config.label)}</strong>'
                f'<span class="badge {cls}">{html.escape(badge)}</span></div>'
                f'<div class="sub">/{html.escape(rt.config.slug)}/ · {html.escape(st["message"])}</div>'
                f'</a>'
            )
        admin_link = '<button id="theme-btn" class="btn" type="button" title="Toggle light / dark theme">◐ Theme</button>' + (f' <a class="btn" href="{html.escape(ap)}/_admin">⚙ Admin</a>' if can_admin else '')
        empty_msg = f'<p class="sub">No roots configured yet. Open <a href="{html.escape(ap)}/_admin">Admin</a> or run <code>mediaserve add</code>.</p>' if not cards else ""
        page = f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MediaServe</title>
<link rel="icon" type="image/png" href="{html.escape(ap)}/favicon.png">
<link rel="apple-touch-icon" href="{html.escape(ap)}/apple-touch-icon.png">
<style>
:root{{color-scheme:light dark;--paper:#faf8f3;--ink:#252019;--muted:#60554b;--accent:#873a30;--line:#ded6c9;--border:#b7a797;--field:#fffdf8;--ok:#2f6f4e}}
@media(prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--paper:#181512;--ink:#ece4d8;--muted:#a99d8e;--accent:#d97b6c;--line:#332c25;--border:#54493e;--field:#221e1a;--ok:#5fb989}}}}
:root[data-theme="light"]{{color-scheme:light;--paper:#faf8f3;--ink:#252019;--muted:#60554b;--accent:#873a30;--line:#ded6c9;--border:#b7a797;--field:#fffdf8;--ok:#2f6f4e}}
:root[data-theme="dark"]{{color-scheme:dark;--paper:#181512;--ink:#ece4d8;--muted:#a99d8e;--accent:#d97b6c;--line:#332c25;--border:#54493e;--field:#221e1a;--ok:#5fb989}}
*{{box-sizing:border-box}}
html,body{{overflow-x:clip;max-width:100%}}
body{{margin:0;background:var(--paper);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif}}
main{{max-width:46rem;margin:0 auto;padding:2rem 1.25rem}}
header{{display:flex;justify-content:space-between;align-items:baseline;border-bottom:2px solid var(--line);padding-bottom:.75rem;margin-bottom:1.25rem}}
h1{{margin:0;font-size:1.5rem}}
.ver{{font-size:.82rem;color:var(--muted);font-weight:400;margin-left:.4rem}}
.btn{{font:inherit;font-size:.86rem;color:var(--ink);background:var(--field);border:1px solid var(--border);border-radius:4px;padding:.32rem .7rem;text-decoration:none;cursor:pointer}}
.btn:hover{{border-color:var(--accent);color:var(--accent)}}
.list{{display:grid;gap:.75rem}}
.card{{display:block;text-decoration:none;color:var(--ink);background:var(--field);border:1px solid var(--line);border-radius:6px;padding:.9rem 1.05rem}}
.card:hover{{border-color:var(--accent)}}
.top{{display:flex;justify-content:space-between;align-items:center;gap:.5rem}}
.badge{{font-size:.76rem;padding:.12rem .5rem;border-radius:999px;border:1px solid var(--border);color:var(--muted)}}
.badge.ok{{color:var(--ok);border-color:var(--ok)}}
.sub{{font-size:.84rem;color:var(--muted);margin-top:.25rem}}
</style>
<script>(function(){{try{{var t=localStorage.getItem('ms.theme');if(t==='light'||t==='dark')document.documentElement.dataset.theme=t;}}catch(e){{}}}})();</script>
<main>
<header>
<h1>MediaServe<span class="ver">v{html.escape(__version__)}</span></h1>
<div style="display:flex;gap:.45rem;align-items:center">{admin_link}</div>
</header>
<div class="list">{"".join(cards) or empty_msg}</div>
</main>
<script>
const tb = document.getElementById('theme-btn');
function syncT() {{
  const c = document.documentElement.dataset.theme || 'auto';
  tb.textContent = c === 'light' ? '☀ Light' : (c === 'dark' ? '☾ Dark' : '◐ System');
  tb.title = 'Theme: ' + c + ' (click to cycle System / Light / Dark)';
}}
tb.addEventListener('click', () => {{
  const c = document.documentElement.dataset.theme || 'auto';
  const n = c === 'auto' ? 'light' : (c === 'light' ? 'dark' : 'auto');
  if (n === 'auto') {{
    delete document.documentElement.dataset.theme;
    try {{ localStorage.removeItem('ms.theme'); }} catch {{}}
  }} else {{
    document.documentElement.dataset.theme = n;
    try {{ localStorage.setItem('ms.theme', n); }} catch {{}}
  }}
  syncT();
}});
syncT();
</script>
</html>
"""
        self._send_bytes(200, "text/html; charset=utf-8", page.encode("utf-8"), head_only=head_only)

    def _dispatch(self, head_only: bool) -> None:
        parsed = urlsplit(self.path)
        app_prefix, raw_path = self._strip_app_prefix(parsed.path)
        qs = parse_qs(parsed.query)

        if raw_path in ("/favicon.png", "/favicon.ico") and _FAVICON_PNG:
            self._send_bytes(200, "image/png", _FAVICON_PNG, head_only=head_only, cache_control="public, max-age=86400")
            return
        if raw_path == "/favicon.svg" and _FAVICON_SVG:
            self._send_bytes(200, "image/svg+xml", _FAVICON_SVG, head_only=head_only, cache_control="public, max-age=86400")
            return
        if raw_path == "/apple-touch-icon.png" and _APPLE_TOUCH_PNG:
            self._send_bytes(200, "image/png", _APPLE_TOUCH_PNG, head_only=head_only, cache_control="public, max-age=86400")
            return
        if raw_path == "/_health":
            self._send_json(
                200,
                {
                    "status": "ok",
                    "version": __version__,
                    "roots": len(self.server.list_runtimes()),
                    "ffmpeg_available": bool(cache_mod.FFMPEG_BIN),
                },
                head_only=head_only,
            )
            return
        if raw_path == "/_api/roots":
            items = []
            for rt in self.server.list_runtimes():
                if rt.config.unlisted or not self._check_root_acl(rt):
                    continue
                items.append({
                    "slug": rt.config.slug,
                    "label": rt.config.label,
                    "has_passcode": bool(rt.config.hidden_passcode_hash),
                    "status": rt.mount.status(),
                })
            self._send_json(200, {"version": __version__, "roots": items}, head_only=head_only)
            return
        if raw_path == "/webdav" or raw_path.startswith("/webdav/"):
            dav_rel = raw_path[len("/webdav"):] or "/"
            if dav_rel in ("", "/"):
                self._send_bytes(200, "text/plain; charset=utf-8", b"MediaServe WebDAV endpoint. Connect with Infuse, VLC, or Finder.\n", head_only=head_only)
                return
            rt_d, sub_d, _ = self._detect_root_and_subpath(dav_rel, app_prefix)
            if rt_d is None:
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            if not self._check_root_acl(rt_d):
                self._send_bytes(403, "text/plain; charset=utf-8", b"Forbidden\n", head_only=head_only)
                return
            if not rt_d.mount.is_available():
                self._send_bytes(503, "text/plain; charset=utf-8", b"Volume unmounted\n", head_only=head_only)
                return
            if self._is_path_blocked(rt_d, sub_d):
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            target_d = rt_d.resolve_safe_path(sub_d)
            if target_d is None or not target_d.is_file():
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            self._serve_file(target_d, force_download=False, head_only=head_only)
            return
        if raw_path.startswith("/_admin"):
            self._handle_admin_get(raw_path, head_only, app_prefix=app_prefix)
            return
        if raw_path in ("", "/"):
            if qs.get("roots", [""])[0] != "1":
                last = self.server.config.last_root
                target_loc = ""
                if last:
                    rt_last = self.server.get_runtime(last)
                    if rt_last is not None and rt_last.mount.is_available():
                        target_loc = f"{app_prefix}/{last}/"
                elif not self.server.list_runtimes() and self._can_access_admin():
                    target_loc = f"{app_prefix}/_admin"
                if target_loc:
                    self.send_response(302)
                    self._send_headers_common()
                    self.send_header("Location", target_loc)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            self._serve_index(head_only, app_prefix=app_prefix)
            return

        rt, sub_path, prefix = self._detect_root_and_subpath(raw_path, app_prefix)
        if rt is None:
            self._send_bytes(404, "text/plain; charset=utf-8", b"Unknown root\n", head_only=head_only)
            return
        if not self._check_root_acl(rt):
            self._send_bytes(403, "text/plain; charset=utf-8", b"Forbidden\n", head_only=head_only)
            return

        # Redirect /<slug> -> /<slug>/ so relative links work cleanly
        if raw_path == f"/{rt.config.slug}":
            loc = f"{app_prefix}/{rt.config.slug}/" + (f"?{parsed.query}" if parsed.query else "")
            self.send_response(301)
            self._send_headers_common()
            self.send_header("Location", loc)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if sub_path in ("/favicon.png", "/favicon.ico") and _FAVICON_PNG:
            self._send_bytes(200, "image/png", _FAVICON_PNG, head_only=head_only, cache_control="public, max-age=86400")
            return
        if sub_path == "/favicon.svg" and _FAVICON_SVG:
            self._send_bytes(200, "image/svg+xml", _FAVICON_SVG, head_only=head_only, cache_control="public, max-age=86400")
            return
        if sub_path == "/apple-touch-icon.png" and _APPLE_TOUCH_PNG:
            self._send_bytes(200, "image/png", _APPLE_TOUCH_PNG, head_only=head_only, cache_control="public, max-age=86400")
            return
        if sub_path == "/_api/health":
            st = rt.mount.status()
            code = 200 if st["mounted"] else 503
            self._send_json(code, {"status": "ok" if st["mounted"] else "unmounted", **st}, head_only=head_only)
            return

        if not rt.mount.is_available():
            st = rt.mount.status()
            if sub_path.startswith(("/_api/", "/_thumb", "/_stream")):
                self._send_json(503, {"error": st["message"], **st}, head_only=head_only)
            else:
                page = _offline_page(rt, st, prefix, can_admin=self._can_access_admin(), app_prefix=app_prefix).encode("utf-8")
                self._send_bytes(503, "text/html; charset=utf-8", page, head_only=head_only)
            return

        if sub_path == "/_view":
            rel_p = qs.get("p", [""])[0]
            if self._is_path_blocked(rt, rel_p):
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            target = rt.resolve_safe_path(rel_p) if rel_p else None
            if target is None or not target.is_file():
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            try:
                st_f = target.stat()
            except OSError:
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            converted = rt.caches.views.get_or_convert(target, st_f)
            if converted is None:
                self._serve_file(target, force_download=False, head_only=head_only)
                return
            try:
                data = converted.read_bytes()
            except OSError:
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            self._send_bytes(200, "image/jpeg", data, head_only=head_only, cache_control="private, max-age=86400")
            return

        if sub_path == "/_thumb":
            if not rt.config.thumbs_enabled:
                self._send_bytes(404, "text/plain; charset=utf-8", b"Thumbnails disabled\n", head_only=head_only)
                return
            rel_p = qs.get("p", [""])[0]
            if self._is_path_blocked(rt, rel_p):
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            target = rt.resolve_safe_path(rel_p) if rel_p else None
            if target is None or not target.is_file():
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            try:
                st_f = target.stat()
            except OSError:
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            thumb_path, retryable = rt.caches.thumbs.get_or_build(target, st_f)
            if thumb_path is None:
                if retryable:
                    self._send_bytes(503, "text/plain; charset=utf-8", b"Thumbnail busy\n", head_only=head_only)
                else:
                    self._send_bytes(404, "text/plain; charset=utf-8", b"No thumbnail\n", head_only=head_only)
                return
            try:
                data = thumb_path.read_bytes()
            except OSError:
                self._send_bytes(404, "text/plain; charset=utf-8", b"No thumbnail\n", head_only=head_only)
                return
            self._send_bytes(200, "image/jpeg", data, head_only=head_only, cache_control="private, max-age=86400")
            return

        if sub_path == "/_api/prepare":
            rel_p = qs.get("p", [""])[0]
            if self._is_path_blocked(rt, rel_p):
                self._send_json(404, {"error": "Not found"}, head_only=head_only)
                return
            target = rt.resolve_safe_path(rel_p) if rel_p else None
            if target is None or not target.is_file():
                self._send_json(404, {"error": "Not found"}, head_only=head_only)
                return
            try:
                st_f = target.stat()
            except OSError:
                self._send_json(404, {"error": "Not found"}, head_only=head_only)
                return
            mp4, err = rt.caches.transcodes.get_or_transcode(target, st_f)
            if mp4 is None:
                code = 503 if not cache_mod.FFMPEG_BIN else 500
                self._send_json(code, {"error": err or "Could not transcode video."}, head_only=head_only)
                return
            self._send_json(200, {"status": "ok", "stream": prefix + "_stream?p=" + quote(rel_p, safe="/")}, head_only=head_only)
            return

        if sub_path == "/_api/search":
            self._handle_search(rt, qs, head_only)
            return

        if sub_path == "/_api/list":
            self._handle_list_json(rt, qs, head_only)
            return

        if sub_path == "/_stream":
            rel_p = qs.get("p", [""])[0]
            if self._is_path_blocked(rt, rel_p):
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            target = rt.resolve_safe_path(rel_p) if rel_p else None
            if target is None or not target.is_file():
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            try:
                st_f = target.stat()
            except OSError:
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            mp4, _ = rt.caches.transcodes.get_or_transcode(target, st_f)
            if mp4 is None:
                self._send_bytes(500, "text/plain; charset=utf-8", b"Could not transcode video\n", head_only=head_only)
                return
            self._serve_file(mp4, force_download=False, head_only=head_only, override_name=target.stem + ".mp4")
            return

        if sub_path == "/_play":
            rel_p = qs.get("p", [""])[0]
            if self._is_path_blocked(rt, rel_p):
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            target = rt.resolve_safe_path(rel_p) if rel_p else None
            if target is None or not target.is_file():
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
                return
            self._serve_player(target, rel_p, prefix, head_only)
            return

        if self._is_path_blocked(rt, sub_path):
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
            return

        target = rt.resolve_safe_path(sub_path)
        if target is None or not target.exists():
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
            return

        if target.is_dir():
            if not sub_path.endswith("/"):
                loc = prefix + sub_path.lstrip("/") + "/"
                if parsed.query:
                    loc += "?" + parsed.query
                self.send_response(301)
                self._send_headers_common()
                self.send_header("Location", loc)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._serve_directory(rt, target, sub_path, prefix, qs, head_only, app_prefix=app_prefix)
            return

        if target.is_file():
            force_download = qs.get("download", [""])[0] in ("1", "true", "yes")
            if not force_download and target.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".tif", ".tiff"}:
                if is_heif_or_tiff_magic(target):
                    try:
                        st_f = target.stat()
                        converted = rt.caches.views.get_or_convert(target, st_f)
                        if converted is not None:
                            self._serve_file(converted, force_download=False, head_only=head_only, override_name=target.stem + ".jpg")
                            return
                    except OSError:
                        pass
            self._serve_file(target, force_download=force_download, head_only=head_only)
            return

        self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)

    def _handle_search(self, rt: RootRuntime, qs: dict[str, list[str]], head_only: bool) -> None:
        rel_dir = qs.get("dir", ["/"])[0]
        q_raw = (qs.get("q", [""])[0] or "").strip().lower()
        terms = [t for t in q_raw.split() if t]
        type_param = (qs.get("type", ["all"])[0] or "all").strip().lower()
        type_tokens = {t.strip() for t in type_param.split(",") if t.strip()}
        all_types = (not type_tokens) or ("all" in type_tokens)
        want_dirs = all_types or ("folders" in type_tokens)
        want_files = all_types or bool(type_tokens & {"images", "videos"})
        sort_by = qs.get("sort", ["name"])[0]
        order = qs.get("order", ["asc"])[0]
        show_hidden = qs.get("all", [""])[0] == "1"
        base_dir = rt.resolve_safe_path(rel_dir)
        if base_dir is None or not base_dir.is_dir() or self._is_path_blocked(rt, rel_dir):
            self._send_json(404, {"error": "Folder not found"}, head_only=head_only)
            return
        unlocked = self._is_hidden_unlocked(rt)
        hidden_paths = rt.config.hidden_paths
        hide_empty_dirs = self.server.config.hide_empty_media_dirs
        root_real = os.path.realpath(str(rt.mount.mount_point))
        base_real = os.path.realpath(str(base_dir))
        dirs_with_media: set[str] = set()
        results = []
        truncated = False
        deadline = time.monotonic() + 6.0
        max_results = 2000
        for cur_root, dirs, files in os.walk(str(base_dir)):
            if time.monotonic() > deadline:
                truncated = True
                break
            kept_dirs = []
            for d in sorted(dirs):
                if d in HIDDEN_NAMES or (not show_hidden and d.startswith(".")):
                    continue
                if hidden_paths and not unlocked:
                    d_rel = os.path.relpath(os.path.join(cur_root, d), root_real).replace(os.sep, "/")
                    if is_path_hidden(d_rel, hidden_paths):
                        continue
                kept_dirs.append(d)
            dirs[:] = kept_dirs

            # Track which directories contain at least one visible media file in their subtree
            if hide_empty_dirs and want_dirs:
                for fname in files:
                    if fname in HIDDEN_NAMES or (not show_hidden and fname.startswith(".")):
                        continue
                    _, fext = os.path.splitext(fname)
                    if fext.lower() not in ALL_MEDIA_EXTS:
                        continue
                    if hidden_paths and not unlocked:
                        f_rel = os.path.relpath(os.path.join(cur_root, fname), root_real).replace(os.sep, "/")
                        if is_path_hidden(f_rel, hidden_paths):
                            continue
                    p_walk = os.path.realpath(cur_root)
                    while p_walk not in dirs_with_media:
                        dirs_with_media.add(p_walk)
                        if p_walk == base_real or p_walk == os.path.dirname(p_walk):
                            break
                        p_walk = os.path.dirname(p_walk)
                    break

            candidates = ([(d, True) for d in dirs] if want_dirs else []) + (
                [(f, False) for f in sorted(files)] if want_files else []
            )
            for name, is_dir_hint in candidates:
                if name in HIDDEN_NAMES or (not show_hidden and name.startswith(".")):
                    continue
                full = Path(cur_root) / name
                rel_from_root_clean = os.path.relpath(str(full), root_real).replace(os.sep, "/")
                item_hidden = is_path_hidden(rel_from_root_clean, hidden_paths) if hidden_paths else False
                if item_hidden and not unlocked:
                    continue
                rel_from_base = os.path.relpath(str(full), str(base_dir)).replace(os.sep, "/")
                if terms:
                    hay = rel_from_base.lower()
                    if not all(t in hay for t in terms):
                        continue
                ext = "" if is_dir_hint else full.suffix.lower()
                kind = "dir" if is_dir_hint else (
                    "image" if ext in VIEWABLE_IMAGE_EXTS else (
                        "legacy-video" if ext in LEGACY_VIDEO_EXTS else (
                            "video" if ext in VIDEO_THUMB_EXTS else "file"
                        )
                    )
                )
                if hide_empty_dirs and kind == "file":
                    continue
                if not all_types:
                    if kind == "dir" and "folders" not in type_tokens:
                        continue
                    if kind == "image" and "images" not in type_tokens:
                        continue
                    if kind in ("video", "legacy-video") and "videos" not in type_tokens:
                        continue
                    if kind == "file":
                        continue
                try:
                    st_f = full.stat()
                except OSError:
                    continue
                is_dir = stat.S_ISDIR(st_f.st_mode)
                if not is_dir and not stat.S_ISREG(st_f.st_mode):
                    continue
                rel_from_root = "/" + rel_from_root_clean
                results.append({
                    "name": name,
                    "rel": rel_from_base,
                    "path": rel_from_root,
                    "is_dir": is_dir,
                    "kind": kind,
                    "size": 0 if is_dir else st_f.st_size,
                    "mtime_ts": st_f.st_mtime,
                    "mtime": datetime.fromtimestamp(st_f.st_mtime).strftime("%Y-%m-%d %H:%M"),
                    "mtime_ns": st_f.st_mtime_ns,
                    "has_thumb": rt.config.thumbs_enabled and (not is_dir) and (ext in ALL_THUMB_EXTS),
                    "needs_view": (not is_dir) and (ext in CONVERT_IMAGE_EXTS),
                    "is_hidden": item_hidden,
                    "icon": icon_for(name, is_dir),
                    "_real": os.path.realpath(str(full)) if is_dir else "",
                })
                if len(results) >= max_results:
                    truncated = True
                    break
            if truncated:
                break
        if hide_empty_dirs and want_dirs and not truncated:
            results = [e for e in results if (not e["is_dir"]) or (e.get("_real") in dirs_with_media)]
        for r in results:
            r.pop("_real", None)
        def _preorder_key(e: dict[str, Any]) -> list[tuple[int, str]]:
            parts = e["rel"].lower().split("/")
            if e["is_dir"]:
                return [(1, p) for p in parts]
            return [(1, p) for p in parts[:-1]] + [(0, parts[-1])]

        reverse = order == "desc"
        if sort_by == "size":
            results.sort(key=lambda e: (not e["is_dir"], e["size"], e["rel"].lower()), reverse=reverse)
        elif sort_by == "mtime":
            results.sort(key=lambda e: (not e["is_dir"], e["mtime_ts"], e["rel"].lower()), reverse=reverse)
        else:
            results.sort(key=_preorder_key, reverse=reverse)
        for r in results:
            r.pop("mtime_ts", None)
        self._send_json(200, {"results": results, "truncated": truncated}, head_only=head_only)

    def _handle_list_json(self, rt: RootRuntime, qs: dict[str, list[str]], head_only: bool) -> None:
        rel_dir = qs.get("dir", ["/"])[0]
        show_hidden = qs.get("all", [""])[0] == "1"
        base_dir = rt.resolve_safe_path(rel_dir)
        if base_dir is None or not base_dir.is_dir() or self._is_path_blocked(rt, rel_dir):
            self._send_json(404, {"error": "Folder not found"}, head_only=head_only)
            return
        decoded_rel = unquote(rel_dir).strip("/")
        unlocked = self._is_hidden_unlocked(rt)
        hidden_paths = rt.config.hidden_paths
        hide_empty_dirs = self.server.config.hide_empty_media_dirs
        root_real = os.path.realpath(str(rt.mount.mount_point))
        items = []
        try:
            with os.scandir(base_dir) as it:
                for entry in it:
                    name = entry.name
                    if name in HIDDEN_NAMES or (not show_hidden and name.startswith(".")):
                        continue
                    rel_clean = f"{decoded_rel}/{name}" if decoded_rel else name
                    item_hidden = is_path_hidden(rel_clean, hidden_paths) if hidden_paths else False
                    if item_hidden and not unlocked:
                        continue
                    try:
                        st_f = entry.stat(follow_symlinks=True)
                    except OSError:
                        continue
                    is_dir = stat.S_ISDIR(st_f.st_mode)
                    if not is_dir and not stat.S_ISREG(st_f.st_mode):
                        continue
                    if is_dir and hide_empty_dirs:
                        if not _dir_has_media(Path(entry.path), root_real, show_hidden, hidden_paths, unlocked):
                            continue
                    ext = "" if is_dir else Path(name).suffix.lower()
                    if (not is_dir) and hide_empty_dirs and ext not in ALL_MEDIA_EXTS:
                        continue
                    kind = "dir" if is_dir else (
                        "image" if ext in VIEWABLE_IMAGE_EXTS else (
                            "legacy-video" if ext in LEGACY_VIDEO_EXTS else (
                                "video" if ext in VIDEO_THUMB_EXTS else "file"
                            )
                        )
                    )
                    items.append({
                        "name": name,
                        "rel": name,
                        "path": "/" + rel_clean,
                        "is_dir": is_dir,
                        "kind": kind,
                        "size": 0 if is_dir else st_f.st_size,
                        "mtime": datetime.fromtimestamp(st_f.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "mtime_ns": st_f.st_mtime_ns,
                        "has_thumb": rt.config.thumbs_enabled and (not is_dir) and (ext in ALL_THUMB_EXTS),
                        "needs_view": (not is_dir) and (ext in CONVERT_IMAGE_EXTS),
                        "is_hidden": item_hidden,
                    })
        except OSError:
            self._send_json(503, {"error": "Folder unavailable"}, head_only=head_only)
            return
        items.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
        self._send_json(
            200,
            {
                "dir": "/" + decoded_rel if decoded_rel else "/",
                "unlocked": unlocked,
                "has_passcode": bool(rt.config.hidden_passcode_hash),
                "items": items,
            },
            head_only=head_only,
        )

    def _serve_directory(self, rt: RootRuntime, directory: Path, sub_path: str, prefix: str, qs: dict[str, list[str]], head_only: bool, app_prefix: str = "") -> None:
        self.server.record_last_root(rt.config.slug)
        sort_by = qs.get("sort", ["name"])[0]
        order = qs.get("order", ["asc"])[0]
        if "all" in qs:
            show_hidden = qs["all"][0] == "1"
        else:
            show_hidden = rt.config.show_hidden_default
        reverse = order == "desc"

        decoded_rel = unquote(sub_path).strip("/")
        unlocked = self._is_hidden_unlocked(rt)
        has_passcode = bool(rt.config.hidden_passcode_hash)
        hidden_paths = rt.config.hidden_paths
        hide_empty_dirs = self.server.config.hide_empty_media_dirs
        root_real = os.path.realpath(str(rt.mount.mount_point))
        entries = []
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    name = entry.name
                    if name in HIDDEN_NAMES:
                        continue
                    if not show_hidden and name.startswith("."):
                        continue
                    rel_clean = f"{decoded_rel}/{name}" if decoded_rel else name
                    item_hidden = is_path_hidden(rel_clean, hidden_paths) if hidden_paths else False
                    if item_hidden and not unlocked:
                        continue
                    try:
                        st_f = entry.stat(follow_symlinks=True)
                    except OSError:
                        continue
                    is_dir = stat.S_ISDIR(st_f.st_mode)
                    if not is_dir and not stat.S_ISREG(st_f.st_mode):
                        continue
                    if is_dir and hide_empty_dirs:
                        if not _dir_has_media(Path(entry.path), root_real, show_hidden, hidden_paths, unlocked):
                            continue
                    if (not is_dir) and hide_empty_dirs:
                        if Path(name).suffix.lower() not in ALL_MEDIA_EXTS:
                            continue
                    entries.append({
                        "name": name,
                        "is_dir": is_dir,
                        "size": 0 if is_dir else st_f.st_size,
                        "mtime": st_f.st_mtime,
                        "mtime_ns": st_f.st_mtime_ns,
                        "is_hidden": item_hidden,
                    })
        except PermissionError:
            self._send_bytes(403, "text/plain; charset=utf-8", b"Permission denied\n", head_only=head_only)
            return
        except OSError:
            self._send_bytes(503, "text/plain; charset=utf-8", b"Volume unavailable\n", head_only=head_only)
            return

        if sort_by == "size":
            entries.sort(key=lambda e: (not e["is_dir"], e["size"], e["name"].lower()), reverse=reverse)
        elif sort_by == "mtime":
            entries.sort(key=lambda e: (not e["is_dir"], e["mtime"], e["name"].lower()), reverse=reverse)
        else:
            entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()), reverse=reverse)

        crumbs = [f'<a href="{html.escape(prefix)}">{html.escape(rt.config.label)}</a>']
        if decoded_rel:
            acc = []
            for seg in decoded_rel.split("/"):
                acc.append(quote(seg, safe=""))
                crumbs.append(f'<a href="{html.escape(prefix + "/".join(acc) + "/")}">{html.escape(seg)}</a>')

        parent_href = ""
        if decoded_rel:
            parent_parts = decoded_rel.split("/")[:-1]
            parent_href = prefix + ("/".join(quote(p, safe="") for p in parent_parts) + "/" if parent_parts else "")

        initial_items = []
        for e in entries:
            name = e["name"]
            is_dir = e["is_dir"]
            ext = "" if is_dir else Path(name).suffix.lower()
            kind = "dir" if is_dir else (
                "image" if ext in VIEWABLE_IMAGE_EXTS else (
                    "legacy-video" if ext in LEGACY_VIDEO_EXTS else (
                        "video" if ext in VIDEO_THUMB_EXTS else "file"
                    )
                )
            )
            rel_from_root = "/" + (f"{decoded_rel}/{name}" if decoded_rel else name)
            initial_items.append({
                "name": name,
                "rel": name,
                "path": rel_from_root,
                "is_dir": is_dir,
                "kind": kind,
                "size": e["size"],
                "mtime_ts": e["mtime"],
                "mtime": datetime.fromtimestamp(e["mtime"]).strftime("%Y-%m-%d %H:%M"),
                "mtime_ns": e["mtime_ns"],
                "has_thumb": rt.config.thumbs_enabled and (not is_dir) and (ext in ALL_THUMB_EXTS),
                "needs_view": (not is_dir) and (ext in CONVERT_IMAGE_EXTS),
                "is_hidden": bool(e.get("is_hidden")),
                "icon": icon_for(name, is_dir),
            })

        initial_json = json.dumps(initial_items, ensure_ascii=False).replace("</", "<\\/")
        hidden_toggle_href = "?all=0" if show_hidden else "?all=1"
        hidden_toggle_label = "Hide dotfiles" if show_hidden else "Show dotfiles"
        can_unmount = rt.mount.status().get("can_unmount", False)
        unmount_html = '<button id="unmount-btn" class="btn danger" type="button">Unmount</button>' if can_unmount else ""
        can_admin = self._can_access_admin()
        can_hide_items = unlocked or can_admin
        ap = app_prefix.rstrip("/")
        lock_html = (
            ('<button id="lock-btn" class="btn" type="button" aria-pressed="true" title="Lock hidden items (Shift+L)">🔓 Lock</button>' if unlocked
             else '<button id="unlock-btn" class="btn" type="button" title="Unlock hidden items (Shift+L)">🔒</button>')
            if has_passcode
            else (
                f'<button id="init-pw-btn" class="btn" type="button" title="Set a passcode to unlock &amp; view hidden items">🔒 Hidden ({len(hidden_paths)})</button>'
                if (can_admin and hidden_paths)
                else ""
            )
        )
        local_nav_html = (
            f'<a class="btn" href="{html.escape(ap)}/?roots=1" title="Switch roots">⊞ Roots</a>'
            f'<a class="btn" href="{html.escape(ap)}/_admin" title="MediaServe Admin">⚙ Admin</a>'
            if can_admin
            else ""
        )
        title_path = f"{rt.config.label}/{decoded_rel}" if decoded_rel else rt.config.label
        ls_prefix = f"ms.{rt.config.slug}."

        page = f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title_path)}</title>
<link rel="icon" type="image/png" href="{html.escape(prefix)}favicon.png">
<link rel="apple-touch-icon" href="{html.escape(prefix)}apple-touch-icon.png">
<style>
:root{{color-scheme:light dark;--paper:#faf8f3;--ink:#252019;--muted:#60554b;--accent:#873a30;--line:#ded6c9;--border:#b7a797;--field:#fffdf8;--hover:#f2ece0}}
@media(prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--paper:#181512;--ink:#ece4d8;--muted:#a99d8e;--accent:#d97b6c;--line:#332c25;--border:#54493e;--field:#221e1a;--hover:#2a241e}}}}
:root[data-theme="light"]{{color-scheme:light;--paper:#faf8f3;--ink:#252019;--muted:#60554b;--accent:#873a30;--line:#ded6c9;--border:#b7a797;--field:#fffdf8;--hover:#f2ece0}}
:root[data-theme="dark"]{{color-scheme:dark;--paper:#181512;--ink:#ece4d8;--muted:#a99d8e;--accent:#d97b6c;--line:#332c25;--border:#54493e;--field:#221e1a;--hover:#2a241e}}
*{{box-sizing:border-box}}
html,body{{overflow-x:clip;max-width:100%}}
body{{margin:0;background:var(--paper);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif}}
main{{max-width:68rem;margin:0 auto;padding:1.25rem 1.25rem 3rem}}
header{{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:.75rem;border-bottom:2px solid var(--line);padding-bottom:.75rem;margin-bottom:.75rem}}
.crumbs{{font-size:1.05rem;font-weight:600;word-break:break-word}}
.crumbs a{{color:var(--ink);text-decoration:none}}
.crumbs a:hover{{color:var(--accent);text-decoration:underline}}
.crumbs .sep{{color:var(--muted);margin:0 .25rem;font-weight:400}}
.controls{{display:flex;flex-wrap:wrap;align-items:center;gap:.5rem}}
input[type="search"]{{font:inherit;color:var(--ink);background:var(--field);border:1px solid var(--border);border-radius:4px;padding:.32rem .6rem;min-width:11rem}}
.btn{{font:inherit;font-size:.86rem;color:var(--ink);background:var(--field);border:1px solid var(--border);border-radius:4px;padding:.32rem .68rem;text-decoration:none;cursor:pointer}}
.btn:hover{{border-color:var(--accent);color:var(--accent)}}
.btn[aria-pressed="true"]{{background:var(--accent);border-color:var(--accent);color:#fff}}
.btn.danger{{color:var(--accent)}}
.subbar{{display:flex;justify-content:space-between;align-items:center;gap:.75rem;flex-wrap:wrap;margin-bottom:.75rem}}
.meta{{font-size:.84rem;color:var(--muted);display:flex;gap:.65rem;align-items:center;flex-wrap:wrap}}
table{{width:100%;border-collapse:collapse;background:var(--field);border:1px solid var(--line);border-radius:6px;overflow:hidden}}
th,td{{padding:.42rem .75rem;text-align:left;border-bottom:1px solid var(--line);vertical-align:middle}}
th{{font-size:.8rem;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);background:var(--paper)}}
th button{{background:none;border:0;color:inherit;font:inherit;text-transform:inherit;letter-spacing:inherit;cursor:pointer;padding:0}}
th button:hover{{color:var(--accent)}}
tbody tr:hover{{background:var(--hover)}}
tbody tr:last-child td{{border-bottom:0}}
td.name .row-main{{display:inline-flex;align-items:center;gap:.55rem;word-break:break-word}}
td.name .row-main.nested{{border-left:2px solid var(--line);padding-left:.5rem}}
button.fold-btn{{background:none;border:0;color:var(--muted);cursor:pointer;font:inherit;font-size:.82rem;line-height:1;width:1.1rem;padding:0;flex:none;text-align:center}}
button.fold-btn:hover{{color:var(--accent)}}
td.name a{{color:var(--ink);text-decoration:none}}
td.name a:hover{{color:var(--accent);text-decoration:underline}}
.ico{{flex:none;width:2.5rem;text-align:center;font-size:1.25rem}}
.thumb-box{{flex:none;position:relative;width:2.5rem;height:2.5rem;border-radius:4px;background:var(--paper);border:1px solid var(--line);overflow:hidden;display:grid;place-items:center;font-size:1.15rem}}
.thumb-box.loading,.cthumb.loading{{background:linear-gradient(110deg,var(--paper) 30%,var(--hover) 50%,var(--paper) 70%);background-size:200% 100%;animation:shimmer 1.3s ease-in-out infinite}}
@keyframes shimmer{{0%{{background-position:200% 0}}100%{{background-position:-200% 0}}}}
.thumb-box img,.cthumb img{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;display:block;opacity:0;transition:opacity .2s ease}}
.thumb-box img.loaded,.cthumb img.loaded{{opacity:1}}
.thumb-box .fallback-ico,.cthumb .fallback-ico{{opacity:.55;pointer-events:none}}
.thumb-box.done .fallback-ico,.cthumb.done .fallback-ico{{display:none}}
.vid-badge{{position:absolute;right:4px;bottom:4px;z-index:2;width:1.25rem;height:1.25rem;border-radius:999px;background:rgba(18,16,14,.74);border:1px solid rgba(255,255,255,.35);color:#fff;font-size:.58rem;line-height:1;display:grid;place-items:center;padding-left:1px;pointer-events:none}}
.cthumb .vid-badge{{right:6px;bottom:6px;width:1.65rem;height:1.65rem;font-size:.74rem;padding-left:2px}}
.rel-sub{{display:block;font-size:.76rem;color:var(--muted)}}
.rel-sub a{{color:var(--muted)}}
.rel-sub a:hover{{color:var(--accent)}}
td.size,th.size{{text-align:right;white-space:nowrap;color:var(--muted);font-variant-numeric:tabular-nums;width:6.5rem}}
td.mtime,th.mtime{{white-space:nowrap;color:var(--muted);font-variant-numeric:tabular-nums;width:10.5rem}}
td.act,th.act{{text-align:right;width:4.5rem;white-space:nowrap}}
a.dl,button.hide-act{{text-decoration:none;color:var(--muted);padding:.15rem .3rem;border-radius:3px;background:none;border:0;cursor:pointer;font:inherit}}
a.dl:hover,button.hide-act:hover{{color:var(--accent)}}
tr.is-hidden td,a.card.is-hidden{{opacity:.62}}
.hid-tag{{font-size:.7rem;padding:.05rem .35rem;border-radius:999px;border:1px solid var(--border);color:var(--muted);margin-left:.35rem;vertical-align:middle}}
.umodal{{position:fixed;inset:0;z-index:250;background:#0d0c0bb8;display:grid;place-items:center;padding:1rem}}
.umodal[hidden]{{display:none}}
.umodal-card{{width:100%;max-width:22rem;background:var(--field);color:var(--ink);border:1px solid var(--line);border-top:3px solid var(--accent);border-radius:6px;padding:1.15rem 1.25rem}}
.umodal-card h2{{margin:0 0 .5rem;font-size:1.05rem}}
.umodal-card input{{width:100%;font:inherit;color:var(--ink);background:var(--paper);border:1px solid var(--border);border-radius:4px;padding:.4rem .6rem;margin:.35rem 0 .65rem}}
.umodal-acts{{display:flex;gap:.5rem;justify-content:flex-end}}
#unlock-err{{font-size:.82rem;color:var(--accent);min-height:1.1em;margin:.2rem 0 .5rem}}
.empty{{text-align:center;color:var(--muted);padding:1.5rem}}
.vtoggle{{display:inline-flex;border:1px solid var(--border);border-radius:4px;overflow:hidden;background:var(--field)}}
.vtoggle button{{border:0;background:transparent;color:var(--muted);font:inherit;font-size:.82rem;padding:.3rem .58rem;cursor:pointer}}
.vtoggle button + button{{border-left:1px solid var(--border)}}
.vtoggle button[aria-pressed="true"]{{background:var(--hover);color:var(--accent);font-weight:600}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(10.5rem,1fr));gap:.85rem}}
.grid[hidden],table[hidden]{{display:none}}
.card{{display:flex;flex-direction:column;gap:.35rem;text-decoration:none;color:var(--ink);background:var(--field);border:1px solid var(--line);border-radius:6px;padding:.45rem;overflow:hidden;content-visibility:auto;contain-intrinsic-size:auto 10.5rem}}
.card:hover{{border-color:var(--accent)}}
.cthumb{{position:relative;height:7.5rem;border-radius:4px;overflow:hidden;background:var(--paper);display:grid;place-items:center;font-size:2.2rem}}
.cthumb.is-icon{{font-size:2.4rem}}
.ctitle{{font-size:.84rem;line-height:1.3;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;word-break:break-word}}
.sentinel{{display:flex;justify-content:center;padding:1rem 0}}
.sentinel[hidden]{{display:none}}
#unmount-status{{font-size:.86rem;color:var(--muted)}}
.lb{{position:fixed;inset:0;z-index:200;background:#0d0c0be8;color:#f5efe6;display:flex;flex-direction:column;user-select:none;-webkit-user-select:none}}
.lb[hidden]{{display:none}}
.lb-bar{{position:absolute;top:0;left:0;right:0;z-index:3;display:flex;justify-content:space-between;align-items:center;gap:.75rem;padding:.65rem 1rem;background:#161412e6;backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);border-bottom:1px solid #ffffff1a;font-size:.9rem;transition:opacity .22s ease,transform .22s ease}}
.lb.chrome-hidden .lb-bar{{opacity:0;transform:translateY(-100%);pointer-events:none}}
.lb.chrome-hidden .lb-nav{{opacity:0;pointer-events:none}}
.lb-title{{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;flex:1;user-select:text;-webkit-user-select:text;cursor:text}}
.lb-count{{color:#b8afa3;font-variant-numeric:tabular-nums;white-space:nowrap}}
.lb-acts{{display:flex;align-items:center;gap:.45rem}}
.lb-acts a,.lb-acts button{{color:#f5efe6;background:#ffffff14;border:1px solid #ffffff2a;border-radius:4px;padding:.28rem .6rem;font:inherit;font-size:.84rem;text-decoration:none;cursor:pointer}}
.lb-acts a:hover,.lb-acts button:hover{{background:#ffffff26;border-color:#fff}}
.lb-acts button[aria-pressed="true"]{{background:var(--accent);border-color:var(--accent);color:#fff}}
.lb-stage{{flex:1;min-height:0;width:100%;height:100%;position:relative;display:grid;place-items:center;overflow:hidden;touch-action:pan-y;cursor:grab}}
.lb-stage.dragging{{cursor:grabbing}}
.lb-stage.zoomed{{cursor:grab;display:block}}
.lb-stage img{{max-width:calc(100vw - 5.5rem);max-height:calc(100vh - 5rem);object-fit:contain;border-radius:3px;pointer-events:none;transition:transform .16s ease-out}}
.lb-stage.zoomed img{{position:absolute;top:50%;left:50%;max-width:none;max-height:none;object-fit:contain;transform:translate(-50%,-50%)}}
.lb-stage.dragging img{{transition:none}}
.lb-stage video{{max-width:calc(100vw - 5.5rem);max-height:calc(100vh - 5rem);width:auto;height:auto;background:#000;border-radius:4px}}
.lb-stage.video-fill video{{width:100%;height:100%;max-width:100%;max-height:100%;object-fit:contain;border-radius:0}}
.lb-stage img[hidden],.lb-stage video[hidden],.lb-msg[hidden]{{display:none}}
.lb-msg{{color:#d2c8bc;font-size:.95rem;text-align:center;padding:1rem}}
.lb-toast{{position:absolute;bottom:1.5rem;left:50%;transform:translateX(-50%);z-index:4;background:#161412dd;color:#f5efe6;border:1px solid #ffffff2a;border-radius:999px;padding:.32rem .85rem;font-size:.86rem;pointer-events:none;opacity:0;transition:opacity .18s ease}}
.lb-toast.show{{opacity:1}}
.lb-nav{{position:absolute;top:50%;transform:translateY(-50%);width:2.75rem;height:3.75rem;border-radius:6px;border:1px solid #ffffff26;background:#161412aa;color:#fff;font-size:1.8rem;line-height:1;display:grid;place-items:center;cursor:pointer;z-index:2;transition:opacity .22s ease,background .15s ease}}
.lb-nav:hover{{background:#161412ee;border-color:#fff}}
.lb-nav:disabled{{opacity:.25;cursor:default}}
.lb-prev{{left:.65rem}}
.lb-next{{right:.65rem}}
@media(max-width:640px){{main{{padding:.85rem .7rem 2.5rem}}th.mtime,td.mtime,th.size,td.size{{display:none}}th,td{{padding:.48rem .45rem}}.thumb-box{{width:4.25rem;height:4.25rem;border-radius:6px}}.ico{{width:4.25rem;font-size:1.8rem}}td.act,th.act{{width:3.8rem}}.grid{{grid-template-columns:repeat(auto-fill,minmax(9.5rem,1fr));gap:.65rem}}.cthumb{{height:9rem}}.lb-stage img{{max-width:98vw}}.lb-nav{{width:2.4rem;height:3.2rem;font-size:1.6rem}}}}
</style>
<script>(function(){{try{{var t=localStorage.getItem('ms.theme');if(t==='light'||t==='dark')document.documentElement.dataset.theme=t;}}catch(e){{}}}})();</script>
<main>
<header>
<nav class="crumbs" aria-label="Breadcrumb">{" <span class='sep'>/</span> ".join(crumbs)}</nav>
<div class="controls">
<input id="filter" type="search" placeholder="Filter filenames…" autocomplete="off" aria-label="Filter filenames">
<button id="rec-btn" class="btn" type="button" aria-pressed="false" title="Include all subfolders (persists across folders)">Recursive</button>
<div class="vtoggle" role="group" aria-label="View mode">
<button id="v-list" type="button" aria-pressed="true">List</button>
<button id="v-grid" type="button" aria-pressed="false">Grid</button>
</div>
<a class="btn" href="{hidden_toggle_href}">{hidden_toggle_label}</a>
{lock_html}
<button id="theme-btn" class="btn" type="button" title="Toggle light / dark theme">◐</button>
{local_nav_html}
{unmount_html}
</div>
</header>
<div class="subbar">
<div class="vtoggle" id="type-pills" role="group" aria-label="File type filter">
<button type="button" data-type="all" aria-pressed="true">All</button>
<button type="button" data-type="images" aria-pressed="false">Images</button>
<button type="button" data-type="videos" aria-pressed="false">Videos</button>
<button type="button" data-type="folders" aria-pressed="false">Folders</button>
</div>
<div class="meta"><span id="summary">Loading…</span> <output id="unmount-status" role="status" aria-live="polite"></output></div>
</div>
<table id="list-view">
<thead><tr>
<th><button type="button" data-sort="name">Name</button></th>
<th class="size"><button type="button" data-sort="size">Size</button></th>
<th class="mtime"><button type="button" data-sort="mtime">Modified</button></th>
<th class="act"></th>
</tr></thead>
<tbody id="rows"></tbody>
</table>
<div id="grid-view" class="grid" hidden></div>
<div id="sentinel" class="sentinel" hidden><button id="load-more" class="btn" type="button">Load more</button></div>
</main>
<div id="unlock-modal" class="umodal" role="dialog" aria-modal="true" aria-label="Unlock hidden items" hidden>
<div class="umodal-card">
<h2 id="unlock-heading">Unlock Hidden Items</h2>
<p id="unlock-note" style="margin:0 0 .45rem;font-size:.82rem;color:var(--muted)" hidden></p>
<input id="unlock-pass" type="password" autocomplete="one-time-code" data-1p-ignore="true" placeholder="Passcode">
<div id="unlock-err" role="alert"></div>
<div class="umodal-acts">
<button id="unlock-cancel" class="btn" type="button">Cancel</button>
<button id="unlock-submit" class="btn" type="button" style="background:var(--accent);border-color:var(--accent);color:#fff">Unlock</button>
</div>
</div>
</div>
<div id="lb" class="lb" role="dialog" aria-modal="true" aria-label="Media viewer" hidden>
<div class="lb-bar">
<span id="lb-title" class="lb-title"></span>
<span id="lb-count" class="lb-count"></span>
<div class="lb-acts">
<button id="lb-zout" type="button" title="Zoom out (-)">−</button>
<button id="lb-zoom" type="button" aria-pressed="false" title="Toggle zoom to fill (F, Z, or double-click)">🔍 Fill</button>
<button id="lb-zin" type="button" title="Zoom in (+)">+</button>
<button id="lb-slide" type="button" aria-pressed="false" title="Toggle slideshow (Space)">▶ Slide</button>
<a id="lb-raw" target="_blank" rel="noopener">↗ Raw</a>
<a id="lb-dl">⬇ Download</a>
<button id="lb-close" type="button" aria-label="Close">✕</button>
</div>
</div>
<div id="lb-stage" class="lb-stage">
<button id="lb-prev" class="lb-nav lb-prev" type="button" aria-label="Previous">‹</button>
<img id="lb-img" alt="" hidden>
<video id="lb-vid" controls playsinline hidden></video>
<p id="lb-msg" class="lb-msg" hidden></p>
<div id="lb-toast" class="lb-toast" role="status" aria-live="polite"></div>
<button id="lb-next" class="lb-nav lb-next" type="button" aria-label="Next">›</button>
</div>
</div>
<script>
'use strict';
const INITIAL_ITEMS = {initial_json};
const CUR_DIR = {json.dumps("/" + decoded_rel if decoded_rel else "/")};
const PARENT_HREF = {json.dumps(parent_href)};
const SHOW_HIDDEN = {json.dumps(show_hidden)};
const PREFIX = {json.dumps(prefix)};
const LS_PREFIX = {json.dumps(ls_prefix)};
const CAN_HIDE = {json.dumps(can_hide_items)};
const HAS_PASSCODE = {json.dumps(has_passcode)};
const UNLOCKED = {json.dumps(unlocked)};
const BATCH = 80;

const filter = document.getElementById('filter');
const recBtn = document.getElementById('rec-btn');
const listEl = document.getElementById('list-view');
const rowsBody = document.getElementById('rows');
const gridEl = document.getElementById('grid-view');
const summaryEl = document.getElementById('summary');
const sentinel = document.getElementById('sentinel');
const loadMoreBtn = document.getElementById('load-more');
const vList = document.getElementById('v-list');
const vGrid = document.getElementById('v-grid');
const typeButtons = [...document.querySelectorAll('#type-pills button[data-type]')];
const sortButtons = [...document.querySelectorAll('th button[data-sort]')];

const TYPE_KEYS = ['images', 'videos', 'folders'];
let recursive = false;
let viewMode = 'list';
let allTypes = true;
let selectedTypes = new Set();
let sortBy = {json.dumps(sort_by)};
let sortOrder = {json.dumps(order)};
let rawItems = [];
let activeItems = [];
let collapsedDirs = new Set();
let rendered = 0;
let isTruncated = false;
let recAbort = null;
let filterTimer = null;

try {{
  if (localStorage.getItem(LS_PREFIX + 'view') === 'grid') viewMode = 'grid';
  if (localStorage.getItem(LS_PREFIX + 'recursive') === '1') recursive = true;
  const savedTypes = localStorage.getItem(LS_PREFIX + 'types');
  if (savedTypes && savedTypes !== 'all') {{
    const parts = savedTypes.split(',').filter((t) => TYPE_KEYS.includes(t));
    if (parts.length) {{
      allTypes = false;
      selectedTypes = new Set(parts);
    }}
  }}
}} catch {{}}

function typeQueryParam() {{
  return allTypes ? 'all' : TYPE_KEYS.filter((t) => selectedTypes.has(t)).join(',');
}}
function escHtml(s) {{
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}}
function fmtSize(n) {{
  const u = ['B','KB','MB','GB','TB'];
  let v = n, i = 0;
  while (v >= 1024 && i < u.length - 1) {{ v /= 1024; i++; }}
  return i === 0 ? v + ' B' : v.toFixed(1) + ' ' + u[i];
}}
function encPath(p) {{
  return p.split('/').map((s) => encodeURIComponent(s)).join('/');
}}
function itemRawHref(it) {{
  return PREFIX + encPath(it.path.replace(/^\\//, '')) + (it.is_dir ? '/' : '');
}}
function itemHref(it) {{
  return it.kind === 'legacy-video' ? (PREFIX + '_play?p=' + encodeURIComponent(it.path)) : itemRawHref(it);
}}
function itemThumbUrl(it) {{
  return it.has_thumb ? (PREFIX + '_thumb?p=' + encodeURIComponent(it.path) + '&v=' + it.mtime_ns + '_' + it.size) : '';
}}

function syncToolbar() {{
  const isGrid = viewMode === 'grid';
  listEl.hidden = isGrid;
  gridEl.hidden = !isGrid;
  vList.setAttribute('aria-pressed', String(!isGrid));
  vGrid.setAttribute('aria-pressed', String(isGrid));
  recBtn.setAttribute('aria-pressed', String(recursive));
  recBtn.textContent = recursive ? 'Recursive: On' : 'Recursive';
  for (const b of typeButtons) {{
    const t = b.dataset.type;
    const pressed = t === 'all' ? allTypes : (!allTypes && selectedTypes.has(t));
    b.setAttribute('aria-pressed', String(pressed));
  }}
}}

function matchesType(it) {{
  if (allTypes) return true;
  if (it.kind === 'image') return selectedTypes.has('images');
  if (it.kind === 'video' || it.kind === 'legacy-video') return selectedTypes.has('videos');
  if (it.is_dir) return selectedTypes.has('folders');
  return false;
}}

function sortList(list) {{
  const rev = sortOrder === 'desc' ? -1 : 1;
  return list.slice().sort((a, b) => {{
    if (a.is_dir !== b.is_dir) return (a.is_dir ? -1 : 1) * (sortOrder === 'desc' && sortBy === 'name' ? -1 : 1);
    if (sortBy === 'size') return ((a.size - b.size) || a.rel.localeCompare(b.rel)) * rev;
    if (sortBy === 'mtime') return (((a.mtime_ts || 0) - (b.mtime_ts || 0)) || a.rel.localeCompare(b.rel)) * rev;
    return a.rel.toLowerCase().localeCompare(b.rel.toLowerCase()) * rev;
  }});
}}

function renderParentPrefix() {{
  if (!PARENT_HREF || recursive) return;
  rowsBody.insertAdjacentHTML('beforeend',
    '<tr data-name=".."><td class="name"><a class="row-main" href="' + escHtml(PARENT_HREF) + '">↩ Parent directory</a></td><td class="size">—</td><td class="mtime">—</td><td class="act"></td></tr>'
  );
  gridEl.insertAdjacentHTML('beforeend',
    '<a class="card" data-name=".." href="' + escHtml(PARENT_HREF) + '"><div class="cthumb is-icon">↩</div><span class="ctitle">Parent directory</span></a>'
  );
}}

function appendBatch() {{
  const end = Math.min(activeItems.length, rendered + BATCH);
  if (rendered === 0) {{
    rowsBody.innerHTML = '';
    gridEl.innerHTML = '';
    renderParentPrefix();
  }}
  if (activeItems.length === 0) {{
    rowsBody.insertAdjacentHTML('beforeend', '<tr><td colspan="4" class="empty">No matching items</td></tr>');
    gridEl.insertAdjacentHTML('beforeend', '<p class="empty">No matching items</p>');
    sentinel.hidden = true;
    updateSummary();
    return;
  }}
  const rHtml = [];
  const cHtml = [];
  for (let i = rendered; i < end; i++) {{
    const it = activeItems[i];
    const rawHref = itemRawHref(it);
    const href = itemHref(it);
    const isMedia = it.kind === 'image' || it.kind === 'video' || it.kind === 'legacy-video';
    const mAttr = isMedia
      ? ' data-media="' + it.kind + '" data-raw="' + escHtml(rawHref) + '" data-relpath="' + escHtml(it.path) + '" data-title="' + escHtml(it.rel) + '"'
      : '';
    const tUrl = itemThumbUrl(it);
    const isVid = it.kind === 'video' || it.kind === 'legacy-video';
    const vBadge = isVid ? '<span class="vid-badge" aria-hidden="true">▶</span>' : '';
    const lead = tUrl
      ? '<span class="thumb-box loading"><span class="fallback-ico">' + it.icon + '</span><img class="lazy-thumb" src="' + escHtml(tUrl) + '" alt="" loading="lazy" decoding="async">' + vBadge + '</span>'
      : '<span class="ico">' + it.icon + '</span>';
    const cardMedia = tUrl
      ? '<div class="cthumb loading"><span class="fallback-ico">' + it.icon + '</span><img class="lazy-thumb" src="' + escHtml(tUrl) + '" alt="" loading="lazy" decoding="async">' + vBadge + '</div>'
      : '<div class="cthumb is-icon">' + it.icon + '</div>';
    const dl = it.is_dir ? '' : '<a class="dl" href="' + escHtml(rawHref) + '?download=1" title="Download">⬇</a>';
    const hideBtn = CAN_HIDE
      ? '<button type="button" class="hide-act" data-hide-path="' + escHtml(it.path) + '" data-currently-hidden="' + (it.is_hidden ? '1' : '0') + '" title="' + (it.is_hidden ? 'Unhide in MediaServe' : 'Hide in MediaServe') + '">' + (it.is_hidden ? '👁' : '🙈') + '</button>'
      : '';
    const hidBadge = it.is_hidden ? '<span class="hid-tag">Hidden</span>' : '';
    let subSpan = '';
    let depth = 0;
    if (recursive && it.rel.includes('/')) {{
      const subDir = it.rel.slice(0, it.rel.lastIndexOf('/'));
      depth = Math.min(6, subDir.split('/').length);
      const fullSubDir = (CUR_DIR === '/' ? '' : CUR_DIR) + '/' + subDir;
      const subHref = PREFIX + encPath(fullSubDir.replace(/^\\//, '')) + '/';
      subSpan = '<span class="rel-sub"><a href="' + escHtml(subHref) + '">' + escHtml(subDir) + '/</a></span>';
    }}
    const rowCls = depth > 0 ? 'row-main nested' : 'row-main';
    const rowStyle = depth > 0 ? ' style="margin-left:' + (depth * 1.1).toFixed(2) + 'rem"' : '';
    const trCls = it.is_hidden ? ' class="is-hidden"' : '';
    const cardCls = it.is_hidden ? 'card is-hidden' : 'card';
    const foldBtn = (recursive && it.is_dir)
      ? '<button type="button" class="fold-btn" data-fold="' + escHtml(it.rel) + '" aria-expanded="' + (collapsedDirs.has(it.rel) ? 'false' : 'true') + '" title="' + (collapsedDirs.has(it.rel) ? 'Expand folder' : 'Collapse folder') + '">' + (collapsedDirs.has(it.rel) ? '▸' : '▾') + '</button>'
      : '';
    rHtml.push(
      '<tr' + trCls + ' data-name="' + escHtml(it.rel.toLowerCase()) + '"><td class="name"><div class="' + rowCls + '"' + rowStyle + '>' + foldBtn + '<a href="' + escHtml(href) + '"' + mAttr + '>' + lead + '</a><div><a href="' + escHtml(href) + '"' + mAttr + '>' + escHtml(it.name) + (it.is_dir ? '/' : '') + '</a>' + hidBadge + subSpan + '</div></div></td>' +
      '<td class="size">' + (it.is_dir ? '—' : fmtSize(it.size)) + '</td><td class="mtime">' + escHtml(it.mtime) + '</td><td class="act">' + hideBtn + dl + '</td></tr>'
    );
    cHtml.push(
      '<a class="' + cardCls + '" data-name="' + escHtml(it.rel.toLowerCase()) + '" href="' + escHtml(href) + '"' + mAttr + ' title="' + escHtml(it.rel) + '">' +
      cardMedia + '<span class="ctitle">' + escHtml(recursive ? it.rel : it.name) + (it.is_dir ? '/' : '') + hidBadge + '</span></a>'
    );
  }}
  rowsBody.insertAdjacentHTML('beforeend', rHtml.join(''));
  gridEl.insertAdjacentHTML('beforeend', cHtml.join(''));
  bindThumbImages();
  rendered = end;
  sentinel.hidden = rendered >= activeItems.length;
  updateSummary();
}}

function bindThumbImages() {{
  for (const img of document.querySelectorAll('img.lazy-thumb:not([data-bound])')) {{
    img.dataset.bound = '1';
    const box = img.parentElement;
    const markLoaded = () => {{
      img.classList.add('loaded');
      if (box) {{ box.classList.remove('loading'); box.classList.add('done'); }}
    }};
    if (img.complete && img.naturalWidth > 0) {{
      markLoaded();
      continue;
    }}
    img.addEventListener('load', markLoaded);
    img.addEventListener('error', () => {{
      const tries = Number(img.dataset.tries || '0');
      if (tries < 2) {{
        img.dataset.tries = String(tries + 1);
        const base = img.dataset.baseSrc || img.src;
        img.dataset.baseSrc = base;
        setTimeout(() => {{
          if (!img.isConnected) return;
          img.src = base + '&_r=' + (tries + 1);
        }}, tries === 0 ? 2000 : 5000);
      }} else {{
        if (box) box.classList.remove('loading');
        img.remove();
      }}
    }});
  }}
}}

function updateSummary() {{
  const total = activeItems.length;
  const shownPart = rendered < total ? (' · Showing 1–' + rendered) : '';
  const truncPart = isTruncated ? ' (first 2,000)' : '';
  const modePart = recursive ? ' · Recursive' : '';
  summaryEl.textContent = total.toLocaleString() + ' item' + (total === 1 ? '' : 's') + shownPart + truncPart + modePart + ' · Read-only';
}}

function isCollapsedDescendant(rel) {{
  if (!recursive || !collapsedDirs.size) return false;
  for (const d of collapsedDirs) {{
    if (rel.startsWith(d + '/')) return true;
  }}
  return false;
}}

function applyCollapseFilter() {{
  activeItems = collapsedDirs.size && recursive
    ? rawItems.filter((it) => !isCollapsedDescendant(it.rel))
    : rawItems;
  rendered = 0;
  appendBatch();
}}

async function refreshList() {{
  syncToolbar();
  const q = filter.value.trim();
  const terms = q.toLowerCase().split(/\\s+/).filter(Boolean);
  if (!recursive) {{
    if (recAbort) recAbort.abort();
    isTruncated = false;
    const filtered = INITIAL_ITEMS.filter((it) => {{
      if (!matchesType(it)) return false;
      if (terms.length) {{
        const hay = it.rel.toLowerCase();
        if (!terms.every((t) => hay.includes(t))) return false;
      }}
      return true;
    }});
    rawItems = sortList(filtered);
    applyCollapseFilter();
    return;
  }}

  if (recAbort) recAbort.abort();
  recAbort = new AbortController();
  summaryEl.textContent = 'Scanning subfolders…';
  try {{
    const url = PREFIX + '_api/search?dir=' + encodeURIComponent(CUR_DIR) +
      '&q=' + encodeURIComponent(q) +
      '&type=' + encodeURIComponent(typeQueryParam()) +
      '&sort=' + encodeURIComponent(sortBy) +
      '&order=' + encodeURIComponent(sortOrder) +
      (SHOW_HIDDEN ? '&all=1' : '');
    const resp = await fetch(url, {{signal: recAbort.signal, cache: 'no-store'}});
    const data = await resp.json();
    isTruncated = Boolean(data.truncated);
    rawItems = data.results || [];
    applyCollapseFilter();
  }} catch (err) {{
    if (err.name !== 'AbortError') summaryEl.textContent = 'Could not scan subfolders.';
  }}
}}

if (typeof IntersectionObserver === 'function') {{
  const io = new IntersectionObserver((entries) => {{
    if (entries.some((e) => e.isIntersecting) && rendered < activeItems.length) appendBatch();
  }}, {{rootMargin: '600px 0px'}});
  io.observe(sentinel);
}}
loadMoreBtn.addEventListener('click', appendBatch);

vList.addEventListener('click', () => {{ viewMode = 'list'; try {{ localStorage.setItem(LS_PREFIX + 'view', 'list'); }} catch {{}} syncToolbar(); }});
vGrid.addEventListener('click', () => {{ viewMode = 'grid'; try {{ localStorage.setItem(LS_PREFIX + 'view', 'grid'); }} catch {{}} syncToolbar(); }});
recBtn.addEventListener('click', () => {{
  recursive = !recursive;
  try {{ localStorage.setItem(LS_PREFIX + 'recursive', recursive ? '1' : '0'); }} catch {{}}
  refreshList();
}});
for (const b of typeButtons) {{
  b.addEventListener('click', () => {{
    const t = b.dataset.type;
    if (t === 'all') {{
      allTypes = true;
      selectedTypes.clear();
    }} else if (allTypes) {{
      allTypes = false;
      selectedTypes = new Set([t]);
    }} else {{
      if (selectedTypes.has(t)) selectedTypes.delete(t);
      else selectedTypes.add(t);
      if (selectedTypes.size === 0) allTypes = true;
    }}
    try {{ localStorage.setItem(LS_PREFIX + 'types', typeQueryParam()); }} catch {{}}
    refreshList();
  }});
}}
for (const b of sortButtons) {{
  b.addEventListener('click', () => {{
    const col = b.dataset.sort;
    sortOrder = (sortBy === col && sortOrder === 'asc') ? 'desc' : 'asc';
    sortBy = col;
    refreshList();
  }});
}}
filter.addEventListener('input', () => {{
  clearTimeout(filterTimer);
  filterTimer = setTimeout(refreshList, recursive ? 240 : 60);
}});

refreshList();

const lb = document.getElementById('lb');
const lbStage = document.getElementById('lb-stage');
const lbImg = document.getElementById('lb-img');
const lbVid = document.getElementById('lb-vid');
const lbMsg = document.getElementById('lb-msg');
const lbTitle = document.getElementById('lb-title');
const lbCount = document.getElementById('lb-count');
const lbZout = document.getElementById('lb-zout');
const lbZoom = document.getElementById('lb-zoom');
const lbZin = document.getElementById('lb-zin');
const lbSlide = document.getElementById('lb-slide');
const lbToast = document.getElementById('lb-toast');
const lbRaw = document.getElementById('lb-raw');
const lbDl = document.getElementById('lb-dl');
const lbPrev = document.getElementById('lb-prev');
const lbNext = document.getElementById('lb-next');
const lbClose = document.getElementById('lb-close');
const ZOOM_STEPS = [0.25, 0.33, 0.5, 0.67, 0.75, 1, 1.25, 1.5, 2, 3, 4];
const SLIDE_STEPS = [1, 1.5, 2, 3, 4, 6, 8, 12, 20];
let lbItems = [];
let lbIdx = -1;
let lbLoadSeq = 0;
let zoomed = false;
let fillAuto = false;
let zoomScale = 1;
let panX = 0, panY = 0;
let slideTimer = null;
let slideSec = 4;
let toastTimer = null;
try {{
  const savedSec = Number(localStorage.getItem('ms.slideSec'));
  if (SLIDE_STEPS.includes(savedSec)) slideSec = savedSec;
}} catch {{}}

function showLbToast(text) {{
  lbToast.textContent = text;
  lbToast.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => lbToast.classList.remove('show'), 1400);
}}

function syncSlideLabel() {{
  const playing = Boolean(slideTimer);
  lbSlide.setAttribute('aria-pressed', String(playing));
  lbSlide.textContent = (playing ? '⏸ ' : '▶ Slide ') + slideSec + 's';
  lbSlide.title = 'Slideshow ' + slideSec + 's (Space to toggle, ↑ faster / ↓ slower)';
}}
syncSlideLabel();

function itemViewUrl(it) {{
  return it.needs_view ? (PREFIX + '_view?p=' + encodeURIComponent(it.path) + '&v=' + it.mtime_ns + '_' + it.size) : itemRawHref(it);
}}

function collectVisibleMedia() {{
  return activeItems
    .filter((it) => it.kind === 'image' || it.kind === 'video' || it.kind === 'legacy-video')
    .map((it) => ({{kind: it.kind, raw: itemRawHref(it), view: itemViewUrl(it), relpath: it.path, title: recursive ? it.rel : it.name}}));
}}

function currentFitScale() {{
  const dpr = window.devicePixelRatio || 1;
  if (!lbImg.naturalWidth || !lbImg.clientWidth) return 1;
  return lbImg.clientWidth / (lbImg.naturalWidth / dpr);
}}

function computeFillScale() {{
  const dpr = window.devicePixelRatio || 1;
  if (!lbImg.naturalWidth || !lbImg.naturalHeight) return 1;
  if (lbStage.clientWidth < 50 || lbStage.clientHeight < 50) return null;
  const stageW = lbStage.clientWidth - 16;
  const stageH = lbStage.clientHeight - 16;
  const baseW = lbImg.naturalWidth / dpr;
  const baseH = lbImg.naturalHeight / dpr;
  return Math.min(stageW / baseW, stageH / baseH);
}}

function applyZoomTransform() {{
  if (zoomed && !lbImg.hidden) {{
    const dpr = window.devicePixelRatio || 1;
    if (lbImg.naturalWidth > 0 && lbImg.naturalHeight > 0) {{
      if (fillAuto) {{
        const fs = computeFillScale();
        if (fs === null) {{
          requestAnimationFrame(() => {{ if (zoomed && !lbImg.hidden) applyZoomUi(); }});
          return;
        }}
        zoomScale = fs;
      }}
      lbImg.style.width = Math.round((lbImg.naturalWidth / dpr) * zoomScale) + 'px';
      lbImg.style.height = Math.round((lbImg.naturalHeight / dpr) * zoomScale) + 'px';
    }} else {{
      lbImg.style.width = '';
      lbImg.style.height = '';
    }}
    lbImg.style.transform = 'translate(calc(-50% + ' + panX + 'px), calc(-50% + ' + panY + 'px))';
  }} else {{
    lbImg.style.width = '';
    lbImg.style.height = '';
    lbImg.style.transform = '';
  }}
}}

function applyZoomUi() {{
  const imgActive = zoomed && !lbImg.hidden;
  const vidActive = zoomed && !lbVid.hidden;
  panX = 0; panY = 0;
  lbStage.classList.toggle('zoomed', imgActive);
  lbStage.classList.toggle('video-fill', vidActive);
  lbZoom.setAttribute('aria-pressed', String(zoomed));
  lbZoom.textContent = zoomed ? ((fillAuto || vidActive) ? '🔍 Fill' : ('🔍 ' + Math.round(zoomScale * 100) + '%')) : '🔍 Fill';
  applyZoomTransform();
}}

function setZoom(next, scale = null) {{
  zoomed = Boolean(next);
  if (!zoomed) {{
    fillAuto = false;
    zoomScale = 1;
  }} else if (scale === null) {{
    fillAuto = true;
    zoomScale = computeFillScale();
  }} else {{
    fillAuto = false;
    zoomScale = Math.max(0.2, Math.min(4, scale));
  }}
  applyZoomUi();
}}

let chromeTimer = null;
let overBar = false;
const lbBar = document.querySelector('.lb-bar');
function showLbChrome(autoHide = true) {{
  lb.classList.remove('chrome-hidden');
  clearTimeout(chromeTimer);
  if (autoHide && !lb.hidden && !overBar) {{
    chromeTimer = setTimeout(() => {{
      if (!lb.hidden && !overBar) lb.classList.add('chrome-hidden');
    }}, 2200);
  }}
}}
lbBar.addEventListener('pointerenter', () => {{ overBar = true; showLbChrome(false); }});
lbBar.addEventListener('pointerleave', () => {{ overBar = false; showLbChrome(true); }});
lb.addEventListener('pointermove', () => {{ if (!lb.hidden) showLbChrome(true); }});
lb.addEventListener('pointerdown', () => {{ if (!lb.hidden) showLbChrome(true); }});

function stepZoom(dir) {{
  if (lbImg.hidden) return;
  const cur = zoomed ? zoomScale : currentFitScale();
  let target = cur;
  if (dir > 0) {{
    target = ZOOM_STEPS.find((s) => s > cur + 0.02) || ZOOM_STEPS[ZOOM_STEPS.length - 1];
  }} else {{
    const lower = ZOOM_STEPS.filter((s) => s < cur - 0.02);
    target = lower.length ? lower[lower.length - 1] : ZOOM_STEPS[0];
  }}
  setZoom(true, target);
}}

lbImg.addEventListener('load', () => {{
  lbMsg.hidden = true;
  if (zoomed && !lbImg.hidden) applyZoomUi();
}});
lbImg.addEventListener('error', () => {{
  if (!lb.hidden && !lbImg.hidden && lbImg.getAttribute('src')) {{
    lbMsg.textContent = 'Could not render image — try Raw or Download above.';
    lbMsg.hidden = false;
  }}
}});
window.addEventListener('resize', () => {{
  if (!lb.hidden && zoomed && fillAuto && !lbImg.hidden) applyZoomUi();
}});

function stopSlide() {{
  if (slideTimer) {{ clearInterval(slideTimer); slideTimer = null; }}
  syncSlideLabel();
}}

function startSlideTimer() {{
  if (slideTimer) clearInterval(slideTimer);
  slideTimer = setInterval(() => {{
    if (lb.hidden || !lbItems.length) {{ stopSlide(); return; }}
    const n = lbItems.length;
    for (let step = 1; step <= n; step++) {{
      const cand = (lbIdx + step) % n;
      if (lbItems[cand].kind === 'image') {{
        showLb(cand, true);
        return;
      }}
    }}
    showLb((lbIdx + 1) % n, true);
  }}, slideSec * 1000);
  syncSlideLabel();
}}

function stepSlideSpeed(faster) {{
  const curIdx = SLIDE_STEPS.indexOf(slideSec);
  const idx = curIdx >= 0 ? curIdx : SLIDE_STEPS.indexOf(4);
  const nextIdx = faster ? Math.max(0, idx - 1) : Math.min(SLIDE_STEPS.length - 1, idx + 1);
  slideSec = SLIDE_STEPS[nextIdx];
  try {{ localStorage.setItem('ms.slideSec', String(slideSec)); }} catch {{}}
  if (slideTimer) startSlideTimer();
  else syncSlideLabel();
  showLbToast('Slide speed: ' + slideSec + 's');
}}

function toggleSlide() {{
  if (slideTimer) {{ stopSlide(); showLbChrome(true); return; }}
  startSlideTimer();
  showLbChrome(true);
}}

function resetVideo() {{
  lbVid.pause();
  lbVid.removeAttribute('src');
  lbVid.load();
  lbVid.hidden = true;
}}

async function showLb(idx, fromSlide = false) {{
  if (!lbItems.length) return;
  if (!fromSlide && slideTimer) startSlideTimer();
  lbIdx = Math.max(0, Math.min(idx, lbItems.length - 1));
  const seq = ++lbLoadSeq;
  const item = lbItems[lbIdx];
  resetVideo();
  lbImg.hidden = true;
  lbMsg.hidden = true;

  lbTitle.textContent = item.title;
  lbCount.textContent = (lbIdx + 1) + ' / ' + lbItems.length;
  lbRaw.href = item.raw;
  lbDl.href = item.raw + '?download=1';
  lbPrev.disabled = lbIdx === 0;
  lbNext.disabled = lbIdx === lbItems.length - 1;
  lbZout.hidden = item.kind !== 'image';
  lbZoom.hidden = false;
  lbZin.hidden = item.kind !== 'image';

  if (item.kind === 'image') {{
    lbImg.src = item.view || item.raw;
    lbImg.hidden = false;
    applyZoomUi();
    for (const n of [lbIdx - 1, lbIdx + 1]) {{
      if (lbItems[n] && lbItems[n].kind === 'image') {{ const pre = new Image(); pre.src = lbItems[n].view || lbItems[n].raw; }}
    }}
  }} else if (item.kind === 'video') {{
    stopSlide();
    lbVid.src = item.raw;
    lbVid.hidden = false;
    applyZoomUi();
    lbVid.play().catch(() => {{}});
  }} else if (item.kind === 'legacy-video') {{
    stopSlide();
    applyZoomUi();
    lbMsg.textContent = 'Preparing H.264 stream (first play transcodes on the fly)…';
    lbMsg.hidden = false;
    try {{
      const resp = await fetch(PREFIX + '_api/prepare?p=' + encodeURIComponent(item.relpath), {{cache: 'no-store'}});
      const data = await resp.json().catch(() => ({{}}));
      if (seq !== lbLoadSeq || lb.hidden) return;
      if (!resp.ok || !data.stream) throw new Error(data.error || 'Transcode failed.');
      lbMsg.hidden = true;
      lbVid.src = data.stream;
      lbVid.hidden = false;
      applyZoomUi();
      lbVid.play().catch(() => {{}});
    }} catch (err) {{
      if (seq !== lbLoadSeq || lb.hidden) return;
      lbMsg.textContent = 'Could not play in browser: ' + err.message + ' — use Download above.';
    }}
  }}
}}

function openLb(rawHref) {{
  lbItems = collectVisibleMedia();
  const idx = lbItems.findIndex((x) => x.raw === rawHref);
  if (idx < 0) return;
  lb.hidden = false;
  showLb(idx);
  showLbChrome(true);
  lbClose.focus();
}}

function closeLb() {{
  clearTimeout(chromeTimer);
  lb.classList.remove('chrome-hidden');
  stopSlide();
  setZoom(false);
  resetVideo();
  lb.hidden = true;
  lbImg.removeAttribute('src');
}}

document.addEventListener('click', (event) => {{
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const a = event.target instanceof Element ? event.target.closest('a[data-media]') : null;
  if (!a) return;
  event.preventDefault();
  openLb(a.dataset.raw);
}});

lbPrev.addEventListener('click', (e) => {{ e.stopPropagation(); if (lbIdx > 0) showLb(lbIdx - 1); }});
lbNext.addEventListener('click', (e) => {{ e.stopPropagation(); if (lbIdx < lbItems.length - 1) showLb(lbIdx + 1); }});
lbZout.addEventListener('click', (e) => {{ e.stopPropagation(); stepZoom(-1); }});
lbZoom.addEventListener('click', (e) => {{ e.stopPropagation(); setZoom(!zoomed); }});
lbZin.addEventListener('click', (e) => {{ e.stopPropagation(); stepZoom(1); }});
lbSlide.addEventListener('click', (e) => {{ e.stopPropagation(); toggleSlide(); }});
lbClose.addEventListener('click', closeLb);
lbStage.addEventListener('dblclick', (e) => {{
  if (e.target instanceof Element && e.target.closest('button,video')) return;
  if (!lbImg.hidden) setZoom(!zoomed);
}});
lbStage.addEventListener('wheel', (e) => {{
  if (lb.hidden || lbImg.hidden) return;
  e.preventDefault();
  stepZoom(e.deltaY < 0 ? 1 : -1);
}}, {{passive: false}});

document.addEventListener('keydown', (event) => {{
  if (lb.hidden) return;
  const onVideo = document.activeElement === lbVid;
  if (event.key === 'Escape') {{ event.preventDefault(); closeLb(); }}
  else if (event.key === 'ArrowLeft' && (!onVideo || event.shiftKey)) {{ event.preventDefault(); if (lbIdx > 0) showLb(lbIdx - 1); }}
  else if (event.key === 'ArrowRight' && (!onVideo || event.shiftKey)) {{ event.preventDefault(); if (lbIdx < lbItems.length - 1) showLb(lbIdx + 1); }}
  else if (event.key === 'ArrowUp' && !onVideo && !lbImg.hidden) {{ event.preventDefault(); stepSlideSpeed(true); }}
  else if (event.key === 'ArrowDown' && !onVideo && !lbImg.hidden) {{ event.preventDefault(); stepSlideSpeed(false); }}
  else if ((event.key === 'f' || event.key === 'F' || event.key === 'z' || event.key === 'Z') && (!lbImg.hidden || !lbVid.hidden)) {{ event.preventDefault(); setZoom(!zoomed); }}
  else if ((event.key === '+' || event.key === '=') && !lbImg.hidden) {{ event.preventDefault(); stepZoom(1); }}
  else if ((event.key === '-' || event.key === '_') && !lbImg.hidden) {{ event.preventDefault(); stepZoom(-1); }}
  else if (event.key === '0' && !lbImg.hidden) {{ event.preventDefault(); setZoom(false); }}
  else if (event.key === ' ' && !onVideo && !lbImg.hidden) {{ event.preventDefault(); toggleSlide(); }}
}});

let dragStartX = null, dragStartY = null;
let dragDx = 0, dragDy = 0;
let basePanX = 0, basePanY = 0;
let dragId = null;
lbStage.addEventListener('pointerdown', (e) => {{
  if (e.target instanceof Element && e.target.closest('button,video')) return;
  if (e.pointerType === 'touch' && !zoomed) return;
  dragStartX = e.clientX;
  dragStartY = e.clientY;
  dragDx = 0; dragDy = 0;
  basePanX = panX; basePanY = panY;
  dragId = e.pointerId;
  lbStage.classList.add('dragging');
  try {{ lbStage.setPointerCapture(dragId); }} catch {{}}
}});
lbStage.addEventListener('pointermove', (e) => {{
  if (dragStartX === null || e.pointerId !== dragId) return;
  dragDx = e.clientX - dragStartX;
  dragDy = e.clientY - dragStartY;
  if (zoomed && !lbImg.hidden) {{
    panX = basePanX + dragDx;
    panY = basePanY + dragDy;
    applyZoomTransform();
  }} else if (!lbImg.hidden) {{
    lbImg.style.transform = 'translateX(' + dragDx + 'px)';
  }}
}});
function endDrag(e) {{
  if (dragStartX === null || e.pointerId !== dragId) return;
  const dx = dragDx;
  dragStartX = null; dragStartY = null;
  dragDx = 0; dragDy = 0;
  lbStage.classList.remove('dragging');
  try {{ lbStage.releasePointerCapture(dragId); }} catch {{}}
  dragId = null;
  if (zoomed && !lbImg.hidden) return;
  if (dx <= -55 && lbIdx < lbItems.length - 1) showLb(lbIdx + 1);
  else if (dx >= 55 && lbIdx > 0) showLb(lbIdx - 1);
  else if (!lbImg.hidden) lbImg.style.transform = '';
}}
lbStage.addEventListener('pointerup', endDrag);
lbStage.addEventListener('pointercancel', endDrag);

const themeBtn = document.getElementById('theme-btn');
if (themeBtn) {{
  const syncThemeBtn = () => {{
    const cur = document.documentElement.dataset.theme || 'auto';
    themeBtn.textContent = cur === 'light' ? '☀' : (cur === 'dark' ? '☾' : '◐');
    themeBtn.title = 'Theme: ' + cur + ' (click to cycle System / Light / Dark)';
  }};
  themeBtn.addEventListener('click', () => {{
    const cur = document.documentElement.dataset.theme || 'auto';
    const next = cur === 'auto' ? 'light' : (cur === 'light' ? 'dark' : 'auto');
    if (next === 'auto') {{
      delete document.documentElement.dataset.theme;
      try {{ localStorage.removeItem('ms.theme'); }} catch {{}}
    }} else {{
      document.documentElement.dataset.theme = next;
      try {{ localStorage.setItem('ms.theme', next); }} catch {{}}
    }}
    syncThemeBtn();
  }});
  syncThemeBtn();
}}

const unlockBtn = document.getElementById('unlock-btn');
const initPwBtn = document.getElementById('init-pw-btn');
const lockBtn = document.getElementById('lock-btn');
const unlockModal = document.getElementById('unlock-modal');
const unlockHeading = document.getElementById('unlock-heading');
const unlockNote = document.getElementById('unlock-note');
const unlockPass = document.getElementById('unlock-pass');
const unlockErr = document.getElementById('unlock-err');
const unlockSubmit = document.getElementById('unlock-submit');
const unlockCancel = document.getElementById('unlock-cancel');
let modalMode = 'unlock';
let pendingHidePath = '';

function openUnlockModal(mode = 'unlock', hidePath = '') {{
  if (!unlockModal) return;
  modalMode = mode;
  pendingHidePath = hidePath || '';
  unlockErr.textContent = '';
  unlockPass.value = '';
  if (mode === 'init') {{
    unlockHeading.textContent = 'Set Hidden-Items Passcode';
    unlockNote.textContent = hidePath
      ? 'Set a passcode (4+ chars) to protect hidden items. You will stay unlocked until you click 🔓 Lock.'
      : 'Set a passcode (4+ chars) to unlock and view hidden items in this root.';
    unlockNote.hidden = false;
    unlockSubmit.textContent = hidePath ? 'Set & Hide' : 'Set & Unlock';
  }} else {{
    unlockHeading.textContent = 'Unlock Hidden Items';
    unlockNote.hidden = true;
    unlockSubmit.textContent = 'Unlock';
  }}
  unlockModal.hidden = false;
  unlockPass.focus();
}}
async function doUnlock() {{
  const pw = unlockPass.value;
  unlockPass.value = '';
  if (!pw) {{ unlockErr.textContent = 'Enter passcode.'; unlockPass.focus(); return; }}
  unlockSubmit.disabled = true;
  try {{
    const endpoint = modalMode === 'init' ? '_api/init-passcode' : '_api/unlock';
    const body = modalMode === 'init' ? {{passcode: pw, hide_path: pendingHidePath}} : {{passcode: pw}};
    const resp = await fetch(PREFIX + endpoint, {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify(body),
    }});
    const data = await resp.json().catch(() => ({{}}));
    if (resp.ok) {{ location.reload(); return; }}
    unlockErr.textContent = data.error || 'Could not unlock.';
    unlockPass.focus();
  }} finally {{
    unlockSubmit.disabled = false;
  }}
}}
async function doLock() {{
  await fetch(PREFIX + '_api/lock', {{method: 'POST'}});
  location.reload();
}}
if (unlockBtn) unlockBtn.addEventListener('click', () => openUnlockModal('unlock'));
if (initPwBtn) initPwBtn.addEventListener('click', () => openUnlockModal('init'));
if (lockBtn) lockBtn.addEventListener('click', doLock);
if (unlockCancel) unlockCancel.addEventListener('click', () => {{ unlockModal.hidden = true; }});
if (unlockSubmit) unlockSubmit.addEventListener('click', doUnlock);
if (unlockPass) unlockPass.addEventListener('keydown', (e) => {{
  if (e.key === 'Enter') {{ e.preventDefault(); doUnlock(); }}
  if (e.key === 'Escape') {{ unlockModal.hidden = true; }}
}});
document.addEventListener('keydown', (e) => {{
  if (e.shiftKey && (e.key === 'L' || e.key === 'l') && document.activeElement !== filter && HAS_PASSCODE) {{
    e.preventDefault();
    if (UNLOCKED) doLock();
    else openUnlockModal('unlock');
  }}
}});
rowsBody.addEventListener('click', async (e) => {{
  const foldBtn = e.target.closest('button.fold-btn');
  if (foldBtn) {{
    e.preventDefault();
    e.stopPropagation();
    const rel = foldBtn.dataset.fold;
    if (collapsedDirs.has(rel)) collapsedDirs.delete(rel);
    else collapsedDirs.add(rel);
    applyCollapseFilter();
    return;
  }}
  const btn = e.target.closest('button.hide-act');
  if (!btn) return;
  e.preventDefault();
  e.stopPropagation();
  const relPath = btn.dataset.hidePath;
  const currentlyHidden = btn.dataset.currentlyHidden === '1';
  if (!HAS_PASSCODE && !currentlyHidden) {{
    openUnlockModal('init', relPath);
    return;
  }}
  const resp = await fetch(PREFIX + '_api/hide', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{path: relPath, hidden: !currentlyHidden}}),
  }});
  if (resp.ok) location.reload();
}});

const unmountBtn = document.getElementById('unmount-btn');
const unmountStatus = document.getElementById('unmount-status');
if (unmountBtn) {{
  unmountBtn.addEventListener('click', async () => {{
    if (!window.confirm('Unmount this volume now?')) return;
    unmountBtn.disabled = true;
    unmountStatus.textContent = 'Unmounting…';
    try {{
      const resp = await fetch(PREFIX + '_api/unmount', {{method: 'POST'}});
      const data = await resp.json().catch(() => ({{}}));
      if (resp.ok) {{
        unmountStatus.textContent = 'Unmounted — reloading…';
        location.reload();
        return;
      }}
      unmountStatus.textContent = data.error || 'Could not unmount.';
    }} catch {{
      unmountStatus.textContent = 'Could not reach server.';
    }} finally {{
      unmountBtn.disabled = false;
    }}
  }});
}}
</script>
</html>
"""
        self._send_bytes(200, "text/html; charset=utf-8", page.encode("utf-8"), head_only=head_only)

    def _serve_player(self, path: Path, rel_p: str, prefix: str, head_only: bool) -> None:
        norm_rel = "/" + posixpath.normpath("/" + unquote(rel_p)).lstrip("/")
        parent_rel = posixpath.dirname(norm_rel)
        if not parent_rel.endswith("/"):
            parent_rel += "/"
        back_href = prefix + "/".join(quote(seg, safe="") for seg in parent_rel.lstrip("/").split("/") if seg)
        if parent_rel != "/" and not back_href.endswith("/"):
            back_href += "/"
        raw_href = prefix + "/".join(quote(seg, safe="") for seg in norm_rel.lstrip("/").split("/")) + "?download=1"
        prepare_url = prefix + "_api/prepare?p=" + quote(norm_rel, safe="/")
        title = html.escape(path.name)
        page = f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<link rel="icon" type="image/png" href="{html.escape(prefix)}favicon.png">
<link rel="apple-touch-icon" href="{html.escape(prefix)}apple-touch-icon.png">
<style>
:root{{color-scheme:dark;--bg:#111;--panel:#1c1917;--ink:#f0eae0;--muted:#a99d8e;--accent:#e07f6f;--border:#3a322b}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif;display:flex;flex-direction:column}}
header{{display:flex;justify-content:space-between;align-items:center;gap:.8rem;flex-wrap:wrap;padding:.75rem 1.2rem;background:var(--panel);border-bottom:1px solid var(--border)}}
h1{{margin:0;font-size:1rem;font-weight:600;word-break:break-word}}
.actions{{display:flex;gap:.55rem;flex-wrap:wrap}}
a.btn{{color:var(--ink);background:transparent;border:1px solid var(--border);border-radius:4px;padding:.3rem .68rem;text-decoration:none;font-size:.86rem}}
a.btn:hover{{border-color:var(--accent);color:var(--accent)}}
main{{flex:1;display:grid;place-items:center;padding:1rem}}
video{{max-width:100%;max-height:calc(100vh - 5.5rem);width:auto;height:auto;background:#000;border-radius:4px}}
video[hidden]{{display:none}}
#status{{color:var(--muted);font-size:.95rem;text-align:center;max-width:34rem}}
</style>
<header>
<h1>{title}</h1>
<div class="actions">
<a class="btn" href="{html.escape(back_href)}">← Back to folder</a>
<a class="btn" href="{html.escape(raw_href)}">⬇ Download original</a>
</div>
</header>
<main>
<p id="status" role="status" aria-live="polite">Preparing H.264 stream (first play transcodes on the fly)…</p>
<video id="player" controls autoplay playsinline hidden></video>
</main>
<script>
'use strict';
const status = document.getElementById('status');
const player = document.getElementById('player');
fetch({json.dumps(prepare_url)}, {{cache: 'no-store'}})
  .then(async (r) => {{
    const data = await r.json().catch(() => ({{}}));
    if (!r.ok || !data.stream) throw new Error(data.error || 'Transcode failed.');
    status.hidden = true;
    player.src = data.stream;
    player.hidden = false;
    player.play().catch(() => {{}});
  }})
  .catch((err) => {{
    status.textContent = 'Could not play in browser: ' + err.message + ' — use Download original above.';
  }});
</script>
</html>
"""
        self._send_bytes(200, "text/html; charset=utf-8", page.encode("utf-8"), head_only=head_only)

    def _serve_file(self, path: Path, force_download: bool, head_only: bool, override_name: str | None = None) -> None:
        try:
            st_f = path.stat()
        except OSError:
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not found\n", head_only=head_only)
            return

        file_size = st_f.st_size
        disp_name = override_name or path.name
        ctype, _ = mimetypes.guess_type(disp_name)
        if not ctype:
            ctype = "application/octet-stream"
        content_type = f"{ctype}; charset=utf-8" if ctype.startswith("text/") else ctype

        is_inline = (not force_download) and (ctype.startswith(INLINE_MIME_PREFIXES) or ctype in INLINE_MIME_EXACT)
        disp = "inline" if is_inline else "attachment"
        ascii_name = disp_name.encode("ascii", "replace").decode("ascii").replace('"', "'").replace("\r", "").replace("\n", "")
        disp_hdr = f"{disp}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(disp_name)}"

        range_hdr = self.headers.get("Range")
        start = 0
        end = file_size - 1
        status = 200

        if range_hdr and file_size > 0:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_hdr.strip())
            if m:
                s_str, e_str = m.groups()
                if s_str and e_str:
                    start, end = int(s_str), int(e_str)
                elif s_str:
                    start, end = int(s_str), file_size - 1
                elif e_str:
                    suffix = int(e_str)
                    start = max(0, file_size - suffix)
                    end = file_size - 1
                if start > end or start >= file_size:
                    self.send_response(416)
                    self._send_headers_common()
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = min(end, file_size - 1)
                status = 206

        length = 0 if file_size == 0 else (end - start + 1)
        self.send_response(status)
        self._send_headers_common()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Disposition", disp_hdr)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-cache")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Content-Length", str(length))
        self.end_headers()

        if head_only or length == 0:
            return

        try:
            with path.open("rb") as fh:
                if start:
                    fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
