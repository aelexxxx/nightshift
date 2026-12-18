"""Scheduler daemon: runs every company once per night at NIGHTSHIFT_RUN_AT,
staggered 20 minutes apart. Prefer cron (scripts/cron.example) on servers;
the daemon is the zero-setup alternative.

Mit Zander (Organigramm): die Nachtzeit kommt je Rolle aus Zander (`nacht_um`), Aufträge mit Modus „sofort“
starten innerhalb einer Minute einen Lauf auf Abruf, und neue Agentenrollen werden als Firma angelegt."""

from __future__ import annotations

import asyncio
import os
import time
import traceback
from datetime import date, datetime, timedelta

from . import abnahme, reporting, rollen
from .config import COMPANIES_DIR, TEMPLATE_DIR, Settings, list_companies, load_company
from .engine import run_night
from .tools import code_enabled
from .zander_client import ZanderClient

STAGGER_MIN = 20
POLL_SECONDS = 30
SOFORT_SECONDS = 60
ROLES_SECONDS = 600


def _target_time(settings: Settings, index: int, day: date, at: str | None = None) -> datetime:
    """Startzeit des Nachtlaufs: die Zeit der Rolle aus Zander, sonst NIGHTSHIFT_RUN_AT mit Versatz je Firma."""
    if at:
        hour, minute = (int(x) for x in at.split(":"))
        return datetime.combine(day, datetime.min.time()).replace(hour=hour % 24, minute=minute % 60)
    hour, minute = (int(x) for x in settings.run_at.split(":"))
    return (datetime.combine(day, datetime.min.time())
            .replace(hour=hour, minute=minute)
            + timedelta(minutes=STAGGER_MIN * index))


def sofort_faellig(path, settings: Settings) -> bool:
    """Der freie Arbeiter schaut nur nach. Erst der Lauf beansprucht nach Prüfung aller Budgets."""
    client = ZanderClient.from_env(path.name)
    if client is None or (path / "PAUSED").exists():
        return False
    beat = client.heartbeat("bereit")
    if beat.get("paused"):
        return False
    if beat.get("sofort_auftraege"):
        return True
    if not settings.github_configured:
        return False
    role = client.rolle()
    return bool(code_enabled(settings, role) and role.get("aktiv") is not False and client.sitzungen_offen())


async def _run(path, settings: Settings, modus: str) -> None:
    slug = path.name
    print(f"[{datetime.now():%H:%M}] starting {'on-demand' if modus == 'auftrag' else 'nightly'} run: {slug}")
    try:
        meta = await run_night(path, settings, modus=modus)
        print(f"[{datetime.now():%H:%M}] finished {slug}: {meta}")
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        try:
            reporting.send_alert(settings, load_company(path),
                                 f"Run crashed ({modus}): {e}\n\n{traceback.format_exc()[-3000:]}")
        except Exception:  # noqa: BLE001
            pass


def missed_today(settings: Settings, now: datetime) -> set[tuple[str, str]]:
    """Runs whose slot already passed today when the daemon starts. They are skipped (next run tomorrow), so a
    restart or deploy in the evening does not start every company at once. NIGHTSHIFT_CATCH_UP=1 runs them now."""
    if os.environ.get("NIGHTSHIFT_CATCH_UP", "").strip().lower() in ("1", "true", "ja", "yes"):
        return set()
    today = now.date()
    return {(path.name, today.isoformat()) for index, path in enumerate(list_companies())
            if now >= _target_time(settings, index, today)}


def _bei_stopp_abbrechen() -> None:
    """SIGTERM (Coolify stoppt den Container beim Deploy): den laufenden Lauf abbrechen, damit er seine Aufträge an
    Zander übergibt (Arbeitsstand bleibt), statt nach der Gnadenfrist hart beendet zu werden."""
    import signal
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM,):
        try:
            loop.add_signal_handler(sig, task.cancel)
        except (NotImplementedError, RuntimeError, ValueError):
            pass


async def daemon(settings: Settings) -> None:
    _bei_stopp_abbrechen()
    print(f"nightshift daemon started — nightly runs at {settings.run_at}, "
          f"{STAGGER_MIN} min stagger. Ctrl-C to stop.")
    done: set[tuple[str, str]] = missed_today(settings, datetime.now())
    if done:
        print("today's slot already passed, next run tomorrow: " + ", ".join(sorted(s for s, _ in done)))

    main = ZanderClient.from_env(None)
    # Browser-Abnahme der Werkstatt läuft nebenher, auch während eines Laufs
    pruefer = asyncio.create_task(abnahme.schleife(main)) if main else None  # noqa: F841 – Referenz halten
    roles: list[dict] = []
    roles_at = sofort_at = 0.0
    while True:
        now = datetime.now()
        if main and time.monotonic() - roles_at >= ROLES_SECONDS:
            roles_at = time.monotonic()
            roles = main.rollen() or roles
            for firma in rollen.ensure_companies(roles, COMPANIES_DIR, TEMPLATE_DIR):
                print(f"[{now:%H:%M}] new company from Zander: {firma}")
        for index, path in enumerate(list_companies()):
            slug = path.name
            key = (slug, date.today().isoformat())
            if key in done:
                continue
            target = _target_time(settings, index, date.today(), rollen.night_time(roles, slug))
            if now < target:
                continue
            done.add(key)
            if (path / "journal" / f"{key[1]}.md").exists():
                # heute schon gelaufen (z. B. von Hand mit `nightshift run`): kein zweiter Lauf
                print(f"[{now:%H:%M}] {slug} already ran today, skipping")
                continue
            await _run(path, settings, "nacht")
        if main and time.monotonic() - sofort_at >= SOFORT_SECONDS:
            sofort_at = time.monotonic()
            for path in list_companies():
                if sofort_faellig(path, settings):
                    await _run(path, settings, "auftrag")
        # Forget yesterday's completions
        today = date.today().isoformat()
        done = {k for k in done if k[1] == today}
        await asyncio.sleep(POLL_SECONDS)
