"""Unit and HTTP integration tests for on-root labels, folder inheritance, and structured search."""
from __future__ import annotations

import ctypes
import json
import plistlib
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from mediaserve.config import MountConfig, RootConfig, ServerConfig, save_config
from mediaserve.labels import (
    FAVORITES_ID,
    LABELS_FILENAME,
    LabelIndex,
    LabelStore,
    PreconditionFailedError,
    matches_search_ast,
    parse_search_query,
)
from mediaserve.privacy import hash_passcode
from mediaserve.server import MediaServeHTTPServer


class LabelStoreUnitTests(unittest.TestCase):
    def test_store_toggle_put_and_etag_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = LabelStore(root)
            _, data, etag = store.get()
            self.assertEqual(data["version"], 1)
            self.assertEqual([l["id"] for l in data["labels"]], [FAVORITES_ID])

            # Toggle favorite on an item
            _, data2, etag2, lid = store.toggle_item("/Trip/photo.jpg", label_id=FAVORITES_ID, assigned=True)
            self.assertEqual(lid, FAVORITES_ID)
            self.assertNotEqual(etag, etag2)
            self.assertTrue((root / LABELS_FILENAME).is_file())
            self.assertEqual(data2["labels"][0]["items"], ["/Trip/photo.jpg"])

            # Create a custom label via toggle_item
            _, data3, etag3, new_id = store.toggle_item("/Trip", create_name="Vacation", assigned=True)
            self.assertNotEqual(new_id, FAVORITES_ID)
            self.assertEqual(len(data3["labels"]), 2)

            # Stale ETag raises PreconditionFailedError
            with self.assertRaises(PreconditionFailedError):
                store.put(json.dumps(data3).encode("utf-8"), etag)

            # Matching ETag succeeds
            data3["labels"][1]["name"] = "Summer Vacation"
            _, data4, etag4 = store.put(json.dumps(data3).encode("utf-8"), etag3)
            self.assertEqual(data4["labels"][1]["name"], "Summer Vacation")
            self.assertNotEqual(etag3, etag4)

    def test_folder_inheritance_and_query_parser(self) -> None:
        data = {
            "version": 1,
            "labels": [
                {"id": FAVORITES_ID, "name": "Favorites", "items": ["/Trip/day1/sunset.jpg"]},
                {"id": "vac", "name": "Vacation", "items": ["/Trip"]},
                {"id": "draft", "name": "Draft", "items": ["/Trip/day2/clip.mp4"]},
            ],
        }
        idx = LabelIndex(data)
        direct, inherited = idx.effective_for_path("/Trip/day1/sunset.jpg")
        self.assertEqual(direct, [FAVORITES_ID])
        self.assertEqual(inherited, ["vac"])

        item_img = {"name": "sunset.jpg", "rel": "Trip/day1/sunset.jpg", "path": "/Trip/day1/sunset.jpg", "is_dir": False, "kind": "image", "is_hidden": False}
        item_vid = {"name": "clip.mp4", "rel": "Trip/day2/clip.mp4", "path": "/Trip/day2/clip.mp4", "is_dir": False, "kind": "video", "is_hidden": False}
        item_plain = {"name": "other.png", "rel": "Misc/other.png", "path": "/Misc/other.png", "is_dir": False, "kind": "image", "is_hidden": False}

        eff_img = idx.all_ids_for_path(item_img["path"])
        eff_vid = idx.all_ids_for_path(item_vid["path"])
        eff_plain = idx.all_ids_for_path(item_plain["path"])

        # Inherited folder label matches descendant
        ast_vac = parse_search_query("label:vacation")
        self.assertTrue(matches_search_ast(ast_vac, item_img, eff_img, idx, unlocked=False))
        self.assertTrue(matches_search_ast(ast_vac, item_vid, eff_vid, idx, unlocked=False))
        self.assertFalse(matches_search_ast(ast_vac, item_plain, eff_plain, idx, unlocked=False))

        # Boolean OR + exclusion + ext
        ast_bool = parse_search_query("(ext:jpg OR ext:mp4) label:vacation -label:draft")
        self.assertTrue(matches_search_ast(ast_bool, item_img, eff_img, idx, unlocked=False))
        self.assertFalse(matches_search_ast(ast_bool, item_vid, eff_vid, idx, unlocked=False))

        # is:labeled / is:unlabeled / is:fav
        self.assertTrue(matches_search_ast(parse_search_query("is:fav"), item_img, eff_img, idx, unlocked=False))
        self.assertFalse(matches_search_ast(parse_search_query("is:fav"), item_vid, eff_vid, idx, unlocked=False))
        self.assertTrue(matches_search_ast(parse_search_query("is:unlabeled"), item_plain, eff_plain, idx, unlocked=False))
        self.assertFalse(matches_search_ast(parse_search_query("is:unlabeled"), item_img, eff_img, idx, unlocked=False))

    def test_macos_finder_tag_inheritance(self) -> None:
        if sys.platform != "darwin":
            return
        from mediaserve.labels import read_finder_tags_with_inheritance

        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.setxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
        libc.setxattr.restype = ctypes.c_int
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            folder = root / "Shoot"
            folder.mkdir()
            img = folder / "pic.jpg"
            img.write_bytes(b"\xff\xd8\xff\xd9")
            raw_folder = plistlib.dumps(["Red\n6"], fmt=plistlib.FMT_BINARY)
            raw_file = plistlib.dumps(["Selects\n4"], fmt=plistlib.FMT_BINARY)
            self.assertEqual(libc.setxattr(str(folder).encode(), b"com.apple.metadata:_kMDItemUserTags", raw_folder, len(raw_folder), 0, 0), 0)
            self.assertEqual(libc.setxattr(str(img).encode(), b"com.apple.metadata:_kMDItemUserTags", raw_file, len(raw_file), 0, 0), 0)

            direct, inherited = read_finder_tags_with_inheritance(img, str(root))
            self.assertEqual(direct, [{"id": "fs:selects", "name": "Selects", "color": 4}])
            self.assertEqual(inherited, [{"id": "fs:red", "name": "Red", "color": 6}])

    def test_root_tree_index_deferred_stat_and_has_media(self) -> None:
        from mediaserve.labels import FinderTagCache, ast_needs_finder_tags, parse_search_query
        from mediaserve.tree_index import RootTreeIndex

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "WithMedia" / "Sub").mkdir(parents=True)
            (root / "EmptyDir").mkdir()
            (root / ".archive" / "Deep").mkdir(parents=True)
            (root / "WithMedia" / "Sub" / "pic.jpg").write_bytes(b"\xff\xd8\xff\xd9")
            (root / "EmptyDir" / "readme.txt").write_text("hi")
            (root / ".archive" / "Deep" / "old.jpg").write_bytes(b"\xff\xd8\xff\xd9")

            idx = RootTreeIndex(root, FinderTagCache(root), frozenset())
            snap, still_building = idx.get_snapshot()
            self.assertFalse(still_building)
            by_path = {e.path: e for e in snap}
            self.assertTrue(by_path["/WithMedia"].has_media)
            self.assertTrue(by_path["/WithMedia/Sub"].has_media)
            self.assertFalse(by_path["/EmptyDir"].has_media)
            # Dot-subtrees are deferred until include_dots=True
            self.assertNotIn("/.archive/Deep/old.jpg", by_path)
            # Deferred stat: none of the entries were stat()'d during scan
            self.assertFalse(by_path["/WithMedia/Sub/pic.jpg"].stat_loaded)
            self.assertTrue(by_path["/WithMedia/Sub/pic.jpg"].ensure_stat())
            self.assertTrue(by_path["/WithMedia/Sub/pic.jpg"].stat_loaded)
            self.assertEqual(by_path["/WithMedia/Sub/pic.jpg"].size, 4)

            # Requesting include_dots=True lazily scans dot-subtrees
            snap_dots, _ = idx.get_snapshot(include_dots=True)
            by_path_dots = {e.path: e for e in snap_dots}
            self.assertIn("/.archive/Deep/old.jpg", by_path_dots)
            self.assertTrue(by_path_dots["/.archive"].has_media)

            # ast_needs_finder_tags only triggers for explicit tag/label queries
            self.assertFalse(ast_needs_finder_tags(parse_search_query("beach ext:jpg")))
            self.assertFalse(ast_needs_finder_tags(parse_search_query("type:video is:hidden")))
            self.assertTrue(ast_needs_finder_tags(parse_search_query("tag:red")))
            self.assertTrue(ast_needs_finder_tags(parse_search_query("label:trip")))
            self.assertTrue(ast_needs_finder_tags(parse_search_query("is:tagged")))


class LabelsHTTPTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.media_root = base / "media"
        (self.media_root / "Album").mkdir(parents=True)
        (self.media_root / "Secret").mkdir(parents=True)
        (self.media_root / "Album" / "a.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        (self.media_root / "Album" / "b.mp4").write_bytes(b"ftyp")
        (self.media_root / "Secret" / "s.jpg").write_bytes(b"\xff\xd8\xff\xd9")

        cfg_path = base / "config.json"
        cfg = ServerConfig(
            host="127.0.0.1",
            port=8799,
            roots=[
                RootConfig(
                    slug="pics",
                    label="Pics",
                    path=str(self.media_root),
                    cache_mode="ephemeral",
                    thumbs_enabled=False,
                    hidden_paths=["Secret"],
                    hidden_passcode_hash=hash_passcode("1234"),
                    mount=MountConfig(type="local"),
                )
            ],
        )
        save_config(cfg, cfg_path)
        self.srv = MediaServeHTTPServer(("127.0.0.1", 0), cfg_path)
        self.port = self.srv.server_address[1]
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def _req(self, path: str, method: str = "GET", body: bytes | None = None, headers: dict[str, str] | None = None):
        url = f"http://127.0.0.1:{self.port}{path}"
        req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        return urllib.request.urlopen(req)

    def test_http_labels_search_inheritance_and_privacy(self) -> None:
        # 1. GET /pics/_api/labels returns default Favorites + ETag
        with self._req("/pics/_api/labels") as resp:
            self.assertEqual(resp.status, 200)
            etag = resp.headers["ETag"]
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["labels"][0]["id"], FAVORITES_ID)

        # 2. If-None-Match returns 304
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("/pics/_api/labels", headers={"If-None-Match": etag})
        self.assertEqual(ctx.exception.code, 304)

        # 3. Label folder /Album as "Trip" via toggle endpoint
        payload = json.dumps({"path": "/Album", "create_name": "Trip", "assigned": True}).encode("utf-8")
        with self._req("/pics/_api/labels/toggle", method="POST", body=payload, headers={"Content-Type": "application/json"}) as resp:
            self.assertEqual(resp.status, 200)
            out = json.loads(resp.read().decode("utf-8"))
            trip_id = out["label_id"]
            etag2 = resp.headers["ETag"]

        # 4. Direct download of .mediaserve-labels.json is blocked (404)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req(f"/pics/{LABELS_FILENAME}")
        self.assertEqual(ctx.exception.code, 404)

        # 5. Search by folder label inherits onto /Album/a.jpg and /Album/b.mp4
        with self._req(f"/pics/_api/search?dir=/&label={trip_id}&q=ext:jpg") as resp:
            sr = json.loads(resp.read().decode("utf-8"))
            paths = [r["path"] for r in sr["results"]]
            self.assertEqual(paths, ["/Album/a.jpg"])
            self.assertEqual(sr["results"][0]["inherited_labels"], [trip_id])

        # 6. Hidden item labeled on disk is NOT leaked when locked, AND preserved on PUT!
        rt = self.srv.get_runtime("pics")
        assert rt is not None
        rt.labels.toggle_item("/Secret/s.jpg", label_id=FAVORITES_ID, assigned=True)

        with self._req("/pics/_api/labels") as resp:
            vis = json.loads(resp.read().decode("utf-8"))
            etag3 = resp.headers["ETag"]
            fav_items = vis["labels"][0]["items"]
            self.assertNotIn("/Secret/s.jpg", fav_items)

        # PUT from locked client renaming "Trip" -> "Road Trip" must preserve /Secret/s.jpg on disk
        vis["labels"][1]["name"] = "Road Trip"
        with self._req(
            "/pics/_api/labels",
            method="PUT",
            body=json.dumps(vis).encode("utf-8"),
            headers={"Content-Type": "application/json", "If-Match": etag3},
        ) as resp:
            self.assertEqual(resp.status, 200)

        _, disk_data, _ = rt.labels.get()
        self.assertIn("/Secret/s.jpg", disk_data["labels"][0]["items"])
        self.assertEqual(disk_data["labels"][1]["name"], "Road Trip")

        # 7. Stale PUT returns 412
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req(
                "/pics/_api/labels",
                method="PUT",
                body=json.dumps(vis).encode("utf-8"),
                headers={"Content-Type": "application/json", "If-Match": etag2},
            )
        self.assertEqual(ctx.exception.code, 412)

    def test_per_root_open_password_gate(self) -> None:
        # Set an open password via Admin API
        pw_body = json.dumps({"new_passcode": "open99"}).encode("utf-8")
        with self._req(
            "/_admin/api/roots/pics/access-passcode",
            method="POST",
            body=pw_body,
            headers={"Content-Type": "application/json"},
        ) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(json.loads(resp.read().decode("utf-8"))["has_access_passcode"])

        # Browse page and APIs return 401 when locked
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("/pics/")
        self.assertEqual(ctx.exception.code, 401)
        self.assertIn("Password Required", ctx.exception.read().decode("utf-8"))

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("/pics/_api/search?dir=/")
        self.assertEqual(ctx.exception.code, 401)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("/pics/_api/labels")
        self.assertEqual(ctx.exception.code, 401)

        # Wrong password returns 403
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req(
                "/pics/_api/open-unlock",
                method="POST",
                body=json.dumps({"passcode": "wrong"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
        self.assertEqual(ctx.exception.code, 403)

        # Correct password returns 200 + Set-Cookie; cookie grants access
        with self._req(
            "/pics/_api/open-unlock",
            method="POST",
            body=json.dumps({"passcode": "open99"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        ) as resp:
            self.assertEqual(resp.status, 200)
            set_cookie = resp.headers["Set-Cookie"]
            cookie_pair = set_cookie.split(";", 1)[0]

        with self._req("/pics/_api/labels", headers={"Cookie": cookie_pair}) as resp:
            self.assertEqual(resp.status, 200)

        with self._req("/pics/", headers={"Cookie": cookie_pair}) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("Lock Root", resp.read().decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
