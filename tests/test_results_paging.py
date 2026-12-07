"""Pages of search results and the per-person page size."""
import unittest
from unittest.mock import AsyncMock, Mock, patch

import app as module


def mam_row(tid):
    return {"id": tid, "title": f"Book {tid}", "author_info": "{}", "narrator_info": "{}", "series_info": "",
            "seeders": 1, "filetype": "m4b", "added": "2026-11-01 00:00:00", "size": "1 GiB", "main_cat": 13}


class PagerTests(unittest.TestCase):
    def test_first_page_of_many(self):
        pager = module.results_pager(1, 50, 1234, 50)
        self.assertEqual((pager["first"], pager["last"], pager["total_pages"]), (1, 50, 25))
        self.assertEqual(pager["pages"], [1, 2, 3, None, 25])
        self.assertFalse(pager["has_previous"])
        self.assertTrue(pager["has_next"])

    def test_a_page_in_the_middle(self):
        pager = module.results_pager(10, 50, 1234, 50)
        self.assertEqual((pager["first"], pager["last"]), (451, 500))
        self.assertEqual(pager["pages"], [1, None, 8, 9, 10, 11, 12, None, 25])

    def test_last_page_is_partial(self):
        pager = module.results_pager(25, 50, 1234, 34)
        self.assertEqual((pager["first"], pager["last"]), (1201, 1234))
        self.assertFalse(pager["has_next"])

    def test_one_page_needs_no_pager(self):
        self.assertEqual(module.results_pager(1, 50, 12, 12)["total_pages"], 1)

    def test_without_a_total_offers_the_next_page_while_pages_are_full(self):
        self.assertTrue(module.results_pager(1, 50, None, 50)["has_next"])
        self.assertFalse(module.results_pager(3, 50, None, 20)["has_next"])

    def test_page_size_and_number_are_kept_sane(self):
        with patch.dict(module.app.config, MAX_SEARCH_RESULTS=50):
            self.assertEqual(module.results_per_page("100"), 100)
            self.assertEqual(module.results_per_page("0"), 50)
            self.assertEqual(module.results_per_page("99999"), 50)
            self.assertEqual(module.results_per_page("lots"), 50)
        self.assertEqual(module.results_page_number("3"), 3)
        self.assertEqual(module.results_page_number("-2"), 1)
        self.assertEqual(module.results_page_number(None), 1)
        self.assertEqual(module.results_page_number("99999999"), module.RESULTS_MAX_PAGE)


class MamSearchCase(unittest.IsolatedAsyncioTestCase):
    """Runs /mam/search against a stand-in MAM and returns the params MAM was asked with."""
    async def search(self, query_string, *, found=120, rows=50):
        response = Mock()
        response.json.return_value = {"data": [mam_row(i) for i in range(1, rows + 1)], "found": found}
        with patch.dict(module.app.config, {**module.FALLBACK_CONFIG, "MAX_SEARCH_RESULTS": 50}), \
             patch.object(module, "login_mam", AsyncMock(return_value=True)), \
             patch.object(module, "fetch_mam_json_load", AsyncMock(return_value={})), \
             patch.object(module, "request_mam", AsyncMock(return_value=response)) as upstream, \
             patch.object(module, "torrent_client", None), \
             patch.object(module, "load_database", return_value={}):
            result = await module.app.test_client().get('/mam/search', query_string={"query": "x", **query_string})
            html = await result.get_data(as_text=True)
        return upstream.call_args.kwargs["params"], html


class SearchPagingTests(MamSearchCase):
    async def test_first_page_asks_mam_from_the_start(self):
        params, html = await self.search({})
        self.assertEqual(params["perpage"], 50)
        self.assertNotIn("tor[startNumber]", params)
        self.assertIn("Showing 1–50 of 120", html)
        self.assertIn('data-page="2"', html)

    async def test_later_page_asks_mam_from_an_offset(self):
        params, html = await self.search({"page": "3", "per_page": "25"}, rows=25)
        self.assertEqual(params["perpage"], 25)
        self.assertEqual(params["tor[startNumber]"], 50)
        self.assertIn("Showing 51–75 of 120", html)

    async def test_bad_values_fall_back(self):
        params, _ = await self.search({"page": "abc", "per_page": "-5"})
        self.assertEqual(params["perpage"], 50)
        self.assertNotIn("tor[startNumber]", params)


class SearchByHashTests(MamSearchCase):
    HASH = "C9FA1E9627258B1CA233D506F0912E421411BB6B"

    async def test_a_hash_asks_mam_for_that_torrent_instead_of_the_text(self):
        params, _ = await self.search({"hash": self.HASH}, found=1, rows=1)
        self.assertEqual(params["tor[hash]"], self.HASH.lower())
        self.assertNotIn("tor[text]", params)

    async def test_something_that_is_not_a_hash_is_ignored(self):
        for value in ("abc", self.HASH + "0", "z" * 40):
            params, _ = await self.search({"hash": value})
            self.assertNotIn("tor[hash]", params, value)
            self.assertEqual(params["tor[text]"], "x")

    async def test_without_a_hash_the_text_is_searched(self):
        params, _ = await self.search({})
        self.assertNotIn("tor[hash]", params)
        self.assertIn("tor[text]", params)


class SearchErrorMarkerTests(unittest.IsolatedAsyncioTestCase):
    """The page tells a failed search from an empty one by the data-search-error marker."""
    async def get_html(self, upstream):
        with patch.dict(module.app.config, {**module.FALLBACK_CONFIG, "MAX_SEARCH_RESULTS": 50}), \
             patch.object(module, "login_mam", AsyncMock(return_value=True)), \
             patch.object(module, "fetch_mam_json_load", AsyncMock(return_value={})), \
             patch.object(module, "request_mam", upstream), \
             patch.object(module, "torrent_client", None), \
             patch.object(module, "load_database", return_value={}):
            result = await module.app.test_client().get('/mam/search', query_string={"query": "x"})
            return await result.get_data(as_text=True)

    async def test_a_failed_mam_search_is_marked(self):
        html = await self.get_html(AsyncMock(side_effect=module.httpx.ReadTimeout("slow")))
        self.assertIn("data-search-error", html)
        self.assertIn("MAM timed out", html)

    async def test_no_results_is_not_marked_as_a_failure(self):
        response = Mock()
        response.json.return_value = {"data": [], "found": 0}
        html = await self.get_html(AsyncMock(return_value=response))
        self.assertIn("No results found", html)
        self.assertNotIn("data-search-error", html)


class PerPagePreferenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_saves_the_shared_default_while_sign_in_is_off(self):
        with patch.object(module, "save_config") as save, patch.dict(module.app.config, MAX_SEARCH_RESULTS=50):
            client = module.app.test_client()
            response = await client.post("/update_results_per_page", json={"per_page": 100},
                                         headers={"Origin": "http://localhost", "Host": "localhost"})
            self.assertEqual(response.status_code, 200, await response.get_data(as_text=True))
            self.assertEqual(module.app.config["MAX_SEARCH_RESULTS"], 100)
            save.assert_called_once()

    async def test_refuses_nonsense(self):
        with patch.object(module, "save_config") as save:
            client = module.app.test_client()
            for value in (0, "lots", 5000, None):
                response = await client.post("/update_results_per_page", json={"per_page": value},
                                             headers={"Origin": "http://localhost", "Host": "localhost"})
                self.assertEqual(response.status_code, 400, value)
            save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
