#!/usr/bin/env python3
"""page_gate.py CAND_WORKTREE PAGE...: ReadyMap's page check for a pages-only change (tier 1 of the merge gate, 2026-12-17).

Each changed page is opened in headless Chromium twice -- main's version, then the candidate's -- under the same
conditions, and its script errors (uncaught exceptions, console errors) are collected. FAIL when the candidate's page
has an error main's page does not have, or does not load. A screenshot of each is kept in OUT (printed).

  - the review page (qa/review/index.html): served by a review server of main's programs on this run's copy of the
    test database (swap_gate.sh SWAP_GATE_PAGE=1 starts it; SWAP_GATE_PORT, SWAP_GATE_INDEX: the file it serves,
    switched between the two versions), as a reviewer who has cases there;
  - the site's own pages (qa/gate/static/*): opened from the file, as the browser reads them (their data calls fail
    the same way for both versions, so only what the change itself breaks shows).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

OUT_ROOT = Path(os.environ.get("PAGE_GATE_OUT", "/data/tmp/readymap/gate-pages"))


def reviewer(port: int) -> str:
    try:
        d = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/pending", timeout=30))
        names = sorted((d.get("pending") or {}).items(), key=lambda kv: -kv[1])
        return names[0][0] if names else ""
    except Exception:
        return ""


def visit(browser, url: str, shot: Path, headers: dict) -> dict:
    ctx = browser.new_context(viewport={"width": 1600, "height": 1000}, extra_http_headers=headers)
    page = ctx.new_page()
    errs: list[str] = []
    page.on("pageerror", lambda e: errs.append(f"exception: {e}"[:300]))
    page.on("console", lambda m: m.type == "error" and errs.append(f"console: {m.text}"[:300]))
    status, why = 0, ""
    try:
        r = page.goto(url, wait_until="load", timeout=60_000)
        status = r.status if r else 200
        time.sleep(4)                                   # the page's first calls and drawing
    except Exception as e:                              # noqa: BLE001
        why = str(e)[:300]
    try:
        page.screenshot(path=str(shot), full_page=False)
    except Exception:                                   # noqa: BLE001
        pass
    ctx.close()
    return {"status": status, "errors": errs, "why": why}


def norm(e: str) -> str:
    """An error as compared: without numbers that change between two loads (times, ports, line columns)."""
    import re
    return re.sub(r"\d+", "#", e)


def main() -> int:
    cand, pages = Path(sys.argv[1]), sys.argv[2:]
    main_repo = Path(os.environ.get("READYMAP_REPO", "/env/code/readymap"))
    sha = subprocess.run(["git", "-C", str(cand), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    out = OUT_ROOT / f"{time.strftime('%Y%m%d-%H%M%S')}-{sha}"
    out.mkdir(parents=True, exist_ok=True)
    from playwright.sync_api import sync_playwright
    bad, lines = [], []
    port, index = os.environ.get("SWAP_GATE_PORT"), os.environ.get("SWAP_GATE_INDEX")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        for pg in pages:
            name = pg.replace("/", "_")
            try:
                old_text = subprocess.run(["git", "-C", str(main_repo), "show", f"main:{pg}"], capture_output=True,
                                          text=True, check=True).stdout
            except subprocess.CalledProcessError:
                old_text = None                          # a new page: nothing to compare with, every error counts
            new_text = (cand / pg).read_text() if (cand / pg).exists() else None
            if new_text is None:
                lines.append(f"{pg}: removed (nothing to open)")
                continue
            res = {}
            for who, text in (("main", old_text), ("candidate", new_text)):
                if text is None:
                    res[who] = {"status": 200, "errors": [], "why": ""}
                    continue
                if pg == "qa/review/index.html" or (pg.startswith("qa/review/") and pg.endswith(".html")):
                    if not port or not index:
                        lines.append(f"{pg}: no review server for the page check"); bad.append(pg); break
                    Path(index).write_text(text)
                    rv = reviewer(int(port))
                    res[who] = visit(browser, f"http://127.0.0.1:{port}/", out / f"{name}.{who}.png",
                                     {"X-Reviewer": rv} if rv else {})
                    res[who]["as"] = rv
                else:
                    f = out / f"{name}.{who}.html"
                    f.write_text(text)
                    res[who] = visit(browser, f.as_uri(), out / f"{name}.{who}.png", {})
            else:
                c, m = res["candidate"], res["main"]
                new_errs = [e for e in c["errors"] if norm(e) not in {norm(x) for x in m["errors"]}]
                ok = not c["why"] and c["status"] < 400 and not new_errs
                lines.append(f"{pg}: {'ok' if ok else 'FAIL'} -- candidate {len(c['errors'])} script errors, main {len(m['errors'])}"
                             + (f", as {c.get('as')}" if c.get("as") else "") + (f"; {c['why']}" if c["why"] else "")
                             + "".join(f"\n    new: {e}" for e in new_errs[:5]))
                if not ok:
                    bad.append(pg)
        browser.close()
    for ln in lines:
        print("page check: " + ln)
    print(f"page check: screenshots in {out}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
