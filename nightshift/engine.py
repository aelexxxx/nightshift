"""The nightly run: assemble context → run the CEO session → reflect → report."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
from datetime import date, datetime
from pathlib import Path

from claude_agent_sdk import AgentDefinition, ClaudeAgentOptions, HookMatcher, query

from . import goals as goals_mod
from . import abschnitte, kimi_cli, pruefung, reporting, rollen, selfopt
from .zander_client import REPORT_NOTE, ZanderClient, load_structured, summary_of, task_result, tasks_block
from .agents import load_subagents
from .config import PROMPTS_DIR, REPO_ROOT, Company, Settings, load_company
from .ledger import Ledger
from .skills import index_block, load_role_skills
from .tools import build_company_mcp_server, code_enabled
from .tools.code_tools import CODE_NOTE


def _load_external_mcp_servers(company: Company) -> dict:
    """Merge repo-level mcp.json with company-level mcp.json (company wins)."""
    servers: dict = {}
    for f in (REPO_ROOT / "mcp.json", company.path / "mcp.json"):
        if f.exists():
            try:
                raw = json.loads(f.read_text(encoding="utf-8"))
                servers.update(raw.get("mcpServers", {}))
            except json.JSONDecodeError as e:
                print(f"[warn] Skipping invalid {f}: {e}")
    servers.pop("_comment", None)
    zander = zander_mcp_server(company.slug)
    if zander and "zander" not in servers:
        servers["zander"] = zander
    elif zander and isinstance(servers.get("zander"), dict):
        # Ein Eintrag aus mcp.json trägt nur den Hauptschlüssel: Fragen müssen vom Konto der Firma kommen, sonst holt
        # niemand Alex' Antwort ab.
        entry = servers["zander"]
        headers = dict(entry.get("headers") or {})
        if "X-Zander-Agent" not in headers and zander["headers"].get("X-Zander-Agent"):
            headers["X-Zander-Agent"] = zander["headers"]["X-Zander-Agent"]
            servers["zander"] = {**entry, "headers": headers}
    return servers


def zander_mcp_server(company_slug: str | None = None) -> dict | None:
    """Zanders MCP-Zugang aus ZANDER_URL/ZANDER_TOKEN, damit auf dem Server keine mcp.json mit Schlüssel nötig ist.
    Mit Firma meldet sich der Zugang als deren Unterkonto (X-Zander-Agent, wie bei Berichten), damit Zander ihre
    eigenen Vorschläge und ihr Projekt kennt."""
    url = os.environ.get("ZANDER_URL", "").strip().rstrip("/")
    token = os.environ.get("ZANDER_TOKEN", "").strip()
    if not url.startswith(("https://", "http://")) or not token:
        return None
    headers = {"Authorization": f"Bearer {token}"}
    client = ZanderClient.from_env(company_slug) if company_slug else None
    if client is not None:
        headers["X-Zander-Agent"] = client.agent
    return {"type": "http", "url": f"{url}/mcp", "headers": headers}


LIMIT_ERRORS = ("rate_limit", "billing_error")
RUN_LIMIT = "Schritt- oder Budgetlimit erreicht"


def hits_limit(message) -> str:
    """Grund, wenn diese Nachricht des Agent SDK zeigt, dass das Modell-Kontingent erschöpft ist, sonst ''."""
    kind = type(message).__name__
    if kind == "RateLimitEvent":
        info = getattr(message, "rate_limit_info", None)
        if getattr(info, "status", "") == "rejected":
            return f"Limit erreicht ({getattr(info, 'rate_limit_type', None) or 'unbekannt'})"
    elif kind == "AssistantMessage" and getattr(message, "error", None) in LIMIT_ERRORS:
        return f"Modellfehler: {message.error}"
    elif kind == "ResultMessage" and getattr(message, "subtype", "") in ("error_max_turns", "error_max_budget_usd"):
        return RUN_LIMIT
    elif kind == "ResultMessage" and getattr(message, "is_error", False):
        text = str(getattr(message, "result", "") or "").lower()
        if getattr(message, "api_error_status", None) == 429 or "limit" in text:
            return "Limit erreicht (Ergebnis)"
    return ""


async def run_agent(prompt: str, options, verbose: bool = True, on_message=None) -> dict:
    """Eine Agent-Sitzung. -> {final_text, cost_usd, turns, transcript, limit}. `limit` ist ein Grund oder ''.
    `on_message(message)`: sieht jede Nachricht mit (z. B. rollen.StepRecorder für Zander)."""
    out = {"final_text": "", "cost_usd": 0.0, "turns": 0, "transcript": [], "limit": ""}
    async for message in query(prompt=prompt, options=options):
        kind = type(message).__name__
        if on_message is not None:
            try:
                on_message(message)
            except Exception as exc:  # noqa: BLE001 – Mitschreiben darf den Lauf nie stören
                print(f"[warn] Schritt nicht mitgeschrieben: {exc}")
        reason = hits_limit(message)
        if reason and not out["limit"]:
            out["limit"] = reason
            if verbose:
                print(f"[limit] {reason}")
        if kind == "AssistantMessage":
            for block in getattr(message, "content", []) or []:
                text = getattr(block, "text", None)
                if text:
                    out["transcript"].append(text)
                    if verbose:
                        print(text)
                name = getattr(block, "name", None)
                if name and not text:
                    out["transcript"].append(f"[tool: {name}]")
                    if verbose:
                        print(f"  → {name}")
        elif kind == "ResultMessage":
            out["error"] = bool(getattr(message, "is_error", False))
            out["final_text"] = getattr(message, "result", "") or ""
            out["cost_usd"] = float(getattr(message, "total_cost_usd", 0) or 0)
            out["turns"] = int(getattr(message, "num_turns", 0) or 0)
    return out


LEBT_SEKUNDEN = 60


async def _lebt(zander, run_id: int, title: str, lauf: asyncio.Task, pausiert: asyncio.Event) -> None:
    """Herzschlag des Laufs: Zander weiß, dass er noch arbeitet. Bei Pause wird nur der Agentenlauf abgebrochen;
    die Engine übergibt seine Aufträge. Bleibt der Herzschlag aus, öffnet stattdessen Zanders Watchdog die Aufträge."""
    while True:
        await asyncio.sleep(LEBT_SEKUNDEN)
        try:
            beat = await asyncio.to_thread(zander.heartbeat, "laeuft", current_task=title, run_id=run_id)
            if beat.get("paused"):
                pausiert.set()
                lauf.cancel()
                return
        except Exception as exc:  # noqa: BLE001 – der Herzschlag darf den Lauf nie stören
            print(f"[warn] Herzschlag: {exc}")


FALLBACK_NOTE = ("\n\nNote: an earlier attempt tonight stopped because the primary model hit its usage limit or a "
                 "transient CLI error. Read STATE.md, today's journal, and any *-uebergabe.md note first and "
                 "continue from there instead of starting over.")


def _email_aktiv(settings: Settings, company: Company) -> bool:
    return bool(company.email.enabled and settings.email_configured)


def _kimi_abo_fallback(settings: Settings, company: Company, role: dict | None, env: dict, options):
    """Besten verfügbaren Ersatz-Zugang nach Kimi-CLI-Ausfall wählen -> (access, options, reflect_env, label) | None."""
    if settings.fallback_ready:
        fb_env = {**env, **settings.fallback_env()}
        return ("kimi", dataclasses.replace(options, model=settings.fallback_model, env=fb_env),
                settings.fallback_env(), f"{settings.fallback_model} (Kimi-API)")
    if settings.subscription or (settings.allow_paid_models and settings.anthropic_api_key):
        model = company.model if str(company.model or "").startswith("claude-") else settings.model
        access = "abo" if settings.subscription else "api"
        return (access, dataclasses.replace(options, model=model, env={**env, **settings.abo_env()}),
                None, f"{model} (Claude-{access})")
    or_model = str(settings.openrouter_model or "")
    if not or_model and role and "/" in str(role.get("modell") or ""):
        or_model = str(role["modell"])
    if settings.openrouter_ready and or_model:
        or_env = {**env, **settings.openrouter_env(or_model)}
        return ("openrouter", dataclasses.replace(options, model=or_model, env=or_env),
                settings.openrouter_env(or_model), f"{or_model} (OpenRouter)")
    return None


def _uebergabe_schreiben(company: Company, stem: str, grund: str, transcript: list[str]) -> Path | None:
    """Sichert den letzten Zwischenstand bei Abbruch/Übergabe lokal, damit der nächste Lauf nahtlos anknüpft."""
    if not transcript and not grund:
        return None
    company.journal.mkdir(parents=True, exist_ok=True)
    path = company.journal / f"{stem}-uebergabe.md"
    tail = [rollen._clean(line, 400) for line in transcript[-15:] if str(line).strip()]
    body = [f"# Übergabe {stem}", "", f"Grund: {rollen._clean(grund, 400)}", ""]
    if tail:
        body += ["## Letzte Schritte vor dem Abbruch", ""] + [f"- {line}" for line in tail] + [""]
    path.write_text("\n".join(body), encoding="utf-8")
    return path


def _system_prompt(settings: Settings, company: Company, ledger: Ledger, role: dict | None = None) -> str:
    base = (PROMPTS_DIR / "ceo.md").read_text(encoding="utf-8")
    standards_file = PROMPTS_DIR / "standards.md"
    if standards_file.exists():
        base += "\n\n" + standards_file.read_text(encoding="utf-8")

    channels = []
    if _email_aktiv(settings, company):
        channels.append(f"email (cap {company.email.daily_cap}/day)")
    if company.twitter.enabled and settings.x_configured:
        channels.append(f"twitter (cap {company.twitter.daily_cap}/day)")
    if company.github and settings.github_configured:
        channels.append("github")

    channel_info = ', '.join(channels) or 'none'
    if not _email_aktiv(settings, company):
        channel_info += ' — no email inbox (do NOT call check_inbox, queue email drafts)'

    profile = f"""
## Company profile (from company.yaml — read-only facts)

- Name: {company.name}
- Mission: {company.mission or '(see IDEA.md)'}
- Autonomy: {company.autonomy} ({'you act directly' if company.autonomy == 'full' else 'outbound messages are queued for human approval'})
- Mode: {company.mode} ({'a personal interest project, not a business: no sales, no outreach, no ads; build, learn, write, and record what you learned' if company.mode == 'interesse' else 'a business: revenue and customers matter'})
- Cold outreach allowed: {'yes' if company.cold_outreach else 'NO — only contact people with an existing relationship, inbound interest, or explicit opt-in'}
- Enabled channels: {channel_info}
- KPIs to track: {', '.join(company.kpis) or 'define sensible KPIs yourself and log them'}
- Owner email (your human): {company.owner_email or settings.owner_email}

## Guardrail status right now

{json.dumps(ledger.status(), indent=2)}
"""

    skills = index_block(load_role_skills(company, role))
    goals = goals_mod.goals_block(company, role=role)
    overrides = ""
    if role and str(role.get("anweisung") or "").strip():
        # Die Rolle aus Zander trägt Auftrag, Arbeitsweise und Gelerntes; lokale Overrides nur ohne Zander
        return base + profile + goals + skills + rollen.role_block(role)
    if company.overrides_file.exists():
        text = company.overrides_file.read_text(encoding="utf-8").strip()
        if text:
            overrides = ("\n## Learned overrides (self-optimized — follow these, "
                         "they encode past lessons)\n\n" + text + "\n")

    return base + profile + goals + skills + overrides


NIGHTLY_PROMPT = """Tonight's run for {name} — {today}.

Follow the Nightly Protocol from your system prompt. In short:
1. Orient: read IDEA.md, STATE.md, memory/ (VOICE.md, AUDIENCE.md, LESSONS.md), \
the last 2 journal entries (plus any *-uebergabe.md handover note), and {inbox_step}. If a github repo \
exists, check open issues.
2. Decide the single highest-leverage objective for tonight, plus at most 2 \
secondary tasks. Write the plan down first.
3. Execute with your subagents and tools. Ship real things.
4. Record: log KPIs, update STATE.md, append memory files as needed, and write \
tonight's journal to journal/{today}.md (create it; format per protocol).
5. Your FINAL message must be the Morning Report (per protocol) — it will be \
emailed to the owner verbatim.
{extra}"""

AUFTRAG_PROMPT = """On-demand run for {name} — {today}, started because the owner asked for this now.

Do only the task(s) below, nothing else from your nightly protocol:
1. Orient briefly: STATE.md and the last journal entry, only as far as the task needs.
2. Do the task with your subagents and tools. Ship a real result (a file in workspace/ or a clear answer).
3. Record: update STATE.md if something changed and write journal/{stem}.md (short).
4. Your FINAL message is the result for the owner: what you did, what came out, what is open.
{extra}"""

AUFTRAG_MAX_TURNS = 40


def _kimi_modell(role: dict) -> str | None:
    """Nur ein Kimi-Modell an die CLI geben (in der Rolle kann noch ein Claude- oder OpenRouter-Modell stehen)."""
    m = str(role.get("modell") or "")
    return m if m.startswith("kimi") else None


def _subagent(description: str, prompt: str, model: str | None):
    """Unteragent aus einer Kindrolle; ein Modell nur, wenn das SDK es kennt (Alias oder claude-…)."""
    if model and (model in ("sonnet", "opus", "haiku", "inherit") or model.startswith("claude-")):
        return AgentDefinition(description=description, prompt=prompt, model=model)
    return AgentDefinition(description=description, prompt=prompt)


async def run_night(company_path: Path, settings: Settings,
                    extra_task: str = "", verbose: bool = True, modus: str = "nacht") -> dict:
    """Execute one run for a company. Returns a result summary.

    modus "nacht": der Nachtlauf (Protokoll, Reflexion, Gelerntes). modus "auftrag": Lauf auf Abruf nur für die
    sofortigen Aufträge aus Zander (oder extra_task), kurz, ohne Reflexion; ohne Auftrag kein Lauf."""
    company = load_company(company_path)
    ledger = Ledger(company)
    today = date.today().isoformat()
    on_demand = modus == "auftrag"
    stem = f"{today}-auftrag-{datetime.now():%H%M%S}" if on_demand else today

    if company.paused:
        return {"skipped": f"{company.slug} is paused (PAUSED file present)."}

    # Zander (optional): Steuerung abholen. Pausiert dort -> kein Lauf; Autonomie dort gesetzt -> gilt für heute.
    zander = ZanderClient.from_env(company.slug)
    zander_tasks: list[dict] = []
    if zander:
        control = zander.heartbeat("bereit", name=f"Nightshift: {company.name}", project=company.name,
                                   autonomy=company.autonomy, meta={"company": company.slug, "mode": company.mode})
        if control.get("paused"):
            return {"skipped": f"{company.slug} is paused in Zander."}
        budget = control.get("budget_usd_tag")
        if budget and float(control.get("verbraucht_usd_tag") or 0) >= float(budget):
            return {"skipped": f"{company.slug}: daily budget set in Zander is used up."}
        if control.get("autonomy") in ("draft", "full"):
            company.autonomy = control["autonomy"]
    role = zander.rolle() if zander else None
    if role is not None:
        if role.get("aktiv") is False:
            return {"skipped": f"{company.slug}: role is inactive in Zander."}
        if role.get("modell"):
            company.model = str(role["modell"])
        if role.get("max_schritte"):
            company.max_turns = max(5, int(float(role["max_schritte"])))
    if on_demand:
        company.max_turns = min(company.max_turns, AUFTRAG_MAX_TURNS)
    use_kimi_cli = role is not None and role.get("ausfuehrer") == "kimi-abo"
    if not settings.allow_paid_models and not use_kimi_cli:
        why = ""
        if (role or {}).get("ausfuehrer") in ("openrouter", "kimi"):
            why = "API-Rolle gesperrt. Bitte Claude oder Kimi Code (Abo) wählen."
        elif not settings.subscription:
            why = "Claude-Abo nicht angemeldet. Der Auftrag bleibt offen."
        if why:
            if zander:
                zander.heartbeat("fehler", current_task=why)
            return {"skipped": f"{company.slug}: {why}"}
    if use_kimi_cli:
        ok, why = kimi_cli.ready()
        if not ok:
            if zander:
                zander.heartbeat("fehler", current_task=why[:200])
            return {"skipped": f"{company.slug}: {why}"}
    if not ledger.budget_ok():
        reporting.send_alert(settings, company,
                             f"Monthly budget exhausted "
                             f"(${ledger.month_spend():.2f}/"
                             f"${company.monthly_budget_usd:.2f}). Run skipped.")
        return {"skipped": f"{company.slug}: monthly budget exhausted."}

    # Ensure expected directories exist
    for d in (company.workspace, company.memory, company.journal, company.outbox,
              company.overrides_file.parent):
        d.mkdir(parents=True, exist_ok=True)

    mcp_servers: dict = {"company": build_company_mcp_server(settings, company, ledger, role=role, zander=zander)}
    mcp_servers.update(_load_external_mcp_servers(company))

    env = {}
    for key in ("GITHUB_TOKEN", "GITHUB_USER"):
        if os.environ.get(key):
            env[key] = os.environ[key]

    if code_enabled(settings, role):
        env.pop("GITHUB_TOKEN", None)   # Code nur über die Werkzeuge mit Leitplanken, nie mit dem Token in Bash
    # Ausführer der Rolle: „kimi“ arbeitet von Anfang an über den Kimi-Zugang (statt nur als Rückfall)
    start_env = {**env, **settings.abo_env()}
    start_model = company.model or settings.model
    if role is not None and role.get("ausfuehrer") == "kimi" and settings.fallback_ready:
        start_env.update(settings.fallback_env())
        start_model = settings.fallback_model
    elif role is not None and role.get("ausfuehrer") == "openrouter" and settings.openrouter_ready:
        start_model = str(role.get("modell") or settings.openrouter_model or "")
        if not start_model:
            return {"skipped": f"{company.slug}: Ausführer openrouter ohne Modell (Rolle: modell)."}
        start_env.update(settings.openrouter_env(start_model))
    # Prüfung je Schritt (check.md): bevor der Agent in einen späteren Schrittordner schreibt
    waechter = pruefung.Schrittpruefung(company.path)
    options = ClaudeAgentOptions(
        system_prompt=_system_prompt(settings, company, ledger, role),
        model=start_model,
        cwd=str(company.path),
        permission_mode="bypassPermissions",
        max_turns=company.max_turns,
        mcp_servers=mcp_servers,
        agents=rollen.merge_subagents(load_subagents(), role, _subagent),
        env=start_env,
        setting_sources=[],
        hooks={"PreToolUse": [HookMatcher(matcher=pruefung.SCHREIBEND, hooks=[waechter.vor_werkzeug])]},
    )

    async def urteil(prompt_text: str) -> str:
        """Urteil für eine Schrittprüfung: derselbe Zugang wie der Lauf, ohne Werkzeuge."""
        pruef = dataclasses.replace(options, system_prompt=pruefung.SYSTEM, max_turns=2, allowed_tools=[],
                                    permission_mode="default", mcp_servers={}, agents=None, hooks=None)
        return (await run_agent(prompt_text, pruef, verbose=False))["final_text"]

    waechter.urteil = urteil

    extra = (f"\nAdditional directive from the owner (do this first): {extra_task}"
             if extra_task else "")
    abschnitt = None
    if zander and ledger.budget_ok():
        # Schon die Abholung beansprucht die verknüpfte Sitzung atomar. Nie mehrere davon reservieren.
        code_rolle = "code" in ((role or {}).get("werkzeuge") or [])
        offen = zander.sitzungen_offen() if code_enabled(settings, role) else []
        zander_tasks = zander.claim_tasks(1 if code_rolle or not role else 5, modus="sofort" if on_demand else None)
        if zander_tasks and (code_rolle or zander_tasks[0].get("sitzung_id")):
            abschnitt = abschnitte.aus_auftrag(zander_tasks[0])
        elif not zander_tasks and offen:
            abschnitt = abschnitte.abholen(zander, role, settings, offen)
        if not abschnitt:
            extra += tasks_block(zander_tasks)
    if on_demand and not zander_tasks and not extra_task and not abschnitt:
        return {"skipped": f"{company.slug}: no on-demand task waiting."}
    if abschnitt:
        extra += abschnitt.prompt()
        # Das SDK erbt die Prozessumgebung. Auch beim Rückfall den Token ausdrücklich überschreiben.
        env["GITHUB_TOKEN"] = start_env["GITHUB_TOKEN"] = ""
        options.disallowed_tools = [
            "mcp__company__repo_klonen", "mcp__company__branch_pushen", "mcp__company__pull_request_oeffnen",
            "mcp__zander__auftraege_abholen", "mcp__zander__auftrag_abschliessen",
            "mcp__zander__abschnitt_beanspruchen", "mcp__zander__sitzung_melden", "mcp__zander__pr_melden",
        ]
    elif code_enabled(settings, role):
        extra += CODE_NOTE.format(repos=", ".join(role.get("repos") or []))
    if zander:
        extra += REPORT_NOTE.format(today=stem)
    hat_arbeit = bool(on_demand or zander_tasks or extra_task or abschnitt)
    fragen_text, drosseln = rollen.offene_fragen_block(role, hat_arbeit=hat_arbeit)
    if fragen_text:
        extra += fragen_text
    if drosseln:
        company.max_turns = min(company.max_turns, rollen.WARTUNGS_MAX_TURNS)
        options = dataclasses.replace(options, max_turns=company.max_turns)
    email_aktiv = _email_aktiv(settings, company)
    inbox_step = ("check_inbox + get_budget_status" if email_aktiv else
                  "get_budget_status (no email inbox is configured for this company — do NOT call check_inbox or "
                  "report it missing; check Zander tools such as auftraege_abholen, stand_lesen, neueste_fakten instead)")
    weekly_file = PROMPTS_DIR / "weekly_review.md"
    if on_demand:
        prompt = AUFTRAG_PROMPT.format(name=company.name, today=today, stem=stem, extra=extra)
    elif goals_mod.is_review_day(company) and weekly_file.exists():
        prompt = weekly_file.read_text(encoding="utf-8").format(
            name=company.name, today=today, inbox_step=inbox_step, extra=extra)
    else:
        prompt = NIGHTLY_PROMPT.format(name=company.name, today=today, inbox_step=inbox_step, extra=extra)

    started = datetime.now()
    started_ts = started.timestamp()
    transcript: list[str] = []
    external_id = f"{company.slug}:{stem}"
    title = f"{'Auftrag' if on_demand else 'Nachtlauf'} {company.name} {today}"
    run_id = None
    if zander:
        run_id = zander.start_run(external_id=external_id, title=title, modus=modus,
                                  meta={"autonomy": company.autonomy, "tasks": [t["id"] for t in zander_tasks],
                                        "rolle": bool(role), "lebt": LEBT_SEKUNDEN})
        zander.heartbeat("laeuft", current_task=title, autonomy=company.autonomy, run_id=run_id)
    recorder = rollen.StepRecorder(zander, run_id)
    waechter.melden = recorder.pruefung
    waechter.quittieren, waechter.run_id = recorder.quittung, run_id
    access = "abo" if settings.subscription else "api"
    reflect_env: dict | None = None
    used_kimi_cli = use_kimi_cli
    pausiert = asyncio.Event()

    async def execute() -> dict:
        nonlocal access, reflect_env, transcript, used_kimi_cli
        if abschnitt:
            await asyncio.to_thread(abschnitt.vorbereiten, company.path, settings, role)
        if use_kimi_cli:   # Kimi Code CLI mit dem Abo; Zander über MCP, keine In-Process-Werkzeuge der Firma
            access = "kimi-abo"
            used_kimi_cli = True
            result = await kimi_cli.run(prompt, options.system_prompt, cwd=company.path,
                                        zander_mcp=zander_mcp_server(company.slug), env=env,
                                        model=_kimi_modell(role), verbose=verbose, recorder=recorder,
                                        weitere=kimi_cli.firmen_server(company.path))
            transcript += result["transcript"]
            grund = result.get("limit") or result.get("transient_error") or ""
            if grund and grund != RUN_LIMIT:
                fb = _kimi_abo_fallback(settings, company, role, env, options)
                if fb is not None:
                    fb_access, fb_options, fb_reflect, fb_label = fb
                    print(f"[fallback] {grund} → weiter mit {fb_label}")
                    transcript.append(f"[fallback: {grund} → {fb_label}]")
                    prev_turns = int(result.get("turns") or 0)
                    result = await run_agent(prompt + FALLBACK_NOTE, fb_options, verbose, on_message=recorder)
                    transcript += result["transcript"]
                    result["turns"] = int(result.get("turns") or 0) + prev_turns
                    access, reflect_env, used_kimi_cli = fb_access, fb_reflect, False
            return result
        result = await run_agent(prompt, options, verbose, on_message=recorder)
        transcript += result["transcript"]
        if result["limit"] and result["limit"] != RUN_LIMIT and settings.fallback_ready:
            # Abo-Limit erreicht: dieselbe Nacht über Kimi fortsetzen
            print(f"[fallback] {result['limit']} → weiter mit {settings.fallback_model} (Kimi)")
            transcript.append(f"[fallback: {result['limit']} → {settings.fallback_model}]")
            fallback_env = {**env, **settings.fallback_env()}
            fallback = dataclasses.replace(options, model=settings.fallback_model, env=fallback_env)
            first_cost = result["cost_usd"] if not settings.subscription else 0.0
            result = await run_agent(prompt + FALLBACK_NOTE, fallback, verbose, on_message=recorder)
            transcript += result["transcript"]
            result["cost_usd"] += first_cost
            access, reflect_env = "kimi", settings.fallback_env()
        return result

    cost_usd = 0.0
    lauf = asyncio.create_task(execute())
    ping = asyncio.create_task(_lebt(zander, run_id, title, lauf, pausiert)) if zander and run_id else None
    try:
        result = await lauf
        # Auch eine abgelehnte Abgabe hat Modellbudget verbraucht.
        equivalent = result["cost_usd"]
        cost_usd = 0.0 if access == "abo" else equivalent
        ledger.record_cost(cost_usd)
        if result["limit"]:
            raise RuntimeError(f"{result['limit']} (Limit erreicht, Übergabe)")
        if result.get("transient_error"):
            raise RuntimeError(f"{result['transient_error']} (CLI-Ausfall, Übergabe)")
        if not used_kimi_cli:
            await waechter.am_ende()
        if abschnitt:
            if waechter.halt:
                zander.sitzung_melden(abschnitt.id, "ruht", grund=waechter.halt[:500])
            else:
                if result.get("error"):
                    raise RuntimeError("Modell hat die Abschnitt-Arbeit abgebrochen")
                pr = await asyncio.to_thread(abschnitt.liefern, company.path, settings.github_token, result["final_text"])
                protokoll = result["final_text"].rsplit("PR-BEREIT:", 1)[0].strip()
                # Die Meldung per ID ist idempotent. Bei verlorener Antwort nur sie wiederholen, nie den Push.
                for _ in range(2):
                    if zander.sitzung_melden(abschnitt.id, "fertig", pr=pr, protokoll=protokoll) is not None:
                        break
                else:
                    raise RuntimeError(f"Zander hat die PR-Meldung nicht bestätigt: {pr}")
                result["final_text"] = f"{pr}\n\n{protokoll}"
    except (Exception, asyncio.CancelledError) as exc:
        if ping:
            ping.cancel()
        abbruch = isinstance(exc, asyncio.CancelledError)
        pause = abbruch and pausiert.is_set()
        neustart = abbruch and not pause   # SIGTERM beim Deploy: sauber übergeben
        uebergabe = pause or neustart
        if pause:
            exc = RuntimeError("In Zander angehalten (Übergabe)")
        elif neustart:
            exc = RuntimeError("Nightshift wird neu gestartet (Übergabe)")
        recorder.result(f"{'Übergeben' if uebergabe else 'Abgebrochen'}: {type(exc).__name__}: {exc}",
                        error=not uebergabe)
        # Am Limit, bei Pause, Neustart und transienten CLI-Ausfällen: Übergabe mit Zwischenstand statt Kontextverlust
        text = str(exc).lower()
        limit = uebergabe or any(w in text for w in ("limit", "zeitüberschreitung", "übergabe",
                                                     "prompt turn ended", "failed to run prompt"))
        if transcript or limit:
            _uebergabe_schreiben(company, stem, f"{type(exc).__name__}: {exc}", transcript)
        if zander:  # Zander erfährt vom Abbruch; Übergaben sind keine Fehlerläufe
            zander.report(run_id=run_id, external_id=external_id,
                          status="uebersprungen" if uebergabe else "fehler", title=title,
                          summary=f"{'Übergeben' if uebergabe else 'Abgebrochen'}: {type(exc).__name__}: {exc}"[:600],
                          report="\n\n".join(transcript)[-20000:], meta={"company": company.slug}, cost_usd=cost_usd,
                          struktur={"betrieb": {"zugang": access, **({} if uebergabe else {
                              "fehler": f"{type(exc).__name__}: {exc}"[:300]})}})
            if abschnitt:
                zander.sitzung_melden(abschnitt.id, "ruht" if limit else "fehler", grund=rollen._clean(str(exc), 500))
            for t in zander_tasks:
                zander.task_done(t["id"], status="abgebrochen" if uebergabe else "fehler",
                                 result=f"Lauf abgebrochen: {type(exc).__name__}: {exc}"[:600],
                                 run_id=run_id, uebergabe=limit)
            uploads = rollen.collect_artifacts(company, rollen.changed_workspace(company, started_ts))
            if uploads:
                zander.artefakte(run_id, uploads)
            zander.heartbeat("bereit" if uebergabe else "fehler", current_task="")
        if pause:
            return {"skipped": f"{company.slug} is paused in Zander; run handed over."}
        raise

    if ping:
        ping.cancel()
    halt = waechter.halt   # eine Prüfung ist durchgefallen: der Lauf wartet auf Alex' Antwort
    final_text, num_turns = result["final_text"], result["turns"]

    # Raw transcript for debugging
    raw_dir = company.journal / "raw"
    raw_dir.mkdir(exist_ok=True)
    (raw_dir / f"{stem}.log").write_text("\n\n".join(transcript), encoding="utf-8")
    recorder.result(final_text or "(keine Schlussnachricht)")

    # Guarantee a journal entry exists even if the agent failed to write one
    journal_file = company.journal / f"{stem}.md"
    if not journal_file.exists():
        journal_file.write_text(
            f"# {stem} (engine fallback)\n\nThe agent did not write a journal "
            f"entry. Final message:\n\n{final_text}\n", encoding="utf-8")

    # Self-optimization pass (separate cheap call, no tools) – nur nachts; das Gelernte geht an die Rolle in Zander
    # Die Selbstbewertung läuft beim selben Zugang wie der Lauf, nie ungefragt über das Claude-Abo
    if on_demand:
        reflection = {}
    elif used_kimi_cli:
        reflection = await selfopt.reflect(settings, company, journal_file, kimi=True, role=role)
    elif settings.allow_paid_models and start_env.get("ANTHROPIC_BASE_URL") and reflect_env is None:
        reflection = await selfopt.reflect(settings, company, journal_file, env=start_env, model=start_model, role=role)
    else:
        reflection = await selfopt.reflect(settings, company, journal_file, env=reflect_env, role=role)
    if zander and role is not None and str(reflection.get("overrides_md") or "").strip():
        zander.gelernt(str(reflection["overrides_md"]))

    duration_min = (datetime.now() - started).total_seconds() / 60
    run_meta = {
        "company": company.slug,
        "date": today,
        "modus": modus,
        "cost_usd": round(cost_usd, 4),
        "turns": num_turns,
        "duration_min": round(duration_min, 1),
        "grade": reflection.get("grade"),
        "zugang": access,
        "gegenwert_usd": round(equivalent, 4) if access == "abo" else None,
        "ledger": ledger.status(),
    }
    if halt:
        run_meta["angehalten"] = halt

    reporting.send_morning_report(settings, company, final_text, run_meta, reflection)
    if zander:
        struktur = load_structured(company.journal, stem)
        # Kennzahlen von heute aus kpis.csv mitgeben (Zander rechnet daraus den Fortschritt der Ziele)
        todays = {k: v for k, (v, day) in goals_mod.latest_kpis(company).items() if day == today}
        if todays:
            struktur["kennzahlen"] = {**todays, **(struktur.get("kennzahlen") or {})}
        struktur["betrieb"] = {**(struktur.get("betrieb") or {}),
                               **{k: run_meta[k] for k in ("zugang", "turns", "duration_min", "cost_usd",
                                                           "gegenwert_usd") if run_meta.get(k) is not None}}
        summary = (f"Angehalten: {halt}. " if halt else "") + summary_of(final_text, reflection)
        zander.report(run_id=run_id, external_id=external_id, status="uebersprungen" if halt else "fertig",
                      title=title, summary=summary, report=final_text, cost_usd=cost_usd,
                      turns=num_turns, grade=reflection.get("grade"), meta=run_meta, struktur=struktur)
        for t in zander_tasks:
            if halt:   # weiter im nächsten Lauf, sobald Alex geantwortet hat
                zander.task_done(t["id"], status="abgebrochen", result=f"Angehalten: {halt}"[:600], run_id=run_id,
                                 uebergabe=True)
                continue
            done = (final_text or "")[:4000] if on_demand or abschnitt else "Im Nachtlauf bearbeitet, Ergebnis im Bericht."
            zander.task_done(t["id"], result=task_result(t, struktur, done), run_id=run_id)
        named = list(struktur.get("artefakte") or [])
        seen = {str(a.get("pfad") or "").lstrip("/") for a in named if isinstance(a, dict)}
        named += [f for f in rollen.changed_workspace(company, started_ts) if f["pfad"] not in seen]
        uploads = rollen.collect_artifacts(company, named)
        if uploads:
            zander.artefakte(run_id, uploads)
        if role is not None and not role.get("ziele"):
            local = goals_mod.active_goals(goals_mod.load_goals(company))
            if local:
                zander.ziele(rollen.goals_payload(local))
        rollen.mirror(zander, company)
        zander.heartbeat("bereit", current_task="")
    return run_meta
