# nightshift

A self-hosted autonomous company operator, inspired by [Polsia](https://polsia.com):
every night an AI CEO wakes up, reads the state of your business, decides what
matters most, delegates to specialist agents (engineering, marketing, growth,
research), does real work through real channels — email, X/Twitter, GitHub,
any MCP server — learns from its own performance, and emails you a morning
report.

Unlike the hosted platforms there is no subscription and no per-seat fee.
Your only running cost is model usage (API tokens, or nothing extra on a
Claude Pro/Max subscription). Everything lives in plain files on your machine:
prompts, memory, journals, ledgers — all inspectable, all yours.

```
                        ┌──────────────────────────────┐
  02:00 nightly         │  CEO agent (Claude Agent SDK) │
  scheduler ──────────▶ │  orient → plan → execute →    │──▶ morning report
                        │  record → report              │      (email)
                        └──────┬───────────┬───────────┘
               Task tool       │           │  company MCP tools
        ┌──────────┬───────────┼─────┐     │  + your mcp.json servers
        ▼          ▼           ▼     ▼     ▼
   engineering  marketing   growth  research   email · X · GitHub · Stripe · …
        │          │           │     │
        └──────────┴───── writes to ┴──────────────┐
                                                   ▼
                    companies/<slug>/  (STATE.md, memory/, journal/, kpis.csv)
                                                   │
                     reflection pass (self-optimization) ──▶ prompt_overrides/
```

## How it stays sane (the guardrail layer)

Autonomy is enforced in *code*, not by trusting prompts:

- **Monthly model budget** per company; runs are skipped when it's exhausted.
- **Daily caps** for emails and tweets, checked inside the tools.
- **Suppression list**: one opt-out and an address can never be emailed again.
- **Autonomy modes**: `full` (sends directly) or `draft` (everything outbound
  waits in `outbox/pending/` for your approval). New companies start in `draft`.
- **Company mode**: `firma` (a business) or `interesse` (a personal interest
  project: build, learn, write; no sales or outreach).
- **Kill switch**: `nightshift pause <slug>` (or drop a `PAUSED` file).
- **Audit trail**: every send/post is logged to `outbox/`, every run to
  `journal/`, every dollar to `ledger.json`.

## Quickstart

Prerequisites: Python ≥ 3.10, Node.js ≥ 18 (the Agent SDK runtime uses it).

```bash
git clone <this repo> && cd nightshift
python -m venv .venv && source .venv/bin/activate
pip install -e .

cp .env.example .env        # fill in what you have (see below)
nightshift doctor           # verify

nightshift new acme --name "Acme Tools" --mission "CLI tools for indie devs"
# → edit companies/acme/IDEA.md        (the business brief — be specific!)
# → edit companies/acme/memory/VOICE.md (brand voice — this kills generic output)
# → check companies/acme/company.yaml   (caps, budget, autonomy)

nightshift run acme         # one supervised night, watch it work
nightshift daemon           # then let it run every night
```

New companies start with `autonomy: draft`: review `outbox/pending/` each
morning and switch to `full` in company.yaml (or from Zander) once you trust its
taste.

### Model auth (pick one)

- **API key** (pay per token): set `ANTHROPIC_API_KEY`.
- **Claude Pro/Max subscription** (no extra cost): run `claude setup-token`
  once (requires the Claude Code CLI), put the result in
  `CLAUDE_CODE_OAUTH_TOKEN`.

**Fallback when the subscription runs dry:** with `CLAUDE_CODE_OAUTH_TOKEN` plus `KIMI_API_TOKEN`, a night that
hits the Claude usage limit (rate-limit event, `rate_limit`/`billing_error`, HTTP 429) is continued on Kimi through
Moonshot's Anthropic-compatible endpoint (`KIMI_ANTHROPIC_BASE_URL`, model `NIGHTSHIFT_FALLBACK_MODEL`, default
`kimi-k3.1-pro`). The second attempt is told to resume from STATE.md and today's journal. Subscription runs only
record a cost *equivalent*; just API and Kimi spend counts against `monthly_budget_usd`.

### Channel credentials (all optional — unconfigured channels are disabled)

- **Email**: a Gmail address + [App Password](https://myaccount.google.com/apppasswords)
  (2FA required). Consider a dedicated address per company.
- **X/Twitter**: create an app at developer.x.com (free tier), generate OAuth
  1.0a user-context keys with Read & Write permission.
- **GitHub**: a personal access token with repo scope.

## Daily operation

| Command | Effect |
|---|---|
| `nightshift daemon` | run all companies nightly at `NIGHTSHIFT_RUN_AT`, staggered 20 min |
| `nightshift run <slug>` | one night right now |
| `nightshift run <slug> --task "..."` | one night with a priority directive from you |
| `nightshift list` / `status <slug>` | spend, caps, state |
| `nightshift pause <slug>` / `resume <slug>` | kill switch |

Prefer cron/systemd on a server? See `scripts/cron.example`. Multiple
companies just work — each is an isolated folder with its own budget, memory,
and overrides. Add more with `nightshift new`.

## The goal loop (steer with targets, not tasks)

You don't manage this system with to-dos — you hand it measurable targets in
`companies/<slug>/goals.yaml`:

```yaml
north_star: "First paying customer"
review_day: sunday
goals:
  - { metric: signups,     target: 50 }
  - { metric: revenue_usd, target: 100 }
```

The template starts without targets or KPIs. Add an optional `by: YYYY-MM-DD`
using a real deadline. A local goal is current through that date. Once all
dated goals in a batch have expired and none remain, the north star alone
is not proposed. Confirmed Zander goals take precedence over local goals
both during work and when reviewing the run.

Every nightly run sees live progress (computed from kpis.csv) and must move
the most lagging goal or instrument it. On `review_day` the run switches to a
**weekly strategy review**: audit goal trends, close experiments with honest
verdicts (memory/EXPERIMENTS.md), rank channels by results-per-effort, and
place next week's 1–2 bets. Both the nightly run and the weekly review ask
for an inbox check only when the company's email channel is enabled and
configured. The reflection pass grades nights against goal
progress — nights that ignore lagging goals get capped grades, which flows
into the self-optimized playbook. Check anytime: `nightshift goals <slug>`.

## The skills library (shared craft across all companies)

`skills/<name>/SKILL.md` files are playbooks every company shares: how to
write copy, run outreach, design experiments, price products. A compact index
is injected into the CEO's prompt; agents read the full skill before doing
that kind of work. Link per company via `skills:` in company.yaml (`all` by
default, or a list for focused projects). Ships with 11 skills — see
`nightshift skills` — including **copywriting**, which contains the mandatory
"de-AI pass": a catalog of AI-writing tells (banned vocabulary, "It's not
just X, it's Y" constructions, rule-of-three addiction, summary endings,
uniform rhythm …) that every public word must be stripped of. Add your own
skill: create a folder + SKILL.md, done — every company benefits immediately.

When Zander assigns skills to a role, a run uses those instead: their current text is written to
`<company>/.skills/<name>/SKILL.md`, stale entries are removed, and the prompt index points there. With no assigned role
skills, the `company.yaml` selection above remains in effect.

## The self-optimization loop

After every run a cheap reflection pass reads the journal and KPI history,
grades the night (logged as `self_grade` in kpis.csv), extracts durable
lessons into `memory/LESSONS.md`, and rewrites
`prompt_overrides/OVERRIDES.md` — a size-capped playbook injected into the
CEO's system prompt on the next run. The system literally edits its own
operating instructions, within limits: it can change tactics and priorities
but can never weaken the consent/safety rules, and everything it writes is a
plain file you can read, edit, or delete. Commit the repo to git and you get
full version history of the system's "personality" over time.

## Swapping models

- Per company: `model:` in company.yaml. Globally: `NIGHTSHIFT_MODEL` in .env.
  Any Claude model id works (Haiku for cheap nights, Sonnet default, Opus for
  hard problems).
- Reflection pass model: `NIGHTSHIFT_REFLECT_MODEL` (set it to a Haiku-class
  model to save money).
- Non-Claude models: the Agent SDK speaks the Anthropic Messages API, so point
  `ANTHROPIC_BASE_URL` at any Anthropic-compatible gateway (e.g. a
  [LiteLLM proxy](https://docs.litellm.ai) fronting other providers), or use
  the SDK's native Bedrock/Vertex support (`CLAUDE_CODE_USE_BEDROCK=1` /
  `CLAUDE_CODE_USE_VERTEX=1`). Tool-use quality varies a lot between models;
  test on `draft` autonomy first.

## Extending with MCP (any tool you want)

Copy `mcp.json.example` → `mcp.json` (repo-wide) or put an `mcp.json` inside a
company folder (company-specific). Any stdio or HTTP MCP server appears as
tools to the CEO automatically — Stripe, Notion, Slack, analytics, databases,
whatever exists in the MCP ecosystem. Details in `docs/EXTENDING.md`.

## Reporting to Zander (optional)

[Zander](../Zander) is Alex's personal knowledge system. When connected, every
company reports there and can be steered from Zander's dashboard or Telegram.
Without the three variables below nightshift behaves exactly as before, and if
Zander is unreachable a run continues normally (warnings only).

1. In Zander: **Agenten → Agent verbinden**, slug `nightshift`. Copy the key
   (shown once; scopes `agent`, `mcp`, `ingest`, `lesen`).
2. In `.env`:

   ```
   ZANDER_URL=https://zander.example.org
   ZANDER_TOKEN=<key>
   ZANDER_AGENT=nightshift
   ```

3. Optional, to let the CEO read Alex's knowledge base: copy the `zander` entry
   from `mcp.json.example` into `mcp.json` (same key, URL ending in `/mcp`).

Each company appears in Zander as `nightshift/<company-slug>`. Per run:

- **Before**: a heartbeat fetches the controls set in Zander. *Paused* → the run
  is skipped; an already running agent stops at the next heartbeat and hands its
  claimed tasks back with their work state. *Daily budget used up* → skipped.
  *Autonomy* `draft`/`full` set in Zander → overrides `company.yaml` for this run.
- **Directives**: open tasks given in Zander are claimed and added to tonight's
  prompt as `[zander-task <id>]`; the Morning Report should answer each by id.
- **After**: the Morning Report, cost, turns and self-grade are sent as the run
  report. Zander stores it as a source and extracts facts and tasks from it; the
  claimed tasks are marked done (or failed if the run crashed).

If a Zander project has exactly the company's name, the agent and its reports
are linked to it. Code: `nightshift/zander_client.py` (stdlib only), tests:
`python -m unittest tests.test_zander`.

### Nightshift as the working mode of a role (Zander's Organigramm)

In Zander every company is a **role** in the Organigramm (`nightshift/<company>`). The role is the source of the
instructions; Nightshift executes them:

- **Instructions**: at the start of a run Nightshift loads the role (`GET /api/agents/rolle`): task, way of working
  and what the role has learned, inherited down the tree. It replaces the local `OVERRIDES.md` in the system prompt
  (without Zander, the local files apply as before). Child roles become subagents; `max_schritte` and `modell` of
  the role override `company.yaml`.
- **Modes**: *nacht* is the nightly run at the role's `nacht_um` (else `NIGHTSHIFT_RUN_AT` with stagger).
  *auftrag* is a run on demand: tasks given in Zander with mode *sofort* start one within a minute (the daemon
  checks every 60 s); it does only those tasks, at most 40 turns, no reflection, and does not block the nightly run.
- **Steps**: tool calls, subagent calls and the result are sent as steps of the run
  (`POST /api/agents/runs/<id>/schritte`), visible in Zander's Organigramm under *Arbeit*. Secrets are cut out.
  Each tool step carries its `tool_use_id`, steps inside a subagent also `parent_tool_use_id`, so Zander nests them.
  When the tool result arrives, a follow-up with the same `tool_use_id` adds `ausgabe` (shortened), `dauer_ms` and
  `fehler`. Kimi runs send the call ids and tool outputs the CLI prints.
- **Step checks (`check.md`, Zander ICM5)**: inside the company folder, a workflow checked out from Zander has one
  folder per step, `NN_<id>/` with `CONTEXT.md` (contract, section `## Prüfung`), `ausgabe/` and `check.md`. A step
  ends when the agent writes into a later step of the same workflow, or when the run ends. Nightshift then checks
  the step's `ausgabe/` against its `Prüfung` (mechanically when that suffices: no output → fail, no criterion → pass;
  otherwise one tool-less model call on the run's own access) and writes `pass` or `fail: <Grund>` as the first line
  of `check.md`. The result goes to Zander as a step with `pruefung`. If Zander accepts a `fail`, the write into the
  next step is denied, the session stops, the run is reported as handed over (`uebersprungen`) and its tasks reopen:
  Zander asks Alex, and his answer wakes the role. A `fail` stands until `check.md` says `pass` or `ausgabe/` changed
  after it (then it is checked again). If Zander does not take the field (unreachable or rejected), the steps are
  sent again without it and the run continues as before. Not for the Kimi Code CLI executor (no hooks there).
  Code: `nightshift/pruefung.py`, tests: `tests/test_pruefung.py`.
- **Required check before a simulated handoff (Zander FUND4)**. With the SDK hook, a step marked
  `## Außenwirkung` needs a check criterion and a fresh receipt from Zander for this run, step, attempt and
  output digest. The next step waits if Zander is unavailable. The guard saves the request in `quittung.json`
  and retries the same request on resumption. A change to the output requires another check.
  `nightshift/wirkung.py` also requires separate approval and redeems the receipt before placing a single file
  in a local test outbox. Revoking the receipt blocks this version across runs. A redemption records permission
  to proceed and cannot prove delivery. After a crash between redemption and delivery, only the same active
  run can retry against the same outbox. No live workflow or external sending tool is enabled by this example.
  Run `python -m unittest discover -s tests -p test_quittung.py` here and `tests/test_fund4_gemeinsam.py`
  in the neighbouring Zander checkout to check both sides.
- **Learned**: the nightly reflection writes the role's `## Gelernt` in Zander instead of `OVERRIDES.md`.
- **Mirror**: after each run STATE.md, LESSONS.md, KPIs and goals are mirrored to the role, so Alex can talk to
  the role in Zander's chat (`/mit <rolle>` in Telegram).
- **New companies**: a new agent role accepted in Zander appears as a company folder by itself (from
  `companies/_template`, mode `interesse`) at the next sync (every 10 minutes).

- **Questions and tasks for Alex**: every entry in `fragen_an_alex` / `aufgaben_fuer_alex` carries a `kategorie`
  (`persoenlich`, `geld`, `zugang`, `aussen`, `richtung`) and a one-sentence `grund`; the same `kategorie` goes into
  the MCP tool `frage_stellen`. Only these reach Alex's inbox. Questions about the company's own work are decided by
  the company itself (Zander answers `an: "rolle"`): the decision goes into STATE.md. A question left over from an
  earlier run comes back as a claimed task with `art = "frage"`; the run decides it and closes the task with the
  decision (`entscheidungen` in the Zander JSON, key = task id). Questions always come from the company's own account
  (`nightshift/<company>`, header `X-Zander-Agent`), never the main account, which claims no tasks.

- **Files and goals**: files named under `artefakte` in the structured report (inside the company folder, at most
  4 MB, 15 per run) are uploaded to Zander and shown in its *Zentrale*. Without goals in Zander, the company proposes
  its `goals.yaml` once (Alex approves); afterwards the goals come from Zander with live progress, and today's KPIs
  from `kpis.csv` go along with each report.

- **Code**: a role with the tool group `code` and allowed repos (the `repo` of its projects in Zander) gets
  `repo_klonen`, `branch_pushen` (only `agent/…`) and `pull_request_oeffnen`; the PR is reported to Zander, which follows
  the CI, has it reviewed and asks Alex before merging. With code enabled, `GITHUB_TOKEN` is not passed to Bash.

Code: `nightshift/rollen.py`, tests: `python -m unittest tests.test_rollen`.

### Videoanalyse und deterministischer Schnitt (F6)

Der Nightshift-Container enthält `ffmpeg`/`ffprobe` und DejaVu-Schriften für libass. Die Python-Abhängigkeiten
`scenedetect[opencv-headless]`, `pysubs2` und `numpy` liefern Szenen-, ASS- und PCM-Analyse; Remotion ist dafür nicht nötig.
Auf dem Mac müssen `ffmpeg` und `ffprobe` im `PATH` liegen.

```bash
nightshift video-analyse companies/<slug>/workspace/material/reel.mp4 --proxy
nightshift video-render companies/<slug>/workspace/schnittplan.json \
  --arbeitsordner companies/<slug>
nightshift video-render companies/<slug>/workspace/schnittplan.json \
  --arbeitsordner companies/<slug> --upload --firma <slug> --run-id 123
```

Alle Quellpfade im `schnittplan/v1` sind relativ zum Firmenordner und werden nach Auflösung von Symlinks erneut gegen
diese Wurzel geprüft. Der Renderer erzeugt MP4 (H.264/yuv420p, AAC 48 kHz, `faststart`), ASS und JPEG; höchstens 180 s,
150 MB und 600 s Laufzeit. Pro Firmenordner gilt ein exklusives Render-Lock. Linux nutzt `nice -n 10` und zwei Threads;
macOS wählt verfügbares `h264_videotoolbox` und fällt bei Encoderfehlern auf `libx264` zurück. `transkribieren=true`
nutzt optional das Paket `faster-whisper` (Modell über `NIGHTSHIFT_WHISPER_MODEL`, Vorgabe `small`); vorgegebene
`woerter[]` brauchen kein Sprachmodell.

Eine Rolle mit der Werkzeuggruppe `video` erhält die Firmenwerkzeuge `video_analyse` und `video_render`. Beide akzeptieren
nur Dateien innerhalb ihres Firmenordners. `--upload` beziehungsweise `upload=true` streamt MP4 und JPEG über
`PUT /api/upload/{name}` und verknüpft sie über `POST /api/agents/artefakte/verknuepfen`; Zanders Token muss dafür die
Scopes `ingest` und `agent` besitzen. Es findet kein externer Upload ohne diese ausdrückliche Option statt.

### Abschnitt-Aufträge aus Zander (N3)

Eine aktive Rolle braucht die Werkzeuggruppe `code`, das freigegebene Projekt-Repo und einen konfigurierten
`GITHUB_TOKEN`. Der Daemon schaut bei freier Rolle jede Minute nach Sofortaufträgen und offenen Sitzungen.
Erst nach Prüfung von Pause, Tages- und Monatsbudget übernimmt der Lauf Arbeit.

1. Eine Code-Rolle holt pro Lauf einen Auftrag. Bei einem Abschnitt hat Zander die Sitzung bereits reserviert.
   Die Felder des Auftrags haben Vorrang vor den Angaben im Text vor der Materialgrenze.
2. Ohne Auftrag beansprucht Nightshift höchstens eine offene Sitzung. War jemand schneller, läuft der Nachtlauf
   wie gewohnt weiter. Ein leerer Sofortlauf endet vor dem Modellaufruf.
3. Nightshift klont das Repo je Sitzung unter `<Firma>/.abschnitte/<Sitzungs-ID>` und legt den vorgegebenen
   `agent/…`-Branch vom genannten Basisbranch an. Bei einer Fortsetzung bleibt der lokale Arbeitsstand erhalten.
4. Das Modell bearbeitet die Agentenaufgaben, testet und committet lokal. Die letzten beiden Zeilen seines Berichts
   sind `PR-TEXT: <Änderungen und Tests für GitHub>` und `PR-BEREIT: <Titel>`. Der übrige Bericht bleibt intern.
5. Nightshift prüft Repo, Branch, Commit und sauberen Arbeitsstand, pusht den genannten Branch und öffnet den PR.
   Die bestätigte Meldung `sitzung_melden` mit `fertig` und der PR-Adresse geht dem Auftragsabschluss voraus.
   Zander übernimmt die Prüfung und die Freigabe „Mergen“.
6. Bei Fehlern meldet Nightshift `fehler` mit Grund, bei Limit oder Unterbrechung `ruht`. Verknüpfte Aufträge
   werden mit `uebergabe` zur Fortsetzung zurückgegeben. Für direkt beanspruchte Sitzungen ohne eigenen Auftrag
   gibt es keine automatische Wiederaufnahme über die Auftragswarteschlange.

Tests ohne externe Dienste laufen mit `python -m unittest discover -s tests`. Der Ablauf in
`tests/test_abschnitte.py` verwendet lokale Git-Repos und Attrappen für Zander, Modell und GitHub.

## Running on a server (Docker / Coolify)

The repo ships a `Dockerfile`: Python 3.12, git, Node.js, a non-root user (the Agent SDK refuses
`bypassPermissions` as root) and `scripts/docker-start.sh`, which copies new company folders from the repo to
`/data/companies` on first start and then runs `nightshift daemon`.

In Coolify: new application from this repo, build pack *Dockerfile*, **no domain** (nothing listens), healthcheck
off, **persistent storage `/data`**. Environment: `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`),
`KIMI_API_TOKEN`, `NIGHTSHIFT_MODEL`, `NIGHTSHIFT_RUN_AT`, `ZANDER_URL`, `ZANDER_TOKEN`, `ZANDER_AGENT=nightshift`.
With `ZANDER_URL`/`ZANDER_TOKEN` set, Zander's MCP server is added automatically (no `mcp.json` with a key needed).
A supervised first night: Coolify → Terminal → `nightshift run <slug>`.

## Costs

- Model: a focused ~100-turn Sonnet night typically lands in the low single
  dollars; Haiku nights cost cents. `monthly_budget_usd` caps it per company.
  On a Claude subscription: no marginal cost until you hit plan limits.
- X API free tier, Gmail, GitHub: $0.
- Anything the agent *builds* that needs paid services (domains, hosting) goes
  through the "Needs from you" list — it can't spend your money.

## Read before going full-auto

`docs/SAFETY.md` — legal notes on outreach (GDPR/UWG/CAN-SPAM), X automation
rules, and why `cold_outreach` defaults to `false`. Short version: the system
is built to behave like a careful human operator, and the defaults keep you
inside the lines; loosen them deliberately, not accidentally.

## Layout

```
nightshift/            engine, scheduler, CLI, tools (the code)
prompts/               CEO + subagent prompts, operating standards,
                       weekly-review protocol, reflection rubric (the soul)
skills/                shared craft library (copywriting incl. de-AI pass,
                       outreach, launch, experiments, pricing, …)
companies/_template/   copied by `nightshift new`
companies/<slug>/      one folder per business: config, goals, state, memory,
                       journal, outbox, ledger, kpis, overrides
docs/                  SAFETY.md, EXTENDING.md
scripts/cron.example   cron/systemd alternative to the daemon
```
