"""Session replacement tests without Home Assistant or network traffic."""

import asyncio
import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from test_sonos_web import PACKAGE, _load_module, _load_sonos_web


def load_bridge():
    """Import the runtime with the same lightweight client stubs as the API tests."""
    with patch.dict(sys.modules):
        api = _load_sonos_web()
        sys.modules["aiohttp"].web = MagicMock()
        sys.modules["aiohttp"].DummyCookieJar = type("DummyCookieJar", (), {})
        sys.modules["voluptuous"] = MagicMock()
        for module in ("config_entries", "core", "helpers", "helpers.event", "helpers.storage"):
            sys.modules[f"homeassistant.{module}"] = MagicMock()
        sys.modules["homeassistant.components.http"] = SimpleNamespace(HomeAssistantView=object)
        sys.modules["homeassistant.helpers.aiohttp_client"] = MagicMock()
        return api, _load_module(PACKAGE, "__init__.py")


class SessionTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.api, cls.bridge = load_bridge()

    def session(self, account):
        cookie = self.api.SonosCookie(
            "__Secure-next-auth.session-token", account, "play.sonos.com", expires=int(time.time()) + 3600
        )
        return self.api.SonosWebState(cookies=[cookie], household_id="home", service_id="music", account_id=account)

    def setUp(self):
        self.create_session = self.enterContext(patch.object(self.bridge, "async_create_clientsession"))
        self.save = AsyncMock()
        self.runtime = self.bridge.SonosWebBridgeRuntime(
            None, SimpleNamespace(data={}, options={}), SimpleNamespace(async_save=self.save), self.session("old")
        )
        self.runtime._credentials = AsyncMock(return_value=("user", "test"))
        self.old = self.runtime.client
        self.old._index.append(("item", {}))
        self.old_state = self.old.state.as_dict()
        self.candidate = self.api.SonosWebClient(None, self.session("new"))
        self.candidate.login = AsyncMock(return_value=self.candidate.state)
        self.create_client = self.enterContext(patch.object(self.bridge, "SonosWebClient", return_value=self.candidate))

    def assert_preserved(self):
        self.assertIs(self.runtime.client, self.old)
        self.assertEqual(self.old.state.as_dict(), self.old_state)
        self.assertEqual(self.old._index, [("item", {})])

    async def test_reuses_one_http_session_without_implicit_cookies(self):
        await self.runtime.async_login()
        await self.runtime.async_stop()
        self.create_session.assert_called_once()
        self.assertIsInstance(self.create_session.call_args.kwargs["cookie_jar"], self.bridge.DummyCookieJar)
        self.assertIs(self.old._session, self.create_session.return_value)
        self.create_client.assert_called_once_with(self.create_session.return_value)
        self.create_session.return_value.close.assert_not_called()  # Home Assistant owns cleanup.

    async def test_manual_login_failure_preserves_client(self):
        self.candidate.login.side_effect = RuntimeError("sensitive detail")
        with self.assertRaises(RuntimeError) as error:
            await self.runtime.async_login()
        self.assertNotIn("sensitive detail", str(error.exception))
        self.assertTrue(error.exception.__suppress_context__)
        self.assert_preserved()
        self.save.assert_not_awaited()

    async def test_incomplete_registration_never_replaces_session(self):
        self.candidate.state.account_id = ""
        with self.assertRaises(RuntimeError):
            await self.runtime.async_login()
        self.assert_preserved()
        self.save.assert_not_awaited()

    async def test_storage_failure_preserves_client(self):
        self.save.side_effect = OSError("storage unavailable")
        with self.assertRaisesRegex(RuntimeError, "OSError"):
            await self.runtime.async_login()
        self.assert_preserved()

    async def test_parallel_scheduled_refresh_failure_is_shared_and_redacted(self):
        async def fail(*args):
            await asyncio.sleep(0)
            raise RuntimeError("sensitive detail")

        self.candidate.login.side_effect = fail
        with self.assertLogs(self.bridge.__name__, "WARNING") as logs:
            results = await asyncio.gather(self.runtime.async_refresh(), self.runtime.async_refresh(force=True))
        self.assertEqual(results[0], results[1])
        self.assertTrue(results[0]["authenticated"])
        self.assertIn("refresh_error", results[0])
        self.assertNotIn("sensitive detail", str(logs.output) + str(results))
        self.candidate.login.assert_awaited_once()
        self.assert_preserved()
        self.save.assert_not_awaited()

    async def test_parallel_forced_refresh_swaps_only_after_storage(self):
        saving = asyncio.Event()
        resume = asyncio.Event()

        async def save(state):
            saving.set()
            await resume.wait()

        self.save.side_effect = save
        worker = self.old._worker = asyncio.create_task(asyncio.Event().wait())
        first = asyncio.create_task(self.runtime.async_refresh(force=True))
        await asyncio.wait_for(saving.wait(), 1)
        self.assert_preserved()
        self.assertFalse(worker.done())
        second = asyncio.create_task(self.runtime.async_refresh(force=True))
        await asyncio.sleep(0)
        resume.set()
        results = await asyncio.gather(first, second)
        self.assertEqual(results[0], results[1])
        self.assertIs(self.runtime.client, self.candidate)
        self.assertEqual(self.old._index, [])
        self.assertTrue(worker.cancelled())
        self.save.assert_awaited_once_with(self.candidate.state.as_dict())
        self.candidate.login.assert_awaited_once()

    async def test_late_search_failure_retries_new_session_without_logging_in_again(self):
        async def search(*args):
            await self.runtime.async_login()
            raise self.api.SonosAuthenticationError("retired session")

        self.old.search = search
        self.candidate.search = AsyncMock(return_value={"items": []})
        self.assertEqual(await self.runtime.async_search("query", 10), {"items": []})
        self.candidate.search.assert_awaited_once_with("query", 10)
        self.candidate.login.assert_awaited_once()

    async def test_late_discovery_cannot_overwrite_session(self):
        async def discover():
            await self.runtime.async_login()
            return self.old.status()

        self.old.discover = discover
        self.assertEqual(await self.runtime.async_discover(), self.candidate.status())
        self.save.assert_awaited_once_with(self.candidate.state.as_dict())

    async def test_unrelated_errors_do_not_start_a_login(self):
        for method, operation, args, error in (
            ("discover", self.runtime.async_discover, (), RuntimeError("HTTP 500")),
            ("search", self.runtime.async_search, ("query", 10), TimeoutError()),
            ("library_resources", self.runtime.async_library_resources, ("root", 0, 10), RuntimeError("HTTP 503")),
            ("playback_uri", self.runtime.async_resolve_playback_uri, ("invalid",), ValueError()),
        ):
            with self.subTest(method=method):
                request = AsyncMock(side_effect=error)
                setattr(self.old, method, request)
                with self.assertRaises(type(error)) as raised:
                    await operation(*args)
                self.assertIs(raised.exception, error)
                request.assert_awaited_once()
                self.candidate.login.assert_not_awaited()
                self.assert_preserved()

    async def test_parallel_unauthorized_requests_share_one_login(self):
        async def login(*args):
            await asyncio.sleep(0)
            return self.candidate.state

        self.candidate.login.side_effect = login
        self.old.search = AsyncMock(side_effect=self.api.SonosAuthenticationError("HTTP 401"))
        self.old.library_resources = AsyncMock(side_effect=self.api.SonosAuthenticationError("HTTP 401"))
        self.candidate.search = AsyncMock(return_value={"items": []})
        self.candidate.library_resources = AsyncMock(return_value={"total": 0})
        results = await asyncio.gather(
            self.runtime.async_search("query", 10), self.runtime.async_library_resources("root", 0, 10)
        )
        self.assertEqual(results, [{"items": []}, {"total": 0}])
        self.candidate.login.assert_awaited_once()
        self.candidate.search.assert_awaited_once_with("query", 10)
        self.candidate.library_resources.assert_awaited_once_with("root", 0, 10)

    async def test_missing_session_uses_login_discovery_once(self):
        self.old.state.cookies.clear()
        self.candidate.discover = AsyncMock()
        self.assertEqual(await self.runtime.async_discover(), self.candidate.status())
        self.candidate.login.assert_awaited_once()
        self.candidate.discover.assert_not_awaited()
        self.save.assert_awaited_once_with(self.candidate.state.as_dict())

    async def test_failed_auth_does_not_retry_rejected_session(self):
        self.old.search = AsyncMock(side_effect=self.api.SonosAuthenticationError("HTTP 401"))
        self.candidate.login.side_effect = RuntimeError("unavailable")
        with self.assertLogs(self.bridge.__name__, "WARNING"), self.assertRaises(self.api.SonosAuthenticationError):
            await self.runtime.async_search("query", 10)
        self.candidate.login.assert_awaited_once()
        self.old.search.assert_awaited_once()
        self.assert_preserved()
