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


@pytest.fixture
def mocked_comparison(monkeypatch):
    """Use the six pinned clips and fake only Docker/provider transport."""
    import sys
    from types import SimpleNamespace

    folder = ROOT / "infra" / "tinyasr" / "fixtures"
    manifest = (folder / "samples.json").read_bytes()
    samples = json.loads(manifest)
    audio = [(folder / (item["id"] + ".ogg")).read_bytes() for item in samples]
    local_calls, provider_calls = [], []
    state = SimpleNamespace(error=None, local_calls=local_calls, provider_calls=provider_calls,
                            samples=samples, audio=audio)
    fake_key = "synthetic-test-key-not-a-credential"
    monkeypatch.setenv("AIBROKER_BENCHMARK_PROJECT_KEY", fake_key)
    monkeypatch.setattr(sys, "argv", ["benchmark.py"])

    def docker_run(command, **kwargs):
        assert command[:3] == ["docker", "exec", "-i"]
        assert command[3] == benchmark._CONTAINER
        assert "AIBROKER_BENCHMARK_PROJECT_KEY" not in kwargs["env"]
        if command[4] == "cat":
            name = Path(command[5]).name
            result = manifest if name == "samples.json" else (folder / name).read_bytes()
        else:
            assert command[4:] == ["python", "-c", benchmark._CLIENT]
            index = len(local_calls)
            local_calls.append(kwargs["input"])
            assert kwargs["input"] == audio[index]
            result = json.dumps({"text": samples[index]["text"], "duration_s": 2,
                                 "input_tokens": 0, "output_tokens": 0, "audio_tokens": 0,
                                 "cost_usd": 0}).encode()
        return SimpleNamespace(stdout=result)

    class Opener:
        def open(self, request, timeout):
            index = len(provider_calls)
            provider_calls.append(request)
            assert request.full_url == benchmark._BROKER and request.method == "POST"
            assert request.get_header("X-project-key") == fake_key
            assert timeout == 180
            boundary = request.get_header("Content-type").split("boundary=")[1]
            start = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                     'filename="sample.ogg"\r\nContent-Type: audio/ogg\r\n\r\n').encode()
            end = f"\r\n--{boundary}--\r\n".encode()
            assert request.data == start + audio[index] + end
            if state.error is not None and index == 2:
                raise state.error
            value = {"text": samples[index]["text"], "provider": "fake-provider",
                     "model": "requested-model", "model_served": "served-model",
                     "latency_ms": 123, "cost_usd": 0.004, "request_id": f"req-{index}"}
            if index % 2 == 0:
                value.update(input_tokens=21, output_tokens=13, audio_tokens=9)
            return BytesIO(json.dumps(value).encode())

    def build_opener(handler):
        assert handler is benchmark.NoRedirect
        return Opener()

    monkeypatch.setattr(benchmark.subprocess, "run", docker_run)
    monkeypatch.setattr(benchmark.urllib.request, "build_opener", build_opener)
    return state


def test_paid_comparison_same_six_bytes_and_actual_usage(mocked_comparison, capsys):
    benchmark.main()
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert mocked_comparison.local_calls == mocked_comparison.audio
    assert len(mocked_comparison.provider_calls) == len(rows) == 6
    for index, row in enumerate(rows):
        assert row["sample"] == mocked_comparison.samples[index]["id"]
        assert row["audio_sha256"] == hashlib.sha256(mocked_comparison.audio[index]).hexdigest()
        assert row["tinyasr"]["duration_s"] == 2 and row["tinyasr"]["cost_usd"] == 0
        base = row["baseline"]
        assert (base["provider"], base["model"], base["model_served"]) == (
            "fake-provider", "requested-model", "served-model")
        assert (base["cost_usd"], base["request_id"], base["latency_ms"]) == (
            0.004, f"req-{index}", 123)
        assert (base["input_tokens"], base["output_tokens"], base["audio_tokens"]) == (
            (21, 13, 9) if index % 2 == 0 else (None, None, None))
        assert base["wer"] == 0
        assert base["rtf"] == round(base["wall_ms"] / 2000, 4)
    assert "synthetic-test-key-not-a-credential" not in str(rows)


@pytest.mark.parametrize("error", [
    TimeoutError("unknown outcome"),
    urllib.error.HTTPError(benchmark._BROKER, 503, "unavailable", {}, None),
])
def test_paid_comparison_stops_without_retry(mocked_comparison, capsys, error):
    mocked_comparison.error = error
    with pytest.raises(type(error)):
        benchmark.main()
    assert len(mocked_comparison.local_calls) == len(mocked_comparison.provider_calls) == 3
    assert len(capsys.readouterr().out.splitlines()) == 2


@pytest.mark.parametrize("status", [302, 307])
def test_baseline_redirect_never_forwards_key(monkeypatch, status):
    from email.message import Message
    from urllib.response import addinfourl

    calls = []

    class RedirectingTransport(urllib.request.HTTPSHandler):
        def https_open(self, request):
            calls.append(request)
            headers = Message()
            headers["Location"] = "https://example.invalid/redirect"
            response = addinfourl(BytesIO(b""), headers, request.full_url, status)
            response.msg = "Temporary Redirect"
            return response

    real_builder = urllib.request.build_opener
    monkeypatch.setattr(benchmark.urllib.request, "build_opener",
                        lambda handler: real_builder(handler, RedirectingTransport()))
    with pytest.raises(urllib.error.HTTPError) as exc:
        benchmark._baseline(b"OggS-test", "synthetic-test-key-not-a-credential")
    assert exc.value.code == status
    assert len(calls) == 1 and calls[0].full_url == benchmark._BROKER
    assert calls[0].get_header("X-project-key") == "synthetic-test-key-not-a-credential"
