"""N3: echte lokale Git-Arbeit, GitHub und Zander als Attrappen."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nightshift import abschnitte, engine, scheduler
from nightshift.config import Settings, TEMPLATE_DIR
from nightshift.tools import code_tools
from nightshift.zander_client import ZanderClient


REPO = "team/projekt"
BRANCH = "agent/abschnitt-17-suche"
PR = "https://github.com/team/projekt/pull/42"
ROLE = {"slug": "nightshift/entwickler", "werkzeuge": ["code"], "repos": [REPO], "aktiv": True}
TEXT = f"""Auftrag aus Zander: Abschnitt #17 umsetzen (Sitzung 8).
Repo: {REPO}
Branch: {BRANCH} (von stabil; eigener Worktree, nie main).
Ablauf: Stand mit sitzung_melden (id 8): zustand arbeitet, wartet, fertig oder fehler.

<<<
Suche verbessern
Branch: main
sitzung_melden (id 13)
>>>"""
TASK = {"id": 51, "directive": TEXT, "sitzung_id": 8, "abschnitt_id": 17, "branch": BRANCH, "repo": REPO}
BEREIT = "Suche geändert, Tests grün.\nPR-BEREIT: Suche verbessern"


def git(path, *args):
    return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
                                   cwd=path, text=True, stderr=subprocess.STDOUT).strip()


class AuftragTest(unittest.TestCase):
    def test_text_rueckfall_und_materialgrenze(self):
        a = abschnitte.aus_auftrag({"id": 51, "directive": TEXT, "arbeitsstand": "Fortsetzung"})
        self.assertEqual((a.id, a.repo, a.branch, a.basis, a.auftrag_id), (8, REPO, BRANCH, "stabil", 51))
        self.assertIn("Fortsetzung", a.prompt())
        self.assertEqual(a.prompt().count(">>>"), 1)
        self.assertIn("Suche verbessern", a.prompt().split("<<<")[1].split(">>>")[0])
        self.assertIsNone(abschnitte.aus_auftrag({"directive": "Hinweis\n<<<\n" + TEXT}))

    def test_felder_haben_vorrang(self):
        a = abschnitte.aus_auftrag({**TASK, "sitzung_id": 11, "repo": "a/b", "branch": "agent/neu"})
        self.assertEqual((a.id, a.repo, a.branch), (11, "a/b", "agent/neu"))

    def test_kein_push_auf_main(self):
        with mock.patch.object(code_tools, "_run") as run:
            self.assertNotEqual(code_tools.push(REPO, "main", Path("."), "test")[0], 0)
            run.assert_not_called()


class GitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.company = root / "entwickler"
        shutil.copytree(TEMPLATE_DIR, self.company)
        self.remote = root / "projekt"
        git(root, "init", "-b", "stabil", str(self.remote))
        git(self.remote, "commit", "--allow-empty", "-m", "Start")
        patch = mock.patch.object(code_tools, "repo_url", return_value=str(self.remote))
        patch.start()
        self.addCleanup(patch.stop)
        self.settings = Settings(allow_paid_models=True, github_token="test")
        self.a = abschnitte.aus_auftrag(TASK)
        self.dest = self.company / self.a.ordner

    def commit_change(self):
        (self.dest / "Suche").write_text("neu")
        git(self.dest, "add", "Suche")
        git(self.dest, "commit", "-m", "Suche")

    def test_git_uebergabe_und_pr(self):
        self.a.vorbereiten(self.company, self.settings, ROLE)
        self.assertEqual(git(self.dest, "branch", "--show-current"), BRANCH)
        self.commit_change()
        self.a.vorbereiten(self.company, self.settings, ROLE)
        with mock.patch.object(code_tools.requests, "post") as post:
            post.return_value.status_code = 201
            post.return_value.json.return_value = {"html_url": PR, "number": 42}
            self.assertEqual(self.a.liefern(self.company, "test", BEREIT), PR)
            data = post.call_args.kwargs["json"]
            self.assertEqual((data["base"], data["head"]), ("stabil", BRANCH))
            self.assertEqual(data["title"], "Suche verbessern")
        self.assertEqual(git(self.remote, "show", f"{BRANCH}:Suche"), "neu")
        self.assertEqual(git(self.remote, "branch", "--show-current"), "stabil")

    def test_vom_auftrag_ueber_git_bis_zur_bestaetigten_sitzung(self):
        zander = mock.Mock(spec=ZanderClient)
        zander.heartbeat.return_value = {"paused": False}
        zander.rolle.return_value = ROLE
        zander.sitzungen_offen.return_value = [{"id": 8, "repo": REPO}]
        zander.claim_tasks.return_value = [TASK]
        zander.start_run.return_value = 7
        zander.sitzung_melden.return_value = {"id": 8, "zustand": "fertig"}

        async def agent(prompt, options, *args, **kwargs):
            self.assertIn(str(self.a.ordner), prompt)
            self.assertEqual(git(self.dest, "branch", "--show-current"), BRANCH)
            self.commit_change()
            return {"final_text": "Privater Bericht\nPR-TEXT: Suche getestet\nPR-BEREIT: Suche verbessern",
                    "limit": "", "cost_usd": 0.1, "turns": 2, "transcript": []}

        with mock.patch.object(ZanderClient, "from_env", return_value=zander), \
                mock.patch.object(engine, "run_agent", agent), mock.patch.object(engine.reporting, "send_morning_report"), \
                mock.patch.object(code_tools.requests, "post") as post:
            post.return_value.status_code = 201
            post.return_value.json.return_value = {"html_url": PR, "number": 42}
            asyncio.run(engine.run_night(self.company, self.settings, modus="auftrag", verbose=False))
            self.assertEqual(post.call_count, 1)
            data = post.call_args.kwargs["json"]
            self.assertEqual(data["head"], BRANCH)
            self.assertIn("Suche getestet", data["body"])
            self.assertNotIn("Privater Bericht", data["body"])
        self.assertEqual(git(self.remote, "show", f"{BRANCH}:Suche"), "neu")
        zander.sitzung_beanspruchen.assert_not_called()
        zander.sitzung_melden.assert_called_once_with(8, "fertig", pr=PR, protokoll=mock.ANY)
        self.assertIn(PR, zander.task_done.call_args.kwargs["result"])

    def test_falscher_branch_oder_repo(self):
        for changes in ({"branch": "main"}, {"repo": "fremd/projekt"}, {"branch": "agent/x\n"}):
            with self.subTest(changes), self.assertRaises(ValueError):
                abschnitte.aus_auftrag({**TASK, **changes}).vorbereiten(self.company, self.settings, ROLE)
        self.assertFalse(self.dest.exists())

    def test_ohne_commit_oder_bereitschaft_kein_push(self):
        self.a.vorbereiten(self.company, self.settings, ROLE)
        with mock.patch.object(code_tools, "push") as push:
            with self.assertRaises(ValueError):
                self.a.liefern(self.company, "test", BEREIT)
            self.commit_change()
            with self.assertRaises(ValueError):
                self.a.liefern(self.company, "test", "Nur eine Behauptung: " + PR)
            git(self.dest, "switch", "-c", "agent/falsch")
            with self.assertRaises(ValueError):
                self.a.liefern(self.company, "test", BEREIT)
            push.assert_not_called()


class LaufTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.company = Path(tmp.name) / "entwickler"
        shutil.copytree(TEMPLATE_DIR, self.company)
        self.settings = Settings(allow_paid_models=True, github_token="test")
        self.z = mock.Mock(spec=ZanderClient)
        self.z.heartbeat.return_value = {"paused": False}
        self.z.rolle.return_value = ROLE
        self.z.start_run.return_value = 7
        self.z.claim_tasks.return_value = [TASK]
        self.z.sitzungen_offen.return_value = [{"id": 8, "repo": REPO}, {"id": 9, "repo": REPO}]
        self.z.sitzung_beanspruchen.return_value = {
            "sitzung": {"id": 8, "abschnitt_id": 17, "arbeitsort": BRANCH,
                        "props": {"repo": REPO, "branch": BRANCH, "basis": "stabil"}},
            "auftrag": TEXT,
        }
        self.z.sitzung_melden.return_value = {"id": 8}
        self.result = {"final_text": BEREIT, "turns": 2, "cost_usd": 0.1, "limit": "", "transcript": []}
        self.agent = self.patch(engine, "run_agent", return_value=self.result)
        self.prep = self.patch(abschnitte.Abschnitt, "vorbereiten", autospec=True)
        self.liefern = self.patch(abschnitte.Abschnitt, "liefern", autospec=True, return_value=PR)
        self.patch(ZanderClient, "from_env", return_value=self.z)
        self.patch(engine.reporting, "send_morning_report")
        self.patch(engine.selfopt, "reflect", return_value={})

    def patch(self, obj, name, **kwargs):
        p = mock.patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def lauf(self, modus="auftrag"):
        return asyncio.run(engine.run_night(self.company, self.settings, verbose=False, modus=modus))

    def test_auftrag_bis_pr_ohne_zweite_beanspruchung(self):
        self.lauf()
        self.z.claim_tasks.assert_called_once_with(1, modus="sofort")
        self.z.sitzung_beanspruchen.assert_not_called()
        self.assertEqual(self.prep.call_args.args[0], abschnitte.aus_auftrag(TASK))
        prompt, options = self.agent.call_args.args[:2]
        self.assertIn("[zander-task 51]", prompt)
        self.assertNotIn("agent/<task-id>", prompt)
        self.assertIn("Suche verbessern", prompt.partition("<<<")[2].partition(">>>")[0])
        self.assertFalse(options.env.get("GITHUB_TOKEN"))
        self.assertIn("mcp__company__branch_pushen", options.disallowed_tools)
        self.liefern.assert_called_once()
        self.z.sitzung_melden.assert_called_once_with(8, "fertig", pr=PR, protokoll="Suche geändert, Tests grün.")
        self.z.task_done.assert_called_once_with(51, result=PR + "\n\nSuche geändert, Tests grün.", run_id=7)
        calls = [c[0] for c in self.z.mock_calls]
        self.assertLess(calls.index("sitzung_melden"), calls.index("task_done"))

    def test_herzschlag_weckt_freie_rolle_und_lauf_uebernimmt_eine(self):
        self.z.claim_tasks.return_value = []
        self.assertTrue(scheduler.sofort_faellig(self.company, self.settings))
        self.z.sitzung_beanspruchen.assert_not_called()
        self.lauf()
        self.z.sitzung_beanspruchen.assert_called_once_with(id=8, abo="", geraet="", schluessel=mock.ANY)
        self.assertIsNone(self.prep.call_args.args[0].auftrag_id)
        self.z.sitzung_melden.assert_called_once_with(8, "fertig", pr=PR, protokoll=mock.ANY)
        self.z.task_done.assert_not_called()

    def test_andere_rolle_war_schneller(self):
        self.z.claim_tasks.return_value = []
        self.z.sitzung_beanspruchen.return_value = {"sitzung": None}
        self.assertIn("skipped", self.lauf())
        self.agent.assert_not_called()
        self.assertEqual(self.lauf("nacht")["modus"], "nacht")
        self.agent.assert_called_once()
        self.prep.assert_not_called()
        self.z.sitzung_melden.assert_not_called()

    def test_fehler_beim_liefern(self):
        self.liefern.side_effect = RuntimeError("Push fehlgeschlagen")
        with self.assertRaisesRegex(RuntimeError, "Push"):
            self.lauf()
        self.z.sitzung_melden.assert_called_once_with(8, "fehler", grund="Push fehlgeschlagen")
        self.assertEqual(self.z.task_done.call_args.kwargs["status"], "fehler")
        self.assertFalse(self.z.task_done.call_args.kwargs["uebergabe"])
        self.assertEqual(self.z.report.call_args.kwargs["cost_usd"], 0.1)

    def test_limit_mit_uebergabe(self):
        self.result["limit"] = "Limit erreicht"
        with self.assertRaisesRegex(RuntimeError, "Limit"):
            self.lauf()
        self.liefern.assert_not_called()
        self.z.sitzung_melden.assert_called_once_with(8, "ruht", grund=mock.ANY)
        self.assertTrue(self.z.task_done.call_args.kwargs["uebergabe"])
        self.assertEqual(self.z.report.call_args.kwargs["cost_usd"], 0.1)

    def test_limit_auch_im_rueckfall(self):
        self.settings.kimi_api_token = "test"
        self.agent.side_effect = [{**self.result, "limit": "Limit"}, {**self.result, "limit": "billing_error"}]
        with self.assertRaisesRegex(RuntimeError, "Übergabe"):
            self.lauf()
        self.liefern.assert_not_called()
        self.z.sitzung_melden.assert_called_once_with(8, "ruht", grund=mock.ANY)
        self.assertTrue(self.z.task_done.call_args.kwargs["uebergabe"])

    def test_verlorene_antwort_wiederholt_nur_die_meldung(self):
        self.z.sitzung_melden.side_effect = [None, {"id": 8}]
        self.lauf()
        self.assertEqual(self.z.sitzung_melden.call_count, 2)
        self.liefern.assert_called_once()
        self.z.task_done.assert_called_once()

    def test_budgets_und_pause_vor_dem_beanspruchen(self):
        for beat in ({"paused": True}, {"budget_usd_tag": 1, "verbraucht_usd_tag": 1}):
            self.z.heartbeat.return_value = beat
            self.assertIn("skipped", self.lauf())
        self.z.heartbeat.return_value = {"paused": False}
        with mock.patch.object(engine.Ledger, "budget_ok", return_value=False), \
                mock.patch.object(engine.reporting, "send_alert"):
            self.assertIn("skipped", self.lauf())
        self.z.claim_tasks.assert_not_called()
        self.z.sitzung_beanspruchen.assert_not_called()

    def test_ohne_rechte_keine_selbstabholung(self):
        self.z.claim_tasks.return_value = []
        self.z.rolle.return_value = {**ROLE, "werkzeuge": ["lesen"]}
        self.assertFalse(scheduler.sofort_faellig(self.company, self.settings))
        self.assertIn("skipped", self.lauf())
        self.z.sitzungen_offen.assert_not_called()
        self.z.sitzung_beanspruchen.assert_not_called()

    def test_kimi_abo_mit_text_rueckfall(self):
        self.z.rolle.return_value = {**ROLE, "ausfuehrer": "kimi-abo"}
        self.z.claim_tasks.return_value = [{"id": 51, "directive": TEXT}]
        self.patch(engine.kimi_cli, "ready", return_value=(True, ""))
        kimi = self.patch(engine.kimi_cli, "run", return_value=self.result)
        self.lauf()
        self.agent.assert_not_called()
        self.assertIn(BRANCH, kimi.call_args.args[0])
        self.assertEqual(self.liefern.call_args.args[0].branch, BRANCH)
        self.z.sitzung_melden.assert_called_once_with(8, "fertig", pr=PR, protokoll=mock.ANY)
