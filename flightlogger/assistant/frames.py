"""Grab single video frames as JPEG bytes with ffmpeg (no Qt)."""
from __future__ import annotations

import subprocess
from pathlib import Path

from ..video.export import ExportError, probe_video

FRAME_TIMEOUT_S = 20


def grab_frames(video_path, video_times: list[float], width: int = 768) -> list[bytes]:
    """One JPEG per entry of ``video_times`` (seconds in the video), scaled to ``width`` pixels
    wide. ValueError for a negative time or one beyond the video duration; RuntimeError (with
    the tail of ffmpeg's stderr) if ffmpeg fails or times out (20 s per frame)."""
    path = Path(video_path)
    if not path.is_file():
        raise FileNotFoundError(f"Video not found: {path}")
    try:
        duration = float(probe_video(path)["duration"])
    except ExportError as e:
        raise RuntimeError(f"Could not read video: {e}") from e
    width = max(16, int(width)) // 2 * 2
    for t in video_times:
        if t < 0 or (duration > 0 and t > duration):
            raise ValueError(f"Video time {t:.2f} s is outside the video (0 to {duration:.2f} s)")
    out = []
    for t in video_times:
        t = max(0.0, min(float(t), duration - 0.05)) if duration > 0.05 else 0.0
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", str(path),
               "-frames:v", "1", "-vf", f"scale={width}:-2", "-f", "image2pipe",
               "-vcodec", "mjpeg", "-q:v", "4", "pipe:1"]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=FRAME_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"ffmpeg timed out after {FRAME_TIMEOUT_S} s at t={t:.2f} s") from None
        except OSError as e:
            raise RuntimeError(f"Could not start ffmpeg: {e}") from e
        if r.returncode != 0 or not r.stdout:
            tail = "\n".join(r.stderr.decode("utf-8", "replace").strip().splitlines()[-8:])
            raise RuntimeError(f"ffmpeg failed to grab a frame at t={t:.2f} s: {tail}")
        out.append(r.stdout)
    return out
