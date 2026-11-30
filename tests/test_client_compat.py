"""Differences between torrent client versions found by testing real clients (see README's client list)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app as module
from clients.deluge import DelugeClient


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


def deluge(answers):
    client = DelugeClient.__new__(DelugeClient)
    calls = []

    async def request(method, params=None, *, quiet=False):
        calls.append(method)
        answer = answers.get(method)
        if isinstance(answer, Exception):
            raise answer
        return answer(params) if callable(answer) else answer
    client._request = request
    return client, calls


class DelugeVersionTests(unittest.IsolatedAsyncioTestCase):
    async def test_adding_returns_the_hash_deluge_gives(self):
        # Deluge drops the MID comment, so the hash is the only way back to the torrent.
        client, _ = deluge({"core.add_torrent_url": "ABC" + "0" * 37})
        result = await client.add_torrent("http://mam/tor/download.php/x?tid=1", "", mid="1")
        self.assertEqual(result["hash"], "abc" + "0" * 37)

    async def test_deluge_13_version_fallback_logs_no_error(self):
        client = DelugeClient({"TORRENT_CLIENT_URL": "http://127.0.0.1:1", "TORRENT_CLIENT_PASSWORD": "x"})
        responses = iter([{"result": None, "error": {"message": "Unknown method"}, "id": 1},
                          {"result": "1.3.15", "error": None, "id": 2}])

        class Response:
            cookies = {}
            status_code = 200
            def __init__(self): self.body = next(responses)
            def raise_for_status(self): pass
            def json(self): return self.body

        class Http:
            def __init__(self, *a, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def post(self, *a, **k): return Response()

        with patch("clients.deluge.httpx.AsyncClient", Http), self.assertNoLogs("clients.deluge", level="WARNING"):
            self.assertEqual(await client.get_api_version(), "1.3.15")

    async def test_libtorrent_2s_skipped_announce_is_reannounced_once_a_day(self):
        mam = "a" * 40
        status = {"text": "Error: skipping tracker announce (unreachable)"}

        def torrents(params):
            return {mam: {"name": "Alice", "progress": 100, "state": "Seeding", "tracker_status": status["text"],
                          "tracker_host": "myanonamouse.net"}}

        def reannounce(params):
            status["text"] = "Error: torrent not registered with this tracker"

        client, calls = deluge({"core.get_torrents_status": torrents, "core.force_reannounce": reannounce})
        with patch("clients.deluge.asyncio.sleep", AsyncMock()):
            self.assertEqual(await client.get_tracker_messages([mam]), {mam: "torrent not registered with this tracker"})
            status["text"] = "Error: skipping tracker announce (unreachable)"
            # Remembered, without another announce.
            self.assertEqual(await client.get_tracker_messages([mam]), {mam: "torrent not registered with this tracker"})
        self.assertEqual(calls.count("core.force_reannounce"), 1)

    async def test_a_tracker_thats_really_unreachable_stays_unreachable(self):
        mam = "a" * 40

        def torrents(params):
            return {mam: {"name": "Alice", "progress": 100, "state": "Seeding",
                          "tracker_status": "Error: skipping tracker announce (unreachable)", "tracker_host": "myanonamouse.net"}}

        client, _ = deluge({"core.get_torrents_status": torrents, "core.force_reannounce": None})
        with patch("clients.deluge.asyncio.sleep", AsyncMock()):
            self.assertEqual(await client.get_tracker_messages([mam]), {mam: "skipping tracker announce (unreachable)"})


class TransmissionHostNameTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_refused_host_name_says_how_to_fix_it(self):
        # Transmission 2.94 (and later, unless told otherwise) only answers host names on its whitelist.
        import httpx
        from clients.transmission import TransmissionClient
        client = TransmissionClient({"TORRENT_CLIENT_URL": "http://transmission:9091"})
        request = httpx.Request("POST", "http://transmission:9091/transmission/rpc")
        refused = httpx.Response(421, request=request)

        class Http:
            def __init__(self, *a, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def post(self, *a, **k): return refused

        with patch("clients.transmission.httpx.AsyncClient", Http), self.assertLogs("clients.transmission", "ERROR"):
            status = await client.get_status()
        self.assertIn("rpc-host-whitelist", status["message"])
        self.assertIn("'transmission'", status["message"])

if __name__ == "__main__":
    unittest.main()
