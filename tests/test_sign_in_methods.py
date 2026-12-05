"""Passkeys, OAuth / OpenID Connect sign-in and one-time sign-in links.

Passkeys are exercised with a small software authenticator (real P-256
signatures and CBOR, verified by py_webauthn). OAuth runs against a fake
identity provider behind an httpx mock transport, with real signed ID tokens.
"""
import base64
import hashlib
import json
import os
import struct
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import cbor2
import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from joserfc import jwt
from joserfc.jwk import ECKey, RSAKey

import app as app_module
from accounts import core, oauth, passkeys, store

try:
    from test_accounts import PASSWORD, SAME_ORIGIN, AppAuthTestCase
except ImportError:  # run as tests.test_sign_in_methods
    from tests.test_accounts import PASSWORD, SAME_ORIGIN, AppAuthTestCase

ORIGIN = "http://localhost"
RP_ID = "localhost"


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def unb64u(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class SoftAuthenticator:
    """Just enough of a platform authenticator: one P-256 key, attestation "none"."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = os.urandom(16)
        self.counter = 0
        self.user_handle = b""

    def _auth_data(self, *, attested: bool) -> bytes:
        flags = 0x01 | 0x04 | (0x40 if attested else 0)  # user present, user verified, attested data
        data = hashlib.sha256(RP_ID.encode()).digest() + bytes([flags]) + struct.pack(">I", self.counter)
        if attested:
            numbers = self.key.public_key().public_numbers()
            cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")})
            data += b"\0" * 16 + struct.pack(">H", len(self.credential_id)) + self.credential_id + cose
        return data

    def create(self, options: dict, origin: str = ORIGIN) -> dict:
        self.user_handle = unb64u(options["user"]["id"])
        client_data = json.dumps({"type": "webauthn.create", "challenge": options["challenge"], "origin": origin}).encode()
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": self._auth_data(attested=True)})
        return {
            "id": b64u(self.credential_id), "rawId": b64u(self.credential_id), "type": "public-key",
            "response": {"clientDataJSON": b64u(client_data), "attestationObject": b64u(attestation),
                         "transports": ["internal"]},
            "clientExtensionResults": {}, "authenticatorAttachment": "platform",
        }

    def get(self, options: dict, origin: str = ORIGIN, *, user_handle: bytes | None = None) -> dict:
        self.counter += 1
        client_data = json.dumps({"type": "webauthn.get", "challenge": options["challenge"], "origin": origin}).encode()
        auth_data = self._auth_data(attested=False)
        signature = self.key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        return {
            "id": b64u(self.credential_id), "rawId": b64u(self.credential_id), "type": "public-key",
            "response": {"clientDataJSON": b64u(client_data), "authenticatorData": b64u(auth_data),
                         "signature": b64u(signature), "userHandle": b64u(user_handle or self.user_handle)},
            "clientExtensionResults": {}, "authenticatorAttachment": "platform",
        }


class PasskeyTests(AppAuthTestCase):
    async def register(self, client, device, name="Laptop"):
        options = await (await client.post("/api/account/passkeys/register/options", headers=SAME_ORIGIN)).get_json()
        self.assertEqual(options["options"]["rp"]["id"], RP_ID)
        self.assertEqual(options["options"]["authenticatorSelection"]["residentKey"], "required")
        response = await client.post("/api/account/passkeys/register/verify", headers=SAME_ORIGIN, json={
            "ceremony": options["ceremony"], "credential": device.create(options["options"]), "name": name})
        return response

    async def sign_in_with(self, device, **kwargs):
        client = self.app.test_client()
        options = await (await client.post("/passkey/login/options", headers=SAME_ORIGIN)).get_json()
        self.assertEqual(options["options"].get("allowCredentials", []), [])  # usernameless
        response = await client.post("/passkey/login/verify", headers=SAME_ORIGIN, json={
            "ceremony": options["ceremony"], "credential": device.get(options["options"], **kwargs), "next": "/x"})
        return client, response

    async def test_register_then_sign_in_without_a_username(self):
        kid = self.add_user("kid")
        device = SoftAuthenticator()
        registered = await self.register(await self.sign_in("kid"), device)
        self.assertEqual(registered.status_code, 200, await registered.get_data(as_text=True))
        self.assertEqual(store.list_passkeys(kid["id"])[0]["name"], "Laptop")

        client, response = await self.sign_in_with(device)
        self.assertEqual(response.status_code, 200, await response.get_data(as_text=True))
        self.assertEqual((await response.get_json())["next"], "/x")
        me = await (await client.get("/api/account/me")).get_json()
        self.assertEqual(me["account"]["username"], "kid")
        self.assertEqual(store.list_passkeys(kid["id"])[0]["sign_count"], 1)

    async def test_rejects_unknown_replayed_or_mismatched_passkeys(self):
        self.add_user("kid")
        device = SoftAuthenticator()
        await self.register(await self.sign_in("kid"), device)

        stranger = SoftAuthenticator()
        stranger.user_handle = device.user_handle
        self.assertEqual((await self.sign_in_with(stranger))[1].status_code, 401)

        other = self.add_user("sibling")
        _, wrong_owner = await self.sign_in_with(device, user_handle=store.webauthn_handle(other["id"]))
        self.assertEqual(wrong_owner.status_code, 401)

        # A ceremony is single-use.
        client = self.app.test_client()
        options = await (await client.post("/passkey/login/options", headers=SAME_ORIGIN)).get_json()
        body = {"ceremony": options["ceremony"], "credential": device.get(options["options"])}
        self.assertEqual((await client.post("/passkey/login/verify", json=body, headers=SAME_ORIGIN)).status_code, 200)
        self.assertEqual((await client.post("/passkey/login/verify", json=body, headers=SAME_ORIGIN)).status_code, 401)

        # A response made for another site fails.
        _, phished = await self.sign_in_with(device, origin="https://evil.example")
        self.assertEqual(phished.status_code, 401)

    async def test_bad_passkeys_from_one_address_dont_lock_out_everyone(self):
        self.add_user("kid")
        device = SoftAuthenticator()
        await self.register(await self.sign_in("kid"), device)

        attacker = self.app.test_client()
        stranger = SoftAuthenticator()
        attacker_address = {"client": ("203.0.113.9", 4000)}
        for _ in range(core.login_throttle.max_per_user + 2):
            options = await (await attacker.post("/passkey/login/options", headers=SAME_ORIGIN)).get_json()
            await attacker.post("/passkey/login/verify", headers=SAME_ORIGIN, scope_base=attacker_address, json={
                "ceremony": options["ceremony"], "credential": stranger.get(options["options"])})
        # Everyone else still signs in with their passkey.
        _, response = await self.sign_in_with(device)
        self.assertEqual(response.status_code, 200, await response.get_data(as_text=True))
        # The guessing address is still slowed down once it reaches the per-address limit.
        for _ in range(core.login_throttle.max_per_ip):
            options = await (await attacker.post("/passkey/login/options", headers=SAME_ORIGIN)).get_json()
            last = await attacker.post("/passkey/login/verify", headers=SAME_ORIGIN, scope_base=attacker_address, json={
                "ceremony": options["ceremony"], "credential": stranger.get(options["options"])})
        self.assertEqual(last.status_code, 429)

    async def test_cannot_remove_the_last_way_to_sign_in(self):
        user = store.create_user("passkeyonly", role="user")
        token = store.create_signin_link(user["id"], lifetime=app_module.timedelta(hours=1))
        client = self.app.test_client()
        self.assertEqual((await client.get(f"/login/link/{token}")).status_code, 302)
        device = SoftAuthenticator()
        await self.register(client, device)
        passkey_id = store.list_passkeys(user["id"])[0]["credential_id"]
        refused = await client.delete(f"/api/account/passkeys/{passkey_id}", headers=SAME_ORIGIN)
        self.assertEqual(refused.status_code, 409)
        await client.post("/api/account/password", json={"new_password": "brand new pass"}, headers=SAME_ORIGIN)
        allowed = await client.delete(f"/api/account/passkeys/{passkey_id}", headers=SAME_ORIGIN)
        self.assertEqual(allowed.status_code, 200)

    async def test_passkeys_can_be_turned_off(self):
        self.app.config["AUTH_PASSKEYS_ENABLED"] = False
        response = await self.app.test_client().post("/passkey/login/options", headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 404)
        page = await (await self.app.test_client().get("/login")).get_data(as_text=True)
        self.assertNotIn("passkey-signin", page)


class SignInLinkTests(AppAuthTestCase):
    async def test_admin_link_signs_in_once(self):
        kid = self.add_user("kid")
        admin = await self.sign_in("admin")
        created = await (await admin.post(f"/api/users/{kid['id']}/signin-link", headers=SAME_ORIGIN)).get_json()
        path = urlparse(created["url"]).path
        client = self.app.test_client()
        first = await client.get(path)
        self.assertEqual(first.status_code, 302)
        me = await (await client.get("/api/account/me")).get_json()
        self.assertEqual(me["account"]["username"], "kid")
        self.assertEqual((await self.app.test_client().get(path)).status_code, 400)

    async def test_users_cannot_make_links(self):
        kid = self.add_user("kid")
        client = await self.sign_in("kid")
        self.assertEqual((await client.post(f"/api/users/{kid['id']}/signin-link", headers=SAME_ORIGIN)).status_code, 403)


class FakeIdentityProvider:
    """An OpenID Connect provider (or, with ``oauth2=True``, a GitHub-like OAuth 2 one)."""

    ISSUER = "https://idp.example"

    def __init__(self):
        self.key = RSAKey.generate_key(2048, parameters={"kid": "k1"})
        self.codes: dict[str, dict] = {}
        self.claims: dict = {"sub": "idp-123", "email": "kid@example.com", "email_verified": True, "name": "Kid Reader"}
        self.audience: str | None = None
        self.token_requests: list[dict] = []
        self.github_user = {"id": 99, "login": "octokid", "name": "Octo Kid", "email": None}
        self.github_emails = [{"email": "octo@example.com", "primary": True, "verified": True}]

    def authorize(self, authorize_url: str) -> dict:
        """What the provider's sign-in page would do: issue a code for this request."""
        query = {k: v[0] for k, v in parse_qs(urlparse(authorize_url).query).items()}
        code = os.urandom(8).hex()
        self.codes[code] = query
        return {"code": code, "state": query["state"]}

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"{self.ISSUER}/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": self.ISSUER, "authorization_endpoint": f"{self.ISSUER}/authorize",
                "token_endpoint": f"{self.ISSUER}/token", "jwks_uri": f"{self.ISSUER}/jwks",
                "userinfo_endpoint": f"{self.ISSUER}/userinfo", "id_token_signing_alg_values_supported": ["RS256"],
            })
        if url == f"{self.ISSUER}/jwks":
            return httpx.Response(200, json={"keys": [self.key.as_dict(private=False)]})
        if url in (f"{self.ISSUER}/token", "https://github.com/login/oauth/access_token"):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_requests.append(form)
            grant = self.codes.pop(form.get("code"), None)
            if grant is None:
                return httpx.Response(400, json={"error": "invalid_grant"})
            if "code_challenge" in grant and hashlib.sha256(form.get("code_verifier", "").encode()).digest() != unb64u(grant["code_challenge"]):
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "PKCE mismatch"})
            now = int(time.time())
            claims = {"iss": self.ISSUER, "aud": self.audience or grant["client_id"], "iat": now, "exp": now + 300,
                      "nonce": grant.get("nonce"), **self.claims}
            id_token = jwt.encode({"alg": "RS256", "kid": "k1"}, claims, self.key)
            return httpx.Response(200, json={"access_token": "at", "token_type": "Bearer", "id_token": id_token})
        if url == "https://api.github.com/user":
            return httpx.Response(200, json=self.github_user)
        if url == "https://api.github.com/user/emails":
            return httpx.Response(200, json=self.github_emails)
        return httpx.Response(404, json={"error": "not found"})


class OAuthTests(AppAuthTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.idp = FakeIdentityProvider()
        oauth._metadata_cache.clear()
        oauth._jwks_cache.clear()
        self.transport = patch.object(oauth, "HTTP_TRANSPORT", httpx.MockTransport(self.idp.handler))
        self.transport.start()
        self.admin_client = await self.sign_in("admin", self.app.test_client())

    async def asyncTearDown(self):
        self.transport.stop()
        await super().asyncTearDown()

    async def add_provider(self, **fields):
        body = {"preset": "oidc", "id": "idp", "name": "Example ID", "issuer": FakeIdentityProvider.ISSUER,
                "client_id": "mousesearch", "client_secret": "s3cret", **fields}
        response = await self.admin_client.post("/api/auth/oauth/providers", json=body, headers=SAME_ORIGIN)
        self.assertEqual(response.status_code, 200, await response.get_data(as_text=True))
        return await response.get_json()

    async def run_flow(self, client, provider="idp", *, intent="login", post=False, finish_client=None):
        start = await client.get(f"/auth/oauth/{provider}/start?intent={intent}&next=/after")
        self.assertEqual(start.status_code, 302, await start.get_data(as_text=True))
        grant = self.idp.authorize(start.headers["Location"])
        if post:
            callback = await client.post(f"/auth/oauth/{provider}/callback", form=grant,
                                         headers={"Origin": "https://appleid.apple.com"})
        else:
            callback = await client.get(f"/auth/oauth/{provider}/callback?code={grant['code']}&state={grant['state']}")
        self.assertEqual(callback.status_code, 303, await callback.get_data(as_text=True))
        return await (finish_client or client).get(callback.headers["Location"])

    async def test_admin_api_never_returns_secrets(self):
        await self.add_provider()
        listing = await (await self.admin_client.get("/api/auth/oauth/providers")).get_data(as_text=True)
        settings = await (await self.admin_client.get("/api/auth/settings")).get_data(as_text=True)
        self.assertNotIn("s3cret", listing + settings)
        provider = json.loads(listing)["providers"][0]
        self.assertTrue(provider["client_secret_set"])
        self.assertEqual(provider["redirect_uri"], "http://localhost/auth/oauth/idp/callback")
        # Saving without a secret keeps the old one.
        await self.add_provider(original_id="idp", client_secret="", name="Renamed")
        async with self.app.app_context():
            self.assertEqual(oauth.get_provider("idp")["client_secret"], "s3cret")
        self.add_user("kid")
        kid_client = await self.sign_in("kid", self.app.test_client())
        self.assertEqual((await kid_client.get("/api/auth/oauth/providers")).status_code, 403)

    async def test_unlinked_accounts_are_refused_then_linking_lets_them_sign_in(self):
        await self.add_provider()
        refused = await self.run_flow(self.app.test_client())
        self.assertEqual(refused.status_code, 403)
        self.assertIn("linked to a MouseSearch account", await refused.get_data(as_text=True))

        kid = self.add_user("kid")
        kid_client = await self.sign_in("kid", self.app.test_client())
        linked = await self.run_flow(kid_client, intent="link")
        self.assertEqual((linked.status_code, linked.headers["Location"]), (302, "/?notice=oauth-linked"))
        identity = store.list_identities_for(kid["id"])[0]
        self.assertEqual((identity["provider"], identity["label"]), ("oauth:idp", "kid@example.com"))
        self.assertEqual(self.idp.token_requests[-1]["client_secret"], "s3cret")

        fresh = self.app.test_client()
        signed_in = await self.run_flow(fresh)
        self.assertEqual((signed_in.status_code, signed_in.headers["Location"]), (302, "/after"))
        me = await (await fresh.get("/api/account/me")).get_json()
        self.assertEqual(me["account"]["username"], "kid")

    async def test_an_identity_can_only_belong_to_one_account(self):
        await self.add_provider()
        kid = self.add_user("kid")
        store.link_identity(kid["id"], "oauth:idp", "idp-123")
        self.add_user("sibling")
        sibling = await self.sign_in("sibling", self.app.test_client())
        taken = await self.run_flow(sibling, intent="link")
        self.assertEqual(taken.headers["Location"], "/?notice=oauth-taken")

    async def test_auto_create_only_for_allowlisted_verified_emails(self):
        await self.add_provider(auto_create=True, allowed_emails="@family.example, kid@example.com")
        self.app.config["AUTH_DEFAULT_DOWNLOAD_POLICY"] = "freeleech"
        created = await self.run_flow(self.app.test_client())
        self.assertEqual(created.status_code, 302)
        user = store.get_user_by_username("kid")
        self.assertEqual((user["role"], user["download_policy"], user["display_name"]), ("user", "freeleech", "Kid Reader"))

        self.idp.claims.update(sub="idp-456", email="stranger@else.example")
        self.assertEqual((await self.run_flow(self.app.test_client())).status_code, 403)
        self.idp.claims.update(sub="idp-789", email="mum@family.example", email_verified=False)
        self.assertEqual((await self.run_flow(self.app.test_client())).status_code, 403)
        self.assertIsNone(store.get_user_by_username("mum"))

    async def test_invitations_work_with_a_provider(self):
        await self.add_provider()  # no automatic accounts
        created = await (await self.admin_client.post("/api/invites", headers=SAME_ORIGIN,
                                                      json={"download_policy": "freeleech"})).get_json()
        token = created["url"].rsplit("/", 1)[1]
        page = await self.app.test_client().get(f"/invite/{token}")
        self.assertIn(f"/auth/oauth/idp/start?invite={token}", await page.get_data(as_text=True))

        client = self.app.test_client()
        start = await client.get(f"/auth/oauth/idp/start?invite={token}")
        grant = self.idp.authorize(start.headers["Location"])
        callback = await client.get(f"/auth/oauth/idp/callback?code={grant['code']}&state={grant['state']}")
        joined = await client.get(callback.headers["Location"])
        self.assertEqual((joined.status_code, joined.headers["Location"]), (302, "/?notice=joined"))
        user = store.get_user_by_username("kid")
        self.assertEqual((user["role"], user["download_policy"], user["display_name"]), ("user", "freeleech", "Kid Reader"))
        self.assertEqual(store.list_identities_for(user["id"])[0]["provider"], "oauth:idp")
        # It was for one person.
        self.assertEqual((await self.app.test_client().get(f"/auth/oauth/idp/start?invite={token}")).status_code, 410)
        # They sign in with it from now on, without an invitation.
        fresh = self.app.test_client()
        signed_in = await self.run_flow(fresh)
        self.assertEqual(signed_in.headers["Location"], "/after")

    async def test_tokens_for_someone_else_are_rejected(self):
        await self.add_provider(auto_create=True, allowed_emails="*")
        self.idp.audience = "another-app"
        client = self.app.test_client()
        grant = self.idp.authorize((await client.get("/auth/oauth/idp/start")).headers["Location"])
        response = await client.get(f"/auth/oauth/idp/callback?code={grant['code']}&state={grant['state']}")
        self.assertEqual(response.status_code, 502)
        self.assertIn("rejected", await response.get_data(as_text=True))

        self.idp.audience = None
        start = await self.app.test_client().get("/auth/oauth/idp/start")
        grant = self.idp.authorize(start.headers["Location"])
        self.idp.codes[grant["code"]]["nonce"] = "not-the-nonce"
        callback = await self.app.test_client().get(f"/auth/oauth/idp/callback?code={grant['code']}&state={grant['state']}")
        self.assertEqual(callback.status_code, 502)

    async def test_sign_in_must_finish_in_the_browser_that_started_it(self):
        await self.add_provider(auto_create=True, allowed_emails="*")
        attacker_started = self.app.test_client()
        victim = self.app.test_client()
        response = await self.run_flow(attacker_started, finish_client=victim)
        self.assertEqual(response.status_code, 403)
        replay = await self.app.test_client().get("/auth/oauth/idp/callback?code=x&state=unknown")
        self.assertEqual(replay.status_code, 400)

    async def test_apple_form_post_and_signed_client_secret(self):
        apple_key = ECKey.generate_key("P-256")
        await self.add_provider(preset="apple", id="apple", issuer=None, client_id="net.example.mousesearch",
                                client_secret="", apple_team_id="TEAM123", apple_key_id="KEY123",
                                apple_private_key=apple_key.as_pem(private=True).decode(),
                                auto_create=True, allowed_emails="*")
        with patch.dict(oauth.PRESETS["apple"], issuer=FakeIdentityProvider.ISSUER):
            start = await self.app.test_client().get("/auth/oauth/apple/start")
            query = parse_qs(urlparse(start.headers["Location"]).query)
            self.assertEqual(query["response_mode"], ["form_post"])
            self.assertNotIn("code_challenge", query)
            # form_post comes from Apple's site: the callback must accept that cross-site POST.
            response = await self.run_flow(self.app.test_client(), "apple", post=True)
        self.assertEqual(response.status_code, 302, await response.get_data(as_text=True))
        secret = jwt.decode(self.idp.token_requests[-1]["client_secret"], apple_key)
        self.assertEqual(secret.header["kid"], "KEY123")
        self.assertEqual((secret.claims["iss"], secret.claims["sub"], secret.claims["aud"]),
                         ("TEAM123", "net.example.mousesearch", "https://appleid.apple.com"))

    async def test_github_uses_the_verified_primary_email(self):
        await self.add_provider(preset="github", id="github", issuer=None, client_secret="gh",
                                auto_create=True, allowed_emails="octo@example.com")
        self.assertEqual((await self.run_flow(self.app.test_client(), "github")).status_code, 302)
        self.assertIsNotNone(store.get_user_by_username("octokid"))
        self.idp.github_user = {"id": 100, "login": "other", "name": "", "email": "octo@example.com"}
        self.idp.github_emails = [{"email": "octo@example.com", "primary": True, "verified": False}]
        self.assertEqual((await self.run_flow(self.app.test_client(), "github")).status_code, 403)

    async def test_unlink_keeps_at_least_one_way_in(self):
        await self.add_provider(auto_create=True, allowed_emails="*")
        client = self.app.test_client()
        await self.run_flow(client)
        refused = await client.delete("/api/account/oauth/idp", headers=SAME_ORIGIN)
        self.assertEqual(refused.status_code, 409)
        methods = await (await client.get("/api/account/sign-in-methods")).get_json()
        self.assertEqual(methods["providers"][0]["linked"], True)
        self.assertEqual(methods["methods"], ["oauth:idp"])

    async def test_login_page_lists_enabled_providers(self):
        await self.add_provider()
        await self.add_provider(original_id="idp", enabled=False)
        page = await (await self.app.test_client().get("/login")).get_data(as_text=True)
        self.assertNotIn("/auth/oauth/idp/start", page)
        await self.add_provider(original_id="idp", enabled=True)
        page = await (await self.app.test_client().get("/login")).get_data(as_text=True)
        self.assertIn("/auth/oauth/idp/start", page)

    async def test_provider_validation(self):
        async with self.app.app_context():
            for bad in ({"preset": "oidc", "id": "Bad Id", "client_id": "x", "client_secret": "y", "issuer": "https://a"},
                        {"preset": "oidc", "id": "a", "client_id": "x", "client_secret": "y", "issuer": "ftp://a"},
                        {"preset": "apple", "id": "a", "client_id": "x", "apple_team_id": "t", "apple_key_id": "k",
                         "apple_private_key": "not a key"},
                        {"preset": "google", "id": "g", "client_id": "x"}):
                with self.subTest(bad=bad), self.assertRaises(oauth.ProviderConfigError):
                    oauth.normalize_provider(bad)
            google = oauth.normalize_provider({"preset": "google", "id": "g", "client_id": "x", "client_secret": "y",
                                               "issuer": "https://evil.example"})
            self.assertEqual(google["issuer"], "https://accounts.google.com")


if __name__ == "__main__":
    unittest.main()
