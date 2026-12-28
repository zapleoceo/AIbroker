"""Standalone pilot entry point and strict isolation, without any provider or network."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import urllib.error
import urllib.request
import wave
from io import BytesIO
from pathlib import Path
from threading import Thread

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "infra" / "tinyasr" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


service = _load("service")
benchmark = _load("benchmark")


def test_pilot_has_no_route_or_access():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    pilot = compose["services"]["tinyasr"]
    assert pilot["network_mode"] == "none" and pilot["read_only"]
    assert pilot["cpus"] == 1 and pilot["mem_limit"] == "384m"
    assert pilot["cap_drop"] == ["ALL"]
    assert not set(pilot) & {"ports", "environment", "env_file", "volumes", "privileged", "profiles"}
    for name, config in compose["services"].items():
        if name != "tinyasr":
            assert "tinyasr" not in config.get("depends_on", {})
    assert len((ROOT / "infra/tinyasr/models.sha256").read_text().splitlines()) == 3


def _wav(seconds=1):
    stream = BytesIO()
    with wave.open(stream, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"\x00\x00" * (seconds * 16000))
    return stream.getvalue()


def test_decode_limits(monkeypatch):
    # CI ordinary Python image may not have ffmpeg; fake only the decoder output here.
    monkeypatch.setattr(service.subprocess, "run", lambda *args, **kwargs:
                        type("Proc", (), {"stdout": b"\x00" * 64000})())
    assert len(service.decode(_wav())) == 64000
    with pytest.raises(service.AudioError):
        service.decode(b"")
    with pytest.raises(service.AudioError):
        service.decode(b"x" * (service._LIMIT + 1))
    monkeypatch.setattr(service.subprocess, "run", lambda *args, **kwargs:
                        type("Proc", (), {"stdout": b"\x00" * (31 * 64000)})())
    with pytest.raises(service.AudioError):
        service.decode(_wav())


def test_http_contract_checks_raw_upload_and_language():
    class Mock:
        version = 10

        def transcribe(self, data, lang):
            assert data == b"voice"
            return {"language": lang, "text": "test", "language_probability": None}

    with service.HTTPServer(("127.0.0.1", 0), service.Handler) as server:
        server.model = Mock()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:" + str(server.server_port)
        try:
            with urllib.request.urlopen(base + "/health", timeout=3) as response:
                assert json.load(response)["api_version"] == 10
            request = urllib.request.Request(base + "/transcribe?language=auto", data=b"voice")
            with urllib.request.urlopen(request, timeout=3) as response:
                assert json.load(response)["text"] == "test"
            for suffix, data in (("?language=ru,uk", b"voice"), ("", b"")):
                with pytest.raises(urllib.error.HTTPError) as exc:
                    urllib.request.urlopen(urllib.request.Request(base + "/transcribe" + suffix, data=data), timeout=3)
                assert exc.value.code == 400
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_wer_reports_real_errors():
    assert benchmark.wer("Привет, мир!", "привет мир") == 0
    assert benchmark.wer("один два три", "один четыре") == 0.6667
    assert benchmark.wer("hello world", "hello world today") == 0.5


def test_six_natural_fixtures_are_pinned_and_attributed():
    folder = ROOT / "infra" / "tinyasr" / "fixtures"
    samples = json.loads((folder / "samples.json").read_text())
    assert sorted(item["language"] for item in samples) == ["en", "en", "ru", "ru", "uk", "uk"]
    for item in samples:
        assert "CC BY 4.0" in item["license"] and item["text"] and item["source_revision"]
        assert hashlib.sha256((folder / (item["id"] + ".ogg")).read_bytes()).hexdigest() == item["sha256"]
