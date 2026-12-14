# MediaServe

A lightweight, read-only, multi-root web media browser, WebDAV server, macOS app, and Apple TV (`tvOS`) client — built with Python's standard library and native macOS tools (`sips`, `hdiutil`, `diskutil`, `LocalAuthentication`, and optional `ffmpeg`).

MediaServe binds strictly to `127.0.0.1` and stays completely network-agnostic: use it locally, or put any HTTPS reverse proxy in front of it (Tailscale Serve, Cloudflare Tunnel, Caddy, nginx, or SSH port forwarding).

## Highlights

- **Multi-root browsing:** Serve any number of local folders, encrypted `.sparsebundle`/`.dmg` disk images, or external APFS volumes from one server (`127.0.0.1:8770`).
- **Auto-deduced storage & remote mount/unmount:** Automatically detects local folders, `.sparsebundle`/`.dmg` encryption (`hdiutil isencrypted`), and APFS volume UUIDs (`diskutil`), with sanitized rate-limited unlock/mount and unmount controls.
- **Fast on-the-fly media:**
  - `320px` JPEG thumbnails via built-in macOS `sips` (images & PDFs) and optional `ffmpeg` (videos), with shimmer placeholders and automatic retry.
  - Transparent HEIC/HEIF/TIFF-to-JPEG conversion (`/_view`) so iPhone photos render in every browser (including misnamed `.jpeg` files containing HEIC data).
  - Hardware-accelerated H.264/AAC transcoding (`h264_videotoolbox` with `libx264` fallback) for legacy videos (`.wmv`, `.rm`, `.rmvb`, `.avi`, `.flv`, `.mkv`, etc.) with HTTP `206` Range streaming.
  - Graceful degradation if `ffmpeg` isn't installed — image/PDF thumbnails and native MP4/MOV playback continue working, with a notice suggesting `brew install ffmpeg`.
- **Rich web UI (desktop & mobile):**
  - List & Grid views, infinite scroll, multi-select `All | Images | Videos | Folders` filter pills, independent persistent `Recursive` preorder tree view with depth indentation and minimal folder collapse (`▾`/`▸`), and **Media only** mode (default ON) that hides non-media files and folders without media.
  - Unified lightbox for images & videos with `←`/`→` arrows, `F` Fill zoom, `−`/`+`/wheel scaling (`25%`–`400%`), pan, looping variable-speed slideshow (`Space`, `↑`/`↓` for `1s`–`20s`), and autohiding header.
  - System / Light / Dark theme toggle.
- **Privacy & hidden items (files untouched on disk):**
  - Hide individual files or folders in MediaServe (`404 Not Found` when locked across listings, recursive search, WebDAV, thumbnails, and direct URLs).
  - Protected by a salted PBKDF2-SHA256 passcode with signed `HttpOnly` unlock cookies, plus native **macOS Touch ID / Login Password** or CLI reset for forgotten passcodes.
  - Per-root `cache_mode`: `on_root` (`.mediaserve-cache/` stays inside encrypted volumes), `ephemeral` (wiped on unmount/exit), or `local` (`~/Library/Caches/MediaServe/`).
- **Read-only WebDAV (`/webdav/`):** Connect directly from Infuse, VLC, Owlfiles, or macOS Finder.
- **Native macOS App & Apple TV (`tvOS`) Client:**
  - `MediaServe.app` menu-bar/Dock app with native folder picker (clean macOS TCC permissions) and optional headless LaunchAgent startup.
  - Native SwiftUI Apple TV app in [`appletv/MediaServeTV/`](appletv/MediaServeTV/) (see [`appletv/README.md`](appletv/README.md)).

## Requirements

- **macOS 12+** (uses `/usr/bin/python3`, built-in `sips`, `hdiutil`, `diskutil`, and `LocalAuthentication`)
- **Optional:** `ffmpeg` (`brew install ffmpeg`) for video thumbnails and legacy video transcoding (`.wmv`, `.rm`, `.avi`, `.mkv`, etc.)
- **Optional (for Apple TV app):** Xcode with the tvOS SDK

## Installation

### Option A: Homebrew (recommended once tap is published)

```bash
brew tap <your-github-user>/mediaserve
brew install mediaserve
```

### Option B: From source

```bash
git clone https://github.com/<your-github-user>/mediaserve.git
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
   This starts MediaServe silently in the background on login with no browser window.

## Remote Access (Optional Reverse Proxy)

MediaServe binds only to `127.0.0.1:8770`. To access all roots, WebDAV, and (optionally) Admin remotely over HTTPS, put a reverse proxy in front of it under a subpath (e.g. `/ms`):

1. Set `"base_path": "/ms"` (and optionally `"allow_remote_admin": true`) in `~/Library/Application Support/MediaServe/config.json` (or enable **Remote Admin** in `/_admin`).
2. Example with **Tailscale Serve**:
   ```bash
   tailscale serve --bg --set-path=/ms http://127.0.0.1:8770/ms
   ```
   Every root you add in MediaServe is then reachable at `https://<your-host>.<your-tailnet>.ts.net/ms/<slug>/`, and WebDAV is at `https://<your-host>.<your-tailnet>.ts.net/ms/webdav/`.
   See [`contrib/tailscale-expose.sh`](contrib/tailscale-expose.sh) for an optional helper script.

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
- **Local caches** (when `cache_mode: "local"`): `~/Library/Caches/MediaServe/<slug>/`
- **On-root caches** (when `cache_mode: "on_root"`): `<root>/.mediaserve-cache/` (hidden from listings)
- **Logs** (when using LaunchAgent): `~/Library/Logs/MediaServe/mediaserve.log`

## Development & Tests

```bash
/usr/bin/python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
