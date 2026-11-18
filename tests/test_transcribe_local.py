"""Local Whisper server first, OpenAI as the fallback (core/transcribe.py)."""

from types import SimpleNamespace

import pytest

from core import config, transcribe


class _Client:
    def __init__(self, text=None, error=None):
        self.calls = []
        self._text, self._error = text, error
        self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self._error:
            raise self._error
        return SimpleNamespace(text=self._text)


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(transcribe, "_local_retry_at", 0.0)
    monkeypatch.setattr(config, "STT_BASE_URL", "http://whisper.local:8000/v1")
    monkeypatch.setattr(config, "OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(config, "STT_STREAMING", True)

    def install(local, cloud):
        monkeypatch.setattr(transcribe, "_get_local_client", lambda: local)
        monkeypatch.setattr(transcribe, "_get_client", lambda: cloud)
    return install


def test_local_server_is_used_first(setup):
    local, cloud = _Client("Turn on the fireplace lamp."), _Client("cloud")
    setup(local, cloud)
    assert transcribe.transcribe(b"RIFF") == "Turn on the fireplace lamp."
    assert len(local.calls) == 1 and not cloud.calls
    assert local.calls[0]["model"] == config.STT_LOCAL_MODEL
    assert local.calls[0]["language"] == "en"


def test_falls_back_to_openai_and_rests_the_local_server(setup):
    local, cloud = _Client(error=ConnectionError("down")), _Client("Pause the music.")
    setup(local, cloud)
    assert transcribe.transcribe(b"RIFF") == "Pause the music."
    assert transcribe.transcribe(b"RIFF") == "Pause the music."
    assert len(local.calls) == 1  # skipped during the cooldown
    assert len(cloud.calls) == 2


def test_without_an_openai_key_the_local_error_is_raised(setup, monkeypatch):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "")
    setup(_Client(error=ConnectionError("down")), _Client("unused"))
    with pytest.raises(ConnectionError):
        transcribe.transcribe(b"RIFF")


def test_local_hallucinations_are_still_suppressed(setup):
    setup(_Client("Thanks for watching! www.example.com"), _Client("unused"))
    assert transcribe.transcribe(b"RIFF") == ""


def test_streaming_is_off_when_a_local_server_is_set(setup, monkeypatch):
    assert transcribe.streaming_available() is False
    monkeypatch.setattr(config, "STT_BASE_URL", "")
    assert transcribe.streaming_available() is True
