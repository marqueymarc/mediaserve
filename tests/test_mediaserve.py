"""Unit and integration tests for mediaserve."""
from __future__ import annotations

import json
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from mediaserve import cache as cache_mod
from mediaserve.cache import RootCacheSet
from mediaserve.config import (
    MountConfig,
    RootConfig,
    ServerConfig,
    load_config,
    save_config,
    validate_slug,
)
from mediaserve.mounts import SparsebundleMountProvider, create_mount_provider
from mediaserve.privacy import hash_passcode, is_path_hidden, verify_passcode
from mediaserve.server import MediaServeHTTPServer


class ConfigTests(unittest.TestCase):
    def test_slug_validation(self) -> None:
        self.assertEqual(validate_slug("Ext_01-a"), "ext_01-a")
        for bad in ("", "_admin", "_api", "../etc", "has space", "-dash"):
            with self.assertRaises(ValueError):
                validate_slug(bad)

    def test_roundtrip_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg = ServerConfig(
                port=8775,
                auth_user_header="Remote-User",
                roots=[
                    RootConfig(
                        slug="photos",
                        label="Photos",
                        path=td,
                        cache_mode="ephemeral",
                        allowed_users=["a@b.com"],
                        mount=MountConfig(type="local"),
                    )
                ],
            )
            save_config(cfg, cfg_path)
            mode = stat.S_IMODE(cfg_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            loaded = load_config(cfg_path)
            self.assertEqual(loaded.port, 8775)
            self.assertEqual(loaded.auth_user_header, "Remote-User")
            self.assertEqual(len(loaded.roots), 1)
            self.assertEqual(loaded.roots[0].slug, "photos")
            self.assertEqual(loaded.roots[0].cache_mode, "ephemeral")
            self.assertEqual(loaded.roots[0].allowed_users, ["a@b.com"])


class CacheAndMountTests(unittest.TestCase):
    def test_on_root_cache_is_lazy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_mount = Path(td) / "unmounted-vol"
            rc = RootConfig(slug="ext", label="Ext", path=str(fake_mount), cache_mode="on_root")
            cs = RootCacheSet(rc)
            self.assertFalse(fake_mount.exists())
            self.assertEqual(cs.base_dir, fake_mount / ".mediaserve-cache")

    def test_ephemeral_cache_purges(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rc = RootConfig(slug="tmp", label="Tmp", path=td, cache_mode="ephemeral")
            cs = RootCacheSet(rc)
            self.assertTrue(cs.base_dir.is_dir())
            cs.purge_ephemeral()
            self.assertFalse(cs.base_dir.exists())

    def test_sparsebundle_disconnected_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rc = RootConfig(
                slug="sec",
                label="Secret",
                path=str(Path(td) / "not-mounted"),
                mount=MountConfig(type="sparsebundle", image_path=str(Path(td) / "missing.sparsebundle"), encrypted=True),
            )
            prov = create_mount_provider(rc)
            self.assertIsInstance(prov, SparsebundleMountProvider)
            st = prov.status()
            self.assertEqual(st["state"], "disconnected")
            self.assertFalse(st["mounted"])
            self.assertFalse(st["can_mount"])
            self.assertNotIn("missing.sparsebundle", st["message"])


class ServerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root_dir = Path(self._td.name) / "media"
        (self.root_dir / "sub").mkdir(parents=True)
        (self.root_dir / "photo.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        (self.root_dir / "clip.wmv").write_bytes(b"fake-wmv")
        (self.root_dir / "notes.txt").write_text("hello world\n", encoding="utf-8")
        (self.root_dir / "sub" / "nested.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.root_dir / ".mediaserve-cache").mkdir()
        (self.root_dir / ".mediaserve-cache" / "secret.jpg").write_bytes(b"hidden")

        self.cfg_path = Path(self._td.name) / "config.json"
        cfg = ServerConfig(
            host="127.0.0.1",
            port=8770,
            roots=[
                RootConfig(
                    slug="demo",
                    label="Demo Root",
                    path=str(self.root_dir),
                    cache_mode="on_root",
                )
            ],
        )
        save_config(cfg, self.cfg_path)
        self.httpd = MediaServeHTTPServer(("127.0.0.1", 0), config_path=self.cfg_path)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        self._td.cleanup()

    def _get(self, path: str, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with opener.open(req, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read()

    def test_index_health_and_icons(self) -> None:
        code, body = self._get("/_health")
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertEqual(data["roots"], 1)
        self.assertIn("ffmpeg_available", data)

        code, body = self._get("/favicon.svg")
        self.assertEqual(code, 200)
        self.assertIn(b"<svg", body)

        code, body = self._get("/demo/favicon.svg")
        self.assertEqual(code, 200)
        self.assertIn(b"<svg", body)

        code, body = self._get("/apple-touch-icon.png")
        self.assertEqual(code, 200)
        self.assertTrue(body.startswith(b"\x89PNG"))

        code, body = self._get("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Demo Root", body)

    def test_directory_hides_cache_dir_and_serves_range(self) -> None:
        code, body = self._get("/demo/")
        self.assertEqual(code, 200)
        self.assertIn(b"photo.jpg", body)
        self.assertNotIn(b".mediaserve-cache", body)

        code, body = self._get("/demo/notes.txt", headers={"Range": "bytes=0-4"})
        self.assertEqual(code, 206)
        self.assertEqual(body, b"hello")

    def test_multi_type_recursive_search(self) -> None:
        code, body = self._get("/demo/_api/search?dir=/&type=images,videos")
        self.assertEqual(code, 200)
        names = {r["name"] for r in json.loads(body)["results"]}
        self.assertEqual(names, {"photo.jpg", "nested.png", "clip.wmv"})

        code, body = self._get("/demo/_api/search?dir=/&type=images,folders")
        self.assertEqual(code, 200)
        rels = [r["rel"] for r in json.loads(body)["results"]]
        self.assertEqual(rels, ["photo.jpg", "sub", "sub/nested.png"])

        code, body = self._get("/demo/_api/search?dir=/&type=all")
        self.assertEqual(code, 200)
        names = {r["name"] for r in json.loads(body)["results"]}
        # Default media-only mode omits non-media files like notes.txt
        self.assertEqual(names, {"photo.jpg", "nested.png", "clip.wmv", "sub"})

    def test_missing_ffmpeg_degrades_gracefully(self) -> None:
        orig = cache_mod.FFMPEG_BIN
        try:
            cache_mod.FFMPEG_BIN = ""
            code, body = self._get("/_admin")
            self.assertEqual(code, 200)
            self.assertIn(b"brew install ffmpeg", body)

            code, body = self._get("/demo/_api/prepare?p=/clip.wmv")
            self.assertEqual(code, 503)
            self.assertIn(b"brew install ffmpeg", body)
        finally:
            cache_mod.FFMPEG_BIN = orig

    def test_admin_blocks_forwarded_requests(self) -> None:
        code, _ = self._get("/_admin")
        self.assertEqual(code, 200)

        code, _ = self._get("/_admin", headers={"Tailscale-User-Login": "user@example.com"})
        self.assertEqual(code, 403)

        code, _ = self._get("/_admin/api/roots", headers={"X-Forwarded-For": "100.64.0.1"})
        self.assertEqual(code, 403)

    def test_unicode_filename_serves_cleanly(self) -> None:
        fname = "Screenshot 2026-12-13 at 3.40.12\u202fPM.png"
        (self.root_dir / fname).write_bytes(b"\x89PNG\r\n\x1a\n")
        code, body = self._get("/demo/" + urllib.request.quote(fname))
        self.assertEqual(code, 200)
        self.assertTrue(body.startswith(b"\x89PNG"))

    def test_last_root_redirect_and_heif_magic(self) -> None:
        fake_heic = self.root_dir / "misnamed.jpeg"
        fake_heic.write_bytes(b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00")
        self.assertTrue(cache_mod.is_heif_or_tiff_magic(fake_heic))
        self.assertFalse(cache_mod.is_heif_or_tiff_magic(self.root_dir / "photo.jpg"))

        # Visiting /demo/ records last_root; /?roots=1 still lists roots
        code, body = self._get("/demo/")
        self.assertEqual(code, 200)
        self.assertIn(b"/_admin", body)
        self.assertEqual(load_config(self.cfg_path).last_root, "demo")

        code, body = self._get("/?roots=1")
        self.assertEqual(code, 200)
        self.assertIn(b"Demo Root", body)

    def test_hidden_items_404_and_passcode_unlock(self) -> None:
        pw_hash = hash_passcode("secret123")
        self.assertTrue(verify_passcode("secret123", pw_hash))
        self.assertFalse(verify_passcode("wrong", pw_hash))
        self.assertTrue(is_path_hidden("sub/nested.png", ["sub"]))
        self.assertFalse(is_path_hidden("sub2/nested.png", ["sub"]))

        cfg = load_config(self.cfg_path)
        cfg.roots[0].hidden_paths = ["sub", "notes.txt"]
        cfg.roots[0].hidden_passcode_hash = pw_hash
        self.httpd.save_and_reload(cfg)

        # Locked: hidden items omitted from listing & search, direct access returns 404
        code, body = self._get("/demo/")
        self.assertEqual(code, 200)
        self.assertNotIn(b'"name": "notes.txt"', body)
        self.assertNotIn(b'"name": "sub"', body)

        code, _ = self._get("/demo/notes.txt")
        self.assertEqual(code, 404)
        code, _ = self._get("/demo/sub/nested.png")
        self.assertEqual(code, 404)
        code, body = self._get("/demo/_api/search?dir=/&type=all")
        self.assertEqual(code, 200)
        names = {r["name"] for r in json.loads(body)["results"]}
        self.assertNotIn("notes.txt", names)
        self.assertNotIn("nested.png", names)

        # Unlock via POST /demo/_api/unlock -> cookie reveals hidden items
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            self.base + "/demo/_api/unlock",
            data=json.dumps({"passcode": "secret123"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            set_cookie = resp.headers.get("Set-Cookie") or ""
        self.assertIn("HttpOnly", set_cookie)
        cookie_pair = set_cookie.split(";", 1)[0]

        code, body = self._get("/demo/notes.txt", headers={"Cookie": cookie_pair})
        self.assertEqual(code, 200)
        self.assertEqual(body, b"hello world\n")

        # Locked: hidden_only / is:hidden return empty and hidden-only button is omitted
        code, body = self._get("/demo/")
        self.assertEqual(code, 200)
        self.assertNotIn(b'id="hidden-only-btn"', body)
        code, body = self._get("/demo/_api/search?dir=/&q=is:hidden")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["results"], [])

        # Unlocked: hidden-only button renders, and is:hidden / hidden_only=1 return only hidden items
        code, body = self._get("/demo/", headers={"Cookie": cookie_pair})
        self.assertEqual(code, 200)
        self.assertIn(b'id="hidden-only-btn"', body)
        code, body = self._get("/demo/_api/search?dir=/&q=is:hidden", headers={"Cookie": cookie_pair})
        self.assertEqual(code, 200)
        names_h = {r["name"] for r in json.loads(body)["results"]}
        self.assertIn("nested.png", names_h)
        self.assertNotIn("photo.jpg", names_h)
        code, body = self._get("/demo/_api/search?dir=/&hidden_only=1&type=images", headers={"Cookie": cookie_pair})
        self.assertEqual(code, 200)
        names_hi = {r["name"] for r in json.loads(body)["results"]}
        self.assertEqual(names_hi, {"nested.png"})

        # Admin passcode change requires current passcode
        req_bad = urllib.request.Request(
            self.base + "/_admin/api/roots/demo/passcode",
            data=json.dumps({"current_passcode": "wrong", "new_passcode": "newpass99"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            opener.open(req_bad, timeout=5)
            self.fail("Expected 403 on wrong current passcode")
        except urllib.error.HTTPError as err:
            self.assertEqual(err.code, 403)

        # Admin API must not leak hidden_paths or allow unhide when passcode is set
        code, body = self._get("/_admin/api/roots")
        self.assertEqual(code, 200)
        demo_cfg = json.loads(body)["roots"][0]["config"]
        self.assertEqual(demo_cfg["hidden_paths"], [])
        self.assertEqual(demo_cfg["hidden_count"], 2)

        req_unhide = urllib.request.Request(
            self.base + "/_admin/api/roots/demo/unhide",
            data=json.dumps({"path": "notes.txt"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            opener.open(req_unhide, timeout=5)
            self.fail("Expected 403 on admin unhide when passcode is set")
        except urllib.error.HTTPError as err:
            self.assertEqual(err.code, 403)

        # On localhost, hiding a new visible item works even while locked, but unhiding still requires unlock (403)
        req_hide_locked = urllib.request.Request(
            self.base + "/demo/_api/hide",
            data=json.dumps({"path": "/photo.jpg", "hidden": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req_hide_locked, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
        code, _ = self._get("/demo/photo.jpg")
        self.assertEqual(code, 404)

        req_unhide_locked = urllib.request.Request(
            self.base + "/demo/_api/hide",
            data=json.dumps({"path": "/photo.jpg", "hidden": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            opener.open(req_unhide_locked, timeout=5)
            self.fail("Expected 403 on unhiding while locked")
        except urllib.error.HTTPError as err:
            self.assertEqual(err.code, 403)

    def test_hide_empty_media_dirs_toggle(self) -> None:
        docs_dir = self.root_dir / "docs_only"
        docs_dir.mkdir()
        (docs_dir / "readme.txt").write_text("no media here\n", encoding="utf-8")

        # Default is True -> docs_only and non-media files (notes.txt) omitted
        code, body = self._get("/demo/")
        self.assertEqual(code, 200)
        self.assertNotIn(b'"name": "docs_only"', body)
        self.assertNotIn(b'"name": "notes.txt"', body)
        self.assertIn(b'"name": "sub"', body)

        code, body = self._get("/demo/_api/search?dir=/&type=folders")
        self.assertEqual(code, 200)
        names = {r["name"] for r in json.loads(body)["results"]}
        self.assertIn("sub", names)
        self.assertNotIn("docs_only", names)

        # Toggle system-wide setting OFF via /_admin/api/settings -> docs_only & notes.txt appear
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            self.base + "/_admin/api/settings",
            data=json.dumps({"hide_empty_media_dirs": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)

        code, body = self._get("/demo/_api/search?dir=/&type=all")
        self.assertEqual(code, 200)
        names = {r["name"] for r in json.loads(body)["results"]}
        self.assertIn("docs_only", names)
        self.assertIn("notes.txt", names)

    def test_webdav_and_json_browse_apis(self) -> None:
        # /_api/roots and /demo/_api/list
        code, body = self._get("/_api/roots")
        self.assertEqual(code, 200)
        roots = json.loads(body)["roots"]
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["slug"], "demo")

        code, body = self._get("/demo/_api/list?dir=/")
        self.assertEqual(code, 200)
        names = {it["name"] for it in json.loads(body)["items"]}
        self.assertIn("photo.jpg", names)
        self.assertIn("sub", names)
        self.assertNotIn("notes.txt", names)

        # WebDAV OPTIONS & PROPFIND
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req_opt = urllib.request.Request(self.base + "/webdav/", method="OPTIONS")
        with opener.open(req_opt, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("DAV"), "1")

        req_pf = urllib.request.Request(self.base + "/webdav/", headers={"Depth": "1"}, method="PROPFIND")
        with opener.open(req_pf, timeout=5) as resp:
            self.assertEqual(resp.status, 207)
            xml_root = resp.read()
        self.assertIn(b"/webdav/demo/", xml_root)

        req_pf_demo = urllib.request.Request(self.base + "/webdav/demo/", headers={"Depth": "1"}, method="PROPFIND")
        with opener.open(req_pf_demo, timeout=5) as resp:
            self.assertEqual(resp.status, 207)
            xml_demo = resp.read()
        self.assertIn(b"photo.jpg", xml_demo)
        self.assertIn(b"/webdav/demo/sub/", xml_demo)
        self.assertNotIn(b"notes.txt", xml_demo)

        code, body = self._get("/webdav/demo/photo.jpg")
        self.assertEqual(code, 200)
        self.assertEqual(body, b"\xff\xd8\xff\xd9")

    def test_path_traversal_blocked(self) -> None:
        code, _ = self._get("/demo/../../etc/passwd")
        self.assertEqual(code, 404)

    def test_gallery_and_lightbox_enhancements(self) -> None:
        code, body = self._get("/demo/")
        self.assertEqual(code, 200)
        html_text = body.decode("utf-8")
        # Slideshow timing selector & chrome-free slideshow / fullscreen / PWA meta
        self.assertIn('id="lb-slide-sec"', html_text)
        self.assertIn('id="lb-fs"', html_text)
        self.assertIn('id="lb-track"', html_text)
        self.assertIn("slideTrackTo", html_text)
        self.assertIn("requestFullscreen", html_text)
        self.assertIn("apple-mobile-web-app-capable", html_text)
        self.assertIn(".lb.chrome-hidden,.lb.slideshow-active", html_text)
        self.assertIn("viewport-fit=cover", html_text)
        # Responsive thumbnail sizing controls & CSS (both Grid and List modes)
        self.assertIn('id="thumb-range"', html_text)
        self.assertIn("--list-thumb", html_text)
        self.assertIn("listThumbSize", html_text)
        self.assertIn("minmax(min(var(--thumb-min),100%),1fr)", html_text)
        self.assertIn("aspect-ratio:4/3", html_text)
        # Pinch-zoom, iOS viewport sync, scroll restore, and in-place hide
        self.assertIn("beginTouchPinch", html_text)
        self.assertIn("gesturestart", html_text)
        self.assertIn('id="lb-dl"', html_text)
        self.assertIn('id="sort-bar"', html_text)
        self.assertIn("syncLbUrl", html_text)
        self.assertIn("saveGalleryScroll", html_text)
        self.assertIn("syncLbViewport", html_text)
        self.assertIn("restoreGalleryScroll", html_text)
        self.assertIn("data-item-path", html_text)
        # /_thumb accepts w=640 query param cleanly (even if fake 4-byte jpg fails sips -> 404, not 500)
        code_t, _ = self._get("/demo/_thumb?p=/photo.jpg&w=640")
        self.assertIn(code_t, (200, 404))


if __name__ == "__main__":
    unittest.main()
