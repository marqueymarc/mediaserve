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
        "has_dot_media",
        "fs_tags",
        "fs_inherited_tags",
        "fs_loaded",
        "size",
        "mtime_ts",
        "ctime_ts",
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
        self.has_dot_media = False
        self.fs_tags: list[dict[str, Any]] = []
        self.fs_inherited_tags: list[dict[str, Any]] = []
        self.fs_loaded: bool = False
        self.size: int = 0
        self.mtime_ts: float = 0.0
        self.ctime_ts: float = 0.0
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
        self.ctime_ts = float(getattr(st, "st_birthtime", st.st_ctime))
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


def _preorder_key(te: TreeEntry) -> list[tuple[int, str]]:
    parts = te.rel_clean.lower().split("/")
    if te.is_dir:
        return [(1, p) for p in parts]
    return [(1, p) for p in parts[:-1]] + [(0, parts[-1])]


class RootTreeIndex:
    """Thread-safe per-root in-memory snapshot of all files & folders."""

    SOFT_TTL_SECS = 300.0   # trigger quiet background refresh after 5m
    HARD_TTL_SECS = 1800.0  # force sync refresh if older than 30m

    def __init__(self, mount_point: Path, finder_tags: FinderTagCache, hidden_names: frozenset[str]) -> None:
        self.mount_point = mount_point
        self.finder_tags = finder_tags
        self.hidden_names = hidden_names
        self._lock = threading.Lock()
        self._dot_lock = threading.Lock()
        self._entries: list[TreeEntry] | None = None
        self._dot_dirs: list[tuple[str, str, TreeEntry]] = []
        self._dot_entries: list[TreeEntry] | None = None
        self._all_entries: list[TreeEntry] | None = None
        self._built_at: float = 0.0
        self._building: bool = False
        self._ready_ev = threading.Event()
        self._stat_warming: bool = False
        self._stat_gen: int = 0

    def invalidate(self) -> None:
        with self._lock:
            self._entries = None
            self._dot_dirs = []
            self._dot_entries = None
            self._all_entries = None
            self._built_at = 0.0
            self._stat_gen += 1

    def _scan_subtree(
        self,
        dir_full: str,
        rel_prefix: str,
        in_dot_tree: bool,
        skip_dots: bool = True,
    ) -> tuple[list[TreeEntry], bool, list[tuple[str, str, TreeEntry]]]:
        """Recursively scan a directory with os.scandir() (zero stat(), zero getxattr())."""
        out: list[TreeEntry] = []
        dot_dirs: list[tuple[str, str, TreeEntry]] = []
        any_media = False
        try:
            with os.scandir(dir_full) as it:
                raw_entries = list(it)
        except OSError:
            return out, False, dot_dirs

        dirs_to_walk: list[tuple[str, str, TreeEntry, bool]] = []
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
            te = TreeEntry(
                path="/" + rel_clean,
                rel_clean=rel_clean,
                name=name,
                is_dir=is_dir,
                kind=kind,
                ext=ext,
                is_dot=is_dot,
                full_path=full_path,
            )
            out.append(te)
            if is_dir:
                if skip_dots and is_dot:
                    dot_dirs.append((full_path, rel_clean, te))
                else:
                    dirs_to_walk.append((full_path, rel_clean, te, is_dot))
            elif te.has_media and (not skip_dots or not is_dot):
                any_media = True

        for sub_full, sub_rel, dir_te, sub_dot in dirs_to_walk:
            sub_entries, sub_has_media, sub_dots = self._scan_subtree(
                sub_full, sub_rel, sub_dot, skip_dots=skip_dots
            )
            dir_te.has_media = sub_has_media
            if sub_has_media and (not skip_dots or not sub_dot):
                any_media = True
            out.extend(sub_entries)
            if sub_dots:
                dot_dirs.extend(sub_dots)

        return out, any_media, dot_dirs

    def _build_snapshot(self) -> tuple[list[TreeEntry], list[tuple[str, str, TreeEntry]]]:
        if not self.mount_point.is_dir():
            return [], []
        root_real = os.path.realpath(str(self.mount_point))

        # Scan top-level entries, then fan out top-level subdirectories in parallel.
        # Dot-directories (e.g. .archive, .git) are deferred until show_hidden=True is requested.
        try:
            with os.scandir(root_real) as it:
                top_raw = list(it)
        except OSError:
            return [], []

        top_entries: list[TreeEntry] = []
        sub_jobs: list[tuple[str, str, TreeEntry, bool]] = []
        dot_dirs: list[tuple[str, str, TreeEntry]] = []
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
            te = TreeEntry(
                path="/" + name,
                rel_clean=name,
                name=name,
                is_dir=is_dir,
                kind=kind,
                ext=ext,
                is_dot=is_dot,
                full_path=full_path,
            )
            top_entries.append(te)
            if is_dir:
                if is_dot:
                    dot_dirs.append((full_path, name, te))
                else:
                    sub_jobs.append((full_path, name, te, is_dot))

        all_entries: list[TreeEntry] = list(top_entries)
        if len(sub_jobs) >= 2:
            workers = min(4, len(sub_jobs))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [
                    (dir_te, pool.submit(self._scan_subtree, sub_full, sub_rel, sub_dot, True))
                    for sub_full, sub_rel, dir_te, sub_dot in sub_jobs
                ]
                for dir_te, fut in futs:
                    sub_entries, sub_has_media, sub_dots = fut.result()
                    dir_te.has_media = sub_has_media
                    all_entries.extend(sub_entries)
                    if sub_dots:
                        dot_dirs.extend(sub_dots)
        else:
            for sub_full, sub_rel, dir_te, sub_dot in sub_jobs:
                sub_entries, sub_has_media, sub_dots = self._scan_subtree(sub_full, sub_rel, sub_dot, True)
                dir_te.has_media = sub_has_media
                all_entries.extend(sub_entries)
                if sub_dots:
                    dot_dirs.extend(sub_dots)

        all_entries.sort(key=_preorder_key)
        return all_entries, dot_dirs

    def _populate_finder_tags_bg(self, entries: list[TreeEntry]) -> None:
        """Phase 2: populate Finder tags on visible entries quietly in the background."""
        if not entries or not self.mount_point.is_dir():
            return
        root_real = os.path.realpath(str(self.mount_point))
        dir_memo: dict[str, list[dict[str, Any]]] = {}
        for te in entries:
            if not te.is_dot and not te.fs_loaded:
                d, inh = self.finder_tags.get_with_inheritance(te.full_path, root_real, dir_memo)
                te.fs_tags = d
                te.fs_inherited_tags = inh
                te.fs_loaded = True

    def ensure_entry_finder_tags(
        self,
        te: TreeEntry,
        root_real: str,
        dir_memo: dict[str, list[dict[str, Any]]],
    ) -> None:
        if not te.fs_loaded:
            d, inh = self.finder_tags.get_with_inheritance(te.full_path, root_real, dir_memo)
            te.fs_tags = d
            te.fs_inherited_tags = inh
            te.fs_loaded = True

    def warm_async(self, force: bool = False) -> None:
        """Start a fast background scandir pass, then warm Finder tags in Phase 2."""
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
            entries: list[TreeEntry] | None = None
            dot_dirs: list[tuple[str, str, TreeEntry]] = []
            try:
                entries, dot_dirs = self._build_snapshot()
                with self._lock:
                    self._entries = entries
                    self._dot_dirs = dot_dirs
                    self._dot_entries = None
                    self._all_entries = None
                    self._built_at = time.monotonic()
                    self._stat_gen += 1
            except OSError:
                pass
            finally:
                with self._lock:
                    self._building = False
                    self._ready_ev.set()

        threading.Thread(target=_worker, name="mediaserve-tree-index", daemon=True).start()

    def _ensure_all_entries(self, base: list[TreeEntry]) -> list[TreeEntry]:
        with self._lock:
            if self._all_entries is not None:
                return self._all_entries
            dot_dirs = list(self._dot_dirs)
        if not dot_dirs:
            return base
        with self._dot_lock:
            with self._lock:
                if self._all_entries is not None:
                    return self._all_entries
            extra: list[TreeEntry] = []
            base_dirs = {te.rel_clean: te for te in base if te.is_dir}
            for sub_full, sub_rel, dir_te in dot_dirs:
                sub_entries, sub_has_media, _ = self._scan_subtree(sub_full, sub_rel, True, skip_dots=False)
                dir_te.has_media = sub_has_media
                if sub_has_media:
                    dir_te.has_dot_media = True
                    probe = sub_rel
                    while "/" in probe:
                        probe = probe.rsplit("/", 1)[0]
                        anc = base_dirs.get(probe)
                        if anc is not None:
                            anc.has_dot_media = True
                extra.extend(sub_entries)
            merged = list(base) + extra
            merged.sort(key=_preorder_key)
            with self._lock:
                self._dot_entries = extra
                self._all_entries = merged
            return merged

    def get_snapshot(self, include_dots: bool = False) -> tuple[list[TreeEntry], bool]:
        """Return (entries, still_building). Entries are pre-sorted in preorder."""
        now = time.monotonic()
        with self._lock:
            entries = self._entries
            age = now - self._built_at if entries is not None else float("inf")
            building = self._building

        if entries is not None:
            if age >= self.SOFT_TTL_SECS and not building:
                self.warm_async(force=True)
            if age < self.HARD_TTL_SECS:
                if include_dots:
                    return self._ensure_all_entries(entries), False
                return entries, False

        self.warm_async(force=(entries is None or age >= self.HARD_TTL_SECS))
        ready = self._ready_ev.wait(timeout=25.0)
        with self._lock:
            if self._entries is not None:
                base = list(self._entries)
            else:
                return [], (not ready)
        if include_dots:
            return self._ensure_all_entries(base), False
        return base, False

    def warm_stats_async(self, entries: list[TreeEntry]) -> tuple[int, int, bool]:
        """Populate stat() in a background thread for large size/mtime sorts.

        Returns ``(done_count, total_count, in_progress)``.
        """
        total = len(entries)
        done = sum(1 for te in entries if te.stat_loaded)
        if done >= total:
            return done, total, False
        with self._lock:
            gen = self._stat_gen
            if self._stat_warming:
                return done, total, True
            self._stat_warming = True
            pending = [te for te in entries if not te.stat_loaded]

        def _stat_worker() -> None:
            try:
                for i, te in enumerate(pending):
                    if self._stat_gen != gen:
                        return
                    if not te.stat_loaded:
                        te.ensure_stat()
                    if (i & 255) == 255:
                        time.sleep(0.002)
            finally:
                with self._lock:
                    self._stat_warming = False

        threading.Thread(target=_stat_worker, name="mediaserve-stat-warm", daemon=True).start()
        return done, total, True
