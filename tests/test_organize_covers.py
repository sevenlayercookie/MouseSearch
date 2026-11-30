"""Saving covers next to organized books, and organizing straight into the destination folder."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app as module

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 16


class CoverUrlTests(unittest.TestCase):
    def test_large_cover_url_uses_the_poster_type(self):
        self.assertEqual(module.mam_cover_url("123", "image/png"), "https://cdn.myanonamouse.net/t/p/0/large/123.png")
        self.assertEqual(module.mam_cover_url(123, ""), "https://cdn.myanonamouse.net/t/p/0/large/123.jpeg")
        self.assertEqual(module.mam_cover_url("123", "text/html"), "https://cdn.myanonamouse.net/t/p/0/large/123.jpeg")

    def test_no_url_without_a_real_torrent_id(self):
        for tid in ("", "0", None, "abc", "../1", "-4"):
            self.assertIsNone(module.mam_cover_url(tid, "image/png"), tid)

    def test_image_type_comes_from_the_bytes(self):
        self.assertEqual(module.image_extension(PNG), "png")
        self.assertEqual(module.image_extension(JPEG), "jpg")
        self.assertEqual(module.image_extension(b"GIF89a....."), "gif")
        self.assertEqual(module.image_extension(b"RIFF\x00\x00\x00\x00WEBPVP8 "), "webp")
        self.assertIsNone(module.image_extension(b"<html>not an image</html>"))


class OrganizeHelper:
    """Organizes one book with the client, paths and cover fetch faked; shared with test_organize_no_subfolder."""

    async def organize(self, directory, *, template="{Author}/{Title}", save_cover=True, meta=None, fetch=None,
                       overrides=()):
        book = Path(directory) / "Moby Dick.m4b"
        book.write_bytes(b"audio")
        library = Path(directory) / "library"
        db = str(Path(directory) / "db.json")
        client = AsyncMock()
        client.get_torrent_info.return_value = {"name": book.name, "save_path": directory, "progress": 1}
        fetch = fetch or AsyncMock(return_value=(PNG, "png"))
        record = {"status": "pending", "title": "Moby Dick", "author": "Herman Melville", "main_cat": "13",
                  "mid": "4242", "poster_type": "image/png", **(meta or {})}
        with patch.object(module, "DATABASE_FILE", db), patch.object(module, "torrent_client", client), \
             patch.object(module, "resolve_local_content_path", return_value=book), \
             patch.object(module, "broadcast_toast", AsyncMock()), \
             patch.object(module, "fetch_mam_image", fetch), \
             patch.dict(module.app.config, ORGANIZED_PATH=str(library), AUTO_ORGANIZE_USE_COPY=True,
                        AUTO_ORGANIZE_SAVE_COVER=save_cover, REL_PATH_TEMPLATE=template,
                        DESTINATION_PATHS=[], CATEGORY_OVERRIDES=list(overrides)):
            module.save_database({"a" * 40: record})
            result = await module._perform_organization("a" * 40)
            saved = module.load_database()
        return result, library, fetch, saved


class OrganizeTests(OrganizeHelper, unittest.IsolatedAsyncioTestCase):
    async def test_saves_the_cover_in_the_books_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            (success, message), library, fetch, saved = await self.organize(directory)
            folder = library / "Herman Melville" / "Moby Dick"
            self.assertTrue(success, message)
            self.assertEqual((folder / "cover.png").read_bytes(), PNG)
            self.assertTrue((folder / "Moby Dick.m4b").exists())
            self.assertEqual(saved["a" * 40]["status"], "organized")
        fetch.assert_awaited_once_with("https://cdn.myanonamouse.net/t/p/0/large/4242.png")

    async def test_off_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            (success, _), library, fetch, _ = await self.organize(directory, save_cover=False)
            self.assertTrue(success)
            self.assertFalse(list(library.rglob("cover.*")))
        fetch.assert_not_awaited()

    async def test_never_replaces_an_existing_cover(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "library" / "Herman Melville" / "Moby Dick"
            folder.mkdir(parents=True)
            (folder / "cover.jpg").write_bytes(JPEG)
            (success, _), _, fetch, _ = await self.organize(directory)
            self.assertTrue(success)
            self.assertEqual((folder / "cover.jpg").read_bytes(), JPEG)
            self.assertFalse((folder / "cover.png").exists())
        fetch.assert_not_awaited()

    async def test_a_cover_that_cant_be_fetched_doesnt_fail_organizing(self):
        with tempfile.TemporaryDirectory() as directory:
            fetch = AsyncMock(side_effect=RuntimeError("CDN down"))
            with self.assertLogs(module.app.logger, "WARNING"):
                (success, message), library, _, saved = await self.organize(directory, fetch=fetch)
            self.assertTrue(success, message)
            self.assertEqual(saved["a" * 40]["status"], "organized")
            self.assertFalse(list(library.rglob("cover.*")))


class FetchCoverTests(unittest.IsolatedAsyncioTestCase):
    async def test_follows_the_cdn_redirect_and_caches_the_cover(self):
        class Stream:
            def __init__(self, status, headers=None, body=b""):
                self.status_code, self.headers, self.body = status, headers or {}, body

            async def aiter_bytes(self):
                yield self.body

            async def aclose(self):
                pass

        url = "https://cdn.myanonamouse.net/t/p/0/large/4242.png"
        responses = [Stream(302, {"Location": "/t/p/1700000000/large/4242.png"}), Stream(200, body=PNG)]
        send = AsyncMock(side_effect=lambda *a, **k: responses.pop(0))
        with tempfile.TemporaryDirectory() as cache, patch.object(module, "THUMB_CACHE_DIR", cache), \
             patch.object(module, "UPSTREAM_CLIENT", object()), \
             patch.object(module, "ensure_mam_session_cookie", AsyncMock()), \
             patch.object(module, "send_mam_stream", send), \
             patch.dict(module.app.config, ENABLE_FILESYSTEM_THUMBNAIL_CACHE=True):
            self.assertEqual(await module.fetch_mam_image(url), (PNG, "png"))
            self.assertEqual(send.await_args_list[1].args[1], "https://cdn.myanonamouse.net/t/p/1700000000/large/4242.png")
            # The second time comes from the cache the pages share.
            self.assertEqual(await module.fetch_mam_image(url), (PNG, "png"))
        self.assertEqual(send.await_count, 2)

    async def test_something_that_isnt_an_image_is_ignored(self):
        class Stream:
            status_code, headers = 200, {}

            async def aiter_bytes(self):
                yield b"<html>login</html>"

            async def aclose(self):
                pass

        with tempfile.TemporaryDirectory() as cache, patch.object(module, "THUMB_CACHE_DIR", cache), \
             patch.object(module, "UPSTREAM_CLIENT", object()), \
             patch.object(module, "ensure_mam_session_cookie", AsyncMock()), \
             patch.object(module, "send_mam_stream", AsyncMock(return_value=Stream())):
            self.assertIsNone(await module.fetch_mam_image("https://cdn.myanonamouse.net/t/p/0/large/1.jpeg"))
            self.assertEqual(list(Path(cache).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
