"""Browserless Sonos Web API client."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit

from aiohttp import ClientError, ClientResponse, ClientSession
from yarl import URL

from .const import LOGIN_SONOS_BASE, PLAY_SONOS_BASE, PLAY_SONOS_WEB_APP

_LOGGER = logging.getLogger(__name__)

APPLE_MUSIC_LEGACY_SID = "204"
_SESSION_COOKIE = "__Secure-next-auth.session-token"
_SONOS_HOSTS = {"play.sonos.com", "login.sonos.com", "oauth.ws.sonos.com"}
_GET_RETRY_DELAYS = (0.25, 0.6, 1.2)


class SonosAuthenticationError(RuntimeError):
    """The Sonos session is absent, expired or explicitly rejected."""

# Sonos returns at most 100 resources per page. Bound both network work
# per burst and memory per account, even for unusually large libraries.
_LIBRARY_FOLDERS = ("libraryfolder:f.2", "libraryfolder:f.3", "libraryfolder:f.4", "libraryfolder:f.1")
_LIBRARY_LIMIT = 40_000
_LIBRARY_TTL = 3600
_LIBRARY_PAUSE = 30
_LIBRARY_PAGES = 4
_LIBRARY_SECONDS = 8


@dataclass
class SonosCookie:
    """Serializable cookie entry."""

    name: str
    value: str
    domain: str
    path: str = "/"
    expires: int | None = None
    secure: bool = True
    http_only: bool = True


@dataclass
class SonosWebState:
    """Serializable Sonos Web session state."""

    cookies: list[SonosCookie] = field(default_factory=list)
    household_id: str = ""
    service_id: str = ""
    account_id: str = ""
    integration_id: str = "com.apple.sonos-music"
    updated_at: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> SonosWebState:
        """Load state from Home Assistant storage."""
        if not data:
            return cls()
        return cls(
            cookies=[SonosCookie(**cookie) for cookie in data.get("cookies", [])],
            household_id=str(data.get("household_id", "")),
            service_id=_registration_id(data.get("service_id")),
            account_id=_registration_id(data.get("account_id")),
            integration_id=str(data.get("integration_id", "com.apple.sonos-music")),
            updated_at=int(data.get("updated_at", 0)),
        )

    def as_dict(self) -> dict[str, Any]:
        """Serialize state."""
        return {
            "cookies": [cookie.__dict__ for cookie in self.cookies],
            "household_id": self.household_id,
            "service_id": self.service_id,
            "account_id": self.account_id,
            "integration_id": self.integration_id,
            "updated_at": self.updated_at,
        }

    @property
    def session_expires_at(self) -> int:
        """Return the NextAuth session cookie expiry."""
        parts = {}
        for cookie in self.cookies:
            if cookie.domain != "play.sonos.com" or not cookie.value:
                continue
            if cookie.name == _SESSION_COOKIE:
                return int(cookie.expires or 0)
            if cookie.name.startswith(_SESSION_COOKIE + "."):
                suffix = cookie.name[len(_SESSION_COOKIE) + 1:]
                if suffix.isdecimal():
                    parts[int(suffix)] = int(cookie.expires or 0)
        if not parts or max(parts) + 1 != len(parts):
            return 0
        return min(parts.values())


class SonosWebClient:
    """Client for the Sonos Web API used by play.sonos.com."""

    def __init__(self, session: ClientSession, state: SonosWebState | None = None) -> None:
        self._session = session
        self.state = state or SonosWebState()
        self._index: list[tuple[str, dict[str, Any]]] = []
        self._folders: list[tuple[str, int]] = []
        self._owner: tuple[str, str, str] | None = None
        self._expires = self._resume = 0.0
        self._worker: asyncio.Task[None] | None = None

    async def login(self, email: str, password: str) -> SonosWebState:
        """Perform the browserless Sonos Web login."""
        await self.stop_library()
        self.state = SonosWebState()
        csrf = await self._nextauth_csrf()
        signin = await self._fetch(
            "https://play.sonos.com/api/auth/signin/okta",
            method="POST",
            headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded", "Referer": "https://play.sonos.com/de-de/login"},
            data={"csrfToken": csrf, "callbackUrl": PLAY_SONOS_WEB_APP, "json": "true"},
        )
        signin_body = await signin.json()
        signin_url = signin_body.get("url")
        if not signin_url:
            raise RuntimeError("play.sonos.com did not return an Okta sign-in URL")

        okta_response, okta_url = await self._follow_redirects(signin_url)
        okta_html = await okta_response.text()
        if not self.needs_refresh(0):
            # A completed callback can go straight to the app without an Okta form.
            await self.discover()
            return self.state
        if okta_response.status != 200 or urlsplit(okta_url).hostname != "login.sonos.com":
            raise RuntimeError("Sonos did not return a sign-in page")
        okta = _extract_okta_data(okta_html)
        authn = await self._fetch(
            f"{okta['base_url']}/api/v1/authn",
            method="POST",
            headers={"Accept": "application/json", "Content-Type": "application/json", "Origin": okta["base_url"], "Referer": okta_url},
            json_data={
                "username": email,
                "password": password,
                "stateToken": okta["state_token"],
                "options": {"warnBeforePasswordExpired": True, "multiOptionalFactorEnroll": True},
            },
        )
        authn_body = await _response_json(authn)
        await self._complete_okta_authn(okta["base_url"], okta["redirect_uri"], authn_body)

        await self.discover()
        return self.state

    async def discover(self) -> dict[str, Any]:
        """Discover household and Apple Music registration."""
        households_body = await self.sonos_get("/api/control/households")
        households = _items_from_response(households_body, "households")
        if not isinstance(households, list) or not households:
            raise RuntimeError("No Sonos household found")
        household = households[0]
        household_id = str(household.get("id") or household.get("householdId") or "")
        if not household_id:
            raise RuntimeError("No Sonos household id found")

        registrations = await self.sonos_get(f"/api/content/v1/households/{household_id}/integrations/registrations")
        registration_items = _items_from_response(registrations, "registrations")
        apple = next((item for item in registration_items if "apple" in json.dumps(item).lower()), None)
        if not apple:
            raise RuntimeError("Apple Music is not registered in this Sonos household")

        service_id = apple.get("serviceId") or apple.get("service-id") or (apple.get("service") or {}).get("id") or apple.get("id")
        account_id = apple.get("accountId") or apple.get("account-id") or (apple.get("account") or {}).get("id")
        if not _registration_id(service_id) or not _registration_id(account_id):
            raise RuntimeError("Incomplete Apple Music registration")

        self.state.household_id = household_id
        self.state.service_id = str(service_id)
        self.state.account_id = str(account_id)
        self.state.integration_id = str(apple.get("integrationId") or apple.get("integration-id") or "com.apple.sonos-music")
        self.state.updated_at = int(time.time())
        return self.status()

    async def search(self, query: str, count: int = 20) -> dict[str, Any]:
        """Search Apple Music through Sonos."""
        await self._ensure_discovered()
        return await self.sonos_get(
            f"/api/content/v1/households/{self.state.household_id}/services/{self.state.service_id}/accounts/{self.state.account_id}/search?query={quote(query)}&count={count}"
        )

    def _identity(self) -> tuple[str, str, str]:
        return self.state.household_id, self.state.service_id, self.state.account_id

    async def stop_library(self) -> None:
        """Drop all personal data on unload, account change or reauthentication."""
        task, self._worker = self._worker, None
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._index.clear()
        self._folders.clear()
        self._owner = None
        self._expires = self._resume = 0.0

    async def prepare_library(self) -> None:
        """Start one shared fill. Never wait for a remote page on the catalog path."""
        owner = self._identity()
        if not all(owner):
            return  # Catalog discovery will populate the account for the next request.
        now = time.monotonic()
        if self._owner != owner or now >= self._expires:
            await self.stop_library()
            self._owner = owner
            self._expires = now + _LIBRARY_TTL
            self._folders = [(folder, 0) for folder in _LIBRARY_FOLDERS]
        if not self._folders or len(self._index) >= _LIBRARY_LIMIT or now < self._resume:
            return
        if not self._worker or self._worker.done():
            self._resume = now + _LIBRARY_PAUSE
            self._worker = asyncio.create_task(self._fill_library(), name="Sonos Web Bridge library")

    async def _fill_library(self) -> None:
        """Round-robin folders, advancing only after a successful page."""
        try:
            async with asyncio.timeout(_LIBRARY_SECONDS):
                for _ in range(_LIBRARY_PAGES):
                    if not self._folders or len(self._index) >= _LIBRARY_LIMIT:
                        break
                    folder, offset = self._folders[0]
                    payload = await self.library_resources(folder, offset, 100)
                    if self._identity() != self._owner:
                        return
                    items = payload.get("items")
                    if not isinstance(items, list):
                        raise TypeError("Invalid library page")
                    end = offset + len(items)
                    total = int(payload.get("total") or end)
                    page = [
                        _index_entry(item)
                        for item in items[: _LIBRARY_LIMIT - len(self._index)]
                        if isinstance(item, dict)
                    ]
                    self._index.extend(page)
                    self._folders.pop(0)
                    if items and end < total:
                        self._folders.append((folder, end))
        except TimeoutError:
            _LOGGER.debug("Library search budget reached")
        except (ClientError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as err:
            # An optional library failure must never trigger a login or lose catalog results.
            _LOGGER.warning("Library search paused (%s)", type(err).__name__)

    async def library_search(self, query: str, count: int, *, wait: bool = True) -> dict[str, Any]:
        """Match compact in-memory metadata. Only follow-up requests wait for the worker."""
        task = self._worker
        if wait and task and not task.done():
            # A cancelled caller must not cancel work shared by other searches.
            # An unload can cancel the worker itself while we are waiting.
            await asyncio.wait({task})
        tokens = query.casefold().split()
        matches = []
        if tokens and self._owner == self._identity() and time.monotonic() < self._expires:
            for n, (text, item) in enumerate(self._index):
                if all(token in text for token in tokens):
                    matches.append(item)
                    if len(matches) >= count:
                        break
                if n and n % 512 == 0:
                    await asyncio.sleep(0)
                    if self._identity() != self._owner or self._worker is not task:
                        return {"items": [], "total": 0}
        return {"items": matches, "total": len(matches)}

    async def library_tracks(self, offset: int = 0, count: int = 100) -> dict[str, Any]:
        """Browse Apple Music library tracks through Sonos."""
        return await self.library_resources("libraryfolder:f.3", offset, count)

    async def library_resources(self, object_id: str, offset: int = 0, count: int = 100) -> dict[str, Any]:
        """Browse Apple Music library resources through Sonos."""
        await self._ensure_discovered()
        path = _library_resource_path(self.state.household_id, self.state.service_id, self.state.account_id, object_id, offset, count)
        return await self.sonos_get(path)

    async def playback_uri(self, media_content_id: str) -> str:
        """Return a Sonos playback URI for a Sonos content media id."""
        await self._ensure_discovered()
        return _playback_uri(media_content_id, self.state.account_id)

    async def sonos_get(self, path: str) -> Any:
        """GET JSON from play.sonos.com with the stored session."""
        url = f"{PLAY_SONOS_BASE}{path}"
        # The Sonos gateway sometimes times out even with a valid session.
        # Retry only this read, never the credential POST or a playback command.
        for attempt in range(len(_GET_RETRY_DELAYS) + 1):
            if self.needs_refresh(0):
                raise SonosAuthenticationError("Missing or expired Sonos session")
            response = await self._fetch(url, headers={"Accept": "application/json"})
            status = response.status
            if 200 <= status < 300:
                return await _response_json(response)
            response.release()
            if status in (401, 403) or (300 <= status < 400 and _login_redirect(response.headers.get("Location", ""))):
                raise SonosAuthenticationError("Sonos session rejected")
            if status not in (500, 502, 503, 504) or attempt == len(_GET_RETRY_DELAYS) or "Retry-After" in response.headers:
                raise RuntimeError(f"Sonos Web API returned HTTP {status}")
            await asyncio.sleep(_GET_RETRY_DELAYS[attempt])

    def needs_refresh(self, threshold_seconds: int) -> bool:
        """Return true when the session is missing or close to expiring."""
        expires_at = self.state.session_expires_at
        return not expires_at or expires_at - int(time.time()) <= threshold_seconds

    def status(self) -> dict[str, Any]:
        """Return non-secret status."""
        return {
            "authenticated": not self.needs_refresh(0) and all(self._identity()),
            "session_expires_at": self.state.session_expires_at,
            "household_present": bool(self.state.household_id),
            "apple_music": {
                "serviceId": self.state.service_id,
                "accountId": self.state.account_id,
                "integrationId": self.state.integration_id,
            },
        }

    async def _ensure_discovered(self) -> None:
        if self.needs_refresh(0):
            raise SonosAuthenticationError("Missing or expired Sonos session")
        if not self.state.household_id or not self.state.service_id or not self.state.account_id:
            await self.discover()

    async def _nextauth_csrf(self) -> str:
        response = await self._fetch("https://play.sonos.com/api/auth/csrf", headers={"Accept": "application/json"})
        payload = await response.json()
        csrf = payload.get("csrfToken")
        if not csrf:
            raise RuntimeError("Could not get NextAuth CSRF token")
        return str(csrf)

    async def _complete_okta_authn(self, base_url: str, redirect_uri: str, body: dict[str, Any]) -> None:
        for _ in range(5):
            next_link = body.get("_links", {}).get("next", {})
            href = next_link.get("href")
            method = (next_link.get("hints", {}).get("allow") or ["POST"])[0]
            if body.get("sessionToken"):
                query = urlencode({"token": body["sessionToken"], "redirectUrl": redirect_uri})
                final, _ = await self._follow_redirects(f"{base_url}/login/sessionCookieRedirect?{query}")
                final.release()
                return
            if body.get("status") != "SUCCESS" or not href or not body.get("stateToken"):
                break
            if urlsplit(href).hostname != "login.sonos.com" or method not in ("GET", "POST"):
                raise RuntimeError("Unexpected Sonos sign-in step")
            response = await self._fetch(
                href,
                method=method,
                headers={"Accept": "application/json", "Content-Type": "application/json", "Origin": base_url},
                json_data={"stateToken": body["stateToken"]} if method != "GET" else None,
            )
            if 300 <= response.status < 400:
                location = response.headers.get("Location")
                response.release()
                if location:
                    final, _ = await self._follow_redirects(urljoin(href, location))
                    final.release()
                    return
                break
            body = await _response_json(response)
        raise SonosAuthenticationError("Sonos sign-in did not complete automatically")

    async def _follow_redirects(self, url: str) -> tuple[ClientResponse, str]:
        response = await self._fetch(url)
        for _ in range(30):
            if not 300 <= response.status < 400:
                return response, url
            location = response.headers.get("Location")
            if not location:
                return response, url
            response.release()
            url = urljoin(url, location)
            response = await self._fetch(url)
        response.release()
        raise RuntimeError("Too many Sonos sign-in redirects")

    async def _fetch(
        self,
        url: str,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        json_data: dict[str, Any] | None = None,
    ) -> ClientResponse:
        target = urlsplit(url)
        if target.scheme != "https" or target.netloc not in _SONOS_HOSTS:
            raise RuntimeError("Unexpected Sonos sign-in destination")
        request_headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
            **(headers or {}),
        }
        cookie = self._cookie_header(url)
        if cookie:
            request_headers["Cookie"] = cookie
        response = await self._session.request(method, url, headers=request_headers, data=data, json=json_data, allow_redirects=False)
        # A gateway error must not clear the cookie used by the next attempt.
        if response.status < 400:
            self._store_cookies(response, url)
        return response

    def _cookie_header(self, url: str) -> str:
        parsed = URL(url)
        now = int(time.time())
        matching = []
        for cookie in self.state.cookies:
            if cookie.expires and cookie.expires <= now:
                continue
            if parsed.host != cookie.domain and not str(parsed.host).endswith(f".{cookie.domain}"):
                continue
            if not parsed.path.startswith(cookie.path):
                continue
            matching.append(f"{cookie.name}={cookie.value}")
        return "; ".join(matching)

    def _store_cookies(self, response: ClientResponse, url: str) -> None:
        host = str(URL(url).host)
        for name, morsel in response.cookies.items():
            domain = (morsel["domain"] or host).lstrip(".")
            path = morsel["path"] or "/"
            expires = _cookie_expires(morsel["expires"], morsel["max-age"])
            self.state.cookies = [cookie for cookie in self.state.cookies if not (cookie.name == name and cookie.domain == domain and cookie.path == path)]
            if expires == 0:
                continue
            self.state.cookies.append(SonosCookie(name=name, value=morsel.value, domain=domain, path=path, expires=expires))


async def _response_json(response: ClientResponse) -> Any:
    text = await response.text()
    if not text.strip():
        return {}
    return json.loads(text)


def _registration_id(value: Any) -> str:
    """Older versions could persist the string 'None' for missing IDs."""
    return "" if value is None or value == "None" else str(value)


def _login_redirect(location: str) -> bool:
    target = urlsplit(urljoin(PLAY_SONOS_BASE, location))
    return target.hostname in {"login.sonos.com", "oauth.ws.sonos.com"} or (
        target.hostname == "play.sonos.com"
        and (target.path.rstrip("/").endswith("/login") or target.path.startswith("/api/auth/signin"))
    )


def _extract_okta_data(html: str) -> dict[str, str]:
    state_token = _extract_jsonish_value(html, "stateToken")
    redirect_uri = _extract_jsonish_value(html, "redirectUri")
    base_url = _extract_jsonish_value(html, "baseUrl") or LOGIN_SONOS_BASE
    if base_url.rstrip("/") != LOGIN_SONOS_BASE:
        raise RuntimeError("Unexpected Sonos sign-in origin")
    if not state_token or not redirect_uri:
        raise RuntimeError("Could not extract Okta stateToken/redirectUri")
    return {"state_token": state_token, "redirect_uri": redirect_uri, "base_url": LOGIN_SONOS_BASE}


def _items_from_response(response: Any, collection_key: str) -> list[Any]:
    if isinstance(response, list):
        return response
    if isinstance(response, dict):
        items = response.get("items") or response.get(collection_key)
        if isinstance(items, list):
            return items
    return []


def _library_resource_path(household_id: str, service_id: str, account_id: str, object_id: str, offset: int, count: int) -> str:
    object_id = _normalized_object_id(object_id)
    encoded_object_id = quote(object_id, safe="")
    base = f"/api/content/v2/households/{household_id}/services/{service_id}/accounts/{account_id}"
    query = f"count={count}&offset={offset}&filterExplicit=false&muse2=true"
    if object_id == "root":
        return f"{base}/containers/root/resources?{query}"
    if object_id.startswith("browseview"):
        return f"{base}/containers/{encoded_object_id}/resources?{query}"
    if object_id in {"libraryfolder:f.1", "libraryfolder:f.2", "libraryfolder:f.3", "libraryfolder:f.4"}:
        return f"{base}/playlists/{encoded_object_id}/resources?{query}"
    return f"{base}/{_collection_for_object_id(object_id)}/{encoded_object_id}/browse?{query}"


def _collection_for_object_id(object_id: str) -> str:
    object_id = _normalized_object_id(object_id)
    if object_id.startswith("browseview"):
        return "containers"
    if object_id.startswith("libraryartist:"):
        return "artists"
    if object_id.startswith(("libraryalbum:", "album:")):
        return "albums"
    if object_id.startswith("libraryfolder:"):
        return "containers"
    return "playlists"


def _normalized_object_id(object_id: str) -> str:
    return object_id.replace("%3A", ":").replace("%3a", ":")


def _index_entry(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Retain just the fields used for search, presentation and playback."""
    searchable = [
        str(item.get("title") or ""),
        str(item.get("name") or ""),
        str(item.get("subtitle") or ""),
        str(item.get("summary", {}).get("content") if isinstance(item.get("summary"), dict) else ""),
    ]
    artists = item.get("artists")
    if isinstance(artists, list):
        searchable.extend(str(artist.get("name") or "") for artist in artists if isinstance(artist, dict))
    haystack = " ".join(searchable).casefold()
    compact = {key: item[key] for key in ("title", "name", "subtitle", "type", "objectId", "id") if key in item}
    resource = item.get("resource")
    if isinstance(resource, dict):
        compact["resource"] = {key: resource[key] for key in ("id", "type") if key in resource}
    if not compact.get("subtitle"):
        if isinstance(artists, list) and artists:
            compact["subtitle"] = ", ".join(str(a["name"]) for a in artists if isinstance(a, dict) and a.get("name"))
        elif isinstance(item.get("summary"), dict):
            compact["subtitle"] = item["summary"].get("content") or ""
    images = item.get("images")
    if isinstance(images, list) and images and isinstance(images[0], dict):
        images = {"tile1x1": images[0].get("url")}
    if isinstance(images, dict) and images.get("tile1x1"):
        compact["images"] = {"tile1x1": images["tile1x1"]}
    return haystack, compact


def _playback_uri(media_content_id: str, account_id: str) -> str:
    object_id = _track_object_id(media_content_id)
    encoded_object_id = quote(object_id, safe=".").replace("%3A", "%3a")
    return f"x-sonos-http:{encoded_object_id}.mp4?sid={APPLE_MUSIC_LEGACY_SID}&flags=8232&sn={account_id}"


def _track_object_id(media_content_id: str) -> str:
    value = media_content_id.strip()
    if value.startswith("media-source://"):
        value = value.rsplit("/", 1)[-1]
    value = _decode_quoted(value)
    if value.startswith("track/"):
        value = value.removeprefix("track/")
    value = _decode_quoted(value)
    if value.startswith("srn:content:audio:track:"):
        value = value.removeprefix("srn:content:audio:track:").split("#", 1)[0]
    value = _decode_quoted(value)
    if not value:
        raise RuntimeError("Missing Sonos track id")
    if not value.startswith(("librarytrack:", "song:")):
        raise RuntimeError(f"Unsupported Sonos media id for playback: {value.split(':', 1)[0]}")
    return value


def _decode_quoted(value: str) -> str:
    previous = value
    for _ in range(3):
        decoded = _normalized_object_id(unquote(previous))
        if decoded == previous:
            return decoded
        previous = decoded
    return previous


def _extract_jsonish_value(text: str, key: str) -> str:
    match = re.search(r'"' + re.escape(key) + r'"\s*:\s*"([^"]+)"', text)
    return _unescape_js(match.group(1)) if match else ""


def _unescape_js(value: str) -> str:
    return bytes(value.replace("\\x", "\\u00"), "utf-8").decode("unicode_escape")


def _cookie_expires(expires: str, max_age: str) -> int | None:
    if max_age:
        try:
            seconds = int(max_age)
        except ValueError:
            seconds = 0
        return 0 if seconds <= 0 else int(time.time()) + seconds
    if expires:
        try:
            return int(parsedate_to_datetime(expires).timestamp())
        except (TypeError, ValueError, AttributeError):
            _LOGGER.debug("Could not parse cookie expiry %s", expires)
    return None
