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
from .labels import (
    LABELS_FILENAME,
    LABELS_LOCK_FILENAME,
    MAX_LABEL_BYTES,
    FinderTagCache,
    LabelIndex,
    LabelStore,
    PreconditionFailedError,
    ReadOnlyRootError,
    ast_needs_finder_tags,
    compute_etag,
    encode_labels,
    filter_labels_for_visibility,
    matches_search_ast,
    parse_search_query,
)
from .mounts import MountProvider, create_mount_provider, inspect_path
from .tree_index import RootTreeIndex
from .privacy import (
    OPEN_TTL_SECS,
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
_SLIDESHOW_FX_JS: bytes = (_ASSETS_DIR / "slideshow-fx.js").read_bytes() if (_ASSETS_DIR / "slideshow-fx.js").is_file() else b""
_LABELS_UI_JS: bytes = (_ASSETS_DIR / "labels-ui.js").read_bytes() if (_ASSETS_DIR / "labels-ui.js").is_file() else b""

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
    LABELS_FILENAME,
    LABELS_LOCK_FILENAME,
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
        self.labels: LabelStore = LabelStore(self.mount.mount_point)
        self.finder_tags: FinderTagCache = FinderTagCache(self.mount.mount_point)
        self.tree_index: RootTreeIndex = RootTreeIndex(self.mount.mount_point, self.finder_tags, HIDDEN_NAMES)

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
                    rt_new = RootRuntime(rc)
                    rt_new.tree_index.warm_async()
                    new_map[rc.slug] = rt_new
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


def _root_lock_page(rt: RootRuntime, prefix: str, app_prefix: str = "", can_admin: bool = False) -> str:
    ap = app_prefix.rstrip("/")
    heading = html.escape(rt.config.label)
    admin_link = f'<a class="link-btn" href="{html.escape(ap)}/_admin">⚙ Admin</a>' if can_admin else ""
    return f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<title>{heading} — Password Required</title>
<link rel="manifest" href="{html.escape(ap)}/manifest.webmanifest">
<link rel="icon" type="image/png" href="{html.escape(prefix)}favicon.png?v=3">
<link rel="apple-touch-icon" href="{html.escape(prefix)}apple-touch-icon.png?v=3">
<style>
:root{{color-scheme:light dark;--paper:#faf8f3;--ink:#252019;--muted:#60554b;--accent:#873a30;--line:#ded6c9;--border:#b7a797;--field:#fffdf8}}
@media(prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--paper:#181512;--ink:#ece4d8;--muted:#a99d8e;--accent:#d97b6c;--line:#332c25;--border:#54493e;--field:#221e1a}}}}
:root[data-theme="light"]{{color-scheme:light;--paper:#faf8f3;--ink:#252019;--muted:#60554b;--accent:#873a30;--line:#ded6c9;--border:#b7a797;--field:#fffdf8}}
:root[data-theme="dark"]{{color-scheme:dark;--paper:#181512;--ink:#ece4d8;--muted:#a99d8e;--accent:#d97b6c;--line:#332c25;--border:#54493e;--field:#221e1a}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--paper);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif;padding:1.25rem}}
main{{max-width:25rem;width:100%;background:var(--field);border:1px solid var(--line);border-top:4px solid var(--accent);border-radius:8px;padding:1.5rem 1.65rem}}
.top-row{{display:flex;justify-content:space-between;align-items:center;gap:.6rem;margin-bottom:.35rem}}
h1{{margin:0;font-size:1.35rem;line-height:1.2}}
.link-btn{{font-size:.82rem;color:var(--ink);background:var(--paper);border:1px solid var(--border);border-radius:4px;padding:.24rem .55rem;text-decoration:none}}
.link-btn:hover{{border-color:var(--accent);color:var(--accent)}}
p{{margin:.4rem 0 1rem;font-size:.9rem;color:var(--muted)}}
form{{display:grid;gap:.65rem}}
input[type="password"]{{width:100%;font:inherit;color:var(--ink);background:var(--paper);border:1px solid var(--border);border-radius:5px;padding:.52rem .7rem;min-height:44px}}
button[type="submit"]{{font:inherit;font-weight:600;color:#fff;background:var(--accent);border:1px solid var(--accent);border-radius:5px;padding:.52rem .9rem;min-height:44px;cursor:pointer}}
button[type="submit"]:disabled{{opacity:.6;cursor:default}}
#err{{font-size:.86rem;color:var(--accent);min-height:1.2em;margin-top:.35rem}}
</style>
<script>(function(){{try{{var t=localStorage.getItem('ms.theme');if(t==='light'||t==='dark')document.documentElement.dataset.theme=t;}}catch(e){{}}}})();</script>
<main>
<div class="top-row"><h1>🔒 {heading}</h1>{admin_link}</div>
<p>Enter the password to open this root.</p>
<form id="open-form">
<input id="open-pw" type="password" autocomplete="current-password" placeholder="Password" autofocus required>
<button id="open-btn" type="submit">Unlock Root</button>
</form>
<div id="err" role="alert"></div>
</main>
<script>
'use strict';
const PREFIX = {json.dumps(prefix)};
const form = document.getElementById('open-form');
const pwEl = document.getElementById('open-pw');
const btn = document.getElementById('open-btn');
const errEl = document.getElementById('err');
form.addEventListener('submit', async (e) => {{
  e.preventDefault();
  const pw = pwEl.value;
  if (!pw) return;
  btn.disabled = true;
  errEl.textContent = '';
  try {{
    const resp = await fetch(PREFIX + '_api/open-unlock', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{passcode: pw}}),
    }});
    const data = await resp.json().catch(() => ({{}}));
    if (resp.ok) {{ location.reload(); return; }}
    errEl.textContent = data.error || 'Incorrect password.';
    pwEl.value = '';
    pwEl.focus();
  }} catch {{
    errEl.textContent = 'Could not reach server.';
  }} finally {{
    btn.disabled = false;
  }}
}});
</script>
</html>
"""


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
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<title>{heading}</title>
<link rel="manifest" href="{html.escape(app_prefix.rstrip('/'))}/manifest.webmanifest">
<link rel="icon" type="image/png" href="{html.escape(prefix)}favicon.png?v=3">
<link rel="apple-touch-icon" href="{html.escape(prefix)}apple-touch-icon.png?v=3">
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
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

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
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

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
        morsel = jar.get(self.server.unlock.cookie_name(rt.config.slug, scope="unlock"))
        if not morsel:
            return False
        return self.server.unlock.verify_token(rt.config.slug, morsel.value, h, scope="unlock")

    def _is_root_open_authorized(self, rt: RootRuntime) -> bool:
        h = rt.config.access_passcode_hash
        if not h:
            return True
        raw_cookie = self.headers.get("Cookie") or ""
        if not raw_cookie:
            return False
        jar = SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:
            return False
        morsel = jar.get(self.server.unlock.cookie_name(rt.config.slug, scope="open"))
        if not morsel:
            return False
        return self.server.unlock.verify_token(rt.config.slug, morsel.value, h, scope="open")

    def _is_path_blocked(self, rt: RootRuntime, rel_path: str) -> bool:
        parts = [p for p in unquote(rel_path).replace("\\", "/").split("/") if p]
        if any(p in (LABELS_FILENAME, LABELS_LOCK_FILENAME) for p in parts):
            return True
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
        if not self._is_root_open_authorized(rt):
            self._send_bytes(401, "text/plain; charset=utf-8", b"Password required\n")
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

        if sub_path == "/_api/open-unlock":
            if not rt.config.access_passcode_hash:
                self._send_json(200, {"status": "ok", "open": True})
                return
            data = self._read_json_body()
            if data is None:
                self._send_json(400, {"error": "Invalid JSON body."})
                return
            code, err = self.server.unlock.check_and_record_attempt(
                rt.config.slug,
                str(data.get("passcode") or ""),
                rt.config.access_passcode_hash,
                scope="open",
            )
            if code != 200:
                self._send_json(code, {"error": err})
                return
            tok = self.server.unlock.make_token(rt.config.slug, rt.config.access_passcode_hash, ttl=OPEN_TTL_SECS, scope="open")
            cname = self.server.unlock.cookie_name(rt.config.slug, scope="open")
            cookie = f"{cname}={tok}; HttpOnly; SameSite=Lax; Path={prefix}; Max-Age={OPEN_TTL_SECS}"
            self._send_json(200, {"status": "ok", "open": True}, extra_headers=[("Set-Cookie", cookie)])
            return

        if sub_path == "/_api/open-lock":
            cname = self.server.unlock.cookie_name(rt.config.slug, scope="open")
            cookie = f"{cname}=; HttpOnly; SameSite=Lax; Path={prefix}; Max-Age=0"
            self._send_json(200, {"status": "ok", "open": False}, extra_headers=[("Set-Cookie", cookie)])
            return

        if not self._is_root_open_authorized(rt):
            self._send_json(401, {"error": "Password required to access this root."})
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
                rt.tree_index.invalidate()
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
            cookie = f"{cname}={tok}; HttpOnly; SameSite=Lax; Path={prefix}; Max-Age={UNLOCK_TTL_SECS}"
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
            cookie = f"{cname}={tok}; HttpOnly; SameSite=Lax; Path={prefix}; Max-Age={UNLOCK_TTL_SECS}"
            self._send_json(200, {"status": "ok", "unlocked": True}, extra_headers=[("Set-Cookie", cookie)])
            return

        if sub_path == "/_api/lock":
            cname = self.server.unlock.cookie_name(rt.config.slug)
            cookie = f"{cname}=; HttpOnly; SameSite=Lax; Path={prefix}; Max-Age=0"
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

        if sub_path == "/_api/labels/toggle":
            if not rt.mount.is_available():
                self._send_json(503, {"error": "Volume unmounted."})
                return
            data = self._read_json_body()
            if not data or not data.get("path"):
                self._send_json(400, {"error": "Path is required."})
                return
            item_path = str(data.get("path") or "")
            if self._is_path_blocked(rt, item_path):
                self._send_json(404, {"error": "Not found."})
                return
            label_id = data.get("label_id")
            assigned = data.get("assigned")
            create_name = data.get("create_name")
            try:
                _, updated_data, etag, target_id = rt.labels.toggle_item(
                    item_path=item_path,
                    label_id=str(label_id) if label_id is not None else None,
                    assigned=bool(assigned) if assigned is not None else None,
                    create_name=str(create_name) if create_name is not None else None,
                )
            except ReadOnlyRootError as exc:
                self._send_json(403, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except OSError as exc:
                self._send_json(503, {"error": f"Could not save labels: {exc}"})
                return
            unlocked = self._is_hidden_unlocked(rt)
            vis = filter_labels_for_visibility(updated_data, rt.config.hidden_paths, unlocked, is_path_hidden)
            self._send_json(
                200,
                {"status": "ok", "label_id": target_id, "labels": vis["labels"], "version": vis["version"]},
                extra_headers=[("ETag", etag), ("X-Labels-Writable", "1" if rt.labels.is_writable() else "0")],
            )
            return

        self._send_json(404, {"error": "Not found."})

    def do_PUT(self) -> None:
        parsed = urlsplit(self.path)
        app_prefix, raw_path = self._strip_app_prefix(parsed.path)
        rt, sub_path, _ = self._detect_root_and_subpath(raw_path, app_prefix)
        if rt is None or sub_path != "/_api/labels":
            self._send_json(404, {"error": "Not found."})
            return
        if not self._check_root_acl(rt):
            self._send_json(403, {"error": "Forbidden."})
            return
        if not self._is_root_open_authorized(rt):
            self._send_json(401, {"error": "Password required to access this root."})
            return
        if not rt.mount.is_available():
            self._send_json(503, {"error": "Volume unmounted."})
            return
        if_match = (self.headers.get("If-Match") or "").strip()
        if not if_match:
            self._send_json(400, {"error": "Missing If-Match header."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length."})
            return
        if length <= 0 or length > MAX_LABEL_BYTES:
            self._send_json(400, {"error": "Invalid labels payload size."})
            return
        raw_body = self.rfile.read(length)
        unlocked = self._is_hidden_unlocked(rt)
        # If root is passcode-locked, preserve hidden-path assignments from current disk state
        # so a locked client renaming/editing visible labels never drops hidden items.
        if not unlocked and rt.config.hidden_paths:
            try:
                _, cur_disk, _ = rt.labels.get()
                incoming = json.loads(raw_body.decode("utf-8"))
                if isinstance(incoming, dict) and isinstance(incoming.get("labels"), list):
                    hidden_by_id: dict[str, list[str]] = {}
                    for cur_lbl in cur_disk.get("labels", []):
                        h_items = [p for p in cur_lbl.get("items", []) if is_path_hidden(p.lstrip("/"), rt.config.hidden_paths)]
                        if h_items:
                            hidden_by_id[cur_lbl["id"]] = h_items
                    for inc_lbl in incoming["labels"]:
                        if isinstance(inc_lbl, dict) and isinstance(inc_lbl.get("items"), list):
                            extra = hidden_by_id.get(inc_lbl.get("id", ""), [])
                            if extra:
                                existing_set = set(inc_lbl["items"])
                                for hp in extra:
                                    if hp not in existing_set:
                                        inc_lbl["items"].append(hp)
                    raw_body = encode_labels(incoming)
            except Exception:
                pass
        try:
            _, updated_data, new_etag = rt.labels.put(raw_body, if_match)
        except PreconditionFailedError as exc:
            self._send_json(412, {"error": str(exc)})
            return
        except ReadOnlyRootError as exc:
            self._send_json(403, {"error": str(exc)})
            return
        except (ValueError, UnicodeDecodeError) as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except OSError as exc:
            self._send_json(503, {"error": f"Could not save labels: {exc}"})
            return
        vis = filter_labels_for_visibility(updated_data, rt.config.hidden_paths, unlocked, is_path_hidden)
        self._send_json(
            200,
            vis,
            extra_headers=[("ETag", new_etag), ("X-Labels-Writable", "1" if rt.labels.is_writable() else "0")],
        )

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
            body = render_admin_html(
                str(self.server.config_path),
                bool(cache_mod.FFMPEG_BIN),
                app_prefix=app_prefix,
                accent_color=self.server.config.accent_color,
            ).encode("utf-8")
            self._send_bytes(200, "text/html; charset=utf-8", body, head_only=head_only)
            return
        if raw_path == "/_admin/api/roots":
            items = []
            for rt in self.server.list_runtimes():
                d = rt.config.to_dict()
                d.pop("hidden_passcode_hash", None)
                d.pop("access_passcode_hash", None)
                has_pw = bool(rt.config.hidden_passcode_hash)
                d["has_passcode"] = has_pw
                d["has_access_passcode"] = bool(rt.config.access_passcode_hash)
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
                    "auto_lock_on_background": self.server.config.auto_lock_on_background,
                    "accent_color": self.server.config.accent_color,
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
                data.setdefault("access_passcode_hash", existing.access_passcode_hash)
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
            out.pop("access_passcode_hash", None)
            out["has_passcode"] = bool(rc.hidden_passcode_hash)
            out["has_access_passcode"] = bool(rc.access_passcode_hash)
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
        if raw_path.startswith("/_admin/api/roots/") and raw_path.endswith("/access-passcode"):
            slug = unquote(raw_path[len("/_admin/api/roots/"):-len("/access-passcode")]).strip("/")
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
            if rc.access_passcode_hash and not verify_passcode(cur_pw, rc.access_passcode_hash):
                self._send_json(403, {"error": "Incorrect current password."})
                return
            if new_pw and len(new_pw) < 4:
                self._send_json(400, {"error": "Password must be at least 4 characters."})
                return
            rc.access_passcode_hash = hash_passcode(new_pw) if new_pw else ""
            self.server.save_and_reload(cfg)
            self._send_json(200, {"status": "ok", "has_access_passcode": bool(rc.access_passcode_hash)})
            return
        if raw_path.startswith("/_admin/api/roots/") and raw_path.endswith("/reset-access-passcode"):
            slug = unquote(raw_path[len("/_admin/api/roots/"):-len("/reset-access-passcode")]).strip("/")
            data = self._read_json_body() or {}
            cfg = load_config(self.server.config_path)
            rc = cfg.get_root(slug)
            if rc is None:
                self._send_json(404, {"error": "Root not found."})
                return
            new_pw = str(data.get("new_passcode") or "")
            if new_pw and len(new_pw) < 4:
                self._send_json(400, {"error": "Password must be at least 4 characters."})
                return
            ok, err = authenticate_local_owner(f"reset the open password for {rc.label}")
            if not ok:
                self._send_json(403, {"error": err or "Touch ID / Mac password authentication failed."})
                return
            rc.access_passcode_hash = hash_passcode(new_pw) if new_pw else ""
            self.server.save_and_reload(cfg)
            self._send_json(200, {"status": "ok", "has_access_passcode": bool(rc.access_passcode_hash)})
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
            if "auto_lock_on_background" in data:
                cfg.auto_lock_on_background = bool(data["auto_lock_on_background"])
            if "accent_color" in data:
                ac = str(data["accent_color"] or "brick").strip().lower()
                if ac in ("brick", "ocean", "sage", "amber", "indigo", "slate"):
                    cfg.accent_color = ac
            self.server.save_and_reload(cfg)
            self._send_json(
                200,
                {
                    "status": "ok",
                    "show_dock_icon": cfg.show_dock_icon,
                    "hide_empty_media_dirs": cfg.hide_empty_media_dirs,
                    "allow_remote_admin": cfg.allow_remote_admin,
                    "auto_lock_on_background": cfg.auto_lock_on_background,
                    "accent_color": cfg.accent_color,
                },
            )
            return
        if raw_path == "/_admin/api/reload":
            self.server.reload_config()
            self._send_json(200, {"status": "ok"})
            return
        self._send_json(404, {"error": "Not found."})

    def _serve_manifest(self, head_only: bool, app_prefix: str = "") -> None:
        ap = app_prefix.rstrip("/")
        scope = f"{ap}/" if ap else "/"
        manifest = {
            "name": "MediaServe",
            "short_name": "MediaServe",
            "start_url": scope,
            "scope": scope,
            "display": "standalone",
            "display_override": ["fullscreen", "standalone"],
            "background_color": "#181512",
            "theme_color": "#181512",
            "icons": [
                {"src": f"{ap}/apple-touch-icon.png?v=3", "sizes": "180x180", "type": "image/png"},
                {"src": f"{ap}/favicon.png?v=3", "sizes": "512x512", "type": "image/png"},
            ],
        }
        body = json.dumps(manifest).encode("utf-8")
        self._send_bytes(200, "application/manifest+json; charset=utf-8", body, head_only=head_only, cache_control="no-cache")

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
<html lang="en" data-accent="{html.escape(self.server.config.accent_color)}">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<title>MediaServe</title>
<link rel="manifest" href="{html.escape(ap)}/manifest.webmanifest">
<link rel="icon" type="image/png" href="{html.escape(ap)}/favicon.png?v=3">
<link rel="apple-touch-icon" href="{html.escape(ap)}/apple-touch-icon.png?v=3">
<style>
:root{{color-scheme:light dark;--paper:#faf8f3;--ink:#252019;--muted:#60554b;--accent:#873a30;--line:#ded6c9;--border:#b7a797;--field:#fffdf8;--ok:#2f6f4e}}
@media(prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--paper:#181512;--ink:#ece4d8;--muted:#a99d8e;--accent:#d97b6c;--line:#332c25;--border:#54493e;--field:#221e1a;--ok:#5fb989}}}}
:root[data-theme="light"]{{color-scheme:light;--paper:#faf8f3;--ink:#252019;--muted:#60554b;--accent:#873a30;--line:#ded6c9;--border:#b7a797;--field:#fffdf8;--ok:#2f6f4e}}
:root[data-theme="dark"]{{color-scheme:dark;--paper:#181512;--ink:#ece4d8;--muted:#a99d8e;--accent:#d97b6c;--line:#332c25;--border:#54493e;--field:#221e1a;--ok:#5fb989}}
*{{box-sizing:border-box}}
html,body{{overflow-x:clip;overscroll-behavior-x:none;touch-action:pan-y;max-width:100%}}
.ptr-ind{{position:fixed;top:max(.55rem,calc(env(safe-area-inset-top) + .35rem));left:50%;transform:translate(-50%,-160%);z-index:240;pointer-events:none;background:var(--field);color:var(--muted);border:1px solid var(--border);border-radius:999px;padding:.32rem .85rem;font-size:.8rem;font-weight:600;box-shadow:0 6px 18px rgba(0,0,0,.22);opacity:0;transition:transform .18s ease,opacity .18s ease,background .12s ease,color .12s ease,border-color .12s ease}}
.ptr-ind.pulling{{transition:none;opacity:1}}
.ptr-ind.ready{{background:var(--accent);border-color:var(--accent);color:#fff}}
body{{margin:0;background:var(--paper);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif}}
main{{max-width:46rem;margin:0 auto;padding:max(2rem,calc(env(safe-area-inset-top) + .85rem)) max(1.25rem,env(safe-area-inset-right)) max(2rem,env(safe-area-inset-bottom)) max(1.25rem,env(safe-area-inset-left))}}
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
const _isStandalonePwa = window.navigator.standalone === true || window.matchMedia('(display-mode: standalone)').matches;
if (_isStandalonePwa) {{
  document.addEventListener('click', (e) => {{
    if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const a = e.target instanceof Element ? e.target.closest('a[href]') : null;
    if (!a || a.target === '_blank' || a.hasAttribute('download')) return;
    const u = new URL(a.href, location.href);
    if (u.origin !== location.origin) return;
    e.preventDefault();
    location.assign(u.href);
  }});
}}
</script>
</html>
"""
        self._send_bytes(200, "text/html; charset=utf-8", page.encode("utf-8"), head_only=head_only)

    def _dispatch(self, head_only: bool) -> None:
        parsed = urlsplit(self.path)
        app_prefix, raw_path = self._strip_app_prefix(parsed.path)
        qs = parse_qs(parsed.query)

        if raw_path == "/manifest.webmanifest":
            self._serve_manifest(head_only, app_prefix=app_prefix)
            return
        if raw_path in ("/favicon.png", "/favicon.ico") and _FAVICON_PNG:
            self._send_bytes(200, "image/png", _FAVICON_PNG, head_only=head_only, cache_control="public, max-age=86400")
            return
        if raw_path == "/favicon.svg" and _FAVICON_SVG:
            self._send_bytes(200, "image/svg+xml", _FAVICON_SVG, head_only=head_only, cache_control="public, max-age=86400")
            return
        if raw_path == "/apple-touch-icon.png" and _APPLE_TOUCH_PNG:
            self._send_bytes(200, "image/png", _APPLE_TOUCH_PNG, head_only=head_only, cache_control="public, max-age=86400")
            return
        if raw_path == "/slideshow-fx.js" and _SLIDESHOW_FX_JS:
            self._send_bytes(200, "text/javascript; charset=utf-8", _SLIDESHOW_FX_JS, head_only=head_only, cache_control="no-cache")
            return
        if raw_path == "/labels-ui.js" and _LABELS_UI_JS:
            self._send_bytes(200, "text/javascript; charset=utf-8", _LABELS_UI_JS, head_only=head_only, cache_control="no-cache")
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
            if not self._is_root_open_authorized(rt_d):
                self._send_bytes(401, "text/plain; charset=utf-8", b"Password required\n", head_only=head_only)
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

        if sub_path == "/manifest.webmanifest":
            self._serve_manifest(head_only, app_prefix=app_prefix)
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
        if sub_path == "/slideshow-fx.js" and _SLIDESHOW_FX_JS:
            self._send_bytes(200, "text/javascript; charset=utf-8", _SLIDESHOW_FX_JS, head_only=head_only, cache_control="no-cache")
            return
        if sub_path == "/labels-ui.js" and _LABELS_UI_JS:
            self._send_bytes(200, "text/javascript; charset=utf-8", _LABELS_UI_JS, head_only=head_only, cache_control="no-cache")
            return
        if not self._is_root_open_authorized(rt):
            if sub_path.startswith(("/_api/", "/_thumb", "/_view", "/_stream", "/_play")):
                self._send_json(401, {"error": "Password required to access this root."}, head_only=head_only)
            else:
                page = _root_lock_page(rt, prefix, app_prefix=app_prefix, can_admin=self._can_access_admin()).encode("utf-8")
                self._send_bytes(401, "text/html; charset=utf-8", page, head_only=head_only)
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
            try:
                req_w = int(qs.get("w", ["0"])[0])
            except ValueError:
                req_w = 0
            thumb_dim = 640 if req_w > 320 else None
            thumb_path, retryable = rt.caches.thumbs.get_or_build(target, st_f, max_dim=thumb_dim)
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

        if sub_path == "/_api/labels":
            _, data, etag = rt.labels.get()
            unlocked = self._is_hidden_unlocked(rt)
            if (self.headers.get("If-None-Match") or "").strip() == etag:
                self.send_response(304)
                self._send_headers_common()
                self.send_header("ETag", etag)
                self.send_header("X-Labels-Writable", "1" if rt.labels.is_writable() else "0")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            vis = filter_labels_for_visibility(data, rt.config.hidden_paths, unlocked, is_path_hidden)
            self._send_json(
                200,
                vis,
                head_only=head_only,
                extra_headers=[("ETag", etag), ("X-Labels-Writable", "1" if rt.labels.is_writable() else "0")],
            )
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
            self._serve_player(target, rel_p, prefix, head_only, autoplay=rt.config.video_autoplay)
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
        q_raw = (qs.get("q", [""])[0] or "").strip()
        hidden_only = qs.get("hidden_only", [""])[0] == "1"
        req_labels = [x.strip() for x in qs.get("label", []) if x.strip()]
        label_mode = (qs.get("label_mode", ["all"])[0] or "all").strip().lower()
        if label_mode not in ("all", "any"):
            label_mode = "all"
        q_ast = parse_search_query(q_raw)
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
        if hidden_only and not unlocked:
            self._send_json(200, {"dir": rel_dir, "results": [], "truncated": False}, head_only=head_only)
            return
        _, raw_label_data, _ = rt.labels.get()
        vis_label_data = filter_labels_for_visibility(raw_label_data, rt.config.hidden_paths, unlocked, is_path_hidden)
        label_index = LabelIndex(vis_label_data)
        hidden_paths = rt.config.hidden_paths
        hide_empty_dirs = self.server.config.hide_empty_media_dirs
        base_rel_clean = unquote(rel_dir).strip("/")
        base_prefix = (base_rel_clean + "/") if base_rel_clean else ""
        base_prefix_len = len(base_prefix)

        snapshot, still_building = rt.tree_index.get_snapshot(include_dots=show_hidden)
        if still_building and not snapshot:
            self._send_json(200, {"results": [], "truncated": False, "has_more": False, "indexing": True}, head_only=head_only)
            return
        try:
            offset = max(0, int(qs.get("offset", ["0"])[0] or "0"))
        except ValueError:
            offset = 0
        try:
            limit = max(1, min(2000, int(qs.get("limit", ["2000"])[0] or "2000")))
        except ValueError:
            limit = 2000
        reverse = order == "desc"
        is_name_sort = sort_by not in ("size", "mtime", "ctime")
        tree_mode = want_dirs
        collapsed_prefixes = (
            tuple(c.strip("/") + "/" for c in qs.get("collapsed", []) if c.strip("/"))
            if tree_mode
            else ()
        )
        matched: list[tuple[Any, str, bool, list[str], list[str]]] = []
        has_more = False
        slice_start = 0
        # Snapshot is pre-sorted in alphabetical preorder.
        # - When folders are included (tree_mode): descend folders in alphabetical preorder,
        #   and sort each folder's contiguous run of direct files by name/size/mtime (like `ls -lR --sort`).
        #   For offset > 0, only buffer the single directory file-run that straddles `offset` so
        #   page boundaries stay 100% exact without stat()ing skipped directories.
        # - When folders are NOT included: sort all matching files as a single flat batch mixing directories.
        seen_count = 0
        tree_name_desc = tree_mode and is_name_sort and reverse
        need_local_sort = tree_mode and (not is_name_sort)
        pending_run: list[tuple[Any, str, bool, list[str], list[str]]] = []
        pending_parent: str | None = None
        for te in snapshot:
            if base_prefix:
                if not te.rel_clean.startswith(base_prefix):
                    continue
                rel_from_base = te.rel_clean[base_prefix_len:]
            else:
                rel_from_base = te.rel_clean
            if collapsed_prefixes and rel_from_base.startswith(collapsed_prefixes):
                continue
            if not show_hidden and te.is_dot:
                continue
            if hide_empty_dirs:
                if te.is_dir and not (te.has_media or (show_hidden and te.has_dot_media)):
                    continue
                if te.kind == "file":
                    continue
            if not all_types:
                if te.kind == "dir" and not want_dirs:
                    continue
                if te.kind == "image" and "images" not in type_tokens:
                    continue
                if te.kind in ("video", "legacy-video") and "videos" not in type_tokens:
                    continue
                if te.kind == "file":
                    continue
            item_hidden = is_path_hidden(te.rel_clean, hidden_paths) if hidden_paths else False
            if item_hidden and not unlocked:
                continue
            if hidden_only and not item_hidden:
                continue
            direct_lbls, inherited_lbls = label_index.effective_for_path(te.path)
            eff_lbl_set = set(direct_lbls) | set(inherited_lbls)
            if req_labels:
                if label_mode == "any":
                    if not any(label_index.matches_label_query(rl, eff_lbl_set) for rl in req_labels):
                        continue
                else:
                    if not all(label_index.matches_label_query(rl, eff_lbl_set) for rl in req_labels):
                        continue
            if q_ast is not None:
                probe_item = {
                    "name": te.name,
                    "rel": rel_from_base,
                    "path": te.path,
                    "is_dir": te.is_dir,
                    "kind": te.kind,
                    "is_hidden": item_hidden,
                }
                if not matches_search_ast(q_ast, probe_item, eff_lbl_set, label_index, unlocked):
                    continue
            item_tup = (te, rel_from_base, item_hidden, direct_lbls, inherited_lbls)
            if tree_mode and not tree_name_desc:
                if seen_count < offset:
                    if need_local_sort and not te.is_dir:
                        cur_p = rel_from_base.rsplit("/", 1)[0] if "/" in rel_from_base else ""
                        if cur_p != pending_parent:
                            pending_run = [item_tup]
                            pending_parent = cur_p
                        else:
                            pending_run.append(item_tup)
                    else:
                        pending_run = []
                        pending_parent = None
                    seen_count += 1
                    continue
                if seen_count == offset and pending_run:
                    # Only include pending_run if the item at `offset` continues the same directory's file run
                    cur_p = rel_from_base.rsplit("/", 1)[0] if "/" in rel_from_base else ""
                    if not te.is_dir and cur_p == pending_parent:
                        slice_start = len(pending_run)
                        matched.extend(pending_run)
                    pending_run = []
                    pending_parent = None
                if len(matched) - slice_start >= limit:
                    if not need_local_sort:
                        has_more = True
                        break
                    prev_m = matched[-1]
                    prev_parent = prev_m[1].rsplit("/", 1)[0] if "/" in prev_m[1] else ""
                    cur_parent = rel_from_base.rsplit("/", 1)[0] if "/" in rel_from_base else ""
                    if te.is_dir or prev_m[0].is_dir or cur_parent != prev_parent or (len(matched) - slice_start) >= limit + 500:
                        has_more = True
                        break
                matched.append(item_tup)
                seen_count += 1
            else:
                matched.append(item_tup)

        sorting = False
        sort_done = 0
        sort_total = 0
        if tree_mode:
            if tree_name_desc:
                # Keep every parent folder above its children while sorting sibling folders & files Z->A.
                class _DescStr:
                    __slots__ = ("s",)
                    def __init__(self, s: str) -> None:
                        self.s = s
                    def __lt__(self, other: "_DescStr") -> bool:
                        return self.s > other.s
                    def __eq__(self, other: object) -> bool:
                        return isinstance(other, _DescStr) and self.s == other.s

                def _preorder_desc_key(m: tuple[Any, str, bool, list[str], list[str]]) -> list[tuple[int, _DescStr]]:
                    te_m, rel_b = m[0], m[1]
                    parts = rel_b.lower().split("/")
                    if te_m.is_dir:
                        return [(1, _DescStr(p)) for p in parts]
                    return [(1, _DescStr(p)) for p in parts[:-1]] + [(0, _DescStr(parts[-1]))]

                matched.sort(key=_preorder_desc_key)
                has_more = (offset + limit) < len(matched)
                matched = matched[offset : offset + limit]
            else:
                # Folders stay in alphabetical preorder; sort each contiguous run of direct files in-place.
                if need_local_sort:
                    i = 0
                    n_m = len(matched)
                    while i < n_m:
                        if matched[i][0].is_dir:
                            i += 1
                            continue
                        parent_i = matched[i][1].rsplit("/", 1)[0] if "/" in matched[i][1] else ""
                        j = i + 1
                        while j < n_m and not matched[j][0].is_dir:
                            parent_j = matched[j][1].rsplit("/", 1)[0] if "/" in matched[j][1] else ""
                            if parent_j != parent_i:
                                break
                            j += 1
                        if j - i > 1:
                            chunk = matched[i:j]
                            if sort_by == "size":
                                for m in chunk:
                                    m[0].ensure_stat()
                                chunk.sort(key=lambda m: (m[0].size, m[0].name.lower()), reverse=reverse)
                            elif sort_by == "mtime":
                                for m in chunk:
                                    m[0].ensure_stat()
                                chunk.sort(key=lambda m: (m[0].mtime_ts, m[0].name.lower()), reverse=reverse)
                            elif sort_by == "ctime":
                                for m in chunk:
                                    m[0].ensure_stat()
                                chunk.sort(key=lambda m: (m[0].ctime_ts, m[0].name.lower()), reverse=reverse)
                            else:
                                chunk.sort(key=lambda m: m[0].name.lower(), reverse=reverse)
                            matched[i:j] = chunk
                        i = j
                if len(matched) - slice_start > limit:
                    has_more = True
                matched = matched[slice_start : slice_start + limit]
        else:
            # Flat batch mode (no folders): sort all matching files across directories together.
            if sort_by in ("size", "mtime", "ctime"):
                sort_total = len(matched)
                if sort_total <= limit:
                    for m in matched:
                        m[0].ensure_stat()
                    sort_done = sort_total
                else:
                    sort_done, sort_total, sorting = rt.tree_index.warm_stats_async([m[0] for m in matched])
                    if sorting and sort_done < 300:
                        seeded = 0
                        for m in matched:
                            if not m[0].stat_loaded:
                                m[0].ensure_stat()
                                seeded += 1
                                if seeded >= 300:
                                    break
                        sort_done += seeded
                if sort_by == "size":
                    matched.sort(key=lambda m: (m[0].size, m[0].name.lower(), m[1].lower()), reverse=reverse)
                elif sort_by == "ctime":
                    matched.sort(key=lambda m: (m[0].ctime_ts, m[0].name.lower(), m[1].lower()), reverse=reverse)
                else:
                    matched.sort(key=lambda m: (m[0].mtime_ts, m[0].name.lower(), m[1].lower()), reverse=reverse)
                if sorting:
                    matched.sort(key=lambda m: 0 if m[0].stat_loaded else 1)
            else:
                matched.sort(key=lambda m: (m[0].name.lower(), m[1].lower()), reverse=reverse)
            has_more = (offset + limit) < len(matched)
            matched = matched[offset : offset + limit]

        truncated = has_more

        results = []
        for te, rel_from_base, item_hidden, direct_lbls, inherited_lbls in matched:
            if not te.ensure_stat():
                continue
            results.append({
                "name": te.name,
                "rel": rel_from_base,
                "path": te.path,
                "is_dir": te.is_dir,
                "kind": te.kind,
                "size": te.size,
                "mtime_ts": te.mtime_ts,
                "ctime_ts": te.ctime_ts,
                "mtime": te.mtime_str,
                "mtime_ns": te.mtime_ns,
                "has_thumb": rt.config.thumbs_enabled and (not te.is_dir) and (te.ext in ALL_THUMB_EXTS),
                "needs_view": (not te.is_dir) and (te.ext in CONVERT_IMAGE_EXTS),
                "is_hidden": item_hidden,
                "labels": direct_lbls,
                "inherited_labels": inherited_lbls,
                "fs_tags": te.fs_tags,
                "fs_inherited_tags": te.fs_inherited_tags,
                "icon": icon_for(te.name, te.is_dir),
            })
        payload: dict[str, Any] = {
            "results": results,
            "truncated": truncated,
            "has_more": has_more,
            "offset": offset,
            "next_offset": offset + len(results),
        }
        if sorting:
            payload["sorting"] = True
            payload["sort_done"] = sort_done
            payload["sort_total"] = sort_total
        self._send_json(200, payload, head_only=head_only)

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
                        "ctime": float(getattr(st_f, "st_birthtime", st_f.st_ctime)),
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
        elif sort_by == "ctime":
            entries.sort(key=lambda e: (not e["is_dir"], e["ctime"], e["name"].lower()), reverse=reverse)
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
                "ctime_ts": e["ctime"],
                "mtime": datetime.fromtimestamp(e["mtime"]).strftime("%Y-%m-%d %H:%M"),
                "mtime_ns": e["mtime_ns"],
                "has_thumb": rt.config.thumbs_enabled and (not is_dir) and (ext in ALL_THUMB_EXTS),
                "needs_view": (not is_dir) and (ext in CONVERT_IMAGE_EXTS),
                "is_hidden": bool(e.get("is_hidden")),
                "icon": icon_for(name, is_dir),
            })

        cur_dir_info = None
        if decoded_rel:
            cur_dir_info = {
                "path": "/" + decoded_rel,
                "name": decoded_rel.split("/")[-1],
                "is_hidden": is_path_hidden(decoded_rel, hidden_paths) if hidden_paths else False,
            }
        cur_dir_info_json = json.dumps(cur_dir_info, ensure_ascii=False).replace("</", "<\\/")
        _, raw_label_data, labels_etag = rt.labels.get()
        vis_label_data = filter_labels_for_visibility(raw_label_data, rt.config.hidden_paths, unlocked, is_path_hidden)
        labels_writable = rt.labels.is_writable()
        rt.tree_index.warm_async()
        initial_finder_tags_json = "[]"
        initial_labels_json = json.dumps(vis_label_data, ensure_ascii=False).replace("</", "<\\/")
        initial_json = json.dumps(initial_items, ensure_ascii=False).replace("</", "<\\/")
        hidden_toggle_href = "?all=0" if show_hidden else "?all=1"
        hidden_toggle_label = "Hide dotfiles" if show_hidden else "Show dotfiles"
        can_unmount = rt.mount.status().get("can_unmount", False)
        unmount_html = '<button id="unmount-btn" class="btn danger mob-extra" type="button">Unmount</button>' if can_unmount else ""
        can_admin = self._can_access_admin()
        can_hide_items = bool(has_passcode and (unlocked or can_admin))
        ap = app_prefix.rstrip("/")
        _svg_lock = '<svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>'
        _svg_unlock = '<svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 7.4-2"/></svg>'
        _svg_gear = '<svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>'
        lock_html = (
            (f'<button id="lock-btn" class="btn mob-extra" type="button" aria-pressed="true" title="Lock hidden items (Shift+L)">{_svg_unlock} Lock Private</button>' if unlocked
             else f'<button id="unlock-btn" class="btn mob-extra" type="button" title="Unlock hidden items (Shift+L)">{_svg_lock} Private</button>')
            if has_passcode
            else (
                f'<button id="init-pw-btn" class="btn mob-extra" type="button" title="Set a passcode to unlock &amp; view hidden items">{_svg_lock} Hidden ({len(hidden_paths)})</button>'
                if (can_admin and hidden_paths)
                else ""
            )
        )
        open_lock_html = (
            f'<button id="open-lock-btn" class="btn" type="button" title="Lock this root (require password to reopen)" aria-label="Lock Root">{_svg_lock}<span class="lock-btn-txt"> Lock Root</span></button>'
            if rt.config.access_passcode_hash
            else ""
        )
        local_nav_html = (
            f'<a id="admin-nav-link" class="btn mob-extra" href="{html.escape(ap)}/_admin" title="MediaServe Admin, Roots &amp; Settings">{_svg_gear} Admin</a>'
            if can_admin
            else ""
        )
        hidden_only_btn_html = (
            f'<button id="hidden-only-btn" class="btn mob-extra" type="button" aria-pressed="false" '
            f'title="Show only private/hidden items (or type is:hidden)">{_svg_lock} Private Only</button>'
            if unlocked
            else ""
        )
        title_path = f"{rt.config.label}/{decoded_rel}" if decoded_rel else rt.config.label
        ls_prefix = f"ms.{rt.config.slug}."

        page = f"""<!doctype html>
<html lang="en" data-accent="{html.escape(self.server.config.accent_color)}">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<title>{html.escape(title_path)}</title>
<link rel="manifest" href="{html.escape(ap)}/manifest.webmanifest">
<link rel="icon" type="image/png" href="{html.escape(prefix)}favicon.png?v=3">
<link rel="apple-touch-icon" href="{html.escape(prefix)}apple-touch-icon.png?v=3">
<style>
:root{{color-scheme:light dark;--paper:#f8f6f2;--ink:#1c1916;--muted:#6e655c;--accent:#a64d36;--line:rgba(28,25,22,.11);--border:rgba(28,25,22,.18);--field:#ffffff;--hover:#f1ede6;--glass:rgba(248,246,242,.82);--specular:rgba(255,255,255,.72);--card-shadow:0 2px 10px rgba(28,25,22,.06)}}
@media(prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--paper:#131110;--ink:#f4efe9;--muted:#9e958b;--accent:#d4836a;--line:rgba(255,255,255,.12);--border:rgba(255,255,255,.17);--field:#1e1b19;--hover:#272320;--glass:rgba(22,20,18,.80);--specular:rgba(255,255,255,.11);--card-shadow:0 4px 16px rgba(0,0,0,.32)}}}}
:root[data-theme="light"]{{color-scheme:light;--paper:#f8f6f2;--ink:#1c1916;--muted:#6e655c;--accent:#a64d36;--line:rgba(28,25,22,.11);--border:rgba(28,25,22,.18);--field:#ffffff;--hover:#f1ede6;--glass:rgba(248,246,242,.82);--specular:rgba(255,255,255,.72);--card-shadow:0 2px 10px rgba(28,25,22,.06)}}
:root[data-theme="dark"]{{color-scheme:dark;--paper:#131110;--ink:#f4efe9;--muted:#9e958b;--accent:#d4836a;--line:rgba(255,255,255,.12);--border:rgba(255,255,255,.17);--field:#1e1b19;--hover:#272320;--glass:rgba(22,20,18,.80);--specular:rgba(255,255,255,.11);--card-shadow:0 4px 16px rgba(0,0,0,.32)}}
:root[data-accent="ocean"]{{--accent:#256385}}
:root[data-accent="sage"]{{--accent:#3d6b52}}
:root[data-accent="amber"]{{--accent:#9a6522}}
:root[data-accent="indigo"]{{--accent:#4c4f99}}
:root[data-accent="slate"]{{--accent:#4a5568}}
@media(prefers-color-scheme:dark){{:root:not([data-theme="light"])[data-accent="ocean"]{{--accent:#6aaad0}}:root:not([data-theme="light"])[data-accent="sage"]{{--accent:#7db896}}:root:not([data-theme="light"])[data-accent="amber"]{{--accent:#d9a45b}}:root:not([data-theme="light"])[data-accent="indigo"]{{--accent:#8e93e0}}:root:not([data-theme="light"])[data-accent="slate"]{{--accent:#94a3b8}}}}
:root[data-theme="dark"][data-accent="ocean"]{{--accent:#6aaad0}}
:root[data-theme="dark"][data-accent="sage"]{{--accent:#7db896}}
:root[data-theme="dark"][data-accent="amber"]{{--accent:#d9a45b}}
:root[data-theme="dark"][data-accent="indigo"]{{--accent:#8e93e0}}
:root[data-theme="dark"][data-accent="slate"]{{--accent:#94a3b8}}
*{{box-sizing:border-box}}
html,body{{overflow-x:clip;overscroll-behavior-x:none;touch-action:pan-y;max-width:100%}}
.btn-svg{{width:1.05rem;height:1.05rem;display:inline-block;vertical-align:-.15em;flex:none}}
.btn.icon-toggle{{padding:.34rem .55rem;min-width:2.35rem;justify-content:center}}
.lbl-btn-cnt{{font-size:.76rem;font-weight:700;font-variant-numeric:tabular-nums;line-height:1}}
.fld-svg{{width:1.48rem;height:1.22rem;display:inline-block;vertical-align:middle;color:var(--accent);filter:drop-shadow(0 1px 2px rgba(0,0,0,.18))}}
.cthumb.is-icon .fld-svg{{width:3.3rem;height:2.72rem}}
.ptr-ind{{position:fixed;top:max(.55rem,calc(env(safe-area-inset-top) + .35rem));left:50%;transform:translate(-50%,-160%);z-index:240;pointer-events:none;background:var(--glass);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);color:var(--muted);border:1px solid var(--border);border-radius:999px;padding:.32rem .85rem;font-size:.8rem;font-weight:600;box-shadow:inset 0 1px 0 var(--specular),0 6px 18px rgba(0,0,0,.22);opacity:0;transition:transform .18s ease,opacity .18s ease,background .12s ease,color .12s ease,border-color .12s ease}}
.ptr-ind.pulling{{transition:none;opacity:1}}
.ptr-ind.ready{{background:var(--accent);border-color:var(--accent);color:#fff}}
body{{margin:0;background:var(--paper);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif;-webkit-font-smoothing:antialiased}}
main{{max-width:68rem;margin:0 auto;padding:max(.75rem,env(safe-area-inset-top)) max(1.25rem,env(safe-area-inset-right)) max(3rem,env(safe-area-inset-bottom)) max(1.25rem,env(safe-area-inset-left));transition:max-width .18s ease}}
main.grid-wide{{max-width:min(96vw,112rem)}}
main.grid-wide .top-chrome{{max-width:65.5rem;margin-left:auto;margin-right:auto}}
.top-chrome{{position:sticky;top:0;z-index:50;background:var(--glass);backdrop-filter:blur(22px) saturate(165%);-webkit-backdrop-filter:blur(22px) saturate(165%);border-bottom:1px solid var(--line);padding:max(.5rem,calc(env(safe-area-inset-top) + .35rem)) 0 .48rem;margin:calc(max(.75rem,env(safe-area-inset-top)) * -1) 0 .55rem;transition:transform .22s ease,box-shadow .22s ease}}
.top-chrome.stuck{{box-shadow:0 6px 20px rgba(0,0,0,.10)}}
.top-chrome.nav-hidden{{transform:translateY(calc(-100% - 4px));pointer-events:none}}
header{{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:.6rem;border-bottom:1px solid var(--line);padding-bottom:.55rem;margin-bottom:.5rem}}
.crumbs{{font-size:1.05rem;font-weight:600;word-break:break-word}}
.crumbs a{{color:var(--ink);text-decoration:none}}
.crumbs a:hover{{color:var(--accent);text-decoration:underline}}
.crumbs .sep{{color:var(--muted);margin:0 .25rem;font-weight:400}}
.controls{{display:flex;flex-wrap:wrap;align-items:center;gap:.5rem}}
input[type="search"]{{font:inherit;color:var(--ink);background:var(--field);border:1px solid var(--border);border-radius:4px;padding:.32rem .6rem;min-width:11rem}}
.filter-wrap{{position:relative;display:inline-flex;align-items:center}}
.filter-wrap input[type="search"]{{padding-right:1.95rem}}
.filter-wrap input[type="search"]::-webkit-search-cancel-button{{-webkit-appearance:none;appearance:none}}
.filter-clear{{position:absolute;right:.26rem;top:50%;transform:translateY(-50%);width:1.55rem;height:1.55rem;border:0;border-radius:999px;background:transparent;color:var(--muted);font:600 .88rem/1 system-ui,sans-serif;display:grid;place-items:center;cursor:pointer;padding:0}}
.filter-clear:hover,.filter-clear:active{{color:var(--accent);background:var(--hover)}}
.filter-clear[hidden]{{display:none}}
.btn{{display:inline-flex;align-items:center;justify-content:center;gap:.32rem;white-space:nowrap;font:inherit;font-size:.86rem;color:var(--ink);background:var(--field);border:1px solid var(--border);border-radius:6px;padding:.32rem .68rem;text-decoration:none;cursor:pointer}}
.btn[hidden]{{display:none !important}}
.btn:hover{{border-color:var(--accent);color:var(--accent)}}
.btn[aria-pressed="true"]{{background:var(--accent);border-color:var(--accent);color:#fff}}
.btn.danger{{color:var(--accent)}}
.subbar{{display:flex;justify-content:space-between;align-items:center;gap:.65rem;flex-wrap:wrap;margin-bottom:0}}
.subbar-left{{display:flex;align-items:center;gap:.65rem;flex-wrap:wrap}}
.sort-bar{{display:flex;align-items:center;gap:.3rem;margin-top:.22rem}}
.sort-bar button{{font:inherit;font-size:.78rem;font-weight:500;color:var(--muted);background:transparent;border:1px solid transparent;border-radius:8px;padding:.18rem .55rem;cursor:pointer;white-space:nowrap}}
.sort-bar button:hover{{color:var(--ink);background:var(--hover)}}
.sort-bar button[aria-pressed="true"]{{color:var(--accent);background:var(--hover);border-color:var(--line);font-weight:600}}
.thumb-ctrl{{display:inline-flex;align-items:center;gap:.35rem;background:var(--field);border:1px solid var(--border);border-radius:4px;padding:.18rem .45rem;font-size:.82rem;color:var(--muted)}}
.thumb-ctrl[hidden]{{display:none}}
.thumb-ctrl button{{border:0;background:transparent;color:var(--ink);font:inherit;font-size:.95rem;line-height:1;padding:.15rem .35rem;border-radius:3px;cursor:pointer}}
.thumb-ctrl button:hover:not(:disabled){{background:var(--hover);color:var(--accent)}}
.thumb-ctrl button:disabled{{opacity:.35;cursor:default}}
.thumb-ctrl input[type="range"]{{width:6.5rem;accent-color:var(--accent);cursor:pointer;margin:0;touch-action:pan-x}}
.thumb-ctrl .thumb-sz-val{{font-variant-numeric:tabular-nums;min-width:2.8rem;text-align:right;font-size:.78rem}}
@media(pointer:coarse){{.thumb-ctrl button{{min-width:2rem;min-height:2rem}}.thumb-ctrl input[type="range"]{{width:7.5rem;height:1.8rem}}}}
.meta{{font-size:.84rem;color:var(--muted);display:flex;gap:.65rem;align-items:center;flex-wrap:wrap}}
table{{--list-thumb:48px;width:100%;table-layout:fixed;border-collapse:separate;border-spacing:0 3px;background:transparent;border:0;overflow:visible}}
th,td{{padding:.42rem .75rem;text-align:left;vertical-align:middle}}
th{{font-size:.8rem;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);background:transparent;border-bottom:1px solid var(--line)}}
tbody td{{background:var(--field);border-top:1px solid var(--line);border-bottom:1px solid var(--line)}}
tbody td:first-child{{border-left:1px solid var(--line);border-radius:10px 0 0 10px}}
tbody td:last-child{{border-right:1px solid var(--line);border-radius:0 10px 10px 0}}
tbody tr:hover td{{background:var(--hover)}}
tbody tr.selected td{{background:var(--hover);border-top-color:var(--accent);border-bottom-color:var(--accent)}}
tbody tr.selected td:first-child{{border-left-color:var(--accent)}}
tbody tr.selected td:last-child{{border-right-color:var(--accent)}}
th button{{background:none;border:0;color:inherit;font:inherit;text-transform:inherit;letter-spacing:inherit;cursor:pointer;padding:0}}
th button:hover{{color:var(--accent)}}
tbody tr[data-item-path]{{cursor:pointer;position:relative;user-select:none;-webkit-user-select:none;-webkit-user-drag:none}}
tbody tr[data-item-path] a{{-webkit-user-drag:none}}
tbody tr.swiping-right{{background:var(--hover);box-shadow:inset 4px 0 0 var(--accent);will-change:transform}}
tbody tr.swiping-right.swiping-ready{{box-shadow:inset 6px 0 0 var(--accent)}}
tbody tr.swiping-left{{background:var(--hover);box-shadow:inset -4px 0 0 var(--accent);will-change:transform}}
tbody tr.swiping-left.swiping-ready{{box-shadow:inset -6px 0 0 var(--accent)}}
@keyframes swipeFlash{{0%{{background:rgba(135,58,48,.28)}}100%{{background:var(--hover)}}}}
tbody tr.swipe-flash{{animation:swipeFlash .65s ease-out}}
tbody tr:hover{{background:var(--hover)}}
tbody tr.selected{{background:var(--hover);outline:0}}
td.name{{overflow:hidden}}
td.name .row-main{{display:flex;align-items:center;gap:.55rem;min-width:0;max-width:100%;--indent-step:1.1rem}}
td.name .row-main.nested{{padding-left:calc(var(--depth,0) * var(--indent-step) + .5rem);background-image:repeating-linear-gradient(to right,var(--line) 0 2px,transparent 2px var(--indent-step));background-size:calc(var(--depth,0) * var(--indent-step)) 100%;background-repeat:no-repeat;background-position:left top}}
td.name .name-col{{flex:1 1 0%;min-width:0;overflow:hidden}}
td.name .name-head{{min-width:0;max-width:100%;overflow:hidden}}
td.name .name-head > a.row-title{{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
button.fold-btn{{background:none;border:0;color:var(--muted);cursor:pointer;font:inherit;line-height:1;min-width:2.6rem;min-height:2.6rem;padding:0;border-radius:6px;flex:none;display:inline-grid;place-items:center}}
button.fold-btn svg{{width:1.45rem;height:1.45rem;display:block;transition:transform .18s cubic-bezier(.22,.85,.32,1)}}
button.fold-btn[aria-expanded="true"] svg{{transform:rotate(90deg)}}
button.fold-btn:hover,button.fold-btn:active{{color:var(--accent);background:var(--hover)}}
@media(pointer:coarse){{button.fold-btn{{min-width:3.1rem;min-height:3.1rem}}button.fold-btn svg{{width:1.75rem;height:1.75rem}}}}
tr.skel-row td{{pointer-events:none;opacity:.75}}
.skel-thumb{{flex:none;width:clamp(2rem,var(--list-thumb,48px),4.5rem);height:clamp(2rem,var(--list-thumb,48px),4.5rem);border-radius:5px;background:linear-gradient(110deg,var(--paper) 30%,var(--hover) 50%,var(--paper) 70%);background-size:200% 100%;animation:shimmer 1.1s ease-in-out infinite}}
.skel-bars{{flex:1;min-width:0;display:flex;flex-direction:column;gap:.35rem}}
.skel-bar{{height:.75rem;border-radius:4px;background:linear-gradient(110deg,var(--paper) 30%,var(--hover) 50%,var(--paper) 70%);background-size:200% 100%;animation:shimmer 1.1s ease-in-out infinite}}
td.name a{{color:var(--ink);text-decoration:none}}
td.name a:hover{{color:var(--accent);text-decoration:underline}}
tbody tr[data-is-dir="1"] td{{padding-top:.22rem;padding-bottom:.22rem}}
tbody tr[data-is-dir="1"] .ico{{width:1.65rem;font-size:1.2rem}}
tbody tr[data-is-dir="1"] button.fold-btn{{min-width:1.95rem;min-height:1.95rem}}
tbody tr[data-is-dir="1"] button.fold-btn svg{{width:1.15rem;height:1.15rem}}
tbody tr[data-is-dir="1"] .act-grp button{{min-width:1.85rem;min-height:1.85rem;font-size:1rem}}
tbody tr[data-is-dir="1"] .name-head{{display:flex;flex-wrap:wrap;align-items:baseline;gap:.08rem .45rem;min-width:0}}
tbody tr[data-is-dir="1"] .name-head > a.row-title{{flex:1 1 8rem;min-width:0;white-space:normal;overflow:visible;text-overflow:clip;overflow-wrap:anywhere;line-height:1.28}}
tbody tr[data-is-dir="1"] .name-head .rel-sub{{flex:0 1 auto;min-width:0;font-size:.74rem;opacity:.85}}
.dir-chain-sep{{color:var(--muted);font-weight:400}}
@media(pointer:coarse){{tbody tr[data-is-dir="1"] button.fold-btn{{min-width:2.55rem;min-height:2.55rem}}tbody tr[data-is-dir="1"] button.fold-btn svg{{width:1.45rem;height:1.45rem}}tbody tr[data-is-dir="1"] .act-grp button{{min-width:2.45rem;min-height:2.45rem;font-size:1.25rem}}}}
.ico{{flex:none;width:clamp(2rem,calc(var(--list-thumb,48px) * 0.55),3.2rem);text-align:center;font-size:clamp(1.25rem,calc(var(--list-thumb,48px) * 0.42),2.4rem)}}
.thumb-box{{flex:none;position:relative;width:var(--list-thumb,48px);height:var(--list-thumb,48px);border-radius:8px;background:var(--paper);border:1px solid var(--line);overflow:hidden;display:grid;place-items:center;font-size:clamp(1.1rem,calc(var(--list-thumb,48px) * 0.42),2.8rem)}}
.thumb-box::after,.cthumb::after{{content:"";position:absolute;inset:0;pointer-events:none;border-radius:inherit;box-shadow:inset 0 1px 0 var(--specular);background:linear-gradient(180deg,rgba(255,255,255,.06) 0%,transparent 28%,rgba(0,0,0,.14) 100%)}}
.thumb-box.loading,.cthumb.loading{{background:linear-gradient(110deg,var(--paper) 30%,var(--hover) 50%,var(--paper) 70%);background-size:200% 100%;animation:shimmer 1.3s ease-in-out infinite}}
@keyframes shimmer{{0%{{background-position:200% 0}}100%{{background-position:-200% 0}}}}
.thumb-box img,.cthumb img{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;display:block;opacity:0;transition:opacity .2s ease}}
.thumb-box img.loaded,.cthumb img.loaded{{opacity:1}}
.thumb-box .fallback-ico,.cthumb .fallback-ico{{opacity:.55;pointer-events:none}}
.thumb-box.done .fallback-ico,.cthumb.done .fallback-ico{{display:none}}
.vid-badge{{position:absolute;right:5px;bottom:5px;z-index:2;width:1.35rem;height:1.35rem;border-radius:999px;background:rgba(16,14,12,.68);backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);border:1px solid rgba(255,255,255,.32);color:#fff;font-size:.58rem;line-height:1;display:grid;place-items:center;padding-left:1px;pointer-events:none}}
.cthumb .vid-badge{{right:6px;bottom:6px;width:1.65rem;height:1.65rem;font-size:.74rem;padding-left:2px}}
.rel-sub{{display:block;font-size:.76rem;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:100%}}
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
.grid{{--thumb-min:170px;--thumb-gap:.55rem;display:grid;grid-template-columns:repeat(auto-fill,minmax(min(var(--thumb-min),100%),1fr));gap:var(--thumb-gap)}}
.grid[hidden],table[hidden],table#list-view[hidden]{{display:none !important}}
.grid-dir-row{{grid-column:1 / -1;display:flex;align-items:center;gap:.35rem;padding:.34rem .62rem;background:var(--field);border:1px solid var(--line);border-radius:12px;cursor:pointer;position:relative;user-select:none;-webkit-user-select:none;-webkit-user-drag:none}}
.grid-dir-row a{{-webkit-user-drag:none;color:var(--ink);text-decoration:none}}
.grid-dir-row a:hover{{color:var(--accent);text-decoration:underline}}
.grid-dir-row:hover{{background:var(--hover)}}
.grid-dir-row.selected{{background:var(--hover);border-color:var(--accent)}}
.grid-dir-row.is-hidden{{opacity:.62}}
.grid-dir-row .row-main{{flex:1 1 0%;min-width:0;display:flex;align-items:center;gap:.45rem;--indent-step:1.1rem}}
.grid-dir-row .row-main.nested{{padding-left:calc(var(--depth,0) * var(--indent-step) + .5rem);background-image:repeating-linear-gradient(to right,var(--line) 0 2px,transparent 2px var(--indent-step));background-size:calc(var(--depth,0) * var(--indent-step)) 100%;background-repeat:no-repeat;background-position:left top}}
.grid-dir-row .name-col{{flex:1 1 0%;min-width:0;overflow:hidden}}
.grid-dir-row .name-head{{display:flex;flex-wrap:wrap;align-items:baseline;gap:.08rem .45rem;min-width:0}}
.grid-dir-row .name-head > a.row-title{{flex:1 1 8rem;min-width:0;white-space:normal;overflow-wrap:anywhere;line-height:1.28;font-weight:500}}
.grid-dir-row .name-head .rel-sub{{flex:0 1 auto;min-width:0;font-size:.74rem;opacity:.85}}
.grid-dir-row .ico{{width:1.65rem;font-size:1.2rem}}
.grid-dir-row button.fold-btn{{min-width:1.95rem;min-height:1.95rem}}
.grid-dir-row button.fold-btn svg{{width:1.15rem;height:1.15rem}}
.grid-dir-row .act-grp{{flex:0 0 auto;display:inline-flex;align-items:center;gap:.12rem}}
.grid-dir-row .act-grp button{{min-width:1.85rem;min-height:1.85rem;font-size:1rem}}
.grid-dir-row.swiping-right,a.card.swiping-right{{background:var(--hover);box-shadow:inset 4px 0 0 var(--accent);will-change:transform}}
.grid-dir-row.swiping-left,a.card.swiping-left{{background:var(--hover);box-shadow:inset -4px 0 0 var(--accent);will-change:transform}}
.grid-dir-row.swipe-flash,a.card.swipe-flash{{animation:swipeFlash .65s ease-out}}
a.card{{user-select:none;-webkit-user-select:none;-webkit-user-drag:none}}
a.card.selected{{border-color:var(--accent);background:var(--hover)}}
@media(max-width:640px){{.grid-dir-row{{padding:.3rem .42rem}}.grid-dir-row .row-main.nested{{--indent-step:.42rem;padding-left:calc(min(var(--depth,0),4) * var(--indent-step) + .3rem);background-size:calc(min(var(--depth,0),4) * var(--indent-step)) 100%}}.grid-dir-row .act-grp button{{min-width:2.2rem;min-height:2.2rem}}.grid-dir-row .act-svg{{width:1.08rem;height:1.08rem}}}}
.card{{display:flex;flex-direction:column;gap:.4rem;text-decoration:none;color:var(--ink);background:var(--field);border:1px solid var(--line);border-radius:12px;padding:.45rem;overflow:hidden;content-visibility:auto;contain-intrinsic-size:auto calc(var(--thumb-min) * 0.75 + 2.8rem)}}
.card:hover{{border-color:var(--accent)}}
.cthumb{{position:relative;width:100%;aspect-ratio:4/3;border-radius:4px;overflow:hidden;background:var(--paper);display:grid;place-items:center;font-size:clamp(1.6rem,calc(var(--thumb-min) * 0.22),4.5rem)}}
.cthumb.is-icon{{font-size:clamp(1.8rem,calc(var(--thumb-min) * 0.24),4.8rem)}}
.ctitle{{font-size:clamp(.78rem,calc(.72rem + var(--thumb-min) * 0.012),1rem);line-height:1.3;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;word-break:break-word}}
.sentinel{{display:flex;justify-content:center;padding:1rem 0}}
.sentinel[hidden]{{display:none}}
#unmount-status{{font-size:.86rem;color:var(--muted)}}
.lb{{position:fixed;inset:0;z-index:200;height:100vh;height:100dvh;background:#0d0c0be8;color:#f5efe6;display:flex;flex-direction:column;user-select:none;-webkit-user-select:none;transition:background .22s ease}}
.lb.chrome-hidden,.lb.slideshow-active{{background:#000}}
.lb[hidden]{{display:none}}
.lb-bar{{position:absolute;bottom:0;left:0;right:0;z-index:3;display:flex;flex-direction:column;gap:.36rem;padding:.3rem max(.85rem,env(safe-area-inset-right)) max(.65rem,env(safe-area-inset-bottom)) max(.85rem,env(safe-area-inset-left));background:rgba(19,17,16,.84);backdrop-filter:blur(22px) saturate(160%);-webkit-backdrop-filter:blur(22px) saturate(160%);border-top:1.5px solid rgba(255,255,255,.18);box-shadow:inset 0 1px 0 rgba(255,255,255,.10),0 -8px 28px rgba(0,0,0,.35);font-size:.88rem;transition:opacity .22s ease,transform .22s ease}}
.lb-bar-handle{{width:100%;display:flex;justify-content:center;align-items:center;padding:.14rem 0 .2rem;margin:0;border:0;background:transparent;cursor:ns-resize;touch-action:none}}
.lb-bar-handle .sheet-pill,.mob-tools-handle .sheet-pill{{display:block;width:2.6rem;height:.28rem;border-radius:999px;background:rgba(255,255,255,.32);transition:background .15s ease}}
.mob-tools-handle{{display:none}}
.mob-tools-handle .sheet-pill{{background:var(--border)}}
.lb-bar-handle:hover .sheet-pill,.lb-bar-handle:active .sheet-pill{{background:var(--accent)}}
.lb-meta-row{{display:flex;align-items:center;gap:.45rem;width:100%;min-width:0}}
.lb.chrome-hidden .lb-bar{{opacity:0;transform:translateY(100%);pointer-events:none}}
.lb.chrome-hidden .lb-nav,.lb.chrome-hidden .lb-close-top{{opacity:0;pointer-events:none}}
.lb-close-top{{position:absolute;top:max(.75rem,env(safe-area-inset-top));right:max(.75rem,env(safe-area-inset-right));z-index:5;width:3.1rem;height:3.1rem;border-radius:999px;border:1px solid rgba(255,255,255,.22);background:rgba(22,20,18,.76);backdrop-filter:blur(16px) saturate(150%);-webkit-backdrop-filter:blur(16px) saturate(150%);box-shadow:inset 0 1px 0 rgba(255,255,255,.14);color:#fff;font:600 1.55rem/1 -apple-system,BlinkMacSystemFont,system-ui,sans-serif;display:grid;place-items:center;cursor:pointer;transition:opacity .22s ease,background .15s ease}}
.lb-close-top:hover,.lb-close-top:active{{background:rgba(22,20,18,.94);border-color:var(--accent)}}
#lb-close{{min-width:2.55rem;min-height:2.4rem;font-size:1.2rem;font-weight:600;padding:.24rem .55rem;margin-left:auto;flex:none}}
@media(pointer:coarse){{.lb-close-top{{width:3.25rem;height:3.25rem;font-size:1.6rem}}#lb-close{{min-width:2.55rem;min-height:2.5rem;font-size:1.3rem}}#lb-zout,#lb-zoom,#lb-zin,#lb-fs{{display:none !important}}}}
.lb-title{{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;flex:1 1 auto;font-weight:500;user-select:text;-webkit-user-select:text;cursor:text}}
.lb-count{{color:#b8afa3;font-variant-numeric:tabular-nums;white-space:nowrap;flex:none;font-size:.82rem}}
.lb-acts{{display:flex;flex-wrap:nowrap;align-items:center;gap:.32rem;width:100%;overflow-x:auto;scrollbar-width:none}}
.lb-acts::-webkit-scrollbar{{display:none}}
.lb-acts a,.lb-acts button,.lb-acts select{{flex:none;display:inline-flex;align-items:center;justify-content:center;gap:.25rem;color:#f4efe9;background:rgba(255,255,255,.09);border:1px solid rgba(255,255,255,.16);box-shadow:inset 0 1px 0 rgba(255,255,255,.08);border-radius:10px;padding:.34rem .54rem;font:inherit;font-size:.84rem;text-decoration:none;cursor:pointer}}
.lb-acts select{{padding:.34rem .36rem;background-color:#221f1c}}
.lb-acts a:hover,.lb-acts button:hover,.lb-acts select:hover{{background:rgba(255,255,255,.16);border-color:var(--accent)}}
.lb-acts button[aria-pressed="true"]{{background:var(--accent);border-color:var(--accent);color:#fff}}
.lb-pills{{display:inline-flex;flex-wrap:wrap;align-items:center;gap:.25rem;max-width:100%}}
.lb-pills:empty{{display:none}}
.lb-pill{{font:inherit;font-size:.74rem;line-height:1.2;color:#f5efe6;background:#ffffff1c;border:1px solid #ffffff38;border-radius:999px;padding:.1rem .48rem;cursor:pointer}}
.lb-pill.inherited{{border-style:dashed;opacity:.8}}
.lb-pill:hover{{border-color:#fff;background:#ffffff30}}
.lb-lbl-pop{{position:absolute;right:max(1rem,env(safe-area-inset-right));bottom:max(4.4rem,calc(env(safe-area-inset-bottom) + 3.9rem));z-index:6;width:min(calc(100% - 2rem),20rem);max-height:58vh;overflow:auto;background:#1e1b18f2;backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);color:#f5efe6;border:1px solid #ffffff33;border-radius:8px;padding:.75rem .9rem;box-shadow:0 12px 32px rgba(0,0,0,.55)}}
.lb-lbl-pop[hidden]{{display:none}}
.lb-lbl-pop-hdr{{display:flex;justify-content:space-between;align-items:center;gap:.5rem;margin-bottom:.45rem;font-size:.88rem;font-weight:600}}
.lb-lbl-pop-hdr button{{color:#f5efe6;background:#ffffff18;border:1px solid #ffffff2e;border-radius:4px;padding:.16rem .5rem;font:inherit;font-size:.8rem;cursor:pointer}}
.lb-lbl-pop-form{{display:flex;gap:.4rem;margin-bottom:.45rem}}
.lb-lbl-pop-form input{{flex:1;min-width:0;color:#f5efe6;background:#0d0c0bcc;border:1px solid #ffffff33;border-radius:4px;padding:.3rem .5rem;font:inherit;font-size:.85rem}}
.lb-lbl-pop-form button{{color:#f5efe6;background:#ffffff1c;border:1px solid #ffffff33;border-radius:4px;padding:.3rem .62rem;font:inherit;font-size:.84rem;cursor:pointer}}
.lb-lbl-pop-opts{{display:grid;gap:.15rem}}
.lb-lbl-pop-opts label{{display:flex;align-items:center;gap:.5rem;padding:.32rem .2rem;border-bottom:1px solid #ffffff14;cursor:pointer;font-size:.88rem}}
.lb-lbl-pop-opts label:last-child{{border-bottom:0}}
.lb-lbl-pop-opts input[type="checkbox"]{{width:1.15rem;height:1.15rem;accent-color:var(--accent);margin:0}}
.lb-lbl-pop-inh{{margin-left:auto;font-size:.72rem;color:#c8bfb3;font-style:italic}}
.lb-lbl-pop-st{{font-size:.78rem;color:#c8bfb3;min-height:1em;margin-bottom:.25rem}}
.lb-slide-grp{{display:inline-flex;align-items:stretch}}
.lb-slide-grp[hidden]{{display:none}}
.lb-slide-grp #lb-slide{{border-top-right-radius:0;border-bottom-right-radius:0}}
.lb-slide-grp #lb-slide-sec{{border-top-left-radius:0;border-bottom-left-radius:0;border-left:0}}
@media(pointer:coarse){{.lb-acts a,.lb-acts button,.lb-acts select{{min-height:2.5rem;padding:.34rem .5rem;font-size:.86rem}}.lb-acts select{{padding:.34rem .36rem}}}}
.lb-stage{{flex:1;min-height:0;width:100%;height:100%;position:relative;display:grid;place-items:center;overflow:hidden;touch-action:none;cursor:grab}}
.lb-stage.dragging{{cursor:grabbing}}
.lb-track{{position:absolute;inset:0;display:flex;width:300%;height:100%;transform:translate3d(-33.333333%,0,0);will-change:transform}}
.lb-track.anim{{transition:transform .34s cubic-bezier(.22,.85,.32,1)}}
.lb-track[hidden]{{display:none}}
.lb-slide-slot{{position:relative;flex:0 0 33.333333%;width:33.333333%;height:100%;min-width:0;min-height:0;overflow:hidden}}
.lb-slide-slot img{{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;pointer-events:none;user-select:none;-webkit-user-select:none;transform-origin:center center}}
.lb-slide-slot img.anim{{transition:transform .2s cubic-bezier(.22,.85,.32,1)}}
.lb-slide-slot img[hidden]{{display:none}}
.lb-stage video{{max-width:100%;max-height:100%;width:auto;height:auto;background:#000;border-radius:4px;touch-action:auto;z-index:1}}
.lb.video-active .lb-stage{{padding:max(4rem,calc(env(safe-area-inset-top) + 3.4rem)) 0 max(4.6rem,calc(env(safe-area-inset-bottom) + 4.1rem))}}
.lb-stage.video-fill video{{width:100%;height:100%;object-fit:contain;border-radius:0}}
.lb-stage video[hidden],.lb-msg[hidden]{{display:none}}
.lb-msg{{color:#d2c8bc;font-size:.95rem;text-align:center;padding:1rem}}
.lb-toast{{position:absolute;top:max(1.25rem,env(safe-area-inset-top));left:50%;transform:translateX(-50%);z-index:4;background:#161412dd;color:#f5efe6;border:1px solid #ffffff2a;border-radius:999px;padding:.32rem .85rem;font-size:.86rem;pointer-events:none;opacity:0;transition:opacity .18s ease}}
.lb-toast.show{{opacity:1}}
.lb-nav{{position:absolute;top:50%;transform:translateY(-50%);width:2.75rem;height:3.75rem;border-radius:6px;border:1px solid #ffffff26;background:#161412aa;color:#fff;font-size:1.8rem;line-height:1;display:grid;place-items:center;cursor:pointer;z-index:2;transition:opacity .22s ease,background .15s ease}}
.lb-nav:hover{{background:#161412ee;border-color:#fff}}
.lb-nav:disabled{{opacity:.25;cursor:default}}
.lb-prev{{left:.65rem}}
.lb-next{{right:.65rem}}
.lbl-sel{{display:none}}
.active-lbl-chips{{display:flex;flex-wrap:wrap;align-items:center;gap:.38rem;margin-top:.42rem}}
.active-lbl-chips[hidden]{{display:none}}
.active-lbl-chip,.lbl-mode-btn{{display:inline-flex;align-items:center;gap:.3rem;font:inherit;font-size:.82rem;line-height:1.2;color:var(--ink);background:var(--field);border:1px solid var(--border);border-radius:999px;padding:.24rem .68rem;cursor:pointer;white-space:nowrap;flex:none;transition:background .12s ease,border-color .12s ease,color .12s ease}}
.active-lbl-chip:hover,.lbl-mode-btn:hover{{border-color:var(--accent);color:var(--accent)}}
.active-lbl-chip.is-active{{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}}
.active-lbl-chip.is-active:hover{{color:#fff;opacity:.92}}
.active-lbl-chip .lbl-cnt{{font-size:.72rem;opacity:.7;font-variant-numeric:tabular-nums}}
.lbl-mode-btn{{background:var(--hover);color:var(--muted);border-style:dashed}}
.lbl-mgr-chip{{margin-left:auto}}
.lbl-backdrop{{display:none}}
.lbl-panel{{margin-top:.45rem;background:var(--field);border:1px solid var(--border);border-radius:12px;padding:.7rem .8rem;box-shadow:inset 0 1px 0 var(--specular),0 12px 32px rgba(0,0,0,.18)}}
.lbl-panel[hidden]{{display:none !important}}
.lbl-panel-top{{display:flex;align-items:center;gap:.45rem;margin-bottom:.55rem}}
.lbl-panel-top input{{flex:1;min-width:0;font:inherit;font-size:.95rem;color:var(--ink);background:var(--paper);border:1px solid var(--border);border-radius:10px;padding:.4rem .75rem;min-height:2.4rem}}
.lbl-panel-grid{{display:flex;flex-wrap:wrap;gap:.42rem;max-height:42vh;overflow-y:auto;-webkit-overflow-scrolling:touch;padding:.12rem 0}}
.lbl-panel-empty{{font-size:.84rem;color:var(--muted);padding:.3rem 0}}
.lbl-panel-foot{{display:flex;flex-wrap:wrap;align-items:center;gap:.45rem;margin-top:.6rem;padding-top:.55rem;border-top:1px solid var(--line)}}
.lbl-panel-foot .lbl-panel-spacer{{flex:1}}
.search-tips{{margin-top:.3rem;font-size:.8rem;color:var(--muted)}}
.search-tips summary{{cursor:pointer;display:inline-block;color:var(--accent);user-select:none}}
.search-tips-grid{{display:flex;flex-wrap:wrap;gap:.35rem .5rem;margin-top:.35rem;align-items:center}}
.search-tip-chip{{font:12px/1.2 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--ink);background:var(--field);border:1px solid var(--line);border-radius:4px;padding:.18rem .48rem;cursor:pointer}}
.search-tip-chip:hover{{border-color:var(--accent);color:var(--accent)}}
.item-labels{{display:flex;flex-wrap:wrap;gap:.28rem;margin-top:.28rem}}
.row-meta-wrap{{display:contents}}
.mob-meta{{display:none}}
.card .item-labels{{margin-top:.22rem}}
.lbl-pill{{display:inline-flex;align-items:center;gap:.22rem;font:inherit;font-size:.74rem;line-height:1.25;color:var(--ink);background:var(--hover);border:1px solid var(--border);border-radius:999px;padding:.08rem .46rem;cursor:pointer;text-decoration:none}}
.lbl-pill:hover{{border-color:var(--accent);color:var(--accent)}}
.lbl-pill.fav{{border-color:var(--accent);color:var(--accent)}}
.lbl-pill.inherited{{border-style:dashed;opacity:.8}}
.lbl-pill-name{{background:none;border:0;color:inherit;font:inherit;padding:0;cursor:pointer;line-height:1.25}}
.lbl-pill-x{{background:none;border:0;color:var(--muted);font:600 .85rem/1 system-ui,sans-serif;padding:0 .12rem 0 .18rem;margin-right:-.16rem;cursor:pointer;border-radius:999px}}
.lbl-pill-x:hover{{color:var(--accent);background:rgba(135,58,48,.14)}}
.fs-dot{{display:inline-block;width:.55rem;height:.55rem;border-radius:999px;background:#8e8e93;flex:none;vertical-align:middle;margin-right:.18rem}}
.fs-dot.c-1{{background:#8e8e93}}.fs-dot.c-2{{background:#34c759}}.fs-dot.c-3{{background:#af52de}}.fs-dot.c-4{{background:#007aff}}.fs-dot.c-5{{background:#ffcc00}}.fs-dot.c-6{{background:#ff3b30}}.fs-dot.c-7{{background:#ff9500}}
.act-grp{{display:inline-flex;align-items:center;justify-content:flex-end;gap:.2rem}}
button.fav-act,button.lbl-act,button.hide-act,a.dl{{display:inline-grid;place-items:center;text-decoration:none;color:var(--muted);min-width:2.15rem;min-height:2.15rem;padding:0;border-radius:6px;background:transparent;border:1px solid transparent;cursor:pointer;font:inherit;font-size:1.15rem;line-height:1;transition:background .12s ease,border-color .12s ease,color .12s ease}}
.act-svg{{width:1.12rem;height:1.12rem;display:block}}
button.fav-act[aria-pressed="true"]{{color:var(--accent)}}
button.hide-act[data-currently-hidden="1"]{{color:var(--accent)}}
button.fav-act:hover,button.lbl-act:hover,button.hide-act:hover,a.dl:hover{{color:var(--accent);background:var(--hover);border-color:var(--line)}}
@media(pointer:coarse){{button.fav-act,button.lbl-act,button.hide-act,a.dl{{min-width:2.55rem;min-height:2.55rem;font-size:1.3rem}}.act-svg{{width:1.25rem;height:1.25rem}}.lbl-pill{{font-size:.8rem;padding:.14rem .52rem}}.lbl-pill-x{{font-size:1rem;padding:.05rem .22rem}}}}
.mob-only{{display:none}}
td.act,th.act{{width:10.5rem}}
table#list-view thead{{display:none}}
table#list-view.stacked-media,table#list-view.stacked-media tbody,table#list-view.wide-media,table#list-view.wide-media tbody{{display:block;width:100%}}
table#list-view.stacked-media tbody tr,table#list-view.wide-media tbody tr{{display:flex;background:var(--field);border:1px solid var(--line);border-radius:14px;margin-bottom:4px;overflow-x:clip}}
table#list-view.stacked-media tbody tr.selected,table#list-view.wide-media tbody tr.selected{{border-color:var(--accent)}}
table#list-view.stacked-media tbody td,table#list-view.wide-media tbody td{{display:block;padding:0;border:0;background:transparent;border-radius:0}}
table#list-view.stacked-media tbody td.size,table#list-view.stacked-media tbody td.mtime,table#list-view.wide-media tbody td.size,table#list-view.wide-media tbody td.mtime{{display:none}}
table#list-view.stacked-media tbody tr[data-is-dir="0"]{{flex-direction:column;gap:.2rem;padding:.6rem .72rem .42rem}}
table#list-view.stacked-media tbody tr[data-is-dir="0"] td.name{{width:100%}}
table#list-view.stacked-media tbody tr[data-is-dir="0"] td.name .row-main{{display:flex;flex-direction:column;align-items:stretch;gap:.36rem;width:100%}}
table#list-view.stacked-media tbody tr[data-is-dir="0"] a.row-thumb{{display:block;width:100%}}
table#list-view.stacked-media tbody tr[data-is-dir="0"] .thumb-box{{width:min(var(--list-thumb,240px),100%);height:auto;aspect-ratio:4/3;max-height:74vh;margin:0 auto;border-radius:12px}}
table#list-view.stacked-media tbody tr[data-is-dir="0"] .name-head > a.row-title,table#list-view.wide-media tbody tr[data-is-dir="0"] .name-head > a.row-title{{white-space:normal;overflow:visible;text-overflow:clip;word-break:break-word;font-weight:600;font-size:.98rem;line-height:1.35}}
table#list-view.stacked-media tbody tr[data-is-dir="0"] .row-meta-wrap,table#list-view.wide-media tbody tr[data-is-dir="0"] .row-meta-wrap{{display:flex;flex-wrap:wrap;align-items:center;gap:.25rem .5rem;margin-top:.22rem}}
table#list-view.stacked-media tbody tr[data-is-dir="0"] .mob-meta,table#list-view.wide-media tbody tr[data-is-dir="0"] .mob-meta{{display:inline-block;font-size:.82rem;color:var(--muted);white-space:nowrap;font-variant-numeric:tabular-nums}}
table#list-view.stacked-media tbody tr[data-is-dir="0"] .item-labels,table#list-view.wide-media tbody tr[data-is-dir="0"] .item-labels{{display:inline-flex;flex-wrap:wrap;gap:.28rem;margin-top:0}}
table#list-view.stacked-media tbody tr[data-is-dir="0"] td.act{{width:100%;text-align:right}}
table#list-view.stacked-media tbody tr[data-is-dir="0"] td.act .act-grp{{display:flex;justify-content:flex-end;align-items:center;gap:.3rem;width:100%}}
table#list-view.wide-media tbody tr[data-is-dir="0"]{{position:relative;flex-direction:row;align-items:stretch;padding:.65rem .85rem;gap:.6rem}}
table#list-view.wide-media tbody tr[data-is-dir="0"] td.name{{flex:1 1 0%;min-width:0}}
table#list-view.wide-media tbody tr[data-is-dir="0"] td.name .row-main{{display:flex;align-items:center;gap:1.1rem;width:100%}}
table#list-view.wide-media tbody tr[data-is-dir="0"] td.name .name-col{{flex:1 1 0%;min-width:0;display:flex;flex-direction:column;justify-content:center;gap:.22rem;padding-bottom:2.6rem}}
table#list-view.wide-media tbody tr[data-is-dir="0"] .thumb-box{{border-radius:12px}}
table#list-view.wide-media tbody tr[data-is-dir="0"] td.act{{position:absolute;right:.85rem;bottom:.65rem;width:auto}}
table#list-view.wide-media tbody tr[data-is-dir="0"] td.act .act-grp{{display:inline-flex;align-items:center;gap:.3rem}}
table#list-view.stacked-media tbody tr[data-is-dir="1"],table#list-view.wide-media tbody tr[data-is-dir="1"]{{flex-direction:row;align-items:center;gap:.25rem;padding:.34rem .65rem;border-radius:12px}}
table#list-view.stacked-media tbody tr[data-is-dir="1"] td.name,table#list-view.wide-media tbody tr[data-is-dir="1"] td.name{{flex:1 1 0%;min-width:0}}
table#list-view.stacked-media tbody tr[data-is-dir="1"] td.act,table#list-view.wide-media tbody tr[data-is-dir="1"] td.act{{flex:0 0 auto;width:auto}}
@media(pointer:coarse){{table#list-view.stacked-media tbody tr,table#list-view.wide-media tbody tr{{margin-bottom:0}}}}
.card-fav-badge{{position:absolute;top:5px;right:5px;z-index:2;background:rgba(18,16,14,.76);color:#ffd86b;border:1px solid rgba(255,255,255,.3);border-radius:999px;padding:.05rem .36rem;font-size:.76rem;line-height:1.2;pointer-events:none}}
dialog.lbl-dlg{{width:min(100% - 1.5rem,30rem);max-height:80vh;overflow:auto;background:var(--field);color:var(--ink);border:1px solid var(--border);border-top:3px solid var(--accent);border-radius:6px;padding:1.1rem 1.25rem}}
dialog.lbl-dlg::backdrop{{background:rgba(13,12,11,.68)}}
.lbl-dlg-hdr{{display:flex;justify-content:space-between;align-items:center;gap:.75rem;margin-bottom:.75rem}}
.lbl-dlg-hdr h2{{margin:0;font-size:1.05rem;word-break:break-word}}
.lbl-dlg-form{{display:flex;gap:.5rem;margin:.5rem 0 .65rem}}
.lbl-dlg-form input{{flex:1;min-width:0;font:inherit;color:var(--ink);background:var(--paper);border:1px solid var(--border);border-radius:4px;padding:.36rem .58rem}}
.lbl-dlg-status{{font-size:.82rem;color:var(--muted);min-height:1.1em;margin:.2rem 0 .45rem}}
.lbl-opt-row{{display:flex;align-items:center;gap:.55rem;padding:.38rem .25rem;border-bottom:1px solid var(--line);cursor:pointer}}
.lbl-opt-row:last-child{{border-bottom:0}}
.lbl-opt-row input[type="checkbox"]{{width:1.15rem;height:1.15rem;accent-color:var(--accent);margin:0}}
.lbl-inh-note{{margin-left:auto;font-size:.74rem;color:var(--muted);font-style:italic}}
.mgr-lbl-row{{display:flex;align-items:center;gap:.45rem;padding:.35rem 0;border-bottom:1px solid var(--line);flex-wrap:wrap}}
.mgr-lbl-row input{{flex:1 1 8rem;min-width:0;font:inherit;color:var(--ink);background:var(--paper);border:1px solid var(--border);border-radius:4px;padding:.28rem .5rem}}
.mgr-lbl-cnt{{font-size:.8rem;color:var(--muted);white-space:nowrap}}
.lbl-backup-row{{display:flex;flex-wrap:wrap;gap:.5rem;margin-top:.9rem;padding-top:.75rem;border-top:1px solid var(--line);align-items:center}}
.crib-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:.85rem;margin-top:.4rem}}
.crib-col h3{{margin:0 0 .35rem;font-size:.82rem;color:var(--accent);text-transform:uppercase;letter-spacing:.04em}}
.crib-list{{list-style:none;margin:0;padding:0;display:grid;gap:.28rem;font-size:.84rem}}
.crib-list li{{display:flex;justify-content:space-between;align-items:baseline;gap:.5rem;padding:.18rem 0;border-bottom:1px solid var(--line)}}
.crib-list li:last-child{{border-bottom:0}}
kbd{{display:inline-block;padding:.1rem .38rem;font:600 11.5px/1.2 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--ink);background:var(--hover);border:1px solid var(--border);border-radius:4px;white-space:nowrap}}
.ctx-menu{{position:fixed;z-index:260;min-width:13rem;max-width:min(90vw,19rem);background:var(--field);color:var(--ink);border:1px solid var(--border);border-radius:8px;padding:.3rem 0;box-shadow:0 10px 28px rgba(0,0,0,.24);font-size:.86rem}}
.ctx-menu[hidden]{{display:none}}
.ctx-menu-hdr{{padding:.28rem .75rem .32rem;font-size:.74rem;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;border-bottom:1px solid var(--line);margin-bottom:.2rem}}
.ctx-menu button{{display:flex;align-items:center;gap:.5rem;width:100%;border:0;background:transparent;color:var(--ink);font:inherit;text-align:left;padding:.42rem .8rem;cursor:pointer}}
.ctx-menu button:hover,.ctx-menu button:focus-visible{{background:var(--hover);color:var(--accent);outline:none}}
.ctx-menu .ctx-sep{{height:1px;background:var(--line);margin:.25rem 0}}
.swipe-underlay{{position:fixed;z-index:45;pointer-events:none;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:.12rem;overflow:hidden;background:var(--hover);color:var(--muted);font-size:.7rem;font-weight:600;line-height:1.1;transition:background .12s ease,color .12s ease}}
.swipe-underlay[hidden]{{display:none}}
.swipe-underlay .sw-ico{{font-size:1.35rem;line-height:1}}
.swipe-underlay .sw-lbl{{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%;padding:0 .2rem}}
.swipe-underlay.ready{{background:var(--accent);color:#fff}}
.swipe-underlay.deep{{background:var(--ink);color:var(--paper)}}
@media(max-width:640px){{html,body,main,header,.controls,.subbar,.subbar-left,table#list-view,table#list-view tbody,table#list-view tr,table#list-view td{{max-width:100%;min-width:0}}main{{padding:max(.75rem,env(safe-area-inset-top)) max(.7rem,env(safe-area-inset-right)) max(2.75rem,env(safe-area-inset-bottom)) max(.7rem,env(safe-area-inset-left))}}.top-chrome{{max-width:none;width:auto;margin:calc(max(.75rem,env(safe-area-inset-top)) * -1) calc(max(.7rem,env(safe-area-inset-right)) * -1) .55rem calc(max(.7rem,env(safe-area-inset-left)) * -1);padding:max(.5rem,calc(env(safe-area-inset-top) + .35rem)) max(.7rem,env(safe-area-inset-right)) .35rem max(.7rem,env(safe-area-inset-left))}}table#list-view thead{{display:none !important}}.sort-bar{{gap:.28rem;margin-top:.2rem}}.sort-bar button{{flex:1 1 0%;min-height:2rem;font-size:.82rem;text-align:center;padding:.2rem .35rem}}.mob-only{{display:inline-flex;align-items:center;gap:.3rem}}#shortcuts-btn,#open-label-mgr{{display:none}}.active-lbl-chips{{flex-wrap:nowrap;overflow-x:auto;-webkit-overflow-scrolling:touch;scrollbar-width:none;touch-action:pan-x;padding:.14rem 0 .2rem;margin-top:.34rem}}.active-lbl-chips::-webkit-scrollbar{{display:none}}.active-lbl-chip,.lbl-mode-btn{{min-height:2.3rem;padding:.34rem .8rem;font-size:.86rem}}.lbl-mgr-chip{{margin-left:0}}.top-chrome:not(.mob-tools-open) .mob-extra{{display:none !important}}.top-chrome.mob-tools-open{{border-bottom:1.5px solid var(--border);box-shadow:0 12px 32px rgba(0,0,0,.28);border-radius:0 0 18px 18px}}.top-chrome.mob-tools-open .mob-extra{{flex:1 1 calc(50% - .3rem);min-height:2.35rem;padding:.34rem .6rem;font-size:.86rem;justify-content:center;border-radius:11px;box-shadow:inset 0 1px 0 var(--specular)}}.top-chrome.mob-tools-open .mob-extra[aria-pressed="true"]{{background:var(--accent);border-color:var(--accent);color:#fff}}.top-chrome.mob-tools-open #thumb-ctrl{{width:100%;min-height:2.35rem;justify-content:space-between;border-radius:11px;padding:.2rem .65rem;box-shadow:inset 0 1px 0 var(--specular)}}.top-chrome.mob-tools-open #thumb-ctrl input[type="range"]{{flex:1;width:auto}}.top-chrome.mob-tools-open .search-tips{{margin-top:.32rem;padding:.35rem .6rem;background:var(--field);border:1px solid var(--line);border-radius:11px}}.top-chrome.mob-tools-open .mob-tools-handle{{display:flex;width:100%;justify-content:center;align-items:center;padding:.45rem 0 .12rem;margin-top:.2rem;border:0;background:transparent;cursor:ns-resize;touch-action:none;box-shadow:none}}header{{display:flex;flex-wrap:wrap;align-items:center;gap:.3rem;padding-bottom:.34rem;margin-bottom:.34rem;border-bottom:0}}.crumbs{{order:1;flex:1 1 0%;min-width:0;font-size:1.08rem;font-weight:700;letter-spacing:-.015em;line-height:1.25;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}.controls{{display:contents}}.controls #fav-only-btn{{order:2;min-width:2.38rem;min-height:2.45rem;padding:.34rem .42rem}}.controls #fav-only-btn .fav-btn-txt{{display:none}}.controls #lbl-picker-btn{{order:3;min-width:2.38rem;min-height:2.45rem;padding:.34rem .42rem}}.controls #lbl-picker-btn .lbl-btn-txt{{display:none}}.controls #open-lock-btn{{order:4;min-width:2.38rem;min-height:2.45rem;padding:.34rem .42rem}}.controls #open-lock-btn .lock-btn-txt{{display:none}}.controls #view-toggle-btn{{order:5;min-width:2.38rem;min-height:2.45rem;padding:.34rem .42rem}}.controls #mob-tools-btn{{order:6;min-width:2.38rem;min-height:2.45rem;padding:.34rem .42rem}}.controls #mob-tools-btn .tools-btn-txt{{display:none}}.filter-wrap{{flex:1 0 100%;order:7;min-width:0}}.filter-wrap input[type="search"]{{width:100%;min-width:0;min-height:2.55rem;font-size:1rem;padding:.42rem 2.4rem .42rem .9rem;border-radius:999px;background:var(--field);border:1px solid var(--border);box-shadow:inset 0 1px 2px rgba(0,0,0,.05)}}.filter-clear{{width:2.1rem;height:2.1rem;font-size:1.05rem;right:.24rem}}.controls .mob-extra{{order:10}}.btn.icon-toggle{{min-width:2.55rem;min-height:2.55rem;padding:.38rem .52rem}}.subbar{{gap:.45rem}}.subbar-left{{gap:.45rem;width:100%}}.lbl-sel,.vtoggle,.thumb-ctrl{{max-width:100%}}.btn{{min-height:2.7rem;padding:.46rem .85rem;font-size:.92rem;font-weight:500;border-radius:11px;display:inline-flex;align-items:center;justify-content:center;gap:.32rem;box-shadow:inset 0 1px 0 var(--specular)}}.vtoggle{{border-radius:11px;padding:3px;gap:2px;background:var(--hover);border:1px solid var(--line)}}.vtoggle button{{min-height:2.4rem;padding:.38rem .72rem;font-size:.88rem;border-radius:8px;border:0 !important}}.vtoggle button[aria-pressed="true"]{{background:var(--field);color:var(--accent);box-shadow:0 1px 4px rgba(0,0,0,.14),inset 0 1px 0 var(--specular)}}#type-pills{{flex:1 1 auto;display:grid;grid-template-columns:repeat(4,minmax(0,1fr))}}#type-pills button{{padding:.38rem .25rem;text-align:center}}.lbl-sel{{min-height:2.7rem;padding:.42rem .65rem;font-size:.92rem;border-radius:11px}}.thumb-ctrl{{min-height:2.7rem;padding:.25rem .65rem;border-radius:11px}}.meta{{font-size:.74rem;opacity:.78;width:100%;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}.lbl-backdrop{{display:block;position:fixed;inset:0;z-index:225;background:rgba(10,9,8,.48);backdrop-filter:blur(4px);-webkit-backdrop-filter:blur(4px)}}.lbl-backdrop[hidden]{{display:none !important}}.lbl-panel{{position:fixed;left:0;right:0;bottom:0;z-index:230;margin:0;border:0;border-top:1px solid var(--border);border-radius:22px 22px 0 0;padding:.55rem 1rem max(1.1rem,env(safe-area-inset-bottom));background:var(--glass);backdrop-filter:blur(28px) saturate(170%);-webkit-backdrop-filter:blur(28px) saturate(170%);box-shadow:inset 0 1px 0 var(--specular),0 -12px 40px rgba(0,0,0,.32)}}.lbl-panel::before{{content:"";display:block;width:2.6rem;height:.28rem;border-radius:999px;background:var(--border);margin:0 auto .65rem}}.lbl-panel-top input{{min-height:2.75rem;font-size:1rem;border-radius:999px;padding:.45rem .9rem}}.lbl-panel-grid{{max-height:46vh;gap:.48rem}}table#list-view{{background:transparent;border:0;border-radius:0;overflow:visible}}table#list-view,table#list-view thead,table#list-view tbody{{display:block;width:100%}}table#list-view thead tr{{display:flex;align-items:center;border-bottom:1px solid var(--line);margin-bottom:.35rem}}table#list-view thead th{{display:block;flex:1;padding:.32rem .45rem;border:0;background:transparent}}table#list-view tbody tr{{display:flex;flex-direction:column;gap:.14rem;padding:.52rem .55rem;margin-bottom:0;background:var(--field);border:1px solid var(--line);border-radius:14px;box-shadow:inset 0 1px 0 var(--specular);overflow-x:clip}}table#list-view tbody tr.selected{{border-color:var(--accent)}}table#list-view tbody td{{display:block;width:100%;padding:0;border:0;background:transparent;border-radius:0}}table#list-view tbody td:first-child,table#list-view tbody td:last-child{{border:0;border-radius:0}}table#list-view th.mtime,table#list-view td.mtime,table#list-view th.size,table#list-view td.size,table#list-view th.act{{display:none}}.grid{{--thumb-gap:0px}}td.name .row-main{{display:grid;grid-template-columns:auto minmax(0,1fr);align-items:center;column-gap:.55rem;row-gap:.14rem;width:100%}}td.name .row-main:has(> button.fold-btn){{grid-template-columns:auto auto minmax(0,1fr)}}td.name .row-main.nested{{--indent-step:.42rem;padding-left:calc(min(var(--depth,0),4) * var(--indent-step) + .3rem);background-size:calc(min(var(--depth,0),4) * var(--indent-step)) 100%;width:100%}}td.name .name-col{{display:flex;flex-direction:column;justify-content:center;gap:.16rem;min-width:0;max-width:100%;overflow:hidden}}td.name .name-head{{min-width:0;max-width:100%;overflow:hidden}}td.name .name-head > a.row-title{{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;-webkit-line-clamp:unset;font-weight:500}}td.name .row-meta-wrap{{display:flex;flex-wrap:wrap;align-items:center;gap:.2rem .42rem;width:100%;min-width:0}}td.name .row-meta-wrap:empty{{display:none}}td.name .mob-meta{{display:inline-block;flex:0 0 auto;font-size:.75rem;color:var(--muted);white-space:nowrap;font-variant-numeric:tabular-nums}}td.name .item-labels{{display:inline-flex;flex-wrap:wrap;gap:.24rem;margin-top:0;flex:0 1 auto;min-width:0}}a.row-thumb{{display:inline-flex;min-width:0;max-width:100%;align-self:center}}.thumb-box{{width:min(var(--list-thumb,48px),42vw);height:min(var(--list-thumb,48px),42vw);border-radius:10px}}.ico{{width:2.1rem;font-size:1.5rem}}table#list-view tbody tr[data-is-dir="0"]{{padding:.44rem .5rem .3rem}}table#list-view.mobile-big-thumbs tbody tr[data-is-dir="0"]{{padding:.58rem .6rem .4rem;border-radius:16px}}table#list-view.mobile-big-thumbs tbody tr[data-is-dir="0"] td.name .row-main{{grid-template-columns:minmax(0,1fr);justify-items:stretch;row-gap:.34rem}}table#list-view.mobile-big-thumbs tbody tr[data-is-dir="0"] a.row-thumb{{display:block;width:100%}}table#list-view.mobile-big-thumbs tbody tr[data-is-dir="0"] .thumb-box{{width:min(var(--list-thumb,180px),100%);height:auto;aspect-ratio:4/3;max-height:78vw;margin:0 auto;border-radius:12px}}table#list-view.mobile-big-thumbs tbody tr[data-is-dir="0"] .ico{{width:2.5rem;font-size:1.8rem}}table#list-view tbody tr[data-is-dir="1"]{{flex-direction:row;flex-wrap:wrap;align-items:center;gap:.1rem .2rem;padding:.3rem .42rem;margin-bottom:0;border-radius:12px}}table#list-view tbody tr[data-is-dir="1"] td.name{{flex:1 1 0%;width:auto;min-width:0}}table#list-view tbody tr[data-is-dir="1"] td.name .row-main{{column-gap:.28rem;row-gap:.08rem}}table#list-view tbody tr[data-is-dir="1"] td.name .name-head > a.row-title{{white-space:normal;overflow:visible;text-overflow:clip;overflow-wrap:anywhere;line-height:1.25}}table#list-view tbody tr[data-is-dir="1"] td.act{{flex:0 0 auto;width:auto;margin-top:0}}table#list-view tbody tr[data-is-dir="1"] td.act .act-grp{{gap:.05rem;width:auto;flex-wrap:nowrap}}table#list-view tbody tr[data-is-dir="1"] .act-grp button{{min-width:2.2rem;min-height:2.2rem}}table#list-view tbody tr[data-is-dir="1"] .act-svg{{width:1.08rem;height:1.08rem}}table#list-view tbody tr[data-is-dir="0"] td.act{{width:100%;margin-top:.04rem;padding-top:0;border-top:0;text-align:right}}td.act:empty{{display:none}}td.act .act-grp{{display:flex;justify-content:flex-end;align-items:center;gap:.28rem;width:100%;flex-wrap:wrap}}table#list-view tbody tr[data-is-dir="0"] button.fav-act,table#list-view tbody tr[data-is-dir="0"] button.lbl-act,table#list-view tbody tr[data-is-dir="0"] button.hide-act,table#list-view tbody tr[data-is-dir="0"] a.dl{{min-width:2.4rem;min-height:2.3rem;border-radius:9px}}table#list-view.mobile-big-thumbs tbody tr[data-is-dir="0"] button.fav-act,table#list-view.mobile-big-thumbs tbody tr[data-is-dir="0"] button.lbl-act,table#list-view.mobile-big-thumbs tbody tr[data-is-dir="0"] button.hide-act,table#list-view.mobile-big-thumbs tbody tr[data-is-dir="0"] a.dl{{min-width:2.7rem;min-height:2.65rem;border-radius:10px}}table#list-view tbody tr[data-is-dir="0"] .act-svg{{width:1.2rem;height:1.2rem}}table#list-view.mobile-big-thumbs tbody tr[data-is-dir="0"] .act-svg{{width:1.3rem;height:1.3rem}}.lb-nav{{width:2.4rem;height:3.2rem;font-size:1.6rem}}}}
@media(min-width:641px) and (max-width:960px) and (pointer:coarse){{table{{border-spacing:0}}.grid{{--thumb-gap:0px}}td.size,th.size{{width:5.2rem}}td.mtime,th.mtime{{width:8.6rem}}td.act,th.act{{width:8.8rem}}}}
</style>
<script>(function(){{try{{var t=localStorage.getItem('ms.theme');if(t==='light'||t==='dark')document.documentElement.dataset.theme=t;}}catch(e){{}}}})();</script>
<svg width="0" height="0" style="position:absolute;pointer-events:none" aria-hidden="true"><defs><linearGradient id="ms-fld-g" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="var(--accent)" stop-opacity="0.96"/><stop offset="100%" stop-color="var(--accent)" stop-opacity="0.72"/></linearGradient></defs></svg>
<main>
<div id="top-chrome" class="top-chrome">
<header>
<nav class="crumbs" aria-label="Breadcrumb">{" <span class='sep'>/</span> ".join(crumbs)}</nav>
<div class="controls">
<span class="filter-wrap"><input id="filter" type="search" placeholder="Search files &amp; labels…" title='Supports: "exact phrase", OR, NOT, -exclude, (grouping), label:, ext:, type:, path:, is:hidden, is:labeled, is:fav' autocomplete="off" aria-label="Search files and labels"><button id="filter-clear" class="filter-clear" type="button" aria-label="Clear search" title="Clear search (Esc)" hidden>✕</button></span>
<button id="fav-only-btn" class="btn" type="button" aria-pressed="false" title="Show Favorites" aria-label="Show Favorites"><svg class="act-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2.5 15.09 8.76 22 9.77 17 14.64 18.18 21.5 12 18.27 5.82 21.5 7 14.64 2 9.77 8.91 8.76 12 2.5"/></svg><span class="fav-btn-txt"> Favorites</span></button>
<button id="lbl-picker-btn" class="btn" type="button" aria-expanded="false" aria-pressed="false" title="Browse &amp; filter all labels" aria-label="Labels"><svg class="act-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><circle cx="7" cy="7" r="1.4" fill="currentColor" stroke="none"/></svg><span class="lbl-btn-txt"> Labels</span></button>
<button id="rec-btn" class="btn mob-extra" type="button" aria-pressed="false" title="Include all subfolders (persists across folders)">Recursive</button>
<button id="view-toggle-btn" class="btn icon-toggle" type="button" title="Switch to Grid view" aria-label="Toggle List / Grid view"></button>
<button id="mob-tools-btn" class="btn mob-only" type="button" aria-expanded="false" aria-pressed="false" aria-label="Tools" title="Recursive, thumbnail size, locks &amp; tools"><svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="4" y1="6" x2="20" y2="6"/><line x1="4" y1="12" x2="20" y2="12"/><line x1="4" y1="18" x2="20" y2="18"/><circle cx="9" cy="6" r="2" fill="var(--field)"/><circle cx="15" cy="12" r="2" fill="var(--field)"/><circle cx="11" cy="18" r="2" fill="var(--field)"/></svg><span class="tools-btn-txt"> Tools</span></button>
{lock_html}
{open_lock_html}
<button id="shortcuts-btn" class="btn" type="button" aria-haspopup="dialog" title="Keyboard shortcuts (?)">⌨ Shortcuts</button>
{local_nav_html}
{unmount_html}
</div>
</header>
<div class="subbar">
<div class="subbar-left">
<div class="vtoggle" id="type-pills" role="group" aria-label="File type filter">
<button type="button" data-type="all" aria-pressed="true">All</button>
<button type="button" data-type="images" aria-pressed="false">Images</button>
<button type="button" data-type="videos" aria-pressed="false">Videos</button>
<button type="button" data-type="folders" aria-pressed="false">Folders</button>
</div>
<button id="fold-all-btn" class="btn icon-toggle" type="button" aria-pressed="false" aria-label="Collapse or expand top folders" title="Temporarily collapse or expand top-level folders (keeps subfolder states)" hidden></button>
{hidden_only_btn_html}
<select id="label-filter-sel" class="lbl-sel mob-extra" aria-label="Filter by label"><option value="">🏷 Filter label…</option></select>
<div id="thumb-ctrl" class="thumb-ctrl mob-extra" role="group" aria-label="Thumbnail size">
<button id="thumb-dec" type="button" title="Smaller thumbnails" aria-label="Smaller thumbnails">−</button>
<input id="thumb-range" type="range" min="110" max="420" step="10" value="170" aria-label="Thumbnail size">
<button id="thumb-inc" type="button" title="Larger thumbnails" aria-label="Larger thumbnails">+</button>
<span id="thumb-val" class="thumb-sz-val">170px</span>
</div>
</div>
<div class="meta"><span id="summary">Loading…</span> <output id="unmount-status" role="status" aria-live="polite"></output></div>
</div>
<div id="active-label-chips" class="active-lbl-chips" aria-label="Active label filters" hidden></div>
<details class="search-tips mob-extra">
<summary>Search tips</summary>
<div class="search-tips-grid">
<span>Click to insert:</span>
<button type="button" class="search-tip-chip" data-example="label:favorites">label:favorites</button>
<button type="button" class="search-tip-chip" data-example="ext:mp4">ext:mp4</button>
<button type="button" class="search-tip-chip" data-example="beach OR sunset">beach OR sunset</button>
<button type="button" class="search-tip-chip" data-example="trip -draft">trip -draft</button>
<button type="button" class="search-tip-chip" data-example="is:labeled">is:labeled</button>
<button type="button" class="search-tip-chip" data-example="is:unlabeled">is:unlabeled</button>
<button type="button" class="search-tip-chip" data-example='(jpg OR png) -label:archive'>(jpg OR png) -label:archive</button>
</div>
</details>
<div id="sort-bar" class="sort-bar" role="group" aria-label="Sort items">
<button type="button" data-sort="name" aria-pressed="false">Name</button>
<button type="button" data-sort="size" aria-pressed="false">Size</button>
<button type="button" data-sort="date" aria-pressed="false" title="Sort by Modified date; click again quickly to cycle to Created date">Date</button>
</div>
<button id="mob-tools-handle" class="mob-tools-handle mob-extra" type="button" aria-label="Hide tools" title="Drag up or tap to hide tools"><span class="sheet-pill"></span></button>
</div>
<div id="lbl-backdrop" class="lbl-backdrop" hidden></div>
<div id="lbl-panel" class="lbl-panel" role="region" aria-label="Browse and filter labels" hidden>
<div class="lbl-panel-top">
<input id="lbl-panel-search" type="search" placeholder="Filter labels…" autocomplete="off" aria-label="Filter labels">
<button id="lbl-panel-close" class="btn" type="button">Done</button>
</div>
<div id="lbl-panel-grid" class="lbl-panel-grid"></div>
<div class="lbl-panel-foot">
<button id="lbl-panel-mode" class="lbl-mode-btn" type="button" hidden>Match: All</button>
<button id="lbl-panel-clear" class="lbl-mode-btn" type="button" hidden>✕ Clear</button>
<span class="lbl-panel-spacer"></span>
<button id="lbl-panel-mgr" class="btn" type="button">＋ Manage labels</button>
</div>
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
<dialog id="item-labels-dlg" class="lbl-dlg" aria-labelledby="item-labels-title">
<div class="lbl-dlg-hdr"><h2 id="item-labels-title">Labels</h2><button type="button" class="btn" data-close-lbl-dlg>Done</button></div>
<form id="item-new-label-form" class="lbl-dlg-form">
<input id="item-new-label-name" type="text" maxlength="60" placeholder="New label name…" aria-label="New label name" required>
<button type="submit" class="btn">Add</button>
</form>
<div id="item-labels-status" class="lbl-dlg-status" role="status" aria-live="polite"></div>
<div id="item-labels-options"></div>
</dialog>
<dialog id="manage-labels-dlg" class="lbl-dlg" aria-labelledby="manage-labels-title">
<div class="lbl-dlg-hdr"><h2 id="manage-labels-title">Manage Root Labels</h2><button type="button" class="btn" data-close-lbl-dlg>Done</button></div>
<form id="mgr-new-label-form" class="lbl-dlg-form">
<input id="mgr-new-label-name" type="text" maxlength="60" placeholder="New label name…" aria-label="New label name" required>
<button type="submit" class="btn">Create</button>
</form>
<div id="mgr-labels-status" class="lbl-dlg-status" role="status" aria-live="polite"></div>
<div id="mgr-labels-list"></div>
<div class="lbl-backup-row">
<button id="mgr-export-labels" type="button" class="btn">⬇ Export Backup (.json)</button>
<label class="btn" style="display:inline-flex;align-items:center;gap:.35rem;cursor:pointer">⬆ Import Backup<input id="mgr-import-labels" type="file" accept="application/json,.json" hidden></label>
</div>
</dialog>
<dialog id="shortcuts-dlg" class="lbl-dlg" aria-labelledby="shortcuts-title">
<div class="lbl-dlg-hdr"><h2 id="shortcuts-title">Keyboard Shortcuts</h2><button type="button" class="btn" data-close-lbl-dlg>Done</button></div>
<div class="crib-grid">
<div class="crib-col">
<h3>List &amp; Gallery</h3>
<ul class="crib-list">
<li><span>Move selection</span><span><kbd>↑</kbd> <kbd>↓</kbd></span></li>
<li><span>Open item / folder</span><span><kbd>Enter</kbd></span></li>
<li><span>Expand / enter folder</span><span><kbd>→</kbd></span></li>
<li><span>Collapse / parent folder</span><span><kbd>←</kbd></span></li>
<li><span>Focus search</span><span><kbd>/</kbd></span></li>
<li><span>Lock / unlock private</span><span><kbd>Shift+L</kbd></span></li>
<li><span>Shortcuts help</span><span><kbd>?</kbd></span></li>
</ul>
</div>
<div class="crib-col">
<h3>Image &amp; Video Viewer</h3>
<ul class="crib-list">
<li><span>Previous / next</span><span><kbd>←</kbd> <kbd>→</kbd></span></li>
<li><span>Slideshow play / pause</span><span><kbd>Space</kbd></span></li>
<li><span>Faster / slower slide</span><span><kbd>↑</kbd> <kbd>↓</kbd></span></li>
<li><span>Ken Burns (Off / KB / KB+)</span><span><kbd>K</kbd></span></li>
<li><span>Random slide order</span><span><kbd>R</kbd></span></li>
<li><span>Toggle Favorite</span><span><kbd>S</kbd></span></li>
<li><span>Edit Labels popover</span><span><kbd>L</kbd></span></li>
<li><span>Fullscreen</span><span><kbd>F</kbd></span></li>
<li><span>Zoom / reset</span><span><kbd>Z</kbd> <kbd>+</kbd> <kbd>−</kbd> <kbd>0</kbd></span></li>
<li><span>Close viewer / popup</span><span><kbd>Esc</kbd></span></li>
</ul>
</div>
</div>
</dialog>
<div id="row-ctx-menu" class="ctx-menu" role="menu" hidden></div>
<div id="swipe-underlay" class="swipe-underlay" aria-hidden="true" hidden></div>
<div id="ptr-ind" class="ptr-ind" aria-hidden="true">↓ Pull to refresh</div>
<div id="lb" class="lb" role="dialog" aria-modal="true" aria-label="Media viewer" hidden>
<button id="lb-close-top" class="lb-close-top" type="button" aria-label="Close">✕</button>
<div class="lb-bar">
<button id="lb-bar-handle" class="lb-bar-handle" type="button" aria-label="Hide controls" title="Drag down or tap to hide controls"><span class="sheet-pill"></span></button>
<div class="lb-meta-row">
<span id="lb-title" class="lb-title"></span>
<span id="lb-pills" class="lb-pills"></span>
<span id="lb-count" class="lb-count"></span>
</div>
<div class="lb-acts">
<button id="lb-zout" type="button" title="Zoom out (-)">−</button>
<button id="lb-zoom" type="button" aria-pressed="false" title="Toggle 2× zoom (Z)">100%</button>
<button id="lb-zin" type="button" title="Zoom in (+)">+</button>
<span id="lb-slide-grp" class="lb-slide-grp">
<button id="lb-slide" type="button" aria-pressed="false" title="Toggle slideshow (Space)"><svg class="btn-svg" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="6 4 20 12 6 20 6 4"/></svg></button>
<select id="lb-slide-sec" aria-label="Slideshow interval" title="Slideshow interval (↑ faster / ↓ slower)">
<option value="1">1s</option>
<option value="1.5">1.5s</option>
<option value="2">2s</option>
<option value="3">3s</option>
<option value="4" selected>4s</option>
<option value="6">6s</option>
<option value="8">8s</option>
<option value="12">12s</option>
<option value="20">20s</option>
<option value="30">30s</option>
</select>
</span>
<button id="lb-kb" type="button" aria-pressed="false" title="Ken Burns motion (K)">KB</button>
<button id="lb-shuffle" type="button" aria-pressed="false" title="Random slide order (R)" aria-label="Random slide order"><svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/><polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/><line x1="4" y1="4" x2="9" y2="9"/></svg></button>
<button id="lb-fav" type="button" aria-pressed="false" title="Toggle Favorite (S)" aria-label="Toggle Favorite"><svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2.5 15.09 8.76 22 9.77 17 14.64 18.18 21.5 12 18.27 5.82 21.5 7 14.64 2 9.77 8.91 8.76 12 2.5"/></svg></button>
<button id="lb-lbl" type="button" title="Edit labels (L)" aria-label="Edit labels"><svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><circle cx="7" cy="7" r="1.4" fill="currentColor" stroke="none"/></svg></button>
<button id="lb-fs" type="button" aria-pressed="false" title="Fullscreen (F)" aria-label="Fullscreen"><svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg></button>
<a id="lb-dl" title="Download / Share original" aria-label="Download or share original"><svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12"/><polyline points="7 10 12 15 17 10"/><path d="M5 20h14"/></svg></a>
<button id="lb-close" type="button" aria-label="Close">✕</button>
</div>
</div>
<div id="lb-stage" class="lb-stage">
<button id="lb-prev" class="lb-nav lb-prev" type="button" aria-label="Previous">‹</button>
<div id="lb-track" class="lb-track" hidden>
<div class="lb-slide-slot"><img id="lb-img-prev" alt="" decoding="async" hidden></div>
<div class="lb-slide-slot"><img id="lb-img-cur" alt="" decoding="async" hidden></div>
<div class="lb-slide-slot"><img id="lb-img-next" alt="" decoding="async" hidden></div>
</div>
<video id="lb-vid" controls playsinline hidden></video>
<p id="lb-msg" class="lb-msg" hidden></p>
<div id="lb-toast" class="lb-toast" role="status" aria-live="polite"></div>
<div id="lb-lbl-pop" class="lb-lbl-pop" role="dialog" aria-label="Edit item labels" hidden>
<div class="lb-lbl-pop-hdr"><span>Labels</span><button id="lb-lbl-pop-close" type="button">Done</button></div>
<form id="lb-lbl-pop-form" class="lb-lbl-pop-form">
<input id="lb-lbl-pop-input" type="text" maxlength="60" placeholder="New label…" aria-label="New label name" required>
<button type="submit">Add</button>
</form>
<div id="lb-lbl-pop-st" class="lb-lbl-pop-st" role="status" aria-live="polite"></div>
<div id="lb-lbl-pop-opts" class="lb-lbl-pop-opts"></div>
</div>
<button id="lb-next" class="lb-nav lb-next" type="button" aria-label="Next">›</button>
</div>
</div>
<script src="{html.escape(prefix)}slideshow-fx.js?v=2"></script>
<script src="{html.escape(prefix)}labels-ui.js?v=7"></script>
<script>
'use strict';
const INITIAL_ITEMS = {initial_json};
const CUR_DIR_INFO = {cur_dir_info_json};
const INITIAL_LABELS = {initial_labels_json};
const INITIAL_FINDER_TAGS = {initial_finder_tags_json};
const LABELS_ETAG = {json.dumps(labels_etag)};
const LABELS_WRITABLE = {json.dumps(labels_writable)};
const CUR_DIR = {json.dumps("/" + decoded_rel if decoded_rel else "/")};
const PARENT_HREF = {json.dumps(parent_href)};
const SHOW_HIDDEN = {json.dumps(show_hidden)};
const PREFIX = {json.dumps(prefix)};
const LS_PREFIX = {json.dumps(ls_prefix)};
const CAN_HIDE = {json.dumps(can_hide_items)};
const VIDEO_AUTOPLAY = {json.dumps(rt.config.video_autoplay)};
const HAS_PASSCODE = {json.dumps(has_passcode)};
const HAS_OPEN_PASSCODE = {json.dumps(bool(rt.config.access_passcode_hash))};
const AUTO_LOCK_BG = {json.dumps(self.server.config.auto_lock_on_background)};
const UNLOCKED = {json.dumps(unlocked)};
const BATCH = 80;
let suppressBgLock = false;
if (AUTO_LOCK_BG && (HAS_OPEN_PASSCODE || UNLOCKED)) {{
  let bgLocked = false;
  const triggerBgLock = () => {{
    if (suppressBgLock || bgLocked) return;
    bgLocked = true;
    try {{
      if (HAS_OPEN_PASSCODE) navigator.sendBeacon(PREFIX + '_api/open-lock');
      if (UNLOCKED) navigator.sendBeacon(PREFIX + '_api/lock');
    }} catch {{}}
  }};
  document.addEventListener('visibilitychange', () => {{
    if (document.hidden) triggerBgLock();
    else if (bgLocked) location.reload();
  }});
  window.addEventListener('pagehide', triggerBgLock);
  window.addEventListener('pageshow', () => {{
    if (bgLocked) location.reload();
  }});
}}

const mainEl = document.querySelector('main');
const topChrome = document.getElementById('top-chrome');
const mobToolsBtn = document.getElementById('mob-tools-btn');
const SVG_LOCK = '<svg class="act-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>';
const SVG_UNLOCK = '<svg class="act-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 7.4-2"/></svg>';
const SVG_DL = '<svg class="act-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12"/><polyline points="7 10 12 15 17 10"/><path d="M5 20h14"/></svg>';
const SVG_FOLDER = '<svg class="fld-svg" viewBox="0 0 24 20" fill="none" aria-hidden="true"><path d="M2 4.6C2 3.16 3.16 2 4.6 2H9.1C9.72 2 10.31 2.28 10.7 2.76L11.75 4.05H19.4C20.84 4.05 22 5.21 22 6.65V8H2V4.6Z" fill="currentColor" fill-opacity="0.68"/><rect x="2" y="5.6" width="20" height="12.4" rx="2.6" fill="url(#ms-fld-g)"/><path d="M4.2 6.35H19.8" stroke="rgba(255,255,255,0.28)" stroke-width="0.75" stroke-linecap="round"/></svg>';
const SVG_VIEW_GRID = '<svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>';
const SVG_VIEW_LIST = '<svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><circle cx="4" cy="6" r="1.2" fill="currentColor"/><circle cx="4" cy="12" r="1.2" fill="currentColor"/><circle cx="4" cy="18" r="1.2" fill="currentColor"/></svg>';
const SVG_FOLD_COLLAPSE = '<svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="7 4 12 9 17 4"/><polyline points="7 20 12 15 17 20"/></svg>';
const SVG_FOLD_EXPAND = '<svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="7 9 12 4 17 9"/><polyline points="7 15 12 20 17 15"/></svg>';
const SVG_PLAY = '<svg class="btn-svg" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="6 4 20 12 6 20 6 4"/></svg>';
const SVG_PAUSE = '<svg class="btn-svg" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="5" y="4" width="5" height="16" rx="1"/><rect x="14" y="4" width="5" height="16" rx="1"/></svg>';
const SVG_STAR_OFF = '<svg class="btn-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2.5 15.09 8.76 22 9.77 17 14.64 18.18 21.5 12 18.27 5.82 21.5 7 14.64 2 9.77 8.91 8.76 12 2.5"/></svg>';
const SVG_STAR_ON = '<svg class="btn-svg" viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2.5 15.09 8.76 22 9.77 17 14.64 18.18 21.5 12 18.27 5.82 21.5 7 14.64 2 9.77 8.91 8.76 12 2.5"/></svg>';
function setMobToolsOpen(open) {{
  if (!topChrome || !mobToolsBtn) return;
  topChrome.classList.toggle('mob-tools-open', open);
  mobToolsBtn.setAttribute('aria-expanded', String(open));
  mobToolsBtn.setAttribute('aria-pressed', String(open));
}}
if (mobToolsBtn && topChrome) {{
  mobToolsBtn.addEventListener('click', (e) => {{
    e.stopPropagation();
    setMobToolsOpen(!topChrome.classList.contains('mob-tools-open'));
  }});
  document.addEventListener('pointerdown', (e) => {{
    if (!topChrome.classList.contains('mob-tools-open')) return;
    if (e.target instanceof Node && topChrome.contains(e.target)) return;
    setMobToolsOpen(false);
  }});
  document.addEventListener('keydown', (e) => {{
    if (e.key === 'Escape' && topChrome.classList.contains('mob-tools-open')) setMobToolsOpen(false);
  }});
  const toolsHandle = document.getElementById('mob-tools-handle');
  if (toolsHandle) {{
    let thY = 0;
    let thDragged = false;
    toolsHandle.addEventListener('pointerdown', (e) => {{ thY = e.clientY; thDragged = false; }});
    toolsHandle.addEventListener('pointermove', (e) => {{
      if (thY && e.clientY - thY < -20) {{ thDragged = true; thY = 0; setMobToolsOpen(false); }}
    }});
    toolsHandle.addEventListener('click', () => {{ if (!thDragged) setMobToolsOpen(false); thY = 0; }});
  }}
}}
async function downloadOrShareMedia(rawUrl, filename) {{
  const name = filename || decodeURIComponent((rawUrl || '').split('?')[0].split('/').pop() || 'media');
  const isStandaloneOrIos = Boolean(window.navigator.standalone) || /iP(hone|ad|od)/.test(navigator.userAgent || '');
  if (!isStandaloneOrIos) {{
    const a = document.createElement('a');
    a.href = rawUrl;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    return;
  }}
  if (typeof showLbToast === 'function' && !lb.hidden) showLbToast('Preparing download…');
  try {{
    const resp = await fetch(rawUrl);
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const blob = await resp.blob();
    const file = new File([blob], name, {{type: blob.type || 'application/octet-stream'}});
    if (navigator.canShare && navigator.canShare({{files: [file]}})) {{
      suppressBgLock = true;
      try {{
        await navigator.share({{files: [file], title: name}});
      }} finally {{
        setTimeout(() => {{ suppressBgLock = false; }}, 1200);
      }}
      return;
    }}
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = objUrl;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(objUrl), 30000);
  }} catch (err) {{
    if (err && err.name === 'AbortError') return;
    if (typeof showLbToast === 'function' && !lb.hidden) showLbToast('Download failed');
  }}
}}
document.addEventListener('click', (e) => {{
  const a = e.target instanceof Element ? e.target.closest('a.dl, #lb-dl') : null;
  if (!a || !a.href) return;
  const isStandaloneOrIos = Boolean(window.navigator.standalone) || /iP(hone|ad|od)/.test(navigator.userAgent || '');
  if (!isStandaloneOrIos) return;
  e.preventDefault();
  e.stopPropagation();
  const fname = a.dataset.filename || '';
  downloadOrShareMedia(a.href, fname);
}});
const adminNavLink = document.getElementById('admin-nav-link');
if (adminNavLink) {{
  adminNavLink.addEventListener('click', () => {{
    const base = adminNavLink.getAttribute('href').split('?')[0];
    const ret = location.pathname + location.search;
    adminNavLink.setAttribute('href', base + '?return=' + encodeURIComponent(ret));
  }});
}}
const filter = document.getElementById('filter');
const filterClear = document.getElementById('filter-clear');
const recBtn = document.getElementById('rec-btn');
const listEl = document.getElementById('list-view');
const rowsBody = document.getElementById('rows');
const gridEl = document.getElementById('grid-view');
const thumbCtrl = document.getElementById('thumb-ctrl');
const thumbDec = document.getElementById('thumb-dec');
const thumbRange = document.getElementById('thumb-range');
const thumbInc = document.getElementById('thumb-inc');
const thumbVal = document.getElementById('thumb-val');
const summaryEl = document.getElementById('summary');
const sentinel = document.getElementById('sentinel');
const loadMoreBtn = document.getElementById('load-more');
const viewToggleBtn = document.getElementById('view-toggle-btn');
const hiddenOnlyBtn = document.getElementById('hidden-only-btn');
const foldAllBtn = document.getElementById('fold-all-btn');
const typeButtons = [...document.querySelectorAll('#type-pills button[data-type]')];
const sortButtons = [...document.querySelectorAll('button[data-sort]')];

const TYPE_KEYS = ['images', 'videos', 'folders'];
const THUMB_MIN_PX = 110;
const THUMB_MAX_PX = 900;
const THUMB_HIRES_PX = 200;
const LIST_THUMB_MIN_PX = 40;
const LIST_THUMB_MAX_PX = 900;
const LIST_THUMB_HIRES_PX = 140;
let recursive = true;
let hiddenOnly = false;
let viewMode = 'list';
let thumbSize = 170;
let listThumbSize = window.matchMedia('(max-width:640px)').matches ? 70 : 50;
let allTypes = true;
let selectedTypes = new Set();
let sortBy = {json.dumps(sort_by)};
let sortOrder = {json.dumps(order)};
let rawItems = [];
let activeItems = [];
let recursiveCatalog = null; // cached full recursive list for CUR_DIR when not truncated
let isRootSearchActive = false;
let lastFilterKey = '';
const COLLAPSED_STORAGE_KEY = LS_PREFIX + 'collapsed:' + CUR_DIR;
let collapsedDirs = new Set();
let persistedCollapsedDirs = new Set();
let filterCollapsedDirs = new Set();
function canFoldItems() {{
  return recursive || isRootSearchActive;
}}
function activeCollapsedSet() {{
  return isRootSearchActive ? filterCollapsedDirs : collapsedDirs;
}}
let selectedPath = '';
let rendered = 0;
let isTruncated = false;
let serverHasMore = false;
let serverNextOffset = 0;
let serverPageLoading = false;
let lastSearchBaseUrl = '';
let recAbort = null;
let filterTimer = null;
let sortPollTimer = null;
let bgSortProgress = null; // {{done, total}} while background size/mtime sort is running

function saveCollapsedDirs() {{
  try {{
    const arr = [...persistedCollapsedDirs];
    if (arr.length) localStorage.setItem(COLLAPSED_STORAGE_KEY, JSON.stringify(arr));
    else localStorage.removeItem(COLLAPSED_STORAGE_KEY);
  }} catch {{}}
}}

try {{
  if (localStorage.getItem(LS_PREFIX + 'view') === 'grid') viewMode = 'grid';
  const savedRec = localStorage.getItem(LS_PREFIX + 'recursive');
  if (savedRec === '0') recursive = false;
  else if (savedRec === '1') recursive = true;
  if (UNLOCKED && localStorage.getItem(LS_PREFIX + 'hiddenOnly') === '1') hiddenOnly = true;
  const savedCollapsed = JSON.parse(localStorage.getItem(COLLAPSED_STORAGE_KEY) || '[]');
  if (Array.isArray(savedCollapsed)) {{
    const clean = savedCollapsed.filter((s) => typeof s === 'string' && s.length > 0);
    collapsedDirs = new Set(clean);
    persistedCollapsedDirs = new Set(clean);
  }}
  const SORT_STORAGE_KEY = LS_PREFIX + 'sort:' + CUR_DIR;
  const urlSortParams = new URLSearchParams(location.search);
  if (!urlSortParams.has('sort')) {{
    const rawSavedSort = localStorage.getItem(SORT_STORAGE_KEY) || (CUR_DIR === '/' ? localStorage.getItem(LS_PREFIX + 'sort') : null);
    const savedSort = JSON.parse(rawSavedSort || 'null');
    if (savedSort && ['name', 'size', 'mtime', 'ctime'].includes(savedSort.by) && ['asc', 'desc'].includes(savedSort.order)) {{
      sortBy = savedSort.by;
      sortOrder = savedSort.order;
    }}
  }}
  const savedThumb = Number(localStorage.getItem(LS_PREFIX + 'thumbSize'));
  if (Number.isFinite(savedThumb) && savedThumb >= THUMB_MIN_PX && savedThumb <= THUMB_MAX_PX) {{
    thumbSize = Math.round(savedThumb / 10) * 10;
  }}
  const savedListThumb = Number(localStorage.getItem(LS_PREFIX + 'listThumbSize'));
  if (Number.isFinite(savedListThumb) && savedListThumb >= LIST_THUMB_MIN_PX && savedListThumb <= LIST_THUMB_MAX_PX) {{
    listThumbSize = Math.round(savedListThumb / 10) * 10;
  }}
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
function itemThumbUrl(it, hiRes = false) {{
  if (!it.has_thumb) return '';
  return PREFIX + '_thumb?p=' + encodeURIComponent(it.path) + '&v=' + it.mtime_ns + '_' + it.size + (hiRes ? '&w=640' : '');
}}

function upgradeThumbsIn(container) {{
  for (const img of container.querySelectorAll('img.lazy-thumb')) {{
    const cur = img.getAttribute('src') || '';
    if (cur && !cur.includes('&w=640')) {{
      const nextSrc = cur + '&w=640';
      img.dataset.baseSrc = nextSrc;
      img.src = nextSrc;
    }}
  }}
}}

function currentThumbMax(isGrid) {{
  const hardMax = isGrid ? THUMB_MAX_PX : LIST_THUMB_MAX_PX;
  const minPx = isGrid ? THUMB_MIN_PX : LIST_THUMB_MIN_PX;
  const containerW = (mainEl && mainEl.clientWidth) ? mainEl.clientWidth : window.innerWidth;
  const winCap = Math.max(minPx, Math.floor((containerW - 24) / 10) * 10);
  return Math.min(hardMax, winCap);
}}

function syncListLayoutMode() {{
  if (!listEl) return;
  const isMobile = window.innerWidth <= 640;
  listEl.classList.toggle('mobile-big-thumbs', listThumbSize >= 150);
  if (isMobile) {{
    listEl.classList.remove('stacked-media', 'wide-media');
  }} else {{
    const w = listEl.clientWidth || (mainEl ? mainEl.clientWidth : window.innerWidth);
    const useBigCard = listThumbSize >= 160;
    const useStacked = useBigCard && w < (listThumbSize + 300);
    const useWide = useBigCard && !useStacked;
    listEl.classList.toggle('stacked-media', useStacked);
    listEl.classList.toggle('wide-media', useWide);
  }}
}}

function syncThumbCtrl() {{
  const isGrid = viewMode === 'grid';
  const minPx = isGrid ? THUMB_MIN_PX : LIST_THUMB_MIN_PX;
  const maxPx = currentThumbMax(isGrid);
  const valPx = Math.min(isGrid ? thumbSize : listThumbSize, maxPx);
  if (thumbRange) {{
    thumbRange.min = String(minPx);
    thumbRange.max = String(maxPx);
    thumbRange.step = '10';
    thumbRange.value = String(valPx);
  }}
  if (thumbVal) thumbVal.textContent = valPx + 'px';
  if (thumbDec) thumbDec.disabled = valPx <= minPx;
  if (thumbInc) thumbInc.disabled = valPx >= maxPx;
}}

function applyThumbSize(nextSize, persist = true) {{
  const prevHiRes = thumbSize >= THUMB_HIRES_PX;
  const maxPx = currentThumbMax(true);
  thumbSize = Math.max(THUMB_MIN_PX, Math.min(maxPx, Math.round(nextSize / 10) * 10));
  gridEl.style.setProperty('--thumb-min', thumbSize + 'px');
  const tightTouch = window.matchMedia('(max-width:640px),(pointer:coarse)').matches;
  gridEl.style.setProperty('--thumb-gap', tightTouch ? '0px' : (thumbSize <= 140 ? '.45rem' : '.55rem'));
  if (persist) {{
    try {{ localStorage.setItem(LS_PREFIX + 'thumbSize', String(thumbSize)); }} catch {{}}
  }}
  if (!prevHiRes && thumbSize >= THUMB_HIRES_PX) upgradeThumbsIn(gridEl);
  syncThumbCtrl();
}}

function applyListThumbSize(nextSize, persist = true) {{
  const prevHiRes = listThumbSize >= LIST_THUMB_HIRES_PX;
  const maxPx = currentThumbMax(false);
  listThumbSize = Math.max(LIST_THUMB_MIN_PX, Math.min(maxPx, Math.round(nextSize / 10) * 10));
  listEl.style.setProperty('--list-thumb', listThumbSize + 'px');
  syncListLayoutMode();
  if (persist) {{
    try {{ localStorage.setItem(LS_PREFIX + 'listThumbSize', String(listThumbSize)); }} catch {{}}
  }}
  if (!prevHiRes && listThumbSize >= LIST_THUMB_HIRES_PX) upgradeThumbsIn(rowsBody);
  syncThumbCtrl();
}}
window.addEventListener('resize', () => {{
  syncListLayoutMode();
  syncThumbCtrl();
}}, {{passive: true}});

function syncToolbar() {{
  const isGrid = viewMode === 'grid';
  listEl.hidden = isGrid;
  gridEl.hidden = !isGrid;
  if (mainEl) mainEl.classList.toggle('grid-wide', isGrid);
  syncThumbCtrl();
  if (viewToggleBtn) {{
    viewToggleBtn.innerHTML = isGrid ? SVG_VIEW_LIST : SVG_VIEW_GRID;
    viewToggleBtn.setAttribute('aria-pressed', String(isGrid));
    viewToggleBtn.title = isGrid ? 'Grid view — click for List' : 'List view — click for Grid';
    viewToggleBtn.setAttribute('aria-label', isGrid ? 'Switch to List view' : 'Switch to Grid view');
  }}
  recBtn.setAttribute('aria-pressed', String(recursive));
  recBtn.textContent = recursive ? 'Recursive: On' : 'Recursive';
  if (hiddenOnlyBtn) {{
    const qHidden = parseFilterQuery(filter.value.trim()).hiddenOnly;
    hiddenOnlyBtn.setAttribute('aria-pressed', String(hiddenOnly || qHidden));
  }}
  for (const b of typeButtons) {{
    const t = b.dataset.type;
    const pressed = t === 'all' ? allTypes : (allTypes || selectedTypes.has(t));
    b.setAttribute('aria-pressed', String(pressed));
  }}
  for (const b of sortButtons) {{
    const col = b.dataset.sort;
    const isDateBtn = col === 'date' || col === 'mtime';
    const isActive = isDateBtn ? (sortBy === 'mtime' || sortBy === 'ctime') : (col === sortBy);
    b.setAttribute('aria-pressed', String(isActive));
    if (isDateBtn) {{
      if (sortBy === 'ctime') b.textContent = 'Created' + (sortOrder === 'desc' ? ' ▼' : ' ▲');
      else if (sortBy === 'mtime') b.textContent = (col === 'date' ? 'Mod' : 'Modified') + (sortOrder === 'desc' ? ' ▼' : ' ▲');
      else b.textContent = col === 'date' ? 'Date' : 'Modified';
    }} else {{
      const label = col === 'name' ? 'Name' : 'Size';
      b.textContent = isActive ? (label + (sortOrder === 'desc' ? ' ▼' : ' ▲')) : label;
    }}
  }}
  syncFoldAllBtn();
}}
applyThumbSize(thumbSize, false);
applyListThumbSize(listThumbSize, false);

function matchesType(it) {{
  if (allTypes) return true;
  if (it.kind === 'image') return selectedTypes.has('images');
  if (it.kind === 'video' || it.kind === 'legacy-video') return selectedTypes.has('videos');
  if (it.is_dir) return selectedTypes.has('folders');
  return false;
}}

function preorderCompare(a, b, desc = false) {{
  const ap = a.rel.toLowerCase().split('/');
  const bp = b.rel.toLowerCase().split('/');
  const n = Math.min(ap.length, bp.length);
  for (let i = 0; i < n; i++) {{
    const aIsDirSeg = a.is_dir || i < ap.length - 1;
    const bIsDirSeg = b.is_dir || i < bp.length - 1;
    if (aIsDirSeg !== bIsDirSeg) return aIsDirSeg ? 1 : -1;
    if (ap[i] !== bp[i]) return (ap[i] < bp[i] ? -1 : 1) * (desc ? -1 : 1);
  }}
  return ap.length - bp.length;
}}

function compareLocalFiles(a, b, rev) {{
  if (sortBy === 'size') return (((a.size || 0) - (b.size || 0)) || a.name.toLowerCase().localeCompare(b.name.toLowerCase())) * rev;
  if (sortBy === 'mtime') return (((a.mtime_ts || 0) - (b.mtime_ts || 0)) || a.name.toLowerCase().localeCompare(b.name.toLowerCase())) * rev;
  if (sortBy === 'ctime') return (((a.ctime_ts || 0) - (b.ctime_ts || 0)) || a.name.toLowerCase().localeCompare(b.name.toLowerCase())) * rev;
  return (a.name.toLowerCase().localeCompare(b.name.toLowerCase()) || a.rel.toLowerCase().localeCompare(b.rel.toLowerCase())) * rev;
}}

function sortList(list) {{
  const rev = sortOrder === 'desc' ? -1 : 1;
  const wantDirs = allTypes || selectedTypes.has('folders');
  if (recursive || isRootSearchActive) {{
    if (wantDirs) {{
      if (sortBy === 'name') {{
        return list.slice().sort((a, b) => preorderCompare(a, b, sortOrder === 'desc'));
      }}
      // ls -lR style: descend folders in alphabetical preorder; sort local files within each directory.
      const arr = list.slice().sort((a, b) => preorderCompare(a, b, false));
      let i = 0;
      while (i < arr.length) {{
        if (arr[i].is_dir) {{ i++; continue; }}
        const pI = arr[i].rel.includes('/') ? arr[i].rel.slice(0, arr[i].rel.lastIndexOf('/')) : '';
        let j = i + 1;
        while (j < arr.length && !arr[j].is_dir) {{
          const pJ = arr[j].rel.includes('/') ? arr[j].rel.slice(0, arr[j].rel.lastIndexOf('/')) : '';
          if (pJ !== pI) break;
          j++;
        }}
        if (j - i > 1) {{
          const chunk = arr.slice(i, j).sort((a, b) => compareLocalFiles(a, b, rev));
          for (let k = 0; k < chunk.length; k++) arr[i + k] = chunk[k];
        }}
        i = j;
      }}
      return arr;
    }}
    // No folders included: flat batch sort mixing directories.
    return list.slice().sort((a, b) => compareLocalFiles(a, b, rev));
  }}
  return list.slice().sort((a, b) => {{
    if (a.is_dir !== b.is_dir) return a.is_dir ? -1 : 1;
    if (a.is_dir) return a.name.toLowerCase().localeCompare(b.name.toLowerCase()) * (sortBy === 'name' ? rev : 1);
    return compareLocalFiles(a, b, rev);
  }});
}}

function shouldShowCurDirRow() {{
  if (!CUR_DIR_INFO) return false;
  if (!(allTypes || selectedTypes.has('folders'))) return false;
  if (filter.value.trim()) return false;
  if (labelMgr && labelMgr.getActiveLabels().length > 0) return false;
  return true;
}}

function renderParentPrefix() {{
  if (PARENT_HREF && !recursive) {{
    rowsBody.insertAdjacentHTML('beforeend',
      '<tr data-name=".."><td class="name"><a class="row-main" href="' + escHtml(PARENT_HREF) + '">↩ Parent directory</a></td><td class="size">—</td><td class="mtime">—</td><td class="act"></td></tr>'
    );
    gridEl.insertAdjacentHTML('beforeend',
      '<a class="card" data-name=".." href="' + escHtml(PARENT_HREF) + '"><div class="cthumb is-icon">↩</div><span class="ctitle">Parent directory</span></a>'
    );
  }}
  if (shouldShowCurDirRow()) {{
    const cp = CUR_DIR_INFO.path;
    const cn = CUR_DIR_INFO.name;
    const isHid = Boolean(CUR_DIR_INFO.is_hidden);
    const lblPills = labelMgr ? labelMgr.renderPillsHtml(cp) : '';
    const lblActs = labelMgr ? labelMgr.renderRowButtonsHtml(cp, cn) : '';
    const hideBtn = CAN_HIDE
      ? '<button type="button" class="hide-act" data-hide-path="' + escHtml(cp) + '" data-currently-hidden="' + (isHid ? '1' : '0') + '" title="' + (isHid ? 'Private — click to make public' : 'Make private (hide in MediaServe)') + '">' + (isHid ? SVG_LOCK : SVG_UNLOCK) + '</button>'
      : '';
    const hidBadge = isHid ? '<span class="hid-tag">🔒 Private</span>' : '';
    rowsBody.insertAdjacentHTML('beforeend',
      '<tr class="cur-folder-row' + (isHid ? ' is-hidden' : '') + '" data-current-folder="1" data-item-path="' + escHtml(cp) + '" data-is-dir="1">' +
      '<td class="name"><div class="row-main"><span class="ico">' + SVG_FOLDER + '</span><div class="name-col"><div class="name-head"><a class="row-title" href="' + escHtml(location.pathname) + '">' + escHtml(cn) + '/</a>' + hidBadge + '</div>' + lblPills + '</div></div></td>' +
      '<td class="size">—</td><td class="mtime">—</td><td class="act"><span class="act-grp">' + lblActs + hideBtn + '</span></td></tr>'
    );
    gridEl.insertAdjacentHTML('beforeend',
      '<div class="grid-dir-row cur-folder-row' + (isHid ? ' is-hidden' : '') + '" data-current-folder="1" data-item-path="' + escHtml(cp) + '" data-is-dir="1">' +
      '<div class="row-main"><span class="ico">' + SVG_FOLDER + '</span><div class="name-col"><div class="name-head"><a class="row-title" href="' + escHtml(location.pathname) + '">' + escHtml(cn) + '/</a>' + hidBadge + '</div>' + lblPills + '</div></div>' +
      '<span class="act-grp">' + lblActs + hideBtn + '</span></div>'
    );
  }}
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
    const tUrl = itemThumbUrl(it, listThumbSize >= LIST_THUMB_HIRES_PX);
    const gUrl = itemThumbUrl(it, thumbSize >= THUMB_HIRES_PX);
    const isVid = it.kind === 'video' || it.kind === 'legacy-video';
    const vBadge = isVid ? '<span class="vid-badge" aria-hidden="true">▶</span>' : '';
    const itemIco = it.is_dir ? SVG_FOLDER : it.icon;
    const lead = tUrl
      ? '<span class="thumb-box loading"><span class="fallback-ico">' + itemIco + '</span><img class="lazy-thumb" src="' + escHtml(tUrl) + '" alt="" loading="lazy" decoding="async">' + vBadge + '</span>'
      : '<span class="ico">' + itemIco + '</span>';
    const cardMedia = gUrl
      ? '<div class="cthumb loading"><span class="fallback-ico">' + itemIco + '</span><img class="lazy-thumb" src="' + escHtml(gUrl) + '" alt="" loading="lazy" decoding="async">' + vBadge + '</div>'
      : '<div class="cthumb is-icon">' + itemIco + '</div>';
    const dl = it.is_dir ? '' : '<a class="dl" href="' + escHtml(rawHref) + '?download=1" title="Download">' + SVG_DL + '</a>';
    const hideBtn = CAN_HIDE
      ? '<button type="button" class="hide-act" data-hide-path="' + escHtml(it.path) + '" data-currently-hidden="' + (it.is_hidden ? '1' : '0') + '" title="' + (it.is_hidden ? 'Private — click to make public' : 'Make private (hide in MediaServe)') + '">' + (it.is_hidden ? SVG_LOCK : SVG_UNLOCK) + '</button>'
      : '';
    const hidBadge = it.is_hidden ? '<span class="hid-tag">🔒 Private</span>' : '';
    let subSpan = '';
    const hasTopFolder = shouldShowCurDirRow();
    let rawDepth = hasTopFolder ? 1 : 0;
    if ((recursive || isRootSearchActive) && it.rel.includes('/')) {{
      const subDir = it.rel.slice(0, it.rel.lastIndexOf('/'));
      rawDepth = subDir.split('/').length + (hasTopFolder ? 1 : 0);
      let displaySub = subDir;
      let displayFullSub = it.path.slice(0, it.path.lastIndexOf('/'));
      if (it.is_dir && it._compactNames && it._compactNames.length > 1) {{
        // Strip the already-displayed compacted ancestor segments from the inline parent path
        const parts = subDir.split('/');
        const keepCount = parts.length - (it._compactNames.length - 1);
        displaySub = keepCount > 0 ? parts.slice(0, keepCount).join('/') : '';
        if (displaySub) {{
          const fullParts = displayFullSub.split('/');
          displayFullSub = fullParts.slice(0, fullParts.length - (it._compactNames.length - 1)).join('/');
        }}
      }}
      if (displaySub) {{
        const subHref = PREFIX + encPath(displayFullSub.replace(/^\\//, '')) + '/';
        subSpan = '<span class="rel-sub"><a href="' + escHtml(subHref) + '">' + escHtml(displaySub) + '/</a></span>';
      }}
    }}
    const depth = Math.max(0, Math.min(6, rawDepth - (it._depthDelta || 0)));
    const rowCls = depth > 0 ? 'row-main nested' : 'row-main';
    const rowStyle = depth > 0 ? ' style="--depth:' + depth + '"' : '';
    const trCls = (it.is_hidden ? 'is-hidden' : '') + (selectedPath && it.path === selectedPath ? ' selected' : '');
    const trAttrCls = trCls.trim() ? ' class="' + trCls.trim() + '"' : '';
    const cardCls = it.is_hidden ? 'card is-hidden' : 'card';
    const isFolded = activeCollapsedSet().has(it.rel);
    const foldSvg = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5 2.5L12.5 8L5 13.5Z" fill="currentColor"/></svg>';
    const foldBtn = (canFoldItems() && it.is_dir)
      ? '<button type="button" class="fold-btn" data-fold="' + escHtml(it.rel) + '" aria-expanded="' + (isFolded ? 'false' : 'true') + '" title="' + (isFolded ? 'Expand folder (→)' : 'Collapse folder (←)') + '">' + foldSvg + '</button>'
      : '';
    const lblPills = labelMgr ? labelMgr.renderPillsHtml(it.path) : '';
    const lblActs = labelMgr ? labelMgr.renderRowButtonsHtml(it.path, it.name) : '';
    const cardFav = (labelMgr && labelMgr.isFavorited(it.path)) ? '<span class="card-fav-badge" aria-hidden="true">★</span>' : '';
    const cardMediaWithFav = cardFav ? cardMedia.replace('</div>', cardFav + '</div>') : cardMedia;
    const mobMetaParts = [];
    if (!it.is_dir) {{
      if (it.mtime) mobMetaParts.push(it.mtime);
      mobMetaParts.push(fmtSize(it.size));
    }}
    const mobMetaHtml = mobMetaParts.length ? '<span class="mob-meta">' + escHtml(mobMetaParts.join(' · ')) + '</span>' : '';
    const rowMetaWrap = (mobMetaHtml || lblPills) ? '<div class="row-meta-wrap">' + mobMetaHtml + lblPills + '</div>' : '';
    const titleInner = (it.is_dir && it._compactNames && it._compactNames.length > 1)
      ? it._compactNames.map(escHtml).join('<span class="dir-chain-sep"> / </span>') + '/'
      : escHtml(it.name) + (it.is_dir ? '/' : '');
    rHtml.push(
      '<tr' + trAttrCls + ' data-item-path="' + escHtml(it.path) + '" data-item-rel="' + escHtml(it.rel) + '" data-is-dir="' + (it.is_dir ? '1' : '0') + '" data-name="' + escHtml(it.rel.toLowerCase()) + '"><td class="name"><div class="' + rowCls + '"' + rowStyle + '>' + foldBtn + '<a class="row-thumb" href="' + escHtml(href) + '"' + mAttr + '>' + lead + '</a><div class="name-col"><div class="name-head"><a class="row-title" href="' + escHtml(href) + '"' + mAttr + ' title="' + escHtml(it.rel) + '">' + titleInner + '</a>' + hidBadge + subSpan + '</div>' + rowMetaWrap + '</div></div></td>' +
      '<td class="size">' + (it.is_dir ? '—' : fmtSize(it.size)) + '</td><td class="mtime">' + escHtml(it.mtime) + '</td><td class="act"><span class="act-grp">' + lblActs + hideBtn + dl + '</span></td></tr>'
    );
    if (it.is_dir) {{
      const gDirCls = 'grid-dir-row' + (it.is_hidden ? ' is-hidden' : '') + (selectedPath && it.path === selectedPath ? ' selected' : '');
      cHtml.push(
        '<div class="' + gDirCls + '" data-item-path="' + escHtml(it.path) + '" data-item-rel="' + escHtml(it.rel) + '" data-is-dir="1" data-name="' + escHtml(it.rel.toLowerCase()) + '">' +
        '<div class="' + rowCls + '"' + rowStyle + '>' + foldBtn + '<a class="row-thumb" href="' + escHtml(href) + '">' + lead + '</a><div class="name-col"><div class="name-head"><a class="row-title" href="' + escHtml(href) + '" title="' + escHtml(it.rel) + '">' + titleInner + '</a>' + hidBadge + subSpan + '</div>' + lblPills + '</div></div>' +
        '<span class="act-grp">' + lblActs + hideBtn + '</span></div>'
      );
    }} else {{
      const cardSelCls = cardCls + (selectedPath && it.path === selectedPath ? ' selected' : '');
      cHtml.push(
        '<a class="' + cardSelCls + '" data-item-path="' + escHtml(it.path) + '" data-item-rel="' + escHtml(it.rel) + '" data-is-dir="0" data-name="' + escHtml(it.rel.toLowerCase()) + '" href="' + escHtml(href) + '"' + mAttr + ' title="' + escHtml(it.rel) + '">' +
        cardMediaWithFav + '<span class="ctitle">' + escHtml(recursive ? it.rel : it.name) + hidBadge + '</span>' + lblPills + '</a>'
      );
    }}
  }}
  rowsBody.insertAdjacentHTML('beforeend', rHtml.join(''));
  gridEl.insertAdjacentHTML('beforeend', cHtml.join(''));
  bindThumbImages();
  rendered = end;
  syncSentinel();
  updateSummary();
}}

function syncSentinel() {{
  const hasMoreLocal = rendered < activeItems.length;
  sentinel.hidden = !hasMoreLocal && !serverHasMore;
  if (loadMoreBtn) {{
    loadMoreBtn.disabled = serverPageLoading;
    loadMoreBtn.textContent = serverPageLoading
      ? 'Loading more…'
      : (hasMoreLocal ? 'Load more' : 'Load next 2,000…');
  }}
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
  const truncPart = serverHasMore ? ' (+ more)' : '';
  const modePart = recursive ? ' · Recursive' : '';
  const sortPart = bgSortProgress
    ? (' · Sorting… ' + bgSortProgress.done.toLocaleString() + '/' + bgSortProgress.total.toLocaleString())
    : '';
  summaryEl.textContent = total.toLocaleString() + ' item' + (total === 1 ? '' : 's') + shownPart + truncPart + modePart + sortPart + ' · Read-only';
}}

function isCollapsedDescendant(rel, visibleDirRels) {{
  const cset = activeCollapsedSet();
  if (!canFoldItems() || !cset.size) return false;
  for (const d of cset) {{
    if (visibleDirRels && !visibleDirRels.has(d)) continue;
    if (rel.startsWith(d + '/')) return true;
  }}
  return false;
}}

function compactFolderChains(visible) {{
  if (!canFoldItems() || !(allTypes || selectedTypes.has('folders')) || visible.length < 2) return visible;
  const cset = activeCollapsedSet();
  const directFileCount = new Map();
  const directSubdirs = new Map();
  for (const it of rawItems) {{
    if (!it.rel || !it.rel.includes('/')) continue;
    const p = it.rel.slice(0, it.rel.lastIndexOf('/'));
    if (it.is_dir) {{
      let arr = directSubdirs.get(p);
      if (!arr) {{ arr = []; directSubdirs.set(p, arr); }}
      arr.push(it.rel);
    }} else {{
      directFileCount.set(p, (directFileCount.get(p) || 0) + 1);
    }}
  }}
  const canMergeIntoChild = (dirIt, nextIt) => {{
    if (!dirIt || !dirIt.is_dir || !nextIt || !nextIt.is_dir) return false;
    if (cset.has(dirIt.rel) || dirIt.is_hidden) return false;
    if (dirIt.labels && dirIt.labels.length) return false;
    if ((directFileCount.get(dirIt.rel) || 0) > 0) return false;
    const subs = directSubdirs.get(dirIt.rel);
    return Boolean(subs && subs.length === 1 && subs[0] === nextIt.rel);
  }};
  const mergedRels = new Set();
  const out = [];
  let i = 0;
  while (i < visible.length) {{
    const cur = visible[i];
    if (cur.is_dir && i + 1 < visible.length && canMergeIntoChild(cur, visible[i + 1])) {{
      const chainNames = [cur.name];
      mergedRels.add(cur.rel);
      let j = i + 1;
      while (j + 1 < visible.length && canMergeIntoChild(visible[j], visible[j + 1])) {{
        chainNames.push(visible[j].name);
        mergedRels.add(visible[j].rel);
        j++;
      }}
      const endDir = visible[j];
      chainNames.push(endDir.name);
      // Count merged ancestors strictly above endDir (including the ones we just merged)
      let delta = 0;
      let probe = endDir.rel;
      while (probe.includes('/')) {{
        probe = probe.slice(0, probe.lastIndexOf('/'));
        if (mergedRels.has(probe)) delta++;
      }}
      out.push({{...endDir, _compactNames: chainNames, _depthDelta: delta}});
      i = j + 1;
      continue;
    }}
    if (mergedRels.size && cur.rel && cur.rel.includes('/')) {{
      let delta = 0;
      let probe = cur.rel;
      while (probe.includes('/')) {{
        probe = probe.slice(0, probe.lastIndexOf('/'));
        if (mergedRels.has(probe)) delta++;
      }}
      out.push(delta > 0 ? {{...cur, _depthDelta: delta}} : cur);
    }} else {{
      out.push(cur);
    }}
    i++;
  }}
  return out;
}}

function filterVisibleByCollapse() {{
  const cset = activeCollapsedSet();
  let visible = rawItems;
  if (canFoldItems() && cset.size) {{
    const visibleDirRels = new Set();
    for (const it of rawItems) {{
      if (it.is_dir) visibleDirRels.add(it.rel);
    }}
    visible = rawItems.filter((it) => !isCollapsedDescendant(it.rel, visibleDirRels));
  }}
  return compactFolderChains(visible);
}}

function getFoldableDirRels() {{
  if (!canFoldItems()) return [];
  const out = [];
  for (const it of rawItems) {{
    if (it.is_dir && it.rel) out.push(it.rel);
  }}
  return out;
}}

function getTopLevelDirRels() {{
  const dirs = getFoldableDirRels();
  if (!dirs.length) return [];
  const dirSet = new Set(dirs);
  return dirs.filter((d) => {{
    let p = d;
    while (p.includes('/')) {{
      p = p.slice(0, p.lastIndexOf('/'));
      if (dirSet.has(p)) return false;
    }}
    return true;
  }});
}}

function resolveCurrentFolderRel() {{
  const dirs = getFoldableDirRels();
  if (!dirs.length) return '';
  const dirSet = new Set(dirs);
  const findFolderForPath = (itemPath) => {{
    const it = rawItems.find((x) => x.path === itemPath);
    if (!it || !it.rel) return '';
    if (it.is_dir && dirSet.has(it.rel)) return it.rel;
    let p = it.rel;
    while (p.includes('/')) {{
      p = p.slice(0, p.lastIndexOf('/'));
      if (dirSet.has(p)) return p;
    }}
    return '';
  }};
  // 1. Selected row if currently visible in viewport
  if (selectedPath) {{
    for (const tr of rowsBody.querySelectorAll('tr[data-item-path]')) {{
      if (tr.dataset.itemPath === selectedPath) {{
        const r = tr.getBoundingClientRect();
        if (r.bottom > 0 && r.top < window.innerHeight) {{
          const rel = findFolderForPath(selectedPath);
          if (rel) return rel;
        }}
        break;
      }}
    }}
  }}
  // 2. Topmost visible item(s) in viewport
  const anchors = captureVisibleAnchors(8);
  for (const p of anchors) {{
    const rel = findFolderForPath(p);
    if (rel) return rel;
  }}
  return '';
}}

function getFocusPlan(targetFolderRel) {{
  const dirs = getFoldableDirRels();
  if (!dirs.length || !targetFolderRel) return {{keepOpen: new Set(), others: []}};
  const dirSet = new Set(dirs);
  const keepOpen = new Set();
  let p = targetFolderRel;
  while (p) {{
    if (dirSet.has(p)) keepOpen.add(p);
    p = p.includes('/') ? p.slice(0, p.lastIndexOf('/')) : '';
  }}
  // Collapse only top-level peers and sibling folders along the keepOpen ancestor chain
  // so nested subfolders inside those peers preserve their own open/closed states.
  const others = [];
  for (const d of dirs) {{
    if (keepOpen.has(d)) continue;
    if (d.startsWith(targetFolderRel + '/')) continue;
    let nearestAnc = '';
    let probe = d;
    while (probe.includes('/')) {{
      probe = probe.slice(0, probe.lastIndexOf('/'));
      if (dirSet.has(probe)) {{ nearestAnc = probe; break; }}
    }}
    if (!nearestAnc || keepOpen.has(nearestAnc)) {{
      others.push(d);
    }}
  }}
  return {{keepOpen, others}};
}}

function syncFoldAllBtn() {{
  const topDirs = getTopLevelDirRels();
  const showTop = topDirs.length > 0;
  if (foldAllBtn) {{
    foldAllBtn.hidden = !showTop;
    if (showTop) {{
      const cset = activeCollapsedSet();
      const allTopCollapsed = topDirs.every((d) => cset.has(d));
      foldAllBtn.setAttribute('aria-pressed', String(allTopCollapsed));
      foldAllBtn.innerHTML = allTopCollapsed ? SVG_FOLD_EXPAND : SVG_FOLD_COLLAPSE;
      foldAllBtn.title = allTopCollapsed ? 'Expand top folders' : 'Collapse top folders';
      foldAllBtn.setAttribute('aria-label', allTopCollapsed ? 'Expand top folders' : 'Collapse top folders');
    }}
  }}
}}

function toggleFoldAll() {{
  const topDirs = getTopLevelDirRels();
  if (!topDirs.length) return;
  const cset = activeCollapsedSet();
  const allTopCollapsed = topDirs.every((d) => cset.has(d));
  const anchors = captureVisibleAnchors();
  let needsRefetch = false;
  if (allTopCollapsed) {{
    for (const d of topDirs) {{
      cset.delete(d);
      if (!rawItems.some((it) => it.rel.startsWith(d + '/'))) needsRefetch = true;
    }}
  }} else {{
    for (const d of topDirs) cset.add(d);
    if (serverHasMore) needsRefetch = true;
  }}
  // Temporary only: do not persist to localStorage and do not change display mode.
  applyCollapseFilter();
  if (anchors && anchors.length) scrollToFirstMatchingAnchor(anchors, false);
  if (needsRefetch && recursiveCatalog === null) {{
    refreshList(true, false);
  }}
}}

function ensureEnclosingFoldersForSearch(items) {{
  if (!isRootSearchActive || !(allTypes || selectedTypes.has('folders')) || !items.length) return items;
  const existingDirs = new Set();
  for (const it of items) {{
    if (it.is_dir && it.rel) existingDirs.add(it.rel);
  }}
  const added = [];
  for (const it of items) {{
    if (it.is_dir || !it.rel || !it.rel.includes('/')) continue;
    const parentRel = it.rel.slice(0, it.rel.lastIndexOf('/'));
    if (!parentRel || existingDirs.has(parentRel)) continue;
    existingDirs.add(parentRel);
    const parentPath = it.path.includes('/') ? (it.path.slice(0, it.path.lastIndexOf('/')) || '/') : ('/' + parentRel);
    const parentName = parentRel.includes('/') ? parentRel.slice(parentRel.lastIndexOf('/') + 1) : parentRel;
    added.push({{
      name: parentName,
      path: parentPath,
      rel: parentRel,
      is_dir: true,
      kind: 'dir',
      icon: '📁',
      size: 0,
      mtime: '',
      mtime_ts: 0,
      mtime_ns: 0,
      has_thumb: false,
      is_hidden: false,
      _enclosing: true,
    }});
  }}
  return added.length ? items.concat(added) : items;
}}

function applyCollapseFilter() {{
  activeItems = filterVisibleByCollapse();
  rendered = 0;
  appendBatch();
  syncFoldAllBtn();
}}

function parseFilterQuery(raw) {{
  const out = {{terms: [], hiddenOnly: false, excludeHidden: false}};
  for (const tok of String(raw || '').toLowerCase().split(/\\s+/).filter(Boolean)) {{
    if (tok === 'is:hidden') out.hiddenOnly = true;
    else if (tok === '-is:hidden' || tok === 'is:visible') out.excludeHidden = true;
    else out.terms.push(tok);
  }}
  return out;
}}

function captureVisibleAnchors(limit = 10) {{
  const container = viewMode === 'grid' ? gridEl : rowsBody;
  const sel = viewMode === 'grid' ? 'a.card[data-item-path]' : 'tr[data-item-path]';
  const topEdge = (topChrome && !topChrome.classList.contains('nav-hidden'))
    ? Math.max(8, topChrome.getBoundingClientRect().bottom)
    : 8;
  const anchors = [];
  for (const el of container.querySelectorAll(sel)) {{
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    if (r.bottom > topEdge + 4) {{
      if (el.dataset.itemPath) anchors.push(el.dataset.itemPath);
      if (anchors.length >= limit) break;
    }}
  }}
  return anchors;
}}

function scrollToFirstMatchingAnchor(anchors, allowUncollapse = true) {{
  if (!anchors || !anchors.length) return;
  let matchIdx = -1;
  let matchPath = '';
  // 1. Try exact visible anchors first
  for (const p of anchors) {{
    const idx = activeItems.findIndex((it) => it.path === p);
    if (idx >= 0) {{ matchIdx = idx; matchPath = p; break; }}
  }}
  // 2. If hidden inside a collapsed folder, uncollapse ONLY its containing ancestor folder(s)
  if (allowUncollapse && matchIdx < 0 && recursive && !isRootSearchActive && collapsedDirs.size) {{
    for (const p of anchors) {{
      const rawIt = rawItems.find((it) => it.path === p);
      if (rawIt) {{
        let changed = false;
        for (const d of [...collapsedDirs]) {{
          if (rawIt.rel.startsWith(d + '/')) {{
            collapsedDirs.delete(d);
            persistedCollapsedDirs.delete(d);
            changed = true;
          }}
        }}
        if (changed) {{
          saveCollapsedDirs();
          applyCollapseFilter();
          const idx = activeItems.findIndex((it) => it.path === p);
          if (idx >= 0) {{ matchIdx = idx; matchPath = p; break; }}
        }}
      }}
    }}
  }}
  // 3. Fallback to parent folder paths if exact item isn't in the current (e.g. truncated) list
  if (matchIdx < 0) {{
    const seen = new Set(anchors);
    for (const p of anchors) {{
      let probe = String(p || '');
      while (probe.lastIndexOf('/') > 0) {{
        probe = probe.slice(0, probe.lastIndexOf('/'));
        if (seen.has(probe)) continue;
        seen.add(probe);
        const idx = activeItems.findIndex((it) => it.path === probe);
        if (idx >= 0) {{ matchIdx = idx; matchPath = probe; break; }}
      }}
      if (matchIdx >= 0) break;
    }}
  }}
  if (matchIdx < 0) {{
    window.scrollTo({{top: 0, behavior: 'instant'}});
    return;
  }}
  const targetRendered = Math.min(activeItems.length, matchIdx + BATCH);
  while (rendered < targetRendered) appendBatch();
  const container = viewMode === 'grid' ? gridEl : rowsBody;
  const sel = viewMode === 'grid' ? 'a.card[data-item-path]' : 'tr[data-item-path]';
  for (const el of container.querySelectorAll(sel)) {{
    if (el.dataset.itemPath === matchPath) {{
      const chromeH = (topChrome && !topChrome.classList.contains('nav-hidden'))
        ? topChrome.getBoundingClientRect().height
        : (topChrome ? topChrome.offsetHeight : 0);
      const targetY = Math.max(0, window.scrollY + el.getBoundingClientRect().top - chromeH - 10);
      window.scrollTo({{top: targetY, behavior: 'instant'}});
      if (viewMode === 'list') selectRowByPath(matchPath, false);
      return;
    }}
  }}
}}

function restorePinnedRow(pinAnchor) {{
  if (!pinAnchor || !pinAnchor.path) return false;
  const idx = activeItems.findIndex((it) => it.path === pinAnchor.path);
  if (idx < 0) return false;
  const targetRendered = Math.min(activeItems.length, idx + BATCH);
  while (rendered < targetRendered) appendBatch();
  for (const tr of rowsBody.querySelectorAll('tr[data-item-path]')) {{
    if (tr.dataset.itemPath === pinAnchor.path) {{
      if (typeof pinAnchor.top === 'number') {{
        const afterTop = tr.getBoundingClientRect().top;
        window.scrollTo({{top: Math.max(0, window.scrollY + (afterTop - pinAnchor.top)), behavior: 'instant'}});
      }}
      selectRowByPath(pinAnchor.path, false);
      return true;
    }}
  }}
  return false;
}}

function insertSchematicExpandRows(folderTr, childDepth) {{
  if (!folderTr || !folderTr.parentNode) return;
  for (const old of rowsBody.querySelectorAll('tr.skel-row')) old.remove();
  const d = Math.min(6, Math.max(1, childDepth || 1));
  const widths = ['58%', '44%', '66%'];
  const frag = document.createDocumentFragment();
  for (const w of widths) {{
    const sk = document.createElement('tr');
    sk.className = 'skel-row';
    sk.innerHTML =
      '<td class="name"><div class="row-main nested" style="--depth:' + d + '">' +
      '<span class="skel-thumb"></span>' +
      '<div class="skel-bars"><span class="skel-bar" style="width:' + w + '"></span><span class="skel-bar" style="width:32%;height:.55rem"></span></div>' +
      '</div></td><td class="size">—</td><td class="mtime">…</td><td class="act"></td>';
    frag.appendChild(sk);
  }}
  folderTr.after(frag);
}}

async function refreshList(preserveAnchor = false, allowUncollapse = true, pinAnchor = null) {{
  if (sortPollTimer) {{ clearTimeout(sortPollTimer); sortPollTimer = null; }}
  bgSortProgress = null;
  serverHasMore = false;
  serverNextOffset = 0;
  serverPageLoading = false;
  lastSearchBaseUrl = '';
  const anchors = (preserveAnchor && !pinAnchor) ? captureVisibleAnchors() : null;
  syncToolbar();
  const q = filter.value.trim();
  const qAst = labelMgr ? labelMgr.parseSearchQuery(q) : null;
  const wantHiddenOnly = hiddenOnly;
  const activeLbls = labelMgr ? labelMgr.getActiveLabels() : [];
  const lblMode = labelMgr ? labelMgr.getLabelMode() : 'all';
  // Searches and label filters ALWAYS run across the entire root ('/')
  const hasSearchOrLabel = Boolean(q || activeLbls.length > 0);
  const nextFilterKey = hasSearchOrLabel ? JSON.stringify([q, activeLbls, lblMode]) : '';
  if (nextFilterKey !== lastFilterKey) {{
    filterCollapsedDirs.clear();
    lastFilterKey = nextFilterKey;
  }}
  isRootSearchActive = hasSearchOrLabel;
  const canUseLocal = hasSearchOrLabel
    ? (CUR_DIR === '/' && recursive && recursiveCatalog !== null)
    : (!recursive || recursiveCatalog !== null);
  const localSource = canUseLocal ? (!recursive ? INITIAL_ITEMS : recursiveCatalog) : null;
  if (localSource !== null) {{
    if (recAbort) recAbort.abort();
    isTruncated = false;
    const filtered = localSource.filter((it) => {{
      if (!matchesType(it)) return false;
      if (wantHiddenOnly && (!UNLOCKED || !it.is_hidden)) return false;
      if (labelMgr && !labelMgr.matchesActiveLabelFilter(it.path)) return false;
      if (qAst && labelMgr) {{
        if (!labelMgr.matchesSearchAst(qAst, it)) return false;
      }} else if (q) {{
        const hay = it.rel.toLowerCase();
        if (!q.toLowerCase().split(/\\s+/).filter(Boolean).every((t) => hay.includes(t))) return false;
      }}
      return true;
    }});
    rawItems = sortList(ensureEnclosingFoldersForSearch(filtered));
    applyCollapseFilter();
    if (preserveAnchor && anchors && anchors.length) scrollToFirstMatchingAnchor(anchors);
    return;
  }}

  if (recAbort) recAbort.abort();
  recAbort = new AbortController();
  summaryEl.textContent = hasSearchOrLabel ? 'Searching root…' : 'Scanning subfolders…';
  try {{
    const searchDir = hasSearchOrLabel ? '/' : CUR_DIR;
    const isUnfiltered = !hasSearchOrLabel && allTypes && !wantHiddenOnly;
    let url = PREFIX + '_api/search?dir=' + encodeURIComponent(searchDir) +
      '&q=' + encodeURIComponent(q) +
      '&type=' + encodeURIComponent(typeQueryParam()) +
      '&sort=' + encodeURIComponent(sortBy) +
      '&order=' + encodeURIComponent(sortOrder) +
      (wantHiddenOnly ? '&hidden_only=1' : '') +
      (SHOW_HIDDEN ? '&all=1' : '');
    if (activeLbls.length) {{
      for (const lid of activeLbls) url += '&label=' + encodeURIComponent(lid);
      url += '&label_mode=' + encodeURIComponent(lblMode);
    }}
    const csetForQuery = activeCollapsedSet();
    const sentCollapsed = (allTypes || selectedTypes.has('folders')) && csetForQuery.size > 0;
    if (sentCollapsed) {{
      let cCount = 0;
      for (const d of csetForQuery) {{
        url += '&collapsed=' + encodeURIComponent(d);
        if (++cCount >= 150) break;
      }}
    }}
    lastSearchBaseUrl = url;
    const resp = await fetch(url + '&offset=0&limit=2000', {{signal: recAbort.signal, cache: 'no-store'}});
    if (resp.status === 401) {{ location.reload(); return; }}
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();
    if (data.indexing) {{
      summaryEl.textContent = 'Indexing subfolders…';
      setTimeout(() => refreshList(preserveAnchor), 1500);
      return;
    }}
    serverHasMore = Boolean(data.has_more ?? data.truncated);
    serverNextOffset = Number(data.next_offset || (data.results || []).length);
    isTruncated = serverHasMore;
    bgSortProgress = data.sorting ? {{done: Number(data.sort_done || 0), total: Number(data.sort_total || 0)}} : null;
    const serverItems = data.results || [];
    const withEnclosing = ensureEnclosingFoldersForSearch(serverItems);
    rawItems = withEnclosing !== serverItems ? sortList(withEnclosing) : serverItems;
    if (isUnfiltered && !serverHasMore && !sentCollapsed && !data.sorting && rawItems.length > 0) {{
      recursiveCatalog = rawItems.slice();
    }}
    if (labelMgr) labelMgr.registerItemsFinderTags(rawItems);
    applyCollapseFilter();
    if (pinAnchor) {{
      restorePinnedRow(pinAnchor);
    }} else if (preserveAnchor && anchors && anchors.length) {{
      scrollToFirstMatchingAnchor(anchors, allowUncollapse);
    }}
    if (data.sorting) {{
      sortPollTimer = setTimeout(() => refreshList(true, false), 2500);
    }}
  }} catch (err) {{
    if (err.name !== 'AbortError') summaryEl.textContent = 'Could not scan subfolders.';
  }}
}}

async function loadNextServerPage() {{
  if (!serverHasMore || serverPageLoading || !lastSearchBaseUrl || bgSortProgress) return;
  serverPageLoading = true;
  syncSentinel();
  const signal = recAbort ? recAbort.signal : undefined;
  try {{
    const url = lastSearchBaseUrl + '&offset=' + encodeURIComponent(String(serverNextOffset)) + '&limit=2000';
    const resp = await fetch(url, {{signal, cache: 'no-store'}});
    if (resp.status === 401) {{ location.reload(); return; }}
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();
    const pageItems = data.results || [];
    serverHasMore = Boolean(data.has_more ?? data.truncated);
    serverNextOffset = Number(data.next_offset || (serverNextOffset + pageItems.length));
    isTruncated = serverHasMore;
    if (pageItems.length) {{
      const seenPaths = new Set(rawItems.map((it) => it.path));
      const fresh = pageItems.filter((it) => !seenPaths.has(it.path));
      if (fresh.length) {{
        const withEnclosing = ensureEnclosingFoldersForSearch(fresh);
        const toAdd = withEnclosing.filter((it) => !seenPaths.has(it.path));
        if (labelMgr) labelMgr.registerItemsFinderTags(toAdd);
        rawItems = rawItems.concat(toAdd);
        activeItems = filterVisibleByCollapse();
        appendBatch();
        syncFoldAllBtn();
      }}
    }}
  }} catch (err) {{
    if (err.name !== 'AbortError') serverHasMore = false;
  }} finally {{
    serverPageLoading = false;
    syncSentinel();
    updateSummary();
  }}
}}

if (typeof IntersectionObserver === 'function') {{
  const io = new IntersectionObserver((entries) => {{
    if (!entries.some((e) => e.isIntersecting)) return;
    if (rendered < activeItems.length) appendBatch();
    else if (serverHasMore && !serverPageLoading) loadNextServerPage();
  }}, {{rootMargin: '600px 0px'}});
  io.observe(sentinel);
}}
loadMoreBtn.addEventListener('click', () => {{
  if (rendered < activeItems.length) appendBatch();
  else if (serverHasMore && !serverPageLoading) loadNextServerPage();
}});

if (viewToggleBtn) {{
  viewToggleBtn.addEventListener('click', () => {{
    suppressNavHideUntil = Date.now() + 900;
    if (topChrome) topChrome.classList.remove('nav-hidden');
    const anchors = captureVisibleAnchors();
    viewMode = viewMode === 'grid' ? 'list' : 'grid';
    try {{ localStorage.setItem(LS_PREFIX + 'view', viewMode); }} catch {{}}
    syncToolbar();
    scrollToFirstMatchingAnchor(anchors);
  }});
}}
if (thumbRange) thumbRange.addEventListener('input', () => {{
  const v = Number(thumbRange.value);
  if (viewMode === 'grid') applyThumbSize(v, true);
  else applyListThumbSize(v, true);
}});
if (thumbDec) thumbDec.addEventListener('click', () => {{
  if (viewMode === 'grid') applyThumbSize(thumbSize - 30, true);
  else applyListThumbSize(listThumbSize - 20, true);
}});
if (thumbInc) thumbInc.addEventListener('click', () => {{
  if (viewMode === 'grid') applyThumbSize(thumbSize + 30, true);
  else applyListThumbSize(listThumbSize + 20, true);
}});
recBtn.addEventListener('click', () => {{
  recursive = !recursive;
  try {{ localStorage.setItem(LS_PREFIX + 'recursive', recursive ? '1' : '0'); }} catch {{}}
  refreshList(true);
}});
if (hiddenOnlyBtn) hiddenOnlyBtn.addEventListener('click', () => {{
  hiddenOnly = !hiddenOnly;
  try {{ localStorage.setItem(LS_PREFIX + 'hiddenOnly', hiddenOnly ? '1' : '0'); }} catch {{}}
  refreshList(true);
}});
if (foldAllBtn) foldAllBtn.addEventListener('click', toggleFoldAll);
for (const b of typeButtons) {{
  b.addEventListener('click', () => {{
    const t = b.dataset.type;
    if (t === 'all') {{
      allTypes = true;
      selectedTypes = new Set(TYPE_KEYS);
    }} else if (allTypes) {{
      allTypes = false;
      selectedTypes = new Set(TYPE_KEYS.filter((k) => k !== t));
    }} else {{
      if (selectedTypes.has(t)) selectedTypes.delete(t);
      else selectedTypes.add(t);
      if (selectedTypes.size === 0 || selectedTypes.size === TYPE_KEYS.length) {{
        allTypes = true;
        selectedTypes = new Set(TYPE_KEYS);
      }}
    }}
    try {{ localStorage.setItem(LS_PREFIX + 'types', typeQueryParam()); }} catch {{}}
    refreshList(true);
  }});
}}
let lastDateSortClickAt = 0;
for (const b of sortButtons) {{
  b.addEventListener('click', () => {{
    const col = b.dataset.sort;
    if (col === 'date' || col === 'mtime') {{
      const now = Date.now();
      const quick = (now - lastDateSortClickAt) < 2600;
      lastDateSortClickAt = now;
      if (sortBy !== 'mtime' && sortBy !== 'ctime') {{
        sortBy = 'mtime';
        sortOrder = 'desc';
      }} else if (quick) {{
        if (sortBy === 'mtime' && sortOrder === 'desc') {{ sortOrder = 'asc'; }}
        else if (sortBy === 'mtime' && sortOrder === 'asc') {{ sortBy = 'ctime'; sortOrder = 'desc'; }}
        else if (sortBy === 'ctime' && sortOrder === 'desc') {{ sortOrder = 'asc'; }}
        else {{ sortBy = 'mtime'; sortOrder = 'desc'; }}
      }} else {{
        sortOrder = sortOrder === 'desc' ? 'asc' : 'desc';
      }}
    }} else {{
      lastDateSortClickAt = 0;
      sortOrder = (sortBy === col && sortOrder === 'asc') ? 'desc' : 'asc';
      sortBy = col;
    }}
    try {{ localStorage.setItem(LS_PREFIX + 'sort:' + CUR_DIR, JSON.stringify({{by: sortBy, order: sortOrder}})); }} catch {{}}
    refreshList(true);
  }});
}}
function syncFilterClearBtn() {{
  if (filterClear) filterClear.hidden = !filter.value.length;
}}
function clearFilterInput() {{
  if (!filter.value) return;
  clearTimeout(filterTimer);
  filter.value = '';
  syncFilterClearBtn();
  syncFilterUrlParams();
  refreshList(true);
}}
filter.addEventListener('input', () => {{
  syncFilterClearBtn();
  clearTimeout(filterTimer);
  filterTimer = setTimeout(() => {{
    syncFilterUrlParams();
    refreshList(true);
  }}, recursive ? 240 : 60);
}});
filter.addEventListener('keydown', (e) => {{
  if (e.key === 'Escape' && filter.value) {{
    e.preventDefault();
    clearFilterInput();
  }}
}});
if (filterClear) {{
  filterClear.addEventListener('click', () => {{
    clearFilterInput();
    filter.focus();
  }});
}}
for (const tipBtn of document.querySelectorAll('.search-tip-chip[data-example]')) {{
  tipBtn.addEventListener('click', () => {{
    const ex = tipBtn.dataset.example || '';
    const cur = filter.value.trim();
    filter.value = cur ? (cur + ' ' + ex) : ex;
    syncFilterClearBtn();
    filter.focus();
    syncFilterUrlParams();
    refreshList(true);
  }});
}}

function syncFilterUrlParams() {{
  if (!lb.hidden) return;
  try {{
    const u = new URL(location.href);
    const qVal = filter.value.trim();
    if (qVal) u.searchParams.set('q', qVal);
    else u.searchParams.delete('q');
    u.searchParams.delete('label');
    u.searchParams.delete('label_mode');
    if (labelMgr) {{
      const active = labelMgr.getActiveLabels();
      for (const lid of active) u.searchParams.append('label', lid);
      if (active.length >= 2 && labelMgr.getLabelMode() === 'any') u.searchParams.set('label_mode', 'any');
    }}
    history.replaceState(null, '', u.toString());
  }} catch {{}}
}}

let labelMgr = null;
if (typeof window.createMediaServeLabels === 'function') {{
  labelMgr = window.createMediaServeLabels({{
    prefix: PREFIX,
    initialData: INITIAL_LABELS,
    initialFinderTags: INITIAL_FINDER_TAGS,
    initialEtag: LABELS_ETAG,
    writable: LABELS_WRITABLE,
    unlocked: UNLOCKED,
    onChange: (reason) => {{
      if (typeof syncLbLabelsUi === 'function') syncLbLabelsUi();
      syncFilterUrlParams();
      // Only take the in-place re-render fast path on item data edits (star/tag),
      // NEVER when active label filters themselves were added/removed/cleared.
      if (reason === 'data') {{
        const hasLabelFilter = (labelMgr && labelMgr.getActiveLabels().length > 0)
          || /(?:^|\\s)-?(?:label|tag):|is:(?:fav|favorite|favorites|labeled|tagged|unlabeled|untagged)\\b/i.test(filter.value);
        if (recursive && recursiveCatalog === null && !hasLabelFilter && rawItems.length) {{
          const anchors = captureVisibleAnchors();
          applyCollapseFilter();
          if (anchors && anchors.length) scrollToFirstMatchingAnchor(anchors);
          return;
        }}
      }}
      refreshList(true);
    }},
  }});
  labelMgr.registerItemsFinderTags(INITIAL_ITEMS);
  if (CUR_DIR_INFO) labelMgr.registerItemsFinderTags([CUR_DIR_INFO]);
}}

// Sticky auto-hiding gallery header (headroom pattern)
let lastGalleryScrollY = window.scrollY;
let suppressNavHideUntil = 0;
if (topChrome) {{
  topChrome.addEventListener('focusin', () => topChrome.classList.remove('nav-hidden'));
  window.addEventListener('pointermove', (e) => {{
    if (e.pointerType === 'mouse' && lb.hidden && e.clientY <= 44) {{
      topChrome.classList.remove('nav-hidden');
    }}
  }}, {{passive: true}});
  window.addEventListener('scroll', () => {{
    if (!lb.hidden) return;
    const y = Math.max(0, window.scrollY);
    topChrome.classList.toggle('stuck', y > 12);
    const activeInside = document.activeElement && topChrome.contains(document.activeElement);
    const toolsOpen = topChrome.classList.contains('mob-tools-open');
    if (y < 80 || activeInside || toolsOpen || Date.now() < suppressNavHideUntil) {{
      topChrome.classList.remove('nav-hidden');
    }} else if (y > lastGalleryScrollY + 14) {{
      topChrome.classList.add('nav-hidden');
    }} else if (y < lastGalleryScrollY - 14) {{
      topChrome.classList.remove('nav-hidden');
    }}
    lastGalleryScrollY = y;
  }}, {{passive: true}});
}}

const INITIAL_URL_PARAMS = new URLSearchParams(location.search);
const INITIAL_VIEW_PARAM = INITIAL_URL_PARAMS.get('view') || '';
if (INITIAL_URL_PARAMS.get('rec') === '1' || INITIAL_VIEW_PARAM.includes('/')) {{
  recursive = true;
}}
if (INITIAL_URL_PARAMS.get('q')) {{
  filter.value = INITIAL_URL_PARAMS.get('q');
}}
syncFilterClearBtn();
if (labelMgr && INITIAL_URL_PARAMS.getAll('label').length) {{
  labelMgr.setActiveLabels(INITIAL_URL_PARAMS.getAll('label'), INITIAL_URL_PARAMS.get('label_mode') || 'all', false);
}}
const SCROLL_STORAGE_KEY = LS_PREFIX + 'scroll:' + CUR_DIR;
let initialRestoreDone = false;

const lb = document.getElementById('lb');
const lbStage = document.getElementById('lb-stage');
const lbTrack = document.getElementById('lb-track');
let lbImgPrev = document.getElementById('lb-img-prev');
let lbImgCur = document.getElementById('lb-img-cur');
let lbImgNext = document.getElementById('lb-img-next');
const lbVid = document.getElementById('lb-vid');
const lbMsg = document.getElementById('lb-msg');
const lbTitle = document.getElementById('lb-title');
const lbCount = document.getElementById('lb-count');
const lbZout = document.getElementById('lb-zout');
const lbZoom = document.getElementById('lb-zoom');
const lbZin = document.getElementById('lb-zin');
const lbSlideGrp = document.getElementById('lb-slide-grp');
const lbSlide = document.getElementById('lb-slide');
const lbSlideSec = document.getElementById('lb-slide-sec');
const lbShuffle = document.getElementById('lb-shuffle');
const lbFs = document.getElementById('lb-fs');
const lbShare = document.getElementById('lb-share');
const lbToast = document.getElementById('lb-toast');
const lbRaw = document.getElementById('lb-raw');
const lbDl = document.getElementById('lb-dl');
const lbPrev = document.getElementById('lb-prev');
const lbNext = document.getElementById('lb-next');
const lbClose = document.getElementById('lb-close');
const lbCloseTop = document.getElementById('lb-close-top');

const ZOOM_STEPS = [1, 1.5, 2, 3, 4, 6];
const SLIDE_STEPS = [1, 1.5, 2, 3, 4, 6, 8, 12, 20, 30];

// Explicit 3-mode state machine: 'browse' | 'zoom' | 'slideshow'
let lbMode = 'browse';
let lbItemsOrdered = [];
let lbItems = [];
let lbShuffleOn = false;
let lbIdx = -1;
try {{
  if (localStorage.getItem(LS_PREFIX + 'shuffle.v1') === '1') lbShuffleOn = true;
}} catch {{}}

function buildShuffledItems(ordered, anchorRaw) {{
  const arr = ordered.slice();
  let anchorItem = null;
  if (anchorRaw) {{
    const idx = arr.findIndex((x) => x.raw === anchorRaw);
    if (idx >= 0) anchorItem = arr.splice(idx, 1)[0];
  }}
  for (let i = arr.length - 1; i > 0; i--) {{
    const j = Math.floor(Math.random() * (i + 1));
    const tmp = arr[i]; arr[i] = arr[j]; arr[j] = tmp;
  }}
  if (anchorItem) arr.unshift(anchorItem);
  return arr;
}}

function syncShuffleUi() {{
  if (!lbShuffle) return;
  lbShuffle.setAttribute('aria-pressed', String(lbShuffleOn));
  lbShuffle.title = lbShuffleOn ? 'Random slide order: On (R)' : 'Random slide order: Off (R)';
}}

function toggleShuffle() {{
  lbShuffleOn = !lbShuffleOn;
  try {{ localStorage.setItem(LS_PREFIX + 'shuffle.v1', lbShuffleOn ? '1' : '0'); }} catch {{}}
  syncShuffleUi();
  if (!lb.hidden && lbItemsOrdered.length) {{
    const curItem = (lbIdx >= 0 && lbIdx < lbItems.length) ? lbItems[lbIdx] : null;
    if (lbShuffleOn) {{
      lbItems = buildShuffledItems(lbItemsOrdered, curItem ? curItem.raw : '');
      lbIdx = 0;
    }} else {{
      lbItems = lbItemsOrdered.slice();
      lbIdx = curItem ? Math.max(0, lbItems.findIndex((x) => x.raw === curItem.raw)) : 0;
    }}
    lbCount.textContent = (lbIdx + 1) + ' / ' + lbItems.length;
    syncNeighborSlots();
  }}
  showLbToast(lbShuffleOn ? '🔀 Random order · On' : '🔀 Random order · Off');
}}
syncShuffleUi();
let lbLoadSeq = 0;
let zoomScale = 1;
let panX = 0, panY = 0;
let vidFill = false;
let slideTimer = null;
let slideGen = 0;
let slideSec = 4;
let toastTimer = null;
let slideAnimTimer = null;
let slideAnimFinish = null;

try {{
  const savedSec = Number(localStorage.getItem('ms.slideSec'));
  if (SLIDE_STEPS.includes(savedSec)) slideSec = savedSec;
}} catch {{}}

function isImageActive() {{
  return !lb.hidden && !lbTrack.hidden && !lbImgCur.hidden;
}}
function isVideoActive() {{
  return !lb.hidden && (!lbVid.hidden || (lbTrack.hidden && !lbMsg.hidden));
}}

function showLbToast(text) {{
  lbToast.textContent = text;
  lbToast.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => lbToast.classList.remove('show'), 1400);
}}

function syncModeUi() {{
  const playing = lbMode === 'slideshow';
  const isZoom = lbMode === 'zoom';
  lb.classList.toggle('slideshow-active', playing);
  lbSlide.setAttribute('aria-pressed', String(playing));
  lbSlide.innerHTML = playing ? SVG_PAUSE : SVG_PLAY;
  lbSlide.title = playing ? 'Pause slideshow (Space)' : 'Start slideshow (Space)';
  lbSlide.title = (playing ? 'Pause slideshow' : 'Start slideshow') + ' (' + slideSec + 's · Space or double-tap)';
  if (lbSlideSec) lbSlideSec.value = String(slideSec);
  if (!lbVid.hidden) {{
    lbStage.classList.toggle('video-fill', vidFill);
    lbZoom.setAttribute('aria-pressed', String(vidFill));
    lbZoom.textContent = vidFill ? '🔍 Fill' : '🔍 Fit';
  }} else {{
    lbStage.classList.remove('video-fill');
    lbZoom.setAttribute('aria-pressed', String(isZoom));
    lbZoom.textContent = '🔍 ' + Math.round(zoomScale * 100) + '%';
  }}
}}
syncModeUi();

function setSlideSec(sec, announce = true) {{
  if (!SLIDE_STEPS.includes(sec)) return;
  slideSec = sec;
  try {{ localStorage.setItem('ms.slideSec', String(slideSec)); }} catch {{}}
  if (lbMode === 'slideshow') startSlideTimer();
  else syncModeUi();
  if (announce) showLbToast('Slide speed: ' + slideSec + 's');
}}

function itemViewUrl(it) {{
  return it.needs_view ? (PREFIX + '_view?p=' + encodeURIComponent(it.path) + '&v=' + it.mtime_ns + '_' + it.size) : itemRawHref(it);
}}

function collectVisibleMedia() {{
  return activeItems
    .filter((it) => it.kind === 'image' || it.kind === 'video' || it.kind === 'legacy-video')
    .map((it) => ({{kind: it.kind, raw: itemRawHref(it), view: itemViewUrl(it), rel: it.rel, relpath: it.path, title: recursive ? it.rel : it.name}}));
}}

let lbPushedHistory = false;
let lbUrlTimer = null;
function buildViewUrl(item) {{
  const u = new URL(location.href);
  u.searchParams.set('view', item.rel || item.relpath.replace(/^\\//, ''));
  if (recursive || (item.rel && item.rel.includes('/'))) u.searchParams.set('rec', '1');
  else u.searchParams.delete('rec');
  return u.toString();
}}
function buildCleanFolderUrl() {{
  const u = new URL(location.href);
  u.searchParams.delete('view');
  if (!recursive) u.searchParams.delete('rec');
  return u.toString();
}}
function syncLbUrl(item, push = false) {{
  if (!item) return;
  clearTimeout(lbUrlTimer);
  lbUrlTimer = null;
  const targetUrl = buildViewUrl(item);
  const state = {{msLb: true, view: item.rel || item.relpath}};
  if (push) {{
    try {{
      history.pushState(state, '', targetUrl);
      lbPushedHistory = true;
    }} catch {{}}
    return;
  }}
  lbUrlTimer = setTimeout(() => {{
    lbUrlTimer = null;
    if (lb.hidden) return;
    try {{ history.replaceState(state, '', targetUrl); }} catch {{}}
  }}, 180);
}}

function findMediaByViewParam(viewParam) {{
  if (!viewParam) return null;
  const clean = viewParam.replace(/^\\/+/, '');
  return activeItems.find((it) =>
    (it.kind === 'image' || it.kind === 'video' || it.kind === 'legacy-video') &&
    (it.rel === clean || it.path.replace(/^\\/+/, '') === clean || it.name === clean)
  ) || null;
}}

let scrollSaveTimer = null;
function saveGalleryScroll() {{
  if (!lb.hidden) return;
  const y = Math.round(window.scrollY);
  let anchorPath = '';
  const container = viewMode === 'grid' ? gridEl : rowsBody;
  const sel = viewMode === 'grid' ? 'a.card[data-item-path]' : 'tr[data-item-path]';
  for (const el of container.querySelectorAll(sel)) {{
    const r = el.getBoundingClientRect();
    if (r.bottom > 16) {{ anchorPath = el.dataset.itemPath || ''; break; }}
  }}
  try {{
    localStorage.setItem(SCROLL_STORAGE_KEY, JSON.stringify({{path: anchorPath, selectedPath, y}}));
  }} catch {{}}
}}
function selectRowByPath(itemPath, scrollIntoView = false, smooth = false, targetViewportTop = null) {{
  selectedPath = itemPath || '';
  for (const prev of rowsBody.querySelectorAll('tr.selected')) prev.classList.remove('selected');
  for (const prev of gridEl.querySelectorAll('.selected')) prev.classList.remove('selected');
  if (!selectedPath) {{ saveGalleryScroll(); return null; }}
  const idx = activeItems.findIndex((it) => it.path === selectedPath);
  while (idx >= rendered && rendered < activeItems.length) appendBatch();
  const container = viewMode === 'grid' ? gridEl : rowsBody;
  let match = null;
  for (const el of container.querySelectorAll('[data-item-path]')) {{
    if (el.dataset.itemPath === selectedPath) {{ match = el; break; }}
  }}
  if (match) {{
    match.classList.add('selected');
    if (scrollIntoView) {{
      const r = match.getBoundingClientRect();
      // Reserve full sticky header height when scrolling up, since upward scroll reveals #top-chrome
      const fullChromeH = topChrome ? topChrome.offsetHeight : 0;
      const curTopPad = (topChrome && !topChrome.classList.contains('nav-hidden'))
        ? Math.max(12, topChrome.getBoundingClientRect().bottom + 10)
        : 12;
      const upTopPad = Math.max(curTopPad, fullChromeH + 12);
      const bottomPad = window.innerHeight - 16;
      const behavior = smooth ? 'smooth' : 'instant';
      if (targetViewportTop !== null && Number.isFinite(targetViewportTop)) {{
        const desiredTop = Math.max(upTopPad, Math.min(window.innerHeight - Math.max(44, r.height) - 16, targetViewportTop));
        window.scrollTo({{top: Math.max(0, window.scrollY + r.top - desiredTop), behavior}});
      }} else if (r.top < curTopPad) {{
        window.scrollTo({{top: Math.max(0, window.scrollY + r.top - upTopPad), behavior}});
      }} else if (r.bottom > bottomPad) {{
        window.scrollTo({{top: Math.max(0, window.scrollY + r.bottom - bottomPad), behavior}});
      }}
    }}
  }}
  saveGalleryScroll();
  syncFoldAllBtn();
  return match;
}}
function navigateInApp(url) {{
  if (!url) return;
  saveGalleryScroll();
  location.assign(url);
}}
window.addEventListener('scroll', () => {{
  if (!lb.hidden) return;
  clearTimeout(scrollSaveTimer);
  scrollSaveTimer = setTimeout(() => {{ saveGalleryScroll(); syncFoldAllBtn(); }}, 240);
}}, {{passive: true}});
window.addEventListener('pagehide', saveGalleryScroll);

function clampPan() {{
  if (zoomScale <= 1 || !isImageActive() || !lbImgCur.naturalWidth || !lbImgCur.naturalHeight) {{
    panX = 0; panY = 0;
    return;
  }}
  const stageW = lbStage.clientWidth || window.innerWidth;
  const stageH = lbStage.clientHeight || window.innerHeight;
  const natRatio = lbImgCur.naturalWidth / lbImgCur.naturalHeight;
  const stageRatio = stageW / stageH;
  const fitW = natRatio > stageRatio ? stageW : stageH * natRatio;
  const fitH = natRatio > stageRatio ? stageW / natRatio : stageH;
  const maxPanX = Math.max(0, (fitW * zoomScale - stageW) / 2);
  const maxPanY = Math.max(0, (fitH * zoomScale - stageH) / 2);
  panX = Math.max(-maxPanX, Math.min(maxPanX, panX));
  panY = Math.max(-maxPanY, Math.min(maxPanY, panY));
}}

function applyCurTransform(animate = false) {{
  lbImgCur.classList.toggle('anim', animate);
  if (zoomScale <= 1 && panX === 0 && panY === 0) {{
    lbImgCur.style.transform = '';
  }} else {{
    lbImgCur.style.transform = 'translate3d(' + panX.toFixed(1) + 'px,' + panY.toFixed(1) + 'px,0) scale(' + zoomScale.toFixed(4) + ')';
  }}
  syncModeUi();
}}

function resetZoomState(animate = false) {{
  zoomScale = 1;
  panX = 0;
  panY = 0;
  if (lbMode === 'zoom') lbMode = 'browse';
  applyCurTransform(animate);
}}

function zoomTo(nextScale, focusClientX = null, focusClientY = null, animate = true) {{
  if (!isImageActive()) return;
  const target = Math.max(1, Math.min(6, nextScale));
  if (target <= 1.02) {{
    resetZoomState(animate);
    return;
  }}
  if (lbMode === 'slideshow') stopSlideTimer();
  const prevScale = zoomScale;
  if (focusClientX !== null && focusClientY !== null) {{
    const rect = lbStage.getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    const ux = (focusClientX - cx - panX) / prevScale;
    const uy = (focusClientY - cy - panY) / prevScale;
    zoomScale = target;
    panX = (focusClientX - cx) - ux * target;
    panY = (focusClientY - cy) - uy * target;
  }} else {{
    const ratio = target / prevScale;
    zoomScale = target;
    panX *= ratio;
    panY *= ratio;
  }}
  lbMode = 'zoom';
  clampPan();
  applyCurTransform(animate);
}}

function stepZoom(dir) {{
  if (!isImageActive()) return;
  if (dir > 0) {{
    const next = ZOOM_STEPS.find((s) => s > zoomScale + 0.05) || ZOOM_STEPS[ZOOM_STEPS.length - 1];
    zoomTo(next, null, null, true);
  }} else {{
    const lower = ZOOM_STEPS.filter((s) => s < zoomScale - 0.05);
    const next = lower.length ? lower[lower.length - 1] : 1;
    zoomTo(next, null, null, true);
  }}
}}

let chromeTimer = null;
let overBar = false;
let slideMenuOpen = false;
let lbLabelMenuOpen = false;
const lbBar = document.querySelector('.lb-bar');
const lbFav = document.getElementById('lb-fav');
const lbLbl = document.getElementById('lb-lbl');
const lbPills = document.getElementById('lb-pills');
const lbLblPop = document.getElementById('lb-lbl-pop');
const lbLblPopClose = document.getElementById('lb-lbl-pop-close');
const lbLblPopForm = document.getElementById('lb-lbl-pop-form');
const lbLblPopInput = document.getElementById('lb-lbl-pop-input');
const lbLblPopSt = document.getElementById('lb-lbl-pop-st');
const lbLblPopOpts = document.getElementById('lb-lbl-pop-opts');

function closeLbLabelPop() {{
  if (!lbLblPop || lbLblPop.hidden) return;
  lbLblPop.hidden = true;
  lbLabelMenuOpen = false;
  if (!lb.hidden) showLbChrome(true);
}}

function renderLbLabelPop() {{
  if (!lbLblPopOpts || !labelMgr) return;
  const item = (lbIdx >= 0 && lbIdx < lbItems.length) ? lbItems[lbIdx] : null;
  if (!item) return;
  const {{direct, inherited}} = labelMgr.effectiveForPath(item.relpath);
  const directSet = new Set(direct);
  const inhSet = new Set(inherited);
  lbLblPopOpts.replaceChildren();
  const writable = labelMgr.isWritable();
  if (lbLblPopInput) lbLblPopInput.disabled = !writable;
  for (const lbl of labelMgr.getOrderedLabels()) {{
    const row = document.createElement('label');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = directSet.has(lbl.id);
    cb.disabled = !writable;
    cb.addEventListener('change', async () => {{
      cb.disabled = true;
      if (lbLblPopSt) lbLblPopSt.textContent = 'Saving…';
      try {{
        await labelMgr.toggleItem(item.relpath, lbl.id, cb.checked);
        if (lbLblPopSt) lbLblPopSt.textContent = '';
      }} catch (err) {{
        cb.checked = !cb.checked;
        if (lbLblPopSt) lbLblPopSt.textContent = err.message;
      }} finally {{
        cb.disabled = !writable;
      }}
    }});
    const span = document.createElement('span');
    span.textContent = (lbl.id === labelMgr.FAVORITES_ID ? '★ ' : '') + lbl.name;
    row.append(cb, span);
    if (inhSet.has(lbl.id)) {{
      const note = document.createElement('span');
      note.className = 'lb-lbl-pop-inh';
      note.textContent = 'from folder';
      row.append(note);
    }}
    lbLblPopOpts.append(row);
  }}
}}

function toggleLbLabelPop() {{
  if (!lbLblPop || !labelMgr) return;
  if (!lbLblPop.hidden) {{ closeLbLabelPop(); return; }}
  const item = (lbIdx >= 0 && lbIdx < lbItems.length) ? lbItems[lbIdx] : null;
  if (!item) return;
  lbLabelMenuOpen = true;
  showLbChrome(false);
  if (lbLblPopSt) lbLblPopSt.textContent = labelMgr.isWritable() ? '' : 'Read-only volume';
  if (lbLblPopInput) lbLblPopInput.value = '';
  renderLbLabelPop();
  lbLblPop.hidden = false;
  labelMgr.refreshFromServer().then(() => {{ if (!lbLblPop.hidden) renderLbLabelPop(); }}).catch(() => {{}});
}}

function syncLbLabelsUi() {{
  if (!labelMgr) return;
  const item = (lbIdx >= 0 && lbIdx < lbItems.length) ? lbItems[lbIdx] : null;
  if (!item) {{
    if (lbPills) lbPills.replaceChildren();
    return;
  }}
  if (lbFav) {{
    const fav = labelMgr.isFavorited(item.relpath);
    const dirFav = labelMgr.isDirectlyFavorited(item.relpath);
    lbFav.setAttribute('aria-pressed', String(fav));
    lbFav.innerHTML = fav ? SVG_STAR_ON : SVG_STAR_OFF;
    lbFav.title = dirFav ? 'Remove from Favorites (S)' : (fav ? 'Favorited via parent folder · click to favorite directly (S)' : 'Add to Favorites (S)');
  }}
  if (lbPills) {{
    const {{direct, inherited, fsDirect, fsInherited}} = labelMgr.effectiveForPath(item.relpath);
    lbPills.replaceChildren();
    const canEdit = labelMgr.isWritable();
    for (const lid of direct) {{
      const lbl = labelMgr.getLabelById(lid);
      if (!lbl) continue;
      const wrap = document.createElement('span');
      wrap.className = 'lb-pill';
      wrap.style.display = 'inline-flex';
      wrap.style.alignItems = 'center';
      wrap.style.gap = '.25rem';
      const nameBtn = document.createElement('button');
      nameBtn.type = 'button';
      nameBtn.style.cssText = 'background:none;border:0;color:inherit;font:inherit;padding:0;cursor:pointer';
      nameBtn.textContent = (lid === labelMgr.FAVORITES_ID ? '★ ' : '') + lbl.name;
      nameBtn.title = 'Edit labels (L)';
      nameBtn.addEventListener('click', (e) => {{ e.stopPropagation(); toggleLbLabelPop(); }});
      wrap.append(nameBtn);
      if (canEdit) {{
        const xBtn = document.createElement('button');
        xBtn.type = 'button';
        xBtn.style.cssText = 'background:none;border:0;color:inherit;font:600 .85rem/1 system-ui;padding:0 .12rem;cursor:pointer;opacity:.8';
        xBtn.textContent = '×';
        xBtn.title = 'Remove ' + lbl.name;
        xBtn.addEventListener('click', (e) => {{
          e.stopPropagation();
          labelMgr.toggleItem(item.relpath, lid, false).catch(() => {{}});
        }});
        wrap.append(xBtn);
      }}
      lbPills.append(wrap);
    }}
    for (const lid of inherited) {{
      const lbl = labelMgr.getLabelById(lid);
      if (!lbl) continue;
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'lb-pill inherited';
      b.textContent = (lid === labelMgr.FAVORITES_ID ? '★ ' : '') + lbl.name;
      b.title = 'Inherited from parent folder · click to edit labels (L)';
      b.addEventListener('click', (e) => {{ e.stopPropagation(); toggleLbLabelPop(); }});
      lbPills.append(b);
    }}
    for (const ft of fsDirect) {{
      const b = document.createElement('span');
      b.className = 'lb-pill';
      b.title = 'macOS Finder tag: ' + ft.name;
      b.innerHTML = '<span class="fs-dot c-' + (ft.color || 0) + '"></span>' + escHtml(ft.name);
      lbPills.append(b);
    }}
    for (const ft of fsInherited) {{
      const b = document.createElement('span');
      b.className = 'lb-pill inherited';
      b.title = 'macOS Finder tag (inherited from folder): ' + ft.name;
      b.innerHTML = '<span class="fs-dot c-' + (ft.color || 0) + '"></span>' + escHtml(ft.name);
      lbPills.append(b);
    }}
  }}
  if (lbLblPop && !lbLblPop.hidden) renderLbLabelPop();
}}

async function toggleCurrentLbFav() {{
  if (!labelMgr) return;
  const item = (lbIdx >= 0 && lbIdx < lbItems.length) ? lbItems[lbIdx] : null;
  if (!item) return;
  const want = !labelMgr.isDirectlyFavorited(item.relpath);
  try {{
    await labelMgr.toggleItem(item.relpath, labelMgr.FAVORITES_ID, want);
    showLbToast(want ? '★ Added to Favorites' : 'Removed from Favorites');
  }} catch (err) {{
    showLbToast(err.message || 'Could not update Favorites');
  }}
}}

function hideLbChrome() {{
  clearTimeout(chromeTimer);
  chromeTimer = null;
  if (!lb.hidden && !isVideoActive() && !lbLabelMenuOpen) lb.classList.add('chrome-hidden');
}}
function showLbChrome(autoHide = true) {{
  lb.classList.remove('chrome-hidden');
  clearTimeout(chromeTimer);
  chromeTimer = null;
  if (autoHide && !lb.hidden && !overBar && !slideMenuOpen && !lbLabelMenuOpen && !isVideoActive()) {{
    chromeTimer = setTimeout(() => {{
      if (!lb.hidden && !overBar && !slideMenuOpen && !lbLabelMenuOpen && !isVideoActive()) lb.classList.add('chrome-hidden');
    }}, lbMode === 'slideshow' ? 3500 : 4500);
  }}
}}
lbBar.addEventListener('pointerenter', (e) => {{
  if (e.pointerType !== 'mouse') return;
  overBar = true;
  showLbChrome(false);
}});
lbBar.addEventListener('pointerleave', (e) => {{
  if (e.pointerType !== 'mouse') return;
  overBar = false;
  showLbChrome(true);
}});
let lastMouseMoveX = -1, lastMouseMoveY = -1;
let ignoreMouseWakeUntil = 0;
lb.addEventListener('pointermove', (e) => {{
  if (e.pointerType !== 'mouse' || lb.hidden) return;
  if (Date.now() < ignoreMouseWakeUntil) {{
    lastMouseMoveX = e.clientX;
    lastMouseMoveY = e.clientY;
    return;
  }}
  if (lastMouseMoveX >= 0 && Math.hypot(e.clientX - lastMouseMoveX, e.clientY - lastMouseMoveY) < 6) return;
  lastMouseMoveX = e.clientX;
  lastMouseMoveY = e.clientY;
  showLbChrome(true);
}});

let slideEnteredFs = false;
let lbReturnScrollY = null;
let pendingScrollRestore = null;
function getFsEl() {{
  return document.fullscreenElement || document.webkitFullscreenElement || null;
}}
function canFullscreen() {{
  return Boolean(lb.requestFullscreen || lb.webkitRequestFullscreen);
}}
function syncLbViewport() {{
  if (lb.hidden) return;
  const vv = window.visualViewport;
  if (vv && !getFsEl()) {{
    lb.style.top = Math.round(vv.offsetTop) + 'px';
    lb.style.left = Math.round(vv.offsetLeft) + 'px';
    lb.style.width = Math.round(vv.width) + 'px';
    lb.style.height = Math.round(vv.height) + 'px';
  }} else {{
    lb.style.top = '';
    lb.style.left = '';
    lb.style.width = '';
    lb.style.height = '';
  }}
}}
function restoreGalleryScroll(target) {{
  if (!target) return;
  const targetPath = target.path || '';
  const fallbackY = target.y;
  const apply = () => {{
    if (targetPath) {{
      const activeIdx = activeItems.findIndex((it) => it.path === targetPath);
      while (activeIdx >= rendered && rendered < activeItems.length) appendBatch();
      const container = viewMode === 'grid' ? gridEl : rowsBody;
      const sel = viewMode === 'grid' ? 'a.card[data-item-path]' : 'tr[data-item-path]';
      let match = null;
      for (const el of container.querySelectorAll(sel)) {{
        if (el.dataset.itemPath === targetPath) {{ match = el; break; }}
      }}
      if (match) {{
        match.scrollIntoView({{block: 'center', behavior: 'instant'}});
        return;
      }}
    }}
    if (fallbackY !== null && fallbackY !== undefined) {{
      window.scrollTo({{top: fallbackY, behavior: 'instant'}});
    }}
  }};
  apply();
  requestAnimationFrame(apply);
  setTimeout(apply, 120);
  setTimeout(apply, 350);
}}
function syncFsBtn() {{
  if (lbFs) {{
    lbFs.hidden = !canFullscreen();
    const active = getFsEl() === lb;
    lbFs.setAttribute('aria-pressed', String(active));
    lbFs.title = active ? 'Exit fullscreen (F)' : 'Fullscreen (F · hide browser tabs & address bar)';
  }}
  if (!getFsEl()) {{
    if (!lb.hidden && slideEnteredFs) {{
      slideEnteredFs = false;
      if (lbMode === 'slideshow') {{
        stopSlideTimer();
        lbMode = 'browse';
        syncModeUi();
      }}
      showLbChrome(true);
    }}
    if (!lb.hidden) {{
      syncLbViewport();
      setTimeout(syncLbViewport, 100);
      setTimeout(syncLbViewport, 350);
    }} else if (pendingScrollRestore !== null) {{
      const t = pendingScrollRestore;
      pendingScrollRestore = null;
      restoreGalleryScroll(t);
    }}
  }} else if (!lb.hidden) {{
    syncLbViewport();
  }}
}}
function enterLbFullscreen() {{
  if (getFsEl() === lb) return false;
  try {{
    const fn = lb.requestFullscreen || lb.webkitRequestFullscreen;
    if (!fn) return false;
    const res = fn.call(lb, {{navigationUI: 'hide'}});
    if (res && typeof res.catch === 'function') res.catch(() => {{}});
    return true;
  }} catch {{
    return false;
  }}
}}
function exitLbFullscreen() {{
  slideEnteredFs = false;
  if (!getFsEl()) return;
  try {{
    const fn = document.exitFullscreen || document.webkitExitFullscreen;
    if (fn) {{
      const res = fn.call(document);
      if (res && typeof res.catch === 'function') res.catch(() => {{}});
    }}
  }} catch {{}}
}}
document.addEventListener('fullscreenchange', syncFsBtn);
document.addEventListener('webkitfullscreenchange', syncFsBtn);
if (window.visualViewport) {{
  window.visualViewport.addEventListener('resize', syncLbViewport);
  window.visualViewport.addEventListener('scroll', syncLbViewport);
}}
syncFsBtn();

let slideWakeLock = null;
function acquireSlideWakeLock() {{
  try {{
    if (navigator.wakeLock && typeof navigator.wakeLock.request === 'function' && !slideWakeLock) {{
      navigator.wakeLock.request('screen').then((s) => {{
        slideWakeLock = s;
        s.addEventListener('release', () => {{ slideWakeLock = null; }});
      }}).catch(() => {{}});
    }}
  }} catch {{}}
}}
function releaseSlideWakeLock() {{
  try {{
    if (slideWakeLock) {{ slideWakeLock.release().catch(() => {{}}); slideWakeLock = null; }}
  }} catch {{}}
}}
function stopSlideTimer() {{
  slideGen++;
  if (slideTimer) {{ clearTimeout(slideTimer); slideTimer = null; }}
  releaseSlideWakeLock();
}}
function startSlideTimer() {{
  const gen = ++slideGen;
  if (slideTimer) {{ clearTimeout(slideTimer); slideTimer = null; }}
  acquireSlideWakeLock();
  const scheduleNext = () => {{
    if (gen !== slideGen || lb.hidden || !lbItems.length || lbMode !== 'slideshow') return;
    slideTimer = setTimeout(() => {{
      slideTimer = null;
      if (gen !== slideGen || lb.hidden || !lbItems.length || lbMode !== 'slideshow') {{
        if (lbMode !== 'slideshow' || lb.hidden) stopSlideTimer();
        return;
      }}
      const n = lbItems.length;
      let nextCand = -1;
      for (let step = 1; step < n; step++) {{
        const cand = (lbIdx + step) % n;
        if (lbItems[cand].kind === 'image') {{
          nextCand = cand;
          break;
        }}
      }}
      if (nextCand < 0) {{
        stopSlideTimer();
        lbMode = 'browse';
        syncModeUi();
        showLbToast('Only 1 image in current filter');
        return;
      }}
      const nextItem = lbItems[nextCand];
      if (lbFx && nextItem && nextItem.kind === 'image') {{
        const nextUrl = nextItem.view || nextItem.raw;
        preloadImage(nextUrl).then((preImg) => {{
          if (gen !== slideGen || lb.hidden || lbMode !== 'slideshow') return;
          lbFx.crossfade(lbImgCur, () => showLb(nextCand, true, true, preImg));
          if (gen === slideGen && lbMode === 'slideshow' && !lb.hidden) scheduleNext();
        }}).catch(() => {{
          if (gen !== slideGen || lb.hidden || lbMode !== 'slideshow') return;
          showLb(nextCand, true);
          if (gen === slideGen && lbMode === 'slideshow' && !lb.hidden) scheduleNext();
        }});
      }} else {{
        showLb(nextCand, true);
        if (gen === slideGen && lbMode === 'slideshow' && !lb.hidden) scheduleNext();
      }}
    }}, slideSec * 1000);
  }};
  scheduleNext();
  syncModeUi();
}}
function stepSlideSpeed(faster) {{
  const curIdx = SLIDE_STEPS.indexOf(slideSec);
  const idx = curIdx >= 0 ? curIdx : SLIDE_STEPS.indexOf(4);
  const nextIdx = faster ? Math.max(0, idx - 1) : Math.min(SLIDE_STEPS.length - 1, idx + 1);
  setSlideSec(SLIDE_STEPS[nextIdx], true);
}}

// Reusable Slideshow FX (3-state Ken Burns Off/KB/KB+ & auto cross-fade)
const lbKb = document.getElementById('lb-kb');
const lbFx = typeof window.createSlideshowFX === 'function'
  ? window.createSlideshowFX({{
      frameEl: lbStage,
      storageKey: LS_PREFIX + 'kenBurns.v1',
      xfadeClass: 'lb-xfade',
      xfadeBg: '#0b0a09',
      xfadeMs: 420,
      getDurationSec: () => slideSec,
      isSlideshowActive: () => lbMode === 'slideshow',
      isZoomed: () => zoomScale > 1.001,
      getActiveImg: () => lbImgCur,
      onToast: (msg) => showLbToast(msg),
    }})
  : null;
if (lbFx && lbKb) {{
  lbFx.syncButton(lbKb);
  lbKb.addEventListener('click', (e) => {{
    e.stopPropagation();
    lbFx.cycleMode(lbKb);
    lbKb.blur();
  }});
}}

function isIosOrIpadOs() {{
  return /iPad|iPhone|iPod/.test(navigator.userAgent)
    || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)
    || window.matchMedia('(pointer: coarse)').matches;
}}

function toggleSlide() {{
  if (lbMode === 'slideshow') {{
    stopSlideTimer();
    if (lbFx) lbFx.clearKenBurns(lbImgCur);
    lbMode = 'browse';
    syncModeUi();
    if (slideEnteredFs && !isIosOrIpadOs()) exitLbFullscreen();
    showLbChrome(true);
    showLbToast('Slideshow paused');
    return;
  }}
  if (!isImageActive()) return;
  const imgCount = lbItems.filter((it) => it.kind === 'image').length;
  if (imgCount < 2) {{
    showLbToast('Only 1 image in current filter');
    return;
  }}
  overBar = false;
  slideMenuOpen = false;
  closeLbLabelPop();
  resetZoomState(false);
  lbMode = 'slideshow';
  if (isIosOrIpadOs()) {{
    enterLbFullscreen();
  }}
  startSlideTimer();
  if (lbFx) lbFx.startKenBurns(lbImgCur);
  hideLbChrome();
  showLbToast('Slideshow · ' + slideSec + 's' + (lbFx ? lbFx.labelSuffix() : ''));
}}

function resetVideo() {{
  lbVid.pause();
  lbVid.removeAttribute('src');
  lbVid.load();
  lbVid.hidden = true;
}}

const predecodedMap = new Map();
function evictPredecoded(key) {{
  const entry = predecodedMap.get(key);
  predecodedMap.delete(key);
  if (entry && entry.img) {{
    try {{ entry.img.src = ''; }} catch {{}}
  }}
}}
function preloadImage(url) {{
  if (!url) return Promise.resolve(null);
  if (predecodedMap.has(url)) return predecodedMap.get(url).p;
  const img = new Image();
  const p = new Promise((resolve, reject) => {{
    img.onload = () => {{
      if (typeof img.decode === 'function') img.decode().catch(() => {{}}).then(() => resolve(img));
      else resolve(img);
    }};
    img.onerror = reject;
    img.src = url;
  }});
  predecodedMap.set(url, {{p, img}});
  const maxCached = isIosOrIpadOs() ? 2 : 10;
  while (predecodedMap.size > maxCached) {{
    const firstKey = predecodedMap.keys().next().value;
    evictPredecoded(firstKey);
  }}
  return p;
}}

function setTrackPosition(pct, dxPx = 0, animate = false) {{
  lbTrack.classList.toggle('anim', animate);
  lbTrack.style.transform = dxPx
    ? 'translate3d(calc(' + pct + '% + ' + dxPx.toFixed(1) + 'px),0,0)'
    : 'translate3d(' + pct + '%,0,0)';
}}

function finishPendingSlideAnim() {{
  if (slideAnimTimer) {{ clearTimeout(slideAnimTimer); slideAnimTimer = null; }}
  if (slideAnimFinish) {{
    const fn = slideAnimFinish;
    slideAnimFinish = null;
    fn();
  }}
}}

function wrapLbIdx(i) {{
  const n = lbItems.length;
  return n ? (((i % n) + n) % n) : 0;
}}

function syncNeighborSlots() {{
  const n = lbItems.length;
  const lowMemIos = isIosOrIpadOs();
  const setSlot = (imgEl, idx) => {{
    const it = n >= 2 ? lbItems[wrapLbIdx(idx)] : null;
    if (it && it.kind === 'image') {{
      const u = it.view || it.raw;
      if (imgEl.getAttribute('src') !== u) imgEl.src = u;
      imgEl.hidden = false;
      preloadImage(u).catch(() => {{}});
    }} else {{
      imgEl.hidden = true;
      imgEl.removeAttribute('src');
    }}
  }};
  if (lowMemIos && lbMode === 'slideshow') {{
    // Free previous slide GPU texture during iOS slideshow to prevent WebKit Jetsam OOM
    lbImgPrev.hidden = true;
    lbImgPrev.removeAttribute('src');
    setSlot(lbImgNext, lbIdx + 1);
    return;
  }}
  setSlot(lbImgPrev, lbIdx - 1);
  setSlot(lbImgNext, lbIdx + 1);
  if (!lowMemIos && n >= 3) {{
    for (const extra of [wrapLbIdx(lbIdx - 2), wrapLbIdx(lbIdx + 2)]) {{
      if (lbItems[extra] && lbItems[extra].kind === 'image') {{
        preloadImage(lbItems[extra].view || lbItems[extra].raw).catch(() => {{}});
      }}
    }}
  }}
}}

function rotateTrackSlots(dir) {{
  const slots = lbTrack.children;
  if (slots.length !== 3) return;
  if (dir > 0) lbTrack.appendChild(slots[0]);
  else lbTrack.insertBefore(slots[2], slots[0]);
  lbImgPrev = lbTrack.children[0].firstElementChild;
  lbImgCur = lbTrack.children[1].firstElementChild;
  lbImgNext = lbTrack.children[2].firstElementChild;
}}

function slideTrackTo(dir) {{
  finishPendingSlideAnim();
  if (lbItems.length < 2) {{
    setTrackPosition(-33.333333, 0, true);
    return;
  }}
  const targetIdx = wrapLbIdx(lbIdx + dir);
  const targetItem = lbItems[targetIdx];
  if (targetItem.kind !== 'image') {{
    setTrackPosition(-33.333333, 0, false);
    showLb(targetIdx, false);
    return;
  }}
  if (lbMode === 'slideshow') startSlideTimer();
  const destPct = dir > 0 ? -66.666667 : 0;
  setTrackPosition(destPct, 0, true);
  let done = false;
  const finalize = () => {{
    if (done) return;
    done = true;
    lbTrack.removeEventListener('transitionend', onEnd);
    if (slideAnimTimer) {{ clearTimeout(slideAnimTimer); slideAnimTimer = null; }}
    slideAnimFinish = null;
    rotateTrackSlots(dir);
    setTrackPosition(-33.333333, 0, false);
    showLb(targetIdx, false, true);
  }};
  const onEnd = (ev) => {{
    if (ev.target === lbTrack && ev.propertyName === 'transform') finalize();
  }};
  slideAnimFinish = finalize;
  lbTrack.addEventListener('transitionend', onEnd);
  slideAnimTimer = setTimeout(finalize, 380);
}}

async function showLb(idx, fromSlide = false, instantFromTrack = false, preloadedImg = null) {{
  if (!lbItems.length) return;
  if (!fromSlide && lbMode === 'slideshow') startSlideTimer();
  lbIdx = Math.max(0, Math.min(idx, lbItems.length - 1));
  const seq = ++lbLoadSeq;
  const item = lbItems[lbIdx];
  resetVideo();
  lbMsg.hidden = true;
  if (lbMode === 'zoom') {{
    lbMode = 'browse';
  }}
  zoomScale = 1;
  panX = 0;
  panY = 0;

  lbTitle.textContent = item.title;
  lbCount.textContent = (lbIdx + 1) + ' / ' + lbItems.length;
  syncLbLabelsUi();
  if (lbRaw) lbRaw.href = item.raw;
  if (lbDl) {{
    lbDl.href = item.raw + '?download=1';
    lbDl.dataset.filename = (item.title || '').split('/').pop() || '';
  }}
  if (!lb.hidden) syncLbUrl(item, false);
  lbPrev.disabled = lbItems.length < 2;
  lbNext.disabled = lbItems.length < 2;
  lbZout.hidden = item.kind !== 'image';
  lbZoom.hidden = false;
  lbZin.hidden = item.kind !== 'image';
  if (lbSlideGrp) lbSlideGrp.hidden = item.kind !== 'image';
  if (lbKb) lbKb.hidden = item.kind !== 'image';

  if (item.kind === 'image') {{
    const wasVideo = lb.classList.contains('video-active');
    lb.classList.remove('video-active');
    if (wasVideo) {{
      if (isIosOrIpadOs()) hideLbChrome();
      else showLbChrome(true);
    }}
    const targetUrl = item.view || item.raw;
    lbTrack.hidden = false;
    const commitImage = (loadedImg) => {{
      if (seq !== lbLoadSeq || lb.hidden) return;
      lbImgCur.classList.remove('anim');
      if (lbImgCur.getAttribute('src') !== targetUrl) lbImgCur.src = targetUrl;
      lbImgCur.hidden = false;
      lbMsg.hidden = true;
      setTrackPosition(-33.333333, 0, false);
      syncModeUi();
      syncNeighborSlots();
      if (lbMode === 'slideshow' && lbFx && lbFx.isActive()) {{
        lbFx.startKenBurns(lbImgCur, loadedImg || preloadedImg);
      }} else {{
        lbImgCur.style.transition = '';
        lbImgCur.style.transformOrigin = '';
        lbImgCur.style.transform = '';
      }}
    }};
    if (instantFromTrack || (lbImgCur.getAttribute('src') === targetUrl && lbImgCur.complete && lbImgCur.naturalWidth > 0)) {{
      commitImage(preloadedImg);
      return;
    }}
    const hasCurrent = !lbImgCur.hidden && Boolean(lbImgCur.getAttribute('src')) && lbImgCur.naturalWidth > 0;
    if (!hasCurrent) lbImgCur.hidden = true;
    preloadImage(targetUrl).then((loadedImg) => commitImage(loadedImg)).catch(() => {{
      if (seq !== lbLoadSeq || lb.hidden) return;
      lbImgCur.hidden = true;
      lbMsg.textContent = 'Could not render image — try Raw or Download above.';
      lbMsg.hidden = false;
      showLbChrome(false);
    }});
  }} else if (item.kind === 'video') {{
    lbImgCur.classList.remove('anim');
    lbImgCur.style.transition = '';
    lbImgCur.style.transformOrigin = '';
    lbImgCur.style.transform = '';
    lb.classList.add('video-active');
    lbTrack.hidden = true;
    stopSlideTimer();
    lbMode = 'browse';
    lbVid.src = item.raw;
    lbVid.hidden = false;
    syncModeUi();
    showLbChrome(false);
    if (VIDEO_AUTOPLAY) lbVid.play().catch(() => {{}});
  }} else if (item.kind === 'legacy-video') {{
    lbImgCur.classList.remove('anim');
    lbImgCur.style.transition = '';
    lbImgCur.style.transformOrigin = '';
    lbImgCur.style.transform = '';
    lb.classList.add('video-active');
    lbTrack.hidden = true;
    stopSlideTimer();
    lbMode = 'browse';
    syncModeUi();
    lbMsg.textContent = 'Preparing H.264 stream (first play transcodes on the fly)…';
    lbMsg.hidden = false;
    showLbChrome(false);
    try {{
      const resp = await fetch(PREFIX + '_api/prepare?p=' + encodeURIComponent(item.relpath), {{cache: 'no-store'}});
      const data = await resp.json().catch(() => ({{}}));
      if (seq !== lbLoadSeq || lb.hidden) return;
      if (!resp.ok || !data.stream) throw new Error(data.error || 'Transcode failed.');
      lbMsg.hidden = true;
      lbVid.src = data.stream;
      lbVid.hidden = false;
      syncModeUi();
      showLbChrome(false);
      if (VIDEO_AUTOPLAY) lbVid.play().catch(() => {{}});
    }} catch (err) {{
      if (seq !== lbLoadSeq || lb.hidden) return;
      lbMsg.textContent = 'Could not play in browser: ' + err.message + ' — use Download above.';
      showLbChrome(false);
    }}
  }}
}}

function openLb(rawHref, opts = {{}}) {{
  lbItemsOrdered = (opts && Array.isArray(opts.customItems)) ? opts.customItems.slice() : collectVisibleMedia();
  const orderedIdx = lbItemsOrdered.findIndex((x) => x.raw === rawHref);
  if (orderedIdx < 0) return;
  lbItems = lbShuffleOn ? buildShuffledItems(lbItemsOrdered, rawHref) : lbItemsOrdered.slice();
  const idx = lbShuffleOn ? 0 : orderedIdx;
  lbReturnScrollY = window.scrollY;
  pendingScrollRestore = null;
  lbMode = 'browse';
  vidFill = false;
  lb.hidden = false;
  syncLbViewport();
  if (opts.fromUrl) {{
    lbPushedHistory = false;
  }} else {{
    syncLbUrl(lbItems[idx], true);
  }}
  showLb(idx);
  if (opts && opts.autoSlide && lbMode !== 'slide') {{
    toggleSlide();
  }} else if (isIosOrIpadOs() && lbItems[idx].kind === 'image') {{
    if (!opts.fromUrl) enterLbFullscreen();
    hideLbChrome();
  }} else {{
    showLbChrome(true);
    try {{ lbClose.focus({{preventScroll: true}}); }} catch {{ lbClose.focus(); }}
  }}
}}

function closeLb(fromPopState = false) {{
  finishPendingSlideAnim();
  clearTimeout(lbUrlTimer);
  lbUrlTimer = null;
  const lastItem = (lbIdx >= 0 && lbIdx < lbItems.length) ? lbItems[lbIdx] : null;
  const scrollTarget = {{path: lastItem ? lastItem.relpath : '', y: lbReturnScrollY}};
  const wasFs = Boolean(getFsEl());
  const shouldPopHistory = !fromPopState && lbPushedHistory;
  lbPushedHistory = false;
  clearTimeout(chromeTimer);
  chromeTimer = null;
  overBar = false;
  slideMenuOpen = false;
  closeLbLabelPop();
  stopSlideTimer();
  lbMode = 'browse';
  zoomScale = 1;
  panX = 0;
  panY = 0;
  lb.classList.remove('chrome-hidden', 'slideshow-active', 'video-active');
  lb.hidden = true;
  if (lastItem && lastItem.relpath) selectRowByPath(lastItem.relpath, false);
  lb.style.top = '';
  lb.style.left = '';
  lb.style.width = '';
  lb.style.height = '';
  if (wasFs) pendingScrollRestore = scrollTarget;
  exitLbFullscreen();
  resetVideo();
  lbTrack.hidden = true;
  for (const im of [lbImgPrev, lbImgCur, lbImgNext]) {{
    im.removeAttribute('src');
    im.style.transform = '';
    im.hidden = true;
  }}
  syncModeUi();
  if (shouldPopHistory) {{
    try {{ history.back(); }} catch {{}}
  }} else if (!fromPopState) {{
    try {{ history.replaceState(null, '', buildCleanFolderUrl()); }} catch {{}}
  }}
  restoreGalleryScroll(scrollTarget);
  setTimeout(saveGalleryScroll, 400);
}}

window.addEventListener('popstate', () => {{
  const v = new URLSearchParams(location.search).get('view');
  if (!v) {{
    if (!lb.hidden) closeLb(true);
  }} else if (lb.hidden) {{
    const match = findMediaByViewParam(v);
    if (match) openLb(itemRawHref(match), {{fromUrl: true}});
  }}
}});

if (lbShare) {{
  lbShare.addEventListener('click', async (e) => {{
    e.stopPropagation();
    const item = (lbIdx >= 0 && lbIdx < lbItems.length) ? lbItems[lbIdx] : null;
    if (!item) return;
    const shareUrl = buildViewUrl(item);
    if (typeof navigator.share === 'function') {{
      try {{
        await navigator.share({{title: item.title, url: shareUrl}});
        return;
      }} catch (err) {{
        if (err && err.name === 'AbortError') return;
      }}
    }}
    try {{
      await navigator.clipboard.writeText(shareUrl);
      showLbToast('MediaServe link copied');
    }} catch {{
      showLbToast('Copy URL from address bar');
    }}
  }});
}}

refreshList().then(() => {{
  if (initialRestoreDone) return;
  initialRestoreDone = true;
  if (INITIAL_VIEW_PARAM) {{
    const match = findMediaByViewParam(INITIAL_VIEW_PARAM);
    if (match) {{
      openLb(itemRawHref(match), {{fromUrl: true}});
      return;
    }}
  }}
  try {{
    const saved = JSON.parse(localStorage.getItem(SCROLL_STORAGE_KEY) || 'null');
    if (saved) {{
      if (saved.selectedPath) selectedPath = saved.selectedPath;
      if (saved.path || saved.y > 0) restoreGalleryScroll(saved);
      if (selectedPath) selectRowByPath(selectedPath, false);
    }}
  }} catch {{}}
}});

const _isStandalonePwa = window.navigator.standalone === true || window.matchMedia('(display-mode: standalone)').matches;
document.addEventListener('click', (event) => {{
  if (Date.now() < suppressSwipeClickUntil) {{
    event.preventDefault();
    return;
  }}
  if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const a = event.target instanceof Element ? event.target.closest('a[href]') : null;
  if (!a) return;
  if (a.dataset.media) {{
    event.preventDefault();
    const tr = a.closest('tr[data-item-path]');
    if (tr) {{
      selectRowByPath(tr.dataset.itemPath, false);
      // On desktop (fine pointer) in List view, single-click selects; double-click or Enter opens.
      if (viewMode === 'list' && !window.matchMedia('(pointer:coarse)').matches) return;
    }}
    openLb(a.dataset.raw);
    return;
  }}
  if (_isStandalonePwa && a.target !== '_blank' && !a.hasAttribute('download') && !a.classList.contains('dl')) {{
    const u = new URL(a.href, location.href);
    if (u.origin === location.origin && !u.searchParams.has('download')) {{
      event.preventDefault();
      navigateInApp(u.href);
    }}
  }}
}});

lbPrev.addEventListener('click', (e) => {{ e.stopPropagation(); if (lbItems.length >= 2) {{ if (isImageActive()) slideTrackTo(-1); else showLb(wrapLbIdx(lbIdx - 1)); }} }});
lbNext.addEventListener('click', (e) => {{ e.stopPropagation(); if (lbItems.length >= 2) {{ if (isImageActive()) slideTrackTo(1); else showLb(wrapLbIdx(lbIdx + 1)); }} }});
lbZout.addEventListener('click', (e) => {{ e.stopPropagation(); stepZoom(-1); }});
lbZoom.addEventListener('click', (e) => {{
  e.stopPropagation();
  if (!lbVid.hidden) {{ vidFill = !vidFill; syncModeUi(); return; }}
  if (lbMode === 'zoom') resetZoomState(true);
  else zoomTo(2, null, null, true);
}});
lbZin.addEventListener('click', (e) => {{ e.stopPropagation(); stepZoom(1); }});
lbSlide.addEventListener('click', (e) => {{ e.stopPropagation(); toggleSlide(); }});
if (lbShuffle) lbShuffle.addEventListener('click', (e) => {{ e.stopPropagation(); toggleShuffle(); lbShuffle.blur(); }});
if (lbFav) lbFav.addEventListener('click', (e) => {{ e.stopPropagation(); toggleCurrentLbFav(); lbFav.blur(); }});
const lbBarHandle = document.getElementById('lb-bar-handle');
if (lbBarHandle) {{
  let bhY = 0;
  let bhDragged = false;
  lbBarHandle.addEventListener('pointerdown', (e) => {{ e.stopPropagation(); bhY = e.clientY; bhDragged = false; }});
  lbBarHandle.addEventListener('pointermove', (e) => {{
    if (bhY && e.clientY - bhY > 18) {{ bhDragged = true; bhY = 0; hideLbChrome(); }}
  }});
  lbBarHandle.addEventListener('click', (e) => {{ e.stopPropagation(); if (!bhDragged) hideLbChrome(); bhY = 0; }});
}}
if (lbLbl) lbLbl.addEventListener('click', (e) => {{ e.stopPropagation(); toggleLbLabelPop(); lbLbl.blur(); }});
if (lbLblPopClose) lbLblPopClose.addEventListener('click', (e) => {{ e.stopPropagation(); closeLbLabelPop(); }});
if (lbLblPop) {{
  lbLblPop.addEventListener('click', (e) => e.stopPropagation());
  lbLblPop.addEventListener('pointerdown', (e) => e.stopPropagation());
  lbLblPop.addEventListener('touchstart', (e) => e.stopPropagation());
}}
if (lbLblPopForm && lbLblPopInput) {{
  lbLblPopForm.addEventListener('submit', async (e) => {{
    e.preventDefault();
    e.stopPropagation();
    const name = lbLblPopInput.value.trim();
    const item = (lbIdx >= 0 && lbIdx < lbItems.length) ? lbItems[lbIdx] : null;
    if (!name || !item || !labelMgr || !labelMgr.isWritable()) return;
    if (lbLblPopSt) lbLblPopSt.textContent = 'Saving…';
    try {{
      await labelMgr.toggleItem(item.relpath, null, true, name);
      lbLblPopInput.value = '';
      if (lbLblPopSt) lbLblPopSt.textContent = 'Label added.';
    }} catch (err) {{
      if (lbLblPopSt) lbLblPopSt.textContent = err.message;
    }}
  }});
}}
if (lbFs) lbFs.addEventListener('click', (e) => {{
  e.stopPropagation();
  if (getFsEl() === lb) exitLbFullscreen();
  else {{ slideEnteredFs = false; enterLbFullscreen(); }}
}});
if (lbSlideSec) {{
  lbSlideSec.addEventListener('pointerdown', (e) => {{ e.stopPropagation(); slideMenuOpen = true; showLbChrome(false); }});
  lbSlideSec.addEventListener('click', (e) => {{ e.stopPropagation(); }});
  lbSlideSec.addEventListener('focus', () => {{ slideMenuOpen = true; showLbChrome(false); }});
  lbSlideSec.addEventListener('blur', () => {{
    slideMenuOpen = false;
    if (lbMode === 'slideshow') hideLbChrome();
    else showLbChrome(true);
  }});
  lbSlideSec.addEventListener('change', (e) => {{
    e.stopPropagation();
    slideMenuOpen = false;
    setSlideSec(Number(lbSlideSec.value), true);
    lbSlideSec.blur();
    if (lbMode === 'slideshow') hideLbChrome();
  }});
}}
function bindCloseBtn(btn) {{
  if (!btn) return;
  let touchClosed = false;
  btn.addEventListener('touchend', (e) => {{
    e.preventDefault();
    e.stopPropagation();
    touchClosed = true;
    closeLb();
    setTimeout(() => {{ touchClosed = false; }}, 400);
  }}, {{passive: false}});
  btn.addEventListener('click', (e) => {{
    e.stopPropagation();
    if (touchClosed) return;
    closeLb();
  }});
}}
bindCloseBtn(lbClose);
bindCloseBtn(lbCloseTop);

let wheelSwipeX = 0;
let wheelSwipeReset = null;
let wheelSwipeLocked = false;
let wheelLastDir = 0;
let wheelMinAbsDx = Infinity;
let wheelLastAdvanceTime = 0;
lbStage.addEventListener('wheel', (e) => {{
  if (!isImageActive() && !isVideoActive()) return;
  if (isVideoActive()) {{
    if (Math.abs(e.deltaX) > Math.abs(e.deltaY) && Math.abs(e.deltaX) > 0) {{
      e.preventDefault();
      const now = Date.now();
      clearTimeout(wheelSwipeReset);
      wheelSwipeReset = setTimeout(() => {{ wheelSwipeX = 0; wheelSwipeLocked = false; }}, 160);
      if (wheelSwipeLocked && (now - wheelLastAdvanceTime < 450)) return;
      wheelSwipeX += e.deltaX;
      if (Math.abs(wheelSwipeX) >= 55) {{
        const dir = wheelSwipeX > 0 ? 1 : -1;
        wheelSwipeX = 0;
        wheelSwipeLocked = true;
        wheelLastAdvanceTime = now;
        if (lbItems.length >= 2) showLb(wrapLbIdx(lbIdx + dir));
      }}
    }}
    return;
  }}
  e.preventDefault();
  if (e.ctrlKey) {{
    zoomTo(zoomScale * Math.exp(-e.deltaY * 0.01), e.clientX, e.clientY, false);
  }} else if (lbMode === 'zoom') {{
    if (Math.abs(e.deltaX) > 0 || e.shiftKey) {{
      panX -= e.deltaX;
      panY -= e.deltaY;
      clampPan();
      applyCurTransform(false);
    }} else if (e.deltaY !== 0) {{
      stepZoom(e.deltaY < 0 ? 1 : -1);
    }}
  }} else if (Math.abs(e.deltaX) > Math.abs(e.deltaY) && Math.abs(e.deltaX) > 0) {{
    const now = Date.now();
    const absDx = Math.abs(e.deltaX);
    const curDir = e.deltaX > 0 ? 1 : -1;
    clearTimeout(wheelSwipeReset);
    wheelSwipeReset = setTimeout(() => {{
      wheelSwipeX = 0;
      wheelSwipeLocked = false;
      wheelMinAbsDx = Infinity;
    }}, 130);
    if (wheelSwipeLocked) {{
      if (slideAnimFinish) {{
        if (absDx < wheelMinAbsDx) wheelMinAbsDx = absDx;
        return;
      }}
      const reversed = curDir !== wheelLastDir && absDx >= 10;
      const spiked = (now - wheelLastAdvanceTime >= 360) && (absDx > Math.max(22, wheelMinAbsDx * 1.8 + 14));
      if (reversed || spiked) {{
        wheelSwipeLocked = false;
        wheelSwipeX = 0;
        wheelMinAbsDx = Infinity;
      }} else {{
        if (absDx < wheelMinAbsDx) wheelMinAbsDx = absDx;
        return;
      }}
    }}
    wheelSwipeX += e.deltaX;
    if (Math.abs(wheelSwipeX) >= 50) {{
      const dir = wheelSwipeX > 0 ? 1 : -1;
      wheelSwipeX = 0;
      wheelSwipeLocked = true;
      wheelLastDir = dir;
      wheelMinAbsDx = absDx;
      wheelLastAdvanceTime = now;
      slideTrackTo(dir);
    }}
  }} else if (e.deltaY !== 0) {{
    stepZoom(e.deltaY < 0 ? 1 : -1);
  }}
}}, {{passive: false}});

document.addEventListener('keydown', (event) => {{
  if (lb.hidden) return;
  const onVideo = document.activeElement === lbVid;
  const onSelect = document.activeElement === lbSlideSec;
  const onLbInput = document.activeElement === lbLblPopInput;
  const hasMod = event.metaKey || event.ctrlKey || event.altKey;
  if (event.key === 'Escape') {{
    event.preventDefault();
    if (lbLblPop && !lbLblPop.hidden) closeLbLabelPop();
    else closeLb();
  }}
  else if (onSelect || onLbInput || hasMod) return;
  else if ((event.key === 's' || event.key === 'S') && !onVideo && labelMgr) {{ event.preventDefault(); toggleCurrentLbFav(); }}
  else if ((event.key === 'l' || event.key === 'L') && !onVideo && labelMgr) {{ event.preventDefault(); toggleLbLabelPop(); }}
  else if (event.key === 'ArrowLeft' && (!onVideo || event.shiftKey)) {{ event.preventDefault(); if (lbItems.length >= 2) {{ if (isImageActive()) slideTrackTo(-1); else showLb(wrapLbIdx(lbIdx - 1)); }} }}
  else if (event.key === 'ArrowRight' && (!onVideo || event.shiftKey)) {{ event.preventDefault(); if (lbItems.length >= 2) {{ if (isImageActive()) slideTrackTo(1); else showLb(wrapLbIdx(lbIdx + 1)); }} }}
  else if (event.key === 'ArrowUp' && !onVideo && isImageActive()) {{ event.preventDefault(); stepSlideSpeed(true); }}
  else if (event.key === 'ArrowDown' && !onVideo && isImageActive()) {{ event.preventDefault(); stepSlideSpeed(false); }}
  else if ((event.key === 'k' || event.key === 'K') && !onVideo && isImageActive() && lbFx) {{ event.preventDefault(); lbFx.cycleMode(lbKb); }}
  else if ((event.key === 'r' || event.key === 'R') && !onVideo) {{ event.preventDefault(); toggleShuffle(); }}
  else if ((event.key === 'f' || event.key === 'F') && canFullscreen()) {{
    event.preventDefault();
    if (getFsEl() === lb) exitLbFullscreen();
    else {{ slideEnteredFs = false; enterLbFullscreen(); }}
  }}
  else if ((event.key === 'z' || event.key === 'Z') && (isImageActive() || !lbVid.hidden)) {{
    event.preventDefault();
    if (!lbVid.hidden) {{ vidFill = !vidFill; syncModeUi(); }}
    else if (lbMode === 'zoom') resetZoomState(true);
    else zoomTo(2, null, null, true);
  }}
  else if ((event.key === '+' || event.key === '=') && isImageActive()) {{ event.preventDefault(); stepZoom(1); }}
  else if ((event.key === '-' || event.key === '_') && isImageActive()) {{ event.preventDefault(); stepZoom(-1); }}
  else if (event.key === '0' && isImageActive()) {{ event.preventDefault(); resetZoomState(true); }}
  else if (event.key === ' ' && !onVideo && isImageActive()) {{ event.preventDefault(); toggleSlide(); }}
}});

// Mouse / pen drag on desktop (touch handled exclusively by TouchEvents below)
let mouseDrag = null;
let lastMouseClickTime = 0, lastMouseClickX = 0, lastMouseClickY = 0;
lbStage.addEventListener('pointerdown', (e) => {{
  if (e.pointerType === 'touch' || e.button !== 0 || !isImageActive()) return;
  if (e.target instanceof Element && e.target.closest('button,video,select')) return;
  finishPendingSlideAnim();
  mouseDrag = {{
    id: e.pointerId,
    startX: e.clientX,
    startY: e.clientY,
    startTime: Date.now(),
    dx: 0,
    dy: 0,
    basePanX: panX,
    basePanY: panY,
    captured: false,
  }};
}});
lbStage.addEventListener('pointermove', (e) => {{
  if (e.pointerType === 'touch' || !mouseDrag || e.pointerId !== mouseDrag.id) return;
  const dx = e.clientX - mouseDrag.startX;
  const dy = e.clientY - mouseDrag.startY;
  mouseDrag.dx = dx;
  mouseDrag.dy = dy;
  if (!mouseDrag.captured && Math.hypot(dx, dy) >= 14) {{
    mouseDrag.captured = true;
    lbStage.classList.add('dragging');
    try {{ lbStage.setPointerCapture(e.pointerId); }} catch {{}}
  }}
  if (!mouseDrag.captured) return;
  if (lbMode === 'zoom') {{
    panX = mouseDrag.basePanX + dx;
    panY = mouseDrag.basePanY + dy;
    applyCurTransform(false);
  }} else {{
    const atEdge = lbItems.length < 2;
    setTrackPosition(-33.333333, atEdge ? dx * 0.25 : dx, false);
  }}
}});
function endMouseDrag(e) {{
  if (e.pointerType === 'touch' || !mouseDrag || e.pointerId !== mouseDrag.id) return;
  const md = mouseDrag;
  mouseDrag = null;
  lbStage.classList.remove('dragging');
  if (md.captured) {{
    try {{ lbStage.releasePointerCapture(e.pointerId); }} catch {{}}
  }}
  if (!md.captured) {{
    setTrackPosition(-33.333333, 0, false);
    if (e.type === 'pointerup') {{
      lastMouseMoveX = e.clientX;
      lastMouseMoveY = e.clientY;
      const now = Date.now();
      if (now - lastMouseClickTime < 450 && Math.hypot(e.clientX - lastMouseClickX, e.clientY - lastMouseClickY) < 40) {{
        lastMouseClickTime = 0;
        toggleSlide();
      }} else {{
        lastMouseClickTime = now;
        lastMouseClickX = e.clientX;
        lastMouseClickY = e.clientY;
        if (lbLblPop && !lbLblPop.hidden) closeLbLabelPop();
        else if (lb.classList.contains('chrome-hidden')) showLbChrome(true);
        else {{ ignoreMouseWakeUntil = now + 250; hideLbChrome(); }}
      }}
    }}
    return;
  }}
  if (lbMode === 'zoom') {{
    clampPan();
    applyCurTransform(true);
    return;
  }}
  const dt = Math.max(1, Date.now() - md.startTime);
  const vel = Math.abs(md.dx) / dt;
  const stageW = lbStage.clientWidth || window.innerWidth;
  if (Math.abs(md.dx) >= stageW * 0.16 || (Math.abs(md.dx) >= 28 && vel > 0.3)) {{
    slideTrackTo(md.dx < 0 ? 1 : -1);
  }} else {{
    setTrackPosition(-33.333333, 0, true);
  }}
}}
lbStage.addEventListener('pointerup', endMouseDrag);
lbStage.addEventListener('pointercancel', endMouseDrag);

// Dedicated TouchEvents + GestureEvents for iPadOS / iOS (3-mode + 3-slide track + pure GPU zoom)
for (const evName of ['gesturestart', 'gesturechange', 'gestureend']) {{
  lb.addEventListener(evName, (e) => {{
    if (isImageActive()) e.preventDefault();
  }}, {{passive: false}});
}}

let pinch = null;
let touchDrag = null;
let videoSwipe = null;
let lastTapTime = 0, lastTapX = 0, lastTapY = 0;

function beginTouchPinch(touches) {{
  if (touches.length < 2 || !isImageActive()) return;
  finishPendingSlideAnim();
  setTrackPosition(-33.333333, 0, false);
  touchDrag = null;
  if (lbMode === 'slideshow') stopSlideTimer();
  const t0 = touches[0], t1 = touches[1];
  const rect = lbStage.getBoundingClientRect();
  const cx = rect.left + rect.width / 2;
  const cy = rect.top + rect.height / 2;
  const midX = (t0.clientX + t1.clientX) / 2;
  const midY = (t0.clientY + t1.clientY) / 2;
  const startScale = zoomScale;
  pinch = {{
    startDist: Math.max(10, Math.hypot(t1.clientX - t0.clientX, t1.clientY - t0.clientY)),
    startScale,
    cx,
    cy,
    ux: (midX - cx - panX) / startScale,
    uy: (midY - cy - panY) / startScale,
  }};
  lbImgCur.classList.remove('anim');
}}

lbStage.addEventListener('touchstart', (e) => {{
  if (isVideoActive()) {{
    if (e.touches.length !== 1) {{ videoSwipe = null; return; }}
    if (e.target instanceof Element && e.target.closest('button,select')) return;
    const t = e.touches[0];
    const onVideoEl = e.target === lbVid;
    if (onVideoEl) {{
      const vr = lbVid.getBoundingClientRect();
      // Leave bottom 76px of video completely free for native scrubber/controls
      if (t.clientY >= vr.bottom - 76) return;
    }}
    videoSwipe = {{
      startX: t.clientX,
      startY: t.clientY,
      startTime: Date.now(),
      dx: 0,
      dy: 0,
      onSurround: !onVideoEl,
    }};
    return;
  }}
  if (!isImageActive()) return;
  if (e.target instanceof Element && e.target.closest('button,video,select')) return;
  e.preventDefault();
  if (e.touches.length >= 2) {{
    beginTouchPinch(e.touches);
    return;
  }}
  if (e.touches.length === 1) {{
    finishPendingSlideAnim();
    const t = e.touches[0];
    touchDrag = {{
      startX: t.clientX,
      startY: t.clientY,
      startTime: Date.now(),
      dx: 0,
      dy: 0,
      basePanX: panX,
      basePanY: panY,
      moved: false,
    }};
    lbImgCur.classList.remove('anim');
  }}
}}, {{passive: false}});

lbStage.addEventListener('touchmove', (e) => {{
  if (videoSwipe) {{
    if (e.touches.length !== 1) {{ videoSwipe = null; return; }}
    const t = e.touches[0];
    videoSwipe.dx = t.clientX - videoSwipe.startX;
    videoSwipe.dy = t.clientY - videoSwipe.startY;
    if (videoSwipe.onSurround && Math.abs(videoSwipe.dx) > Math.abs(videoSwipe.dy) && Math.abs(videoSwipe.dx) > 10) {{
      e.preventDefault();
    }}
    return;
  }}
  if (!isImageActive()) return;
  if (!pinch && !touchDrag) return;
  e.preventDefault();
  if (e.touches.length >= 2) {{
    if (!pinch) beginTouchPinch(e.touches);
    const t0 = e.touches[0], t1 = e.touches[1];
    const dist = Math.max(10, Math.hypot(t1.clientX - t0.clientX, t1.clientY - t0.clientY));
    const mx = (t0.clientX + t1.clientX) / 2;
    const my = (t0.clientY + t1.clientY) / 2;
    const nextScale = Math.max(0.75, Math.min(6, pinch.startScale * (dist / pinch.startDist)));
    zoomScale = nextScale;
    panX = (mx - pinch.cx) - pinch.ux * nextScale;
    panY = (my - pinch.cy) - pinch.uy * nextScale;
    lbMode = nextScale > 1.02 ? 'zoom' : 'browse';
    applyCurTransform(false);
    return;
  }}
  if (e.touches.length === 1 && !pinch && touchDrag) {{
    const t = e.touches[0];
    const dx = t.clientX - touchDrag.startX;
    const dy = t.clientY - touchDrag.startY;
    touchDrag.dx = dx;
    touchDrag.dy = dy;
    if (Math.hypot(dx, dy) >= 18) touchDrag.moved = true;
    if (lbMode === 'zoom') {{
      panX = touchDrag.basePanX + dx;
      panY = touchDrag.basePanY + dy;
      applyCurTransform(false);
    }} else if (touchDrag.moved && Math.abs(dx) > Math.abs(dy) * 0.8) {{
      const atEdge = lbItems.length < 2;
      setTrackPosition(-33.333333, atEdge ? dx * 0.25 : dx, false);
    }}
  }}
}}, {{passive: false}});

function endTouch(e) {{
  if (videoSwipe) {{
    const vs = videoSwipe;
    videoSwipe = null;
    if (e.type === 'touchend') {{
      const dt = Math.max(1, Date.now() - vs.startTime);
      const vel = Math.abs(vs.dx) / dt;
      const stageW = lbStage.clientWidth || window.innerWidth;
      const isHoriz = Math.abs(vs.dx) > Math.abs(vs.dy) * 1.25;
      const shouldAdvance = isHoriz && (Math.abs(vs.dx) >= Math.max(48, stageW * 0.14) || (Math.abs(vs.dx) >= 28 && vel > 0.35));
      if (shouldAdvance && vs.dx < 0 && lbItems.length >= 2) showLb(wrapLbIdx(lbIdx + 1));
      else if (shouldAdvance && vs.dx > 0 && lbItems.length >= 2) showLb(wrapLbIdx(lbIdx - 1));
    }}
    return;
  }}
  if (pinch) {{
    if (e.touches.length < 2) {{
      pinch = null;
      if (zoomScale <= 1.03) {{
        resetZoomState(true);
      }} else {{
        lbMode = 'zoom';
        clampPan();
        applyCurTransform(true);
      }}
      if (e.touches.length === 1 && lbMode === 'zoom') {{
        const t = e.touches[0];
        touchDrag = {{
          startX: t.clientX,
          startY: t.clientY,
          startTime: Date.now(),
          dx: 0,
          dy: 0,
          basePanX: panX,
          basePanY: panY,
          moved: true,
        }};
      }} else {{
        touchDrag = null;
      }}
    }}
    return;
  }}
  if (!touchDrag || e.touches.length > 0) return;
  const td = touchDrag;
  touchDrag = null;
  if (!td.moved && e.type === 'touchend') {{
    setTrackPosition(-33.333333, 0, false);
    const now = Date.now();
    if (now - lastTapTime < 450 && Math.hypot(td.startX - lastTapX, td.startY - lastTapY) < 60) {{
      lastTapTime = 0;
      toggleSlide();
    }} else {{
      lastTapTime = now;
      lastTapX = td.startX;
      lastTapY = td.startY;
      // Single tap: close label popover if open, else toggle/peek bottom bar
      if (lbLblPop && !lbLblPop.hidden) closeLbLabelPop();
      else if (lb.classList.contains('chrome-hidden')) showLbChrome(true);
      else hideLbChrome();
    }}
    return;
  }}
  if (lbMode === 'zoom') {{
    clampPan();
    applyCurTransform(true);
    return;
  }}
  const dt = Math.max(1, Date.now() - td.startTime);
  const vel = Math.abs(td.dx) / dt;
  const stageW = lbStage.clientWidth || window.innerWidth;
  const isHoriz = Math.abs(td.dx) > Math.abs(td.dy) * 1.1;
  const shouldAdvance = isHoriz && (Math.abs(td.dx) >= stageW * 0.16 || (Math.abs(td.dx) >= 24 && vel > 0.3));
  if (shouldAdvance && td.dx < 0 && lbItems.length >= 2) slideTrackTo(1);
  else if (shouldAdvance && td.dx > 0 && lbItems.length >= 2) slideTrackTo(-1);
  else setTrackPosition(-33.333333, 0, true);
}}
lbStage.addEventListener('touchend', endTouch, {{passive: false}});
lbStage.addEventListener('touchcancel', endTouch, {{passive: false}});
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
const openLockBtn = document.getElementById('open-lock-btn');
if (openLockBtn) {{
  openLockBtn.addEventListener('click', async () => {{
    await fetch(PREFIX + '_api/open-lock', {{method: 'POST'}});
    location.reload();
  }});
}}
if (unlockCancel) unlockCancel.addEventListener('click', () => {{ unlockModal.hidden = true; }});
if (unlockSubmit) unlockSubmit.addEventListener('click', doUnlock);
if (unlockPass) unlockPass.addEventListener('keydown', (e) => {{
  if (e.key === 'Enter') {{ e.preventDefault(); doUnlock(); }}
  if (e.key === 'Escape') {{ unlockModal.hidden = true; }}
}});
function openRowElement(tr) {{
  if (!tr) return false;
  selectRowByPath(tr.dataset.itemPath || '', false);
  const mediaLink = tr.querySelector('a[data-media]');
  if (mediaLink) {{
    openLb(mediaLink.dataset.raw);
    return true;
  }}
  const navLink = tr.querySelector('td.name a[href]');
  if (navLink) {{
    navigateInApp(navLink.href);
    return true;
  }}
  return false;
}}
let suppressHoverSelectUntil = 0;
function toggleFolderCollapse(rel, anchorPath = '') {{
  if (!rel) return;
  let folderTr = null;
  let beforeTop = null;
  const container = viewMode === 'grid' ? gridEl : rowsBody;
  if (anchorPath) {{
    for (const tr of container.querySelectorAll('[data-item-path]')) {{
      if (tr.dataset.itemPath === anchorPath) {{
        folderTr = tr;
        beforeTop = tr.getBoundingClientRect().top;
        break;
      }}
    }}
  }}
  const prevScrollY = window.scrollY;
  const prevRendered = rendered;
  const prevMinH = rowsBody.offsetHeight;
  suppressHoverSelectUntil = Date.now() + 350;
  const cset = activeCollapsedSet();
  const nowCollapsed = !cset.has(rel);
  if (nowCollapsed) cset.add(rel);
  else cset.delete(rel);
  // Immediately animate the triangle on the live DOM row
  if (folderTr) {{
    const fbtn = folderTr.querySelector('button.fold-btn');
    if (fbtn) fbtn.setAttribute('aria-expanded', nowCollapsed ? 'false' : 'true');
  }}
  if (!isRootSearchActive) {{
    if (nowCollapsed) persistedCollapsedDirs.add(rel);
    else persistedCollapsedDirs.delete(rel);
    saveCollapsedDirs();
  }}
  const needsExpandFetch = recursiveCatalog === null && !nowCollapsed && !rawItems.some((it) => it.rel.startsWith(rel + '/'));
  const needsCollapseFetch = recursiveCatalog === null && nowCollapsed && serverHasMore;
  const pin = anchorPath ? {{path: anchorPath, top: beforeTop}} : null;
  if (needsExpandFetch) {{
    // Show schematic shimmer rows immediately below the expanded folder while fetching real children
    if (folderTr) {{
      const curDepth = Number((folderTr.querySelector('.row-main')?.style.getPropertyValue('--depth')) || '0');
      insertSchematicExpandRows(folderTr, curDepth + 1);
    }}
    syncFoldAllBtn();
    refreshList(true, false, pin);
    return;
  }}
  // Immediately update/collapse locally in DOM so there is zero waiting
  if (prevMinH > 0) rowsBody.style.minHeight = prevMinH + 'px';
  activeItems = filterVisibleByCollapse();
  const idx = anchorPath ? activeItems.findIndex((it) => it.path === anchorPath) : -1;
  const targetRendered = Math.min(activeItems.length, Math.max(prevRendered, idx >= 0 ? idx + BATCH : BATCH));
  rendered = 0;
  while (rendered < targetRendered) appendBatch();
  if (rendered === 0) appendBatch();
  if (pin) {{
    restorePinnedRow(pin);
  }} else {{
    window.scrollTo({{top: prevScrollY, behavior: 'instant'}});
    if (selectedPath) selectRowByPath(selectedPath, false);
  }}
  requestAnimationFrame(() => {{ rowsBody.style.minHeight = ''; }});
  syncFoldAllBtn();
  // If collapsing exposed room for more server pages, quietly refresh pinned to this exact folder
  if (needsCollapseFetch) {{
    refreshList(true, false, pin);
  }}
}}

const shortcutsBtn = document.getElementById('shortcuts-btn');
const shortcutsDlg = document.getElementById('shortcuts-dlg');
if (shortcutsBtn && shortcutsDlg) {{
  shortcutsBtn.addEventListener('click', () => shortcutsDlg.showModal());
}}

document.addEventListener('keydown', (e) => {{
  if (e.key === '?' && !e.metaKey && !e.ctrlKey && !e.altKey) {{
    const active = document.activeElement;
    if (active instanceof Element && active.matches('input,textarea,select')) return;
    if (shortcutsDlg) {{
      e.preventDefault();
      if (shortcutsDlg.open) shortcutsDlg.close();
      else shortcutsDlg.showModal();
    }}
    return;
  }}
  if (e.key === '/' && !e.metaKey && !e.ctrlKey && !e.altKey && lb.hidden && (!unlockModal || unlockModal.hidden)) {{
    const active = document.activeElement;
    if (active instanceof Element && active.matches('input,textarea,select')) return;
    e.preventDefault();
    filter.focus();
    filter.select();
    return;
  }}
  if (e.shiftKey && (e.key === 'L' || e.key === 'l') && document.activeElement !== filter && HAS_PASSCODE) {{
    e.preventDefault();
    if (UNLOCKED) doLock();
    else openUnlockModal('unlock');
    return;
  }}
  if (!lb.hidden || (unlockModal && !unlockModal.hidden)) return;
  const active = document.activeElement;
  const inInput = active instanceof Element && active.matches('input,textarea,select');
  const inControl = active instanceof Element && active.matches('input,textarea,select,button');
  const hasMod = e.metaKey || e.ctrlKey || e.altKey;

  if (viewMode === 'list' && !inInput && !hasMod && !e.shiftKey) {{
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {{
      if (!activeItems.length) return;
      e.preventDefault();
      suppressHoverSelectUntil = Date.now() + 450;
      const curIdx = selectedPath ? activeItems.findIndex((it) => it.path === selectedPath) : -1;
      const nextIdx = e.key === 'ArrowDown'
        ? (curIdx < 0 ? 0 : Math.min(activeItems.length - 1, curIdx + 1))
        : (curIdx < 0 ? 0 : Math.max(0, curIdx - 1));
      selectRowByPath(activeItems[nextIdx].path, true);
      return;
    }}
    if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {{
      if (!selectedPath) {{
        const hoveredTr = rowsBody.querySelector('tr[data-item-path]:hover');
        if (hoveredTr) selectedPath = hoveredTr.dataset.itemPath || '';
      }}
      const curIdx = selectedPath ? activeItems.findIndex((it) => it.path === selectedPath) : -1;
      const curItem = curIdx >= 0 ? activeItems[curIdx] : null;
      if (e.key === 'ArrowRight') {{
        if (!curItem) return;
        e.preventDefault();
        suppressHoverSelectUntil = Date.now() + 450;
        if (canFoldItems() && curItem.is_dir) {{
          if (activeCollapsedSet().has(curItem.rel)) {{
            toggleFolderCollapse(curItem.rel, curItem.path);
          }} else if (curIdx + 1 < activeItems.length && activeItems[curIdx + 1].rel.startsWith(curItem.rel + '/')) {{
            selectRowByPath(activeItems[curIdx + 1].path, true);
          }} else {{
            navigateInApp(itemHref(curItem));
          }}
        }} else if (curItem.is_dir) {{
          navigateInApp(itemHref(curItem));
        }}
        return;
      }}
      if (e.key === 'ArrowLeft') {{
        e.preventDefault();
        suppressHoverSelectUntil = Date.now() + 450;
        if (canFoldItems() && curItem) {{
          if (curItem.is_dir && !activeCollapsedSet().has(curItem.rel)) {{
            toggleFolderCollapse(curItem.rel, curItem.path);
            return;
          }}
          let probe = curItem.rel;
          while (probe.includes('/')) {{
            probe = probe.slice(0, probe.lastIndexOf('/'));
            const parentItem = activeItems.find((it) => it.is_dir && it.rel === probe);
            if (parentItem) {{
              selectRowByPath(parentItem.path, true);
              return;
            }}
          }}
        }}
        if (PARENT_HREF) navigateInApp(PARENT_HREF);
        return;
      }}
    }}
  }}

  if (e.key === 'Enter' && !hasMod && !e.shiftKey) {{
    if (inControl) return;
    if (active instanceof Element) {{
      const focusedMedia = active.closest('a[data-media]');
      if (focusedMedia) {{
        e.preventDefault();
        openLb(focusedMedia.dataset.raw);
        return;
      }}
      if (active.closest('a[href]')) return;
    }}
    if (viewMode === 'list' && selectedPath) {{
      const selTr = selectRowByPath(selectedPath, false);
      if (selTr) {{
        e.preventDefault();
        openRowElement(selTr);
        return;
      }}
    }}
    const container = viewMode === 'grid' ? gridEl : rowsBody;
    const links = container.querySelectorAll('a[data-media]');
    if (!links.length) return;
    const midY = window.innerHeight / 2;
    const midX = window.innerWidth / 2;
    let best = null;
    let bestScore = Infinity;
    for (const a of links) {{
      const r = a.getBoundingClientRect();
      if (r.width === 0 && r.height === 0) continue;
      const dy = Math.abs((r.top + r.bottom) / 2 - midY);
      const dx = Math.abs((r.left + r.right) / 2 - midX);
      const score = dy * 2 + dx * 0.35;
      if (score < bestScore) {{ bestScore = score; best = a; }}
    }}
    if (best) {{
      e.preventDefault();
      openLb(best.dataset.raw);
    }}
  }}
}});
gridEl.addEventListener('click', (e) => {{
  if (Date.now() < suppressSwipeClickUntil) {{
    e.preventDefault();
    e.stopPropagation();
    return;
  }}
  const unlblBtn = e.target instanceof Element ? e.target.closest('button[data-unlabel-id]') : null;
  if (unlblBtn && labelMgr) {{
    e.preventDefault();
    e.stopPropagation();
    labelMgr.toggleItem(unlblBtn.dataset.unlabelPath, unlblBtn.dataset.unlabelId, false).catch(() => {{}});
    return;
  }}
  const pillBtn = e.target instanceof Element ? e.target.closest('button[data-filter-label]') : null;
  if (pillBtn && labelMgr) {{
    e.preventDefault();
    e.stopPropagation();
    labelMgr.addFilterLabel(pillBtn.dataset.filterLabel);
    return;
  }}
  const favBtn = e.target instanceof Element ? e.target.closest('button.fav-act') : null;
  if (favBtn && labelMgr) {{
    e.preventDefault();
    e.stopPropagation();
    const p = favBtn.dataset.favPath;
    if (p) {{
      const want = !labelMgr.isDirectlyFavorited(p);
      labelMgr.toggleItem(p, labelMgr.FAVORITES_ID, want).catch(() => {{}});
    }}
    return;
  }}
  const lblBtn = e.target instanceof Element ? e.target.closest('button.lbl-act') : null;
  if (lblBtn && labelMgr) {{
    e.preventDefault();
    e.stopPropagation();
    labelMgr.openItemDialog(lblBtn.dataset.lblPath, lblBtn.dataset.lblTitle);
    return;
  }}
  const foldBtn = e.target instanceof Element ? e.target.closest('button.fold-btn') : null;
  if (foldBtn) {{
    e.preventDefault();
    e.stopPropagation();
    const row = foldBtn.closest('.grid-dir-row[data-item-path]');
    if (row) selectRowByPath(row.dataset.itemPath, false);
    toggleFolderCollapse(foldBtn.dataset.fold, row ? row.dataset.itemPath : '');
    return;
  }}
  const hideBtn = e.target instanceof Element ? e.target.closest('button.hide-act') : null;
  if (hideBtn) {{
    e.preventDefault();
    e.stopPropagation();
    const listBtn = rowsBody.querySelector('button.hide-act[data-hide-path="' + CSS.escape(hideBtn.dataset.hidePath || '') + '"]');
    if (listBtn) listBtn.click();
    return;
  }}
  const dirRow = e.target instanceof Element ? e.target.closest('.grid-dir-row[data-item-path]') : null;
  if (dirRow) {{
    if (e.target instanceof Element && e.target.closest('.rel-sub a,button')) return;
    const folderNameLink = e.target instanceof Element ? e.target.closest('a.row-title') : null;
    if (dirRow.dataset.currentFolder === '1') {{
      selectRowByPath(dirRow.dataset.itemPath, false);
      return;
    }}
    if (canFoldItems() && dirRow.dataset.itemRel && !folderNameLink) {{
      e.preventDefault();
      e.stopPropagation();
      selectRowByPath(dirRow.dataset.itemPath, false);
      toggleFolderCollapse(dirRow.dataset.itemRel, dirRow.dataset.itemPath);
      return;
    }}
  }}
}});
rowsBody.addEventListener('pointerover', (e) => {{
  if (e.pointerType !== 'mouse' || viewMode !== 'list' || !lb.hidden) return;
  if (Date.now() < suppressHoverSelectUntil) return;
  const tr = e.target instanceof Element ? e.target.closest('tr[data-item-path]') : null;
  if (!tr || tr.dataset.itemPath === selectedPath) return;
  selectedPath = tr.dataset.itemPath || '';
  for (const prev of rowsBody.querySelectorAll('tr.selected')) prev.classList.remove('selected');
  tr.classList.add('selected');
}});
let suppressSwipeClickUntil = 0;
let swipeBackTarget = null; // {{folderPath, returnPath}} for right-swipe round-trip
function flashSwipeRow(tr) {{
  if (!tr) return;
  tr.classList.remove('swipe-flash');
  void tr.offsetWidth;
  tr.classList.add('swipe-flash');
  setTimeout(() => tr.classList.remove('swipe-flash'), 700);
}}
function jumpToEnclosingFolder(itemPath, currentTr, forceUp = false) {{
  const anchorTop = currentTr ? currentTr.getBoundingClientRect().top : null;
  if (!forceUp && swipeBackTarget && swipeBackTarget.folderPath === itemPath) {{
    const backPath = swipeBackTarget.returnPath;
    swipeBackTarget = null;
    if (backPath && activeItems.some((it) => it.path === backPath)) {{
      flashSwipeRow(selectRowByPath(backPath, true, true, anchorTop));
      return true;
    }}
  }}
  const curItem = activeItems.find((it) => it.path === itemPath);
  if (curItem && curItem.rel) {{
    let probe = curItem.rel;
    while (probe.includes('/')) {{
      probe = probe.slice(0, probe.lastIndexOf('/'));
      const parentItem = activeItems.find((it) => it.is_dir && it.rel === probe);
      if (parentItem) {{
        swipeBackTarget = {{folderPath: parentItem.path, returnPath: itemPath}};
        flashSwipeRow(selectRowByPath(parentItem.path, true, true, anchorTop));
        return true;
      }}
    }}
  }}
  const curDirTr = (viewMode === 'grid' ? gridEl : rowsBody).querySelector('[data-current-folder="1"]');
  if (curDirTr && curDirTr !== currentTr && curDirTr.dataset.itemPath) {{
    swipeBackTarget = {{folderPath: curDirTr.dataset.itemPath, returnPath: itemPath}};
    flashSwipeRow(selectRowByPath(curDirTr.dataset.itemPath, true, true, anchorTop));
    return true;
  }}
  swipeBackTarget = null;
  if (PARENT_HREF) {{
    navigateInApp(PARENT_HREF);
    return true;
  }}
  return false;
}}
const subtreeSnapshots = new Map(); // folderRel -> {{dirs: string[], wasCollapsed: Set<string>}} (local in-memory only)
function getDirectChildDirs(folderRel) {{
  const prefix = folderRel + '/';
  const out = [];
  for (const it of rawItems) {{
    if (!it.is_dir || !it.rel || !it.rel.startsWith(prefix)) continue;
    const rest = it.rel.slice(prefix.length);
    if (rest && !rest.includes('/')) out.push(it.rel);
  }}
  return out;
}}
function getAllDescendantDirs(folderRel) {{
  const prefix = folderRel + '/';
  const out = [];
  for (const it of rawItems) {{
    if (it.is_dir && it.rel && it.rel.startsWith(prefix)) out.push(it.rel);
  }}
  return out;
}}
function applyLocalCollapseUpdate(anchorPath, needsRefetch, expandingMode = false) {{
  let folderTr = null;
  let beforeTop = null;
  const container = viewMode === 'grid' ? gridEl : rowsBody;
  if (anchorPath) {{
    for (const tr of container.querySelectorAll('[data-item-path]')) {{
      if (tr.dataset.itemPath === anchorPath) {{
        folderTr = tr;
        beforeTop = tr.getBoundingClientRect().top;
        break;
      }}
    }}
  }}
  const pin = anchorPath ? {{path: anchorPath, top: beforeTop}} : null;
  if (folderTr) {{
    const fbtn = folderTr.querySelector('button.fold-btn');
    const rel = folderTr.dataset.itemRel || '';
    if (fbtn && rel) fbtn.setAttribute('aria-expanded', activeCollapsedSet().has(rel) ? 'false' : 'true');
  }}
  if (needsRefetch && expandingMode && recursiveCatalog === null) {{
    if (folderTr) {{
      const curDepth = Number((folderTr.querySelector('.row-main')?.style.getPropertyValue('--depth')) || '0');
      insertSchematicExpandRows(folderTr, curDepth + 1);
    }}
    syncFoldAllBtn();
    refreshList(true, false, pin);
    return;
  }}
  const prevScrollY = window.scrollY;
  const prevRendered = rendered;
  const prevMinH = rowsBody.offsetHeight;
  if (prevMinH > 0) rowsBody.style.minHeight = prevMinH + 'px';
  activeItems = filterVisibleByCollapse();
  const idx = anchorPath ? activeItems.findIndex((it) => it.path === anchorPath) : -1;
  const targetRendered = Math.min(activeItems.length, Math.max(prevRendered, idx >= 0 ? idx + BATCH : BATCH));
  rendered = 0;
  while (rendered < targetRendered) appendBatch();
  if (rendered === 0) appendBatch();
  if (pin) {{
    restorePinnedRow(pin);
  }} else {{
    window.scrollTo({{top: prevScrollY, behavior: 'instant'}});
  }}
  requestAnimationFrame(() => {{ rowsBody.style.minHeight = ''; }});
  syncFoldAllBtn();
  if (needsRefetch && recursiveCatalog === null) {{
    refreshList(true, false, pin);
  }}
}}
function collapseSubtreesLocal(folderRel, anchorPath) {{
  if (!canFoldItems() || !folderRel) return false;
  const childDirs = getDirectChildDirs(folderRel);
  if (!childDirs.length) return false;
  const cset = activeCollapsedSet();
  const wasCollapsed = new Set(childDirs.filter((d) => cset.has(d)));
  subtreeSnapshots.set(folderRel, {{dirs: childDirs.slice(), wasCollapsed}});
  cset.delete(folderRel);
  for (const d of childDirs) cset.add(d);
  applyLocalCollapseUpdate(anchorPath, serverHasMore);
  return true;
}}
function expandSubtreesLocal(folderRel, anchorPath, expandOneLevel = false) {{
  if (!canFoldItems() || !folderRel) return false;
  const cset = activeCollapsedSet();
  let needsRefetch = false;
  const wasSelfCollapsed = cset.has(folderRel);
  cset.delete(folderRel);
  if (wasSelfCollapsed && !rawItems.some((it) => it.rel.startsWith(folderRel + '/'))) needsRefetch = true;
  if (expandOneLevel) {{
    subtreeSnapshots.delete(folderRel);
    for (const d of getDirectChildDirs(folderRel)) {{
      if (cset.has(d)) {{
        cset.delete(d);
        if (!rawItems.some((it) => it.rel.startsWith(d + '/'))) needsRefetch = true;
      }}
    }}
  }} else {{
    const snap = subtreeSnapshots.get(folderRel);
    if (snap) {{
      for (const d of snap.dirs) {{
        if (snap.wasCollapsed.has(d)) cset.add(d);
        else {{
          cset.delete(d);
          if (!rawItems.some((it) => it.rel.startsWith(d + '/'))) needsRefetch = true;
        }}
      }}
      subtreeSnapshots.delete(folderRel);
    }}
  }}
  applyLocalCollapseUpdate(anchorPath, needsRefetch, true);
  return true;
}}
function cycleLocalCollapse(folderRel, anchorPath) {{
  if (!canFoldItems() || !folderRel) return false;
  const cset = activeCollapsedSet();
  // Stage 3: if folder itself is collapsed -> expand back to pre-collapse state
  if (cset.has(folderRel)) {{
    return expandSubtreesLocal(folderRel, anchorPath, false);
  }}
  // Stage 1: if folder is open and has at least one expanded direct child folder -> collapse subtrees locally
  const childDirs = getDirectChildDirs(folderRel);
  const anyChildOpen = childDirs.some((d) => !cset.has(d));
  if (childDirs.length && anyChildOpen) {{
    return collapseSubtreesLocal(folderRel, anchorPath);
  }}
  // Stage 2: collapse the folder itself (preserving any saved subtree snapshot for Stage 3)
  cset.add(folderRel);
  applyLocalCollapseUpdate(anchorPath, serverHasMore);
  return true;
}}
function resolveLeftSwipeTarget(itemPath) {{
  const curItem = activeItems.find((it) => it.path === itemPath);
  if (!curItem || !curItem.rel) return null;
  if (curItem.is_dir) return {{rel: curItem.rel, path: curItem.path}};
  let probe = curItem.rel;
  while (probe.includes('/')) {{
    probe = probe.slice(0, probe.lastIndexOf('/'));
    const parentItem = activeItems.find((it) => it.is_dir && it.rel === probe);
    if (parentItem) return {{rel: parentItem.rel, path: parentItem.path}};
  }}
  return null;
}}
const SWIPE_SHORT_PX = 44;
const SWIPE_DEEP_PX = 96;
function toggleLocalCollapseFromSwipe(itemPath, swipeDist = SWIPE_SHORT_PX) {{
  if (!canFoldItems()) return false;
  const target = resolveLeftSwipeTarget(itemPath);
  if (!target) return false;
  const cset = activeCollapsedSet();
  // State A: folder itself is collapsed -> expand/undo back to pre-collapse state
  if (cset.has(target.rel)) {{
    return expandSubtreesLocal(target.rel, target.path, false);
  }}
  // State B: folder is open with a saved subtree undo snapshot
  if (subtreeSnapshots.has(target.rel)) {{
    if (swipeDist >= SWIPE_DEEP_PX) {{
      // Further left: collapse the folder itself (keeping snapshot for later undo)
      cset.add(target.rel);
      applyLocalCollapseUpdate(target.path, serverHasMore);
      return true;
    }}
    // Slight left: undo / restore the collapsed subtrees
    return expandSubtreesLocal(target.rel, target.path, false);
  }}
  // State C: fresh open folder
  const childDirs = getDirectChildDirs(target.rel);
  const anyChildOpen = childDirs.length && childDirs.some((d) => !cset.has(d));
  if (anyChildOpen && swipeDist < SWIPE_DEEP_PX) {{
    return collapseSubtreesLocal(target.rel, target.path);
  }}
  cset.add(target.rel);
  applyLocalCollapseUpdate(target.path, serverHasMore);
  return true;
}}
const rowCtxMenu = document.getElementById('row-ctx-menu');
function hideRowCtxMenu() {{
  if (rowCtxMenu) rowCtxMenu.hidden = true;
}}
function toggleFocusSpecificFolder(folderRel, anchorPath) {{
  const {{keepOpen, others}} = getFocusPlan(folderRel);
  if (!others.length) return;
  const cset = activeCollapsedSet();
  const focused = others.every((d) => cset.has(d)) && [...keepOpen].every((d) => !cset.has(d));
  let needsRefetch = false;
  if (focused) {{
    for (const d of others) {{
      cset.delete(d);
      if (!rawItems.some((it) => it.rel.startsWith(d + '/'))) needsRefetch = true;
    }}
  }} else {{
    needsRefetch = serverHasMore;
    for (const d of keepOpen) {{
      cset.delete(d);
      if (!rawItems.some((it) => it.rel.startsWith(d + '/'))) needsRefetch = true;
    }}
    for (const d of others) cset.add(d);
  }}
  applyLocalCollapseUpdate(anchorPath, needsRefetch);
}}
function expandAllCurrentTemp() {{
  if (!canFoldItems()) return;
  const cset = activeCollapsedSet();
  cset.clear();
  if (recursiveCatalog === null) {{
    refreshList(true, false);
  }} else {{
    applyCollapseFilter();
  }}
}}
async function startFolderSlideshow(folderPath) {{
  const dirArg = folderPath || CUR_DIR || '/';
  const prevSummary = summaryEl ? summaryEl.textContent : '';
  if (summaryEl) summaryEl.textContent = 'Preparing slideshow…';
  try {{
    // Include folders in server query so tree-order (ls -lR) directory ordering is preserved,
    // then filter to images for the slideshow.
    const url = PREFIX + '_api/search?dir=' + encodeURIComponent(dirArg) +
      '&type=images,folders&sort=' + encodeURIComponent(sortBy) +
      '&order=' + encodeURIComponent(sortOrder) +
      (SHOW_HIDDEN ? '&all=1' : '') +
      '&offset=0&limit=2000';
    const resp = await fetch(url, {{cache: 'no-store'}});
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();
    const imgs = (data.results || [])
      .filter((it) => it.kind === 'image')
      .map((it) => ({{
        kind: it.kind,
        raw: itemRawHref(it),
        href: itemHref(it),
        relpath: it.path,
        title: it.rel || it.name,
      }}));
    if (summaryEl) summaryEl.textContent = prevSummary;
    if (!imgs.length) return;
    openLb(imgs[0].raw, {{customItems: imgs, autoSlide: true}});
  }} catch {{
    if (summaryEl) summaryEl.textContent = prevSummary;
  }}
}}
function openRowCtxMenu(x, y, tr) {{
  if (!rowCtxMenu || !tr) return;
  const itemPath = tr.dataset.itemPath || '';
  const isCurFolder = tr.dataset.currentFolder === '1';
  const item = isCurFolder
    ? (CUR_DIR_INFO ? {{...CUR_DIR_INFO, is_dir: true, rel: ''}} : null)
    : activeItems.find((it) => it.path === itemPath);
  if (!item) return;
  selectRowByPath(itemPath, false);
  const actions = [];
  let targetFolder = null;
  if (item.is_dir && item.rel) {{
    targetFolder = item;
  }} else if (!item.is_dir && item.rel) {{
    let probe = item.rel;
    while (probe.includes('/')) {{
      probe = probe.slice(0, probe.lastIndexOf('/'));
      const found = activeItems.find((it) => it.is_dir && it.rel === probe);
      if (found) {{ targetFolder = found; break; }}
    }}
  }}
  if (item.is_dir) {{
    if (isCurFolder) {{
      if (canFoldItems()) {{
        const topDirs = getTopLevelDirRels();
        if (topDirs.length) {{
          const cset = activeCollapsedSet();
          const allTopCollapsed = topDirs.every((d) => cset.has(d));
          actions.push({{
            label: allTopCollapsed ? '▾ Expand top folders' : '▸ Collapse top folders',
            fn: () => toggleFoldAll(),
          }});
          actions.push({{label: '▾ Expand all', fn: () => expandAllCurrentTemp()}});
        }}
      }}
      actions.push({{label: '▶ Slideshow (directory order)', fn: () => startFolderSlideshow(CUR_DIR)}});
      actions.push({{sep: true}});
    }} else if (canFoldItems() && targetFolder) {{
      const cset = activeCollapsedSet();
      const isCollapsed = cset.has(targetFolder.rel);
      const childDirs = getDirectChildDirs(targetFolder.rel);
      const anyChildOpen = childDirs.some((d) => !cset.has(d));
      const hasSnap = subtreeSnapshots.has(targetFolder.rel);
      if (!isCollapsed && childDirs.length && anyChildOpen) {{
        actions.push({{label: '▸ Collapse subtrees', fn: () => collapseSubtreesLocal(targetFolder.rel, targetFolder.path)}});
      }} else if (hasSnap) {{
        actions.push({{label: '▾ Restore subtrees', fn: () => expandSubtreesLocal(targetFolder.rel, targetFolder.path, false)}});
      }}
      if (childDirs.length || isCollapsed) {{
        actions.push({{label: '▾ Expand subtrees (1 level)', fn: () => expandSubtreesLocal(targetFolder.rel, targetFolder.path, true)}});
      }}
      actions.push({{
        label: isCollapsed ? '▾ Expand folder' : '▸ Collapse folder',
        fn: () => toggleFolderCollapse(targetFolder.rel, targetFolder.path),
      }});
      const plan = getFocusPlan(targetFolder.rel);
      if (plan.others.length) {{
        const focused = plan.others.every((d) => cset.has(d)) && [...plan.keepOpen].every((d) => !cset.has(d));
        actions.push({{
          label: focused ? '◎ Show other folders' : '◎ Focus this folder',
          fn: () => toggleFocusSpecificFolder(targetFolder.rel, targetFolder.path),
        }});
      }}
      actions.push({{label: '▶ Slideshow (this folder)', fn: () => startFolderSlideshow(targetFolder.path)}});
      actions.push({{sep: true}});
    }}
    if (!isCurFolder) {{
      actions.push({{label: '📂 Open folder', fn: () => navigateInApp(itemHref(item))}});
    }}
  }} else {{
    actions.push({{label: '🖼 Open viewer', fn: () => openRowElement(tr)}});
    if (targetFolder) {{
      actions.push({{label: '↩ Jump to ' + targetFolder.name + '/', fn: () => jumpToEnclosingFolder(item.path, tr)}});
      if (canFoldItems()) {{
        const cset = activeCollapsedSet();
        const childDirs = getDirectChildDirs(targetFolder.rel);
        if (childDirs.some((d) => !cset.has(d))) {{
          actions.push({{label: '▸ Collapse subtrees of ' + targetFolder.name + '/', fn: () => collapseSubtreesLocal(targetFolder.rel, targetFolder.path)}});
        }}
        actions.push({{label: '▸ Collapse ' + targetFolder.name + '/', fn: () => toggleFolderCollapse(targetFolder.rel, targetFolder.path)}});
      }}
    }}
    actions.push({{sep: true}});
  }}
  if (labelMgr) {{
    const isFav = labelMgr.isDirectlyFavorited(item.path);
    actions.push({{
      label: isFav ? '★ Remove Favorite' : '☆ Add Favorite',
      fn: () => labelMgr.toggleItem(item.path, labelMgr.FAVORITES_ID, !isFav).catch(() => {{}}),
    }});
    actions.push({{label: '🏷 Labels…', fn: () => labelMgr.openItemDialog(item.path, item.name)}});
  }}
  if (!item.is_dir) {{
    actions.push({{label: '⬇ Download', fn: () => {{ location.assign(itemRawHref(item) + '?download=1'); }}}});
  }}
  if (!actions.length) return;
  rowCtxMenu.innerHTML = '';
  const hdr = document.createElement('div');
  hdr.className = 'ctx-menu-hdr';
  hdr.textContent = item.name + (item.is_dir ? '/' : '');
  rowCtxMenu.appendChild(hdr);
  for (const act of actions) {{
    if (act.sep) {{
      const sep = document.createElement('div');
      sep.className = 'ctx-sep';
      rowCtxMenu.appendChild(sep);
      continue;
    }}
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.setAttribute('role', 'menuitem');
    btn.textContent = act.label;
    btn.addEventListener('click', () => {{
      hideRowCtxMenu();
      act.fn();
    }});
    rowCtxMenu.appendChild(btn);
  }}
  rowCtxMenu.hidden = false;
  const mw = rowCtxMenu.offsetWidth || 220;
  const mh = rowCtxMenu.offsetHeight || 200;
  const left = Math.max(8, Math.min(x, window.innerWidth - mw - 8));
  const top = Math.max(8, Math.min(y, window.innerHeight - mh - 8));
  rowCtxMenu.style.left = left + 'px';
  rowCtxMenu.style.top = top + 'px';
}}
for (const host of [rowsBody, gridEl]) {{
  host.addEventListener('contextmenu', (e) => {{
    if (!lb.hidden || e.shiftKey) return;
    const tr = e.target instanceof Element ? e.target.closest('[data-item-path]') : null;
    if (!tr) return;
    e.preventDefault();
    openRowCtxMenu(e.clientX, e.clientY, tr);
  }});
}}
document.addEventListener('mousedown', (e) => {{
  if (rowCtxMenu && !rowCtxMenu.hidden && !(e.target instanceof Element && rowCtxMenu.contains(e.target))) {{
    hideRowCtxMenu();
  }}
}});
document.addEventListener('keydown', (e) => {{
  if (e.key === 'Escape' && rowCtxMenu && !rowCtxMenu.hidden) {{
    e.preventDefault();
    hideRowCtxMenu();
  }}
}});
window.addEventListener('scroll', hideRowCtxMenu, {{passive: true}});
window.addEventListener('blur', hideRowCtxMenu);
// Custom pull-to-refresh for iOS/iPadOS standalone PWAs (where native Safari PTR is disabled)
const ptrInd = document.getElementById('ptr-ind');
let ptrState = null;
window.addEventListener('touchstart', (e) => {{
  if (!ptrInd || !lb.hidden || e.touches.length !== 1) return;
  if (window.scrollY > 2) return;
  if (e.target instanceof Element && e.target.closest('input,select,textarea,dialog,.ctx-menu')) return;
  const t = e.touches[0];
  ptrState = {{startX: t.clientX, startY: t.clientY, dy: 0, active: false}};
}}, {{passive: true}});
window.addEventListener('touchmove', (e) => {{
  if (!ptrState || e.touches.length !== 1) return;
  if (window.scrollY > 2) {{ ptrState = null; return; }}
  const t = e.touches[0];
  const dx = t.clientX - ptrState.startX;
  const dy = t.clientY - ptrState.startY;
  if (!ptrState.active) {{
    if (dy < 14) return;
    if (Math.abs(dx) > dy * 0.7) {{ ptrState = null; return; }}
    ptrState.active = true;
    ptrInd.classList.add('pulling');
  }}
  if (dy <= 0) {{
    ptrInd.classList.remove('pulling', 'ready');
    ptrInd.style.transform = '';
    ptrState.dy = 0;
    return;
  }}
  ptrState.dy = dy;
  const pullPx = Math.min(dy * 0.5, 68);
  const ready = dy >= 82;
  ptrInd.style.transform = 'translate(-50%,' + (pullPx - 32).toFixed(1) + 'px)';
  ptrInd.classList.toggle('ready', ready);
  ptrInd.textContent = ready ? '↻ Release to refresh' : '↓ Pull to refresh';
}}, {{passive: true}});
function finishPtr(cancelled) {{
  if (!ptrState) return;
  const {{dy, active}} = ptrState;
  ptrState = null;
  if (!active || !ptrInd) return;
  ptrInd.classList.remove('pulling');
  if (!cancelled && dy >= 82) {{
    ptrInd.classList.add('ready');
    ptrInd.textContent = '↻ Refreshing…';
    ptrInd.style.transform = 'translate(-50%, 10px)';
    ptrInd.style.opacity = '1';
    location.reload();
    return;
  }}
  ptrInd.classList.remove('ready');
  ptrInd.style.transform = '';
}}
window.addEventListener('touchend', () => finishPtr(false), {{passive: true}});
window.addEventListener('touchcancel', () => finishPtr(true), {{passive: true}});
const swipeUnderlay = document.getElementById('swipe-underlay');
function getSwipeHint(tr, dir, swipeDist = 0) {{
  const itemPath = tr ? (tr.dataset.itemPath || '') : '';
  if (dir === 'right') {{
    if (swipeBackTarget && swipeBackTarget.folderPath === itemPath) {{
      if (swipeDist >= SWIPE_DEEP_PX) return {{ico: '↖', lbl: 'Folder', deep: true}};
      return {{ico: '↪', lbl: 'Back', deep: false}};
    }}
    return {{ico: '↖', lbl: 'Folder', deep: false}};
  }}
  const target = resolveLeftSwipeTarget(itemPath);
  if (!target) return {{ico: '▸', lbl: 'Collapse', deep: false}};
  const cset = activeCollapsedSet();
  if (cset.has(target.rel)) {{
    return {{ico: '↩', lbl: subtreeSnapshots.has(target.rel) ? 'Undo' : 'Expand', deep: false}};
  }}
  if (subtreeSnapshots.has(target.rel)) {{
    if (swipeDist >= SWIPE_DEEP_PX) return {{ico: '▸', lbl: 'Collapse', deep: true}};
    return {{ico: '↩', lbl: 'Undo', deep: false}};
  }}
  const childDirs = getDirectChildDirs(target.rel);
  if (childDirs.length && childDirs.some((d) => !cset.has(d))) {{
    if (swipeDist >= SWIPE_DEEP_PX) return {{ico: '▸', lbl: 'Collapse', deep: true}};
    return {{ico: '▸', lbl: 'Subtrees', deep: false}};
  }}
  return {{ico: '▸', lbl: 'Collapse', deep: false}};
}}
function updateSwipeUnderlay(sw, tx) {{
  if (!swipeUnderlay || !sw || !sw.baseRect) return;
  const r = sw.baseRect;
  const w = Math.max(0, Math.abs(tx));
  if (w < 4) {{ swipeUnderlay.hidden = true; return; }}
  const absDx = Math.abs(sw.dx);
  const hint = getSwipeHint(sw.tr, sw.dir, absDx);
  const key = hint.ico + '|' + hint.lbl;
  if (sw.lastHintKey !== key) {{
    sw.lastHintKey = key;
    swipeUnderlay.innerHTML = '<span class="sw-ico">' + hint.ico + '</span><span class="sw-lbl">' + escHtml(hint.lbl) + '</span>';
  }}
  swipeUnderlay.hidden = false;
  swipeUnderlay.style.top = r.top + 'px';
  swipeUnderlay.style.height = r.height + 'px';
  swipeUnderlay.style.width = w.toFixed(1) + 'px';
  swipeUnderlay.style.left = (sw.dir === 'right' ? r.left : (r.right + tx)).toFixed(1) + 'px';
  swipeUnderlay.classList.toggle('ready', absDx >= SWIPE_SHORT_PX);
  swipeUnderlay.classList.toggle('deep', Boolean(hint.deep));
}}
function initSwipeUnderlay(sw) {{
  if (!swipeUnderlay || !sw) return;
  sw.baseRect = sw.tr.getBoundingClientRect();
  const hint = getSwipeHint(sw.tr, sw.dir, 0);
  sw.lastHintKey = hint.ico + '|' + hint.lbl;
  swipeUnderlay.innerHTML = '<span class="sw-ico">' + hint.ico + '</span><span class="sw-lbl">' + escHtml(hint.lbl) + '</span>';
  swipeUnderlay.classList.remove('ready', 'deep');
}}
function hideSwipeUnderlay() {{
  if (swipeUnderlay) {{
    swipeUnderlay.hidden = true;
    swipeUnderlay.classList.remove('ready', 'deep');
  }}
}}
let rowSwipe = null;
for (const swipeHost of [rowsBody, gridEl]) {{
  swipeHost.addEventListener('touchstart', (e) => {{
    if (!lb.hidden || e.touches.length !== 1) return;
    const t = e.touches[0];
    if (t.clientX < 24) return; // preserve iOS system back-swipe from left edge
    if (e.target instanceof Element && e.target.closest('button,input,select,textarea')) return;
    const tr = e.target instanceof Element ? e.target.closest('[data-item-path]') : null;
    if (!tr) return;
    rowSwipe = {{tr, startX: t.clientX, startY: t.clientY, dx: 0, dir: '', locked: false}};
  }}, {{passive: true}});
  swipeHost.addEventListener('touchmove', (e) => {{
    if (!rowSwipe || e.touches.length !== 1) return;
    const t = e.touches[0];
    const dx = t.clientX - rowSwipe.startX;
    const dy = t.clientY - rowSwipe.startY;
    if (!rowSwipe.locked) {{
      if (Math.hypot(dx, dy) < 12) return;
      if (Math.abs(dy) > Math.abs(dx) * 0.8) {{
        rowSwipe = null;
        return;
      }}
      rowSwipe.dir = dx > 0 ? 'right' : 'left';
      if (rowSwipe.dir === 'left' && !canFoldItems()) {{
        rowSwipe = null;
        return;
      }}
      rowSwipe.locked = true;
      initSwipeUnderlay(rowSwipe);
      rowSwipe.tr.style.transition = 'none';
      rowSwipe.tr.classList.add(rowSwipe.dir === 'right' ? 'swiping-right' : 'swiping-left');
    }}
    e.preventDefault();
    rowSwipe.dx = rowSwipe.dir === 'right' ? Math.max(0, dx) : Math.min(0, dx);
    const mag = Math.min(Math.abs(rowSwipe.dx) * 0.62, 132);
    const tx = rowSwipe.dir === 'right' ? mag : -mag;
    rowSwipe.tr.style.transform = 'translateX(' + tx.toFixed(1) + 'px)';
    rowSwipe.tr.classList.toggle('swiping-ready', Math.abs(rowSwipe.dx) >= SWIPE_SHORT_PX);
    updateSwipeUnderlay(rowSwipe, tx);
  }}, {{passive: false}});
  swipeHost.addEventListener('touchend', () => finishRowSwipe(false), {{passive: true}});
  swipeHost.addEventListener('touchcancel', () => finishRowSwipe(true), {{passive: true}});
  swipeHost.addEventListener('dragstart', (e) => {{
    if (lb.hidden) e.preventDefault();
  }});
  swipeHost.addEventListener('mousedown', (e) => {{
    if (e.button !== 0 || !lb.hidden) return;
    if (e.target instanceof Element && e.target.closest('button,input,select,textarea')) return;
    const tr = e.target instanceof Element ? e.target.closest('[data-item-path]') : null;
    if (!tr) return;
    e.preventDefault();
    rowSwipe = {{tr, startX: e.clientX, startY: e.clientY, dx: 0, dir: '', locked: false, mouse: true}};
  }});
}}
function finishRowSwipe(cancelled) {{
  if (!rowSwipe) return;
  const {{tr, dx, dir, locked}} = rowSwipe;
  rowSwipe = null;
  hideSwipeUnderlay();
  if (!locked) return;
  suppressSwipeClickUntil = Date.now() + 400;
  tr.classList.remove('swiping-right', 'swiping-left', 'swiping-ready');
  tr.style.transition = 'transform .22s cubic-bezier(.22,.85,.32,1)';
  tr.style.transform = '';
  setTimeout(() => {{ tr.style.transition = ''; }}, 240);
  if (!cancelled && Math.abs(dx) >= SWIPE_SHORT_PX) {{
    if (dir === 'right') jumpToEnclosingFolder(tr.dataset.itemPath || '', tr, Math.abs(dx) >= SWIPE_DEEP_PX);
    else if (dir === 'left') toggleLocalCollapseFromSwipe(tr.dataset.itemPath || '', Math.abs(dx));
  }}
}}
window.addEventListener('mousemove', (e) => {{
  if (!rowSwipe || !rowSwipe.mouse) return;
  const dx = e.clientX - rowSwipe.startX;
  const dy = e.clientY - rowSwipe.startY;
  if (!rowSwipe.locked) {{
    if (Math.hypot(dx, dy) < 12) return;
    if (Math.abs(dy) > Math.abs(dx) * 0.8) {{
      rowSwipe = null;
      return;
    }}
    rowSwipe.dir = dx > 0 ? 'right' : 'left';
    if (rowSwipe.dir === 'left' && !canFoldItems()) {{
      rowSwipe = null;
      return;
    }}
    rowSwipe.locked = true;
    initSwipeUnderlay(rowSwipe);
    rowSwipe.tr.style.transition = 'none';
    rowSwipe.tr.classList.add(rowSwipe.dir === 'right' ? 'swiping-right' : 'swiping-left');
  }}
  e.preventDefault();
  rowSwipe.dx = rowSwipe.dir === 'right' ? Math.max(0, dx) : Math.min(0, dx);
  const mag = Math.min(Math.abs(rowSwipe.dx) * 0.62, 132);
  const tx = rowSwipe.dir === 'right' ? mag : -mag;
  rowSwipe.tr.style.transform = 'translateX(' + tx.toFixed(1) + 'px)';
  rowSwipe.tr.classList.toggle('swiping-ready', Math.abs(rowSwipe.dx) >= SWIPE_SHORT_PX);
  updateSwipeUnderlay(rowSwipe, tx);
}});
window.addEventListener('mouseup', () => {{
  if (rowSwipe && rowSwipe.mouse) finishRowSwipe(false);
}});

rowsBody.addEventListener('dblclick', (e) => {{
  if (viewMode !== 'list' || !lb.hidden) return;
  if (e.target instanceof Element && e.target.closest('button,a.dl,.rel-sub a')) return;
  const tr = e.target instanceof Element ? e.target.closest('tr[data-item-path]') : null;
  if (!tr || tr.dataset.isDir === '1') return;
  e.preventDefault();
  selectRowByPath(tr.dataset.itemPath, false);
  openRowElement(tr);
}});
rowsBody.addEventListener('click', async (e) => {{
  if (Date.now() < suppressSwipeClickUntil) {{
    e.preventDefault();
    e.stopPropagation();
    return;
  }}
  const unlblBtn = e.target.closest('button[data-unlabel-id]');
  if (unlblBtn && labelMgr) {{
    e.preventDefault();
    e.stopPropagation();
    labelMgr.toggleItem(unlblBtn.dataset.unlabelPath, unlblBtn.dataset.unlabelId, false).catch(() => {{}});
    return;
  }}
  const pillBtn = e.target.closest('button[data-filter-label]');
  if (pillBtn && labelMgr) {{
    e.preventDefault();
    e.stopPropagation();
    labelMgr.addFilterLabel(pillBtn.dataset.filterLabel);
    return;
  }}
  const favBtn = e.target.closest('button.fav-act');
  if (favBtn && labelMgr) {{
    e.preventDefault();
    e.stopPropagation();
    const p = favBtn.dataset.favPath;
    if (p) {{
      const want = !labelMgr.isDirectlyFavorited(p);
      labelMgr.toggleItem(p, labelMgr.FAVORITES_ID, want).catch(() => {{}});
    }}
    return;
  }}
  const lblBtn = e.target.closest('button.lbl-act');
  if (lblBtn && labelMgr) {{
    e.preventDefault();
    e.stopPropagation();
    labelMgr.openItemDialog(lblBtn.dataset.lblPath, lblBtn.dataset.lblTitle);
    return;
  }}
  const foldBtn = e.target.closest('button.fold-btn');
  if (foldBtn) {{
    e.preventDefault();
    e.stopPropagation();
    const tr = foldBtn.closest('tr[data-item-path]');
    if (tr) selectRowByPath(tr.dataset.itemPath, false);
    toggleFolderCollapse(foldBtn.dataset.fold, tr ? tr.dataset.itemPath : '');
    return;
  }}
  const btn = e.target.closest('button.hide-act');
  if (!btn) {{
    if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (e.target instanceof Element && e.target.closest('a.dl,.rel-sub a,button')) return;
    const tr = e.target instanceof Element ? e.target.closest('tr[data-item-path]') : null;
    if (!tr) return;
    if (tr.dataset.currentFolder === '1') {{
      selectRowByPath(tr.dataset.itemPath, false);
      return;
    }}
    // In recursive or filter mode, tapping/clicking the folder icon, triangle, or row body collapses/expands it;
    // tapping the actual folder name link navigates into the folder.
    const folderNameLink = e.target instanceof Element ? e.target.closest('a.row-title') : null;
    if (canFoldItems() && tr.dataset.isDir === '1' && tr.dataset.itemRel && !folderNameLink) {{
      e.preventDefault();
      e.stopPropagation();
      selectRowByPath(tr.dataset.itemPath, false);
      toggleFolderCollapse(tr.dataset.itemRel, tr.dataset.itemPath);
      return;
    }}
    // If user clicked directly on a link inside the row, let the link handler run after selecting
    if (e.target instanceof Element && e.target.closest('a[href]')) {{
      selectRowByPath(tr.dataset.itemPath, false);
      return;
    }}
    if (window.getSelection && String(window.getSelection()).length > 0) return;
    // On desktop (fine pointer), clicking empty row whitespace selects the row rather than opening the viewer;
    // clicking the thumbnail/title link or pressing Enter opens it. On touch devices, tapping anywhere opens it.
    if (!window.matchMedia('(pointer:coarse)').matches) {{
      selectRowByPath(tr.dataset.itemPath, false);
      return;
    }}
    e.preventDefault();
    openRowElement(tr);
    return;
  }}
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
  if (!resp.ok) return;
  const nextHidden = !currentlyHidden;
  const norm = relPath.replace(/^\\/+|\\/+$/g, '');
  const matchesHiddenPath = (p) => {{
    const np = String(p || '').replace(/^\\/+|\\/+$/g, '');
    return np === norm || np.startsWith(norm + '/');
  }};
  if (nextHidden && !UNLOCKED) {{
    for (const arr of [INITIAL_ITEMS, rawItems, activeItems, recursiveCatalog].filter(Boolean)) {{
      for (let i = arr.length - 1; i >= 0; i--) {{
        if (matchesHiddenPath(arr[i].path)) arr.splice(i, 1);
      }}
    }}
    let removedRendered = 0;
    for (const tr of [...rowsBody.querySelectorAll('tr[data-item-path]')]) {{
      if (matchesHiddenPath(tr.dataset.itemPath)) {{ tr.remove(); removedRendered++; }}
    }}
    for (const card of [...gridEl.querySelectorAll('a.card[data-item-path]')]) {{
      if (matchesHiddenPath(card.dataset.itemPath)) card.remove();
    }}
    rendered = Math.max(0, rendered - removedRendered);
    if (activeItems.length === 0) {{
      rowsBody.insertAdjacentHTML('beforeend', '<tr><td colspan="4" class="empty">No matching items</td></tr>');
      gridEl.insertAdjacentHTML('beforeend', '<p class="empty">No matching items</p>');
    }}
    sentinel.hidden = rendered >= activeItems.length;
    updateSummary();
  }} else {{
    for (const arr of [INITIAL_ITEMS, rawItems, activeItems, recursiveCatalog].filter(Boolean)) {{
      for (const it of arr) {{
        if (matchesHiddenPath(it.path)) it.is_hidden = nextHidden;
      }}
    }}
    for (const tr of rowsBody.querySelectorAll('tr[data-item-path]')) {{
      if (!matchesHiddenPath(tr.dataset.itemPath)) continue;
      tr.classList.toggle('is-hidden', nextHidden);
      const b = tr.querySelector('button.hide-act');
      if (b) {{
        b.dataset.currentlyHidden = nextHidden ? '1' : '0';
        b.title = nextHidden ? 'Private — click to make public' : 'Make private (hide in MediaServe)';
        b.textContent = nextHidden ? '🔒' : '🔓';
      }}
      const tag = tr.querySelector('.hid-tag');
      if (nextHidden && !tag) {{
        const nameLink = tr.querySelector('td.name .row-main > div > a');
        if (nameLink) nameLink.insertAdjacentHTML('afterend', '<span class="hid-tag">🔒 Private</span>');
      }} else if (!nextHidden && tag) {{
        tag.remove();
      }}
    }}
    for (const card of gridEl.querySelectorAll('a.card[data-item-path]')) {{
      if (!matchesHiddenPath(card.dataset.itemPath)) continue;
      card.classList.toggle('is-hidden', nextHidden);
      const tag = card.querySelector('.hid-tag');
      if (nextHidden && !tag) {{
        const ct = card.querySelector('.ctitle');
        if (ct) ct.insertAdjacentHTML('beforeend', '<span class="hid-tag">🔒 Private</span>');
      }} else if (!nextHidden && tag) {{
        tag.remove();
      }}
    }}
  }}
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

    def _serve_player(self, path: Path, rel_p: str, prefix: str, head_only: bool, autoplay: bool = True) -> None:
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
<html lang="en" data-accent="{html.escape(self.server.config.accent_color)}">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<title>{title}</title>
<link rel="manifest" href="{html.escape(prefix)}manifest.webmanifest">
<link rel="icon" type="image/png" href="{html.escape(prefix)}favicon.png?v=3">
<link rel="apple-touch-icon" href="{html.escape(prefix)}apple-touch-icon.png?v=3">
<style>
:root{{color-scheme:dark;--bg:#131110;--panel:rgba(22,20,18,.84);--ink:#f4efe9;--muted:#9e958b;--accent:#d4836a;--border:rgba(255,255,255,.14);--specular:rgba(255,255,255,.10)}}
:root[data-accent="ocean"]{{--accent:#6aaad0}}
:root[data-accent="sage"]{{--accent:#7db896}}
:root[data-accent="amber"]{{--accent:#d9a45b}}
:root[data-accent="indigo"]{{--accent:#8e93e0}}
:root[data-accent="slate"]{{--accent:#94a3b8}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;min-height:100dvh;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif;display:flex;flex-direction:column;-webkit-font-smoothing:antialiased}}
header{{display:flex;justify-content:space-between;align-items:center;gap:.8rem;flex-wrap:wrap;padding:max(.7rem,calc(env(safe-area-inset-top) + .45rem)) max(1.1rem,env(safe-area-inset-right)) .7rem max(1.1rem,env(safe-area-inset-left));background:var(--panel);backdrop-filter:blur(22px) saturate(160%);-webkit-backdrop-filter:blur(22px) saturate(160%);border-bottom:1px solid var(--border);box-shadow:inset 0 1px 0 var(--specular)}}
h1{{margin:0;font-size:1.02rem;font-weight:600;word-break:break-word}}
.actions{{display:flex;gap:.55rem;flex-wrap:wrap}}
a.btn{{color:var(--ink);background:rgba(255,255,255,.07);border:1px solid var(--border);box-shadow:inset 0 1px 0 var(--specular);border-radius:10px;padding:.38rem .78rem;text-decoration:none;font-size:.86rem;font-weight:500}}
a.btn:hover{{border-color:var(--accent);color:var(--accent)}}
main{{flex:1;display:grid;place-items:center;padding:1rem max(1rem,env(safe-area-inset-right)) max(1.25rem,env(safe-area-inset-bottom)) max(1rem,env(safe-area-inset-left))}}
video{{max-width:100%;max-height:calc(100dvh - 5.5rem);width:auto;height:auto;background:#000;border-radius:10px;box-shadow:0 12px 36px rgba(0,0,0,.45)}}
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
<video id="player" controls {"autoplay " if autoplay else ""}playsinline hidden></video>
</main>
<script>
'use strict';
const status = document.getElementById('status');
const player = document.getElementById('player');
const AUTOPLAY = {json.dumps(autoplay)};
fetch({json.dumps(prepare_url)}, {{cache: 'no-store'}})
  .then(async (r) => {{
    const data = await r.json().catch(() => ({{}}));
    if (!r.ok || !data.stream) throw new Error(data.error || 'Transcode failed.');
    status.hidden = true;
    player.src = data.stream;
    player.hidden = false;
    if (AUTOPLAY) player.play().catch(() => {{}});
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
