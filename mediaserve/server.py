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
            body = render_admin_html(str(self.server.config_path), bool(cache_mod.FFMPEG_BIN), app_prefix=app_prefix).encode("utf-8")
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
<html lang="en">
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
            self._send_json(200, {"results": [], "truncated": False, "indexing": True}, head_only=head_only)
            return
        max_results = 2000
        matched: list[tuple[Any, str, bool, list[str], list[str]]] = []
        truncated = False
        for te in snapshot:
            if base_prefix:
                if not te.rel_clean.startswith(base_prefix):
                    continue
                rel_from_base = te.rel_clean[base_prefix_len:]
            else:
                rel_from_base = te.rel_clean
            if not show_hidden and te.is_dot:
                continue
            if hide_empty_dirs:
                if te.is_dir and not te.has_media:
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
            matched.append((te, rel_from_base, item_hidden, direct_lbls, inherited_lbls))
            if sort_by == "name" and len(matched) > max_results * 2:
                # Keep plenty of headroom before final preorder sort, or collect all for accurate sort
                pass

        def _preorder_key_m(m: tuple[Any, str, bool, list[str], list[str]]) -> list[tuple[int, str]]:
            te_m, rel_b = m[0], m[1]
            parts = rel_b.lower().split("/")
            if te_m.is_dir:
                return [(1, p) for p in parts]
            return [(1, p) for p in parts[:-1]] + [(0, parts[-1])]

        reverse = order == "desc"
        if sort_by == "size":
            for m in matched:
                m[0].ensure_stat()
            matched.sort(key=lambda m: (not m[0].is_dir, m[0].size, m[1].lower()), reverse=reverse)
        elif sort_by == "mtime":
            for m in matched:
                m[0].ensure_stat()
            matched.sort(key=lambda m: (not m[0].is_dir, m[0].mtime_ts, m[1].lower()), reverse=reverse)
        else:
            matched.sort(key=_preorder_key_m, reverse=reverse)

        if len(matched) > max_results:
            truncated = True
            matched = matched[:max_results]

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
        open_lock_html = (
            '<button id="open-lock-btn" class="btn" type="button" title="Lock this root (require password to reopen)">🔒 Lock Root</button>'
            if rt.config.access_passcode_hash
            else ""
        )
        local_nav_html = (
            f'<a class="btn" href="{html.escape(ap)}/_admin" title="MediaServe Admin, Roots &amp; Settings">⚙ Admin</a>'
            if can_admin
            else ""
        )
        hidden_only_btn_html = (
            '<button id="hidden-only-btn" class="btn" type="button" aria-pressed="false" '
            'title="Show only private/hidden items (or type is:hidden)">🔒 Private</button>'
            if unlocked
            else ""
        )
        title_path = f"{rt.config.label}/{decoded_rel}" if decoded_rel else rt.config.label
        ls_prefix = f"ms.{rt.config.slug}."

        page = f"""<!doctype html>
<html lang="en">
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
:root{{color-scheme:light dark;--paper:#faf8f3;--ink:#252019;--muted:#60554b;--accent:#873a30;--line:#ded6c9;--border:#b7a797;--field:#fffdf8;--hover:#f2ece0}}
@media(prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--paper:#181512;--ink:#ece4d8;--muted:#a99d8e;--accent:#d97b6c;--line:#332c25;--border:#54493e;--field:#221e1a;--hover:#2a241e}}}}
:root[data-theme="light"]{{color-scheme:light;--paper:#faf8f3;--ink:#252019;--muted:#60554b;--accent:#873a30;--line:#ded6c9;--border:#b7a797;--field:#fffdf8;--hover:#f2ece0}}
:root[data-theme="dark"]{{color-scheme:dark;--paper:#181512;--ink:#ece4d8;--muted:#a99d8e;--accent:#d97b6c;--line:#332c25;--border:#54493e;--field:#221e1a;--hover:#2a241e}}
*{{box-sizing:border-box}}
html,body{{overflow-x:clip;max-width:100%}}
body{{margin:0;background:var(--paper);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif}}
main{{max-width:68rem;margin:0 auto;padding:.75rem 1.25rem 3rem;transition:max-width .18s ease}}
main.grid-wide{{max-width:min(96vw,112rem)}}
.top-chrome{{position:sticky;top:0;z-index:50;background:var(--paper);padding:.5rem 0 .45rem;margin:-.5rem 0 .5rem;transition:transform .22s ease,box-shadow .22s ease}}
.top-chrome.stuck{{box-shadow:0 4px 14px rgba(0,0,0,.09)}}
.top-chrome.nav-hidden{{transform:translateY(calc(-100% - 4px));pointer-events:none}}
header{{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:.6rem;border-bottom:2px solid var(--line);padding-bottom:.6rem;margin-bottom:.55rem}}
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
.btn{{font:inherit;font-size:.86rem;color:var(--ink);background:var(--field);border:1px solid var(--border);border-radius:4px;padding:.32rem .68rem;text-decoration:none;cursor:pointer}}
.btn:hover{{border-color:var(--accent);color:var(--accent)}}
.btn[aria-pressed="true"]{{background:var(--accent);border-color:var(--accent);color:#fff}}
.btn.danger{{color:var(--accent)}}
.subbar{{display:flex;justify-content:space-between;align-items:center;gap:.65rem;flex-wrap:wrap;margin-bottom:0}}
.subbar-left{{display:flex;align-items:center;gap:.65rem;flex-wrap:wrap}}
.thumb-ctrl{{display:inline-flex;align-items:center;gap:.35rem;background:var(--field);border:1px solid var(--border);border-radius:4px;padding:.18rem .45rem;font-size:.82rem;color:var(--muted)}}
.thumb-ctrl[hidden]{{display:none}}
.thumb-ctrl button{{border:0;background:transparent;color:var(--ink);font:inherit;font-size:.95rem;line-height:1;padding:.15rem .35rem;border-radius:3px;cursor:pointer}}
.thumb-ctrl button:hover:not(:disabled){{background:var(--hover);color:var(--accent)}}
.thumb-ctrl button:disabled{{opacity:.35;cursor:default}}
.thumb-ctrl input[type="range"]{{width:6.5rem;accent-color:var(--accent);cursor:pointer;margin:0}}
.thumb-ctrl .thumb-sz-val{{font-variant-numeric:tabular-nums;min-width:2.8rem;text-align:right;font-size:.78rem}}
@media(pointer:coarse){{.thumb-ctrl button{{min-width:2rem;min-height:2rem}}.thumb-ctrl input[type="range"]{{width:7.5rem;height:1.8rem}}}}
.meta{{font-size:.84rem;color:var(--muted);display:flex;gap:.65rem;align-items:center;flex-wrap:wrap}}
table{{--list-thumb:48px;width:100%;border-collapse:collapse;background:var(--field);border:1px solid var(--line);border-radius:6px;overflow:hidden}}
th,td{{padding:.42rem .75rem;text-align:left;border-bottom:1px solid var(--line);vertical-align:middle}}
th{{font-size:.8rem;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);background:var(--paper)}}
th button{{background:none;border:0;color:inherit;font:inherit;text-transform:inherit;letter-spacing:inherit;cursor:pointer;padding:0}}
th button:hover{{color:var(--accent)}}
tbody tr[data-item-path]{{cursor:pointer}}
tbody tr:hover{{background:var(--hover)}}
tbody tr.selected{{background:var(--hover);outline:2px solid var(--accent);outline-offset:-2px}}
tbody tr:last-child td{{border-bottom:0}}
td.name .row-main{{display:inline-flex;align-items:center;gap:.55rem;word-break:break-word}}
td.name .row-main.nested{{border-left:2px solid var(--line);padding-left:.5rem}}
button.fold-btn{{background:none;border:0;color:var(--muted);cursor:pointer;font:inherit;font-size:1.25rem;line-height:1;min-width:2.2rem;min-height:2.2rem;padding:0;border-radius:5px;flex:none;display:inline-grid;place-items:center}}
button.fold-btn:hover,button.fold-btn:active{{color:var(--accent);background:var(--hover)}}
@media(pointer:coarse){{button.fold-btn{{min-width:2.75rem;min-height:2.75rem;font-size:1.5rem}}}}
td.name a{{color:var(--ink);text-decoration:none}}
td.name a:hover{{color:var(--accent);text-decoration:underline}}
.ico{{flex:none;width:var(--list-thumb,48px);text-align:center;font-size:clamp(1.15rem,calc(var(--list-thumb,48px) * 0.45),3rem)}}
.thumb-box{{flex:none;position:relative;width:var(--list-thumb,48px);height:var(--list-thumb,48px);border-radius:5px;background:var(--paper);border:1px solid var(--line);overflow:hidden;display:grid;place-items:center;font-size:clamp(1.1rem,calc(var(--list-thumb,48px) * 0.42),2.8rem)}}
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
.grid{{--thumb-min:170px;--thumb-gap:.85rem;display:grid;grid-template-columns:repeat(auto-fill,minmax(min(var(--thumb-min),100%),1fr));gap:var(--thumb-gap)}}
.grid[hidden],table[hidden]{{display:none}}
.card{{display:flex;flex-direction:column;gap:.4rem;text-decoration:none;color:var(--ink);background:var(--field);border:1px solid var(--line);border-radius:6px;padding:.45rem;overflow:hidden;content-visibility:auto;contain-intrinsic-size:auto calc(var(--thumb-min) * 0.75 + 2.8rem)}}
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
.lb-bar{{position:absolute;bottom:0;left:0;right:0;z-index:3;display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:.55rem .75rem;padding:.65rem max(1rem,env(safe-area-inset-right)) max(.65rem,env(safe-area-inset-bottom)) max(1rem,env(safe-area-inset-left));background:#161412e6;backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);border-top:1px solid #ffffff1a;font-size:.9rem;transition:opacity .22s ease,transform .22s ease}}
.lb.chrome-hidden .lb-bar{{opacity:0;transform:translateY(100%);pointer-events:none}}
.lb.chrome-hidden .lb-nav,.lb.chrome-hidden .lb-close-top{{opacity:0;pointer-events:none}}
.lb-close-top{{position:absolute;top:max(.75rem,env(safe-area-inset-top));right:max(.75rem,env(safe-area-inset-right));z-index:5;width:3.1rem;height:3.1rem;border-radius:999px;border:1px solid #ffffff38;background:#161412cc;backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);color:#fff;font:600 1.55rem/1 -apple-system,BlinkMacSystemFont,system-ui,sans-serif;display:grid;place-items:center;cursor:pointer;transition:opacity .22s ease,background .15s ease}}
.lb-close-top:hover,.lb-close-top:active{{background:#161412f2;border-color:#fff}}
#lb-close{{min-width:2.85rem;min-height:2.55rem;font-size:1.3rem;font-weight:600;padding:.25rem .72rem}}
@media(pointer:coarse){{.lb-close-top{{width:3.4rem;height:3.4rem;font-size:1.7rem}}#lb-close{{min-width:3.15rem;min-height:2.85rem;font-size:1.45rem}}}}
.lb-title{{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:8rem;flex:1;user-select:text;-webkit-user-select:text;cursor:text}}
.lb-count{{color:#b8afa3;font-variant-numeric:tabular-nums;white-space:nowrap}}
.lb-acts{{display:flex;flex-wrap:wrap;align-items:center;gap:.45rem}}
.lb-acts a,.lb-acts button,.lb-acts select{{color:#f5efe6;background:#ffffff14;border:1px solid #ffffff2a;border-radius:4px;padding:.28rem .6rem;font:inherit;font-size:.84rem;text-decoration:none;cursor:pointer}}
.lb-acts select{{padding:.28rem .42rem;background-color:#262320}}
.lb-acts a:hover,.lb-acts button:hover,.lb-acts select:hover{{background:#ffffff26;border-color:#fff}}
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
@media(pointer:coarse){{.lb-acts a,.lb-acts button,.lb-acts select{{min-height:2.35rem;padding:.38rem .72rem;font-size:.9rem}}.lb-acts select{{padding:.38rem .52rem}}}}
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
.lbl-sel{{font:inherit;font-size:.84rem;color:var(--ink);background:var(--field);border:1px solid var(--border);border-radius:4px;padding:.28rem .5rem;cursor:pointer}}
.active-lbl-chips{{display:flex;flex-wrap:wrap;align-items:center;gap:.4rem;margin-top:.45rem}}
.active-lbl-chips[hidden]{{display:none}}
.active-lbl-chip,.lbl-mode-btn{{font:inherit;font-size:.8rem;color:var(--ink);background:var(--hover);border:1px solid var(--border);border-radius:999px;padding:.16rem .6rem;cursor:pointer}}
.active-lbl-chip:hover,.lbl-mode-btn:hover{{border-color:var(--accent);color:var(--accent)}}
.search-tips{{margin-top:.3rem;font-size:.8rem;color:var(--muted)}}
.search-tips summary{{cursor:pointer;display:inline-block;color:var(--accent);user-select:none}}
.search-tips-grid{{display:flex;flex-wrap:wrap;gap:.35rem .5rem;margin-top:.35rem;align-items:center}}
.search-tip-chip{{font:12px/1.2 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--ink);background:var(--field);border:1px solid var(--line);border-radius:4px;padding:.18rem .48rem;cursor:pointer}}
.search-tip-chip:hover{{border-color:var(--accent);color:var(--accent)}}
.item-labels{{display:flex;flex-wrap:wrap;gap:.28rem;margin-top:.28rem}}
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
button.fav-act[aria-pressed="true"]{{color:var(--accent)}}
button.hide-act[data-currently-hidden="1"]{{color:var(--accent)}}
button.fav-act:hover,button.lbl-act:hover,button.hide-act:hover,a.dl:hover{{color:var(--accent);background:var(--hover);border-color:var(--line)}}
@media(pointer:coarse){{button.fav-act,button.lbl-act,button.hide-act,a.dl{{min-width:2.55rem;min-height:2.55rem;font-size:1.3rem}}.lbl-pill{{font-size:.8rem;padding:.14rem .52rem}}.lbl-pill-x{{font-size:1rem;padding:.05rem .22rem}}}}
td.act,th.act{{width:9.5rem}}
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
@media(max-width:640px){{main{{padding:.85rem .7rem 2.5rem}}th.mtime,td.mtime,th.size,td.size{{display:none}}th,td{{padding:.48rem .45rem}}td.act,th.act{{width:6.2rem}}.lb-nav{{width:2.4rem;height:3.2rem;font-size:1.6rem}}}}
</style>
<script>(function(){{try{{var t=localStorage.getItem('ms.theme');if(t==='light'||t==='dark')document.documentElement.dataset.theme=t;}}catch(e){{}}}})();</script>
<main>
<div id="top-chrome" class="top-chrome">
<header>
<nav class="crumbs" aria-label="Breadcrumb">{" <span class='sep'>/</span> ".join(crumbs)}</nav>
<div class="controls">
<span class="filter-wrap"><input id="filter" type="search" placeholder="Search files &amp; labels… (e.g. label:fav ext:mp4)" title='Supports: "exact phrase", OR, NOT, -exclude, (grouping), label:, ext:, type:, path:, is:hidden, is:labeled, is:fav' autocomplete="off" aria-label="Search files and labels"><button id="filter-clear" class="filter-clear" type="button" aria-label="Clear search" title="Clear search (Esc)" hidden>✕</button></span>
<button id="rec-btn" class="btn" type="button" aria-pressed="false" title="Include all subfolders (persists across folders)">Recursive</button>
<div class="vtoggle" role="group" aria-label="View mode">
<button id="v-list" type="button" aria-pressed="true">List</button>
<button id="v-grid" type="button" aria-pressed="false">Grid</button>
</div>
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
{hidden_only_btn_html}
<button id="fav-only-btn" class="btn" type="button" aria-pressed="false" title="Show Favorites">☆ Favorites</button>
<select id="label-filter-sel" class="lbl-sel" aria-label="Filter by label"><option value="">🏷 Filter label…</option></select>
<button id="open-label-mgr" class="btn" type="button" title="Create, rename, delete, or backup labels">🏷 Manage</button>
<div id="thumb-ctrl" class="thumb-ctrl" role="group" aria-label="Thumbnail size">
<button id="thumb-dec" type="button" title="Smaller thumbnails" aria-label="Smaller thumbnails">−</button>
<input id="thumb-range" type="range" min="110" max="420" step="10" value="170" aria-label="Thumbnail size">
<button id="thumb-inc" type="button" title="Larger thumbnails" aria-label="Larger thumbnails">+</button>
<span id="thumb-val" class="thumb-sz-val">170px</span>
</div>
</div>
<div class="meta"><span id="summary">Loading…</span> <output id="unmount-status" role="status" aria-live="polite"></output></div>
</div>
<div id="active-label-chips" class="active-lbl-chips" aria-label="Active label filters" hidden></div>
<details class="search-tips">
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
<div id="lb" class="lb" role="dialog" aria-modal="true" aria-label="Media viewer" hidden>
<button id="lb-close-top" class="lb-close-top" type="button" aria-label="Close">✕</button>
<div class="lb-bar">
<span id="lb-title" class="lb-title"></span>
<span id="lb-pills" class="lb-pills"></span>
<span id="lb-count" class="lb-count"></span>
<div class="lb-acts">
<button id="lb-zout" type="button" title="Zoom out (-)">−</button>
<button id="lb-zoom" type="button" aria-pressed="false" title="Toggle 2× zoom (Z)">🔍 100%</button>
<button id="lb-zin" type="button" title="Zoom in (+)">+</button>
<span id="lb-slide-grp" class="lb-slide-grp">
<button id="lb-slide" type="button" aria-pressed="false" title="Toggle slideshow (Space)">▶ Slide</button>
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
<button id="lb-shuffle" type="button" aria-pressed="false" title="Random slide order (R)">🔀</button>
<button id="lb-fav" type="button" aria-pressed="false" title="Toggle Favorite (S)">☆</button>
<button id="lb-lbl" type="button" title="Edit labels (L)">🏷 Label</button>
<button id="lb-fs" type="button" aria-pressed="false" title="Fullscreen (F)">⛶</button>
<button id="lb-share" type="button" title="Share MediaServe link">⤴ Share</button>
<a id="lb-raw" target="_blank" rel="noopener">↗ Raw</a>
<a id="lb-dl">⬇ Download</a>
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
<script src="{html.escape(prefix)}labels-ui.js"></script>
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
const UNLOCKED = {json.dumps(unlocked)};
const BATCH = 80;

const mainEl = document.querySelector('main');
const topChrome = document.getElementById('top-chrome');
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
const vList = document.getElementById('v-list');
const vGrid = document.getElementById('v-grid');
const hiddenOnlyBtn = document.getElementById('hidden-only-btn');
const typeButtons = [...document.querySelectorAll('#type-pills button[data-type]')];
const sortButtons = [...document.querySelectorAll('th button[data-sort]')];

const TYPE_KEYS = ['images', 'videos', 'folders'];
const THUMB_MIN_PX = 110;
const THUMB_MAX_PX = 420;
const THUMB_HIRES_PX = 200;
const LIST_THUMB_MIN_PX = 40;
const LIST_THUMB_MAX_PX = 240;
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
const COLLAPSED_STORAGE_KEY = LS_PREFIX + 'collapsed:' + CUR_DIR;
let collapsedDirs = new Set();
let selectedPath = '';
let rendered = 0;
let isTruncated = false;
let recAbort = null;
let filterTimer = null;

function saveCollapsedDirs() {{
  try {{
    const arr = [...collapsedDirs];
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
    collapsedDirs = new Set(savedCollapsed.filter((s) => typeof s === 'string' && s.length > 0));
  }}
  const urlSortParams = new URLSearchParams(location.search);
  if (!urlSortParams.has('sort')) {{
    const savedSort = JSON.parse(localStorage.getItem(LS_PREFIX + 'sort') || 'null');
    if (savedSort && ['name', 'size', 'mtime'].includes(savedSort.by) && ['asc', 'desc'].includes(savedSort.order)) {{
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

function syncThumbCtrl() {{
  const isGrid = viewMode === 'grid';
  const minPx = isGrid ? THUMB_MIN_PX : LIST_THUMB_MIN_PX;
  const maxPx = isGrid ? THUMB_MAX_PX : LIST_THUMB_MAX_PX;
  const valPx = isGrid ? thumbSize : listThumbSize;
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
  thumbSize = Math.max(THUMB_MIN_PX, Math.min(THUMB_MAX_PX, Math.round(nextSize / 10) * 10));
  gridEl.style.setProperty('--thumb-min', thumbSize + 'px');
  gridEl.style.setProperty('--thumb-gap', thumbSize <= 140 ? '.55rem' : (thumbSize >= 280 ? '1rem' : '.8rem'));
  if (persist) {{
    try {{ localStorage.setItem(LS_PREFIX + 'thumbSize', String(thumbSize)); }} catch {{}}
  }}
  if (!prevHiRes && thumbSize >= THUMB_HIRES_PX) upgradeThumbsIn(gridEl);
  syncThumbCtrl();
}}

function applyListThumbSize(nextSize, persist = true) {{
  const prevHiRes = listThumbSize >= LIST_THUMB_HIRES_PX;
  listThumbSize = Math.max(LIST_THUMB_MIN_PX, Math.min(LIST_THUMB_MAX_PX, Math.round(nextSize / 10) * 10));
  listEl.style.setProperty('--list-thumb', listThumbSize + 'px');
  if (persist) {{
    try {{ localStorage.setItem(LS_PREFIX + 'listThumbSize', String(listThumbSize)); }} catch {{}}
  }}
  if (!prevHiRes && listThumbSize >= LIST_THUMB_HIRES_PX) upgradeThumbsIn(rowsBody);
  syncThumbCtrl();
}}

function syncToolbar() {{
  const isGrid = viewMode === 'grid';
  listEl.hidden = isGrid;
  gridEl.hidden = !isGrid;
  if (mainEl) mainEl.classList.toggle('grid-wide', isGrid);
  syncThumbCtrl();
  vList.setAttribute('aria-pressed', String(!isGrid));
  vGrid.setAttribute('aria-pressed', String(isGrid));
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

function preorderCompare(a, b) {{
  const ap = a.rel.toLowerCase().split('/');
  const bp = b.rel.toLowerCase().split('/');
  const n = Math.min(ap.length, bp.length);
  for (let i = 0; i < n; i++) {{
    const aIsDirSeg = a.is_dir || i < ap.length - 1;
    const bIsDirSeg = b.is_dir || i < bp.length - 1;
    if (aIsDirSeg !== bIsDirSeg) return aIsDirSeg ? 1 : -1;
    if (ap[i] !== bp[i]) return ap[i] < bp[i] ? -1 : 1;
  }}
  return ap.length - bp.length;
}}

function sortList(list) {{
  const rev = sortOrder === 'desc' ? -1 : 1;
  return list.slice().sort((a, b) => {{
    if (recursive && sortBy === 'name') return preorderCompare(a, b) * rev;
    if (a.is_dir !== b.is_dir) return (a.is_dir ? -1 : 1) * (sortOrder === 'desc' && sortBy === 'name' ? -1 : 1);
    if (sortBy === 'size') return ((a.size - b.size) || a.rel.localeCompare(b.rel)) * rev;
    if (sortBy === 'mtime') return (((a.mtime_ts || 0) - (b.mtime_ts || 0)) || a.rel.localeCompare(b.rel)) * rev;
    return a.rel.toLowerCase().localeCompare(b.rel.toLowerCase()) * rev;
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
      ? '<button type="button" class="hide-act" data-hide-path="' + escHtml(cp) + '" data-currently-hidden="' + (isHid ? '1' : '0') + '" title="' + (isHid ? 'Private — click to make public' : 'Make private (hide in MediaServe)') + '">' + (isHid ? '🔒' : '🔓') + '</button>'
      : '';
    const hidBadge = isHid ? '<span class="hid-tag">🔒 Private</span>' : '';
    rowsBody.insertAdjacentHTML('beforeend',
      '<tr class="cur-folder-row' + (isHid ? ' is-hidden' : '') + '" data-current-folder="1" data-item-path="' + escHtml(cp) + '" data-is-dir="1">' +
      '<td class="name"><div class="row-main"><span class="ico">📁</span><div class="name-col"><a href="' + escHtml(location.pathname) + '">' + escHtml(cn) + '/</a>' + hidBadge + lblPills + '</div></div></td>' +
      '<td class="size">—</td><td class="mtime">—</td><td class="act"><span class="act-grp">' + lblActs + hideBtn + '</span></td></tr>'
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
    const lead = tUrl
      ? '<span class="thumb-box loading"><span class="fallback-ico">' + it.icon + '</span><img class="lazy-thumb" src="' + escHtml(tUrl) + '" alt="" loading="lazy" decoding="async">' + vBadge + '</span>'
      : '<span class="ico">' + it.icon + '</span>';
    const cardMedia = gUrl
      ? '<div class="cthumb loading"><span class="fallback-ico">' + it.icon + '</span><img class="lazy-thumb" src="' + escHtml(gUrl) + '" alt="" loading="lazy" decoding="async">' + vBadge + '</div>'
      : '<div class="cthumb is-icon">' + it.icon + '</div>';
    const dl = it.is_dir ? '' : '<a class="dl" href="' + escHtml(rawHref) + '?download=1" title="Download">⬇</a>';
    const hideBtn = CAN_HIDE
      ? '<button type="button" class="hide-act" data-hide-path="' + escHtml(it.path) + '" data-currently-hidden="' + (it.is_hidden ? '1' : '0') + '" title="' + (it.is_hidden ? 'Private — click to make public' : 'Make private (hide in MediaServe)') + '">' + (it.is_hidden ? '🔒' : '🔓') + '</button>'
      : '';
    const hidBadge = it.is_hidden ? '<span class="hid-tag">🔒 Private</span>' : '';
    let subSpan = '';
    const hasTopFolder = shouldShowCurDirRow();
    let depth = hasTopFolder ? 1 : 0;
    if ((recursive || isRootSearchActive) && it.rel.includes('/')) {{
      const subDir = it.rel.slice(0, it.rel.lastIndexOf('/'));
      depth = Math.min(6, subDir.split('/').length + (hasTopFolder ? 1 : 0));
      const fullSubDir = it.path.slice(0, it.path.lastIndexOf('/'));
      const subHref = PREFIX + encPath(fullSubDir.replace(/^\\//, '')) + '/';
      subSpan = '<span class="rel-sub"><a href="' + escHtml(subHref) + '">' + escHtml(subDir) + '/</a></span>';
    }}
    const rowCls = depth > 0 ? 'row-main nested' : 'row-main';
    const rowStyle = depth > 0 ? ' style="margin-left:' + (depth * 1.1).toFixed(2) + 'rem"' : '';
    const trCls = (it.is_hidden ? 'is-hidden' : '') + (selectedPath && it.path === selectedPath ? ' selected' : '');
    const trAttrCls = trCls.trim() ? ' class="' + trCls.trim() + '"' : '';
    const cardCls = it.is_hidden ? 'card is-hidden' : 'card';
    const foldBtn = (recursive && it.is_dir)
      ? '<button type="button" class="fold-btn" data-fold="' + escHtml(it.rel) + '" aria-expanded="' + (collapsedDirs.has(it.rel) ? 'false' : 'true') + '" title="' + (collapsedDirs.has(it.rel) ? 'Expand folder (→)' : 'Collapse folder (←)') + '">' + (collapsedDirs.has(it.rel) ? '▸' : '▾') + '</button>'
      : '';
    const lblPills = labelMgr ? labelMgr.renderPillsHtml(it.path) : '';
    const lblActs = labelMgr ? labelMgr.renderRowButtonsHtml(it.path, it.name) : '';
    const cardFav = (labelMgr && labelMgr.isFavorited(it.path)) ? '<span class="card-fav-badge" aria-hidden="true">★</span>' : '';
    const cardMediaWithFav = cardFav ? cardMedia.replace('</div>', cardFav + '</div>') : cardMedia;
    rHtml.push(
      '<tr' + trAttrCls + ' data-item-path="' + escHtml(it.path) + '" data-item-rel="' + escHtml(it.rel) + '" data-is-dir="' + (it.is_dir ? '1' : '0') + '" data-name="' + escHtml(it.rel.toLowerCase()) + '"><td class="name"><div class="' + rowCls + '"' + rowStyle + '>' + foldBtn + '<a href="' + escHtml(href) + '"' + mAttr + '>' + lead + '</a><div class="name-col"><a href="' + escHtml(href) + '"' + mAttr + '>' + escHtml(it.name) + (it.is_dir ? '/' : '') + '</a>' + hidBadge + subSpan + lblPills + '</div></div></td>' +
      '<td class="size">' + (it.is_dir ? '—' : fmtSize(it.size)) + '</td><td class="mtime">' + escHtml(it.mtime) + '</td><td class="act"><span class="act-grp">' + lblActs + hideBtn + dl + '</span></td></tr>'
    );
    cHtml.push(
      '<a class="' + cardCls + '" data-item-path="' + escHtml(it.path) + '" data-name="' + escHtml(it.rel.toLowerCase()) + '" href="' + escHtml(href) + '"' + mAttr + ' title="' + escHtml(it.rel) + '">' +
      cardMediaWithFav + '<span class="ctitle">' + escHtml(recursive ? it.rel : it.name) + (it.is_dir ? '/' : '') + hidBadge + '</span>' + lblPills + '</a>'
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

function isCollapsedDescendant(rel, visibleDirRels) {{
  if (!recursive || !collapsedDirs.size) return false;
  for (const d of collapsedDirs) {{
    if (visibleDirRels && !visibleDirRels.has(d)) continue;
    if (rel.startsWith(d + '/')) return true;
  }}
  return false;
}}

function filterVisibleByCollapse() {{
  if (isRootSearchActive || !collapsedDirs.size || !recursive) return rawItems;
  const visibleDirRels = new Set();
  for (const it of rawItems) {{
    if (it.is_dir) visibleDirRels.add(it.rel);
  }}
  return rawItems.filter((it) => !isCollapsedDescendant(it.rel, visibleDirRels));
}}

function applyCollapseFilter() {{
  activeItems = filterVisibleByCollapse();
  rendered = 0;
  appendBatch();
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

function scrollToFirstMatchingAnchor(anchors) {{
  if (!anchors || !anchors.length) return;
  let matchIdx = -1;
  let matchPath = '';
  // 1. Try exact visible anchors first
  for (const p of anchors) {{
    const idx = activeItems.findIndex((it) => it.path === p);
    if (idx >= 0) {{ matchIdx = idx; matchPath = p; break; }}
  }}
  // 2. If hidden inside a collapsed folder, uncollapse ONLY its containing ancestor folder(s)
  if (matchIdx < 0 && recursive && !isRootSearchActive && collapsedDirs.size) {{
    for (const p of anchors) {{
      const rawIt = rawItems.find((it) => it.path === p);
      if (rawIt) {{
        let changed = false;
        for (const d of [...collapsedDirs]) {{
          if (rawIt.rel.startsWith(d + '/')) {{
            collapsedDirs.delete(d);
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

async function refreshList(preserveAnchor = false) {{
  const anchors = preserveAnchor ? captureVisibleAnchors() : null;
  syncToolbar();
  const q = filter.value.trim();
  const qAst = labelMgr ? labelMgr.parseSearchQuery(q) : null;
  const wantHiddenOnly = hiddenOnly;
  const activeLbls = labelMgr ? labelMgr.getActiveLabels() : [];
  const lblMode = labelMgr ? labelMgr.getLabelMode() : 'all';
  // Searches and label filters ALWAYS run across the entire root ('/')
  const hasSearchOrLabel = Boolean(q || activeLbls.length > 0);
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
    rawItems = sortList(filtered);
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
    const resp = await fetch(url, {{signal: recAbort.signal, cache: 'no-store'}});
    if (resp.status === 401) {{ location.reload(); return; }}
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();
    if (data.indexing) {{
      summaryEl.textContent = 'Indexing subfolders…';
      setTimeout(() => refreshList(preserveAnchor), 1500);
      return;
    }}
    isTruncated = Boolean(data.truncated);
    rawItems = data.results || [];
    if (isUnfiltered && !isTruncated && rawItems.length > 0) {{
      recursiveCatalog = rawItems.slice();
    }}
    if (labelMgr) labelMgr.registerItemsFinderTags(rawItems);
    applyCollapseFilter();
    if (preserveAnchor && anchors && anchors.length) scrollToFirstMatchingAnchor(anchors);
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

vList.addEventListener('click', () => {{
  const anchors = captureVisibleAnchors();
  viewMode = 'list';
  try {{ localStorage.setItem(LS_PREFIX + 'view', 'list'); }} catch {{}}
  syncToolbar();
  scrollToFirstMatchingAnchor(anchors);
}});
vGrid.addEventListener('click', () => {{
  const anchors = captureVisibleAnchors();
  viewMode = 'grid';
  try {{ localStorage.setItem(LS_PREFIX + 'view', 'grid'); }} catch {{}}
  syncToolbar();
  scrollToFirstMatchingAnchor(anchors);
}});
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
for (const b of sortButtons) {{
  b.addEventListener('click', () => {{
    const col = b.dataset.sort;
    sortOrder = (sortBy === col && sortOrder === 'asc') ? 'desc' : 'asc';
    sortBy = col;
    try {{ localStorage.setItem(LS_PREFIX + 'sort', JSON.stringify({{by: sortBy, order: sortOrder}})); }} catch {{}}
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
    if (y < 80 || activeInside) {{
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
  lbSlide.textContent = playing ? '⏸ Pause' : '▶ Slide';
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
function selectRowByPath(itemPath, scrollIntoView = false) {{
  selectedPath = itemPath || '';
  for (const prev of rowsBody.querySelectorAll('tr.selected')) prev.classList.remove('selected');
  if (!selectedPath) {{ saveGalleryScroll(); return null; }}
  const idx = activeItems.findIndex((it) => it.path === selectedPath);
  while (idx >= rendered && rendered < activeItems.length) appendBatch();
  let match = null;
  for (const tr of rowsBody.querySelectorAll('tr[data-item-path]')) {{
    if (tr.dataset.itemPath === selectedPath) {{ match = tr; break; }}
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
      if (r.top < curTopPad) {{
        window.scrollTo({{top: Math.max(0, window.scrollY + r.top - upTopPad), behavior: 'instant'}});
      }} else if (r.bottom > bottomPad) {{
        window.scrollTo({{top: Math.max(0, window.scrollY + r.bottom - bottomPad), behavior: 'instant'}});
      }}
    }}
  }}
  saveGalleryScroll();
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
  scrollSaveTimer = setTimeout(saveGalleryScroll, 240);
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
    lbFav.textContent = fav ? '★' : '☆';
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
  lbRaw.href = item.raw;
  lbDl.href = item.raw + '?download=1';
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
  lbItemsOrdered = collectVisibleMedia();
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
  if (isIosOrIpadOs() && lbItems[idx].kind === 'image') {{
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
  if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const a = event.target instanceof Element ? event.target.closest('a[href]') : null;
  if (!a) return;
  if (a.dataset.media) {{
    event.preventDefault();
    const tr = a.closest('tr[data-item-path]');
    if (tr) selectRowByPath(tr.dataset.itemPath, false);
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
  let beforeTop = null;
  if (anchorPath) {{
    for (const tr of rowsBody.querySelectorAll('tr[data-item-path]')) {{
      if (tr.dataset.itemPath === anchorPath) {{
        beforeTop = tr.getBoundingClientRect().top;
        break;
      }}
    }}
  }}
  const prevScrollY = window.scrollY;
  const prevRendered = rendered;
  const prevMinH = rowsBody.offsetHeight;
  suppressHoverSelectUntil = Date.now() + 350;
  if (collapsedDirs.has(rel)) collapsedDirs.delete(rel);
  else collapsedDirs.add(rel);
  saveCollapsedDirs();
  // Lock min-height briefly so clearing rowsBody never causes the browser to clamp scrollY
  if (prevMinH > 0) rowsBody.style.minHeight = prevMinH + 'px';
  activeItems = filterVisibleByCollapse();
  const idx = anchorPath ? activeItems.findIndex((it) => it.path === anchorPath) : -1;
  const targetRendered = Math.min(activeItems.length, Math.max(prevRendered, idx >= 0 ? idx + BATCH : BATCH));
  rendered = 0;
  while (rendered < targetRendered) appendBatch();
  if (rendered === 0) appendBatch();
  if (anchorPath && beforeTop !== null) {{
    for (const tr of rowsBody.querySelectorAll('tr[data-item-path]')) {{
      if (tr.dataset.itemPath === anchorPath) {{
        const afterTop = tr.getBoundingClientRect().top;
        const nextY = Math.max(0, window.scrollY + (afterTop - beforeTop));
        window.scrollTo({{top: nextY, behavior: 'instant'}});
        break;
      }}
    }}
  }} else {{
    window.scrollTo({{top: prevScrollY, behavior: 'instant'}});
  }}
  requestAnimationFrame(() => {{ rowsBody.style.minHeight = ''; }});
  if (anchorPath) selectRowByPath(anchorPath, false);
  else if (selectedPath) selectRowByPath(selectedPath, false);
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
        if (recursive && curItem.is_dir) {{
          if (collapsedDirs.has(curItem.rel)) {{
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
        if (recursive && curItem) {{
          if (curItem.is_dir && !collapsedDirs.has(curItem.rel)) {{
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
rowsBody.addEventListener('click', async (e) => {{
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
    // In recursive mode, tapping/clicking the folder icon, triangle, or row body collapses/expands it;
    // tapping the actual folder name link navigates into the folder.
    const folderNameLink = e.target instanceof Element ? e.target.closest('td.name .row-main > div > a[href]') : null;
    if (recursive && tr.dataset.isDir === '1' && tr.dataset.itemRel && !folderNameLink) {{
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
<html lang="en">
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
