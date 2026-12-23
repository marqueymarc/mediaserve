"""Localhost-only Admin UI HTML for creating and managing mediaserve roots."""
from __future__ import annotations

import html
import json
from . import __version__
from .cache import FFMPEG_INSTALL_HINT


def render_admin_html(
    config_path: str,
    ffmpeg_available: bool,
    app_prefix: str = "",
    accent_color: str = "brick",
) -> str:
    esc_cfg = html.escape(config_path)
    ap = app_prefix.rstrip("/")
    esc_accent = html.escape(accent_color or "brick")
    ffmpeg_banner = ""
    if not ffmpeg_available:
        ffmpeg_banner = (
            '<div class="notice">'
            '<strong>Optional dependency missing: <code>ffmpeg</code></strong> — '
            'Image &amp; PDF thumbnails and native MP4/MOV playback still work, but video thumbnails and legacy video transcoding '
            '(<code>.wmv</code>, <code>.rm</code>, <code>.avi</code>, <code>.mkv</code>) are paused. '
            f'Install with <code>{html.escape(FFMPEG_INSTALL_HINT)}</code> and restart MediaServe (it will be detected automatically).'
            '</div>'
        )
    return f"""<!doctype html>
<html lang="en" data-accent="{esc_accent}">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<title>MediaServe Admin</title>
<link rel="manifest" href="{html.escape(ap)}/manifest.webmanifest">
<link rel="icon" type="image/png" href="{html.escape(ap)}/favicon.png?v=3">
<link rel="apple-touch-icon" href="{html.escape(ap)}/apple-touch-icon.png?v=3">
<style>
:root{{color-scheme:light dark;--paper:#f8f6f2;--ink:#1c1916;--muted:#6e655c;--accent:#a64d36;--line:rgba(28,25,22,.10);--border:rgba(28,25,22,.18);--field:#ffffff;--hover:#f1ede6;--ok:#2f6f4e;--warn-bg:#fff6e5;--warn-border:#d9a441}}
@media(prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--paper:#131110;--ink:#f4efe9;--muted:#9e958b;--accent:#d4836a;--line:rgba(255,255,255,.09);--border:rgba(255,255,255,.16);--field:#1e1b19;--hover:#272320;--ok:#5fb989;--warn-bg:#2a2214;--warn-border:#8a6828}}}}
:root[data-theme="light"]{{color-scheme:light;--paper:#f8f6f2;--ink:#1c1916;--muted:#6e655c;--accent:#a64d36;--line:rgba(28,25,22,.10);--border:rgba(28,25,22,.18);--field:#ffffff;--hover:#f1ede6;--ok:#2f6f4e;--warn-bg:#fff6e5;--warn-border:#d9a441}}
:root[data-theme="dark"]{{color-scheme:dark;--paper:#131110;--ink:#f4efe9;--muted:#9e958b;--accent:#d4836a;--line:rgba(255,255,255,.09);--border:rgba(255,255,255,.16);--field:#1e1b19;--hover:#272320;--ok:#5fb989;--warn-bg:#2a2214;--warn-border:#8a6828}}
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
.accent-swatches{{display:inline-flex;flex-wrap:wrap;gap:.45rem;align-items:center}}
.accent-swatch{{display:inline-flex;align-items:center;gap:.38rem;padding:.28rem .65rem;border-radius:999px;border:1px solid var(--border);background:var(--paper);color:var(--ink);font-size:.82rem;cursor:pointer}}
.accent-swatch .sw-dot{{width:.78rem;height:.78rem;border-radius:999px;flex:none;box-shadow:inset 0 0 0 1px rgba(0,0,0,.18)}}
.accent-swatch[aria-pressed="true"]{{border-color:var(--accent);background:var(--hover);font-weight:600;box-shadow:0 0 0 1px var(--accent)}}
.admin-close-btn{{min-width:2.35rem;min-height:2.35rem;padding:0 .55rem;justify-content:center;font-size:1.15rem;font-weight:600;border-radius:999px}}
*{{box-sizing:border-box}}
html,body{{overflow-x:clip;max-width:100%}}
body{{margin:0;background:var(--paper);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif}}
main{{max-width:62rem;margin:0 auto;padding:max(1.4rem,calc(env(safe-area-inset-top) + .75rem)) max(1.25rem,env(safe-area-inset-right)) max(3rem,env(safe-area-inset-bottom)) max(1.25rem,env(safe-area-inset-left))}}
header{{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:baseline;gap:.75rem;border-bottom:2px solid var(--line);padding-bottom:.75rem;margin-bottom:1.1rem}}
h1{{margin:0;font-size:1.45rem;letter-spacing:-.02em}}
.ver{{font-size:.82rem;color:var(--muted);font-weight:400;margin-left:.4rem}}
.sub{{font-size:.84rem;color:var(--muted)}}
.notice{{background:var(--warn-bg);border:1px solid var(--warn-border);border-radius:6px;padding:.7rem .95rem;margin-bottom:1.1rem;font-size:.86rem}}
.notice code{{background:var(--paper);padding:.1rem .32rem;border-radius:3px}}
.grid2{{display:grid;grid-template-columns:1.25fr 1fr;gap:1.25rem;align-items:start}}
.crib-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:1rem;margin-top:.6rem}}
.crib-col h3{{margin:0 0 .35rem;font-size:.82rem;color:var(--accent);text-transform:uppercase;letter-spacing:.04em}}
.crib-list{{list-style:none;margin:0;padding:0;display:grid;gap:.28rem;font-size:.84rem}}
.crib-list li{{display:flex;justify-content:space-between;align-items:baseline;gap:.5rem;padding:.18rem 0;border-bottom:1px solid var(--line)}}
.crib-list li:last-child{{border-bottom:0}}
kbd{{display:inline-block;padding:.1rem .38rem;font:600 11.5px/1.2 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--ink);background:var(--hover);border:1px solid var(--border);border-radius:4px;white-space:nowrap}}
.pref-row{{display:flex;flex-wrap:wrap;align-items:center;gap:.75rem;margin-top:.45rem}}
.theme-pills{{display:inline-flex;border:1px solid var(--border);border-radius:4px;overflow:hidden;background:var(--paper)}}
.theme-pills button{{border:0;background:transparent;color:var(--muted);padding:.3rem .75rem;font-size:.84rem;cursor:pointer}}
.theme-pills button + button{{border-left:1px solid var(--border)}}
.theme-pills button[aria-pressed="true"]{{background:var(--accent);color:#fff;font-weight:600}}
@media(max-width:820px){{.grid2{{grid-template-columns:1fr}}}}
.panel{{background:var(--field);border:1px solid var(--line);border-radius:6px;padding:1rem 1.15rem}}
.panel h2{{margin:0 0 .8rem;font-size:1.05rem;border-bottom:1px solid var(--line);padding-bottom:.45rem}}
.root-card{{border:1px solid var(--line);border-radius:5px;padding:.75rem .85rem;margin-bottom:.7rem;background:var(--paper)}}
.root-top{{display:flex;justify-content:space-between;align-items:center;gap:.5rem;flex-wrap:wrap}}
.root-title{{font-weight:600;font-size:1rem}}
.root-title a{{color:var(--ink);text-decoration:none}}
.root-title a:hover{{color:var(--accent);text-decoration:underline}}
.badge{{font-size:.75rem;padding:.12rem .45rem;border-radius:999px;border:1px solid var(--border);color:var(--muted)}}
.badge.mounted{{color:var(--ok);border-color:var(--ok)}}
.badge.err{{color:var(--accent);border-color:var(--accent)}}
.root-meta{{font-size:.82rem;color:var(--muted);margin:.35rem 0 .55rem;word-break:break-all}}
.row-acts{{display:flex;flex-wrap:wrap;gap:.4rem}}
button,.btn{{font:inherit;font-size:.84rem;color:var(--ink);background:var(--field);border:1px solid var(--border);border-radius:4px;padding:.3rem .65rem;cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;gap:.3rem}}
button:hover,.btn:hover{{border-color:var(--accent);color:var(--accent)}}
button.primary{{background:var(--accent);border-color:var(--accent);color:#fff}}
button.primary:hover{{opacity:.9;color:#fff}}
button.danger{{color:var(--accent)}}
form label{{display:block;font-size:.82rem;color:var(--muted);margin:.65rem 0 .2rem}}
form input,form select{{width:100%;font:inherit;font-size:.9rem;color:var(--ink);background:var(--paper);border:1px solid var(--border);border-radius:4px;padding:.38rem .55rem}}
.inline-row{{display:flex;gap:.45rem;align-items:center}}
.inline-row input{{flex:1}}
.two-col{{display:grid;grid-template-columns:1fr 1fr;gap:.6rem}}
.detected{{margin-top:.6rem;padding:.45rem .65rem;border-radius:4px;background:var(--paper);border:1px solid var(--line);font-size:.82rem;color:var(--muted)}}
.checks{{display:flex;flex-wrap:wrap;gap:.9rem;margin-top:.7rem;font-size:.85rem}}
.checks label{{display:inline-flex;align-items:center;gap:.35rem;margin:0;color:var(--ink)}}
.checks input{{width:auto}}
details.adv{{margin-top:.8rem;border-top:1px solid var(--line);padding-top:.55rem}}
details.adv summary{{cursor:pointer;font-size:.83rem;color:var(--muted)}}
.form-acts{{display:flex;gap:.5rem;flex-wrap:wrap;margin-top:1rem}}
.pw-msg{{font-size:.84rem;font-weight:600;margin-top:.45rem;min-height:1.1em;padding:.32rem .55rem;border-radius:6px;display:none}}
.pw-msg.ok{{display:block;color:var(--ok);background:color-mix(in srgb,var(--ok) 12%,transparent);border:1px solid color-mix(in srgb,var(--ok) 35%,transparent)}}
.pw-msg.err{{display:block;color:var(--accent);background:color-mix(in srgb,var(--accent) 12%,transparent);border:1px solid color-mix(in srgb,var(--accent) 35%,transparent)}}
.pw-msg.info{{display:block;color:var(--muted);background:var(--paper);border:1px solid var(--line)}}
#msg{{font-size:.86rem;color:var(--muted);margin-top:.65rem;min-height:1.2em}}
.hint{{font-size:.78rem;color:var(--muted);margin-top:.2rem}}
</style>
<script>(function(){{try{{var t=localStorage.getItem('ms.theme');if(t==='light'||t==='dark')document.documentElement.dataset.theme=t;}}catch(e){{}}}})();</script>
<main>
<header>
<div>
<h1>MediaServe Admin<span class="ver">v{html.escape(__version__)}</span></h1>
<div class="sub">Localhost-only configuration · <code>{esc_cfg}</code></div>
</div>
<div style="display:flex;gap:.55rem;align-items:center;flex-wrap:wrap">
<label class="btn" style="cursor:pointer;gap:.35rem" title="Show only images, videos, and folders containing media"><input type="checkbox" id="hide-empty-toggle" style="margin:0"> Media only</label>
<label class="btn" style="cursor:pointer;gap:.35rem" title="Allow Admin &amp; Hide from remote devices (e.g. Tailscale)"><input type="checkbox" id="remote-admin-toggle" style="margin:0"> Remote Admin</label>
<label class="btn" style="cursor:pointer;gap:.35rem" title="Automatically lock protected roots &amp; private items when backgrounding or switching apps"><input type="checkbox" id="auto-lock-toggle" style="margin:0"> Auto-lock</label>
<label class="btn" style="cursor:pointer;gap:.35rem"><input type="checkbox" id="dock-toggle" style="margin:0"> Dock icon</label>
<button id="theme-btn" type="button" title="Toggle light / dark theme">◐ System</button>
<a class="btn" href="{html.escape(ap)}/?roots=1">Roots</a>
<button id="admin-close-btn" class="admin-close-btn" type="button" title="Close Admin and return to previous folder" aria-label="Close Admin">✕</button>
</div>
</header>
{ffmpeg_banner}
<div class="grid2">
<section class="panel">
<h2>Configured Roots</h2>
<div id="roots-list">Loading…</div>
</section>
<section class="panel">
<h2>Add / Edit Root</h2>
<form id="root-form">
<label for="f-path">Folder or disk image path</label>
<div class="inline-row">
<input id="f-path" required placeholder="/path/to/folder">
<button type="button" id="pick-folder">Pick Folder…</button>
<button type="button" id="pick-file">Pick Image…</button>
</div>
<div class="hint">Pick Folder/Image opens macOS's native dialog and grants permission cleanly. Storage type &amp; encryption are deduced automatically.</div>

<div id="detected-box" class="detected">Storage: not inspected yet</div>

<div class="two-col">
<div>
<label for="f-slug">URL slug</label>
<input id="f-slug" required placeholder="my-media" pattern="[a-z0-9][a-z0-9_-]*">
</div>
<div>
<label for="f-label">Display label</label>
<input id="f-label" placeholder="My Media">
</div>
</div>

<label for="f-cache-mode">Thumbnail &amp; stream cache</label>
<select id="f-cache-mode">
<option value="on_root">On root (.mediaserve-cache — stays inside encrypted volume)</option>
<option value="ephemeral">Ephemeral (temp dir wiped on unmount &amp; exit)</option>
<option value="local">Local SSD (~/Library/Caches/MediaServe)</option>
</select>

<div class="checks">
<label><input type="checkbox" id="f-thumbs" checked> Thumbnails</label>
<label><input type="checkbox" id="f-autoplay" checked> Autoplay videos</label>
<label><input type="checkbox" id="f-hidden"> Show dotfiles by default</label>
<label><input type="checkbox" id="f-unlisted"> Unlisted (hide from Roots list)</label>
</div>

<details class="adv" id="access-pw-section">
<summary>Root open password (require password to view root)</summary>
<div class="hint" id="apw-state">Select/edit a saved root to require a password when opening it.</div>
<label for="f-cur-apw" id="l-cur-apw">Current password (required to change or clear)</label>
<input id="f-cur-apw" type="password" autocomplete="one-time-code" data-1p-ignore="true" placeholder="Current password">
<label for="f-new-apw">New password (min 4 chars, or blank to remove)</label>
<input id="f-new-apw" type="password" autocomplete="one-time-code" data-1p-ignore="true" placeholder="New password">
<div class="form-acts" style="margin-top:.55rem">
<button type="button" id="save-apw-btn">Set / Change Password</button>
<button type="button" id="clear-apw-btn" class="danger">Remove Password</button>
<button type="button" id="reset-apw-btn" class="danger">Forgot? Reset with Touch ID…</button>
</div>
<div id="apw-msg" class="pw-msg" role="status" aria-live="polite"></div>
</details>

<details class="adv" id="privacy-section">
<summary>Hidden items &amp; passcode lock</summary>
<div class="hint" id="pw-state">Select/edit a saved root to manage its hidden-items passcode.</div>
<label for="f-cur-pw" id="l-cur-pw">Current passcode (required to change or clear)</label>
<input id="f-cur-pw" type="password" autocomplete="one-time-code" data-1p-ignore="true" placeholder="Current passcode">
<label for="f-new-pw">New passcode (min 4 chars, or blank to clear)</label>
<input id="f-new-pw" type="password" autocomplete="one-time-code" data-1p-ignore="true" placeholder="New passcode">
<div class="form-acts" style="margin-top:.55rem">
<button type="button" id="save-pw-btn">Set / Change Passcode</button>
<button type="button" id="reset-pw-btn" class="danger">Forgot? Reset with Touch ID…</button>
</div>
<div id="pw-msg" class="pw-msg" role="status" aria-live="polite"></div>
<div id="hidden-list-box" class="hint" style="margin-top:.65rem"></div>
</details>

<details class="adv">
<summary>Advanced (auto-deduced storage metadata &amp; access)</summary>
<label for="f-users">Allowed proxy users (comma-separated, blank = all)</label>
<input id="f-users" placeholder="Optional">
<label for="f-image-path">Backing .sparsebundle / .dmg path</label>
<input id="f-image-path" placeholder="Auto-detected">
<div class="two-col">
<div>
<label for="f-host-uuid">Host volume UUID</label>
<input id="f-host-uuid" placeholder="Auto-detected">
</div>
<div>
<label for="f-vol-uuid">Target volume UUID</label>
<input id="f-vol-uuid" placeholder="Auto-detected">
</div>
</div>
<input type="hidden" id="f-mount-type" value="local">
<input type="hidden" id="f-encrypted" value="0">
<input type="hidden" id="f-image-name" value="">
<input type="hidden" id="f-host-rel" value="">
</details>

<div class="form-acts">
<button type="submit" class="primary">Save Root</button>
<button type="button" id="inspect-btn">Re-detect Path</button>
<button type="button" id="reset-btn">Clear</button>
</div>
<div id="msg" role="status" aria-live="polite"></div>
</form>
</section>
</div>
<section class="panel" style="margin-top:1.25rem">
<h2>Appearance, Search &amp; Keyboard Shortcuts</h2>
<div class="pref-row">
<span style="font-size:.86rem;font-weight:600">Accent</span>
<div id="admin-accent-swatches" class="accent-swatches" role="group" aria-label="Accent color">
<button type="button" class="accent-swatch" data-accent-val="brick" aria-pressed="false"><span class="sw-dot" style="background:#b85a42"></span>Brick</button>
<button type="button" class="accent-swatch" data-accent-val="ocean" aria-pressed="false"><span class="sw-dot" style="background:#3a82ab"></span>Ocean</button>
<button type="button" class="accent-swatch" data-accent-val="sage" aria-pressed="false"><span class="sw-dot" style="background:#568c6e"></span>Sage</button>
<button type="button" class="accent-swatch" data-accent-val="amber" aria-pressed="false"><span class="sw-dot" style="background:#be8238"></span>Amber</button>
<button type="button" class="accent-swatch" data-accent-val="indigo" aria-pressed="false"><span class="sw-dot" style="background:#666ab8"></span>Indigo</button>
<button type="button" class="accent-swatch" data-accent-val="slate" aria-pressed="false"><span class="sw-dot" style="background:#6b7c93"></span>Slate</button>
</div>
</div>
<div class="pref-row">
<span style="font-size:.86rem;font-weight:600">Theme</span>
<div id="admin-theme-pills" class="theme-pills" role="group" aria-label="Color theme">
<button type="button" data-theme-val="auto" aria-pressed="true">◐ System</button>
<button type="button" data-theme-val="light" aria-pressed="false">☀ Light</button>
<button type="button" data-theme-val="dark" aria-pressed="false">☾ Dark</button>
</div>
<span class="sub" style="margin:0">Dotfile visibility is configured per root above (<em>Show dotfiles by default</em>).</span>
</div>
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
<li><span>Shortcuts popup</span><span><kbd>?</kbd></span></li>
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
<div class="crib-col">
<h3>Search Syntax</h3>
<ul class="crib-list">
<li><span>Exact phrase</span><span><kbd>"summer trip"</kbd></span></li>
<li><span>Match either (OR)</span><span><kbd>beach OR sunset</kbd></span></li>
<li><span>Exclude term</span><span><kbd>trip -draft</kbd></span></li>
<li><span>Grouping</span><span><kbd>(jpg OR png)</kbd></span></li>
<li><span>By label / tag</span><span><kbd>label:fav</kbd></span></li>
<li><span>By file extension</span><span><kbd>ext:mp4</kbd></span></li>
<li><span>By media type</span><span><kbd>type:video</kbd></span></li>
<li><span>By folder path</span><span><kbd>path:2025/12</kbd></span></li>
<li><span>Favorites / labeled</span><span><kbd>is:fav</kbd> <kbd>is:labeled</kbd></span></li>
<li><span>Unlabeled / private</span><span><kbd>is:unlabeled</kbd> <kbd>is:hidden</kbd></span></li>
</ul>
</div>
</div>
</section>
</main>
<script>
'use strict';
const AP = {json.dumps(ap)};
const listEl = document.getElementById('roots-list');
const form = document.getElementById('root-form');
const msgEl = document.getElementById('msg');
const detectedBox = document.getElementById('detected-box');
const fPath = document.getElementById('f-path');
const fSlug = document.getElementById('f-slug');
const fLabel = document.getElementById('f-label');
const fCacheMode = document.getElementById('f-cache-mode');
const fMountType = document.getElementById('f-mount-type');
const fEncrypted = document.getElementById('f-encrypted');
const fImagePath = document.getElementById('f-image-path');
const fImageName = document.getElementById('f-image-name');
const fHostUuid = document.getElementById('f-host-uuid');
const fHostRel = document.getElementById('f-host-rel');
const fVolUuid = document.getElementById('f-vol-uuid');
const fUsers = document.getElementById('f-users');
const fThumbs = document.getElementById('f-thumbs');
const fAutoplay = document.getElementById('f-autoplay');
const fHidden = document.getElementById('f-hidden');
const fUnlisted = document.getElementById('f-unlisted');
const pwStateEl = document.getElementById('pw-state');
const lCurPw = document.getElementById('l-cur-pw');
const fCurPw = document.getElementById('f-cur-pw');
const fNewPw = document.getElementById('f-new-pw');
const savePwBtn = document.getElementById('save-pw-btn');
const resetPwBtn = document.getElementById('reset-pw-btn');
const apwStateEl = document.getElementById('apw-state');
const lCurApw = document.getElementById('l-cur-apw');
const fCurApw = document.getElementById('f-cur-apw');
const fNewApw = document.getElementById('f-new-apw');
const saveApwBtn = document.getElementById('save-apw-btn');
const clearApwBtn = document.getElementById('clear-apw-btn');
const resetApwBtn = document.getElementById('reset-apw-btn');
const hiddenListBox = document.getElementById('hidden-list-box');

let currentRoots = [];

function esc(s) {{
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}}

function renderDetectedSummary() {{
  const t = fMountType.value || 'local';
  const enc = fEncrypted.value === '1';
  if (t === 'sparsebundle') {{
    detectedBox.textContent = 'Storage: Disk image / sparsebundle' + (enc ? ' (encrypted — passphrase prompt)' : ' (unencrypted)');
  }} else if (t === 'apfs_volume') {{
    detectedBox.textContent = 'Storage: External / APFS volume' + (enc ? ' (encrypted — passphrase prompt)' : ' (unencrypted)');
  }} else {{
    detectedBox.textContent = 'Storage: Local folder';
  }}
}}

function fillForm(r) {{
  fPath.value = r.path || '';
  fSlug.value = r.slug || '';
  fLabel.value = r.label || '';
  fCacheMode.value = r.cache_mode || 'on_root';
  fMountType.value = (r.mount && r.mount.type) || 'local';
  fEncrypted.value = (r.mount && r.mount.encrypted) ? '1' : '0';
  fImagePath.value = (r.mount && r.mount.image_path) || '';
  fImageName.value = (r.mount && r.mount.image_name) || '';
  fHostUuid.value = (r.mount && r.mount.host_volume_uuid) || '';
  fHostRel.value = (r.mount && r.mount.host_rel_path) || '';
  fVolUuid.value = (r.mount && r.mount.volume_uuid) || '';
  fUsers.value = (r.allowed_users || []).join(', ');
  fThumbs.checked = r.thumbs_enabled !== false;
  fAutoplay.checked = r.video_autoplay !== false;
  fHidden.checked = Boolean(r.show_hidden_default);
  fUnlisted.checked = Boolean(r.unlisted);
  const hasPw = Boolean(r.has_passcode);
  pwStateEl.textContent = hasPw
    ? ('Passcode is SET for "' + r.slug + '". Enter current passcode to change/clear, or use Touch ID reset.')
    : ('No passcode set for "' + r.slug + '". Set one below to protect hidden items.');
  lCurPw.style.display = hasPw ? 'block' : 'none';
  fCurPw.style.display = hasPw ? 'block' : 'none';
  resetPwBtn.style.display = hasPw ? 'inline-flex' : 'none';
  fCurPw.value = '';
  fNewPw.value = '';
  const hasApw = Boolean(r.has_access_passcode);
  apwStateEl.textContent = hasApw
    ? ('Open password is SET for "' + r.slug + '". Opening this root requires the password.')
    : ('No open password set for "' + r.slug + '". Set one below to lock the entire root behind a password.');
  lCurApw.style.display = hasApw ? 'block' : 'none';
  fCurApw.style.display = hasApw ? 'block' : 'none';
  clearApwBtn.style.display = hasApw ? 'inline-flex' : 'none';
  resetApwBtn.style.display = hasApw ? 'inline-flex' : 'none';
  fCurApw.value = '';
  fNewApw.value = '';
  const hps = r.hidden_paths || [];
  const hCount = typeof r.hidden_count === 'number' ? r.hidden_count : hps.length;
  if (hasPw) {{
    hiddenListBox.textContent = hCount
      ? (hCount + ' hidden item' + (hCount === 1 ? '' : 's') + ' (protected by passcode — unlock with 🔒 in the browse view to view or unhide).')
      : 'No hidden items yet. Unlock with 🔒 in the browse view and click 🔓 on any item or folder.';
  }} else if (hps.length) {{
    hiddenListBox.innerHTML = '<div><strong>Hidden in MediaServe (' + hps.length + '):</strong></div>' +
      hps.map((hp) =>
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:.5rem;margin-top:.3rem">' +
        '<code>' + esc(hp) + '</code>' +
        '<button type="button" data-unhide="' + esc(hp) + '" style="padding:.15rem .45rem;font-size:.76rem">Unhide</button>' +
        '</div>'
      ).join('');
  }} else {{
    hiddenListBox.textContent = 'No hidden items in this root yet. Click 🙈 on any item in the browser view to hide it.';
  }}
  renderDetectedSummary();
}}

function clearForm() {{
  form.reset();
  fThumbs.checked = true;
  fAutoplay.checked = true;
  fUnlisted.checked = false;
  fCacheMode.value = 'on_root';
  fMountType.value = 'local';
  fEncrypted.value = '0';
  fImageName.value = '';
  fHostRel.value = '';
  pwStateEl.textContent = 'Select/edit a saved root to manage its hidden-items passcode.';
  apwStateEl.textContent = 'Select/edit a saved root to require a password when opening it.';
  lCurApw.style.display = 'none';
  fCurApw.style.display = 'none';
  clearApwBtn.style.display = 'none';
  resetApwBtn.style.display = 'none';
  fCurApw.value = '';
  fNewApw.value = '';
  hiddenListBox.textContent = '';
  detectedBox.textContent = 'Storage: not inspected yet';
  msgEl.textContent = '';
}}

async function inspectAndFill(pathVal) {{
  if (!pathVal) return;
  msgEl.textContent = 'Detecting storage…';
  const resp = await fetch(AP + '/_admin/api/inspect', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{path: pathVal}}),
  }});
  const data = await resp.json().catch(() => ({{}}));
  if (!resp.ok) {{ msgEl.textContent = data.error || 'Could not inspect path.'; return; }}
  fPath.value = data.path || pathVal;
  if (!fSlug.value) fSlug.value = (data.suggested_slug || '').replace(/[^a-z0-9_-]/g, '');
  if (!fLabel.value) fLabel.value = data.suggested_label || '';
  fCacheMode.value = data.cache_mode || 'local';
  const m = data.mount || {{}};
  fMountType.value = m.type || 'local';
  fEncrypted.value = m.encrypted ? '1' : '0';
  fImagePath.value = m.image_path || '';
  fImageName.value = m.image_name || '';
  fHostUuid.value = m.host_volume_uuid || '';
  fHostRel.value = m.host_rel_path || '';
  fVolUuid.value = m.volume_uuid || '';
  renderDetectedSummary();
  msgEl.textContent = '';
}}

async function pickNative(kind) {{
  msgEl.textContent = 'Waiting for macOS picker…';
  const resp = await fetch(AP + '/_admin/api/pick', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{kind}}),
  }});
  const data = await resp.json().catch(() => ({{}}));
  if (!resp.ok || !data.path) {{
    msgEl.textContent = data.error || 'Picker cancelled.';
    return;
  }}
  fSlug.value = '';
  fLabel.value = '';
  await inspectAndFill(data.path);
}}

document.getElementById('pick-folder').addEventListener('click', () => pickNative('folder'));
document.getElementById('pick-file').addEventListener('click', () => pickNative('file'));
document.getElementById('inspect-btn').addEventListener('click', () => inspectAndFill(fPath.value.trim()));
document.getElementById('reset-btn').addEventListener('click', clearForm);
fPath.addEventListener('change', () => inspectAndFill(fPath.value.trim()));

async function loadRoots() {{
  const resp = await fetch(AP + '/_admin/api/roots', {{cache: 'no-store'}});
  const data = await resp.json();
  const dockCb = document.getElementById('dock-toggle');
  if (dockCb && typeof data.show_dock_icon === 'boolean') dockCb.checked = data.show_dock_icon;
  const hideEmptyCb = document.getElementById('hide-empty-toggle');
  if (hideEmptyCb && typeof data.hide_empty_media_dirs === 'boolean') hideEmptyCb.checked = data.hide_empty_media_dirs;
  const remoteCb = document.getElementById('remote-admin-toggle');
  if (remoteCb && typeof data.allow_remote_admin === 'boolean') remoteCb.checked = data.allow_remote_admin;
  const autoLockCb = document.getElementById('auto-lock-toggle');
  if (autoLockCb && typeof data.auto_lock_on_background === 'boolean') autoLockCb.checked = data.auto_lock_on_background;
  if (typeof data.accent_color === 'string' && data.accent_color) {{
    document.documentElement.dataset.accent = data.accent_color;
    syncAccentSwatches();
  }}
  currentRoots = data.roots || [];
  if (!currentRoots.length) {{
    listEl.innerHTML = '<p class="sub">No roots configured yet. Add one on the right.</p>';
    return;
  }}
  listEl.innerHTML = currentRoots.map((entry) => {{
    const r = entry.config;
    const st = entry.status || {{}};
    const badgeCls = st.mounted ? 'mounted' : (st.state === 'permission_denied' ? 'err' : '');
    const mountBtn = st.can_mount
      ? '<button type="button" data-act="mount" data-slug="' + esc(r.slug) + '">Mount</button>'
      : (st.can_unmount ? '<button type="button" data-act="unmount" data-slug="' + esc(r.slug) + '">Unmount</button>' : '');
    return '<div class="root-card">' +
      '<div class="root-top">' +
        '<span class="root-title"><a href="' + AP + '/' + esc(r.slug) + '/">' + esc(r.label) + '</a> <span class="sub">/' + esc(r.slug) + '/</span></span>' +
        '<span class="badge ' + badgeCls + '">' + esc(st.state || 'unknown') + '</span>' +
      '</div>' +
      '<div class="root-meta">' + esc(r.path) + ' · ' + esc(r.mount.type) + (r.mount.encrypted ? ' (encrypted)' : '') + ' · cache: ' + esc(r.cache_mode) + '</div>' +
      '<div class="row-acts">' +
        '<a class="btn" href="' + AP + '/' + esc(r.slug) + '/">Open</a>' +
        '<button type="button" data-act="edit" data-slug="' + esc(r.slug) + '">Edit</button>' +
        '<button type="button" data-act="privacy" data-slug="' + esc(r.slug) + '">🔒 Privacy' + (r.hidden_count ? (' (' + r.hidden_count + ')') : '') + '</button>' +
        mountBtn +
        '<button type="button" class="danger" data-act="delete" data-slug="' + esc(r.slug) + '">Delete</button>' +
      '</div></div>';
  }}).join('');
}}

listEl.addEventListener('click', async (e) => {{
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  const act = btn.dataset.act;
  const slug = btn.dataset.slug;
  const entry = currentRoots.find((x) => x.config.slug === slug);
  if ((act === 'edit' || act === 'privacy') && entry) {{
    fillForm(entry.config);
    const priv = document.getElementById('privacy-section');
    if (priv && act === 'privacy') {{
      priv.open = true;
      priv.scrollIntoView({{behavior: 'smooth', block: 'nearest'}});
    }}
    msgEl.textContent = 'Editing ' + slug;
    return;
  }}
  if (act === 'delete') {{
    if (!confirm('Remove root "' + slug + '" from config? (Files on disk are untouched.)')) return;
    const resp = await fetch(AP + '/_admin/api/roots/' + encodeURIComponent(slug), {{method: 'DELETE'}});
    const data = await resp.json().catch(() => ({{}}));
    msgEl.textContent = resp.ok ? ('Removed ' + slug) : (data.error || 'Delete failed.');
    loadRoots();
    return;
  }}
  if (act === 'mount') {{
    let passphrase = '';
    if (entry && entry.status && entry.status.needs_passphrase) {{
      passphrase = prompt('Passphrase to unlock ' + slug + ':') || '';
      if (!passphrase) return;
    }}
    msgEl.textContent = 'Mounting ' + slug + '…';
    const resp = await fetch(AP + '/' + encodeURIComponent(slug) + '/_api/mount', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{passphrase}}),
    }});
    const data = await resp.json().catch(() => ({{}}));
    msgEl.textContent = resp.ok ? ('Mounted ' + slug) : (data.error || 'Mount failed.');
    loadRoots();
    return;
  }}
  if (act === 'unmount') {{
    if (!confirm('Unmount ' + slug + '?')) return;
    msgEl.textContent = 'Unmounting ' + slug + '…';
    const resp = await fetch(AP + '/' + encodeURIComponent(slug) + '/_api/unmount', {{method: 'POST'}});
    const data = await resp.json().catch(() => ({{}}));
    msgEl.textContent = resp.ok ? ('Unmounted ' + slug) : (data.error || 'Unmount failed.');
    loadRoots();
    return;
  }}
}});

const apwMsgEl = document.getElementById('apw-msg');
const pwMsgEl = document.getElementById('pw-msg');
function setPwStatus(el, kind, text) {{
  if (el) {{
    el.className = 'pw-msg' + (kind ? (' ' + kind) : '');
    el.textContent = text || '';
  }}
  if (text) msgEl.textContent = text;
}}

form.addEventListener('submit', async (e) => {{
  e.preventDefault();
  const payload = {{
    slug: fSlug.value.trim().toLowerCase(),
    label: fLabel.value.trim() || fSlug.value.trim(),
    path: fPath.value.trim(),
    cache_mode: fCacheMode.value,
    thumbs_enabled: fThumbs.checked,
    video_autoplay: fAutoplay.checked,
    show_hidden_default: fHidden.checked,
    unlisted: fUnlisted.checked,
    allowed_users: fUsers.value.split(',').map((s) => s.trim()).filter(Boolean),
    mount: {{
      type: fMountType.value || 'local',
      image_path: fImagePath.value.trim(),
      image_name: fImageName.value.trim(),
      host_volume_uuid: fHostUuid.value.trim(),
      host_rel_path: fHostRel.value.trim(),
      volume_uuid: fVolUuid.value.trim(),
      encrypted: fEncrypted.value === '1',
    }},
  }};
  msgEl.textContent = 'Saving…';
  const resp = await fetch(AP + '/_admin/api/roots', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify(payload),
  }});
  const data = await resp.json().catch(() => ({{}}));
  if (!resp.ok) {{ msgEl.textContent = data.error || 'Could not save root.'; return; }}
  msgEl.textContent = 'Saved ' + payload.slug + '.';
  if (fNewApw.value) await applyAccessPasscodeChange();
  if (fNewPw.value) await applyHiddenPasscodeChange();
  loadRoots();
}});

hiddenListBox.addEventListener('click', async (e) => {{
  const btn = e.target.closest('button[data-unhide]');
  if (!btn) return;
  const slug = fSlug.value.trim().toLowerCase();
  const relPath = btn.dataset.unhide;
  const resp = await fetch(AP + '/_admin/api/roots/' + encodeURIComponent(slug) + '/unhide', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{path: relPath}}),
  }});
  if (resp.ok) {{
    msgEl.textContent = 'Unhid ' + relPath;
    await loadRoots();
    const updated = currentRoots.find((x) => x.config.slug === slug);
    if (updated) fillForm(updated.config);
  }}
}});

async function applyAccessPasscodeChange() {{
  const slug = fSlug.value.trim().toLowerCase();
  if (!slug) {{ setPwStatus(apwMsgEl, 'err', '✕ Select or save a root first.'); return false; }}
  if (fNewApw.value && fNewApw.value.length < 4) {{
    setPwStatus(apwMsgEl, 'err', '✕ New password must be at least 4 characters.');
    return false;
  }}
  setPwStatus(apwMsgEl, 'info', 'Updating root open password…');
  saveApwBtn.disabled = true;
  try {{
    const resp = await fetch(AP + '/_admin/api/roots/' + encodeURIComponent(slug) + '/access-passcode', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{current_passcode: fCurApw.value, new_passcode: fNewApw.value}}),
    }});
    const data = await resp.json().catch(() => ({{}}));
    if (!resp.ok) {{
      setPwStatus(apwMsgEl, 'err', '✕ ' + (data.error || 'Could not update password.'));
      return false;
    }}
    fCurApw.value = '';
    fNewApw.value = '';
    setPwStatus(apwMsgEl, 'ok', data.has_access_passcode ? '✓ Root open password saved.' : '✓ Root open password removed.');
    await loadRoots();
    const updated = currentRoots.find((x) => x.config.slug === slug);
    if (updated) fillForm(updated.config);
    return true;
  }} finally {{
    saveApwBtn.disabled = false;
  }}
}}
saveApwBtn.addEventListener('click', applyAccessPasscodeChange);
for (const inp of [fCurApw, fNewApw]) {{
  inp.addEventListener('keydown', (e) => {{
    if (e.key === 'Enter') {{ e.preventDefault(); applyAccessPasscodeChange(); }}
  }});
}}

clearApwBtn.addEventListener('click', async () => {{
  const slug = fSlug.value.trim().toLowerCase();
  if (!slug) {{ setPwStatus(apwMsgEl, 'err', '✕ Select a root first.'); return; }}
  if (!window.confirm('Remove the open password requirement for "' + slug + '"?')) return;
  const cur = fCurApw.value;
  let resp;
  if (cur) {{
    setPwStatus(apwMsgEl, 'info', 'Removing root open password…');
    resp = await fetch(AP + '/_admin/api/roots/' + encodeURIComponent(slug) + '/access-passcode', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{current_passcode: cur, new_passcode: ''}}),
    }});
  }} else {{
    setPwStatus(apwMsgEl, 'info', 'Waiting for macOS Touch ID / password…');
    resp = await fetch(AP + '/_admin/api/roots/' + encodeURIComponent(slug) + '/reset-access-passcode', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{new_passcode: ''}}),
    }});
  }}
  const data = await resp.json().catch(() => ({{}}));
  if (!resp.ok) {{
    setPwStatus(apwMsgEl, 'err', '✕ ' + (data.error || 'Could not remove password.'));
    return;
  }}
  fCurApw.value = '';
  fNewApw.value = '';
  setPwStatus(apwMsgEl, 'ok', '✓ Root open password removed.');
  await loadRoots();
  const updated = currentRoots.find((x) => x.config.slug === slug);
  if (updated) fillForm(updated.config);
}});

resetApwBtn.addEventListener('click', async () => {{
  const slug = fSlug.value.trim().toLowerCase();
  if (!slug) {{ setPwStatus(apwMsgEl, 'err', '✕ Select a root first.'); return; }}
  if (fNewApw.value && fNewApw.value.length < 4) {{
    setPwStatus(apwMsgEl, 'err', '✕ New password must be at least 4 characters.');
    return;
  }}
  setPwStatus(apwMsgEl, 'info', 'Waiting for macOS Touch ID / password…');
  const resp = await fetch(AP + '/_admin/api/roots/' + encodeURIComponent(slug) + '/reset-access-passcode', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{new_passcode: fNewApw.value}}),
  }});
  const data = await resp.json().catch(() => ({{}}));
  if (!resp.ok) {{
    setPwStatus(apwMsgEl, 'err', '✕ ' + (data.error || 'Authentication failed.'));
    return;
  }}
  fCurApw.value = '';
  fNewApw.value = '';
  setPwStatus(apwMsgEl, 'ok', data.has_access_passcode ? '✓ Root open password reset via Touch ID.' : '✓ Root open password cleared via Touch ID.');
  await loadRoots();
  const updated = currentRoots.find((x) => x.config.slug === slug);
  if (updated) fillForm(updated.config);
}});

async function applyHiddenPasscodeChange() {{
  const slug = fSlug.value.trim().toLowerCase();
  if (!slug) {{ setPwStatus(pwMsgEl, 'err', '✕ Select or save a root first.'); return false; }}
  if (fNewPw.value && fNewPw.value.length < 4) {{
    setPwStatus(pwMsgEl, 'err', '✕ New passcode must be at least 4 characters.');
    return false;
  }}
  setPwStatus(pwMsgEl, 'info', 'Updating hidden-items passcode…');
  savePwBtn.disabled = true;
  try {{
    const resp = await fetch(AP + '/_admin/api/roots/' + encodeURIComponent(slug) + '/passcode', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{current_passcode: fCurPw.value, new_passcode: fNewPw.value}}),
    }});
    const data = await resp.json().catch(() => ({{}}));
    if (!resp.ok) {{
      setPwStatus(pwMsgEl, 'err', '✕ ' + (data.error || 'Could not update passcode.'));
      return false;
    }}
    fCurPw.value = '';
    fNewPw.value = '';
    setPwStatus(pwMsgEl, 'ok', data.has_passcode ? '✓ Hidden-items passcode saved.' : '✓ Hidden-items passcode cleared.');
    await loadRoots();
    const updated = currentRoots.find((x) => x.config.slug === slug);
    if (updated) fillForm(updated.config);
    return true;
  }} finally {{
    savePwBtn.disabled = false;
  }}
}}
savePwBtn.addEventListener('click', applyHiddenPasscodeChange);
for (const inp of [fCurPw, fNewPw]) {{
  inp.addEventListener('keydown', (e) => {{
    if (e.key === 'Enter') {{ e.preventDefault(); applyHiddenPasscodeChange(); }}
  }});
}}

resetPwBtn.addEventListener('click', async () => {{
  const slug = fSlug.value.trim().toLowerCase();
  if (!slug) {{ setPwStatus(pwMsgEl, 'err', '✕ Select a root first.'); return; }}
  if (fNewPw.value && fNewPw.value.length < 4) {{
    setPwStatus(pwMsgEl, 'err', '✕ New passcode must be at least 4 characters.');
    return;
  }}
  setPwStatus(pwMsgEl, 'info', 'Waiting for macOS Touch ID / password…');
  const resp = await fetch(AP + '/_admin/api/roots/' + encodeURIComponent(slug) + '/reset-passcode', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{new_passcode: fNewPw.value}}),
  }});
  const data = await resp.json().catch(() => ({{}}));
  if (!resp.ok) {{
    setPwStatus(pwMsgEl, 'err', '✕ ' + (data.error || 'Authentication failed.'));
    return;
  }}
  fCurPw.value = '';
  fNewPw.value = '';
  setPwStatus(pwMsgEl, 'ok', data.has_passcode ? '✓ Hidden-items passcode reset via Touch ID.' : '✓ Hidden-items passcode cleared via Touch ID.');
  await loadRoots();
  const updated = currentRoots.find((x) => x.config.slug === slug);
  if (updated) fillForm(updated.config);
}});

const hideEmptyToggle = document.getElementById('hide-empty-toggle');
if (hideEmptyToggle) {{
  hideEmptyToggle.addEventListener('change', async () => {{
    const resp = await fetch(AP + '/_admin/api/settings', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{hide_empty_media_dirs: hideEmptyToggle.checked}}),
    }});
    if (resp.ok) msgEl.textContent = hideEmptyToggle.checked ? 'Media only enabled (hiding non-media files & folders).' : 'Showing all files & folders.';
  }});
}}

const remoteAdminToggle = document.getElementById('remote-admin-toggle');
if (remoteAdminToggle) {{
  remoteAdminToggle.addEventListener('change', async () => {{
    const resp = await fetch(AP + '/_admin/api/settings', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{allow_remote_admin: remoteAdminToggle.checked}}),
    }});
    if (resp.ok) msgEl.textContent = remoteAdminToggle.checked ? 'Remote Admin & Hide enabled.' : 'Admin restricted to localhost only.';
  }});
}}

const autoLockToggle = document.getElementById('auto-lock-toggle');
if (autoLockToggle) {{
  autoLockToggle.addEventListener('change', async () => {{
    const resp = await fetch(AP + '/_admin/api/settings', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{auto_lock_on_background: autoLockToggle.checked}}),
    }});
    if (resp.ok) msgEl.textContent = autoLockToggle.checked ? 'Auto-lock on background enabled for protected roots & private items.' : 'Auto-lock on background disabled.';
  }});
}}

const dockToggle = document.getElementById('dock-toggle');
if (dockToggle) {{
  dockToggle.addEventListener('change', async () => {{
    const resp = await fetch(AP + '/_admin/api/settings', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{show_dock_icon: dockToggle.checked}}),
    }});
    if (resp.ok) msgEl.textContent = dockToggle.checked ? 'Dock icon enabled.' : 'Dock icon hidden (menu bar stays active).';
  }});
}}

const themeBtn = document.getElementById('theme-btn');
const themePills = [...document.querySelectorAll('#admin-theme-pills button[data-theme-val]')];
function applyAdminTheme(val) {{
  if (val === 'auto') {{
    delete document.documentElement.dataset.theme;
    try {{ localStorage.removeItem('ms.theme'); }} catch {{}}
  }} else {{
    document.documentElement.dataset.theme = val;
    try {{ localStorage.setItem('ms.theme', val); }} catch {{}}
  }}
  const accentSwatches = [...document.querySelectorAll('#admin-accent-swatches button[data-accent-val]')];
function syncAccentSwatches() {{
  const cur = document.documentElement.dataset.accent || 'brick';
  for (const b of accentSwatches) {{
    b.setAttribute('aria-pressed', String(b.dataset.accentVal === cur));
  }}
}}
for (const b of accentSwatches) {{
  b.addEventListener('click', async () => {{
    const val = b.dataset.accentVal || 'brick';
    document.documentElement.dataset.accent = val;
    syncAccentSwatches();
    const resp = await fetch(AP + '/_admin/api/settings', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{accent_color: val}}),
    }});
    if (resp.ok) msgEl.textContent = 'Accent color set to ' + val + '.';
  }});
}}
syncAccentSwatches();

const adminCloseBtn = document.getElementById('admin-close-btn');
if (adminCloseBtn) {{
  adminCloseBtn.addEventListener('click', () => {{
    try {{
      const ret = new URLSearchParams(location.search).get('return') || '';
      if (ret && ret.startsWith('/') && !ret.startsWith('//')) {{
        location.assign(ret);
        return;
      }}
      if (document.referrer) {{
        const ref = new URL(document.referrer);
        if (ref.origin === location.origin && !ref.pathname.endsWith('/_admin')) {{
          location.assign(ref.href);
          return;
        }}
      }}
    }} catch {{}}
    if (history.length > 1) history.back();
    else location.assign(AP + '/?roots=1');
  }});
}}

syncThemeBtn();
}}
function syncThemeBtn() {{
  const cur = document.documentElement.dataset.theme || 'auto';
  if (themeBtn) {{
    themeBtn.textContent = cur === 'light' ? '☀ Light' : (cur === 'dark' ? '☾ Dark' : '◐ System');
    themeBtn.title = 'Theme: ' + cur + ' (click to cycle System / Light / Dark)';
  }}
  for (const b of themePills) {{
    b.setAttribute('aria-pressed', String(b.dataset.themeVal === cur));
  }}
}}
if (themeBtn) {{
  themeBtn.addEventListener('click', () => {{
    const cur = document.documentElement.dataset.theme || 'auto';
    applyAdminTheme(cur === 'auto' ? 'light' : (cur === 'light' ? 'dark' : 'auto'));
  }});
}}
for (const b of themePills) {{
  b.addEventListener('click', () => applyAdminTheme(b.dataset.themeVal || 'auto'));
}}
const accentSwatches = [...document.querySelectorAll('#admin-accent-swatches button[data-accent-val]')];
function syncAccentSwatches() {{
  const cur = document.documentElement.dataset.accent || 'brick';
  for (const b of accentSwatches) {{
    b.setAttribute('aria-pressed', String(b.dataset.accentVal === cur));
  }}
}}
for (const b of accentSwatches) {{
  b.addEventListener('click', async () => {{
    const val = b.dataset.accentVal || 'brick';
    document.documentElement.dataset.accent = val;
    syncAccentSwatches();
    const resp = await fetch(AP + '/_admin/api/settings', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{accent_color: val}}),
    }});
    if (resp.ok) msgEl.textContent = 'Accent color set to ' + val + '.';
  }});
}}
syncAccentSwatches();

const adminCloseBtn = document.getElementById('admin-close-btn');
if (adminCloseBtn) {{
  adminCloseBtn.addEventListener('click', () => {{
    try {{
      const ret = new URLSearchParams(location.search).get('return') || '';
      if (ret && ret.startsWith('/') && !ret.startsWith('//')) {{
        location.assign(ret);
        return;
      }}
      if (document.referrer) {{
        const ref = new URL(document.referrer);
        if (ref.origin === location.origin && !ref.pathname.endsWith('/_admin')) {{
          location.assign(ref.href);
          return;
        }}
      }}
    }} catch {{}}
    if (history.length > 1) history.back();
    else location.assign(AP + '/?roots=1');
  }});
}}

syncThemeBtn();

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

loadRoots();
</script>
</html>
"""
