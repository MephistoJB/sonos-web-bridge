"""Offline login and gateway regression tests using the real request path."""

import json
import time
import unittest
from http.cookies import SimpleCookie
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_sonos_web import _load_sonos_web

PLAY = "https://play.sonos.com"
LOGIN = "https://login.sonos.com"
TOKEN = "__Secure-next-auth.session-token"
HOUSE = {"households": [{"id": "test-home"}]}
APPLE = [{"integrationId": "com.apple.sonos-music", "serviceId": "s", "accountId": "a"}]


def reply(status, body=None, location=None, cookie=None):
    text = body if isinstance(body, str) else json.dumps(body)
    return SimpleNamespace(
        status=status,
        headers={"Location": location} if location else {},
        cookies=SimpleCookie(cookie or ""),
        text=AsyncMock(return_value=text),
        json=AsyncMock(return_value=body),
        release=Mock(),
    )


class LoginTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = _load_sonos_web()

    def setUp(self):
        self.http = AsyncMock()
        self.client = self.api.SonosWebClient(SimpleNamespace(request=self.http))
        self.pause = self.enterContext(patch.object(self.api.asyncio, "sleep", new_callable=AsyncMock))
        self.expiry = int(time.time()) + 600
        self.client.state.cookies = [self.cookie()]

    def cookie(self, suffix=""):
        return self.api.SonosCookie(TOKEN + suffix, "test", "play.sonos.com", expires=self.expiry)

    @staticmethod
    def signin():
        return [
            reply(200, {"csrfToken": "csrf"}),
            reply(200, {"url": "https://oauth.ws.sonos.com/authorize"}),
            reply(302, location=LOGIN + "/authorize"),
        ]

    @staticmethod
    def callback():
        return reply(302, location="/web-app", cookie=f"{TOKEN}=session; Max-Age=600; Path=/; Secure")

    async def test_complete_login_with_transient_gateway_timeouts(self):
        self.http.side_effect = [
            *self.signin(),
            reply(200, '{"stateToken": "test", "redirectUri" : "https://oauth.ws.sonos.com/callback"}'),
            reply(200, {"status": "SUCCESS", "stateToken": "next", "_links": {"next": {"href": LOGIN + "/step"}}}),
            reply(302, location=PLAY + "/api/auth/callback/okta"),
            self.callback(),
            reply(200, "app"),
            reply(500, "gateway timeout"),
            reply(200, HOUSE),
            reply(500, {"fault": {}}),
            reply(200, APPLE),
        ]
        state = await self.client.login("user", "test")
        self.assertTrue(self.client.status()["authenticated"])
        self.assertEqual((state.household_id, state.service_id, state.account_id), ("test-home", "s", "a"))
        calls = self.http.await_args_list
        self.assertEqual(sum(call.args[1] == LOGIN + "/api/v1/authn" for call in calls), 1)
        self.assertNotIn("Cookie", calls[0].kwargs["headers"])
        for request in calls[-4:]:
            self.assertEqual(request.args[0], "GET")
            self.assertEqual(request.kwargs["headers"]["Cookie"], TOKEN + "=session")
        self.assertEqual(calls[-4], calls[-3])
        self.assertEqual(calls[-2], calls[-1])
        self.assertEqual(self.pause.await_count, 2)

    async def test_direct_callback_does_not_require_a_second_form(self):
        self.http.side_effect = [
            *self.signin(), reply(302, location=PLAY + "/api/auth/callback/okta"), self.callback(),
            reply(200, "app"), reply(200, HOUSE), reply(200, APPLE),
        ]
        await self.client.login("user", "test")
        self.assertTrue(self.client.status()["authenticated"])
        self.assertFalse(any(call.kwargs["json"] for call in self.http.await_args_list))

    async def test_interactive_challenge_does_not_retry_password(self):
        self.http.side_effect = [
            *self.signin(), reply(200, '{"stateToken":"test","redirectUri":"return"}'),
            reply(200, {"status": "MFA_REQUIRED"}),
        ]
        with self.assertRaises(self.api.SonosAuthenticationError):
            await self.client.login("user", "test")
        self.assertEqual(self.http.await_count, 5)
        self.pause.assert_not_awaited()

    async def test_session_token_from_a_followup_step(self):
        self.http.side_effect = [
            *self.signin(), reply(200, '{"stateToken":"test","redirectUri":"https://login.sonos.com/return?a=1&b=2"}'),
            reply(200, {"status": "SUCCESS", "stateToken": "step", "_links": {"next": {"href": LOGIN + "/step"}}}),
            reply(200, {"sessionToken": "test+token"}),
            reply(302, location=PLAY + "/api/auth/callback/okta"), self.callback(),
            reply(200, "app"), reply(200, HOUSE), reply(200, APPLE),
        ]
        await self.client.login("user", "test")
        url = self.http.await_args_list[6].args[1]
        self.assertIn("token=test%2Btoken&redirectUrl=", url)
        self.assertIn("%26b%3D2", url)
        self.assertTrue(self.client.status()["authenticated"])

    async def test_rejects_unexpected_signin_destinations_before_sending_credentials(self):
        for target in ("https://example.org", "http://login.sonos.com", "https://play.sonos.com"):
            self.http.reset_mock()
            self.http.side_effect = [
                *self.signin(),
                reply(200, json.dumps({"stateToken": "test", "redirectUri": "return", "baseUrl": target})),
            ]
            with self.assertRaises(RuntimeError):
                await self.client.login("user", "test")
            self.assertEqual(self.http.await_count, 4)
        with self.assertRaises(RuntimeError):
            await self.client._fetch("https://example.org/login")
        self.assertEqual(self.http.await_count, 4)

    async def test_only_auth_failures_request_new_credentials(self):
        for status, location, auth in (
            (401, None, True), (403, None, True), (307, "/de-de/login", True),
            (302, LOGIN + "/authorize", True), (302, "/other", False),
            (404, None, False), (429, None, False),
        ):
            with self.subTest(status=status, location=location):
                self.http.reset_mock()
                self.http.return_value = reply(status, "not json", location=location)
                with self.assertRaises(RuntimeError) as failure:
                    await self.client.discover()
                self.assertEqual(isinstance(failure.exception, self.api.SonosAuthenticationError), auth)
                self.http.assert_awaited_once()
                self.pause.assert_not_awaited()

    async def test_gateway_errors_are_bounded_and_do_not_discard_cookies(self):
        before = self.client.state.as_dict()
        self.http.side_effect = [
            reply(code, "unavailable", cookie=f"{TOKEN}=; Max-Age=0; Path=/") for code in (500, 502, 503, 504)
        ]
        with self.assertRaisesRegex(RuntimeError, "HTTP 504"):
            await self.client.discover()
        self.assertEqual(self.client.state.as_dict(), before)
        self.assertEqual(self.http.await_count, 4)
        self.assertEqual(self.pause.await_count, 3)

    async def test_no_retry_with_server_retry_after(self):
        self.http.return_value = reply(503)
        self.http.return_value.headers["Retry-After"] = "30"
        with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
            await self.client.discover()
        self.http.assert_awaited_once()
        self.pause.assert_not_awaited()

    async def test_missing_account_does_not_overwrite_mapping_with_string_none(self):
        old = self.api.SonosWebState.from_dict({"account_id": "None", "service_id": None})
        self.assertEqual((old.account_id, old.service_id), ("", ""))
        self.client.state.household_id = "previous"
        self.http.side_effect = [reply(200, HOUSE), reply(200, [dict(APPLE[0], accountId=None)])]
        with self.assertRaisesRegex(RuntimeError, "Incomplete"):
            await self.client.discover()
        self.assertEqual(self.client.state.household_id, "previous")
        self.assertFalse(self.client.status()["authenticated"])

    async def test_expired_or_incomplete_cookies_never_reach_sonos(self):
        expired = self.cookie()
        expired.expires = int(time.time()) - 1
        for cookies in ([], [expired], [self.cookie(".1")], [self.cookie(".0"), self.cookie(".2")]):
            self.client.state.cookies = cookies
            with self.assertRaises(self.api.SonosAuthenticationError):
                await self.client.discover()
        self.http.assert_not_awaited()
        self.client.state.cookies = [self.cookie(".1"), self.cookie(".0")]
        self.assertEqual(self.client.state.session_expires_at, self.expiry)
