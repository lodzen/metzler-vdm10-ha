"""Best-effort go2rtc wiring for the door camera stream.

Talks to whatever go2rtc instance HA is connected to - the embedded one
started by the ``go2rtc`` integration, or a self-hosted instance configured
via ``go2rtc: url:`` - through the same public ``Go2RtcRestClient`` HA uses.
Everything here uses only the public go2rtc REST API; nothing in Home
Assistant itself is patched or wrapped.

Why a periodic healer: go2rtc masks credentials in producer urls, so HA's
``_update_stream_source`` can never match a credentialed camera it did not
write itself - it rewrites the stream once per boot as plain
``[rtsp, ffmpeg]`` on the first WebRTC offer, dropping our opus mirror and
the isapi backchannel. After that one rewrite HA records the stream source
and never rewrites again while the rtsp producer is present. A periodic
heal pass therefore converges: it restores the canonical producer set once
and the stream then survives every later offer untouched. The price of the
no-patch design is a degradation window - between HA's first-offer rewrite
and the next heal pass (worst case one interval) audio is unboosted and
talkback missing. The same pass also re-registers the stream after a go2rtc
restart, which drops all runtime-registered streams.

What it configures on the camera stream (identifier matches
``get_camera_identifier``: ``<platform_domain>_<unique_id>``):

- the RTSP producer plus an ffmpeg opus mirror, mirroring
  ``go2rtc.WebRTCProvider._update_stream_source``. The mirror carries a
  ``volume`` boost: the door feeds its encoder ~20 dB quieter than the
  intercom (VoiceTalk) path - measured speech peaks -27 dB vs -3.5 dB over
  ISAPI - which sounds like silence on a WebRTC client
- an ``isapi://`` producer when the go2rtc build supports the scheme -
  that is the Hikvision two-way-audio backchannel. The HA-managed instance
  does not load the isapi module, so talkback over go2rtc is only available
  with a self-hosted go2rtc build that enables it (see the README)
- ``preload`` on the stream when the ``preload_stream`` option is enabled,
  keeping the door RTSP connection hot so a WebRTC offer answers instantly
  instead of racing the cold-connect (default off - it costs a constant
  media pull in standby)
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
# one heal pass per minute: cheap (two REST calls) and bounds the
# degradation window after HA's one-time rewrite or a go2rtc restart
_HEAL_INTERVAL = 60

# ~+18 dB on the opus mirror - the door's RTSP mic feed peaks around
# -27 dB during speech, ~20 dB under the ISAPI/VoiceTalk path. A fixed
# ``volume`` filter keeps the level predictable; the raw args are split
# because go2rtc rejects sources containing literal spaces.
_AUDIO_BOOST = "volume=8"


def _ffmpeg_source(identifier: str) -> str:
    """the ffmpeg opus mirror: HA's mirror args plus the volume boost."""
    return f"ffmpeg:{identifier}#audio=opus#query=log_level=debug#raw=-af#raw=volume=8"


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
    """wait for the go2rtc integration, then heal the door stream forever.

    Runs as an entry-scoped background task - the unload cancellation is
    the stop mechanism. Fully best-effort: any failure (no go2rtc,
    unsupported scheme, API error) is logged and never affects the entry."""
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
    first = True
    while True:
        try:
            await _heal_once(hass, runtime, client, identifier, warn=first)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            # log type/status only: the chained aiohttp error carries the
            # request url, and the streams.add query parameters include the
            # producer urls with the door password
            if first:
                _LOGGER.warning("go2rtc stream setup failed (%s) - will keep retrying", _safe_err(err))
            else:
                _LOGGER.debug("go2rtc heal pass failed (%s) - will retry", _safe_err(err))
        first = False
        await asyncio.sleep(_HEAL_INTERVAL)


async def _heal_once(hass: HomeAssistant, runtime, client, identifier: str, *, warn: bool = False) -> None:
    """one heal pass: restore the canonical producer set if anything
    (HA's one-time rewrite, a go2rtc restart, a late isapi module) left
    the stream in a different shape, then re-sync preload."""
    schemes = await _list_schemes(client)
    isapi_ready = "isapi" in schemes
    # Producer order selects the audio codec: go2rtc walks the list for
    # each consumer media and takes the first producer that can serve a
    # matching codec. ffmpeg-opus first means every WebRTC client (incl.
    # Alexa, whose Echo can't render the door's pcm_mulaw) negotiates
    # opus; clients without opus still fall through to rtsp pcm_mulaw.
    producers = [
        _ffmpeg_source(identifier),
        _door_rtsp_url(runtime),
    ]
    if isapi_ready:
        producers.append(_isapi_url(runtime))

    streams = await client.streams.list()
    existing = streams.get(identifier)
    known = [p.url for p in existing.producers] if existing else []
    # structural health check, robust against credential masking: the
    # boost mirror carries no credentials (never masked, exact match) and
    # the isapi scheme survives masking in the producer url prefix
    has_boost = _ffmpeg_source(identifier) in known
    has_isapi = any(u.startswith("isapi://") for u in known)
    if existing is None or not has_boost or isapi_ready != has_isapi:
        # streams.add REPLACES the producer list - always write the full set.
        await client.streams.add(identifier, producers)
        _LOGGER.info(
            "go2rtc stream %s healed: isapi=%s, producers=%s (was %s)",
            identifier,
            isapi_ready,
            [_redact(p) for p in producers],
            sorted(_redact(k) for k in known),
        )
    if not isapi_ready and warn:
        _LOGGER.warning(
            "go2rtc has no isapi module - two-way audio (talkback) unavailable; "
            "the HA-managed go2rtc does not load it. See the README for the "
            "self-hosted go2rtc setup that enables talkback."
        )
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


def _redact(url: str) -> str:
    """log-safe url: strip credentials, keep scheme + host part"""
    return url.split("@", 1)[-1] if "@" in url else url.split(":", 1)[0]


def _safe_err(err: Exception) -> str:
    """log-safe exception description: type and status only, never the
    message - aiohttp error messages embed the request url, whose query
    parameters carry the producer urls incl. the door password"""
    status = getattr(err, "status", None)
    return f"{type(err).__name__} status={status}" if status else type(err).__name__


async def _apply_preload(hass: HomeAssistant, runtime, client, identifier: str) -> None:
    """sync go2rtc preload with the ``preload_stream`` option (off by
    default): a hot stream costs a constant few Mbit/s from the door plus
    its encoder running 24/7. It goes through the camera prefs so it
    survives provider rebinds; the stored pref alone does not notify the
    provider, so enable directly too. Re-applied on every heal pass
    because a go2rtc restart drops runtime preload registrations. When the
    option is off nothing is touched, so a manual preload choice in the
    camera dialog stays as the user set it."""
    want = bool({**runtime.entry.data, **runtime.entry.options}.get(CONF_PRELOAD_STREAM, False))
    if not want:
        # leave the camera preference and go2rtc preload alone: the user may
        # have turned preload on manually in the camera dialog, and the
        # option being off must not clobber that choice
        return
    try:
        if entity_id := _door_camera_entity_id(hass, runtime):
            from homeassistant.components.camera import DATA_CAMERA_PREFS

            await hass.data[DATA_CAMERA_PREFS].async_update(entity_id, preload_stream=True)
        preloads = await client.preload.list()
        if identifier not in preloads:
            await client.preload.enable(identifier)
        _LOGGER.debug("go2rtc stream %s configured (preload on)", identifier)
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
