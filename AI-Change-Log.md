# AI Change Log

This document tracks AI-assisted changes made to the `google_webrtc_bridge` Home Assistant custom component.

---

## 2026-12-11 — Project Documentation

- **Files added:** `README.md`, `AI-Change-Log.md`
- **Summary:**
  - Created `README.md` documenting purpose, architecture, runtime patches, installation, configuration constants, troubleshooting, and rollback steps.
  - Created `AI-Change-Log.md` consolidating all tracked `AI-Change_*` entries from `__init__.py` and repository history.

---

## 2026-12-09 14:15 (`AI-Change_2026-Dec-09_1415`) — Prevent `go2rtc` Warm-Stream Teardown

- **Status:** Approved
- **File modified:** `__init__.py`
- **Problem:** Home Assistant's `go2rtc` WebRTC provider adds generic cameras as `ffmpeg:<url>` and checks before each WebRTC offer whether an active producer's `url` matches that string. While a stream is running, `go2rtc` 1.9.x reports the producer URL without the `ffmpeg:` prefix (and with masked credentials), causing the check to fail. HA then re-PUTs the stream, tearing down the warm/preloaded stream and forcing a 10–13 second cold `ffmpeg` restart, causing the Google Home app to give up on `"Loading"`.
- **Change:**
  - Added `_patch_go2rtc_stream_check()` and invoked it during `async_setup()`.
  - Wraps `homeassistant.components.go2rtc.WebRTCProvider._is_added_stream_source` to also accept the un-prefixed and credential-masked forms of `ffmpeg:` stream sources.
  - Logs a warning and skips gracefully if Home Assistant changes internal attribute names.

---

## 2026-12-09 14:05 (`AI-Change_2026-Dec-09_1405`) — Keep Signaling Token Alive on `"end"`

- **Status:** Approved
- **File modified:** `__init__.py`
- **Problem:** When moving from the camera list tile to full-screen view, the Google Home app sends `{"action": "end"}` and then immediately sends a new `"offer"` on the **same** signaling token. Previously, `"end"` called `_close_session()`, deleting the token and causing the follow-up offer to fail with `401 Unknown or expired session`.
- **Change:**
  - Updated the `action == "end"` handler in `GoogleWebRTCSignalView.post()` to call `_reset_for_retry(hass, token)` instead of `_close_session(hass, token)`.
  - The `go2rtc` session is still closed immediately, while the token remains usable for `TOKEN_TTL` (120 s) before being cleaned up by `_expire_unused()`.

---

## 2026-12-09 11:00 (`AI-Change_2026-Dec-09_1100`) — Retry Resilience & Longer Answer Timeout

- **Status:** Approved
- **File modified:** `__init__.py`
- **Problem:**
  1. Cold camera streams requiring `ffmpeg` transcoding (e.g., MJPEG to H.264) took ~10 seconds to produce an SDP answer, hitting the 10-second `ANSWER_TIMEOUT` and returning `502`.
  2. On timeout/failure or when the user tapped Retry in Google Home, the app re-offered on the same signaling token, which previously resulted in `401` (token deleted on error) or `409 Conflict` (token marked as already started).
- **Change:**
  - Increased `ANSWER_TIMEOUT` from `10` to `20` seconds.
  - Added `_reset_for_retry(hass, token)` to cancel timers and close the `go2rtc` session while preserving the token for `TOKEN_TTL` (120 s).
  - Updated `GoogleWebRTCSignalView.post()` to call `_reset_for_retry()` instead of returning `409` when a new offer arrives on an active token, and instead of `_close_session()` when an offer fails or times out (`502`).

---

## 2026-12-09 09:21:19 (`AI-Change_2026-Dec-09_092119`) — SDP Answer Clean-Up for Google Home App

- **File modified:** `__init__.py`
- **Problem:**
  1. `go2rtc` returns `a=msid-semantic:WMS *` in its SDP answer. The Google Home app logged `"Could not find mediaStreamId from answer"` and, even though H.264 frames arrived and decoded, never attached the video track to the player (endless loading spinner).
  2. Unusable and duplicate ICE candidates (loopback, link-local, non-mDNS FQDN hostnames, and candidates emitted both inline and via trickle ICE) slowed ICE negotiation and risked parser issues.
- **Change:**
  - Added `_BAD_CAND_PREFIXES`, `_candidate_ok()`, and `_fix_answer()`.
  - Rewrote `a=msid-semantic` to explicitly name the stream ID extracted from `a=msid:<id> ...` (defaulting to `go2rtc`), inserting the line if absent.
  - Filtered out loopback (`127.`, `::1`), link-local (`169.254.`, `fe80:`), hostname/FQDN candidates, and duplicate candidate lines.
  - Applied `_fix_answer(_inject_candidates(answer, candidates))` before returning the JSON answer and updated debug logging to report the post-cleanup candidate count.

---

## 2026-12-07 17:24:26 (`AI-Change_2026-Dec-07_172426`) — Initial Implementation

- **Files added:** `__init__.py`, `manifest.json`
- **Original log reference:** `~/HA-Google-Home-Cameras-AI-changes-change-log_2026-Dec-07_172426.md`
- **Summary:**
  - Created the `google_webrtc_bridge` Home Assistant custom component (`v1.0.0`).
  - Added runtime monkey-patching of `google_assistant`'s `CameraStreamTrait.sync_attributes` and `CameraStreamTrait.execute` to offer `["webrtc", "hls"]` for `go2rtc`-backed cameras while preserving HLS fallback for Nest Hub / Chromecast.
  - Implemented `GoogleWebRTCSignalView` (`POST /api/google_webrtc_bridge/signal/<token>`) bridging Google Home's non-trickle WebRTC signaling to Home Assistant's camera WebRTC pipeline (`go2rtc`), including ICE server forwarding from HA's `webrtc:` config, candidate collection/injection (`_inject_candidates`), token expiration (`TOKEN_TTL`), and session max-age cleanup (`SESSION_MAX_AGE`).
