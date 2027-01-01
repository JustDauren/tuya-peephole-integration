"""Camera entity for the Tuya Peephole Camera integration.

Live view as MJPEG. Opening it wakes the camera (see live_stream.py); the
still pictures that dashboards poll never do.
"""

from __future__ import annotations

from aiohttp import web
from homeassistant.components.camera import Camera, async_get_still_stream
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import TuyaPeepholeCoordinator
from .entity import TuyaPeepholeEntity
from .placeholder import waking_jpeg


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Tuya Peephole camera entity."""
    coordinator: TuyaPeepholeCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([TuyaPeepholeCamera(coordinator)])


class TuyaPeepholeCamera(TuyaPeepholeEntity, Camera):
    """The camera's live video.

    Without CameraEntityFeature.STREAM the frontend plays the MJPEG stream.
    """

    def __init__(self, coordinator: TuyaPeepholeCoordinator) -> None:
        """Initialize the camera entity.

        Args:
            coordinator: The Tuya Peephole coordinator instance.
        """
        TuyaPeepholeEntity.__init__(self, coordinator, "camera", "Camera")
        Camera.__init__(self)

    @property
    def is_streaming(self) -> bool:
        """Return True while the live stream is open."""
        return self.coordinator.live_stream.active

    @property
    def extra_state_attributes(self) -> dict[str, bool | int | float | str | None]:
        """Expose stream health without any signaling or connection data."""
        live = self.coordinator.live_stream
        last = live.last_video_packet
        return {
            "standby_stream": live.standby,
            "video_arriving": live.video_arriving,
            "last_video_packet": last.isoformat() if last is not None else None,
            "reconnects": live.reconnects,
            "last_session_seconds": live.last_session_seconds,
            "last_result": live.last_result,
            "video_transport": live.video_transport,
            "camera_declares": live.camera_declares,
            "keyframe_interval": live.keyframe_interval,
        }

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return the newest live picture, or else the last snapshot.

        Dashboards call this every few seconds, so it never opens a stream
        or wakes the camera.
        """
        return (
            self.coordinator.live_stream.last_jpeg
            or self.coordinator.last_snapshot
        )

    async def handle_async_mjpeg_stream(
        self, request: web.Request
    ) -> web.StreamResponse | None:
        """Wake the camera and serve its video until the viewer leaves.

        Starts with a "Waking camera" picture if there is no video yet. The
        last snapshot could be mistaken for live video.
        """
        if not self.available:
            return None
        live = self.coordinator.live_stream
        with live.open() as viewer:
            placeholder = None
            if live.last_jpeg is None:
                placeholder = await self.coordinator.hass.async_add_executor_job(
                    waking_jpeg
                )

            async def next_jpeg() -> bytes | None:
                nonlocal placeholder
                if placeholder is not None:
                    image, placeholder = placeholder, None
                    return image
                return await viewer.async_next_jpeg()

            return await async_get_still_stream(
                request, next_jpeg, self.content_type, 0
            )
