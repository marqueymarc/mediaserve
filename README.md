# MediaServe

A fast, multi-root macOS web media browser, on-root tagging & search engine, WebDAV server, macOS app, and Apple TV (`tvOS`) backend — built with Python's standard library and native macOS tools (`sips`, `hdiutil`, `diskutil`, `LocalAuthentication`, `libSystem` `getxattr`, and optional `ffmpeg`).

MediaServe binds strictly to `127.0.0.1` and stays completely network-agnostic: use it locally, or place any HTTPS reverse proxy in front of it (Tailscale Serve, Cloudflare Tunnel, Caddy, nginx, or SSH port forwarding) to browse your libraries cleanly on Mac, iPad, iPhone, and Apple TV.

## Highlights

- **Multi-root storage & remote mount/unmount:** Serve any number of local folders, encrypted `.sparsebundle`/`.dmg` disk images, or external APFS volumes from one server (`127.0.0.1:8770`). Automatically detects storage types, encryption (`hdiutil isencrypted`), and APFS volume UUIDs (`diskutil`), with rate-limited mount/unlock and unmount controls.
- **Portable on-root labeling & macOS Finder tags:**
  - Star (`☆`/`★`) and tag files or folders with custom labels stored directly inside each root (`.mediaserve-labels.json` — atomic writes, `flock` locking, `ETag`/`If-Match` concurrency, hidden from listings/downloads/WebDAV, with JSON backup export/import).
  - **Folder label inheritance:** Labeling a folder automatically applies that label to all descendant files and subfolders in search and display (visually distinguished with a dashed border).
  - **macOS Finder tag inheritance:** Reads native macOS Finder tags (`_kMDItemUserTags` + legacy `FinderInfo` color fallback) via `libSystem` `getxattr`, inherits parent folder tags, and shows matching Finder color dots (`🔴🟠🟡🟢🔵🟣⚪`) in pills and filter dropdowns.
  - Dedicated row of clickable label pills below each item with one-tap `×` removal, plus an appearing/disappearing **inline Labels popover** (`🏷 Label` / `L`, Favorite `S`) right inside the image/video lightbox (works even in native fullscreen).
- **Fast structured search & parallel `os.scandir()` tree index:**
  - Boolean query syntax with clickable **Search tips**: `"exact phrase"`, `OR`, `NOT`, `-exclude`, `(grouping)`, `label:`/`tag:`, `ext:`, `type:`, `path:`, `is:hidden`, `is:visible`, `is:labeled`, `is:unlabeled`, `is:fav`, and trailing-slash folder matching (`album/`).
  - Multi-label filter chips with **Match: ALL (AND) / ANY (OR)** toggle, synced to bookmarkable URL query parameters.
  - Background-warmed per-root `RootTreeIndex` using parallel `os.scandir()` and deferred `stat()` (works on local folders, external drives, and encrypted sparsebundles with no Spotlight dependency), plus in-memory client caching for millisecond filtering and sorting.
- **Cinema-grade 3-mode media viewer (`browse`, `zoom`, `slideshow`):**
  - Side-by-side DOM-recycled 3-slide swipe track with pre-decoded neighbors, GPU pinch-zoom/pan, macOS trackpad inertia swipe, and horizontal touch/trackpad swipe on videos.
  - Variable-speed looping slideshow (`1s`–`30s`, `Space` / double-tap, `↑`/`↓` speed), size-aware 3-state **Ken Burns** motion (`Off` / `KB` / `KB+` via `K`), and smooth `420ms` cross-fade on auto-advance.
  - **iPadOS & iOS standalone PWA:** Dynamic `/manifest.webmanifest` + standalone link routing (switching roots stays inside the Home Screen app without opening Safari sheets), always-fullscreen zero-chrome image viewing on iOS/iPadOS, large floating top-right close `✕`, and always-reachable video controls clear of the native scrubber.
- **Fast on-the-fly media processing:**
  - `320px` and `640px` Retina JPEG thumbnails via built-in macOS `sips` (images & PDFs) and optional `ffmpeg` (videos), with shimmer placeholders and automatic retry.
  - Transparent HEIC/HEIF/TIFF-to-JPEG conversion (`/_view`), including misnamed `.jpeg` files containing HEIC data.
  - Hardware-accelerated H.264/AAC transcoding (`h264_videotoolbox` with `libx264` fallback) for legacy videos (`.wmv`, `.rm`, `.rmvb`, `.avi`, `.flv`, `.mkv`, etc.) with HTTP `206` Range streaming, plus per-root **Autoplay videos** toggle in Admin.
- **List & Grid ergonomics:**
  - List & Grid views with adjustable thumbnail sizing slider (`110–420px` Grid, `40–240px` List), infinite scroll, sticky auto-hiding header, and anchor-preserving scroll.
  - Persistent `Recursive` preorder tree view (default ON) with saved collapsed folders, pixel-steady expand/collapse, natural leftmost current-folder row for direct folder labeling, and **Media only** mode.
  - Full keyboard + mouse-hover navigation (`↑`/`↓` select, `Enter` open, `→` expand/enter, `←` parent/collapse, `/` search, `Shift+L` private lock, `?` shortcuts popup) with roots, theme, dotfiles, and a shortcuts crib sheet organized cleanly in **Admin (`/_admin`)**.
- **Two-tier privacy & security (files untouched on disk):**
  - **Per-root Open Password:** Lock an entire root behind a PBKDF2-SHA256 password (`401` across HTML, APIs, thumbnails, streams, and WebDAV until unlocked) with `🔒 Lock Root`, Touch ID / Mac password reset, and one-click **Remove Password**.
  - **Per-item Private/Hidden mode:** Hide individual files or folders (`🔒`/`🔓`) so they return `404` when locked across listings, search, labels, thumbnails, WebDAV, and direct URLs, protected by a separate passcode (`Shift+L`) and Touch ID reset.
  - Signed `HttpOnly; SameSite=Strict` cookies backed by a persistent `0600` HMAC secret so restarts don't log out active sessions; per-root `cache_mode` (`on_root`, `ephemeral`, or `local`).
- **Read-only WebDAV (`/webdav/`), macOS App & Apple TV (`tvOS`) Client:**
  - Connect directly from Infuse, VLC, Owlfiles, or macOS Finder.
  - `MediaServe.app` menu-bar/Dock app with native folder picker and optional headless LaunchAgent startup, plus the native SwiftUI Apple TV app in [`appletv/MediaServeTV/`](appletv/MediaServeTV/).

## Requirements

- **macOS 12+** (uses `/usr/bin/python3`, built-in `sips`, `hdiutil`, `diskutil`, `LocalAuthentication`, and `libSystem` `getxattr`)
- **Optional:** `ffmpeg` (`brew install ffmpeg`) for video thumbnails and legacy video transcoding (`.wmv`, `.rm`, `.avi`, `.mkv`, etc.)
- **Optional (for Apple TV app):** Xcode with the tvOS SDK

## Installation

### Option A: From source

```bash
git clone https://github.com/marqueymarc/mediaserve.git
cd mediaserve

# Run directly from the CLI
./bin/mediaserve serve --open-admin

# Or build and install /Applications/MediaServe.app
./scripts/build-app.sh
open /Applications/MediaServe.app
```

To bundle a local `ffmpeg` binary inside `MediaServe.app` for portable use on another Mac:

```bash
./scripts/build-app.sh --bundle-ffmpeg
```

### Option B: Homebrew

```bash
brew tap marqueymarc/mediaserve
brew install mediaserve
```

## Quick Start

1. **Start MediaServe** (opens the Admin UI at `http://127.0.0.1:8770/_admin` on first run):
   ```bash
   open /Applications/MediaServe.app
   # or headless CLI:
   mediaserve serve
   ```
2. **Add roots** via the Admin UI (**Pick Folder…** / **Pick Image…**) or CLI:
   ```bash
   mediaserve add photos ~/Pictures
   mediaserve add archive /Volumes/MyEncryptedVolume
   mediaserve list
   ```
3. **Auto-start headless at login (optional):**
   ```bash
   mediaserve install-agent --use-app
   launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/dev.mediaserve.agent.plist
   ```

## Remote Access (Optional Reverse Proxy)

MediaServe binds only to `127.0.0.1:8770`. To access all roots, WebDAV, and (optionally) Admin remotely over HTTPS under a subpath (e.g. `/ms`):

1. Set `"base_path": "/ms"` (and optionally `"allow_remote_admin": true`) in `~/Library/Application Support/MediaServe/config.json` (or enable **Remote Admin** in `/_admin`).
2. Example with **Tailscale Serve**:
   ```bash
   tailscale serve --bg --set-path=/ms http://127.0.0.1:8770/ms
   ```
   Every root is then reachable at `https://<your-host>.<your-tailnet>.ts.net/ms/<slug>/`, Admin at `.../ms/_admin`, and WebDAV at `.../ms/webdav/`.
   On iPad/iPhone, use **Share → Add to Home Screen** from `/ms/` for the full standalone PWA experience.
   See [`contrib/tailscale-expose.sh`](contrib/tailscale-expose.sh) for an optional helper script.

## Keyboard Shortcuts

Press **`?`** anywhere in MediaServe (or check **Admin**) for the live shortcut sheet:

- **List & Gallery:** `↑`/`↓` select · `Enter` open · `→` expand/enter folder · `←` parent/collapse folder · `/` search · `Shift+L` private lock · `?` shortcuts
- **Image & Video Viewer:** `←`/`→` prev/next · `Space` slideshow · `↑`/`↓` slide speed · `K` Ken Burns (`Off`/`KB`/`KB+`) · `S` favorite · `L` labels popover · `F` fullscreen · `Z`/`+`/`−`/`0` zoom · `Esc` close

## CLI Reference

```text
mediaserve serve [--host 127.0.0.1] [--port 8770] [--open-admin]
mediaserve list [--json]
mediaserve add <slug> <path> [--cache-mode on_root|ephemeral|local]
mediaserve remove <slug>
mediaserve inspect <path>
mediaserve status [slug]
mediaserve mount <slug>
mediaserve unmount <slug>
mediaserve hide <slug> <rel_path>
mediaserve unhide <slug> <rel_path>
mediaserve reset-passcode <slug> [--clear]
mediaserve install-agent [--use-app] [--label dev.mediaserve.agent]
```

## Configuration & Storage Locations

- **Config:** `~/Library/Application Support/MediaServe/config.json` (`chmod 600`)
- **Cookie signing key:** `~/Library/Application Support/MediaServe/.cookie-secret` (`chmod 600`)
- **On-root labels:** `<root>/.mediaserve-labels.json` (portable with the root, hidden from listings/downloads)
- **On-root caches** (`cache_mode: "on_root"`): `<root>/.mediaserve-cache/` (hidden from listings)
- **Local caches** (`cache_mode: "local"`): `~/Library/Caches/MediaServe/<slug>/`
- **Logs** (when using LaunchAgent): `~/Library/Logs/MediaServe/mediaserve.log`

## Development & Tests

```bash
/usr/bin/python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
