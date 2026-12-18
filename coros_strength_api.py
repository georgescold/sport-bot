"""coros_strength_api.py - Client direct API COROS Training Hub pour la musculation.

Permet à bot.py (Railway) de créer et planifier instantanément (~2 s) une séance de
musculation personnalisée (exercices, séries, reps/durée, récup, poids) ou un modèle
de la bibliothèque directement sur le calendrier COROS, SANS toucher la séance de
course éventuellement prévue le même jour (multi-activité natif).

Variables d'environnement requises pour l'envoi direct :
  - COROS_EMAIL      : email du compte COROS
  - COROS_PASSWORD   : mot de passe du compte COROS (hashé en MD5 comme le Training Hub)
  - COROS_REGION     : 'eu' (défaut) ou 'us'
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import threading

import requests

try:
    import gemini_assistant
except Exception:
    gemini_assistant = None

REGION_URLS = {
    "eu": "https://teameuapi.coros.com",
    "us": "https://teamapi.coros.com",
}

I18N_FR_URL = "https://static.coros.com/locale/coros-traininghub-v2/fr-FR.prod.js"
I18N_EN_URL = "https://static.coros.com/locale/coros-traininghub-v2/en-US.prod.js"

# Session HTTP persistante (keep-alive TLS) & caches mémoire (process Railway always-on)
_http = requests.Session()
_auth_lock = threading.Lock()
_auth_cache: dict | None = None
_catalog_cache: list[dict] | None = None
_catalog_loaded_at: float = 0.0
_library_cache: list[dict] | None = None
_library_loaded_at: float = 0.0
_i18n_cache: tuple[dict[str, str], dict[str, str]] | None = None
_CATALOG_TTL = 24 * 3600
_LIBRARY_TTL = 10 * 60


def is_configured() -> bool:
    """True si les identifiants COROS Training Hub sont présents dans l'environnement."""
    return bool(os.environ.get("COROS_EMAIL", "").strip() and os.environ.get("COROS_PASSWORD", "").strip())


def _norm(txt: str) -> str:
    """Minuscules sans accents ni ponctuation superflue pour matching robuste."""
    s = unicodedata.normalize("NFKD", (txt or "").lower())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _base_url(region: str | None = None) -> str:
    reg = (region or os.environ.get("COROS_REGION", "eu")).strip().lower()
    return REGION_URLS.get(reg, REGION_URLS["eu"])


def _check_coros_response(body: dict, ctx: str) -> None:
    if not isinstance(body, dict):
        raise ValueError(f"COROS {ctx}: réponse invalide")
    if str(body.get("result")) != "0000":
        raise ValueError(f"COROS {ctx}: {body.get('message') or body.get('result')}")


def login(email: str | None = None, password: str | None = None, region: str | None = None) -> dict:
    """Authentification COROS Training Hub (renvoie {accessToken, userId, region})."""
    global _auth_cache
    email = (email or os.environ.get("COROS_EMAIL", "")).strip()
    password = (password or os.environ.get("COROS_PASSWORD", "")).strip()
    reg = (region or os.environ.get("COROS_REGION", "eu")).strip().lower()
    if not email or not password:
        raise ValueError("COROS_EMAIL et COROS_PASSWORD requis")

    pwd_md5 = hashlib.md5(password.encode("utf-8")).hexdigest()
    resp = _http.post(
        f"{_base_url(reg)}/account/login",
        json={"account": email, "accountType": 2, "pwd": pwd_md5},
        headers={"Content-Type": "application/json"},
        timeout=15,
    )
    resp.raise_for_status()
    body = resp.json()
    _check_coros_response(body, "login")
    data = body.get("data") or {}
    auth = {
        "accessToken": str(data["accessToken"]),
        "userId": str(data["userId"]),
        "region": reg,
        "timestamp": time.time(),
    }
    _auth_cache = auth
    return auth


def get_auth(force_refresh: bool = False) -> dict:
    global _auth_cache
    if not force_refresh and _auth_cache and (time.time() - _auth_cache["timestamp"] < 6 * 3600):
        return _auth_cache
    with _auth_lock:
        if not force_refresh and _auth_cache and (time.time() - _auth_cache["timestamp"] < 6 * 3600):
            return _auth_cache
        return login()


def _headers(auth: dict) -> dict:
    return {
        "Content-Type": "application/json",
        "accesstoken": auth["accessToken"],
        "yfheader": json.dumps({"userId": auth["userId"]}),
    }


def _request(method: str, path: str, *, params: dict | None = None, json_body=None, retry_auth: bool = True) -> dict:
    auth = get_auth()
    url = f"{_base_url(auth['region'])}{path}"
    resp = _http.request(
        method, url, params=params, json=json_body, headers=_headers(auth), timeout=20
    )
    if resp.status_code == 401 and retry_auth:
        get_auth(force_refresh=True)
        return _request(method, path, params=params, json_body=json_body, retry_auth=False)
    resp.raise_for_status()
    body = resp.json()
    if str(body.get("result")) in ("1019", "1001") and retry_auth:
        get_auth(force_refresh=True)
        return _request(method, path, params=params, json_body=json_body, retry_auth=False)
    _check_coros_response(body, path)
    return body


# ── CATALOGUE D'EXERCICES COROS (FR + EN) ─────────────────────────────────────

def _fetch_i18n_maps() -> tuple[dict[str, str], dict[str, str]]:
    global _i18n_cache
    if _i18n_cache is not None:
        return _i18n_cache

    def _load(url: str, prefix: str) -> dict[str, str]:
        try:
            r = _http.get(url, timeout=15)
            r.raise_for_status()
            txt = re.sub(rf"^window\.{prefix}\s*=\s*", "", r.text.strip()).rstrip("; \n\r")
            return json.loads(txt)
        except Exception as e:
            print(f"⚠️ COROS i18n ({prefix}) indisponible : {e}")
            return {}

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_fr = pool.submit(_load, I18N_FR_URL, "fr_FR")
        f_en = pool.submit(_load, I18N_EN_URL, "en_US")
        _i18n_cache = (f_fr.result(), f_en.result())
    return _i18n_cache


def warmup() -> None:
    """Pré-chauffe auth + catalogue exercices + bibliothèque muscu en tâche de fond au démarrage."""
    if not is_configured():
        return
    try:
        get_auth()
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_cat = pool.submit(load_strength_catalog)
            f_lib = pool.submit(list_strength_library, True)
            f_cat.result()
            f_lib.result()
    except Exception as e:
        print(f"⚠️ Warmup COROS direct ignoré : {e}")


def load_strength_catalog(force: bool = False) -> list[dict]:
    """Charge le catalogue officiel des exercices musculation COROS (sportType=4),
    enrichi avec les noms français et anglais."""
    global _catalog_cache, _catalog_loaded_at
    if not force and _catalog_cache and (time.monotonic() - _catalog_loaded_at < _CATALOG_TTL):
        return _catalog_cache

    auth = get_auth()
    body = _request("GET", "/training/exercise/query", params={"userId": auth["userId"], "sportType": 4})
    raw = body.get("data") or []
    fr_map, en_map = _fetch_i18n_maps()

    enriched = []
    for r in raw:
        code = str(r.get("name") or "")
        fr_name = (fr_map.get(code) or "").strip()
        en_name = (en_map.get(code) or "").strip()
        enriched.append({
            **r,
            "id": str(r.get("id") or ""),
            "codeName": code,
            "fr_name": fr_name or en_name or code,
            "en_name": en_name or fr_name or code,
            "_fr_norm": _norm(fr_name),
            "_en_norm": _norm(en_name),
        })
    _catalog_cache = enriched
    _catalog_loaded_at = time.monotonic()
    return enriched


# Synonymes français courants (ordre du plus spécifique au plus générique) → codeName COROS
FR_SYNONYMS: list[tuple[tuple[str, ...], str]] = [
    (("pompes diamant", "pompe diamant", "diamond push"), "T1261"),
    (("pompes declinees", "pompe declinee", "pompes decline", "decline push"), "T1245"),
    (("pompes inclinees", "pompe inclinee", "incline push"), "T1241"),
    (("pompes genoux", "pompes sur les genoux"), "T1184"),
    (("pompes", "pompe", "push up", "push ups"), "T1004"),
    (("tractions australiennes", "traction australienne", "australienne", "australiennes", "inverted row", "rowing inverse"), "T1340"),
    (("tractions", "traction", "pull up", "pull ups", "chin up"), "T1002"),
    (("developpe couche", "developpes couche", "dc barre", "dc", "bench press"), "T1041"),
    (("developpe militaire", "presse militaire", "militaire epaules", "military press", "overhead press"), "T1288"),
    (("fentes sautees", "fente sautee", "jumping lunge"), "T1136"),
    (("fentes", "fente", "lunge", "lunges"), "T1064"),
    (("squat kettlebell", "squat ketlebell", "squat kettle", "kettlebell squat", "goblet squat", "squat goblet", "squat gobelet"), "T1301"),
    (("front squat", "squat avant"), "T1282"),
    (("squat barre", "back squat", "power squat"), "T1117"),
    (("squat", "squats"), "T1061"),
    (("souleve de terre roumain", "souleve terre roumain", "semi souleve de terre", "semi souleve terre", "sdt roumain", "romanian deadlift", "rdl"), "T1287"),
    (("souleve de terre une jambe", "souleve terre une jambe", "sdt une jambe", "single leg deadlift"), "T1187"),
    (("souleve de terre", "souleve terre", "sdt", "deadlift", "deadlifts"), "T1067"),
    (("hip thrust", "hip trust", "poussee des hanches", "poussee de hanches"), "T1289"),
    (("pont fessier", "pont fessiers", "glute bridge", "pont hip"), "T1132"),
    (("mollets assis", "mollet assis", "seated calf"), "T1313"),
    (("mollets une jambe", "mollet une jambe", "single leg calf"), "T1275"),
    (("mollets", "mollet", "extension mollet", "extensions mollets", "calf raise"), "T1070"),
    (("obliques elastique", "oblique elastique", "elastiques obliques", "elastique oblique", "rotation elastique", "rotations elastique", "rotation cable", "woodchop", "wood chop"), "T1354"),
    (("gainage oblique", "gainage obliques", "gainage lateral", "planche laterale", "side plank", "obliques", "oblique"), "T1185"),
    (("planche", "gainage", "plank", "planks"), "T1010"),
    (("curl marteau", "marteau", "hammer curl"), "T1308"),
    (("curl barre", "curl ez", "ez bar curl", "barbell curl"), "T1281"),
    (("curl incline", "curl haltere", "curl halteres", "curl biceps", "curl", "biceps"), "T1021"),
    (("tirage horizontal", "rowing barre", "barbell row", "tirage barre"), "T1054"),
    (("rowing haltere", "tirage haltere", "dumbbell row", "rowing"), "T1055"),
    (("dips banc", "bench dip"), "T1165"),
    (("dips", "dip"), "T1051"),
    (("crunch velo", "bicycle crunch"), "T1076"),
    (("crunch", "crunchs", "crunches", "abdos", "abdo"), "T1149"),
    (("sit up", "sit ups"), "T1006"),
    (("releve de jambes", "releve de jambe", "releves de jambes", "renvoi de jambe", "renvoie de jambe", "renvoi de jambes", "renvoie de jambes", "leg raise", "leg raises"), "T1034"),
    (("superman", "extension lombaires", "extensions lombaires", "lombaires", "back extension"), "T1057"),
    (("bird dog", "chien oiseau"), "T1150"),
    (("burpees", "burpee"), "T1007"),
    (("mountain climber", "mountain climbers", "grimpeur", "grimpeurs"), "T1079"),
]

# Exercices de type durée par défaut (secondes) quand l'utilisateur ne précise pas d'unité
_DURATION_CODES = {"T1010", "T1185", "T1229", "T1368"}
# Exercices polyarticulaires lourds → repos par défaut plus long (150 s)
_HEAVY_CODES = {"T1041", "T1002", "T1067", "T1117", "T1282", "T1287", "T1288", "T1054"}


def resolve_exercise(query: str, catalog: list[dict]) -> dict | None:
    """Trouve l'exercice COROS correspondant à un libellé français ou anglais."""
    qn = _norm(query)
    if not qn:
        return None
    by_code = {e["codeName"]: e for e in catalog if e.get("codeName")}

    # 1) Correspondance directe via codeName (ex: "T1041")
    if query.strip().upper() in by_code:
        return by_code[query.strip().upper()]

    # 2) Synonymes FR/EN curés (du plus spécifique au plus générique)
    for keywords, code in FR_SYNONYMS:
        for kw in keywords:
            if re.search(rf"(?:^|\s){re.escape(kw)}(?:$|\s)", qn):
                if code in by_code:
                    return by_code[code]

    # 3) Match exact FR ou EN dans le catalogue
    for e in catalog:
        if qn in (e["_fr_norm"], e["_en_norm"]):
            return e

    # 4) Sous-chaîne / score de similarité sur le catalogue complet (FR + EN)
    # Retire les mots génériques d'équipement qui créent des faux matchs (ex: "avec poids" → "Squats sautés avec poids")
    qn_fuzzy = re.sub(
        r"\b(?:avec\s+poids|sur\s+tapis|avec\s+halteres?|avec\s+barre|unilateral|dynamique|entre\s+chaque\s+rep|droit\s+puis\s+gauche|droit\s+et\s+gauche)\b",
        " ",
        qn,
    )
    qn_fuzzy = re.sub(r"\s+", " ", qn_fuzzy).strip() or qn
    best, best_score = None, 0.0
    q_tokens = set(qn_fuzzy.split())
    for e in catalog:
        for cand in (e["_fr_norm"], e["_en_norm"]):
            if not cand:
                continue
            if qn_fuzzy in cand or cand in qn_fuzzy:
                score = 0.85 + 0.1 * (min(len(qn_fuzzy), len(cand)) / max(len(qn_fuzzy), len(cand)))
            else:
                c_tokens = set(cand.split())
                overlap = len(q_tokens & c_tokens) / max(1, len(q_tokens | c_tokens))
                seq = difflib.SequenceMatcher(None, qn_fuzzy, cand).ratio()
                score = max(overlap, seq)
            if score > best_score:
                best_score, best = score, e

    return best if best_score >= 0.62 else None


# ── PARSEUR DE PROGRAMME TEXTE LIBRE (FORMAT DISCORD DE LOYS) ─────────────────

def _parse_seconds(txt: str) -> int | None:
    """Convertit '1\'30', '1min30', '3\'', '45s', '45 secondes', '90sec', '2min' en secondes."""
    s = (txt or "").strip().lower().replace("’", "'").replace("″", '"')
    m = re.search(r"(\d+)\s*(?:min(?:utes?)?|mn|m|')\s*(\d{1,2})(?:\s*(?:secondes?|sec|s|\"))?(?!\w)", s)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    m = re.search(r"(\d+)\s*(?:(?:min(?:utes?)?|mn)\b|')", s)
    if m:
        return int(m.group(1)) * 60
    m = re.search(r"(\d+)\s*(?:(?:secondes?|sec|s)\b|\")", s)
    if m:
        return int(m.group(1))
    return None


_DUR_TOKEN = r"(?:\d+\s*(?:min(?:utes?)?|mn|m|')\s*\d{1,2}(?!\w)|\d+\s*(?:(?:min(?:utes?)?|mn)\b|')|\d+\s*(?:(?:secondes?|sec|s)\b|\"))"


def _default_rest(code: str) -> int:
    if code in _HEAVY_CODES:
        return 150
    if code in _DURATION_CODES:
        return 45
    return 60


def _split_compound_chunk(chunk: str) -> list[str]:
    """Découpe une ligne contenant deux exercices distincts (ex: 'crunch 4x20 + renvoie de jambe'
    ou 'Gainage planche 3x1min - 45s obliques (récup 40s)' ou 'Gainage planche 1' / obliques 45s x3')."""
    # 1) Séparateur explicite '+' entre deux exercices
    if "+" in chunk:
        parts = [p.strip(" •-*·\t") for p in chunk.split("+") if p.strip()]
        if len(parts) >= 2:
            # Si la 1re partie porte un schéma NxM et la 2e non, propage le nombre de séries
            m_sets = re.search(r"(\d+)\s*[x×]\s*\d+", parts[0], flags=re.IGNORECASE)
            if m_sets:
                s_n = m_sets.group(1)
                for idx in range(1, len(parts)):
                    if not re.search(r"\d+\s*[x×]", parts[idx], flags=re.IGNORECASE):
                        parts[idx] = f"{parts[idx]} {s_n}x15"
            return parts

    # 2) Ligne mixte planche + obliques (très fréquente chez Loys)
    low = _norm(chunk)
    if "planche" in low and ("oblique" in low or "lateral" in low):
        # Extrait récup globale et nombre de séries partagé
        m_rest = re.search(r"\(([^)]*(?:r[ée]cup|repos|\d)[^)]*)\)", chunk, flags=re.IGNORECASE)
        rest_suffix = f" ({m_rest.group(1)})" if m_rest else ""
        base = chunk[:m_rest.start()] + chunk[m_rest.end():] if m_rest else chunk
        m_shared_x = re.search(r"(?:^|\s)[x×]\s*(\d+)\b", base, flags=re.IGNORECASE)
        m_lead_sets = re.search(r"(\d+)\s*[x×]\s*" + _DUR_TOKEN, base, flags=re.IGNORECASE)
        shared_sets = int(m_lead_sets.group(1)) if m_lead_sets else (int(m_shared_x.group(1)) if m_shared_x else 3)
        base_no_x = re.sub(r"(?:^|\s)[x×]\s*\d+\b", " ", base, flags=re.IGNORECASE).strip() if m_shared_x else base
        sep_m = re.search(r"\s*[-/]\s*(?=[^-/]*(?:oblique|lat[ée]ral))", base_no_x, flags=re.IGNORECASE)
        if sep_m:
            p1 = base_no_x[:sep_m.start()].strip()
            p2 = base_no_x[sep_m.end():].strip()
            if p1 and p2:
                if not re.search(r"\d+\s*[x×]", p1, flags=re.IGNORECASE):
                    m_d1 = re.search(_DUR_TOKEN, p1, flags=re.IGNORECASE)
                    p1 = f"Planche {shared_sets}x{m_d1.group(0)}" if m_d1 else f"Planche {shared_sets}x1'"
                if not re.search(r"\d+\s*[x×]", p2, flags=re.IGNORECASE):
                    m_d2 = re.search(_DUR_TOKEN, p2, flags=re.IGNORECASE)
                    p2 = f"Gainage latéral {shared_sets}x{m_d2.group(0)}" if m_d2 else f"Gainage latéral {shared_sets}x45s"
                return [p1 + rest_suffix, p2 + rest_suffix]

    return [chunk]


def parse_programme_text(programme: str, catalog: list[dict], fallback_nom: str = "") -> tuple[list[dict], list[str]]:
    """Traduit un texte libre Discord (lignes ou virgules) en liste d'exercices COROS.
    Retourne (exercises_spec, unmatched_lines)."""
    text = (programme or "").strip()
    if not text and fallback_nom:
        text = fallback_nom

    # Découpe en lignes ; si 1-2 lignes longues avec virgules, découpe aussi par virgule
    raw_lines = [l.strip(" •-*·\t") for l in text.splitlines() if l.strip()]
    chunks: list[str] = []
    for line in raw_lines:
        if len(raw_lines) <= 2 and "," in line and len(line) > 35:
            sub_lines = [p.strip(" •-*·\t") for p in line.split(",") if p.strip()]
        else:
            sub_lines = [line]
        for sub in sub_lines:
            chunks.extend(_split_compound_chunk(sub))

    exercises: list[dict] = []
    unmatched: list[str] = []

    rest_pattern = re.compile(
        rf"(?:\(\s*(?:r[ée]cup(?:[ée]ration)?|repos|r)?\s*=?\s*([^)]+)\)"
        rf"|(?:r[ée]cup(?:[ée]ration)?|repos|\br)\s*=?\s*({_DUR_TOKEN}))",
        flags=re.IGNORECASE,
    )
    sd_pattern = re.compile(rf"(\d+)\s*[x×]\s*({_DUR_TOKEN})", flags=re.IGNORECASE)
    sr_pattern = re.compile(r"(\d+)\s*[x×]\s*(\d+)(?:\s*-\s*(\d+))?(?:\s*reps?)?\b", flags=re.IGNORECASE)
    dur_only_pattern = re.compile(rf"({_DUR_TOKEN})", flags=re.IGNORECASE)

    for chunk in chunks:
        low = _norm(chunk)
        if not low:
            continue
        # Ignore les titres de section purement descriptifs (échauffement élastique, retour au calme, mobilité…)
        if re.match(r"^(echauffement|retour au calme|mobilite|etirements|superset|finisher)\b", low) and not re.search(r"\d+\s*[x×]", chunk.lower()):
            unmatched.append(chunk)
            continue

        work = chunk.replace("’", "'").replace("″", '"')

        # 1) Extrait repos explicite : "(récup 3')", "(1'30)", "R=1'30", "R2'30", "repos 2min"
        rest_sec = None
        for m_rest in rest_pattern.finditer(work):
            rest_raw = m_rest.group(1) or m_rest.group(2) or ""
            # Ignore les parenthèses qui contiennent un schéma séries×reps (ex: "(3x10)")
            if re.search(r"\d+\s*[x×]\s*\d+", rest_raw, flags=re.IGNORECASE):
                continue
            parsed_r = _parse_seconds(rest_raw)
            if parsed_r is not None:
                rest_sec = parsed_r
                work = (work[:m_rest.start()] + " " + work[m_rest.end():]).strip()
                break

        # 2) Extrait poids éventuel : "@60kg", "60 kg", "12.5kg"
        weight_kg = None
        m_w = re.search(r"@?\s*(\d+(?:[.,]\d+)?)\s*kg\b", work, flags=re.IGNORECASE)
        if m_w:
            try:
                weight_kg = float(m_w.group(1).replace(",", "."))
                work = (work[:m_w.start()] + " " + work[m_w.end():]).strip()
            except ValueError:
                pass

        # 3) Extrait séries × durée OU séries × reps OU durée seule OU "x4" / "x15"
        sets = None
        target_type = None
        target_value = None

        # Pattern A : 3x1'30 / 3x1min30 / 3x45s / 3x1'
        m_sd = sd_pattern.search(work)
        if m_sd:
            dur = _parse_seconds(m_sd.group(2))
            if dur:
                sets = int(m_sd.group(1))
                target_type = 2
                target_value = dur
                work = (work[:m_sd.start()] + " " + work[m_sd.end():]).strip()

        # Pattern B : 4x10 / 4x8-10 (reps)
        if target_type is None:
            m_sr = sr_pattern.search(work)
            if m_sr:
                sets = int(m_sr.group(1))
                target_type = 3
                target_value = int(m_sr.group(3) or m_sr.group(2))
                work = (work[:m_sr.start()] + " " + work[m_sr.end():]).strip()

        # Pattern C : x4 (<=6 = nb séries, ex: 'fentes unilatéral x4') ou x15 (>6 = nb reps)
        if target_type is None:
            m_xr = re.search(r"(?:^|\s)[x×]\s*(\d+)\b", work, flags=re.IGNORECASE)
            if m_xr:
                n_val = int(m_xr.group(1))
                work = (work[:m_xr.start()] + " " + work[m_xr.end():]).strip()
                if n_val <= 6:
                    sets = n_val
                else:
                    sets = 3
                    target_type = 3
                    target_value = n_val

        # Pattern D : durée seule (ex: "Gainage 1min30")
        if target_type is None:
            m_dur = dur_only_pattern.search(work)
            if m_dur:
                dur = _parse_seconds(m_dur.group(1))
                if dur:
                    sets = sets or 3
                    target_type = 2
                    target_value = dur
                    work = (work[:m_dur.start()] + " " + work[m_dur.end():]).strip()

        # Nettoie les qualificatifs courants qui n'aident pas le matching catalogue
        work_clean = re.sub(
            r"\b(?:par\s+jambe|par\s+c[oô]t[ée]|chaque\s+c[oô]t[ée]|de\s+chaque\s+c[oô]t[ée]|au\s+poids\s+du\s+corps|pdc|reps?|rep)\b",
            " ",
            work,
            flags=re.IGNORECASE,
        )
        work_clean = re.sub(r"/\s*(?:jambe|c[oô]t[ée]|bras)\b", " ", work_clean, flags=re.IGNORECASE)

        # Résolution de l'exercice dans le catalogue COROS
        cat_entry = resolve_exercise(work_clean, catalog)
        if not cat_entry:
            unmatched.append(chunk)
            continue

        code = cat_entry["codeName"]
        if sets is None:
            sets = 3
        if target_type is None:
            if code in _DURATION_CODES:
                target_type, target_value = 2, 60
            else:
                target_type, target_value = 3, 10
        if rest_sec is None:
            rest_sec = _default_rest(code)

        exercises.append({
            "origin_id": cat_entry["id"],
            "name": code,
            "display_name": cat_entry["fr_name"],
            "overview": cat_entry.get("overview") or "sid_strength_training",
            "sets": max(1, sets),
            "target_type": target_type,      # 2=secondes, 3=reps
            "target_value": max(1, target_value),
            "rest_seconds": max(0, rest_sec),
            "weight_kg": weight_kg,
        })

    return exercises, unmatched


# ── CONSTRUCTION PAYLOAD & APPELS TRAINING HUB ────────────────────────────────

def build_strength_program_payload(
    name: str,
    exercises: list[dict],
    catalog: list[dict],
    sets: int = 1,
) -> dict:
    """Construit le payload JSON d'un entraînement musculation COROS (sportType=4),
    compatible /training/program/add ET /training/schedule/update (inline)."""
    if not exercises:
        raise ValueError("Un entraînement de musculation nécessite au moins 1 exercice")

    by_id = {str(e["id"]): e for e in catalog}
    sets = max(1, int(sets))
    built = []
    total_duration = 0

    for idx, ex in enumerate(exercises, start=1):
        ex_sets = max(1, int(ex.get("sets", 1)))
        target_type = int(ex["target_type"])
        target_value = int(ex["target_value"])
        rest = int(ex.get("rest_seconds", 60))
        rest_type, rest_value = (3, 0) if rest <= 0 else (1, rest)

        w_kg = ex.get("weight_kg")
        if w_kg is not None:
            intensity_value: int | str = round(float(w_kg) * 1000)
            intensity_custom = 0
        else:
            # Poids du corps (marqueur natif COROS)
            intensity_value = ""
            intensity_custom = 1

        total_duration += ((target_value if target_type == 2 else target_value * 3) + rest) * ex_sets

        cat = by_id.get(str(ex["origin_id"]), {})
        built.append({
            "animationId": cat.get("animationId", 0),
            "exerciseKind": 0,
            "exerciseType": 2,
            "gradeSystem": 0,
            "groupId": "0",
            "hrType": 0,
            "intensityCustom": intensity_custom,
            "intensityDisplayUnit": "6",
            "intensityMultiplier": 0,
            "intensityPercent": 0,
            "intensityPercentExtend": 0,
            "intensityType": 1,
            "intensityValue": intensity_value,
            "intensityValueExtend": 0,
            "isDefaultAdd": 0,
            "isGroup": False,
            "isIntensityPercent": False,
            "muscle": cat.get("muscle") or [],
            "muscleRelevance": cat.get("muscleRelevance") or [],
            "name": ex.get("name") or cat.get("codeName") or "",
            "onsightGradeOffset": 0,
            "originId": str(ex["origin_id"]),
            "overview": ex.get("overview") or cat.get("overview") or "sid_strength_training",
            "part": cat.get("part") or [],
            "equipment": cat.get("equipment") or [],
            "packageTime": 0,
            "restType": rest_type,
            "restValue": rest_value,
            "sets": ex_sets,
            "sortNo": idx,
            "sourceId": "0",
            "sportType": 4,
            "status": 1,
            "subType": 0,
            "targetDisplayUnit": 0,
            "targetType": target_type,
            "targetValue": target_value,
        })

    total_duration *= sets
    return {
        "duration": total_duration,
        "exerciseNum": len(built),
        "exercises": built,
        "gradeSystemVersion": 0,
        "hybridTotalSets": 0,
        "name": name[:80],
        "overview": "",
        "poolLength": 0,
        "poolLengthId": 0,
        "poolLengthUnit": 0,
        "referExercise": {"gradeSystem": 0, "hrType": 0, "intensityType": 0, "valueType": 1},
        "sets": sets,
        "sourceUrl": "",
        "sportType": 4,
        "subType": 65535,
        "totalSets": sum(e["sets"] for e in built) * sets,
        "trainingLoad": 0,
        "type": 0,
        "videoCoverUrl": "",
        "videoUrl": "",
    }


def _fetch_schedule_day(happen_day: str) -> dict:
    body = _request(
        "GET", "/training/schedule/query",
        params={"startDate": happen_day, "endDate": happen_day},
    )
    return body.get("data") or {}


def delete_scheduled_entity(entity_id: str, plan_id: str, plan_program_id: str) -> dict:
    """Supprime une séance planifiée précise du calendrier COROS (status=3, 1 par appel)."""
    return _request(
        "POST",
        "/training/schedule/update",
        json_body={
            "entities": [],
            "programs": [],
            "versionObjects": [{
                "id": str(entity_id),
                "planId": str(plan_id),
                "planProgramId": str(plan_program_id),
                "status": 3,
            }],
            "pbVersion": 2,
        },
    )


def deduplicate_running_schedule(
    start_iso: str,
    end_iso: str,
    double_dates: set[str] | None = None,
) -> list[dict]:
    """Filet de sécurité anti-doublon sur le calendrier COROS (course sportType=1 uniquement ;
    ne touche JAMAIS la musculation sportType=4 ni les jours marqués Double=Oui).
    Si >1 séance course existe le même jour :
      - créées à <15 min d'intervalle (double run concurrent) -> conserve la 1re (plus propre),
      - créées plus tard (modification du coach) -> conserve la plus récente."""
    double_dates = double_dates or set()
    start_day = date.fromisoformat(start_iso).strftime("%Y%m%d")
    end_day = date.fromisoformat(end_iso).strftime("%Y%m%d")
    body = _request(
        "GET",
        "/training/schedule/query",
        params={"startDate": start_day, "endDate": end_day},
    )
    data = body.get("data") or {}
    plan_id = str(data.get("id") or "")
    if not plan_id:
        return []
    progs_by_idp = {str(p.get("idInPlan")): p for p in (data.get("programs") or [])}

    runs_by_day: dict[str, list[tuple[dict, dict]]] = {}
    for ent in (data.get("entities") or []):
        idp = str(ent.get("idInPlan") or "")
        prog = progs_by_idp.get(idp) or {}
        if _to_int(prog.get("sportType"), 0) != 1:
            continue
        day_s = str(ent.get("happenDay") or "")
        if len(day_s) != 8:
            continue
        d_iso = f"{day_s[:4]}-{day_s[4:6]}-{day_s[6:8]}"
        if d_iso in double_dates:
            continue
        runs_by_day.setdefault(d_iso, []).append((ent, prog))

    removed: list[dict] = []
    for d_iso, items in sorted(runs_by_day.items()):
        if len(items) <= 1:
            continue
        # Tri par idInPlan croissant (ordre chronologique de création)
        items.sort(key=lambda pair: _to_int(pair[0].get("idInPlan"), 0))
        ts_first = _to_int(items[0][1].get("createTimestamp"), 0)
        ts_last = _to_int(items[-1][1].get("createTimestamp"), 0)
        # Double run quasi-simultané (<15 min) : garde la 1re ; sinon (modif ultérieure) garde la dernière
        keeper = items[0] if (ts_first and ts_last and abs(ts_last - ts_first) <= 900) else items[-1]
        keeper_eid = str(keeper[0].get("id") or "")
        for ent, prog in items:
            eid = str(ent.get("id") or "")
            if not eid or eid == keeper_eid:
                continue
            try:
                delete_scheduled_entity(eid, plan_id, str(ent.get("planProgramId") or ""))
                removed.append({
                    "date": d_iso,
                    "id_in_plan": str(ent.get("idInPlan") or ""),
                    "name": str(prog.get("name") or ""),
                })
            except Exception as e:
                print(f"⚠️ Suppression doublon COROS {d_iso} ({ent.get('idInPlan')}) : {e}")
    return removed


def _post_schedule_inline(program: dict, date_iso: str, verify: bool = False) -> dict:
    """Planifie un entraînement inline à date_iso SANS JAMAIS toucher les autres
    séances déjà planifiées ce jour-là (multi-activité safe : calcule maxIdInPlan + 1
    et sortNoInSchedule = nb_seances_du_jour + 1)."""
    happen_day = date.fromisoformat(date_iso).strftime("%Y%m%d")
    pre_data = _fetch_schedule_day(happen_day)

    try:
        id_in_plan = int(pre_data.get("maxIdInPlan", 0)) + 1
    except (TypeError, ValueError):
        id_in_plan = 1

    existing_same_day = [
        e for e in (pre_data.get("entities") or [])
        if str(e.get("happenDay", "")) == happen_day
    ]
    sort_no = max([int(e.get("sortNoInSchedule", 0) or 0) for e in existing_same_day], default=0) + 1

    program_with_id = {**program, "idInPlan": id_in_plan}
    payload = {
        "entities": [{
            "happenDay": happen_day,
            "idInPlan": id_in_plan,
            "sortNoInSchedule": sort_no,
        }],
        "programs": [program_with_id],
        "versionObjects": [{"id": id_in_plan, "status": 1}],
        "pbVersion": 2,
    }
    _request("POST", "/training/schedule/update", json_body=payload)

    res = {
        "happen_day": happen_day,
        "id_in_plan": str(id_in_plan),
        "plan_id": str(pre_data.get("id", "")),
        "plan_program_id": "",
        "entity_id": "",
        "existing_same_day_count": len(existing_same_day),
    }
    if verify:
        try:
            post_data = _fetch_schedule_day(happen_day)
            for ent in (post_data.get("entities") or []):
                if str(ent.get("idInPlan", "")) == str(id_in_plan):
                    res["plan_id"] = str(post_data.get("id", ""))
                    res["plan_program_id"] = str(ent.get("planProgramId", ""))
                    res["entity_id"] = str(ent.get("id", ""))
                    break
        except Exception:
            pass
    return res


def list_strength_library(force: bool = False) -> list[dict]:
    """Liste les modèles de musculation (sportType=4) dans la bibliothèque COROS (cache 10 min)."""
    global _library_cache, _library_loaded_at
    if not force and _library_cache is not None and (time.monotonic() - _library_loaded_at < _LIBRARY_TTL):
        return _library_cache
    body = _request(
        "POST", "/training/program/query",
        json_body={"name": "", "supportRestExercise": 1, "startNo": 0, "limitSize": 50, "sportType": 4},
    )
    items = body.get("data") or []
    res = [
        {"workout_id": str(w.get("id", "")), "nom": str(w.get("name", "")).strip(), "sport": "Strength", "_raw": w}
        for w in items if w.get("id") and w.get("name")
    ]
    _library_cache = res
    _library_loaded_at = time.monotonic()
    return res


def save_strength_workout_template(name: str, exercises: list[dict], catalog: list[dict] | None = None) -> str:
    """Enregistre un modèle de musculation réutilisable dans la bibliothèque COROS."""
    global _library_loaded_at
    cat = catalog if catalog is not None else load_strength_catalog()
    payload = build_strength_program_payload(name, exercises, cat)
    body = _request("POST", "/training/program/add", json_body=payload)
    _library_loaded_at = 0.0
    data = body.get("data")
    if isinstance(data, dict):
        return str(data.get("id") or "")
    return str(data or "")


def schedule_library_workout(workout_id: str, date_iso: str) -> dict:
    """Planifie un modèle existant de la bibliothèque COROS à `date_iso` (multi-activité safe)."""
    lib = list_strength_library()
    found = next((w["_raw"] for w in lib if w["workout_id"] == str(workout_id)), None)
    if not found:
        lib = list_strength_library(force=True)
        found = next((w["_raw"] for w in lib if w["workout_id"] == str(workout_id)), None)
    if not found:
        raise ValueError(f"Modèle COROS {workout_id} introuvable dans la bibliothèque")
    return _post_schedule_inline(found, date_iso)


def schedule_custom_strength_workout(
    name: str,
    programme_text: str,
    date_iso: str,
    *,
    on_progress=None,
) -> dict:
    """Parse un programme texte libre Discord (IA Gemini 4 Neon HIGH prioritaire, puis parseur
    regex amélioré en secours), le traduit en exercices COROS exacts et le planifie
    directement sur le calendrier COROS à `date_iso` (sans écraser la course)."""
    def _emit(done: str | None, nxt: str):
        if on_progress:
            try:
                on_progress(done, nxt)
            except Exception:
                pass

    catalog = load_strength_catalog()
    exercises: list[dict] = []
    unmatched: list[str] = []

    if gemini_assistant and gemini_assistant.est_configure():
        _emit(None, "1/3 — Analyse de tes exercices via Gemini 4 Neon (10–25 s)…")
        try:
            parsed_ai = gemini_assistant.parser_programme_muscu(name, programme_text, catalog)
            if parsed_ai and parsed_ai[0]:
                exercises, unmatched = parsed_ai
        except Exception as e:
            print(f"⚠️ Parseur IA muscu ignoré (repli regex) : {e}")

    if not exercises:
        exercises, unmatched = parse_programme_text(programme_text, catalog, fallback_nom=name)

    if not exercises:
        raise ValueError(
            "Aucun exercice reconnu dans le programme (essaie ex: 'Gainage 3x1'30, DC 4x10, Tractions 3x8, Fentes 4x10')."
        )
    _emit(f"1/3 — {len(exercises)} exercice(s) identifié(s)", "2/3 — Envoi sur ton calendrier COROS…")
    program = build_strength_program_payload(name or "Musculation", exercises, catalog)
    sched = _post_schedule_inline(program, date_iso)
    _emit("2/3 — Séance créée sur COROS", "3/3 — Enregistrement dans le tableur…")
    return {
        **sched,
        "name": name or "Musculation",
        "exercises": exercises,
        "unmatched": unmatched,
    }


def format_exercises_summary(exercises: list[dict]) -> str:
    """Format compact lisible des exercices poussés sur la montre."""
    lines = []
    for ex in exercises:
        if ex["target_type"] == 2:
            sec = ex["target_value"]
            target_s = f"{sec // 60}'{sec % 60:02d}" if sec >= 60 else f"{sec}s"
        else:
            target_s = f"{ex['target_value']} reps"
        w = f" @ {ex['weight_kg']:g}kg" if ex.get("weight_kg") is not None else ""
        r = f" (R={ex['rest_seconds']}s)" if ex.get("rest_seconds") else ""
        lines.append(f"• {ex['display_name']} : **{ex['sets']} × {target_s}**{w}{r}")
    return "\n".join(lines)


# ── LES 4 MODÈLES DE BASE DE LOYS (EXTRACTION HISTORIQUE DONNÉES LOYS) ────────
STARTER_TEMPLATES: list[tuple[str, str]] = [
    (
        "Full Body Coureur",
        "Planche 3x1'30 (45s)\nGainage latéral 3x1'30 (30s)\nDéveloppé couché 3x10 (2'30)\n"
        "Pompes 2x15 (60s)\nTractions 3x8 (2')\nFentes haltères 4x10 (1'30)\n"
        "Mollets debout 4x15 (60s)\nCurl barre 2x10 (60s)\nCrunch 2x20 (45s)",
    ),
    (
        "Renfo Jambes & Gainage",
        "Planche 3x1'15 (45s)\nGainage latéral 3x1' (30s)\nFentes haltères 4x10 (1'30)\n"
        "Squat kettlebell 3x10 (1'30)\nSoulevé de terre 2x10 (1'30)\nHip thrust 3x12 (60s)\n"
        "Mollets debout 4x15 (60s)\nCrunch 2x15 (45s)\nRelevé de jambes 2x15 (45s)\nSuperman 2x15 (45s)",
    ),
    (
        "Haut du Corps",
        "Développé couché 4x10 (3')\nTractions 3x6 (2'30)\nTractions australiennes 2x10 (1'30)\n"
        "Pompes 3x12 (1'30)\nCurl haltères 3x10 (60s)\nPompes diamant 2x10 (60s)\n"
        "Planche 3x1' (45s)\nCrunch 2x20 (45s)\nSuperman 2x15 (45s)",
    ),
    (
        "Express Renfo & Gainage (20 min)",
        "Planche 3x1'15 (30s)\nGainage latéral 2x1' (30s)\nPompes 3x15 (60s)\n"
        "Fentes haltères 3x10 (60s)\nMollets debout 3x15 (45s)\nCrunch 2x15 (30s)\nSuperman 2x15 (30s)",
    ),
]


def ensure_starter_templates() -> list[dict]:
    """Crée les 4 modèles de base dans la bibliothèque COROS s'ils n'y sont pas déjà."""
    catalog = load_strength_catalog()
    existing = list_strength_library()
    existing_names = {_norm(w["nom"]) for w in existing}
    created = []
    for nom, prog in STARTER_TEMPLATES:
        if _norm(nom) in existing_names:
            continue
        exs, _ = parse_programme_text(prog, catalog, fallback_nom=nom)
        wid = save_strength_workout_template(nom, exs, catalog)
        created.append({"workout_id": wid, "nom": nom, "exercises_count": len(exs)})
    return created


# ── LECTURE DIRECTE DES ACTIVITÉS COROS (SYNCHRO INSTANTANÉE DISCORD) ─────────

RUNNING_SPORT_TYPES = {100, 101, 102, 103}
STRENGTH_SPORT_TYPES = {400, 401, 402, 9901, 9902}


def _to_float(val, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _to_int(val, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(round(float(val)))
    except (TypeError, ValueError):
        return default


def _normalize_distance_m(raw_dist: float, duration_sec: float) -> float:
    """Normalise une distance COROS en mètres (l'API renvoie parfois des cm
    dans les laps/détails et des m dans la liste ; > 20 m/s = impossible en course)."""
    if raw_dist <= 0:
        return 0.0
    if duration_sec > 0 and (raw_dist / duration_sec) > 20.0:
        return raw_dist / 100.0
    if duration_sec <= 0 and raw_dist >= 100000:
        return raw_dist / 100.0
    return raw_dist


def _fmt_duration(sec: float) -> str:
    s = max(0, int(round(sec)))
    if s >= 3600:
        h, rem = divmod(s, 3600)
        m, ss = divmod(rem, 60)
        return f"{h}h{m:02d}'{ss:02d}"
    if s >= 60:
        m, ss = divmod(s, 60)
        return f"{m}'{ss:02d}"
    return f"{s}''"


def _fmt_pace(sec_per_km: float) -> str:
    if not sec_per_km or sec_per_km < 90 or sec_per_km > 1800:
        return ""
    s = int(round(sec_per_km))
    m, ss = divmod(s, 60)
    return f"{m}'{ss:02d}/km"


def _date_int_to_iso(raw_date) -> str:
    s = re.sub(r"\D", "", str(raw_date or ""))
    if len(s) == 8:
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return ""


def list_activities(start_iso: str, end_iso: str | None = None) -> list[dict]:
    """Récupère la liste des activités COROS enregistrées entre start_iso et end_iso (inclus)."""
    end_iso = end_iso or start_iso
    start_day = date.fromisoformat(start_iso).strftime("%Y%m%d")
    end_day = date.fromisoformat(end_iso).strftime("%Y%m%d")
    body = _request(
        "GET",
        "/activity/query",
        params={
            "size": 30,
            "pageNumber": 1,
            "startDay": start_day,
            "endDay": end_day,
            "modeList": "",
        },
    )
    data = body.get("data") or {}
    raw_list = data.get("dataList") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    activities = []
    for item in raw_list or []:
        cid = str(item.get("labelId") or item.get("id") or "").strip()
        if not cid:
            continue
        sport_type = _to_int(item.get("sportType"), 0)
        d_iso = _date_int_to_iso(item.get("date"))
        dur_sec = _to_float(item.get("workoutTime")) or _to_float(item.get("totalTime"))
        dist_m = _normalize_distance_m(_to_float(item.get("distance")), dur_sec)
        km = round(dist_m / 1000.0, 2) if dist_m > 0 else 0.0
        avg_pace = (dur_sec / (dist_m / 1000.0)) if dist_m >= 50 and dur_sec > 0 else 0.0
        if not avg_pace:
            cand_p = _to_float(item.get("avgSpeed"))
            if 120 <= cand_p <= 1500:
                avg_pace = cand_p
        elev = _to_float(item.get("ascent")) or _to_float(item.get("elevGain")) or _to_float(item.get("totalElevationGain"))
        activities.append({
            "coros_id": cid,
            "date": d_iso,
            "sport_type": sport_type,
            "is_running": sport_type in RUNNING_SPORT_TYPES,
            "is_strength": sport_type in STRENGTH_SPORT_TYPES,
            "name": str(item.get("name") or "").strip(),
            "duration_sec": dur_sec,
            "distance_m": dist_m,
            "km": km,
            "avg_pace_sec": avg_pace,
            "avg_hr": _to_int(item.get("avgHr")),
            "max_hr": _to_int(item.get("maxHr")),
            "training_load": _to_int(item.get("trainingLoad")),
            "elev_gain": round(elev) if elev > 0 else 0,
        })
    return activities


def get_activity_detail(label_id: str, sport_type: int) -> dict:
    """Récupère les métriques détaillées + laps d'une activité COROS (best-effort)."""
    params = {
        "labelId": str(label_id),
        "sportType": int(sport_type),
        "screenW": 1440,
        "screenH": 900,
    }
    try:
        body = _request("POST", "/activity/detail/query", params=params)
    except Exception:
        body = _request("GET", "/activity/detail/query", params=params)
    data = body.get("data") or {}
    if not isinstance(data, dict):
        return {"summary": {}, "laps": [], "lap_group_type": None}

    summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
    raw_groups = data.get("lapList") or data.get("lapGroups") or []
    chosen_group = None
    if isinstance(raw_groups, list):
        # Priorité : laps manuels / structurés (type 2), sinon auto-laps 1 km (type 10), sinon autre non-global
        for wanted_type in (2, 10):
            for grp in raw_groups:
                if isinstance(grp, dict) and _to_int(grp.get("type"), -99) == wanted_type:
                    items = grp.get("lapItemList") or grp.get("laps") or []
                    if items:
                        chosen_group = grp
                        break
            if chosen_group:
                break
        if chosen_group is None:
            for grp in raw_groups:
                if isinstance(grp, dict) and _to_int(grp.get("type"), -1) != -1:
                    items = grp.get("lapItemList") or grp.get("laps") or []
                    if items:
                        chosen_group = grp
                        break

    raw_laps = (chosen_group.get("lapItemList") or chosen_group.get("laps") or []) if chosen_group else []
    grp_type = _to_int(chosen_group.get("type"), 0) if chosen_group else None

    # Normalisation temps et distance sur l'ensemble du groupe de laps
    # (évite toute erreur sur une récup passive quasi immobile de quelques mètres)
    sum_dur = _to_float(summary.get("workoutTime")) or _to_float(summary.get("totalTime"))
    raw_times = [_to_float(l.get("time") or l.get("duration") or l.get("totalTime")) for l in raw_laps if isinstance(l, dict)]
    time_div = 100.0 if (sum_dur > 0 and raw_times and sum(raw_times) > sum_dur * 15) else 1.0
    total_lap_time = sum(raw_times) / time_div if raw_times else 0.0
    raw_dists = [_to_float(l.get("distance")) for l in raw_laps if isinstance(l, dict)]
    total_raw_dist = sum(raw_dists)
    dist_div = 100.0 if (
        (total_lap_time > 0 and (total_raw_dist / total_lap_time) > 20.0)
        or (total_lap_time <= 0 and total_raw_dist >= 100000)
    ) else 1.0

    laps = []
    for idx, l in enumerate(raw_laps, start=1):
        if not isinstance(l, dict):
            continue
        t_sec = (_to_float(l.get("time") or l.get("duration") or l.get("totalTime"))) / time_div
        d_m = _to_float(l.get("distance")) / dist_div
        if t_sec <= 0 and d_m <= 0:
            continue
        pace = _to_float(l.get("avgPace"))
        if pace <= 0 or pace > 1800:
            pace = (t_sec / (d_m / 1000.0)) if d_m >= 20 and t_sec > 0 else 0.0
        laps.append({
            "index": _to_int(l.get("lapIndex"), idx),
            "distance_m": round(d_m, 1),
            "time_sec": round(t_sec, 1),
            "avg_pace_sec": round(pace, 1) if pace else 0.0,
            "avg_hr": _to_int(l.get("avgHr")),
            "max_hr": _to_int(l.get("maxHr")),
        })

    return {
        "summary": {
            "duration_sec": sum_dur,
            "distance_m": _normalize_distance_m(_to_float(summary.get("distance")), sum_dur) if summary.get("distance") else 0.0,
            "avg_hr": _to_int(summary.get("avgHr")),
            "max_hr": _to_int(summary.get("maxHr")),
            "training_load": _to_int(summary.get("trainingLoad")),
            "elev_gain": round(_to_float(summary.get("elevGain") or summary.get("ascent") or summary.get("totalElevationGain"))),
        },
        "laps": laps,
        "lap_group_type": grp_type,
    }


def merge_activity_with_detail(activity: dict, detail: dict | None) -> dict:
    """Fusionne les champs de /activity/query avec ceux plus précis de /activity/detail/query."""
    merged = dict(activity)
    if not detail:
        merged["laps"] = []
        merged["lap_group_type"] = None
        return merged
    s = detail.get("summary") or {}
    if not merged.get("training_load") and s.get("training_load"):
        merged["training_load"] = s["training_load"]
    if not merged.get("avg_hr") and s.get("avg_hr"):
        merged["avg_hr"] = s["avg_hr"]
    if not merged.get("max_hr") and s.get("max_hr"):
        merged["max_hr"] = s["max_hr"]
    if not merged.get("elev_gain") and s.get("elev_gain"):
        merged["elev_gain"] = s["elev_gain"]
    if not merged.get("distance_m") and s.get("distance_m"):
        merged["distance_m"] = s["distance_m"]
        merged["km"] = round(s["distance_m"] / 1000.0, 2)
    merged["laps"] = detail.get("laps") or []
    merged["lap_group_type"] = detail.get("lap_group_type")
    return merged


def format_running_activity_fallback(activity: dict) -> tuple[str, str]:
    """Formate proprement une sortie course (summary Sheet, discord_preview) sans LLM."""
    nom = (activity.get("name") or "Course").strip()
    dur = _fmt_duration(activity.get("duration_sec", 0))
    km = activity.get("km", 0)
    km_s = f"{km:.2f}".rstrip("0").rstrip(".") if km else "0"
    pace = _fmt_pace(activity.get("avg_pace_sec", 0))
    avg_hr = activity.get("avg_hr", 0)
    max_hr = activity.get("max_hr", 0)
    elev = activity.get("elev_gain", 0)

    meta = []
    if pace:
        meta.append(pace)
    if avg_hr:
        hr_s = f"FC moy {avg_hr} bpm" + (f" (max {max_hr})" if max_hr and max_hr > avg_hr else "")
        meta.append(hr_s)
    if elev and elev >= 10:
        meta.append(f"D+ {elev} m")
    meta_str = " · ".join(meta)

    header = f"⌚ COROS — {nom} {dur} : {km_s} km" + (f" ({meta_str})" if meta_str else "")
    preview_header = f"{nom} · {dur}" + (f" · {meta_str}" if meta_str else "")

    laps = activity.get("laps") or []
    is_auto_km = (activity.get("lap_group_type") == 10) or (
        len(laps) >= 2 and all(850 <= l["distance_m"] <= 1150 for l in laps[:-1])
    )

    lap_lines = []
    if len(laps) > 1:
        for i, lap in enumerate(laps[:28], start=1):
            lp = _fmt_pace(lap.get("avg_pace_sec", 0))
            lhr = f" - FC {lap['avg_hr']}" if lap.get("avg_hr") else ""
            if is_auto_km:
                d_km = lap["distance_m"] / 1000.0
                if i == len(laps) and d_km < 0.95:
                    tag = f"km {i} ({d_km:.2f} km)"
                else:
                    tag = f"km {i}"
                lap_lines.append(f"{tag} : {lp or _fmt_duration(lap['time_sec'])}{lhr}")
            else:
                d_m = lap["distance_m"]
                d_txt = f"{d_m/1000:.2f} km" if d_m >= 1000 else f"{int(round(d_m))} m"
                t_txt = _fmt_duration(lap["time_sec"])
                lap_lines.append(f"Phase {i} ({d_txt} · {t_txt}) : {lp or '-'}{lhr}")

    summary = header + ("\n" + "\n".join(lap_lines) if lap_lines else "")
    discord_preview = preview_header + ("\n" + "\n".join(lap_lines) if lap_lines else "")
    return summary, discord_preview


def format_strength_activity(activity: dict) -> tuple[str, str]:
    """Formate proprement une séance de musculation COROS (summary Sheet, discord_preview)."""
    nom = (activity.get("name") or "Musculation").strip()
    dur = _fmt_duration(activity.get("duration_sec", 0))
    avg_hr = activity.get("avg_hr", 0)
    max_hr = activity.get("max_hr", 0)
    parts = [dur]
    if avg_hr:
        parts.append(f"FC moy {avg_hr} bpm" + (f" (max {max_hr})" if max_hr and max_hr > avg_hr else ""))
    detail_s = " · ".join(p for p in parts if p)
    summary = f"💪 COROS Muscu — {nom} : {detail_s}" if detail_s else f"💪 COROS Muscu — {nom}"
    preview = f"{nom} · {detail_s}" if detail_s else nom
    return summary, preview
