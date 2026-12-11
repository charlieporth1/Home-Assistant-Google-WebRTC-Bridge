# Google Home WebRTC Bridge for Home Assistant

A lightweight Home Assistant custom component (`google_webrtc_bridge`) that enables **WebRTC camera streaming** in the **Google Home** app using Home Assistant's built-in `go2rtc` WebRTC pipeline — without modifying Home Assistant core files on disk.

## Why This Exists

Home Assistant's built-in `google_assistant` `CameraStreamTrait` only advertises **HLS** streams to Google. The current Google Home mobile app rejects HLS streams (`"Received invalid media source. Stream will not start."`), causing cameras to appear as **"Camera unavailable"**.

This bridge advertises **WebRTC** alongside **HLS** for any camera backed by a WebRTC provider (`go2rtc`), allowing:

- **Google Home mobile app** to connect over **WebRTC** via `go2rtc`.
- **Nest Hub / Chromecast** devices (and cameras without WebRTC) to continue using the original **HLS** path unchanged.

## How It Works

1. **Runtime `CameraStreamTrait` Wrapping**
   At startup, the component patches `homeassistant.components.google_assistant.trait.CameraStreamTrait` in memory (nothing in HA core is edited on disk):
   - `sync_attributes()`: Advertises `cameraStreamSupportedProtocols: ["webrtc", "hls"]` and `cameraStreamNeedAuthToken: True` for cameras that have a WebRTC provider (`camera.webrtc_provider is not None`).
   - `execute()`: When Google requests `"webrtc"`, issues a one-time signaling URL, auth token, and ICE server list (from HA's `webrtc:` configuration). For non-WebRTC requests (such as Nest Hub / Chromecast), falls through to Home Assistant's original HLS implementation.

2. **WebRTC Signaling Endpoint**
   Registers `POST /api/google_webrtc_bridge/signal/<token>`:
   - Authenticated via the one-time signaling token in the URL and optional `Authorization: Bearer <token>` header.
   - `{"action": "offer", "sdp": "..."}`: Forwards the SDP offer to Home Assistant's camera WebRTC pipeline (`camera.async_handle_async_webrtc_offer` / `go2rtc`), collects trickled ICE candidates briefly (since Google Home does not use trickle ICE), injects them into the answer SDP, fixes `a=msid-semantic` for the Google Home player, filters out unusable/duplicate ICE candidates, and returns `{"action": "answer", "sdp": "..."}`.
   - `{"action": "end"}`: Closes the `go2rtc` session while keeping the token alive briefly (`120s`) so Google Home's tile-to-fullscreen transitions and retries on the same token succeed without `401` errors.

3. **`go2rtc` Warm-Stream Preservation Patch**
   Wraps `homeassistant.components.go2rtc.WebRTCProvider._is_added_stream_source` so running `ffmpeg:` producers reported by `go2rtc` 1.9.x (without the `ffmpeg:` prefix and with masked credentials) are recognized as already added. This prevents Home Assistant from tearing down warm/preloaded streams on every WebRTC offer.

## Requirements

- Home Assistant with:
  - The built-in [`google_assistant`](https://www.home-assistant.io/integrations/google_assistant/) integration configured and reachable over HTTPS via an external URL.
  - [`go2rtc`](https://www.home-assistant.io/integrations/go2rtc/) / WebRTC enabled for your cameras.
  - *(Recommended)* STUN/TURN servers configured under `webrtc:` in `configuration.yaml` (e.g., a `coturn` server) so remote playback works when direct connectivity to `go2rtc` on port `8555` is unavailable.

## Installation

1. Copy this directory into your Home Assistant configuration folder:

   ```text
   <config>/custom_components/google_webrtc_bridge/
   ├── __init__.py
   └── manifest.json
   ```

2. Add the integration to your `configuration.yaml`:

   ```yaml
   google_webrtc_bridge:
   ```

   *(Optional)* Ensure your `webrtc:` ICE servers are configured if you need TURN relay support:

   ```yaml
   webrtc:
     ice_servers:
       - url: stun:stun.l.google.com:19302
       - url: turns:turn.example.com:5349
         username: your_username
         credential: your_password
   ```

3. Restart Home Assistant.
4. Sync your devices in Google Home (say *"Hey Google, sync my devices"* or trigger a sync in the Google Home app).

## Configuration Constants

The following defaults are defined in [`__init__.py`](__init__.py):

| Constant | Default | Description |
| --- | --- | --- |
| `TOKEN_TTL` | `120` s | Lifetime of an unused or reset signaling token. |
| `SESSION_MAX_AGE` | `1800` s (30 min) | Hard cap for an active `go2rtc` session if Google never sends `"end"`. |
| `ANSWER_TIMEOUT` | `20` s | Max wait time for `go2rtc` to return an SDP answer (accommodates cold `ffmpeg` transcodes). |
| `CANDIDATE_QUIET` | `0.4` s | Stop collecting trickled ICE candidates once no new candidates arrive for this duration. |
| `CANDIDATE_MAX` | `2.0` s | Maximum total time spent collecting trickled ICE candidates after the answer arrives. |

## Troubleshooting

Enable debug logging in `configuration.yaml` to inspect signaling requests, candidate counts, and session lifecycle events:

```yaml
logger:
  logs:
    custom_components.google_webrtc_bridge: debug
```

## Removal / Rollback

1. Delete `<config>/custom_components/google_webrtc_bridge/`.
2. Remove `google_webrtc_bridge:` from `configuration.yaml`.
3. Restart Home Assistant.
4. Run **"Sync devices"** in Google Home.
