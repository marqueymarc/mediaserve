"""On-root shared labels store and structured search query evaluator for MediaServe.

Modeled on Room 2D's shared labels architecture:
- Stored directly in the root as ``.mediaserve-labels.json`` (portable with the drive/folder).
- Protected by atomic temp-file + fsync + os.replace writes, ``flock`` locking, and
  ``ETag`` / ``If-Match`` optimistic concurrency.
- Supports folder label inheritance (labeling a folder labels its descendants in search).
- Filters out hidden paths when a root's passcode is locked.
"""
from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import plistlib
import re
import sys
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

LABELS_FILENAME = ".mediaserve-labels.json"
LABELS_LOCK_FILENAME = ".mediaserve-labels.lock"
FAVORITES_ID = "favorites"
FAVORITES_NAME = "Favorites"
MAX_LABEL_BYTES = 10 * 1024 * 1024
LABEL_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,100}$")

# macOS Finder tag color index -> canonical name
FINDER_COLOR_NAMES: dict[int, str] = {
    1: "Gray",
    2: "Green",
    3: "Purple",
    4: "Blue",
    5: "Yellow",
    6: "Red",
    7: "Orange",
}
_XATTR_USER_TAGS = b"com.apple.metadata:_kMDItemUserTags"
_XATTR_FINDER_INFO = b"com.apple.FinderInfo"
_LIBC = None
if sys.platform == "darwin":
    try:
        _LIBC = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        _LIBC.getxattr.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_uint32,
            ctypes.c_int,
        ]
        _LIBC.getxattr.restype = ctypes.c_ssize_t
    except Exception:
        _LIBC = None


def _getxattr_bytes(path_bytes: bytes, attr: bytes) -> bytes | None:
    if _LIBC is None:
        return None
    buf = ctypes.create_string_buffer(4096)
    n = _LIBC.getxattr(path_bytes, attr, buf, len(buf), 0, 0)
    if n < 0:
        err = ctypes.get_errno()
        if err == errno.ERANGE:
            need = _LIBC.getxattr(path_bytes, attr, None, 0, 0, 0)
            if need <= 0 or need > 262144:
                return None
            buf = ctypes.create_string_buffer(need)
            n = _LIBC.getxattr(path_bytes, attr, buf, need, 0, 0)
            if n < 0:
                return None
        else:
            return None
    return buf.raw[:n] if n > 0 else None


def finder_tag_id(name: str) -> str:
    return "fs:" + fold_label_name(name)


def read_finder_tags(path: Path | str) -> list[dict[str, Any]]:
    """Read macOS Finder tags (name + color index 0-7) from xattrs. Fast (~2us) & safe."""
    if _LIBC is None:
        return []
    try:
        pbytes = os.fsencode(str(path))
    except Exception:
        return []
    raw = _getxattr_bytes(pbytes, _XATTR_USER_TAGS)
    tags: list[dict[str, Any]] = []
    seen: set[str] = set()
    if raw:
        try:
            parsed = plistlib.loads(raw)
        except Exception:
            parsed = None
        if isinstance(parsed, list):
            for entry in parsed:
                if not isinstance(entry, str) or not entry.strip():
                    continue
                if "\n" in entry:
                    name_part, col_part = entry.rsplit("\n", 1)
                    try:
                        color_idx = int(col_part.strip())
                        if not (0 <= color_idx <= 7):
                            color_idx = 0
                    except ValueError:
                        name_part = entry
                        color_idx = 0
                else:
                    name_part = entry
                    color_idx = 0
                clean_name = " ".join(name_part.split())
                if not clean_name:
                    continue
                tid = finder_tag_id(clean_name)
                if tid in seen:
                    continue
                seen.add(tid)
                tags.append({"id": tid, "name": clean_name, "color": color_idx})
            return tags
    # Fallback: legacy FinderInfo 3-bit color label (bytes 8..9, mask 0x000E)
    finfo = _getxattr_bytes(pbytes, _XATTR_FINDER_INFO)
    if finfo and len(finfo) >= 10:
        flags = (finfo[8] << 8) | finfo[9]
        col = (flags >> 1) & 0x07
        if col in FINDER_COLOR_NAMES:
            cname = FINDER_COLOR_NAMES[col]
            tags.append({"id": finder_tag_id(cname), "name": cname, "color": col})
    return tags


def read_finder_tags_with_inheritance(
    full_path: Path,
    root_real: str,
    dir_cache: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (direct_finder_tags, inherited_finder_tags) walking up to root_real."""
    if _LIBC is None:
        return [], []
    cache = dir_cache if dir_cache is not None else {}
    direct = read_finder_tags(full_path)
    direct_ids = {t["id"] for t in direct}
    inherited: list[dict[str, Any]] = []
    seen_inh: set[str] = set()
    try:
        cur = os.path.dirname(os.path.realpath(str(full_path)))
    except OSError:
        return direct, []
    root_norm = os.path.realpath(root_real)
    # Walk ancestors strictly inside root_norm (and include root_norm itself if tagged)
    while cur and (cur == root_norm or cur.startswith(root_norm + os.sep)):
        if cur not in cache:
            cache[cur] = read_finder_tags(cur)
        for t in cache[cur]:
            if t["id"] not in direct_ids and t["id"] not in seen_inh:
                seen_inh.add(t["id"])
                inherited.append(t)
        if cur == root_norm:
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return direct, inherited


class FinderTagCache:
    """Thread-safe per-root TTL cache for macOS Finder tags (avoids repeated xattr syscalls)."""

    TTL_SECS = 300.0

    def __init__(self, mount_point: Path) -> None:
        self.mount_point = mount_point
        self._lock = threading.Lock()
        # path_str -> (monotonic_ts, ctime_ns, tags_list)
        self._entries: dict[str, tuple[float, int, list[dict[str, Any]]]] = {}
        self._known_tags: dict[str, dict[str, Any]] = {}
        self._warming = False
        self._last_warm: float = 0.0

    def get_tags(self, path_str: str, ctime_ns: int = 0) -> list[dict[str, Any]]:
        if _LIBC is None:
            return []
        now = time.monotonic()
        with self._lock:
            hit = self._entries.get(path_str)
            if hit is not None:
                ts, cached_ct, tags = hit
                if (now - ts) < self.TTL_SECS and (ctime_ns == 0 or cached_ct == 0 or cached_ct == ctime_ns):
                    return tags
        tags = read_finder_tags(path_str)
        with self._lock:
            self._entries[path_str] = (now, ctime_ns, tags)
            for t in tags:
                self._known_tags.setdefault(t["id"], t)
        return tags

    def get_with_inheritance(
        self,
        full_path: Path | str,
        root_real: str,
        dir_memo: dict[str, list[dict[str, Any]]] | None = None,
        ctime_ns: int = 0,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Fast cached (direct_tags, inherited_tags) without per-file realpath() overhead."""
        if _LIBC is None:
            return [], []
        full_str = str(full_path)
        direct = self.get_tags(full_str, ctime_ns=ctime_ns)
        direct_ids = {t["id"] for t in direct}
        memo = dir_memo if dir_memo is not None else {}
        cur = os.path.dirname(full_str)
        inherited: list[dict[str, Any]] = []
        seen_inh: set[str] = set()
        # Collect ancestor chain up to root_real (or mount_point)
        ancestors: list[str] = []
        root_prefix = root_real.rstrip(os.sep)
        while cur and (cur == root_prefix or cur.startswith(root_prefix + os.sep)):
            if cur in memo:
                for t in memo[cur]:
                    if t["id"] not in direct_ids and t["id"] not in seen_inh:
                        seen_inh.add(t["id"])
                        inherited.append(t)
                break
            ancestors.append(cur)
            if cur == root_prefix:
                break
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        if ancestors:
            # Build cumulative ancestor tags top-down so every dir in memo holds its full chain
            base_chain: list[dict[str, Any]] = list(memo.get(cur, []))
            for d in reversed(ancestors):
                d_tags = self.get_tags(d)
                seen_d = {t["id"] for t in base_chain}
                for t in d_tags:
                    if t["id"] not in seen_d:
                        seen_d.add(t["id"])
                        base_chain.append(t)
                memo[d] = list(base_chain)
            for t in base_chain:
                if t["id"] not in direct_ids and t["id"] not in seen_inh:
                    seen_inh.add(t["id"])
                    inherited.append(t)
        return direct, inherited

    def known_tags(self) -> list[dict[str, Any]]:
        with self._lock:
            return sorted(self._known_tags.values(), key=lambda t: t["name"].lower())

    def warm_async(self, hidden_names: frozenset[str]) -> None:
        """Warm the Finder tag cache in the background (at most once per TTL)."""
        if _LIBC is None or not self.mount_point.is_dir():
            return
        now = time.monotonic()
        with self._lock:
            if self._warming or (now - self._last_warm) < self.TTL_SECS:
                return
            self._warming = True

        def _worker() -> None:
            deadline = time.monotonic() + 8.0
            try:
                root_real = os.path.realpath(str(self.mount_point))
                self.get_tags(root_real)
                for cur_root, dirs, files in os.walk(root_real):
                    if time.monotonic() > deadline:
                        break
                    dirs[:] = [d for d in dirs if d not in hidden_names and not d.startswith(".")]
                    self.get_tags(cur_root)
                    for f in files:
                        if f in hidden_names or f.startswith("."):
                            continue
                        self.get_tags(os.path.join(cur_root, f))
                        if time.monotonic() > deadline:
                            break
            except OSError:
                pass
            finally:
                with self._lock:
                    self._warming = False
                    self._last_warm = time.monotonic()

        threading.Thread(target=_worker, name="mediaserve-finder-tags", daemon=True).start()


class PreconditionFailedError(Exception):
    """Raised when an If-Match ETag does not match the current on-disk revision."""


class ReadOnlyRootError(Exception):
    """Raised when the root directory is read-only or unavailable for writing."""


def fold_label_name(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(name or "")).split()).lower()


def normalize_item_path(raw: str) -> str:
    """Normalize a root-relative item path to '/a/b/c' without trailing slash."""
    s = str(raw or "").strip().replace("\\", "/")
    if not s or "\x00" in s:
        raise ValueError("Invalid item path.")
    parts = [p for p in s.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"Invalid item path: {raw!r}")
    if parts[0] in (LABELS_FILENAME, LABELS_LOCK_FILENAME):
        raise ValueError("Cannot label internal metadata file.")
    return "/" + "/".join(parts)


def default_labels_data() -> dict[str, Any]:
    return {
        "version": 1,
        "labels": [
            {"id": FAVORITES_ID, "name": FAVORITES_NAME, "items": []},
        ],
    }


def encode_labels(data: dict[str, Any]) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def compute_etag(payload: bytes) -> str:
    return '"' + hashlib.sha256(payload).hexdigest() + '"'


def validate_labels_payload(data: Any) -> dict[str, Any]:
    """Validate and normalize a labels JSON payload (modeled on r2d labels-api.py)."""
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("labels"), list):
        raise ValueError("Invalid labels payload.")
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    clean_labels: list[dict[str, Any]] = []
    for entry in data["labels"]:
        if not isinstance(entry, dict):
            raise ValueError("Invalid label entry.")
        key = entry.get("id")
        name = entry.get("name")
        items = entry.get("items")
        if not isinstance(key, str) or not LABEL_ID_RE.fullmatch(key):
            raise ValueError("Invalid label ID.")
        if not isinstance(name, str) or not name.strip() or len(name.encode("utf-16-le")) > 120:
            raise ValueError("Invalid label name.")
        clean_name = " ".join(name.split())
        folded = fold_label_name(clean_name)
        if (
            not folded
            or key in seen_ids
            or folded in seen_names
            or (key == FAVORITES_ID and clean_name != FAVORITES_NAME)
            or (key != FAVORITES_ID and folded == FAVORITES_ID)
        ):
            raise ValueError("Duplicate or reserved label.")
        if not isinstance(items, list):
            raise ValueError("Label items must be a list.")
        clean_items: list[str] = []
        seen_items: set[str] = set()
        for raw_p in items:
            if not isinstance(raw_p, str) or len(raw_p) > 2048:
                raise ValueError("Invalid item path.")
            norm = normalize_item_path(raw_p)
            if norm not in seen_items:
                seen_items.add(norm)
                clean_items.append(norm)
        seen_ids.add(key)
        seen_names.add(folded)
        clean_labels.append({"id": key, "name": clean_name, "items": clean_items})
    if FAVORITES_ID not in seen_ids:
        raise ValueError("Missing Favorites label.")
    return {"version": 1, "labels": clean_labels}


def _atomic_write(path: Path, payload: bytes) -> None:
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".mediaserve-labels-", delete=False) as tmp:
            pending = Path(tmp.name)
            try:
                tmp.write(payload)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(pending, path)
            finally:
                pending.unlink(missing_ok=True)
    except OSError as exc:
        if exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM):
            raise ReadOnlyRootError("This root is read-only; labels cannot be modified.") from exc
        raise


def _path_ancestors(norm_path: str) -> list[str]:
    """Return ancestor directory paths for '/a/b/c.jpg' -> ['/a', '/a/b']."""
    parts = norm_path.strip("/").split("/")
    if len(parts) <= 1:
        return []
    out: list[str] = []
    acc = ""
    for seg in parts[:-1]:
        acc += "/" + seg
        out.append(acc)
    return out


class LabelIndex:
    """Fast in-memory lookup for direct + folder-inherited labels."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.labels: list[dict[str, Any]] = list(data.get("labels", []))
        self.by_id: dict[str, dict[str, Any]] = {}
        self.folded_name_by_id: dict[str, str] = {}
        self.direct_by_path: dict[str, list[str]] = {}
        for lbl in self.labels:
            lid = lbl["id"]
            self.by_id[lid] = lbl
            self.folded_name_by_id[lid] = fold_label_name(lbl["name"])
            for p in lbl.get("items", []):
                self.direct_by_path.setdefault(p, []).append(lid)

    def effective_for_path(self, item_path: str) -> tuple[list[str], list[str]]:
        """Return (direct_label_ids, inherited_label_ids) for a normalized item path."""
        direct = list(self.direct_by_path.get(item_path, ()))
        direct_set = set(direct)
        inherited: list[str] = []
        seen_inh: set[str] = set()
        for anc in _path_ancestors(item_path):
            for lid in self.direct_by_path.get(anc, ()):
                if lid not in direct_set and lid not in seen_inh:
                    seen_inh.add(lid)
                    inherited.append(lid)
        return direct, inherited

    def all_ids_for_path(self, item_path: str) -> set[str]:
        direct, inherited = self.effective_for_path(item_path)
        return set(direct) | set(inherited)

    def register_finder_tags(self, tags: list[dict[str, Any]]) -> None:
        for t in tags:
            tid = t["id"]
            if tid not in self.folded_name_by_id:
                self.folded_name_by_id[tid] = fold_label_name(t["name"])

    def matches_label_query(self, query_val: str, eff_ids: set[str]) -> bool:
        q = fold_label_name(query_val)
        if not q:
            return False
        if q.startswith("fs:"):
            return q in eff_ids
        if q in ("fav", "favorite", "favorites"):
            return FAVORITES_ID in eff_ids
        for lid in eff_ids:
            if lid.lower() == q or q in self.folded_name_by_id.get(lid, ""):
                return True
        return False


class LabelStore:
    """Per-root on-disk label store backed by <root>/.mediaserve-labels.json."""

    def __init__(self, mount_point: Path) -> None:
        self.mount_point = mount_point
        self.db_path = mount_point / LABELS_FILENAME
        self.lock_path = mount_point / LABELS_LOCK_FILENAME
        self._lock = threading.Lock()
        self._cached_sig: tuple[int, int] | None = None
        self._cached_bytes: bytes | None = None
        self._cached_data: dict[str, Any] | None = None
        self._cached_index: LabelIndex | None = None

    def is_writable(self) -> bool:
        if not self.mount_point.is_dir():
            return False
        if self.db_path.exists():
            return os.access(self.db_path, os.W_OK) and os.access(self.mount_point, os.W_OK)
        return os.access(self.mount_point, os.W_OK)

    def _read_disk_unlocked(self) -> tuple[bytes, dict[str, Any]]:
        if not self.db_path.is_file():
            data = default_labels_data()
            return encode_labels(data), data
        raw = self.db_path.read_bytes()
        try:
            data = validate_labels_payload(json.loads(raw.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            data = default_labels_data()
            raw = encode_labels(data)
        return raw, data

    def _refresh_cache(self) -> tuple[bytes, dict[str, Any], LabelIndex]:
        with self._lock:
            if not self.mount_point.is_dir():
                data = default_labels_data()
                raw = encode_labels(data)
                return raw, data, LabelIndex(data)
            try:
                st = self.db_path.stat()
                sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
            except OSError:
                sig = None
            if sig is not None and sig == self._cached_sig and self._cached_data is not None and self._cached_bytes is not None and self._cached_index is not None:
                return self._cached_bytes, self._cached_data, self._cached_index
            if sig is None and self._cached_sig is None and self._cached_data is not None and self._cached_bytes is not None and self._cached_index is not None:
                return self._cached_bytes, self._cached_data, self._cached_index
            try:
                raw, data = self._read_disk_unlocked()
            except OSError:
                data = default_labels_data()
                raw = encode_labels(data)
            idx = LabelIndex(data)
            self._cached_sig = sig
            self._cached_bytes = raw
            self._cached_data = data
            self._cached_index = idx
            return raw, data, idx

    def _invalidate_cache(self) -> None:
        with self._lock:
            self._cached_sig = None
            self._cached_bytes = None
            self._cached_data = None
            self._cached_index = None

    def get(self) -> tuple[bytes, dict[str, Any], str]:
        raw, data, _ = self._refresh_cache()
        return raw, data, compute_etag(raw)

    def get_index(self) -> LabelIndex:
        _, _, idx = self._refresh_cache()
        return idx

    def _open_flock(self, exclusive: bool):
        if not self.mount_point.is_dir():
            raise ReadOnlyRootError("Root directory is unavailable.")
        try:
            fh = self.lock_path.open("a")
        except OSError as exc:
            if exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM):
                raise ReadOnlyRootError("This root is read-only; labels cannot be modified.") from exc
            raise
        fcntl.flock(fh, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        return fh

    def put(self, raw_body: bytes, if_match: str) -> tuple[bytes, dict[str, Any], str]:
        if not raw_body or len(raw_body) > MAX_LABEL_BYTES:
            raise ValueError("Invalid labels payload size.")
        parsed = json.loads(raw_body.decode("utf-8"))
        validated = validate_labels_payload(parsed)
        updated = encode_labels(validated)
        fh = self._open_flock(exclusive=True)
        try:
            current_raw, _ = self._read_disk_unlocked()
            current_etag = compute_etag(current_raw)
            if if_match != current_etag:
                raise PreconditionFailedError("Labels changed elsewhere. Try again.")
            if updated != current_raw:
                _atomic_write(self.db_path, updated)
                self._invalidate_cache()
            return updated, validated, compute_etag(updated)
        finally:
            fh.close()

    def toggle_item(
        self,
        item_path: str,
        label_id: str | None = None,
        assigned: bool | None = None,
        create_name: str | None = None,
    ) -> tuple[bytes, dict[str, Any], str, str]:
        """Atomically toggle or set a label assignment (optionally creating a new label).

        Returns ``(raw_bytes, data, etag, target_label_id)``.
        """
        norm_path = normalize_item_path(item_path)
        fh = self._open_flock(exclusive=True)
        try:
            _, data = self._read_disk_unlocked()
            labels: list[dict[str, Any]] = data["labels"]
            target: dict[str, Any] | None = None
            if create_name is not None:
                clean_name = " ".join(str(create_name).split())
                if not clean_name or len(clean_name.encode("utf-16-le")) > 120:
                    raise ValueError("Invalid label name.")
                folded = fold_label_name(clean_name)
                for lbl in labels:
                    if fold_label_name(lbl["name"]) == folded:
                        target = lbl
                        break
                if target is None:
                    new_id = str(uuid.uuid4())
                    target = {"id": new_id, "name": clean_name, "items": []}
                    labels.append(target)
            else:
                if not label_id:
                    raise ValueError("Missing label_id.")
                for lbl in labels:
                    if lbl["id"] == label_id:
                        target = lbl
                        break
                if target is None:
                    raise ValueError(f"Unknown label: {label_id}")

            items: list[str] = list(target["items"])
            present = norm_path in items
            want = (not present) if assigned is None else bool(assigned)
            if want and not present:
                items.append(norm_path)
            elif not want and present:
                items = [p for p in items if p != norm_path]
            target["items"] = items

            validated = validate_labels_payload(data)
            updated = encode_labels(validated)
            _atomic_write(self.db_path, updated)
            self._invalidate_cache()
            return updated, validated, compute_etag(updated), target["id"]
        finally:
            fh.close()


def filter_labels_for_visibility(
    data: dict[str, Any],
    hidden_paths: list[str],
    unlocked: bool,
    is_hidden_fn: Any,
) -> dict[str, Any]:
    """Strip hidden item paths from labels when the root is passcode-locked."""
    if unlocked or not hidden_paths:
        return data
    out_labels = []
    for lbl in data.get("labels", []):
        vis_items = [p for p in lbl.get("items", []) if not is_hidden_fn(p.lstrip("/"), hidden_paths)]
        out_labels.append({"id": lbl["id"], "name": lbl["name"], "items": vis_items})
    return {"version": data.get("version", 1), "labels": out_labels}


# ---------------------------------------------------------------------------
# Structured Search Query Parser & Evaluator (modeled on r2d)
# Supports: "exact phrase", OR, NOT, -exclude, (grouping),
# label:/tag:, ext:, type:/kind:, path:/in:, is:hidden|visible|labeled|unlabeled|fav
# ---------------------------------------------------------------------------

@dataclass
class _Tok:
    kind: str  # "WORD" | "LPAREN" | "RPAREN" | "OR" | "NOT"
    val: str
    quoted: bool = False


def _tokenize_query(raw: str) -> list[_Tok]:
    s = str(raw or "")
    n = len(s)
    i = 0
    tokens: list[_Tok] = []
    while i < n:
        ch = s[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "(":
            tokens.append(_Tok("LPAREN", "("))
            i += 1
            continue
        if ch == ")":
            tokens.append(_Tok("RPAREN", ")"))
            i += 1
            continue
        if ch == '"':
            j = i + 1
            buf: list[str] = []
            while j < n and s[j] != '"':
                if s[j] == "\\" and j + 1 < n:
                    buf.append(s[j + 1])
                    j += 2
                else:
                    buf.append(s[j])
                    j += 1
            val = "".join(buf)
            i = j + 1 if j < n else n
            if val:
                tokens.append(_Tok("WORD", val, quoted=True))
            continue
        # Read unquoted token, allowing prefix:"quoted value" (e.g. label:"My Favs" or -label:"My Favs")
        j = i
        buf = []
        quoted_part = False
        while j < n and not s[j].isspace() and s[j] not in "()":
            if s[j] == '"':
                quoted_part = True
                j += 1
                while j < n and s[j] != '"':
                    if s[j] == "\\" and j + 1 < n:
                        buf.append(s[j + 1])
                        j += 2
                    else:
                        buf.append(s[j])
                        j += 1
                if j < n:
                    j += 1
            else:
                buf.append(s[j])
                j += 1
        word = "".join(buf)
        i = j
        if not word:
            continue
        if not quoted_part and word == "OR":
            tokens.append(_Tok("OR", "OR"))
        elif not quoted_part and word == "NOT":
            tokens.append(_Tok("NOT", "NOT"))
        elif not quoted_part and word == "AND":
            continue
        else:
            tokens.append(_Tok("WORD", word, quoted=quoted_part))
    return tokens


@dataclass
class _Pred:
    field: str | None
    value: str


@dataclass
class _Not:
    child: Any


@dataclass
class _And:
    children: list[Any]


@dataclass
class _Or:
    children: list[Any]


_FIELD_NAMES = frozenset({"label", "tag", "ext", "type", "kind", "path", "in", "is"})


def _make_pred(tok: _Tok) -> Any:
    raw = tok.val
    negated = False
    if not tok.quoted and raw.startswith("-") and len(raw) > 1:
        negated = True
        raw = raw[1:]
    field: str | None = None
    val = raw
    if ":" in raw:
        f, rest = raw.split(":", 1)
        fl = f.lower()
        if fl in _FIELD_NAMES and rest:
            field = fl
            val = rest
    node: Any = _Pred(field=field, value=val.lower())
    return _Not(node) if negated else node


def parse_search_query(raw: str) -> Any:
    """Parse a structured search string into a boolean AST (or None if empty)."""
    tokens = _tokenize_query(raw)
    if not tokens:
        return None
    pos = 0

    def peek() -> _Tok | None:
        return tokens[pos] if pos < len(tokens) else None

    def parse_or() -> Any:
        nonlocal pos
        left = parse_and()
        if left is None:
            return None
        items = [left]
        while peek() and peek().kind == "OR":
            pos += 1
            right = parse_and()
            if right is not None:
                items.append(right)
        return items[0] if len(items) == 1 else _Or(items)

    def parse_and() -> Any:
        items = []
        while True:
            t = peek()
            if t is None or t.kind in ("OR", "RPAREN"):
                break
            node = parse_not()
            if node is not None:
                items.append(node)
        if not items:
            return None
        return items[0] if len(items) == 1 else _And(items)

    def parse_not() -> Any:
        nonlocal pos
        t = peek()
        if t and t.kind == "NOT":
            pos += 1
            child = parse_not()
            return _Not(child) if child is not None else None
        return parse_atom()

    def parse_atom() -> Any:
        nonlocal pos
        t = peek()
        if t is None:
            return None
        if t.kind == "LPAREN":
            pos += 1
            inner = parse_or()
            if peek() and peek().kind == "RPAREN":
                pos += 1
            return inner
        if t.kind == "WORD":
            pos += 1
            return _make_pred(t)
        pos += 1
        return None

    ast = parse_or()
    return ast


def ast_needs_finder_tags(ast: Any) -> bool:
    """Return True only when the query explicitly filters by labels or Finder tags."""
    if ast is None:
        return False
    if isinstance(ast, (_And, _Or)):
        return any(ast_needs_finder_tags(c) for c in ast.children)
    if isinstance(ast, _Not):
        return ast_needs_finder_tags(ast.child)
    if isinstance(ast, _Pred):
        if ast.field in ("label", "tag"):
            return True
        if ast.field == "is" and ast.value in ("labeled", "tagged", "unlabeled", "untagged"):
            return True
    return False


def matches_search_ast(
    ast: Any,
    item: dict[str, Any],
    eff_label_ids: set[str],
    label_index: LabelIndex,
    unlocked: bool,
) -> bool:
    """Evaluate a parsed search AST against a media/folder item."""
    if ast is None:
        return True
    if isinstance(ast, _And):
        return all(matches_search_ast(c, item, eff_label_ids, label_index, unlocked) for c in ast.children)
    if isinstance(ast, _Or):
        return any(matches_search_ast(c, item, eff_label_ids, label_index, unlocked) for c in ast.children)
    if isinstance(ast, _Not):
        return not matches_search_ast(ast.child, item, eff_label_ids, label_index, unlocked)
    if isinstance(ast, _Pred):
        f = ast.field
        v = ast.value
        if f is None:
            rel = str(item.get("rel", "")).lower()
            if item.get("is_dir"):
                rel += "/"
            if v in rel:
                return True
            for lid in eff_label_ids:
                if v in label_index.folded_name_by_id.get(lid, ""):
                    return True
            return False
        if f in ("label", "tag"):
            return label_index.matches_label_query(v, eff_label_ids)
        if f == "ext":
            if item.get("is_dir"):
                return False
            want = v if v.startswith(".") else "." + v
            name = str(item.get("name", "")).lower()
            return name.endswith(want)
        if f in ("type", "kind"):
            kind = str(item.get("kind", "")).lower()
            if v in ("image", "images", "img", "photo", "photos"):
                return kind == "image"
            if v in ("video", "videos", "vid", "movie", "movies"):
                return kind in ("video", "legacy-video")
            if v in ("folder", "folders", "dir", "dirs"):
                return kind == "dir" or bool(item.get("is_dir"))
            return kind == v
        if f in ("path", "in"):
            p = str(item.get("path", "")).lower()
            if item.get("is_dir"):
                p += "/"
            return v in p
        if f == "is":
            if v == "hidden":
                return bool(unlocked and item.get("is_hidden"))
            if v == "visible":
                return not bool(item.get("is_hidden"))
            if v in ("labeled", "tagged"):
                return len(eff_label_ids) > 0
            if v in ("unlabeled", "untagged"):
                return len(eff_label_ids) == 0
            if v in ("fav", "favorite", "favorites"):
                return FAVORITES_ID in eff_label_ids
            return False
    return True
