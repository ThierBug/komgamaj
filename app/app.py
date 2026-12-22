#!/usr/bin/env python3
"""KomgaMAJ : interface web locale pour enrichir Recently Added Books,
détecter les fins de séries et gérer series_urls_override.csv.
"""

import csv
import datetime
import importlib
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import traceback
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import requests

_DEFAULT_TOOLS = Path(__file__).resolve().parent / "tools"
TOOLS_DIR = Path(os.environ.get("KOMGAMAJ_TOOLS", _DEFAULT_TOOLS if _DEFAULT_TOOLS.exists() else "/root/komga_tools"))
DATA_DIR = Path(os.environ.get("KOMGAMAJ_DATA", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(TOOLS_DIR))

m3 = importlib.import_module("03_enrichissement_web")
try:
    m2b = importlib.import_module("02b_nettoyage_local")
except Exception:
    m2b = None
try:
    m3c = importlib.import_module("03c_rattrapage_bdfugue")
except Exception:
    m3c = None
try:
    from curl_cffi import requests as cffi_requests
except Exception:
    cffi_requests = None

PORT = int(os.environ.get("KOMGAMAJ_PORT") or os.environ.get("WATCHER_PORT", "8580"))
HOST = os.environ.get("KOMGAMAJ_HOST") or os.environ.get("WATCHER_HOST", "0.0.0.0")
MANGA_LIBRARIES = {x.strip().lower() for x in os.environ.get("MANGA_LIBRARIES", "mangas,manga").split(",") if x.strip()}
CACHE_DB = DATA_DIR / "web_cache.sqlite"
OVERRIDE_CSV = DATA_DIR / "series_urls_override.csv"
HISTORY_LOG = DATA_DIR / "history.jsonl"
VERIFIED_FILE = DATA_DIR / "verified_incomplete.json"
MODE_FILE = DATA_DIR / "komgamaj_mode.json"
SEMI_PROPOSALS_FILE = DATA_DIR / "semi_auto_proposals.json"

WORK_LOCK = threading.Lock()
OVERRIDE_LOCK = threading.Lock()
SCAN_LOCK = threading.Lock()
SCAN_CACHE = {}  # library_id -> {"ts": datetime, "items": [...], "total_series": int, "total_books": int}
JOBS_LOCK = threading.Lock()
JOBS = {}
VERIFIED_LOCK = threading.Lock()
_RAW_PATCHES_LOCK = threading.Lock()
_LAST_RAW_PATCHES = {}
_MANUAL_LOCK = threading.Lock()
_MANUAL_ACTIVE = 0
MANUAL_PRIORITY_EVENT = threading.Event()

SEMI_LOCK = threading.Lock()
SEMI_PROPOSALS = {}
SEMI_STOP_EVENT = threading.Event()
SEMI_PAUSE_EVENT = threading.Event()
SEMI_WORKER_THREAD = None
SEMI_STATE = {
    "mode": "manual",
    "running": False,
    "paused": False,
    "library_id": "",
    "use_bdfugue": True,
    "current_series_id": "",
    "current_title": "",
    "done": 0,
    "total": 0,
    "started_at": "",
    "finished_at": "",
    "last_error": "",
}


def _manual_enter():
    global _MANUAL_ACTIVE
    with _MANUAL_LOCK:
        _MANUAL_ACTIVE += 1
        MANUAL_PRIORITY_EVENT.set()


def _manual_exit():
    global _MANUAL_ACTIVE
    with _MANUAL_LOCK:
        _MANUAL_ACTIVE = max(0, _MANUAL_ACTIVE - 1)
        if _MANUAL_ACTIVE == 0:
            MANUAL_PRIORITY_EVENT.clear()


def _load_mode_and_proposals():
    with SEMI_LOCK:
        if MODE_FILE.exists():
            try:
                d = json.loads(MODE_FILE.read_text(encoding="utf-8"))
                m = str((d or {}).get("mode") or "manual")
                if m in ("manual", "semi_auto"):
                    SEMI_STATE["mode"] = m
            except Exception:
                pass
        if SEMI_PROPOSALS_FILE.exists():
            try:
                d = json.loads(SEMI_PROPOSALS_FILE.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    SEMI_PROPOSALS.clear()
                    SEMI_PROPOSALS.update(d)
            except Exception:
                pass


def _save_mode_file(mode_val):
    tmp = MODE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"mode": mode_val}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, MODE_FILE)


def _save_semi_proposals_locked():
    tmp = SEMI_PROPOSALS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(SEMI_PROPOSALS, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, SEMI_PROPOSALS_FILE)


def get_mode():
    with SEMI_LOCK:
        return SEMI_STATE["mode"]


def set_mode(new_mode, library_id="", use_bdfugue=True, auto_start=True):
    new_mode = str(new_mode or "manual").strip().lower()
    if new_mode == "auto":
        return {"ok": False, "error": "Le mode Auto complet est verrouillé pour le moment.", "code": 403}
    if new_mode not in ("manual", "semi_auto"):
        return {"ok": False, "error": f"Mode inconnu : {new_mode}", "code": 400}
    with SEMI_LOCK:
        SEMI_STATE["mode"] = new_mode
        _save_mode_file(new_mode)
    if new_mode == "manual":
        stop_semi_worker()
    elif new_mode == "semi_auto" and auto_start:
        start_semi_worker(library_id=library_id, use_bdfugue=use_bdfugue, reset=False)
    return {"ok": True, "mode": new_mode, "status": get_semi_status()}


def _build_proposal_entry(sid, title, books_count, res, raw_patch):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if not res or not res.get("ok"):
        return {
            "series_id": str(sid),
            "title": title,
            "books_count": books_count,
            "status": "error",
            "error": (res or {}).get("error") or "Erreur inconnue",
            "ts": ts,
        }
    if not res.get("matched"):
        cands = res.get("candidates") or []
        return {
            "series_id": str(sid),
            "title": title,
            "books_count": books_count,
            "status": "candidates" if cands else "empty",
            "source": "",
            "url": "",
            "candidates": cands[:6],
            "series_patch": {},
            "series_diffs": [],
            "book_patches": [],
            "ts": ts,
        }
    rp = raw_patch or {}
    s_patch = dict(rp.get("series_patch") or {})
    s_diffs = list(rp.get("series_diffs") or [])
    b_patches = list(rp.get("book_patches") or [])
    has_changes = bool(s_patch or s_diffs or b_patches)
    f_src = rp.get("source") or res.get("source") or ""
    f_url = rp.get("url") or res.get("url") or ""
    f_cov, f_sim = "", None
    if has_changes and f_url:
        try:
            _c = {"url": f_url, "source": f_src or ("mn" if "manga-news" in f_url else "bdt")}
            _f = m3.CachedFetcher(CACHE_DB)
            try:
                _enrich_candidates_covers(sid, [_c], _f)
            finally:
                _f.close()
            f_cov = _c.get("cover_url") or ""
            f_sim = _c.get("similarity")
        except Exception:
            pass
    return {
        "series_id": str(sid),
        "title": rp.get("title") or title,
        "books_count": rp.get("books_count", books_count),
        "status": "found" if has_changes else "empty",
        "source": f_src,
        "url": f_url,
        "cover_url": f_cov,
        "similarity": f_sim,
        "candidates": [],
        "series_patch": s_patch,
        "series_diffs": s_diffs,
        "book_patches": b_patches,
        "ts": ts,
    }


def _compact_proposal(p):
    return {
        "series_id": p.get("series_id"),
        "title": p.get("title"),
        "books_count": p.get("books_count"),
        "status": p.get("status"),
        "source": p.get("source") or "",
        "url": p.get("url") or "",
        "cover_url": p.get("cover_url") or "",
        "similarity": p.get("similarity"),
        "error": p.get("error") or "",
        "ts": p.get("ts") or "",
        "candidates": p.get("candidates") or [],
        "series_diffs": p.get("series_diffs") or [],
        "book_patches": [
            {"book_id": bp.get("book_id"), "label": bp.get("label"), "diffs": bp.get("diffs") or []}
            for bp in (p.get("book_patches") or [])
        ],
    }


def get_semi_status():
    with SEMI_LOCK:
        counts = {"found": 0, "candidates": 0, "empty": 0, "applied": 0, "error": 0}
        compact = {}
        for sid, p in SEMI_PROPOSALS.items():
            st = p.get("status") or "empty"
            counts[st] = counts.get(st, 0) + 1
            compact[sid] = _compact_proposal(p)
        state = dict(SEMI_STATE)
    return {
        "ok": True,
        "mode": state["mode"],
        "auto_locked": True,
        "state": state,
        "counts": counts,
        "proposals": compact,
    }


def invalidate_semi_proposal(series_id, book_id=None):
    sid = str(series_id)
    with SEMI_LOCK:
        p = SEMI_PROPOSALS.get(sid)
        if not p:
            return
        if book_id is None:
            SEMI_PROPOSALS.pop(sid, None)
        else:
            bps = [bp for bp in (p.get("book_patches") or []) if str(bp.get("book_id")) != str(book_id)]
            p["book_patches"] = bps
            if not bps and not p.get("series_diffs") and p.get("status") == "found":
                p["status"] = "applied"
        _save_semi_proposals_locked()


def stop_semi_worker():
    SEMI_STOP_EVENT.set()
    SEMI_PAUSE_EVENT.clear()
    with SEMI_LOCK:
        SEMI_STATE["running"] = False
        SEMI_STATE["paused"] = False
        SEMI_STATE["current_series_id"] = ""
        SEMI_STATE["current_title"] = ""


def _semi_worker_loop(library_id, use_bdfugue):
    try:
        scan = get_library_scan(library_id=library_id, force_refresh=False)
        verified_map = load_verified()
        queue = []
        with SEMI_LOCK:
            existing = dict(SEMI_PROPOSALS)
        for it in scan["items"]:
            sid = str(it["series_id"])
            if sid in verified_map:
                continue
            if not (it["m_any"] or it["s_missing"] or it["m_shift"]):
                continue
            prev = existing.get(sid)
            if prev and prev.get("books_count") == it["books_count"] and prev.get("status") in ("found", "candidates", "empty", "applied"):
                continue
            queue.append((len(it["m_any"]) + len(it["s_missing"]), it["title"], sid, it["books_count"]))
        queue.sort(key=lambda x: (-x[0], x[1].lower()))

        with SEMI_LOCK:
            SEMI_STATE["total"] = len(queue)
            SEMI_STATE["done"] = 0
            SEMI_STATE["started_at"] = datetime.datetime.now().strftime("%H:%M:%S")
            SEMI_STATE["finished_at"] = ""
            SEMI_STATE["last_error"] = ""

        for idx, (_, title, sid, bcount) in enumerate(queue, 1):
            if SEMI_STOP_EVENT.is_set() or get_mode() != "semi_auto":
                break
            while (SEMI_PAUSE_EVENT.is_set() or MANUAL_PRIORITY_EVENT.is_set()) and not SEMI_STOP_EVENT.is_set():
                time.sleep(0.35)
            if SEMI_STOP_EVENT.is_set() or get_mode() != "semi_auto":
                break

            with SEMI_LOCK:
                SEMI_STATE["current_series_id"] = sid
                SEMI_STATE["current_title"] = title

            with _RAW_PATCHES_LOCK:
                _LAST_RAW_PATCHES.pop(sid, None)
            try:
                res = analyze_series(
                    series_id=sid,
                    apply=False,
                    force_refresh=False,
                    fix_numbers=True,
                    force_ended=True,
                    use_bdfugue=use_bdfugue,
                )
                with _RAW_PATCHES_LOCK:
                    raw_p = _LAST_RAW_PATCHES.pop(sid, None)
                entry = _build_proposal_entry(sid, title, bcount, res, raw_p)
            except Exception as ex:
                entry = {
                    "series_id": sid,
                    "title": title,
                    "books_count": bcount,
                    "status": "error",
                    "error": str(ex),
                    "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }

            with SEMI_LOCK:
                SEMI_PROPOSALS[sid] = entry
                _save_semi_proposals_locked()
                SEMI_STATE["done"] = idx

            for _ in range(4):
                if SEMI_STOP_EVENT.is_set():
                    break
                time.sleep(0.1)
    except Exception as ex:
        traceback.print_exc()
        with SEMI_LOCK:
            SEMI_STATE["last_error"] = str(ex)
    finally:
        with SEMI_LOCK:
            SEMI_STATE["running"] = False
            SEMI_STATE["paused"] = False
            SEMI_STATE["current_series_id"] = ""
            SEMI_STATE["current_title"] = ""
            SEMI_STATE["finished_at"] = datetime.datetime.now().strftime("%H:%M:%S")


def start_semi_worker(library_id="", use_bdfugue=True, reset=False):
    global SEMI_WORKER_THREAD
    if reset:
        stop_semi_worker()
        if SEMI_WORKER_THREAD and SEMI_WORKER_THREAD.is_alive():
            SEMI_WORKER_THREAD.join(timeout=2.0)
        with SEMI_LOCK:
            SEMI_PROPOSALS.clear()
            _save_semi_proposals_locked()
    with SEMI_LOCK:
        if SEMI_STATE["running"] and SEMI_WORKER_THREAD and SEMI_WORKER_THREAD.is_alive():
            SEMI_PAUSE_EVENT.clear()
            SEMI_STATE["paused"] = False
            return get_semi_status()
        SEMI_STOP_EVENT.clear()
        SEMI_PAUSE_EVENT.clear()
        SEMI_STATE["running"] = True
        SEMI_STATE["paused"] = False
        SEMI_STATE["library_id"] = library_id
        SEMI_STATE["use_bdfugue"] = bool(use_bdfugue)
    SEMI_WORKER_THREAD = threading.Thread(
        target=_semi_worker_loop,
        args=(library_id, bool(use_bdfugue)),
        daemon=True,
    )
    SEMI_WORKER_THREAD.start()
    return get_semi_status()


def rescan_one_semi(series_id, use_bdfugue=True, force_refresh=True):
    sid = str(series_id)
    _manual_enter()
    try:
        with _RAW_PATCHES_LOCK:
            _LAST_RAW_PATCHES.pop(sid, None)
        res = analyze_series(
            series_id=sid,
            apply=False,
            force_refresh=force_refresh,
            fix_numbers=True,
            force_ended=True,
            use_bdfugue=use_bdfugue,
        )
        with _RAW_PATCHES_LOCK:
            raw_p = _LAST_RAW_PATCHES.pop(sid, None)
        s = komga_req(f"/api/v1/series/{sid}")
        title = m3.nfc_clean((s.get("metadata") or {}).get("title") or s.get("name") or "")
        bcount = s.get("booksCount", 0)
        entry = _build_proposal_entry(sid, title, bcount, res, raw_p)
        with SEMI_LOCK:
            SEMI_PROPOSALS[sid] = entry
            _save_semi_proposals_locked()
        return {"ok": True, "proposal": _compact_proposal(entry)}
    except Exception as ex:
        return {"ok": False, "error": str(ex)}
    finally:
        _manual_exit()


def apply_semi_proposal(series_id, apply_series=True, book_ids=None):
    sid = str(series_id)
    with SEMI_LOCK:
        prop = SEMI_PROPOSALS.get(sid)
        prop_copy = json.loads(json.dumps(prop)) if prop else None
    if not prop_copy or prop_copy.get("status") != "found":
        return {"ok": False, "error": "Aucune proposition Semi-Auto active pour cette série."}

    sel_books = None if book_ids is None else {str(x) for x in book_ids}
    s_patch = prop_copy.get("series_patch") or {}
    s_diffs = prop_copy.get("series_diffs") or []
    all_bps = prop_copy.get("book_patches") or []

    applied_s, applied_b = False, 0
    applied_book_ids = set()
    _manual_enter()
    try:
        with WORK_LOCK:
            libs = get_libraries_map()
            if apply_series and s_patch:
                komga_req(f"/api/v1/series/{sid}/metadata", method="PATCH", payload=s_patch)
                applied_s = True
            for bp in all_bps:
                bid = str(bp.get("book_id") or "")
                if not bid:
                    continue
                if sel_books is not None and bid not in sel_books:
                    continue
                komga_req(f"/api/v1/books/{bid}/metadata", method="PATCH", payload=bp["patch"])
                applied_b += 1
                applied_book_ids.add(bid)

            if applied_s or applied_b:
                with SCAN_LOCK:
                    SCAN_CACHE.clear()
                remove_verified(sid)
                append_history({
                    "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "series_id": sid,
                    "title": prop_copy.get("title") or sid,
                    "source": prop_copy.get("source") or "semi-auto",
                    "series_diffs": s_diffs if applied_s else [],
                    "books_updated": applied_b,
                })

            s_new = komga_req(f"/api/v1/series/{sid}")
            br_new = komga_req(f"/api/v1/series/{sid}/books?unpaged=true")
            b_new = br_new.get("content", []) if isinstance(br_new, dict) else (br_new or [])
            fresh_series = format_series_card(s_new, libs, load_overrides(), [])
            fresh_books = {b["id"]: summarize_book(b) for b in b_new}

        with SEMI_LOCK:
            cur = SEMI_PROPOSALS.get(sid)
            if cur:
                if applied_s:
                    cur["series_patch"] = {}
                    cur["series_diffs"] = []
                cur["book_patches"] = [bp for bp in (cur.get("book_patches") or []) if str(bp.get("book_id")) not in applied_book_ids]
                if not cur.get("series_patch") and not cur.get("book_patches"):
                    cur["status"] = "applied"
                _save_semi_proposals_locked()
                updated_prop = _compact_proposal(cur)
            else:
                updated_prop = None

        return {
            "ok": True,
            "applied_series": applied_s,
            "applied_books": applied_b,
            "fresh_series": fresh_series,
            "fresh_books": fresh_books,
            "proposal": updated_prop,
        }
    except Exception as ex:
        traceback.print_exc()
        return {"ok": False, "error": str(ex)}
    finally:
        _manual_exit()


def query_semi_series(kind="found", library_id=""):
    scan = get_library_scan(library_id=library_id, force_refresh=False)
    with SEMI_LOCK:
        props = dict(SEMI_PROPOSALS)
    cards = []
    for it in scan["items"]:
        sid = str(it["series_id"])
        p = props.get(sid)
        if not p or p.get("status") != kind:
            continue
        sample = it["m_any"] or it["all_books"][:6]
        if kind == "found":
            n_b = len(p.get("book_patches") or [])
            n_s = len(p.get("series_diffs") or [])
            badge = f"Semi-Auto : {n_b} tome(s)" + (f" + série ({n_s})" if n_s else "")
        elif kind == "candidates":
            badge = f"Semi-Auto : {len(p.get('candidates') or [])} candidat(s) à choisir"
        else:
            badge = "Semi-Auto : rien trouvé"
        cards.append({
            "series_id": it["series_id"],
            "title": it["title"],
            "library_id": it["library_id"],
            "library_name": it["library_name"],
            "status": it["status"],
            "books_count": it["books_count"],
            "total_book_count": it["total_book_count"],
            "publisher": it["publisher"],
            "has_summary": it["has_summary"],
            "genres_count": it["genres_count"],
            "tags": it["tags"],
            "override": it["override"],
            "recent_books": sample[:8],
            "extra_books_count": max(0, len(sample) - 8),
            "missing_badge": badge,
            "verified": None,
            "_score": len(p.get("book_patches") or []) + len(p.get("series_diffs") or []),
        })
    cards.sort(key=lambda x: (-x["_score"], x["title"].lower()))
    for c in cards:
        c.pop("_score", None)
    return {"ok": True, "kind": kind, "libraries": scan["libraries"], "series": cards, "total": len(cards)}


_load_mode_and_proposals()

def load_verified():
    with VERIFIED_LOCK:
        if not VERIFIED_FILE.exists():
            return {}
        try:
            data = json.loads(VERIFIED_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

def save_verified(series_id, entry):
    with VERIFIED_LOCK:
        data = {}
        if VERIFIED_FILE.exists():
            try:
                raw = json.loads(VERIFIED_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = raw
            except Exception:
                data = {}
        data[str(series_id)] = entry
        tmp = VERIFIED_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, VERIFIED_FILE)

def remove_verified(series_id):
    with VERIFIED_LOCK:
        if not VERIFIED_FILE.exists():
            return False
        try:
            data = json.loads(VERIFIED_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False
        except Exception:
            return False
        if str(series_id) not in data:
            return False
        data.pop(str(series_id), None)
        tmp = VERIFIED_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, VERIFIED_FILE)
        return True
RECENT_REFRESH = {}


def get_komga_creds():
    url = (os.environ.get("KOMGA_URL") or "").strip().rstrip("/")
    key = (os.environ.get("KOMGA_API_KEY") or os.environ.get("KOMGA_KEY") or "").strip()
    user = (os.environ.get("KOMGA_USER") or os.environ.get("KOMGA_USERNAME") or "").strip()
    pwd = (os.environ.get("KOMGA_PASSWORD") or "").strip()
    if not url or not (key or (user and pwd)):
        for cfg_path in (DATA_DIR / "komga_config.json", TOOLS_DIR / "komga_config.json"):
            if cfg_path.exists():
                try:
                    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    lc = {str(k).lower(): v for k, v in (cfg or {}).items()}
                    url = url or str(lc.get("base_url") or lc.get("url") or lc.get("komga_url") or "").strip().rstrip("/")
                    key = key or str(lc.get("api_key") or lc.get("key") or lc.get("komga_api_key") or "").strip()
                    user = user or str(lc.get("user") or lc.get("username") or "").strip()
                    pwd = pwd or str(lc.get("password") or "").strip()
                except Exception:
                    pass
    return url, key, user, pwd


KOMGA_URL, KOMGA_KEY, KOMGA_USER, KOMGA_PASSWORD = get_komga_creds()
if not KOMGA_URL or not (KOMGA_KEY or (KOMGA_USER and KOMGA_PASSWORD)):
    print("[KomgaMAJ] Configurez KOMGA_URL et KOMGA_API_KEY (ou KOMGA_USER + KOMGA_PASSWORD).", file=sys.stderr)


def komga_req(path, method="GET", payload=None, binary=False):
    if not KOMGA_URL:
        raise RuntimeError("KOMGA_URL non configuré.")
    headers, auth = {}, None
    if KOMGA_KEY:
        headers["X-API-Key"] = KOMGA_KEY
    elif KOMGA_USER and KOMGA_PASSWORD:
        auth = (KOMGA_USER, KOMGA_PASSWORD)
    else:
        raise RuntimeError("Identifiants Komga manquants (KOMGA_API_KEY ou KOMGA_USER + KOMGA_PASSWORD).")
    if payload is not None:
        headers["Content-Type"] = "application/json"
    r = requests.request(method, f"{KOMGA_URL}{path}", headers=headers, auth=auth, json=payload, timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(f"Komga HTTP {r.status_code} ({method} {path}): {r.text[:200]}")
    if binary:
        return r.content, r.headers.get("Content-Type", "image/jpeg")
    return r.json() if r.content else {}


def load_tables():
    author_map, genre_map, fr_dict = {}, {}, set()
    for mod in (m3, m2b):
        if not mod:
            continue
        if not author_map and hasattr(mod, "load_author_mapping"):
            try:
                author_map = mod.load_author_mapping() or {}
            except Exception:
                pass
        if not genre_map and hasattr(mod, "load_genre_mapping"):
            try:
                genre_map = mod.load_genre_mapping() or {}
            except Exception:
                pass
        if not fr_dict:
            for fn in ("load_fr_dict", "load_french_dict", "load_dict_fr"):
                if hasattr(mod, fn):
                    try:
                        fr_dict = getattr(mod, fn)() or set()
                        break
                    except Exception:
                        pass
    return author_map, genre_map, fr_dict


AUTHOR_MAP, GENRE_MAP, FR_DICT = load_tables()


def load_overrides():
    res = {}
    if not OVERRIDE_CSV.exists():
        return res
    with OVERRIDE_CSV.open("r", encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh, delimiter=";"):
            sid = (r.get("series_id") or "").strip()
            src = (r.get("source") or "").strip().lower()
            url = (r.get("url") or "").strip()
            if sid and src and url:
                res[sid] = (src, url)
    return res


def save_override(series_id, raw_url):
    url = raw_url.strip()
    if not url:
        raise ValueError("URL vide.")
    ul = url.lower()
    if "bedetheque.com" in ul:
        src = "bdt"
        if "__10000" not in url and url.endswith(".html"):
            url = url[:-5] + "__10000.html"
    elif "manga-news.com" in ul:
        src = "mn"
    else:
        raise ValueError("URL invalide : bedetheque.com ou manga-news.com attendu.")

    with OVERRIDE_LOCK:
        OVERRIDE_CSV.parent.mkdir(parents=True, exist_ok=True)
        rows, seen = [], {}
        if OVERRIDE_CSV.exists():
            day = datetime.datetime.now().strftime("%Y%m%d")
            bak = OVERRIDE_CSV.with_name(f"{OVERRIDE_CSV.name}.bak_maj_{day}")
            if not bak.exists():
                shutil.copy2(OVERRIDE_CSV, bak)
            with OVERRIDE_CSV.open("r", encoding="utf-8-sig", newline="") as fh:
                for r in csv.DictReader(fh, delimiter=";"):
                    sid = (r.get("series_id") or "").strip()
                    if sid:
                        seen[sid] = len(rows)
                        rows.append((sid, (r.get("source") or "").strip(), (r.get("url") or "").strip()))
        if series_id in seen:
            rows[seen[series_id]] = (series_id, src, url)
        else:
            rows.append((series_id, src, url))
        with OVERRIDE_CSV.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh, delimiter=";")
            w.writerow(["series_id", "source", "url"])
            w.writerows(rows)
    return src, url


def delete_override(series_id):
    with OVERRIDE_LOCK:
        if not OVERRIDE_CSV.exists():
            return False
        rows, removed = [], False
        with OVERRIDE_CSV.open("r", encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh, delimiter=";"):
                sid = (r.get("series_id") or "").strip()
                if not sid:
                    continue
                if sid == series_id:
                    removed = True
                else:
                    rows.append((sid, (r.get("source") or "").strip(), (r.get("url") or "").strip()))
        if removed:
            with OVERRIDE_CSV.open("w", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh, delimiter=";")
                w.writerow(["series_id", "source", "url"])
                w.writerows(rows)
        return removed


class RefreshingFetcher:
    """Invalide les pages Bedetheque/Manga-News dans web_cache.sqlite lors d'une analyse fraîche."""

    def __init__(self, inner, force_refresh=True):
        self._inner = inner
        self._force_refresh = force_refresh
        self._seen = set()

    def _invalidate(self, url):
        for attr in ("conn", "con", "db"):
            con = getattr(self._inner, attr, None)
            if isinstance(con, sqlite3.Connection):
                try:
                    con.execute("DELETE FROM http_cache WHERE url = ?", (url,))
                    con.commit()
                    return
                except Exception:
                    pass
        try:
            con = sqlite3.connect(str(CACHE_DB), timeout=10)
            con.execute("DELETE FROM http_cache WHERE url = ?", (url,))
            con.commit()
            con.close()
        except Exception:
            pass

    def get(self, url, extra_headers=None):
        if self._force_refresh and url not in self._seen:
            self._seen.add(url)
            ul = (url or "").lower()
            now = time.time()
            if any(k in ul for k in ("bedetheque.com", "manga-news.com")):
                if now - RECENT_REFRESH.get(url, 0) > 600:
                    self._invalidate(url)
                    RECENT_REFRESH[url] = now
        return self._inner.get(url, extra_headers=extra_headers)

    def close(self):
        return self._inner.close()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def get_libraries_map():
    libs = komga_req("/api/v1/libraries")
    if isinstance(libs, dict):
        libs = libs.get("content", [])
    return {l["id"]: l["name"] for l in (libs or [])}


def detect_expected_num(book):
    bm = book.get("metadata") or {}
    title = m3.nfc_clean(bm.get("title") or book.get("name") or "")
    if m3.HS_OR_INT_RE.search(title):
        return None
    mt = re.search(r"\b(?:tome|t\.?|vol\.?|livre)\s*0*(\d+)\b", title, re.IGNORECASE)
    if not mt:
        return None
    want = int(mt.group(1))
    cur = m3.extract_book_int_num(book)
    return want if (cur is not None and cur != want) else None


def summarize_book(book):
    bm = book.get("metadata") or {}
    return {
        "id": book["id"],
        "number": str(bm.get("number") or ""),
        "title": m3.nfc_clean(bm.get("title") or book.get("name") or ""),
        "created": (book.get("created") or book.get("fileLastModified") or "")[:19].replace("T", " "),
        "has_isbn": bool((bm.get("isbn") or "").strip()),
        "has_summary": bool((bm.get("summary") or "").strip()),
        "has_authors": bool(bm.get("authors")),
        "has_date": bool((bm.get("releaseDate") or "").strip()),
        "shifted_to": detect_expected_num(book),
    }


_OS_PATH_RE = re.compile(r"(?:^|[\\/ _-])(os|one[- ]?shots?)(?:[\\/ _-]|$)", re.I)


def format_series_card(s, libs, overrides, sample_books):
    sid = s["id"]
    sm = s.get("metadata") or {}
    ov = overrides.get(sid)
    lib_name = libs.get(s.get("libraryId", ""), "?")
    is_os = bool(_OS_PATH_RE.search(str(s.get("url") or "")) or _OS_PATH_RE.search(lib_name))
    return {
        "is_oneshot_folder": is_os,
        "series_id": sid,
        "title": m3.nfc_clean(sm.get("title") or s.get("name") or ""),
        "library_id": s.get("libraryId", ""),
        "library_name": libs.get(s.get("libraryId", ""), "?"),
        "status": sm.get("status") or "ONGOING",
        "books_count": s.get("booksCount", len(sample_books)),
        "total_book_count": sm.get("totalBookCount"),
        "publisher": m3.nfc_clean(sm.get("publisher") or ""),
        "has_summary": bool((sm.get("summary") or "").strip()),
        "genres_count": len(sm.get("genres") or []),
        "tags": list(sm.get("tags") or []),
        "override": {"source": ov[0], "url": ov[1]} if ov else None,
        "recent_books": [summarize_book(b) for b in sample_books],
    }


def fetch_recent_grouped(size=60, library_id=""):
    libs = get_libraries_map()
    overrides = load_overrides()
    payload = {"condition": {"libraryId": {"operator": "is", "value": library_id}}} if library_id else {}
    try:
        resp = komga_req(f"/api/v1/books/list?page=0&size={size}&sort=createdDate,desc", method="POST", payload=payload)
    except Exception:
        resp = komga_req(f"/api/v1/books/list?page=0&size={size}&sort=createdDate,desc", method="POST", payload={})
    books = resp.get("content", []) if isinstance(resp, dict) else (resp or [])
    grouped, order = {}, []
    for b in books:
        if library_id and b.get("libraryId") != library_id:
            continue
        sid = b.get("seriesId")
        if not sid:
            continue
        if sid not in grouped:
            grouped[sid] = []
            order.append(sid)
        grouped[sid].append(b)
    items = []
    for sid in order:
        try:
            s = komga_req(f"/api/v1/series/{sid}")
            items.append(format_series_card(s, libs, overrides, grouped[sid]))
        except Exception:
            continue
    lib_list = [{"id": k, "name": v} for k, v in sorted(libs.items(), key=lambda x: x[1].lower())]
    return {"libraries": lib_list, "series": items}


def search_series(query, library_id=""):
    libs = get_libraries_map()
    overrides = load_overrides()
    lib_q = f"&library_id={library_id}" if library_id else ""
    resp = komga_req(f"/api/v1/series?search={quote(query.strip())}{lib_q}&size=25")
    s_list = resp.get("content", []) if isinstance(resp, dict) else (resp or [])
    items = []
    for s in s_list:
        br = komga_req(f"/api/v1/series/{s['id']}/books?unpaged=true")
        s_books = br.get("content", []) if isinstance(br, dict) else (br or [])
        s_books.sort(key=lambda b: (b.get("metadata") or {}).get("numberSort") or 0)
        incomp = [b for b in s_books if not ((b.get("metadata") or {}).get("isbn") and (b.get("metadata") or {}).get("summary"))]
        sample = incomp[:6] if incomp else s_books[-5:]
        items.append(format_series_card(s, libs, overrides, sample))
    lib_list = [{"id": k, "name": v} for k, v in sorted(libs.items(), key=lambda x: x[1].lower())]
    return {"libraries": lib_list, "series": items}


def fetch_all_series_pages(library_id=""):
    out, page = [], 0
    lib_q = f"&library_id={library_id}" if library_id else ""
    while True:
        resp = komga_req(f"/api/v1/series?page={page}&size=1000{lib_q}")
        content = resp.get("content", []) if isinstance(resp, dict) else (resp or [])
        out.extend(content)
        if not isinstance(resp, dict) or resp.get("last", True) or not content:
            break
        page += 1
    return out


def fetch_all_books_pages(library_id=""):
    out, page = [], 0
    payload = {"condition": {"libraryId": {"operator": "is", "value": library_id}}} if library_id else {}
    while True:
        try:
            resp = komga_req(f"/api/v1/books/list?page={page}&size=1000", method="POST", payload=payload)
        except Exception:
            lib_q = f"&library_id={library_id}" if library_id else ""
            resp = komga_req(f"/api/v1/books?page={page}&size=1000{lib_q}")
        content = resp.get("content", []) if isinstance(resp, dict) else (resp or [])
        out.extend(content)
        if not isinstance(resp, dict) or resp.get("last", True) or not content:
            break
        page += 1
    return out


def detect_series_gaps(books, total_book_count, tags):
    reg_nums = []
    for b in books:
        bm = b.get("metadata") or {}
        title = m3.nfc_clean(bm.get("title") or b.get("name") or "")
        if m3.HS_OR_INT_RE.search(title):
            continue
        n = m3.extract_book_int_num(b)
        if n is not None and n > 0:
            reg_nums.append(n)
    nums = sorted(set(reg_nums))
    gaps = []
    if nums:
        cap = max(len(nums) + 30, 50)
        clean = [n for n in nums if n <= cap] or nums
        max_n = max(clean)
        if max_n <= 250:
            s_clean = set(clean)
            gaps = [i for i in range(1, max_n + 1) if i not in s_clean]
    if total_book_count and total_book_count > len(books) and total_book_count <= 250:
        s_all = set(nums)
        for i in range(1, int(total_book_count) + 1):
            if i not in s_all and i not in gaps:
                gaps.append(i)
        gaps.sort()
    has_incomp_tag = any(t.strip().lower() == "série incomplète" for t in (tags or []))
    return gaps, has_incomp_tag


def get_library_scan(library_id="", force_refresh=False):
    key = library_id or "__ALL__"
    with SCAN_LOCK:
        cached = SCAN_CACHE.get(key)
        if cached and not force_refresh:
            age = (datetime.datetime.now() - cached["ts"]).total_seconds()
            if age < 300:
                return cached

    libs = get_libraries_map()
    overrides = load_overrides()
    series_list = fetch_all_series_pages(library_id=library_id)
    books_list = fetch_all_books_pages(library_id=library_id)

    books_by_sid = {}
    for b in books_list:
        sid = b.get("seriesId")
        if sid:
            books_by_sid.setdefault(sid, []).append(b)

    items = []
    for s in series_list:
        sid = s["id"]
        sm = s.get("metadata") or {}
        s_books = books_by_sid.get(sid, [])
        s_books.sort(key=lambda b: (b.get("metadata") or {}).get("numberSort") or 0)
        summ_books = [summarize_book(b) for b in s_books]

        m_isbn = [b for b in summ_books if not b["has_isbn"]]
        m_syn = [b for b in summ_books if not b["has_summary"]]
        m_aut = [b for b in summ_books if not b["has_authors"]]
        m_date = [b for b in summ_books if not b["has_date"]]
        m_any = [b for b in summ_books if not (b["has_isbn"] and b["has_summary"] and b["has_authors"] and b["has_date"])]
        m_shift = [b for b in summ_books if b["shifted_to"] is not None]

        s_missing = []
        if not (sm.get("summary") or "").strip():
            s_missing.append("Synopsis")
        if not m3.nfc_clean(sm.get("publisher") or ""):
            s_missing.append("Éditeur")
        if not (sm.get("genres") or []):
            s_missing.append("Genres")

        tags = list(sm.get("tags") or [])
        gaps, has_incomp_tag = detect_series_gaps(s_books, sm.get("totalBookCount"), tags)
        ov = overrides.get(sid)

        items.append({
            "series_id": sid,
            "title": m3.nfc_clean(sm.get("title") or s.get("name") or ""),
            "library_id": s.get("libraryId", ""),
            "library_name": libs.get(s.get("libraryId", ""), "?"),
            "status": sm.get("status") or "ONGOING",
            "books_count": s.get("booksCount", len(s_books)),
            "total_book_count": sm.get("totalBookCount"),
            "publisher": m3.nfc_clean(sm.get("publisher") or ""),
            "has_summary": bool((sm.get("summary") or "").strip()),
            "genres_count": len(sm.get("genres") or []),
            "tags": tags,
            "override": {"source": ov[0], "url": ov[1]} if ov else None,
            "all_books": summ_books,
            "m_isbn": m_isbn,
            "m_syn": m_syn,
            "m_aut": m_aut,
            "m_date": m_date,
            "m_any": m_any,
            "m_shift": m_shift,
            "s_missing": s_missing,
            "gaps": gaps,
            "has_incomp_tag": has_incomp_tag,
        })

    lib_list = [{"id": k, "name": v} for k, v in sorted(libs.items(), key=lambda x: x[1].lower())]
    data = {
        "ts": datetime.datetime.now(),
        "libraries": lib_list,
        "items": items,
        "total_series": len(series_list),
        "total_books": len(books_list),
    }
    with SCAN_LOCK:
        SCAN_CACHE[key] = data
    return data


def _ended_incomplete_info(it):
    if (it.get("status") or "").upper() != "ENDED":
        return [], False
    gaps = list(it.get("gaps") or [])
    tot = it.get("total_book_count")
    bc = it.get("books_count", 0)
    is_short = bool(tot and isinstance(tot, int) and bc < tot)
    if is_short and 1 <= tot <= 500:
        present = set()
        for b in it.get("all_books") or []:
            raw = str(b.get("number") or "").strip().replace(",", ".")
            try:
                f = float(raw)
                if f.is_integer() and f >= 1:
                    present.add(int(f))
            except Exception:
                pass
        if present:
            tail = [n for n in range(1, tot + 1) if n not in present]
            gaps = sorted(set(gaps) | set(tail))
    has_tag = bool(it.get("has_incomp_tag"))
    return gaps, bool(gaps or is_short or has_tag)


def query_missing(library_id="", flt="any_meta", sort_by="count", q="", page=1, per_page=50, force_refresh=False, only_verified=False, only_ended_incomplete=False):
    scan = get_library_scan(library_id=library_id, force_refresh=force_refresh)
    q_low = (q or "").strip().lower()
    matched = []
    total_missing_books = 0
    verified_map = load_verified()
    ended_incomplete_count = 0

    for it in scan["items"]:
        _inc_gaps, _is_inc = _ended_incomplete_info(it)
        if _is_inc:
            ended_incomplete_count += 1
        if q_low and q_low not in it["title"].lower() and q_low not in it["publisher"].lower():
            continue

        if only_ended_incomplete:
            if not _is_inc:
                continue
            sample = it["all_books"][-6:]
            if _inc_gaps:
                score = len(_inc_gaps)
                g_txt = ", ".join(f"#{n}" for n in _inc_gaps[:12]) + ("..." if len(_inc_gaps) > 12 else "")
                badge = f"Manquants ({len(_inc_gaps)}) : {g_txt}"
            elif it["total_book_count"] and it["books_count"] < it["total_book_count"]:
                score = it["total_book_count"] - it["books_count"]
                badge = f"{score} tome(s) manquant(s) ({it['books_count']}/{it['total_book_count']})"
            else:
                score = 1
                badge = "Tag 'série incomplète'"
            total_missing_books += score
            max_show = 8
            matched.append({
                "series_id": it["series_id"],
                "title": it["title"],
                "library_id": it["library_id"],
                "library_name": it["library_name"],
                "status": it["status"],
                "books_count": it["books_count"],
                "total_book_count": it["total_book_count"],
                "publisher": it["publisher"],
                "has_summary": it["has_summary"],
                "genres_count": it["genres_count"],
                "tags": it["tags"],
                "override": it["override"],
                "recent_books": sample[:max_show],
                "extra_books_count": max(0, len(sample) - max_show),
                "missing_badge": badge,
                "missing_nums": _inc_gaps,
                "verified": None,
                "_score": score,
            })
            continue

        sample, score, badge = [], 0, ""
        if flt == "any_meta":
            sample = it["m_any"]
            score = len(sample)
            if score:
                badge = f"{score}/{it['books_count']} à enrichir"
        elif flt == "isbn":
            sample = it["m_isbn"]
            score = len(sample)
            if score:
                badge = f"{score}/{it['books_count']} sans ISBN"
        elif flt == "summary":
            sample = it["m_syn"]
            score = len(sample)
            if score:
                badge = f"{score}/{it['books_count']} sans synopsis"
        elif flt == "authors":
            sample = it["m_aut"]
            score = len(sample)
            if score:
                badge = f"{score}/{it['books_count']} sans auteurs"
        elif flt == "date":
            sample = it["m_date"]
            score = len(sample)
            if score:
                badge = f"{score}/{it['books_count']} sans date"
        elif flt == "shifted":
            sample = it["m_shift"]
            score = len(sample)
            if score:
                badge = f"{score} numéro(s) décalé(s)"
        elif flt == "series_meta":
            if it["s_missing"]:
                score = len(it["s_missing"])
                sample = it["all_books"][:4]
                badge = "Série sans : " + ", ".join(it["s_missing"])
        elif flt == "gaps":
            if it["gaps"] or it["has_incomp_tag"]:
                score = len(it["gaps"]) or 1
                sample = it["all_books"][-6:]
                if it["gaps"]:
                    g_txt = ", ".join(f"#{n}" for n in it["gaps"][:10]) + ("..." if len(it["gaps"]) > 10 else "")
                    badge = f"Trous ({len(it['gaps'])}) : {g_txt}"
                else:
                    badge = "Tag 'série incomplète'"
        elif flt == "no_override":
            if not it["override"] and (it["m_any"] or it["s_missing"]):
                sample = it["m_any"] or it["all_books"][:4]
                score = len(it["m_any"]) or len(it["s_missing"])
                badge = f"{len(it['m_any'])} à enrichir (sans override)"

        _ver = verified_map.get(str(it["series_id"]))
        if _ver:
            if _ver.get("books_count") != it["books_count"]:
                remove_verified(it["series_id"])
                verified_map.pop(str(it["series_id"]), None)
                _ver = None
            elif not only_verified:
                continue
        elif only_verified:
            continue

        if only_verified:
            if score <= 0:
                if flt in ("any_meta", "all"):
                    sample = it["m_any"] or it["all_books"][:4]
                    score = max(1, len(it["m_any"]) or len(it["s_missing"]))
                    badge = "Vérifié le " + str(_ver.get("checked_at", ""))[:10]
                else:
                    continue
            else:
                badge = f"Vérifié ({str(_ver.get('checked_at', ''))[:10]}) • {badge}"

        if score <= 0:
            continue

        total_missing_books += len(sample) if flt not in ("series_meta", "gaps") else score
        max_show = 8
        card = {
            "series_id": it["series_id"],
            "title": it["title"],
            "library_id": it["library_id"],
            "library_name": it["library_name"],
            "status": it["status"],
            "books_count": it["books_count"],
            "total_book_count": it["total_book_count"],
            "publisher": it["publisher"],
            "has_summary": it["has_summary"],
            "genres_count": it["genres_count"],
            "tags": it["tags"],
            "override": it["override"],
            "recent_books": sample[:max_show],
            "extra_books_count": max(0, len(sample) - max_show),
            "missing_badge": badge,
            "verified": _ver,
            "_score": score,
        }
        matched.append(card)

    if sort_by == "alpha":
        matched.sort(key=lambda x: x["title"].lower())
    else:
        matched.sort(key=lambda x: (-x["_score"], x["title"].lower()))

    total_matched = len(matched)
    total_pages = max(1, (total_matched + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    start = (page - 1) * per_page
    page_items = matched[start:start + per_page]
    for x in page_items:
        x.pop("_score", None)

    return {
        "libraries": scan["libraries"],
        "ended_incomplete_count": ended_incomplete_count,
        "scanned_at": scan["ts"].strftime("%H:%M:%S"),
        "scanned_series": scan["total_series"],
        "scanned_books": scan["total_books"],
        "matched_series": total_matched,
        "matched_count": total_missing_books,
        "page": page,
        "total_pages": total_pages,
        "series": page_items,
    }


def estimate_web_bounds(web_albums):
    """Calcule le dernier tome régulier (filtre les HS/spéciaux type #1000)."""
    nums = sorted({int(k) for k in web_albums.keys() if isinstance(k, int) or (isinstance(k, str) and k.isdigit())})
    nums = [n for n in nums if n > 0]
    if not nums:
        return None, 0
    regular = [n for n in nums if n <= max(len(nums) + 25, 30)]
    if not regular:
        regular = nums
    return max(regular), len(regular)


def fetch_bdfugue_one(isbn):
    if not (m3c and cffi_requests and isbn):
        return ""
    con = None
    try:
        con = sqlite3.connect(str(CACHE_DB), timeout=10)
        con.execute("CREATE TABLE IF NOT EXISTS bdfugue_isbn (isbn TEXT PRIMARY KEY, summary TEXT)")
        sess = cffi_requests.Session(impersonate="chrome")
        res = m3c.fetch_bdfugue_summary(sess, con, isbn)
        if isinstance(res, tuple):
            res = res[0]
        return (res or "").strip() if isinstance(res, str) else ""
    except Exception:
        return ""
    finally:
        if con:
            con.close()


def append_history(entry):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with HISTORY_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def read_history(limit=25):
    if not HISTORY_LOG.exists():
        return []
    lines = HISTORY_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()
    out = []
    for l in reversed(lines[-limit:]):
        try:
            out.append(json.loads(l))
        except Exception:
            pass
    return out


def analyze_series(series_id, apply=False, force_refresh=True, fix_numbers=False, force_ended=False, use_bdfugue=True):
    with WORK_LOCK:
        libs = get_libraries_map()
        overrides = load_overrides()
        s = komga_req(f"/api/v1/series/{series_id}")
        sm = s.get("metadata") or {}
        s_title = m3.nfc_clean(sm.get("title") or s.get("name") or "")
        lib_name = libs.get(s.get("libraryId", ""), "?")
        is_manga = lib_name.strip().lower() in MANGA_LIBRARIES

        br = komga_req(f"/api/v1/series/{series_id}/books?unpaged=true")
        s_books = br.get("content", []) if isinstance(br, dict) else (br or [])
        s_books.sort(key=lambda b: (b.get("metadata") or {}).get("numberSort") or 0)
        is_oneshot = len(s_books) == 1

        # 1. Numérotation effective (+ détection décalages)
        eff_nums = {}
        num_fixes = {}
        for b in s_books:
            cur = m3.extract_book_int_num(b)
            exp = detect_expected_num(b)
            if exp is not None:
                num_fixes[b["id"]] = (cur, exp)
            eff_nums[b["id"]] = exp if (fix_numbers and exp is not None) else cur

        wanted_nums = {n for n in eff_nums.values() if n is not None}
        nums_needing_summary = {
            eff_nums[b["id"]]
            for b in s_books
            if eff_nums[b["id"]] is not None and not ((b.get("metadata") or {}).get("summary") or "").strip()
        }

        old_status = sm.get("status") or "ONGOING"
        old_summary = (sm.get("summary") or "").strip()
        old_pub = m3.nfc_clean(sm.get("publisher") or "")
        old_genres = sorted({m3.nfc_clean(g).lower() for g in (sm.get("genres") or []) if g.strip()})
        old_tags_raw = [m3.nfc_clean(t) for t in (sm.get("tags") or []) if t.strip()]
        old_tags_low = {t.lower() for t in old_tags_raw}
        old_total = sm.get("totalBookCount")

        # 2. Recherche / récupération web (avec repli automatique MN -> BDT)
        raw_fetcher = m3.CachedFetcher(CACHE_DB)
        fetcher = RefreshingFetcher(raw_fetcher, force_refresh=force_refresh)
        web_data = None
        candidates = []

        try:
            if series_id in overrides:
                ov_src, ov_url = overrides[series_id]
                if ov_src == "bdt":
                    web_data = m3.bdt_parse_series_page(
                        fetcher, ov_url, AUTHOR_MAP,
                        fetch_album_pages=bool(nums_needing_summary),
                        nums_needing_summary=nums_needing_summary,
                        is_oneshot=is_oneshot,
                    )
                elif ov_src == "mn":
                    web_data = m3.mn_parse_series_and_volumes(
                        fetcher, ov_url, AUTHOR_MAP, wanted_nums or {1}, is_oneshot=is_oneshot
                    )
            else:
                min_score = 0.82
                mn_cands = m3.mn_search_series(fetcher, s_title) if is_manga else []
                bdt_cands = m3.bdt_search_series(fetcher, s_title) or []

                for c in (bdt_cands[:3] if bdt_cands else []):
                    candidates.append({"source": "bdt", "label": c.get("label", ""), "score": round(c.get("score", 0), 2), "url": c.get("url", "")})
                for c in (mn_cands[:3] if mn_cands else []):
                    candidates.append({"source": "mn", "label": c.get("label", ""), "score": round(c.get("score", 0), 2), "url": c.get("url", "")})

                mn_data = None
                if is_manga and mn_cands and mn_cands[0]["score"] >= min_score:
                    mn_data = m3.mn_parse_series_and_volumes(
                        fetcher, mn_cands[0]["url"], AUTHOR_MAP, wanted_nums or {1}, is_oneshot=is_oneshot
                    )

                bdt_data = None
                mn_cov = len(set((mn_data or {}).get("albums", {}).keys()) & wanted_nums) if mn_data else 0
                need_bdt = (not mn_data) or (wanted_nums and mn_cov < len(wanted_nums))
                if need_bdt and bdt_cands and bdt_cands[0]["score"] >= min_score:
                    bdt_data, _ = m3.bdt_pick_best_series(
                        fetcher, bdt_cands, min_score, old_pub, s_books,
                        AUTHOR_MAP, bool(nums_needing_summary), nums_needing_summary, is_oneshot
                    )

                if mn_data and bdt_data:
                    bdt_cov = len(set(bdt_data.get("albums", {}).keys()) & wanted_nums)
                    web_data = bdt_data if bdt_cov > mn_cov else mn_data
                else:
                    web_data = bdt_data or mn_data

            if not web_data:
                return {
                    "ok": True,
                    "matched": False,
                    "series_id": series_id,
                    "title": s_title,
                    "library": lib_name,
                    "candidates": _enrich_candidates_covers(series_id, candidates, fetcher),

                    "num_shifts": len(num_fixes),
                    "message": "Aucune fiche web fiable trouvée. Choisis un candidat ci-dessous ou colle une URL Bedetheque / Manga-News.",
                }

            # 3. Analyse fin de série
            web_albums = web_data.get("albums") or {}
            web_status = web_data.get("status") or ""
            web_max_num, web_regular_cnt = estimate_web_bounds(web_albums)
            komga_nums = {n for n in eff_nums.values() if n is not None and n > 0}
            missing_nums = (
                [n for n in range(1, web_max_num + 1) if n not in komga_nums]
                if (web_max_num and web_max_num <= 200) else []
            )
            has_last_vol = bool(web_max_num and web_max_num in komga_nums)
            is_complete_in_komga = has_last_vol and not missing_nums

            end_info = {
                "web_status": web_status or "INCONNU",
                "komga_status": old_status,
                "web_max_num": web_max_num,
                "web_total": web_regular_cnt,
                "komga_count": len(s_books),
                "has_last_vol": has_last_vol,
                "missing_nums": missing_nums[:20],
                "complete_now": bool(web_status == "ENDED" and is_complete_in_komga),
                "warning": "",
            }

            s_patch, s_diffs = {}, []

            if web_status == "ENDED":
                if is_complete_in_komga or force_ended:
                    if old_status != "ENDED":
                        s_patch["status"] = "ENDED"
                        s_patch["statusLock"] = True
                        s_diffs.append(f"statut : {old_status} -> ENDED (série terminée)")
                else:
                    miss_txt = ", ".join(f"#{n}" for n in missing_nums[:8]) + ("..." if len(missing_nums) > 8 else "")
                    end_info["warning"] = (
                        f"Série annoncée Terminée ({web_max_num} tomes sur le web), mais il manque {miss_txt} dans Komga. "
                        "Coche 'Forcer Terminée' si tu veux basculer le statut maintenant."
                    )
                if is_complete_in_komga and "série incomplète" in old_tags_low:
                    new_tags = [t for t in old_tags_raw if t.lower() != "série incomplète"]
                    s_patch["tags"] = new_tags
                    s_patch["tagsLock"] = True
                    s_diffs.append("tag retiré : 'série incomplète'")
                elif not is_complete_in_komga and "série incomplète" not in old_tags_low:
                    new_tags = sorted(set(old_tags_raw + ["série incomplète"]), key=str.lower)
                    s_patch["tags"] = new_tags
                    s_patch["tagsLock"] = True
                    s_diffs.append("tag ajouté : 'série incomplète'")
                if web_max_num and old_total != web_max_num:
                    s_patch["totalBookCount"] = web_max_num
                    s_patch["totalBookCountLock"] = True
                    s_diffs.append(f"totalBookCount : {old_total or '-'} -> {web_max_num}")
            elif web_status and web_status != old_status:
                if not ("série incomplète" in old_tags_low and old_status == "ENDED"):
                    s_patch["status"] = web_status
                    s_patch["statusLock"] = True
                    s_diffs.append(f"statut : {old_status} -> {web_status}")

            if not old_summary and web_data.get("summary"):
                s_patch["summary"] = web_data["summary"]
                s_patch["summaryLock"] = True
                s_diffs.append(f"synopsis série (+{len(web_data['summary'])} car.)")

            if not old_pub and web_data.get("publisher"):
                s_patch["publisher"] = web_data["publisher"]
                s_patch["publisherLock"] = True
                s_diffs.append(f"éditeur : '{web_data['publisher']}'")

            if web_data.get("genres"):
                added_g = m3.map_genres_list(web_data["genres"], GENRE_MAP)
                new_genres = sorted(set(old_genres) | added_g)
                if new_genres != old_genres:
                    s_patch["genres"] = new_genres
                    s_patch["genresLock"] = True
                    s_diffs.append(f"genres : +{sorted(set(new_genres) - set(old_genres))}")

            # 4. Patchs tomes
            albums_by_isbn = {
                re.sub(r"[^0-9Xx]", "", str(a.get("isbn") or "")).upper(): a
                for a in web_albums.values()
                if a.get("isbn")
            }

            book_patches = []
            for b in s_books:
                bm = b.get("metadata") or {}
                b_isbn_clean = re.sub(r"[^0-9Xx]", "", str(bm.get("isbn") or "")).upper()
                b_old_title = m3.nfc_clean(bm.get("title") or b.get("name") or "")
                b_num = eff_nums[b["id"]]

                b_patch, b_diffs = {}, []
                if fix_numbers and b["id"] in num_fixes:
                    old_n, new_n = num_fixes[b["id"]]
                    b_patch["number"] = str(new_n)
                    b_patch["numberLock"] = True
                    b_patch["numberSort"] = float(new_n)
                    b_patch["numberSortLock"] = True
                    b_diffs.append(f"numéro : {old_n} -> {new_n}")

                wa = None
                if b_isbn_clean and b_isbn_clean in albums_by_isbn:
                    wa = albums_by_isbn[b_isbn_clean]
                elif is_oneshot and len(web_albums) == 1 and not m3.HS_OR_INT_RE.search(b_old_title):
                    wa = next(iter(web_albums.values()))
                elif b_num is not None and b_num in web_albums:
                    wa = web_albums[b_num]
                elif not m3.HS_OR_INT_RE.search(b_old_title):
                    mt = re.search(r"\b(?:tome|t\.?|vol\.?)\s*0*(\d+)\b", b_old_title, re.IGNORECASE)
                    if mt and int(mt.group(1)) in web_albums:
                        wa = web_albums[int(mt.group(1))]

                if wa:
                    b_old_syn = (bm.get("summary") or "").strip()
                    b_old_date = (bm.get("releaseDate") or "").strip()
                    b_old_isbn = (bm.get("isbn") or "").strip()
                    b_old_auth = bm.get("authors") or []

                    new_title = m3.compute_target_title_vf(b_old_title, wa.get("title", ""), is_manga, FR_DICT, series_title=s_title)
                    if new_title:
                        b_patch["title"] = new_title
                        b_patch["titleLock"] = True
                        b_diffs.append(f"titre : '{b_old_title}' -> '{new_title}'")

                    if wa.get("authors"):
                        merged = m3.merge_authors(b_old_auth, wa["authors"])
                        old_clean = [{"name": m3.nfc_clean(a.get("name") or ""), "role": (a.get("role") or "").strip()} for a in b_old_auth]
                        if merged != old_clean:
                            b_patch["authors"] = merged
                            b_patch["authorsLock"] = True
                            b_diffs.append(f"auteurs ({len(merged)})")

                    if not b_old_date and wa.get("releaseDate"):
                        b_patch["releaseDate"] = wa["releaseDate"]
                        b_patch["releaseDateLock"] = True
                        b_diffs.append(f"date : {wa['releaseDate']}")

                    if not b_old_isbn:
                        _isbn13 = _to_isbn13(wa.get("isbn")) if wa.get("isbn") else ""
                        _isbn_src = ""
                        if not _isbn13 and "bedetheque.com/" in str(wa.get("url") or ""):
                            try:
                                _eds = m3.bdt_parse_album_editions(fetcher, wa["url"])
                                _isbn13, _best_ed = _pick_best_isbn_edition(_eds)
                                if _isbn13 and _best_ed:
                                    _isbn_src = f" [rééd. {_best_ed.get('code') or '?'}]"
                            except Exception:
                                pass
                        if _isbn13:
                            b_patch["isbn"] = _isbn13
                            b_patch["isbnLock"] = True
                            b_diffs.append(f"ISBN : {_isbn13}{_isbn_src}")

                    eff_isbn = b_patch.get("isbn") or wa.get("isbn") or b_old_isbn
                    chosen_syn = (wa.get("summary") or "").strip()
                    syn_src = ""
                    if not b_old_syn and not chosen_syn and eff_isbn:
                        bnf_syn = m3.bnf_fetch_summary_by_isbn(fetcher, eff_isbn)
                        if bnf_syn:
                            chosen_syn = bnf_syn
                            syn_src = " [BnF]"
                    if not b_old_syn and not chosen_syn and eff_isbn and use_bdfugue:
                        bdf_syn = fetch_bdfugue_one(eff_isbn)
                        if bdf_syn:
                            chosen_syn = bdf_syn
                            syn_src = " [BDfugue]"

                    if not b_old_syn and chosen_syn:
                        b_patch["summary"] = chosen_syn
                        b_patch["summaryLock"] = True
                        b_diffs.append(f"synopsis{syn_src} (+{len(chosen_syn)} car.)")

                if b_patch:
                    book_patches.append({
                        "book_id": b["id"],
                        "label": f"#{bm.get('number', '?')} {b_old_title}",
                        "patch": b_patch,
                        "diffs": b_diffs,
                    })

            with _RAW_PATCHES_LOCK:
                _LAST_RAW_PATCHES[str(series_id)] = {
                    "series_id": str(series_id),
                    "title": s_title,
                    "books_count": len(s_books),
                    "source": (web_data or {}).get("source") or "",
                    "url": (web_data or {}).get("url") or "",
                    "series_patch": dict(s_patch),
                    "series_diffs": list(s_diffs),
                    "book_patches": [dict(bp) for bp in book_patches],
                }

            # 5. Application réelle si demandée
            applied_s, applied_b = False, 0
            if apply:
                if s_patch:
                    komga_req(f"/api/v1/series/{series_id}/metadata", method="PATCH", payload=s_patch)
                    applied_s = True
                for bp in book_patches:
                    komga_req(f"/api/v1/books/{bp['book_id']}/metadata", method="PATCH", payload=bp["patch"])
                    applied_b += 1
                if applied_s or applied_b:
                    with SCAN_LOCK:
                        SCAN_CACHE.clear()
                    append_history({
                        "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "series_id": series_id,
                        "title": s_title,
                        "source": web_data.get("source"),
                        "series_diffs": s_diffs,
                        "books_updated": applied_b,
                    })

            fresh_series, fresh_books = None, None
            marked_verified = False
            if apply:
                s_new = komga_req(f"/api/v1/series/{series_id}")
                br_new = komga_req(f"/api/v1/series/{series_id}/books?unpaged=true")
                b_new = br_new.get("content", []) if isinstance(br_new, dict) else (br_new or [])
                fresh_series = format_series_card(s_new, libs, load_overrides(), [])
                fresh_books = {b["id"]: summarize_book(b) for b in b_new}
                if applied_s or applied_b:
                    remove_verified(series_id)
                else:
                    still_missing = []
                    if not fresh_series.get("has_summary", True):
                        still_missing.append("Syn série")
                    if not fresh_series.get("publisher"):
                        still_missing.append("Éditeur")
                    if not fresh_series.get("genres_count"):
                        still_missing.append("Genres")
                    if any(not fb.get("has_isbn") for fb in fresh_books.values()):
                        still_missing.append("ISBN")
                    if any(not fb.get("has_summary") for fb in fresh_books.values()):
                        still_missing.append("Syn tomes")
                    if any(not fb.get("has_authors") for fb in fresh_books.values()):
                        still_missing.append("Auteurs")
                    if any(not fb.get("has_date") for fb in fresh_books.values()):
                        still_missing.append("Dates")
                    if still_missing:
                        save_verified(series_id, {
                            "series_id": series_id,
                            "title": s_title,
                            "checked_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "books_count": int(fresh_series.get("books_count") or len(b_new)),
                            "source": web_data.get("source", "?"),
                            "missing": still_missing,
                        })
                        marked_verified = True
                    else:
                        remove_verified(series_id)

            return {
                "ok": True,
                "matched": True,
                "applied": apply,
                "marked_verified": marked_verified,
                "series_id": series_id,
                "title": s_title,
                "library": lib_name,
                "source": web_data.get("source", "?"),
                "web_url": web_data.get("url", ""),
                "web_title": web_data.get("title", ""),
                "end_info": end_info,
                "num_shifts": len(num_fixes),
                "series_diffs": s_diffs,
                "book_changes": [{"label": bp["label"], "diffs": bp["diffs"]} for bp in book_patches],
                "candidates": _enrich_candidates_covers(series_id, candidates, fetcher),
                "fresh_series": fresh_series,
                "fresh_books": fresh_books,
            }
        finally:
            fetcher.close()


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>KomgaMAJ — Enrichissement Nouveautés</title>
<style>
  :root { --bg:#0f172a; --card:#1e293b; --muted:#94a3b8; --text:#f1f5f9; --accent:#38bdf8; --ok:#22c55e; --warn:#f59e0b; --err:#ef4444; --bd:#334155; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--text); }
  header { position:sticky; top:0; z-index:10; background:#0b1220ee; backdrop-filter:blur(8px); border-bottom:1px solid var(--bd); padding:12px 20px; display:flex; flex-wrap:wrap; gap:10px; align-items:center; justify-content:space-between; }
  h1 { margin:0; font-size:18px; display:flex; align-items:center; gap:8px; }
  .bar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
  input, select, button { background:#0f172a; color:var(--text); border:1px solid var(--bd); border-radius:8px; padding:7px 11px; font-size:13px; }
  button { cursor:pointer; font-weight:600; transition:.15s; }
  button:hover { border-color:var(--accent); }
  button.primary { background:#0284c7; border-color:#0284c7; }
  button.primary:hover { background:#0369a1; }
  button.ok { background:#15803d; border-color:#15803d; }
  button.ok:hover { background:#166534; }
  button.ghost { background:transparent; }
  button:disabled { opacity:.5; cursor:wait; }
  main { max-width:1280px; margin:18px auto; padding:0 16px 40px; }
  .opts { display:flex; flex-wrap:wrap; gap:14px; align-items:center; background:var(--card); border:1px solid var(--bd); border-radius:10px; padding:10px 14px; margin-bottom:16px; font-size:13px; color:var(--muted); }
  .opts label { display:flex; align-items:center; gap:6px; cursor:pointer; color:var(--text); }
  .grid { display:flex; flex-direction:column; gap:14px; }
  .card { background:var(--card); border:1px solid var(--bd); border-radius:12px; padding:14px; display:grid; grid-template-columns:72px 1fr; gap:14px; }
  .thumb { width:72px; height:104px; object-fit:cover; border-radius:7px; background:#0b1220; border:1px solid var(--bd); }
  .top { display:flex; flex-wrap:wrap; justify-content:space-between; gap:8px; align-items:flex-start; }
  .title { font-size:16px; font-weight:700; }
  .meta { font-size:12px; color:var(--muted); margin-top:3px; display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
  .pill { display:inline-block; padding:2px 7px; border-radius:999px; font-size:11px; font-weight:600; background:#334155; color:#e2e8f0; }
  .pill.ok { background:#14532d; color:#86efac; }
  .pill.warn { background:#78350f; color:#fde68a; }
  .pill.err { background:#7f1d1d; color:#fca5a5; }
  .pill.info { background:#0c4a6e; color:#7dd3fc; }
  .books { margin-top:10px; display:flex; flex-direction:column; gap:5px; }
  .book { font-size:12.5px; background:#0f172a; border:1px solid #263244; border-radius:7px; padding:6px 10px; display:flex; flex-wrap:wrap; justify-content:space-between; gap:8px; align-items:center; }
  .flags { display:flex; gap:5px; flex-wrap:wrap; }
  .actions { margin-top:10px; display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
  .ov-row { margin-top:8px; display:flex; flex-wrap:wrap; gap:6px; align-items:center; }
  .ov-row input { flex:1; min-width:260px; font-size:12px; }
  .res { margin-top:10px; background:#0b1220; border:1px solid var(--bd); border-radius:8px; padding:10px 12px; font-size:12.5px; }
  .res ul { margin:6px 0 0 18px; padding:0; }
  .res li { margin:3px 0; }
  .banner { padding:7px 10px; border-radius:7px; margin:6px 0; font-size:12.5px; }
  .banner.ok { background:#14532d88; border:1px solid #22c55e66; }
  .banner.warn { background:#78350f88; border:1px solid #f59e0b66; }
  .cand { display:flex; flex-wrap:wrap; gap:6px; align-items:center; margin-top:6px; }
  .hist { margin-top:24px; background:var(--card); border:1px solid var(--bd); border-radius:10px; padding:12px 14px; font-size:12.5px; }
  .hist h2 { margin:0 0 8px; font-size:14px; color:var(--muted); }
  a { color:var(--accent); text-decoration:none; }
  a:hover { text-decoration:underline; }
  .tabs { display:flex; gap:6px; align-items:center; }
  .tab { background:transparent; border:1px solid var(--bd); color:var(--muted); padding:6px 12px; border-radius:8px; font-size:13px; }
  .tab.active { background:#0284c7; border-color:#0284c7; color:#fff; }
  .more-books { font-size:12px; color:var(--muted); padding:3px 6px; }
  .pager { display:flex; gap:10px; justify-content:center; align-items:center; margin-top:16px; font-size:13px; color:var(--muted); }

.ed-backdrop{position:fixed;inset:0;background:rgba(0,0,0,.72);display:none;align-items:center;justify-content:center;z-index:9999;padding:16px}
.ed-backdrop.open{display:flex}
.ed-modal{background:var(--card,#181c24);color:var(--text,#e6edf3);border:1px solid var(--border,#2d333b);border-radius:12px;width:min(1100px,96vw);max-height:90vh;display:flex;flex-direction:column;overflow:hidden}
.ed-head{display:flex;justify-content:space-between;align-items:center;padding:12px 16px;border-bottom:1px solid var(--border,#2d333b)}
.ed-body{display:grid;grid-template-columns:220px 1fr;gap:16px;padding:16px;overflow:auto}
.ed-ref{position:sticky;top:0;text-align:center}
.ed-ref img{width:100%;border-radius:8px;border:1px solid var(--border,#2d333b)}
.ed-list{display:flex;flex-direction:column;gap:10px}
.ed-card{display:grid;grid-template-columns:82px 1fr auto;gap:12px;align-items:center;padding:10px;border:1px solid var(--border,#2d333b);border-radius:8px;background:rgba(255,255,255,.02)}
.ed-card img{width:82px;height:112px;object-fit:cover;border-radius:5px;background:#111}
.ed-meta{font-size:12px;line-height:1.45}
@media(max-width:720px){.ed-body{grid-template-columns:1fr}.ed-ref img{max-width:160px}}


.mode-switch{display:inline-flex;align-items:center;gap:4px;background:rgba(255,255,255,.04);border:1px solid var(--border,#2d333b);border-radius:8px;padding:3px;margin-left:8px}
.mode-btn{border:none;background:transparent;color:var(--muted,#94a3b8);padding:5px 10px;border-radius:6px;cursor:pointer;font-size:12px;font-weight:600}
.mode-btn.active{background:#0284c7;color:#fff}
.mode-btn.semi.active{background:#7c3aed;color:#fff}
.mode-btn:disabled{opacity:.42;cursor:not-allowed}
.semi-bar{border-color:#7c3aed !important;background:rgba(124,58,237,.08) !important;gap:10px;flex-wrap:wrap}
.semi-pill-btn{border:1px solid rgba(255,255,255,.15);background:rgba(255,255,255,.04);color:inherit;padding:4px 9px;border-radius:999px;font-size:12px;cursor:pointer}
.semi-pill-btn.active{background:#7c3aed;border-color:#a78bfa;color:#fff}
.semi-box{margin-top:8px;padding:9px 11px;border-radius:8px;border:1px solid rgba(124,58,237,.45);background:rgba(124,58,237,.08);font-size:12.5px}
.semi-box.semi-cand{border-color:rgba(245,158,11,.5);background:rgba(245,158,11,.08)}
.semi-link{color:#38bdf8;text-decoration:underline;word-break:break-all}
.semi-link:hover{color:#7dd3fc}
.semi-box.empty{border-color:rgba(148,163,184,.3);background:rgba(148,163,184,.06)}
.semi-box.applied{border-color:rgba(34,197,94,.45);background:rgba(34,197,94,.08)}
.semi-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.semi-details{margin-top:8px;padding-top:8px;border-top:1px solid rgba(255,255,255,.1);display:flex;flex-direction:column;gap:5px}
.semi-row{display:flex;align-items:flex-start;gap:8px;padding:4px 6px;border-radius:6px;background:rgba(0,0,0,.18)}
.semi-row label{display:flex;align-items:flex-start;gap:7px;flex:1;cursor:pointer;line-height:1.35}
.semi-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:6px}

</style>
</head>
<body>
<header>
  <div class="bar">
    <h1>📚 KomgaMAJ</h1>
    <div class="mode-switch" title="Choisir le mode de fonctionnement">
      <button id="modeManual" class="mode-btn active" onclick="setAppMode('manual')">✋ Manuel</button>
      <button id="modeSemi" class="mode-btn semi" onclick="setAppMode('semi_auto')">⚡ Semi-Auto</button>
      <button id="modeAuto" class="mode-btn" disabled title="Mode Auto complet verrouillé pour le moment">🔒 Auto</button>
    </div>
    <div class="tabs">
      <button id="tabRecent" class="tab active" onclick="switchTab('recent')">🆕 Nouveautés</button>
      <button id="tabMissing" class="tab" onclick="switchTab('missing')">🔎 Métadonnées</button>
      <button id="tabIncomplete" class="tab" onclick="switchTab('incomplete')">📦 Tomes manquants <span id="incCount"></span></button>
      <button id="tabVerified" class="tab" onclick="switchTab('verified')">✅ Vérifiés <span id="verCount"></span></button>
    </div>
  </div>
  <div class="bar">
    <select id="libFilter"><option value="">Toutes bibliothèques</option></select>
    <select id="sizeFilter">
      <option value="30">30 derniers tomes</option>
      <option value="60" selected>60 derniers tomes</option>
      <option value="120">120 derniers tomes</option>
    </select>
    <input id="searchBox" placeholder="Chercher une série..." style="width:200px">
    <button onclick="doSearch()">Chercher</button>
    <button class="primary" onclick="loadRecent()">🔄 Nouveautés</button>
  </div>
</header>

<main>
  <div class="opts">
    <label><input type="checkbox" id="optRefresh" checked> Rafraîchir le cache web</label>
    <label><input type="checkbox" id="optBdfugue" checked> Rattrapage BDfugue</label>
    <label><input type="checkbox" id="optFixNum" checked> Recaler les numéros décalés (sans renommer les CBZ)</label>
    <label><input type="checkbox" id="optForceEnd" checked> Forcer Terminée même si tomes manquants</label>
    <span id="statusLine" style="margin-left:auto;"></span>
  </div>

  <div id="semiBar" class="opts semi-bar" style="display:none;">
    <strong style="color:#c4b5fd">⚡ Semi-Auto</strong>
    <button id="semiBtnStart" class="primary" onclick="semiControl('start')">▶ Lancer</button>
    <button id="semiBtnPause" style="display:none" onclick="semiControl('pause')">⏸ Pause</button>
    <button id="semiBtnResume" style="display:none" class="primary" onclick="semiControl('resume')">▶ Reprendre</button>
    <button onclick="semiControl('reset')" title="Vider les propositions et relancer le scan de fond">🗑 Relancer tout</button>
    <span style="opacity:.4">|</span>
    <button id="semiViewFound" class="semi-pill-btn" onclick="loadSemiView('found')">✨ Propositions <span id="semiCntFound">(0)</span></button>
    <button id="semiViewCand" class="semi-pill-btn" onclick="loadSemiView('candidates')">🎯 Overrides <span id="semiCntCand">(0)</span></button>
    <button id="semiViewEmpty" class="semi-pill-btn" onclick="loadSemiView('empty')">— Rien trouvé <span id="semiCntEmpty">(0)</span></button>
    <span id="semiProgress" style="margin-left:auto;font-size:12px;color:#e2e8f0;"></span>
  </div>

  <div id="missingBar" class="opts" style="display:none; border-color:#0284c7;">
    <select id="missingFilter" onchange="loadMissing(1, false)">
      <option value="any_meta">Toute métadonnée tome manquante</option>
      <option value="isbn">Tomes sans ISBN</option>
      <option value="summary">Tomes sans Synopsis</option>
      <option value="authors">Tomes sans Auteurs</option>
      <option value="date">Tomes sans Date</option>
      <option value="series_meta">Métadonnées série manquantes (Syn/Édit/Genres)</option>
      <option value="shifted">Numéros décalés (Tome X ≠ #)</option>
      <option value="gaps">Trous de tomes / Séries incomplètes</option>
      <option value="no_override">Métadonnées à enrichir (sans override)</option>
    </select>
    <select id="missingSort" onchange="loadMissing(1, false)">
      <option value="count">Tri : Plus de manquants d'abord</option>
      <option value="alpha">Tri : Alphabétique</option>
    </select>
    <input id="missingQuery" placeholder="Filtrer les résultats..." style="width:190px">
    <button class="primary" onclick="loadMissing(1, true)">🔄 Rescanner Komga</button>
    <button id="btnCopyInc" style="display:none" onclick="copyIncompleteList()" title="Copier la liste des séries et tomes manquants">📋 Copier la liste</button>
    <span id="missingStats" style="margin-left:auto; color:var(--text);"></span>
  </div>

  <div id="list" class="grid"></div>
  <div id="pager" class="pager"></div>

  <div class="hist">
    <h2>Dernières mises à jour appliquées</h2>
    <div id="history">Chargement...</div>
  </div>
</main>

<script>
const esc = s => String(s ?? "").replace(/[&<>"']/g, m => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[m]));
let currentSeries = [];

function getOpts() {
  return {
    force_refresh: document.getElementById("optRefresh").checked,
    use_bdfugue: document.getElementById("optBdfugue").checked,
    fix_numbers: document.getElementById("optFixNum").checked,
    force_ended: document.getElementById("optForceEnd").checked,
  };
}

function populateLibs(libs) {
  const sel = document.getElementById("libFilter");
  if (sel.options.length > 1) return;
  libs.forEach(l => {
    const o = document.createElement("option");
    o.value = l.id; o.textContent = l.name;
    sel.appendChild(o);
  });
}

function renderCardInner(s) {
  const stCls = s.status === "ENDED" ? "ok" : (s.status === "ABANDONED" ? "err" : "info");
  const tot = s.total_book_count ? `${s.books_count}/${s.total_book_count}` : `${s.books_count} t.`;
  const osBadge = s.is_oneshot_folder ? `<span class="pill info" title="One-Shot">OS</span>` : "";
  const ovBadge = s.override ? `<span class="pill ok">Override ${esc(s.override.source.toUpperCase())}</span>` : "";
  const hasIncompTag = (s.tags || []).some(t => t.toLowerCase() === "série incomplète");
  const isShortCount = s.total_book_count && s.books_count < s.total_book_count;
  const incompTag = hasIncompTag
    ? `<span class="pill warn">série incomplète</span>`
    : (isShortCount ? `<span class="pill warn">incomplète (${s.books_count}/${s.total_book_count})</span>` : "");
  const booksHtml = s.recent_books.map(b => {
    const f = (ok, lbl) => `<span class="pill ${ok ? "ok" : "warn"}">${ok ? "✓" : "✗"} ${lbl}</span>`;
    const sh = b.shifted_to ? `<span class="pill err">Décalé -> #${b.shifted_to}</span>` : "";
    return `<div class="book">
      <div><strong>#${esc(b.number)}</strong> ${esc(b.title)} <span style="color:var(--muted);font-size:11px">${esc(b.created)}</span></div>
      <div class="flags">${sh}${f(b.has_isbn,"ISBN")}${f(b.has_summary,"Syn")}${f(b.has_authors,"Aut")}${f(b.has_date,"Date")}<button style="padding:2px 6px;font-size:11px;margin-left:4px" onclick="openEditions('${s.series_id}','${b.id}','${esc(b.number)}','${esc(b.title).replace(/'/g,'\\\'')}')">📚 Éd.</button></div>
    </div>`;
  }).join("");

  const verBtn = (activeTab === "verified" && s.verified)
    ? `<button onclick="toggleVerified('${s.series_id}', 'remove', 0, '', this)" title="Réintégrer dans Métadonnées">↩ Réintégrer</button>`
    : (activeTab === "missing"
        ? `<button data-title="${esc(s.title)}" onclick="toggleVerified('${s.series_id}', 'add', ${s.books_count || 0}, this.getAttribute('data-title'), this)" title="Déplacer vers Vérifiés">✓ Vérifié</button>`
        : "");
  return `<img class="thumb" src="/api/thumb/${s.series_id}" loading="lazy" alt="">
    <div>
      <div class="top">
        <div>
          <div class="title">${esc(s.title)}</div>
          <div class="meta">
            <span class="pill">${esc(s.library_name)}</span>
            <span class="pill ${stCls}">${esc(s.status)}</span>
            <span class="pill">${esc(tot)}</span>
${osBadge}
            ${s.publisher ? `<span>${esc(s.publisher)}</span>` : `<span style="color:var(--warn)">Sans éditeur</span>`}
            ${ovBadge}${incompTag}${s.missing_badge ? `<span class="pill ${s.missing_badge.startsWith("Trous") || s.missing_badge.toLowerCase().includes("manquant") || s.missing_badge.includes("incomplète") ? "warn" : "info"}">${esc(s.missing_badge)}</span>` : ""}
          </div>
        </div>
        <div class="actions" style="margin-top:0">
          <button onclick="runAnalyze('${s.series_id}', false, this)">🔍 Aperçu</button>
          <button class="ok" onclick="runAnalyze('${s.series_id}', true, this)">✅ Appliquer</button>
          ${verBtn}
        </div>
      </div>
      <div class="books">${booksHtml}${s.extra_books_count ? `<div class="more-books">… et ${s.extra_books_count} autre(s) tome(s) concerné(s) (Appliquer traite toute la série)</div>` : ""}</div>
      <div class="ov-row">
        <input id="ov-${s.series_id}" value="${esc(s.override ? s.override.url : "")}" placeholder="Coller une URL Bedetheque ou Manga-News (override)...">
        <button onclick="saveOv('${s.series_id}', this)">💾 Override</button>
        ${s.override ? `<button class="ghost" onclick="delOv('${s.series_id}', this)">🗑️</button>` : ""}
      </div>
      <div id="res-${s.series_id}"></div>
    </div>`;
}

function updateSeriesCard(sid, freshSeries, freshBooks) {
  const idx = currentSeries.findIndex(x => x.series_id === sid);
  if (idx === -1) return;
  const old = currentSeries[idx];
  const updated = {
    ...old,
    ...freshSeries,
    missing_badge: "",
    recent_books: old.recent_books.map(b => (freshBooks && freshBooks[b.id]) ? freshBooks[b.id] : b),
  };
  currentSeries[idx] = updated;
  const card = document.getElementById(`card-${sid}`);
  if (card) card.innerHTML = renderCardInner(updated);
}

function renderList(series) {
  currentSeries = series;
  const root = document.getElementById("list");
  if (!series.length) {
    root.innerHTML = `<div class="card" style="grid-template-columns:1fr">Aucune série trouvée.</div>`;
    return;
  }
  root.innerHTML = series.map(s => `<div class="card" id="card-${s.series_id}">${renderCardInner(s)}</div>`).join("");
  if (typeof decorateSemiCards === "function") decorateSemiCards();
}

async function loadRecent() {
  const lib = document.getElementById("libFilter").value;
  const size = document.getElementById("sizeFilter").value;
  document.getElementById("statusLine").textContent = "Chargement des nouveautés...";
  const r = await fetch(`/api/recent?size=${size}&library_id=${encodeURIComponent(lib)}`);
  const d = await r.json();
  populateLibs(d.libraries || []);
  renderList(d.series || []);
  document.getElementById("statusLine").textContent = `${(d.series || []).length} série(s) récente(s)`;
  loadHistory();
}

async function doSearch() {
  const q = document.getElementById("searchBox").value.trim();
  if (!q) return loadRecent();
  const lib = document.getElementById("libFilter").value;
  document.getElementById("statusLine").textContent = "Recherche...";
  const r = await fetch(`/api/search?q=${encodeURIComponent(q)}&library_id=${encodeURIComponent(lib)}`);
  const d = await r.json();
  populateLibs(d.libraries || []);
  renderList(d.series || []);
  document.getElementById("statusLine").textContent = `${(d.series || []).length} résultat(s) pour "${q}"`;
}

async function fetchJson(url, opts) {
  const r = await fetch(url, opts);
  const txt = await r.text();
  try {
    return JSON.parse(txt);
  } catch (_) {
    throw new Error(`Réponse non-JSON (HTTP ${r.status}). Le serveur ou le proxy a coupé la connexion.`);
  }
}

async function runAnalyze(sid, apply, btn) {
  const box = document.getElementById(`res-${sid}`);
  const label = apply ? "Application en cours" : "Analyse web en cours";
  if (btn) btn.disabled = true;
  box.innerHTML = `<div class="res">⏳ ${label}…</div>`;
  try {
    const start = await fetchJson("/api/analyze", {
      method: "POST",
      headers: {"Content-Type":"application/json"},
      body: JSON.stringify({series_id: sid, apply, ...getOpts()})
    });
    if (!start.ok) throw new Error(start.error || "Erreur au lancement");

    let d = null;
    if (start.job_id) {
      while (true) {
        await new Promise(res => setTimeout(res, 1500));
        const st = await fetchJson(`/api/job/${start.job_id}`);
        if (st.status === "running") {
          box.innerHTML = `<div class="res">⏳ ${label}… (${st.elapsed || 0}s)</div>`;
          continue;
        }
        if (!st.ok || st.status === "error") {
          throw new Error(st.error || "Erreur pendant le traitement");
        }
        d = st.data;
        break;
      }
    } else {
      d = start;
    }

    if (!d || !d.ok) throw new Error((d && d.error) || "Erreur inconnue");
    if (apply && d.fresh_series) {
      updateSeriesCard(sid, d.fresh_series, d.fresh_books);
    }
    renderResult(sid, d);
    if (apply) loadHistory();
  } catch (e) {
    box.innerHTML = `<div class="res"><span class="pill err">Erreur</span> ${esc(e.message)}</div>`;
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderResult(sid, d) {
  const box = document.getElementById(`res-${sid}`);
  if (!d.matched) {
    const cands = (d.candidates || []).map(c => {
      const sim = (c.similarity !== undefined && c.similarity !== null)
        ? `<span class="pill ${c.similarity >= 75 ? "ok" : (c.similarity >= 55 ? "info" : "warn")}">${c.similarity}%</span>` : "";
      const cImg = c.cover_url
        ? `<img src="/api/bdt_img?url=${encodeURIComponent(c.cover_url)}" style="height:64px;width:45px;object-fit:cover;border-radius:4px;border:1px solid #334155" loading="lazy" alt="">` : "";
      return `<div class="cand" style="display:flex;align-items:center;gap:8px;margin-top:6px">
        <img src="/api/thumb/${sid}" style="height:64px;width:45px;object-fit:cover;border-radius:4px;opacity:.85" title="Komga T#1" loading="lazy" alt="">
        ${cImg}
        <div style="flex:1;min-width:0">
          <span class="pill">${esc(c.source.toUpperCase())} ${c.score}</span> ${sim}
          <a href="${esc(c.url)}" target="_blank" rel="noopener">${esc(c.label)} ↗</a>
        </div>
        <button onclick="pickCand('${sid}', '${esc(c.url)}', this)">Utiliser</button>
      </div>`;
    }).join("");
    box.innerHTML = `<div class="res"><div class="banner warn">${esc(d.message)}</div>${cands || "Aucun candidat proposé."}</div>`;
    return;
  }
  const ei = d.end_info || {};
  let banners = "";
  if (ei.complete_now) {
    banners += `<div class="banner ok">🏁 Fin de série détectée et complète dans Komga (${ei.web_max_num} tomes) !</div>`;
  } else if (ei.warning) {
    banners += `<div class="banner warn">⚠️ ${esc(ei.warning)}</div>`;
  }
  if (d.marked_verified) {
    banners += `<div class="banner info">✅ Aucune nouvelle métadonnée trouvée — série basculée dans l'onglet <strong>Vérifiés</strong>.</div>`;
    refreshVerCount();
  }
  if (d.num_shifts && !document.getElementById("optFixNum").checked) {
    banners += `<div class="banner warn">🔢 ${d.num_shifts} tome(s) avec numéro décalé détecté(s). Coche "Recaler les numéros" en haut si besoin.</div>`;
  }
  const sList = (d.series_diffs || []).map(x => `<li><strong>Série :</strong> ${esc(x)}</li>`).join("");
  const bList = (d.book_changes || []).map(b => `<li><strong>${esc(b.label)} :</strong> ${esc(b.diffs.join(" | "))}</li>`).join("");
  const empty = (!sList && !bList) ? `<div style="color:var(--ok);margin-top:6px">✓ Déjà tout à jour !</div>` : `<ul>${sList}${bList}</ul>`;
  const tag = d.applied ? `<span class="pill ok">APPLIQUÉ</span>` : `<span class="pill info">APERÇU</span>`;

  box.innerHTML = `<div class="res">
    <div>${tag} Source : <a href="${esc(d.web_url)}" target="_blank">${esc(d.source)} — ${esc(d.web_title)}</a>
      | Statut web : <strong>${esc(ei.web_status)}</strong> (${ei.web_max_num || "?"} t.)</div>
    ${banners}
    ${empty}
  </div>`;
}

async function pickCand(sid, url, btn=null) {
  document.getElementById(`ov-${sid}`).value = url;
  await saveOv(sid, btn, true);
}

async function saveOv(sid, btn, autoPreview=false, forcedUrl=null) {
  const inp = document.getElementById(`ov-${sid}`);
  const url = (forcedUrl || (inp ? inp.value : "")).trim();
  if (!url) return;
  if (forcedUrl && inp) inp.value = forcedUrl;
  const oldTxt = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "⏳ Chargement..."; }
  const resEl = document.getElementById(`res-${sid}`);
  if (resEl) {
    resEl.style.display = "block";
    resEl.innerHTML = `<div class="muted" style="padding:8px 0">⏳ ${forcedUrl ? "Enregistrement de l'édition" : "Recherche des éditions"}...</div>`;
  }
  try {
    const r = await fetch("/api/override", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({series_id: sid, url, force: Boolean(forcedUrl)})
    });
    const d = await r.json();
    if (!d.ok) throw new Error(d.error);
    if (d.choose_edition && d.editions?.length) {
      const kImg = document.querySelector(`#card-${sid} img`)?.getAttribute("src") || "";
      const _e = s => String(s || "").replace(/[&<>"']/g, m => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[m]));
      const rows = d.editions.map(ed => {
        const s = ed.similarity, sc = s >= 75 ? "#22c55e" : s >= 50 ? "#f59e0b" : "#94a3b8";
        const badge = s != null ? `<span style="background:${sc}22;color:${sc};border:1px solid ${sc}66;padding:2px 6px;border-radius:6px;font-size:11px;font-weight:700">${s}%</span>` : "";
        const kTh = kImg ? `<img src="${_e(kImg)}" style="height:68px;width:48px;object-fit:cover;border-radius:4px;border:1px solid #334155">` : "";
        const cov = ed.cover_url ? `<img src="/api/bdt_img?url=${encodeURIComponent(ed.cover_url)}" style="height:68px;width:48px;object-fit:cover;border-radius:4px;border:1px solid #334155">` : "";
        const meta = [ed.publisher, ed.year, ed.count ? `${ed.count} t. (${ed.range})` : ""].filter(Boolean).join(" · ");
        return `<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px;margin-top:6px;background:#0f172a;border:1px solid #1e293b;border-radius:8px"><div style="display:flex;align-items:center;gap:8px;min-width:0">${kTh}${cov}<div style="min-width:0"><div style="font-weight:600;color:#e2e8f0">${_e(ed.label)}${ed.title ? " — " + _e(ed.title) : ""} ${badge}</div><div class="muted" style="font-size:12px">${_e(meta)}</div><a href="${_e(ed.url)}" target="_blank" style="font-size:11px;color:#38bdf8;word-break:break-all">${_e(ed.url)}</a></div></div><button class="btn-primary" style="white-space:nowrap" data-url="${_e(ed.url)}" onclick="saveOv('${sid}', this, false, this.dataset.url)">✓ Choisir cette édition</button></div>`;
      }).join("");
      if (resEl) resEl.innerHTML = `<div style="padding:6px 0"><div style="font-weight:600;color:#fbbf24;margin-bottom:4px">📚 ${d.editions.length} éditions détectées sur Manga-News — choisis celle qui correspond :</div>${rows}</div>`;
      return;
    }
    const idx = currentSeries.findIndex(x => x.series_id === sid);
    if (idx !== -1) {
      currentSeries[idx].override = {source: d.source, url: d.url};
      const card = document.getElementById(`card-${sid}`);
      if (card) card.innerHTML = renderCardInner(currentSeries[idx]);
      const resEl2 = document.getElementById(`res-${sid}`);
      if (resEl2) { resEl2.style.display = "block"; resEl2.innerHTML = `<div class="muted" style="padding:8px 0">⏳ Override enregistré (${d.source || "web"}), analyse en cours...</div>`; }
    }
    await runAnalyze(sid, false);
  } catch (e) {
    if (resEl) resEl.innerHTML = `<div style="color:#f87171;padding:8px 0">❌ Erreur override : ${e.message}</div>`;
    alert("Erreur override : " + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = oldTxt || "💾"; }
  }
}

async function delOv(sid, btn) {
  if (btn) btn.disabled = true;
  await fetch("/api/override", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({series_id: sid, delete: true})
  });
  const idx = currentSeries.findIndex(x => x.series_id === sid);
  if (idx !== -1) {
    currentSeries[idx].override = null;
    const card = document.getElementById(`card-${sid}`);
    if (card) card.innerHTML = renderCardInner(currentSeries[idx]);
  }
}

async function loadHistory() {
  const r = await fetch("/api/history");
  const d = await r.json();
  const h = d.history || [];
  document.getElementById("history").innerHTML = h.length
    ? h.map(x => `<div><span style="color:var(--muted)">${esc(x.ts)}</span> — <strong>${esc(x.title)}</strong> (${esc(x.source)}) : ${x.books_updated} tome(s)${x.series_diffs?.length ? " | " + esc(x.series_diffs.join(", ")) : ""}</div>`).join("")
    : "Aucune mise à jour enregistrée pour l'instant.";
}

let activeTab = "recent";
let missingPage = 1;

function switchTab(tab) {
  activeTab = tab;
  document.getElementById("tabRecent").classList.toggle("active", tab === "recent");
  document.getElementById("tabMissing").classList.toggle("active", tab === "missing");
  document.getElementById("tabIncomplete").classList.toggle("active", tab === "incomplete");
  document.getElementById("tabVerified").classList.toggle("active", tab === "verified");
  document.getElementById("missingBar").style.display = (tab === "missing" || tab === "verified" || tab === "incomplete") ? "flex" : "none";
  document.getElementById("missingFilter").style.display = tab === "incomplete" ? "none" : "";
  document.getElementById("btnCopyInc").style.display = tab === "incomplete" ? "" : "none";
  document.getElementById("sizeFilter").style.display = tab === "recent" ? "" : "none";
  document.getElementById("pager").innerHTML = "";
  if (tab === "missing" || tab === "verified" || tab === "incomplete") {
    loadMissing(1, false);
  } else {
    loadRecent();
  }
}

function renderPager(page, totalPages) {
  const el = document.getElementById("pager");
  if (!totalPages || totalPages <= 1) { el.innerHTML = ""; return; }
  el.innerHTML = `
    <button ${page <= 1 ? "disabled" : ""} onclick="loadMissing(${page - 1}, false)">◀ Précédent</button>
    <span>Page <strong>${page}</strong> / ${totalPages}</span>
    <button ${page >= totalPages ? "disabled" : ""} onclick="loadMissing(${page + 1}, false)">Suivant ▶</button>
  `;
}

async function loadMissing(page=1, forceRefresh=false) {
  missingPage = page;
  const lib = document.getElementById("libFilter").value;
  const flt = document.getElementById("missingFilter").value;
  const sort = document.getElementById("missingSort").value;
  const q = document.getElementById("missingQuery").value.trim();
  const isVer = (activeTab === "verified");
  const isInc = (activeTab === "incomplete");
  const perPage = isInc ? 150 : 50;
  document.getElementById("statusLine").textContent = forceRefresh
    ? "Scan complet de Komga en cours..."
    : (isInc ? "Chargement des séries terminées incomplètes..." : (isVer ? "Chargement des vérifiés..." : "Chargement des métadonnées manquantes..."));
  document.getElementById("missingStats").textContent = "";
  const url = `/api/missing?library_id=${encodeURIComponent(lib)}&filter=${encodeURIComponent(flt)}&sort=${encodeURIComponent(sort)}&q=${encodeURIComponent(q)}&page=${page}&per_page=${perPage}&refresh=${forceRefresh ? 1 : 0}&verified=${isVer ? 1 : 0}&incomplete=${isInc ? 1 : 0}`;
  const r = await fetch(url);
  const d = await r.json();
  if (d.ok === false) {
    document.getElementById("statusLine").textContent = "Erreur : " + d.error;
    return;
  }
  if (typeof d.verified_count === "number") {
    document.getElementById("verCount").textContent = d.verified_count > 0 ? `(${d.verified_count})` : "";
  }
  if (typeof d.ended_incomplete_count === "number") {
    document.getElementById("incCount").textContent = d.ended_incomplete_count > 0 ? `(${d.ended_incomplete_count})` : "";
  }
  _lastMissingSeries = d.series || [];
  populateLibs(d.libraries || []);
  renderList(d.series || []);
  renderPager(d.page, d.total_pages);
  document.getElementById("statusLine").textContent = `Scan à ${d.scanned_at} (${d.scanned_series} séries / ${d.scanned_books} tomes)`;
  document.getElementById("missingStats").textContent = `${d.matched_series} série(s) trouvée(s) • ${d.matched_count} élément(s)`;
}

const origLoadRecent = loadRecent;
loadRecent = async function() {
  if (activeTab !== "recent") {
    activeTab = "recent";
    document.getElementById("tabRecent").classList.add("active");
    document.getElementById("tabMissing").classList.remove("active");
    document.getElementById("tabIncomplete").classList.remove("active");
    document.getElementById("tabVerified").classList.remove("active");
    document.getElementById("missingBar").style.display = "none";
    document.getElementById("sizeFilter").style.display = "";
    document.getElementById("pager").innerHTML = "";
  }
  return origLoadRecent();
};

const origDoSearch = doSearch;
doSearch = async function() {
  if (activeTab === "missing" || activeTab === "verified" || activeTab === "incomplete") {
    document.getElementById("missingQuery").value = document.getElementById("searchBox").value;
    return loadMissing(1, false);
  }
  document.getElementById("pager").innerHTML = "";
  return origDoSearch();
};

document.getElementById("searchBox").addEventListener("keydown", e => { if (e.key === "Enter") doSearch(); });
document.getElementById("missingQuery").addEventListener("keydown", e => { if (e.key === "Enter") loadMissing(1, false); });
document.getElementById("libFilter").addEventListener("change", () => {
  if (activeTab === "missing") return loadMissing(1, false);
  return document.getElementById("searchBox").value.trim() ? doSearch() : loadRecent();
});
document.getElementById("sizeFilter").addEventListener("change", loadRecent);
loadRecent();

let _edCache = [];
function closeEdModal(){ document.getElementById("edModal").classList.remove("open"); }
let _edSeriesId = "";
async function openEditions(seriesId, bookId, num, title){
  _edSeriesId = seriesId;
  const m = document.getElementById("edModal");
  const list = document.getElementById("edList");
  document.getElementById("edTitle").textContent = `Tome #${num} — ${title}`;
  document.getElementById("edSub").textContent = "Comparaison des jaquettes en cours…";
  document.getElementById("edKomgaImg").src = `/api/book_thumb/${bookId}`;
  document.getElementById("edKomgaInfo").textContent = `#${num} ${title}`;
  list.innerHTML = `<div style="padding:20px;color:var(--muted)">⏳ Récupération des éditions (Manga-News / Bedetheque) et comparaison visuelle…</div>`;
  m.classList.add("open");
  try {
    const r = await fetch("/api/editions", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({series_id: seriesId, book_id: bookId, number: num})
    });
    const d = await r.json();
    if(!d.ok){
      list.innerHTML = `<div class="pill err">${esc(d.error || "Erreur")}</div>`;
      document.getElementById("edSub").textContent = "";
      return;
    }
    _edCache = d.editions || [];
    const srcLbl = d.source === "mn" ? "Fiche Manga-News" : "Fiche BDT";
    document.getElementById("edSub").innerHTML = `${_edCache.length} édition(s) · <a href="${esc(d.album_url)}" target="_blank" style="color:var(--accent,#58a6ff)">${srcLbl} ↗</a>`;
    const fl = (ok, lbl) => `<span class="pill ${ok ? "ok" : "warn"}">${ok ? "✓" : "✗"} ${lbl}</span>`;
    list.innerHTML = _edCache.map((e, idx) => {
      const simCls = e.similarity >= 80 ? "ok" : (e.similarity >= 60 ? "warn" : "");
      const img = e.cover_url ? `/api/bdt_img?url=${encodeURIComponent(e.cover_url)}` : "";
      const f = e.flags || {};
      const volLink = e.vol_url ? ` · <a href="${esc(e.vol_url)}" target="_blank" rel="noopener" style="color:var(--accent,#58a6ff)">Voir ↗</a>` : "";
      const ovBtn = e.edition_override_url
        ? `<button style="margin-top:6px;width:100%" onclick="applyEditionOverride('${seriesId}', ${idx}, this)" title="Utiliser cette édition pour toute la série (override)">📌 Override série</button>`
        : "";
      return `<div class="ed-card">
        <img src="${img}" loading="lazy" alt="">
        <div class="ed-meta">
          <div>
            <span class="pill ${simCls}">${e.similarity}%</span>
            <strong>${esc(e.code)}</strong>
            ${e.publisher ? ` · ${esc(e.publisher)}` : ""}
            ${e.dl ? ` · ${e.source === "mn" ? "" : "DL "}${esc(e.dl)}` : ""}
            ${e.isbn_raw ? ` · ISBN ${esc(e.isbn_raw)}` : ""}${volLink}
          </div>
          ${e.info_edition ? `<div style="color:var(--muted);margin-top:2px">${esc(e.info_edition)}</div>` : ""}
          <div class="flags" style="margin-top:6px">
            ${fl(f.isbn,"ISBN")}${fl(f.date,"Date")}${fl(f.syn,"Syn")}${fl(f.aut,"Aut")}${fl(f.pub,"Édit")}
          </div>
        </div>
        <div style="display:flex;flex-direction:column;min-width:118px">
          <button class="ok" style="width:100%" onclick="applyEdition('${bookId}', ${idx}, this)">✅ Choisir</button>
          ${ovBtn}
        </div>
      </div>`;
    }).join("");
  } catch(err){
    list.innerHTML = `<div class="pill err">${esc(String(err))}</div>`;
  }
}
async function applyEditionOverride(seriesId, idx, btn){
  const ed = _edCache[idx];
  if(!ed || !ed.edition_override_url) return;
  btn.disabled = true;
  btn.textContent = "⏳…";
  try {
    const r = await fetch("/api/override", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({series_id: seriesId, url: ed.edition_override_url})
    });
    const d = await r.json();
    if(d.ok){
      btn.textContent = "✓ Override OK";
      const inp = document.getElementById(`ov-${seriesId}`);
      if(inp) inp.value = ed.edition_override_url;
      if(typeof refreshSemiStatus === "function" && typeof APP_MODE !== "undefined" && APP_MODE === "semi_auto") {
        refreshSemiStatus(false);
      }
    } else {
      alert(d.error || "Erreur override");
      btn.disabled = false;
      btn.textContent = "📌 Override série";
    }
  } catch(err){
    alert(String(err));
    btn.disabled = false;
    btn.textContent = "📌 Override série";
  }
}
async function applyEdition(bookId, idx, btn){
  const ed = _edCache[idx];
  if(!ed) return;
  btn.disabled = true;
  btn.textContent = "⏳…";
  try {
    const r = await fetch("/api/apply_edition", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({series_id: _edSeriesId, book_id: bookId, edition: ed})
    });
    const d = await r.json();
    if(d.ok){
      btn.textContent = "✓ Appliqué";
      setTimeout(() => closeEdModal(), 600);
    } else {
      btn.disabled = false;
      btn.textContent = "❌ Erreur";
      alert(d.error || "Erreur");
    }
  } catch(err){
    btn.disabled = false;
    btn.textContent = "❌ Erreur";
  }
}


function refreshVerCount() {
  fetch("/api/verified").then(r => r.json()).then(d => {
    if (d && typeof d.verified_count === "number") {
      document.getElementById("verCount").textContent = d.verified_count > 0 ? `(${d.verified_count})` : "";
    }
  }).catch(() => {});
}
async function toggleVerified(sid, action, booksCount, title, btn) {
  if (btn) btn.disabled = true;
  try {
    const r = await fetch("/api/verified", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({series_id: sid, action, books_count: booksCount, title})
    });
    const d = await r.json();
    if (d.ok) {
      if (typeof d.verified_count === "number") {
        document.getElementById("verCount").textContent = d.verified_count > 0 ? `(${d.verified_count})` : "";
      }
      loadMissing(missingPage, false);
    } else {
      if (btn) btn.disabled = false;
      alert(d.error || "Erreur");
    }
  } catch (e) {
    if (btn) btn.disabled = false;
    alert(String(e));
  }
}
refreshVerCount();


let _lastMissingSeries = [];
async function copyIncompleteList() {
  const lines = (_lastMissingSeries || []).map(s => {
    const nums = (s.missing_nums && s.missing_nums.length)
      ? s.missing_nums.map(n => `#${n}`).join(", ")
      : (s.missing_badge || `${s.books_count}/${s.total_book_count || "?"}`);
    return `${s.title} (${s.books_count}/${s.total_book_count || "?"}) : ${nums}`;
  });
  if (!lines.length) return;
  const txt = lines.join("\n");
  try {
    await navigator.clipboard.writeText(txt);
    const btn = document.getElementById("btnCopyInc");
    const old = btn.textContent;
    btn.textContent = `✓ Copié (${lines.length})`;
    setTimeout(() => { btn.textContent = old; }, 1600);
  } catch (e) {
    prompt("Copier la liste (Ctrl+C) :", txt);
  }
}


let APP_MODE = "manual";
let SEMI_STATUS = null;
let SEMI_PROPOSALS_MAP = {};
let SEMI_EXPANDED = {};
let SEMI_POLL_TIMER = null;
let SEMI_ACTIVE_VIEW = "";

function updateModeUI() {
  document.getElementById("modeManual").classList.toggle("active", APP_MODE === "manual");
  document.getElementById("modeSemi").classList.toggle("active", APP_MODE === "semi_auto");
  document.getElementById("semiBar").style.display = APP_MODE === "semi_auto" ? "flex" : "none";
  if (APP_MODE !== "semi_auto") {
    SEMI_ACTIVE_VIEW = "";
    document.querySelectorAll(".semi-box").forEach(el => el.remove());
    if (SEMI_POLL_TIMER) { clearInterval(SEMI_POLL_TIMER); SEMI_POLL_TIMER = null; }
  } else {
    if (!SEMI_POLL_TIMER) {
      SEMI_POLL_TIMER = setInterval(() => { if (APP_MODE === "semi_auto") refreshSemiStatus(false); }, 3000);
    }
    decorateSemiCards();
  }
}

function renderSemiBar() {
  if (!SEMI_STATUS) return;
  const st = SEMI_STATUS.state || {};
  const cnt = SEMI_STATUS.counts || {};
  document.getElementById("semiCntFound").textContent = `(${cnt.found || 0})`;
  document.getElementById("semiCntCand").textContent = `(${cnt.candidates || 0})`;
  document.getElementById("semiCntEmpty").textContent = `(${cnt.empty || 0})`;

  document.getElementById("semiViewFound").classList.toggle("active", SEMI_ACTIVE_VIEW === "found");
  document.getElementById("semiViewCand").classList.toggle("active", SEMI_ACTIVE_VIEW === "candidates");
  document.getElementById("semiViewEmpty").classList.toggle("active", SEMI_ACTIVE_VIEW === "empty");

  document.getElementById("semiBtnStart").style.display = !st.running ? "" : "none";
  document.getElementById("semiBtnPause").style.display = (st.running && !st.paused) ? "" : "none";
  document.getElementById("semiBtnResume").style.display = (st.running && st.paused) ? "" : "none";

  let msg = "";
  if (st.running && st.paused) {
    msg = `⏸ En pause (${st.done || 0}/${st.total || 0})`;
  } else if (st.running) {
    msg = `⏳ Scan en fond : ${st.done || 0}/${st.total || 0}` + (st.current_title ? ` — ${st.current_title}` : "");
  } else if (st.finished_at) {
    msg = `✓ Scan terminé à ${st.finished_at} (${st.done || 0}/${st.total || 0})`;
  } else {
    msg = `Prêt — clique sur ▶ Lancer pour analyser en fond`;
  }
  if (st.last_error) msg += ` ⚠ ${st.last_error}`;
  document.getElementById("semiProgress").textContent = msg;
}

async function refreshSemiStatus(initMode=false) {
  try {
    const d = await fetchJson("/api/semi/status");
    if (!d || !d.ok) return;
    SEMI_STATUS = d;
    SEMI_PROPOSALS_MAP = d.proposals || {};
    if (initMode && d.mode) {
      APP_MODE = d.mode;
      updateModeUI();
    }
    if (APP_MODE === "semi_auto") {
      renderSemiBar();
      decorateSemiCards();
    }
  } catch (e) {}
}

async function setAppMode(mode) {
  if (mode === "auto") return;
  const lib = document.getElementById("libFilter").value;
  const useBdf = document.getElementById("optBdfugue").checked;
  const d = await fetchJson("/api/mode", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({mode, library_id: lib, use_bdfugue: useBdf, auto_start: mode === "semi_auto"})
  });
  if (!d.ok) {
    alert(d.error || "Impossible de changer de mode");
    return;
  }
  APP_MODE = d.mode;
  SEMI_STATUS = d.status || null;
  SEMI_PROPOSALS_MAP = (d.status && d.status.proposals) || {};
  updateModeUI();
  renderSemiBar();
}

async function semiControl(action, extra={}) {
  const lib = document.getElementById("libFilter").value;
  const useBdf = document.getElementById("optBdfugue").checked;
  if (action === "reset" && !confirm("Vider toutes les propositions Semi-Auto et relancer le scan de fond ?")) return;
  const d = await fetchJson("/api/semi/control", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({action, library_id: lib, use_bdfugue: useBdf, ...extra})
  });
  if (d && d.ok) {
    if (d.state) {
      SEMI_STATUS = d;
      SEMI_PROPOSALS_MAP = d.proposals || {};
      renderSemiBar();
      decorateSemiCards();
    } else if (d.proposal && extra.series_id) {
      SEMI_PROPOSALS_MAP[extra.series_id] = d.proposal;
      SEMI_EXPANDED[extra.series_id] = true;
      await refreshSemiStatus(false);
    }
  }
}

async function loadSemiView(kind) {
  if (SEMI_ACTIVE_VIEW === kind) {
    SEMI_ACTIVE_VIEW = "";
    renderSemiBar();
    if (activeTab === "recent") loadRecent(); else loadMissing(1, false);
    return;
  }
  SEMI_ACTIVE_VIEW = kind;
  renderSemiBar();
  const lib = document.getElementById("libFilter").value;
  document.getElementById("statusLine").textContent = "Chargement de la vue Semi-Auto...";
  const d = await fetchJson(`/api/semi/series?kind=${encodeURIComponent(kind)}&library_id=${encodeURIComponent(lib)}`);
  if (d && d.ok) {
    populateLibs(d.libraries || []);
    document.getElementById("pager").innerHTML = "";
    renderList(d.series || []);
    const lbl = kind === "found" ? "avec propositions" : (kind === "candidates" ? "avec overrides à choisir" : "sans résultat trouvé");
    document.getElementById("statusLine").textContent = `⚡ Semi-Auto : ${d.total || 0} série(s) ${lbl}`;
  }
}

function toggleSemiDetails(sid) {
  SEMI_EXPANDED[sid] = !SEMI_EXPANDED[sid];
  decorateSemiCards();
}

function toggleAllSemiBooks(sid, checked) {
  document.querySelectorAll(`.semi-chk-book[data-sid="${sid}"]`).forEach(cb => { cb.checked = checked; });
  updateSemiApplyLabel(sid);
}

function updateSemiApplyLabel(sid) {
  const btn = document.getElementById(`semi-apply-btn-${sid}`);
  if (!btn) return;
  const sCb = document.getElementById(`semi-chk-series-${sid}`);
  const bCbs = Array.from(document.querySelectorAll(`.semi-chk-book[data-sid="${sid}"]`));
  const cnt = (sCb && sCb.checked ? 1 : 0) + bCbs.filter(c => c.checked).length;
  btn.textContent = `✅ Appliquer la sélection (${cnt})`;
  btn.disabled = (cnt === 0);
}

async function applySemiSelected(sid, applyAll=false, btn=null) {
  const prop = SEMI_PROPOSALS_MAP[sid];
  if (!prop) return;
  let applySeries = true;
  let bookIds = null;
  if (!applyAll) {
    const sCb = document.getElementById(`semi-chk-series-${sid}`);
    applySeries = sCb ? sCb.checked : false;
    bookIds = Array.from(document.querySelectorAll(`.semi-chk-book[data-sid="${sid}"]:checked`)).map(c => c.value);
    if (!applySeries && !bookIds.length) return;
  }
  if (btn) { btn.disabled = true; btn.textContent = "⏳ Application..."; }
  try {
    const d = await fetchJson("/api/semi/apply", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({series_id: sid, apply_series: applySeries, book_ids: bookIds})
    });
    if (!d.ok) throw new Error(d.error || "Erreur d'application");
    if (d.proposal) SEMI_PROPOSALS_MAP[sid] = d.proposal;
    if (d.fresh_series) updateSeriesCard(sid, d.fresh_series, d.fresh_books);
    await refreshSemiStatus(false);
    loadHistory();
  } catch (e) {
    alert("Erreur : " + e.message);
    if (btn) btn.disabled = false;
  }
}

async function pickSemiCand(sid, idx, btn) {
  const prop = SEMI_PROPOSALS_MAP[sid];
  if (!prop || !prop.candidates || !prop.candidates[idx]) return;
  const url = prop.candidates[idx].url;
  if (btn) { btn.disabled = true; btn.textContent = "⏳ Override + analyse..."; }
  try {
    const r1 = await fetchJson("/api/override", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({series_id: sid, url})
    });
    if (!r1.ok) throw new Error(r1.error || "Erreur override");
    await semiControl("rescan_one", {series_id: sid, force_refresh: true});
  } catch (e) {
    alert("Erreur : " + e.message);
    if (btn) btn.disabled = false;
  }
}

async function rescanOneSemi(sid, btn) {
  if (btn) { btn.disabled = true; btn.textContent = "⏳ Analyse..."; }
  try {
    await semiControl("rescan_one", {series_id: sid, force_refresh: true});
  } finally {
    if (btn) btn.disabled = false;
  }
}

function openEdFromSemi(sid, idx) {
  const prop = SEMI_PROPOSALS_MAP[sid];
  if (!prop || !prop.book_patches || !prop.book_patches[idx]) return;
  const bp = prop.book_patches[idx];
  const m = String(bp.label || "").match(/^#([^\s]+)\s*(.*)$/);
  const num = m ? m[1] : "";
  const ttl = m ? m[2] : (bp.label || "");
  if (num && num !== "?") openEditions(sid, bp.book_id, num, ttl);
}

function renderSemiBoxHTML(s, prop, isCurrent) {
  const sid = s.series_id;
  if (isCurrent) {
    return `<div class="semi-box"><div class="semi-head"><strong>⏳ Semi-Auto : analyse en cours…</strong></div></div>`;
  }
  if (!prop) return "";

  if (prop.status === "applied") {
    return `<div class="semi-box applied"><div class="semi-head">
      <strong>✅ Semi-Auto : modifications appliquées</strong>
      <button onclick="rescanOneSemi('${sid}', this)" style="margin-left:auto">🔄 Re-scanner</button>
    </div></div>`;
  }

  if (prop.status === "error") {
    return `<div class="semi-box semi-cand"><div class="semi-head">
      <strong>⚠ Semi-Auto : erreur</strong> <span>${esc(prop.error || "")}</span>
      <button onclick="rescanOneSemi('${sid}', this)" style="margin-left:auto">🔄 Réessayer</button>
    </div></div>`;
  }

  if (prop.status === "empty") {
    return `<div class="semi-box empty"><div class="semi-head">
      <span>— <strong>Semi-Auto</strong> : aucune nouvelle métadonnée trouvée${prop.source ? ` (${esc(prop.source.toUpperCase())})` : ""}</span>
      <div style="margin-left:auto;display:flex;gap:6px">
        <button onclick="toggleVerified('${sid}', 'add', ${s.books_count || 0}, ${JSON.stringify(s.title || '').replace(/"/g, '&quot;')}, this)">✓ Marquer Vérifié</button>
        <button onclick="rescanOneSemi('${sid}', this)">🔄 Re-scanner</button>
      </div>
    </div></div>`;
  }

  if (prop.status === "candidates") {
    const candsHtml = (prop.candidates || []).map((c, idx) => {
      const url = c.url || "";
      const hasTitle = c.title && c.title !== url;
      const linkHtml = url
        ? `<a class="semi-link" href="${esc(url)}" target="_blank" rel="noopener"><strong>${esc(hasTitle ? c.title : url)}</strong> ↗</a>`
        : `<strong>${esc(c.title || "Candidat")}</strong>`;
      const subUrl = (hasTitle && url)
        ? `<div style="font-size:11px;opacity:.8;margin-top:2px"><a class="semi-link" href="${esc(url)}" target="_blank" rel="noopener">${esc(url)}</a></div>`
        : "";
      const sim = (c.similarity !== undefined && c.similarity !== null)
        ? `<span class="pill ${c.similarity >= 75 ? "ok" : (c.similarity >= 55 ? "info" : "warn")}">${c.similarity}%</span>` : "";
      const cImg = c.cover_url
        ? `<img src="/api/bdt_img?url=${encodeURIComponent(c.cover_url)}" style="height:68px;width:48px;object-fit:cover;border-radius:4px;border:1px solid #334155;flex-shrink:0" loading="lazy" alt="">` : "";
      return `
      <div class="semi-row" style="align-items:center;gap:8px">
        <img src="/api/thumb/${sid}" style="height:68px;width:48px;object-fit:cover;border-radius:4px;opacity:.85;flex-shrink:0" title="Komga T#1" loading="lazy" alt="">
        ${cImg}
        <div style="flex:1;min-width:0">
          <span class="pill">${esc(String(c.source || "").toUpperCase())} ${esc(String(c.score || ""))}</span> ${sim}
          ${linkHtml}
          ${subUrl}
        </div>
        <button class="primary" onclick="pickSemiCand('${sid}', ${idx}, this)">✓ Choisir cet override</button>
      </div>`;
    }).join("");
    return `<div class="semi-box semi-cand">
      <div class="semi-head">
        <strong>🎯 Semi-Auto : série à confirmer (${(prop.candidates || []).length} candidat(s))</strong>
        <button onclick="rescanOneSemi('${sid}', this)" style="margin-left:auto">🔄 Re-scanner</button>
      </div>
      <div class="semi-details">${candsHtml}</div>
    </div>`;
  }

  // status === "found"
  const sDiffs = prop.series_diffs || [];
  const bPatches = prop.book_patches || [];
  const totalItems = (sDiffs.length ? 1 : 0) + bPatches.length;
  const open = !!SEMI_EXPANDED[sid] || SEMI_ACTIVE_VIEW === "found";
  const srcLink = prop.url
    ? `<a href="${esc(prop.url)}" target="_blank" rel="noopener" style="color:#c4b5fd">[${esc(String(prop.source || "web").toUpperCase())}]</a>`
    : (prop.source ? `<span class="pill">${esc(String(prop.source).toUpperCase())}</span>` : "");

  let details = "";
  if (open) {
    const rows = [];
    if (prop.cover_url || prop.similarity !== undefined && prop.similarity !== null) {
      const sim = (prop.similarity !== undefined && prop.similarity !== null)
        ? `<span class="pill ${prop.similarity >= 75 ? "ok" : (prop.similarity >= 55 ? "info" : "warn")}">${prop.similarity}%</span>` : "";
      const wImg = prop.cover_url
        ? `<img src="/api/bdt_img?url=${encodeURIComponent(prop.cover_url)}" style="height:68px;width:48px;object-fit:cover;border-radius:4px;border:1px solid #334155;flex-shrink:0" title="Fiche web" loading="lazy" alt="">` : "";
      rows.push(`<div class="semi-row" style="align-items:center;gap:8px">
        <img src="/api/thumb/${sid}" style="height:68px;width:48px;object-fit:cover;border-radius:4px;opacity:.85;flex-shrink:0" title="Komga T#1" loading="lazy" alt="">
        ${wImg}
        <div style="font-size:12px;opacity:.9">Correspondance jaquette T#1 ${sim} ${srcLink}</div>
      </div>`);
    }
    if (sDiffs.length) {
      rows.push(`<div class="semi-row">
        <label>
          <input type="checkbox" id="semi-chk-series-${sid}" checked onchange="updateSemiApplyLabel('${sid}')">
          <span><strong>Série :</strong> ${esc(sDiffs.join(" • "))}</span>
        </label>
      </div>`);
    }
    bPatches.forEach((bp, idx) => {
      const hasNum = /^#[^\s?]+/.test(String(bp.label || ""));
      rows.push(`<div class="semi-row">
        <label>
          <input type="checkbox" class="semi-chk-book" data-sid="${sid}" value="${esc(bp.book_id)}" checked onchange="updateSemiApplyLabel('${sid}')">
          <span><strong>${esc(bp.label || bp.book_id)}</strong> — ${esc((bp.diffs || []).join(" • "))}</span>
        </label>
        ${hasNum ? `<button onclick="openEdFromSemi('${sid}', ${idx})" title="Choisir manuellement l'édition">📚 Éd.</button>` : ""}
      </div>`);
    });
    details = `<div class="semi-details">
      ${bPatches.length > 1 ? `<div style="display:flex;gap:8px;font-size:11.5px">
        <button onclick="toggleAllSemiBooks('${sid}', true)">Tout cocher</button>
        <button onclick="toggleAllSemiBooks('${sid}', false)">Tout décocher</button>
      </div>` : ""}
      ${rows.join("")}
      <div class="semi-actions">
        <button id="semi-apply-btn-${sid}" class="primary" onclick="applySemiSelected('${sid}', false, this)">✅ Appliquer la sélection (${totalItems})</button>
        <button onclick="semiControl('dismiss', {series_id:'${sid}'})">✕ Ignorer</button>
      </div>
    </div>`;
  }

  return `<div class="semi-box">
    <div class="semi-head">
      <strong>✨ Semi-Auto : ${bPatches.length} tome(s)${sDiffs.length ? ` + série (${sDiffs.length})` : ""}</strong>
      ${srcLink}
      <div style="margin-left:auto;display:flex;gap:6px;flex-wrap:wrap">
        <button onclick="toggleSemiDetails('${sid}')">${open ? "▲ Masquer" : "👁 Choisir les modifs"}</button>
        <button class="primary" onclick="applySemiSelected('${sid}', true, this)">✅ Tout appliquer</button>
        <button onclick="rescanOneSemi('${sid}', this)" title="Re-analyser cette série">🔄</button>
      </div>
    </div>
    ${details}
  </div>`;
}

function decorateSemiCards() {
  if (APP_MODE !== "semi_auto") return;
  const curSid = (SEMI_STATUS && SEMI_STATUS.state && SEMI_STATUS.state.running) ? SEMI_STATUS.state.current_series_id : "";
  for (const s of (currentSeries || [])) {
    const sid = s.series_id;
    const resEl = document.getElementById(`res-${sid}`);
    if (!resEl || !resEl.parentNode) continue;
    let host = document.getElementById(`semi-host-${sid}`);
    const prop = SEMI_PROPOSALS_MAP[sid];
    const isCur = (curSid && curSid === sid);
    const html = renderSemiBoxHTML(s, prop, isCur);
    if (!html) {
      if (host) host.remove();
      continue;
    }
    // Ne pas écraser une case que l'utilisateur est en train de cocher/décocher si le contenu de base n'a pas changé
    const sig = JSON.stringify({st: prop && prop.status, ts: prop && prop.ts, cur: isCur, open: !!SEMI_EXPANDED[sid] || SEMI_ACTIVE_VIEW === "found", nb: prop && prop.book_patches ? prop.book_patches.length : 0, ns: prop && prop.series_diffs ? prop.series_diffs.length : 0});
    if (!host) {
      host = document.createElement("div");
      host.id = `semi-host-${sid}`;
      resEl.parentNode.insertBefore(host, resEl);
    }
    if (host.dataset.sig !== sig) {
      host.dataset.sig = sig;
      host.innerHTML = html;
    }
  }
}

refreshSemiStatus(true);

</script>

<div id="edModal" class="ed-backdrop" onclick="if(event.target===this)closeEdModal()">
  <div class="ed-modal">
    <div class="ed-head">
      <div><strong id="edTitle">Éditions Bedetheque</strong> <span id="edSub" style="color:var(--muted);font-size:12px"></span></div>
      <button onclick="closeEdModal()">✕ Fermer</button>
    </div>
    <div class="ed-body">
      <div class="ed-ref">
        <div style="font-size:12px;color:var(--muted);margin-bottom:6px">Couverture Komga</div>
        <img id="edKomgaImg" src="" alt="">
        <div id="edKomgaInfo" style="font-size:12px;margin-top:8px"></div>
      </div>
      <div id="edList" class="ed-list">Chargement…</div>
    </div>
  </div>
</div>

</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stdout.write(f"[{datetime.datetime.now():%H:%M:%S}] {fmt % args}\n")
        sys.stdout.flush()

    def send_json(self, obj, code=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        p = urlparse(self.path)
        qs = parse_qs(p.query)
        try:
            if p.path == "/":
                raw = HTML_PAGE.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif p.path == "/api/recent":
                size = max(1, min(200, int((qs.get("size") or ["60"])[0])))
                lib = (qs.get("library_id") or [""])[0]
                self.send_json(fetch_recent_grouped(size=size, library_id=lib))
            elif p.path == "/api/search":
                q = (qs.get("q") or [""])[0]
                lib = (qs.get("library_id") or [""])[0]
                self.send_json(search_series(q, library_id=lib))
            elif p.path == "/api/missing":
                lib = (qs.get("library_id") or [""])[0]
                flt = (qs.get("filter") or ["any_meta"])[0]
                sort_by = (qs.get("sort") or ["count"])[0]
                q = (qs.get("q") or [""])[0]
                page = max(1, int((qs.get("page") or ["1"])[0]))
                per_page = max(10, min(150, int((qs.get("per_page") or ["50"])[0])))
                refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true")
                only_ver = (qs.get("verified") or ["0"])[0] in ("1", "true")
                only_inc = (qs.get("incomplete") or ["0"])[0] in ("1", "true")
                res = query_missing(
                    library_id=lib, flt=flt, sort_by=sort_by, q=q,
                    page=page, per_page=per_page, force_refresh=refresh,
                    only_verified=only_ver,
                    only_ended_incomplete=only_inc,
                )
                res["verified_count"] = len(load_verified())
                self.send_json(res)
            elif p.path.startswith("/api/job/"):
                jid = p.path.split("/api/job/", 1)[1].strip("/")
                with JOBS_LOCK:
                    job = JOBS.get(jid)
                if not job:
                    self.send_json({"ok": False, "error": "Tâche introuvable (container redémarré ?)"}, 404)
                else:
                    elapsed = int(time.time() - job["started"])
                    if job["status"] == "running":
                        self.send_json({"ok": True, "status": "running", "elapsed": elapsed})
                    elif job["status"] == "done":
                        self.send_json({"ok": True, "status": "done", "elapsed": elapsed, "data": job["result"]})
                    else:
                        self.send_json({"ok": False, "status": "error", "elapsed": elapsed, "error": job["error"]})
            elif p.path == "/api/verified":
                vmap = load_verified()
                self.send_json({"ok": True, "verified_count": len(vmap), "items": vmap})
            elif p.path in ("/api/mode", "/api/semi/status"):
                self.send_json(get_semi_status())
            elif p.path == "/api/semi/series":
                kind = (qs.get("kind") or ["found"])[0]
                lib = (qs.get("library_id") or [""])[0]
                self.send_json(query_semi_series(kind=kind, library_id=lib))
            elif p.path == "/api/history":
                self.send_json({"history": read_history(25)})
            elif p.path.startswith("/api/book_thumb/"):
                bid = p.path.split("/api/book_thumb/", 1)[1].strip("/")
                data, ctype = komga_req(f"/api/v1/books/{bid}/thumbnail", binary=True)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "public, max-age=3600")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif p.path == "/api/bdt_img":
                qs = parse_qs(p.query)
                img_u = (qs.get("url") or [""])[0]
                if not (img_u.startswith("https://www.bedetheque.com/") or img_u.startswith("https://www.manga-news.com/")):
                    self.send_json({"ok": False, "error": "URL interdite"}, 400)
                else:
                    data, ctype = _download_bdt_bytes(img_u)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
            elif p.path.startswith("/api/thumb/"):
                sid = p.path.split("/api/thumb/", 1)[1].strip("/")
                data, ctype = komga_req(f"/api/v1/series/{sid}/thumbnail", binary=True)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "public, max-age=3600")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_json({"ok": False, "error": "Not found"}, 404)
        except Exception as e:
            traceback.print_exc()
            self.send_json({"ok": False, "error": str(e)}, 500)

    def do_POST(self):
        p = urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            if p.path == "/api/analyze":
                jid = uuid.uuid4().hex[:12]
                params = dict(
                    series_id=body["series_id"],
                    apply=bool(body.get("apply")),
                    force_refresh=bool(body.get("force_refresh", True)),
                    fix_numbers=bool(body.get("fix_numbers", False)),
                    force_ended=bool(body.get("force_ended", False)),
                    use_bdfugue=bool(body.get("use_bdfugue", True)),
                )
                with JOBS_LOCK:
                    now = time.time()
                    for k in [k for k, v in JOBS.items() if v["status"] != "running" and now - v["started"] > 1800]:
                        JOBS.pop(k, None)
                    JOBS[jid] = {"status": "running", "started": now, "result": None, "error": ""}

                def _worker(job_id, kw):
                    _manual_enter()
                    try:
                        res = analyze_series(**kw)
                        if kw.get("apply") and res and res.get("ok"):
                            invalidate_semi_proposal(kw["series_id"])
                        with JOBS_LOCK:
                            JOBS[job_id]["result"] = res
                            JOBS[job_id]["status"] = "done"
                    except Exception as ex:
                        traceback.print_exc()
                        with JOBS_LOCK:
                            JOBS[job_id]["error"] = str(ex)
                            JOBS[job_id]["status"] = "error"
                    finally:
                        _manual_exit()

                threading.Thread(target=_worker, args=(jid, params), daemon=True).start()
                self.send_json({"ok": True, "job_id": jid, "status": "running"})
            elif p.path == "/api/editions":
                res = fetch_book_editions(body["series_id"], body["book_id"], body["number"])
                self.send_json(res, 200 if res.get("ok") else 400)
            elif p.path == "/api/apply_edition":
                res = apply_book_edition(body["book_id"], body["edition"])
                if res.get("ok") and body.get("series_id"):
                    invalidate_semi_proposal(body["series_id"], book_id=body["book_id"])
                self.send_json(res, 200 if res.get("ok") else 400)
            elif p.path == "/api/verified":
                sid = str(body["series_id"])
                if body.get("action") == "remove" or body.get("delete"):
                    ok_del = remove_verified(sid)
                    self.send_json({"ok": True, "removed": ok_del, "verified_count": len(load_verified())})
                else:
                    save_verified(sid, {
                        "series_id": sid,
                        "title": body.get("title", ""),
                        "checked_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "books_count": int(body.get("books_count") or 0),
                        "source": body.get("source", "manuel"),
                        "missing": body.get("missing") or ["manuel"],
                    })
                    self.send_json({"ok": True, "added": True, "verified_count": len(load_verified())})
            elif p.path == "/api/override":
                sid = body["series_id"]
                if body.get("delete"):
                    invalidate_semi_proposal(sid)
                    self.send_json({"ok": True, "deleted": delete_override(sid)})
                else:
                    raw_u = (body.get("url") or "").strip()
                    sent = False
                    if (not body.get("force") and "manga-news.com" in raw_u.lower()
                            and re.search(r"/index\.php/serie/(?:editions/)?[^/?#]+/?$", raw_u, re.I)
                            and hasattr(m3, "mn_list_series_editions")):
                        _f = m3.CachedFetcher(CACHE_DB)
                        try:
                            secs = m3.mn_list_series_editions(_f, raw_u, enrich=True)
                            if len(secs) > 1:
                                cands = [{"source": "mn", "url": s["first_url"], "label": s.get("label", ""),
                                          "title": s.get("title", ""), "publisher": s.get("publisher", ""),
                                          "year": s.get("year", ""), "count": s.get("count", 0),
                                          "range": s.get("range", ""), "cover_url": s.get("cover_url", ""),
                                          "score": 1.0 - s.get("idx", 0) * 0.01} for s in secs]
                                _enrich_candidates_covers(sid, cands, _f)
                                self.send_json({"ok": True, "choose_edition": True, "editions": cands})
                                sent = True
                        finally:
                            _f.close()
                    if not sent:
                        invalidate_semi_proposal(sid)
                        src, url = save_override(sid, raw_u)
                        self.send_json({"ok": True, "source": src, "url": url})
            elif p.path == "/api/mode":
                res = set_mode(
                    body.get("mode", "manual"),
                    library_id=body.get("library_id", ""),
                    use_bdfugue=bool(body.get("use_bdfugue", True)),
                    auto_start=bool(body.get("auto_start", True)),
                )
                self.send_json(res, res.get("code", 200 if res.get("ok") else 400))
            elif p.path == "/api/semi/control":
                act = str(body.get("action") or "").lower()
                if act == "start":
                    self.send_json(start_semi_worker(library_id=body.get("library_id", ""), use_bdfugue=bool(body.get("use_bdfugue", True)), reset=False))
                elif act == "reset":
                    self.send_json(start_semi_worker(library_id=body.get("library_id", ""), use_bdfugue=bool(body.get("use_bdfugue", True)), reset=True))
                elif act == "pause":
                    SEMI_PAUSE_EVENT.set()
                    with SEMI_LOCK:
                        SEMI_STATE["paused"] = True
                    self.send_json(get_semi_status())
                elif act == "resume":
                    SEMI_PAUSE_EVENT.clear()
                    with SEMI_LOCK:
                        SEMI_STATE["paused"] = False
                    self.send_json(get_semi_status())
                elif act == "stop":
                    stop_semi_worker()
                    self.send_json(get_semi_status())
                elif act == "dismiss":
                    invalidate_semi_proposal(body["series_id"])
                    self.send_json(get_semi_status())
                elif act == "rescan_one":
                    res = rescan_one_semi(body["series_id"], use_bdfugue=bool(body.get("use_bdfugue", True)), force_refresh=bool(body.get("force_refresh", True)))
                    self.send_json(res, 200 if res.get("ok") else 400)
                else:
                    self.send_json({"ok": False, "error": f"Action inconnue : {act}"}, 400)
            elif p.path == "/api/semi/apply":
                res = apply_semi_proposal(
                    body["series_id"],
                    apply_series=bool(body.get("apply_series", True)),
                    book_ids=body.get("book_ids"),
                )
                self.send_json(res, 200 if res.get("ok") else 400)
            else:
                self.send_json({"ok": False, "error": "Not found"}, 404)
        except Exception as e:
            traceback.print_exc()
            self.send_json({"ok": False, "error": str(e)}, 500)




# === SÉLECTEUR D'ÉDITIONS BEDETHEQUE (COMPARAISON VISUELLE) ===
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from urllib.parse import parse_qs

def _img_signature(raw_bytes):
    """Calcule une signature légère (dHash 64 bits + histogramme RGB 48 valeurs)."""
    from PIL import Image
    im = Image.open(BytesIO(raw_bytes)).convert("RGB")
    # dHash 9x8 en niveaux de gris
    g = im.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    px = list(g.getdata())
    bits = []
    for row in range(8):
        off = row * 9
        for col in range(8):
            bits.append(1 if px[off + col] > px[off + col + 1] else 0)
    # Histogramme RGB 16 bins par canal (normalisé)
    small = im.resize((64, 64), Image.Resampling.BILINEAR)
    h = small.histogram()
    hist = []
    for c in range(3):
        ch = h[c * 256:(c + 1) * 256]
        bins = [sum(ch[i * 16:(i + 1) * 16]) for i in range(16)]
        tot = sum(bins) or 1
        hist.extend(v / tot for v in bins)
    return bits, hist

def _cover_similarity(sig_a, sig_b):
    """Retourne un score de ressemblance 0..100 entre deux signatures."""
    if not sig_a or not sig_b:
        return 0
    bits_a, hist_a = sig_a
    bits_b, hist_b = sig_b
    ham = sum(1 for a, b in zip(bits_a, bits_b) if a != b)
    dhash_sim = 1.0 - (ham / 64.0)
    hist_sim = sum(min(a, b) for a, b in zip(hist_a, hist_b)) / 3.0
    score = (0.65 * dhash_sim + 0.35 * hist_sim) * 100.0
    return int(round(max(0.0, min(100.0, score))))

def _extract_candidate_cover(fetcher, url, source):
    try:
        res_get = fetcher.get(url)
        html = (res_get[1] if len(res_get) > 1 else '') if isinstance(res_get, tuple) else res_get
        if not html:
            return ""
        from bs4 import BeautifulSoup
        sp = BeautifulSoup(html, "html.parser")
        og = sp.select_one('meta[property="og:image"]')
        if og and og.get("content"):
            cu = og["content"].strip()
            if cu.startswith("http") and "logo" not in cu.lower():
                return cu
        sel = '.couverture img, img[src*="Couvertures"]' if source == "bdt" else '.entryPicture img, img[src*="/public/images/vols/"], img[src*="/public/images/series/"]'
        img = sp.select_one(sel)
        if img:
            cu = (img.get("data-src") or img.get("src") or "").strip()
            if cu.startswith("//"):
                cu = "https:" + cu
            elif cu.startswith("/"):
                cu = ("https://www.bedetheque.com" if source == "bdt" else "https://www.manga-news.com") + cu
            if cu.startswith("http"):
                return cu
    except Exception:
        pass
    return ""


def _enrich_candidates_covers(series_id, candidates, fetcher):
    if not candidates:
        return candidates
    sig_k = None
    try:
        raw_k, _ = komga_req(f"/api/v1/series/{series_id}/thumbnail", binary=True)
        if raw_k:
            sig_k = _img_signature(raw_k)
    except Exception:
        pass
    for c in candidates[:6]:
        if not c.get("cover_url"):
            c["cover_url"] = _extract_candidate_cover(fetcher, c.get("url", ""), c.get("source", ""))
    def _sim(c):
        cu = c.get("cover_url")
        if cu and sig_k:
            try:
                raw_c = _download_bdt_bytes(cu)
                if raw_c:
                    c["similarity"] = _cover_similarity(sig_k, _img_signature(raw_c))
            except Exception:
                pass
        return c
    with ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(_sim, candidates[:6]))
    candidates.sort(key=lambda x: (x.get("similarity", -1), x.get("score", 0)), reverse=True)
    return candidates


def _download_bdt_bytes(url):
    import requests
    ref = "https://www.manga-news.com/" if "manga-news.com" in str(url or "").lower() else "https://www.bedetheque.com/"
    r = requests.get(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": ref,
        },
        timeout=10,
    )
    if r.status_code == 200 and r.content:
        return r.content, r.headers.get("Content-Type", "image/jpeg")
    return b"", "image/jpeg"

def fetch_book_editions(series_id, book_id, number):
    s = komga_req(f"/api/v1/series/{series_id}")
    s_title = (s.get("metadata") or {}).get("title") or s.get("name") or ""
    libs = get_libraries_map()
    lib_name = libs.get(s.get("libraryId", ""), "")
    is_manga = lib_name.strip().lower() in MANGA_LIBRARIES

    try:
        num_int = int(float(str(number).replace(",", ".")))
    except Exception:
        num_int = None

    # 1. Déterminer la source (override prioritaire, puis Manga-News pour les mangas, sinon Bedetheque)
    ov = get_override(series_id) if "get_override" in globals() else (load_overrides() or {}).get(series_id)
    if isinstance(ov, dict):
        ov_src, ov_url = str(ov.get("source") or "").lower(), str(ov.get("url") or "")
    elif isinstance(ov, (tuple, list)) and len(ov) >= 2:
        ov_src, ov_url = str(ov[0] or "").lower(), str(ov[1] or "")
    else:
        ov_src, ov_url = "", ""

    is_mn_ov = bool(ov_url and (ov_src in ("mn", "manga-news") or "manga-news.com" in ov_url.lower()))
    is_bdt_ov = bool(ov_url and (ov_src in ("bdt", "bedetheque") or "bedetheque.com" in ov_url.lower()))

    db_path = globals().get("CACHE_DB") or globals().get("HTTP_CACHE_DB") or "/app/http_cache.sqlite"
    fetcher = m3.CachedFetcher(db_path)

    editions = []
    album_url = ""
    ed_source = "bdt"

    # 1a. Branche Manga-News (override MN ou bibliothèque Mangas sans override BDT)
    if (is_mn_ov or (is_manga and not is_bdt_ov)) and num_int is not None and hasattr(m3, "mn_parse_book_editions"):
        mn_url = ov_url if is_mn_ov else ""
        if not mn_url:
            mn_cands = m3.mn_search_series(fetcher, s_title) or []
            if mn_cands:
                mn_url = mn_cands[0].get("url", "")
        if mn_url:
            editions, album_url = m3.mn_parse_book_editions(fetcher, mn_url, num_int, author_map=globals().get("AUTHOR_MAP") or {})
            if editions:
                ed_source = "mn"
            elif is_mn_ov:
                return {"ok": False, "error": f"Aucune édition Manga-News trouvée pour le tome #{number} de '{s_title}'."}

    # 1b. Branche Bedetheque (BD/Comics, override BDT, ou repli si MN vide)
    if not editions:
        bdt_url = ov_url if is_bdt_ov else ""
        if not bdt_url:
            cands = m3.bdt_search_series(fetcher, s_title) or []
            if cands:
                bdt_url = cands[0].get("url", "")
        if not bdt_url:
            return {"ok": False, "error": f"Série '{s_title}' introuvable sur Manga-News et Bedetheque (ajoute un override)."}

        parsed = m3.bdt_parse_series_page(fetcher, bdt_url, {}, fetch_album_pages=False)
        vols = (parsed or {}).get("volumes") or (parsed or {}).get("albums") or {}
        vol = vols.get(num_int) or vols.get(str(num_int)) or vols.get(str(number))
        album_url = (vol or {}).get("url") or ""
        if not album_url:
            return {"ok": False, "error": f"Tome #{number} introuvable sur la fiche Bedetheque de '{s_title}'."}

        editions = m3.bdt_parse_album_editions(fetcher, album_url)
        if not editions:
            return {"ok": False, "error": "Aucune édition trouvée sur la page album Bedetheque."}
        ed_source = "bdt"

    # 4. Signature de la couverture Komga
    komga_sig = None
    try:
        k_bytes, _ = komga_req(f"/api/v1/books/{book_id}/thumbnail", binary=True)
        if k_bytes:
            komga_sig = _img_signature(k_bytes)
    except Exception:
        komga_sig = None

    # 5. Télécharger les miniatures Bedetheque uniques en parallèle et calculer la ressemblance
    uniq_urls = sorted({e["cover_url"] for e in editions if e.get("cover_url")})
    sig_by_url = {}
    if komga_sig and uniq_urls:
        def _worker(u):
            try:
                raw, _ = _download_bdt_bytes(u)
                return u, (_img_signature(raw) if raw else None)
            except Exception:
                return u, None
        with ThreadPoolExecutor(max_workers=8) as ex:
            for u, sg in ex.map(_worker, uniq_urls):
                if sg:
                    sig_by_url[u] = sg

    for e in editions:
        sg = sig_by_url.get(e.get("cover_url", ""))
        e["similarity"] = _cover_similarity(komga_sig, sg) if (komga_sig and sg) else 0
        fl = e.get("flags") or {}
        e["completeness"] = sum(1 for k in ("isbn", "date", "syn", "aut", "pub") if fl.get(k))
        e["is_isbn13"] = 1 if _is_native_isbn13(e.get("isbn") or e.get("isbn_raw")) else 0

    # Tri : palier de ressemblance 5%, complétude, ISBN-13 natif, ressemblance exacte, date la plus récente
    editions.sort(
        key=lambda e: (e["similarity"] // 5, e["completeness"], e["is_isbn13"], e["similarity"], e.get("releaseDate") or ""),
        reverse=True,
    )
    return {
        "ok": True,
        "source": ed_source,
        "series_title": s_title,
        "album_url": album_url,
        "book_id": book_id,
        "number": str(number),
        "editions": editions,
    }

def _to_isbn13(raw):
    s = re.sub(r"[^0-9Xx]", "", str(raw or "")).upper()
    if len(s) == 10 and s[:9].isdigit():
        core = "978" + s[:9]
        chk = (10 - sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(core)) % 10) % 10
        return core + str(chk)
    if len(s) == 13 and s.isdigit() and s.startswith(("978", "979")):
        chk = (10 - sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(s[:12])) % 10) % 10
        if int(s[12]) == chk:
            return s
    return ""

def _is_native_isbn13(raw):
    s = re.sub(r"[^0-9Xx]", "", str(raw or "")).upper()
    return len(s) == 13 and bool(_to_isbn13(s))

def _pick_best_isbn_edition(editions):
    cands = []
    for e in (editions or []):
        raw = e.get("isbn") or e.get("isbn_raw") or ""
        i13 = _to_isbn13(raw)
        if not i13:
            continue
        fl = e.get("flags") or {}
        comp = sum(1 for k in ("isbn", "date", "syn", "aut", "pub") if fl.get(k))
        cands.append(((1 if _is_native_isbn13(raw) else 0, comp, e.get("releaseDate") or ""), i13, e))
    if not cands:
        return "", None
    cands.sort(key=lambda x: x[0], reverse=True)
    return cands[0][1], cands[0][2]

def apply_book_edition(book_id, edition):
    patch = {}
    if edition.get("title"):
        patch["title"] = edition["title"]
    isbn13 = _to_isbn13(edition.get("isbn") or edition.get("isbn_raw"))
    if isbn13:
        patch["isbn"] = isbn13
        patch["isbnLock"] = True
    if edition.get("releaseDate"):
        patch["releaseDate"] = edition["releaseDate"]
        patch["releaseDateLock"] = True
    if edition.get("summary"):
        patch["summary"] = edition["summary"]
        patch["summaryLock"] = True
    if edition.get("authors"):
        patch["authors"] = edition["authors"]
        patch["authorsLock"] = True
    if not patch:
        return {"ok": False, "error": "Aucune métadonnée exploitable dans cette édition."}
    komga_req(f"/api/v1/books/{book_id}/metadata", method="PATCH", payload=patch)
    return {"ok": True, "applied_fields": list(patch.keys())}


class Server(ThreadingHTTPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    print(f"KomgaMAJ prêt sur http://{HOST}:{PORT} (Komga: {KOMGA_URL})", flush=True)
    Server((HOST, PORT), Handler).serve_forever()
