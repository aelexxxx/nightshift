"""Ausführer „kimi-abo“: ein Lauf über die Kimi Code CLI mit Alex' Kimi-Abo statt über das Claude Agent SDK.

- Anmelden einmal im Container: `kimi login` (Gerätecode, RFC 8628). Die Anmeldung liegt unter `KIMI_CODE_HOME`
  (Vorgabe `/data/kimi-code`, auf dem dauerhaften Volume).
- Aufruf: `kimi -p <prompt> --output-format stream-json` im Firmenordner. Ohne Rückfragen erlaubt die CLI dabei
  Dateiarbeit und Shell; `deny`-Regeln aus ihrer config.toml gelten weiter.
- Zander als MCP-Server über `.kimi-code/mcp.json` im Firmenordner, mit dem Unterkonto der Firma als
  `X-Zander-Agent`. Der Schlüssel steht nicht in der Datei, sondern in einer Umgebungsvariable (`bearerTokenEnvVar`);
  die Datei wird nach dem Lauf gelöscht.
- Werkzeuge der Firma aus dem Agent SDK (In-Process) gibt es hier nicht: die Firma arbeitet mit Dateien und mit
  Zanders MCP-Werkzeugen (Arbeitsstand, Dateien, Werkstatt-Abgabe).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

TIMEOUT_S = 45 * 60
LIMIT_WORDS = ("rate limit", "rate_limit", "429", "quota", "usage limit", "limit reached", "insufficient balance")


def binary() -> str | None:
    return shutil.which(os.environ.get("KIMI_CLI", "kimi"))


def home() -> Path:
    return Path(os.environ.get("KIMI_CODE_HOME") or Path.home() / ".kimi-code")


def ready() -> tuple[bool, str]:
    """Ist die CLI da und angemeldet? -> (bereit, Grund)."""
    if not binary():
        return False, "Kimi Code CLI fehlt (npm install -g @moonshot-ai/kimi-code)"
    creds = home() / "credentials"
    if not creds.is_dir() or not any(creds.iterdir()):
        return False, f"Kimi Code CLI nicht angemeldet: im Container `kimi login` ausführen ({home()})"
    return True, ""


def write_mcp(cwd: Path, zander: dict | None) -> tuple[Path | None, dict]:
    """`.kimi-code/mcp.json` mit Zander (ohne Schlüssel) und die Umgebung mit dem Schlüssel."""
    if not zander:
        return None, {}
    headers = dict(zander.get("headers") or {})
    auth = headers.pop("Authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    entry: dict = {"url": zander["url"], "headers": headers}
    env = {}
    if token:
        entry["bearerTokenEnvVar"] = "ZANDER_MCP_TOKEN"
        env["ZANDER_MCP_TOKEN"] = token
    if headers.get("X-Zander-Agent"):        # für `werkstatt-abgabe` (Abgabe als Ordner)
        env["ZANDER_MCP_AGENT"] = headers["X-Zander-Agent"]
    path = cwd / ".kimi-code" / "mcp.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"mcpServers": {"zander": entry}}, f, indent=2)
    return path, env


def _texts(obj, depth: int = 0) -> tuple[list[str], list[tuple[str, dict]]]:
    """Text und Werkzeugaufrufe aus einem Ereignis von stream-json (Format tolerant gelesen)."""
    texts: list[str] = []
    tools: list[tuple[str, dict]] = []
    if depth > 5:
        return texts, tools
    if isinstance(obj, dict):
        kind = str(obj.get("type") or "")
        fn = obj.get("function")
        if isinstance(fn, dict) and fn.get("name"):   # OpenAI-Form: tool_calls: [{type: function, function: {…}}]
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {"text": args}
            tools.append((str(fn["name"]), args if isinstance(args, dict) else {}))
            return texts, tools
        if kind in ("tool_use", "tool_call", "function_call") or ("name" in obj and ("input" in obj or "arguments" in obj)):
            args = obj.get("input") or obj.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {"text": args}
            tools.append((str(obj.get("name") or obj.get("function", {}).get("name") or "werkzeug"),
                          args if isinstance(args, dict) else {}))
            return texts, tools
        if kind in ("tool_result", "tool"):
            return texts, tools
        if isinstance(obj.get("text"), str) and kind in ("", "text", "output_text"):
            texts.append(obj["text"])
        for key in ("content", "message", "delta", "parts", "tool_calls"):
            if key in obj:
                t, w = _texts(obj[key], depth + 1)
                texts += t
                tools += w
    elif isinstance(obj, list):
        for item in obj:
            t, w = _texts(item, depth + 1)
            texts += t
            tools += w
    elif isinstance(obj, str) and depth > 0:
        texts.append(obj)
    return texts, tools


def parse_line(line: str) -> dict:
    """Eine Zeile stream-json -> {rolle, texte, werkzeuge, fertig, fehler}."""
    try:
        obj = json.loads(line)
    except ValueError:
        return {"rolle": "", "texte": [], "werkzeuge": [], "fertig": False, "fehler": ""}
    if not isinstance(obj, dict):
        return {"rolle": "", "texte": [], "werkzeuge": [], "fertig": False, "fehler": ""}
    if str(obj.get("type") or "").startswith("session."):   # z. B. session.resume_hint: kein Ergebnis
        return {"rolle": "", "texte": [], "werkzeuge": [], "fertig": True, "fehler": ""}
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
    role = str(obj.get("role") or msg.get("role") or "")
    texts, tools = ([], []) if role in ("user", "tool", "system") else _texts(obj)
    error = obj.get("error")
    return {"rolle": role, "texte": [t for t in texts if t.strip()], "werkzeuge": tools,
            "fertig": str(obj.get("type") or "") in ("result", "done", "final"),
            "fehler": (error.get("message") if isinstance(error, dict) else str(error)) if error else ""}


async def run(prompt: str, system_prompt: str, *, cwd: Path, zander_mcp: dict | None, env: dict | None = None,
              model: str | None = None, verbose: bool = True, recorder=None) -> dict:
    """Ein Lauf. -> {final_text, cost_usd, turns, transcript, limit} wie `engine.run_agent`."""
    out = {"final_text": "", "cost_usd": 0.0, "turns": 0, "transcript": [], "limit": ""}
    kimi = binary()
    if not kimi:
        raise RuntimeError("Kimi Code CLI fehlt")
    mcp_path, mcp_env = write_mcp(cwd, zander_mcp)
    full = (f"# Your role and rules\n\n{system_prompt}\n\n# This run\n\n{prompt}\n\n"
            "Zander's tools are available as the MCP server `zander` (e.g. stand_schreiben, datei_ablegen, "
            "erzeugnis_abgeben, programm_abgeben, frage_stellen).")
    args = [kimi, "-p", full, "--output-format", "stream-json"]
    if model:
        args += ["-m", model]
    proc_env = {**os.environ, **(env or {}), **mcp_env, "KIMI_CODE_TRUST_WORKSPACE": "1",
                "KIMI_CODE_HOME": str(home())}
    for key in ("GITHUB_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        proc_env.pop(key, None)                    # nichts davon gehört in Kimis Shell
    proc = await asyncio.create_subprocess_exec(*args, cwd=str(cwd), env=proc_env, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE, limit=4 * 1024 * 1024)
    last_text = ""

    async def read() -> None:
        nonlocal last_text
        assert proc.stdout is not None
        async for raw in proc.stdout:
            event = parse_line(raw.decode("utf-8", "replace").strip())
            for text in event["texte"]:
                out["transcript"].append(text)
                last_text = text
                if verbose:
                    print(text)
                if recorder is not None:
                    recorder._add({"art": "denken", "titel": text.strip().split("\n", 1)[0][:200],
                                   "detail": text[:4000]})
            for name, targs in event["werkzeuge"]:
                out["turns"] += 1
                out["transcript"].append(f"[tool: {name}]")
                if verbose:
                    print(f"  → {name}")
                if recorder is not None:
                    target = targs.get("file_path") or targs.get("path") or targs.get("command") or targs.get("url") or ""
                    recorder._add({"art": "werkzeug", "titel": f"{name} {target}".strip()[:200],
                                   "detail": str(targs)[:600]})
            if event["fehler"] and any(w in event["fehler"].lower() for w in LIMIT_WORDS):
                out["limit"] = f"Kimi: {event['fehler'][:200]}"

    try:
        await asyncio.wait_for(read(), timeout=TIMEOUT_S)
        code = await proc.wait()
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"Kimi Code CLI: Zeitüberschreitung nach {TIMEOUT_S // 60} Minuten (Übergabe)") from None
    except asyncio.CancelledError:          # Neustart (SIGTERM): Kimi beenden, Engine übergibt die Aufträge
        proc.kill()
        raise
    finally:
        if mcp_path is not None:
            mcp_path.unlink(missing_ok=True)
    err = (await proc.stderr.read()).decode("utf-8", "replace") if proc.stderr else ""
    if code != 0:
        low = err.lower()
        if any(w in low for w in LIMIT_WORDS):
            out["limit"] = out["limit"] or f"Kimi: {err.strip()[-200:]}"
        elif not out["limit"]:
            raise RuntimeError(f"Kimi Code CLI beendet mit {code}: {err.strip()[-400:]}")
    out["final_text"] = last_text
    return out
