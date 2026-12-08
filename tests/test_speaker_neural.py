"""Unit & integration tests for Phase 1 neural speaker identification.

Covers:
  - Zero scikit-learn imports inside `core/speaker_id.py`
  - Dedicated Silero VAD speech slicer isolation from live `vad.load()`
  - 80-mel Kaldi filterbank extraction + utterance-level CMN
  - Pickle-free atomic `.npz` gallery persistence, content-fingerprinted model
    binding, corrupt-file log throttling, and `resnet34` <-> `campplus` / `onnx` switch
  - B1: Purge prunes deleted speaker from RAM and `.npz` even when embedding is
    unavailable (offline / missing weights), and `register_voice` reports failure
    (without `"complete"`) when training fails
  - B2: `SPEAKER_MODEL_PATH` only honoured for `onnx`, same-stem ONNX file swap
    caught by content fingerprint, and runtime dimension mismatch abstains with
    `model_mismatch` + background rebuild instead of falsely rejecting
  - B3: Long utterances (30 s / multi-minute uploads) are capped to <=3 windows
    of <=3.5 s each inside `_embed_pcm` so Pi 5 ORT RAM stays bounded
  - B4: `_download_model_atomically` leaks zero file descriptors on urlopen errors,
    enforces backoff after failure, `_train_speaker_model_locked` resolves the
    session once (not per window), and `identify_speaker_result` never blocks on
    synchronous downloads
  - Duration-gated 3-state verdicts (<0.5 s abstain, 0.5-1.5 s confirm-only, >=1.5 s reject)
  - Tightened speaker-agreement-gated wake-phrase assist (`agree >= 0.40`, low-scoring
    short guest blocked, merged winner must match command best, wake-only does not
    refresh continuity, decisive reject never overridden)
  - Real `wake_word.wait_for_wake_word` wiring: idle wake stages ~1.04 s single-consume
    wake tail; barge-in clears staged audio and stages nothing; TTL expiry drops stale tail
  - Non-blocking background migration from legacy v3 `speaker_model.pkl`
  - End-to-end real ONNX ResNet34-LM embedding check when weights are present
"""

from __future__ import annotations

import ast
import io
import os
import pathlib
import threading
import time
import urllib.error
import wave

import numpy as np
import pytest


def _speech_fixture_wav() -> bytes:
    path = pathlib.Path(__file__).parent / "fixtures" / "speech_22k.wav"
    return path.read_bytes()


def _make_pcm_wav(samples_f32: np.ndarray, sr: int = 16000) -> bytes:
    pcm = (np.clip(samples_f32, -1.0, 1.0) * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def test_no_sklearn_imported_and_neural_metadata():
    sid = pytest.importorskip("core.speaker_id")
    assert sid.BACKEND_NAME == "neural_onnx"
    assert sid.FEATURE_VERSION == 4
    # Verify core/speaker_id.py itself has zero sklearn imports (openwakeword may
    # import sklearn elsewhere in the same pytest process).
    tree = ast.parse(pathlib.Path(sid.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(not a.name.startswith("sklearn") for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("sklearn")


def test_vad_extract_speech_pcm_isolated_from_live_record_singleton():
    from core import vad

    live = vad.load()
    if live is None:
        pytest.skip("Silero VAD ONNX not loadable here")

    live.reset()
    live.feed(np.ones(200, dtype=np.int16) * 500)
    state_before = live._state.copy()
    pending_before = live._pending.copy()

    with wave.open(io.BytesIO(_speech_fixture_wav()), "rb") as wf:
        sr = wf.getframerate()
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
    n = int(len(pcm) * 16000 / sr)
    speech_16k = np.interp(np.linspace(0, len(pcm) - 1, n), np.arange(len(pcm)), pcm).astype(np.int16)

    voiced, secs = vad.extract_speech_pcm(speech_16k, threshold=0.45, pad_chunks=2)
    assert secs > 0.8
    assert voiced.dtype == np.float32
    assert voiced.size >= int(secs * 16000)

    silent_pcm, silent_secs = vad.extract_speech_pcm(np.zeros(16000, dtype=np.int16))
    assert silent_secs == 0.0 and silent_pcm.size == 0

    assert vad.load_slicer() is not live
    assert np.array_equal(live._state, state_before)
    assert np.array_equal(live._pending, pending_before)


def test_kaldi_fbank_80_mel_and_cmn():
    pytest.importorskip("kaldi_native_fbank")
    sid = pytest.importorskip("core.speaker_id")

    t = np.linspace(0.0, 1.5, 24000, endpoint=False, dtype=np.float32)
    sig = 0.25 * np.sin(2.0 * np.pi * 240.0 * t) + 0.1 * np.sin(2.0 * np.pi * 720.0 * t)

    feats_raw = sid._extract_fbank(sig, normalize_samples=False)
    feats_norm = sid._extract_fbank(sig, normalize_samples=True)
    assert feats_raw.ndim == 2 and feats_raw.shape[1] == 80
    assert feats_raw.shape == feats_norm.shape
    assert feats_raw.shape[0] >= 145
    assert np.all(np.isfinite(feats_raw))
    assert float(np.max(np.abs(feats_raw.mean(axis=0)))) < 1e-4


def test_atomic_npz_pickle_free_model_switch_fingerprint_and_corrupt_throttle(tmp_path, monkeypatch, capsys):
    sid = pytest.importorskip("core.speaker_id")
    from core import config

    voices = tmp_path / "voices"
    voices.mkdir()
    model_path = voices / "speaker_embeddings.npz"
    custom_onnx = tmp_path / "custom_spk.onnx"
    custom_onnx.write_bytes(b"weights-version-A" * 200)

    monkeypatch.setattr(sid, "VOICES_DIR", voices)
    monkeypatch.setattr(sid, "MODEL_PATH", model_path)
    monkeypatch.setattr(sid, "_speaker_models", {})
    monkeypatch.setattr(sid, "_loaded_model_name", None)
    monkeypatch.setattr(sid, "_loaded_model_sig", None)
    monkeypatch.setattr(sid, "_retrain_attempted_for", None)
    monkeypatch.setattr(sid, "_failed_model_sig", None)
    monkeypatch.setattr(config, "SPEAKER_MODEL", "onnx")
    monkeypatch.setattr(config, "SPEAKER_MODEL_PATH", str(custom_onnx))

    sig_a = sid._file_content_sig(custom_onnx)
    v1 = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    v2 = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
    sid._atomic_save_model("onnx:custom_spk", {"Sean": [v1, v1], "Alex": [v2]}, model_sig=sig_a)

    with np.load(model_path, allow_pickle=False) as archive:
        assert "__meta__" in archive

    assert sid.load_model(allow_background_retrain=False) is True
    assert sorted(sid._speaker_models.keys()) == ["Alex", "Sean"]

    # B2: replacing the custom ONNX file with different contents under the SAME stem invalidates gallery
    custom_onnx.write_bytes(b"weights-version-B-different-arch" * 200)
    assert sid._file_content_sig(custom_onnx) != sig_a
    assert sid.load_model(allow_background_retrain=False) is False
    assert sid._speaker_models == {}

    # B2: SPEAKER_MODEL_PATH is ignored when SPEAKER_MODEL is a built-in name ("resnet34")
    monkeypatch.setattr(config, "SPEAKER_MODEL", "resnet34")
    monkeypatch.setattr(sid, "REPO_DIR", tmp_path / "empty_repo")
    monkeypatch.setattr(config, "USER_DATA_DIR", tmp_path / "empty_data")
    assert sid._resolve_model_path("resnet34", allow_download=False) is None

    # Corrupt file logs only once until modified
    model_path.write_bytes(b"not-a-valid-npz")
    capsys.readouterr()
    assert sid.load_model(allow_background_retrain=False) is False
    assert "Failed to load speaker model" in capsys.readouterr().out
    assert sid.load_model(allow_background_retrain=False) is False
    assert capsys.readouterr().out == ""


def test_b1_purge_prunes_deleted_voice_even_when_model_unavailable_and_register_reports_failure(tmp_path, monkeypatch):
    """B1: brain._execute_purge_identity while offline removes Alex from RAM & .npz;
    failed register_voice rolls back its directory swap and never says 'complete'."""
    pytest.importorskip("cv2")
    sid = pytest.importorskip("core.speaker_id")
    from core import brain, config, db, face_rec

    faces = tmp_path / "faces"
    faces.mkdir()
    voices = tmp_path / "voices"
    (voices / "Sean").mkdir(parents=True)
    (voices / "Alex").mkdir(parents=True)
    (voices / "Sean" / "s0.wav").write_bytes(_make_pcm_wav(np.ones(32000, dtype=np.float32) * 0.2))
    (voices / "Alex" / "a0.wav").write_bytes(_make_pcm_wav(np.ones(32000, dtype=np.float32) * 0.2))
    model_path = voices / "speaker_embeddings.npz"

    v_sean = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    v_alex = np.array([0.0, 1.0, 0.0], dtype=np.float32)

    monkeypatch.setattr(face_rec, "FACES_DIR", faces)
    monkeypatch.setattr(face_rec, "MODEL_PATH", faces / "face_model.pkl")
    monkeypatch.setattr(face_rec, "_embeddings_db", {})
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(db, "_local", threading.local())
    db.init_db()

    monkeypatch.setattr(sid, "VOICES_DIR", voices)
    monkeypatch.setattr(sid, "MODEL_PATH", model_path)
    monkeypatch.setattr(sid, "_LAST_SPEAKER_PATH", tmp_path / "last_speaker.json")
    monkeypatch.setattr(sid, "_last_confident", None)
    monkeypatch.setattr(sid, "_last_confident_loaded", True)
    monkeypatch.setattr(sid, "_speaker_models", {"Sean": [v_sean], "Alex": [v_alex]})
    monkeypatch.setattr(sid, "_loaded_model_name", "resnet34")
    monkeypatch.setattr(sid, "_loaded_model_sig", "sig1")
    monkeypatch.setattr(config, "SPEAKER_MODEL", "resnet34")
    sid._atomic_save_model("resnet34", {"Sean": [v_sean], "Alex": [v_alex]}, model_sig="sig1")

    # Simulate model unavailable / offline during end-to-end brain._execute_purge_identity
    monkeypatch.setattr(sid, "_get_session", lambda *_a, **_kw: None)
    sid._remember_confident("Alex")

    purge_msg = brain._execute_purge_identity("Alex")
    assert "vox (voice) profile" in purge_msg.lower()
    assert not (voices / "Alex").exists()
    assert "Alex" not in sid._speaker_models
    assert "Sean" in sid._speaker_models
    assert sid._last_confident is None
    assert sid.has_profile("Alex") is False

    # Reload from disk to prove Alex is gone from the persisted .npz as well
    _meta, disk_profiles = sid._read_gallery_archive(model_path)
    assert "Alex" not in disk_profiles and "Sean" in disk_profiles

    # Verify register_voice rolls back its swapped directory and does NOT report "complete"
    from core import audio, sfx, tts
    monkeypatch.setattr(tts, "synthesize", lambda _q: b"wav")
    monkeypatch.setattr(audio, "play_wav_bytes", lambda *_a, **_kw: None)
    monkeypatch.setattr(sfx, "play_blocking", lambda *_a, **_kw: None)
    monkeypatch.setattr(sid.time, "sleep", lambda _s: None)
    monkeypatch.setattr(audio, "record", lambda *_a, **_kw: (b"\x01\x02" * 16000, 16000))
    monkeypatch.setattr(audio, "pcm_to_wav_bytes", lambda *_a, **_kw: b"fakewav")
    monkeypatch.setattr(sid, "_extract_voiced_pcm", lambda _w: (np.ones(24000, dtype=np.float32), 1.5))

    reg_msg = sid.register_voice("Jamie")
    assert "failed" in reg_msg.lower()
    assert "complete" not in reg_msg.lower()
    assert not (voices / "Jamie").exists()
    assert sid.has_profile("Jamie") is False

    # Re-enrolling existing Sean while offline preserves Sean's original WAV directory
    sean_orig = (voices / "Sean" / "s0.wav").read_bytes()
    reg_sean = sid.register_voice("Sean")
    assert "failed" in reg_sean.lower() and "preserved" in reg_sean.lower()
    assert (voices / "Sean" / "s0.wav").read_bytes() == sean_orig


def test_b2_dimension_mismatch_abstains_and_triggers_rebuild_instead_of_rejecting(tmp_path, monkeypatch):
    """B2: mismatched embedding dimensions abstain with model_mismatch and never evict continuity."""
    sid = pytest.importorskip("core.speaker_id")
    from core import config

    voices = tmp_path / "voices"
    (voices / "Sean").mkdir(parents=True)
    (voices / "Sean" / "s0.wav").write_bytes(b"RIFF" + b"\x00" * 60)

    monkeypatch.setattr(sid, "VOICES_DIR", voices)
    monkeypatch.setattr(sid, "_LAST_SPEAKER_PATH", tmp_path / "last_speaker.json")
    monkeypatch.setattr(sid, "_last_confident", None)
    monkeypatch.setattr(sid, "_last_confident_loaded", True)
    monkeypatch.setattr(sid, "_loaded_model_name", None)
    monkeypatch.setattr(sid, "_retrain_attempted_for", None)
    monkeypatch.setattr(config, "SPEAKER_COSINE_THRESHOLD", 0.45)

    # Gallery holds 512-D templates while embedder emits 256-D vectors
    monkeypatch.setattr(sid, "_speaker_models", {"Sean": [np.ones(512, dtype=np.float32) / np.sqrt(512)]})
    sid._remember_confident("Sean")
    monkeypatch.setattr(sid, "_extract_voiced_pcm", lambda _w: (np.ones(32000, dtype=np.float32), 2.0))
    monkeypatch.setattr(sid, "_embed_pcm", lambda _pcm, **_kw: np.ones(256, dtype=np.float32) / np.sqrt(256))

    triggered: list[str] = []
    monkeypatch.setattr(sid, "_trigger_background_retrain", triggered.append)

    res = sid.identify_speaker_result(b"fake", update_continuity=True)
    assert res.status == "abstain"
    assert res.reason == "model_mismatch"
    assert res.carried is True and res.name == "Sean"
    assert sid._last_confident is not None and sid._last_confident[0] == "Sean"
    assert len(triggered) == 1


def test_b3_embed_pcm_caps_long_audio_into_bounded_windows(monkeypatch):
    """B3: 30 s and 5-minute inputs are split into <=3 windows of <=3.5 s each."""
    sid = pytest.importorskip("core.speaker_id")

    seen_lengths: list[int] = []

    def _fake_single(win, _info):
        seen_lengths.append(int(win.size))
        v = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        return v

    monkeypatch.setattr(sid, "_embed_single_window", _fake_single)
    fake_info = (object(), "feats", "embs", False, "resnet34", "sig")

    # 30 seconds of 16 kHz audio
    emb30 = sid._embed_pcm(np.ones(16000 * 30, dtype=np.float32), session_info=fake_info)
    assert emb30 is not None
    assert len(seen_lengths) == sid._MAX_EMBED_WINDOWS
    assert max(seen_lengths) == int(round(sid._TEMPLATE_WINDOW_SECS * sid.FEATURE_RATE))

    # 5-minute upload (4.8M samples) still capped to _MAX_EMBED_WINDOWS x 3.5 s
    seen_lengths.clear()
    emb300 = sid._embed_pcm(np.ones(16000 * 300, dtype=np.float32), session_info=fake_info)
    assert emb300 is not None
    assert len(seen_lengths) == sid._MAX_EMBED_WINDOWS
    assert max(seen_lengths) == int(round(sid._TEMPLATE_WINDOW_SECS * sid.FEATURE_RATE))


def test_b4_download_no_fd_leak_backoff_single_train_resolve_and_nonblocking_identify(tmp_path, monkeypatch):
    """B4: urlopen errors leak 0 fds, failed downloads back off, and identify never blocks on network."""
    sid = pytest.importorskip("core.speaker_id")
    from core import config

    monkeypatch.setattr(sid, "REPO_DIR", tmp_path / "repo")
    monkeypatch.setattr(config, "USER_DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "SPEAKER_MODEL", "resnet34")
    monkeypatch.setattr(sid, "_download_failed_at", {})
    monkeypatch.setattr(sid, "_download_in_progress", set())
    monkeypatch.setattr(sid, "_ort_session", None)
    monkeypatch.setattr(sid, "_ort_model_name", None)
    monkeypatch.setattr(sid, "_ort_model_sig", None)

    opened_fds: list[int] = []
    real_mkstemp = sid.tempfile.mkstemp

    def _tracking_mkstemp(*a, **kw):
        fd, name = real_mkstemp(*a, **kw)
        opened_fds.append(fd)
        return fd, name

    url_calls = [0]

    def _failing_urlopen(*_a, **_kw):
        url_calls[0] += 1
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(sid.tempfile, "mkstemp", _tracking_mkstemp)
    monkeypatch.setattr(sid.urllib.request, "urlopen", _failing_urlopen)

    dest = tmp_path / "data" / "models" / "wespeaker_en_voxceleb_resnet34_LM.onnx"
    assert sid._resolve_model_path("resnet34", allow_download=True) is None
    assert url_calls[0] == 1
    assert not dest.exists()
    # Temp file cleaned up and fd closed (fstat raises OSError on a closed fd)
    assert len(opened_fds) == 1
    with pytest.raises(OSError):
        os.fstat(opened_fds[0])

    # Second immediate call hits backoff — does NOT call urlopen again
    assert sid._resolve_model_path("resnet34", allow_download=True) is None
    assert url_calls[0] == 1

    # identify_speaker_result uses allow_download=False and triggers background fetch instead of blocking
    bg_fetches: list[str] = []
    monkeypatch.setattr(sid, "_trigger_background_model_fetch", bg_fetches.append)
    monkeypatch.setattr(sid, "_LAST_SPEAKER_PATH", tmp_path / "last_speaker.json")
    monkeypatch.setattr(sid, "_last_confident", None)
    monkeypatch.setattr(sid, "_last_confident_loaded", True)
    monkeypatch.setattr(sid, "_loaded_model_name", None)
    monkeypatch.setattr(sid, "_speaker_models", {"Sean": [np.ones(4, dtype=np.float32)]})
    monkeypatch.setattr(sid, "_extract_voiced_pcm", lambda _w: (np.ones(24000, dtype=np.float32), 1.5))

    res = sid.identify_speaker_result(b"fake", update_continuity=False)
    assert res.status == "abstain" and res.reason == "model_unavailable"
    assert bg_fetches == ["resnet34"]
    assert url_calls[0] == 1  # never retried synchronously on the turn thread


def test_b4_recovery_after_failed_boot_download_and_main_thread_only_watchdog(tmp_path, monkeypatch):
    """Opus R2 Blocking #1 + Polish #1/#2: after a failed boot download with no gallery yet,
    clearing backoff lets the next identify trigger background fetch + gallery rebuild,
    background threads never beat the main-thread watchdog, and truncated downloads are rejected."""
    sid = pytest.importorskip("core.speaker_id")
    from core import config

    voices = tmp_path / "voices"
    (voices / "Sean").mkdir(parents=True)
    (voices / "Sean" / "s0.wav").write_bytes(_make_pcm_wav(np.ones(32000, dtype=np.float32) * 0.2))
    model_path = voices / "speaker_embeddings.npz"

    monkeypatch.setattr(sid, "VOICES_DIR", voices)
    monkeypatch.setattr(sid, "MODEL_PATH", model_path)
    monkeypatch.setattr(sid, "REPO_DIR", tmp_path / "repo")
    monkeypatch.setattr(config, "USER_DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "SPEAKER_MODEL", "resnet34")
    monkeypatch.setattr(sid, "_speaker_models", {})
    monkeypatch.setattr(sid, "_loaded_model_name", None)
    monkeypatch.setattr(sid, "_loaded_model_sig", None)
    monkeypatch.setattr(sid, "_retrain_attempted_for", None)
    monkeypatch.setattr(sid, "_retrain_in_progress", False)
    monkeypatch.setattr(sid, "_failed_model_sig", None)
    monkeypatch.setattr(sid, "_download_failed_at", {})
    monkeypatch.setattr(sid, "_download_in_progress", set())
    monkeypatch.setattr(sid, "_ort_session", None)
    monkeypatch.setattr(sid, "_ort_model_name", None)
    monkeypatch.setattr(sid, "_ort_model_sig", None)

    beat_threads: list[str] = []
    monkeypatch.setattr(sid.watchdog, "beat", lambda: beat_threads.append(threading.current_thread().name))

    # 1. Boot download fails (offline) -> backoff recorded, no gallery built
    monkeypatch.setattr(sid.urllib.request, "urlopen", lambda *_a, **_kw: (_ for _ in ()).throw(urllib.error.URLError("dns")))
    assert sid.load_model(allow_background_retrain=True) is False
    deadline = time.time() + 5.0
    while sid._retrain_in_progress and time.time() < deadline:
        time.sleep(0.02)
    assert "resnet34" in sid._download_failed_at
    assert sid._speaker_models == {}
    assert beat_threads == []  # background speaker-retrain NEVER beat main-thread watchdog

    # 2. Simulate network recovery (backoff elapsed) -> next identify triggers background fetch!
    sid._download_failed_at.clear()
    fetched_models: list[str] = []
    dest = tmp_path / "data" / "models" / "wespeaker_en_voxceleb_resnet34_LM.onnx"

    def _fake_download(_url, dst, **_kw):
        fetched_models.append(dst.name)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"fake-onnx-weights" * 100)
        return dst

    monkeypatch.setattr(sid, "_download_model_atomically", _fake_download)
    monkeypatch.setattr(sid, "_extract_voiced_pcm", lambda _w, **_kw: (np.ones(32000, dtype=np.float32), 2.0))
    monkeypatch.setattr(sid, "_get_session", lambda name="resnet34", **_kw: (
        (object(), "feats", "embs", False, name, sid._file_content_sig(dest)) if dest.exists() else None
    ))
    monkeypatch.setattr(sid, "_embed_pcm", lambda _pcm, **_kw: np.array([1.0, 0.0, 0.0], dtype=np.float32))

    res = sid.identify_speaker_result(b"fake", update_continuity=False)
    assert res.status == "abstain" and res.reason == "no_models"

    deadline = time.time() + 5.0
    while (not model_path.exists() or sid._retrain_in_progress or not sid._speaker_models) and time.time() < deadline:
        time.sleep(0.02)

    assert fetched_models == ["wespeaker_en_voxceleb_resnet34_LM.onnx"]
    assert dest.exists() and model_path.exists()
    assert "Sean" in sid._speaker_models
    assert beat_threads == []  # neither speaker-model-fetch nor speaker-retrain beat watchdog

    # 3. Truncated download (>1 MB but shorter than Content-Length or wrong SHA-256) is rejected
    class _TruncatedResp:
        headers = {"Content-Length": "2000000"}
        def __init__(self):
            self._sent = False
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self, _n):
            if self._sent:
                return b""
            self._sent = True
            return b"x" * 1_100_000

    monkeypatch.setattr(sid.urllib.request, "urlopen", lambda *_a, **_kw: _TruncatedResp())
    bad_dest = tmp_path / "data" / "models" / "truncated.onnx"
    # Call real _download_model_atomically directly
    monkeypatch.undo()
    monkeypatch.setattr(sid.urllib.request, "urlopen", lambda *_a, **_kw: _TruncatedResp())
    assert sid._download_model_atomically("https://example.invalid/m.onnx", bad_dest) is None
    assert not bad_dest.exists()


def test_same_dim_runtime_weights_swap_abstains_with_model_mismatch(tmp_path, monkeypatch):
    """Opus R2 Polish #4: swapping weights file under a running service with same dim triggers model_mismatch."""
    sid = pytest.importorskip("core.speaker_id")
    from core import config

    custom_onnx = tmp_path / "custom.onnx"
    custom_onnx.write_bytes(b"model-v1" * 100)
    monkeypatch.setattr(config, "SPEAKER_MODEL", "onnx")
    monkeypatch.setattr(config, "SPEAKER_MODEL_PATH", str(custom_onnx))
    monkeypatch.setattr(sid, "_LAST_SPEAKER_PATH", tmp_path / "last_speaker.json")
    monkeypatch.setattr(sid, "_last_confident", None)
    monkeypatch.setattr(sid, "_last_confident_loaded", True)
    monkeypatch.setattr(sid, "_speaker_models", {"Sean": [np.array([1.0, 0.0, 0.0], dtype=np.float32)]})
    monkeypatch.setattr(sid, "_loaded_model_name", "onnx:custom")
    monkeypatch.setattr(sid, "_loaded_model_sig", sid._file_content_sig(custom_onnx))
    monkeypatch.setattr(sid, "_content_sig_cache", {})

    # Replace file contents on disk (same path, different content/size)
    custom_onnx.write_bytes(b"model-v2-different-weights" * 100)
    res = sid.identify_speaker_result(b"fake", update_continuity=False)
    assert res.status == "abstain" and res.reason == "model_mismatch"


def test_multi_template_top2_margin_and_duration_bands(tmp_path, monkeypatch):
    sid = pytest.importorskip("core.speaker_id")
    from core import config

    monkeypatch.setattr(sid, "_LAST_SPEAKER_PATH", tmp_path / "last_speaker.json")
    monkeypatch.setattr(sid, "_last_confident", None)
    monkeypatch.setattr(sid, "_last_confident_loaded", True)
    monkeypatch.setattr(sid, "_loaded_model_name", None)
    monkeypatch.setattr(config, "SPEAKER_COSINE_THRESHOLD", 0.45)
    monkeypatch.setattr(config, "SPEAKER_AMBIGUITY_BAND", 0.10)
    monkeypatch.setattr(config, "SPEAKER_ID_MARGIN", 0.08)

    v_sean = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    v_twin = np.array([0.97, float(np.sqrt(1.0 - 0.97 ** 2)), 0.0], dtype=np.float32)
    v_other = np.array([0.0, 1.0, 0.0], dtype=np.float32)

    assert sid._score_profile([v_other, v_other, v_sean], v_sean) == pytest.approx(0.5, abs=1e-4)
    assert sid._score_profile([np.ones(256, dtype=np.float32)], np.ones(512, dtype=np.float32)) == -1.0

    monkeypatch.setattr(sid, "_speaker_models", {"Sean": [v_sean], "Twin": [v_twin]})
    monkeypatch.setattr(sid, "_extract_voiced_pcm", lambda _w: (np.ones(32000, dtype=np.float32), 2.0))
    monkeypatch.setattr(sid, "_embed_pcm", lambda _pcm, **_kw: v_sean)
    r_margin = sid.identify_speaker_result(b"fake", update_continuity=True)
    assert r_margin.status == "abstain" and r_margin.reason == "low_margin" and r_margin.name is None

    monkeypatch.setattr(sid, "_speaker_models", {"Sean": [v_sean], "Alex": [v_other]})
    sid._remember_confident("Sean")

    # < 0.5 s -> too_short abstain, preserves continuity
    monkeypatch.setattr(sid, "_extract_voiced_pcm", lambda _w: (np.ones(6400, dtype=np.float32), 0.4))
    r_short = sid.identify_speaker_result(b"fake", update_continuity=True)
    assert r_short.status == "abstain" and r_short.reason == "too_short" and r_short.carried is True and r_short.name == "Sean"

    # 0.5-1.5 s confirm-only band: low score abstains and does NOT evict continuity
    monkeypatch.setattr(sid, "_extract_voiced_pcm", lambda _w: (np.ones(16000, dtype=np.float32), 1.0))
    monkeypatch.setattr(sid, "_embed_pcm", lambda _pcm, **_kw: np.array([0.0, 0.0, 1.0], dtype=np.float32))
    r_mid_low = sid.identify_speaker_result(b"fake", update_continuity=True)
    assert r_mid_low.status == "abstain" and r_mid_low.reason == "short_low_score" and r_mid_low.carried is True
    assert sid._last_confident[0] == "Sean"

    # >= 1.5 s: low score decisively rejects and evicts continuity
    monkeypatch.setattr(sid, "_extract_voiced_pcm", lambda _w: (np.ones(28000, dtype=np.float32), 1.75))
    r_long_low = sid.identify_speaker_result(b"fake", update_continuity=True)
    assert r_long_low.status == "reject" and r_long_low.name is None and r_long_low.reason == "neural_reject"
    assert sid._last_confident is None


def test_wake_phrase_assist_tight_agreement_mismatch_and_continuity(tmp_path, monkeypatch):
    sid = pytest.importorskip("core.speaker_id")
    from core import config

    monkeypatch.setattr(sid, "_LAST_SPEAKER_PATH", tmp_path / "last_speaker.json")
    monkeypatch.setattr(sid, "_last_confident", None)
    monkeypatch.setattr(sid, "_last_confident_loaded", True)
    monkeypatch.setattr(sid, "_loaded_model_name", None)
    monkeypatch.setattr(config, "SPEAKER_COSINE_THRESHOLD", 0.45)
    monkeypatch.setattr(config, "SPEAKER_AMBIGUITY_BAND", 0.10)
    monkeypatch.setattr(config, "SPEAKER_ID_MARGIN", 0.06)

    v_sean = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    v_border_sean = np.array([0.42, float(np.sqrt(1.0 - 0.42 ** 2)), 0.0], dtype=np.float32)
    v_weak_guest = np.array([0.32, float(np.sqrt(1.0 - 0.32 ** 2)), 0.0], dtype=np.float32)
    v_impostor = np.array([0.0, 0.0, 1.0], dtype=np.float32)
    monkeypatch.setattr(sid, "_speaker_models", {"Sean": [v_sean]})

    pcm_map = {
        b"cmd_short_sean": (np.full(7200, 0.11, dtype=np.float32), 0.45),
        b"cmd_short_guest_032": (np.full(14400, 0.18, dtype=np.float32), 0.90),
        b"cmd_short_impostor": (np.full(7200, 0.22, dtype=np.float32), 0.45),
        b"cmd_long_impostor": (np.full(32000, 0.33, dtype=np.float32), 2.00),
        b"cmd_tiny": (np.full(3200, 0.44, dtype=np.float32), 0.20),
        b"wake_sean": (np.full(12800, 0.55, dtype=np.float32), 0.80),
        b"wake_weak": (np.full(12800, 0.66, dtype=np.float32), 0.80),
    }

    def _fake_extract(src):
        return pcm_map[src]

    def _fake_embed(pcm, **_kw):
        first = round(float(pcm[0]), 2)
        last = round(float(pcm[-1]), 2)
        if first == 0.55 and last == 0.11:
            return v_sean
        if first == 0.55 and last in (0.18, 0.22):
            raise AssertionError("Must not fuse low-scoring or mismatched guest commands")
        if first == 0.11:
            return v_border_sean
        if first == 0.18:
            return v_weak_guest
        if first in (0.22, 0.33):
            return v_impostor
        if first == 0.55:
            return v_sean
        if first == 0.66:
            return np.array([0.47, float(np.sqrt(1.0 - 0.47 ** 2)), 0.0], dtype=np.float32)
        return v_impostor

    monkeypatch.setattr(sid, "_extract_voiced_pcm", _fake_extract)
    monkeypatch.setattr(sid, "_embed_pcm", _fake_embed)

    # 1. Same speaker short command + wake tail -> agrees (0.42 >= 0.40) -> fuses & accepts
    r1 = sid.identify_speaker_result(b"cmd_short_sean", update_continuity=False, wake_wav=b"wake_sean")
    assert r1.status == "accept" and r1.name == "Sean" and r1.reason == "neural_accept_wake_fused"

    # 2. Short guest command scoring 0.32 (< thr - band = 0.35) NEVER merges with owner's wake tail
    r_guest = sid.identify_speaker_result(b"cmd_short_guest_032", update_continuity=False, wake_wav=b"wake_sean")
    assert r_guest.status == "abstain" and r_guest.name is None

    # 3. Different speaker handoff (Sean wakes, impostor speaks 0.45s cmd) -> mismatch -> abstains
    r2 = sid.identify_speaker_result(b"cmd_short_impostor", update_continuity=False, wake_wav=b"wake_sean")
    assert r2.status == "abstain" and r2.name is None

    # 4. Decisive >=1.5s impostor command + Sean wake tail -> reject (wake never overrides reject!)
    r3 = sid.identify_speaker_result(b"cmd_long_impostor", update_continuity=False, wake_wav=b"wake_sean")
    assert r3.status == "reject" and r3.name is None

    # 5. Ultra-short (<0.35s) command + strong wake tail -> accepts WITHOUT updating continuity
    r4 = sid.identify_speaker_result(b"cmd_tiny", update_continuity=True, wake_wav=b"wake_sean")
    assert r4.status == "accept" and r4.name == "Sean" and r4.reason == "neural_accept_wake_only"
    assert sid._last_confident is None

    # 6. Ultra-short (<0.35s) command + borderline wake tail (0.47 < 0.50) -> abstains
    r5 = sid.identify_speaker_result(b"cmd_tiny", update_continuity=False, wake_wav=b"wake_weak")
    assert r5.status == "abstain" and r5.name is None


def test_wake_word_wait_for_wake_word_stages_idle_only_clears_barge_in_and_ttl(monkeypatch):
    """Exercise the real wait_for_wake_word() scoring loop for idle staging & barge-in clearing."""
    ww = pytest.importorskip("core.wake_word")
    from core import config as cfg

    class _Scripted:
        def __init__(self, scores):
            self.scores = list(scores)
        def reset(self):
            pass
        def predict(self, _audio):
            return {"omega7": self.scores.pop(0) if self.scores else 0.0}

    class _FakeStream:
        def __init__(self, n_chunks, **kw):
            self.cb = kw["callback"]
            self.n = n_chunks
            self.active = True
        def __enter__(self):
            def feed():
                for i in range(self.n):
                    self.cb(np.full((ww.CHUNK, 1), i + 1, dtype=np.int16), ww.CHUNK, None, None)
                    time.sleep(0.01)
            threading.Thread(target=feed, daemon=True).start()
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(cfg, "BARGE_IN_SOURCE", "", raising=False)
    monkeypatch.setattr(cfg, "WAKE_CAPTURE", False, raising=False)
    monkeypatch.setattr(cfg, "AUDIO_DEBUG", False, raising=False)
    monkeypatch.setattr(cfg, "WAKE_WORD_THRESHOLD", 0.65, raising=False)
    monkeypatch.setattr(ww, "_native_rate", lambda _d: 16000)
    monkeypatch.setattr(ww.watchdog, "beat", lambda: None)
    monkeypatch.setattr(ww.time, "sleep", lambda _s: None)
    monkeypatch.setattr(ww, "MIC_STALL_SECS", 0.5)

    ww.clear_last_wake_audio()

    # 1. Idle wake (threshold=None) stages <= _WAKE_ASSIST_CHUNKS and is single-consume
    monkeypatch.setattr(ww, "_get_model", lambda: _Scripted([0.1] * 19 + [0.9]))
    monkeypatch.setattr(ww.sd, "InputStream", lambda **kw: _FakeStream(20, **kw))
    assert ww.wait_for_wake_word(threshold=None) is True

    wav1 = ww.pop_last_wake_audio()
    assert wav1 is not None
    with wave.open(io.BytesIO(wav1), "rb") as wf:
        assert wf.getframerate() == ww.TARGET_RATE
        assert wf.getnframes() == ww._WAKE_ASSIST_CHUNKS * ww.CHUNK
    assert ww.pop_last_wake_audio() is None  # strictly single-consume

    # 2. Barge-in wake (explicit threshold) CLEARS any staged idle audio and stages nothing
    monkeypatch.setattr(ww, "_get_model", lambda: _Scripted([0.9]))
    monkeypatch.setattr(ww.sd, "InputStream", lambda **kw: _FakeStream(1, **kw))
    assert ww.wait_for_wake_word(threshold=None) is True  # stage an idle wake first
    monkeypatch.setattr(ww, "_get_model", lambda: _Scripted([0.5]))
    monkeypatch.setattr(ww.sd, "InputStream", lambda **kw: _FakeStream(1, **kw))
    assert ww.wait_for_wake_word(threshold=0.30) is True  # barge-in fires
    assert ww.pop_last_wake_audio() is None

    # 3. Stale wake audio expires via TTL
    monkeypatch.setattr(ww, "_get_model", lambda: _Scripted([0.9]))
    monkeypatch.setattr(ww.sd, "InputStream", lambda **kw: _FakeStream(1, **kw))
    assert ww.wait_for_wake_word(threshold=None) is True
    with ww._wake_audio_lock:
        _t, data = ww._last_wake_audio
        ww._last_wake_audio = (time.monotonic() - 30.0, data)
    assert ww.pop_last_wake_audio(max_age_secs=15.0) is None


def test_background_migration_from_v3_pickle_and_offline_preservation(tmp_path, monkeypatch):
    sid = pytest.importorskip("core.speaker_id")
    from core import config

    voices = tmp_path / "voices"
    sean_dir = voices / "Sean"
    sean_dir.mkdir(parents=True)
    (sean_dir / "sample_0.wav").write_bytes(_make_pcm_wav(np.ones(32000, dtype=np.float32) * 0.2))
    legacy_pkl = voices / "speaker_model.pkl"
    legacy_pkl.write_bytes(b"legacy-v3-gmm")
    model_path = voices / "speaker_embeddings.npz"

    monkeypatch.setattr(sid, "VOICES_DIR", voices)
    monkeypatch.setattr(sid, "MODEL_PATH", model_path)
    monkeypatch.setattr(sid, "_speaker_models", {})
    monkeypatch.setattr(sid, "_loaded_model_name", None)
    monkeypatch.setattr(sid, "_loaded_model_sig", None)
    monkeypatch.setattr(sid, "_retrain_attempted_for", None)
    monkeypatch.setattr(sid, "_retrain_in_progress", False)
    monkeypatch.setattr(sid, "_failed_model_sig", None)
    monkeypatch.setattr(config, "SPEAKER_MODEL", "resnet34")

    fake_session_info = (object(), "feats", "embs", False, "resnet34", "fake-sig-1")
    resolve_calls = [0]

    def _fake_get_session(*_a, **_kw):
        resolve_calls[0] += 1
        return fake_session_info

    monkeypatch.setattr(sid, "_get_session", _fake_get_session)
    monkeypatch.setattr(sid, "_extract_voiced_pcm", lambda _src: (np.ones(32000, dtype=np.float32) * 0.2, 2.0))
    vec = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    monkeypatch.setattr(sid, "_embed_pcm", lambda _pcm, **_kw: vec)

    # First boot with missing .npz triggers non-blocking background rebuild
    assert sid.load_model(allow_background_retrain=True) is False
    deadline = time.time() + 5.0
    while (sid._retrain_in_progress or not model_path.exists()) and time.time() < deadline:
        time.sleep(0.02)

    assert model_path.exists()
    assert not legacy_pkl.exists()
    assert "Sean" in sid._speaker_models
    assert resolve_calls[0] == 1  # B4: resolved session ONCE for the entire train run

    # If ONNX model becomes unavailable during a retrain, preserve existing gallery instead of wiping
    monkeypatch.setattr(sid, "_get_session", lambda *_a, **_kw: None)
    msg = sid.train_speaker_model()
    assert msg.lower().startswith("training failed:")
    assert model_path.exists()
    assert "Sean" in sid._speaker_models


def test_real_onnx_resnet34_end_to_end_if_available():
    pytest.importorskip("kaldi_native_fbank")
    pytest.importorskip("onnxruntime")
    sid = pytest.importorskip("core.speaker_id")

    path = sid._resolve_model_path("resnet34", allow_download=False)
    if path is None:
        pytest.skip("ResNet34-LM ONNX weights not cached locally")

    pcm, secs = sid._extract_voiced_pcm(_speech_fixture_wav())
    assert secs > 0.8
    emb = sid._embed_pcm(pcm, model_name="resnet34", allow_download=False)
    assert emb is not None
    assert emb.shape == (256,)
    assert float(np.linalg.norm(emb)) == pytest.approx(1.0, abs=1e-4)
    assert float(np.dot(emb, emb)) == pytest.approx(1.0, abs=1e-4)
