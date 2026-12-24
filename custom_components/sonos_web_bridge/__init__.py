"""Home Assistant integration for Sonos Web Bridge."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol
from aiohttp import DummyCookieJar, web
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .const import (
    CONF_PSONO_BEARER_TOKEN,
    CONF_PSONO_BEARER_TOKEN_FILE,
    CONF_PSONO_MCP_URL,
    CONF_REFRESH_INTERVAL_HOURS,
    CONF_REFRESH_THRESHOLD_HOURS,
    CONF_SONOS_EMAIL,
    CONF_SONOS_EMAIL_KEY,
    CONF_SONOS_PASSWORD,
    CONF_SONOS_PASSWORD_KEY,
    DEFAULT_REFRESH_INTERVAL_HOURS,
    DEFAULT_REFRESH_THRESHOLD_HOURS,
    DOMAIN,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .psono import PsonoClient
from .sonos_web import SonosAuthenticationError, SonosWebClient, SonosWebState

_LOGGER = logging.getLogger(__name__)
_STATIC_DIR = Path(__file__).parent / "static"

SONOS_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" role="img" aria-label="Sonos">
<rect width="256" height="256" rx="42" fill="#111111"/>
<path fill="#ffffff" d="M52 91h152v15H52zm0 30h152v15H52zm0 30h152v15H52z"/>
<path fill="#ffffff" d="M67 78c13-16 34-26 61-26s48 10 61 26l-14 9c-10-12-26-19-47-19s-37 7-47 19zm122 100c-13 16-34 26-61 26s-48-10-61-26l14-9c10 12 26 19 47 19s37-7 47-19z"/>
</svg>"""

LOGIN_SCHEMA = vol.Schema({vol.Optional("email"): str, vol.Optional("password"): str})
REFRESH_SCHEMA = vol.Schema({vol.Optional("force", default=False): bool})
SEARCH_SCHEMA = vol.Schema({vol.Required("query"): str, vol.Optional("count", default=20): vol.All(int, vol.Range(min=1, max=100))})
LIBRARY_TRACKS_SCHEMA = vol.Schema(
    {
        vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
        vol.Optional("count", default=100): vol.All(int, vol.Range(min=1, max=500)),
    }
)
LIBRARY_RESOURCES_SCHEMA = vol.Schema(
    {
        vol.Required("object_id"): str,
        vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
        vol.Optional("count", default=100): vol.All(int, vol.Range(min=1, max=500)),
    }
)
PLAY_MEDIA_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("media_content_id"): str,
    }
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Sonos Web Bridge from a config entry."""
    store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
    state = SonosWebState.from_dict(await store.async_load())
    runtime = SonosWebBridgeRuntime(hass, entry, store, state)
    entry.runtime_data = runtime
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    await runtime.async_start()
    _register_services_once(hass)
    hass.http.register_view(SonosWebBridgeStatusView(runtime))
    hass.http.register_view(SonosWebBridgeLoginView(runtime))
    hass.http.register_view(SonosWebBridgeDiscoverView(runtime))
    hass.http.register_view(SonosWebBridgeSearchView(runtime))
    hass.http.register_view(SonosWebBridgeLibraryTracksView(runtime))
    hass.http.register_view(SonosWebBridgeLibraryResourcesView(runtime))
    hass.http.register_view(SonosWebBridgeIconView())
    hass.http.register_view(SonosWebBridgeAppleMusicLogoView())
    hass.http.register_view(SonosWebBridgeStaticImageView())
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload Sonos Web Bridge."""
    runtime = entry.runtime_data
    await runtime.async_stop()
    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return True


class SonosWebBridgeRuntime:
    """Runtime object for the integration."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, store: Store[dict[str, Any]], state: SonosWebState) -> None:
        self.hass = hass
        self.entry = entry
        self.store = store
        # Only SonosWebState may supply cookies, including during reauthentication.
        self._session = async_create_clientsession(hass, cookie_jar=DummyCookieJar())
        self.client = SonosWebClient(self._session, state)
        self._refresh_lock = asyncio.Lock()
        self._last_refresh: dict[str, Any] = {}
        self._unsub_refresh = None

    async def async_start(self) -> None:
        """Start periodic refresh."""
        config = self._config
        interval_hours = int(config.get(CONF_REFRESH_INTERVAL_HOURS, DEFAULT_REFRESH_INTERVAL_HOURS))
        self._unsub_refresh = async_track_time_interval(self.hass, self._scheduled_refresh, timedelta(hours=interval_hours))
        await self.async_refresh(force=False)

    async def async_stop(self) -> None:
        """Stop periodic refresh."""
        await self.client.stop_library()
        if self._unsub_refresh:
            self._unsub_refresh()
            self._unsub_refresh = None

    async def async_login(self, email: str | None = None, password: str | None = None) -> dict[str, Any]:
        """Login and store the resulting session."""
        async with self._refresh_lock:
            try:
                return await self._replace_session(email, password)
            except Exception as err:  # noqa: BLE001 - prevent disclosure of sign-in URLs or tokens
                raise RuntimeError(f"Sonos Web login failed ({type(err).__name__})") from None

    async def _replace_session(self, email: str | None = None, password: str | None = None) -> dict[str, Any]:
        """Build a session in isolation while the previous client remains usable."""
        email, password = await self._credentials(email, password)
        candidate = SonosWebClient(self._session)
        state = await candidate.login(email, password)
        status = candidate.status()
        if not status["authenticated"]:
            raise RuntimeError("Sonos login returned an incomplete session")
        await self.store.async_save(state.as_dict())
        previous, self.client = self.client, candidate
        await previous.stop_library()
        return status

    async def async_refresh(self, force: bool = False) -> dict[str, Any]:
        """Share one attempt across concurrent refreshes, including failures."""
        client, previous = self.client, self._last_refresh
        async with self._refresh_lock:
            if client is not self.client:
                return self.client.status()
            if previous is not self._last_refresh:
                return self._last_refresh.copy()
            config = self._config
            threshold_hours = int(config.get(CONF_REFRESH_THRESHOLD_HOURS, DEFAULT_REFRESH_THRESHOLD_HOURS))
            if not force and not client.needs_refresh(threshold_hours * 3600):
                return client.status()
            try:
                self._last_refresh = await self._replace_session()
            except Exception as err:  # noqa: BLE001 - preserve the session even on unexpected refresh errors
                _LOGGER.warning("Sonos Web session refresh failed (%s)", type(err).__name__)
                self._last_refresh = client.status() | {"refresh_error": type(err).__name__}
            return self._last_refresh.copy()

    async def _retry_client(self, failed: SonosWebClient) -> SonosWebClient:
        """A late response from a retired client must not trigger another login."""
        if failed is self.client:
            await self.async_refresh(force=True)
            if failed is self.client:
                raise SonosAuthenticationError("Sonos session refresh failed") from None
        return self.client

    async def async_discover(self) -> dict[str, Any]:
        """Discover Sonos Web state, refreshing once if necessary."""
        client = self.client
        try:
            result = await client.discover()
        except SonosAuthenticationError:
            # Successful login has already discovered and persisted this account.
            client = await self._retry_client(client)
            return client.status()
        async with self._refresh_lock:
            if client is not self.client:
                return self.client.status()
            await self.store.async_save(client.state.as_dict())
        return result

    async def async_search(self, query: str, count: int) -> dict[str, Any]:
        """Search Apple Music through Sonos."""
        client = self.client
        try:
            return await client.search(query, count)
        except SonosAuthenticationError:
            client = await self._retry_client(client)
            return await client.search(query, count)

    async def async_prepare_library(self) -> None:
        """Let the catalog and the personal index load concurrently."""
        await self.client.prepare_library()

    async def async_library_search(self, query: str, count: int, *, wait: bool = True) -> dict[str, Any]:
        """Read the scoped index without triggering session refresh on a cache miss."""
        return await self.client.library_search(query, count, wait=wait)

    async def async_library_tracks(self, offset: int, count: int) -> dict[str, Any]:
        """Browse library tracks through Sonos."""
        return await self.async_library_resources("libraryfolder:f.3", offset, count)

    async def async_library_resources(self, object_id: str, offset: int, count: int) -> dict[str, Any]:
        """Browse library resources through Sonos."""
        client = self.client
        try:
            return await client.library_resources(object_id, offset, count)
        except SonosAuthenticationError:
            client = await self._retry_client(client)
            return await client.library_resources(object_id, offset, count)

    async def async_resolve_playback_uri(self, media_content_id: str) -> str:
        """Resolve a Sonos content id to a Sonos playback URI."""
        client = self.client
        try:
            return await client.playback_uri(media_content_id)
        except SonosAuthenticationError:
            client = await self._retry_client(client)
            return await client.playback_uri(media_content_id)

    async def async_play_media(self, entity_id: str, media_content_id: str) -> dict[str, Any]:
        """Play a Sonos content id on a Home Assistant Sonos media player."""
        playback_uri = await self.async_resolve_playback_uri(media_content_id)
        await self.hass.services.async_call(
            "media_player",
            "play_media",
            {
                "entity_id": entity_id,
                "media_content_id": playback_uri,
                "media_content_type": "music",
            },
            blocking=True,
        )
        state = self.hass.states.get(entity_id)
        return {
            "entity_id": entity_id,
            "state": state.state if state else None,
            "media_content_id": playback_uri,
        }

    def status(self) -> dict[str, Any]:
        """Return non-secret status."""
        return self.client.status()

    async def _scheduled_refresh(self, _now) -> None:
        await self.async_refresh(force=False)

    @property
    def _config(self) -> dict[str, Any]:
        return {**self.entry.data, **self.entry.options}

    async def _credentials(self, email: str | None, password: str | None) -> tuple[str, str]:
        if email and password:
            return email, password
        config = self._config
        stored_email = str(config.get(CONF_SONOS_EMAIL, "")).strip()
        stored_password = str(config.get(CONF_SONOS_PASSWORD, ""))
        if stored_email and stored_password:
            return stored_email, stored_password
        psono = await PsonoClient.async_from_config(
            self.hass,
            async_get_clientsession(self.hass),
            str(config.get(CONF_PSONO_MCP_URL, "")),
            str(config.get(CONF_PSONO_BEARER_TOKEN, "")),
            str(config.get(CONF_PSONO_BEARER_TOKEN_FILE, "")),
        )
        if not psono:
            raise RuntimeError("No Sonos credentials configured")
        email_key = str(config[CONF_SONOS_EMAIL_KEY])
        password_key = str(config[CONF_SONOS_PASSWORD_KEY])
        return await psono.get_secret(email_key), await psono.get_secret(password_key)


def _runtime(hass: HomeAssistant) -> SonosWebBridgeRuntime:
    runtimes = hass.data.get(DOMAIN, {})
    if not runtimes:
        raise RuntimeError("Sonos Web Bridge is not configured")
    return next(iter(runtimes.values()))


def async_get_runtime(hass: HomeAssistant) -> SonosWebBridgeRuntime:
    """Return the configured runtime for integration platforms."""
    return _runtime(hass)


def _register_services_once(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, "login"):
        return

    async def login(call: ServiceCall) -> dict[str, Any]:
        return await _runtime(hass).async_login(call.data.get("email"), call.data.get("password"))

    async def refresh(call: ServiceCall) -> dict[str, Any]:
        return await _runtime(hass).async_refresh(bool(call.data.get("force")))

    async def discover(call: ServiceCall) -> dict[str, Any]:
        return await _runtime(hass).async_discover()

    async def search(call: ServiceCall) -> dict[str, Any]:
        return await _runtime(hass).async_search(call.data["query"], call.data["count"])

    async def library_tracks(call: ServiceCall) -> dict[str, Any]:
        return await _runtime(hass).async_library_tracks(call.data["offset"], call.data["count"])

    async def library_resources(call: ServiceCall) -> dict[str, Any]:
        return await _runtime(hass).async_library_resources(call.data["object_id"], call.data["offset"], call.data["count"])

    async def play_media(call: ServiceCall) -> dict[str, Any]:
        return await _runtime(hass).async_play_media(call.data["entity_id"], call.data["media_content_id"])

    hass.services.async_register(DOMAIN, "login", login, schema=LOGIN_SCHEMA, supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, "refresh", refresh, schema=REFRESH_SCHEMA, supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, "discover", discover, supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, "search", search, schema=SEARCH_SCHEMA, supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, "library_tracks", library_tracks, schema=LIBRARY_TRACKS_SCHEMA, supports_response=SupportsResponse.ONLY)
    hass.services.async_register(
        DOMAIN,
        "library_resources",
        library_resources,
        schema=LIBRARY_RESOURCES_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(DOMAIN, "play_media", play_media, schema=PLAY_MEDIA_SCHEMA, supports_response=SupportsResponse.ONLY)


class _BaseView(HomeAssistantView):
    requires_auth = True

    def __init__(self, runtime: SonosWebBridgeRuntime) -> None:
        self.runtime = runtime


class SonosWebBridgeStatusView(_BaseView):
    """Return session status."""

    url = "/api/sonos_web_bridge/status"
    name = "api:sonos_web_bridge:status"

    async def get(self, request: web.Request) -> web.Response:
        return self.json(self.runtime.status())


class SonosWebBridgeIconView(HomeAssistantView):
    """Return a local Sonos icon for media source thumbnails."""

    requires_auth = False
    url = "/api/sonos_web_bridge/icon.svg"
    name = "api:sonos_web_bridge:icon"

    async def get(self, request: web.Request) -> web.Response:
        return web.Response(
            text=SONOS_ICON_SVG,
            content_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )


class SonosWebBridgeAppleMusicLogoView(HomeAssistantView):
    """Return a local Apple Music logo for media source thumbnails."""

    requires_auth = False
    url = "/api/sonos_web_bridge/apple_music_logo.png"
    name = "api:sonos_web_bridge:apple_music_logo"

    async def get(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(
            _STATIC_DIR / "apple_music_logo.png",
            headers={"Cache-Control": "public, max-age=86400"},
        )


class SonosWebBridgeStaticImageView(HomeAssistantView):
    """Return bundled media source artwork."""

    requires_auth = False
    url = "/api/sonos_web_bridge/static/{filename}"
    name = "api:sonos_web_bridge:static_image"

    async def get(self, request: web.Request, filename: str) -> web.FileResponse:
        if "/" in filename or not filename.endswith(".png"):
            raise web.HTTPNotFound()
        path = _STATIC_DIR / filename
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})


class SonosWebBridgeLoginView(_BaseView):
    """Login using posted credentials or configured Psono."""

    url = "/api/sonos_web_bridge/login"
    name = "api:sonos_web_bridge:login"

    async def post(self, request: web.Request) -> web.Response:
        data = await request.json()
        result = await self.runtime.async_login(data.get("email"), data.get("password"))
        return self.json(result)


class SonosWebBridgeDiscoverView(_BaseView):
    """Discover Sonos Apple Music registration."""

    url = "/api/sonos_web_bridge/discover"
    name = "api:sonos_web_bridge:discover"

    async def get(self, request: web.Request) -> web.Response:
        return self.json(await self.runtime.async_discover())


class SonosWebBridgeSearchView(_BaseView):
    """Search Apple Music via Sonos."""

    url = "/api/sonos_web_bridge/search"
    name = "api:sonos_web_bridge:search"

    async def get(self, request: web.Request) -> web.Response:
        query = request.query.get("q", "").strip()
        if not query:
            return self.json_message("Missing q parameter", status_code=400)
        count = max(1, min(100, int(request.query.get("count", "20"))))
        return self.json(await self.runtime.async_search(query, count))


class SonosWebBridgeLibraryTracksView(_BaseView):
    """Browse Apple Music library tracks via Sonos."""

    url = "/api/sonos_web_bridge/library/tracks"
    name = "api:sonos_web_bridge:library_tracks"

    async def get(self, request: web.Request) -> web.Response:
        offset = max(0, int(request.query.get("offset", "0")))
        count = max(1, min(500, int(request.query.get("count", "100"))))
        return self.json(await self.runtime.async_library_tracks(offset, count))


class SonosWebBridgeLibraryResourcesView(_BaseView):
    """Browse Apple Music library resources via Sonos."""

    url = "/api/sonos_web_bridge/library/resources"
    name = "api:sonos_web_bridge:library_resources"

    async def get(self, request: web.Request) -> web.Response:
        object_id = request.query.get("object_id", "").strip()
        if not object_id:
            return self.json_message("Missing object_id parameter", status_code=400)
        offset = max(0, int(request.query.get("offset", "0")))
        count = max(1, min(500, int(request.query.get("count", "100"))))
        return self.json(await self.runtime.async_library_resources(object_id, offset, count))
