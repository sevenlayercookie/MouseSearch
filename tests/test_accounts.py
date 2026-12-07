"""Accounts: store, permissions, the request gate, download policy and book requests.

Everything that would reach MyAnonaMouse or a torrent client is patched out.
"""
import asyncio
import json
import httpx
import copy
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import app as app_module
from accounts import book_requests, core, notifications, seeding, store, wishes
from watches import store as watch_store
from accounts.permissions import direct_download_decision

PASSWORD = "correct horse"
MAM = "https://mam.example"
SAME_ORIGIN = {"Origin": "http://localhost"}


def mam_result(tid="101", *, free=0, title="Free Book", author="Some Author"):
    return {
        "id": tid, "title": title, "author_info": author, "narrator_info": "", "size": "300 MiB",
        "main_cat": "13", "catname": "Audiobooks - Fantasy", "filetype": "m4b", "series_info": "",
        "free": free, "personal_freeleech": 0, "fl_vip": 0,
        "download_link": f"{MAM}/tor/download.php/abc?tid={tid}",
    }


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        store.configure(Path(self.tmp.name) / "users.db")

    def tearDown(self):
        store.close()
        self.tmp.cleanup()

    def test_credentials_are_case_insensitive_on_username_only(self):
        user = store.create_user("Alice", password=PASSWORD)
        self.assertEqual(store.verify_credentials("alice", PASSWORD)["id"], user["id"])
        self.assertIsNone(store.verify_credentials("alice", PASSWORD.upper()))
        self.assertIsNone(store.verify_credentials("nobody", PASSWORD))
        with self.assertRaises(store.AccountError):
            store.create_user("ALICE", password=PASSWORD)
        self.assertNotIn(PASSWORD, store.get_user(user["id"])["password_hash"])

    def test_rejects_weak_passwords_and_odd_usernames(self):
        with self.assertRaises(store.AccountError):
            store.create_user("bob", password="short")
        with self.assertRaises(store.AccountError):
            store.create_user("../bob", password=PASSWORD)

    def test_disabled_users_cannot_sign_in(self):
        admin = store.create_user("admin", password=PASSWORD, role="admin")
        user = store.create_user("kid", password=PASSWORD)
        token = store.create_session(user["id"], lifetime=timedelta(days=1))
        store.update_user(user["id"], {"enabled": False})
        self.assertIsNone(store.verify_credentials("kid", PASSWORD))
        self.assertIsNone(store.resolve_session(token))
        self.assertIsNotNone(store.verify_credentials("admin", PASSWORD))
        self.assertEqual(admin["role"], "admin")

    def test_last_administrator_cannot_be_removed(self):
        admin = store.create_user("admin", password=PASSWORD, role="admin")
        for change in ({"role": "user"}, {"enabled": False}):
            with self.assertRaises(store.AccountError):
                store.update_user(admin["id"], change)
        with self.assertRaises(store.AccountError):
            store.delete_user(admin["id"])
        store.create_user("second", password=PASSWORD, role="admin")
        store.update_user(admin["id"], {"role": "user"})  # fine now

    def test_sessions_expire_and_password_change_signs_out_other_devices(self):
        user = store.create_user("alice", password=PASSWORD)
        expired = store.create_session(user["id"], lifetime=timedelta(seconds=-1))
        here = store.create_session(user["id"], lifetime=timedelta(days=1))
        elsewhere = store.create_session(user["id"], lifetime=timedelta(days=1))
        self.assertIsNone(store.resolve_session(expired))
        self.assertIsNone(store.resolve_session("not-a-token"))
        store.set_password(user["id"], "another password", keep_session_token=here)
        self.assertIsNotNone(store.resolve_session(here))
        self.assertIsNone(store.resolve_session(elsewhere))

    def test_session_tokens_are_not_stored_in_clear(self):
        user = store.create_user("alice", password=PASSWORD)
        token = store.create_session(user["id"], lifetime=timedelta(days=1))
        rows = store._get_conn().execute("SELECT token_hash FROM sessions").fetchall()
        self.assertNotIn(token, [row[0] for row in rows])

    def test_requests_deduplicate_and_only_change_once(self):
        user = store.create_user("alice", password=PASSWORD)
        first = store.create_request(user, {"id": "5", "title": "Book"})
        again = store.create_request(user, {"id": "5", "title": "Book"})
        self.assertEqual(first["id"], again["id"])
        self.assertIsNotNone(store.update_request(first["id"], expected_status="pending", status="approved"))
        self.assertIsNone(store.update_request(first["id"], expected_status="pending", status="rejected"))
        self.assertEqual(store.get_request(first["id"])["status"], "approved")

    def test_deleting_a_user_keeps_their_request_history(self):
        store.create_user("admin", password=PASSWORD, role="admin")
        user = store.create_user("alice", password=PASSWORD)
        item = store.create_request(user, {"id": "5", "title": "Book"})
        store.delete_user(user["id"])
        kept = store.get_request(item["id"])
        self.assertIsNone(kept["user_id"])
        self.assertEqual(kept["username"], "alice")


class GuestRoleMigrationTests(unittest.TestCase):
    def test_former_guest_accounts_become_request_only_users(self):
        with tempfile.TemporaryDirectory() as tmp:
            store.configure(Path(tmp) / "users.db")
            user = store.create_user("visitor", password=PASSWORD)
            conn = store._get_conn()
            conn.execute("UPDATE users SET role = 'guest', download_policy = 'unrestricted' WHERE id = ?", (user["id"],))
            conn.commit()
            store.close()
            store.configure(Path(tmp) / "users.db")
            migrated = store.get_user(user["id"])
            store.close()
        self.assertEqual((migrated["role"], migrated["download_policy"]), ("user", "approval"))


class PermissionTests(unittest.TestCase):
    def test_download_decisions(self):
        cases = [
            ("admin", "approval", False, True),
            ("user", "unrestricted", False, True),
            ("user", "freeleech", True, True),
            ("user", "freeleech", False, False),
            ("user", "approval", True, False),
            ("guest", "unrestricted", True, False),
        ]
        for role, policy, is_free, expected in cases:
            with self.subTest(role=role, policy=policy, is_free=is_free):
                allowed, _ = direct_download_decision({"role": role, "download_policy": policy}, is_free=is_free)
                self.assertEqual(allowed, expected)


class AppAuthTestCase(unittest.IsolatedAsyncioTestCase):
    """Runs the real app with sign-in on, a temporary user database and no network."""

    auth_enabled = True

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        store.configure(Path(self.tmp.name) / "users.db")
        # Never this machine's data/watches.db.
        self._watch_db = watch_store._db_path
        watch_store.configure(Path(self.tmp.name) / "watches.db")
        core.login_throttle.reset()
        app_module.trusted_search_results.clear()
        self.app = app_module.app
        self.app.secret_key = "test-secret-key"
        base = app_module.load_config()
        # Start from default sign-in settings, whatever this machine's config.json holds.
        base.update(copy.deepcopy(core.CONFIG_DEFAULTS))
        base.update({
            "MAM_API_URL": MAM,
            "AUTH_ENABLED": self.auth_enabled,
            "AUTH_PROXY_ENABLED": False,
            "AUTH_WEBHOOK_TOKEN": "hook-token",
            "WATCHES_ENABLED": True,
            "MAM_ID": "secret-mam-cookie",
            "TORRENT_CLIENT_PASSWORD": "secret-client-password",
            # Whatever this machine's .env or config.json holds.
            "HARDCOVER_API_TOKEN": "",
        })
        self.config_patch = patch.dict(self.app.config, base)
        self.config_patch.start()
        self.patches = [
            # Never this machine's data/database.json either.
            patch.object(app_module, "DATABASE_FILE", Path(self.tmp.name) / "database.json"),
            patch.object(app_module, "torrent_client", None),
            patch.object(app_module, "save_config", lambda config: None),
            patch.object(app_module, "watch_mam_search", AsyncMock(return_value=[])),
            patch.object(app_module, "fetch_mam_json_load", AsyncMock(return_value={})),
            patch.object(app_module, "fetch_mam_download_check", AsyncMock(return_value=None)),
            patch.object(app_module, "add_torrent_to_client",
                         AsyncMock(return_value=({"message": "Added", "hash": "ab" * 20}, 200))),
        ]
        for p in self.patches:
            p.start()
        seeding._unsat_state.update(checked_at=None, rows=None)
        seeding._client_state.update(checked_at=None, states={})
        seeding._deleted_state.update(checked_at=None, items=[])
        self.admin = store.create_user("admin", password=PASSWORD, role="admin", download_policy="unrestricted")
        self.client = self.app.test_client()

    async def asyncTearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.config_patch.stop()
        store.close()
        watch_store.configure(self._watch_db)
        self.tmp.cleanup()

    def add_user(self, name, *, role="user", policy="approval"):
        return store.create_user(name, password=PASSWORD, role=role, download_policy=policy)

    async def sign_in(self, username, client=None):
        client = client or self.client
        response = await client.post("/login", json={"username": username, "password": PASSWORD}, headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 200, await response.get_data(as_text=True))
        return client

    def remember(self, **kwargs):
        app_module.remember_search_result(mam_result(**kwargs), vip_active=False)

    @property
    def add_mock(self) -> AsyncMock:
        return app_module.add_torrent_to_client


class SignInTests(AppAuthTestCase):
    async def test_pages_redirect_and_apis_answer_401_until_signed_in(self):
        page = await self.client.get("/", headers={"Accept": "text/html"})
        self.assertEqual(page.status_code, 302)
        self.assertIn("/login", page.headers["Location"])
        api = await self.client.get("/api/requests")
        self.assertEqual(api.status_code, 401)
        self.assertEqual(api.headers["X-MouseSearch-Auth"], "login-required")
        self.assertEqual((await self.client.get("/login")).status_code, 200)
        self.assertEqual((await self.client.get("/static/style.css")).status_code, 200)

    async def test_sign_in_and_out(self):
        wrong = await self.client.post("/login", json={"username": "admin", "password": "nope"}, headers=SAME_ORIGIN)
        self.assertEqual(wrong.status_code, 401)
        await self.sign_in("admin")
        me = await (await self.client.get("/api/account/me")).get_json()
        self.assertEqual(me["account"]["username"], "admin")
        self.assertIn("admin", me["account"]["capabilities"])
        await self.client.post("/logout", headers={**SAME_ORIGIN, "Accept": "application/json"})
        self.assertEqual((await self.client.get("/api/requests")).status_code, 401)

    async def test_form_sign_in_only_redirects_to_this_site(self):
        response = await self.client.post(
            "/login", form={"username": "admin", "password": PASSWORD, "next": "//evil.example/x"}, headers=SAME_ORIGIN
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/")

    async def test_repeated_failures_are_throttled(self):
        for _ in range(core.login_throttle.max_per_user):
            await self.client.post("/login", json={"username": "admin", "password": "nope"}, headers=SAME_ORIGIN)
        blocked = await self.client.post("/login", json={"username": "admin", "password": PASSWORD}, headers=SAME_ORIGIN)
        self.assertEqual(blocked.status_code, 429)

    async def test_cross_site_posts_are_refused(self):
        await self.sign_in("admin")
        foreign = await self.client.post("/api/requests", json={"id": "1"}, headers={"Origin": "https://evil.example"})
        self.assertEqual(foreign.status_code, 403)
        null_origin = await self.client.post("/logout", headers={"Origin": "null"})
        self.assertEqual(null_origin.status_code, 403)

    async def test_forwarded_host_and_trusted_origins_are_accepted(self):
        await self.sign_in("admin")
        forwarded = await self.client.post(
            "/update_results_sort_mode", json={"sort_mode": "title_asc"},
            headers={"Origin": "https://books.example.com", "X-Forwarded-Host": "books.example.com"},
        )
        self.assertEqual(forwarded.status_code, 200)
        self.app.config["AUTH_TRUSTED_ORIGINS"] = "https://other.example.com"
        trusted = await self.client.post(
            "/update_results_sort_mode", json={"sort_mode": "title_asc"},
            headers={"Origin": "https://other.example.com"},
        )
        self.assertEqual(trusted.status_code, 200)

    async def test_disabling_a_user_ends_their_session(self):
        user = self.add_user("kid")
        client = await self.sign_in("kid", self.app.test_client())
        self.assertEqual((await client.get("/api/requests")).status_code, 200)
        store.update_user(user["id"], {"enabled": False})
        self.assertEqual((await client.get("/api/requests")).status_code, 401)

    async def test_first_run_setup_creates_the_administrator(self):
        store.close()  # start from an empty user database
        store.configure(Path(self.tmp.name) / "empty.db")
        page = await self.client.get("/login")
        self.assertIn("Create the administrator account", await page.get_data(as_text=True))
        response = await self.client.post(
            "/setup", form={"username": "owner", "password": PASSWORD, "password_confirm": PASSWORD},
            headers=SAME_ORIGIN,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(store.get_user_by_username("owner")["role"], "admin")
        again = await self.app.test_client().post(
            "/setup", form={"username": "intruder", "password": PASSWORD, "password_confirm": PASSWORD},
            headers=SAME_ORIGIN,
        )
        self.assertEqual(again.status_code, 409)


class AuthorizationTests(AppAuthTestCase):
    async def test_non_administrators_are_kept_out_of_admin_endpoints(self):
        self.add_user("kid", policy="unrestricted")
        client = await self.sign_in("kid")
        for method, path in [
            ("GET", "/api/users"), ("GET", "/api/auth/settings"), ("POST", "/update_settings"),
            ("GET", "/api/settings"), ("GET", "/mam/user_data"), ("POST", "/mam/buy_vip"),
            ("POST", "/mam/buy_wedge"), ("POST", "/mam/buy_upload"),
            ("POST", "/organize"), ("POST", "/calculate_hash"),
            ("GET", "/system/public_ip"), ("POST", "/api/requests/1/approve"),
        ]:
            with self.subTest(path=path):
                response = await client.open(path, method=method, json={}, headers=SAME_ORIGIN)
                self.assertEqual(response.status_code, 403)
        # Anyone signed in may set their own Hardcover reading status: they get the route's own answers.
        response = await client.post("/hardcover/user-book/status", json={}, headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 503)  # no Hardcover token set up
        self.app.config["HARDCOVER_API_TOKEN"] = "shared-admin-token"
        response = await client.post("/hardcover/user-book/status", json={}, headers=SAME_ORIGIN)
        self.assertIn("Link your Hardcover account", (await response.get_json())["message"])

    async def test_unlisted_endpoints_default_to_administrators_only(self):
        listed = set(core.ENDPOINT_CAPABILITIES)
        unlisted = {rule.endpoint for rule in self.app.url_map.iter_rules()} - listed
        self.assertIn("update_settings", unlisted)
        self.assertNotIn("index", unlisted)

    async def test_webhook_token_or_admin_session_can_organize(self):
        organize = AsyncMock(return_value=(True, "ok"))
        with patch.object(app_module, "_perform_organization", organize):
            self.assertEqual((await self.client.post("/organize/" + "ab" * 20)).status_code, 401)
            ok = await self.client.post("/organize/" + "ab" * 20 + "?token=hook-token")
            self.assertEqual(ok.status_code, 200)
            header = await self.client.post("/organize/" + "ab" * 20, headers={"X-MouseSearch-Token": "hook-token"})
            self.assertEqual(header.status_code, 200)
            bad = await self.client.post("/organize/" + "ab" * 20 + "?token=wrong")
            self.assertEqual(bad.status_code, 401)

    async def test_page_for_users_has_no_secrets_or_admin_panels(self):
        self.add_user("kid")
        client = await self.sign_in("kid")
        with patch.object(app_module, "preload_hardcover_user_book_cache", AsyncMock()):
            html = await (await client.get("/")).get_data(as_text=True)
        for secret in ("secret-mam-cookie", "secret-client-password", "hook-token"):
            self.assertNotIn(secret, html)
        self.assertNotIn('id="settingsOffcanvas"', html)
        self.assertNotIn('id="mamAccordion"', html)
        self.assertIn('id="requestsOffcanvas"', html)
        # Their own watches, without the administrator's cost and category choices...
        self.assertIn('id="watchesOffcanvas"', html)
        self.assertNotIn('id="watch-cost-wedge"', html)
        self.assertNotIn('id="watch-category"', html)
        # ...unless the administrator turned user watches off.
        self.app.config["WATCHES_ALLOW_USERS"] = False
        with patch.object(app_module, "preload_hardcover_user_book_cache", AsyncMock()):
            html = await (await client.get("/")).get_data(as_text=True)
        self.assertNotIn('id="watchesOffcanvas"', html)

    async def test_page_for_administrators_keeps_settings(self):
        await self.sign_in("admin")
        with patch.object(app_module, "preload_hardcover_user_book_cache", AsyncMock()):
            html = await (await self.client.get("/")).get_data(as_text=True)
        self.assertIn('id="settingsOffcanvas"', html)
        self.assertIn('id="users-pane"', html)

    async def test_display_preferences_are_per_user_for_non_administrators(self):
        self.add_user("kid")
        client = await self.sign_in("kid")
        shared = self.app.config["RESULTS_SORT_MODE"]
        response = await client.post("/update_results_sort_mode", json={"sort_mode": "title_desc"}, headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.app.config["RESULTS_SORT_MODE"], shared)
        self.assertEqual(store.get_user_by_username("kid")["prefs"]["RESULTS_SORT_MODE"], "title_desc")


# A 1x1 PNG, JPEG and WebP header: enough for the type check.
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 64


class ProfileTests(AppAuthTestCase):
    async def upload(self, client, data, filename="avatar.png"):
        from werkzeug.datastructures import FileStorage
        import io
        return await client.post("/api/account/avatar", headers=SAME_ORIGIN, files={
            "avatar": FileStorage(io.BytesIO(data), filename=filename, name="avatar"),
        })

    async def test_administrators_display_choices_are_their_own_too(self):
        client = await self.sign_in("admin")
        shared = self.app.config["RESULTS_SORT_MODE"]
        choice = next(mode for mode in app_module.RESULTS_SORT_MODES if mode != shared)
        response = await client.post("/update_results_sort_mode", json={"sort_mode": choice}, headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.app.config["RESULTS_SORT_MODE"], shared)
        self.assertEqual(store.get_user_by_username("admin")["prefs"]["RESULTS_SORT_MODE"], choice)

        # ...until they make them the default for everyone else.
        with patch.object(app_module, "save_config") as save:
            made = await client.post("/api/account/prefs/default", headers=SAME_ORIGIN)
        self.assertEqual(made.status_code, 200)
        self.assertEqual(self.app.config["RESULTS_SORT_MODE"], choice)
        save.assert_called_once()

    async def test_only_administrators_set_the_shared_default(self):
        self.add_user("kid")
        client = await self.sign_in("kid")
        await client.post("/update_results_sort_mode", json={"sort_mode": "title_desc"}, headers=SAME_ORIGIN)
        response = await client.post("/api/account/prefs/default", headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 403)

    async def test_sign_in_off_still_changes_the_shared_default(self):
        self.app.config["AUTH_ENABLED"] = False
        shared = self.app.config["RESULTS_SORT_MODE"]
        choice = next(mode for mode in app_module.RESULTS_SORT_MODES if mode != shared)
        await self.client.post("/update_results_sort_mode", json={"sort_mode": choice}, headers=SAME_ORIGIN)
        self.assertEqual(self.app.config["RESULTS_SORT_MODE"], choice)

    async def test_profile_name_theme_and_haptics(self):
        self.add_user("kid")
        client = await self.sign_in("kid")
        response = await client.patch("/api/account/profile", headers=SAME_ORIGIN,
                                       json={"display_name": "  Kiddo ", "theme": "dark", "haptics": False})
        self.assertEqual(response.status_code, 200, await response.get_data(as_text=True))
        account = (await response.get_json())["account"]
        self.assertEqual((account["display_name"], account["theme"]), ("Kiddo", "dark"))
        user = store.get_user_by_username("kid")
        self.assertIs(user["prefs"]["HAPTICS_ENABLED"], False)
        page = await (await client.get("/", headers={"Accept": "text/html"})).get_data(as_text=True)
        self.assertIn('<meta name="mousesearch-theme" content="dark">', page)
        self.assertIn("window.HAPTICS_ENABLED = false;", page)
        self.assertIn('id="accountProfileModal"', page)
        bad = await client.patch("/api/account/profile", json={"theme": "neon"}, headers=SAME_ORIGIN)
        self.assertEqual(bad.status_code, 400)
        # Role and policy aren't the person's to change.
        await client.patch("/api/account/profile", json={"role": "admin", "download_policy": "unrestricted"},
                           headers=SAME_ORIGIN)
        self.assertEqual(store.get_user_by_username("kid")["role"], "user")

    async def test_haptics_in_settings_is_left_alone_while_sign_in_is_on(self):
        client = await self.sign_in("admin")
        self.app.config["HAPTICS_ENABLED"] = True
        with patch.object(app_module, "save_config"):
            await client.post("/update_settings", form={"MAM_ID": ""}, headers=SAME_ORIGIN)
        self.assertTrue(self.app.config["HAPTICS_ENABLED"])

    async def test_profile_picture_upload_and_access(self):
        kid = self.add_user("kid")
        self.add_user("sibling")
        client = await self.sign_in("kid")
        self.assertEqual((await self.upload(client, b"<svg onload=alert(1)>", "a.svg")).status_code, 400)
        self.assertEqual((await self.upload(client, b"\x89PNG\r\n\x1a\n" + b"0" * (600 * 1024))).status_code, 400)
        ok = await self.upload(client, WEBP_BYTES, "a.webp")
        self.assertEqual(ok.status_code, 200, await ok.get_data(as_text=True))
        url = (await ok.get_json())["account"]["avatar_url"]
        self.assertTrue(url.startswith(f"/api/users/{kid['id']}/avatar?v="))

        image = await client.get(url)
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.headers["Content-Type"], "image/webp")
        self.assertEqual(image.headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("sandbox", image.headers["Content-Security-Policy"])
        self.assertEqual(await image.get_data(), WEBP_BYTES)

        # Other users can't see it; administrators can, and can remove it.
        sibling = await self.sign_in("sibling", self.app.test_client())
        self.assertEqual((await sibling.get(url)).status_code, 404)
        admin = await self.sign_in("admin", self.app.test_client())
        self.assertEqual((await admin.get(url)).status_code, 200)
        users = (await (await admin.get("/api/users")).get_json())["users"]
        self.assertEqual(next(u for u in users if u["username"] == "kid")["avatar_url"], url)

        # Replacing and removing.
        replaced = await self.upload(client, PNG_BYTES)
        self.assertNotEqual((await replaced.get_json())["account"]["avatar_url"], url)
        removed = await client.delete("/api/account/avatar", headers=SAME_ORIGIN)
        self.assertEqual((await removed.get_json())["account"]["avatar_url"], "")
        self.assertIsNone(store.get_avatar(kid["id"]))
        self.assertEqual((await admin.delete(f"/api/users/{kid['id']}/avatar", headers=SAME_ORIGIN)).status_code, 200)

    async def test_guests_have_no_profile(self):
        self.app.config["AUTH_GUEST_ENABLED"] = True
        self.assertEqual((await self.client.patch("/api/account/profile", json={"theme": "dark"},
                                                  headers=SAME_ORIGIN)).status_code, 403)
        self.assertEqual((await self.upload(self.client, PNG_BYTES)).status_code, 403)

    async def test_deleting_a_user_deletes_their_picture(self):
        kid = self.add_user("kid")
        store.set_avatar(kid["id"], PNG_BYTES)
        store.delete_user(kid["id"])
        self.assertIsNone(store.get_avatar(kid["id"]))


class DownloadTargetTests(AppAuthTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.app.config.update(
            ORGANIZED_PATH="/books",
            DESTINATION_PATHS=[{"path": "/books", "default_main_cat": "", "default_torrent_category": ""},
                               {"path": "/kids", "default_main_cat": "", "default_torrent_category": ""}],
            TYPE_SPECIFIC_TORRENT_CATEGORIES=[{"default_main_cat": "13", "default_torrent_category": "audiobooks"}],
            CATEGORY_OVERRIDES=[],  # not this machine's config.json
        )
        self.admin_client = await self.sign_in("admin", self.app.test_client())

    async def set_targets(self, user_id, mapping):
        return await self.admin_client.put(f"/api/users/{user_id}/download-defaults", headers=SAME_ORIGIN,
                                           json={"download_defaults": mapping})

    async def test_only_configured_destinations(self):
        kid = self.add_user("kid")
        bad = await self.set_targets(kid["id"], {"13": {"destination": "/etc"}})
        self.assertEqual(bad.status_code, 400)
        ok = await self.set_targets(kid["id"], {"13": {"category": "kids-audio", "destination": "/kids"}, "99": {"category": "x"}})
        self.assertEqual((await ok.get_json())["download_defaults"], {"13": {"category": "kids-audio", "destination": "/kids"}})
        targets = await (await self.admin_client.get("/api/users/download-targets")).get_json()
        self.assertEqual(targets["destinations"], ["/books", "/kids"])
        self.assertEqual(targets["types"][0], {"id": "13", "label": "Audiobook", "category": "audiobooks", "destination": "/books"})
        # Users can't set their own.
        client = await self.sign_in("kid")
        self.assertEqual((await client.put(f"/api/users/{kid['id']}/download-defaults", headers=SAME_ORIGIN,
                                           json={"download_defaults": {}})).status_code, 403)

    async def test_direct_downloads_use_the_users_locations(self):
        kid = self.add_user("kid", policy="freeleech")
        await self.set_targets(kid["id"], {"13": {"category": "kids-audio", "destination": "/kids"}})
        client = await self.sign_in("kid")
        self.remember(tid="101", free=1)
        await client.post("/client/add", json={"id": "101", "category": "other"}, headers=SAME_ORIGIN)
        payload = self.add_mock.await_args.args[0]
        self.assertEqual((payload["category"], payload["custom_destination_path"]), ("kids-audio", "/kids"))

    async def test_approvals_default_to_the_requesters_locations(self):
        kid = self.add_user("kid", policy="approval")
        await self.set_targets(kid["id"], {"13": {"category": "kids-audio", "destination": "/kids"}})
        client = await self.sign_in("kid")
        self.remember(tid="101")
        item = (await (await client.post("/api/requests", json={"id": "101"}, headers=SAME_ORIGIN)).get_json())["request"]
        listed = (await (await self.admin_client.get("/api/requests?status=pending")).get_json())["requests"]
        self.assertEqual((listed[0]["requester_category"], listed[0]["requester_destination"]), ("kids-audio", "/kids"))
        mine = (await (await client.get("/api/requests")).get_json())["requests"]
        self.assertNotIn("requester_destination", mine[0])

        await self.admin_client.post(f"/api/requests/{item['id']}/approve", json={}, headers=SAME_ORIGIN)
        payload = self.add_mock.await_args.args[0]
        self.assertEqual((payload["category"], payload["custom_destination_path"]), ("kids-audio", "/kids"))
        # The administrator's choices in the dialog still win.
        store.update_request(item["id"], status="pending")
        await self.admin_client.post(f"/api/requests/{item['id']}/approve", headers=SAME_ORIGIN,
                                     json={"category": "adult", "custom_destination_path": "/books"})
        payload = self.add_mock.await_args.args[0]
        self.assertEqual((payload["category"], payload["custom_destination_path"]), ("adult", "/books"))

    async def test_removed_destinations_fall_back_to_the_default(self):
        kid = self.add_user("kid", policy="freeleech")
        await self.set_targets(kid["id"], {"13": {"destination": "/kids"}})
        self.app.config["DESTINATION_PATHS"] = [{"path": "/books", "default_main_cat": "", "default_torrent_category": ""}]
        client = await self.sign_in("kid")
        self.remember(tid="101", free=1)
        await client.post("/client/add", json={"id": "101"}, headers=SAME_ORIGIN)
        payload = self.add_mock.await_args.args[0]
        self.assertNotIn("custom_destination_path", payload)
        self.assertEqual(payload["category"], "audiobooks")


class ContentLimitTests(AppAuthTestCase):
    async def limited_kid(self, limits, policy="unrestricted"):
        kid = self.add_user("kid", policy=policy)
        admin = await self.sign_in("admin", self.app.test_client())
        response = await admin.put(f"/api/users/{kid['id']}/content-limits", headers=SAME_ORIGIN,
                                   json={"content_limits": limits})
        self.assertEqual(response.status_code, 200)
        return kid, await self.sign_in("kid")

    async def search(self, client, query="dune", **args):
        mam = MagicMock()
        mam.raise_for_status = MagicMock()
        mam.json = MagicMock(return_value={"data": [
            dict(mam_result(tid="301", title="Gentle Book"), category="44", browseflags=0),
            dict(mam_result(tid="302", title="Romance Book"), category="46", browseflags=0),
            dict(mam_result(tid="303", title="Steamy Book"), category="41", browseflags=16),
        ]})
        request_mam = AsyncMock(return_value=mam)
        with patch.object(app_module, "login_mam", AsyncMock(return_value=True)), \
                patch.object(app_module, "ensure_mam_session_cookie", AsyncMock(return_value=True)), \
                patch.object(app_module, "request_mam", request_mam):
            page = await (await client.get("/mam/search", query_string={"query": query, **args})).get_data(as_text=True)
        return page, request_mam.await_args.kwargs["params"]

    async def test_admin_sets_limits_and_users_cant(self):
        kid, client = await self.limited_kid({"hide_flags": [16, 99], "hide_categories": ["46", "x"]})
        self.assertEqual(store.get_user(kid["id"])["content_limits"], {"hide_flags": [16], "hide_categories": ["46"]})
        response = await client.put(f"/api/users/{kid['id']}/content-limits", headers=SAME_ORIGIN,
                                    json={"content_limits": {}})
        self.assertEqual(response.status_code, 403)

    async def test_searches_leave_limited_books_out(self):
        _, client = await self.limited_kid({"hide_flags": [8, 16], "hide_categories": ["46"]})
        page, params = await self.search(client, flag_ids="2", flags_mode="0")
        # MAM is asked to leave flagged books out, along with the user's own exclusions...
        self.assertEqual(params["tor[browseFlags][]"], ["2", "8", "16"])
        self.assertEqual(params["tor[browseFlagsHideVsShow]"], "0")
        # ...and anything that comes back anyway is dropped.
        self.assertIn("Gentle Book", page)
        self.assertNotIn("Romance Book", page)
        self.assertNotIn("Steamy Book", page)
        # A search that *requires* flags can't be combined with hiding them.
        _, params = await self.search(client, flag_ids="64", flags_mode="1")
        self.assertEqual((params["tor[browseFlags][]"], params["tor[browseFlagsHideVsShow]"]), (["8", "16"], "0"))

    async def test_unlimited_accounts_are_unchanged(self):
        self.add_user("kid", policy="unrestricted")
        client = await self.sign_in("kid")
        page, params = await self.search(client)
        self.assertNotIn("tor[browseFlags][]", params)
        self.assertIn("Steamy Book", page)

    async def test_limited_books_cant_be_downloaded_or_requested(self):
        _, client = await self.limited_kid({"hide_categories": ["46"], "hide_flags": [16]})
        self.remember(tid="302")
        app_module.trusted_search_results["302"]["torrent"]["category"] = "46"
        self.remember(tid="303")
        app_module.trusted_search_results["303"]["torrent"]["browseflags"] = 16
        for tid in ("302", "303"):
            with self.subTest(tid=tid):
                download = await client.post("/client/add", json={"id": tid}, headers=SAME_ORIGIN)
                self.assertEqual(download.status_code, 403)
                request = await client.post("/api/requests", json={"id": tid}, headers=SAME_ORIGIN)
                self.assertEqual(request.status_code, 403)
        self.add_mock.assert_not_awaited()
        self.assertEqual(store.list_requests(), [])

    async def test_no_suggestions_for_limited_accounts(self):
        _, client = await self.limited_kid({"hide_flags": [16]})
        with patch.object(app_module, "ensure_mam_session_cookie", AsyncMock(return_value=True)) as cookie:
            response = await client.get("/mam/autosuggest?q=dune")
        self.assertEqual(await response.get_json(), [])
        cookie.assert_not_awaited()


class PersonalNotificationTests(AppAuthTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.sent = []

        def handler(request):
            self.sent.append(request)
            return httpx.Response(200)

        real_client = httpx.AsyncClient
        self.client_patch = patch.object(notifications.httpx, "AsyncClient",
                                         lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
        self.client_patch.start()
        # No real DNS: every name is public unless a test says otherwise.
        self.addresses = {}
        self.resolve_patch = patch.object(notifications, "_resolve",
                                          AsyncMock(side_effect=lambda host, port: self.addresses.get(host, ["93.184.216.34"])))
        self.resolve_patch.start()

    async def asyncTearDown(self):
        self.resolve_patch.stop()
        self.client_patch.stop()
        await super().asyncTearDown()

    async def test_members_cant_send_to_this_server_or_the_local_network(self):
        self.add_user("kid")
        client = await self.sign_in("kid")
        for url in ("http://localhost:8080/api/v2/torrents/delete?hashes=all&deleteFiles=true",
                    "http://127.0.0.1:8080/x", "http://[::1]/x", "http://192.168.1.5/topic", "http://10.0.0.2/x",
                    "http://169.254.169.254/latest", "http://qbittorrent:8080/x", "http://nas.local/x",
                    "http://ntfy.home.arpa/x"):
            with self.subTest(url=url):
                for path, method in (("/api/account/notifications", client.put),
                                     ("/api/account/notifications/test", client.post)):
                    response = await method(path, json={"service": "webhook", "url": url}, headers=SAME_ORIGIN)
                    self.assertIn(response.status_code, (400, 502))
                    self.assertIn("Only administrators", (await response.get_json())["message"])
        self.assertEqual(self.sent, [])

    async def test_a_public_name_that_points_at_the_local_network_is_refused(self):
        self.add_user("kid")
        client = await self.sign_in("kid")
        self.addresses["sneaky.example"] = ["127.0.0.1"]
        response = await client.post("/api/account/notifications/test", headers=SAME_ORIGIN,
                                     json={"service": "ntfy", "url": "https://sneaky.example/topic"})
        self.assertEqual(response.status_code, 502)
        self.assertIn("Only administrators", (await response.get_json())["message"])
        # Saved before the name changed: the send is still refused.
        kid = store.get_user_by_username("kid")
        store.set_notifications(kid["id"], {"service": "ntfy", "url": "https://sneaky.example/t", "token": "",
                                            "events": ["downloads"]})
        self.assertFalse(await notifications.notify_user(kid["id"], "downloads", title="x", message="y"))
        self.assertEqual(self.sent, [])

    async def test_administrators_may_use_a_local_ntfy(self):
        admin = await self.sign_in("admin")
        saved = await admin.put("/api/account/notifications", headers=SAME_ORIGIN, json={
            "service": "ntfy", "url": "http://192.168.1.5:8080/books", "events": ["new_requests"]})
        self.assertEqual(saved.status_code, 200)
        tested = await admin.post("/api/account/notifications/test", headers=SAME_ORIGIN,
                                  json={"service": "ntfy", "url": "http://192.168.1.5:8080/books"})
        self.assertEqual(tested.status_code, 200)
        admin_id = store.get_user_by_username("admin")["id"]
        self.assertTrue(await notifications.notify_user(admin_id, "new_requests", title="x", message="y"))
        self.assertEqual(len(self.sent), 2)
        # Demoted later: their saved local address no longer gets anything.
        store.create_user("boss", password="boss-password-1", role="admin")
        store.update_user(admin_id, {"role": "user", "enabled": True})
        store.set_notifications(admin_id, {"service": "ntfy", "url": "http://192.168.1.5:8080/books", "token": "",
                                           "events": ["requests"]})
        self.assertFalse(await notifications.notify_user(admin_id, "requests", title="x", message="y"))
        self.assertEqual(len(self.sent), 2)

    async def test_settings_are_checked_and_the_token_stays_on_the_server(self):
        self.add_user("kid")
        client = await self.sign_in("kid")
        for bad in ({"service": "gotify", "url": "https://gotify.example"}, {"service": "ntfy", "url": "ftp://x"},
                    {"service": "sms", "url": "https://x.example"}):
            with self.subTest(bad=bad):
                self.assertEqual((await client.put("/api/account/notifications", json=bad, headers=SAME_ORIGIN)).status_code, 400)
        ok = await client.put("/api/account/notifications", headers=SAME_ORIGIN, json={
            "service": "ntfy", "url": "https://ntfy.example/kid-books", "token": "tk_secret", "events": ["requests", "nope"]})
        saved = (await ok.get_json())["account"]["notifications"]
        self.assertEqual(saved, {"service": "ntfy", "url": "https://ntfy.example/kid-books", "has_token": True, "events": ["requests"]})
        self.assertNotIn("tk_secret", await ok.get_data(as_text=True))
        # Saving again without a token keeps it; an empty address turns notifications off.
        await client.put("/api/account/notifications", headers=SAME_ORIGIN,
                         json={"service": "ntfy", "url": "https://ntfy.example/kid-books", "events": ["downloads"]})
        self.assertEqual(store.get_user_by_username("kid")["notifications"]["token"], "tk_secret")
        off = await client.put("/api/account/notifications", json={"url": ""}, headers=SAME_ORIGIN)
        self.assertEqual((await off.get_json())["account"]["notifications"]["url"], "")

    async def test_each_service_gets_its_own_format(self):
        await notifications.send({"service": "ntfy", "url": "https://ntfy.example/t", "token": "abc"},
                                 title="Request approved", message="'Ü Book' was approved.")
        await notifications.send({"service": "gotify", "url": "https://gotify.example/", "token": "gt"},
                                 title="T", message="M")
        await notifications.send({"service": "webhook", "url": "https://hook.example/x", "token": ""},
                                 title="T", message="M", event="downloads", data={"title": "Book"})
        ntfy, gotify, hook = self.sent
        self.assertEqual(ntfy.url.params["title"], "Request approved")
        self.assertEqual(ntfy.headers["Authorization"], "Bearer abc")
        self.assertEqual(ntfy.content.decode(), "'Ü Book' was approved.")
        self.assertEqual(str(gotify.url), "https://gotify.example/message")
        self.assertEqual(gotify.headers["X-Gotify-Key"], "gt")
        self.assertEqual(json.loads(hook.content)["event"], "downloads")
        self.assertEqual(json.loads(hook.content)["title"], "T")
        self.assertEqual(json.loads(hook.content)["details"], {"title": "Book"})

    async def test_requesters_hear_about_decisions_they_chose(self):
        kid = self.add_user("kid", policy="approval")
        store.set_notifications(kid["id"], {"service": "ntfy", "url": "https://ntfy.example/kid", "token": "",
                                            "events": ["requests"]})
        client = await self.sign_in("kid")
        self.remember(tid="101")
        item = (await (await client.post("/api/requests", json={"id": "101"}, headers=SAME_ORIGIN)).get_json())["request"]
        admin = await self.sign_in("admin", self.app.test_client())
        await admin.post(f"/api/requests/{item['id']}/reject", json={"note": "Not now"}, headers=SAME_ORIGIN)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("declined (Not now)", self.sent[0].content.decode())
        # Events they didn't choose aren't sent.
        self.assertFalse(await notifications.notify_user(kid["id"], "downloads", title="x", message="y"))

    async def test_administrators_can_hear_about_new_requests(self):
        self.add_user("kid", policy="approval")
        client = await self.sign_in("kid")
        # Only administrators may choose it.
        saved = await client.put("/api/account/notifications", headers=SAME_ORIGIN, json={
            "service": "ntfy", "url": "https://ntfy.example/kid", "events": ["new_requests", "requests"]})
        self.assertEqual((await saved.get_json())["account"]["notifications"]["events"], ["requests"])
        admin = await self.sign_in("admin", self.app.test_client())
        saved = await admin.put("/api/account/notifications", headers=SAME_ORIGIN, json={
            "service": "ntfy", "url": "https://ntfy.example/admin", "events": ["new_requests"]})
        self.assertEqual((await saved.get_json())["account"]["notifications"]["events"], ["new_requests"])
        self.remember(tid="101")
        await client.post("/api/requests", json={"id": "101", "note": "For school"}, headers=SAME_ORIGIN)
        self.assertEqual([str(r.url.copy_with(query=None)) for r in self.sent], ["https://ntfy.example/admin"])
        self.assertIn("kid requested", self.sent[0].content.decode())
        self.assertIn("For school", self.sent[0].content.decode())
        self.assertEqual(self.sent[0].url.params["title"], "New book request")
        # Someone who stops being an administrator stops hearing about them.
        store.create_user("boss", password="boss-password-1", role="admin")
        admin_id = store.get_user_by_username("admin")["id"]
        store.update_user(admin_id, {"role": "user"})
        self.assertFalse(await notifications.notify_user(admin_id, "new_requests", title="x", message="y"))

    async def test_download_owner_hears_it_finished(self):
        kid = self.add_user("kid")
        store.set_notifications(kid["id"], {"service": "ntfy", "url": "https://ntfy.example/kid", "token": "",
                                            "events": ["downloads"]})
        async with self.app.app_context():
            app_module.notify_download_finished({"title": "Free Book", "added_by": "kid"})
            app_module.notify_download_finished({"title": "Admin Book", "added_by": ""})
            await asyncio.gather(*app_module._personal_notification_tasks)
        self.assertEqual([r.content.decode() for r in self.sent], ["'Free Book' finished downloading."])


class RecordingDownloadsTestCase(AppAuthTestCase):
    """The real ``add_torrent_to_client`` wrapper (which records the history) around a fake client add."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patches[-1].stop()
        self.patches[-1] = patch.object(app_module, "_add_torrent_to_client",
                                        AsyncMock(return_value=({"message": "Added", "hash": "ab" * 20}, 200)))
        self.patches[-1].start()
        self.app.config.update(CATEGORY_OVERRIDES=[])
        self.admin_client = await self.sign_in("admin", self.app.test_client())

    async def history(self, client, query=""):
        response = await client.get(f"/api/downloads{query}")
        self.assertEqual(response.status_code, 200, await response.get_data(as_text=True))
        return (await response.get_json())["downloads"]


class DownloadHistoryTests(RecordingDownloadsTestCase):

    async def test_everyone_sees_their_own_and_admins_see_all(self):
        kid = self.add_user("kid", policy="freeleech")
        self.add_user("gran", policy="approval")
        kid_client = await self.sign_in("kid")
        self.remember(tid="101", free=1)
        self.remember(tid="102")
        self.assertEqual((await kid_client.post("/client/add", json={"id": "101"}, headers=SAME_ORIGIN)).status_code, 200)
        # The administrator's own download is theirs, whatever the browser says.
        await self.admin_client.post("/client/add", headers=SAME_ORIGIN, json={
            "id": "102", "title": "Admin Book", "author": "A", "size": "2 GiB", "main_cat": "14",
            "torrent_url": "https://mam.example/dl/102", "added_by": "kid", "approved_by": "kid"})
        # gran requests; the administrator approves.
        gran_client = await self.sign_in("gran", self.app.test_client())
        item = (await (await gran_client.post("/api/requests", json={"id": "102"}, headers=SAME_ORIGIN)).get_json())["request"]
        await self.admin_client.post(f"/api/requests/{item['id']}/approve", json={}, headers=SAME_ORIGIN)

        mine = await self.history(kid_client)
        self.assertEqual([(d["title"], d["source"], d["is_free"]) for d in mine], [("Free Book", "direct", True)])
        self.assertNotIn("username", mine[0])
        gran = await self.history(gran_client)
        self.assertEqual([(d["torrent_id"], d["source"]) for d in gran], [("102", "request")])
        everyone = await self.history(self.admin_client)
        self.assertEqual([(d["username"], d["source"], d["approved_by"]) for d in everyone],
                         [("gran", "request", "admin"), ("admin", "direct", ""), ("kid", "direct", "")])
        self.assertEqual(everyone[1]["size_bytes"], 2 * 1024 ** 3)
        just_kid = await self.history(self.admin_client, f"?user={kid['id']}")
        self.assertEqual([d["username"] for d in just_kid], ["kid"])
        # Users can't look at someone else's or remove entries.
        self.assertEqual([d["title"] for d in await self.history(kid_client, "?user=all")], ["Free Book"])
        self.assertEqual((await kid_client.delete(f"/api/downloads/{mine[0]['id']}", headers=SAME_ORIGIN)).status_code, 403)
        self.assertEqual((await self.admin_client.delete(f"/api/downloads/{mine[0]['id']}", headers=SAME_ORIGIN)).status_code, 200)
        self.assertEqual(await self.history(kid_client), [])

    async def test_failed_downloads_are_not_recorded(self):
        self.patches[-1].stop()
        self.patches[-1] = patch.object(app_module, "_add_torrent_to_client",
                                        AsyncMock(return_value=({"error": "Client down"}, 400)))
        self.patches[-1].start()
        await self.admin_client.post("/client/add", headers=SAME_ORIGIN, json={"id": "5", "title": "X"})
        self.assertEqual(await self.history(self.admin_client), [])

    async def test_paging(self):
        for n in range(55):
            store.record_download(username="admin", torrent_id=str(n), title=f"Book {n}")
        first = await (await self.admin_client.get("/api/downloads")).get_json()
        self.assertEqual((len(first["downloads"]), first["more"]), (50, True))
        rest = await (await self.admin_client.get(f"/api/downloads?before={first['downloads'][-1]['id']}")).get_json()
        self.assertEqual(([d["title"] for d in rest["downloads"]], rest["more"]),
                         ([f"Book {n}" for n in range(4, -1, -1)], False))


class UsageLimitTests(RecordingDownloadsTestCase):
    def remember_sized(self, tid, size, *, free=1):
        app_module.remember_search_result(dict(mam_result(tid, free=free, title=f"Book {tid}"), size=size), vip_active=False)

    async def download(self, client, tid):
        response = await client.post("/client/add", json={"id": tid}, headers=SAME_ORIGIN)
        return response.status_code, await response.get_json()

    async def test_the_limits_for_every_user(self):
        self.app.config["AUTH_USER_LIMITS"] = {"days": 7, "downloads": 1, "requests": 1}
        self.add_user("kid", policy="freeleech")
        client = await self.sign_in("kid")
        for tid in ("101", "102", "103"):
            self.remember_sized(tid, "300 MiB")
        self.assertEqual((await self.download(client, "101"))[0], 200)
        status, body = await self.download(client, "102")
        # Over the limit, they can still ask for it.
        self.assertEqual((status, body["status"]), (403, "request_required"))
        self.assertIn("used your 1 download for a week", body["message"])
        self.assertIn("about 7 days", body["message"])
        first = await client.post("/api/requests", json={"id": "102"}, headers=SAME_ORIGIN)
        self.assertEqual(first.status_code, 201)
        second = await client.post("/api/requests", json={"id": "103"}, headers=SAME_ORIGIN)
        self.assertEqual(second.status_code, 429)
        self.assertIn("1 request for a week", (await second.get_json())["message"])
        # Cancelling one gives it back.
        await client.post(f"/api/requests/{(await first.get_json())['request']['id']}/cancel", headers=SAME_ORIGIN)
        self.assertEqual((await client.post("/api/requests", json={"id": "103"}, headers=SAME_ORIGIN)).status_code, 201)
        # What they've used shows in My downloads.
        mine = await (await client.get("/api/downloads")).get_json()
        self.assertEqual(mine["limits"]["downloads"], {"limit": 1, "used": 1})
        self.assertEqual(mine["limits"]["requests"], {"limit": 1, "used": 1})
        # Administrators have none.
        self.remember_sized("104", "300 MiB")
        self.assertEqual((await self.download(self.admin_client, "104"))[0], 200)
        self.assertIsNone((await (await self.admin_client.get(f"/api/downloads?user={self.admin['id']}")).get_json())["limits"])

    async def test_gigabytes_and_old_downloads_age_out(self):
        self.app.config["AUTH_USER_LIMITS"] = {"days": 1, "gigabytes": 1}
        kid = self.add_user("kid", policy="freeleech")
        client = await self.sign_in("kid")
        self.remember_sized("101", "700 MiB")
        self.remember_sized("102", "700 MiB")
        self.remember_sized("103", "3 GiB")
        self.assertEqual((await self.download(client, "101"))[0], 200)
        status, body = await self.download(client, "102")
        self.assertEqual(status, 403)
        self.assertIn("go over your 1 GB of downloads for a day", body["message"])
        self.assertIn("bigger than your 1 GB", (await self.download(client, "103"))[1]["message"])
        # A day later the first one no longer counts.
        store._get_conn().execute("UPDATE downloads SET created_at = ? WHERE user_id = ?",
                                  ((store.utc_now() - timedelta(days=1, minutes=1)).isoformat(), kid["id"]))
        self.assertEqual((await self.download(client, "102"))[0], 200)

    async def test_approved_requests_dont_count_and_own_limits_win(self):
        self.app.config["AUTH_USER_LIMITS"] = {"days": 7, "downloads": 0}
        kid = self.add_user("kid", policy="freeleech")
        client = await self.sign_in("kid")
        self.remember_sized("101", "300 MiB")
        status, body = await self.download(client, "101")
        self.assertEqual(status, 403)
        self.assertIn("can't download directly", body["message"])
        item = (await (await client.post("/api/requests", json={"id": "101"}, headers=SAME_ORIGIN)).get_json())["request"]
        await self.admin_client.post(f"/api/requests/{item['id']}/approve", json={}, headers=SAME_ORIGIN)
        self.assertEqual(store.download_usage(kid["id"], store.utc_now() - timedelta(days=7)), [])
        # Their own limits (here: none at all) replace the ones for everyone.
        saved = await self.admin_client.put(f"/api/users/{kid['id']}/usage-limits", headers=SAME_ORIGIN,
                                            json={"usage_limits": {"custom": True, "days": 30, "downloads": ""}})
        self.assertEqual((await saved.get_json())["usage_limits"],
                         {"custom": True, "days": 30, "requests": None, "downloads": None, "gigabytes": None})
        self.remember_sized("102", "300 MiB")
        self.assertEqual((await self.download(client, "102"))[0], 200)
        # Back to the limits for everyone.
        await self.admin_client.put(f"/api/users/{kid['id']}/usage-limits", headers=SAME_ORIGIN,
                                    json={"usage_limits": {"custom": False}})
        self.assertEqual((await self.download(client, "102"))[0], 403)
        # Users can't change their own.
        self.assertEqual((await client.put(f"/api/users/{kid['id']}/usage-limits", headers=SAME_ORIGIN,
                                           json={"usage_limits": {"custom": True}})).status_code, 403)

    async def test_settings_are_checked(self):
        for bad in ({"days": 3}, {"days": 7, "requests": -1}, {"days": 7, "gigabytes": "lots"}):
            with self.subTest(bad=bad):
                response = await self.admin_client.post("/api/auth/settings", json={"AUTH_USER_LIMITS": bad},
                                                        headers=SAME_ORIGIN)
                self.assertEqual(response.status_code, 400)
        response = await self.admin_client.post("/api/auth/settings", headers=SAME_ORIGIN,
                                                json={"AUTH_USER_LIMITS": {"days": "30", "downloads": "4", "gigabytes": "12.5"}})
        self.assertEqual(response.status_code, 200, await response.get_data(as_text=True))
        self.assertEqual((await response.get_json())["settings"]["AUTH_USER_LIMITS"],
                         {"days": 30, "requests": None, "downloads": 4, "gigabytes": 12.5})

    async def test_watches_request_when_over_the_download_limit(self):
        self.app.config["AUTH_USER_LIMITS"] = {"days": 7, "downloads": 0, "requests": 1}
        kid = store.get_user(self.add_user("kid", policy="freeleech")["id"])
        item = dict(mam_result("101", free=1), is_free=True)
        self.assertEqual(app_module.watch_owner_action(kid, item), "request")
        self.app.config["AUTH_USER_LIMITS"] = {"days": 7}
        self.assertEqual(app_module.watch_owner_action(kid, item), "download")
        self.app.config["AUTH_USER_LIMITS"] = {"days": 7, "requests": 0}
        async with self.app.app_context():
            result = await app_module.watch_request(kid, mam_result("102"), {"name": "w"})
        self.assertEqual(result, {"waiting": "their request limit is reached"})


class WishMatchingTests(unittest.TestCase):
    def test_titles_and_authors(self):
        wish = {"title": "The Long Way to a Small, Angry Planet", "author": "Becky Chambers"}
        self.assertTrue(wishes.matches(wish, {"title": "The Long Way to a Small, Angry Planet", "author_info": "Becky Chambers"}))
        self.assertTrue(wishes.matches(wish, {"title": "Long Way to a Small Angry Planet: Wayfarers 1", "author_info": "Chambers, Becky"}))
        self.assertFalse(wishes.matches(wish, {"title": "A Closed and Common Orbit", "author_info": "Becky Chambers"}))
        self.assertFalse(wishes.matches(wish, {"title": "The Long Way to a Small, Angry Planet", "author_info": "Someone Else"}))
        self.assertTrue(wishes.matches({"title": "Dune", "author": ""}, {"title": "Dune (Deluxe Edition)", "author_info": "Frank Herbert"}))
        self.assertFalse(wishes.matches({"title": "Dune", "author": "Frank Herbert"}, {"title": "Dune Messiah", "author_info": "Frank Herbert"}))
        self.assertTrue(wishes.matches({"title": "Les Misérables", "author": "Victor Hugo"}, {"title": "Les Miserables", "author_info": "Victor Hugo"}))

    def test_best_match_prefers_the_format_then_freeleech_then_seeders(self):
        wish = {"title": "Dune", "author": "Frank Herbert", "main_cat": "13"}
        items = [
            {"id": "1", "title": "Dune", "author_info": "Frank Herbert", "main_cat": "14", "free": 1, "seeders": 90},
            {"id": "2", "title": "Dune", "author_info": "Frank Herbert", "main_cat": "13", "free": 0, "seeders": 80},
            {"id": "3", "title": "Dune", "author_info": "Frank Herbert", "main_cat": "13", "free": 1, "seeders": 5},
        ]
        self.assertEqual(wishes.best_match(wish, items, None)["id"], "3")
        self.assertEqual(wishes.best_match(dict(wish, main_cat=""), items, None)["id"], "1")
        self.assertIsNone(wishes.best_match(dict(wish, main_cat="15"), items, None))


class WishTests(AppAuthTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.admin_client = await self.sign_in("admin", self.app.test_client())
        self.add_user("kid", policy="approval")
        self.kid = await self.sign_in("kid")

    async def ask(self, client=None, **body):
        body = {"kind": "wish", "title": "Dune", "author": "Frank Herbert", "main_cat": "13", **body}
        response = await (client or self.kid).post("/api/requests", json=body, headers=SAME_ORIGIN)
        return response.status_code, await response.get_json()

    async def test_asking_and_finding_it_later(self):
        status, body = await self.ask(note="For the trip", hardcover={
            "book_id": 312460, "slug": "dune", "cover": "https://assets.hardcover.app/dune.jpg", "year": 1965,
            "series": "Dune", "evil": "x"})
        self.assertEqual(status, 201, body)
        item = body["request"]
        self.assertEqual((item["kind"], item["status"], item["torrent_id"]), ("wish", "pending", ""))
        self.assertEqual(item["wish"], {"cover": "https://assets.hardcover.app/dune.jpg", "year": 1965,
                                        "hardcover_slug": "dune", "series": "Dune"})
        # Asking again is the same wish; MouseSearch looked once already (nothing there).
        self.assertEqual((await self.ask())[1]["request"]["id"], item["id"])
        self.assertIsNotNone(store.get_request(item["id"])["checked_at"])
        # Not on MAM: it can't be approved, only checked, closed or declined.
        approve = await self.admin_client.post(f"/api/requests/{item['id']}/approve", json={}, headers=SAME_ORIGIN)
        self.assertEqual(approve.status_code, 409)
        self.assertEqual((await self.kid.post(f"/api/requests/{item['id']}/check", headers=SAME_ORIGIN)).status_code, 403)

        app_module.watch_mam_search.return_value = [
            dict(mam_result("501", title="Dune Messiah", author="Frank Herbert")),
            dict(mam_result("502", free=1, title="Dune", author="Frank Herbert")),
        ]
        checked = await self.admin_client.post(f"/api/requests/{item['id']}/check", headers=SAME_ORIGIN)
        found = (await checked.get_json())["request"]
        self.assertEqual((found["kind"], found["torrent_id"], found["status"], found["is_free"]),
                         ("request", "502", "pending", True))
        self.assertEqual(found["wish"]["hardcover_slug"], "dune")
        params = app_module.watch_mam_search.await_args.args[0]
        self.assertEqual((params["tor[text]"], params["tor[main_cat][]"]), ("dune", ["13"]))
        # Now it's an ordinary request.
        approve = await self.admin_client.post(f"/api/requests/{item['id']}/approve", json={}, headers=SAME_ORIGIN)
        self.assertEqual(approve.status_code, 200, await approve.get_data(as_text=True))
        self.assertEqual(self.add_mock.await_args.args[0]["id"], "502")

    async def test_closing_declining_and_who_can_ask(self):
        self.assertEqual((await self.ask(title=""))[0], 400)
        self.assertEqual((await self.ask(main_cat="99"))[0], 400)
        item = (await self.ask())[1]["request"]
        resolved = await self.admin_client.post(f"/api/requests/{item['id']}/resolve", json={"note": "On Libby"},
                                                headers=SAME_ORIGIN)
        self.assertEqual((await resolved.get_json())["request"]["status"], "resolved")
        other = (await self.ask(title="Children of Dune"))[1]["request"]
        declined = await self.admin_client.post(f"/api/requests/{other['id']}/reject", json={}, headers=SAME_ORIGIN)
        self.assertEqual((await declined.get_json())["request"]["status"], "rejected")
        # Guests can't.
        self.app.config.update(AUTH_GUEST_ENABLED=True, AUTH_GUEST_ALLOW_REQUESTS=True)
        status, _ = await self.ask(client=self.app.test_client())
        self.assertEqual(status, 403)

    async def test_wishes_count_toward_request_limits(self):
        self.app.config["AUTH_USER_LIMITS"] = {"days": 7, "requests": 1}
        self.assertEqual((await self.ask())[0], 201)
        status, body = await self.ask(title="Children of Dune")
        self.assertEqual(status, 429)
        self.assertIn("1 request for a week", body["message"])

    async def test_scheduled_checks_skip_recent_ones(self):
        item = (await self.ask())[1]["request"]
        app_module.watch_mam_search.reset_mock()
        async with self.app.app_context():
            self.assertEqual(await wishes.check_due(), 0)
        app_module.watch_mam_search.assert_not_awaited()  # checked when it was created
        store._get_conn().execute("UPDATE book_requests SET checked_at = ? WHERE id = ?",
                                  ((store.utc_now() - timedelta(hours=7)).isoformat(), item["id"]))
        app_module.watch_mam_search.return_value = [dict(mam_result("502", title="Dune", author="Frank Herbert"))]
        with patch.object(wishes, "PAUSE_BETWEEN_SEARCHES", 0):
            async with self.app.app_context():
                self.assertEqual(await wishes.check_due(), 1)
        self.assertEqual(store.get_request(item["id"])["torrent_id"], "502")

    async def test_hardcover_search(self):
        class FakeHardcover:
            async def search(self, query, query_type, per_page):
                return [{"id": 312460, "title": "Dune", "author_names": ["Frank Herbert"], "release_year": 1965,
                         "image": {"url": "https://assets.hardcover.app/dune.jpg"}, "slug": "dune",
                         "series_names": ["Dune"], "has_audiobook": True}]

        with patch.object(app_module, "viewer_hardcover_client", lambda account: (FakeHardcover(), False)):
            data = await (await self.kid.get("/api/requests/hardcover?q=dune")).get_json()
        self.assertTrue(data["available"])
        self.assertEqual(data["books"][0], {
            "book_id": 312460, "title": "Dune", "authors": ["Frank Herbert"], "year": 1965,
            "cover": "https://assets.hardcover.app/dune.jpg", "slug": "dune", "series": "Dune",
            "has_audiobook": True, "has_ebook": False})
        with patch.object(app_module, "viewer_hardcover_client", lambda account: (None, False)):
            data = await (await self.kid.get("/api/requests/hardcover?q=dune")).get_json()
        self.assertEqual(data, {"available": False, "books": []})


class InviteTests(AppAuthTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.admin_client = await self.sign_in("admin", self.app.test_client())

    async def invite(self, **body):
        response = await self.admin_client.post("/api/invites", json=body, headers=SAME_ORIGIN)
        data = await response.get_json()
        return response.status_code, data, (data.get("url") or "").rsplit("/", 1)[-1]

    async def join(self, token, client=None, **form):
        form = {"username": "newbie", "display_name": "New Reader", "password": PASSWORD,
                "password_confirm": PASSWORD, **form}
        return await (client or self.app.test_client()).post(f"/invite/{token}", form=form, headers=SAME_ORIGIN)

    async def test_someone_joins_with_an_invitation(self):
        status, data, token = await self.invite(label="Gran", download_policy="freeleech", days=7)
        self.assertEqual(status, 201)
        self.assertTrue(data["url"].startswith("http://localhost/invite/"))
        page = await self.app.test_client().get(f"/invite/{token}")
        text = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("admin invited you", text)
        self.assertIn("freeleech books", text)
        self.assertEqual(page.headers["Referrer-Policy"], "same-origin")
        # Mistakes keep what they typed.
        bad = await self.join(token, password_confirm="different")
        self.assertIn("passwords don&#39;t match", await bad.get_data(as_text=True))
        self.assertIn('value="newbie"', await bad.get_data(as_text=True))
        self.assertEqual((await self.join(token, username="admin")).status_code, 400)

        client = self.app.test_client()
        joined = await self.join(token, client)
        self.assertEqual((joined.status_code, joined.headers["Location"]), (302, "/?notice=joined"))
        me = (await (await client.get("/api/account/me")).get_json())["account"]
        self.assertEqual((me["username"], me["role"], me["download_policy"]), ("newbie", "user", "freeleech"))
        self.assertEqual(me["display_name"], "New Reader")
        # One person only, then it's spent.
        self.assertEqual((await self.app.test_client().get(f"/invite/{token}")).status_code, 410)
        self.assertEqual((await self.join(token, username="another")).status_code, 410)
        listed = (await (await self.admin_client.get("/api/invites")).get_json())["invites"][0]
        self.assertEqual((listed["label"], listed["uses"], listed["joined"], listed["usable"]), ("Gran", 1, ["newbie"], False))
        self.assertNotIn("token", json.dumps(listed))

    async def test_never_an_administrator_and_limits_on_links(self):
        status, _, token = await self.invite(role="admin", download_policy="unrestricted", max_uses=2)
        self.assertEqual(status, 201)
        await self.join(token)
        self.assertEqual(store.get_user_by_username("newbie")["role"], "user")
        await self.join(token, username="second")
        self.assertIsNotNone(store.get_user_by_username("second"))
        self.assertEqual((await self.join(token, username="third")).status_code, 410)
        for bad in ({"days": 2}, {"max_uses": 0}, {"max_uses": 99}):
            with self.subTest(bad=bad):
                self.assertEqual((await self.invite(**bad))[0], 400)

    async def test_withdrawn_and_expired_links_stop_working(self):
        _, data, token = await self.invite()
        await self.admin_client.delete(f"/api/invites/{data['invite']['id']}", headers=SAME_ORIGIN)
        self.assertEqual((await self.join(token)).status_code, 410)
        _, data, token = await self.invite(days=1)
        store._get_conn().execute("UPDATE invites SET expires_at = ? WHERE id = ?",
                                  ((store.utc_now() - timedelta(minutes=1)).isoformat(), data["invite"]["id"]))
        self.assertEqual((await self.join(token)).status_code, 410)
        self.assertIsNone(store.get_user_by_username("newbie"))

    async def test_only_administrators_invite_and_only_with_sign_in_on(self):
        self.add_user("kid")
        kid = await self.sign_in("kid")
        self.assertEqual((await kid.post("/api/invites", json={}, headers=SAME_ORIGIN)).status_code, 403)
        _, _, token = await self.invite()
        self.app.config["AUTH_ENABLED"] = False
        self.assertEqual((await self.app.test_client().get(f"/invite/{token}")).status_code, 302)


MAM_LOAD = {
    "username": "someone", "uid": 4242, "wedges": 3,
    "snatch_summary": {
        "connectable": "yes", "created": 1795923543, "recently_deleted": 7,
        "duplicates": {"name": "Duplicate peer entries", "count": 0},
        "inactHnr": {"name": "Not Seeding - H&R - Not Yet Satisfied", "count": 0, "size": None},
        "inactSat": {"name": "Not Seeding - Satisfied", "count": 40, "size": 30025977372},
        "inactUnsat": {"name": "Not Seeding - Not Yet Satisfied", "count": 2, "size": 1000},
        "ite": {"name": "Important Tracker Errors", "count": 0, "latest": 0},
        "leeching": {"name": "Leeching Torrents", "count": 0, "size": None},
        "reseed": {"name": "Reseed requests", "count": 1, "inactive": 0},
        "sSat": {"name": "Seeding - Satisfied", "count": 207, "size": 172373655088},
        "seedHnr": {"name": "Seeding - H&R - Not Yet Satisfied", "count": 0, "size": None},
        "seedUnsat": {"name": "Seeding - Not Yet Satisfied", "count": 0, "size": None},
        "unsat": {"name": "Unsatisfied", "count": 130, "limit": 150, "size": 693810146},
        "upAct": {"name": "Seeding -  Uploads", "count": 0, "size": None},
        "upInact": {"name": "Not Seeding - Uploads", "count": 0, "size": None},
    },
    "clientStats": [{"ip": "203.0.113.9", "port": 12426, "agent": "qBittorrent/5.2.3", "connectable": "yes",
                     "startTime": 1795912824, "count": 207, "lastcheck": 1795920062}],
}
MAM_BONUS = [
    {"timestamp": 1794197846.105, "amount": -1, "type": "wedgePF", "tid": 1116174, "title": "East of Eden",
     "other_userid": None, "other_name": None},
    {"timestamp": 1790487300.2464, "amount": 1, "type": "giftWedge", "tid": None, "title": None,
     "other_userid": 1, "other_name": "AFriend"},
    {"timestamp": 1793333114.7425, "amount": -1, "type": "wedgePF", "tid": 817683, "title": "Hunter &amp; Prey",
     "other_userid": None, "other_name": None},
]


def unsat_row(tid, hash_char, *, seeded_hours=0, finished=True, days_since_finished=1, active_hours_ago=None,
              percent=None):
    """A row of MAM's loadUserDetailsTorrents.php?type=unsat, as MAM sends it (strings)."""
    now = time.time()
    complete = int(now - days_since_finished * 86400) if finished else 0
    last = int(now - active_hours_ago * 3600) if active_hours_ago is not None else int(now - 30 * 86400)
    return {"id": str(tid), "title": f"Book {tid}", "hash": (hash_char * 40).upper(), "size": "100 MiB",
            "seedtime": str(int(seeded_hours * 3600)), "leechtime": "60", "finished": "yes" if finished else "no",
            "complete_unix": str(complete), "start_unix": str(complete - 60 if finished else int(now - 200 * 86400)),
            "last_action_unix": str(last), "percentDone": percent if percent is not None else (100 if finished else 10.35),
            "free": "no", "vip": "no", "personalFree": "no", "dl": "secret-download-token", "STG": "3d 00:00:00"}


class SeedingWatchTests(AppAuthTestCase):
    @staticmethod
    def fake_client(torrents, *, connected=True):
        asked = []

        async def get_info(hashes):
            asked.extend(hashes)
            return {"torrents": {h: t for h, t in torrents.items() if h in hashes}}

        async def is_connected():
            return connected
        get_info.asked = asked
        return get_info, is_connected

    async def test_mams_seeding_time_and_the_clients_status(self):
        self.add_user("kid")
        store.record_download(username="kid", torrent_id="2", torrent_hash="b" * 40, title="Book 2")
        seeding.set_unsatisfied([
            unsat_row(1, "a", seeded_hours=5),                     # seeding in MouseSearch's client
            unsat_row(2, "b", seeded_hours=10, days_since_finished=3),  # paused at 10 hours
            unsat_row(3, "c", seeded_hours=1),                     # removed, and MAM hasn't heard from it
            unsat_row(4, "d", seeded_hours=2, active_hours_ago=1),  # not here, but seeding elsewhere
            unsat_row(5, "e", finished=False),                     # stalled download holding a slot
            unsat_row(6, "f", seeded_hours=0),                     # errored
        ])
        get_info, connected = self.fake_client({
            "a" * 40: {"state": "uploading"}, "b" * 40: {"state": "pausedUP"},
            "e" * 40: {"state": "pausedDL"}, "f" * 40: {"state": "error"},
        })
        risks = await seeding.check(get_info, connected)
        self.assertEqual(sorted(get_info.asked), [c * 40 for c in "abcdef"])  # lower case, as clients use
        found = {r["torrent_id"]: r for r in risks}
        self.assertEqual(set(found), {"2", "3", "5", "6"})
        self.assertEqual((found["2"]["seeded_hours"], found["2"]["needed_hours"]), (10.0, 62.0))
        self.assertEqual(found["2"]["username"], "kid")
        self.assertEqual(found["2"]["status_text"], "paused in the torrent client")
        self.assertEqual(found["2"]["deadline"][:10], (store.utc_now() + timedelta(days=27)).date().isoformat())
        self.assertEqual(found["3"]["status"], "removed")
        self.assertEqual((found["5"]["risk"], found["5"]["percent_done"], found["5"]["deadline"]), ("stalled", 10.3, None))
        self.assertEqual(found["6"]["status"], "errored")
        listed = {item["torrent_id"]: item for item in seeding.unsatisfied()}
        self.assertEqual(listed["4"]["status_text"], "seeding in another torrent client")
        self.assertEqual(listed["1"]["status"], "seeding")
        self.assertNotIn("dl", listed["1"])  # MAM's personal download token is never kept
        alerts = {a["key"]: a for a in seeding.local_alerts()}
        self.assertIn("3 unsatisfied torrents aren't seeding", alerts["seeding_risks"]["text"])
        self.assertIn("1 unfinished download isn't downloading", alerts["stalled_unsat"]["text"])

    async def test_without_the_client_mams_activity_decides(self):
        seeding.set_unsatisfied([unsat_row(1, "a", active_hours_ago=1), unsat_row(2, "b")])
        self.assertTrue(seeding.needs_client_check())
        self.assertEqual([r["torrent_id"] for r in seeding.risks()], ["2"])
        self.assertEqual(seeding.risks()[0]["status_text"], "MyAnonaMouse hasn't heard from a client lately")

    async def test_a_quiet_or_failing_client_changes_nothing(self):
        self.assertIsNone(await seeding.check(*self.fake_client({})))  # MAM's list isn't in yet
        seeding.set_unsatisfied([unsat_row(1, "a", active_hours_ago=1)])
        self.assertIsNone(await seeding.check(*self.fake_client({}, connected=False)))

        async def broken(hashes):
            return {"error": "Batch fetch failed"}
        self.assertIsNone(await seeding.check(broken, self.fake_client({})[1]))
        self.assertEqual(seeding.risks(), [])
        self.assertTrue(seeding.needs_client_check())

    async def test_clients_answering_success_count_as_connected(self):
        # Every client reports "success" from get_status; none of the torrents being in it means removed.
        fake = MagicMock()
        fake.get_status = AsyncMock(return_value={"status": "success"})
        with patch.object(app_module, "torrent_client", fake):
            self.assertTrue(await app_module.torrent_client_connected())
            seeding.set_unsatisfied([unsat_row(1, "a", finished=False)])
            risks = await seeding.check(self.fake_client({})[0], app_module.torrent_client_connected)
        self.assertEqual(risks[0]["status_text"], "not in MouseSearch's torrent client")
        fake.get_status = AsyncMock(return_value={"status": "error"})
        with patch.object(app_module, "torrent_client", fake):
            self.assertFalse(await app_module.torrent_client_connected())

    async def test_warnings_can_be_dismissed_by_administrators(self):
        seeding.set_unsatisfied([unsat_row(2, "b"), unsat_row(3, "c")])
        admin_client = await self.sign_in("admin", self.app.test_client())
        response = await admin_client.delete(f"/api/seeding-risks/{'C' * 40}", headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r["torrent_id"] for r in seeding.risks()], ["2"])
        self.assertTrue(next(i for i in seeding.unsatisfied() if i["torrent_id"] == "3")["dismissed"])
        self.assertEqual((await admin_client.delete("/api/seeding-risks/nope", headers=SAME_ORIGIN)).status_code, 400)
        self.add_user("kid")
        kid_client = await self.sign_in("kid", self.app.test_client())
        self.assertEqual((await kid_client.delete(f"/api/seeding-risks/{'b' * 40}", headers=SAME_ORIGIN)).status_code, 403)

    async def test_account_health_lists_them(self):
        self.assertIsNone(app_module.with_seeding_risks({"alerts": []})["unsatisfied"])
        seeding.set_unsatisfied([unsat_row(2, "b")])
        data = app_module.with_seeding_risks({"alerts": []})
        self.assertEqual([r["torrent_id"] for r in data["seeding_risks"]], ["2"])
        self.assertEqual([r["torrent_id"] for r in data["unsatisfied"]], ["2"])
        self.assertIn("1 unsatisfied torrent isn't seeding", data["alerts"][0]["text"])


class DownloadShareTests(AppAuthTestCase):
    async def test_administrators_see_who_used_the_ratio(self):
        gib = 1024 ** 3
        self.add_user("kid")
        store.record_download(username="kid", torrent_id="1", size_bytes=4 * gib)
        store.record_download(username="kid", torrent_id="2", size_bytes=6 * gib, is_free=True)
        store.record_download(username="admin", torrent_id="3", size_bytes=1 * gib)
        old = store.record_download(username="admin", torrent_id="4", size_bytes=50 * gib)
        store._get_conn().execute("UPDATE downloads SET created_at = ? WHERE id = ?",
                                  ((store.utc_now() - timedelta(days=40)).isoformat(), old["id"]))
        store._get_conn().commit()
        admin_client = await self.sign_in("admin", self.app.test_client())
        data = await (await admin_client.get("/api/downloads")).get_json()
        self.assertEqual(data["share"]["days"], 30)
        self.assertEqual([(p["username"], p["count"], p["bytes"] // gib, p["ratio_bytes"] // gib) for p in data["share"]["people"]],
                         [("kid", 2, 10, 4), ("admin", 1, 1, 1)])
        # Not for one person's view, older pages, or other users.
        self.assertIsNone((await (await admin_client.get("/api/downloads?user=me")).get_json()).get("share"))
        kid_client = await self.sign_in("kid", self.app.test_client())
        self.assertIsNone((await (await kid_client.get("/api/downloads")).get_json()).get("share"))


class HealthNotificationTests(AppAuthTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        seeding._tracker_state.update(checked_at=None, messages=[])
        self.risks = []
        self.mam = {"alerts": [{"key": "group:inactUnsat", "tone": "danger", "text": "Not seeding, not yet satisfied: 2."}]}
        self.notify = AsyncMock(return_value=1)
        self.webhook = AsyncMock()
        def fetched():
            seeding.set_unsatisfied([])  # as the real fetch does, with MAM's list
            return self.mam
        self.mam_fetch = AsyncMock(side_effect=fetched)
        for target, value in (("HEALTH_ALERTS_FILE", Path(self.tmp.name) / "health_alerts.json"),
                              ("check_seeding_job", AsyncMock(return_value=None)),
                              ("fetch_mam_account_health", self.mam_fetch),
                              ("send_auto_task_webhook_notification", self.webhook),
                              ("broadcast_toast", AsyncMock())):
            self.patches.append(patch.object(app_module, target, value))
            self.patches[-1].start()
        self.patches.append(patch.object(app_module.account_notifications, "notify_admins", self.notify))
        self.patches[-1].start()
        self.patches.append(patch.object(app_module.account_seeding, "risks", lambda: self.risks))
        self.patches[-1].start()

    def risk(self):
        return {"hash": "b" * 40, "torrent_id": "102", "title": "The Costly Book", "username": "kid",
                "risk": "not_seeding", "status_text": "paused in the torrent client", "seeded_hours": 10.0,
                "deadline": "2026-12-29T00:00:00+00:00"}

    async def test_new_problems_are_announced_once(self):
        self.assertEqual(await app_module.account_health_watch_job(), 1)
        self.assertEqual(self.notify.await_args.args[0], "account_health")
        self.assertIn("Not seeding, not yet satisfied", self.notify.await_args.kwargs["message"])
        self.assertEqual(self.webhook.await_args.args[0], "account_health")
        # Still there: quiet. MAM isn't asked again within the hour.
        self.assertEqual(await app_module.account_health_watch_job(), 0)
        self.assertEqual(self.mam_fetch.await_count, 1)
        # A download stops seeding: only that is new.
        self.risks = [self.risk()]
        self.assertEqual(await app_module.account_health_watch_job(), 1)
        message = self.notify.await_args.kwargs["message"]
        self.assertIn("'The Costly Book' for kid isn't seeding (paused in the torrent client) after 10 of 72 hours", message)
        self.assertIn("seed it by Dec 29", message)
        self.assertNotIn("Not seeding, not yet satisfied", message)
        # It recovers, then stops again: announced again.
        self.risks = []
        self.assertEqual(await app_module.account_health_watch_job(), 0)
        self.risks = [self.risk()]
        self.assertEqual(await app_module.account_health_watch_job(), 1)

    async def test_mam_is_asked_again_after_an_hour(self):
        await app_module.account_health_watch_job()
        state = json.loads(app_module.HEALTH_ALERTS_FILE.read_text())
        state["mam_checked_at"] = (store.utc_now() - timedelta(hours=2)).isoformat()
        app_module.HEALTH_ALERTS_FILE.write_text(json.dumps(state))
        self.mam = {"alerts": [{"key": "below_vip_ratio", "tone": "warning", "text": "Your ratio is at or below 2.0."}]}
        self.assertEqual(await app_module.account_health_watch_job(), 1)
        self.assertEqual(self.mam_fetch.await_count, 2)
        self.assertIn("2.0", self.notify.await_args.kwargs["message"])

    async def test_deleted_torrents_are_announced(self):
        await app_module.account_health_watch_job()
        seeding._deleted_state["items"] = [{"hash": "c" * 40, "name": "Mistborn", "title": "Mistborn Series",
                                            "message": "torrent not registered with this tracker"}]
        self.assertEqual(await app_module.account_health_watch_job(), 1)
        self.assertIn("'Mistborn Series' was deleted from MyAnonaMouse but is still in your torrent client",
                      self.notify.await_args.kwargs["message"])

    def test_only_administrators_can_choose_it(self):
        self.assertNotIn("account_health", notifications.normalize(
            {"service": "ntfy", "url": "https://ntfy.example/x", "events": ["account_health"]})["events"])
        self.assertIn("account_health", notifications.normalize(
            {"service": "ntfy", "url": "https://ntfy.example/x", "events": ["account_health"]}, admin=True)["events"])


class TrackerErrorDismissTests(AppAuthTestCase):
    """MAM's 'important tracker errors' alert can be dismissed until MAM records a newer error."""
    def health(self, count=5, latest=1796612000.51):
        load = {"snatch_summary": {"ite": {"name": "Important Tracker Errors", "count": count, "latest": latest}}}
        return app_module.summarize_mam_health(load, [])

    def keys(self, data):
        return [alert["key"] for alert in app_module.with_seeding_risks(data)["alerts"]]

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patches.append(patch.dict(app_module._mam_health_cache, {"at": 0.0, "data": None}))
        self.patches[-1].start()

    async def dismiss(self, client):
        return await client.delete("/api/mam-alerts/tracker_errors", headers=SAME_ORIGIN)

    def test_the_alert_says_it_can_be_dismissed(self):
        data = self.health()
        alert = next(a for a in data["alerts"] if a["key"] == "tracker_errors")
        self.assertTrue(alert["dismissible"])
        self.assertEqual(data["tracker_errors_latest"], 1796612000.51)
        self.assertFalse(any(a.get("dismissible") for a in data["alerts"] if a["key"] != "tracker_errors"))

    async def test_dismissed_until_a_newer_error(self):
        app_module._mam_health_cache["data"] = self.health()
        admin_client = await self.sign_in("admin", self.app.test_client())
        self.assertEqual((await self.dismiss(admin_client)).status_code, 200)
        self.assertNotIn("tracker_errors", self.keys(self.health()))
        # Older errors aging out (fewer, same latest) keep it dismissed; a newer one brings it back.
        self.assertNotIn("tracker_errors", self.keys(self.health(count=3)))
        self.assertIn("tracker_errors", self.keys(self.health(count=5, latest=1796700000.0)))

    async def test_without_a_time_more_errors_bring_it_back(self):
        app_module._mam_health_cache["data"] = self.health(latest=None)
        admin_client = await self.sign_in("admin", self.app.test_client())
        self.assertEqual((await self.dismiss(admin_client)).status_code, 200)
        self.assertNotIn("tracker_errors", self.keys(self.health(latest=None)))
        self.assertIn("tracker_errors", self.keys(self.health(count=6, latest=None)))

    async def test_only_administrators_and_only_when_there_are_errors(self):
        admin_client = await self.sign_in("admin", self.app.test_client())
        self.assertEqual((await self.dismiss(admin_client)).status_code, 409)  # nothing loaded yet
        app_module._mam_health_cache["data"] = self.health(count=0)
        self.assertEqual((await self.dismiss(admin_client)).status_code, 409)
        app_module._mam_health_cache["data"] = self.health()
        self.add_user("kid")
        kid_client = await self.sign_in("kid", self.app.test_client())
        self.assertEqual((await self.dismiss(kid_client)).status_code, 403)
        self.assertIsNone(store.dismissed_health_alert("tracker_errors"))

    def test_the_watch_job_leaves_a_dismissed_alert_out(self):
        store.dismiss_health_alert("tracker_errors", 5, 1796612000.51)
        self.assertEqual(app_module.shown_mam_alerts(self.health()), [])
        self.assertEqual([a["key"] for a in app_module.shown_mam_alerts(self.health(latest=1796700000.0))],
                         ["tracker_errors"])


class TrackerMessageTests(AppAuthTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        seeding._tracker_state.update(checked_at=None, messages=[])
        seeding._deleted_state.update(checked_at=None, items=[])

    async def asyncTearDown(self):
        seeding._tracker_state.update(checked_at=None, messages=[])
        seeding._deleted_state.update(checked_at=None, items=[])
        await super().asyncTearDown()

    @staticmethod
    def client_with(messages, names=None):
        torrents = [{"hash": h, "name": (names or {}).get(h, f"folder-{h[0]}"), "save_path": f"/data/{h[0]}", "category": "audiobooks"}
                    for h in ["a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40]]
        asked = []

        async def list_torrents():
            return torrents

        async def get_messages(hashes):
            asked.extend(hashes)
            return messages
        return list_torrents, get_messages, asked

    async def test_every_torrent_is_asked_and_deletions_are_listed_apart(self):
        store.record_download(username="kid", torrent_id="62400", torrent_hash="c" * 40, title="Harry Potter series")
        list_torrents, get_messages, asked = self.client_with({
            "a" * 40: "Unauthorized Client", "b" * 40: "Unauthorized Client",
            "c" * 40: "torrent not registered with this tracker", "d" * 40: "Unregistered torrent"})
        messages = await seeding.check_trackers(list_torrents, get_messages)
        self.assertEqual(len(asked), 5)  # every torrent in the client, not only MouseSearch's
        self.assertEqual([(m["message"], m["count"]) for m in messages], [("Unauthorized Client", 2)])
        deleted = {item["hash"][0]: item for item in seeding.deleted_torrents()}
        self.assertEqual(set(deleted), {"c", "d"})
        self.assertEqual((deleted["c"]["title"], deleted["c"]["username"], deleted["c"]["torrent_id"]),
                         ("Harry Potter series", "kid", "62400"))
        self.assertEqual((deleted["d"]["name"], deleted["d"]["content_path"]), ("folder-d", "/data/d/folder-d"))
        self.assertEqual(seeding.content_path({"save_path": "/data/x/Book/", "name": "Book"}), "/data/x/Book")
        data = app_module.with_seeding_risks({"alerts": []})
        texts = " | ".join(alert["text"] for alert in data["alerts"])
        self.assertIn("2 torrents were deleted from MyAnonaMouse", texts)
        self.assertIn("\u201cUnauthorized Client\u201d for 2 torrents", texts)
        self.assertTrue(data["recently_deleted_url"].endswith("/tor/recentlyDeleted.php"))
        # A client that can't say leaves the last answer alone.
        async def unknown(hashes):
            return None
        self.assertIsNone(await seeding.check_trackers(list_torrents, unknown))
        self.assertEqual(len(seeding.deleted_torrents()), 2)

    async def test_only_listed_deleted_torrents_can_be_removed(self):
        list_torrents, get_messages, _ = self.client_with({"c" * 40: "torrent not registered with this tracker"})
        await seeding.check_trackers(list_torrents, get_messages)
        fake = MagicMock()
        fake.login = AsyncMock(return_value=True)
        fake.remove_torrent = AsyncMock(return_value={"ok": True})
        admin = await self.sign_in("admin", self.app.test_client())
        with patch.object(app_module, "torrent_client", fake):
            # Not on the list: nothing is removed.
            response = await admin.post(f"/api/deleted-torrents/{'a' * 40}/remove", json={}, headers=SAME_ORIGIN)
            self.assertEqual(response.status_code, 404)
            fake.remove_torrent.assert_not_awaited()
            self.add_user("kid")
            kid = await self.sign_in("kid", self.app.test_client())
            response = await kid.post(f"/api/deleted-torrents/{'c' * 40}/remove", json={}, headers=SAME_ORIGIN)
            self.assertEqual(response.status_code, 403)
            response = await admin.post(f"/api/deleted-torrents/{'C' * 40}/remove", json={"delete_files": True},
                                        headers=SAME_ORIGIN)
            self.assertEqual(response.status_code, 200, await response.get_data(as_text=True))
        fake.remove_torrent.assert_awaited_once_with("c" * 40, delete_files=True)
        self.assertEqual(seeding.deleted_torrents(), [])

    async def test_a_failed_removal_keeps_it_listed(self):
        list_torrents, get_messages, _ = self.client_with({"c" * 40: "torrent not registered with this tracker"})
        await seeding.check_trackers(list_torrents, get_messages)
        fake = MagicMock()
        fake.login = AsyncMock(return_value=True)
        fake.remove_torrent = AsyncMock(return_value={"error": "rTorrent can't delete the files for MouseSearch."})
        admin = await self.sign_in("admin", self.app.test_client())
        with patch.object(app_module, "torrent_client", fake):
            response = await admin.post(f"/api/deleted-torrents/{'c' * 40}/remove", json={"delete_files": True},
                                        headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(len(seeding.deleted_torrents()), 1)

    def test_clients_report_tracker_problems(self):
        from clients.deluge import DelugeClient
        self.assertEqual(DelugeClient._tracker_error("Error: unregistered torrent"), "unregistered torrent")
        self.assertEqual(DelugeClient._tracker_error("Announce OK"), "")
        # Deluge 1.3 names the tracker first.
        self.assertEqual(DelugeClient._tracker_error("myanonamouse.net: Error: torrent not registered with this tracker"),
                         "torrent not registered with this tracker")
        self.assertEqual(DelugeClient._tracker_error("myanonamouse.net: Announce OK"), "")
        from clients.transmission import TransmissionClient
        client = TransmissionClient.__new__(TransmissionClient)
        self.assertTrue(client._uses_mam_tracker({"trackerStats": [{"announce": "https://t.myanonamouse.net/tracker.php/x/announce"}]}))
        self.assertFalse(client._uses_mam_tracker({"trackerStats": [{"announce": "https://tracker.example/announce"}]}))

    async def test_other_trackers_messages_are_left_out(self):
        from clients.qbittorrent import QBittorrentClient
        client = QBittorrentClient.__new__(QBittorrentClient)

        async def batch(hashes):
            return {"torrents": {"a" * 40: {"tracker_error": "Unregistered torrent", "mam_tracker": True},
                                 "b" * 40: {"tracker_error": "Unregistered torrent", "mam_tracker": False},
                                 "c" * 40: {"tracker_error": "Unregistered torrent"}}}
        client.get_torrent_info_batch = batch
        from clients.base import TorrentClient
        self.assertEqual(set(await TorrentClient.get_tracker_messages(client, ["a" * 40, "b" * 40, "c" * 40])),
                         {"a" * 40, "c" * 40})

    async def test_qbittorrent_reads_mams_tracker_problems(self):
        from clients.qbittorrent import QBittorrentClient
        client = QBittorrentClient.__new__(QBittorrentClient)
        client._client = MagicMock()
        mam = "https://t.myanonamouse.net/tracker.php/x/announce"
        trackers = {
            "a" * 40: [{"url": "** [DHT] **", "status": 4, "msg": ""},
                       {"url": mam, "status": 4, "msg": "Unauthorized Client"}],
            "b" * 40: [{"url": mam, "status": 2, "msg": "This torrent is ok"}],
            # qBittorrent 5 reports a deleted torrent as status 5, "tracker error".
            "d" * 40: [{"url": mam, "status": 5, "msg": "torrent not registered with this tracker"}],
            "e" * 40: [{"url": "https://tracker.example/announce", "status": 5, "msg": "Unregistered torrent"}],
        }

        async def call(method, torrent_hash=None):
            if torrent_hash not in trackers:
                raise RuntimeError("Not found")
            return trackers[torrent_hash]
        client._call = call
        self.assertEqual(await client.get_tracker_messages(["a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40]),
                         {"a" * 40: "Unauthorized Client", "d" * 40: "torrent not registered with this tracker"})
        self.assertIsNone(await client.get_tracker_messages(["c" * 40]))

    async def test_each_client_removes_torrents(self):
        from clients.qbittorrent import QBittorrentClient
        from clients.transmission import TransmissionClient
        from clients.deluge import DelugeClient
        from clients.rtorrent import RTorrentClient
        qb = QBittorrentClient.__new__(QBittorrentClient)
        qb._client = MagicMock()
        qb._call = AsyncMock(return_value=None)
        self.assertEqual(await qb.remove_torrent("a" * 40, delete_files=True), {"ok": True})
        self.assertEqual(qb._call.await_args.kwargs, {"delete_files": True, "torrent_hashes": "a" * 40})
        tr = TransmissionClient.__new__(TransmissionClient)
        tr._rpc_request = AsyncMock(return_value={})
        await tr.remove_torrent("a" * 40)
        tr._rpc_request.assert_awaited_once_with("torrent-remove", {"ids": ["a" * 40], "delete-local-data": False})
        de = DelugeClient.__new__(DelugeClient)
        de._request = AsyncMock(return_value=True)
        await de.remove_torrent("a" * 40, delete_files=True)
        de._request.assert_awaited_once_with("core.remove_torrent", ["a" * 40, True])
        rt = RTorrentClient.__new__(RTorrentClient)
        rt._request = AsyncMock(return_value=0)
        self.assertEqual(await rt.remove_torrent("a" * 40), {"ok": True})
        rt._request.assert_awaited_once_with("d.erase", ["A" * 40])

    async def test_deluge_13_has_daemon_info_instead_of_get_version(self):
        from clients.deluge import DelugeClient
        de = DelugeClient.__new__(DelugeClient)
        calls = []

        async def request(method, params=None, *, quiet=False):
            calls.append(method)
            if method == "daemon.get_version":
                raise Exception("Deluge API Error: Unknown method")
            return "1.3.15"
        de._request = request
        self.assertEqual(await de.get_api_version(), "1.3.15")
        self.assertEqual(await de.get_api_version(), "1.3.15")
        self.assertEqual(calls, ["daemon.get_version", "daemon.info", "daemon.info"])  # asks the old way once

    def rtorrent(self, answers):
        """An rTorrent client whose XML-RPC calls answer from ``answers`` (method -> value or exception)."""
        from clients.rtorrent import RTorrentClient
        rt = RTorrentClient.__new__(RTorrentClient)
        calls = []

        async def request(method, params=None):
            calls.append((method, list(params or [])))
            answer = answers.get(method, 0)
            if isinstance(answer, Exception):
                raise answer
            return answer(params) if callable(answer) else answer
        rt._request = request
        return rt, calls

    async def test_rtorrent_deletes_only_the_torrents_own_files(self):
        h = "A" * 40
        rt, calls = self.rtorrent({
            "d.directory": "/downloads/complete/Alice", "d.is_multi_file": 1, "directory.default": "/downloads/",
            "f.multicall": [["Chapter 1.txt"], ["extras/deep/Notes.txt"], ["extras/Cover.jpg"]],
        })
        self.assertEqual(await rt.remove_torrent(h.lower(), delete_files=True), {"ok": True})
        methods = [c[0] for c in calls]
        # Checks rTorrent may run commands before touching anything, stops it, deletes, then erases.
        self.assertLess(methods.index("execute.throw"), methods.index("d.stop"))
        self.assertEqual(calls[methods.index("execute.throw")][1], ["", "true"])
        rm = [c[1] for c in calls if c[0] == "execute.throw" and c[1][1] == "rm"]
        self.assertEqual(rm, [["", "rm", "-f", "--", "/downloads/complete/Alice/Chapter 1.txt",
                               "/downloads/complete/Alice/extras/deep/Notes.txt", "/downloads/complete/Alice/extras/Cover.jpg"]])
        rmdir = [c[1] for c in calls if c[0] == "execute.nothrow"]
        self.assertEqual(rmdir, [["", "rmdir", "--", "/downloads/complete/Alice/extras/deep",
                                  "/downloads/complete/Alice/extras", "/downloads/complete/Alice"]])
        self.assertEqual(methods[-1], "d.erase")

    async def test_rtorrent_single_file_never_touches_its_folder(self):
        rt, calls = self.rtorrent({"d.directory": "/downloads/complete", "d.is_multi_file": 0,
                                   "directory.default": "/downloads/complete/", "f.multicall": [["Moby Dick.txt"]]})
        self.assertEqual(await rt.remove_torrent("b" * 40, delete_files=True), {"ok": True})
        self.assertIn(("execute.throw", ["", "rm", "-f", "--", "/downloads/complete/Moby Dick.txt"]), calls)
        self.assertNotIn("execute.nothrow", [c[0] for c in calls])

    async def test_rtorrent_multi_file_in_the_download_folder_keeps_the_folder(self):
        rt, calls = self.rtorrent({"d.directory": "/downloads", "d.is_multi_file": 1,
                                   "directory.default": "/downloads/", "f.multicall": [["a/x.txt"]]})
        await rt.remove_torrent("b" * 40, delete_files=True)
        self.assertEqual([c[1] for c in calls if c[0] == "execute.nothrow"], [["", "rmdir", "--", "/downloads/a"]])

    async def test_rtorrent_refuses_odd_paths_and_does_nothing(self):
        for directory, files in (("/downloads/x", [["../../etc/passwd"]]), ("/downloads/x", [["/etc/passwd"]]),
                                 ("relative", [["a.txt"]]), ("/", [["a.txt"]]), ("/downloads/x", [])):
            rt, calls = self.rtorrent({"d.directory": directory, "d.is_multi_file": 1, "f.multicall": files})
            self.assertIn("error", await rt.remove_torrent("c" * 40, delete_files=True), directory)
            self.assertFalse({"execute.throw", "d.stop", "d.erase"} & {c[0] for c in calls}, (directory, files))

    async def test_rtorrent_that_cant_run_commands_removes_nothing(self):
        rt, calls = self.rtorrent({"d.directory": "/downloads/x", "d.is_multi_file": 1, "f.multicall": [["a.txt"]],
                                   "execute.throw": Exception("XML-RPC Fault: Command \"execute.throw\" does not exist. | Raw: <x>")})
        result = await rt.remove_torrent("c" * 40, delete_files=True)
        self.assertIn("isn't allowed to run commands", result["error"])
        self.assertNotIn("Raw:", result["error"])
        self.assertFalse({"d.stop", "d.erase"} & {c[0] for c in calls})

    async def test_rtorrent_keeps_the_torrent_when_a_file_wont_delete(self):
        def execute(params):
            if params[1] == "rm":
                raise Exception("XML-RPC Fault: Bad return code. | Raw: <x>")
            return 0
        rt, calls = self.rtorrent({"d.directory": "/downloads/x", "d.is_multi_file": 1, "f.multicall": [["a.txt"]],
                                   "execute.throw": execute})
        result = await rt.remove_torrent("c" * 40, delete_files=True)
        self.assertIn("still in rTorrent", result["error"])
        self.assertNotIn("d.erase", [c[0] for c in calls])

    async def test_rtorrent_reports_mam_tracker_messages(self):
        mam, other, quiet = "a" * 40, "b" * 40, "c" * 40
        rt, _ = self.rtorrent({
            "d.multicall2": [[mam.upper(), 'Tracker: [v6 : Could not connect to server  |  v4 : Failure reason "Unregistered torrent"]'],
                             [other.upper(), 'Tracker: [Failure reason "torrent not registered"]'],
                             [quiet.upper(), ""], ["D" * 40, "Storage error: [disk full]"]],
            "t.multicall": lambda params: [["https://t.myanonamouse.net/tracker.php/x/announce.php"]]
            if params[0] == mam.upper() else [["http://other.example/announce"]],
        })
        self.assertEqual(await rt.get_tracker_messages([mam, other, quiet, "d" * 40]), {mam: "Unregistered torrent"})
        self.assertTrue(seeding.is_unregistered("Unregistered torrent"))
        self.assertEqual(rt._tracker_message('Tracker: [Failure reason "torrent not registered with this tracker"]'),
                         "torrent not registered with this tracker")
        self.assertEqual(rt._tracker_message("Tracker: [Could not connect to server]"), "Could not connect to server")


class MamDownloadBudgetTests(unittest.TestCase):
    def test_budget_is_what_can_be_downloaded_before_the_minimum_ratio(self):
        gib = 1024 ** 3
        self.assertEqual(app_module.mam_download_budget_bytes({"uploaded_bytes": 500 * gib, "downloaded_bytes": 100 * gib}),
                         int(500 * gib / app_module.MAM_MIN_RATIO - 100 * gib))
        # Size strings when the byte counts are missing; never negative; unknown when unreadable.
        self.assertEqual(app_module.mam_download_budget_bytes({"uploaded": "1.5 TiB", "downloaded": "512 GiB"}),
                         int(1536 * gib / app_module.MAM_MIN_RATIO - 512 * gib))
        self.assertEqual(app_module.mam_download_budget_bytes({"uploaded_bytes": 0, "downloaded_bytes": 5 * gib}), 0)
        self.assertIsNone(app_module.mam_download_budget_bytes({}))
        # Keeping 2.0 for VIP leaves half the upload to download against.
        self.assertEqual(app_module.mam_download_budget_bytes({"uploaded_bytes": 500 * gib, "downloaded_bytes": 100 * gib}, 2.0),
                         150 * gib)


class MamHealthTests(AppAuthTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        app_module._mam_health_cache.update(at=0.0, data=None)
        self.calls = []

        self.unsat_pages = [[unsat_row(1, "a", active_hours_ago=1), unsat_row(2, "b")]]

        async def fake_request(method, url, **kwargs):
            self.calls.append(url)
            if url.endswith("loadUserDetailsTorrents.php"):
                params = kwargs["params"]
                self.assertEqual((params["uid"], params["type"]), (4242, "unsat"))
                page = params["iteration"]
                body = {"success": True, "rows": self.unsat_pages[page] if page < len(self.unsat_pages) else []}
            else:
                body = MAM_BONUS if url.endswith("userBonusHistory.php") else MAM_LOAD
            return httpx.Response(200, json=body, request=httpx.Request(method, url))

        self.patches.append(patch.object(app_module, "request_mam", fake_request))
        self.patches.append(patch.object(app_module, "ensure_mam_session_cookie", AsyncMock(return_value=True)))
        for p in self.patches[-2:]:
            p.start()
        self.admin_client = await self.sign_in("admin", self.app.test_client())

    async def test_summary_alerts_clients_and_wedges(self):
        self.add_user("kid")
        store.record_download(username="kid", torrent_id="817683", title="Hunter", used_wedge=True)
        response = await self.admin_client.get("/mam/account-health")
        self.assertEqual(response.status_code, 200, await response.get_data(as_text=True))
        data = await response.get_json()
        groups = {g["key"]: g for g in data["groups"]}
        self.assertEqual((groups["sSat"]["count"], groups["sSat"]["size_bytes"]), (207, 172373655088))
        self.assertEqual(groups["inactUnsat"]["tone"], "danger")
        self.assertEqual(data["unsat"], {"count": 130, "limit": 150, "size_bytes": 693810146})
        texts = " | ".join(a["text"] for a in data["alerts"])
        # MAM's own list says which torrents aren't seeding, instead of the bare count.
        self.assertNotIn("Not seeding, not yet satisfied: 2", texts)
        self.assertIn("1 unsatisfied torrent isn't seeding", texts)
        self.assertEqual([(u["torrent_id"], u["status"]) for u in data["unsatisfied"]], [("2", "inactive"), ("1", "seeding")])
        self.assertIn("130 of your 150 unsatisfied", texts)
        self.assertEqual(data["clients"][0]["agent"], "qBittorrent/5.2.3")
        self.assertEqual((data["recently_deleted"], data["reseed_requests"], data["wedges"]), (7, 1, 3))
        # Newest first; MouseSearch's own wedge is marked with who it was for.
        self.assertEqual([b["type"] for b in data["bonus"]], ["wedgePF", "wedgePF", "giftWedge"])
        self.assertEqual((data["bonus"][1]["title"], data["bonus"][1]["via_mousesearch"], data["bonus"][1]["for_user"]),
                         ("Hunter & Prey", True, "kid"))
        self.assertFalse(data["bonus"][0]["via_mousesearch"])
        self.assertEqual(data["bonus"][2]["other_name"], "AFriend")

    async def test_cached_and_admin_only(self):
        loads = lambda: sum(url.endswith("jsonLoad.php") for url in self.calls)
        await self.admin_client.get("/mam/account-health")
        await self.admin_client.get("/mam/account-health")
        self.assertEqual(loads(), 1)  # then cached
        await self.admin_client.get("/mam/account-health?refresh=1")
        self.assertEqual(loads(), 1)  # refreshing again within a minute still uses the cache
        app_module._mam_health_cache["at"] -= 120
        await self.admin_client.get("/mam/account-health?refresh=1")
        self.assertEqual(loads(), 2)
        self.add_user("kid")
        kid = await self.sign_in("kid")
        self.assertEqual((await kid.get("/mam/account-health")).status_code, 403)

    async def test_long_unsatisfied_lists_are_paged(self):
        self.unsat_pages = [[unsat_row(n, "a") for n in range(100)], [unsat_row(n, "b") for n in range(100, 130)]]
        data = await (await self.admin_client.get("/mam/account-health")).get_json()
        self.assertEqual(len(data["unsatisfied"]), 130)
        # MAM's count was reached, so no third page was asked for.
        self.assertEqual(sum(url.endswith("loadUserDetailsTorrents.php") for url in self.calls), 2)

    async def test_unsatisfied_list_failure_keeps_the_count_alert(self):
        async def flaky(method, url, **kwargs):
            if url.endswith("loadUserDetailsTorrents.php"):
                return httpx.Response(403, request=httpx.Request(method, url))
            body = MAM_BONUS if url.endswith("userBonusHistory.php") else MAM_LOAD
            return httpx.Response(200, json=body, request=httpx.Request(method, url))

        with patch.object(app_module, "request_mam", flaky):
            data = await (await self.admin_client.get("/mam/account-health")).get_json()
        self.assertIsNone(data["unsatisfied"])
        self.assertIn("Not seeding, not yet satisfied: 2", " | ".join(a["text"] for a in data["alerts"]))

    async def test_history_failure_still_shows_the_summary(self):
        async def flaky(method, url, **kwargs):
            if url.endswith("userBonusHistory.php"):
                return httpx.Response(500, request=httpx.Request(method, url))
            return httpx.Response(200, json=MAM_LOAD, request=httpx.Request(method, url))

        with patch.object(app_module, "request_mam", flaky):
            data = await (await self.admin_client.get("/mam/account-health")).get_json()
        self.assertFalse(data["bonus_available"])
        self.assertEqual(data["unsat"]["count"], 130)


class PersonalWatchTests(AppAuthTestCase):
    WATCH = {"name": "Klune", "query": "T J Klune", "cost": "ratio", "torrent_category": "secret"}

    async def test_users_manage_only_their_own_watches(self):
        admin = await self.sign_in("admin", self.app.test_client())
        shared = await (await admin.post("/api/watches", json={"name": "Shared", "query": "x"}, headers=SAME_ORIGIN)).get_json()
        self.add_user("kid")
        client = await self.sign_in("kid")
        created = await client.post("/api/watches", json=self.WATCH, headers=SAME_ORIGIN)
        self.assertEqual(created.status_code, 201, await created.get_data(as_text=True))
        mine = (await created.get_json())["watch"]
        # How it pays and where it downloads aren't theirs to choose.
        self.assertEqual((mine["cost"], mine["torrent_category"]), ("free", ""))
        self.assertIsNotNone(mine["owner_id"])

        listed = await (await client.get("/api/watches")).get_json()
        self.assertEqual([w["name"] for w in listed["watches"]], ["Klune"])
        self.assertFalse(listed["is_admin"])
        shared_id = shared["watch"]["id"]
        for method, path in (("PUT", f"/api/watches/{shared_id}"), ("DELETE", f"/api/watches/{shared_id}"),
                             ("POST", f"/api/watches/{shared_id}/run"), ("GET", f"/api/watches/{shared_id}/events")):
            with self.subTest(path=path, method=method):
                response = await client.open(path, method=method, json={"name": "Mine now"}, headers=SAME_ORIGIN)
                self.assertEqual(response.status_code, 404)
        updated = await client.put(f"/api/watches/{mine['id']}", json={"cost": "wedge", "name": "K"}, headers=SAME_ORIGIN)
        self.assertEqual((await updated.get_json())["watch"]["cost"], "free")

        everyone = await (await admin.get("/api/watches")).get_json()
        self.assertEqual(sorted((w["name"], w["owner_name"]) for w in everyone["watches"]), [("K", "kid"), ("Shared", "")])

    async def test_ten_watches_each_and_the_switch(self):
        self.add_user("kid")
        client = await self.sign_in("kid")
        for n in range(watch_store.MAX_WATCHES_PER_USER):
            await client.post("/api/watches", json={"name": f"W{n}", "query": "q"}, headers=SAME_ORIGIN)
        too_many = await client.post("/api/watches", json={"name": "One more", "query": "q"}, headers=SAME_ORIGIN)
        self.assertEqual(too_many.status_code, 400)
        self.app.config["WATCHES_ALLOW_USERS"] = False
        self.assertEqual((await client.get("/api/watches")).status_code, 403)
        admin = await self.sign_in("admin", self.app.test_client())
        self.assertEqual((await admin.get("/api/watches")).status_code, 200)

    async def test_guests_have_no_watches(self):
        self.app.config["AUTH_GUEST_ENABLED"] = True
        self.app.config["AUTH_GUEST_ALLOW_REQUESTS"] = True
        self.assertEqual((await self.client.get("/api/watches")).status_code, 403)

    async def test_what_a_users_watch_does_with_a_match(self):
        kid = self.add_user("kid", policy="freeleech")
        store.set_content_limits(kid["id"], {"hide_categories": ["46"]})
        kid = store.get_user(kid["id"])
        free = dict(mam_result(tid="401", free=1), is_free=True, category="41")
        paid = dict(mam_result(tid="402"), is_free=False, category="41")
        hidden = dict(mam_result(tid="403", free=1), is_free=True, category="46")
        self.assertEqual([app_module.watch_owner_action(kid, i) for i in (free, paid, hidden)],
                         ["download", "request", "hidden"])
        approval = self.add_user("gran", policy="approval")
        self.assertEqual(app_module.watch_owner_action(approval, free), "request")

        async with self.app.app_context():
            result = await app_module.watch_request(kid, paid, {"name": "Klune"})
            again = await app_module.watch_request(kid, paid, {"name": "Klune"})
        self.assertEqual((result["status"], again["status"]), ("requested", "exists"))
        [item] = store.list_requests()
        self.assertEqual((item["username"], item["torrent_id"]), ("kid", "402"))
        self.assertIn("Klune", item["note"])

    async def test_a_users_watch_downloads_to_their_locations_without_wedges(self):
        kid = self.add_user("kid", policy="freeleech")
        self.app.config["DESTINATION_PATHS"] = [{"path": "/kids", "default_main_cat": "", "default_torrent_category": ""}]
        store.set_download_defaults(kid["id"], {"13": {"category": "kids", "destination": "/kids"}},
                                    destinations=["/kids"])
        kid = store.get_user(kid["id"])
        async with self.app.app_context():
            await app_module.watch_add_torrent(dict(mam_result(tid="401", free=1), download_link="https://mam.example/x"),
                                               category="ignored", use_wedge=True, owner=kid)
        payload = self.add_mock.await_args.args[0]
        self.assertEqual((payload["category"], payload["custom_destination_path"], payload["added_by"]),
                         ("kids", "/kids", "kid"))
        self.assertFalse(payload["use_personal_freeleech"])


class PersonalKindleTests(AppAuthTestCase):
    async def test_kindle_address_must_be_a_kindle_address(self):
        self.add_user("kid")
        client = await self.sign_in("kid")
        bad = await client.patch("/api/account/profile", json={"kindle_email": "someone@gmail.com"}, headers=SAME_ORIGIN)
        self.assertEqual(bad.status_code, 400)
        ok = await client.patch("/api/account/profile", headers=SAME_ORIGIN,
                                json={"kindle_email": " Kid_123@Kindle.com ", "kindle_auto_send": True})
        account = (await ok.get_json())["account"]
        self.assertEqual((account["kindle_email"], account["kindle_auto_send"]), ("kid_123@kindle.com", True))

    async def test_users_send_to_their_own_kindle(self):
        self.app.config.update(KINDLE_ENABLED=True, KINDLE_EMAIL="shared@kindle.com")
        kid = self.add_user("kid")
        client = await self.sign_in("kid")
        send = AsyncMock(return_value=(True, "sent"))
        with patch.object(app_module, "send_torrent_to_kindle", send):
            missing = await client.post("/kindle/send", json={"hash": "ab" * 20}, headers=SAME_ORIGIN)
            self.assertEqual(missing.status_code, 400)
            self.assertIn("Kindle address", (await missing.get_json())["message"])
            send.assert_not_awaited()
            store.set_kindle_email(kid["id"], "kid@kindle.com")
            ok = await client.post("/kindle/send", json={"hash": "ab" * 20}, headers=SAME_ORIGIN)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(send.await_args.kwargs["recipient"], "kid@kindle.com")

        admin = await self.sign_in("admin", self.app.test_client())
        with patch.object(app_module, "send_torrent_to_kindle", send):
            await admin.post("/kindle/send", json={"hash": "ab" * 20}, headers=SAME_ORIGIN)
        self.assertEqual(send.await_args.kwargs["recipient"], "shared@kindle.com")

    async def test_content_limits_apply_to_sending_too(self):
        self.app.config.update(KINDLE_ENABLED=True, KINDLE_EMAIL="shared@kindle.com")
        kid = self.add_user("kid")
        store.set_kindle_email(kid["id"], "kid@kindle.com")
        admin = await self.sign_in("admin", self.app.test_client())
        await admin.put(f"/api/users/{kid['id']}/content-limits", headers=SAME_ORIGIN,
                        json={"content_limits": {"hide_flags": [16]}})
        client = await self.sign_in("kid")
        steamy, gentle = "cd" * 20, "ef" * 20
        app_module.save_database({steamy: {"mid": "303", "title": "Steamy Book"},
                                  gentle: {"mid": "301", "title": "Gentle Book"}})
        app_module.remember_search_result(dict(mam_result(tid="303"), category="41", browseflags=16), vip_active=False)
        app_module.remember_search_result(dict(mam_result(tid="301"), category="44", browseflags=0), vip_active=False)
        send = AsyncMock(return_value=(True, "sent"))
        with patch.object(app_module, "send_torrent_to_kindle", send):
            for body in ({"hash": steamy}, {"mid": "303"}, {"hash": steamy, "mid": "301"}):
                with self.subTest(body=body):
                    blocked = await client.post("/kindle/send", json=body, headers=SAME_ORIGIN)
                    self.assertEqual(blocked.status_code, 403)
            # A torrent MouseSearch can't tie to a MAM book isn't sent either.
            unknown = await client.post("/kindle/send", json={"hash": "aa" * 20}, headers=SAME_ORIGIN)
            self.assertEqual(unknown.status_code, 403)
            send.assert_not_awaited()
            ok = await client.post("/kindle/send", json={"hash": gentle}, headers=SAME_ORIGIN)
            self.assertEqual(ok.status_code, 200)
            # Administrators aren't limited.
            await admin.post("/kindle/send", json={"hash": steamy}, headers=SAME_ORIGIN)
        self.assertEqual([c.args[0] for c in send.await_args_list], [gentle, steamy])

    async def test_guests_and_deleted_users_books_never_go_to_the_shared_kindle(self):
        self.app.config.update(KINDLE_ENABLED=True, KINDLE_AUTO_SEND=True, KINDLE_EMAIL="shared@kindle.com")
        boss = self.add_user("boss", role="admin", policy="unrestricted")
        gone = self.add_user("gone")
        store.delete_user(gone["id"])
        async with self.app.app_context():
            for added_by in ("guest", "gone", "never-existed"):
                with self.subTest(added_by=added_by):
                    self.assertFalse(app_module.kindle_auto_send_target({"added_by": added_by})[0])
            # Administrators' downloads (signed in, or with sign-in off) still use it.
            self.assertTrue(app_module.kindle_auto_send_target({"added_by": "boss"})[0])
            self.assertTrue(app_module.kindle_auto_send_target({"added_by": ""})[0])
            self.assertTrue(app_module.kindle_auto_send_target({})[0])

    async def test_auto_send_goes_to_whoever_the_book_is_for(self):
        self.app.config.update(KINDLE_ENABLED=True, KINDLE_AUTO_SEND=True, KINDLE_EMAIL="shared@kindle.com")
        kid = self.add_user("kid")
        self.add_user("sibling")
        async with self.app.app_context():
            # Administrators' downloads: the shared setting and address.
            self.assertEqual(app_module.kindle_auto_send_target({"added_by": ""})[:2], (True, ""))
            # A user who hasn't turned it on: never the shared Kindle.
            self.assertFalse(app_module.kindle_auto_send_target({"added_by": "sibling"})[0])
            store.set_kindle_email(kid["id"], "kid@kindle.com")
            store.update_prefs(kid["id"], {"KINDLE_AUTO_SEND": True})
            self.assertEqual(app_module.kindle_auto_send_target({"added_by": "kid"})[:2], (True, "kid@kindle.com"))
            self.app.config["KINDLE_AUTO_SEND"] = False  # the shared switch is only for the shared Kindle
            self.assertTrue(app_module.kindle_auto_send_target({"added_by": "kid"})[0])
            self.app.config["KINDLE_ENABLED"] = False
            self.assertFalse(app_module.kindle_auto_send_target({"added_by": "kid"})[0])


class DownloadPolicyTests(AppAuthTestCase):
    async def test_approval_users_must_request(self):
        self.add_user("kid", policy="approval")
        client = await self.sign_in("kid")
        self.remember(tid="101", free=1)
        response = await client.post("/client/add", json={"id": "101"}, headers=SAME_ORIGIN)
        body = await response.get_json()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["status"], "request_required")
        self.assertTrue(body["can_request"])
        self.add_mock.assert_not_awaited()

    async def test_freeleech_users_download_free_torrents_using_server_data(self):
        self.add_user("kid", policy="freeleech")
        self.app.config["TYPE_SPECIFIC_TORRENT_CATEGORIES"] = [
            {"default_main_cat": "13", "default_torrent_category": "audiobooks"},
        ]
        client = await self.sign_in("kid")
        self.remember(tid="101", free=1)
        response = await client.post("/client/add", headers=SAME_ORIGIN, json={
            "id": "101",
            "category": "kids",
            "torrent_url": "https://attacker.example/steal",
            "custom_destination_path": "/etc",
            "custom_relative_path": "../../root",
            "use_personal_freeleech": True,
            "title": "Spoofed title",
        })
        self.assertEqual(response.status_code, 200, await response.get_data(as_text=True))
        payload = self.add_mock.await_args.args[0]
        self.assertEqual(payload["torrent_url"], f"{MAM}/tor/download.php/abc?tid=101")
        self.assertEqual(payload["title"], "Free Book")
        self.assertNotIn("custom_destination_path", payload)
        self.assertNotIn("custom_relative_path", payload)
        # Only administrators choose the category: users get the default for the book's type.
        self.assertEqual(payload["category"], "audiobooks")
        self.assertFalse(payload["use_personal_freeleech"])
        self.assertEqual(payload["added_by"], "kid")
        page = await (await client.get("/", headers={"Accept": "text/html"})).get_data(as_text=True)
        picker = page.split('id="detail-cat-select"', 1)[0].rsplit('<div class="form-floating', 1)[1]
        self.assertIn("d-none", picker)
        self.assertFalse(self.add_mock.await_args.kwargs["allow_auto_personal_freeleech"])

    async def test_freeleech_users_cannot_fake_freeleech(self):
        self.add_user("kid", policy="freeleech")
        client = await self.sign_in("kid")
        self.remember(tid="102", free=0)
        response = await client.post("/client/add", json={"id": "102", "free": 1, "personal_freeleech": 1},
                                     headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 403)
        self.assertEqual((await response.get_json())["status"], "request_required")

    async def test_unknown_torrents_are_refused(self):
        self.add_user("kid", policy="unrestricted")
        client = await self.sign_in("kid")
        app_module.watch_mam_search.return_value = [mam_result(tid="999")]  # MAM ignored the id filter
        response = await client.post("/client/add", json={"id": "103"}, headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 502)
        self.add_mock.assert_not_awaited()

    async def test_lookup_falls_back_to_mam_by_id(self):
        self.add_user("kid", policy="unrestricted")
        client = await self.sign_in("kid")
        app_module.watch_mam_search.return_value = [mam_result(tid="104")]
        response = await client.post("/client/add", json={"id": "104"}, headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(app_module.watch_mam_search.await_args.args[0]["tor[id]"], "104")

    async def test_insufficient_buffer_becomes_a_request_for_users(self):
        self.add_user("kid", policy="unrestricted")
        client = await self.sign_in("kid")
        self.remember(tid="105")
        self.add_mock.return_value = ({"status": "insufficient_buffer", "message": "low"}, 400)
        response = await client.post("/client/add", json={"id": "105"}, headers=SAME_ORIGIN)
        self.assertEqual((await response.get_json())["status"], "request_required")

    async def test_administrators_download_unchanged(self):
        await self.sign_in("admin")
        payload = {"id": "106", "torrent_url": f"{MAM}/x", "custom_destination_path": "/books"}
        response = await self.client.post("/client/add", json=payload, headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 200)
        # Only who it's for is added: their history, notifications and Kindle.
        self.assertEqual(self.add_mock.await_args.args[0], {**payload, "added_by": "admin"})


class BookRequestTests(AppAuthTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.notify = AsyncMock()
        self.saved_hooks = dict(book_requests._hooks)
        book_requests._hooks["notify"] = self.notify
        self.kid = self.add_user("kid")
        self.kid_client = await self.sign_in("kid", self.app.test_client())
        self.remember(tid="201", free=0, title="Wanted Book")

    async def asyncTearDown(self):
        book_requests._hooks.update(self.saved_hooks)
        await super().asyncTearDown()

    async def create(self):
        response = await self.kid_client.post(
            "/api/requests", json={"id": "201", "title": "Spoofed", "note": "please"}, headers=SAME_ORIGIN
        )
        self.assertEqual(response.status_code, 201, await response.get_data(as_text=True))
        return (await response.get_json())["request"]

    async def test_request_approve_flow(self):
        item = await self.create()
        self.assertEqual(item["title"], "Wanted Book")
        self.assertTrue(any(c.kwargs.get("admins") for c in self.notify.await_args_list))

        admin = await self.sign_in("admin", self.app.test_client())
        listing = await (await admin.get("/api/requests?status=pending")).get_json()
        self.assertEqual(listing["pending_count"], 1)
        self.assertEqual(listing["requests"][0]["username"], "kid")

        approved = await admin.post(f"/api/requests/{item['id']}/approve", json={}, headers=SAME_ORIGIN)
        self.assertEqual(approved.status_code, 200, await approved.get_data(as_text=True))
        payload = self.add_mock.await_args.args[0]
        self.assertEqual(payload["torrent_url"], f"{MAM}/tor/download.php/abc?tid=201")
        self.assertEqual(payload["added_by"], "kid")
        self.assertEqual(payload["approved_by"], "admin")
        stored = store.get_request(item["id"])
        self.assertEqual(stored["status"], "approved")
        self.assertEqual(stored["torrent_hash"], "ab" * 20)
        self.assertTrue(any(c.kwargs.get("user_ids") == {self.kid["id"]} for c in self.notify.await_args_list))

        twice = await admin.post(f"/api/requests/{item['id']}/approve", json={}, headers=SAME_ORIGIN)
        self.assertEqual(twice.status_code, 409)
        self.assertEqual(self.add_mock.await_count, 1)

    async def test_new_requests_go_to_the_webhook(self):
        sent = []

        class FakeClient:
            def __init__(self, *args, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *exc): return False
            async def request(self, method, url, **kwargs):
                sent.append((method, url, kwargs))
                return type("R", (), {"status_code": 200, "is_success": True, "text": "",
                                      "raise_for_status": lambda self: None})()

        env = {"AUTO_TASK_WEBHOOK_URL": "https://ntfy.example/books", "AUTO_TASK_WEBHOOK_BODY": "{summary}"}
        with patch.dict("os.environ", env), patch.object(app_module.httpx, "AsyncClient", FakeClient):
            await self.create()
            for _ in range(20):
                if sent:
                    break
                await asyncio.sleep(0.01)
        self.assertEqual(len(sent), 1)
        method, url, kwargs = sent[0]
        self.assertEqual((method, url), ("POST", "https://ntfy.example/books"))
        self.assertIn("Title=Wanted Book", kwargs["content"])
        self.assertIn("Requested by=kid", kwargs["content"])
        self.assertIn("Type=Audiobook", kwargs["content"])
        self.assertIn("Note=please", kwargs["content"])

    async def report(self, note="Chapters 3-5 are missing", client=None, tid="201"):
        return await (client or self.kid_client).post(
            "/api/requests", json={"id": tid, "kind": "problem", "note": note}, headers=SAME_ORIGIN)

    async def test_problem_reports(self):
        self.assertEqual((await self.report(note="  ")).status_code, 400)
        with patch.object(app_module, "send_auto_task_webhook_notification", AsyncMock()) as webhook:
            response = await self.report()
            for _ in range(20):
                if webhook.await_count:
                    break
                await asyncio.sleep(0.01)
        self.assertEqual(response.status_code, 201, await response.get_data(as_text=True))
        report = (await response.get_json())["request"]
        self.assertEqual(report["kind"], "problem")
        self.assertEqual(webhook.await_args.args[0], "book_problem")
        self.assertEqual(webhook.await_args.kwargs["reported_by"], "kid")
        self.assertEqual((await self.report()).status_code, 200)  # no duplicate while open
        # A report doesn't stop the same person requesting the book, and vice versa.
        self.assertEqual((await self.create())["kind"], "request")

        admin = await self.sign_in("admin", self.app.test_client())
        listing = await (await admin.get("/api/requests?status=pending")).get_json()
        self.assertEqual(sorted(item["kind"] for item in listing["requests"]), ["problem", "request"])
        for action in ("approve", "reject"):
            refused = await admin.post(f"/api/requests/{report['id']}/{action}", json={}, headers=SAME_ORIGIN)
            self.assertEqual(refused.status_code, 409)
        self.add_mock.assert_not_awaited()
        not_kid = await self.kid_client.post(f"/api/requests/{report['id']}/resolve", json={}, headers=SAME_ORIGIN)
        self.assertEqual(not_kid.status_code, 403)
        resolved = await admin.post(f"/api/requests/{report['id']}/resolve", json={"note": "Replaced it"}, headers=SAME_ORIGIN)
        self.assertEqual(resolved.status_code, 200)
        stored = store.get_request(report["id"])
        self.assertEqual((stored["status"], stored["decision_note"]), ("resolved", "Replaced it"))
        self.assertTrue(any(c.kwargs.get("user_ids") == {self.kid["id"]} for c in self.notify.await_args_list))
        again = await admin.post(f"/api/requests/{report['id']}/resolve", json={}, headers=SAME_ORIGIN)
        self.assertEqual(again.status_code, 409)

    async def test_only_problem_reports_can_be_resolved(self):
        item = await self.create()
        admin = await self.sign_in("admin", self.app.test_client())
        response = await admin.post(f"/api/requests/{item['id']}/resolve", json={}, headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 409)

    async def test_report_on_an_earlier_request_without_a_fresh_search(self):
        await self.create()
        # MyAnonaMouse can't confirm the torrent any more: the stored request still names the book.
        book_requests._hooks["lookup"] = AsyncMock(return_value=None)
        response = await self.report()
        self.assertEqual(response.status_code, 201, await response.get_data(as_text=True))
        self.assertEqual((await response.get_json())["request"]["title"], "Wanted Book")
        self.assertEqual((await self.report(tid="999")).status_code, 502)

    async def test_approval_category_choice_or_type_default(self):
        self.app.config["TORRENT_CLIENT_CATEGORY"] = "books"
        self.app.config["TYPE_SPECIFIC_TORRENT_CATEGORIES"] = [
            {"default_main_cat": "13", "default_torrent_category": "audiobooks"},
        ]
        admin = await self.sign_in("admin", self.app.test_client())
        first = await self.create()  # mam_result's main_cat is 13 (audiobooks)
        await admin.post(f"/api/requests/{first['id']}/approve", json={}, headers=SAME_ORIGIN)
        self.assertEqual(self.add_mock.await_args.args[0]["category"], "audiobooks")

        store.update_request(first["id"], status="cancelled")
        second = await self.create()
        await admin.post(f"/api/requests/{second['id']}/approve", json={"category": "kids"}, headers=SAME_ORIGIN)
        self.assertEqual(self.add_mock.await_args.args[0]["category"], "kids")

    async def test_approval_uses_paths_from_the_confirm_dialog(self):
        admin = await self.sign_in("admin", self.app.test_client())
        first = await self.create()
        # The dialog needs the book's series, genre and freeleech flags; only administrators get them.
        listed = (await (await admin.get("/api/requests?status=pending")).get_json())["requests"]
        self.assertTrue(listed[0]["details"]["catname"])
        self.assertIn("free", listed[0]["details"])
        mine = (await (await self.kid_client.get("/api/requests")).get_json())["requests"]
        self.assertNotIn("details", mine[0])
        await admin.post(f"/api/requests/{first['id']}/approve", json={
            "custom_relative_path": "Some Author/Free Book", "custom_destination_path": "/books/kids",
        }, headers=SAME_ORIGIN)
        payload = self.add_mock.await_args.args[0]
        self.assertEqual(payload["custom_relative_path"], "Some Author/Free Book")
        self.assertEqual(payload["custom_destination_path"], "/books/kids")

        # Without them, the configured destination and template apply as before.
        store.update_request(first["id"], status="cancelled")
        second = await self.create()
        await admin.post(f"/api/requests/{second['id']}/approve", json={}, headers=SAME_ORIGIN)
        payload = self.add_mock.await_args.args[0]
        self.assertNotIn("custom_relative_path", payload)
        self.assertNotIn("custom_destination_path", payload)

    async def test_failed_download_leaves_request_pending(self):
        item = await self.create()
        self.add_mock.return_value = ({"status": "insufficient_buffer", "message": "Insufficient buffer"}, 400)
        admin = await self.sign_in("admin", self.app.test_client())
        response = await admin.post(f"/api/requests/{item['id']}/approve", json={}, headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(store.get_request(item["id"])["status"], "pending")

    async def test_reject_and_cancel(self):
        item = await self.create()
        other = self.add_user("sibling")
        sibling = await self.sign_in("sibling", self.app.test_client())
        self.assertEqual((await sibling.post(f"/api/requests/{item['id']}/cancel", headers=SAME_ORIGIN)).status_code, 404)
        mine = await (await sibling.get("/api/requests")).get_json()
        self.assertEqual(mine["requests"], [])
        self.assertIsNotNone(other)

        self.assertEqual((await self.kid_client.post(f"/api/requests/{item['id']}/cancel", headers=SAME_ORIGIN)).status_code, 200)
        self.assertEqual(store.get_request(item["id"])["status"], "cancelled")

        second = await self.create()
        admin = await self.sign_in("admin", self.app.test_client())
        rejected = await admin.post(f"/api/requests/{second['id']}/reject", json={"note": "not now"}, headers=SAME_ORIGIN)
        self.assertEqual(rejected.status_code, 200)
        self.assertEqual(store.get_request(second["id"])["decision_note"], "not now")

    async def test_duplicate_requests_return_the_existing_one(self):
        first = await self.create()
        again = await self.kid_client.post("/api/requests", json={"id": "201"}, headers=SAME_ORIGIN)
        self.assertEqual(again.status_code, 200)
        self.assertEqual((await again.get_json())["request"]["id"], first["id"])


class ProxyAuthTests(AppAuthTestCase):
    PROXY = {"scope_base": {"client": ("172.18.0.5", 40000)}}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.app.config.update({
            "AUTH_PROXY_ENABLED": True,
            "AUTH_PROXY_HEADER": "Remote-User",
            "AUTH_PROXY_TRUSTED_NETWORKS": "172.18.0.0/16",
        })

    async def test_trusted_proxy_header_signs_in_and_links_identity(self):
        self.add_user("kid")
        response = await self.client.get("/api/account/me", headers={"Remote-User": "Kid"}, **self.PROXY)
        body = await response.get_json()
        self.assertEqual(body["account"]["username"], "kid")
        self.assertEqual(body["account"]["auth_method"], "proxy")
        self.assertEqual(store.list_identities_for(store.get_user_by_username("kid")["id"])[0]["subject"], "Kid")

    async def test_header_from_untrusted_address_is_ignored(self):
        self.add_user("kid")
        self.app.config["AUTH_PROXY_TRUSTED_NETWORKS"] = "10.9.9.0/24"
        response = await self.client.get("/api/requests", headers={"Remote-User": "kid"}, **self.PROXY)
        self.assertEqual(response.status_code, 401)

    async def test_unknown_proxy_users_are_refused_or_created(self):
        refused = await self.client.get("/api/requests", headers={"Remote-User": "stranger"}, **self.PROXY)
        self.assertEqual(refused.status_code, 403)
        self.app.config["AUTH_PROXY_AUTO_CREATE"] = True
        self.app.config["AUTH_DEFAULT_DOWNLOAD_POLICY"] = "freeleech"
        created = await self.client.get("/api/requests", headers={"Remote-User": "stranger"}, **self.PROXY)
        self.assertEqual(created.status_code, 200)
        user = store.get_user_by_username("stranger")
        self.assertEqual((user["role"], user["download_policy"], user["has_password"]), ("user", "freeleech", False))


class AuthSettingsTests(AppAuthTestCase):
    auth_enabled = False

    async def test_everything_open_while_sign_in_is_off(self):
        self.assertEqual((await self.client.get("/api/users")).status_code, 200)
        me = await (await self.client.get("/api/account/me")).get_json()
        self.assertFalse(me["auth_enabled"])
        self.assertIn("admin", me["account"]["capabilities"])

    async def test_turning_sign_in_on_needs_and_signs_in_an_administrator(self):
        missing = await self.client.post("/api/auth/settings", json={"AUTH_ENABLED": True})
        self.assertEqual(missing.status_code, 400)
        wrong = await self.client.post("/api/auth/settings", json={
            "AUTH_ENABLED": True, "admin_username": "admin", "admin_password": "wrong password"})
        self.assertEqual(wrong.status_code, 403)
        ok = await self.client.post("/api/auth/settings", json={
            "AUTH_ENABLED": True, "admin_username": "owner", "admin_password": PASSWORD})
        self.assertEqual(ok.status_code, 200, await ok.get_data(as_text=True))
        self.assertTrue(self.app.config["AUTH_ENABLED"])
        self.assertTrue(self.app.config["AUTH_WEBHOOK_TOKEN"])
        me = await (await self.client.get("/api/account/me")).get_json()
        self.assertEqual(me["account"]["username"], "owner")
        self.assertEqual(store.get_user_by_username("owner")["role"], "admin")

    async def test_proxy_needs_trusted_addresses(self):
        response = await self.client.post("/api/auth/settings", json={"AUTH_PROXY_ENABLED": True,
                                                                      "AUTH_PROXY_TRUSTED_NETWORKS": ""})
        self.assertEqual(response.status_code, 400)
        bad = await self.client.post("/api/auth/settings", json={"AUTH_PROXY_TRUSTED_NETWORKS": "not-an-ip"})
        self.assertEqual(bad.status_code, 400)

    async def test_update_settings_form_cannot_change_sign_in(self):
        saved = []
        with patch.object(app_module, "save_config", saved.append), \
                patch.object(app_module, "load_new_app_config", AsyncMock()):
            await self.client.post("/update_settings", form={"AUTH_ENABLED": "true", "AUTH_WEBHOOK_TOKEN": "x"})
        self.assertFalse(saved[0]["AUTH_ENABLED"])
        self.assertEqual(saved[0]["AUTH_WEBHOOK_TOKEN"], "hook-token")


class DownloadLinkTests(AppAuthTestCase):
    def results(self):
        self.remember(tid="301", free=1)
        self.remember(tid="302", free=0)
        return [
            {"id": "301", "dl": "secret301", "download_link": f"{MAM}/tor/download.php/secret301?tid=301"},
            {"id": "302", "dl": "secret302", "download_link": f"{MAM}/tor/download.php/secret302?tid=302"},
        ]

    def check(self, policy, role="user"):
        user = self.add_user(f"u-{policy}-{role}", role=role, policy=policy)
        results = self.results()
        app_module.withhold_download_links(results, user)
        return {item["id"]: (item["can_download"], bool(item["download_link"]), "dl" in item) for item in results}

    async def test_links_only_reach_accounts_that_may_download(self):
        self.assertEqual(self.check("unrestricted"), {"301": (True, True, True), "302": (True, True, True)})
        self.assertEqual(self.check("freeleech"), {"301": (True, True, True), "302": (False, False, False)})
        self.assertEqual(self.check("approval"), {"301": (False, False, False), "302": (False, False, False)})
        results = self.results()
        app_module.withhold_download_links(results, core.guest_account())
        self.assertFalse(any(item["can_download"] or item["download_link"] or "dl" in item for item in results))
        results = self.results()
        app_module.withhold_download_links(results, self.admin)
        self.assertTrue(all(item["can_download"] and item["download_link"] for item in results))

    async def test_withheld_results_still_render_with_a_request_button(self):
        user = self.add_user("kid", policy="approval")
        results = [dict(mam_result(tid="303"), dl="secret303", my_snatched=0)]
        self.remember(tid="303")
        app_module.withhold_download_links(results, user)
        async with self.app.test_request_context("/mam/search"):
            from quart import g
            g._account_resolved, g.account, g.auth_method = True, user, "session"
            html = await app_module.render_template(
                "partials/results.html", results=results, categories={}, CLIENT_STATUS="CONNECTED",
                RESULTS_DISPLAY_FIELDS=[], DESTINATION_PATHS=[], TYPE_SPECIFIC_TORRENT_CATEGORIES=[],
            )
        self.assertNotIn("secret303", html)
        self.assertIn('data-requires-request="1"', html)


class HardcoverLinkTests(AppAuthTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.app.config.update({"HARDCOVER_ENRICHMENT_ENABLED": True, "HARDCOVER_API_TOKEN": "shared-token"})

    async def asyncTearDown(self):
        await app_module.close_personal_hardcover_clients()
        await super().asyncTearDown()

    def test_whose_library_each_account_sees(self):
        token = app_module.viewer_hardcover_token
        self.assertEqual(token(self.admin), ("shared-token", True))
        self.assertEqual(token(dict(core.IMPLICIT_ADMIN)), ("shared-token", True))
        member = self.add_user("kid")
        self.assertEqual(token(member), ("shared-token", False))
        store.set_hardcover_link(member["id"], "kid-token", "kidreads")
        self.assertEqual(token(store.get_user(member["id"])), ("kid-token", True))

    async def test_link_and_unlink(self):
        member = self.add_user("kid")
        client = await self.sign_in("kid")
        with patch.object(app_module, "verify_personal_hardcover_token", AsyncMock(return_value=(None, "bad token"))):
            bad = await client.post("/api/account/hardcover", json={"token": "nope"}, headers=SAME_ORIGIN)
        self.assertEqual(bad.status_code, 400)
        with patch.object(app_module, "verify_personal_hardcover_token", AsyncMock(return_value=("kidreads", ""))):
            ok = await client.post("/api/account/hardcover", json={"token": "Bearer kid-token"}, headers=SAME_ORIGIN)
        body = await ok.get_json()
        self.assertEqual((ok.status_code, body["linked"], body["username"]), (200, True, "kidreads"))
        self.assertEqual(store.get_user(member["id"])["hardcover_token"], "kid-token")
        self.assertNotIn("kid-token", await ok.get_data(as_text=True))
        users = await (await (await self.sign_in("admin", self.app.test_client())).get("/api/users")).get_data(as_text=True)
        self.assertNotIn("kid-token", users)
        gone = await client.delete("/api/account/hardcover", headers=SAME_ORIGIN)
        self.assertFalse((await gone.get_json())["linked"])
        self.assertIsNone(store.get_user(member["id"])["hardcover_token"])

    async def test_administrators_manage_other_users_links(self):
        member = self.add_user("kid")
        admin = await self.sign_in("admin")
        with patch.object(app_module, "verify_personal_hardcover_token", AsyncMock(return_value=(None, "expired"))):
            bad = await admin.post(f"/api/users/{member['id']}/hardcover", json={"token": "old"}, headers=SAME_ORIGIN)
        self.assertEqual(bad.status_code, 400)
        self.assertIsNone(store.get_user(member["id"])["hardcover_token"])
        with patch.object(app_module, "verify_personal_hardcover_token", AsyncMock(return_value=("kidreads", ""))):
            ok = await admin.post(f"/api/users/{member['id']}/hardcover", json={"token": "kid-token"}, headers=SAME_ORIGIN)
        self.assertEqual((ok.status_code, (await ok.get_json())["hardcover_username"]), (200, "kidreads"))
        self.assertEqual(store.get_user(member["id"])["hardcover_token"], "kid-token")

        listing = await admin.get("/api/users")
        row = next(u for u in (await listing.get_json())["users"] if u["username"] == "kid")
        self.assertEqual((row["hardcover_linked"], row["hardcover_username"]), (True, "kidreads"))
        self.assertNotIn("kid-token", await listing.get_data(as_text=True))

        gone = await admin.delete(f"/api/users/{member['id']}/hardcover", headers=SAME_ORIGIN)
        self.assertEqual(gone.status_code, 200)
        self.assertIsNone(store.get_user(member["id"])["hardcover_token"])
        missing = await admin.post("/api/users/9999/hardcover", json={"token": "x"}, headers=SAME_ORIGIN)
        self.assertEqual(missing.status_code, 404)

    async def test_users_cannot_change_someone_elses_link(self):
        other = self.add_user("sibling")
        self.add_user("kid")
        client = await self.sign_in("kid")
        for method in ("POST", "DELETE"):
            response = await client.open(f"/api/users/{other['id']}/hardcover", method=method,
                                         json={"token": "x"}, headers=SAME_ORIGIN)
            self.assertEqual(response.status_code, 403)

    async def test_unlinked_members_cannot_use_the_shared_library(self):
        self.add_user("kid")
        client = await self.sign_in("kid")
        read = await client.get("/hardcover/user-book/5")
        change = await client.post("/hardcover/user-book/status", json={"book_id": 5, "status_id": 1}, headers=SAME_ORIGIN)
        self.assertEqual((read.status_code, change.status_code), (403, 403))
        self.assertIn("Link your Hardcover account", (await change.get_json())["message"])

    async def test_enrichment_strips_borrowed_library_data_and_reaches_only_the_searcher(self):
        enrichment = {"hardcover": {"object_type": "book", "book_id": 7, "user_book": {"status_id": 3},
                                    "user_book_known": True, "user_actions_available": True}}

        class FakeRunner:
            def __init__(self, *args):
                pass

            async def run(self, results, publish, shared_cache=None):
                await publish(0, results[0], enrichment)

        rate = AsyncMock(return_value=0)
        fake_client = type("C", (), {"rate_controller": type("R", (), {"current_requests_per_minute": rate})()})()
        broadcast = AsyncMock()
        with patch.object(app_module, "HardcoverBatchRunner", FakeRunner), \
                patch.object(app_module, "hardcover_client_for_token", lambda token: fake_client), \
                patch.object(app_module, "broadcast_payload", broadcast):
            app_module.initialize_hardcover_enrichment_batch("s1", [{"id": "1"}], token="shared-token",
                                                             personal=False, owner_user_id=42)
            await app_module.run_hardcover_enrichment_batch("s1", [{"id": "1"}])
        sent = broadcast.await_args.args[0]["enrichment"]["hardcover"]
        self.assertIsNone(sent["user_book"])
        self.assertFalse(sent["user_actions_available"])
        self.assertEqual(broadcast.await_args.kwargs["user_ids"], {42})
        self.assertEqual(enrichment["hardcover"]["user_book"], {"status_id": 3})  # original untouched

        # Another account can't read that search's results.
        self.add_user("sibling")
        sibling = await self.sign_in("sibling")
        status = await (await sibling.get("/hardcover/enrichment/s1")).get_json()
        self.assertEqual(status["results"], [])
        app_module.hardcover_enrichment_batches.pop("s1", None)


class GuestAccessTests(AppAuthTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for limit in (core.guest_search_limit, core.guest_request_limit, core.guest_download_limit):
            limit.reset()
        self.app.config["AUTH_GUEST_ENABLED"] = True

    async def test_off_by_default(self):
        self.assertFalse(core.CONFIG_DEFAULTS["AUTH_GUEST_ENABLED"])
        self.app.config["AUTH_GUEST_ENABLED"] = False
        page = await self.client.get("/", headers={"Accept": "text/html"})
        self.assertEqual(page.status_code, 302)
        me = await (await self.client.get("/api/account/me")).get_json()
        self.assertIsNone(me["account"])

    async def test_only_with_sign_in_on(self):
        self.app.config["AUTH_ENABLED"] = False
        self.assertFalse(core.guest_access_enabled())

    async def test_guests_browse_without_signing_in(self):
        page = await self.client.get("/", headers={"Accept": "text/html"})
        self.assertEqual(page.status_code, 200)
        html = await page.get_data(as_text=True)
        self.assertIn('id="guest-sign-in"', html)
        self.assertNotIn("settingsOffcanvas\"", html.split("<body", 1)[1].split("guest-sign-in", 1)[0])
        self.assertNotIn("secret-mam-cookie", html)
        me = (await (await self.client.get("/api/account/me")).get_json())["account"]
        self.assertTrue(me["guest"])
        self.assertEqual(me["capabilities"], ["browse"])
        self.assertFalse(me["can_logout"])
        # Guests can still reach the sign-in page.
        self.assertEqual((await self.client.get("/login")).status_code, 200)

    async def test_guests_cannot_download_request_or_reach_accounts(self):
        self.remember(tid="101", free=1)
        checks = [
            ("POST", "/client/add", {"id": "101"}),
            ("POST", "/api/requests", {"id": "101"}),
            ("GET", "/api/requests", None),
            ("GET", "/api/users", None),
            ("GET", "/api/account/sign-in-methods", None),
            ("GET", "/api/account/hardcover", None),
            ("POST", "/api/account/password", {"password": "new-password-1"}),
            ("GET", "/client/status", None),
        ]
        for method, path, body in checks:
            with self.subTest(path=path):
                response = await self.client.open(path, method=method, json=body, headers=SAME_ORIGIN)
                # 403 rather than 401, so background calls don't bounce guests to the sign-in page.
                self.assertEqual(response.status_code, 403)
        self.add_mock.assert_not_awaited()
        self.assertEqual(store.list_requests(), [])

    async def test_admin_can_let_guests_see_download_status(self):
        self.assertEqual((await self.client.get("/client/status")).status_code, 403)
        self.app.config["AUTH_GUEST_SHOW_STATUS"] = True
        self.assertNotEqual((await self.client.get("/client/status")).status_code, 403)

    async def test_guest_display_choices_never_change_the_shared_default(self):
        before = self.app.config.get("RESULTS_SORT_MODE")
        choice = next(mode for mode in app_module.RESULTS_SORT_MODES if mode != before)
        response = await self.client.post("/update_results_sort_mode", json={"sort_mode": choice}, headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.app.config.get("RESULTS_SORT_MODE"), before)

    async def test_guest_searches_share_an_hourly_limit(self):
        self.app.config["AUTH_GUEST_SEARCHES_PER_HOUR"] = 2
        self.assertEqual(core.guest_search_limit.take(2), 0)
        self.assertEqual(core.guest_search_limit.take(2), 0)
        with patch.object(app_module, "login_mam", AsyncMock(return_value=True)):
            response = await self.client.get("/mam/search?query=dune")
        self.assertIn("Guests have used this hour", await response.get_data(as_text=True))
        self.assertEqual(core.guest_search_limit.take(0), 0)  # 0 = no limit

    async def test_no_autosuggest_for_guests(self):
        with patch.object(app_module, "ensure_mam_session_cookie", AsyncMock(return_value=True)) as cookie:
            response = await self.client.get("/mam/autosuggest?q=dune")
        self.assertEqual(await response.get_json(), [])
        cookie.assert_not_awaited()

    async def test_settings_enable_guest_access_only_with_sign_in(self):
        self.app.config["AUTH_GUEST_ENABLED"] = False
        client = await self.sign_in("admin")
        bad = await client.post("/api/auth/settings", json={"AUTH_GUEST_SEARCHES_PER_HOUR": -1}, headers=SAME_ORIGIN)
        self.assertEqual(bad.status_code, 400)
        saved = {}

        async def save(changes):
            saved.update(changes)
            self.app.config.update(changes)

        with patch.object(app_module.account_routes, "_save_settings", save):
            refused = await client.post("/api/auth/settings",
                                        json={"AUTH_GUEST_ENABLED": True, "AUTH_ENABLED": False}, headers=SAME_ORIGIN)
            self.assertEqual(refused.status_code, 400)
            ok = await client.post("/api/auth/settings", json={
                "AUTH_GUEST_ENABLED": True, "AUTH_GUEST_SEARCHES_PER_HOUR": "12", "AUTH_GUEST_SHOW_STATUS": True,
            }, headers=SAME_ORIGIN)
        self.assertEqual(ok.status_code, 200)
        settings = (await ok.get_json())["settings"]
        self.assertTrue(settings["AUTH_GUEST_ENABLED"])
        self.assertEqual(settings["AUTH_GUEST_SEARCHES_PER_HOUR"], 12)
        self.assertTrue(saved["AUTH_GUEST_SHOW_STATUS"])

    async def test_guest_requests_and_downloads_are_off_by_default(self):
        self.assertFalse(core.CONFIG_DEFAULTS["AUTH_GUEST_ALLOW_REQUESTS"])
        self.assertEqual(core.CONFIG_DEFAULTS["AUTH_GUEST_DOWNLOAD_POLICY"], "")

    async def test_admin_can_let_guests_request_books(self):
        self.app.config["AUTH_GUEST_ALLOW_REQUESTS"] = True
        self.remember(tid="101")
        me = (await (await self.client.get("/api/account/me")).get_json())["account"]
        self.assertEqual(sorted(me["capabilities"]), ["browse", "request"])
        # Not freeleech and no downloads: /client/add offers a request instead.
        offer = await self.client.post("/client/add", json={"id": "101"}, headers=SAME_ORIGIN)
        self.assertEqual(offer.status_code, 403)
        self.assertEqual((await offer.get_json())["status"], "request_required")
        self.assertTrue((await offer.get_json())["can_request"])

        sent = await self.client.post("/api/requests", json={"id": "101", "note": "From Sam"}, headers=SAME_ORIGIN)
        self.assertEqual(sent.status_code, 201, await sent.get_data(as_text=True))
        [item] = store.list_requests()
        self.assertIsNone(item["user_id"])
        self.assertEqual((item["username"], item["note"]), ("guest", "From Sam"))
        # Guests share one identity, so another guest asking for the same book adds nothing.
        again = await self.client.post("/api/requests", json={"id": "101"}, headers=SAME_ORIGIN)
        self.assertEqual(again.status_code, 200)
        self.assertIn("Someone already requested", (await again.get_json())["message"])
        self.assertEqual(len(store.list_requests()), 1)

        # They still can't list, cancel or report problems.
        self.assertEqual((await self.client.get("/api/requests")).status_code, 403)
        cancel = await self.client.post(f"/api/requests/{item['id']}/cancel", headers=SAME_ORIGIN)
        self.assertEqual(cancel.status_code, 404)
        problem = await self.client.post("/api/requests", json={"id": "101", "kind": "problem", "note": "Bad"},
                                         headers=SAME_ORIGIN)
        self.assertEqual(problem.status_code, 403)
        self.add_mock.assert_not_awaited()

        admin = await self.sign_in("admin", self.app.test_client())
        listed = (await (await admin.get("/api/requests?status=pending")).get_json())["requests"]
        self.assertEqual([(r["username"], r["mine"]) for r in listed], [("guest", False)])

    async def test_guest_requests_share_an_hourly_limit(self):
        self.app.config.update(AUTH_GUEST_ALLOW_REQUESTS=True, AUTH_GUEST_REQUESTS_PER_HOUR=1)
        self.remember(tid="101")
        self.remember(tid="102")
        first = await self.client.post("/api/requests", json={"id": "101"}, headers=SAME_ORIGIN)
        self.assertEqual(first.status_code, 201)
        second = await self.client.post("/api/requests", json={"id": "102"}, headers=SAME_ORIGIN)
        self.assertEqual(second.status_code, 429)
        self.assertIn("this hour's requests", (await second.get_json())["error"])

    async def test_admin_can_let_guests_download_freeleech_books(self):
        self.app.config["AUTH_GUEST_DOWNLOAD_POLICY"] = "freeleech"
        self.remember(tid="101", free=1)
        self.remember(tid="102", free=0)
        me = (await (await self.client.get("/api/account/me")).get_json())["account"]
        self.assertEqual(sorted(me["capabilities"]), ["browse", "download"])
        async with self.app.app_context():
            guest = core.guest_account()
        self.assertTrue(app_module.viewer_can_download_directly(guest, "101"))
        self.assertFalse(app_module.viewer_can_download_directly(guest, "102"))

        ok = await self.client.post("/client/add", json={"id": "101", "use_personal_freeleech": True},
                                    headers=SAME_ORIGIN)
        self.assertEqual(ok.status_code, 200, await ok.get_data(as_text=True))
        payload = self.add_mock.await_args.args[0]
        self.assertEqual((payload["id"], payload["added_by"]), ("101", "guest"))
        self.assertFalse(payload["use_personal_freeleech"])

        refused = await self.client.post("/client/add", json={"id": "102"}, headers=SAME_ORIGIN)
        self.assertEqual(refused.status_code, 403)
        body = await refused.get_json()
        self.assertFalse(body["can_request"])
        self.assertIn("only download freeleech", body["message"])
        self.assertEqual(self.add_mock.await_count, 1)
        # Downloading doesn't let them request.
        self.assertEqual((await self.client.post("/api/requests", json={"id": "102"}, headers=SAME_ORIGIN)).status_code, 403)

    async def test_guests_never_spend_wedges(self):
        self.app.config["AUTH_GUEST_DOWNLOAD_POLICY"] = "unrestricted"
        self.remember(tid="102", free=0)
        ok = await self.client.post("/client/add", json={"id": "102", "use_personal_freeleech": True},
                                    headers=SAME_ORIGIN)
        self.assertEqual(ok.status_code, 200)
        self.assertFalse(self.add_mock.await_args.args[0]["use_personal_freeleech"])
        self.assertFalse(self.add_mock.await_args.kwargs["allow_auto_personal_freeleech"])

    async def test_guest_downloads_share_an_hourly_limit(self):
        self.app.config.update(AUTH_GUEST_DOWNLOAD_POLICY="freeleech", AUTH_GUEST_DOWNLOADS_PER_HOUR=1)
        self.remember(tid="101", free=1)
        self.remember(tid="103", free=1)
        self.assertEqual((await self.client.post("/client/add", json={"id": "101"}, headers=SAME_ORIGIN)).status_code, 200)
        limited = await self.client.post("/client/add", json={"id": "103"}, headers=SAME_ORIGIN)
        self.assertEqual(limited.status_code, 429)
        self.assertIn("this hour's downloads", (await limited.get_json())["error"])
        self.assertEqual(self.add_mock.await_count, 1)

    async def test_settings_for_guest_requests_and_downloads(self):
        client = await self.sign_in("admin")
        for bad in ({"AUTH_GUEST_DOWNLOAD_POLICY": "approval"}, {"AUTH_GUEST_REQUESTS_PER_HOUR": 5000},
                    {"AUTH_GUEST_DOWNLOADS_PER_HOUR": "lots"}):
            with self.subTest(bad=bad):
                response = await client.post("/api/auth/settings", json=bad, headers=SAME_ORIGIN)
                self.assertEqual(response.status_code, 400)
        saved = {}

        async def save(changes):
            saved.update(changes)
            self.app.config.update(changes)

        with patch.object(app_module.account_routes, "_save_settings", save):
            ok = await client.post("/api/auth/settings", json={
                "AUTH_GUEST_ALLOW_REQUESTS": True, "AUTH_GUEST_REQUESTS_PER_HOUR": "3",
                "AUTH_GUEST_DOWNLOAD_POLICY": "freeleech", "AUTH_GUEST_DOWNLOADS_PER_HOUR": 0,
            }, headers=SAME_ORIGIN)
        self.assertEqual(ok.status_code, 200)
        settings = (await ok.get_json())["settings"]
        self.assertTrue(settings["AUTH_GUEST_ALLOW_REQUESTS"])
        self.assertEqual(settings["AUTH_GUEST_REQUESTS_PER_HOUR"], 3)
        self.assertEqual(settings["AUTH_GUEST_DOWNLOAD_POLICY"], "freeleech")
        self.assertEqual(saved["AUTH_GUEST_DOWNLOADS_PER_HOUR"], 0)

    async def test_guests_cannot_link_sign_in_providers(self):
        self.app.config["AUTH_OAUTH_PROVIDERS"] = [{
            "id": "family", "preset": "oidc", "name": "Family", "client_id": "x", "client_secret": "y",
            "issuer": "https://id.example", "enabled": True,
        }]
        response = await self.client.get("/auth/oauth/family/start?intent=link")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])


class WishSnapshotTests(AppAuthTestCase):
    async def test_a_book_free_for_vips_is_saved_as_free_while_vip(self):
        vip_only = dict(mam_result(tid="404"), free=0, fl_vip=1)
        with patch.object(app_module, "watch_mam_search", AsyncMock(return_value=[vip_only])), \
                patch.object(app_module, "mam_vip_active", AsyncMock(return_value=True)):
            items = await app_module.wish_search({"tor[text]": "x"})
        torrent = wishes._hooks["snapshot"](items[0])
        self.assertTrue(torrent["is_free"])
        self.assertTrue(torrent["vip_freeleech"])
        # Not VIP: the same book costs ratio.
        app_module.trusted_search_results.clear()
        with patch.object(app_module, "watch_mam_search", AsyncMock(return_value=[vip_only])), \
                patch.object(app_module, "mam_vip_active", AsyncMock(return_value=False)):
            items = await app_module.wish_search({"tor[text]": "x"})
        self.assertFalse(wishes._hooks["snapshot"](items[0])["is_free"])


class EventViewerRecheckTests(AppAuthTestCase):
    async def test_a_demoted_or_disabled_viewer_loses_what_they_may_see(self):
        boss = self.add_user("boss", role="admin", policy="unrestricted")
        viewer = {"auth_method": "session", "admin": True, "status": True,
                  "session_token": store.create_session(boss["id"], lifetime=timedelta(days=1))}
        self.assertTrue(app_module.refresh_sse_viewer(viewer))
        self.assertTrue(viewer["admin"])
        store.update_user(boss["id"], {"role": "user"})
        self.assertTrue(app_module.refresh_sse_viewer(viewer))
        self.assertFalse(viewer["admin"])  # no more admin-only events
        store.update_user(boss["id"], {"enabled": False})
        self.assertFalse(app_module.refresh_sse_viewer(viewer))  # the stream ends


class EventAudienceTests(unittest.IsolatedAsyncioTestCase):
    async def test_guests_only_get_events_they_may_see(self):
        plain, status = asyncio.Queue(), asyncio.Queue()
        viewers = {plain: {"user_id": None, "admin": False, "guest": True, "status": False},
                   status: {"user_id": None, "admin": False, "guest": True, "status": True}}
        with patch.object(app_module, "connected_websockets", set(viewers)), \
                patch.object(app_module, "sse_viewers", viewers):
            await app_module.broadcast_toast("Successfully auto-organized 'Secret Book'")
            await app_module.broadcast_payload({"event": "torrent-progress", "torrents": {}})
            await app_module.broadcast_payload({"event": "hardcover-enrichment", "search_id": "s"})
            await app_module.broadcast_payload({"event": "hardcover-enrichment"}, user_ids={5})
            await app_module.broadcast_payload({"event": "book-request"}, admins=True)
        self.assertEqual([__import__("json").loads(plain.get_nowait())["event"] for _ in range(plain.qsize())],
                         ["hardcover-enrichment"])
        self.assertEqual(status.qsize(), 2)

    async def test_organize_messages_go_to_administrators_and_the_books_owner(self):
        admin_q, owner_q, other_q = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
        viewers = {admin_q: {"user_id": 1, "admin": True}, owner_q: {"user_id": 2, "admin": False},
                   other_q: {"user_id": 3, "admin": False}}
        with patch.object(app_module, "connected_websockets", set(viewers)), \
                patch.object(app_module, "sse_viewers", viewers), \
                patch.object(app_module, "download_owner", return_value={"id": 2, "username": "kid"}):
            # Problems name server folders: administrators only, the owner included.
            await app_module.organize_toast({"added_by": "kid"}, "stopped: files already in /mnt/media/x", "warning")
            self.assertEqual((admin_q.qsize(), owner_q.qsize(), other_q.qsize()), (1, 0, 0))
            # It worked: administrators and whoever the book was for, nobody else.
            await app_module.organize_toast({"added_by": "kid"}, "Successfully auto-organized 'X'", "success",
                                            tell_owner=True)
            self.assertEqual((admin_q.qsize(), owner_q.qsize(), other_q.qsize()), (2, 1, 0))

    async def test_events_reach_only_their_audience(self):
        admin_q, user_q, other_q = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
        viewers = {admin_q: {"user_id": 1, "admin": True}, user_q: {"user_id": 2, "admin": False},
                   other_q: {"user_id": 3, "admin": False}}
        with patch.object(app_module, "connected_websockets", set(viewers)), \
                patch.object(app_module, "sse_viewers", viewers):
            await app_module.broadcast_payload({"event": "torrent-progress"})
            await app_module.broadcast_payload({"event": "mam-stats", "data": {}})
            await app_module.broadcast_payload({"event": "toast"}, user_ids={2})
            await app_module.broadcast_toast("admins only", admins=True)
        self.assertEqual(admin_q.qsize(), 3)
        self.assertEqual(user_q.qsize(), 2)
        self.assertEqual(other_q.qsize(), 1)


class OutboundRequestTests(unittest.TestCase):
    def test_mam_cookies_only_go_to_mam(self):
        with patch.dict(app_module.app.config, {"MAM_API_URL": "https://www.myanonamouse.net"}):
            self.assertTrue(app_module.is_mam_host("https://cdn.myanonamouse.net/t/p/1.webp"))
            self.assertFalse(app_module.is_mam_host("https://myanonamouse.net.evil.example/x"))
            self.assertFalse(app_module.is_mam_host("https://assets.hardcover.app/x.jpg"))

    def test_members_cannot_proxy_lan_addresses(self):
        allowed = app_module.thumbnail_url_allowed_for_member
        self.assertTrue(allowed("https://assets.hardcover.app/x.jpg"))
        for url in ("http://192.168.1.1/admin", "http://localhost:8080/", "http://router/", "file:///etc/passwd",
                    "http://[::1]/", "http://nas.local/x"):
            with self.subTest(url=url):
                self.assertFalse(allowed(url))


if __name__ == "__main__":
    unittest.main()
