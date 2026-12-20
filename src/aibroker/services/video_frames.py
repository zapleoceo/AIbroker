"""One bounded local decode for both video.recognize legs. No URLs or native video."""
from __future__ import annotations

import base64
import json
import math
import subprocess
import tempfile
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any

from aibroker.agent.attachments import MAX_BYTES, MAX_FILES, MAX_TOTAL_BYTES
from aibroker.providers.media_inputs import block_kind, data_url_of, declared_mime
from aibroker.services.vision_payload import inline_media_problem

_DECODERS = BoundedSemaphore(1)    # per API process, held even if the client disconnects
_SAMPLES = min(5, MAX_FILES)


def _run(args: list[str], folder: Path) -> bytes:
    # Limit child resources, including file output and decoder threads. Force the
    # demuxer below: neither playlists nor a second, remote input are supported.
    cmd = ["prlimit", "--as=1073741824", "--cpu=15", "--fsize=5242880", "--",
           args[0], "-v", "error", "-max_alloc", "67108864", "-protocol_whitelist", "file",
           *args[1:]]
    return subprocess.run(cmd, cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=18, check=True,
                          env={"PATH": "/usr/bin:/bin", "OPENBLAS_NUM_THREADS": "1"}).stdout


def _sample(folder: Path, url: str) -> list[dict[str, Any]]:
    raw = base64.b64decode(url.split("base64,", 1)[1], validate=True)
    (folder / "clip").write_bytes(raw)
    fmt = (["-f", "matroska"] if declared_mime(url) == "video/webm" else
           ["-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0"])
    source = [*fmt, "-threads", "1", "-i", "clip"]
    # Count decoded frames under the same process limits. Container nb_frames
    # and nominal frame rates are unreliable for variable-rate video.
    probe = json.loads(_run(["ffprobe", "-count_frames", "-show_entries",
                            "format=duration:stream=codec_type,width,height,duration,sample_rate,nb_read_frames",
                            "-of", "json", *source], folder))
    streams = probe["streams"]
    videos = [s for s in streams if s["codec_type"] == "video"]
    if len(videos) != 1 or len(streams) > 8:
        raise ValueError("one video stream required")
    video = videos[0]
    duration = float(video.get("duration") or probe["format"]["duration"])
    if (not math.isfinite(duration) or not 0 < duration <= 120
            or not 0 < video["width"] * video["height"] <= 3840 * 2160):
        raise ValueError("video must be at most 120 s and 8.3 MP")
    count = int(video["nb_read_frames"])
    if count < 1:
        raise ValueError("empty video stream")
    # Reserve one slot for the actual final frame, even on sparse clips.
    # Use presentation times in ms for labels, never an inferred end time.
    slots = _SAMPLES - 1
    select = (f"eq(n,{count - 1})+lt(n,{count - 1})*lt(selected_n,{slots})"
              f"*gte(t+0.000001,selected_n*{duration / slots:.9f})")
    vf = (f"setpts=PTS-STARTPTS,select='{select}',"
          "scale=768:768:force_original_aspect_ratio=decrease")
    _run(["ffmpeg", "-nostdin", "-xerror", "-filter_threads", "1", *source,
          "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf, "-frames:v", str(_SAMPLES),
          "-vsync", "0", "-enc_time_base", "1:1000", "-threads", "1",
          "-frame_pts", "1", "%09d.png"], folder)
    images = sorted(folder.glob("*.png"))
    if not 0 < len(images) <= _SAMPLES or sum(p.stat().st_size for p in images) > MAX_TOTAL_BYTES:
        raise ValueError("invalid frame count or size")
    audio = next((s for s in streams if s["codec_type"] == "audio"), None)
    sound = f"present ({int(audio['sample_rate'])} Hz sample rate), not transcribed" if audio else "absent"
    blocks: list[dict[str, Any]] = [{"type": "text", "text": (
        f"Duration {duration:.3f} s. Audio: {sound}. Only sampled frames follow in time order. "
        "Describe visible changes with timestamps. Brief events can be missed. Do not infer speech.")}]
    for i, path in enumerate(images, 1):
        if path.stat().st_size > MAX_BYTES or not 0 <= int(path.stem) <= 120_000:
            raise ValueError("invalid frame")
        png = base64.b64encode(path.read_bytes()).decode("ascii")
        blocks.extend([{"type": "text", "text": f"Frame {i} at {int(path.stem)/1000:.3f} s"},
                       {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}}])
    return blocks


def video_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Allow a single user video and optional text. Never persist the original clip."""
    if len(messages) != 1 or messages[0].get("role") != "user":
        raise ValueError("video.recognize takes one user message")
    content = messages[0].get("content")
    if not isinstance(content, list) or not all(isinstance(b, dict) for b in content):
        raise ValueError("expected one inline video")
    clips = [b for b in content if block_kind(b) == "video"]
    if len(clips) != 1 or any(b.get("type") != "text" and b is not clips[0] for b in content):
        raise ValueError("only one video and text are allowed")
    if problem := inline_media_problem(messages):
        raise ValueError(problem)
    text = [b.get("text") for b in content if b.get("type") == "text"]
    if not all(isinstance(t, str) for t in text) or len("".join(text)) > 8000:
        raise ValueError("invalid video instruction")
    if not _DECODERS.acquire(blocking=False):
        raise BlockingIOError("video decoder busy")
    try:
        with tempfile.TemporaryDirectory(prefix="video-") as folder:
            blocks = _sample(Path(folder), data_url_of(clips[0]) or "")
    except (subprocess.SubprocessError, ValueError, TypeError, KeyError, OverflowError) as exc:
        raise ValueError("invalid or unsupported video (limit 120 s, 8.3 MP)") from exc
    finally:
        _DECODERS.release()
    return [{"role": "user", "content": [{"type": "text", "text": t} for t in text] + blocks}]
