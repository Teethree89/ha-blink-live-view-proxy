"""Keep one slow Blink thumbnail or clip download from stopping the proxy (#97).

blinkpy 0.25.9's BlinkCamera.update_images downloads each camera's latest
thumbnail and its latest clip. Blink.start() asks for both on every camera,
one after another (force_cache=True), and a refresh asks for the clip again
whenever motion is detected. blinkpy guards the request, but not the body
read that follows it (`await response.read()`): a download that stalls after
its headers raises a bare TimeoutError out of Blink.start(), and the proxy
dropped the session it had just refreshed and served no cameras until it was
restarted.

The proxy never reads blinkpy's clip cache (ClipManager serves clips), so the
clip download is skipped outright, and a failed thumbnail read is logged and
retried at the next refresh instead of escaping.
"""

from __future__ import annotations

import logging
from typing import Any

import aiohttp
from blinkpy.camera import BlinkCamera

LOGGER = logging.getLogger("blink-liveview-proxy")

# A stalled body raises TimeoutError; a cut-off one raises a ClientError such
# as ClientPayloadError. Cancellation is deliberately not caught.
MEDIA_ERRORS = (TimeoutError, aiohttp.ClientError)


def install_camera_media_guard() -> None:
    """Patch BlinkCamera.update_images once. Safe to call twice."""
    current = BlinkCamera.update_images
    if getattr(current, "__wrapped__", None) is not None:
        return

    async def update_images(
        self: Any, config: Any, force_cache: bool = False, expire_clips: bool = True
    ) -> None:
        # Shadow get_media on this camera for the duration of the call only,
        # keeping any instance override that was already there.
        shadowed = self.__dict__.get("get_media")
        get_media = self.get_media

        async def images_only(media_type: str = "image") -> Any:
            if str(media_type).lower() == "video":
                return None
            return await get_media(media_type)

        self.get_media = images_only
        previous_thumbnail = self.thumbnail
        try:
            await current(
                self, config, force_cache=force_cache, expire_clips=expire_clips
            )
        except MEDIA_ERRORS as err:
            # blinkpy records the new thumbnail URL before downloading it.
            # Putting the old one back makes the next refresh try again.
            self.thumbnail = previous_thumbnail
            LOGGER.warning(
                "Could not download the latest Blink image for %s (%s); "
                "will try again at the next refresh",
                self.name,
                type(err).__name__,
            )
        finally:
            if shadowed is None:
                self.__dict__.pop("get_media", None)
            else:
                self.get_media = shadowed

    update_images.__wrapped__ = current  # type: ignore[attr-defined]
    BlinkCamera.update_images = update_images  # type: ignore[method-assign]
