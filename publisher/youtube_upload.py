#!/usr/bin/env python3
"""Stdlib-only YouTube Data API v3 uploader and Notion embed helper.

Handles:
  1. OAuth2 Desktop App authorization with PKCE (localhost loopback callback)
     and automatic refresh-token rotation stored outside Git (0600).
  2. Resumable MP4 upload (`videos.insert`) with 256 KiB-aligned chunks,
     308 Resume Incomplete recovery, and idempotent local upload receipts.
  3. Native `.srt` caption upload (`captions.insert`), optional thumbnail
     upload (`thumbnails.set`), and optional playlist insertion.
  4. Live API readback verification (`videos.list` + `captions.list`),
     explicitly flagging if Google locked an unverified OAuth app to `private`.
  5. Idempotent Studio Notion external YouTube `video` block embedding.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"
YOUTUBE_UPLOAD_BASE = "https://www.googleapis.com/upload/youtube/v3"
NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
USER_AGENT = "DailyBriefYouTubeUploader/1.0"

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "daily-brief-publisher" / "youtube"
DEFAULT_CLIENT_SECRET = DEFAULT_CONFIG_DIR / "client_secret.json"
DEFAULT_TOKEN_FILE = DEFAULT_CONFIG_DIR / "token.json"
DEFAULT_STATE_FILE = DEFAULT_CONFIG_DIR / "uploads.json"
DEFAULT_PUBLISHER_CONFIG = Path.home() / ".config" / "daily-brief-publisher" / "config.json"

DEFAULT_SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
)

CHUNK_GRANULARITY = 256 * 1024  # YouTube resumable API requires multiples of 256 KiB
VALID_PRIVACY = ("private", "unlisted", "public")


class YouTubeAPIError(RuntimeError):
    """Structured error for YouTube Data API / OAuth failures."""

    def __init__(self, status: int, message: str, body: str = "") -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.body = body


def atomic_write_json(path: Path, payload: dict[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent == DEFAULT_CONFIG_DIR:
        os.chmod(path.parent, 0o700)
    data = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def load_client_secret(path: Path) -> dict[str, str]:
    if not path.exists():
        raise FileNotFoundError(
            f"OAuth client secret file not found: {path}. "
            "Download a Desktop App OAuth JSON from Google Cloud Console and save it there."
        )
    raw = json.loads(path.read_text(encoding="utf-8"))
    section = raw.get("installed") or raw.get("web") or raw
    client_id = str(section.get("client_id", "")).strip()
    client_secret = str(section.get("client_secret", "")).strip()
    auth_uri = str(section.get("auth_uri", "https://accounts.google.com/o/oauth2/auth")).strip()
    token_uri = str(section.get("token_uri", "https://oauth2.googleapis.com/token")).strip()
    if not client_id or not client_secret:
        raise ValueError(f"Invalid OAuth client secret JSON at {path}: missing client_id or client_secret")
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "auth_uri": auth_uri,
        "token_uri": token_uri,
    }


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: int = 60,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        body_text = raw.decode("utf-8", errors="replace")
        msg = _extract_api_error(body_text) or str(exc.reason)
        raise YouTubeAPIError(exc.code, msg, body_text) from exc

    parsed = json.loads(raw.decode("utf-8")) if raw.strip() else {}
    return status, resp_headers, parsed


def _extract_api_error(body_text: str) -> str:
    try:
        payload = json.loads(body_text)
    except json.JSONDecodeError:
        return body_text.strip()[:300]
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or ""
            errors = err.get("errors") or []
            reason = errors[0].get("reason") if errors and isinstance(errors[0], dict) else ""
            return f"{reason}: {msg}".strip(": ")
        if isinstance(err, str):
            desc = payload.get("error_description") or ""
            return f"{err}: {desc}".strip(": ")
    return body_text.strip()[:300]


def make_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_auth_url(
    client: dict[str, str],
    redirect_uri: str,
    state: str,
    code_challenge: str,
    scopes: tuple[str, ...] = DEFAULT_SCOPES,
) -> str:
    params = {
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{client['auth_uri']}?{urllib.parse.urlencode(params)}"


def run_oauth_flow(
    client_secret_path: Path,
    token_path: Path,
    *,
    port: int = 0,
    timeout: int = 300,
    open_browser: bool = True,
) -> dict[str, Any]:
    client = load_client_secret(client_secret_path)
    state = secrets.token_urlsafe(24)
    verifier, challenge = make_pkce_pair()
    result: dict[str, str] = {}
    done_event = threading.Event()

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/oauth2callback":
                self.send_response(404)
                self.end_headers()
                return
            query = urllib.parse.parse_qs(parsed.query)
            if query.get("state", [""])[0] != state:
                result["error"] = "OAuth state mismatch"
                self._send_html(400, "Authorization failed: state mismatch.")
                done_event.set()
                return
            if "error" in query:
                result["error"] = query["error"][0]
                self._send_html(400, f"Authorization failed: {query['error'][0]}")
                done_event.set()
                return
            code = query.get("code", [""])[0]
            if not code:
                self._send_html(400, "Missing authorization code.")
                return
            result["code"] = code
            self._send_html(
                200,
                "YouTube API authorization received. You can close this tab and return to your terminal.",
            )
            done_event.set()

        def _send_html(self, code: int, message: str) -> None:
            body = f"<!doctype html><html><body><h3>{message}</h3></body></html>".encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", port), CallbackHandler)
    actual_port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{actual_port}/oauth2callback"
    auth_url = build_auth_url(client, redirect_uri, state, challenge)

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        print(f"AUTH_URL={auth_url}", flush=True)
        if open_browser:
            webbrowser.open(auth_url)
        if not done_event.wait(timeout=timeout):
            raise TimeoutError(f"Timed out after {timeout}s waiting for OAuth callback on {redirect_uri}")
    finally:
        server.shutdown()
        server.server_close()

    if "error" in result:
        raise RuntimeError(f"OAuth authorization error: {result['error']}")

    form = urllib.parse.urlencode(
        {
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "code": result["code"],
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
    ).encode("utf-8")
    _, _, token_resp = _http_json(
        client["token_uri"],
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=form,
    )
    now = int(time.time())
    expires_in = int(token_resp.get("expires_in", 3600))
    stored = {
        "access_token": token_resp["access_token"],
        "refresh_token": token_resp.get("refresh_token", ""),
        "token_type": token_resp.get("token_type", "Bearer"),
        "scope": token_resp.get("scope", " ".join(DEFAULT_SCOPES)),
        "token_uri": client["token_uri"],
        "obtained_at": now,
        "expires_at": now + expires_in,
    }
    if not stored["refresh_token"]:
        raise RuntimeError(
            "Google did not return a refresh_token. Revoke previous app access in your Google Account "
            "and re-run auth with prompt=consent."
        )
    atomic_write_json(token_path, stored, mode=0o600)
    return {
        "ok": True,
        "token_file": str(token_path),
        "scopes": stored["scope"].split(),
        "expires_at": dt.datetime.fromtimestamp(stored["expires_at"], tz=dt.timezone.utc).isoformat(),
        "has_refresh_token": True,
    }


def get_valid_access_token(client_secret_path: Path, token_path: Path) -> str:
    if not token_path.exists():
        raise FileNotFoundError(
            f"OAuth token file not found: {token_path}. Run `python3 publisher/youtube_upload.py auth` first."
        )
    token_data = json.loads(token_path.read_text(encoding="utf-8"))
    now = int(time.time())
    if token_data.get("access_token") and int(token_data.get("expires_at", 0)) > now + 120:
        return str(token_data["access_token"])

    refresh_token = str(token_data.get("refresh_token", "")).strip()
    if not refresh_token:
        raise RuntimeError(f"Token at {token_path} is expired and has no refresh_token; re-run auth.")

    client = load_client_secret(client_secret_path)
    form = urllib.parse.urlencode(
        {
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    _, _, refreshed = _http_json(
        token_data.get("token_uri") or client["token_uri"],
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=form,
    )
    expires_in = int(refreshed.get("expires_in", 3600))
    token_data["access_token"] = refreshed["access_token"]
    token_data["expires_at"] = now + expires_in
    token_data["refreshed_at"] = now
    if refreshed.get("scope"):
        token_data["scope"] = refreshed["scope"]
    atomic_write_json(token_path, token_data, mode=0o600)
    return str(token_data["access_token"])


def _put_resumable_chunks(
    upload_url: str,
    file_path: Path,
    content_type: str,
    access_token: str,
    chunk_bytes: int,
) -> dict[str, Any]:
    total_size = file_path.stat().st_size
    if total_size == 0:
        raise ValueError(f"Cannot upload empty file: {file_path}")
    if chunk_bytes <= 0 or chunk_bytes % CHUNK_GRANULARITY != 0:
        raise ValueError("chunk_bytes must be a positive multiple of 256 KiB")

    offset = 0
    retries = 0
    max_retries = 5

    with file_path.open("rb") as handle:
        while offset < total_size:
            handle.seek(offset)
            chunk = handle.read(chunk_bytes)
            end = offset + len(chunk) - 1
            headers = {
                "Authorization": f"Bearer {access_token}",
                "User-Agent": USER_AGENT,
                "Content-Type": content_type,
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {offset}-{end}/{total_size}",
            }
            req = urllib.request.Request(upload_url, data=chunk, headers=headers, method="PUT")
            try:
                with urllib.request.urlopen(req, timeout=300) as resp:
                    raw = resp.read()
                    if resp.status in (200, 201):
                        return json.loads(raw.decode("utf-8")) if raw.strip() else {}
                    raise YouTubeAPIError(resp.status, "Unexpected status during chunk upload", raw.decode("utf-8", errors="replace"))
            except urllib.error.HTTPError as exc:
                if exc.code == 308:
                    range_hdr = exc.headers.get("Range")
                    if range_hdr and "-" in range_hdr:
                        offset = int(range_hdr.rsplit("-", 1)[1]) + 1
                    else:
                        offset = end + 1
                    retries = 0
                    continue
                if exc.code in (429, 500, 502, 503, 504) and retries < max_retries:
                    retries += 1
                    time.sleep(min(2**retries, 30))
                    offset = _query_resume_offset(upload_url, total_size, access_token)
                    continue
                body = exc.read().decode("utf-8", errors="replace")
                raise YouTubeAPIError(exc.code, _extract_api_error(body) or str(exc.reason), body) from exc

    raise RuntimeError("Upload loop exited without completion response from YouTube")


def _query_resume_offset(upload_url: str, total_size: int, access_token: str) -> int:
    req = urllib.request.Request(
        upload_url,
        data=b"",
        headers={
            "Authorization": f"Bearer {access_token}",
            "User-Agent": USER_AGENT,
            "Content-Length": "0",
            "Content-Range": f"bytes */{total_size}",
        },
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            if resp.status in (200, 201):
                return total_size
    except urllib.error.HTTPError as exc:
        if exc.code == 308:
            range_hdr = exc.headers.get("Range")
            if range_hdr and "-" in range_hdr:
                return int(range_hdr.rsplit("-", 1)[1]) + 1
            return 0
        body = exc.read().decode("utf-8", errors="replace")
        raise YouTubeAPIError(exc.code, _extract_api_error(body) or str(exc.reason), body) from exc
    return 0


def upload_video_resumable(
    access_token: str,
    video_path: Path,
    *,
    title: str,
    description: str,
    privacy_status: str = "unlisted",
    tags: list[str] | None = None,
    category_id: str = "28",
    language: str = "en",
    chunk_mb: int = 16,
) -> dict[str, Any]:
    if privacy_status not in VALID_PRIVACY:
        raise ValueError(f"privacy_status must be one of {VALID_PRIVACY}, got {privacy_status!r}")
    if not video_path.exists():
        raise FileNotFoundError(f"Video file not found: {video_path}")

    total_size = video_path.stat().st_size
    mime_type = mimetypes.guess_type(video_path.name)[0] or "video/mp4"
    metadata: dict[str, Any] = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "categoryId": category_id,
            "defaultLanguage": language,
            "defaultAudioLanguage": language,
        },
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": False,
        },
    }
    if tags:
        metadata["snippet"]["tags"] = tags

    init_url = f"{YOUTUBE_UPLOAD_BASE}/videos?uploadType=resumable&part=snippet,status"
    _, resp_headers, _ = _http_json(
        init_url,
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(total_size),
            "X-Upload-Content-Type": mime_type,
        },
        data=json.dumps(metadata, ensure_ascii=False).encode("utf-8"),
    )
    upload_url = resp_headers.get("location")
    if not upload_url:
        raise RuntimeError("YouTube resumable upload initiation did not return a Location header")

    chunk_bytes = max(1, chunk_mb) * 1024 * 1024
    return _put_resumable_chunks(upload_url, video_path, mime_type, access_token, chunk_bytes)


def upload_caption_srt(
    access_token: str,
    video_id: str,
    srt_path: Path,
    *,
    language: str = "en",
    name: str = "English",
    is_draft: bool = False,
) -> dict[str, Any]:
    if not srt_path.exists():
        raise FileNotFoundError(f"SRT file not found: {srt_path}")
    srt_bytes = srt_path.read_bytes()
    if not srt_bytes.strip():
        raise ValueError(f"SRT file is empty: {srt_path}")

    metadata = {
        "snippet": {
            "videoId": video_id,
            "language": language,
            "name": name,
            "isDraft": is_draft,
        }
    }
    init_url = f"{YOUTUBE_UPLOAD_BASE}/captions?uploadType=resumable&part=snippet"
    _, resp_headers, _ = _http_json(
        init_url,
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(len(srt_bytes)),
            "X-Upload-Content-Type": "application/x-subrip",
        },
        data=json.dumps(metadata, ensure_ascii=False).encode("utf-8"),
    )
    upload_url = resp_headers.get("location")
    if not upload_url:
        raise RuntimeError("YouTube caption resumable initiation did not return a Location header")

    _, _, uploaded = _http_json(
        upload_url,
        method="PUT",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/x-subrip",
            "Content-Length": str(len(srt_bytes)),
        },
        data=srt_bytes,
        timeout=120,
    )
    return uploaded


def upload_thumbnail(access_token: str, video_id: str, thumb_path: Path) -> dict[str, Any]:
    if not thumb_path.exists():
        raise FileNotFoundError(f"Thumbnail file not found: {thumb_path}")
    mime_type = mimetypes.guess_type(thumb_path.name)[0] or "image/png"
    raw = thumb_path.read_bytes()
    url = f"{YOUTUBE_UPLOAD_BASE}/thumbnails/set?videoId={urllib.parse.quote(video_id)}&uploadType=media"
    _, _, resp = _http_json(
        url,
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": mime_type,
            "Content-Length": str(len(raw)),
        },
        data=raw,
        timeout=120,
    )
    return resp


def add_to_playlist(access_token: str, playlist_id: str, video_id: str) -> dict[str, Any]:
    url = f"{YOUTUBE_API_BASE}/playlistItems?part=snippet"
    payload = {
        "snippet": {
            "playlistId": playlist_id,
            "resourceId": {
                "kind": "youtube#video",
                "videoId": video_id,
            },
        }
    }
    _, _, resp = _http_json(
        url,
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        data=json.dumps(payload).encode("utf-8"),
    )
    return resp


def verify_video(access_token: str, video_id: str) -> dict[str, Any]:
    vid_url = (
        f"{YOUTUBE_API_BASE}/videos?part=snippet,status,processingDetails"
        f"&id={urllib.parse.quote(video_id)}"
    )
    _, _, vid_resp = _http_json(
        vid_url,
        headers={"Authorization": f"Bearer {access_token}"},
    )
    items = vid_resp.get("items") or []
    if not items:
        raise RuntimeError(f"YouTube readback returned no video for id={video_id}")
    video = items[0]

    cap_url = f"{YOUTUBE_API_BASE}/captions?part=snippet&videoId={urllib.parse.quote(video_id)}"
    _, _, cap_resp = _http_json(
        cap_url,
        headers={"Authorization": f"Bearer {access_token}"},
    )
    captions = [
        {
            "id": c.get("id"),
            "language": (c.get("snippet") or {}).get("language"),
            "name": (c.get("snippet") or {}).get("name"),
            "status": (c.get("snippet") or {}).get("status"),
            "trackKind": (c.get("snippet") or {}).get("trackKind"),
        }
        for c in (cap_resp.get("items") or [])
    ]
    status = video.get("status") or {}
    snippet = video.get("snippet") or {}
    processing = video.get("processingDetails") or {}
    return {
        "video_id": video_id,
        "watch_url": f"https://www.youtube.com/watch?v={video_id}",
        "short_url": f"https://youtu.be/{video_id}",
        "title": snippet.get("title"),
        "channel_id": snippet.get("channelId"),
        "privacy_status": status.get("privacyStatus"),
        "upload_status": status.get("uploadStatus"),
        "rejection_reason": status.get("rejectionReason"),
        "processing_status": processing.get("processingStatus"),
        "captions": captions,
    }


def parse_edition_frontmatter(edition_path: Path) -> dict[str, Any]:
    text = edition_path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}
    block = text[4:end]
    parsed: dict[str, Any] = {}
    for line in block.splitlines():
        if ":" not in line:
            continue
        key, raw_val = line.split(":", 1)
        key = key.strip()
        val = raw_val.strip()
        try:
            parsed[key] = json.loads(val)
        except json.JSONDecodeError:
            parsed[key] = val.strip('"').strip("'")
    return parsed


def format_short_date(date_str: str) -> str:
    try:
        parsed = dt.date.fromisoformat(date_str)
    except ValueError:
        return date_str
    return f"{parsed.strftime('%b')} {parsed.day}, {parsed.year}"


def build_edition_metadata(
    edition_path: Path,
    *,
    chapters_path: Path | None = None,
    site_base_url: str | None = None,
) -> tuple[str, str, list[str]]:
    fm = parse_edition_frontmatter(edition_path)
    date_str = str(fm.get("date") or edition_path.stem)
    short_date = format_short_date(date_str)
    topic = str(fm.get("title") or "Daily AI & Developer Brief").strip()
    suffix = f" | Daily Brief · {short_date}"
    max_topic = 100 - len(suffix)
    if len(topic) > max_topic:
        topic = topic[: max(1, max_topic - 1)].rstrip(" -:,") + "…"
    title = f"{topic}{suffix}"

    lines: list[str] = []
    summary = str(fm.get("summary") or "").strip()
    if summary:
        lines.append(summary)
        lines.append("")

    if site_base_url:
        base = site_base_url.rstrip("/")
        clean_host = re.sub(r"^https?://", "", base)
        lines.append(f"Read the edition and primary sources: {base}/issues/{date_str}/")
        lines.append(f"Copy and paste: {clean_host}/issues/{date_str}/")
        lines.append("")

    if chapters_path and chapters_path.exists():
        chapter_text = chapters_path.read_text(encoding="utf-8").strip()
        if chapter_text:
            lines.append(chapter_text)
            lines.append("")

    raw_tags = fm.get("tags")
    tags = ["AI", "Developer News", "Daily AI Brief"]
    if isinstance(raw_tags, list):
        for tag in raw_tags:
            t = str(tag).strip()
            if t and t not in tags:
                tags.append(t)

    return title, "\n".join(lines).strip(), tags


def load_upload_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"uploads": {}}
    data = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("uploads"), dict):
        return {"uploads": {}}
    return data


def _load_notion_token(config_path: Path) -> str:
    if not config_path.exists():
        raise FileNotFoundError(f"Publisher config not found: {config_path}")
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    token_file = Path(os.path.expanduser(str(cfg["notion_token_file"])))
    token = token_file.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError(f"Notion token file is empty: {token_file}")
    return token


def _notion_request(token: str, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    _, _, parsed = _http_json(f"{NOTION_API_BASE}{path}", method=method, headers=headers, data=data)
    return parsed


def _list_block_children(token: str, block_id: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        qs = "?page_size=100" + (f"&start_cursor={urllib.parse.quote(cursor)}" if cursor else "")
        resp = _notion_request(token, "GET", f"/blocks/{block_id}/children{qs}")
        results.extend(resp.get("results") or [])
        if not resp.get("has_more"):
            break
        cursor = resp.get("next_cursor")
    return results


def _block_plain_text(block: dict[str, Any]) -> str:
    btype = block.get("type", "")
    payload = block.get(btype) or {}
    rich = payload.get("rich_text") or []
    return "".join(item.get("plain_text", "") for item in rich).strip()


def embed_youtube_in_notion(
    *,
    notion_page_id: str,
    youtube_url: str,
    publisher_config: Path = DEFAULT_PUBLISHER_CONFIG,
    after_heading: str = "Today in 90 seconds",
    section_heading: str = "Video walkthrough",
) -> dict[str, Any]:
    token = _load_notion_token(publisher_config)
    children = _list_block_children(token, notion_page_id)

    for block in children:
        btype = block.get("type")
        if btype == "video":
            vid = block.get("video") or {}
            ext_url = (vid.get("external") or {}).get("url")
            if ext_url == youtube_url:
                return {
                    "ok": True,
                    "already_present": True,
                    "page_id": notion_page_id,
                    "video_block_id": block.get("id"),
                    "youtube_url": youtube_url,
                }
        if btype == "heading_2" and _block_plain_text(block).lower() == section_heading.lower():
            return {
                "ok": True,
                "already_present": True,
                "page_id": notion_page_id,
                "existing_heading_id": block.get("id"),
                "youtube_url": youtube_url,
                "note": "Video walkthrough heading already exists; skipped to avoid duplicate section.",
            }

    after_block_id: str | None = None
    in_section = False
    for block in children:
        btype = block.get("type")
        if btype == "heading_2":
            text = _block_plain_text(block).lower()
            if in_section:
                break
            if text == after_heading.lower():
                in_section = True
                after_block_id = block.get("id")
                continue
        if in_section:
            after_block_id = block.get("id")

    new_blocks: list[dict[str, Any]] = [
        {
            "object": "block",
            "type": "heading_2",
            "heading_2": {
                "rich_text": [{"type": "text", "text": {"content": section_heading}}],
            },
        },
        {
            "object": "block",
            "type": "video",
            "video": {
                "type": "external",
                "external": {"url": youtube_url},
            },
        },
    ]
    payload: dict[str, Any] = {"children": new_blocks}
    if after_block_id:
        payload["after"] = after_block_id

    _notion_request(token, "PATCH", f"/blocks/{notion_page_id}/children", body=payload)

    # Readback verification
    updated_children = _list_block_children(token, notion_page_id)
    found_video_id: str | None = None
    for block in updated_children:
        if block.get("type") == "video":
            ext_url = ((block.get("video") or {}).get("external") or {}).get("url")
            if ext_url == youtube_url:
                found_video_id = block.get("id")
                break
    if not found_video_id:
        raise RuntimeError(f"Notion readback failed: YouTube video block {youtube_url} not found on {notion_page_id}")

    return {
        "ok": True,
        "already_present": False,
        "page_id": notion_page_id,
        "inserted_after": after_block_id,
        "video_block_id": found_video_id,
        "youtube_url": youtube_url,
    }


def cmd_auth(args: argparse.Namespace) -> int:
    summary = run_oauth_flow(
        args.client_secret,
        args.token_file,
        port=args.port,
        timeout=args.timeout,
        open_browser=not args.no_browser,
    )
    print(json.dumps(summary, indent=2))
    return 0


def cmd_upload(args: argparse.Namespace) -> int:
    video_path = args.video.resolve()
    file_sha = sha256_file(video_path)
    state_key = args.idempotency_key or file_sha
    state = load_upload_state(args.state_file)
    existing = state["uploads"].get(state_key)

    token = get_valid_access_token(args.client_secret, args.token_file)

    if existing and not args.force and existing.get("sha256") == file_sha:
        video_id = str(existing["video_id"])
        verified = verify_video(token, video_id)
        out = {
            "reused_existing": True,
            "state_key": state_key,
            "sha256": file_sha,
            **verified,
        }
        print(json.dumps(out, indent=2))
        return 0

    title = args.title
    description = args.description or ""
    tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()]

    if args.edition:
        ed_title, ed_desc, ed_tags = build_edition_metadata(
            args.edition,
            chapters_path=args.chapters_file,
            site_base_url=args.site_base_url,
        )
        title = title or ed_title
        if not description:
            description = ed_desc
        if not tags:
            tags = ed_tags
    elif args.description_file:
        description = args.description_file.read_text(encoding="utf-8").strip()
        if args.chapters_file and args.chapters_file.exists():
            ch = args.chapters_file.read_text(encoding="utf-8").strip()
            if ch:
                description = f"{description}\n\nChapters:\n{ch}".strip()
    elif args.chapters_file and args.chapters_file.exists():
        ch = args.chapters_file.read_text(encoding="utf-8").strip()
        if ch:
            description = f"{description}\n\nChapters:\n{ch}".strip()

    if not title:
        raise ValueError("Provide --title or --edition to determine the YouTube video title")

    uploaded = upload_video_resumable(
        token,
        video_path,
        title=title,
        description=description,
        privacy_status=args.privacy,
        tags=tags,
        category_id=args.category_id,
        language=args.language,
        chunk_mb=args.chunk_mb,
    )
    video_id = str(uploaded["id"])

    caption_id: str | None = None
    if args.srt:
        cap = upload_caption_srt(
            token,
            video_id,
            args.srt,
            language=args.caption_lang,
            name=args.caption_name,
        )
        caption_id = cap.get("id")

    thumb_uploaded = False
    if args.thumbnail:
        upload_thumbnail(token, video_id, args.thumbnail)
        thumb_uploaded = True

    playlist_item_id: str | None = None
    if args.playlist_id:
        pl = add_to_playlist(token, args.playlist_id, video_id)
        playlist_item_id = pl.get("id")

    verified = verify_video(token, video_id)
    actual_privacy = verified.get("privacy_status")
    privacy_downgraded = actual_privacy != args.privacy

    record = {
        "video_id": video_id,
        "watch_url": verified["watch_url"],
        "short_url": verified["short_url"],
        "sha256": file_sha,
        "video_file": str(video_path),
        "title": title,
        "requested_privacy": args.privacy,
        "actual_privacy": actual_privacy,
        "caption_id": caption_id,
        "playlist_item_id": playlist_item_id,
        "uploaded_at": dt.datetime.now(tz=dt.timezone.utc).isoformat(),
    }
    state["uploads"][state_key] = record
    atomic_write_json(args.state_file, state, mode=0o600)

    out = {
        "reused_existing": False,
        "state_key": state_key,
        "sha256": file_sha,
        "requested_privacy": args.privacy,
        "actual_privacy": actual_privacy,
        "privacy_downgraded": privacy_downgraded,
        "caption_id": caption_id,
        "thumbnail_uploaded": thumb_uploaded,
        "playlist_item_id": playlist_item_id,
        **verified,
    }
    if privacy_downgraded:
        out["privacy_note"] = (
            f"Requested {args.privacy!r} but YouTube stored {actual_privacy!r}. "
            "Unverified Google Cloud OAuth projects created after July 2020 are locked to 'private' "
            "until the project passes YouTube API audit."
        )

    if args.notion_page_id:
        out["notion_embed"] = embed_youtube_in_notion(
            notion_page_id=args.notion_page_id,
            youtube_url=verified["watch_url"],
            publisher_config=args.publisher_config,
        )

    print(json.dumps(out, indent=2))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    token = get_valid_access_token(args.client_secret, args.token_file)
    verified = verify_video(token, args.video_id)
    print(json.dumps(verified, indent=2))
    return 0


def cmd_embed_notion(args: argparse.Namespace) -> int:
    result = embed_youtube_in_notion(
        notion_page_id=args.notion_page_id,
        youtube_url=args.youtube_url,
        publisher_config=args.publisher_config,
        after_heading=args.after_heading,
    )
    print(json.dumps(result, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Upload Daily Brief walkthrough videos to YouTube via Data API v3 and embed in Notion."
    )
    parser.add_argument("--client-secret", type=Path, default=DEFAULT_CLIENT_SECRET)
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    sub = parser.add_subparsers(dest="command", required=True)

    p_auth = sub.add_parser("auth", help="Authorize Desktop OAuth2 client and save refresh token.")
    p_auth.add_argument("--port", type=int, default=0)
    p_auth.add_argument("--timeout", type=int, default=300)
    p_auth.add_argument("--no-browser", action="store_true")
    p_auth.set_defaults(func=cmd_auth)

    p_up = sub.add_parser("upload", help="Upload MP4 video + optional SRT captions to YouTube.")
    p_up.add_argument("--video", type=Path, required=True)
    p_up.add_argument("--edition", type=Path, help="Optional edition Markdown to derive title/description/tags.")
    p_up.add_argument("--title", help="Video title (overrides --edition title).")
    p_up.add_argument("--description", help="Video description text.")
    p_up.add_argument("--description-file", type=Path, help="Path to description text file.")
    p_up.add_argument("--chapters-file", type=Path, help="Path to YouTube 0:00 chapter timestamps file.")
    p_up.add_argument("--site-base-url", help="Optional public site base URL for edition link in description.")
    p_up.add_argument("--srt", type=Path, help="Optional English .srt caption track to upload.")
    p_up.add_argument("--caption-lang", default="en")
    p_up.add_argument("--caption-name", default="English")
    p_up.add_argument("--thumbnail", type=Path, help="Optional custom thumbnail PNG/JPG.")
    p_up.add_argument("--privacy", choices=VALID_PRIVACY, default="unlisted")
    p_up.add_argument("--tags", help="Comma-separated tags.")
    p_up.add_argument("--category-id", default="28")
    p_up.add_argument("--language", default="en")
    p_up.add_argument("--playlist-id", help="Optional YouTube playlist ID.")
    p_up.add_argument("--chunk-mb", type=int, default=16)
    p_up.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    p_up.add_argument("--idempotency-key", help="Logical key (e.g. YYYY-MM-DD) for idempotent retries.")
    p_up.add_argument("--force", action="store_true", help="Upload even if state file already matches sha256.")
    p_up.add_argument("--notion-page-id", help="Optional Notion page ID to embed the YouTube video block.")
    p_up.add_argument("--publisher-config", type=Path, default=DEFAULT_PUBLISHER_CONFIG)
    p_up.set_defaults(func=cmd_upload)

    p_ver = sub.add_parser("verify", help="Verify an uploaded YouTube video and its captions.")
    p_ver.add_argument("--video-id", required=True)
    p_ver.set_defaults(func=cmd_verify)

    p_emb = sub.add_parser("embed-notion", help="Embed a YouTube URL into a Notion Daily Brief page.")
    p_emb.add_argument("--notion-page-id", required=True)
    p_emb.add_argument("--youtube-url", required=True)
    p_emb.add_argument("--after-heading", default="Today in 90 seconds")
    p_emb.add_argument("--publisher-config", type=Path, default=DEFAULT_PUBLISHER_CONFIG)
    p_emb.set_defaults(func=cmd_embed_notion)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except YouTubeAPIError as exc:
        print(json.dumps({"ok": False, "status": exc.status, "error": exc.message}, indent=2), file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
