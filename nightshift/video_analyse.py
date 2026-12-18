"""Technische Videoanalyse mit ffprobe, PySceneDetect, ffmpeg und NumPy."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path

MAX_ANALYSE_S = 180
MAX_PROXY_BYTES = 12 * 1024 * 1024
PROXY_HOEHE = 480
PCM_RATE = 11025


class AnalyseFehler(RuntimeError):
    pass


def _binary(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise AnalyseFehler(f"{name} wurde nicht gefunden")
    return path


def _run(args: list[str], *, timeout: int = 120) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(args, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise AnalyseFehler(f"Zeitüberschreitung bei {Path(args[0]).name}") from exc
    except OSError as exc:
        raise AnalyseFehler(f"{Path(args[0]).name} konnte nicht gestartet werden: {exc}") from exc
    if proc.returncode:
        detail = proc.stderr.decode("utf-8", errors="replace")[-3000:].strip()
        raise AnalyseFehler(f"{Path(args[0]).name} endete mit Code {proc.returncode}: {detail}")
    return proc


def _rate(value: str | None) -> float:
    try:
        rate = float(Fraction(value or "0"))
    except (ValueError, ZeroDivisionError):
        return 0.0
    return rate if math.isfinite(rate) else 0.0


def ffprobe_metadaten(pfad: str | Path, *, timeout_s: int = 60) -> dict:
    path = Path(pfad)
    if not path.is_file():
        raise AnalyseFehler(f"Keine reguläre Videodatei: {path}")
    args = [_binary("ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)]
    proc = _run(args, timeout=timeout_s)
    try:
        raw = json.loads(proc.stdout.decode("utf-8"))
        streams = raw["streams"]
        video = next(s for s in streams if s.get("codec_type") == "video")
    except (ValueError, KeyError, StopIteration) as exc:
        raise AnalyseFehler("ffprobe lieferte keine lesbare Videospur") from exc
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = float(raw.get("format", {}).get("duration") or video.get("duration") or 0)
    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    fps = _rate(video.get("avg_frame_rate")) or _rate(video.get("r_frame_rate"))
    if not all((duration > 0, width > 0, height > 0, fps > 0)):
        raise AnalyseFehler("Dauer, Auflösung und FPS müssen lesbar sein")
    return {
        "format": {"breite": width, "hoehe": height, "fps": round(fps, 6), "dauer_s": round(duration, 6)},
        "codecs": {"video": video.get("codec_name") or "unbekannt",
                   "audio": (audio or {}).get("codec_name")},
        "_audio_vorhanden": audio is not None,
    }


def _szenen_aus_schnitten(schnitte: list[float], dauer: float) -> list[tuple[float, float]]:
    cuts = sorted({round(float(t), 6) for t in schnitte if 0.001 < float(t) < dauer - 0.001})
    grenzen = [0.0, *cuts, round(float(dauer), 6)]
    return list(zip(grenzen, grenzen[1:]))


def _szenen_pyscenedetect(pfad: Path, dauer: float) -> list[tuple[float, float]]:
    import cv2  # noqa: F401 – fehlendes OpenCV löst den ffmpeg-Rückfall aus
    from scenedetect import SceneManager, open_video
    from scenedetect.detectors import AdaptiveDetector

    video = open_video(str(pfad))
    try:
        manager = SceneManager()
        manager.add_detector(AdaptiveDetector())
        manager.detect_scenes(video, show_progress=False)
        scenes = [(start.get_seconds(), end.get_seconds()) for start, end in manager.get_scene_list()]
    finally:
        capture = getattr(video, "capture", None)
        if capture is not None:
            capture.release()
    return scenes or [(0.0, dauer)]


def _szenen_ffmpeg(pfad: Path, dauer: float) -> list[tuple[float, float]]:
    args = [_binary("ffmpeg"), "-hide_banner", "-nostats", "-i", str(pfad), "-an",
            "-vf", "scdet=threshold=10,select=gt(scene\\,0.1),showinfo", "-vsync", "0", "-f", "null", "-"]
    proc = _run(args, timeout=180)
    text = proc.stderr.decode("utf-8", errors="replace")
    cuts = [float(value) for value in re.findall(r"pts_time:([0-9]+(?:\.[0-9]+)?)", text)]
    return _szenen_aus_schnitten(cuts, dauer)


def _lautheit(pfad: Path) -> float | None:
    args = [_binary("ffmpeg"), "-hide_banner", "-nostats", "-i", str(pfad), "-map", "0:a:0",
            "-af", "ebur128=peak=true", "-f", "null", "-"]
    proc = _run(args, timeout=180)
    text = proc.stderr.decode("utf-8", errors="replace")
    values = re.findall(r"(?m)^\s*I:\s*(-?[0-9]+(?:[.,][0-9]+)?)\s+LUFS\s*$", text)
    return float(values[-1].replace(",", ".")) if values else None


def _onsets_und_bpm(samples, rate: int) -> tuple[list[float], float]:
    import numpy as np

    if len(samples) < 1024:
        return [], 0.0
    window, hop = 1024, 512
    starts = np.arange(0, len(samples) - window + 1, hop)
    power = np.concatenate(([0.0], np.cumsum(samples.astype(np.float64) ** 2)))
    energy = np.sqrt(np.maximum((power[starts + window] - power[starts]) / window, 0))
    strength = np.maximum(np.diff(energy, prepend=energy[0]), 0.0)
    if not np.any(strength > 0):
        return [], 0.0
    threshold = float(np.median(strength) + 1.5 * np.std(strength))
    peaks = np.flatnonzero((strength[1:-1] >= strength[:-2]) & (strength[1:-1] > strength[2:])
                           & (strength[1:-1] > threshold)) + 1
    min_distance = max(1, int(0.15 * rate / hop))
    selected: list[int] = []
    for peak in peaks:
        if not selected or peak - selected[-1] >= min_distance:
            selected.append(int(peak))
        elif strength[peak] > strength[selected[-1]]:
            selected[-1] = int(peak)
    onsets = [round((peak * hop + window / 2) / rate, 4) for peak in selected]
    if len(selected) < 2:
        return onsets, 0.0
    centered = strength - np.mean(strength)
    corr = np.correlate(centered, centered, mode="full")[len(centered) - 1:]
    low = max(1, int((60 / 200) * rate / hop))
    high = min(len(corr) - 1, int((60 / 60) * rate / hop))
    if high <= low or not np.any(corr[low:high + 1] > 0):
        return onsets, 0.0
    lag = low + int(np.argmax(corr[low:high + 1]))
    return onsets, round(60 * rate / (hop * lag), 2)


def _pcm_takt(pfad: Path) -> tuple[list[float], float]:
    import numpy as np

    args = [_binary("ffmpeg"), "-v", "error", "-i", str(pfad), "-map", "0:a:0", "-t", str(MAX_ANALYSE_S),
            "-ac", "1", "-ar", str(PCM_RATE), "-f", "f32le", "pipe:1"]
    proc = _run(args, timeout=180)
    samples = np.frombuffer(proc.stdout, dtype="<f4")
    return _onsets_und_bpm(samples, PCM_RATE)


def extrahiere_proxy(pfad: str | Path, ziel: str | Path | None = None, *, timeout_s: int = 180) -> Path:
    source = Path(pfad)
    if ziel is None:
        fd, name = tempfile.mkstemp(prefix="nightshift-proxy-", suffix=".mp4")
        os.close(fd)
        Path(name).unlink()
        target = Path(name)
    else:
        target = Path(ziel)
    if target.is_symlink() or target.resolve() == source.resolve():
        raise AnalyseFehler("Proxy darf weder Symlink noch Quelldatei sein")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=target.parent, suffix=".mp4")
    os.close(fd)
    temp = Path(name)
    args = [_binary("ffmpeg"), "-y", "-v", "error", "-i", str(source), "-t", str(MAX_ANALYSE_S),
            "-map", "0:v:0", "-map", "0:a:0?", "-vf", f"scale=-2:{PROXY_HOEHE}:force_original_aspect_ratio=decrease,fps=15",
            "-threads", "2", "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", str(temp)]
    try:
        _run(args, timeout=timeout_s)
        if not temp.is_file() or not 0 < temp.stat().st_size <= MAX_PROXY_BYTES:
            raise AnalyseFehler("Der 480p-Proxy ist leer oder größer als 12 MB")
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    return target


def analysiere_video(pfad: str | Path, *, mit_proxy: bool = False,
                     proxy_pfad: str | Path | None = None, timeout_s: int = 180) -> dict:
    """Liefert Metadaten, Szenen, integrierte Lautheit und grobe Onset-/BPM-Werte."""
    path = Path(pfad).resolve()
    meta = ffprobe_metadaten(path, timeout_s=min(timeout_s, 60))
    dauer = meta["format"]["dauer_s"]
    try:
        scenes = _szenen_pyscenedetect(path, dauer)
        methode = "pyscenedetect"
    except (ImportError, ModuleNotFoundError):
        scenes = _szenen_ffmpeg(path, dauer)
        methode = "ffmpeg-scdet"
    szenen = [{"von_s": round(float(von), 6), "bis_s": round(float(bis), 6)} for von, bis in scenes]
    audio_vorhanden = meta.pop("_audio_vorhanden")
    if audio_vorhanden:
        lufs = _lautheit(path)
        onsets, bpm = _pcm_takt(path)
    else:
        lufs, onsets, bpm = None, [], 0.0
    proxy = extrahiere_proxy(path, proxy_pfad, timeout_s=timeout_s) if mit_proxy else None
    return {**meta, "szenen": szenen, "schnitte": [s["von_s"] for s in szenen[1:]],
            "szenen_erkennung": methode, "lautheit_lufs": lufs, "onsets": onsets, "bpm": bpm,
            "proxy_datei": str(proxy) if proxy else None,
            "proxy_bytes": proxy.stat().st_size if proxy else 0}
