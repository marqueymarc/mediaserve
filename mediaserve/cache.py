"""On-the-fly thumbnail and H.264 transcode caches supporting on_root, ephemeral, and local modes."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from .config import RootConfig, default_local_cache_root

IMAGE_THUMB_EXTS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff", ".pdf"})
VIEWABLE_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".heic", ".heif"})
CONVERT_IMAGE_EXTS = frozenset({".heic", ".heif", ".tif", ".tiff"})
VIDEO_THUMB_EXTS = frozenset({".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".wmv", ".asf", ".rm", ".rmvb", ".flv", ".mpg", ".mpeg", ".vob", ".3gp", ".ogv"})
LEGACY_VIDEO_EXTS = frozenset({".wmv", ".asf", ".rm", ".rmvb", ".avi", ".flv", ".mkv", ".mpg", ".mpeg", ".vob", ".3gp", ".ogv"})
ALL_THUMB_EXTS = IMAGE_THUMB_EXTS | VIDEO_THUMB_EXTS

SIPS_BIN = "/usr/bin/sips"
FFMPEG_INSTALL_HINT = "brew install ffmpeg"


def find_ffmpeg() -> str:
    """Locate ffmpeg dynamically (checked on startup): bundled app bin -> Homebrew -> PATH."""
    env_bin = os.environ.get("MEDIASERVE_FFMPEG", "").strip()
    if env_bin:
        return env_bin if os.path.isfile(env_bin) else ""
    candidates = [
        Path(__file__).resolve().parent.parent / "bin" / "ffmpeg",
        Path("/opt/homebrew/bin/ffmpeg"),
        Path("/usr/local/bin/ffmpeg"),
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return shutil.which("ffmpeg") or ""


FFMPEG_BIN = find_ffmpeg()


def refresh_ffmpeg() -> str:
    """Re-detect ffmpeg (called on server startup so installing ffmpeg takes effect on restart)."""
    global FFMPEG_BIN
    FFMPEG_BIN = find_ffmpeg()
    return FFMPEG_BIN


class ThumbCache:
    """On-the-fly JPEG thumbnail generator with lazy directory creation."""

    def __init__(self, cache_dir: Path, max_dim: int = 320):
        self.cache_dir = cache_dir
        self.max_dim = max_dim
        self._sem = threading.Semaphore(6)
        self._inflight_lock = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}

    def get_or_build(self, path: Path, st: os.stat_result, max_dim: int | None = None) -> tuple[Path | None, bool]:
        """Returns (thumb_path, retryable)."""
        ext = path.suffix.lower()
        if ext not in ALL_THUMB_EXTS:
            return None, False
        dim = self.max_dim if max_dim is None else max_dim
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(f"{path}:{st.st_mtime_ns}:{st.st_size}:{dim}".encode("utf-8")).hexdigest()[:24]
        out = self.cache_dir / f"{key}.jpg"
        if out.is_file():
            return out, False

        with self._inflight_lock:
            ev = self._inflight.get(key)
            if ev is not None:
                wait_ev = ev
                owner = False
            else:
                wait_ev = threading.Event()
                self._inflight[key] = wait_ev
                owner = True

        if not owner:
            wait_ev.wait(timeout=25)
            return (out, False) if out.is_file() else (None, True)

        timed_out = False
        try:
            with self._sem:
                if out.is_file():
                    return out, False
                tmp = self.cache_dir / f"{key}.{os.getpid()}.{threading.get_ident()}.tmp.jpg"
                try:
                    if ext in VIDEO_THUMB_EXTS:
                        if not FFMPEG_BIN:
                            return None, False
                        vf = f"scale='min({dim},iw)':'min({dim},ih)':force_original_aspect_ratio=decrease"
                        for seek in ("2", "0"):
                            proc = subprocess.run(
                                [FFMPEG_BIN, "-nostdin", "-v", "error", "-ss", seek, "-i", str(path),
                                 "-frames:v", "1", "-vf", vf, "-q:v", "5", "-y", str(tmp)],
                                capture_output=True,
                                timeout=25,
                            )
                            if proc.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
                                break
                    elif os.path.isfile(SIPS_BIN):
                        subprocess.run(
                            [SIPS_BIN, "-Z", str(dim), "-s", "format", "jpeg", "-s", "formatOptions", "78",
                             str(path), "--out", str(tmp)],
                            capture_output=True,
                            timeout=20,
                        )
                    if tmp.is_file() and tmp.stat().st_size > 0:
                        os.replace(tmp, out)
                        return out, False
                except subprocess.TimeoutExpired:
                    timed_out = True
                except OSError:
                    pass
                finally:
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
        finally:
            with self._inflight_lock:
                self._inflight.pop(key, None)
            wait_ev.set()
        return None, timed_out


class TranscodeCache:
    """On-demand hardware-accelerated H.264/AAC MP4 transcode cache for legacy videos."""

    def __init__(self, cache_dir: Path, max_bytes: int = 2 * 1024 * 1024 * 1024):
        self.cache_dir = cache_dir
        self.max_bytes = max_bytes
        self._sem = threading.Semaphore(2)
        self._inflight_lock = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}

    def _prune(self) -> None:
        try:
            files = sorted(
                (p for p in self.cache_dir.glob("*.mp4") if p.is_file()),
                key=lambda p: p.stat().st_atime,
            )
            total = sum(p.stat().st_size for p in files)
            while total > self.max_bytes and len(files) > 1:
                victim = files.pop(0)
                sz = victim.stat().st_size
                victim.unlink(missing_ok=True)
                total -= sz
        except OSError:
            pass

    def get_or_transcode(self, path: Path, st: os.stat_result) -> tuple[Path | None, str]:
        if not FFMPEG_BIN:
            return None, f"ffmpeg is not installed. Install it with `{FFMPEG_INSTALL_HINT}` and restart MediaServe."
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(f"{path}:{st.st_mtime_ns}:{st.st_size}:h264".encode("utf-8")).hexdigest()[:24]
        out = self.cache_dir / f"{key}.mp4"
        if out.is_file():
            try:
                os.utime(out, None)
            except OSError:
                pass
            return out, ""

        with self._inflight_lock:
            ev = self._inflight.get(key)
            if ev is not None:
                wait_ev = ev
                owner = False
            else:
                wait_ev = threading.Event()
                self._inflight[key] = wait_ev
                owner = True

        if not owner:
            wait_ev.wait(timeout=300)
            return (out, "") if out.is_file() else (None, "Transcode failed.")

        try:
            with self._sem:
                if out.is_file():
                    return out, ""
                tmp = self.cache_dir / f"{key}.{os.getpid()}.{threading.get_ident()}.tmp.mp4"
                vf = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
                attempts = [
                    [FFMPEG_BIN, "-nostdin", "-v", "error", "-y", "-i", str(path),
                     "-vf", vf, "-c:v", "h264_videotoolbox", "-q:v", "65", "-pix_fmt", "yuv420p",
                     "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-movflags", "+faststart", str(tmp)],
                    [FFMPEG_BIN, "-nostdin", "-v", "error", "-y", "-i", str(path),
                     "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
                     "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-movflags", "+faststart", str(tmp)],
                ]
                last_err = "Could not transcode video."
                for cmd in attempts:
                    try:
                        proc = subprocess.run(cmd, capture_output=True, timeout=600)
                        if proc.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
                            os.replace(tmp, out)
                            self._prune()
                            return out, ""
                        err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
                        if err:
                            last_err = err[-1][:200]
                    except subprocess.TimeoutExpired:
                        last_err = "Transcode timed out."
                    except OSError as exc:
                        last_err = str(exc)
                    finally:
                        try:
                            if tmp.exists():
                                tmp.unlink()
                        except OSError:
                            pass
                return None, last_err
        finally:
            with self._inflight_lock:
                self._inflight.pop(key, None)
            wait_ev.set()


HEIF_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis"})


def is_heif_or_tiff_magic(path: Path) -> bool:
    """Sniff first 12 bytes to detect HEIC/HEIF/TIFF even when misnamed .jpg/.jpeg."""
    try:
        with path.open("rb") as fh:
            head = fh.read(12)
    except OSError:
        return False
    if len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in HEIF_BRANDS:
        return True
    if len(head) >= 4 and head[:4] in (b"II*\x00", b"MM\x00*"):
        return True
    return False


class ViewCache:
    """On-the-fly full-resolution JPEG converter for browser-incompatible image formats (HEIC/HEIF/TIFF)."""

    def __init__(self, cache_dir: Path, max_dim: int = 2400):
        self.cache_dir = cache_dir
        self.max_dim = max_dim
        self._sem = threading.Semaphore(4)
        self._inflight_lock = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}

    def get_or_convert(self, path: Path, st: os.stat_result) -> Path | None:
        ext = path.suffix.lower()
        if not os.path.isfile(SIPS_BIN):
            return None
        if ext not in CONVERT_IMAGE_EXTS and not is_heif_or_tiff_magic(path):
            return None
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(f"{path}:{st.st_mtime_ns}:{st.st_size}:{self.max_dim}".encode("utf-8")).hexdigest()[:24]
        out = self.cache_dir / f"{key}.jpg"
        if out.is_file():
            return out

        with self._inflight_lock:
            ev = self._inflight.get(key)
            if ev is not None:
                wait_ev = ev
                owner = False
            else:
                wait_ev = threading.Event()
                self._inflight[key] = wait_ev
                owner = True

        if not owner:
            wait_ev.wait(timeout=30)
            return out if out.is_file() else None

        try:
            with self._sem:
                if out.is_file():
                    return out
                tmp = self.cache_dir / f"{key}.{os.getpid()}.{threading.get_ident()}.tmp.jpg"
                try:
                    subprocess.run(
                        [SIPS_BIN, "-Z", str(self.max_dim), "-s", "format", "jpeg", "-s", "formatOptions", "88",
                         str(path), "--out", str(tmp)],
                        capture_output=True,
                        timeout=25,
                    )
                    if tmp.is_file() and tmp.stat().st_size > 0:
                        os.replace(tmp, out)
                        return out
                except (subprocess.TimeoutExpired, OSError):
                    pass
                finally:
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
        finally:
            with self._inflight_lock:
                self._inflight.pop(key, None)
            wait_ev.set()
        return None


class RootCacheSet:
    """Manages thumb, view-image, and transcode cache lifecycle for a single root."""

    def __init__(self, root: RootConfig):
        self.root = root
        self._ephemeral_dir: Path | None = None
        if root.cache_mode == "on_root":
            base = Path(root.path) / ".mediaserve-cache"
        elif root.cache_mode == "ephemeral":
            self._ephemeral_dir = Path(tempfile.mkdtemp(prefix=f"mediaserve-{root.slug}-"))
            base = self._ephemeral_dir
        else:
            base = default_local_cache_root() / root.slug
        self.base_dir = base
        self.thumbs = ThumbCache(base / "thumbs")
        self.views = ViewCache(base / "views")
        self.transcodes = TranscodeCache(base / "streams")

    def purge_ephemeral(self) -> None:
        if self._ephemeral_dir and self._ephemeral_dir.exists():
            shutil.rmtree(self._ephemeral_dir, ignore_errors=True)
            self._ephemeral_dir = None
