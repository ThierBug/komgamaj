#!/usr/bin/env python3
import argparse, json, re, sqlite3, subprocess, sys, time, urllib.request
from pathlib import Path
from bs4 import BeautifulSoup
from curl_cffi import requests as creq

import os
BASE = Path(os.environ.get("KOMGAMAJ_DATA", Path(__file__).resolve().parent))
URL = (os.environ.get("KOMGA_URL") or "").strip().rstrip("/")
KEY = (os.environ.get("KOMGA_API_KEY") or "").strip()
if (not URL or not KEY) and (BASE / "komga_config.json").exists():
    _cfg = json.loads((BASE / "komga_config.json").read_text(encoding="utf-8"))
    URL = URL or str(_cfg.get("url") or "").rstrip("/")
    KEY = KEY or str(_cfg.get("api_key") or "").strip()

def k_api(path, method="GET", payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else (b"{}" if method == "POST" else None)
    req = urllib.request.Request(
        f"{URL}{path}", data=data, method=method,
        headers={"X-API-Key": KEY, "Content-Type": "application/json", "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read().decode("utf-8")
        return json.loads(body) if body.strip() else {}

def init_cache():
    con = sqlite3.connect(str(BASE / "web_cache.sqlite"))
    con.execute("CREATE TABLE IF NOT EXISTS bdfugue_isbn (isbn TEXT PRIMARY KEY, summary TEXT)")
    con.commit()
    return con

def fetch_bdfugue_summary(sess, con, isbn):
    row = con.execute("SELECT summary FROM bdfugue_isbn WHERE isbn = ?", (isbn,)).fetchone()
    if row is not None:
        return row[0], True  # (summary, from_cache)

    summary = ""
    try:
        r = sess.get(f"https://www.bdfugue.com/catalogsearch/result/?q={isbn}", timeout=15, allow_redirects=True)
        if r.status_code == 200 and "/catalogsearch/" not in r.url:
            sp = BeautifulSoup(r.text, "lxml")
            el = sp.select_one("[itemprop='description']")
            if el:
                txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
                if len(txt) >= 40 and "1ère librairie en ligne" not in txt.lower():
                    summary = txt
    except Exception:
        pass

    con.execute("INSERT OR REPLACE INTO bdfugue_isbn (isbn, summary) VALUES (?, ?)", (isbn, summary))
    con.commit()
    time.sleep(0.8)
    return summary, False

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--library", required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    libs = {l["name"]: l["id"] for l in k_api("/api/v1/libraries")}
    if args.library not in libs:
        print(f"Bibliothèque introuvable : {args.library}")
        sys.exit(1)
    lib_id = libs[args.library]

    series, p = [], 0
    while True:
        d = k_api(f"/api/v1/series/list?page={p}&size=500", method="POST")
        series.extend([s for s in d.get("content", []) if s["libraryId"] == lib_id])
        if d.get("last", True):
            break
        p += 1

    targets = []
    for s in sorted(series, key=lambda x: (x["metadata"].get("title") or "").lower()):
        st = s["metadata"].get("title") or ""
        books = k_api(f"/api/v1/series/{s['id']}/books?size=200").get("content", [])
        for b in books:
            bm = b["metadata"]
            isbn = (bm.get("isbn") or "").strip()
            syn = (bm.get("summary") or "").strip()
            if isbn and not syn:
                targets.append((b["id"], f"{st} #{bm.get('number')} ({bm.get('title')})", isbn))

    mode = "APPLICATION (--apply)" if args.apply else "SIMULATION (--dry-run)"
    print(f"=== Rattrapage BDfugue : {args.library} [{mode}] — {len(targets)} tomes avec ISBN sans synopsis ===")

    con = init_cache()
    sess = creq.Session(impersonate="chrome")
    found = applied = cache_hits = net_reqs = 0

    for bid, label, isbn in targets:
        syn, cached = fetch_bdfugue_summary(sess, con, isbn)
        if cached: cache_hits += 1
        else: net_reqs += 1
        if syn:
            found += 1
            print(f"  [OK] {label} [{isbn}] -> +{len(syn)} car.")
            if args.apply:
                k_api(f"/api/v1/books/{bid}/metadata", method="PATCH", payload={"summary": syn, "summaryLock": True})
                applied += 1

    print(f"\nRÉSULTAT BDFUGUE : {found}/{len(targets)} résumés trouvés | {applied} appliqués | cache: {cache_hits} | réseau: {net_reqs}\n")
    subprocess.run([sys.executable, str(BASE / "04_bilan_biblio.py"), "--library", args.library])

if __name__ == "__main__":
    main()
