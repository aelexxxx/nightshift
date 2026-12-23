"""Ausführer „kimi-abo“: ein Lauf über die Kimi Code CLI mit Alex' Kimi-Abo statt über das Claude Agent SDK.

- Anmelden einmal im Container: `kimi login` (Gerätecode, RFC 8628). Die Anmeldung liegt unter `KIMI_CODE_HOME`
  (Vorgabe `/data/kimi-code`, auf dem dauerhaften Volume).
- Aufruf: `kimi -p <prompt> --output-format stream-json` im Firmenordner. Ohne Rückfragen erlaubt die CLI dabei
  Dateiarbeit und Shell; `deny`-Regeln aus ihrer config.toml gelten weiter.
- Zander als MCP-Server über `.kimi-code/mcp.json` im Firmenordner, mit dem Unterkonto der Firma als
  `X-Zander-Agent`. Der Schlüssel steht nicht in der Datei, sondern in einer Umgebungsvariable (`bearerTokenEnvVar`);
  die Datei wird nach dem Lauf gelöscht.
- Die Werkzeuge der Firma (Kassenbuch, E-Mail, X, GitHub-Lesen) kommen als zweiter MCP-Server `company`
  (`nightshift/firmen_mcp.py`, stdio) mit denselben Leitplanken wie im Agent SDK.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

TIMEOUT_S = 45 * 60
RETRY_DELAY_S = 5.0
LIMIT_WORDS = ("rate limit", "rate_limit", "429", "quota", "usage limit", "limit reached", "insufficient balance")
TRANSIENT_WORDS = (
    "failed to run prompt",
    "prompt turn ended with reason: failed",
    "502",
    "503",
    "504",
    "overloaded",
    "connection reset",
    "econnreset",
    "temporarily unavailable",
    "service unavailable",
    "bad gateway",
    "internal server error",
    "retiring",
)
RETRY_NOTE = ("\n\nNote: the previous Kimi Code CLI turn stopped with a transient error. "
              "Read STATE.md and today's journal first and continue from where you left off instead of starting over.")


def is_transient_error(text: str) -> bool:
    low = (text or "").lower()
    return any(w in low for w in TRANSIENT_WORDS)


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


def firmen_server(ordner: Path) -> dict:
    return {"company": {"command": sys.executable, "args": ["-m", "nightshift.firmen_mcp", "--ordner", str(ordner)]}}


def write_mcp(cwd: Path, zander: dict | None, weitere: dict | None = None) -> tuple[Path | None, dict]:
    """`.kimi-code/mcp.json` mit Zander (ohne Schlüssel) und weiteren Servern; die Umgebung mit dem Schlüssel."""
    if not zander:
        if not weitere:
            return None, {}
        return _schreiben(cwd, dict(weitere)), {}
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
    return _schreiben(cwd, {"zander": entry, **(weitere or {})}), env


def _schreiben(cwd: Path, servers: dict) -> Path:
    path = cwd / ".kimi-code" / "mcp.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"mcpServers": servers}, f, indent=2)
    return path


def _texts(obj, depth: int = 0) -> tuple[list[str], list[tuple[str, dict, str]]]:
    """Text und Werkzeugaufrufe (Name, Argumente, Aufruf-ID oder '') aus einem Ereignis von stream-json (Format
    tolerant gelesen)."""
    texts: list[str] = []
    tools: list[tuple[str, dict, str]] = []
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
            tools.append((str(fn["name"]), args if isinstance(args, dict) else {}, str(obj.get("id") or "")))
            return texts, tools
        if kind in ("tool_use", "tool_call", "function_call") or ("name" in obj and ("input" in obj or "arguments" in obj)):
            args = obj.get("input") or obj.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {"text": args}
            tools.append((str(obj.get("name") or obj.get("function", {}).get("name") or "werkzeug"),
                          args if isinstance(args, dict) else {}, str(obj.get("id") or "")))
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


def _results(obj, role: str) -> list[tuple[str, object, bool]]:
    """Werkzeug-Ergebnisse (Aufruf-ID, Inhalt, Fehler): OpenAI-Form `{role: tool, tool_call_id, content}` oder
    Blöcke `{type: tool_result, tool_use_id, content, is_error}`. Ohne ID nichts."""
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
    if role == "tool":
        call_id = obj.get("tool_call_id") or msg.get("tool_call_id") or obj.get("tool_use_id")
        content = obj.get("content") if "content" in obj else msg.get("content")
        error = obj.get("is_error") or msg.get("is_error")
        return [(str(call_id), content, bool(error))] if call_id else []
    out = []
    for blocks in (obj.get("content"), msg.get("content")):
        for b in blocks if isinstance(blocks, list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id"):
                out.append((str(b["tool_use_id"]), b.get("content"), bool(b.get("is_error"))))
    return out


def parse_line(line: str) -> dict:
    """Eine Zeile stream-json -> {rolle, texte, werkzeuge: [(name, args, id)], ergebnisse: [(id, inhalt, fehler)],
    fertig, fehler}."""
    leer = {"rolle": "", "texte": [], "werkzeuge": [], "ergebnisse": [], "fertig": False, "fehler": ""}
    try:
        obj = json.loads(line)
    except ValueError:
        return leer
    if not isinstance(obj, dict):
        return leer
    if str(obj.get("type") or "").startswith("session."):   # z. B. session.resume_hint: kein Ergebnis
        return {**leer, "fertig": True}
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
    role = str(obj.get("role") or msg.get("role") or "")
    texts, tools = ([], []) if role in ("user", "tool", "system") else _texts(obj)
    error = obj.get("error")
    return {"rolle": role, "texte": [t for t in texts if t.strip()], "werkzeuge": tools,
            "ergebnisse": _results(obj, role),
            "fertig": str(obj.get("type") or "") in ("result", "done", "final"),
            "fehler": (error.get("message") if isinstance(error, dict) else str(error)) if error else ""}


async def _run_once(full: str, *, kimi: str, cwd: Path, zander_mcp: dict | None, env: dict | None = None,
                    model: str | None = None, verbose: bool = True, recorder=None,
                    weitere: dict | None = None) -> dict:
    """Einzelner Kimi-CLI-Aufruf. -> {final_text, cost_usd, turns, transcript, limit, transient_error}."""
    out = {"final_text": "", "cost_usd": 0.0, "turns": 0, "transcript": [], "limit": "", "transient_error": ""}
    mcp_path, mcp_env = write_mcp(cwd, zander_mcp, weitere)
    args = [kimi, "-p", full, "--output-format", "stream-json"]
    if model:
        args += ["-m", model]
    proc_env = {**os.environ, **(env or {}), **mcp_env, "KIMI_CODE_TRUST_WORKSPACE": "1",
                "KIMI_CODE_HOME": str(home())}
    from .config import MODEL_API_ENV
    for key in ("GITHUB_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", *MODEL_API_ENV):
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
                    recorder.denken(text)
            for name, targs, call_id in event["werkzeuge"]:
                out["turns"] += 1
                out["transcript"].append(f"[tool: {name}]")
                if verbose:
                    print(f"  → {name}")
                if recorder is not None:
                    recorder.werkzeug(name, targs, tool_use_id=call_id)
            for call_id, inhalt, fehler in event["ergebnisse"]:
                if recorder is not None:          # Ausgabe nur an Zander (gekürzt, ohne Geheimnisse), nie ins Protokoll
                    recorder.ausgabe(call_id, inhalt, fehler=fehler)
            if event["fehler"]:
                low_err = event["fehler"].lower()
                if any(w in low_err for w in LIMIT_WORDS):
                    out["limit"] = f"Kimi: {event['fehler'][:200]}"
                elif is_transient_error(event["fehler"]) and not out["transient_error"]:
                    out["transient_error"] = f"Kimi: {event['fehler'][:200]}"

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
        elif is_transient_error(err):
            out["transient_error"] = out["transient_error"] or f"Kimi: {err.strip()[-260:]}"
        elif not out["limit"] and not out["transient_error"]:
            raise RuntimeError(f"Kimi Code CLI beendet mit {code}: {err.strip()[-400:]}")
    out["final_text"] = last_text
    return out


async def run(prompt: str, system_prompt: str, *, cwd: Path, zander_mcp: dict | None, env: dict | None = None,
              model: str | None = None, verbose: bool = True, recorder=None, weitere: dict | None = None,
              retries: int = 1, retry_delay_s: float = RETRY_DELAY_S) -> dict:
    """Ein Lauf. -> {final_text, cost_usd, turns, transcript, limit, transient_error} wie `engine.run_agent`."""
    kimi = binary()
    if not kimi:
        raise RuntimeError("Kimi Code CLI fehlt")
    base = (f"# Your role and rules\n\n{system_prompt}\n\n# This run\n\n{prompt}\n\n"
            "Zander's tools are available as the MCP server `zander` (e.g. stand_schreiben, datei_ablegen, "
            "erzeugnis_abgeben, programm_abgeben, frage_stellen). frage_stellen always gets a `kategorie` "
            "(persoenlich, geld, zugang, aussen, richtung: only then it is for the owner); if Zander answers "
            "`an: \"rolle\"` the question is your own work: decide it yourself and note it with stand_schreiben."
            + (" Your company's tools (ledger, mail, ...) are the MCP server `company`; subagents mentioned in your "
               "rules do not exist here, do that work yourself." if weitere and "company" in weitere else ""))
    transcript: list[str] = []
    total_turns = 0
    total_cost = 0.0
    last_text = ""
    attempts = max(1, int(retries) + 1)
    out: dict = {"final_text": "", "cost_usd": 0.0, "turns": 0, "transcript": [], "limit": "", "transient_error": ""}
    for attempt in range(attempts):
        full = base if attempt == 0 else base + RETRY_NOTE
        out = await _run_once(full, kimi=kimi, cwd=cwd, zander_mcp=zander_mcp, env=env, model=model,
                              verbose=verbose, recorder=recorder, weitere=weitere)
        transcript.extend(out["transcript"])
        total_turns += out["turns"]
        total_cost += out["cost_usd"]
        if out["final_text"]:
            last_text = out["final_text"]
        if not out["transient_error"] or out["limit"] or attempt + 1 >= attempts:
            break
        msg = f"[retry] Kimi CLI transienter Fehler ({out['transient_error']}); neuer Versuch {attempt + 2}/{attempts}"
        transcript.append(msg)
        if verbose:
            print(msg)
        if retry_delay_s > 0:
            await asyncio.sleep(retry_delay_s)
    out["transcript"] = transcript
    out["turns"] = total_turns
    out["cost_usd"] = total_cost
    out["final_text"] = out["final_text"] or last_text
    return out
