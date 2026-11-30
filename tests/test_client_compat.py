"""Differences between torrent client versions found by testing real clients (see README's client list)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app as module


class OrganizeKeepsConcurrentDownloadsTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_download_added_while_organizing_isnt_lost(self):
        # A client that finishes at once (data already there) organizes one book while the next is
        # being added; saving the database read before linking used to drop the new download.
        with tempfile.TemporaryDirectory() as directory:
            book = Path(directory) / "Moby Dick.txt"
            book.write_text("Call me Ishmael.")
            library = Path(directory) / "library"
            db = str(Path(directory) / "db.json")

            async def info(hash_val):
                module.save_database({**module.load_database(), "b" * 40: {"status": "pending", "title": "Next"}})
                return {"name": book.name, "save_path": directory, "progress": 1}

            client = AsyncMock()
            client.get_torrent_info.side_effect = info
            with patch.object(module, "DATABASE_FILE", db), patch.object(module, "torrent_client", client), \
                 patch.object(module, "resolve_local_content_path", return_value=book), \
                 patch.object(module, "broadcast_toast", AsyncMock()), \
                 patch.dict(module.app.config, ORGANIZED_PATH=str(library), AUTO_ORGANIZE_USE_COPY=True,
                            REL_PATH_TEMPLATE="{Author}/{Title}", DESTINATION_PATHS=[], CATEGORY_OVERRIDES={}):
                module.save_database({"a" * 40: {"status": "pending", "title": "Moby Dick", "author": "Herman Melville",
                                                 "main_cat": "14"}})
                success, message = await module._perform_organization("a" * 40)
                self.assertTrue(success, message)
                saved = module.load_database()
        self.assertEqual(saved["a" * 40]["status"], "organized")
        self.assertIn("b" * 40, saved)

    def test_saving_never_leaves_half_a_file(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "db.json"
            with patch.object(module, "DATABASE_FILE", db):
                module.save_database({"a": {"status": "pending"}})
                self.assertEqual(json.loads(db.read_text()), {"a": {"status": "pending"}})
                self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), ["db.json"])


class CategoryRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_categories_is_an_empty_list_not_an_error(self):
        # Menus fill from every key, so {"error": "Failed"} showed up as a category named "undefined".
        client = AsyncMock()
        client.get_categories.return_value = {}
        with patch.object(module, "torrent_client", client):
            async with module.app.test_request_context("/client/categories"):
                response = await module.client_categories()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(await response.get_json(), {})


if __name__ == "__main__":
    unittest.main()
