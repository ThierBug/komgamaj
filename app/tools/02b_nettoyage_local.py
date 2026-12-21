#!/usr/bin/env python3
"""
Brique 2b v2 : Nettoyage et normalisation locale via l'API Komga.
Mode simulation (--dry-run) actif par défaut. Utiliser --apply pour écrire.
"""

import argparse
import csv
import json
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "komga_config.json"
TABLES_DIR = BASE_DIR / "tables"
LOGS_DIR = BASE_DIR / "logs"
BACKUP_DIR = BASE_DIR / "backups_json"

IGNORED_LIBRARIES = {
    "collections d'auteurs",
    "collection d'auteurs",
    "collection d'auteur",
}

LIB_TO_GENRE = {
    "adulte": "adulte",
    "aventure": "aventure",
    "fantastique": "fantastique",
    "fantasy": "fantasy",
    "humour": "humour",
    "mangas": "manga",
    "médiéval fantastique": "médiéval fantastique",
    "science fiction": "science-fiction",
    "thriller": "thriller",
}

SUFFIX_RE = re.compile(r"\s*-\s*(T|A|EC|EP)\s*$", re.IGNORECASE)
SUFFIX_TO_STATUS = {
    "T": "ENDED",
    "A": "ABANDONED",
    "EC": "ONGOING",
}

SPLIT_BOOK_SUMMARY_RE = re.compile(r"(?m)^[ \t]*>([^<>\n]{1,140})<[ \t]*$")
HS_PREFIX_RE = re.compile(r"^\s*(?:H\.?S\.?|Hors[\s-]*s[ée]rie)\b", re.IGNORECASE)
PURE_INT_RE = re.compile(
    r"^\s*(?:Int\.?|Int[ée]grale)\s*(?:[-–—:]\s*)?(?:Vol(?:ume)?\.?|Tome|T\.?)?\s*0*(\d+)\s*$",
    re.IGNORECASE,
)
INT_PREFIX_TITLE_RE = re.compile(
    r"^\s*(?:Int\.?|Int[ée]grale)\s*[-–—:]\s*(.+?)\s*$", re.IGNORECASE
)
PURE_TOME_RE = re.compile(
    r"^\s*(Tome|T\.?|Vol\.?|Volume|N°|#)?\s*0*(\d+(?:[.,]\d+)?)\s*$", re.IGNORECASE
)
PREFIX_WITH_TITLE_RE = re.compile(
    r"^\s*(?:Tome\s+|T\.?\s*|Vol\.?\s*|Volume\s+)?\d{1,3}(?:[.,]\d+)?\s*[-–—:._\)]\s*(.+?)\s*$",
    re.IGNORECASE,
)

FR_SMALL_WORDS = {
    "de", "des", "du", "le", "la", "les", "un", "une", "et", "ou", "à",
    "au", "aux", "en", "dans", "sur", "sous", "pour", "par", "avec",
    "sans", "contre", "vers", "chez", "entre", "comme", "mais", "ni",
}
FR_ELISIONS = ("l'", "d'", "qu'", "j'", "m'", "t'", "s'", "n'", "c'")


def strip_accents(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def norm_key(s):
    return " ".join(re.findall(r"[a-z0-9]+", strip_accents(s).lower()))


def load_config():
    with CONFIG_FILE.open("r", encoding="utf-8") as f:
        cfg = json.load(f)
    return cfg["url"].rstrip("/"), cfg["api_key"].strip()


def load_author_mapping():
    """Retourne un dict nom_actuel -> nom_cible (ou None si action == SUPPRIMER)."""
    mapping = {}
    path = TABLES_DIR / "auteurs_mapping.csv"
    if not path.exists():
        sys.exit(f"Table introuvable : {path} (lance d'abord 02a_generer_tables.py)")
    with path.open("r", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f, delimiter=";"):
            src = (r.get("nom_actuel") or "").strip()
            action = (r.get("action") or "CONSERVER").strip().upper()
            dst = (r.get("nom_cible") or "").strip()
            if not src:
                continue
            if action == "SUPPRIMER":
                mapping[src] = None
            elif dst:
                mapping[src] = dst
            else:
                mapping[src] = src
    return mapping


def load_genre_mapping():
    mapping = {}
    path = TABLES_DIR / "genres_mapping.csv"
    if not path.exists():
        sys.exit(f"Table introuvable : {path} (lance d'abord 02a_generer_tables.py)")
    with path.open("r", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f, delimiter=";"):
            src = (r.get("valeur_actuelle") or "").strip().lower()
            action = (r.get("action") or "CONSERVER").strip().upper()
            dst = (r.get("valeur_cible") or "").strip().lower()
            if not src:
                continue
            if action == "SUPPRIMER":
                mapping[src] = []
            elif action == "REMPLACER" and dst:
                mapping[src] = [x.strip() for x in dst.split("|") if x.strip()]
            else:
                mapping[src] = [src]
    return mapping


def api_call(base_url, api_key, path, method="GET", payload=None):
    url = f"{base_url}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "X-API-Key": api_key,
        "Accept": "application/json",
        "User-Agent": "KomgaCleanerTool/2.0",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = resp.read().decode("utf-8").strip()
        return json.loads(body) if body else None


def fetch_paginated(base_url, api_key, post_path, get_path, label):
    items = []
    use_post = True
    page = 0
    size = 500
    while True:
        try:
            if use_post:
                data = api_call(
                    base_url, api_key, f"{post_path}?page={page}&size={size}", method="POST", payload={}
                )
            else:
                data = api_call(
                    base_url, api_key, f"{get_path}?page={page}&size={size}", method="GET"
                )
        except urllib.error.HTTPError as e:
            if use_post and e.code in (404, 405):
                use_post = False
                continue
            raise
        content = data.get("content", [])
        items.extend(content)
        total = data.get("totalElements", len(items))
        print(f"  [{label}] {len(items)}/{total}...", end="\r", flush=True)
        if data.get("last", True) or not content:
            break
        page += 1
    print(f"  [{label}] {len(items)} récupérés.     ")
    return items


def capitalize_first_if_lower(title):
    """Met en majuscule la première lettre si le premier mot est entièrement en minuscules."""
    if not title:
        return title
    m = re.match(r"^([^A-Za-zÀ-ÖØ-öø-ÿ]*)([A-Za-zÀ-ÖØ-öø-ÿ]+)(.*)$", title)
    if not m:
        return title
    prefix, first_word, rest = m.groups()
    if first_word.islower():
        return prefix + first_word[0].upper() + first_word[1:] + rest
    return title


def clean_french_casing(title, force_initial_cap=False):
    """
    Couche 1 (sans risque) :
    - Force la majuscule initiale si demandé (après retrait d'un préfixe numérique).
    - Sur les titres en Title Case abusif (>= 3 mots), met en minuscule les mots-outils français.
    - Flague aussi les titres de 2 mots en Title Case comme suspects pour Brique 3.
    """
    t = re.sub(r"\s+", " ", title).strip()
    if not t:
        return t, False

    if force_initial_cap:
        t = capitalize_first_if_lower(t)

    alpha_chars = [c for c in t if c.isalpha()]
    if len(alpha_chars) >= 4 and all(c.isupper() for c in alpha_chars):
        return t, True

    tokens = t.split(" ")
    alpha_tokens = [tok for tok in tokens if any(c.isalpha() for c in tok)]
    cap_tokens = [tok for tok in alpha_tokens if tok[0].isupper()]

    is_title_case = len(alpha_tokens) >= 3 and (len(cap_tokens) / len(alpha_tokens)) >= 0.70
    is_two_word_tc = (
        len(alpha_tokens) == 2
        and all(tok[0].isupper() and any(c.islower() for c in tok) for tok in alpha_tokens)
    )

    out = list(tokens)
    if is_title_case:
        for i, tok in enumerate(out):
            if i == 0:
                continue
            prev = out[i - 1]
            if prev.endswith((":", "?", "!", ".", "-", "–", "—")):
                continue
            low = tok.lower()
            if low in FR_SMALL_WORDS:
                out[i] = low
            else:
                for el in FR_ELISIONS:
                    if low.startswith(el) and len(tok) > len(el):
                        out[i] = el + tok[len(el):]
                        break

    new_title = " ".join(out)

    mid_caps = 0
    for i, tok in enumerate(out):
        if i == 0:
            continue
        prev = out[i - 1]
        if prev.endswith((":", "?", "!", ".", "-", "–", "—")):
            continue
        core = tok
        for el in FR_ELISIONS:
            if core.lower().startswith(el) and len(core) > len(el):
                core = core[len(el):]
                break
        if core and core[0].isupper() and not core.isupper():
            mid_caps += 1

    suspect = (is_title_case and mid_caps >= 1) or is_two_word_tc
    return new_title, suspect


def split_book_summary(summary):
    if not summary:
        return summary, None
    m = SPLIT_BOOK_SUMMARY_RE.search(summary)
    if not m:
        return summary, None
    before = summary[:m.start()].strip()
    after = summary[m.end():].strip()
    if after:
        return after, (before if before else None)
    return before, None


def clean_book_title(raw_title, book_number, pad_two):
    """Retourne (nouveau_titre, est_suspect, est_generique_tome_ou_hs)."""
    t = re.sub(r"\s+", " ", (raw_title or "")).strip()
    if not t:
        return t, False, False

    if HS_PREFIX_RE.match(t):
        cleaned, suspect = clean_french_casing(t, force_initial_cap=True)
        return cleaned, suspect, True

    m_int = PURE_INT_RE.match(t)
    if m_int:
        return f"Intégrale {int(m_int.group(1))}", False, True

    m_int_t = INT_PREFIX_TITLE_RE.match(t)
    if m_int_t:
        rest = m_int_t.group(1).strip()
        if not re.match(r"^(?:Vol(?:ume)?\.?|Tome|T\.?)\s*\d+$", rest, re.IGNORECASE):
            cleaned, suspect = clean_french_casing(rest, force_initial_cap=True)
            return cleaned, suspect, False

    m_pure = PURE_TOME_RE.match(t)
    if m_pure:
        prefix = m_pure.group(1)
        num_str = m_pure.group(2).replace(",", ".")
        is_explicit = bool(prefix)
        matches_book_num = False
        try:
            if book_number is not None and str(book_number).strip() != "":
                matches_book_num = float(num_str) == float(str(book_number).replace(",", "."))
        except ValueError:
            matches_book_num = False

        if is_explicit or matches_book_num:
            if "." in num_str:
                return f"Tome {num_str}", False, True
            n = int(num_str)
            if pad_two and n < 10:
                return f"Tome {n:02d}", False, True
            return f"Tome {n}", False, True

    stripped_prefix = False
    m_pref = PREFIX_WITH_TITLE_RE.match(t)
    if m_pref:
        candidate = m_pref.group(1).strip()
        if candidate and not re.fullmatch(r"\d+", candidate):
            t = candidate
            stripped_prefix = True

    cleaned, suspect = clean_french_casing(t, force_initial_cap=stripped_prefix or t[0].islower())
    return cleaned, suspect, False


def normalize_authors(authors, author_map):
    if not authors:
        return []
    new_list = []
    seen = set()
    for a in authors:
        raw_name = (a.get("name") or "").strip()
        role = (a.get("role") or "").strip()
        if not raw_name:
            continue
        if raw_name in author_map:
            target_name = author_map[raw_name]
            if target_name is None:
                continue  # action SUPPRIMER (<N&B>, <Quadrichromie>, etc.)
        else:
            target_name = raw_name
        key = (target_name.lower(), role.lower())
        if key not in seen:
            seen.add(key)
            new_list.append({"name": target_name, "role": role})
    return new_list


def apply_genre_map(items, genre_map):
    out = set()
    for item in items or []:
        k = item.strip().lower()
        if not k:
            continue
        if k in genre_map:
            out.update(genre_map[k])
        else:
            out.add(k)
    return out


def compute_series_max_num(series_books):
    max_n = len(series_books)
    for b in series_books:
        m = b.get("metadata", {})
        ns = m.get("numberSort")
        if isinstance(ns, (int, float)) and ns < 900:
            max_n = max(max_n, int(ns))
    return max_n


def main():
    parser = argparse.ArgumentParser(description="Brique 2b v2 : Nettoyage local Komga")
    parser.add_argument("--apply", action="store_true", help="Applique réellement les modifications dans Komga")
    parser.add_argument("--series", type=str, default="", help="Filtre sur le nom de série (contient)")
    parser.add_argument("--library", type=str, default="", help="Filtre sur le nom exact de la bibliothèque")
    parser.add_argument("--limit", type=int, default=0, help="Nombre max de séries à traiter (0 = toutes)")
    parser.add_argument(
        "--dup-mode",
        choices=["skip", "strip", "part"],
        default="skip",
        help="Gestion des tomes ayant le même sous-titre dans une série : skip (défaut), strip, ou part ((1/N))",
    )
    args = parser.parse_args()

    mode = "APPLICATION RÉELLE (--apply)" if args.apply else "SIMULATION (--dry-run)"
    print(f"=== Brique 2b v2 : Nettoyage local Komga [{mode} | dup-mode={args.dup_mode}] ===")

    base_url, api_key = load_config()
    author_map = load_author_mapping()
    genre_map = load_genre_mapping()

    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    libraries = api_call(base_url, api_key, "/api/v1/libraries")
    lib_by_id = {lib["id"]: lib["name"] for lib in libraries}

    all_series = fetch_paginated(base_url, api_key, "/api/v1/series/list", "/api/v1/series", "Séries")
    all_books = fetch_paginated(base_url, api_key, "/api/v1/books/list", "/api/v1/books", "Tomes")

    books_by_series = defaultdict(list)
    for b in all_books:
        books_by_series[b["seriesId"]].append(b)

    selected_series = []
    for s in all_series:
        lib_name = lib_by_id.get(s.get("libraryId"), "")
        if lib_name.strip().lower() in IGNORED_LIBRARIES:
            continue
        if args.library and lib_name.strip().lower() != args.library.strip().lower():
            continue
        title = (s.get("metadata", {}).get("title") or s.get("name", ""))
        if args.series and args.series.lower() not in title.lower():
            continue
        selected_series.append(s)

    selected_series.sort(key=lambda x: (lib_by_id.get(x["libraryId"], ""), (x.get("metadata", {}).get("title") or "").lower()))
    if args.limit > 0:
        selected_series = selected_series[:args.limit]

    print(f"Séries retenues pour analyse : {len(selected_series)}\n")
    if not selected_series:
        print("Aucune série ne correspond aux filtres.")
        return

    stats = Counter()
    plan_records = []
    suspect_titles = []
    dup_title_rows = []
    backup_snapshot = {"created_at": datetime.now().isoformat(), "series": [], "books": []}

    for s in selected_series:
        sid = s["id"]
        lib_name = lib_by_id.get(s.get("libraryId"), "")
        lib_lower = lib_name.strip().lower()
        s_meta = s.get("metadata", {})
        s_books = sorted(books_by_series.get(sid, []), key=lambda x: x.get("metadata", {}).get("numberSort", 0))

        # --- Série ---
        old_title = s_meta.get("title") or s.get("name", "")
        old_title_sort = s_meta.get("titleSort") or old_title
        old_status = s_meta.get("status") or "ONGOING"
        old_summary = (s_meta.get("summary") or "").strip()
        old_genres = sorted({g.strip().lower() for g in (s_meta.get("genres") or []) if g.strip()})
        old_tags = sorted({t.strip().lower() for t in (s_meta.get("tags") or []) if t.strip()})
        old_links = s_meta.get("links") or []

        new_title = old_title
        new_title_sort = old_title_sort
        new_status = old_status
        is_episodic = False

        m_suf = SUFFIX_RE.search(old_title)
        if m_suf:
            code = m_suf.group(1).upper()
            new_title = SUFFIX_RE.sub("", old_title).strip()
            new_title_sort = SUFFIX_RE.sub("", old_title_sort).strip()
            if code in SUFFIX_TO_STATUS:
                new_status = SUFFIX_TO_STATUS[code]
            elif code == "EP":
                is_episodic = True

        new_title, series_title_suspect = clean_french_casing(new_title, force_initial_cap=False)
        if series_title_suspect:
            suspect_titles.append({
                "type": "SERIE",
                "bibliotheque": lib_name,
                "serie": new_title,
                "id": sid,
                "titre_actuel": old_title,
                "titre_apres_couche1": new_title,
            })

        new_genres_set = apply_genre_map(old_genres, genre_map)
        new_tags_set = set()
        for t in old_tags:
            if t == "épisodique":
                new_tags_set.add("épisodique")
            elif t in genre_map:
                new_genres_set.update(genre_map[t])
            else:
                new_tags_set.add(t)

        if is_episodic:
            new_tags_set.add("épisodique")
        if lib_lower in LIB_TO_GENRE:
            new_genres_set.add(LIB_TO_GENRE[lib_lower])

        new_genres = sorted(new_genres_set)
        new_tags = sorted(new_tags_set)

        # --- Pré-calcul des titres de tomes pour détecter les doublons intra-série ---
        max_num = compute_series_max_num(s_books)
        pad_two = (max_num > 9) or (new_status not in ("ENDED", "ABANDONED"))

        proposed_titles = {}
        key_to_book_ids = defaultdict(list)
        for b in s_books:
            b_meta = b.get("metadata", {})
            b_old_title = b_meta.get("title") or b.get("name", "")
            b_num = b_meta.get("number", "")
            cand, suspect, is_generic = clean_book_title(b_old_title, b_num, pad_two)
            proposed_titles[b["id"]] = [b_old_title, cand, suspect, is_generic]
            if not is_generic:
                k = norm_key(cand)
                if k:
                    key_to_book_ids[k].append(b["id"])

        # Résolution des doublons de sous-titres dans la série
        dup_notes = {}
        for k, bids in key_to_book_ids.items():
            if len(bids) < 2:
                continue
            stats["groupes_titres_doublons"] += 1
            total_parts = len(bids)
            for idx, bid in enumerate(bids, start=1):
                old_t, cand_t, suspect, _ = proposed_titles[bid]
                if args.dup_mode == "skip":
                    final_t = old_t
                    dup_notes[bid] = f"DOUBLON conservé ({idx}/{total_parts})"
                elif args.dup_mode == "part":
                    final_t = f"{cand_t} ({idx}/{total_parts})"
                    dup_notes[bid] = f"DOUBLON numéroté ({idx}/{total_parts})"
                else:  # strip
                    final_t = cand_t
                    dup_notes[bid] = f"DOUBLON sans préfixe ({idx}/{total_parts})"
                proposed_titles[bid][1] = final_t
                dup_title_rows.append({
                    "bibliotheque": lib_name,
                    "serie": new_title,
                    "book_id": bid,
                    "titre_actuel": old_t,
                    "titre_propose_nettoye": cand_t,
                    "action_dup_mode": args.dup_mode,
                    "titre_final": final_t,
                })

        # --- Traitement des tomes ---
        rescued_series_summary = None
        book_patches = []

        for b in s_books:
            bid = b["id"]
            b_meta = b.get("metadata", {})
            b_old_title, b_new_title, book_suspect, _ = proposed_titles[bid]
            b_old_summary = (b_meta.get("summary") or "").strip()
            b_old_authors = b_meta.get("authors") or []
            b_old_tags = sorted({t.strip().lower() for t in (b_meta.get("tags") or []) if t.strip()})
            b_old_links = b_meta.get("links") or []

            b_patch = {}
            b_diffs = []

            if book_suspect:
                suspect_titles.append({
                    "type": "TOME",
                    "bibliotheque": lib_name,
                    "serie": new_title,
                    "id": bid,
                    "titre_actuel": b_old_title,
                    "titre_apres_couche1": b_new_title,
                })

            if b_new_title != b_old_title:
                b_patch["title"] = b_new_title
                b_patch["titleLock"] = True
                note = f" [{dup_notes[bid]}]" if bid in dup_notes else ""
                b_diffs.append(f"titre: '{b_old_title}' -> '{b_new_title}'{note}")
                stats["tomes_titre"] += 1
            elif bid in dup_notes:
                b_diffs.append(f"info: {dup_notes[bid]}")

            b_new_summary, rescued = split_book_summary(b_old_summary)
            if rescued and not old_summary and not rescued_series_summary:
                rescued_series_summary = rescued
            if b_new_summary != b_old_summary:
                b_patch["summary"] = b_new_summary
                b_patch["summaryLock"] = True
                b_diffs.append(f"synopsis nettoyé ({len(b_old_summary)} -> {len(b_new_summary)} car.)")
                stats["tomes_synopsis"] += 1

            b_new_authors = normalize_authors(b_old_authors, author_map)
            old_auth_norm = [
                {"name": (a.get("name") or "").strip(), "role": (a.get("role") or "").strip()}
                for a in b_old_authors if (a.get("name") or "").strip()
            ]
            if b_new_authors != old_auth_norm:
                b_patch["authors"] = b_new_authors
                b_patch["authorsLock"] = True
                old_str = ", ".join(f"{a['name']}({a['role']})" for a in old_auth_norm)
                new_str = ", ".join(f"{a['name']}({a['role']})" for a in b_new_authors)
                b_diffs.append(f"auteurs: [{old_str}] -> [{new_str}]")
                stats["tomes_auteurs"] += 1

            b_new_tags = sorted(apply_genre_map(b_old_tags, genre_map))
            if b_new_tags != b_old_tags:
                b_patch["tags"] = b_new_tags
                b_patch["tagsLock"] = True
                b_diffs.append(f"tags: {b_old_tags} -> {b_new_tags}")
                stats["tomes_tags"] += 1

            if b_old_links:
                b_patch["links"] = []
                b_patch["linksLock"] = True
                b_diffs.append(f"liens purgés ({len(b_old_links)})")
                stats["tomes_liens"] += 1

            if b_patch or b_diffs:
                book_patches.append((b, b_patch, b_diffs))

        # --- Finalisation Série ---
        s_patch = {}
        s_diffs = []

        if new_title != old_title:
            s_patch["title"] = new_title
            s_patch["titleLock"] = True
            s_diffs.append(f"titre: '{old_title}' -> '{new_title}'")
            stats["series_titre"] += 1

        if new_title_sort != old_title_sort:
            s_patch["titleSort"] = new_title_sort
            s_patch["titleSortLock"] = True

        if new_status != old_status:
            s_patch["status"] = new_status
            s_patch["statusLock"] = True
            s_diffs.append(f"statut: {old_status} -> {new_status}")
            stats["series_statut"] += 1

        if rescued_series_summary and not old_summary:
            s_patch["summary"] = rescued_series_summary
            s_patch["summaryLock"] = True
            s_diffs.append(f"synopsis récupéré depuis tome ({len(rescued_series_summary)} car.)")
            stats["series_synopsis_sauve"] += 1

        if new_genres != old_genres:
            s_patch["genres"] = new_genres
            s_patch["genresLock"] = True
            s_diffs.append(f"genres: {old_genres} -> {new_genres}")
            stats["series_genres"] += 1

        if new_tags != old_tags:
            s_patch["tags"] = new_tags
            s_patch["tagsLock"] = True
            s_diffs.append(f"tags: {old_tags} -> {new_tags}")
            stats["series_tags"] += 1

        if old_links:
            s_patch["links"] = []
            s_patch["linksLock"] = True
            s_diffs.append(f"liens purgés ({len(old_links)})")
            stats["series_liens"] += 1

        real_book_patches = [(b, bp, bd) for b, bp, bd in book_patches if bp]
        if not s_patch and not book_patches:
            continue

        if s_patch or real_book_patches:
            stats["series_modifiees"] += 1
            stats["tomes_modifies"] += len(real_book_patches)

        if stats["series_modifiees"] <= 20 or args.series:
            print(f"[{lib_name}] {old_title} ({len(s_books)} tomes | format={'Tome 01' if pad_two else 'Tome 1'})")
            for d in s_diffs:
                print(f"   SÉRIE -> {d}")
            for b, _, b_diffs in book_patches[:15]:
                b_lbl = b.get("metadata", {}).get("title") or b.get("name", "")
                print(f"   TOME [{b_lbl}] -> " + " | ".join(b_diffs))
            if len(book_patches) > 15:
                print(f"   ... (+ {len(book_patches) - 15} autres tomes dans cette série)")
            print()

        if s_patch or real_book_patches:
            plan_records.append({
                "bibliotheque": lib_name,
                "series_id": sid,
                "old_title": old_title,
                "series_patch": s_patch,
                "books_patches": [{"book_id": b["id"], "patch": bp} for b, bp, _ in real_book_patches],
            })

            if args.apply:
                if s_patch:
                    backup_snapshot["series"].append({"id": sid, "metadata": s_meta})
                for b, _, _ in real_book_patches:
                    backup_snapshot["books"].append({"id": b["id"], "metadata": b.get("metadata", {})})

    if args.apply and plan_records:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        snap_path = BACKUP_DIR / f"backup_before_apply_{ts}.json"
        snap_path.write_text(json.dumps(backup_snapshot, ensure_ascii=False), encoding="utf-8")
        print(f"Snapshot pré-modification sauvegardé : {snap_path}")

        done_s = 0
        done_b = 0
        for rec in plan_records:
            if rec["series_patch"]:
                api_call(base_url, api_key, f"/api/v1/series/{rec['series_id']}/metadata", method="PATCH", payload=rec["series_patch"])
                done_s += 1
            for bp in rec["books_patches"]:
                api_call(base_url, api_key, f"/api/v1/books/{bp['book_id']}/metadata", method="PATCH", payload=bp["patch"])
                done_b += 1
            print(f"  Application en cours : {done_s} séries | {done_b} tomes patchés...", end="\r", flush=True)
        print(f"  Application terminée : {done_s} séries | {done_b} tomes patchés.         ")

    (LOGS_DIR / "last_plan.json").write_text(json.dumps(plan_records, ensure_ascii=False, indent=2), encoding="utf-8")
    with (LOGS_DIR / "titres_casse_a_corriger.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["type", "bibliotheque", "serie", "id", "titre_actuel", "titre_apres_couche1"], delimiter=";")
        w.writeheader()
        w.writerows(suspect_titles)
    with (LOGS_DIR / "tomes_titres_doublons.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["bibliotheque", "serie", "book_id", "titre_actuel", "titre_propose_nettoye", "action_dup_mode", "titre_final"],
            delimiter=";",
        )
        w.writeheader()
        w.writerows(dup_title_rows)

    print("========================================================")
    print(f"RÉSUMÉ ({mode})")
    print("========================================================")
    print(f"  Séries touchées           : {stats['series_modifiees']}")
    print(f"    - titres / suffixes     : {stats['series_titre']}")
    print(f"    - statuts mis à jour    : {stats['series_statut']}")
    print(f"    - genres normalisés     : {stats['series_genres']}")
    print(f"    - tags (épisodique...)  : {stats['series_tags']}")
    print(f"    - synopsis sauvés       : {stats['series_synopsis_sauve']}")
    print(f"  Tomes touchés             : {stats['tomes_modifies']}")
    print(f"    - titres nettoyés       : {stats['tomes_titre']}")
    print(f"    - synopsis nettoyés     : {stats['tomes_synopsis']}")
    print(f"    - auteurs normalisés    : {stats['tomes_auteurs']}")
    print(f"    - tags nettoyés         : {stats['tomes_tags']}")
    print(f"    - liens purgés          : {stats['tomes_liens']}")
    print(f"  Groupes titres doublons   : {stats['groupes_titres_doublons']} (voir logs/tomes_titres_doublons.csv)")
    print(f"  Titres casse à revoir (B3): {len(suspect_titles)} (voir logs/titres_casse_a_corriger.csv)")
    print("========================================================")


if __name__ == "__main__":
    main()
