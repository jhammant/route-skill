#!/usr/bin/env python3
"""Daily roster refresh for the loom job `route-roster` (rte-k2u.20).

Jon, 13 Dec 2026: "Make sure this refreshes regularly and keeps working."

Runs `route taste scan --json` and then `route roster refresh --json` once.
Sends one notify line when there is something new to say (a proposed ranking
change or a new-model candidate it has not reported before) and always when the
scan or refresh fails or falls back, so a silent failure cannot hide for a week
the way model-check's did (7-13 Dec). A scan failure does not stop the refresh.
Counts and names only; never task text.

It also says, once per change, when an installed skill (/route, /auto, /ultra,
/ultra-progress) no longer matches the checkout the route command was installed
from: sessions would then be following instructions the tool has moved on from.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

ROUTE = os.environ.get("ROUTE_BIN", str(Path.home() / ".local/bin/route"))
NOTIFY = os.environ.get("NOTIFY_BIN", str(Path.home() / "dev/utilities/notify/bin/notify"))
STATE = Path(os.environ.get("ROUTE_STATE_DIR", Path.home() / ".local/state/route"))
SEEN = STATE / "roster-notified.json"
SCORES = Path.home() / ".local/state/modelcheck/scores.json"
STALE_SCORES_DAYS = 3
SKILLS = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "skills"
SKILLS_SEEN = STATE / "skills-notified.json"
#: Installed skill name -> its folder in the checkout, and the files a session reads from it.
SKILL_FILES = {
    "route": ("skill", ("SKILL.md",)),
    "auto": ("skill-auto", ("SKILL.md",)),
    "ultra": ("skill-ultra", ("SKILL.md",)),
    "ultra-progress": ("skill-ultra-progress", ("SKILL.md", "ultra_progress.py")),
}


def notify(text: str) -> bool:
    """Send one line; True only when it was really delivered (not a dry run, and the command exited 0)."""
    text = " ".join(text.split())[:300]
    if os.environ.get("ROSTER_JOB_DRY_RUN") == "1":
        print(f"[dry-run notify] {text}")
        return False
    return subprocess.run([NOTIFY, text], check=False, timeout=60).returncode == 0


def installed_from(route: str) -> Path | None:
    """The checkout the route command was installed from, when it was installed from a local folder.

    pip records the source next to the installed package (direct_url.json). An
    install from a git URL or an index has no checkout to compare with: None.
    """
    try:
        venv = Path(route).resolve().parents[1]
        [record] = venv.glob("lib/python*/site-packages/route_skill-*.dist-info/direct_url.json")
        source = urlparse(json.loads(record.read_text(encoding="utf-8"))["url"])
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None
    if source.scheme != "file":
        return None
    checkout = Path(unquote(source.path))
    return checkout if checkout.is_dir() else None


def stale_skills(checkout: Path, skills: Path) -> list[str]:
    """Installed skills whose files differ from the checkout's; a skill that is not installed is not stale.

    A link that points nowhere is installed and broken, which is as stale as it gets.
    """
    stale = []
    for name, (folder, files) in SKILL_FILES.items():
        if not (skills / name).exists() and not (skills / name).is_symlink():
            continue
        for file in files:
            try:
                same = (skills / name / file).read_bytes() == (checkout / folder / file).read_bytes()
            except OSError:
                same = False
            if not same:
                stale.append(name)
                break
    return stale


def check_skills() -> None:
    """One notify line when the installed skills stop matching the installed tool; never an error."""
    try:
        checkout = installed_from(ROUTE)
        if checkout is None:
            return
        stale = stale_skills(checkout, SKILLS)
        seen = json.loads(SKILLS_SEEN.read_text()) if SKILLS_SEEN.exists() else {}
        if seen.get("stale") == stale:
            return
        if stale and not notify(
                "route skills: " + ", ".join(f"/{name}" for name in stale)
                + (" no longer matches" if len(stale) == 1 else " no longer match")
                + f" the route command (installed from {checkout}) - run scripts/switch-install.sh there"):
            return  # not delivered: say it again on the next run
        SKILLS_SEEN.parent.mkdir(parents=True, exist_ok=True)
        tmp = SKILLS_SEEN.with_suffix(".tmp")
        tmp.write_text(json.dumps({"stale": stale}))
        tmp.replace(SKILLS_SEEN)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass


def scan_taste() -> None:
    problem = None
    try:
        proc = subprocess.run([ROUTE, "taste", "scan", "--json"], capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        problem = f"route roster: taste scan could not run ({type(exc).__name__}) - run route taste scan"
    else:
        if proc.returncode != 0:
            problem = f"route roster: taste scan failed (exit {proc.returncode}) - run route taste scan"
    if problem:
        try:
            notify(problem)
        except (OSError, subprocess.TimeoutExpired):
            pass


def main() -> int:
    check_skills()
    scan_taste()
    try:
        proc = subprocess.run([ROUTE, "roster", "refresh", "--json"], capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        notify(f"route roster: the daily refresh could not run ({type(exc).__name__}) - run route roster refresh")
        return 1
    problems = [line for line in proc.stderr.splitlines() if line.startswith("route:")]
    if proc.returncode != 0:
        notify(f"route roster: the daily refresh failed (exit {proc.returncode}) - run route roster refresh")
        return proc.returncode
    try:
        report = json.loads(proc.stdout)
    except json.JSONDecodeError:
        notify("route roster: the daily refresh printed no readable result - run route roster refresh")
        return 1
    if problems:
        notify(f"route roster: refresh fell back ({problems[0][len('route: '):][:150]}) - run route roster refresh")

    import time
    if not SCORES.exists() or time.time() - SCORES.stat().st_mtime > STALE_SCORES_DAYS * 86400:
        notify(f"route roster: public scores are over {STALE_SCORES_DAYS} days old - check the model-check job")

    news = []
    proposal = report.get("proposal")
    if proposal:
        news.append(report.get("summary", "ranking change proposed"))
    for c in report.get("candidates") or []:
        news.append(f"{c['model']} would rank #{c['rank']} for {c['role']} (pin it on the {c['arm']} arm)")
    if not news:
        return 0
    key = hashlib.sha256(json.dumps(news, sort_keys=True).encode()).hexdigest()
    seen = json.loads(SEEN.read_text()) if SEEN.exists() else {}
    if seen.get("key") == key:
        return 0
    notify("route roster: " + "; ".join(news) + " - run route roster")
    tmp = SEEN.with_suffix(".tmp")
    tmp.write_text(json.dumps({"key": key, "at": int(time.time())}))
    tmp.replace(SEEN)
    return 0


if __name__ == "__main__":
    sys.exit(main())
