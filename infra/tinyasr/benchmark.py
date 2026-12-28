"""Opt-in operator benchmark: six public natural speech clips, identical bytes, no retries."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import time
import unicodedata
import urllib.request

_CONTAINER = "aibroker-tinyasr"
_BROKER = "https://aib.zapleo.com/v1/transcribe?workflow=tinyasr-benchmark&key_tier=auto"
_CLIENT = ("import sys,urllib.request; data=sys.stdin.buffer.read(); "
           "r=urllib.request.Request('http://127.0.0.1:8080/transcribe?language=auto',data=data); "
           "sys.stdout.buffer.write(urllib.request.urlopen(r,timeout=90).read())")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never pass a project key to a redirected host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _docker(*command: str, audio: bytes | None = None) -> bytes:
    return subprocess.run(
        ["docker", "exec", "-i", _CONTAINER, *command], input=audio,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=120,
        env={name: value for name, value in os.environ.items() if name != "AIBROKER_BENCHMARK_PROJECT_KEY"},
    ).stdout


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold(), re.UNICODE)


def wer(reference: str, hypothesis: str) -> float:
    """Word error rate, case and punctuation normalized; substitutions/insertions/deletions."""
    truth, got = _words(reference), _words(hypothesis)
    row = list(range(len(got) + 1))
    for index, token in enumerate(truth, 1):
        next_row = [index]
        for i, answer in enumerate(got, 1):
            next_row.append(min(next_row[-1] + 1, row[i] + 1, row[i - 1] + (token != answer)))
        row = next_row
    return round(row[-1] / len(truth), 4) if truth else 0.0


def _baseline(audio: bytes, key: str) -> dict:
    boundary = "tinyasr-benchmark-" + hashlib.sha256(audio).hexdigest()[:24]
    data = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"sample.ogg\"\r\n"
            "Content-Type: audio/ogg\r\n\r\n").encode() + audio + f"\r\n--{boundary}--\r\n".encode()
    request = urllib.request.Request(
        _BROKER, data=data,
        headers={"X-Project-Key": key, "Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    started = time.perf_counter()
    with urllib.request.build_opener(NoRedirect).open(request, timeout=180) as response:
        value = json.load(response)
    # Do not include key labels or invent token counts. request_id allows the owner
    # to retrieve actual usage later using existing Broker management access.
    return {**{field: value.get(field) for field in (
        "text", "provider", "model", "model_served", "latency_ms", "cost_usd", "request_id",
        "input_tokens", "output_tokens", "audio_tokens")},
        "wall_ms": round((time.perf_counter() - started) * 1000)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-only", action="store_true", help="No Broker requests")
    parser.add_argument("--count", type=int, choices=range(1, 7), default=6)
    args = parser.parse_args()
    if not args.local_only and args.count < 4:
        parser.error("production comparison needs four to six samples")
    key = "" if args.local_only else os.environ.get("AIBROKER_BENCHMARK_PROJECT_KEY", "")
    if not args.local_only and not key:
        parser.error("AIBROKER_BENCHMARK_PROJECT_KEY must be provided by the authorized operator")
    samples = json.loads(_docker("cat", "/opt/tinyasr/samples/samples.json"))
    if len(samples) < args.count:
        raise ValueError("not enough benchmark samples")
    for sample in samples[:args.count]:
        ident = sample["id"]
        if not re.fullmatch(r"(?:ru|uk|en)[12]", ident):
            raise ValueError("unexpected sample id")
        audio = _docker("cat", f"/opt/tinyasr/samples/{ident}.ogg")
        if hashlib.sha256(audio).hexdigest() != sample["sha256"]:
            raise ValueError("unexpected benchmark audio checksum")
        tiny = json.loads(_docker("python", "-c", _CLIENT, audio=audio))
        if tiny.get("duration_s", 0) <= 0:
            raise RuntimeError("TinyASR test audio was not decoded")
        row = {"sample": ident, "language": sample["language"], "reference": sample["text"],
               "audio_sha256": hashlib.sha256(audio).hexdigest(),
               "tinyasr": {**tiny, "wer": wer(sample["text"], tiny["text"])}}
        if not args.local_only:
            # One call per clip, serial. On errors stop; never repeat an unknown outcome.
            base = _baseline(audio, key)
            duration = tiny["duration_s"]
            base.update(wer=wer(sample["text"], base["text"]),
                        rtf=round(base["wall_ms"] / (1000 * duration), 4))
            row["baseline"] = base
        print(json.dumps(row, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
