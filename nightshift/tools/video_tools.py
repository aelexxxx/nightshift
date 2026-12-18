"""Rechtegebundene Firmenwerkzeuge für lokale Videoanalyse und deterministisches Rendern."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path, PurePosixPath, PureWindowsPath

from claude_agent_sdk import tool

from ..config import Company
from ..video_analyse import analysiere_video
from ..video_render import rendere_schnittplan
from ..zander_client import video_ergebnis_hochladen


def _firmendatei(company: Company, raw: str) -> Path:
    text = str(raw or "").strip()
    if (not text or text.startswith(("/", "\\")) or "\\" in text or "\x00" in text or PureWindowsPath(text).drive
            or any(part == ".." for part in PurePosixPath(text).parts)):
        raise ValueError("Nur relative Dateipfade innerhalb des Firmenordners sind erlaubt")
    root = company.path.resolve(strict=True)
    path = (root / Path(*PurePosixPath(text).parts)).resolve(strict=True)
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ValueError("Die Datei liegt außerhalb des Firmenordners") from exc
    if not path.is_file():
        raise ValueError("Reguläre Datei erwartet")
    return path


def build_video_tools(company: Company, zander=None) -> list:
    from . import err, ok

    @tool("video_analyse", "Analyze a video inside the company folder: ffprobe metadata, exact scene cuts, loudness, "
                           "onsets/BPM and optionally a 480p proxy. Use a relative path such as workspace/material/reel.mp4.",
          {"datei": str, "mit_proxy": bool})
    async def video_analyse_tool(args: dict) -> dict:
        try:
            path = _firmendatei(company, args.get("datei"))
            mit_proxy = bool(args.get("mit_proxy", False))
            proxy = path.with_name(f"{path.stem}-proxy.mp4") if mit_proxy else None
            result = await asyncio.to_thread(analysiere_video, path, mit_proxy=mit_proxy, proxy_pfad=proxy)
            if result.get("proxy_datei"):
                result["proxy_datei"] = str(Path(result["proxy_datei"]).relative_to(company.path.resolve()))
            return ok(json.dumps(result, ensure_ascii=False, indent=2))
        except (OSError, ValueError, RuntimeError) as exc:
            return err(str(exc))

    @tool("video_render", "Render a validated schnittplan/v1 JSON inside the company folder to 9:16 MP4 with ASS "
                          "subtitles and JPEG preview. All source paths stay inside the company folder. With upload=true, "
                          "stream MP4 and preview to this company's Zander artifacts; run_id optionally links the run.",
          {"plan": str, "upload": bool, "run_id": int})
    async def video_render_tool(args: dict) -> dict:
        if args.get("upload") and zander is None:
            return err("Zander ist nicht verbunden; Upload ist nicht möglich.")
        try:
            path = _firmendatei(company, args.get("plan"))
            run_id = int(args.get("run_id") or 0) or None
            result = await asyncio.to_thread(rendere_schnittplan, path, arbeitsordner=company.path)
            if args.get("upload"):
                result["uploads"] = await asyncio.to_thread(
                    video_ergebnis_hochladen, zander, result, company.path, run_id=run_id)
            public = dict(result)
            root = company.path.resolve()
            for key in ("video", "vorschaubild", "ass"):
                if public.get(key):
                    public[key] = str(Path(public[key]).resolve().relative_to(root))
            return ok(json.dumps(public, ensure_ascii=False, indent=2))
        except (OSError, ValueError, RuntimeError) as exc:
            return err(str(exc))

    return [video_analyse_tool, video_render_tool]
