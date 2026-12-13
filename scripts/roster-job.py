#!/usr/bin/env python3
"""Daily roster refresh for the loom job `route-roster` (rte-k2u.20).

Jon, 13 Dec 2026: "Make sure this refreshes regularly and keeps working."

Runs `route taste scan --json` and then `route roster refresh --json` once.
Sends one notify line when there is something new to say (a proposed ranking
change or a new-model candidate it has not reported before) and always when the
scan or refresh fails or falls back, so a silent failure cannot hide for a week
the way model-check's did (7-13 Dec). A scan failure does not stop the refresh.
Counts and names only; never task text.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROUTE = os.environ.get("ROUTE_BIN", str(Path.home() / ".local/bin/route"))
NOTIFY = os.environ.get("NOTIFY_BIN", str(Path.home() / "dev/utilities/notify/bin/notify"))
STATE = Path(os.environ.get("ROUTE_STATE_DIR", Path.home() / ".local/state/route"))
SEEN = STATE / "roster-notified.json"
SCORES = Path.home() / ".local/state/modelcheck/scores.json"
STALE_SCORES_DAYS = 3


def notify(text: str) -> None:
    text = " ".join(text.split())[:300]
    if os.environ.get("ROSTER_JOB_DRY_RUN") == "1":
        print(f"[dry-run notify] {text}")
        return
    subprocess.run([NOTIFY, text], check=False, timeout=60)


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
