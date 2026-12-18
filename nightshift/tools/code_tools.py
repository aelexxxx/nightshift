"""Code liefern wie mit Claude Code, aber über Leitplanken (Zander, docs/ORGANIGRAMM.md §12):

- nur Repos, die die Rolle in Zander freigegeben hat (`role["repos"]`, aus dem `repo` ihrer Projekte),
- nur Branches `agent/…`, nie `main`/`master`,
- der GitHub-Token steht nie im Arbeitsordner, in `.git/config` oder in einer Ausgabe an den Agenten,
- der Pull-Request wird sofort an Zander gemeldet; Zander verfolgt Checks, lässt prüfen und fragt Alex vor dem Merge.
"""

from __future__ import annotations

import asyncio
import base64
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
    env = {"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/local/bin:/usr/bin:/bin"}
    # Keine Zugangsdaten in der Remote-URL, der Argumentliste oder der lokalen Git-Konfiguration.
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    if token:
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0=f"Authorization: Basic {auth}")
    try:
        p = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True, timeout=TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        return 1, "Zeitüberschreitung"
    return p.returncode, _clean(_clean((p.stdout or "") + (p.stderr or ""), token), auth)[-3000:]


def repo_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def push(repo: str, branch: str, dest: Path, token: str) -> tuple[int, str]:
    if not BRANCH.fullmatch(branch):
        return 1, "Branch must be agent/<name>."
    ref = f"refs/heads/{branch}"
    return _run(["git", "push", repo_url(repo), f"{ref}:{ref}"], dest, token)


def open_pr(token: str, repo: str, branch: str, title: str, body: str, base: str = "") -> dict:
    if not BRANCH.fullmatch(branch):
        raise ValueError("Branch must be agent/<name>.")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    try:
        if not base:
            info = requests.get(f"{API}/repos/{repo}", headers=headers, timeout=30).json()
            base = info.get("default_branch") or "main"
        r = requests.post(f"{API}/repos/{repo}/pulls", headers=headers, timeout=30, json={
            "title": title[:250], "head": branch, "base": base,
            "body": body[:60000] + "\n\n_Geöffnet von einem Agenten über Zander._"})
        if r.status_code >= 300:
            raise RuntimeError(f"GitHub API {r.status_code}")
        return r.json()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"GitHub request failed: {type(exc).__name__}") from None


def build_code_tools(settings: Settings, company: Company, role: dict, zander) -> list:
    from . import err, ok

    token = settings.github_token
    allowed = [str(r) for r in role.get("repos") or []]
    base_dir = company.workspace / "repos"

    def check_repo(repo: str) -> str | None:
        repo = str(repo or "").strip()
        return repo if repo in allowed else None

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
            code, out = await asyncio.to_thread(_run, ["git", "fetch", repo_url(repo)], dest, token)
            msg = "Updated (fetched). Check out the default branch and pull before branching."
        else:
            code, out = await asyncio.to_thread(_run, ["git", "clone", repo_url(repo), str(dest)], base_dir, token)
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
        code, out = await asyncio.to_thread(push, repo, branch, dest, token)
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
        try:
            pr = await asyncio.to_thread(open_pr, token, repo, branch, str(args.get("titel") or branch),
                                         str(args.get("beschreibung") or ""))
        except (RuntimeError, ValueError) as exc:
            return err(str(exc))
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
