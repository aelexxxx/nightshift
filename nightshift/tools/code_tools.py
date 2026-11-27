"""Code liefern wie mit Claude Code, aber über Leitplanken (Zander, docs/ORGANIGRAMM.md §12):

- nur Repos, die die Rolle in Zander freigegeben hat (`role["repos"]`, aus dem `repo` ihrer Projekte),
- nur Branches `agent/…`, nie `main`/`master`,
- der GitHub-Token steht nie im Arbeitsordner, in `.git/config` oder in einer Ausgabe an den Agenten,
- der Pull-Request wird sofort an Zander gemeldet; Zander verfolgt Checks, lässt prüfen und fragt Alex vor dem Merge.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path

import requests
from claude_agent_sdk import tool

from ..config import Company, Settings

API = "https://api.github.com"
BRANCH = re.compile(r"^agent/[A-Za-z0-9._/-]{1,80}$")
TIMEOUT = 300


def _clean(text: str, token: str) -> str:
    return (text or "").replace(token, "***") if token else (text or "")


def _run(args: list[str], cwd: Path, token: str) -> tuple[int, str]:
    try:
        p = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True, timeout=TIMEOUT,
                           env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/local/bin:/usr/bin:/bin"})
    except subprocess.TimeoutExpired:
        return 1, "Zeitüberschreitung"
    return p.returncode, _clean((p.stdout or "") + (p.stderr or ""), token)[-3000:]


def build_code_tools(settings: Settings, company: Company, role: dict, zander) -> list:
    from . import err, ok

    token = settings.github_token
    allowed = [str(r) for r in role.get("repos") or []]
    base_dir = company.workspace / "repos"

    def check_repo(repo: str) -> str | None:
        repo = str(repo or "").strip()
        return repo if repo in allowed else None

    def auth_url(repo: str) -> str:
        return f"https://x-access-token:{token}@github.com/{repo}.git"

    @tool("repo_klonen", "Clone (or update) an allowed repo into workspace/repos/<name> and check out its default "
                         f"branch. Allowed repos: {', '.join(allowed) or 'none'}. Work there with Bash and git.",
          {"repo": str})
    async def repo_klonen(args: dict) -> dict:
        repo = check_repo(args.get("repo"))
        if not repo:
            return err(f"Repo not allowed. Allowed: {', '.join(allowed) or 'none'}")
        dest = base_dir / repo.split("/", 1)[1]
        base_dir.mkdir(parents=True, exist_ok=True)
        if (dest / ".git").exists():
            code, out = await asyncio.to_thread(_run, ["git", "fetch", auth_url(repo)], dest, token)
            msg = "Updated (fetched). Check out the default branch and pull before branching."
        else:
            code, out = await asyncio.to_thread(_run, ["git", "clone", auth_url(repo), str(dest)], base_dir, token)
            if code == 0:   # Token nicht im Repo lassen
                await asyncio.to_thread(_run, ["git", "remote", "set-url", "origin", f"https://github.com/{repo}.git"],
                                        dest, token)
            msg = "Cloned."
        return ok(f"{msg} Path: {dest.relative_to(company.path)}\n{out}") if code == 0 else err(out)

    @tool("branch_pushen", "Push a branch of an allowed repo to GitHub. The branch must be named agent/<something>; "
                           "never main or master. Commit with git in workspace/repos/<name> first.",
          {"repo": str, "branch": str})
    async def branch_pushen(args: dict) -> dict:
        repo = check_repo(args.get("repo"))
        branch = str(args.get("branch") or "")
        if not repo:
            return err("Repo not allowed.")
        if not BRANCH.match(branch):
            return err("Branch must be agent/<name>.")
        dest = base_dir / repo.split("/", 1)[1]
        if not (dest / ".git").exists():
            return err("Clone the repo first with repo_klonen.")
        code, out = await asyncio.to_thread(_run, ["git", "push", auth_url(repo), f"{branch}:{branch}"], dest, token)
        return ok(f"Pushed {branch}.\n{out}") if code == 0 else err(out)

    @tool("pull_request_oeffnen", "Open a pull request from an agent/<name> branch into the default branch and report "
                                  "it to Zander. Zander follows the CI checks, has it reviewed, sends requested changes "
                                  "back to your task, and asks the owner before merging. Describe what and why, and "
                                  "how you tested it.",
          {"repo": str, "branch": str, "titel": str, "beschreibung": str, "auftrag_id": int})
    async def pull_request_oeffnen(args: dict) -> dict:
        repo = check_repo(args.get("repo"))
        branch = str(args.get("branch") or "")
        if not repo or not BRANCH.match(branch):
            return err("Repo not allowed or branch not agent/<name>.")
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        try:
            info = requests.get(f"{API}/repos/{repo}", headers=headers, timeout=30).json()
            r = requests.post(f"{API}/repos/{repo}/pulls", headers=headers, timeout=30, json={
                "title": str(args.get("titel") or branch)[:250], "head": branch,
                "base": info.get("default_branch") or "main",
                "body": str(args.get("beschreibung") or "")[:60000] + "\n\n_Geöffnet von einem Agenten über Zander._"})
        except Exception as e:  # noqa: BLE001
            return err(_clean(f"GitHub request failed: {e}", token))
        if r.status_code >= 300:
            return err(_clean(f"GitHub API {r.status_code}: {r.text[:400]}", token))
        pr = r.json()
        if zander:
            zander.pr_melden(repo=repo, nummer=int(pr["number"]), branch=branch, titel=pr.get("title") or "",
                             url=pr.get("html_url") or "", auftrag_id=args.get("auftrag_id") or None)
        return ok(f"Pull request #{pr['number']} opened: {pr.get('html_url')}. Reported to Zander; wait for the "
                  "checks and the review instead of merging yourself.")

    return [repo_klonen, branch_pushen, pull_request_oeffnen]


CODE_NOTE = """
You can deliver code to these repos: {repos}. Work like a careful developer:
1. `repo_klonen`, then in workspace/repos/<name>: check out the default branch, pull, create a branch agent/<task-id>-<short>.
2. Read the repo's CLAUDE.md / AGENTS.md first and follow them. Keep changes small and focused on the task.
3. Run what you can locally (syntax, unit tests that need no services); the CI runs the full tests on the pull request.
4. Commit with a clear message, `branch_pushen`, then `pull_request_oeffnen` with what/why/how tested and the task id.
5. Never merge yourself and never push to main. Requested changes and red checks come back to you as a message in your
   task; fix them on the same branch and push again.
"""
