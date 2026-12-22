"""Deterministischer, ressourcenschonender Renderer für geprüfte schnittplan/v1-Dateien."""

from __future__ import annotations

import fcntl
import json
import math
import os
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import pysubs2

MAX_DAUER_S = 180.0
MAX_SLOTS = 100
MAX_AUSGABE_BYTES = 150 * 1024 * 1024
MAX_PLAN_BYTES = 2 * 1024 * 1024
RENDER_TIMEOUT_S = 600
UEBERGANG_DAUER_S = 0.4
UEBERGAENGE = frozenset({"cut", "fade", "dissolve", "wipeleft", "wiperight", "slideleft", "slideright"})


class SchemaFehler(ValueError):
    def __init__(self, fehler: list[dict[str, str]]):
        self.fehler = fehler
        super().__init__("\n".join(f"{f['pfad']}: {f['fehler']}" for f in fehler))


class RenderFehler(RuntimeError):
    pass


def _add(fehler: list[dict[str, str]], pfad: str, text: str) -> None:
    fehler.append({"pfad": pfad, "fehler": text})


def _objekt(value: Any, pfad: str, felder: set[str], pflicht: set[str], fehler: list) -> dict:
    if not isinstance(value, dict):
        _add(fehler, pfad, "Objekt erwartet")
        return {}
    for key in sorted(set(value) - felder):
        _add(fehler, f"{pfad}.{key}", "Unbekanntes Feld")
    for key in sorted(pflicht - set(value)):
        _add(fehler, f"{pfad}.{key}", "Pflichtfeld fehlt")
    return value


def _liste(value: Any, pfad: str, fehler: list, *, leer: bool = False) -> list:
    if not isinstance(value, list):
        _add(fehler, pfad, "Liste erwartet")
        return []
    if not leer and not value:
        _add(fehler, pfad, "Darf nicht leer sein")
    return value


def _zahl(value: Any, pfad: str, fehler: list, *, minimum: float = 0, maximum: float | None = None,
          ganzzahl: bool = False) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        _add(fehler, pfad, "Endliche Zahl erwartet")
        return 0
    if ganzzahl and not isinstance(value, int):
        _add(fehler, pfad, "Ganzzahl erwartet")
        return 0
    if value < minimum or (maximum is not None and value > maximum):
        grenze = f" zwischen {minimum} und {maximum}" if maximum is not None else f" ab {minimum}"
        _add(fehler, pfad, f"Zahl muss{grenze} liegen")
    return value


def _text(value: Any, pfad: str, fehler: list, *, maximum: int = 2000, leer: bool = False) -> str:
    if not isinstance(value, str):
        _add(fehler, pfad, "Text erwartet")
        return ""
    text = value.strip()
    if not text and not leer:
        _add(fehler, pfad, "Darf nicht leer sein")
    if len(text) > maximum:
        _add(fehler, pfad, f"Höchstens {maximum} Zeichen")
    return text


def _bool(value: Any, pfad: str, fehler: list) -> bool:
    if not isinstance(value, bool):
        _add(fehler, pfad, "Wahrheitswert erwartet")
        return False
    return value


def _enum(value: Any, pfad: str, erlaubt: frozenset[str], fehler: list) -> str:
    text = _text(value, pfad, fehler, maximum=60)
    if text and text not in erlaubt:
        _add(fehler, pfad, f"Unbekannter Wert {text!r}")
    return text


def _pfad(value: Any, pfad: str, fehler: list) -> str:
    text = _text(value, pfad, fehler, maximum=500)
    if not text:
        return ""
    windows = PureWindowsPath(text)
    if ("\x00" in text or "\\" in text or text.startswith("/") or windows.drive
            or any(part == ".." for part in PurePosixPath(text).parts)):
        _add(fehler, pfad, "Nur relative Pfade ohne '..' und Backslash sind erlaubt")
        return ""
    normalized = str(PurePosixPath(text))
    if normalized in ("", "."):
        _add(fehler, pfad, "Dateipfad erwartet")
    return normalized


def _woerter(value: Any, pfad: str, fehler: list, dauer: float) -> list[dict]:
    words = _liste(value, pfad, fehler, leer=True)
    if len(words) > 10000:
        _add(fehler, pfad, "Höchstens 10000 Wörter")
    out, letztes_ende = [], 0.0
    for index, item in enumerate(words[:10000]):
        wp = f"{pfad}[{index}]"
        raw = _objekt(item, wp, {"start", "end", "word"}, {"start", "end", "word"}, fehler)
        start = _zahl(raw.get("start"), f"{wp}.start", fehler, minimum=0, maximum=MAX_DAUER_S)
        end = _zahl(raw.get("end"), f"{wp}.end", fehler, minimum=0, maximum=MAX_DAUER_S)
        if float(end) <= float(start):
            _add(fehler, f"{wp}.end", "Muss nach start liegen")
        if index and float(start) < letztes_ende - 0.001:
            _add(fehler, f"{wp}.start", "Überschneidet das vorherige Wort")
        if dauer and float(end) > dauer + 0.05:
            _add(fehler, f"{wp}.end", "Liegt über der Dauer des Schnittplans")
        letztes_ende = max(letztes_ende, float(end))
        out.append({"start": start, "end": end, "word": _text(raw.get("word"), f"{wp}.word", fehler, maximum=200)})
    return out


def schnittplan_pruefen(daten: Any) -> dict:
    """Prüft und normalisiert denselben Vertrag wie Zanders reel_schnittplan_pruefen."""
    fehler: list[dict[str, str]] = []
    felder = {"schema", "vorlage_id", "ausgabe", "audio", "untertitel", "clips"}
    raw = _objekt(daten, "plan", felder, felder, fehler)
    if raw.get("schema") != "schnittplan/v1":
        _add(fehler, "plan.schema", "Muss 'schnittplan/v1' sein")
    vorlage_id = _zahl(raw.get("vorlage_id"), "plan.vorlage_id", fehler, minimum=1, ganzzahl=True)
    ausgabe = _objekt(raw.get("ausgabe"), "plan.ausgabe", {"breite", "hoehe", "fps"},
                      {"breite", "hoehe", "fps"}, fehler)
    ausgabe_out = {
        "breite": _zahl(ausgabe.get("breite"), "plan.ausgabe.breite", fehler, minimum=2, maximum=8192, ganzzahl=True),
        "hoehe": _zahl(ausgabe.get("hoehe"), "plan.ausgabe.hoehe", fehler, minimum=2, maximum=8192, ganzzahl=True),
        "fps": _zahl(ausgabe.get("fps"), "plan.ausgabe.fps", fehler, minimum=1, maximum=120),
    }
    for key in ("breite", "hoehe"):
        if ausgabe_out[key] and int(ausgabe_out[key]) % 2:
            _add(fehler, f"plan.ausgabe.{key}", "Gerade Pixelzahl für yuv420p erwartet")
    audio = _objekt(raw.get("audio"), "plan.audio",
                    {"sprache_datei", "musik_datei", "musik_ducking_db", "synthetische_stimme"},
                    {"sprache_datei", "musik_ducking_db", "synthetische_stimme"}, fehler)
    audio_out = {
        "sprache_datei": _pfad(audio.get("sprache_datei"), "plan.audio.sprache_datei", fehler),
        "musik_ducking_db": _zahl(audio.get("musik_ducking_db"), "plan.audio.musik_ducking_db", fehler,
                                  minimum=-60, maximum=0),
        "synthetische_stimme": _bool(audio.get("synthetische_stimme"), "plan.audio.synthetische_stimme", fehler),
    }
    if "musik_datei" in audio:
        audio_out["musik_datei"] = _pfad(audio["musik_datei"], "plan.audio.musik_datei", fehler)
    clip_felder = {"slot_nr", "quelle_datei", "trim_von_s", "trim_bis_s", "dauer_s", "text_overlay", "uebergang"}
    clip_pflicht = {"slot_nr", "quelle_datei", "trim_von_s", "trim_bis_s", "dauer_s", "uebergang"}
    clips = _liste(raw.get("clips"), "plan.clips", fehler)
    if len(clips) > MAX_SLOTS:
        _add(fehler, "plan.clips", f"Höchstens {MAX_SLOTS} Clips")
    clips_out, belegte_slots = [], set()
    gesamtdauer = 0.0
    for index, value in enumerate(clips[:MAX_SLOTS]):
        pfad = f"plan.clips[{index}]"
        clip = _objekt(value, pfad, clip_felder, clip_pflicht, fehler)
        slot_nr = _zahl(clip.get("slot_nr"), f"{pfad}.slot_nr", fehler, minimum=1, maximum=MAX_SLOTS, ganzzahl=True)
        if slot_nr in belegte_slots:
            _add(fehler, f"{pfad}.slot_nr", "Für diesen Slot gibt es schon einen Clip")
        belegte_slots.add(slot_nr)
        von = _zahl(clip.get("trim_von_s"), f"{pfad}.trim_von_s", fehler, minimum=0, maximum=MAX_DAUER_S)
        bis = _zahl(clip.get("trim_bis_s"), f"{pfad}.trim_bis_s", fehler, minimum=0, maximum=MAX_DAUER_S)
        dauer = _zahl(clip.get("dauer_s"), f"{pfad}.dauer_s", fehler, minimum=0.01, maximum=MAX_DAUER_S)
        if float(bis) <= float(von):
            _add(fehler, f"{pfad}.trim_bis_s", "Muss nach trim_von_s liegen")
        elif abs((float(bis) - float(von)) - float(dauer)) > 0.02:
            _add(fehler, f"{pfad}.dauer_s", "Muss trim_bis_s minus trim_von_s entsprechen")
        gesamtdauer += float(dauer)
        out = {"slot_nr": slot_nr, "quelle_datei": _pfad(clip.get("quelle_datei"), f"{pfad}.quelle_datei", fehler),
               "trim_von_s": von, "trim_bis_s": bis, "dauer_s": dauer,
               "uebergang": _enum(clip.get("uebergang"), f"{pfad}.uebergang", UEBERGAENGE, fehler)}
        if "text_overlay" in clip:
            out["text_overlay"] = _text(clip["text_overlay"], f"{pfad}.text_overlay", fehler,
                                        maximum=500, leer=True)
        clips_out.append(out)
    if gesamtdauer > MAX_DAUER_S + 0.001:
        _add(fehler, "plan.clips", f"Gesamtdauer über {MAX_DAUER_S:.0f} Sekunden")
    untertitel = _objekt(raw.get("untertitel"), "plan.untertitel", {"aktiv", "stil", "woerter", "transkribieren"},
                         {"aktiv", "stil"}, fehler)
    aktiv = _bool(untertitel.get("aktiv"), "plan.untertitel.aktiv", fehler)
    transkribieren = _bool(untertitel.get("transkribieren", False), "plan.untertitel.transkribieren", fehler)
    words_raw = untertitel.get("woerter") or []
    if aktiv and not words_raw and not transkribieren:
        _add(fehler, "plan.untertitel", "Aktive Untertitel brauchen woerter oder transkribieren=true")
    if words_raw and transkribieren:
        _add(fehler, "plan.untertitel", "Nur woerter oder transkribieren angeben, nicht beides")
    if not aktiv and (words_raw or transkribieren):
        _add(fehler, "plan.untertitel", "Deaktivierte Untertitel dürfen keine Wortquelle haben")
    untertitel_out = {"aktiv": aktiv, "stil": _text(untertitel.get("stil"), "plan.untertitel.stil", fehler, maximum=60),
                      "woerter": _woerter(words_raw, "plan.untertitel.woerter", fehler, gesamtdauer),
                      "transkribieren": transkribieren}
    if fehler:
        raise SchemaFehler(fehler)
    return {"schema": "schnittplan/v1", "vorlage_id": vorlage_id, "ausgabe": ausgabe_out,
            "audio": audio_out, "untertitel": untertitel_out, "clips": clips_out}


def _im_ordner(root: Path, relativer_pfad: str, *, vorhanden: bool = True) -> Path:
    try:
        path = (root / Path(*PurePosixPath(relativer_pfad).parts)).resolve(strict=vorhanden)
        path.relative_to(root)
    except (OSError, ValueError) as exc:
        raise SchemaFehler([{"pfad": relativer_pfad, "fehler": "Datei liegt außerhalb des Arbeitsordners oder fehlt"}]) from exc
    if vorhanden and not path.is_file():
        raise SchemaFehler([{"pfad": relativer_pfad, "fehler": "Reguläre Datei erwartet"}])
    return path


def quelldateien_pruefen(plan: dict, arbeitsordner: str | Path) -> dict[str, Path]:
    root = Path(arbeitsordner).resolve(strict=True)
    if not root.is_dir():
        raise SchemaFehler([{"pfad": "arbeitsordner", "fehler": "Ordner fehlt"}])
    namen = [c["quelle_datei"] for c in plan["clips"]]
    namen.append(plan["audio"]["sprache_datei"])
    if plan["audio"].get("musik_datei"):
        namen.append(plan["audio"]["musik_datei"])
    return {name: _im_ordner(root, name) for name in dict.fromkeys(namen)}


def lade_schnittplan(plan_pfad: str | Path, arbeitsordner: str | Path) -> tuple[dict, dict[str, Path]]:
    root = Path(arbeitsordner).resolve(strict=True)
    path = Path(plan_pfad).resolve(strict=True)
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise SchemaFehler([{"pfad": "plan", "fehler": "Der Schnittplan liegt außerhalb des Arbeitsordners"}]) from exc
    if not path.is_file() or path.stat().st_size > MAX_PLAN_BYTES:
        raise SchemaFehler([{"pfad": "plan", "fehler": "JSON-Datei fehlt oder ist größer als 2 MB"}])
    try:
        daten = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SchemaFehler([{"pfad": "plan", "fehler": "Kein lesbares JSON"}]) from exc
    plan = schnittplan_pruefen(daten)
    return plan, quelldateien_pruefen(plan, root)


def _ass_text(text: str) -> str:
    return " ".join(text.replace("{", "(").replace("}", ")").split())


def erstelle_ass(woerter: list[dict], ziel: str | Path, *, breite: int = 1080, hoehe: int = 1920,
                 stil: str = "wort_hervorhebung") -> Path:
    """Höchstens vier Wörter je Gruppe und zwei je Zeile, bottom-centriert bei 74 % Höhe."""
    subs = pysubs2.SSAFile()
    subs.info.update({"ScriptType": "v4.00+", "WrapStyle": "0", "ScaledBorderAndShadow": "yes",
                      "PlayResX": str(breite), "PlayResY": str(hoehe)})
    subs.styles["Default"] = pysubs2.SSAStyle(
        fontname="DejaVu Sans", fontsize=round(breite * 0.059), bold=-1,
        primarycolor=pysubs2.Color(255, 255, 255), secondarycolor=pysubs2.Color(255, 255, 255),
        outlinecolor=pysubs2.Color(0, 0, 0), backcolor=pysubs2.Color(0, 0, 0, 160),
        outline=3, shadow=0, marginl=round(breite * 0.07), marginr=round(breite * 0.07),
        marginv=round(hoehe * 0.03), alignment=pysubs2.Alignment.BOTTOM_CENTER)
    highlight = stil == "wort_hervorhebung"
    pos = f"{{\\an2\\pos({breite // 2},{round(hoehe * 0.74)})}}"
    for offset in range(0, len(woerter), 4):
        gruppe = woerter[offset:offset + 4]
        durchgaenge = range(len(gruppe)) if highlight else [None]
        for aktiv in durchgaenge:
            parts = []
            for index, word in enumerate(gruppe):
                text = _ass_text(str(word["word"]))
                if index == aktiv:
                    text = f"{{\\c&H0000FFFF&}}{text}{{\\c&H00FFFFFF&}}"
                parts.append(text)
            lines = [" ".join(parts[:2])]
            if len(parts) > 2:
                lines.append(" ".join(parts[2:]))
            start = gruppe[aktiv]["start"] if aktiv is not None else gruppe[0]["start"]
            end = gruppe[aktiv]["end"] if aktiv is not None else gruppe[-1]["end"]
            subs.events.append(pysubs2.SSAEvent(start=round(float(start) * 1000), end=round(float(end) * 1000),
                                                text=pos + "\\N".join(lines)))
    path = Path(ziel)
    subs.save(str(path), format_="ass", encoding="utf-8")
    return path


def _filter_pfad(pfad: str | Path) -> str:
    text = str(Path(pfad).resolve()).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    return f"'{text}'"


def _schriftdatei() -> Path | None:
    candidates = [Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
                  Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
                  Path("/System/Library/Fonts/Helvetica.ttc")]
    return next((path for path in candidates if path.is_file()), None)


def baue_filtergraph(plan: dict, quellen: dict[str, Path], textdateien: dict[int, Path], *,
                     ass_pfad: str | Path | None = None, schriftdatei: str | Path | None = None) -> str:
    fmt = plan["ausgabe"]
    width, height, fps = fmt["breite"], fmt["hoehe"], fmt["fps"]
    filters = []
    for index, clip in enumerate(plan["clips"]):
        chain = (f"[{index}:v]trim=start={float(clip['trim_von_s']):.6f}:end={float(clip['trim_bis_s']):.6f},"
                 "setpts=PTS-STARTPTS,"
                 f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},"
                 f"setsar=1,fps={fps},format=yuv420p")
        textdatei = textdateien.get(index)
        if textdatei:
            font = f"fontfile={_filter_pfad(schriftdatei)}:" if schriftdatei else "font='DejaVu Sans':"
            chain += (f",drawtext={font}textfile={_filter_pfad(textdatei)}:expansion=none:"
                      f"fontcolor=white:fontsize={max(18, round(width * 0.052))}:borderw=2:bordercolor=black@0.8:"
                      "box=1:boxcolor=black@0.45:boxborderw=18:x=(w-text_w)/2:y=h*0.12:line_spacing=8")
        filters.append(chain + f"[v{index}]")
    current, dauer = "v0", float(plan["clips"][0]["dauer_s"])
    for index, clip in enumerate(plan["clips"][1:], start=1):
        nxt = f"vx{index}"
        if clip["uebergang"] == "cut":
            filters.append(f"[{current}][v{index}]concat=n=2:v=1:a=0[{nxt}]")
        else:
            blend = min(UEBERGANG_DAUER_S, float(clip["dauer_s"]) / 2, dauer / 2)
            padded = f"vp{index}"
            filters.append(f"[{current}]tpad=stop_mode=clone:stop_duration={blend:.6f}[{padded}]")
            filters.append(f"[{padded}][v{index}]xfade=transition={clip['uebergang']}:duration={blend:.6f}:"
                           f"offset={dauer:.6f}[{nxt}]")
        current, dauer = nxt, dauer + float(clip["dauer_s"])
    if ass_pfad:
        filters.append(f"[{current}]ass=filename={_filter_pfad(ass_pfad)}[vout]")
    else:
        filters.append(f"[{current}]null[vout]")
    speech_index = len(plan["clips"])
    filters.append(f"[{speech_index}:a]aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                   f"apad=pad_dur={dauer:.6f},atrim=duration={dauer:.6f},asetpts=PTS-STARTPTS[sprache]")
    if plan["audio"].get("musik_datei"):
        music_index = speech_index + 1
        threshold = 10 ** (float(plan["audio"]["musik_ducking_db"]) / 20)
        filters.append(f"[{music_index}:a]aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                       f"apad=pad_dur={dauer:.6f},atrim=duration={dauer:.6f},asetpts=PTS-STARTPTS[musik]")
        filters.append("[sprache]asplit=2[sprache_mix][sprache_sc]")
        filters.append(f"[musik][sprache_sc]sidechaincompress=threshold={threshold:.6f}:ratio=8:attack=20:release=250"
                       "[ducked]")
        filters.append(f"[sprache_mix][ducked]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,"
                       "loudnorm=I=-14:TP=-1.5:LRA=11,"
                       "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                       f"aresample=48000,atrim=duration={dauer:.6f}[aout]")
    else:
        filters.append("[sprache]loudnorm=I=-14:TP=-1.5:LRA=11,"
                       "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                       f"aresample=48000,atrim=duration={dauer:.6f}[aout]")
    return ";".join(filters)


def _videotoolbox_verfuegbar() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        proc = subprocess.run([shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-encoders"],
                              capture_output=True, text=True, timeout=20, check=False)
        return "h264_videotoolbox" in proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        return False


def _encoder_argumente(encoder: str) -> list[str]:
    if encoder == "h264_videotoolbox":
        return ["-c:v", encoder, "-b:v", "5M", "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p"]


def _prozess(args: list[str], timeout_s: float) -> dict:
    started = time.monotonic()
    try:
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True)
    except OSError as exc:
        raise RenderFehler(f"ffmpeg konnte nicht gestartet werden: {exc}") from exc
    try:
        _, stderr = proc.communicate(timeout=max(0.1, timeout_s))
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        raise RenderFehler(f"ffmpeg hat das Zeitlimit von {timeout_s:.0f} Sekunden überschritten") from exc
    rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    rss_kb = int(rss / 1024) if sys.platform == "darwin" else int(rss)
    if proc.returncode:
        detail = (stderr or b"").decode("utf-8", errors="replace")[-5000:].strip()
        raise RenderFehler(f"ffmpeg endete mit Code {proc.returncode}: {detail}")
    return {"prozess_s": time.monotonic() - started, "max_rss_kb": rss_kb}


def _render_mit_fallback(args: list[str], ziel: Path, encoder: str, deadline: float,
                         plan: dict, dauer: float) -> tuple[str, dict]:
    def rendern(befehl: list[str]) -> dict:
        rest = deadline - time.monotonic()
        if rest <= 0:
            raise RenderFehler("Zeitlimit für den Videoschnitt überschritten")
        daten = _prozess(befehl, rest)
        # VideoToolbox kann trotz Exit 0 eine falsche Bildrate liefern. Auch den Ersatz prüfen.
        _pruefe_ausgabe(ziel, plan, dauer)
        return daten

    try:
        return encoder, rendern(args)
    except RenderFehler:
        if encoder != "h264_videotoolbox" or time.monotonic() >= deadline:
            raise
        ziel.unlink(missing_ok=True)
        fallback = list(args)
        codec = fallback.index("-c:v")
        audio = fallback.index("-c:a", codec)
        fallback[codec:audio] = _encoder_argumente("libx264")
        return "libx264", rendern(fallback)


def _mp4_faststart(path: Path) -> bool:
    with path.open("rb") as fh:
        for _ in range(32):
            header = fh.read(8)
            if len(header) < 8:
                return False
            size = int.from_bytes(header[:4], "big")
            kind = header[4:8]
            if kind == b"moov":
                return True
            if kind == b"mdat":
                return False
            if size == 1:
                size = int.from_bytes(fh.read(8), "big")
            if size < 8:
                return False
            fh.seek(size - (16 if header[:4] == b"\x00\x00\x00\x01" else 8), 1)
    return False


def _pruefe_ausgabe(path: Path, plan: dict, erwartete_dauer: float) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise RenderFehler("ffmpeg hat keine MP4 erzeugt")
    if path.stat().st_size > MAX_AUSGABE_BYTES:
        path.unlink(missing_ok=True)
        raise RenderFehler("Die Ausgabe überschreitet 150 MB")
    proc = subprocess.run([shutil.which("ffprobe") or "ffprobe", "-v", "error", "-show_streams", "-show_format",
                           "-of", "json", str(path)], capture_output=True, timeout=60, check=False)
    if proc.returncode:
        raise RenderFehler("Die Ausgabe ist für ffprobe nicht lesbar")
    try:
        raw = json.loads(proc.stdout)
        video = next(s for s in raw["streams"] if s.get("codec_type") == "video")
        audio = next(s for s in raw["streams"] if s.get("codec_type") == "audio")
        fps = float(Fraction(video["avg_frame_rate"]))
        dauer = float(raw["format"]["duration"])
    except (ValueError, KeyError, StopIteration, ZeroDivisionError) as exc:
        raise RenderFehler("MP4-Metadaten sind unvollständig") from exc
    fmt = plan["ausgabe"]
    valid = (video.get("codec_name") == "h264" and video.get("pix_fmt") == "yuv420p"
             and video.get("width") == fmt["breite"] and video.get("height") == fmt["hoehe"]
             and abs(fps - float(fmt["fps"])) < 0.02 and audio.get("codec_name") == "aac"
             and audio.get("sample_rate") == "48000" and dauer <= MAX_DAUER_S + 0.05
             and abs(dauer - erwartete_dauer) <= 0.12 and _mp4_faststart(path))
    if not valid:
        raise RenderFehler("MP4 erfüllt H.264/yuv420p, Format, AAC 48 kHz, Dauer oder faststart nicht")


def _transkribiere_lokal(pfad: Path) -> list[dict]:
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RenderFehler("transkribieren=true benötigt das optionale Paket faster-whisper") from exc
    model = WhisperModel(os.environ.get("NIGHTSHIFT_WHISPER_MODEL", "small"), device="cpu", compute_type="int8")
    segments, _ = model.transcribe(str(pfad), word_timestamps=True)
    return [{"start": float(word.start), "end": float(word.end), "word": word.word.strip()}
            for segment in segments for word in (segment.words or [])
            if word.start is not None and word.end is not None and word.word.strip()]


@contextmanager
def _render_lock(root: Path):
    fd = os.open(root / ".video-render.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    handle = os.fdopen(fd, "a+b")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RenderFehler("Im Arbeitsordner läuft bereits ein Video-Render") from exc
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def rendere_schnittplan(plan_pfad: str | Path, *, arbeitsordner: str | Path | None = None,
                        ausgabe_pfad: str | Path | None = None, timeout_s: int = RENDER_TIMEOUT_S,
                        transkriber=None) -> dict:
    started = time.monotonic()
    plan_path = Path(plan_pfad).resolve()
    root = Path(arbeitsordner).resolve() if arbeitsordner else plan_path.parent
    plan, quellen = lade_schnittplan(plan_path, root)
    total = sum(float(c["dauer_s"]) for c in plan["clips"])
    ziel = Path(ausgabe_pfad) if ausgabe_pfad else plan_path.with_suffix(".mp4")
    ziel = ziel.parent.resolve() / ziel.name
    try:
        ziel.relative_to(root)
    except ValueError as exc:
        raise SchemaFehler([{"pfad": "ausgabe", "fehler": "Ausgabe liegt außerhalb des Arbeitsordners"}]) from exc
    ausgaben = [ziel, ziel.with_suffix(".jpg"), ziel.with_suffix(".ass")]
    if ziel.suffix.lower() != ".mp4" or any(p.is_symlink() for p in ausgaben):
        raise SchemaFehler([{"pfad": "ausgabe", "fehler": "MP4 und Begleitdateien ohne Symlinks erforderlich"}])
    if any(p == plan_path or p in quellen.values() for p in ausgaben):
        raise SchemaFehler([{"pfad": "ausgabe", "fehler": "Ausgabe darf keine Quelldatei ersetzen"}])
    ziel.parent.mkdir(parents=True, exist_ok=True)
    with _render_lock(root), tempfile.TemporaryDirectory(prefix=".video-render-", dir=root) as tmp:
        tmp_path = Path(tmp)
        # Externe Programme schreiben nur in das private Verzeichnis. Erst geprüfte Dateien ersetzen Ziele.
        endziel = ziel
        ziel = tmp_path / "render.mp4"
        from .video_analyse import ffprobe_metadaten
        for clip in plan["clips"]:
            source_duration = ffprobe_metadaten(quellen[clip["quelle_datei"]])["format"]["dauer_s"]
            if float(clip["trim_bis_s"]) > source_duration + 0.04:
                raise RenderFehler(f"Slot {clip['slot_nr']}: trim_bis_s liegt über der Quelldauer")
        untertitel = plan["untertitel"]
        words = untertitel["woerter"]
        if untertitel["aktiv"] and untertitel["transkribieren"]:
            words = (transkriber or _transkribiere_lokal)(quellen[plan["audio"]["sprache_datei"]])
            if not words:
                raise RenderFehler("Die Transkription lieferte keine Wortzeiten")
        ass = erstelle_ass(words, ziel.with_suffix(".ass"), breite=plan["ausgabe"]["breite"],
                           hoehe=plan["ausgabe"]["hoehe"], stil=untertitel["stil"]) if untertitel["aktiv"] else None
        textdateien = {}
        for index, clip in enumerate(plan["clips"]):
            if clip.get("text_overlay"):
                path = tmp_path / f"overlay-{index}.txt"
                wrap_width = max(12, plan["ausgabe"]["breite"] // 50)
                path.write_text("\n".join(textwrap.wrap(clip["text_overlay"], width=wrap_width)), encoding="utf-8")
                textdateien[index] = path
        graph = baue_filtergraph(plan, quellen, textdateien, ass_pfad=ass, schriftdatei=_schriftdatei())
        command = [shutil.which("ffmpeg") or "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostats"]
        if sys.platform.startswith("linux") and shutil.which("nice"):
            command = [shutil.which("nice"), "-n", "10", *command]
        for clip in plan["clips"]:
            command += ["-i", str(quellen[clip["quelle_datei"]])]
        command += ["-i", str(quellen[plan["audio"]["sprache_datei"]])]
        if plan["audio"].get("musik_datei"):
            command += ["-i", str(quellen[plan["audio"]["musik_datei"]])]
        encoder = "h264_videotoolbox" if _videotoolbox_verfuegbar() else "libx264"
        command += ["-filter_complex", graph, "-map", "[vout]", "-map", "[aout]", "-t", f"{total:.6f}",
                    "-threads", "2", *_encoder_argumente(encoder), "-c:a", "aac", "-ar", "48000",
                    "-movflags", "+faststart", str(ziel)]
        deadline = started + timeout_s
        encoder, prozess = _render_mit_fallback(command, ziel, encoder, deadline, plan, total)
        preview = ziel.with_suffix(".jpg")
        hook_s = min(1.0, float(plan["clips"][0]["dauer_s"]) / 2)
        preview_cmd = [shutil.which("ffmpeg") or "ffmpeg", "-y", "-v", "error", "-ss", f"{hook_s:.3f}",
                       "-i", str(ziel), "-frames:v", "1", "-q:v", "3", str(preview)]
        _prozess(preview_cmd, deadline - time.monotonic())
        if not preview.is_file() or preview.read_bytes()[:2] != b"\xff\xd8":
            raise RenderFehler("Das JPEG-Vorschaubild wurde nicht erzeugt")
        preview = preview.replace(endziel.with_suffix(".jpg"))
        if ass:
            ass = ass.replace(endziel.with_suffix(".ass"))
        ziel = ziel.replace(endziel)
        return {"video": str(ziel), "vorschaubild": str(preview), "ass": str(ass) if ass else None,
                "dauer_s": total, "bytes": ziel.stat().st_size, "encoder": encoder,
                "render_s": round(time.monotonic() - started, 3), "prozess_s": round(prozess["prozess_s"], 3),
                "max_rss_kb": prozess["max_rss_kb"], "timeout_s": timeout_s,
                "max_ausgabe_bytes": MAX_AUSGABE_BYTES}
