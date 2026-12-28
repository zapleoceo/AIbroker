"""Camera failures the Live relay can isolate from the voice stream."""
from __future__ import annotations

from typing import Literal

CameraIssue = Literal["invalid_base64", "jpeg_size", "jpeg_dimensions", "invalid_jpeg",
                      "camera_track_stopped", "video_stop_timeout"]


class CameraInputError(ValueError):
    def __init__(self, code: CameraIssue) -> None:
        super().__init__(code)
        self.code = code
