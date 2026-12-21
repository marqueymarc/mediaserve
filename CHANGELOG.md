# Changelog

All notable changes to `mediaserve` are documented here.

## [0.9.0] - 2026-12-21

### Added
- **On-root portable labeling & Favorites (`.mediaserve-labels.json`):** Star (`☆`/`★`) and tag files or folders with custom labels stored directly inside each root (atomic writes, `flock` locking, `ETag`/`If-Match` concurrency, hidden from listings/downloads/WebDAV). Supports **folder label inheritance** (tagging a folder automatically tags its descendants in search and UI with a dashed indicator), removable inline `×` label pills on a dedicated row below each item, a **Manage Root Labels** modal (create/rename/delete + JSON backup export/import), and an appearing/disappearing **inline Labels popover** (`🏷 Label` / `L`, Favorite `S`) inside the image/video lightbox that works even in native fullscreen.
- **macOS Finder tag inheritance:** Reads native macOS Finder tags (`com.apple.metadata:_kMDItemUserTags` + legacy `FinderInfo` fallback) via `libSystem` `getxattr`, inherits folder Finder tags, displays colored Finder dots in pills and dropdowns (`🔴🟠🟡🟢🔵🟣⚪`), and makes them searchable (`label:red`, `is:labeled`, etc.).
- **Structured boolean search & fast parallel `os.scandir()` tree index (`RootTreeIndex`):** Supports `"exact phrase"`, `OR`, `NOT`, `-exclude`, `(grouping)`, `label:`/`tag:`, `ext:`, `type:`, `path:`, `is:hidden`, `is:visible`, `is:labeled`, `is:unlabeled`, `is:fav`, trailing-slash folder matching (`bl/`), multi-label chips with **Match: ALL (AND) / ANY (OR)**, and clickable Search tips. Backed by a background-warmed per-root `RootTreeIndex` with parallel `os.scandir()`, deferred `stat()`, and client-side `recursiveCatalog` caching for millisecond filtering.
- **Per-root Open Password gate & persistent cookie secret:** Lock any entire root behind a salted PBKDF2-SHA256 password (blocking HTML browse, APIs, thumbnails, streams, and WebDAV with `401` until unlocked), with a `🔒 Lock Root` header button, Touch ID / Mac password reset, dedicated **Remove Password** control in Admin, and a persistent `0600` HMAC signing key (`~/.Library/Application Support/MediaServe/.cookie-secret`) so restarts don't log out active sessions.
- **Per-root Video Autoplay toggle:** Enable or disable automatic video playback per root in Admin (respected in both the lightbox and `/_play`).
- **iPadOS & iOS standalone PWA polish:** Dynamic `/manifest.webmanifest` covering the full app prefix + standalone same-origin link interception so switching roots never triggers iPadOS's in-app Safari sheet; always-fullscreen zero-chrome image viewing on iOS/iPadOS (grid & list); large floating top-right close `✕` button; never-hiding video controls with top/bottom scrubber clearance and horizontal touch/trackpad swipe on videos.
- **List view ergonomics & cleaner header:** Recursive defaults to ON (persisted), collapsed folders & scroll/selection persist per directory, tapping a folder icon/row collapses/expands (while folder name opens it) with pixel-steady viewport anchoring, current folder appears naturally as the leftmost tree root when browsing subfolders, `↑`/`↓`/`Enter`/`←`/`→`/`/`/`?` keyboard navigation synced with mouse hover, bigger list action buttons with lock icons (`🔒`/`🔓`) for private items, and Roots/Theme/Dotfiles/Shortcuts consolidated into Admin + a `⌨ Shortcuts` (`?`) popup.

## [0.8.0] - 2026-12-21

### Added
- **Ken Burns slideshow motion (`Off` / `KB` / `KB+`) & auto cross-fade:** Reusable `assets/slideshow-fx.js` module with size-aware top/middle-weighted pan/zoom trajectories (`K` shortcut + `KB` button) and smooth `420ms` cross-fade on auto-advance (keeping slide animation on drag/keys).
- **Full-bleed app icons & favicons:** Updated MediaServe favicon and Apple Touch icon to full-bleed artwork without white borders.

## [0.7.0] - 2026-12-20

### Added
- **3-mode media viewer (`browse`, `zoom`, `slideshow`) & native 3-slide swipe track:** Side-by-side `[prev | current | next]` DOM-recycled carousel with pre-decoded neighbors, smooth `340ms` slide transitions, macOS trackpad/Magic Mouse inertia-aware horizontal swiping, and GPU `translate3d + scale` pinch-zoom/panning.
- **Touch-friendly slideshow timing & bottom control bar:** Added a paired slideshow interval selector (`1s`–`30s`) next to `▶ Slide`, docked the viewer controls to the bottom on both desktop and iPad (clear of browser tabs), and added `apple-mobile-web-app-capable` + `viewport-fit=cover` meta tags for standalone iPad Home Screen mode.
- **Gallery thumbnail sizing (Grid & List) + `640px` hi-res thumbnails:** Added a persistent `−` / slider / `+` thumbnail size control (`110px–420px` in Grid with responsive `auto-fill` + `4:3` cards, `40px–240px` in List) with on-demand `/_thumb?...&w=640` upgrades for crisp Retina display.
- **Sticky auto-hiding gallery header & anchor-preserving scroll:** `<header>` + `.subbar` tuck away on scroll down, reappear on scroll up or top-edge hover, and keep your topmost visible item anchored when changing filters, sort order, or List ↔ Grid view.
- **Deep-linking (`?view=`), Hybrid Back, Native Share (`⤴ Share`), & auto scroll restore:** Opening an image pushes one history entry (`?view=<rel>`) and uses `replaceState` while swiping so Back closes the viewer once and goes to parent/root next; added `⤴ Share` (`navigator.share` / clipboard fallback) and persistent `localStorage` gallery scroll restore across browser restarts.
- **Unlocked-only `🙈 Hidden` filter & `is:hidden` search token:** Filter directly to hidden items (combinable with `Images`, `Videos`, `Folders`, and `Recursive` via `/_api/search?hidden_only=1`), with zero leakage when locked.
- **Keyboard & mouse shortcuts:** `Enter` in gallery opens focused or center-most media item; double-click anywhere on a List row opens it; `F` toggles viewer fullscreen; `Z` toggles `2×` zoom; `⌘`/`Ctrl`/`Alt` shortcuts pass through cleanly to macOS/browser; double-tap/double-click toggles slideshow.

### Fixed
- **Fill-mode advance flash & desktop sizing:** Eliminated unscaled native-resolution flashes during image/slideshow advance and fixed CSS Grid row stretching on desktop image view.
- **iPad slideshow chrome & in-place privacy toggling:** Restricted hover tracking to mouse pointers so iPad slideshows immediately hide chrome; hiding/unhiding items updates the DOM in-place without reloading or jumping to the top; closing the viewer scrolls List/Grid to the last viewed image.
- **Decoupled macOS slideshow from browser fullscreen:** Desktop slideshow runs cleanly in-window while `⛶` / `F` controls true fullscreen independently (iPad slideshows continue to auto-enter fullscreen to hide Safari's tab bar).

## [0.6.1] - 2026-12-15

### Fixed
- **Stable macOS TCC permissions:** `MediaServe.app` now spawns `python3` as a child process instead of `execv` in headless/LaunchAgent mode so it preserves `MediaServe.app`'s TCC identity, and `build-app.sh` automatically signs with any local `Apple Development` certificate (or `CODESIGN_IDENTITY`) so rebuilds/upgrades don't invalidate folder permissions.
- **One-click Privacy Settings on blocked folders:** Added **Open Files & Folders Settings…** and **Open Full Disk Access…** buttons (`POST /<slug>/_api/open-privacy`, localhost-only) to the Folder Access Blocked page (plus auto-reload once granted and removed the duplicate message line).

## [0.6.0] - 2026-12-14

### Added
- **Read-only WebDAV endpoint (`/webdav/` and `/ms/webdav/`):** Supports `OPTIONS`, `PROPFIND` (Depth 0/1), `GET`, and `HEAD` with HTTP `206` Range streaming, respecting hidden items (`404` when locked) and Media-only filtering — works natively with Infuse, VLC, Owlfiles, and macOS Finder over Tailscale HTTPS.
- **JSON browse APIs (`/_api/roots`, `/<slug>/_api/list`):** Clean JSON endpoints for native clients (including the Apple TV `MediaServeTV` app).

## [0.5.3] - 2026-12-14

### Added
- **Discreet play badge on video thumbnails:** Added a subtle circular `▶` indicator in the bottom-right corner of video thumbnails in both List and Grid views so videos are immediately distinguishable from stills.

## [0.5.2] - 2026-12-14

### Added
- **Subpath prefix (`base_path`) & Remote Admin (`allow_remote_admin`):** MediaServe can now be mounted under a reverse-proxy prefix (e.g. `/ms`) while continuing to work unprefixed on `127.0.0.1`. Enabling **Remote Admin** in `/_admin` allows `⊞ Roots`, `⚙ Admin`, and `🙈` Hide controls from remote devices (such as iPhone over Tailscale).
- **Mobile layout improvements:** Bigger list-view thumbnails (`68×68px`) and grid cards on narrow screens, locked horizontal page overflow (`overflow-x: clip`), and disabled unzoomed side-to-side touch dragging in the lightbox so vertical scrolling and viewing on iPhone stay steady.

## [0.5.1] - 2026-12-14

### Changed
- **Media only by default:** Extended the system-wide **Media only** toggle (`hide_empty_media_dirs`, default ON) to hide non-media files (`.md`, `.txt`, `.json`, `.py`, `.zip`, etc.) in addition to folders without media across both normal and `Recursive` views. Unchecking **Media only** in `/_admin` shows all files and folders.

## [0.5.0] - 2026-12-14

### Added
- **Hide folder subtrees without media (system-wide, default ON):** `hide_empty_media_dirs` setting in `config.json` + **Hide non-media folders** checkbox in `/_admin`. Omits folders whose subtrees contain no visible images or videos in both normal folder view and `Recursive` search.
- **Minimal folder collapse (`▾` / `▸`):** Folders in `Recursive` list view now have a minimal disclosure chevron to collapse/expand their entire subtree cleanly (works with infinite scroll and lightbox).

## [0.4.3] - 2026-12-13

### Changed
- **Hide visible items while locked:** On localhost, you can now click `🙈` to hide any visible file or folder even while hidden items remain locked (unhiding still requires unlocking with the passcode).

## [0.4.2] - 2026-12-13

### Security
- **Protect hidden paths & unhide in `/_admin` when passcode is set:** `GET /_admin/api/roots` now omits `hidden_paths` (returning only `hidden_count`) and `POST /_admin/api/roots/<slug>/unhide` returns `403` whenever a root has a passcode set — requiring unlock in the browse view (or Touch ID / CLI passcode reset).

## [0.4.1] - 2026-12-13

### Fixed
- **First-time hide prompts for passcode:** Clicking `🙈` on a root without a passcode now prompts to set a passcode right away (`POST /<slug>/_api/init-passcode`), keeping you unlocked with `🔓 Lock` visible so items never vanish without a way to unlock.
- **Hidden-item recovery & Admin Privacy controls:** Added a `🔒 Hidden (N)` button in the localhost browse header when items are hidden without a passcode, a `🔒 Privacy` button on each root card in `/_admin`, and one-click `Unhide` buttons next to every hidden path in `/_admin`.

## [0.4.0] - 2026-12-13

### Added
- **Hidden items & folders in MediaServe (files untouched on disk):**
  - Hide or unhide individual files or folders per root (`🙈` / `👁` action in browsing view when unlocked, or via CLI `mediaserve hide` / `unhide`).
  - Strict **`404 Not Found`** enforcement when locked across directory listings, `Recursive` search, thumbnails, `/_view`, `/_stream`, and direct URLs.
  - Per-root **salted `scrypt` passcode** with signed `HttpOnly` unlock cookie (`🔒` / `🔓 Lock` button + `Shift+L` shortcut, 30-min TTL, rate-limited attempts).
  - **Admin passcode management:** Changing or clearing a passcode in `/_admin` requires the current passcode; resetting a forgotten passcode triggers native **macOS Touch ID / Mac Login Password** (`MediaServeAuth` via `LocalAuthentication`), or can be done from Terminal via `mediaserve reset-passcode <slug>`.
  - **Unlisted roots** option (`unlisted` checkbox in `/_admin`) to hide an entire root from the `/` Roots list.
- **Reliable slideshow looping:** Slideshow now wraps cleanly through all images even in folders mixed with videos.

### Fixed
- **Lightbox Fill layout & error guard:** Deferred `computeFillScale()` via `requestAnimationFrame` if stage layout isn't ready yet, recomputed on window resize, and added an image error message instead of a silent black screen.

## [0.3.8] - 2026-12-13

### Added
- **Slideshow speed control (`↑` / `↓`):** Press `↑` (faster) or `↓` (slower) in the lightbox to step slideshow speed across `1s, 1.5s, 2s, 3s, 4s, 6s, 8s, 12s, 20s` (persisted in `localStorage`, live-updating without interrupting playback, with a brief toast indicator and live speed on the Slide button).

## [0.3.7] - 2026-12-13

### Changed
- **Preorder tree sort for Recursive name view:** Default Name sort in `Recursive` mode now uses true preorder traversal (current folder's files, then each subfolder immediately followed by its own files and nested subfolders), so selecting `Folders` alongside `Images`/`Videos` shows each folder's media right underneath it instead of grouping all folders at the top.

## [0.3.6] - 2026-12-13

### Added
- **Recursive list hierarchy indent:** Nested items in `Recursive` list view now indent subtly by folder depth (`1.1rem` per level, capped at 6 levels) with a faint left guide border.

## [0.3.5] - 2026-12-13

### Changed
- **Start at Roots when last root is unmounted:** Launching `MediaServe.app` (or visiting `/`) only auto-redirects to `last_root` if it is currently mounted/available; otherwise it lands on the Roots list.

## [0.3.4] - 2026-12-13

### Changed
- **Generic Admin placeholders:** Replaced specific example paths/slugs in `/_admin` with generic placeholders (`/path/to/folder`, `my-media`, `My Media`).
- **Fill zoom on videos:** `🔍 Fill` (and `F` / `Z` shortcuts) now works on both native and transcoded videos in the lightbox, scaling small videos up and fitting large videos cleanly to the full viewport.
- **Unmounted page navigation:** Added localhost-only `⊞ Roots` and `⚙ Admin` buttons (plus theme support) to the unmounted/offline page, and clarified the encrypted mount status wording.

## [0.3.3] - 2026-12-13

### Changed
- **New blue-gradient camera lens icon (toned-down B2):** Transparent macOS HIG squircle `MediaServe.icns` + `favicon.png` + `apple-touch-icon.png` used across `/Applications/MediaServe.app` and all web pages.
- **Dock icon + live toggle:** `MediaServe.app` now appears in both the Dock and the menu bar by default, with a live **Dock icon** toggle in `/_admin` and a **Show in Dock** toggle in the menu bar (`show_dock_icon` in `config.json`).

## [0.3.2] - 2026-12-13

### Changed
- **Non-interrupting slideshow navigation:** Arrow keys (`←`/`→`), prev/next clicks, swipes, and zoom shortcuts (`F`/`Z`/`+`/`-`/`0`) now work during slideshow playback without stopping it (manual navigation resets the 4s slide timer).

## [0.3.1] - 2026-12-13

### Changed
- **Install to `/Applications/MediaServe.app` by default:** `build-app.sh` and `install-agent --use-app` now default to `/Applications` (falling back to `~/Applications` if not writable).
- **3-state System / Light / Dark theme toggle:** Cycles `◐ System` → `☀ Light` → `☾ Dark` across Browse, Roots, and Admin UI.
- **Fill + Slideshow work together:** Toggling Fill no longer stops Slideshow, and starting Slideshow preserves Fill.
- **Autohiding lightbox header & arrows:** In play/view mode, `.lb-bar` and `.lb-nav` smoothly autohide after ~2.2s of mouse inactivity and reappear on pointer movement or hover, giving a true edge-to-edge full-viewport stage.

## [0.3.0] - 2026-12-13

### Added
- **Startup on last open root:** Visiting `/` (and launching `MediaServe.app` in your default browser) redirects automatically to your last opened root (or `/_admin` if no roots exist yet); `/?roots=1` opens the root switcher.
- **Admin & Roots links in browsing view:** Direct localhost browsing views now include `⊞ Roots` and `⚙ Admin` buttons (hidden automatically on any proxied/remote request).
- **Light / Dark theme toggle:** Persistent `☀ / ☾` toggle (`localStorage` `ms.theme`, defaulting to OS preference) across Browse, Roots, and Admin UI.
- **`F` keyboard shortcut** in the lightbox to cycle Fill ↔ Fit, and **selectable filename text** in the lightbox header.

### Fixed
- **Fill zoom bounds & scaling:** Fixed `.lb-stage` flex sizing (`min-height: 0`) and `.lb-bar` stacking so zoomed images never overlap the header, and changed Fill to scale to the larger dimension (`Math.min`) with zero clipping.
- **Misnamed HEIC/HEIF/TIFF files (e.g. `.jpeg` containing HEIC data):** Added 12-byte magic-header sniffing so inline image requests transparently convert misnamed HEIF/TIFF files to cached JPEG via `sips` (while `?download=1` still downloads the original file).

## [0.2.3] - 2026-12-13

### Fixed
- **Unicode filenames (macOS screenshots `.png`):** ASCII-sanitized the `Content-Disposition` `filename="..."` fallback (keeping exact UTF-8 in `filename*=UTF-8''...`) so files with non-Latin-1 characters like `\u202f` no longer crash HTTP header encoding.
- **HEIC / HEIF / TIFF rendering in all browsers:** Added on-the-fly cached JPEG conversion (`/_view?p=...` via `sips`) so HEIC/HEIF/TIFF photos render in Chrome, Firefox, and Safari lightboxes while Raw/Download links serve the original file.
- **Lightbox `🔍 Fill` zoom:** Toggling Fill now automatically scales each image to fill the viewport on load (persisting across arrow navigation), with `−`/`+`/wheel stepping smoothly from `25%` to `400%`.

## [0.2.2] - 2026-12-13

### Fixed
- Compiled `MediaServe.app` launcher as a native Cocoa menu-bar app (`NSApplication` + `NSStatusItem`) so `open MediaServe.app` and Finder double-clicks launch cleanly without macOS `-600` LaunchServices errors, add a menu-bar icon (Open Admin UI, Browse Roots, Quit), and cleanly stop the server on quit.

## [0.2.1] - 2026-12-13

### Fixed
- Lightbox zoom CSS: changed `.lb-stage.zoomed img` from `object-fit: none` to `object-fit: contain` so Retina-aware `1:1` and `−`/`+`/wheel scaling actually scale the image instead of only resizing its bounding box.

## [0.2.0] - 2026-12-13

### Changed
- **Network/proxy agnostic core:** Removed Tailscale & `golink` coupling from `mediaserve` core, config schema, CLI, and Admin UI. Moved optional Tailscale Serve + `golink` helper to `contrib/tailscale-expose.sh`.
- **Auto-deduced storage & encryption:** `inspect_path()` now deduces encryption automatically via `hdiutil isencrypted` and `diskutil info`, simplifying the Admin UI to a single path picker + auto-detected storage summary (with manual overrides tucked under Advanced).
- **Transcode by default with graceful `ffmpeg` degradation:** Legacy video transcoding is enabled automatically whenever `ffmpeg` is available (re-checked on every startup). If `ffmpeg` is missing, MediaServe logs and displays an install hint (`brew install ffmpeg`) while keeping image/PDF thumbnails and native video playback working.

### Added
- **MediaServe icon** (`assets/mediaserve.svg`, `assets/MediaServe.icns`, `assets/apple-touch-icon.png`) used for both `MediaServe.app` and web favicons (`/favicon.svg`, `/apple-touch-icon.png`, and per-root `/<slug>/favicon.svg`).
- Optional `--bundle-ffmpeg` flag in `scripts/build-app.sh` for portable self-contained `MediaServe.app` builds.

## [0.1.0] - 2026-12-13

### Added
- Initial multi-root read-only web media & file browser (`mediaserve`) with List/Grid views, infinite scroll, multi-select type filter pills, persistent Recursive toggle, thumbnails, H.264 Range transcoding, unified lightbox with Retina-aware `1:1` + smooth zoom, per-root cache modes (`on_root`, `ephemeral`, `local`), localhost-only Admin UI, CLI, and `MediaServe.app` bundle.
