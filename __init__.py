"""Google Home WebRTC bridge for Home Assistant cameras.

AI-Change_2026-Dec-07_172426 (see ~/HA-Google-Home-Cameras-AI-changes-change-log_2026-Dec-07_172426.md)

WHY THIS EXISTS
---------------
HA's built-in google_assistant CameraStreamTrait only offers HLS to Google.
The current Google Home *phone app* rejects that ("Received invalid media
source. Stream will not start."), so cameras show "Camera unavailable".

WHAT IT DOES
------------
1. At startup it wraps (does NOT edit on disk) three methods of the built-in
   google_assistant CameraStreamTrait:
     - sync_attributes(): advertise ["webrtc", "hls"] for cameras that have a
       WebRTC provider (go2rtc). Cameras without one keep plain HLS.
     - execute(): if Google asks for "webrtc", hand back a one-time signaling
       URL + token + ICE servers (STUN + your coturn TURN from `webrtc:` in
       configuration.yaml). Otherwise fall through to the original HLS code,
       so Nest Hubs / Chromecasts keep working exactly as before.
2. It registers POST /api/google_webrtc_bridge/signal/<token>. Google sends
   {"action": "offer", "sdp": ...} there. The offer is passed to HA's own
   camera WebRTC pipeline (go2rtc provider - the same path the HA dashboard
   uses), and {"action": "answer", "sdp": ...} is returned. Google does not do
   trickle ICE, so the ICE candidates go2rtc sends separately are collected
   for a moment and written into the answer SDP.
   {"action": "end"} closes the go2rtc session.

REMOVE / ROLL BACK
------------------
Delete custom_components/google_webrtc_bridge and the `google_webrtc_bridge:`
line in configuration.yaml, restart HA, then "Sync devices" in Google Home.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
import secrets
import time
from typing import Any

from aiohttp import web
import voluptuous as vol

from homeassistant.components.camera.helper import get_camera_from_entity_id
from homeassistant.components.camera.webrtc import (
    WebRTCAnswer,
    WebRTCCandidate,
    WebRTCError,
)
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.typing import ConfigType

_LOGGER = logging.getLogger(__name__)

DOMAIN = "google_webrtc_bridge"

# One-time signaling tokens expire if Google never sends the offer.
TOKEN_TTL = 120  # seconds
# Hard cap on how long one live-view session keeps go2rtc busy if Google
# never sends {"action": "end"} (e.g. the phone app was killed).
SESSION_MAX_AGE = 30 * 60  # seconds
# How long to wait for go2rtc's SDP answer.
# AI-Change_2026-Dec-09_1100 (approved): was 10. A cold printer stream (ffmpeg MJPEG->H264 transcode)
#   took ~10 s to answer, so Google got 502 and then 401 on every retry.
ANSWER_TIMEOUT = 20  # seconds
# After the answer arrives, keep collecting candidates until none arrive for
# CANDIDATE_QUIET seconds, but never longer than CANDIDATE_MAX in total.
# go2rtc sends its static candidates (LAN IPs, home-assistant.ctptech.dev:8555,
# stun:8555 public IP) almost immediately, so this adds well under a second.
CANDIDATE_QUIET = 0.4
CANDIDATE_MAX = 2.0

CONFIG_SCHEMA = vol.Schema({DOMAIN: vol.Schema({})}, extra=vol.ALLOW_EXTRA)


@dataclass
class _Session:
    """State for one Google live-view request."""

    entity_id: str
    created: float = field(default_factory=time.monotonic)
    started: bool = False  # True once an offer was handled
    close_handle: asyncio.TimerHandle | None = None


def _bridge_sessions(hass: HomeAssistant) -> dict[str, _Session]:
    return hass.data.setdefault(DOMAIN, {})


def _camera_has_webrtc(hass: HomeAssistant, entity_id: str) -> bool:
    """Only cameras HA can already serve over WebRTC (go2rtc) get the bridge."""
    try:
        camera = get_camera_from_entity_id(hass, entity_id)
    except HomeAssistantError:
        return False
    return camera.webrtc_provider is not None


def _ice_servers_json(hass: HomeAssistant, entity_id: str) -> str:
    """ICE servers for Google, taken from HA's `webrtc: ice_servers:` config.

    This includes the coturn TURN server (turn.charlesp.net) so Google can
    relay if it cannot reach go2rtc on :8555 directly.
    """
    camera = get_camera_from_entity_id(hass, entity_id)
    servers = []
    for srv in camera.async_get_webrtc_client_configuration().configuration.ice_servers:
        entry: dict[str, Any] = {"urls": srv.urls}
        if srv.username:
            entry["username"] = srv.username
        if srv.credential:
            entry["credential"] = srv.credential
        servers.append(entry)
    return json.dumps(servers)


def _inject_candidates(sdp: str, candidates: list[Any]) -> str:
    """Write trickled candidates into the answer SDP (Google is non-trickle)."""
    if not candidates:
        return sdp
    eol = "\r\n" if "\r\n" in sdp else "\n"
    lines = sdp.rstrip("\r\n").split(eol)

    # Split into session part + media sections.
    sections: list[list[str]] = [[]]
    for line in lines:
        if line.startswith("m="):
            sections.append([])
        sections[-1].append(line)
    media = sections[1:]

    for cand in candidates:
        text = getattr(cand, "candidate", "") or ""
        if not text:
            continue
        attr = "a=" + (text if text.startswith("candidate:") else f"candidate:{text}")
        idx = getattr(cand, "sdp_m_line_index", None)
        # With BUNDLE every section shares one transport, so a candidate
        # without an index is valid in every section.
        targets = [media[idx]] if idx is not None and idx < len(media) else media
        for sec in targets:
            if attr not in sec:
                sec.append(attr)

    for sec in media:
        if "a=end-of-candidates" not in sec:
            sec.append("a=end-of-candidates")

    return eol.join(line for sec in sections for line in sec) + eol


# AI-Change_2026-Dec-09_092119: answer clean-up for the Google Home phone app.
#   1) go2rtc answers with "a=msid-semantic:WMS *". The Google Home app logs
#      "Could not find mediaStreamId from answer" and, although the H.264 frames
#      arrive and are decoded (seen in logcat: 854x480), never attaches the video
#      to the player -> endless spinner. Name the real stream id instead
#      (go2rtc tags its tracks "a=msid:go2rtc go2rtc-video").
#   2) Drop candidates that can never work from outside and only slow ICE /
#      risk parser trouble: loopback (127.x, ::1), link-local (169.254.x, fe80::),
#      FQDN host candidates (home-assistant.ctptech.dev - non-mDNS hostnames are
#      not valid ICE candidates) and exact duplicates (go2rtc emits each host
#      candidate twice: once in the answer, once trickled).
_BAD_CAND_PREFIXES = ("127.", "169.254.", "::1", "fe80:")


def _candidate_ok(line: str) -> bool:
    import ipaddress  # noqa: PLC0415

    fields = line.split()
    if len(fields) < 8:
        return True
    addr = fields[4]
    try:
        ipaddress.ip_address(addr)
    except ValueError:
        return False  # hostname candidate
    return not addr.lower().startswith(_BAD_CAND_PREFIXES)


def _fix_answer(sdp: str) -> str:
    import re  # noqa: PLC0415

    eol = "\r\n" if "\r\n" in sdp else "\n"
    lines = sdp.rstrip("\r\n").split(eol)

    msid = next(
        (m.group(1) for l in lines if (m := re.match(r"a=msid:(\S+)\s", l))), "go2rtc"
    )
    out: list[str] = []
    seen: set[tuple[str, ...]] = set()
    has_semantic = False
    for line in lines:
        if line.startswith("a=msid-semantic"):
            line = f"a=msid-semantic: WMS {msid}"
            has_semantic = True
        elif line.startswith("a=candidate"):
            if not _candidate_ok(line):
                continue
            f = line.split()
            key = (f[2].lower(), f[4], f[5], f[7]) if len(f) >= 8 else (line,)
            if key in seen:
                continue
            seen.add(key)
        out.append(line)
    if not has_semantic:
        idx = next((i for i, l in enumerate(out) if l.startswith("t=")), 0)
        out.insert(idx + 1, f"a=msid-semantic: WMS {msid}")
    return eol.join(out) + eol


def _patch_google_assistant_trait(hass: HomeAssistant) -> None:
    """Wrap the built-in CameraStreamTrait at runtime (nothing edited on disk)."""
    from homeassistant.components.google_assistant import trait as ga_trait  # noqa: PLC0415

    cls = ga_trait.CameraStreamTrait
    if getattr(cls, "_google_webrtc_bridge_patched", False):
        return

    orig_sync = cls.sync_attributes
    orig_execute = cls.execute

    def sync_attributes(self) -> dict[str, Any]:
        attrs = orig_sync(self)
        if _camera_has_webrtc(self.hass, self.state.entity_id):
            # Offer WebRTC first; keep HLS so Nest Hub / Chromecast still work.
            attrs = {
                **attrs,
                "cameraStreamSupportedProtocols": ["webrtc", "hls"],
                "cameraStreamNeedAuthToken": True,
            }
        return attrs

    async def execute(self, command, data, params, challenge):
        protocols = (params or {}).get("SupportedStreamProtocols") or []
        entity_id = self.state.entity_id
        _LOGGER.debug("GetCameraStream %s protocols=%s", entity_id, protocols)

        if "webrtc" not in protocols or not _camera_has_webrtc(self.hass, entity_id):
            # Not asking for WebRTC (e.g. Nest Hub / Chromecast) -> original HLS path.
            await orig_execute(self, command, data, params, challenge)
            if self.stream_info is not None:
                # NeedAuthToken is advertised as True for these cameras, so
                # always include a token; the HLS URL carries its own auth.
                self.stream_info.setdefault("cameraStreamAuthToken", secrets.token_urlsafe(16))
            return

        try:
            base = get_url(self.hass, allow_internal=False, prefer_external=True)
        except NoURLAvailableError:
            base = get_url(self.hass)

        token = secrets.token_urlsafe(32)
        _bridge_sessions(self.hass)[token] = _Session(entity_id=entity_id)
        # Drop the token if Google never comes back with an offer.
        self.hass.loop.call_later(TOKEN_TTL, _expire_unused, self.hass, token)

        self.stream_info = {
            "cameraStreamSignalingUrl": f"{base}/api/{DOMAIN}/signal/{token}",
            "cameraStreamAuthToken": token,
            "cameraStreamIceServers": _ice_servers_json(self.hass, entity_id),
            "cameraStreamProtocol": "webrtc",
        }
        _LOGGER.debug("WebRTC signaling URL issued for %s", entity_id)

    cls.sync_attributes = sync_attributes
    cls.execute = execute
    cls._google_webrtc_bridge_patched = True
    _LOGGER.info("Google Assistant CameraStreamTrait extended with WebRTC (go2rtc)")


@callback
def _expire_unused(hass: HomeAssistant, token: str) -> None:
    sessions = _bridge_sessions(hass)
    if (sess := sessions.get(token)) is not None and not sess.started:
        sessions.pop(token, None)


@callback
def _reset_for_retry(hass: HomeAssistant, token: str) -> None:
    """AI-Change_2026-Dec-09_1100 (approved): close only the go2rtc side of a token but keep the
    token, so Google's retry of the same signaling URL works instead of getting 401.
    The token still expires TOKEN_TTL later if no new offer arrives."""
    sess = _bridge_sessions(hass).get(token)
    if sess is None:
        return
    if sess.close_handle is not None:
        sess.close_handle.cancel()
        sess.close_handle = None
    try:
        get_camera_from_entity_id(hass, sess.entity_id).close_webrtc_session(token)
    except HomeAssistantError:
        pass
    sess.started = False
    hass.loop.call_later(TOKEN_TTL, _expire_unused, hass, token)


@callback
def _close_session(hass: HomeAssistant, token: str) -> None:
    """Close the go2rtc session behind a token (on 'end' or max age)."""
    sess = _bridge_sessions(hass).pop(token, None)
    if sess is None:
        return
    if sess.close_handle is not None:
        sess.close_handle.cancel()
    try:
        get_camera_from_entity_id(hass, sess.entity_id).close_webrtc_session(token)
    except HomeAssistantError:
        pass
    _LOGGER.debug("Closed WebRTC session for %s", sess.entity_id)


class GoogleWebRTCSignalView(HomeAssistantView):
    """Signaling endpoint Google posts the WebRTC offer to.

    requires_auth=False because Google authenticates with the one-time token
    in the URL / Authorization header, not with an HA access token.
    """

    url = f"/api/{DOMAIN}/signal/{{token}}"
    name = f"api:{DOMAIN}:signal"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def post(self, request: web.Request, token: str) -> web.Response:
        hass = self.hass
        sess = _bridge_sessions(hass).get(token)
        if sess is None:
            return self.json_message("Unknown or expired session", 401)
        header = request.headers.get("Authorization", "")
        if header and header.removeprefix("Bearer ").strip() != token:
            return self.json_message("Bad token", 401)

        try:
            body = await request.json()
        except ValueError:
            return self.json_message("Invalid JSON", 400)
        action = body.get("action")
        _LOGGER.debug("Signal %s for %s", action, sess.entity_id)

        if action == "end":
            # AI-Change_2026-Dec-09_1405 (approved): was _close_session() (token dropped). The Google Home app
            #   sends "end" when moving from the list tile to full screen and then re-offers on the SAME token,
            #   which got 401 "Unknown or expired session". Now only the go2rtc side is closed; the token
            #   stays valid for TOKEN_TTL (120 s) and is then dropped by _expire_unused().
            _reset_for_retry(hass, token)
            return self.json({})

        if action != "offer" or not body.get("sdp"):
            return self.json_message("Unsupported action", 400)
        if sess.started:
            # AI-Change_2026-Dec-09_1100 (approved): was a 409. Google re-offers on the same token
            #   (Retry button / reconnect); close the old go2rtc session and handle the new offer.
            _LOGGER.debug("New offer on an active token for %s; restarting session", sess.entity_id)
            _reset_for_retry(hass, token)
        sess.started = True

        try:
            camera = get_camera_from_entity_id(hass, sess.entity_id)
        except HomeAssistantError as err:
            _bridge_sessions(hass).pop(token, None)
            return self.json_message(str(err), 404)

        loop = asyncio.get_running_loop()
        answer_fut: asyncio.Future[str] = loop.create_future()
        candidates: list[Any] = []
        last_cand = [time.monotonic()]

        @callback
        def send_message(msg) -> None:
            if isinstance(msg, WebRTCAnswer):
                if not answer_fut.done():
                    answer_fut.set_result(msg.answer)
            elif isinstance(msg, WebRTCCandidate):
                candidates.append(msg.candidate)
                last_cand[0] = time.monotonic()
            elif isinstance(msg, WebRTCError):
                if not answer_fut.done():
                    answer_fut.set_exception(HomeAssistantError(f"{msg.code}: {msg.message}"))

        try:
            # Same call the HA dashboard uses -> go2rtc WebRTC provider.
            await camera.async_handle_async_webrtc_offer(body["sdp"], token, send_message)
            answer = await asyncio.wait_for(answer_fut, ANSWER_TIMEOUT)
        except (HomeAssistantError, TimeoutError) as err:
            _LOGGER.warning("WebRTC offer for %s failed: %s", sess.entity_id, err)
            # AI-Change_2026-Dec-09_1100 (approved): was _close_session() (token dropped -> 401 on retry).
            _reset_for_retry(hass, token)
            return self.json_message("Camera stream failed", 502)

        # Collect trickled candidates briefly (Google needs them in the SDP).
        start = time.monotonic()
        while time.monotonic() - start < CANDIDATE_MAX:
            if candidates and time.monotonic() - last_cand[0] >= CANDIDATE_QUIET:
                break
            await asyncio.sleep(0.05)

        sess.close_handle = hass.loop.call_later(SESSION_MAX_AGE, _close_session, hass, token)
        _LOGGER.debug(
            "Answer for %s with %d candidates", sess.entity_id, len(candidates)
        )
        # AI-Change_2026-Dec-09_092119: was  _inject_candidates(answer, candidates)  only;
        #   now also fixes mediaStreamId + filters candidates (see _fix_answer).
        fixed = _fix_answer(_inject_candidates(answer, candidates))
        _LOGGER.debug(
            "Answer for %s: %d candidate lines after clean-up",
            sess.entity_id, fixed.count("a=candidate"),
        )
        return self.json({"action": "answer", "sdp": fixed})


def _patch_go2rtc_stream_check() -> None:
    """AI-Change_2026-Dec-09_1415 (approved): stop HA re-adding go2rtc streams on every offer.

    HA's go2rtc provider adds generic cameras as "ffmpeg:<url>" and, before each WebRTC offer,
    checks that a producer's `url` equals that string. While a stream is RUNNING, go2rtc 1.9.x
    reports the producer url WITHOUT the "ffmpeg:" prefix (and with credentials masked), so the
    check fails and HA PUTs the stream again. That tears down the warm stream and its preload,
    so Google waits 10-13 s for a cold ffmpeg start and the Home app gives up ("Loading").
    This also accepts the un-prefixed / masked form. If HA renames the method, log and skip.
    """
    try:
        from homeassistant.components import go2rtc as ha_go2rtc
        provider_cls = ha_go2rtc.WebRTCProvider
        orig = provider_cls._is_added_stream_source
        userinfo = ha_go2rtc._USERINFO
    except (ImportError, AttributeError) as err:
        _LOGGER.warning("go2rtc stream-check patch not applied (HA changed?): %s", err)
        return
    if getattr(provider_cls, "_google_webrtc_bridge_stream_check", False):
        return

    def _is_added_stream_source(self, identifier, stream_source, producer_url):
        if orig(self, identifier, stream_source, producer_url):
            return True
        if producer_url and stream_source.startswith("ffmpeg:"):
            inner = stream_source[len("ffmpeg:"):]
            if producer_url in (inner, userinfo.sub("://***@", inner)):
                return True
        return False

    provider_cls._is_added_stream_source = _is_added_stream_source
    provider_cls._google_webrtc_bridge_stream_check = True
    _LOGGER.info("go2rtc stream-source check patched (running ffmpeg producers count as added)")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the bridge from `google_webrtc_bridge:` in configuration.yaml."""
    hass.http.register_view(GoogleWebRTCSignalView(hass))
    _patch_google_assistant_trait(hass)
    _patch_go2rtc_stream_check()  # AI-Change_2026-Dec-09_1415
    return True
