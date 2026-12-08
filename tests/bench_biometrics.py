#!/usr/bin/env python3
"""Offline biometric replay benchmark harness for Omega-7 (Phase 0a).

Measures accuracy, score distributions, latency, and peak RSS for both speaker
recognition and face recognition on real on-device data before and after upgrades.

Usage (on omega7):
    python tests/bench_biometrics.py --voice --face
    python tests/bench_biometrics.py --voice --impostors-dir ~/impostors --wake-limit 200
    python tests/bench_biometrics.py --face --faces-dir ~/scratch/faces_backup_20260926
    python tests/bench_biometrics.py --voice --face --save-json /tmp/bench_baseline.json
"""

from __future__ import annotations

import argparse
import io
import json
import math
import pathlib
import random
import statistics
import sys
import time
import wave
from typing import Any

import numpy as np

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
if not (REPO_DIR / "core").exists():
    REPO_DIR = pathlib.Path.cwd()
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))


def _rss_mib() -> tuple[float | None, float | None]:
    """Return (VmRSS_MiB, VmHWM_MiB) on Linux, or (None, None) elsewhere."""
    status = pathlib.Path("/proc/self/status")
    if not status.exists():
        return None, None
    rss = hwm = None
    for line in status.read_text(errors="ignore").splitlines():
        if line.startswith("VmRSS:"):
            rss = int(line.split()[1]) / 1024.0
        elif line.startswith("VmHWM:"):
            hwm = int(line.split()[1]) / 1024.0
    return rss, hwm


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(float(s[idx]), 3)


def _summary(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0}
    return {
        "n": len(values),
        "min": round(float(min(values)), 3),
        "p10": _pct(values, 10),
        "median": round(float(statistics.median(values)), 3),
        "p90": _pct(values, 90),
        "max": round(float(max(values)), 3),
        "mean": round(float(statistics.mean(values)), 3),
    }


def _compute_eer(genuine: list[float], impostor: list[float]) -> dict[str, Any] | None:
    """Compute Equal Error Rate (EER) and threshold from genuine vs impostor score lists."""
    if not genuine or not impostor:
        return None
    g = np.asarray(genuine, dtype=np.float64)
    imp = np.asarray(impostor, dtype=np.float64)
    thresholds = np.unique(np.concatenate([g, imp]))
    best_diff = 2.0
    best_eer = 1.0
    best_thr = float(thresholds[0])
    for thr in thresholds:
        frr = float(np.mean(g < thr))
        far = float(np.mean(imp >= thr))
        diff = abs(far - frr)
        if diff < best_diff:
            best_diff = diff
            best_eer = (far + frr) / 2.0
            best_thr = float(thr)
    return {"eer": round(best_eer, 4), "threshold": round(best_thr, 4)}


def _rule_of_three_upper_bound(errors: int, trials: int) -> float | None:
    """95% upper confidence bound on error rate (exact for 0 errors: 3/N)."""
    if trials <= 0:
        return None
    if errors == 0:
        return round(min(1.0, 3.0 / trials), 4)
    # Wilson upper bound at z = 1.96
    z = 1.96
    phat = errors / trials
    denom = 1.0 + z * z / trials
    center = phat + z * z / (2.0 * trials)
    half = z * math.sqrt((phat * (1.0 - phat) + z * z / (4.0 * trials)) / trials)
    return round(min(1.0, (center + half) / denom), 4)


def _wav_bytes_from_samples(samples: np.ndarray, sr: int) -> bytes:
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sr))
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _slice_wav_segments(wav_path: pathlib.Path, duration_secs: float, max_slices: int = 4) -> list[bytes]:
    """Return up to max_slices non-overlapping WAV segments of duration_secs from active parts of wav_path."""
    import scipy.io.wavfile as wavfile

    sr, data = wavfile.read(str(wav_path))
    if data.ndim > 1:
        data = data[:, 0]
    if data.dtype == np.int16:
        sig = data.astype(np.float32) / 32768.0
    else:
        sig = np.asarray(data, dtype=np.float32)

    seg_len = int(round(duration_secs * sr))
    if seg_len <= 0 or len(sig) < seg_len:
        return []

    # Step across the recording picking windows with meaningful energy
    step = max(seg_len // 2, int(0.5 * sr))
    candidates: list[tuple[float, np.ndarray]] = []
    for start in range(0, len(sig) - seg_len + 1, step):
        seg = sig[start : start + seg_len]
        rms = float(np.sqrt(np.mean(seg * seg)))
        if rms > 0.005:
            candidates.append((rms, seg))

    if not candidates:
        return []

    # Take evenly spaced active windows (not only the loudest single frame)
    if len(candidates) <= max_slices:
        picked = [c[1] for c in candidates]
    else:
        idxs = np.linspace(0, len(candidates) - 1, max_slices, dtype=int)
        picked = [candidates[i][1] for i in idxs]
    return [_wav_bytes_from_samples(seg, sr) for seg in picked]


def _builtin_tts_sfx_files(limit: int = 80) -> list[pathlib.Path]:
    rng = random.Random(42)
    corpus = sorted((REPO_DIR / "voice_training" / "wavs").glob("*.wav"))
    phrases = sorted((REPO_DIR / "models" / "phrase_cache").glob("*/*.wav"))
    effects = sorted((REPO_DIR / "sounds" / "SystemSounds").glob("*.wav")) + sorted(
        (REPO_DIR / "personalities").glob("*/sounds/*.wav")
    )
    # Sample balanced slices across all three pools rather than slicing only the first pool.
    n_effects = min(len(effects), max(10, limit // 5))
    n_phrases = min(len(phrases), max(15, limit // 3))
    n_corpus = min(len(corpus), max(0, limit - n_effects - n_phrases))
    return (
        rng.sample(corpus, n_corpus)
        + rng.sample(phrases, n_phrases)
        + rng.sample(effects, n_effects)
    )


def _score_voice_clip(speaker_id_mod, wav_bytes: bytes) -> dict[str, Any]:
    """Score a single WAV clip without mutating continuity state."""
    t0 = time.perf_counter()
    res = speaker_id_mod.identify_speaker_result(wav_bytes, update_continuity=False)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "status": res.status,
        "name": res.name,
        "score": round(float(res.score), 4) if res.score is not None else None,
        "voiced_secs": round(float(res.voiced_secs), 3),
        "reason": res.reason,
        "latency_ms": elapsed_ms,
    }


def bench_voice(
    voices_dir: pathlib.Path,
    wake_clips_dir: pathlib.Path | None,
    impostors_dir: pathlib.Path | None,
    wake_limit: int = 150,
    include_scores: bool = False,
) -> dict[str, Any]:
    from core import config, speaker_id

    thr = float(getattr(config, "SPEAKER_COSINE_THRESHOLD", 0.45))
    band = float(getattr(config, "SPEAKER_AMBIGUITY_BAND", 0.10))
    margin_min = float(getattr(config, "SPEAKER_ID_MARGIN", 0.06))
    model_name = speaker_id.active_model_name()

    # Build a clean in-memory neural gallery from `voices_dir` without touching
    # production MODEL_PATH so we can compute true leak-free LOO across WAVs AND
    # score wake clips / impostors against the full gallery.
    speaker_dirs = [
        d for d in sorted(voices_dir.iterdir())
        if d.is_dir() and not d.name.startswith(".") and d.name != "debug_faces"
    ] if voices_dir.exists() else []

    per_speaker_wavs: dict[str, list[tuple[pathlib.Path, list[np.ndarray], np.ndarray | None]]] = {}
    for spk_dir in speaker_dirs:
        wav_entries = []
        for w in sorted(spk_dir.glob("*.wav")):
            try:
                if w.stat().st_size <= 44:
                    continue
                vpcm, secs = speaker_id._extract_voiced_pcm(w)
                if secs < speaker_id._MIN_VOICED_SECS:
                    continue
                full_emb = speaker_id._embed_pcm(vpcm, model_name=model_name)
                win_embs = [
                    e for win in speaker_id._segment_voiced_windows(vpcm)
                    if (e := speaker_id._embed_pcm(win, model_name=model_name)) is not None
                ]
                if win_embs:
                    wav_entries.append((w, win_embs, full_emb))
            except Exception:
                continue
        if wav_entries:
            per_speaker_wavs[spk_dir.name] = wav_entries

    full_gallery: dict[str, list[np.ndarray]] = {}
    for name, entries in per_speaker_wavs.items():
        all_embs = [e for _, embs, _ in entries for e in embs]
        if len(all_embs) > speaker_id._MAX_TEMPLATES_PER_SPEAKER:
            idxs = np.linspace(0, len(all_embs) - 1, speaker_id._MAX_TEMPLATES_PER_SPEAKER, dtype=int)
            all_embs = [all_embs[int(i)] for i in idxs]
        full_gallery[name] = all_embs

    # Populate in-memory gallery for wake_clips / impostors scoring without writing disk.
    with speaker_id._model_lock:
        speaker_id._speaker_models = full_gallery
        speaker_id._loaded_model_name = model_name

    report: dict[str, Any] = {
        "backend": getattr(speaker_id, "BACKEND_NAME", "neural_onnx"),
        "model": model_name,
        "feature_version": getattr(speaker_id, "FEATURE_VERSION", None),
        "threshold": round(thr, 4),
        "ambiguity_band": round(band, 4),
        "margin": round(margin_min, 4),
        "enrolled_speakers": sorted(full_gallery.keys()),
        "templates_per_speaker": {k: len(v) for k, v in full_gallery.items()},
    }

    # 1a. True Leave-One-WAV-Out on full enrollment WAVs
    loo_scores: list[float] = []
    for name, entries in per_speaker_wavs.items():
        for i, (_w, _embs, full_emb) in enumerate(entries):
            if full_emb is None:
                continue
            rest = [e for j, (_, embs, _) in enumerate(entries) if j != i for e in embs]
            if not rest:
                continue
            loo_scores.append(speaker_id._score_profile(rest, full_emb))
    report["genuine_loo_full"] = {
        "scores": _summary(loo_scores),
        "below_threshold": sum(1 for s in loo_scores if s < thr),
    }

    # 1b. True Leave-One-WAV-Out on sliced short durations (0.7s..3.0s)
    durations = [0.7, 1.0, 1.5, 2.0, 3.0]
    by_dur: dict[str, Any] = {}
    latencies: list[float] = []

    for dur in durations:
        accepts = rejects = abstains = wrong = 0
        scores: list[float] = []
        for expected, entries in per_speaker_wavs.items():
            for i, (w, _embs, _full_emb) in enumerate(entries):
                rest_expected = [e for j, (_, embs, _) in enumerate(entries) if j != i for e in embs]
                if not rest_expected:
                    continue
                loo_gallery = dict(full_gallery)
                loo_gallery[expected] = rest_expected
                with speaker_id._model_lock:
                    speaker_id._speaker_models = loo_gallery
                for seg_wav in _slice_wav_segments(w, dur, max_slices=3):
                    r = _score_voice_clip(speaker_id, seg_wav)
                    latencies.append(r["latency_ms"])
                    if r["score"] is not None:
                        scores.append(r["score"])
                    if r["status"] == "accept":
                        if r["name"] and r["name"].lower() == expected.lower():
                            accepts += 1
                        else:
                            wrong += 1
                    elif r["status"] == "reject":
                        rejects += 1
                    else:
                        abstains += 1
        total = accepts + rejects + abstains + wrong
        by_dur[f"{dur:.1f}s"] = {
            "trials": total,
            "accept": accepts,
            "abstain": abstains,
            "reject": rejects,
            "wrong_speaker": wrong,
            "accept_rate": round(accepts / total, 4) if total else None,
            "scores": _summary(scores),
        }
    report["genuine_sliced_loo"] = by_dur

    # Restore full gallery for wake_clips / impostors / TTS sanity
    with speaker_id._model_lock:
        speaker_id._speaker_models = full_gallery

    # 2. Real far-field wake_clips/ telemetry
    if wake_clips_dir and wake_clips_dir.exists():
        rng = random.Random(42)
        fired = sorted(wake_clips_dir.glob("*_idle_fired_*.wav"))
        missed = sorted(wake_clips_dir.glob("*_idle_miss_*.wav"))
        wake_out: dict[str, Any] = {"total_fired": len(fired), "total_miss": len(missed)}
        for label, pool in (("idle_fired", fired), ("idle_miss", missed)):
            sample = rng.sample(pool, min(wake_limit, len(pool))) if pool else []
            counts = {"accept": 0, "abstain": 0, "reject": 0}
            scores, vsecs = [], []
            for p in sample:
                try:
                    if p.stat().st_size <= 44:
                        continue
                    r = _score_voice_clip(speaker_id, p.read_bytes())
                except Exception:
                    continue
                latencies.append(r["latency_ms"])
                counts[r["status"]] = counts.get(r["status"], 0) + 1
                if r["score"] is not None:
                    scores.append(r["score"])
                if r["voiced_secs"] is not None:
                    vsecs.append(r["voiced_secs"])
            wake_out[label] = {
                "sampled": len(sample),
                "counts": counts,
                "scores": _summary(scores),
                "voiced_secs": _summary(vsecs),
            }
        report["wake_clips_far_field"] = wake_out

    # 3. External real human impostors (if supplied — need >=300 for <1% FAR 95% CI)
    if impostors_dir and impostors_dir.exists():
        imp_wavs = sorted(impostors_dir.rglob("*.wav"))
        counts = {"accept": 0, "abstain": 0, "reject": 0}
        scores = []
        for p in imp_wavs:
            try:
                if p.stat().st_size <= 44:
                    continue
                r = _score_voice_clip(speaker_id, p.read_bytes())
            except Exception:
                continue
            latencies.append(r["latency_ms"])
            counts[r["status"]] = counts.get(r["status"], 0) + 1
            if r["score"] is not None:
                scores.append(r["score"])
        judged = counts["accept"] + counts["reject"]
        report["human_impostors"] = {
            "files": len(imp_wavs),
            "counts": counts,
            "far_all": round(counts["accept"] / len(imp_wavs), 4) if imp_wavs else None,
            "far_judged": round(counts["accept"] / judged, 4) if judged else None,
            "far_95ci_upper": _rule_of_three_upper_bound(counts["accept"], len(imp_wavs)),
            "statistically_sufficient_for_1pct_far": len(imp_wavs) >= 300,
            "scores": _summary(scores),
            "eer_vs_loo_full": _compute_eer(loo_scores, scores),
        }
        if include_scores:
            report["human_impostors"]["raw_scores"] = [round(s, 4) for s in scores]
            report["genuine_loo_full"]["raw_scores"] = [round(s, 4) for s in loo_scores]

    # 4. Built-in synthetic TTS / SFX non-owner sanity check (explicitly NOT real human impostors)
    synth_pool = _builtin_tts_sfx_files(limit=80)
    if synth_pool:
        counts = {"accept": 0, "abstain": 0, "reject": 0}
        scores = []
        for p in synth_pool:
            try:
                if p.stat().st_size <= 44:
                    continue
                r = _score_voice_clip(speaker_id, p.read_bytes())
            except Exception:
                continue
            counts[r["status"]] = counts.get(r["status"], 0) + 1
            if r["score"] is not None:
                scores.append(r["score"])
        report["builtin_tts_sfx_sanity"] = {
            "note": "Synthetic TTS & SFX only — NOT a substitute for >=300 real human impostor clips.",
            "sampled": len(synth_pool),
            "counts": counts,
            "false_accepts": counts["accept"],
            "scores": _summary(scores),
        }

    report["latency_ms"] = _summary(latencies)
    rss, hwm = _rss_mib()
    report["rss_mib"] = round(rss, 1) if rss is not None else None
    report["hwm_mib"] = round(hwm, 1) if hwm is not None else None
    return report


def _pairwise_cosine(vecs_a: list[np.ndarray], vecs_b: list[np.ndarray], same: bool) -> list[float]:
    def _norm(v):
        v = np.asarray(v, dtype=np.float32).ravel()
        n = float(np.linalg.norm(v))
        return v / n if n > 0 else v

    na = [_norm(v) for v in vecs_a]
    nb = [_norm(v) for v in vecs_b]
    out = []
    for i, va in enumerate(na):
        for j, vb in enumerate(nb):
            if same and j <= i:
                continue
            out.append(float(np.dot(va, vb)))
    return out


def bench_face(faces_dir: pathlib.Path, include_scores: bool = False) -> dict[str, Any]:
    import cv2
    from core import face_rec

    embedder_name = getattr(face_rec, "active_embedder_name", lambda: "sface")()
    report: dict[str, Any] = {
        "faces_dir": str(faces_dir),
        "embedder": embedder_name,
    }
    if not faces_dir.exists():
        report["error"] = "faces_dir does not exist"
        return report

    person_dirs = [d for d in sorted(faces_dir.iterdir()) if d.is_dir() and d.name != "Negative"]
    report["profiles_found"] = {d.name: len(list(d.glob("*.jpg")) + list(d.glob("*.png"))) for d in person_dirs}
    if not person_dirs:
        report["error"] = "no profile directories found"
        return report

    # True legacy Haar cascade for honest before/after comparison
    cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml" if hasattr(cv2, "data") else ""
    haar = cv2.CascadeClassifier(cascade_path) if (cascade_path and hasattr(cv2, "CascadeClassifier")) else None

    def _haar_crop(img):
        if haar is None or haar.empty():
            return None
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        for rot_code in (None, cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE, cv2.ROTATE_180):
            g = gray if rot_code is None else cv2.rotate(gray, rot_code)
            boxes = haar.detectMultiScale(g, scaleFactor=1.1, minNeighbors=5, minSize=(30, 30))
            if len(boxes) > 0:
                x, y, fw, fh = max(boxes, key=lambda r: r[2] * r[3])
                src = img if rot_code is None else cv2.rotate(img, rot_code)
                return cv2.resize(src[y : y + fh, x : x + fw], (112, 112))
        return None

    def _eval_mode(mode: str) -> dict[str, Any]:
        per_person: dict[str, list[np.ndarray]] = {}
        detected = total = 0
        latencies: list[float] = []
        for pdir in person_dirs:
            embs = []
            for img_path in sorted(list(pdir.glob("*.jpg")) + list(pdir.glob("*.jpeg")) + list(pdir.glob("*.png"))):
                img = cv2.imread(str(img_path))
                if img is None:
                    continue
                total += 1
                t0 = time.perf_counter()
                h, w = img.shape[:2]
                crop = None
                if mode == "haar_unaligned":
                    crop = img if (h == 112 and w == 112) else _haar_crop(img)
                    if crop is not None:
                        detected += 1
                elif mode == "yunet_unaligned":
                    faces = face_rec.detect_faces(img, score_threshold=0.5)
                    if faces:
                        x, y, fw, fh = face_rec._bbox_from_row(img, faces[0])
                        crop = cv2.resize(img[y : y + fh, x : x + fw], (112, 112))
                        detected += 1
                elif mode == "yunet_aligned":
                    faces = face_rec.detect_faces(img, score_threshold=0.5)
                    if faces:
                        crop = face_rec.align_face(img, faces[0])
                        if crop is not None:
                            detected += 1
                    elif h == 112 and w == 112:
                        crop = img
                if crop is None:
                    continue
                emb, _ = face_rec._get_embedding(crop)
                latencies.append((time.perf_counter() - t0) * 1000.0)
                if emb is not None:
                    embs.append(emb)
            if embs:
                per_person[pdir.name] = embs

        genuine, impostor = [], []
        names = sorted(per_person.keys())
        for i, n1 in enumerate(names):
            genuine.extend(_pairwise_cosine(per_person[n1], per_person[n1], same=True))
            for n2 in names[i + 1 :]:
                impostor.extend(_pairwise_cosine(per_person[n1], per_person[n2], same=False))

        thr = float(getattr(face_rec, "FACE_COSINE_THRESHOLD", 0.363))
        out: dict[str, Any] = {
            "images_total": total,
            "faces_detected": detected,
            "genuine_pairs": _summary(genuine),
            "genuine_below_threshold": sum(1 for s in genuine if s < thr),
            "impostor_pairs": _summary(impostor),
            "impostor_above_threshold": sum(1 for s in impostor if s >= thr),
            "eer": _compute_eer(genuine, impostor),
            "threshold": thr,
            "latency_ms": _summary(latencies),
        }
        if include_scores:
            out["raw_genuine"] = [round(s, 4) for s in genuine]
            out["raw_impostor"] = [round(s, 4) for s in impostor]
        return out

    report["haar_unaligned"] = _eval_mode("haar_unaligned")
    report["yunet_unaligned"] = _eval_mode("yunet_unaligned")
    report["yunet_aligned"] = _eval_mode("yunet_aligned")
    rss, hwm = _rss_mib()
    report["rss_mib"] = round(rss, 1) if rss is not None else None
    report["hwm_mib"] = round(hwm, 1) if hwm is not None else None
    return report


def main() -> int:
    from core import config

    ap = argparse.ArgumentParser(description="Omega-7 Biometric Offline Benchmark Harness")
    ap.add_argument("--voice", action="store_true", help="Run speaker recognition benchmark")
    ap.add_argument("--face", action="store_true", help="Run face recognition benchmark")
    ap.add_argument("--voices-dir", type=pathlib.Path, default=config.data_path("voices"))
    ap.add_argument("--wake-clips-dir", type=pathlib.Path, default=config.data_path("wake_clips"))
    ap.add_argument("--impostors-dir", type=pathlib.Path, default=None,
                    help="Directory of >=300 real human impostor WAVs for statistically valid FAR")
    ap.add_argument("--faces-dir", type=pathlib.Path, default=config.data_path("faces"))
    ap.add_argument("--wake-limit", type=int, default=150)
    ap.add_argument("--save-json", type=pathlib.Path, default=None)
    ap.add_argument("--save-scores", action="store_true", help="Include raw score arrays in output JSON")
    args = ap.parse_args()

    if not args.voice and not args.face:
        args.voice = True
        args.face = True

    results: dict[str, Any] = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S")}
    if args.voice:
        results["voice"] = bench_voice(
            args.voices_dir, args.wake_clips_dir, args.impostors_dir, args.wake_limit, include_scores=args.save_scores
        )
    if args.face:
        results["face"] = bench_face(args.faces_dir, include_scores=args.save_scores)

    text = json.dumps(results, indent=2)
    print(text)
    if args.save_json:
        args.save_json.parent.mkdir(parents=True, exist_ok=True)
        args.save_json.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
