"""Neighbours' tile pictures, fetched by Home Assistant and served locally.

A property may set a picture for its tile, as an https URL. If each
household's browser loaded that URL itself, whoever hosts the image would see
every neighbour's IP address and every time they open the dashboard. So no
browser is ever given the URL. This instance fetches the image once, keeps a
copy on disk, and the dashboard is given a local path to that copy.

The URL is still another household's data, and now this Home Assistant is the
one connecting to it, from inside the home network. The fetch is therefore
locked down:

- https only, no credentials in the URL
- every address the host resolves to must be a public one, checked by the
  resolver the connection itself uses, so a name cannot pass the check and then
  connect somewhere else
- redirects are followed by hand, a few at most, each one checked the same way
- one megabyte at most, a short timeout, and the bytes must really be a JPEG,
  PNG, GIF or WebP whatever the server claims

Anything that fails leaves the tile on its icon.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import shutil
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp import hdrs, web
from aiohttp.abc import AbstractResolver, ResolveResult
from homeassistant.components.http import KEY_AUTHENTICATED, HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.util.ssl import client_context

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

MAX_PICTURE_BYTES = 1024 * 1024
FETCH_TIMEOUT = 15
MAX_REDIRECTS = 3
# A neighbour who keeps changing their picture gets one fetch per this many
# seconds, not one per change.
MIN_FETCH_INTERVAL = 60
# A URL that failed is left alone for this long, or until a restart.
RETRY_FAILED_AFTER = 6 * 60 * 60

PICTURE_URL_BASE = f"/api/{DOMAIN}/picture"
_VIEW_KEY = f"{DOMAIN}_picture_view_registered"
_INDEX_FILE = "index.json"

_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class PictureError(Exception):
    """A picture could not be fetched, or should not be."""


# ----------------------------------------------------------------------
# What may be fetched
# ----------------------------------------------------------------------


def is_public_address(value: str) -> bool:
    """True only for an address on the public internet.

    Private ranges, loopback, link-local (which includes the cloud metadata
    address), carrier NAT, multicast and anything reserved are all refused.
    """
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        # An IPv4 address dressed as IPv6 is judged as the IPv4 address it is.
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif address in _NAT64:
            address = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return address.is_global and not address.is_multicast


def validate_picture_url(url: str) -> None:
    """Raise PictureError unless this is a plain https URL to a public host."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018  raises ValueError on a nonsense port
    except ValueError as err:
        raise PictureError("not a valid URL") from err
    if parts.scheme != "https":
        raise PictureError("only https is fetched")
    if not host:
        raise PictureError("no host")
    if parts.username is not None or parts.password is not None:
        raise PictureError("credentials in the URL")
    # A literal address never goes through the resolver, so it is checked here.
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return
    if not is_public_address(host):
        raise PictureError("not a public address")


class PublicOnlyResolver(AbstractResolver):
    """Resolve a name, and refuse it if any answer is not a public address.

    This is the resolver the connection uses, so what is checked is exactly
    what gets connected to. Checking the name first and connecting afterwards
    would let a hostile DNS server answer differently the second time.
    """

    def __init__(self, inner: AbstractResolver | None = None) -> None:
        self._inner = inner or aiohttp.resolver.DefaultResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        results = await self._inner.resolve(host, port, family)
        if not results:
            raise OSError(f"{host} did not resolve")
        for result in results:
            if not is_public_address(result["host"]):
                raise OSError(f"{host} resolves to an address that is not public")
        return results

    async def close(self) -> None:
        await self._inner.close()


def sniff_image_type(data: bytes) -> str | None:
    """The image type the bytes really are, or None.

    The server's Content-Type is not trusted for this: the file is later
    served from this Home Assistant's own origin, so it must be an image and
    nothing else. SVG is left out on purpose, since it can carry script.
    """
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


# ----------------------------------------------------------------------
# The fetch
# ----------------------------------------------------------------------


async def download_picture(
    session: aiohttp.ClientSession,
    url: str,
    *,
    validate: Callable[[str], None] = validate_picture_url,
) -> tuple[bytes, str]:
    """Fetch one picture through the given session. Returns (bytes, type)."""
    for _hop in range(MAX_REDIRECTS + 1):
        validate(url)
        async with session.get(
            url,
            allow_redirects=False,
            headers={
                hdrs.ACCEPT: "image/jpeg, image/png, image/webp, image/gif",
                # Asked for uncompressed, and refused below if compressed
                # anyway, so a small download cannot unpack into a huge one.
                hdrs.ACCEPT_ENCODING: "identity",
                hdrs.USER_AGENT: "HomeAssistant-NeighbourhoodWatch",
            },
        ) as response:
            if response.status in (301, 302, 303, 307, 308):
                location = response.headers.get(hdrs.LOCATION)
                if not location:
                    raise PictureError("redirect with no destination")
                url = urljoin(url, location)
                continue
            if response.status != 200:
                raise PictureError(f"HTTP {response.status}")

            declared = response.headers.get(hdrs.CONTENT_TYPE, "")
            if not declared.lower().startswith("image/"):
                raise PictureError("not served as an image")
            encoding = response.headers.get(hdrs.CONTENT_ENCODING, "identity")
            if encoding.lower() not in ("", "identity"):
                raise PictureError("compressed response")
            length = response.content_length
            if length is not None and length > MAX_PICTURE_BYTES:
                raise PictureError("larger than 1 MB")

            body = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                body.extend(chunk)
                if len(body) > MAX_PICTURE_BYTES:
                    raise PictureError("larger than 1 MB")

            content_type = sniff_image_type(bytes(body))
            if content_type is None:
                raise PictureError("not a JPEG, PNG, GIF or WebP image")
            return bytes(body), content_type

    raise PictureError("too many redirects")


async def async_fetch_picture(
    url: str, *, resolver: AbstractResolver | None = None
) -> tuple[bytes, str]:
    """Fetch a neighbour's picture safely. Raises PictureError on any failure.

    A session of its own, used once: no cookies, no proxy settings from the
    environment, no connection reuse, and a resolver that only accepts public
    addresses.
    """
    validate_picture_url(url)
    try:
        async with asyncio.timeout(FETCH_TIMEOUT):
            connector = aiohttp.TCPConnector(
                resolver=PublicOnlyResolver(resolver),
                ssl=client_context(),
                use_dns_cache=False,
                force_close=True,
            )
            async with aiohttp.ClientSession(
                connector=connector,
                cookie_jar=aiohttp.DummyCookieJar(),
                auto_decompress=False,
                trust_env=False,
            ) as session:
                return await download_picture(session, url)
    except TimeoutError as err:
        raise PictureError("timed out") from err
    except (aiohttp.ClientError, OSError) as err:
        raise PictureError(str(err) or type(err).__name__) from err


# ----------------------------------------------------------------------
# The cache
# ----------------------------------------------------------------------


@dataclass(slots=True)
class PictureRecord:
    """One cached picture."""

    url: str
    key: str
    token: str
    content_type: str


def _key_for(property_id: str) -> str:
    """A file and path safe name for a property id, which is remote data."""
    return hashlib.sha256(property_id.encode()).hexdigest()[:32]


Fetcher = Callable[[str], Awaitable[tuple[bytes, str]]]


class PictureCache:
    """The pictures of one hood's properties, on disk, for one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        on_change: Callable[[], None],
        *,
        fetcher: Fetcher | None = None,
    ) -> None:
        self.hass = hass
        self._entry = entry
        self._on_change = on_change
        self._fetcher = fetcher
        self._dir = picture_dir(hass, entry.entry_id)

        self._records: dict[str, PictureRecord] = {}
        # The URL each property currently asks for. A cached copy is only
        # shown while it is the copy of that URL.
        self._wanted: dict[str, str] = {}
        self._failed: dict[str, tuple[str, float]] = {}
        self._last_fetch: dict[str, float] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._save_lock = asyncio.Lock()
        self._stopped = False

    # -- lifecycle ------------------------------------------------------

    async def async_load(self) -> None:
        """Read what is already on disk, so a restart fetches nothing."""
        self._records = await self.hass.async_add_executor_job(self._read_index)

    async def async_stop(self) -> None:
        self._stopped = True
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    # -- what the entities and the view read -----------------------------

    def local_url(self, property_id: str) -> str | None:
        """The local path of a property's picture, or None to use the icon."""
        record = self._records.get(property_id)
        if record is None or self._wanted.get(property_id) != record.url:
            return None
        return (
            f"{PICTURE_URL_BASE}/{self._entry.entry_id}/{record.key}"
            f"?token={record.token}"
        )

    def record_for_key(self, key: str) -> PictureRecord | None:
        for record in self._records.values():
            if hmac.compare_digest(record.key, key):
                return record
        return None

    def path_for(self, record: PictureRecord) -> Path:
        return self._dir / record.key

    # -- what the coordinator tells it -----------------------------------

    @callback
    def async_want(self, property_id: str, url: str | None) -> None:
        """A property's picture URL, as last heard from the relay."""
        if not url:
            self._wanted.pop(property_id, None)
            return
        self._wanted[property_id] = url
        if self._stopped or not self._needs_fetch(property_id):
            return
        task = self._tasks.get(property_id)
        if task is not None and not task.done():
            # The running worker re-checks what is wanted when it finishes.
            return
        self._tasks[property_id] = self._entry.async_create_background_task(
            self.hass, self._worker(property_id), f"{DOMAIN}_picture_{property_id}"
        )

    @callback
    def async_forget(self, property_id: str) -> None:
        """A property left the hood. Drop its picture."""
        self._wanted.pop(property_id, None)
        self._failed.pop(property_id, None)
        self._last_fetch.pop(property_id, None)
        task = self._tasks.pop(property_id, None)
        if task is not None:
            task.cancel()
        record = self._records.pop(property_id, None)
        if record is not None:
            self._on_change()
            self._entry.async_create_background_task(
                self.hass, self._async_save(remove=record.key), f"{DOMAIN}_picture_index"
            )

    @callback
    def async_prune(self, keep: set[str]) -> None:
        """Drop every picture whose property is not in the hood any more."""
        for property_id in (set(self._records) | set(self._wanted)) - keep:
            self.async_forget(property_id)

    # -- internals -------------------------------------------------------

    def _needs_fetch(self, property_id: str) -> bool:
        url = self._wanted.get(property_id)
        if not url:
            return False
        record = self._records.get(property_id)
        if record is not None and record.url == url:
            return False
        failed = self._failed.get(property_id)
        if (
            failed is not None
            and failed[0] == url
            and time.monotonic() - failed[1] < RETRY_FAILED_AFTER
        ):
            return False
        return True

    async def _worker(self, property_id: str) -> None:
        """Fetch what a property wants, until what is cached is what it wants."""
        while not self._stopped and self._needs_fetch(property_id):
            last = self._last_fetch.get(property_id)
            if last is not None:
                wait = MIN_FETCH_INTERVAL - (time.monotonic() - last)
                if wait > 0:
                    await asyncio.sleep(wait)
                    continue
            url = self._wanted[property_id]
            self._last_fetch[property_id] = time.monotonic()
            try:
                fetch = self._fetcher or async_fetch_picture
                data, content_type = await fetch(url)
            except PictureError as err:
                # Never the URL at a level that reaches the default log: it is
                # a neighbour's, and may say something about them.
                _LOGGER.info(
                    "Picture for property %s was not used (%s), showing its icon",
                    property_id,
                    err,
                )
                _LOGGER.debug("The picture URL was %s", url)
                self._failed[property_id] = (url, time.monotonic())
                continue
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error fetching a tile picture")
                self._failed[property_id] = (url, time.monotonic())
                continue

            if self._stopped or property_id not in self._wanted:
                return
            record = PictureRecord(
                url=url,
                key=_key_for(property_id),
                # New with every picture, so a browser never shows a stale one.
                token=secrets.token_hex(16),
                content_type=content_type,
            )
            try:
                await self.hass.async_add_executor_job(
                    self._write_picture, record, data
                )
            except OSError:
                _LOGGER.exception("Could not store a tile picture")
                self._failed[property_id] = (url, time.monotonic())
                continue
            self._records[property_id] = record
            self._failed.pop(property_id, None)
            await self._async_save()
            self._on_change()

    async def _async_save(self, remove: str | None = None) -> None:
        """Write the index, one writer at a time so the newest state lands last."""
        async with self._save_lock:
            snapshot = {pid: asdict(record) for pid, record in self._records.items()}
            await self.hass.async_add_executor_job(self._write_index, snapshot, remove)

    # -- disk, always in the executor ------------------------------------

    def _read_index(self) -> dict[str, PictureRecord]:
        try:
            raw = json.loads((self._dir / _INDEX_FILE).read_text())
        except (OSError, ValueError):
            return {}
        records: dict[str, PictureRecord] = {}
        if not isinstance(raw, dict):
            return records
        for property_id, item in raw.items():
            try:
                record = PictureRecord(
                    url=str(item["url"]),
                    key=_key_for(property_id),
                    token=str(item["token"]),
                    content_type=str(item["content_type"]),
                )
            except (KeyError, TypeError):
                continue
            if (self._dir / record.key).is_file():
                records[property_id] = record
        # Anything else in the folder is left over from an interrupted write.
        keep = {record.key for record in records.values()} | {_INDEX_FILE}
        for path in self._dir.iterdir():
            if path.name not in keep:
                with contextlib.suppress(OSError):
                    path.unlink()
        return records

    def _write_picture(self, record: PictureRecord, data: bytes) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        _atomic_write(self._dir / record.key, data)

    def _write_index(
        self, snapshot: dict[str, dict[str, str]], remove: str | None = None
    ) -> None:
        if not self._dir.is_dir():
            return
        _atomic_write(self._dir / _INDEX_FILE, json.dumps(snapshot).encode())
        if remove is not None and remove not in {i["key"] for i in snapshot.values()}:
            with contextlib.suppress(OSError):
                (self._dir / remove).unlink()


def _atomic_write(path: Path, data: bytes) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def picture_dir(hass: HomeAssistant, entry_id: str) -> Path:
    return Path(hass.config.path(".storage", f"{DOMAIN}_pictures", entry_id))


async def async_remove_pictures(hass: HomeAssistant, entry_id: str) -> None:
    """Delete an entry's cached pictures when the entry itself is deleted."""
    await hass.async_add_executor_job(
        lambda: shutil.rmtree(picture_dir(hass, entry_id), ignore_errors=True)
    )


# ----------------------------------------------------------------------
# Serving
# ----------------------------------------------------------------------


class NWPictureView(HomeAssistantView):
    """Serve a cached tile picture to this Home Assistant's own users.

    A picture is drawn as a CSS background or an <img>, and neither can send
    Home Assistant's login token. So, like the camera and image proxies, the
    path carries a random token of its own. That path only ever appears in
    entity attributes, which only a logged-in user can read. A normal logged-in
    request is accepted too.
    """

    url = PICTURE_URL_BASE + "/{entry_id}/{key}"
    name = f"api:{DOMAIN}:picture"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, entry_id: str, key: str) -> web.Response:
        coordinator = self.hass.data.get(DOMAIN, {}).get(entry_id)
        cache: PictureCache | None = getattr(coordinator, "pictures", None)
        record = cache.record_for_key(key) if cache is not None else None

        token = request.query.get("token", "")
        authenticated = request[KEY_AUTHENTICATED] or (
            record is not None and hmac.compare_digest(record.token, token)
        )
        if not authenticated:
            if hdrs.AUTHORIZATION in request.headers:
                raise web.HTTPUnauthorized
            # No login was attempted, only an old picture path re-requested by
            # a tab left open. 403, so it is not counted as a failed login.
            raise web.HTTPForbidden
        if cache is None or record is None:
            raise web.HTTPNotFound

        path = cache.path_for(record)
        try:
            body = await self.hass.async_add_executor_job(path.read_bytes)
        except OSError as err:
            raise web.HTTPNotFound from err

        return web.Response(
            body=body,
            content_type=record.content_type,
            headers={
                # The token changes whenever the picture does.
                hdrs.CACHE_CONTROL: "private, max-age=604800",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )


@callback
def async_register_picture_view(hass: HomeAssistant) -> None:
    """Register the view once per Home Assistant run."""
    if hass.data.get(_VIEW_KEY):
        return
    hass.data[_VIEW_KEY] = True
    hass.http.register_view(NWPictureView(hass))


def local_picture_url(coordinator: Any, property_id: str) -> str | None:
    """The only picture value an entity may expose: a local path, or None."""
    cache: PictureCache | None = getattr(coordinator, "pictures", None)
    return cache.local_url(property_id) if cache is not None else None
