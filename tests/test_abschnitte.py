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
        self.settings = Settings(github_token="test")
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
