"""Fast per-root in-memory directory tree index using parallel os.scandir() + deferred stat().

Combines two CLI-style speed tricks:
1. ``os.scandir()`` reads ``name`` and ``is_dir()`` from ``readdir``'s ``d_type`` without
   calling ``stat()`` on every file; ``stat()`` is deferred strictly to items that match
   a search (and cached on the entry once fetched).
2. A background-warmed per-root in-memory snapshot lets searches, Finder-tag filters,
   and label filters across 20,000+ files execute in milliseconds, with quiet background
   TTL refresh and zero Spotlight dependency (works on encrypted sparsebundles & external drives).
"""
from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from .cache import ALL_THUMB_EXTS, CONVERT_IMAGE_EXTS, LEGACY_VIDEO_EXTS, VIDEO_THUMB_EXTS, VIEWABLE_IMAGE_EXTS
from .labels import FinderTagCache

ALL_MEDIA_EXTS = VIEWABLE_IMAGE_EXTS | VIDEO_THUMB_EXTS | LEGACY_VIDEO_EXTS


class TreeEntry:
    """Compact in-memory representation of a file or folder in a root."""

    __slots__ = (
        "path",
        "rel_clean",
        "name",
        "is_dir",
        "kind",
        "ext",
        "is_dot",
        "full_path",
        "has_media",
        "fs_tags",
        "fs_inherited_tags",
        "size",
        "mtime_ts",
        "mtime_str",
        "mtime_ns",
        "stat_loaded",
    )

    def __init__(
        self,
        path: str,
        rel_clean: str,
        name: str,
        is_dir: bool,
        kind: str,
        ext: str,
        is_dot: bool,
        full_path: str,
        fs_tags: list[dict[str, Any]],
        fs_inherited_tags: list[dict[str, Any]],
    ) -> None:
        self.path = path
        self.rel_clean = rel_clean
        self.name = name
        self.is_dir = is_dir
        self.kind = kind
        self.ext = ext
        self.is_dot = is_dot
        self.full_path = full_path
        self.has_media = (not is_dir) and (ext in ALL_MEDIA_EXTS)
        self.fs_tags = fs_tags
        self.fs_inherited_tags = fs_inherited_tags
        self.size: int = 0
        self.mtime_ts: float = 0.0
        self.mtime_str: str = ""
        self.mtime_ns: int = 0
        self.stat_loaded: bool = False

    def ensure_stat(self) -> bool:
        """Lazily populate size/mtime via os.stat() only when this entry matches a query."""
        if self.stat_loaded:
            return True
        try:
            st = os.stat(self.full_path)
        except OSError:
            return False
        self.size = 0 if self.is_dir else st.st_size
        self.mtime_ts = st.st_mtime
        self.mtime_str = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        self.mtime_ns = st.st_mtime_ns
        self.stat_loaded = True
        return True


def _classify(name: str, is_dir: bool) -> tuple[str, str]:
    if is_dir:
        return "dir", ""
    _, ext = os.path.splitext(name)
    ext_l = ext.lower()
    if ext_l in VIEWABLE_IMAGE_EXTS:
        return "image", ext_l
    if ext_l in LEGACY_VIDEO_EXTS:
        return "legacy-video", ext_l
    if ext_l in VIDEO_THUMB_EXTS:
        return "video", ext_l
    return "file", ext_l


class RootTreeIndex:
    """Thread-safe per-root in-memory snapshot of all files & folders."""

    SOFT_TTL_SECS = 60.0   # trigger quiet background refresh after 60s
    HARD_TTL_SECS = 300.0  # force sync refresh if older than 5m

    def __init__(self, mount_point: Path, finder_tags: FinderTagCache, hidden_names: frozenset[str]) -> None:
        self.mount_point = mount_point
        self.finder_tags = finder_tags
        self.hidden_names = hidden_names
        self._lock = threading.Lock()
        self._entries: list[TreeEntry] | None = None
        self._built_at: float = 0.0
        self._building: bool = False
        self._ready_ev = threading.Event()

    def invalidate(self) -> None:
        with self._lock:
            self._entries = None
            self._built_at = 0.0

    def _scan_subtree(
        self,
        dir_full: str,
        rel_prefix: str,
        parent_fs_chain: list[dict[str, Any]],
        in_dot_tree: bool,
    ) -> tuple[list[TreeEntry], bool]:
        """Recursively scan a directory with os.scandir() (no per-file stat())."""
        out: list[TreeEntry] = []
        any_media = False
        try:
            with os.scandir(dir_full) as it:
                raw_entries = list(it)
        except OSError:
            return out, False

        dirs_to_walk: list[tuple[str, str, TreeEntry, list[dict[str, Any]], bool]] = []
        for de in raw_entries:
            name = de.name
            if name in self.hidden_names:
                continue
            is_dot = in_dot_tree or name.startswith(".")
            try:
                is_dir = de.is_dir(follow_symlinks=True)
                if not is_dir and not de.is_file(follow_symlinks=True):
                    continue
            except OSError:
                continue
            rel_clean = f"{rel_prefix}/{name}" if rel_prefix else name
            full_path = de.path
            kind, ext = _classify(name, is_dir)
            direct_fs = self.finder_tags.get_tags(full_path)
            if direct_fs:
                direct_ids = {t["id"] for t in direct_fs}
                inh_fs = [t for t in parent_fs_chain if t["id"] not in direct_ids]
            else:
                inh_fs = parent_fs_chain
            te = TreeEntry(
                path="/" + rel_clean,
                rel_clean=rel_clean,
                name=name,
                is_dir=is_dir,
                kind=kind,
                ext=ext,
                is_dot=is_dot,
                full_path=full_path,
                fs_tags=direct_fs,
                fs_inherited_tags=inh_fs,
            )
            out.append(te)
            if is_dir:
                next_chain = list(parent_fs_chain)
                if direct_fs:
                    seen = {t["id"] for t in next_chain}
                    for t in direct_fs:
                        if t["id"] not in seen:
                            seen.add(t["id"])
                            next_chain.append(t)
                dirs_to_walk.append((full_path, rel_clean, te, next_chain, is_dot))
            elif te.has_media:
                any_media = True

        for sub_full, sub_rel, dir_te, sub_chain, sub_dot in dirs_to_walk:
            sub_entries, sub_has_media = self._scan_subtree(sub_full, sub_rel, sub_chain, sub_dot)
            dir_te.has_media = sub_has_media
            if sub_has_media:
                any_media = True
            out.extend(sub_entries)

        return out, any_media

    def _build_snapshot(self) -> list[TreeEntry]:
        if not self.mount_point.is_dir():
            return []
        root_real = os.path.realpath(str(self.mount_point))
        root_fs = self.finder_tags.get_tags(root_real)

        # Scan top-level entries, then fan out top-level subdirectories in parallel
        try:
            with os.scandir(root_real) as it:
                top_raw = list(it)
        except OSError:
            return []

        top_entries: list[TreeEntry] = []
        sub_jobs: list[tuple[str, str, TreeEntry, list[dict[str, Any]], bool]] = []
        for de in top_raw:
            name = de.name
            if name in self.hidden_names:
                continue
            is_dot = name.startswith(".")
            try:
                is_dir = de.is_dir(follow_symlinks=True)
                if not is_dir and not de.is_file(follow_symlinks=True):
                    continue
            except OSError:
                continue
            full_path = de.path
            kind, ext = _classify(name, is_dir)
            direct_fs = self.finder_tags.get_tags(full_path)
            if direct_fs:
                direct_ids = {t["id"] for t in direct_fs}
                inh_fs = [t for t in root_fs if t["id"] not in direct_ids]
            else:
                inh_fs = root_fs
            te = TreeEntry(
                path="/" + name,
                rel_clean=name,
                name=name,
                is_dir=is_dir,
                kind=kind,
                ext=ext,
                is_dot=is_dot,
                full_path=full_path,
                fs_tags=direct_fs,
                fs_inherited_tags=inh_fs,
            )
            top_entries.append(te)
            if is_dir:
                next_chain = list(root_fs)
                if direct_fs:
                    seen = {t["id"] for t in next_chain}
                    for t in direct_fs:
                        if t["id"] not in seen:
                            seen.add(t["id"])
                            next_chain.append(t)
                sub_jobs.append((full_path, name, te, next_chain, is_dot))

        all_entries: list[TreeEntry] = list(top_entries)
        if len(sub_jobs) >= 2:
            workers = min(4, len(sub_jobs))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [
                    (dir_te, pool.submit(self._scan_subtree, sub_full, sub_rel, sub_chain, sub_dot))
                    for sub_full, sub_rel, dir_te, sub_chain, sub_dot in sub_jobs
                ]
                for dir_te, fut in futs:
                    sub_entries, sub_has_media = fut.result()
                    dir_te.has_media = sub_has_media
                    all_entries.extend(sub_entries)
        else:
            for sub_full, sub_rel, dir_te, sub_chain, sub_dot in sub_jobs:
                sub_entries, sub_has_media = self._scan_subtree(sub_full, sub_rel, sub_chain, sub_dot)
                dir_te.has_media = sub_has_media
                all_entries.extend(sub_entries)

        return all_entries

    def warm_async(self, force: bool = False) -> None:
        """Start a background scan if none is running and snapshot is missing/stale."""
        if not self.mount_point.is_dir():
            return
        now = time.monotonic()
        with self._lock:
            if self._building:
                return
            if not force and self._entries is not None and (now - self._built_at) < self.SOFT_TTL_SECS:
                return
            self._building = True
            self._ready_ev.clear()

        def _worker() -> None:
            try:
                entries = self._build_snapshot()
                with self._lock:
                    self._entries = entries
                    self._built_at = time.monotonic()
            except OSError:
                pass
            finally:
                with self._lock:
                    self._building = False
                    self._ready_ev.set()

        threading.Thread(target=_worker, name="mediaserve-tree-index", daemon=True).start()

    def get_snapshot(self) -> list[TreeEntry]:
        """Return cached entries immediately (triggering quiet refresh if soft-stale)."""
        now = time.monotonic()
        with self._lock:
            entries = self._entries
            age = now - self._built_at if entries is not None else float("inf")
            building = self._building

        if entries is not None:
            if age >= self.SOFT_TTL_SECS and not building:
                self.warm_async(force=True)
            if age < self.HARD_TTL_SECS:
                return entries

        # Cold or hard-stale: kick off build (or wait for in-flight build)
        self.warm_async(force=(entries is None or age >= self.HARD_TTL_SECS))
        self._ready_ev.wait(timeout=10.0)
        with self._lock:
            return list(self._entries) if self._entries is not None else []
