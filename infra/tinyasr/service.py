"""GPL-3.0-or-later isolated TinyASR pilot. No external network or credentials."""
from __future__ import annotations

import ctypes as c
import json
import math
import resource
import subprocess
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

_ROOT = Path(__file__).resolve().parent
_LANG = ("en", "ru", "uk")
_LIMIT = 2 * 1024 * 1024
_SECONDS = 30
_RATE = 16000
_MODEL = "tinyasr-en-ru-uk"
_CPU_SCALE = 1000


class AudioError(ValueError):
    pass


def decode(audio: bytes) -> bytes:
    """Decode complete short audio in memory; reject rather than silently truncate."""
    if not audio or len(audio) > _LIMIT:
        raise AudioError("audio size outside 1..2097152 bytes")
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "1",
             "-protocol_whitelist", "pipe", "-i", "pipe:0", "-vn", "-sn", "-dn", "-ac", "1",
             "-ar", str(_RATE), "-t", str(_SECONDS + 1), "-f", "f32le", "pipe:1"],
            input=audio, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=True,
        ).stdout
    except (subprocess.SubprocessError, OSError) as exc:
        raise AudioError("unsupported or invalid audio") from exc
    if not result or len(result) % 4 or len(result) > _SECONDS * _RATE * 4:
        raise AudioError("audio must be at most 30 seconds")
    return result


def _fn(lib, name, result, *args):
    function = getattr(lib, name)
    function.restype = result
    function.argtypes = args
    return function


def _memory_metric(name: str) -> float | None:
    try:
        return round(int((Path("/sys/fs/cgroup") / name).read_text()) / (1024 * 1024), 1)
    except (OSError, ValueError):
        return None


class Model:
    """Load native models once; HTTPServer serializes all use (one CPU thread)."""

    def __init__(self, root: Path = _ROOT):
        lib = c.CDLL(str(root / "libtinyasr.so"))
        ptr, size, text, i32, u32, pcm = c.c_void_p, c.c_size_t, c.c_char_p, c.c_int32, c.c_uint32, c.POINTER(c.c_float)
        self.version = _fn(lib, "tinyasr_version", u32)()
        if self.version != 10:
            raise RuntimeError("unexpected TinyASR API")
        load = _fn(lib, "tinyasr_load_file", ptr, text, text, ptr, size)
        self._free = _fn(lib, "tinyasr_free", None, ptr)
        count = _fn(lib, "tinyasr_lang_count", u32, ptr)
        language = _fn(lib, "tinyasr_lang", text, ptr, u32)
        self._lid_free = _fn(lib, "tinylid_free", None, ptr)
        lid_load = _fn(lib, "tinylid_load", ptr, text, size)
        lid_vad = _fn(lib, "tinylid_set_vad", i32, ptr, text, size)
        self._detect = _fn(lib, "tinylid_detect", i32, ptr, pcm, size, text, ptr, size, c.POINTER(c.c_float))
        self._start = _fn(lib, "tinyasr_file_new", ptr, ptr, text, u32, ptr, size)
        self._push = _fn(lib, "tinyasr_file_push", None, ptr, pcm, size)
        self._finish = _fn(lib, "tinyasr_file_finish", None, ptr)
        self._next = _fn(lib, "tinyasr_file_next", text, ptr)
        self._end = _fn(lib, "tinyasr_file_free", None, ptr)
        self._asr = self._lid = None
        error = c.create_string_buffer(512)
        models = root / "models"
        vad = models / "silero_vad.onnx"
        try:
            self._asr = load(bytes(models / "en-ru-uk.tzf"), bytes(vad), error, len(error))
            if not self._asr:
                raise RuntimeError("ASR model load failed")
            if {language(self._asr, index).decode() for index in range(count(self._asr))} != set(_LANG):
                raise RuntimeError("unexpected model language set")
            lid_data, vad_data = (models / "tinylid.bin").read_bytes(), vad.read_bytes()
            self._lid = lid_load(lid_data, len(lid_data))
            if not self._lid or lid_vad(self._lid, vad_data, len(vad_data)) != 0:
                raise RuntimeError("language model load failed")
        except Exception:
            self.close()
            raise

    def close(self):
        if self._lid:
            self._lid_free(self._lid)
            self._lid = None
        if self._asr:
            self._free(self._asr)
            self._asr = None

    def _words(self, handle):
        while raw := self._next(handle):
            yield from json.loads(raw)

    def recognize(self, audio: bytes, language: str) -> tuple[str, str | None, float | None]:
        samples = (c.c_float * (len(audio) // 4)).from_buffer_copy(audio)
        probability = None
        if language == "auto":
            name, chance = c.create_string_buffer(32), c.c_float()
            found = self._detect(self._lid, samples, len(samples), b"en,ru,uk", name, len(name), c.byref(chance))
            if found == 0:
                return "", None, None
            if found != 1:
                raise AudioError("language detection failed")
            language = name.value.decode()
            probability = float(chance.value)
        if language not in _LANG:
            raise AudioError("unsupported language")
        error = c.create_string_buffer(512)
        handle = self._start(self._asr, language.encode(), 4, error, len(error))
        if not handle:
            raise AudioError("recognition could not start")
        words = []
        try:
            self._push(handle, samples, len(samples))
            self._finish(handle)
            words.extend(self._words(handle))
        finally:
            self._end(handle)
        text = "".join(("" if index == 0 or word.get("join") else " ") + word["text"]
                       for index, word in enumerate(words))
        return text, language, probability

    def transcribe(self, audio: bytes, language: str) -> dict:
        started, cpu = time.perf_counter(), time.process_time()
        children = resource.getrusage(resource.RUSAGE_CHILDREN)
        pcm = decode(audio)
        text, detected, probability = self.recognize(pcm, language)
        elapsed = time.perf_counter() - started
        end_children = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu_used = time.process_time() - cpu + end_children.ru_utime - children.ru_utime + end_children.ru_stime - children.ru_stime
        duration = len(pcm) / (4 * _RATE)
        return {"text": text, "language": detected, "language_probability": probability,
                "provider": "tinyasr-pilot", "model": _MODEL, "duration_s": round(duration, 3),
                "latency_ms": round(elapsed * _CPU_SCALE), "rtf": round(elapsed / duration, 4),
                "cpu_ms": round(cpu_used * _CPU_SCALE),
                "rss_peak_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
                "decoder_peak_rss_mib": round(end_children.ru_maxrss / 1024, 1),
                "cgroup_memory_mib": _memory_metric("memory.current"),
                "cgroup_peak_mib": _memory_metric("memory.peak"),
                "input_tokens": 0, "output_tokens": 0, "audio_tokens": 0, "cost_usd": 0.0}


class Handler(BaseHTTPRequestHandler):
    """Local-only raw audio endpoint; no bodies, transcripts or addresses in logs."""

    def setup(self):
        super().setup()
        self.connection.settimeout(20)

    def log_message(self, _format, *_args):
        return

    def _json(self, code, data):
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"ready": True, "api_version": self.server.model.version, "model": _MODEL})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        path = urlsplit(self.path)
        query = parse_qs(path.query, keep_blank_values=True)
        language = query.get("language", ["auto"])
        if path.path != "/transcribe":
            self._json(404, {"error": "not found"})
            return
        if set(query) - {"language"} or len(language) != 1 or language[0] not in ("auto", *_LANG):
            self._json(400, {"error": "language must be auto, en, ru or uk"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = 0
        if size > _LIMIT:
            self._json(413, {"error": "audio too large"})
            return
        if size <= 0 or self.headers.get("Transfer-Encoding"):
            self._json(400, {"error": "valid Content-Length required"})
            return
        try:
            data = self.rfile.read(size)
            if len(data) != size:
                raise AudioError("truncated audio")
            result = self.server.model.transcribe(data, language[0])
            if result.get("language_probability") is not None and not math.isfinite(result["language_probability"]):
                raise AudioError("language detection failed")
            self._json(200, result)
        except AudioError as exc:
            self._json(422, {"error": str(exc)})
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            self._json(500, {"error": "recognition failed"})


def main():
    model = Model()
    try:
        with HTTPServer(("127.0.0.1", 8080), Handler) as server:
            server.model = model
            server.serve_forever()
    finally:
        model.close()


if __name__ == "__main__":
    main()
