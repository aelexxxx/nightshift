"""nightshift CLI.

  nightshift new <slug> --name "..." --mission "..."   scaffold a company
  nightshift run <slug> [--task "..."]                 run one night now
  nightshift daemon                                    schedule all companies nightly
  nightshift list                                      companies + status
  nightshift status <slug>                             ledger/budget detail
  nightshift pause <slug> | resume <slug>              kill switch
  nightshift doctor                                    check config & prerequisites
  nightshift video-analyse <datei> [--proxy]            ffprobe, Szenen, Lautheit und Takt
  nightshift video-render <plan.json> [--upload]        schnittplan/v1 zu MP4, ASS und JPEG
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
from pathlib import Path

from .config import (COMPANIES_DIR, TEMPLATE_DIR, list_companies, load_company,
                     load_settings)
from .ledger import Ledger


def cmd_new(args) -> int:
    slug = args.slug.strip().lower().replace(" ", "-")
    dest = COMPANIES_DIR / slug
    if dest.exists():
        print(f"companies/{slug} already exists.")
        return 1
    shutil.copytree(TEMPLATE_DIR, dest)
    yaml_file = dest / "company.yaml"
    text = yaml_file.read_text(encoding="utf-8")
    text = text.replace("name: My Company", f"name: {args.name or slug}")
    if args.mission:
        text = text.replace("mission: >\n  Describe the business",
                            f"mission: >\n  {args.mission}")
    yaml_file.write_text(text, encoding="utf-8")
    print(f"Created companies/{slug}/")
    print("Next steps:")
    print(f"  1. Edit companies/{slug}/company.yaml  (channels, caps, budget)")
    print(f"  2. Fill  companies/{slug}/IDEA.md      (the business brief — be specific)")
    print(f"  3. Fill  companies/{slug}/memory/VOICE.md (brand voice — avoids generic output)")
    print(f"  4. Test: nightshift run {slug}")
    return 0


def cmd_run(args) -> int:
    from .engine import run_night
    settings = load_settings()
    if not settings.has_model_auth:
        print("No subscription ready. Set CLAUDE_CODE_OAUTH_TOKEN or log in to Kimi Code for kimi-abo roles.")
        return 1
    path = COMPANIES_DIR / args.slug
    if not (path / "company.yaml").exists():
        print(f"Unknown company: {args.slug}")
        return 1
    meta = asyncio.run(run_night(path, settings, extra_task=args.task or ""))
    print(json.dumps(meta, indent=2))
    return 0


def cmd_daemon(_args) -> int:
    from .scheduler import daemon
    settings = load_settings()
    if not settings.has_model_auth:
        print("No subscription ready. Set CLAUDE_CODE_OAUTH_TOKEN or log in to Kimi Code for kimi-abo roles.")
        return 1
    try:
        asyncio.run(daemon(settings))
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\ndaemon stopped (Aufträge übergeben).")
    return 0


def cmd_list(_args) -> int:
    companies = list_companies()
    if not companies:
        print("No companies yet. Create one: nightshift new <slug> --name '...'")
        return 0
    for path in companies:
        c = load_company(path)
        ledger = Ledger(c)
        state = "PAUSED" if c.paused else "active"
        print(f"{c.slug:24} {state:7} "
              f"${ledger.month_spend():6.2f}/${c.monthly_budget_usd:<6.2f} "
              f"autonomy={c.autonomy}")
    return 0


def cmd_status(args) -> int:
    path = COMPANIES_DIR / args.slug
    c = load_company(path)
    print(json.dumps(Ledger(c).status(), indent=2))
    latest = sorted(c.journal.glob("*.md"))
    if latest:
        print(f"\nLatest journal: {latest[-1]}")
    return 0


def cmd_pause(args) -> int:
    (COMPANIES_DIR / args.slug / "PAUSED").touch()
    print(f"{args.slug} paused. Resume with: nightshift resume {args.slug}")
    return 0


def cmd_resume(args) -> int:
    f = COMPANIES_DIR / args.slug / "PAUSED"
    f.unlink(missing_ok=True)
    print(f"{args.slug} resumed.")
    return 0


def cmd_skills(_args) -> int:
    from .skills import load_skills
    skills = load_skills("all")
    if not skills:
        print("No skills found in skills/.")
        return 0
    for s in skills:
        print(f"{s.name:20} {s.description[:90]}")
    print(f"\n{len(skills)} skills. Link per company via 'skills:' in company.yaml "
          f"(default: all).")
    return 0


def cmd_goals(args) -> int:
    from .goals import goals_block, is_review_day
    c = load_company(COMPANIES_DIR / args.slug)
    block = goals_block(c)
    print(block.strip() or "No goals.yaml — copy the template from "
                           "companies/_template/goals.yaml")
    if block:
        print(f"\nWeekly review night: "
              f"{'today' if is_review_day(c) else 'per goals.yaml review_day'}")
    return 0


def cmd_doctor(_args) -> int:
    settings = load_settings()
    if settings.harness == "claude-agent-sdk":
        harness_ok = bool(settings.anthropic_api_key or settings.claude_oauth_token)
    elif settings.harness == "kimi":
        harness_ok = bool(settings.kimi_api_token)
    else:
        harness_ok = False
    if not settings.allow_paid_models:
        harness_ok = settings.has_model_auth
    checks = [
        ("Subscription ready" if not settings.allow_paid_models else "Model auth (matches selected harness)", harness_ok),
        (f"Harness '{settings.harness}' supported", settings.harness in ("claude-agent-sdk", "kimi")),
        ("Node.js ≥ 18 (required by the Agent SDK runtime)",
         shutil.which("node") is not None),
        ("Paid model routes disabled", not settings.allow_paid_models),
        ("Owner email set", bool(settings.owner_email)),
        ("Email channel (SMTP)", settings.email_configured),
        ("Email inbox (IMAP)", settings.imap_configured),
        ("X / Twitter credentials", settings.x_configured),
        ("GitHub token", settings.github_configured),
        ("Company template present", TEMPLATE_DIR.exists()),
    ]
    ok = True
    for label, passed in checks:
        print(f"  {'✓' if passed else '✗'}  {label}")
        if label.startswith(("Subscription ready", "Model auth", "Harness", "Node.js", "Company template")) and not passed:
            ok = False
    print("\nRequired checks passed." if ok
          else "\nFix the ✗ items marked required (model auth, harness, Node.js, template).")
    print("Channels that are not configured are simply disabled for agents.")
    return 0 if ok else 1


def cmd_video_analyse(args) -> int:
    from .video_analyse import analysiere_video
    try:
        result = analysiere_video(Path(args.datei).resolve(), mit_proxy=args.proxy)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Videoanalyse fehlgeschlagen: {exc}", file=sys.stderr)
        return 1


def cmd_video_render(args) -> int:
    from .video_render import rendere_schnittplan
    from .zander_client import ZanderClient, video_ergebnis_hochladen
    try:
        if not 1 <= args.timeout <= 600:
            raise ValueError("timeout muss zwischen 1 und 600 Sekunden liegen")
        plan = Path(args.plan).resolve()
        root = Path(args.arbeitsordner).resolve() if args.arbeitsordner else plan.parent
        result = rendere_schnittplan(plan, arbeitsordner=root, ausgabe_pfad=args.ausgabe, timeout_s=args.timeout)
        if args.upload:
            client = ZanderClient.from_env(args.firma or None)
            if client is None:
                raise RuntimeError("Für --upload werden ZANDER_URL und ZANDER_TOKEN benötigt")
            result["uploads"] = video_ergebnis_hochladen(
                client, result, root, run_id=int(args.run_id) or None)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Video-Render fehlgeschlagen: {exc}", file=sys.stderr)
        return 1


def main() -> None:
    p = argparse.ArgumentParser(prog="nightshift",
                                description="Self-hosted autonomous company operator.")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("new", help="scaffold a new company")
    s.add_argument("slug")
    s.add_argument("--name", default="")
    s.add_argument("--mission", default="")
    s.set_defaults(func=cmd_new)

    s = sub.add_parser("run", help="run one night now for a company")
    s.add_argument("slug")
    s.add_argument("--task", default="", help="extra directive for tonight")
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("daemon", help="run all companies nightly")
    s.set_defaults(func=cmd_daemon)

    s = sub.add_parser("list", help="list companies")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("status", help="ledger status for a company")
    s.add_argument("slug")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("pause", help="pause a company (kill switch)")
    s.add_argument("slug")
    s.set_defaults(func=cmd_pause)

    s = sub.add_parser("resume", help="resume a paused company")
    s.add_argument("slug")
    s.set_defaults(func=cmd_resume)

    s = sub.add_parser("skills", help="list the skills library")
    s.set_defaults(func=cmd_skills)

    s = sub.add_parser("goals", help="goal progress for a company")
    s.add_argument("slug")
    s.set_defaults(func=cmd_goals)

    s = sub.add_parser("doctor", help="check configuration")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("video-analyse", help="analyze video metadata, scenes, loudness and tempo")
    s.add_argument("datei")
    s.add_argument("--proxy", action="store_true", help="create a 480p MP4 proxy (max. 12 MB)")
    s.set_defaults(func=cmd_video_analyse)

    s = sub.add_parser("video-render", help="render a schnittplan/v1 JSON to MP4, ASS and JPEG")
    s.add_argument("plan")
    s.add_argument("--arbeitsordner", default="", help="company folder containing plan and all sources")
    s.add_argument("--ausgabe", default=None, help="output MP4 inside the company folder")
    s.add_argument("--timeout", type=int, default=600, help="hard timeout in seconds (max. 600)")
    s.add_argument("--upload", action="store_true", help="stream MP4 and JPEG to Zander artifacts")
    s.add_argument("--firma", default="", help="company slug for the Zander sub-account")
    s.add_argument("--run-id", type=int, default=0, help="optional Zander run id")
    s.set_defaults(func=cmd_video_render)

    args = p.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
