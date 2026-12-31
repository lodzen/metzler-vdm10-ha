"""go2rtc stream healing: producers, isapi gating, preload, convergence (public client only)."""

import types

import pytest

from conftest import ENTRY_DATA
from custom_components.metzler_vdm10.const import CONF_PRELOAD_STREAM


class _FakeApi:
    def __init__(self, schemes=(), streams=None, preloads=()):
        self._schemes = schemes
        self.schemes = types.SimpleNamespace(list=self.list)
        self.streams = types.SimpleNamespace(list=self._list_streams, add=self._add)
        self.preload = types.SimpleNamespace(list=self._list_preload, enable=self._enable, disable=self._disable)
        self.added = []
        self.preloaded = []
        self.disabled = []
        self._streams = streams or {}
        self._preloads = set(preloads)

    async def list(self):
        return set(self._schemes)

    async def _list_streams(self):
        return self._streams

    async def _add(self, name, sources):
        self.added.append((name, list(sources)))
        self._streams[name] = types.SimpleNamespace(producers=[types.SimpleNamespace(url=u) for u in sources])

    async def _list_preload(self):
        return dict.fromkeys(self._preloads)

    async def _enable(self, name):
        self.preloaded.append(name)
        self._preloads.add(name)

    async def _disable(self, name):
        self.disabled.append(name)
        self._preloads.discard(name)


def _rest_client(monkeypatch, api):
    import go2rtc_client.rest

    monkeypatch.setattr(go2rtc_client.rest, "Go2RtcRestClient", lambda s, u: api)


NAME = "metzler_vdm10_Q12345678_door_camera"
RTSP = (
    f"rtsp://{ENTRY_DATA['door_user']}:{ENTRY_DATA['door_password']}@{ENTRY_DATA['door_host']}:554/ch1/main/av_stream"
)
ISAPI = f"isapi://{ENTRY_DATA['door_user']}:{ENTRY_DATA['door_password']}@{ENTRY_DATA['door_host']}/"
BOOST = f"ffmpeg:{NAME}#audio=opus#query=log_level=debug#raw=-af#raw=volume=8"


def _seed(identifier=NAME, sources=()):
    """put a stream into the fake as go2rtc would report it (creds masked)"""
    import types as _t

    return {identifier: _t.SimpleNamespace(producers=[_t.SimpleNamespace(url=u) for u in sources])}


@pytest.mark.parametrize("mock_entry", [{CONF_PRELOAD_STREAM: True}], indirect=True)
async def test_registers_producers_and_preload(hass, runtime, monkeypatch):
    api = _FakeApi(schemes={"rtsp", "ffmpeg", "isapi"})
    _rest_client(monkeypatch, api)
    hass.data["go2rtc"] = types.SimpleNamespace(url="http://localhost:11984", session=None)
    import custom_components.metzler_vdm10.go2rtc as g

    await g._heal_once(hass, runtime, api, NAME)

    name, sources = api.added[0]
    assert name == NAME
    # ffmpeg-opus first: go2rtc picks the first producer able to serve a
    # consumer media - this is what makes WebRTC clients negotiate opus.
    # The mirror carries the volume boost (the door's mic feed is ~20 dB
    # under the intercom path on the RTSP track).
    assert sources == [BOOST, RTSP, ISAPI]
    # preload goes through the camera prefs (survives provider rebinds)
    from homeassistant.components.camera.prefs import get_dynamic_camera_stream_settings

    prefs = await get_dynamic_camera_stream_settings(hass, "camera.vdm10_test_door_camera")
    assert prefs.preload_stream is True
    assert api.preloaded == [NAME]  # direct enable for this boot


async def test_preload_untouched_when_option_off(hass, runtime, monkeypatch):
    """with the option off the integration must not manage preload at all:
    a manually enabled preload (camera dialog) stays on - nothing is
    written, enabled or disabled in either direction"""
    api = _FakeApi(schemes={"rtsp", "ffmpeg"}, preloads={NAME})
    _rest_client(monkeypatch, api)
    hass.data["go2rtc"] = types.SimpleNamespace(url="http://localhost:11984", session=None)
    from custom_components.metzler_vdm10.go2rtc import _heal_once

    await _heal_once(hass, runtime, api, NAME)
    assert api.preloaded == []
    assert api.disabled == []  # the leftover/manual preload is NOT clobbered
    assert NAME in await api.preload.list()


async def test_stable_stream_is_not_rewritten(hass, runtime, monkeypatch):
    """the heal pass must be a no-op once the stream is canonical - otherwise
    every interval would restart the stream"""
    api = _FakeApi(schemes={"rtsp", "ffmpeg", "isapi"})
    _rest_client(monkeypatch, api)
    hass.data["go2rtc"] = types.SimpleNamespace(url="http://localhost:11984", session=None)
    import custom_components.metzler_vdm10.go2rtc as g

    await g._heal_once(hass, runtime, api, NAME)
    assert len(api.added) == 1
    await g._heal_once(hass, runtime, api, NAME)
    await g._heal_once(hass, runtime, api, NAME)
    assert len(api.added) == 1  # converged - no further writes


async def test_heal_restores_after_ha_rewrite(hass, runtime, monkeypatch):
    """HA rewrites the stream once per boot as plain [rtsp, ffmpeg] (masked
    credentials never match its stream_source) - the next heal pass restores
    the canonical set, and the pass after that is a no-op: convergence."""
    api = _FakeApi(schemes={"rtsp", "ffmpeg", "isapi"})
    _rest_client(monkeypatch, api)
    hass.data["go2rtc"] = types.SimpleNamespace(url="http://localhost:11984", session=None)
    import custom_components.metzler_vdm10.go2rtc as g

    await g._heal_once(hass, runtime, api, NAME)
    assert len(api.added) == 1
    # HA's one-time rewrite: plain mirror without boost, no isapi, rtsp masked
    api._streams.clear()
    api._streams.update(
        _seed(
            sources=[
                f"rtsp://***@{ENTRY_DATA['door_host']}:554/ch1/main/av_stream",
                f"ffmpeg:{NAME}#audio=opus#query=log_level=debug",
            ]
        )
    )
    await g._heal_once(hass, runtime, api, NAME)
    assert len(api.added) == 2
    assert api.added[-1][1] == [BOOST, RTSP, ISAPI]
    await g._heal_once(hass, runtime, api, NAME)
    assert len(api.added) == 2  # stable afterwards


async def test_heal_reregisters_after_go2rtc_restart(hass, runtime, monkeypatch):
    """a go2rtc restart drops runtime-registered streams - the heal pass
    notices the missing stream and registers it again"""
    api = _FakeApi(schemes={"rtsp", "ffmpeg", "isapi"})
    _rest_client(monkeypatch, api)
    hass.data["go2rtc"] = types.SimpleNamespace(url="http://localhost:11984", session=None)
    import custom_components.metzler_vdm10.go2rtc as g

    await g._heal_once(hass, runtime, api, NAME)
    assert len(api.added) == 1
    api._streams.clear()  # restart wipes runtime state
    await g._heal_once(hass, runtime, api, NAME)
    assert len(api.added) == 2


async def test_skips_isapi_when_scheme_missing(hass, runtime, monkeypatch, caplog):
    """the HA-managed go2rtc does not load the isapi module - the stream is
    registered camera-only (ffmpeg mirror + rtsp) and the first pass warns
    that talkback needs a self-hosted go2rtc build with isapi."""
    api = _FakeApi(schemes={"rtsp", "ffmpeg"})
    _rest_client(monkeypatch, api)
    hass.data["go2rtc"] = types.SimpleNamespace(url="http://localhost:11984", session=None)
    import custom_components.metzler_vdm10.go2rtc as g

    with caplog.at_level("WARNING"):
        await g._heal_once(hass, runtime, api, NAME, warn=True)
    _name, sources = api.added[0]
    assert not any(s.startswith("isapi") for s in sources)
    assert sources[0].startswith("ffmpeg:")  # opus mirror + volume boost stay
    assert any(s.startswith("rtsp://") for s in sources)
    assert "no isapi module" in caplog.text


async def test_isapi_dropped_when_module_disappears(hass, runtime, monkeypatch):
    """stale hygiene: an isapi producer on an instance whose schemes no longer
    include it is dead weight - the heal pass rewrites without it"""
    api = _FakeApi(schemes={"rtsp", "ffmpeg"}, streams=_seed(sources=[BOOST, RTSP, ISAPI]))
    _rest_client(monkeypatch, api)
    hass.data["go2rtc"] = types.SimpleNamespace(url="http://localhost:11984", session=None)
    import custom_components.metzler_vdm10.go2rtc as g

    await g._heal_once(hass, runtime, api, NAME)
    assert api.added  # a rewrite happened
    assert not any(s.startswith("isapi") for s in api.added[-1][1])


async def test_no_go2rtc_is_a_noop(hass, runtime, monkeypatch):
    hass.data.pop("go2rtc", None)
    import custom_components.metzler_vdm10.go2rtc as g

    monkeypatch.setattr(g, "_WAIT_SECONDS", 0)
    await g.async_configure(hass, runtime)  # _wait_for_go2rtc returns None -> early return


async def test_configure_loop_swallows_failures_and_cancels(hass, runtime, monkeypatch):
    """the heal loop must not let API errors escape the background task, and
    the entry unload cancellation must end it cleanly"""

    class _Boom:
        async def list(self):
            raise RuntimeError("api down")

    api = types.SimpleNamespace(schemes=_Boom())
    _rest_client(monkeypatch, api)
    hass.data["go2rtc"] = types.SimpleNamespace(url="http://localhost:11984", session=None)
    import asyncio

    import custom_components.metzler_vdm10.go2rtc as g

    monkeypatch.setattr(g, "_SCHEMES_RETRY_ATTEMPTS", 1)
    monkeypatch.setattr(g, "_HEAL_INTERVAL", 0.01)
    task = hass.async_create_task(g.async_configure(hass, runtime))
    await asyncio.sleep(0.1)  # several failing passes
    assert not task.done()  # still looping - no exception escaped
    task.cancel()
    await asyncio.sleep(0.05)
    assert task.done()


def test_safe_err_never_leaks_credentials():
    """the chained aiohttp error message embeds the request url whose query
    params carry the producer urls incl. the door password - the log-safe
    form must reduce to type (+status) only"""
    from custom_components.metzler_vdm10.go2rtc import _safe_err

    err = Exception("400, message='Bad Request', url='http://go2rtc/api/streams?src=rtsp://admin:doorsecret@door/'")
    out = _safe_err(err)
    assert "doorsecret" not in out
    assert "rtsp" not in out
    assert out == "Exception"


def test_safe_err_includes_status_when_present():
    from custom_components.metzler_vdm10.go2rtc import _safe_err

    class _StatusError(Exception):
        status = 400

    err = _StatusError("anything with user:doorsecret@host")
    assert _safe_err(err) == "_StatusError status=400"
