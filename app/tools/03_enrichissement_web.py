#!/usr/bin/env python3
"""
Brique 3 v2 : Enrichissement Web Komga (Bedetheque + Manga-News).
- Cache SQLite local (reprise sur arrêt sans re-télécharger).
- Mode simulation (--dry-run) actif par défaut. Ajouter --apply pour écrire.
"""

import argparse
import csv
from html import unescape as html_unescape
import json
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "komga_config.json"
TABLES_DIR = BASE_DIR / "tables"
LOGS_DIR = BASE_DIR / "logs"
BACKUP_DIR = BASE_DIR / "backups_json"
CACHE_DIR = BASE_DIR / "cache"
CACHE_DB = CACHE_DIR / "web_cache.sqlite"
OVERRIDE_CSV = TABLES_DIR / "series_urls_override.csv"

IGNORED_LIBRARIES = {
    "collections d'auteurs",
    "collection d'auteurs",
    "collection d'auteur",
}

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"

FR_MONTHS = {
    "janvier": 1, "janv": 1, "jan": 1,
    "fevrier": 2, "fevr": 2, "fev": 2,
    "mars": 3, "mar": 3,
    "avril": 4, "avr": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7, "juil": 7,
    "aout": 8,
    "septembre": 9, "sept": 9, "sep": 9,
    "octobre": 10, "oct": 10,
    "novembre": 11, "nov": 11,
    "decembre": 12, "dec": 12,
}

ROLE_MAP = {
    "scenario": "writer",
    "scenariste": "writer",
    "histoire": "writer",
    "auteur": "writer",
    "dessin": "penciller",
    "dessinateur": "penciller",
    "illustration": "penciller",
    "couleurs": "colorist",
    "couleur": "colorist",
    "coloriste": "colorist",
    "encrage": "inker",
    "encreur": "inker",
    "lettrage": "letterer",
    "lettreur": "letterer",
    "couverture": "cover",
    "traduction": "translator",
    "traducteur": "translator",
}

PLACEHOLDER_AUTHOR_RE = re.compile(r"^\s*<[^>]+>\s*$")
NOISE_AUTHOR_VALUES = {"n&b", "quadrichromie", "indetermine", "inconnu", "anonyme", "collectif", "autre", "divers", "-"}
INITIALS_RE = re.compile(r"^(?:[A-Z]\.)+$")
HS_OR_INT_RE = re.compile(r"\b(H\.?S\.?|Hors[\s-]*s[ée]rie|Int\.?|Int[ée]grale|Coffret|Sp[ée]cial)\b", re.IGNORECASE)


# -------------------- Utilitaires texte & normalisation --------------------

def nfc_clean(s):
    s = unicodedata.normalize("NFC", (s or "").replace("\xa0", " ").replace("\u202f", " "))
    return re.sub(r"\s+", " ", s).strip()


def strip_accents(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))


def reorder_trailing_paren(title):
    """
    'Quête de l'oiseau du temps (La)' -> 'La Quête de l'oiseau du temps'
    'Sillage (Les chroniques de)'     -> 'Les chroniques de Sillage'
    """
    t = nfc_clean(title)
    m = re.match(r"^(.+?)\s*\(([^()]{1,40})\)\s*$", t)
    if not m:
        return t
    main, inside = m.group(1).strip(), m.group(2).strip()
    low = inside.lower()
    is_article = low in {"le", "la", "les", "l'", "un", "une", "des", "the", "a", "an"}
    is_prefix_phrase = bool(re.search(r"(?:\bde|\bd'|\bdu|\bdes|\bà|\bau|\baux)$", low))
    if not (is_article or is_prefix_phrase):
        return t
    if inside.endswith("'"):
        return f"{inside}{main}"
    return f"{inside} {main}"


def norm_title_key(s):
    s = reorder_trailing_paren(s)
    s = strip_accents(s).lower()
    s = s.replace("œ", "oe").replace("æ", "ae")
    return " ".join(re.findall(r"[a-z0-9]+", s))


def strip_leading_article(s):
    return re.sub(r"^(?:l'|le\s+|la\s+|les\s+|un\s+|une\s+|the\s+)", "", nfc_clean(s), flags=re.IGNORECASE).strip()


_SEARCH_STOPWORDS = {
    "the","a","an","of","and","or","in","on","at","to","for","with","by","from",
    "le","la","les","l","un","une","des","de","du","d","et","ou","en","au","aux",
    "sur","sous","dans","par","pour","sans","avec",
}
_GENERIC_SUBTITLE_WORDS = {
    "edition","volume","tome","integrale","deluxe","perfect","special","gaiden",
    "zero","chronicle","chronicles","adventure","adventures","story","stories",
    "legend","legends","world","master","dragon","monster","part","film","movie",
    "remix","remastered","reloaded","plus","new","next","return","returns",
}
_TITLE_SEG_RE = re.compile(r"\s*[:–—]\s*|\s+-\s+")

def _content_tokens(text):
    toks = re.split(r"[\s'’\"()\[\],.!?;:–—/-]+", nfc_clean(text).lower())
    return [t for t in toks if len(t) >= 2 and t not in _SEARCH_STOPWORDS]

def _split_title_segments(text):
    t = re.sub(r"\s*\(\d{4}\)\s*$", "", reorder_trailing_paren(nfc_clean(text))).strip()
    return [s.strip() for s in _TITLE_SEG_RE.split(t) if s.strip()]

def _build_search_subqueries(title, max_q=5):
    t = nfc_clean(title)
    if not t: return []
    raw_q = [t]
    no_art = strip_leading_article(t)
    if no_art: raw_q.append(no_art)
    segs = _split_title_segments(t)
    if len(segs) > 1:
        raw_q.append(segs[-1])
        raw_q.append(segs[0])
    cw = [w for w in re.split(r"[\s'’\"()\[\],.!?;:–—/-]+", t) if len(w) >= 2 and w.lower() not in _SEARCH_STOPWORDS]
    if len(cw) >= 3: raw_q.append(" ".join(cw[:2]))
    if len(cw) >= 4: raw_q.append(" ".join(cw[-2:]))
    rare = [w for w in cw if len(w) >= 6 and w.lower() not in _GENERIC_SUBTITLE_WORDS]
    if rare: raw_q.append(max(rare, key=len))
    seen, out = set(), []
    for q in raw_q:
        qn = q.strip()
        ql = qn.lower()
        if len(qn) >= 2 and ql not in seen:
            seen.add(ql)
            out.append(qn)
    return out[:max_q]

def title_similarity(a, b):
    ka, kb = norm_title_key(a), norm_title_key(b)
    if not ka or not kb: return 0.0
    if ka == kb: return 1.0
    ka2 = norm_title_key(strip_leading_article(reorder_trailing_paren(a)))
    kb2 = norm_title_key(strip_leading_article(reorder_trailing_paren(b)))
    if ka2 and ka2 == kb2: return 0.96
    best = max(
        SequenceMatcher(None, ka, kb).ratio(),
        SequenceMatcher(None, ka2, kb2).ratio() * 0.95 if (ka2 and kb2) else 0.0,
    )
    a_set = {x for x in (ka, ka2) if x}
    b_set = {x for x in (kb, kb2) if x}
    for tset, other in ((a_set, b), (b_set, a)):
        for idx, seg in enumerate(_split_title_segments(other)):
            sk = norm_title_key(seg)
            sk2 = norm_title_key(strip_leading_article(seg))
            if not (tset & {x for x in (sk, sk2) if x}): continue
            cw = _content_tokens(sk)
            if idx > 0:
                if len(cw) >= 4: best = max(best, 0.92)
                elif len(cw) >= 2: best = max(best, 0.88)
                elif len(cw) == 1 and len(cw[0]) >= 5 and cw[0] not in _GENERIC_SUBTITLE_WORDS: best = max(best, 0.80)
            elif len(cw) >= 2 or len(sk) >= 5:
                best = max(best, 0.79)
    acw = _content_tokens(ka)
    if len(acw) >= 2 and f" {ka} " in f" {kb} ":
        if kb.endswith(ka):
            best = max(best, 0.86 if len(acw) >= 3 else 0.81)
        else:
            bcw = max(len(_content_tokens(kb)), 1)
            best = max(best, min(0.80, 0.72 + 0.08 * len(acw) / bcw))
    return best

def smart_title_token(tok):
    if INITIALS_RE.match(tok):
        return tok
    parts = re.split(r"([-'])", tok)
    out = []
    for p in parts:
        if p in ("-", "'") or not p:
            out.append(p)
        elif p.isupper() and len(p) > 1 and not INITIALS_RE.match(p):
            out.append(p[0].upper() + p[1:].lower())
        else:
            out.append(p)
    return "".join(out)


def is_allcaps_word(tok):
    letters = [c for c in tok if c.isalpha()]
    return len(letters) >= 2 and all(c.isupper() for c in letters) and not INITIALS_RE.match(tok)


def is_mixed_word(tok):
    return any(c.islower() for c in tok)


def author_canonical_key(name):
    s = strip_accents(nfc_clean(name or "")).lower()
    tokens = [t for t in re.split(r"[^a-z0-9]+", s) if t]
    return " ".join(sorted(tokens))


def normalize_web_author_name(raw, author_map):
    s = nfc_clean(raw)
    if not s or PLACEHOLDER_AUTHOR_RE.match(s):
        return None
    if strip_accents(s).lower() in NOISE_AUTHOR_VALUES:
        return None

    s = re.sub(r"\s*\((?:\d+|mangaka|h|f)\)\s*$", "", s, flags=re.IGNORECASE).strip()

    if "," in s:
        parts = [p.strip() for p in s.split(",", 1)]
        if parts[0] and parts[1]:
            s = f"{parts[1]} {parts[0]}"
        else:
            s = parts[0] or parts[1]

    tokens = s.split(" ")
    has_caps = any(is_allcaps_word(t) for t in tokens)
    has_mixed = any(is_mixed_word(t) for t in tokens)
    if has_caps and has_mixed:
        if is_allcaps_word(tokens[0]) and is_mixed_word(tokens[-1]):
            idx = 0
            while idx < len(tokens) and not is_mixed_word(tokens[idx]):
                idx += 1
            s = " ".join([smart_title_token(t) for t in tokens[idx:]] + [smart_title_token(t) for t in tokens[:idx]])
        else:
            s = " ".join(smart_title_token(t) for t in tokens)
    elif not has_mixed:
        s = " ".join(smart_title_token(t) for t in tokens)

    if s in author_map:
        return author_map[s]
    low_map = author_map.get("__lower__", {})
    if s.lower() in low_map:
        return low_map[s.lower()]
    canon_map = author_map.get("__canon__", {})
    ck = author_canonical_key(s)
    if ck and ck in canon_map:
        return canon_map[ck]
    return s


def format_valid_date(y, mo, d):
    try:
        datetime(y, mo, d)
        return f"{y:04d}-{mo:02d}-{d:02d}"
    except ValueError:
        if 1 <= mo <= 12:
            return f"{y:04d}-{mo:02d}-01"
        return None


def parse_french_date(raw):
    s = nfc_clean(raw)
    if not s:
        return None

    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", s)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        res = format_valid_date(y, mo, d)
        if res:
            return res

    s_ascii = strip_accents(s).lower()
    m = re.search(r"\b(\d{1,2})?\s*([a-z]{3,10})\.?\s+(\d{4})\b", s_ascii)
    if m and m.group(2) in FR_MONTHS:
        d = int(m.group(1)) if m.group(1) else 1
        mo = FR_MONTHS[m.group(2)]
        y = int(m.group(3))
        res = format_valid_date(y, mo, d)
        if res:
            return res

    m = re.search(r"\b(\d{1,2})/(\d{4})\b", s)
    if m:
        mo, y = int(m.group(1)), int(m.group(2))
        res = format_valid_date(y, mo, 1)
        if res:
            return res

    m = re.search(r"\b(19\d{2}|20\d{2})\b", s)
    if m:
        return f"{int(m.group(1)):04d}-01-01"
    return None


def isbn13_checksum_ok(s):
    if len(s) != 13 or not s.isdigit():
        return False
    tot = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(s[:12]))
    return ((10 - (tot % 10)) % 10) == int(s[12])


def isbn10_to_13(s):
    if len(s) != 10 or not s[:9].isdigit() or s[9] not in "0123456789X":
        return None
    s10 = sum(int(d) * (10 - i) for i, d in enumerate(s[:9])) + (10 if s[9] == "X" else int(s[9]))
    if s10 % 11 != 0:
        return None
    core = "978" + s[:9]
    tot = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(core))
    return core + str((10 - (tot % 10)) % 10)


def clean_isbn(raw):
    s = re.sub(r"[^0-9Xx]", "", (raw or "")).upper()
    if len(s) == 13 and isbn13_checksum_ok(s):
        return s
    if len(s) == 10:
        return isbn10_to_13(s)
    return None


def clean_summary(raw):
    if not raw:
        return ""
    s = unicodedata.normalize("NFC", raw.replace("\xa0", " "))
    s = re.sub(r"^\s*R[ée]sum[ée]\s*:?\s*", "", s.strip(), flags=re.IGNORECASE)
    s = re.sub(r"\r\n?", "\n", s)
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    s = s.strip()
    if len(s) < 25:
        return ""
    if re.search(r"aucun r[ée]sum[ée]|pas encore de r[ée]sum[ée]", s, re.IGNORECASE):
        return ""
    return s


def map_status(raw):
    s = strip_accents(raw or "").lower()
    if any(k in s for k in ("finie", "terminee", "termine", "one shot", "one-shot", "complete")):
        return "ENDED"
    if any(k in s for k in ("abandon", "stoppee", "stoppe", "annule")):
        return "ABANDONED"
    if any(k in s for k in ("pause", "suspend", "interromp", "hiatus")):
        return "HIATUS"
    if "en cours" in s:
        return "ONGOING"
    return None


# -------------------- Cache HTTP SQLite --------------------

class CachedFetcher:
    def __init__(self, db_path, delay=1.5, refresh=False):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS http_cache (
                url TEXT PRIMARY KEY,
                status INTEGER,
                body TEXT,
                fetched_at TEXT
            )"""
        )
        self.conn.commit()
        self.delay = delay
        self.refresh = refresh
        self.last_net_call = 0.0
        self.net_calls = 0
        self.cache_hits = 0
        self.cf_blocks = 0
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
        })

    def get(self, url, extra_headers=None):
        if not self.refresh:
            row = self.conn.execute("SELECT status, body FROM http_cache WHERE url = ?", (url,)).fetchone()
            if row is not None:
                if "Just a moment..." not in (row[1] or "")[:500]:
                    self.cache_hits += 1
                    return row[0], row[1]

        elapsed = time.time() - self.last_net_call
        if self.last_net_call > 0 and elapsed < self.delay:
            time.sleep(self.delay - elapsed)

        hdrs = dict(extra_headers or {})
        if "bedetheque.com" in url and "Referer" not in hdrs:
            hdrs["Referer"] = "https://www.bedetheque.com/"

        try:
            r = self.session.get(url, headers=hdrs, timeout=20)
            self.last_net_call = time.time()
            self.net_calls += 1
            status, body = r.status_code, r.text
            if "Just a moment..." in body[:600] or status == 403:
                self.cf_blocks += 1
                print(f"  [!] Blocage HTTP {status} (Cloudflare/anti-bot) sur {url}")
                return status, ""
            if status in (200, 404):
                self.conn.execute(
                    "REPLACE INTO http_cache (url, status, body, fetched_at) VALUES (?, ?, ?, ?)",
                    (url, status, body, datetime.now().isoformat()),
                )
                self.conn.commit()
            return status, body
        except Exception as e:
            return 0, f"ERROR: {e}"

    def close(self):
        self.conn.close()


# -------------------- Parseur BEDETHEQUE --------------------

def isbn13_to_10(isbn13):
    d = re.sub(r"\D", "", isbn13 or "")
    if len(d) != 13 or not d.startswith("978"):
        return ""
    core = d[3:12]
    s = sum(int(c) * (10 - i) for i, c in enumerate(core))
    rem = (11 - (s % 11)) % 11
    return core + ("X" if rem == 10 else str(rem))


def bnf_fetch_summary_by_isbn(fetcher, isbn13):
    """Récupère le résumé éditeur (champ UNIMARC 330) via l'API SRU de la BnF (ISBN-13 ou ISBN-10)."""
    d = re.sub(r"\D", "", isbn13 or "")
    if len(d) != 13:
        return ""
    isbn10 = isbn13_to_10(d)
    if isbn10:
        q = f'bib.isbn adj "{d}" or bib.isbn adj "{isbn10}"'
    else:
        q = f'bib.isbn adj "{d}"'
    url = "https://catalogue.bnf.fr/api/SRU?version=1.2&operation=searchRetrieve&query=" + urllib.parse.quote(q) + "&recordSchema=unimarcxchange"
    st, body = fetcher.get(url)
    if st != 200 or not body or 'tag="330"' not in body:
        return ""
    best = ""
    for rec in re.findall(r"<mxc:record\b.*?</mxc:record>", body, re.S):
        parts = []
        for blk in re.findall(r'<mxc:datafield[^>]*tag="330"[^>]*>(.*?)</mxc:datafield>', rec, re.S):
            for sub in re.findall(r'<mxc:subfield code="a">(.*?)</mxc:subfield>', blk, re.S):
                txt = clean_summary(html_unescape(sub))
                if txt:
                    parts.append(txt)
        cand = "\n".join(parts).strip()
        if len(cand) > len(best):
            best = cand
    return best if len(best) >= 30 else ""


_BDT_ART_END_RE = re.compile(r"^(.*?)\s*\((Le\vert{}La\vert{}Les\vert{}L'\vert{}L’\vert{}Un\vert{}Une\vert{}Des\vert{}The)\)\s*$", re.IGNORECASE)
_BDT_LEAD_ART_RE = re.compile(r"^(?:le|la|les|l'|l’|un|une|des|the)\s+", re.IGNORECASE)


def _bdt_normalize_label(raw_lbl):
    """Retourne (label_sans_disambig_article_en_tete, has_disambig)."""
    lbl = nfc_clean(raw_lbl)
    has_disambig = False
    # Retirer les suffixes de désambiguïsation (Auteur/Éditeur) en fin de label, sauf les articles (Le)/(La)/(L')
    while True:
        m = re.search(r"\s*\(([^()]+)\)\s*$", lbl)
        if not m:
            break
        inside = m.group(1).strip()
        if inside.lower() in {"le", "la", "les", "l'", "l’", "un", "une", "des", "the"}:
            break
        has_disambig = True
        lbl = lbl[:m.start()].strip()
    # Replacer l'article final (Le/La/Les/L') en tête
    m_art = _BDT_ART_END_RE.match(lbl)
    if m_art:
        art = m_art.group(2)
        sep = "" if art.endswith(("'", "’")) else " "
        lbl = f"{art}{sep}{m_art.group(1).strip()}"
    return lbl, has_disambig


def bdt_search_series(fetcher, title):
    t_clean = nfc_clean(title)
    if not t_clean: return []
    lang_skip = re.compile(r"\(en\s+(?:anglais|portugais|espagnol|allemand|italien|n[ée]erlandais|japonais|polonais|russe|chinois|cor[ée]en)\)", re.I)
    queries = [t_clean]
    no_art = _BDT_LEAD_ART_RE.sub("", t_clean).strip()
    if no_art and no_art.lower() != t_clean.lower(): queries.append(no_art)
    for base_q in list(queries):
        if re.search(r"\bet\b", base_q, re.I): queries.append(re.sub(r"\bet\b", "&", base_q, flags=re.I))
        elif "&" in base_q: queries.append(re.sub(r"\s*&\s*", " et ", base_q))
    short_q = re.split(r"\s+[-–:]\s+", no_art or t_clean)[0].strip()
    words = short_q.split()
    if len(words) > 2: queries.append(" ".join(words[:2]))
    elif words and words[0].isdigit() and len(words) > 1: queries.append(words[0])
    seen_q, uniq_q = set(), []
    for q in queries:
        ql = q.lower().strip()
        if len(ql) >= 2 and ql not in seen_q:
            seen_q.add(ql); uniq_q.append(q)

    by_sid = {}
    def _add(sid, lbl):
        if not sid or not lbl or lang_skip.search(lbl): return
        clean_lbl, has_disambig = _bdt_normalize_label(lbl)
        score = max(title_similarity(t_clean, lbl), title_similarity(t_clean, clean_lbl) - (0.01 if has_disambig else 0.0))
        prev = by_sid.get(sid)
        if not prev or score > prev["score"]:
            by_sid[sid] = {"id": sid, "label": lbl, "clean_label": clean_lbl, "has_disambig": has_disambig,
                           "score": score, "url": f"https://www.bedetheque.com/serie-{sid}-BD-x__10000.html"}

    for qi, q in enumerate(uniq_q):
        url = "https://www.bedetheque.com/ajax/series?term=" + urllib.parse.quote(q)
        st, body = fetcher.get(url, extra_headers={"X-Requested-With": "XMLHttpRequest"})
        if st != 200 or not body or not body.strip().startswith("["): continue
        try: items = json.loads(body)
        except Exception: continue
        for it in items:
            _add(str(it.get("id") or "").strip(), nfc_clean(html_unescape(it.get("value") or it.get("label") or "")))
        if qi == 0 and any(c["score"] >= 0.92 and not c["has_disambig"] for c in by_sid.values()): break

    if not any(c["score"] >= 0.88 and not c["has_disambig"] for c in by_sid.values()):
        for q in _build_search_subqueries(t_clean, max_q=4):
            url = "https://www.bedetheque.com/search/tout?RechTexte=" + urllib.parse.quote(q)
            st, body = fetcher.get(url)
            if st != 200 or not body: continue
            sp = BeautifulSoup(body, "html.parser")
            for a in sp.select("a[href*='/serie-']"):
                ms = re.search(r"/serie-(\d+)-BD-", a.get("href", ""), re.I)
                if not ms: continue
                l1 = a.select_one(".bdt-liste-l1")
                raw = re.sub(r"\s+", " ", (l1 or a).get_text("")).strip()
                _add(ms.group(1), nfc_clean(html_unescape(raw)))
            if any(c["score"] >= 0.88 and not c["has_disambig"] for c in by_sid.values()): break

    return sorted(by_sid.values(), key=lambda x: (-x["score"], x["has_disambig"], len(x["label"])))

def bdt_pick_best_series(fetcher, cands, min_score, s_pub, s_books, author_map, fetch_bdt_albums, nums_needing_summary, is_oneshot):
    """Sélectionne la bonne fiche Bedetheque, avec désambiguïsation par titres de tomes / éditeur en cas d'homonymes."""
    from difflib import SequenceMatcher
    good = [c for c in cands if c["score"] >= min_score]
    if not good:
        return None, 0.0

    # Cas simple : 1 seul bon candidat sans parenthèse de désambiguïsation (ou 1er parfait non ambigu)
    if len(good) == 1 and not good[0]["has_disambig"]:
        wd = bdt_parse_series_page(fetcher, good[0]["url"], author_map, fetch_bdt_albums, nums_needing_summary, is_oneshot=is_oneshot)
        return wd, good[0]["score"]
    if not good[0]["has_disambig"] and good[0]["score"] >= 0.98 and (len(good) == 1 or good[1]["score"] < good[0]["score"] - 0.05):
        wd = bdt_parse_series_page(fetcher, good[0]["url"], author_map, fetch_bdt_albums, nums_needing_summary, is_oneshot=is_oneshot)
        return wd, good[0]["score"]

    # Désambiguïsation : comparer les tomes (titres) et l'éditeur Komga aux top candidats Bedetheque
    komga_titles = {}
    for b in s_books[:5]:
        bn = extract_book_int_num(b)
        bt = nfc_clean(b.get("metadata", {}).get("title") or "")
        if bn is not None and bt and not re.fullmatch(r"Tome\s+0*\d+", bt, re.IGNORECASE):
            komga_titles[bn] = norm_title_key(bt)
    pub_k = norm_title_key(s_pub) if s_pub else ""

    best_cand, best_ev = None, -1
    for c in good[:6]:
        wd_probe = bdt_parse_series_page(fetcher, c["url"], author_map, False, set(), is_oneshot=is_oneshot)
        if not wd_probe:
            continue
        ev = 0
        for bn, kt in komga_titles.items():
            wa = wd_probe["albums"].get(bn)
            if wa and wa.get("title"):
                wt = norm_title_key(wa["title"])
                if kt == wt or SequenceMatcher(None, kt, wt).ratio() >= 0.80:
                    ev += 10
        if pub_k and wd_probe.get("publisher"):
            wp = norm_title_key(wd_probe["publisher"])
            if pub_k == wp or pub_k in wp or wp in pub_k:
                ev += 4
        if ev > best_ev:
            best_ev = ev
            best_cand = c

    # On exige une preuve (titre de tome ou éditeur) pour trancher des homonymes
    if best_cand and best_ev >= 4:
        wd = bdt_parse_series_page(fetcher, best_cand["url"], author_map, fetch_bdt_albums, nums_needing_summary, is_oneshot=is_oneshot)
        return wd, best_cand["score"]
    # Si un seul candidat non-ambigu dominait malgré tout
    if not good[0]["has_disambig"]:
        wd = bdt_parse_series_page(fetcher, good[0]["url"], author_map, fetch_bdt_albums, nums_needing_summary, is_oneshot=is_oneshot)
        return wd, good[0]["score"]
    return None, 0.0



def bdt_parse_series_page(fetcher, series_url, author_map, fetch_album_pages=False, nums_needing_summary=None, is_oneshot=False):
    if "__10000" not in series_url and series_url.endswith(".html"):
        series_url = series_url[:-5] + "__10000.html"

    status, html = fetcher.get(series_url)
    if status != 200 or not html:
        return None

    soup = BeautifulSoup(html, "lxml")

    h1 = soup.select_one("h1")
    web_title = ""
    if h1:
        web_title = re.sub(r"^\s*S[ée]rie\s*:\s*", "", nfc_clean(h1.get_text(" ", strip=True)), flags=re.IGNORECASE).strip()
        web_title = reorder_trailing_paren(web_title)

    parution_el = soup.select_one("b.bdt-sh-parution")
    web_status = map_status(parution_el.get_text(" ", strip=True)) if parution_el else None

    web_genres = []
    for g in soup.select("span.bdt-sh-genres a.bdt-sh-genre, a.bdt-sh-genre"):
        txt = nfc_clean(g.get_text(" ", strip=True))
        if txt:
            web_genres.append(txt.lower())

    web_summary = ""
    for sel in [
        "section.bdt-ah--serie p.bdt-ah-resume",
        "section.bdt-ah--serie .bdt-ah-resume-bloc",
        "section.bdt-ah--serie [itemprop='description']",
        "section.bdt-ah--serie .bdt-sh-resume",
    ]:
        el = soup.select_one(sel)
        if el:
            cand = clean_summary(el.get_text("\n", strip=True))
            if len(cand) > len(web_summary):
                web_summary = cand

    albums_by_num = {}
    publishers = Counter()
    need_syn_set = set(nums_needing_summary or [])

    articles = soup.select("article.bdt-edition.bdt-edition--detail")
    for art in articles:
        a_title = art.select_one("div.bdt-edition-head h3 a")
        if not a_title:
            continue
        album_url = a_title.get("href", "").strip()
        name_span = a_title.select_one("span[itemprop='name']") or a_title

        numa_el = name_span.select_one("span.bdt-numa")
        numa_txt = nfc_clean(numa_el.get_text(strip=True)) if numa_el else ""
        full_head = nfc_clean(name_span.get_text(" ", strip=True))

        m_head = re.match(r"^\s*([0-9]+)(?:\s+[0-9]+)?\s*([a-zA-Z]*)\s*\.\s*(.+?)\s*$", full_head)
        if m_head:
            num_int = int(m_head.group(1))
            num_alpha = (numa_txt or m_head.group(2) or "").strip()
            if re.search(r"[a-zA-Z]", num_alpha):
                continue
            album_title = nfc_clean(m_head.group(3))
        elif (is_oneshot or len(articles) == 1) and 1 not in albums_by_num:
            cleaned_head = nfc_clean(re.sub(r"^\s*\.\s*", "", full_head))
            if not cleaned_head or HS_OR_INT_RE.search(cleaned_head) or re.match(r"^(?:INT|HS|TL|TT|COFFRET|BOX)\b", cleaned_head, re.IGNORECASE):
                continue
            num_int = 1
            album_title = cleaned_head
        else:
            continue

        if num_int in albums_by_num:
            continue

        fields = {}
        dl = art.select_one("dl.bdt-sheet")
        if dl:
            current_dt = None
            for child in dl.children:
                if not getattr(child, "name", None):
                    continue
                if child.name == "dt":
                    current_dt = strip_accents(child.get_text(" ", strip=True)).lower().rstrip(":").strip()
                elif child.name == "dd" and current_dt:
                    fields.setdefault(current_dt, []).append(child)

        authors = []
        seen_auth = set()
        for dt_key, komga_role in ROLE_MAP.items():
            for dd in fields.get(dt_key, []):
                links = [nfc_clean(a.get_text(" ", strip=True)) for a in dd.select("a") if a.get_text(" ", strip=True)]
                raw_names = links if links else [nfc_clean(x) for x in re.split(r"[\n/]", dd.get_text("\n", strip=True)) if x.strip()]
                for rn in raw_names:
                    norm_n = normalize_web_author_name(rn, author_map)
                    if norm_n:
                        k = (norm_n.lower(), komga_role)
                        if k not in seen_auth:
                            seen_auth.add(k)
                            authors.append({"name": norm_n, "role": komga_role})

        release_date = None
        for dt_key in ("depot legal", "parution"):
            for dd in fields.get(dt_key, []):
                release_date = parse_french_date(dd.get_text(" ", strip=True))
                if release_date:
                    break
            if release_date:
                break

        isbn = None
        for dt_key in ("ean/isbn", "isbn", "ean"):
            for dd in fields.get(dt_key, []):
                isbn = clean_isbn(dd.get_text(" ", strip=True))
                if isbn:
                    break
            if isbn:
                break

        ed = None
        for dd in fields.get("editeur", []):
            txt = nfc_clean(dd.get_text(" ", strip=True))
            if txt:
                ed = txt
                publishers[txt] += 1
                break

        album_summary = ""
        for sel in ["p.bdt-ah-resume", ".bdt-edition-resume", "[itemprop='description']"]:
            el = art.select_one(sel)
            if el:
                cand = clean_summary(el.get_text("\n", strip=True))
                if len(cand) > len(album_summary):
                    album_summary = cand

        # Télécharger la fiche album UNIQUEMENT si ce tome existe sans synopsis dans Komga
        if not album_summary and fetch_album_pages and album_url and (num_int in need_syn_set):
            st_a, html_a = fetcher.get(album_url)
            if st_a == 200 and html_a:
                sp_a = BeautifulSoup(html_a, "lxml")
                for sel in [
                    "div.bdt-ah-resume-bloc p.bdt-ah-resume",
                    "p.bdt-ah-resume",
                    "div.bdt-ah-resume-bloc",
                    "section.bdt-ah--album [itemprop='description']",
                ]:
                    el = sp_a.select_one(sel)
                    if el:
                        cand = clean_summary(el.get_text("\n", strip=True))
                        if len(cand) > len(album_summary):
                            album_summary = cand
        if not album_summary and is_oneshot and web_summary:
            album_summary = web_summary

        albums_by_num[num_int] = {
            "number": num_int,
            "title": album_title,
            "authors": authors,
            "releaseDate": release_date,
            "isbn": isbn,
            "summary": album_summary,
            "publisher": ed,
            "url": album_url,
        }

    if is_oneshot and not web_summary and 1 in albums_by_num and albums_by_num[1]["summary"]:
        web_summary = albums_by_num[1]["summary"]

    main_publisher = publishers.most_common(1)[0][0] if publishers else ""

    return {
        "source": "bedetheque",
        "url": series_url,
        "title": web_title,
        "status": web_status,
        "publisher": main_publisher,
        "genres": sorted(set(web_genres)),
        "summary": web_summary,
        "albums": albums_by_num,
    }


# -------------------- Parseur MANGA-NEWS --------------------

def mn_search_series(fetcher, series_title):
    t = nfc_clean(series_title)
    if not t: return []
    queries = _build_search_subqueries(t, max_q=5)
    candidates = {}
    for qi, q in enumerate(queries):
        url = "https://www.manga-news.com/index.php/recherche/?q=" + urllib.parse.quote(q) + "&cat=manga-serie-vf"
        status, html = fetcher.get(url)
        if status != 200 or not html: continue
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.select("a[href*='/index.php/serie/']"):
            href = (a.get("href") or "").strip()
            if not href or "/serie-vo/" in href: continue
            if not href.startswith("http"): href = "https://www.manga-news.com/" + href.lstrip("/")
            href = href.split("#", 1)[0].split("?", 1)[0]
            if not re.search(r"/index\.php/serie/[^/]+/?$", href, re.I): continue
            title_attr = nfc_clean(a.get("title") or "")
            if re.match(r"^S[ée]ries?\s+Manga\s+VF\s*[-–:]\s*", title_attr, re.I):
                clean_lbl = re.sub(r"^S[ée]ries?\s+Manga\s+VF\s*[-–:]\s*", "", title_attr, flags=re.I).strip()
            else:
                raw_txt = nfc_clean(a.get_text(" ", strip=True))
                clean_lbl = re.sub(r"\s*\(\d{4}\).*$", "", raw_txt).strip()
            if not clean_lbl: continue
            score = title_similarity(t, clean_lbl)
            if href not in candidates or score > candidates[href]["score"]:
                candidates[href] = {"label": clean_lbl, "url": href, "score": score}
        if any(c["score"] >= 0.95 for c in candidates.values()): break
        if any(c["score"] >= 0.88 for c in candidates.values()): break
        if qi >= 1 and any(c["score"] >= 0.85 for c in candidates.values()): break
    return sorted(candidates.values(), key=lambda x: (-x["score"], len(x["label"])))

def parse_mn_entry_infos(soup):
    info = {}
    for li in soup.select(".entryInfos li, ul.entryInfos li, #informations li"):
        txt = nfc_clean(li.get_text(" ", strip=True))
        if ":" not in txt:
            continue
        k, v = txt.split(":", 1)
        info[strip_accents(k).lower().strip()] = v.strip()
    return info


def _mn_extract_first_isbn(raw):
    s = str(raw or "").strip()
    if not s:
        return ""
    for part in re.split(r"[,;/|]+", s):
        val = clean_isbn(part.strip())
        if val:
            return val
    m = re.search(r"(97[89][\d\- ]{10,16})", s)
    if m:
        val = clean_isbn(m.group(1))
        if val:
            return val
    return clean_isbn(s)


def _mn_find_parent_series_url(soup, ed_slug=""):
    if not soup:
        return ""
    slug_tokens = [t for t in re.split(r"[^a-z0-9]+", strip_accents(ed_slug).lower()) if len(t) >= 3 and t not in ("edition", "deluxe", "double", "perfect", "collector", "extreme", "integrale", "tome", "vol")]
    for sel in (".breadcrumb a[href*='/index.php/serie/']", "#informations a[href*='/index.php/serie/']", ".entryInfos a[href*='/index.php/serie/']", "a[href*='/index.php/serie/']"):
        cands = []
        for a in soup.select(sel):
            href = (a.get("href") or "").strip()
            if not href or "/critique/" in href.lower():
                continue
            full_h = href if href.startswith("http") else "https://www.manga-news.com/" + href.lstrip("/")
            if full_h not in cands:
                cands.append(full_h)
        if not cands:
            continue
        if slug_tokens:
            for u in cands:
                ul = strip_accents(u).lower()
                if any(tok in ul for tok in slug_tokens):
                    return u
        if sel != "a[href*='/index.php/serie/']":
            return cands[0]
    return ""


def _mn_extract_cover_url(soup):
    if not soup:
        return ""
    og = soup.select_one("meta[property='og:image']")
    if og and og.get("content"):
        u = og.get("content").strip()
        if "manga-news.com" in u and "/logo" not in u.lower():
            return u
    for sel in ("img[itemprop='image']", "#picture img", ".entry-picture img", ".bigpic img"):
        el = soup.select_one(sel)
        if el:
            u = (el.get("src") or el.get("data-src") or "").strip()
            if u:
                return u if u.startswith("http") else "https://www.manga-news.com/" + u.lstrip("/")
    return ""


def _mn_collect_editions_from_series_soup(soup, series_title="", preferred_slug=""):
    by_slug = {}
    for a in soup.select("a[href*='/index.php/manga/']"):
        href = (a.get("href") or "").strip()
        low_h = href.lower()
        if any(skip in low_h for skip in ("/critique/", "/visuels/", "/fans/", "/manga-vo/")):
            continue
        m = re.search(r"/index\.php/manga/([^/?#]+)/vol-(\d+)\b", href, re.IGNORECASE)
        if not m:
            continue
        orig_slug, vnum = m.group(1), int(m.group(2))
        key = orig_slug.lower()
        full_h = href if href.startswith("http") else "https://www.manga-news.com/" + href.lstrip("/")
        entry = by_slug.setdefault(key, {"slug": orig_slug, "vols": {}})
        entry["vols"][vnum] = full_h

    title_tokens = [t for t in re.split(r"[^a-z0-9]+", strip_accents(series_title).lower()) if len(t) >= 3]
    pref_low = (preferred_slug or "").lower()
    filtered = {}
    for key, entry in by_slug.items():
        vols = entry["vols"]
        slug_norm = strip_accents(entry["slug"]).lower()
        shares_tok = any(tok in slug_norm for tok in title_tokens) if title_tokens else False
        if key == pref_low or len(vols) >= 2 or (1 in vols and shares_tok):
            filtered[key] = entry
    return filtered


def mn_parse_book_editions(fetcher, url, num_int, author_map=None):
    author_map = author_map or {}
    preferred_slug = ""
    parent_url = url
    m_ed = re.search(r"/index\.php/manga/([^/?#]+)(?:/vol-\d+)?/?$", str(url or ""), re.IGNORECASE)
    if m_ed:
        preferred_slug = m_ed.group(1)
        st_v, html_v = fetcher.get(url)
        if st_v == 200 and html_v:
            sp_v = BeautifulSoup(html_v, "lxml")
            found_parent = _mn_find_parent_series_url(sp_v, preferred_slug)
            if found_parent:
                parent_url = found_parent

    editions_map = {}
    parent_title = ""
    if parent_url and "/index.php/serie/" in parent_url.lower():
        st_p, html_p = fetcher.get(parent_url)
        if st_p == 200 and html_p:
            sp_p = BeautifulSoup(html_p, "lxml")
            h1_p = sp_p.select_one("h1")
            parent_title = nfc_clean(h1_p.get_text(" ", strip=True)) if h1_p else ""
            editions_map = _mn_collect_editions_from_series_soup(sp_p, parent_title, preferred_slug)

    if preferred_slug and preferred_slug.lower() not in editions_map:
        editions_map[preferred_slug.lower()] = {
            "slug": preferred_slug,
            "vols": {num_int: f"https://www.manga-news.com/index.php/manga/{preferred_slug}/vol-{num_int}"},
        }

    editions = []
    for key, entry in sorted(editions_map.items(), key=lambda kv: (0 if kv[0] == preferred_slug.lower() else 1, -len(kv[1]["vols"]), kv[0])):
        ed_slug = entry["slug"]
        vols = entry["vols"]
        vurl = vols.get(num_int)
        if not vurl and key == preferred_slug.lower():
            vurl = f"https://www.manga-news.com/index.php/manga/{ed_slug}/vol-{num_int}"
        if not vurl:
            continue

        st_v, html_v = fetcher.get(vurl)
        if st_v != 200 or not html_v:
            continue
        sp_v = BeautifulSoup(html_v, "lxml")
        v_infos = parse_mn_entry_infos(sp_v)

        h1_v = sp_v.select_one("h1")
        raw_h1 = nfc_clean(h1_v.get_text(" ", strip=True)) if h1_v else ed_slug.replace("-", " ")
        ed_label = re.sub(r"\s+Vol\.?\s*\d+.*$", "", raw_h1, flags=re.IGNORECASE).strip() or ed_slug.replace("-", " ")
        nb_tomes = len(vols)
        code = f"{ed_label} ({nb_tomes} t.)" if nb_tomes >= 2 else ed_label

        publisher = re.sub(r"\s*\(.*?\)\s*$", "", v_infos.get("editeur vf") or v_infos.get("editeur") or "").strip()
        raw_date = (v_infos.get("date de publication") or v_infos.get("parution") or "").strip()
        release_date = parse_french_date(raw_date)
        raw_ean = (v_infos.get("code ean") or v_infos.get("ean") or v_infos.get("isbn") or "").strip()
        isbn13 = _mn_extract_first_isbn(raw_ean)

        v_syn_el = sp_v.select_one("#summary, [itemprop='description'], .bigsize")
        summary = clean_summary(v_syn_el.get_text("\n", strip=True)) if v_syn_el else ""

        authors = []
        seen_a = set()
        for mn_k, komga_role in [("scenario", "writer"), ("dessin", "penciller"), ("traducteur", "translator")]:
            val = v_infos.get(mn_k, "")
            if not val:
                continue
            for part in re.split(r"[,/&]", val):
                nn = normalize_web_author_name(part, author_map)
                if nn and (nn.lower(), komga_role) not in seen_a:
                    seen_a.add((nn.lower(), komga_role))
                    authors.append({"name": nn, "role": komga_role})

        cover_url = _mn_extract_cover_url(sp_v)
        info_parts = []
        if nb_tomes >= 2:
            info_parts.append(f"{nb_tomes} tomes sur Manga-News")
        if v_infos.get("illustration"):
            info_parts.append(v_infos["illustration"])
        if v_infos.get("collection"):
            info_parts.append(v_infos["collection"])
        if "," in raw_ean:
            info_parts.append(f"EANs : {raw_ean}")

        ov_vol1 = vols.get(1) or f"https://www.manga-news.com/index.php/manga/{ed_slug}/vol-1"
        editions.append({
            "code": code,
            "publisher": publisher,
            "dl": raw_date,
            "releaseDate": release_date,
            "isbn_raw": isbn13,
            "isbn": isbn13,
            "summary": summary,
            "authors": authors,
            "cover_url": cover_url,
            "info_edition": " · ".join(info_parts),
            "source": "mn",
            "vol_url": vurl,
            "edition_override_url": ov_vol1,
            "edition_slug": ed_slug,
            "flags": {
                "isbn": bool(isbn13),
                "date": bool(release_date),
                "syn": bool(summary),
                "aut": bool(authors),
                "pub": bool(publisher),
            },
        })
    return editions, (parent_url or url)


def mn_list_series_editions(fetcher, url, enrich=False):
    raw = str(url or "").strip()
    m_s = re.search(r"/index\.php/serie/(?:editions/)?([^/?#]+)", raw, re.I)
    series_slug = m_s.group(1) if m_s else ""
    if not series_slug:
        m_m = re.search(r"/index\.php/manga/([^/?#]+)", raw, re.I)
        if m_m:
            st, html = fetcher.get(raw)
            if st == 200 and html:
                pu = _mn_find_parent_series_url(BeautifulSoup(html, "html.parser"), m_m.group(1))
                mp = re.search(r"/index\.php/serie/(?:editions/)?([^/?#]+)", str(pu or ""), re.I)
                if mp:
                    series_slug = mp.group(1)
    if not series_slug:
        return []
    ed_page = f"https://www.manga-news.com/index.php/serie/editions/{series_slug}"
    st, html = fetcher.get(ed_page)
    if st != 200 or not html:
        return []
    sp = BeautifulSoup(html, "html.parser")
    wrappers = sp.select("div.boxed.entries > div.boxedTitleWrapper") or sp.select("div.boxedTitleWrapper")
    sections = []
    for w in wrappers:
        lbl = " ".join(w.get_text(" ", strip=True).split())
        if not any(k in lbl.lower() for k in ("volume", "edition", "édition")):
            continue
        slugs, vols = [], {}
        for sib in w.find_next_siblings():
            if "boxedTitleWrapper" in (sib.get("class") or []):
                break
            for a in sib.select("a[href*='/manga/']"):
                href = (a.get("href") or "").strip()
                low = href.lower()
                if any(x in low for x in ("/critique/", "/visuels/", "/fans/", "/manga-vo/")):
                    continue
                full = href if href.startswith("http") else "https://www.manga-news.com/" + href.lstrip("/")
                mv = re.search(r"/manga/([^/?#]+)/vol-(\d+)\b", href, re.I)
                if mv:
                    sl, vn = mv.group(1), int(mv.group(2))
                    if sl not in slugs:
                        slugs.append(sl)
                    vols.setdefault(vn, full)
        if not vols:
            continue
        vnums = sorted(vols)
        sec = {
            "idx": len(sections), "label": lbl, "series_slug": series_slug,
            "slugs": slugs, "vols": vols, "count": len(vols),
            "range": f"{vnums[0]}..{vnums[-1]}" if len(vnums) > 1 else str(vnums[0]),
            "first_url": vols[vnums[0]], "ed_page": ed_page,
        }
        if enrich:
            st1, h1 = fetcher.get(sec["first_url"])
            if st1 == 200 and h1:
                sp1 = BeautifulSoup(h1, "html.parser")
                inf = parse_mn_entry_infos(sp1)
                pub = inf.get("editeur vf") or inf.get("editeur") or ""
                sec["publisher"] = re.sub(r"\s*\(.*?\)\s*$", "", pub).strip()
                dt = parse_french_date(inf.get("date de publication") or inf.get("parution") or "")
                sec["year"] = dt[:4] if dt else ""
                ht = sp1.select_one("h1")
                t = nfc_clean(ht.get_text(" ", strip=True)) if ht else ""
                sec["title"] = re.sub(r"\s+Vol\.?\s*\d+.*$", "", t, flags=re.I).strip()
                cov = _mn_extract_cover_url(sp1) or ""
                if cov.startswith("/"):
                    cov = "https://www.manga-news.com" + cov
                sec["cover_url"] = cov
        sections.append(sec)
    return sections


def mn_parse_series_and_volumes(fetcher, series_url, author_map, wanted_nums, is_oneshot=False):
    forced_ed_slug, ed_publisher, ed_title = "", "", ""
    effective_series_url = re.sub(
        r"/index\.php/serie/editions/([^/?#]+)/?$",
        r"/index.php/serie/\1", str(series_url or ""), flags=re.I,
    )
    m_ed = re.search(r"/index\.php/manga/([^/?#]+)(?:/vol-\d+)?/?$", effective_series_url, re.I)
    if m_ed:
        forced_ed_slug = m_ed.group(1)
        st_ed, html_ed = fetcher.get(series_url)
        if st_ed == 200 and html_ed:
            sp_ed = BeautifulSoup(html_ed, "html.parser")
            ed_infos = parse_mn_entry_infos(sp_ed)
            ed_pub = ed_infos.get("editeur vf") or ed_infos.get("editeur") or ""
            ed_publisher = re.sub(r"\s*\(.*?\)\s*$", "", ed_pub).strip()
            h1_ed = sp_ed.select_one("h1")
            if h1_ed:
                t_ed = nfc_clean(h1_ed.get_text(" ", strip=True))
                ed_title = re.sub(r"\s+Vol\.?\s*\d+.*$", "", t_ed, flags=re.I).strip()
            parent_u = _mn_find_parent_series_url(sp_ed, forced_ed_slug)
            if parent_u:
                effective_series_url = parent_u

    status, html = fetcher.get(effective_series_url)
    if status != 200 or not html:
        if effective_series_url != series_url:
            status, html = fetcher.get(series_url)
        if status != 200 or not html:
            return None
    soup = BeautifulSoup(html, "html.parser")
    h1 = soup.select_one("h1")
    web_title = ed_title or (reorder_trailing_paren(h1.get_text(" ", strip=True)) if h1 else "")
    infos = parse_mn_entry_infos(soup)
    pub = infos.get("editeur vf") or infos.get("editeur") or ""
    publisher = ed_publisher or re.sub(r"\s*\(.*?\)\s*$", "", pub).strip()

    genres = []
    for k in ("genre", "genres", "type"):
        if infos.get(k):
            for part in re.split(r"[,/|]", infos[k]):
                gp = nfc_clean(part).lower()
                if gp and gp not in ("manga", "bd"):
                    genres.append(gp)

    status_text = " ".join(infos.get(k, "") for k in ("vf", "statut", "statut vf", "vo", "statut vo"))
    if not status_text:
        blk = soup.select_one("#informations, .entryInfos")
        if blk:
            status_text = blk.get_text(" ", strip=True)
    web_status = map_status(status_text)

    syn_el = soup.select_one("#summary, [itemprop='description'], .bigsize")
    web_summary = clean_summary(syn_el.get_text("\n", strip=True)) if syn_el else ""

    series_authors, seen_sa = [], set()
    for mn_k, komga_role in [("scenario", "writer"), ("dessin", "penciller"), ("traducteur", "translator")]:
        val = infos.get(mn_k, "")
        if not val:
            continue
        for part in re.split(r"[,/&]", val):
            nn = normalize_web_author_name(part, author_map)
            if nn and (nn.lower(), komga_role) not in seen_sa:
                seen_sa.add((nn.lower(), komga_role))
                series_authors.append({"name": nn, "role": komga_role})

    series_slug = effective_series_url.rstrip("/").split("/")[-1]
    sections = mn_list_series_editions(fetcher, effective_series_url, enrich=False)
    selected_sec = None
    if sections:
        if forced_ed_slug:
            selected_sec = next((s for s in sections if forced_ed_slug in s["slugs"]), None)
            if not selected_sec:
                fl = forced_ed_slug.lower()
                selected_sec = next((s for s in sections if any(sl.lower() == fl for sl in s["slugs"])), None)
        else:
            selected_sec = next((s for s in sections if series_slug in s["slugs"]), None)
            if not selected_sec:
                sl0 = series_slug.lower()
                selected_sec = next((s for s in sections if any(sl.lower() == sl0 for sl in s["slugs"])), None)
            if not selected_sec:
                selected_sec = sections[0]

    vol_urls, oneshot_vol_url = {}, None
    if selected_sec:
        vol_urls = dict(selected_sec["vols"])
        slug = forced_ed_slug or selected_sec["slugs"][0]
    else:
        slug = forced_ed_slug or series_slug
        for a in soup.select("a[href*='/manga/']"):
            href = a.get("href", "").strip()
            low_h = href.lower()
            if any(skip in low_h for skip in ("/critique/", "/visuels/", "/fans/", "/manga-vo/")):
                continue
            full_h = href if href.startswith("http") else "https://www.manga-news.com/" + href.lstrip("/")
            if f"/manga/{slug.lower()}/" in low_h:
                m = re.search(r"/vol-(\d+)\b", href, re.I)
                if m:
                    vol_urls[int(m.group(1))] = full_h
            elif low_h.rstrip("/").endswith(f"/index.php/manga/{slug.lower()}"):
                oneshot_vol_url = full_h

    albums_by_num = {}
    for vnum in sorted(wanted_nums):
        candidate_urls = []
        if vnum in vol_urls:
            candidate_urls.append(vol_urls[vnum])
        else:
            if vnum == 1 and (is_oneshot or oneshot_vol_url):
                candidate_urls.append(oneshot_vol_url or f"https://www.manga-news.com/index.php/manga/{slug}")
            candidate_urls.append(f"https://www.manga-news.com/index.php/manga/{slug}/vol-{vnum}")
            if vnum == 1:
                fb = f"https://www.manga-news.com/index.php/manga/{slug}"
                if fb not in candidate_urls:
                    candidate_urls.append(fb)

        vurl, st_v, html_v = None, 0, ""
        for cu in candidate_urls:
            st_v, html_v = fetcher.get(cu)
            if st_v == 200 and html_v:
                vurl = cu
                break
        if st_v != 200 or not html_v:
            continue
        sp_v = BeautifulSoup(html_v, "lxml")
        v_infos = parse_mn_entry_infos(sp_v)

        v_authors = []
        seen_va = set()
        for mn_k, komga_role in [("scenario", "writer"), ("dessin", "penciller"), ("traducteur", "translator")]:
            val = v_infos.get(mn_k, "")
            if not val:
                continue
            for part in re.split(r"[,/&]", val):
                nn = normalize_web_author_name(part, author_map)
                if nn and (nn.lower(), komga_role) not in seen_va:
                    seen_va.add((nn.lower(), komga_role))
                    v_authors.append({"name": nn, "role": komga_role})
        if not v_authors:
            v_authors = list(series_authors)

        v_date = parse_french_date(v_infos.get("date de publication") or v_infos.get("parution") or "")
        v_isbn = _mn_extract_first_isbn(v_infos.get("code ean") or v_infos.get("ean") or v_infos.get("isbn") or "")

        v_syn_el = sp_v.select_one("#summary, [itemprop='description'], .bigsize")
        v_summary = clean_summary(v_syn_el.get_text("\n", strip=True)) if v_syn_el else ""
        if not v_summary and is_oneshot and web_summary:
            v_summary = web_summary

        albums_by_num[vnum] = {
            "number": vnum,
            "title": "",
            "authors": v_authors,
            "releaseDate": v_date,
            "isbn": v_isbn,
            "summary": v_summary,
            "publisher": publisher,
            "url": vurl,
        }

    return {
        "source": "manga-news",
        "url": series_url,
        "title": web_title,
        "status": web_status,
        "publisher": publisher,
        "genres": sorted(set(genres)),
        "summary": web_summary,
        "albums": albums_by_num,
    }


# -------------------- API Komga & règles de fusion --------------------

def load_config():
    with CONFIG_FILE.open("r", encoding="utf-8") as f:
        cfg = json.load(f)
    return cfg["url"].rstrip("/"), cfg["api_key"].strip()


def load_author_mapping():
    mapping = {"__lower__": {}, "__canon__": {}}
    path = TABLES_DIR / "auteurs_mapping.csv"
    if not path.exists():
        return mapping
    with path.open("r", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f, delimiter=";"):
            src = nfc_clean(r.get("nom_actuel") or "")
            action = (r.get("action") or "CONSERVER").strip().upper()
            dst = nfc_clean(r.get("nom_cible") or "")
            if not src:
                continue
            val = None if action == "SUPPRIMER" else (dst or src)
            mapping[src] = val
            mapping["__lower__"][src.lower()] = val
            ck_src = author_canonical_key(src)
            if ck_src and ck_src not in mapping["__canon__"]:
                mapping["__canon__"][ck_src] = val
            if val:
                ck_val = author_canonical_key(val)
                if ck_val and ck_val not in mapping["__canon__"]:
                    mapping["__canon__"][ck_val] = val
    return mapping


def load_genre_mapping():
    mapping = {}
    path = TABLES_DIR / "genres_mapping.csv"
    if not path.exists():
        return mapping
    with path.open("r", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f, delimiter=";"):
            src = nfc_clean(r.get("valeur_actuelle") or "").lower()
            action = (r.get("action") or "CONSERVER").strip().upper()
            dst = nfc_clean(r.get("valeur_cible") or "").lower()
            if not src:
                continue
            if action == "SUPPRIMER":
                mapping[src] = []
            elif action == "REMPLACER" and dst:
                mapping[src] = [x.strip() for x in dst.split("|") if x.strip()]
            else:
                mapping[src] = [src]
    return mapping


def load_overrides():
    overrides = {}
    if not OVERRIDE_CSV.exists():
        return overrides
    with OVERRIDE_CSV.open("r", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f, delimiter=";"):
            sid = (r.get("series_id") or "").strip()
            src = (r.get("source") or "").strip().lower()
            url = (r.get("url") or "").strip()
            if sid and src and url:
                overrides[sid] = (src, url)
    return overrides


def api_call(base_url, api_key, path, method="GET", payload=None):
    url = f"{base_url}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"X-API-Key": api_key, "Accept": "application/json", "User-Agent": "KomgaWebEnrich/2.0"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = resp.read().decode("utf-8").strip()
        return json.loads(body) if body else None


def fetch_paginated(base_url, api_key, post_path, get_path, label):
    items, use_post, page, size = [], True, 0, 500
    while True:
        try:
            if use_post:
                data = api_call(base_url, api_key, f"{post_path}?page={page}&size={size}", method="POST", payload={})
            else:
                data = api_call(base_url, api_key, f"{get_path}?page={page}&size={size}", method="GET")
        except urllib.error.HTTPError as e:
            if use_post and e.code in (404, 405):
                use_post = False
                continue
            raise
        content = data.get("content", [])
        items.extend(content)
        if data.get("last", True) or not content:
            break
        page += 1
    print(f"  [{label}] {len(items)} récupérés.")
    return items


def extract_book_int_num(book):
    m = book.get("metadata", {})
    title = m.get("title") or book.get("name", "")
    if HS_OR_INT_RE.search(title):
        return None
    num_str = str(m.get("number") or "").strip()
    if re.fullmatch(r"\d+", num_str):
        return int(num_str)
    ns = m.get("numberSort")
    if isinstance(ns, (int, float)) and ns > 0 and ns == int(ns) and ns < 900:
        return int(ns)
    return None


def merge_authors(existing, web_authors):
    result, seen = [], set()
    for a in list(existing) + list(web_authors):
        n = nfc_clean(a.get("name") or "")
        r = (a.get("role") or "").strip()
        ck = author_canonical_key(n) or n.lower()
        if n and (ck, r.lower()) not in seen:
            seen.add((ck, r.lower()))
            result.append({"name": n, "role": r})
    return result


FR_DICT_PATHS = [
    Path("/usr/share/dict/french"),
    Path("/usr/share/dict/francais"),
]

AMBIGUOUS_PROPER_NOUNS = {
    # Titres & religion
    "saint", "sainte", "saints", "saintes", "dieu", "christ", "seigneur", "lord", "lady", "sir",
    # Prénoms sans ambiguïté de nom commun fréquent
    "jean", "marc", "louis", "martin", "paul", "marie", "jules", "luc", "léon", "rené", "noël",
    # Mythologie & planètes
    "hermès", "mars", "mercure", "vénus", "jupiter", "saturne", "uranus", "neptune", "pluton",
    "apollon", "athéna", "zeus", "odin", "thor", "loki", "diane", "hercule", "ulysse", "achille",
    "osiris", "isis", "anubis", "horus", "médée", "circé",
    # Géographie / peuples homonymes de mots ou verbes dans wfrench
    "malte", "perse", "chine", "corse", "vienne", "rome", "paris", "france", "europe", "asie",
    "afrique", "amérique", "grèce", "égypte", "inde", "japon", "angleterre", "espagne", "italie",
    "allemagne", "russie", "gaule", "troie", "sparte", "athènes", "carthage", "byzance", "babylone",
    "venise", "londres", "berlin", "moscou", "tokyo", "pékin", "jérusalem", "alexandrie",
    "bretagne", "normandie", "provence", "savoie", "lorraine", "alsace", "bourgogne", "auvergne",
    "gascogne", "aquitaine", "flandre", "flandres", "toscane", "sicile", "crète", "chypre", "rhodes",
    "sardaigne", "écosse", "irlande", "galles", "bohême", "bavière", "prusse", "sibérie", "tibet",
}

FR_ELISION_PREFIXES = {"l", "d", "c", "j", "m", "n", "s", "t", "qu", "jusqu", "lorsqu", "puisqu"}
FR_STOPWORDS = {
    "le", "la", "les", "un", "une", "des", "du", "de", "au", "aux", "à", "et", "ou",
    "dans", "sur", "sous", "par", "pour", "avec", "sans", "chez", "vers",
    "mon", "ma", "mes", "ton", "ta", "tes", "son", "sa", "ses", "nos", "vos", "leurs",
    "ce", "cet", "cette", "ces", "qui", "que", "où", "l", "d",
}
EN_MARKERS = {
    "the", "of", "and", "with", "from", "into", "about", "after", "before", "between",
    "under", "over", "without", "your", "my", "our", "their", "this", "that", "these",
    "those", "is", "are", "was", "were", "dark", "black", "white", "red", "blue",
    "dead", "night", "day", "world", "city", "war", "wars", "blood", "king", "queen",
    "knight", "shadow", "heart", "soul", "fire", "ice", "storm", "dream", "dreams",
    "girl", "boy", "man", "men", "woman", "women",
}
ROMAN_ORD_RE = re.compile(r"^(?:[IVXLCDM]{2,}|[IVX])(?:er|ère|ere|e|ème|eme)?$")
ACRONYM_DOT_RE = re.compile(r"^(?:[A-Z]\.){1,}[A-Z]?$")


def load_fr_dictionary():
    words = {"a", "à", "y"}
    propers = set()
    for p in FR_DICT_PATHS:
        if p.exists():
            with p.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    w = nfc_clean(line)
                    if not w or len(w) < 2:
                        continue
                    if w.islower():
                        words.add(w)
                    elif w[0].isupper() and w[1:].islower():
                        wl = w.lower()
                        propers.add(wl)
                        propers.add(wl.replace("œ", "oe").replace("æ", "ae"))
            custom_np = TABLES_DIR / "noms_propres.txt"
            if custom_np.exists():
                for line in custom_np.read_text(encoding="utf-8-sig").splitlines():
                    w = nfc_clean(line).lower()
                    if w and not w.startswith("#"):
                        AMBIGUOUS_PROPER_NOUNS.add(w)
            words -= propers
            words -= AMBIGUOUS_PROPER_NOUNS
            print(f"  [Dico FR] {len(words)} mots communs ({len(propers) + len(AMBIGUOUS_PROPER_NOUNS)} noms propres protégés) depuis {p}")
            return words
    print("  [!] Dictionnaire /usr/share/dict/french introuvable (installe 'wfrench'). Mode casse minimal.")
    return set()


def is_fr_common_word(word, fr_dict):
    low = word.lower()
    if not fr_dict or low in AMBIGUOUS_PROPER_NOUNS:
        return False
    if low in fr_dict:
        return True
    low_lig = low.replace("œ", "oe").replace("æ", "ae")
    return low_lig != low and low_lig in fr_dict


def is_title_likely_french(title, fr_dict):
    if not fr_dict:
        return False
    tokens = re.findall(r"[^\W\d_]+", title)
    if not tokens:
        return False
    lows = [t.lower() for t in tokens]
    has_fr_stop = any(w in FR_STOPWORDS for w in lows)
    has_en_mark = any(w in EN_MARKERS for w in lows)
    if has_en_mark and not has_fr_stop:
        return False
    checkable = [t for t in tokens if len(t) >= 2 and not ROMAN_ORD_RE.match(t)]
    if not checkable:
        return has_fr_stop
    hits = sum(1 for t in checkable if (t.lower() in fr_dict or t.lower().replace("œ", "oe").replace("æ", "ae") in fr_dict))
    return has_fr_stop or (hits / len(checkable) > 0.5)


def lowercase_fr_word(word, fr_dict):
    """Passe en minuscule un mot Title-case français s'il est dans le dictionnaire commun."""
    if not word or ROMAN_ORD_RE.match(word) or ACRONYM_DOT_RE.match(word) or word.isupper():
        return word
    if word[0].isupper() and word[1:].islower() and is_fr_common_word(word, fr_dict):
        return word.lower()
    return word


def french_sentence_case(title, fr_dict):
    t = nfc_clean(title)
    if not t or not is_title_likely_french(t, fr_dict):
        return t

    parts = re.split(r"(\s+)", t)
    out = []
    sentence_start = True
    preserve_first_cap = False
    prev_was_proper = False

    for part in parts:
        if not part or part.isspace():
            out.append(part)
            continue

        # Séparateur de sous-titre autonome (' - ', ' : ', ' / ')
        if part in ("-", "–", "—", ":", "/"):
            out.append(part)
            preserve_first_cap = True
            prev_was_proper = False
            continue

        m = re.match(r"^([^\w]*)(.*?)([^\w]*)$", part)
        lead, core, trail = m.group(1), m.group(2), m.group(3)
        if not core:
            out.append(part)
            if any(c in part for c in ".!?"):
                sentence_start = True
            prev_was_proper = False
            continue

        new_core = core
        cur_is_proper = False

        # 1. Élisions françaises : L'Œuf, d'Hadrien, d'Hermès, qu'Un...
        m_el = re.match(r"^([A-Za-zÀ-ÖØ-öø-ÿ]+)(['’])(.+)$", core)
        if m_el and m_el.group(1).lower() in FR_ELISION_PREFIXES:
            pref, apo, rest = m_el.group(1), m_el.group(2), m_el.group(3)
            keep_p = sentence_start or (preserve_first_cap and pref[0].isupper())
            pref = (pref[0].upper() + pref[1:].lower()) if keep_p else pref.lower()
            rest_new = lowercase_fr_word(rest, fr_dict)
            new_core = f"{pref}{apo}{rest_new}"
            cur_is_proper = (rest_new == rest and rest[0].isupper() and not ROMAN_ORD_RE.match(rest) and not is_fr_common_word(rest, fr_dict))
        # 2. Mots composés avec tiret (Standard-Island vs Croix-blanche)
        elif "-" in core and len(core) > 2:
            if is_fr_common_word(core, fr_dict):
                keep_c = sentence_start or (preserve_first_cap and core[0].isupper())
                new_core = (core[0].upper() + core[1:].lower()) if keep_c else core.lower()
            else:
                subs = core.split("-")
                all_common = all(
                    (s.lower() in FR_STOPWORDS or is_fr_common_word(s, fr_dict))
                    for s in subs if s
                )
                if all_common:
                    rebuilt = []
                    for i, s in enumerate(subs):
                        if i == 0 and (sentence_start or (preserve_first_cap and s and s[0].isupper())):
                            rebuilt.append(s[0].upper() + s[1:].lower() if (s and s[1:].islower()) else s)
                        else:
                            rebuilt.append(lowercase_fr_word(s, fr_dict))
                    new_core = "-".join(rebuilt)
        # 3. Mot simple
        else:
            if sentence_start:
                if core[0].islower():
                    new_core = core[0].upper() + core[1:]
                cur_is_proper = (core[0].isupper() and core.lower() not in FR_STOPWORDS and not ROMAN_ORD_RE.match(core) and not is_fr_common_word(core, fr_dict))
            elif preserve_first_cap and core[0].isupper():
                new_core = core
                cur_is_proper = (core.lower() not in FR_STOPWORDS and not ROMAN_ORD_RE.match(core) and not is_fr_common_word(core, fr_dict))
            elif prev_was_proper and core[0].isupper():
                # 2e partie d'un nom propre composé (ex: Ying Long)
                new_core = core
                cur_is_proper = True
            else:
                new_core = lowercase_fr_word(core, fr_dict)
                cur_is_proper = (new_core == core and core[0].isupper() and not ROMAN_ORD_RE.match(core) and not ACRONYM_DOT_RE.match(core) and core.lower() not in FR_STOPWORDS and not is_fr_common_word(core, fr_dict))

        out.append(f"{lead}{new_core}{trail}")
        sentence_start = bool(trail and any(c in trail for c in "!?")) or (trail.endswith(".") and not ACRONYM_DOT_RE.match(core + trail))
        preserve_first_cap = bool(trail and ":" in trail)
        prev_was_proper = cur_is_proper and not trail

    return "".join(out)


def merge_web_accents(old_n, web_n):
    """Prend les accents/orthographe de Bedetheque sans jamais ajouter une majuscule absente de Komga."""
    old_words = re.findall(r"[^\W_]+", old_n)
    web_parts = re.split(r"([^\W_]+)", web_n)
    web_word_idxs = [i for i, p in enumerate(web_parts) if p and re.fullmatch(r"[^\W_]+", p)]
    if len(old_words) != len(web_word_idxs):
        return web_n
    for ow, wi in zip(old_words, web_word_idxs):
        ww = web_parts[wi]
        if ow.islower() and not ww.islower():
            web_parts[wi] = ww.lower()
    merged = "".join(web_parts)
    if merged and old_n[0].isupper() and merged[0].islower():
        merged = merged[0].upper() + merged[1:]
    return merged


def compute_target_title_vf(old_title, web_title, is_manga, fr_dict, series_title=""):
    if is_manga:
        old_n = nfc_clean(old_title)
        web_n = nfc_clean(web_title) if web_title else ""
        if not old_n or not web_n or HS_OR_INT_RE.search(old_n):
            return None
        if not re.fullmatch(r"(?:Tome|Volume|Vol\.?|T\.?)\s*0*\d+", old_n, re.IGNORECASE):
            return None
        if re.fullmatch(r"\d+", web_n) or re.search(r"(?:^|[\s\-–:])(?:Tome|Volume|Vol\.?)\s*0*\d+\s*$", web_n, re.IGNORECASE):
            return None
        if series_title and norm_title_key(web_n) == norm_title_key(series_title):
            return None
        return web_n if web_n != old_n else None
    old_n = nfc_clean(old_title)
    if not old_n or HS_OR_INT_RE.search(old_n):
        return None
    web_n = nfc_clean(web_title) if web_title else ""

    base = old_n
    if web_n:
        if re.fullmatch(r"Tome\s+0*\d+", old_n, re.IGNORECASE) and not re.fullmatch(r"(?:Tome|Volume|Vol\.?)\s*0*\d+", web_n, re.IGNORECASE):
            base = web_n
        elif norm_title_key(old_n) == norm_title_key(web_n):
            base = merge_web_accents(old_n, web_n)

    cleaned = french_sentence_case(base, fr_dict)
    if cleaned and cleaned != old_n:
        return cleaned
    return None


NOISE_GENRES = {"non défini", "non defini", "indéterminé", "indetermine", "inclassable", "autre", "autres", "-"}


def map_genres_list(genres, genre_map):
    out = set()
    for g in genres:
        k = nfc_clean(g).lower()
        if not k or k in NOISE_GENRES:
            continue
        if k in genre_map:
            out.update(genre_map[k])
        else:
            out.add(k)
    return out


# -------------------- Main --------------------

def main():
    parser = argparse.ArgumentParser(description="Brique 3 v2.6 : Enrichissement Web Komga (Bedetheque + Manga-News)")
    parser.add_argument("--apply", action="store_true", help="Applique réellement les modifications dans Komga")
    parser.add_argument("--series", type=str, default="", help="Filtre sur le nom de série (contient)")
    parser.add_argument("--library", type=str, default="", help="Filtre sur le nom exact de la bibliothèque")
    parser.add_argument("--limit", type=int, default=0, help="Nombre max de séries à traiter")
    parser.add_argument("--source", choices=["auto", "bdt", "mn"], default="auto", help="Force une source web")
    parser.add_argument("--delay", type=float, default=1.5, help="Pause (secondes) entre deux requêtes réseau")
    parser.add_argument("--min-score", type=float, default=0.86, help="Score mini de matching de titre (0..1)")
    parser.add_argument("--fetch-bdt-albums", dest="fetch_bdt_albums", action="store_true", default=True, help="Va lire les fiches albums Bedetheque pour les tomes sans synopsis (actif par défaut)")
    parser.add_argument("--no-bdt-albums", dest="fetch_bdt_albums", action="store_false", help="Désactive la lecture des fiches albums Bedetheque individuelles")
    parser.add_argument("--refresh-cache", action="store_true", help="Ignore le cache SQLite existant")
    parser.add_argument("--max-cf-blocks", type=int, default=3, help="Arrêt propre après N blocages Cloudflare")
    args = parser.parse_args()

    mode = "APPLICATION RÉELLE (--apply)" if args.apply else "SIMULATION (--dry-run)"
    print(f"=== Brique 3 v2.6 : Enrichissement Web [{mode} | source={args.source} | bdt-albums={'OUI' if args.fetch_bdt_albums else 'NON'}] ===")

    base_url, api_key = load_config()
    author_map = load_author_mapping()
    fr_dict = load_fr_dictionary()
    genre_map = load_genre_mapping()
    overrides = load_overrides()

    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    fetcher = CachedFetcher(CACHE_DB, delay=args.delay, refresh=args.refresh_cache)

    stats = Counter()
    unmatched_rows = []
    plan_records = []
    backup_snapshot = {"created_at": datetime.now().isoformat(), "series": [], "books": []}
    done_s, done_b, err_api = 0, 0, 0
    selected = []
    processed = 0
    interrupted = False

    try:
        libs = api_call(base_url, api_key, "/api/v1/libraries")
        lib_by_id = {l["id"]: l["name"] for l in libs}
        all_series = fetch_paginated(base_url, api_key, "/api/v1/series/list", "/api/v1/series", "Séries")
        all_books = fetch_paginated(base_url, api_key, "/api/v1/books/list", "/api/v1/books", "Tomes")

        books_by_series = defaultdict(list)
        for b in all_books:
            books_by_series[b["seriesId"]].append(b)

        for s in all_series:
            lib_name = lib_by_id.get(s.get("libraryId"), "")
            if lib_name.strip().lower() in IGNORED_LIBRARIES:
                continue
            if args.library and lib_name.strip().lower() != args.library.strip().lower():
                continue
            stitle = s.get("metadata", {}).get("title") or s.get("name", "")
            if args.series and args.series.lower() not in stitle.lower():
                continue
            selected.append(s)

        selected.sort(key=lambda x: (lib_by_id.get(x["libraryId"], ""), (x.get("metadata", {}).get("title") or "").lower()))
        if args.limit > 0:
            selected = selected[:args.limit]

        print(f"Séries à traiter : {len(selected)}\n")

        for idx, s in enumerate(selected, start=1):
            if fetcher.cf_blocks >= args.max_cf_blocks:
                print(f"\n[!] Arrêt préventif : {fetcher.cf_blocks} blocages Cloudflare atteints. Réessaie plus tard (cache sauvegardé).")
                break

            sid = s["id"]
            lib_name = lib_by_id.get(s.get("libraryId"), "")
            is_manga = (lib_name.strip().lower() == "mangas")
            is_oneshot = bool(s.get("oneshot"))
            s_meta = s.get("metadata", {})
            s_title = nfc_clean(s_meta.get("title") or s.get("name", ""))
            s_books = sorted(books_by_series.get(sid, []), key=lambda x: x.get("metadata", {}).get("numberSort", 0))
            processed = idx

            if not args.series and len(selected) > 10:
                print(
                    f"  [{idx}/{len(selected)}] {s_title[:42]:<42} | match:{stats['series_matchees']} miss:{stats['series_non_trouvees']} | cache:{fetcher.cache_hits} net:{fetcher.net_calls}   ",
                    end="\r",
                    flush=True,
                )

            wanted_nums = set()
            nums_needing_summary = set()
            for b in s_books:
                n = extract_book_int_num(b)
                if n is not None:
                    wanted_nums.add(n)
                    if not (b.get("metadata", {}).get("summary") or "").strip():
                        nums_needing_summary.add(n)
            if len(s_books) == 1 and not (s_books[0].get("metadata", {}).get("summary") or "").strip():
                nums_needing_summary.add(1)

            web_data = None
            match_score = 0.0
            best_cand_info = ""

            if sid in overrides:
                ov_src, ov_url = overrides[sid]
                match_score = 1.0
                if ov_src == "bdt":
                    web_data = bdt_parse_series_page(fetcher, ov_url, author_map, args.fetch_bdt_albums, nums_needing_summary, is_oneshot=is_oneshot)
                elif ov_src == "mn":
                    web_data = mn_parse_series_and_volumes(fetcher, ov_url, author_map, wanted_nums, is_oneshot=is_oneshot)
            else:
                order = (
                    ["mn", "bdt"] if (args.source == "auto" and is_manga) else
                    ["bdt"] if (args.source == "auto" and not is_manga) else
                    [args.source]
                )
                for src in order:
                    if src == "bdt":
                        cands = bdt_search_series(fetcher, s_title)
                        if cands:
                            best_cand_info = f"bdt:{cands[0]['label']} ({cands[0]['score']:.2f}) {cands[0]['url']}"
                            if cands[0]["score"] >= args.min_score:
                                s_pub_hint = nfc_clean(s_meta.get("publisher") or "")
                                web_data, match_score = bdt_pick_best_series(
                                    fetcher, cands, args.min_score, s_pub_hint, s_books,
                                    author_map, args.fetch_bdt_albums, nums_needing_summary, is_oneshot
                                )
                                if web_data:
                                    break
                    elif src == "mn":
                        cands = mn_search_series(fetcher, s_title)
                        if cands:
                            best_cand_info = f"mn:{cands[0]['label']} ({cands[0]['score']:.2f}) {cands[0]['url']}"
                            if cands[0]["score"] >= args.min_score:
                                match_score = cands[0]["score"]
                                web_data = mn_parse_series_and_volumes(fetcher, cands[0]["url"], author_map, wanted_nums, is_oneshot=is_oneshot)
                                if web_data:
                                    break

            if not web_data:
                stats["series_non_trouvees"] += 1
                unmatched_rows.append({
                    "bibliotheque": lib_name,
                    "series_id": sid,
                    "titre_komga": s_title,
                    "meilleur_candidat": best_cand_info,
                })
                if args.series or len(selected) <= 15:
                    print(f"[{idx}/{len(selected)}] [{lib_name}] {s_title} -> NON TROUVÉ ({best_cand_info or 'aucun candidat'})")
                continue

            stats["series_matchees"] += 1

            s_patch, s_diffs = {}, []
            old_status = s_meta.get("status") or "ONGOING"
            old_summary = (s_meta.get("summary") or "").strip()
            old_pub = nfc_clean(s_meta.get("publisher") or "")
            old_genres = sorted({nfc_clean(g).lower() for g in (s_meta.get("genres") or []) if g.strip()})
            old_tags = {nfc_clean(t).lower() for t in (s_meta.get("tags") or []) if t.strip()}

            if web_data["status"] and web_data["status"] != old_status:
                if not ("série incomplète" in old_tags and old_status == "ENDED"):
                    s_patch["status"] = web_data["status"]
                    s_patch["statusLock"] = True
                    s_diffs.append(f"statut: {old_status} -> {web_data['status']}")
                    stats["s_statut"] += 1

            if not old_summary and web_data["summary"]:
                s_patch["summary"] = web_data["summary"]
                s_patch["summaryLock"] = True
                s_diffs.append(f"synopsis ajouté ({len(web_data['summary'])} car.)")
                stats["s_synopsis"] += 1

            if not old_pub and web_data["publisher"]:
                s_patch["publisher"] = web_data["publisher"]
                s_patch["publisherLock"] = True
                s_diffs.append(f"éditeur: '{web_data['publisher']}'")
                stats["s_editeur"] += 1

            if web_data["genres"]:
                added_g = map_genres_list(web_data["genres"], genre_map)
                new_genres = sorted(set(old_genres) | added_g)
                if new_genres != old_genres:
                    s_patch["genres"] = new_genres
                    s_patch["genresLock"] = True
                    s_diffs.append(f"genres: +{sorted(set(new_genres) - set(old_genres))}")
                    stats["s_genres"] += 1

            book_patches = []
            web_albums = web_data["albums"]

            albums_by_isbn = {
                re.sub(r"[^0-9Xx]", "", str(a.get("isbn") or "")).upper(): a
                for a in web_albums.values()
                if a.get("isbn")
            }
            for b in s_books:
                b_meta_tmp = b.get("metadata", {})
                b_isbn_clean = re.sub(r"[^0-9Xx]", "", str(b_meta_tmp.get("isbn") or "")).upper()
                b_title_tmp = nfc_clean(b_meta_tmp.get("title") or b.get("name", ""))
                b_num = extract_book_int_num(b)
                wa = None
                if b_isbn_clean and b_isbn_clean in albums_by_isbn:
                    wa = albums_by_isbn[b_isbn_clean]
                elif len(s_books) == 1 and len(web_albums) == 1 and not HS_OR_INT_RE.search(b_title_tmp):
                    wa = next(iter(web_albums.values()))
                elif b_num is not None and b_num in web_albums:
                    wa = web_albums[b_num]
                elif not HS_OR_INT_RE.search(b_title_tmp):
                    m_t = re.search(r"\b(?:tome|t\.?|vol\.?)\s*0*(\d+)\b", b_title_tmp, re.IGNORECASE)
                    if m_t and int(m_t.group(1)) in web_albums:
                        wa = web_albums[int(m_t.group(1))]
                if wa is None:
                    continue
                b_meta = b.get("metadata", {})
                b_old_title = nfc_clean(b_meta.get("title") or b.get("name", ""))
                b_old_summary = (b_meta.get("summary") or "").strip()
                b_old_date = (b_meta.get("releaseDate") or "").strip()
                b_old_isbn = (b_meta.get("isbn") or "").strip()
                b_old_authors = b_meta.get("authors") or []

                b_patch, b_diffs = {}, []

                new_title = compute_target_title_vf(b_old_title, wa["title"], is_manga, fr_dict)
                if new_title:
                    b_patch["title"] = new_title
                    b_patch["titleLock"] = True
                    b_diffs.append(f"titre: '{b_old_title}' -> '{new_title}'")
                    stats["b_titre"] += 1

                if wa["authors"]:
                    merged = merge_authors(b_old_authors, wa["authors"])
                    old_clean = [{"name": nfc_clean(a.get("name") or ""), "role": (a.get("role") or "").strip()} for a in b_old_authors if (a.get("name") or "").strip()]
                    if merged != old_clean:
                        b_patch["authors"] = merged
                        b_patch["authorsLock"] = True
                        b_diffs.append(f"auteurs: {len(old_clean)} -> {len(merged)} ({', '.join(a['name'] + '[' + a['role'][:3] + ']' for a in merged[:4])})")
                        stats["b_auteurs"] += 1

                if not b_old_date and wa["releaseDate"]:
                    b_patch["releaseDate"] = wa["releaseDate"]
                    b_patch["releaseDateLock"] = True
                    b_diffs.append(f"date: {wa['releaseDate']}")
                    stats["b_date"] += 1

                if not b_old_isbn and wa["isbn"]:
                    b_patch["isbn"] = wa["isbn"]
                    b_patch["isbnLock"] = True
                    b_diffs.append(f"ISBN: {wa['isbn']}")
                    stats["b_isbn"] += 1

                eff_isbn = wa["isbn"] or b_old_isbn
                chosen_summary = wa["summary"]
                syn_tag = ""
                if not b_old_summary and not chosen_summary and eff_isbn:
                    bnf_syn = bnf_fetch_summary_by_isbn(fetcher, eff_isbn)
                    if bnf_syn:
                        chosen_summary = bnf_syn
                        syn_tag = " [BnF]"
                        stats["b_syn_bnf"] += 1

                if not b_old_summary and chosen_summary:
                    b_patch["summary"] = chosen_summary
                    b_patch["summaryLock"] = True
                    b_diffs.append(f"synopsis{syn_tag}: +{len(chosen_summary)} car.")
                    stats["b_synopsis"] += 1

                if b_patch:
                    book_patches.append((b, b_patch, b_diffs))

            if s_patch or book_patches:
                stats["series_modifiees"] += 1
                stats["tomes_modifies"] += len(book_patches)

                if args.series or stats["series_modifiees"] <= 10:
                    print(f"\n[{idx}/{len(selected)}] [{lib_name}] {s_title}  <==  {web_data['source']} ({match_score:.2f}) | {web_data['url']}")
                    for d in s_diffs:
                        print(f"   SÉRIE -> {d}")
                    for b, _, b_diffs in book_patches[:10]:
                        blbl = f"#{b.get('metadata', {}).get('number', '?')} {nfc_clean(b.get('metadata', {}).get('title', ''))}"
                        print(f"   TOME [{blbl}] -> " + " | ".join(b_diffs))
                    if len(book_patches) > 10:
                        print(f"   ... (+ {len(book_patches) - 10} autres tomes enrichis)")

                rec = {
                    "bibliotheque": lib_name,
                    "series_id": sid,
                    "title": s_title,
                    "source": web_data["source"],
                    "url": web_data["url"],
                    "series_patch": s_patch,
                    "books_patches": [{"book_id": b["id"], "patch": bp} for b, bp, _ in book_patches],
                }
                plan_records.append(rec)

                # Application immédiate série par série si --apply
                if args.apply:
                    if s_patch:
                        backup_snapshot["series"].append({"id": sid, "metadata": s_meta})
                        try:
                            api_call(base_url, api_key, f"/api/v1/series/{sid}/metadata", method="PATCH", payload=s_patch)
                            done_s += 1
                        except urllib.error.HTTPError as e:
                            err_api += 1
                            body = e.read().decode("utf-8", errors="ignore")
                            print(f"\n  [!] ERREUR HTTP {e.code} SÉRIE {s_title}: {body[:250]}")
                    for b, bp, _ in book_patches:
                        backup_snapshot["books"].append({"id": b["id"], "metadata": b.get("metadata", {})})
                        try:
                            api_call(base_url, api_key, f"/api/v1/books/{b['id']}/metadata", method="PATCH", payload=bp)
                            done_b += 1
                        except urllib.error.HTTPError as e:
                            err_api += 1
                            body = e.read().decode("utf-8", errors="ignore")
                            print(f"\n  [!] ERREUR HTTP {e.code} TOME {b['id']} ({s_title}): {body[:250]}")
            elif args.series:
                print(f"[{idx}/{len(selected)}] [{lib_name}] {s_title}  <==  {web_data['source']} ({match_score:.2f}) : déjà complet (0 modif)")

    except KeyboardInterrupt:
        interrupted = True
        print("\n\n[!] Interruption clavier (Ctrl+C) : sauvegarde du snapshot et des logs en cours...")
    finally:
        fetcher.close()
        print()

        if args.apply and (backup_snapshot["series"] or backup_snapshot["books"]):
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            lib_tag = "_" + re.sub(r"[^a-z0-9]+", "_", strip_accents(args.library).lower()).strip("_") if args.library else ""
            snap_path = BACKUP_DIR / f"backup_b3{lib_tag}_{ts}.json"
            snap_path.write_text(json.dumps(backup_snapshot, ensure_ascii=False), encoding="utf-8")
            print(f"Snapshot pré-modification sauvegardé : {snap_path}")

        (LOGS_DIR / "b3_last_plan.json").write_text(json.dumps(plan_records, ensure_ascii=False, indent=2), encoding="utf-8")

        unmatched_files = [LOGS_DIR / "b3_non_trouves.csv"]
        if args.library:
            slug = re.sub(r"[^a-z0-9]+", "_", strip_accents(args.library).lower()).strip("_")
            unmatched_files.append(LOGS_DIR / f"b3_non_trouves_{slug}.csv")
        for uf in unmatched_files:
            with uf.open("w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["bibliotheque", "series_id", "titre_komga", "meilleur_candidat"], delimiter=";")
                w.writeheader()
                w.writerows(unmatched_rows)

        print("========================================================")
        print(f"RÉSUMÉ BRIQUE 3 v2.6 ({mode}{' - INTERROMPU' if interrupted else ''})")
        print("========================================================")
        print(f"  Séries parcourues      : {processed}/{len(selected)}")
        print(f"  Séries matchées web    : {stats['series_matchees']}")
        print(f"  Séries non trouvées    : {stats['series_non_trouvees']} (voir {unmatched_files[-1].name})")
        print(f"  Séries à modifier      : {stats['series_modifiees']} (statut:{stats['s_statut']} | syn:{stats['s_synopsis']} | éd:{stats['s_editeur']} | genres:{stats['s_genres']})")
        print(f"  Tomes à modifier       : {stats['tomes_modifies']} (titres:{stats['b_titre']} | aut:{stats['b_auteurs']} | dates:{stats['b_date']} | ISBN:{stats['b_isbn']} | syn:{stats['b_synopsis']} dont BnF:{stats['b_syn_bnf']})")
        if args.apply:
            print(f"  Patchs appliqués       : {done_s} séries | {done_b} tomes | {err_api} erreurs API")
        print(f"  Cache HTTP             : {fetcher.cache_hits} hits cache | {fetcher.net_calls} requêtes réseau | blocages CF: {fetcher.cf_blocks}")
        print("========================================================")



def _run_post_steps():
    import subprocess, sys
    from pathlib import Path
    argv = sys.argv[1:]
    lib = None
    for i, a in enumerate(argv):
        if a == "--library" and i + 1 < len(argv):
            lib = argv[i + 1]
        elif a.startswith("--library="):
            lib = a.split("=", 1)[1]
    if not lib:
        return
    base = Path(__file__).resolve().parent
    bdf = base / "03c_rattrapage_bdfugue.py"
    if bdf.exists():
        cmd = [sys.executable, str(bdf), "--library", lib]
        if "--apply" in argv:
            cmd.append("--apply")
        subprocess.run(cmd)

if __name__ == "__main__":
    main()
    _run_post_steps()


def _bdt_extract_album_summary(soup):
    for sel in [
        "div.bdt-ah-resume-bloc p.bdt-ah-resume",
        "p.bdt-ah-resume",
        ".bdt-edition-resume",
        "div.bdt-ah-resume-bloc",
        "[itemprop='description']",
    ]:
        el = soup.select_one(sel)
        if el:
            txt = clean_summary(el.get_text("\n", strip=True))
            if len(txt) >= 40:
                return txt
    bad_words = (
        "adblock", "overlay", "cookies", "cgu", "mentions légales",
        "home solutions", "note :", "scénario :", "dessin :",
    )
    for p in soup.find_all("p"):
        if p.get("class"):
            continue
        if p.find_parent(class_=re.compile(r"overlay|avis|review|comment|credit|footer|header|nav", re.I)):
            continue
        txt = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
        if len(txt) < 60:
            continue
        low = txt.lower()
        if any(w in low for w in bad_words):
            continue
        prev_txt = " ".join(s.get_text(" ", strip=True) for s in p.find_previous_siblings(limit=2)).lower()
        if "note" in prev_txt or "lu le " in prev_txt or "avis" in prev_txt:
            continue
        cleaned = clean_summary(txt)
        if len(cleaned) >= 40:
            return cleaned
    return ""


def bdt_parse_album_editions(fetcher, album_url, author_map=None):
    """Extrait toutes les éditions/rééditions d'une page album Bedetheque."""
    author_map = author_map or {}
    st, html = fetcher.get(album_url)
    if st != 200 or not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    page_summary = _bdt_extract_album_summary(soup)

    editions = []
    for art in soup.select("article.bdt-edition.bdt-edition--detail"):
        code = ""
        h3 = art.select_one("div.bdt-edition-head h3")
        if h3:
            sp = h3.find("span")
            code = sp.get_text(" ", strip=True) if sp else h3.get_text(" ", strip=True)

        cover_url = ""
        for img in art.find_all("img"):
            u = (img.get("src") or img.get("data-src") or "").strip()
            if "couv" in u.lower():
                cover_url = u
                break

        fields = {}
        for dt in art.select("dl dt"):
            dd = dt.find_next_sibling("dd")
            if dd:
                k = re.sub(r"[:\s]+$", "", dt.get_text(" ", strip=True)).lower()
                fields[k] = re.sub(r"\s+", " ", dd.get_text(" ", strip=True)).strip()

        ed_id = fields.get("identifiant", "")
        title = fields.get("titre", "")
        publisher = fields.get("éditeur", fields.get("editeur", ""))
        isbn_raw = fields.get("ean/isbn", fields.get("isbn", ""))
        isbn = re.sub(r"[^0-9Xx]", "", isbn_raw)
        if len(isbn) not in (10, 13):
            isbn = ""

        dl = fields.get("dépôt légal", fields.get("depot legal", ""))
        release_date = ""
        m_dl = re.search(r"(\d{2})/(\d{4})", dl)
        if m_dl:
            release_date = f"{m_dl.group(2)}-{m_dl.group(1)}-01"
        else:
            m_yr = re.search(r"\b(19\d{2}|20\d{2})\b", dl)
            if m_yr:
                release_date = f"{m_yr.group(1)}-01-01"

        authors = []
        for field_k, role in [("scénario", "writer"), ("scenario", "writer"), ("dessin", "penciller"), ("couleurs", "colorist")]:
            val = fields.get(field_k, "")
            if not val or val.startswith("<"):
                continue
            for part in re.split(r"\s*[;/]\s*", val):
                name = part.strip()
                if "," in name:
                    p1, p2 = [x.strip() for x in name.split(",", 1)]
                    name = f"{p2} {p1}".strip()
                if name:
                    authors.append({"name": name, "role": role})

        info_ed = fields.get("info édition", fields.get("info edition", ""))
        if not info_ed:
            el_info = art.find(string=re.compile(r"Info édition", re.I))
            if el_info and el_info.parent:
                info_ed = re.sub(r"^Info édition\s*:?\s*", "", el_info.parent.get_text(" ", strip=True), flags=re.I)

        ed_summary = page_summary
        editions.append({
            "id": ed_id,
            "code": code or "EO",
            "title": title,
            "publisher": publisher,
            "releaseDate": release_date,
            "dl": dl,
            "isbn": isbn,
            "isbn_raw": isbn_raw,
            "authors": authors,
            "summary": ed_summary,
            "cover_url": cover_url,
            "info_edition": info_ed,
            "flags": {
                "isbn": bool(isbn),
                "date": bool(release_date),
                "syn": bool(ed_summary),
                "aut": bool(authors),
                "pub": bool(publisher),
            },
        })
    return editions
