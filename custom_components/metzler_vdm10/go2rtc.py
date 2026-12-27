"""Best-effort go2rtc wiring for the door camera stream.

Talks to whatever go2rtc instance HA is connected to - the embedded one
started by the ``go2rtc`` integration, or a self-hosted instance configured
via ``go2rtc: url:`` - through the same public ``Go2RtcRestClient`` HA uses.
Runs as a background task because the go2rtc integration may finish setting up
after this entry; polling ``hass.data["go2rtc"]`` waits for it.

What it configures on the camera stream (identifier matches
``get_camera_identifier``: ``<platform_domain>_<unique_id>``):

- the RTSP producer plus an ffmpeg opus mirror, mirroring
  ``go2rtc.WebRTCProvider._update_stream_source`` so a later WebRTC offer
  finds the stream already complete and does not re-add it. The mirror
  carries a ``volume`` boost: the door feeds its encoder ~20 dB quieter
  than the intercom (VoiceTalk) path - measured speech peaks -27 dB vs
  -3.5 dB over ISAPI - which sounds like silence on a WebRTC client
- an ``isapi://`` producer when the go2rtc build supports the scheme -
  that is the Hikvision two-way-audio backchannel. The HA-managed instance
  does not load the isapi module, so talkback over go2rtc is only available
  with a self-hosted go2rtc build that enables it (see the README)
- ``preload`` on the stream when the ``preload_stream`` option is enabled,
  keeping the door RTSP connection hot so a WebRTC offer answers instantly
  instead of racing the cold-connect (default off - it costs a constant
  media pull in standby)

Everything here is best-effort and uses only the public go2rtc REST API.
Runtime-registered streams do not survive a go2rtc restart; HA re-adds its
own camera producers lazily on the next WebRTC offer, so a restart degrades
the stream to the camera-only default until this integration is reloaded.
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import quote

from homeassistant.core import HomeAssistant

from .const import (
    CONF_DOOR_HOST,
    CONF_DOOR_PASSWORD,
    CONF_DOOR_USER,
    CONF_PRELOAD_STREAM,
    DEFAULT_DOOR_USER,
    DOOR_RTSP_PORT,
    DOOR_STREAM_PATH,
)

_LOGGER = logging.getLogger(__name__)

_GO2RTC_HASS_KEY = "go2rtc"
_WAIT_SECONDS = 90
_POLL_INTERVAL = 2

# ~+18 dB on the opus mirror - the door's RTSP mic feed peaks around
# -27 dB during speech, ~20 dB under the ISAPI/VoiceTalk path. A fixed
# ``volume`` filter keeps the level predictable; the raw args are split
# because go2rtc rejects sources containing literal spaces.
_AUDIO_BOOST = "volume=8"


def _ffmpeg_source(identifier: str) -> str:
    """the ffmpeg opus mirror: HA's mirror args plus the volume boost."""
    return f"ffmpeg:{identifier}#audio=opus#query=log_level=debug#raw=-af#raw={_AUDIO_BOOST}"


def _door_rtsp_url(runtime) -> str:
    cfg = {**runtime.entry.data, **runtime.entry.options}
    user = quote(str(cfg.get(CONF_DOOR_USER, DEFAULT_DOOR_USER)), safe="")
    pwd = quote(str(cfg.get(CONF_DOOR_PASSWORD, "")), safe="")
    auth = f"{user}:{pwd}@" if pwd else ""
    # plain URL only: go2rtc's provider dedupes by exact string match against
    # camera.stream_source() - any #param suffix makes HA re-add the producer
    return f"rtsp://{auth}{cfg[CONF_DOOR_HOST]}:{DOOR_RTSP_PORT}{DOOR_STREAM_PATH}"


def _isapi_url(runtime) -> str:
    cfg = {**runtime.entry.data, **runtime.entry.options}
    user = quote(str(cfg.get(CONF_DOOR_USER, DEFAULT_DOOR_USER)), safe="")
    pwd = quote(str(cfg.get(CONF_DOOR_PASSWORD, "")), safe="")
    return f"isapi://{user}:{pwd}@{cfg[CONF_DOOR_HOST]}/"


async def async_configure(hass: HomeAssistant, runtime) -> None:
    """register the door stream on HA's go2rtc and enable preload.

    Fully best-effort: any failure (no go2rtc, unsupported scheme, API
    error) is logged and never affects the entry."""
    try:
        from go2rtc_client.rest import Go2RtcRestClient
    except ImportError:
        _LOGGER.debug("go2rtc_client unavailable - skipping go2rtc stream setup")
        return
    go2rtc_cfg = await _wait_for_go2rtc(hass)
    if go2rtc_cfg is None:
        _LOGGER.debug("go2rtc integration not set up - skipping stream setup")
        return
    try:
        client = Go2RtcRestClient(go2rtc_cfg.session, go2rtc_cfg.url)
    except AttributeError:
        # the go2rtc integration's runtime data shape is not a published
        # contract - degrade quietly if a core release rearranges it
        _LOGGER.debug("go2rtc runtime data shape unexpected - skipping stream setup")
        return
    # get_camera_identifier: <platform_domain>_<entity unique_id>
    identifier = f"metzler_vdm10_{runtime.serial}_door_camera"
    try:
        await _register_stream(runtime, client, identifier)
    except Exception:
        # e.g. the managed process was still starting and the API refused -
        # HA's lazy producer write then leaves the stream camera-only.
        _LOGGER.warning("go2rtc stream setup failed - stream stays camera-only", exc_info=True)
        return
    await _apply_preload(hass, runtime, client, identifier)


async def _list_schemes(client):
    """the entry reporting hass.data is set when its setup finishes, but the
    managed process may still be a few seconds from listening - retry briefly."""
    for attempt in range(_SCHEMES_RETRY_ATTEMPTS):
        try:
            return await client.schemes.list()
        except Exception:
            if attempt == _SCHEMES_RETRY_ATTEMPTS - 1:
                raise
            await asyncio.sleep(1)


_SCHEMES_RETRY_ATTEMPTS = 10  # ~10s for the managed process to start listening


async def _register_stream(runtime, client, identifier: str) -> None:
    """write the canonical producer set on the stream."""
    schemes = await _list_schemes(client)
    # Producer order selects the audio codec: go2rtc walks the list for
    # each consumer media and takes the first producer that can serve a
    # matching codec. ffmpeg-opus first means every WebRTC client (incl.
    # Alexa, whose Echo can't render the door's pcm_mulaw) negotiates
    # opus; clients without opus still fall through to rtsp pcm_mulaw.
    producers = [
        _ffmpeg_source(identifier),
        _door_rtsp_url(runtime),
    ]
    isapi_ready = "isapi" in schemes
    if isapi_ready:
        producers.append(_isapi_url(runtime))
    # streams.add REPLACES the producer list - always write the full set.
    streams = await client.streams.list()
    existing = streams.get(identifier)
    known = {p.url for p in existing.producers} if existing else set()
    _LOGGER.info(
        "go2rtc stream %s: isapi=%s in schemes, producers=%s (was %s)",
        identifier,
        isapi_ready,
        [_redact(p) for p in producers],
        sorted(_redact(k) for k in known),
    )
    if known != set(producers):
        await client.streams.add(identifier, producers)
    if not isapi_ready:
        _LOGGER.warning(
            "go2rtc has no isapi module - two-way audio (talkback) unavailable; "
            "the HA-managed go2rtc does not load it. See the README for the "
            "self-hosted go2rtc setup that enables talkback."
        )


def _redact(url: str) -> str:
    """log-safe url: strip credentials, keep scheme + host part"""
    return url.split("@", 1)[-1] if "@" in url else url.split(":", 1)[0]


async def _apply_preload(hass: HomeAssistant, runtime, client, identifier: str) -> None:
    """sync go2rtc preload with the ``preload_stream`` option (off by
    default): a hot stream costs a constant few Mbit/s from the door plus
    its encoder running 24/7. It goes through the camera prefs so it
    survives provider rebinds; the stored pref alone does not notify the
    provider, so enable/disable directly too."""
    want = bool({**runtime.entry.data, **runtime.entry.options}.get(CONF_PRELOAD_STREAM, False))
    try:
        if entity_id := _door_camera_entity_id(hass, runtime):
            from homeassistant.components.camera import DATA_CAMERA_PREFS

            await hass.data[DATA_CAMERA_PREFS].async_update(entity_id, preload_stream=want)
        preloads = await client.preload.list()
        if want and identifier not in preloads:
            await client.preload.enable(identifier)
        elif not want and identifier in preloads:
            await client.preload.disable(identifier)
        _LOGGER.debug("go2rtc stream %s configured (preload=%s)", identifier, want)
    except Exception:
        _LOGGER.debug("go2rtc preload setup failed", exc_info=True)


async def _wait_for_go2rtc(hass: HomeAssistant):
    """the go2rtc entry may still be setting up - poll hass.data briefly"""
    for _ in range(_WAIT_SECONDS // _POLL_INTERVAL):
        if (cfg := hass.data.get(_GO2RTC_HASS_KEY)) is not None:
            return cfg
        await asyncio.sleep(_POLL_INTERVAL)
    return None


def _door_camera_entity_id(hass: HomeAssistant, runtime) -> str | None:
    """resolve the door camera entity_id by unique_id (user may rename it)"""
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    unique = f"{runtime.serial}_door_camera"
    return next(
        (e.entity_id for e in registry.entities.values() if e.unique_id == unique),
        None,
    )
