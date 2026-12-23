# Design Notes: Google Photos Integration for MediaServe

> **Status:** Design notes (deferred for a future branch).  
> **Goal:** Pull selected Google Photos albums into MediaServe, cache them on a configurable external-disk root for fast offline browsing and Ken Burns slideshows, and support incremental updates when reconnecting.

---

## 1. OAuth & Google Cloud Project Requirements

**Yes — a personal Google Cloud project is required.** There is no anonymous or shared "built-in" OAuth client for Google Photos Picker; every desktop/self-hosted app must authenticate through a Google Cloud project with the **Google Photos Picker API** enabled.

### Minimal One-Time Setup (Personal Use, Free, No Review)
1. Create a Google Cloud project (e.g. `mediaserve-local`) at `console.cloud.google.com`.
2. Enable **Google Photos Picker API** (`photospicker.googleapis.com`).
3. Configure the **OAuth Consent Screen**:
   - User Type: **External**, Publishing Status: **Testing**.
   - Add only your own Google account under **Test users** (no Google verification review or privacy policy needed while in Testing mode).
   - Scope: `https://www.googleapis.com/auth/photospicker.mediaitems.readonly`.
4. Create an **OAuth Client ID** (Application type: **Desktop app** or Web app with `http://127.0.0.1:8770/_admin/gphotos/callback` redirect URI).
5. Save `client_id` and `client_secret` in MediaServe's local config (`~/Library/Application Support/MediaServe/gphotos-oauth.json`, `0600` permissions, never stored on the external disk or committed to git).

### Important Testing-Mode OAuth Quirk
- In Google Cloud **Testing** mode, OAuth **refresh tokens expire after 7 days** (a Google platform rule).
- MediaServe should handle this gracefully: when a refresh fails with `invalid_grant`, show a single **"Reconnect Google Photos"** button in Admin / the Google Photos root header that re-runs the loopback OAuth flow in ~2 clicks.

---

## 2. Real-World Google Photos Picker API Constraints

Following Google's March 31, 2025 removal of `photoslibrary.readonly`:

| Capability | Status under Picker API | Design Implication |
|---|---|---|
| List user's existing albums via API | **Not available** | User navigates to albums inside Google's hosted Picker UI (`pickerUri`). |
| Select multiple photos from an album | **Supported** (up to 2,000 items / session) | On desktop, click first → `Shift+click` last grabs an entire album quickly. |
| Album name returned in picked items | **Not returned** | User supplies/selects a target album folder name in MediaServe before or after picking. |
| `mediaFile.baseUrl` lifetime | **~60 minutes** | Stream immediately for instant viewing, while downloading to local cache in the background before expiry. |
| Silent background sync of album changes | **Not available** (sessions expire; user must confirm in Picker) | "Update on reconnect" = 1-click incremental re-pick that diffs by stable `mediaItem.id` and only downloads new items. |

---

## 3. Storage & Caching Architecture (External-Disk Root)

Rather than keeping photos purely ephemeral, storing cached albums in a **real directory on an external disk** (e.g. `/Volumes/ext/GooglePhotos/` or a user-chosen path in Admin) gives the best of both worlds:

1. **Instant playback + permanent offline cache**:
   - As soon as a Picker session finishes, MediaServe creates the album folder and immediately serves thumbnails/media by **streaming** via `baseUrl` (with the OAuth Bearer token) for items not yet downloaded, while a background worker downloads the originals (`baseUrl=d` for images, `baseUrl=dv` for videos) into the external-disk folder.
   - Once downloaded, MediaServe serves directly from disk — surviving Google's 60-minute URL expiry, working offline, and supporting full Range streaming for video + iPhone Ken Burns slideshows.
2. **Automatic external-disk awareness**:
   - The Google Photos cache root is registered as a normal MediaServe root (or auto-mounted sparsebundle/external volume path).
   - If the external disk is disconnected, MediaServe shows the existing disconnected-volume state cleanly; when reconnected, all cached albums, thumbnails, and `.mediaserve-labels.json` labels reappear immediately.
3. **100% compatibility with all existing MediaServe features**:
   - Because cached albums are normal folders (`<cache_root>/<Album Name>/<filename>`), `RootTreeIndex`, recursive list/grid view, folding, search, on-root `.mediaserve-labels.json`, per-root open password, and AirPlay/Ken Burns all work with zero duplication.

### On-Disk Layout & Manifest
```text
/Volumes/ext/GooglePhotos/
├── .mediaserve-labels.json          # Normal MediaServe labels & favorites
├── .mediaserve-cache/               # Normal MediaServe thumbnails
├── <Album A>/
│   ├── .gphotos-album.json          # Manifest mapping mediaItem.id -> local file & metadata
│   ├── IMG_1042.jpg
│   └── ...
└── <Album B>/
    ├── .gphotos-album.json
    └── ...
```

**`.gphotos-album.json` schema:**
```json
{
  "version": 1,
  "album_name": "Album A",
  "last_synced_at": "2026-12-22T17:00:00Z",
  "items": {
    "<google_media_item_id>": {
      "filename": "IMG_1042.jpg",
      "create_time": "2025-08-14T19:22:10Z",
      "mime_type": "image/jpeg",
      "width": 4032,
      "height": 3024,
      "cached": true,
      "cached_size": 3145728
    }
  }
}
```
- Filenames preserve original names (disambiguating collisions with a short ID suffix) and set file `mtime` to Google's `createTime` so MediaServe's `Modified` sort reflects the actual photo date!

---

## 4. Multi-Album Workflow & Incremental Update on Reconnect

### Adding Multiple Albums
1. In Admin (or a **"＋ Google Photos"** button on the Google Photos root):
   - Enter an album name (e.g. `Italy 2025`) or choose an existing album folder to update.
   - Click **Pick Photos** → MediaServe calls `POST https://photospicker.googleapis.com/v1/sessions` (`pickingConfig.maxItemCount = 2000`) and opens `pickerUri` in a popup/tab.
   - Select the album's items in Google's UI and click **Done**.
   - MediaServe polls `GET /v1/sessions/{id}` until `mediaItemsSet == true`, fetches all pages from `GET /v1/mediaItems?sessionId={id}`, then deletes the session (`DELETE /v1/sessions/{id}`) once downloading completes.
2. Repeat for as many albums as desired — each becomes its own subfolder under the external-disk root.

### Incremental Update on Reconnect
- When you click **Update Album** on an existing album (or reconnect after being offline):
  - MediaServe checks OAuth token validity (prompting 1-click reconnect if the 7-day Testing refresh token expired).
  - Opens the Picker for that album.
  - Diffs the returned `mediaItem.id`s against `.gphotos-album.json`:
    - **Already cached (`id` present & file exists on disk):** skipped (zero re-download).
    - **New `id`:** streamed immediately + queued for background download to disk.
    - **Sync mode option:** *Add new only* (default, safe) or *Mirror selection* (optionally removes local files not in the new selection).
- If the background download was interrupted (e.g. Mac slept or external disk unplugged mid-download), any item still marked `cached: false` is retried while its `baseUrl` is fresh, or flagged as *"Needs re-pick"* if its 60-minute URL expired before finishing.

---

## 5. Optional Future Abstraction: `RootBackend`

If we later want **live** non-filesystem backends alongside local/cached roots (e.g., **macOS Apple Photos Library** via `Photos.sqlite`, **Immich**, or **Google Drive**), we can introduce a thin `RootBackend` protocol in `mediaserve/backends.py`:

- `get_snapshot(include_dots) -> list[TreeEntry]`
- `list_dir(rel_path) -> list[dict]`
- `open_thumb(path, width) -> bytes | Path`
- `open_media(path, byte_range) -> stream | Path`
- `label_store_path() -> Path` (on-root for local disks; `~/Library/Application Support/MediaServe/labels/<slug>.json` for remote/read-only backends)

For Google Photos specifically, the **external-disk cached root + streaming fallback** approach can be built first with minimal changes to `server.py`, and later sits cleanly on top of `RootBackend` if desired.

---

## 6. Suggested Implementation Phases (When Ready)

1. **Phase 1 — OAuth & Picker Client (`mediaserve/gphotos.py`)**:
   - Loopback OAuth flow, token storage (`0600`), Picker session create/poll/list/delete, `baseUrl` proxy helper.
2. **Phase 2 — External-Disk Album Cache & Manifest Sync**:
   - Configurable cache root path in Admin (defaulting to a folder on an external volume when mounted), `.gphotos-album.json` manifest diffing, concurrent background downloader (`ThreadPoolExecutor`, preserving `createTime` mtimes), and invalidating `RootTreeIndex` as downloads land.
3. **Phase 3 — UI Controls**:
   - Admin setup card (OAuth credentials + cache root picker + Reconnect button).
   - "＋ Pick Album" / "↻ Update Album" / "🗑 Remove Cached Album" actions with live download progress in the status bar.
