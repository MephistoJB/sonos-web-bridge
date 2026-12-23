"""Contract tests for the two search stages without HA or network traffic."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_media_source import _load_media_source
from test_sonos_web import _load_sonos_web


def track(name, key="1"):
    return {
        "title": name,
        "artists": [{"name": "Musician"}],
        "images": [{"url": "https://example.org/art.jpg"}],
        "resource": {"type": "TRACK", "id": {"objectId": "librarytrack:" + key}},
    }


class SearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = _load_sonos_web()
        self.source = _load_media_source()
        self.source.SearchMedia = SimpleNamespace
        self.client = self.api.SonosWebClient(
            None,
            self.api.SonosWebState(account_id="a", household_id="h", service_id="s"),
        )
        self.addAsyncCleanup(self.client.stop_library)
        self.client.library_resources = AsyncMock(
            return_value={"items": [track("Mozart", "2")]}
        )
        self.catalog = AsyncMock(
            return_value={"TRACKS": {"resources": [track("Mozart")]}}
        )
        self.source.async_get_runtime = lambda hass: SimpleNamespace(
            async_search=self.catalog,
            async_prepare_library=self.client.prepare_library,
            async_library_search=self.client.library_search,
        )
        self.browser = self.source.SonosWebBridgeMediaSource.__new__(
            self.source.SonosWebBridgeMediaSource
        )
        self.browser.hass = None

    async def search(self, follow=False):
        identifier = "apple_music/library_search" if follow else "apple_music"
        reply = await self.browser.async_search_media(
            SimpleNamespace(identifier=identifier),
            SimpleNamespace(search_query="Mozart"),
        )
        return reply.result

    async def test_result_precedes_slow_library_and_merge_preserves_ids(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def library(*args):
            started.set()
            await release.wait()
            return {"items": [track("Mozart"), track("Mozart", "2")]}

        async def catalog(*args):
            await started.wait()
            return {"TRACKS": {"resources": [track("Mozart")]}}

        self.client.library_resources.side_effect = library
        self.catalog.side_effect = catalog
        first = await asyncio.wait_for(self.search(), 1)
        self.assertEqual(len(first), 1)
        release.set()
        late = await self.search(True)
        self.assertEqual(len(late), 2)
        self.assertEqual(self.catalog.await_count, 1)
        self.assertEqual(late[0].title, first[0].title)
        self.assertEqual(late[0].thumbnail, first[0].thumbnail)
        merged = await self.search()
        self.assertEqual(
            [x.media_content_id for x in merged], [x.media_content_id for x in late]
        )
        self.assertEqual(self.client.library_resources.await_count, 4)

    async def test_empty_catalog_uses_personal_results(self):
        self.catalog.return_value = {}
        self.assertEqual(len(await self.search()), 1)
        result = await self.client.library_search("MUSICIAN moz", 1)
        self.assertEqual(result["total"], 1)
        self.assertEqual((await self.client.library_search(" ", 48))["total"], 0)

    async def test_shared_worker_and_independent_cancellation(self):
        gate = asyncio.Event()

        async def page(*args):
            await gate.wait()
            return {"items": []}

        self.client.library_resources.side_effect = page
        await asyncio.gather(self.search(), self.search())
        waiter = asyncio.create_task(self.search(True))
        await asyncio.sleep(0)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        gate.set()
        self.assertEqual(await self.search(True), [])
        self.assertEqual(self.client.library_resources.await_count, 4)

    async def test_incremental_round_robin_and_expiry(self):
        self.client.library_resources.return_value = {
            "items": [track("Mozart")],
            "total": 1000,
        }
        await self.search()
        await self.search(True)
        calls = self.client.library_resources.await_args_list
        self.assertEqual([c.args[0] for c in calls], list(self.api._LIBRARY_FOLDERS))
        self.client._resume = 0
        await self.search()
        await self.search(True)
        self.assertEqual([c.args[1] for c in calls], [0] * 4 + [1] * 4)
        self.client._expires = 0
        self.assertEqual(await self.search(True), [])
        await self.search()
        await self.search(True)
        self.assertEqual(calls[-1].args[1], 0)

    async def test_account_isolation_and_unload(self):
        await self.search()
        self.assertEqual(len(await self.search(True)), 1)
        self.client.state.account_id = "other"
        self.assertEqual(await self.search(True), [])
        self.client.library_resources.return_value = {"items": []}
        await self.search()
        self.assertEqual(await self.search(True), [])
        await self.client.stop_library()
        self.assertFalse(self.client._index)
        self.assertIsNone(self.client._worker)

    async def test_failure_and_timeout_do_not_block_catalog(self):
        self.client.library_resources.side_effect = RuntimeError("private")
        with self.assertLogs(self.api._LOGGER, "WARNING") as logs:
            self.assertEqual(len(await self.search()), 1)
            self.assertEqual(await self.search(True), [])
        self.assertNotIn("private", str(logs.output))
        self.client._resume = 0

        async def blocked(*args):
            await asyncio.Event().wait()

        self.client.library_resources.side_effect = blocked
        with patch.object(self.api, "_LIBRARY_SECONDS", 0.01):
            self.assertEqual(len(await self.search()), 1)
            self.assertEqual(await asyncio.wait_for(self.search(True), 1), [])

    async def test_limit_and_folder_search(self):
        with patch.object(self.api, "_LIBRARY_LIMIT", 1):
            await self.client.prepare_library()
            await self.client.library_search("moz", 1)
            self.assertEqual(len(self.client._index), 1)
            self.assertEqual(self.client.library_resources.await_count, 1)
            folder = await self.browser._search_folder("search/Mozart")
            self.assertEqual(len(folder.children), 2)
