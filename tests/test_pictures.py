"""Tile pictures: fetched by Home Assistant, never by a browser.

Nothing here leaves the machine. The download tests talk to a server started
on 127.0.0.1 for the test, and the test plugin blocks every other address.
"""

import shutil
import socket
import subprocess
from pathlib import Path
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import web
from pytest_homeassistant.common import MockConfigEntry

from custom_components.neighbourhood_watch import pictures
from custom_components.neighbourhood_watch.const import DOMAIN
from custom_components.neighbourhood_watch.pictures import (
    MAX_PICTURE_BYTES,
    PictureError,
    PublicOnlyResolver,
    async_fetch_picture,
    download_picture,
    is_public_address,
    picture_dir,
    sniff_image_type,
    validate_picture_url,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
REMOTE = "https://pictures.example/family.jpg"
BASE_JS = (
    Path(__file__).resolve().parents[1]
    / "custom_components" / "neighbourhood_watch" / "www" / "nw-base.js"
)


# ----------------------------------------------------------------------
# What may be fetched
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1", "10.0.0.5", "172.16.3.4", "192.168.1.2", "169.254.169.254",
        "100.64.0.1", "0.0.0.0", "224.0.0.1", "::1", "fe80::1", "fc00::1",
        "::ffff:127.0.0.1", "::ffff:192.168.1.2", "64:ff9b::7f00:1", "ff0e::1",
        "fe80::1%eth0", "not an address", "",
    ],
)
def test_addresses_that_are_refused(address):
    assert is_public_address(address) is False


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", "2606:4700::1111", "::ffff:8.8.8.8"])
def test_public_addresses_are_allowed(address):
    assert is_public_address(address) is True


@pytest.mark.parametrize(
    "url",
    [
        "http://pictures.example/a.jpg",
        "ftp://pictures.example/a.jpg",
        "file:///etc/passwd",
        "https:///a.jpg",
        "https://user:pass@pictures.example/a.jpg",
        "https://127.0.0.1/a.jpg",
        "https://192.168.1.2:8123/api/camera_proxy/camera.x",
        "https://[::1]/a.jpg",
        "https://169.254.169.254/latest/meta-data/",
        "https://pictures.example:notaport/a.jpg",
    ],
)
def test_urls_that_are_refused(url):
    with pytest.raises(PictureError):
        validate_picture_url(url)


def test_a_plain_https_url_is_accepted():
    validate_picture_url(REMOTE)
    validate_picture_url("https://8.8.8.8/a.jpg")


class _FakeResolver(aiohttp.abc.AbstractResolver):
    def __init__(self, *addresses):
        self.addresses = addresses
        self.asked = []

    async def resolve(self, host, port=0, family=socket.AF_INET):
        self.asked.append(host)
        return [
            {"hostname": host, "host": a, "port": port, "family": family, "proto": 0, "flags": 0}
            for a in self.addresses
        ]

    async def close(self):
        pass


async def test_resolver_passes_a_public_name():
    resolver = PublicOnlyResolver(_FakeResolver("8.8.8.8"))
    assert [r["host"] for r in await resolver.resolve("pictures.example", 443)] == ["8.8.8.8"]


@pytest.mark.parametrize(
    "addresses", [("192.168.1.2",), ("127.0.0.1",), ("8.8.8.8", "10.0.0.1"), ()]
)
async def test_resolver_refuses_a_name_with_any_private_answer(addresses):
    resolver = PublicOnlyResolver(_FakeResolver(*addresses))
    with pytest.raises(OSError):
        await resolver.resolve("sneaky.example", 443)


async def test_a_name_that_resolves_to_the_home_network_is_never_connected_to():
    """The whole fetch, with DNS answering with a private address."""
    inner = _FakeResolver("127.0.0.1")
    with pytest.raises(PictureError) as caught:
        await async_fetch_picture("https://sneaky.example/a.jpg", resolver=inner)
    assert inner.asked == ["sneaky.example"]
    # Refused by the resolver, not by a failed connection attempt.
    causes, err = [], caught.value
    while err is not None:
        causes.append(str(err))
        err = err.__cause__
    assert any("not public" in cause for cause in causes), causes


async def test_a_literal_private_address_is_refused_before_any_connection():
    inner = _FakeResolver("8.8.8.8")
    with pytest.raises(PictureError):
        await async_fetch_picture("https://192.168.1.2/a.jpg", resolver=inner)
    assert inner.asked == []


def test_the_bytes_decide_the_type():
    assert sniff_image_type(PNG) == "image/png"
    assert sniff_image_type(JPEG) == "image/jpeg"
    assert sniff_image_type(b"GIF89a....") == "image/gif"
    assert sniff_image_type(b"RIFF\x10\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert sniff_image_type(b"<svg xmlns='http://www.w3.org/2000/svg'/>") is None
    assert sniff_image_type(b"<html><script>alert(1)</script>") is None
    assert sniff_image_type(b"") is None


# ----------------------------------------------------------------------
# The download, against a server on 127.0.0.1
# ----------------------------------------------------------------------


@pytest.fixture
async def origin(aiohttp_server, socket_enabled):
    """A local stand-in for a picture host, and a validator that allows it."""
    hits = []

    def respond(body, content_type="image/png", **headers):
        async def handler(request):
            hits.append(request.path)
            return web.Response(body=body, content_type=content_type, headers=headers)
        return handler

    async def redirect(request):
        hits.append(request.path)
        raise web.HTTPFound(request.query["to"])

    async def chunked_forever(request):
        hits.append(request.path)
        response = web.StreamResponse(headers={"Content-Type": "image/png"})
        await response.prepare(request)
        await response.write(PNG)
        for _ in range(40):
            await response.write(b"\x00" * 64 * 1024)
        return response

    app = web.Application()
    app.router.add_get("/ok.png", respond(PNG))
    app.router.add_get("/ok.jpg", respond(JPEG, "image/jpeg"))
    app.router.add_get("/page", respond(b"<html>hello</html>", "text/html"))
    app.router.add_get("/liar.png", respond(b"<html><script>1</script></html>"))
    app.router.add_get("/svg", respond(b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml"))
    app.router.add_get("/big.png", respond(PNG + b"\x00" * MAX_PICTURE_BYTES))
    app.router.add_get("/gzip.png", respond(PNG, **{"Content-Encoding": "gzip"}))
    app.router.add_get("/endless.png", chunked_forever)
    app.router.add_get("/missing", respond(b"", "image/png"))
    app.router.add_get("/redirect", redirect)
    server = await aiohttp_server(app)
    base = f"http://127.0.0.1:{server.port}"

    def validate(url):
        # The real rules, except that this one test server is allowed.
        if not url.startswith(base + "/"):
            validate_picture_url(url)

    class Origin:
        pass

    result = Origin()
    result.base = base
    result.hits = hits
    result.validate = validate
    return result


async def _download(origin, path):
    async with aiohttp.ClientSession(auto_decompress=False) as session:
        return await download_picture(session, origin.base + path, validate=origin.validate)


async def test_a_good_picture_downloads(origin):
    assert await _download(origin, "/ok.png") == (PNG, "image/png")
    assert await _download(origin, "/ok.jpg") == (JPEG, "image/jpeg")


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("/page", "not served as an image"),
        ("/liar.png", "not a JPEG"),
        ("/svg", "not a JPEG"),
        ("/big.png", "larger than 1 MB"),
        ("/endless.png", "larger than 1 MB"),
        ("/gzip.png", "compressed"),
        ("/missing", "not a JPEG"),
        ("/nothing-here", "HTTP 404"),
    ],
)
async def test_things_that_are_not_a_small_image_are_refused(origin, path, reason):
    with pytest.raises(PictureError, match=reason):
        await _download(origin, path)


async def test_a_redirect_to_another_picture_is_followed(origin):
    assert await _download(origin, "/redirect?to=/ok.png") == (PNG, "image/png")
    assert origin.hits == ["/redirect", "/ok.png"]


@pytest.mark.parametrize(
    "target",
    [
        "http://pictures.example/a.png",
        "https://192.168.1.2/a.png",
        "https://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1:8123/api/",
        "file:///etc/passwd",
    ],
)
async def test_a_redirect_to_a_refused_target_is_not_followed(origin, target):
    with pytest.raises(PictureError):
        await _download(origin, f"/redirect?to={target}")
    assert origin.hits == ["/redirect"]


async def test_a_redirect_loop_gives_up(origin):
    loop = "/redirect?to=/redirect%3Fto%3D/redirect%253Fto%253D/redirect%25253Fto%25253D/ok.png"
    with pytest.raises(PictureError, match="too many redirects"):
        await _download(origin, loop)


# ----------------------------------------------------------------------
# The integration: cache, entity attributes and the local path
# ----------------------------------------------------------------------


class _Fetcher:
    """Stands in for the network fetch and counts what was asked for."""

    def __init__(self):
        self.calls = []
        self.result = (PNG, "image/png")

    async def __call__(self, url):
        self.calls.append(url)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def fetcher():
    fake = _Fetcher()
    with (
        patch.object(pictures, "async_fetch_picture", fake),
        patch.object(pictures, "MIN_FETCH_INTERVAL", 0),
    ):
        yield fake


@pytest.fixture
async def hood(hass, relay, entry_data, fetcher, tmp_path):
    """A loaded entry whose storage is a temporary directory."""
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN, title="Alpha (testhood)", unique_id="testhood:alpha", data=entry_data
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield entry
    if entry.state.recoverable and entry.entry_id in hass.data.get(DOMAIN, {}):
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


def _bravo(**extra):
    return {"id": "bravo", "name": "Bravo", "state": "armed", "online": True, **extra}


async def _settle(hass):
    # Background tasks are not waited for by default.
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_neighbours_url_never_reaches_the_frontend(hass, relay, hood, fetcher):
    client = relay.instances[-1]
    await client.on_snapshot([_bravo(picture=REMOTE)])
    await _settle(hass)

    assert fetcher.calls == [REMOTE]
    state = hass.states.get("sensor.bravo_status")
    local = state.attributes["picture"]
    assert local.startswith(f"/api/{DOMAIN}/picture/{hood.entry_id}/")
    assert state.attributes["entity_picture"] == local
    # Nothing a browser is sent mentions the neighbour's host.
    for other in hass.states.async_all():
        assert "pictures.example" not in repr(other.as_dict())


async def test_the_local_path_serves_the_copy(hass, relay, hood, fetcher, hass_client_no_auth):
    client = relay.instances[-1]
    await client.on_snapshot([_bravo(picture=REMOTE)])
    await _settle(hass)
    local = hass.states.get("sensor.bravo_status").attributes["picture"]

    http = await hass_client_no_auth()
    response = await http.get(local)
    assert response.status == 200
    assert response.headers["Content-Type"] == "image/png"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert await response.read() == PNG

    # No token, a wrong token, another entry, another picture: nothing.
    path = local.split("?")[0]
    assert (await http.get(path)).status == 403
    assert (await http.get(path + "?token=" + "0" * 32)).status == 403
    assert (await http.get(f"/api/{DOMAIN}/picture/nope/abc?token=x")).status == 403
    assert (
        await http.get(path, headers={"Authorization": "Bearer wrong"})
    ).status == 401


async def test_a_logged_in_user_needs_no_token(hass, relay, hood, fetcher, hass_client):
    client = relay.instances[-1]
    await client.on_snapshot([_bravo(picture=REMOTE)])
    await _settle(hass)
    path = hass.states.get("sensor.bravo_status").attributes["picture"].split("?")[0]

    http = await hass_client()
    assert (await http.get(path)).status == 200
    assert (await http.get(f"/api/{DOMAIN}/picture/{hood.entry_id}/abc")).status == 404


async def test_a_failed_fetch_falls_back_to_the_icon(hass, relay, hood, fetcher):
    fetcher.result = PictureError("HTTP 404")
    client = relay.instances[-1]
    await client.on_snapshot([_bravo(picture=REMOTE)])
    await _settle(hass)

    state = hass.states.get("sensor.bravo_status")
    assert state.attributes["picture"] is None
    assert "entity_picture" not in state.attributes

    # Hearing about the same URL again does not hammer the host.
    await client.on_update(_bravo(picture=REMOTE, state="disarmed"))
    await _settle(hass)
    assert fetcher.calls == [REMOTE]


async def test_refetched_only_when_the_url_changes(hass, relay, hood, fetcher):
    client = relay.instances[-1]
    await client.on_snapshot([_bravo(picture=REMOTE)])
    await _settle(hass)
    first = hass.states.get("sensor.bravo_status").attributes["picture"]

    for state in ("disarmed", "armed", "alert"):
        await client.on_update(_bravo(picture=REMOTE, state=state))
    await client.on_snapshot([_bravo(picture=REMOTE)])
    await _settle(hass)
    assert fetcher.calls == [REMOTE]
    assert hass.states.get("sensor.bravo_status").attributes["picture"] == first

    changed = "https://pictures.example/new.jpg"
    fetcher.result = (JPEG, "image/jpeg")
    await client.on_update(_bravo(picture=changed))
    await _settle(hass)
    assert fetcher.calls == [REMOTE, changed]
    second = hass.states.get("sensor.bravo_status").attributes["picture"]
    # A new token, so no browser keeps showing the old picture.
    assert second and second != first

    # The picture is taken away again: back to the icon, nothing fetched.
    await client.on_update(_bravo())
    await _settle(hass)
    assert hass.states.get("sensor.bravo_status").attributes["picture"] is None
    assert fetcher.calls == [REMOTE, changed]


async def test_the_copy_survives_a_restart_without_a_refetch(hass, relay, hood, fetcher):
    client = relay.instances[-1]
    await client.on_snapshot([_bravo(picture=REMOTE)])
    await _settle(hass)
    first = hass.states.get("sensor.bravo_status").attributes["picture"]
    folder = picture_dir(hass, hood.entry_id)
    assert (folder / "index.json").is_file()

    assert await hass.config_entries.async_unload(hood.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(hood.entry_id)
    await hass.async_block_till_done()

    client = relay.instances[-1]
    await client.on_snapshot([_bravo(picture=REMOTE)])
    await _settle(hass)
    assert fetcher.calls == [REMOTE]
    assert hass.states.get("sensor.bravo_status").attributes["picture"] == first


async def test_a_property_that_leaves_takes_its_picture_with_it(hass, relay, hood, fetcher):
    client = relay.instances[-1]
    await client.on_snapshot([_bravo(picture=REMOTE)])
    await _settle(hass)
    folder = picture_dir(hass, hood.entry_id)
    assert len(list(folder.iterdir())) == 2

    await client.on_update({"id": "bravo", "removed": True})
    await _settle(hass)
    assert [p.name for p in folder.iterdir()] == ["index.json"]


async def test_deleting_the_entry_deletes_the_pictures(hass, relay, hood, fetcher):
    client = relay.instances[-1]
    await client.on_snapshot([_bravo(picture=REMOTE)])
    await _settle(hass)
    folder = picture_dir(hass, hood.entry_id)
    assert folder.is_dir()

    assert await hass.config_entries.async_remove(hood.entry_id)
    await hass.async_block_till_done()
    assert not folder.exists()


# ----------------------------------------------------------------------
# The cards
# ----------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_cards_only_accept_the_local_path():
    """safePicture in nw-base.js is the last line: only the local path passes."""
    script = f"""
      globalThis.HTMLElement = class {{}};
      const {{ safePicture }} = await import({str(BASE_JS.as_uri())!r});
      const good = "/api/neighbourhood_watch/picture/01JABCDEFGHJKMNPQRSTVWXYZ0/" +
        "0123456789abcdef0123456789abcdef?token=00112233445566778899aabbccddeeff";
      const bad = [
        "https://pictures.example/family.jpg",
        "http://pictures.example/family.jpg",
        "//pictures.example/family.jpg",
        "/api/camera_proxy/camera.front",
        "/api/neighbourhood_watch/picture/x/abc?token=abc&next=https://evil.example",
        "/api/neighbourhood_watch/picture/x/abc?token=abc\\")",
        "https://evil.example/api/neighbourhood_watch/picture/x/abc?token=abc",
        "", null, undefined, 7,
      ];
      const wrong = bad.filter((value) => safePicture(value) !== null);
      if (safePicture(good) !== good) wrong.push("the local path was refused");
      console.log(JSON.stringify(wrong));
    """
    done = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "[]"
