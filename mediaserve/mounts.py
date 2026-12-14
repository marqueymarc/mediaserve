"""Layer 3: Storage & mount providers (local, sparsebundle, apfs_volume) plus path inspection."""
from __future__ import annotations

import os
import plistlib
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from .config import MountConfig, RootConfig


def _run_plist(cmd: list[str], timeout: float = 10.0) -> dict[str, Any] | None:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    try:
        data = plistlib.loads(proc.stdout)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def diskutil_info(target: str) -> dict[str, Any] | None:
    return _run_plist(["/usr/sbin/diskutil", "info", "-plist", target])


def diskutil_list() -> dict[str, Any] | None:
    return _run_plist(["/usr/sbin/diskutil", "list", "-plist"])


def find_mount_point_by_uuid(volume_uuid: str) -> Path | None:
    if not volume_uuid:
        return None
    info = diskutil_info(volume_uuid)
    if not info:
        return None
    mp = info.get("MountPoint")
    if mp and os.path.isdir(mp):
        return Path(mp)
    return None


def _is_disk_image_encrypted(image_path: str) -> bool:
    """Use `hdiutil isencrypted` to deduce whether a .sparsebundle/.dmg needs a passphrase."""
    try:
        proc = subprocess.run(
            ["/usr/bin/hdiutil", "isencrypted", image_path],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if line.lower().startswith("encrypted:"):
                    return "yes" in line.lower()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return image_path.lower().endswith(".sparsebundle")


def inspect_path(raw_path: str) -> dict[str, Any]:
    """Inspect a local folder, .sparsebundle/.dmg, or mounted volume to auto-deduce MountConfig."""
    expanded = os.path.expanduser(raw_path.strip())
    p = Path(expanded)
    low = expanded.lower()

    # Case 1: user selected a .sparsebundle or .dmg directly
    if low.endswith((".sparsebundle", ".sparseimage", ".dmg")):
        image_name = p.name
        stem = p.stem
        host_uuid = ""
        host_rel = ""
        parent = p.parent
        if parent.exists():
            info = diskutil_info(str(parent))
            if info:
                host_uuid = str(info.get("VolumeUUID") or "")
                mp = str(info.get("MountPoint") or "")
                if mp and os.path.realpath(expanded).startswith(os.path.realpath(mp) + os.sep):
                    host_rel = os.path.relpath(os.path.realpath(expanded), os.path.realpath(mp))
        encrypted = _is_disk_image_encrypted(expanded)
        return {
            "suggested_slug": stem.lower().replace(" ", "-"),
            "suggested_label": stem,
            "path": f"/Volumes/{stem}",
            "cache_mode": "on_root" if encrypted else "local",
            "mount": MountConfig(
                type="sparsebundle",
                image_path=expanded,
                image_name=image_name,
                host_volume_uuid=host_uuid,
                host_rel_path=host_rel,
                encrypted=encrypted,
            ).to_dict(),
        }

    # Case 2: mounted volume under /Volumes/<name>
    if p.exists():
        info = diskutil_info(str(p))
        if info:
            mp = str(info.get("MountPoint") or "")
            vol_uuid = str(info.get("VolumeUUID") or "")
            vol_name = str(info.get("VolumeName") or p.name)
            is_root_vol = (mp == "/")
            if mp and os.path.realpath(expanded) == os.path.realpath(mp) and not is_root_vol:
                # Check if backed by a disk image via hdiutil info -plist
                img_path = _find_backing_disk_image(mp)
                if img_path:
                    img_p = Path(img_path)
                    host_info = diskutil_info(str(img_p.parent)) if img_p.parent.exists() else None
                    host_uuid = str((host_info or {}).get("VolumeUUID") or "")
                    host_mp = str((host_info or {}).get("MountPoint") or "")
                    host_rel = ""
                    if host_mp and os.path.realpath(img_path).startswith(os.path.realpath(host_mp) + os.sep):
                        host_rel = os.path.relpath(os.path.realpath(img_path), os.path.realpath(host_mp))
                    encrypted = _is_disk_image_encrypted(img_path)
                    return {
                        "suggested_slug": vol_name.lower().replace(" ", "-"),
                        "suggested_label": vol_name,
                        "path": mp,
                        "cache_mode": "on_root" if encrypted else "local",
                        "mount": MountConfig(
                            type="sparsebundle",
                            image_path=img_path,
                            image_name=img_p.name,
                            host_volume_uuid=host_uuid,
                            host_rel_path=host_rel,
                            volume_uuid=vol_uuid,
                            encrypted=encrypted,
                        ).to_dict(),
                    }
                # External / removable / APFS volume
                if not info.get("Internal", True) or mp.startswith("/Volumes/"):
                    encrypted = bool(info.get("FileVault") or info.get("Encryption"))
                    return {
                        "suggested_slug": vol_name.lower().replace(" ", "-"),
                        "suggested_label": vol_name,
                        "path": mp,
                        "cache_mode": "on_root" if encrypted else "local",
                        "mount": MountConfig(
                            type="apfs_volume",
                            volume_uuid=vol_uuid,
                            encrypted=encrypted,
                        ).to_dict(),
                    }

    # Case 3: ordinary local directory
    name = p.name or "root"
    return {
        "suggested_slug": name.lower().replace(" ", "-"),
        "suggested_label": name,
        "path": expanded,
        "cache_mode": "local",
        "mount": MountConfig(type="local", encrypted=False).to_dict(),
    }


def _find_backing_disk_image(mount_point: str) -> str:
    data = _run_plist(["/usr/bin/hdiutil", "info", "-plist"])
    if not data:
        return ""
    target_real = os.path.realpath(mount_point)
    for img in data.get("images") or []:
        for ent in img.get("system-entities") or []:
            mp = ent.get("mount-point")
            if mp and os.path.realpath(mp) == target_real:
                return str(img.get("image-path") or "")
    return ""


class MountProvider:
    """Base interface for locating, validating, mounting, and unmounting a root."""

    MAX_FAILURES = 5
    FAILURE_WINDOW_SECS = 300.0

    def __init__(self, root: RootConfig):
        self.root = root
        self.mount_point = Path(root.path)
        self.cfg = root.mount
        self._lock = threading.Lock()
        self._failed_attempts: deque[float] = deque()

    def _prune_failures(self, now: float) -> None:
        cutoff = now - self.FAILURE_WINDOW_SECS
        while self._failed_attempts and self._failed_attempts[0] < cutoff:
            self._failed_attempts.popleft()

    def is_available(self) -> bool:
        try:
            if not self.mount_point.is_dir():
                return False
            # Quick readability probe (catches TCC EPERM cleanly)
            with os.scandir(self.mount_point) as it:
                next(it, None)
            return True
        except OSError:
            return False

    def status(self) -> dict[str, Any]:
        """Sanitized status safe to return over HTTP (no host paths leaked)."""
        try:
            exists = self.mount_point.is_dir()
        except OSError:
            exists = False
        if exists:
            try:
                with os.scandir(self.mount_point) as it:
                    next(it, None)
                return {
                    "state": "mounted",
                    "mounted": True,
                    "can_mount": False,
                    "can_unmount": self.cfg.type != "local",
                    "needs_passphrase": False,
                    "message": "Available.",
                }
            except PermissionError:
                return {
                    "state": "permission_denied",
                    "mounted": False,
                    "can_mount": False,
                    "can_unmount": False,
                    "needs_passphrase": False,
                    "message": "macOS blocked access to this folder. Grant Files & Folders or Full Disk Access in System Settings.",
                }
            except OSError:
                pass
        return {
            "state": "unmounted",
            "mounted": False,
            "can_mount": False,
            "can_unmount": False,
            "needs_passphrase": False,
            "message": "Folder is currently unavailable.",
        }

    def mount(self, passphrase: str = "") -> tuple[int, dict[str, Any]]:
        return 400, {"error": "This root does not support remote mounting."}

    def unmount(self) -> tuple[int, dict[str, Any]]:
        return 400, {"error": "This root cannot be unmounted."}


class LocalMountProvider(MountProvider):
    """Plain local directory root (no mount/unmount)."""

    def status(self) -> dict[str, Any]:
        st = super().status()
        st["can_unmount"] = False
        return st


class SparsebundleMountProvider(MountProvider):
    """Encrypted or plain .sparsebundle/.dmg mounted via hdiutil attach/detach."""

    def is_available(self) -> bool:
        try:
            if not self.mount_point.is_dir() or not os.path.ismount(self.mount_point):
                return False
            with os.scandir(self.mount_point) as it:
                next(it, None)
            return True
        except OSError:
            return False

    def locate_image(self) -> Path | None:
        """Find the backing image: configured path -> host volume UUID + rel -> /Volumes/* scan."""
        if self.cfg.image_path and os.path.exists(self.cfg.image_path):
            return Path(self.cfg.image_path)

        if self.cfg.host_volume_uuid and self.cfg.host_rel_path:
            host_mp = find_mount_point_by_uuid(self.cfg.host_volume_uuid)
            if host_mp:
                cand = host_mp / self.cfg.host_rel_path
                if cand.exists():
                    return cand

        target_name = self.cfg.image_name or (Path(self.cfg.image_path).name if self.cfg.image_path else "")
        if target_name:
            vols = Path("/Volumes")
            try:
                for vol in vols.iterdir():
                    if not vol.is_dir():
                        continue
                    cand = vol / target_name
                    if cand.exists():
                        return cand
            except OSError:
                pass
        return None

    def status(self) -> dict[str, Any]:
        if self.is_available():
            return {
                "state": "mounted",
                "mounted": True,
                "can_mount": False,
                "can_unmount": True,
                "needs_passphrase": False,
                "message": "Volume is mounted.",
            }
        img = self.locate_image()
        if img is None:
            return {
                "state": "disconnected",
                "mounted": False,
                "can_mount": False,
                "can_unmount": False,
                "needs_passphrase": self.cfg.encrypted,
                "message": "Backing drive is not connected.",
            }
        return {
            "state": "unmounted",
            "mounted": False,
            "can_mount": True,
            "can_unmount": False,
            "needs_passphrase": self.cfg.encrypted,
            "message": "Volume is unmounted — click Request mount to unlock with your passphrase." if self.cfg.encrypted else "Volume is unmounted.",
        }

    def mount(self, passphrase: str = "") -> tuple[int, dict[str, Any]]:
        if self.cfg.encrypted and (not isinstance(passphrase, str) or not passphrase or len(passphrase) > 512):
            return 400, {"error": "Enter a valid passphrase."}
        with self._lock:
            if self.is_available():
                return 200, {"status": "ok", "mounted": True}
            now = time.monotonic()
            self._prune_failures(now)
            if len(self._failed_attempts) >= self.MAX_FAILURES:
                return 429, {"error": "Too many failed attempts. Try again in a few minutes."}
            img = self.locate_image()
            if img is None:
                return 503, {"error": "Backing drive is not connected."}

            cmd = ["/usr/bin/hdiutil", "attach", "-plist", str(img)]
            payload: bytes | None = None
            if self.cfg.encrypted:
                cmd.insert(2, "-stdinpass")
                payload = (passphrase + "\0").encode("utf-8")
            try:
                proc = subprocess.run(cmd, input=payload, capture_output=True, timeout=45)
            except subprocess.TimeoutExpired:
                return 504, {"error": "Mount timed out."}
            except OSError:
                return 500, {"error": "Could not mount the volume."}
            finally:
                payload = b""

            if proc.returncode == 0:
                for _ in range(25):
                    if self.is_available():
                        self._failed_attempts.clear()
                        return 200, {"status": "ok", "mounted": True}
                    time.sleep(0.2)
                return 503, {"error": "Volume mounted but is not ready yet."}

            self._failed_attempts.append(time.monotonic())
            stderr = proc.stderr.decode("utf-8", "replace").lower()
            time.sleep(1.0)
            if any(tok in stderr for tok in ("auth", "pass", "key", "incorrect", "decrypt")):
                return 403, {"error": "Incorrect passphrase."}
            return 500, {"error": "Could not mount the volume."}

    def unmount(self) -> tuple[int, dict[str, Any]]:
        with self._lock:
            if not self.is_available():
                return 200, {"status": "ok", "mounted": False}
            try:
                proc = subprocess.run(
                    ["/usr/bin/hdiutil", "detach", str(self.mount_point)],
                    capture_output=True,
                    timeout=30,
                )
            except subprocess.TimeoutExpired:
                return 504, {"error": "Unmount timed out."}
            except OSError:
                return 500, {"error": "Could not unmount the volume."}

            if proc.returncode == 0:
                for _ in range(25):
                    if not self.is_available():
                        return 200, {"status": "ok", "mounted": False}
                    time.sleep(0.2)
                return 200, {"status": "ok", "mounted": False}

            stderr = proc.stderr.decode("utf-8", "replace").lower()
            if any(tok in stderr for tok in ("busy", "in use", "resource")):
                return 409, {"error": "Volume is currently in use by another app or terminal and could not be unmounted."}
            return 500, {"error": "Could not unmount the volume."}


class ApfsVolumeMountProvider(MountProvider):
    """External or APFS volume managed via diskutil UUID."""

    def is_available(self) -> bool:
        try:
            if not self.mount_point.is_dir() or not os.path.ismount(self.mount_point):
                return False
            with os.scandir(self.mount_point) as it:
                next(it, None)
            return True
        except OSError:
            return False

    def _volume_present(self) -> bool:
        if not self.cfg.volume_uuid:
            return False
        return diskutil_info(self.cfg.volume_uuid) is not None

    def status(self) -> dict[str, Any]:
        if self.is_available():
            return {
                "state": "mounted",
                "mounted": True,
                "can_mount": False,
                "can_unmount": True,
                "needs_passphrase": False,
                "message": "Volume is mounted.",
            }
        if not self._volume_present():
            return {
                "state": "disconnected",
                "mounted": False,
                "can_mount": False,
                "can_unmount": False,
                "needs_passphrase": self.cfg.encrypted,
                "message": "External volume is not connected.",
            }
        return {
            "state": "unmounted",
            "mounted": False,
            "can_mount": True,
            "can_unmount": False,
            "needs_passphrase": self.cfg.encrypted,
            "message": "Volume is attached and ready to mount.",
        }

    def mount(self, passphrase: str = "") -> tuple[int, dict[str, Any]]:
        if not self.cfg.volume_uuid:
            return 400, {"error": "No volume UUID configured."}
        if self.cfg.encrypted and (not isinstance(passphrase, str) or not passphrase or len(passphrase) > 512):
            return 400, {"error": "Enter a valid passphrase."}
        with self._lock:
            if self.is_available():
                return 200, {"status": "ok", "mounted": True}
            now = time.monotonic()
            self._prune_failures(now)
            if len(self._failed_attempts) >= self.MAX_FAILURES:
                return 429, {"error": "Too many failed attempts. Try again in a few minutes."}
            if not self._volume_present():
                return 503, {"error": "External volume is not connected."}

            if self.cfg.encrypted:
                cmd = ["/usr/sbin/diskutil", "apfs", "unlockVolume", self.cfg.volume_uuid, "-stdinpassphrase"]
                payload: bytes | None = (passphrase + "\n").encode("utf-8")
            else:
                cmd = ["/usr/sbin/diskutil", "mount", self.cfg.volume_uuid]
                payload = None
            try:
                proc = subprocess.run(cmd, input=payload, capture_output=True, timeout=45)
            except subprocess.TimeoutExpired:
                return 504, {"error": "Mount timed out."}
            except OSError:
                return 500, {"error": "Could not mount the volume."}
            finally:
                payload = b""

            if proc.returncode == 0:
                for _ in range(25):
                    if self.is_available():
                        self._failed_attempts.clear()
                        return 200, {"status": "ok", "mounted": True}
                    time.sleep(0.2)
                return 503, {"error": "Volume mounted but is not ready yet."}

            self._failed_attempts.append(time.monotonic())
            stderr = proc.stderr.decode("utf-8", "replace").lower()
            time.sleep(1.0)
            if any(tok in stderr for tok in ("pass", "unlock", "auth", "incorrect")):
                return 403, {"error": "Incorrect passphrase."}
            return 500, {"error": "Could not mount the volume."}

    def unmount(self) -> tuple[int, dict[str, Any]]:
        with self._lock:
            if not self.is_available():
                return 200, {"status": "ok", "mounted": False}
            target = self.cfg.volume_uuid or str(self.mount_point)
            try:
                proc = subprocess.run(["/usr/sbin/diskutil", "unmount", target], capture_output=True, timeout=30)
            except subprocess.TimeoutExpired:
                return 504, {"error": "Unmount timed out."}
            except OSError:
                return 500, {"error": "Could not unmount the volume."}
            if proc.returncode == 0:
                return 200, {"status": "ok", "mounted": False}
            stderr = proc.stderr.decode("utf-8", "replace").lower()
            if any(tok in stderr for tok in ("busy", "in use", "resource")):
                return 409, {"error": "Volume is currently in use and could not be unmounted."}
            return 500, {"error": "Could not unmount the volume."}


def create_mount_provider(root: RootConfig) -> MountProvider:
    if root.mount.type == "sparsebundle":
        return SparsebundleMountProvider(root)
    if root.mount.type == "apfs_volume":
        return ApfsVolumeMountProvider(root)
    return LocalMountProvider(root)
