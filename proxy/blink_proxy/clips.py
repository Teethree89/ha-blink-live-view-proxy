"""Blink cloud and Sync Module local-storage clip helpers."""

from __future__ import annotations

import datetime
import hashlib
import logging
import urllib.parse
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from typing import Any

from aiohttp import ClientTimeout
from blinkpy import api as blink_api
from blinkpy.sync_module import BlinkSyncModule

from .blink import BlinkClient
from .constants import LOGGER_NAME
from .util import clip_filename, normalize_slug, parse_blink_time

LOGGER = logging.getLogger(LOGGER_NAME)
MOTION_LOOKBACK_SECONDS = 5 * 60
MOTION_STARTUP_HISTORY_SECONDS = 24 * 60 * 60
MOTION_MAX_PAGES = 5


def _media_path(url: Any) -> str | None:
    """The path of a Blink media URL, or None if it is not a usable one.

    The proxy adds the account's API host to this path before downloading with
    the Blink auth header.
    """
    if not isinstance(url, str) or not url:
        return None
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.urlunsplit(("", "", parts.path, parts.query, ""))
    return path if path.startswith("/") and not path.startswith("//") else None


async def _cloud_media(
    blink: Any, since: float, pages: int
) -> list[dict[str, Any]] | None:
    """Read BlinkPy clip pages, keeping clips from completed pages."""
    media: list[dict[str, Any]] | None = None
    seen_keys: set[str] = set()
    pagination_key = None
    for _page in range(pages):
        response = await blink_api.request_clips(
            blink, time=since, pagination_key=pagination_key
        )
        if response is None:
            LOGGER.warning("Blink's v4 clip list gave no usable answer")
            break
        if media is None:
            media = []
        media.extend(response["media"])
        pagination_key = response.get("pagination_key")
        if not pagination_key or pagination_key in seen_keys or not response["media"]:
            break
        seen_keys.add(pagination_key)
    return media


@dataclass
class _CloudMotion:
    first_refresh: float
    initialized: bool = False
    seen: dict[tuple[str, str], float] = field(default_factory=dict)

    def apply(
        self, sync: BlinkSyncModule, entries: list[dict[str, Any]], cutoff: float
    ) -> None:
        """Report newly visible clips, and keep each camera's latest recording."""
        self.seen = {
            key: created for key, created in self.seen.items() if created >= cutoff
        }
        names = {name.casefold(): name for name in sync.cameras}
        latest: dict[str, tuple[float, dict[str, str]]] = {}
        for entry in entries:
            name = names.get(str(entry.get("device_name", "")).casefold())
            if name is None or entry.get("deleted"):
                continue
            network = entry.get("network_id")
            if network is not None and str(network) != str(sync.network_id):
                continue
            try:
                path = _media_path(entry.get("media"))
                stamp = entry["created_at"]
                created = parse_blink_time(stamp).timestamp()
                ended = created + float(entry.get("clip_length") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            if path is None:
                continue

            record = {"clip": path, "time": stamp}
            if name not in latest or created > latest[name][0]:
                latest[name] = (created, record)

            # URLs may be signed again between polls. The path is stable on
            # entries for which Blink did not provide a separate ID.
            clip_id = entry.get("id") or entry.get("clip_id") or path.partition("?")[0]
            key = (name, str(clip_id))
            if created < cutoff or key in self.seen:
                continue
            self.seen[key] = created
            if self.initialized or ended > self.first_refresh:
                sync.last_records[name].append(record)
                if sync.arm:
                    sync.motion[name] = True

        for name, (created, record) in latest.items():
            records = sync.last_records[name]
            if all(created > parse_blink_time(row["time"]).timestamp() for row in records):
                records.append(record)
        self.initialized = True


def install_cloud_motion_polling() -> None:
    """Poll for late cloud clips while BlinkPy handles local-storage motion."""
    check_videos = BlinkSyncModule.check_new_videos
    if getattr(check_videos, "__wrapped__", None) is not None:
        return

    request_clips = blink_api.request_clips
    local_check: ContextVar[Any] = ContextVar("blink_local_clip_check", default=None)

    @wraps(request_clips)
    async def clips_for_check(
        blink: Any, time: float | None = None, pagination_key: str | None = None
    ) -> dict[str, Any] | None:
        # The account's cloud list was already requested by the wrapper
        # below. BlinkPy still needs an empty reply to run its local manifest
        # logic. Concurrent requests by the clip browser use the real API.
        if local_check.get() is blink:
            return {"media": [], "pagination_key": None}
        return await request_clips(blink, time=time, pagination_key=pagination_key)

    @wraps(check_videos)
    async def check_new_videos(sync: BlinkSyncModule) -> bool:
        blink = sync.blink
        last_refresh = blink.last_refresh
        if last_refresh is None:
            return await check_videos(sync)

        # Blink refreshes each sync module in turn with the same timestamp.
        # Fetch the account's clip list once and let each module use its rows.
        cutoff = last_refresh - max(MOTION_LOOKBACK_SECONDS, sync.motion_interval * 60)
        cached = getattr(blink, "_proxy_cloud_motion_poll", None)
        if cached is not None and cached[0] == last_refresh:
            entries = cached[1]
        else:
            entries = await _cloud_media(blink, cutoff, MOTION_MAX_PAGES)
            if entries is not None:
                # Keep startup history on its own page budget so a busy
                # account can still inspect the full recent window.
                if cached is None:
                    history_start = last_refresh - MOTION_STARTUP_HISTORY_SECONDS
                    if history_start < cutoff:
                        history = await _cloud_media(blink, history_start, MOTION_MAX_PAGES)
                        entries.extend(history or [])
                blink._proxy_cloud_motion_poll = (last_refresh, entries)

        state = getattr(sync, "_proxy_cloud_motion", None)
        if state is None:
            state = sync._proxy_cloud_motion = _CloudMotion(last_refresh)

        # Preserve the newest known recording even when a late clip or a
        # local manifest entry is older. BlinkPy retains the last row only
        # on the next check.
        previous = {
            name: records[-1] for name, records in sync.last_records.items() if records
        }
        token = local_check.set(blink)
        try:
            checked = await check_videos(sync)
        finally:
            local_check.reset(token)

        if checked:
            if entries is not None:
                state.apply(sync, entries, cutoff)
            for name, records in sync.last_records.items():
                records.sort(key=lambda record: parse_blink_time(record["time"]))
                last = previous.get(name)
                if last and (
                    not records or parse_blink_time(last["time"])
                    > parse_blink_time(records[-1]["time"])
                ):
                    records.append(last)

        return checked

    blink_api.request_clips = clips_for_check
    BlinkSyncModule.check_new_videos = check_new_videos  # type: ignore[method-assign]


class ClipManager:
    """Lists and downloads cloud and Sync Module local-storage clips."""

    def __init__(self, client: BlinkClient):
        self.client = client

    def _slug_for_name(self, camera_name: str) -> str:
        blink = self.client._require_blink()
        for name, camera in blink.cameras.items():
            if str(name).casefold() == str(camera_name).casefold():
                return self.client.camera_slug(camera, name)
            if str(camera.name).casefold() == str(camera_name).casefold():
                return self.client.camera_slug(camera, name)
        return normalize_slug(camera_name)

    async def list_clips(
        self,
        source: str = "both",
        camera_slug: str | None = None,
        hours: float = 24,
        pages: int = 3,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
            hours=hours
        )
        clips: list[dict[str, Any]] = []

        if source in ("both", "cloud"):
            clips.extend(await self._cloud_clips(since, camera_slug, pages))
        if source in ("both", "local"):
            clips.extend(await self._local_storage_clips(since, camera_slug))

        clips.sort(key=lambda clip: clip["created_at"], reverse=True)
        if limit is not None:
            clips = clips[:limit]
        return clips

    async def _cloud_clips(
        self,
        since: datetime.datetime,
        camera_slug: str | None,
        pages: int,
    ) -> list[dict[str, Any]]:
        blink = self.client._require_blink()
        clips: list[dict[str, Any]] = []

        for item in await _cloud_media(blink, since.timestamp(), pages) or []:
            if item.get("deleted"):
                continue
            camera_name = item.get("device_name") or item.get("camera_name")
            media_path = _media_path(item.get("media"))
            created_raw = item.get("created_at")
            if not camera_name or not media_path or not created_raw:
                continue

            slug = self._slug_for_name(camera_name)
            if camera_slug and slug != camera_slug:
                continue

            created_at = parse_blink_time(created_raw)
            if created_at < since:
                continue

            clips.append(
                {
                    "source": "cloud",
                    "slug": slug,
                    "camera_name": camera_name,
                    "created_at": created_at,
                    "size": item.get("size"),
                    "url": f"{blink.urls.base_url}{media_path}",
                }
            )
        return clips

    async def _local_storage_clips(
        self, since: datetime.datetime, camera_slug: str | None
    ) -> list[dict[str, Any]]:
        blink = self.client._require_blink()
        clips: list[dict[str, Any]] = []

        for sync_name, sync_module in blink.sync.items():
            if not getattr(sync_module, "local_storage", False):
                continue

            LOGGER.info("Refreshing local storage manifest for %s", sync_name)
            await sync_module.update_local_storage_manifest()
            storage = getattr(sync_module, "_local_storage", {})
            manifest_id = storage.get("last_manifest_id")
            manifest = list(storage.get("manifest", []))

            for item in manifest:
                camera_name = item.name
                slug = self._slug_for_name(camera_name)
                if camera_slug and slug != camera_slug:
                    continue

                created_at = parse_blink_time(item.created_at)
                if created_at < since:
                    continue

                clips.append(
                    {
                        "source": "local",
                        "slug": slug,
                        "camera_name": camera_name,
                        "created_at": created_at,
                        "size": item.size,
                        "url": f"{blink.urls.base_url}{item.url(manifest_id)}",
                        "item": item,
                    }
                )
        return clips

    async def save_clip(self, clip: dict[str, Any], output_dir: Path) -> Path:
        output_dir.mkdir(parents=True, exist_ok=True)
        response = await self.open_clip_response(clip)

        created_at = clip["created_at"]
        path = output_dir / clip_filename(
            clip["camera_name"], created_at, clip["source"]
        )
        try:
            path.write_bytes(await response.read())
        finally:
            response.close()
        return path

    async def open_clip_response(
        self, clip: dict[str, Any], *, timeout: ClientTimeout | None = None
    ):
        """Return an open HTTP response for the requested Blink clip."""
        blink = self.client._require_blink()

        item = clip.get("item")
        if item is not None:
            LOGGER.info("Preparing local storage clip %s", item.id)
            await item.prepare_download(blink)

        if timeout is not None:
            assert clip["source"] == "cloud" and item is None
            # BlinkPy 0.25.9's http_get drops timeout. Call the same signed-in
            # Auth.query path explicitly without changing refresh ownership.
            response = await blink.auth.query(
                url=clip["url"], headers=blink.auth.header, reqtype="get",
                stream=True, json_resp=False, timeout=timeout,
            )
            if response is None:
                raise RuntimeError("Blink original did not return a response")
            if response.status != 200:
                response.close()
                raise RuntimeError(f"Blink original returned HTTP {response.status}")
            return response

        response = await blink_api.http_get(
            blink,
            url=clip["url"],
            stream=True,
            json=False,
            timeout=90,
        )
        if response is None:
            raise RuntimeError(f"Failed to download {clip['url']}")
        if getattr(response, "status", None) != 200:
            try:
                body = await response.text()
            except Exception:  # noqa: BLE001
                body = ""
            response.close()
            message = f"Download returned HTTP {response.status}: {clip['url']}"
            if body:
                message = f"{message}\n{body}"
            raise RuntimeError(message)
        return response

def clip_id(clip: dict[str, Any]) -> str:
    """Return a stable, opaque ID for a Blink clip listing entry."""
    item = clip.get("item")
    item_id = str(getattr(item, "id", "") or "")
    created_at = clip["created_at"]
    if isinstance(created_at, datetime.datetime):
        created_at = created_at.isoformat()
    identity = "|".join(
        [
            str(clip.get("source", "")),
            str(clip.get("slug", "")),
            str(clip.get("camera_name", "")),
            str(created_at),
            str(clip.get("size", "")),
            item_id,
        ]
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]

def clip_download_url(
    clip: dict[str, Any],
    *,
    hours: float,
    pages: int,
    limit: int,
) -> str:
    """Return a proxy-relative download URL for a listed clip."""
    query = urllib.parse.urlencode(
        {
            "source": clip["source"],
            "camera": clip["slug"],
            "hours": str(hours),
            "pages": str(pages),
            "limit": str(limit),
        }
    )
    return f"/clips/{clip_id(clip)}.mp4?{query}"

def clip_thumbnail_url(
    clip: dict[str, Any],
    *,
    hours: float,
    pages: int,
    limit: int,
) -> str:
    """The first frame of a listed clip, on the same query the download uses."""
    return clip_download_url(clip, hours=hours, pages=pages, limit=limit).replace(
        ".mp4?", ".jpg?", 1
    )

def printable_clip(
    clip: dict[str, Any],
    download_url: str | None = None,
    thumbnail_url: str | None = None,
) -> dict[str, Any]:
    row = {
        "id": clip_id(clip),
        "source": clip["source"],
        "slug": clip["slug"],
        "camera_name": clip["camera_name"],
        "created_at": clip["created_at"].isoformat(),
        "size": clip.get("size"),
    }
    if download_url:
        row["download_url"] = download_url
    if thumbnail_url:
        row["thumbnail_url"] = thumbnail_url
    return row
