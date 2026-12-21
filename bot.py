"""
bot.py - Bot Discord "Road to sub 38"
  !seance                  → séance du jour avec boutons (instantané, cache du jour)
  !seance semaine          → récap de toutes les séances de la semaine (lun→dim)
  !programme <date> : <s>  → modifie le planning
  !claude <demande>        → modification IA du sheet (langage naturel)
  Bouton ✅                → modale ressentis + km
  Bouton ❌                → séance non réalisée
  2h00 quotidien           → séance du jour + note du coach + boutons de validation
                             (jour de repos → propose une séance à saisir :
                              muscu ou course à pied)
  2h00 le lundi            → en plus, juste avant : bloc de la semaine à venir,
                             toutes les séances jour par jour (lun→dim)
  toutes les 30 min        → prévient si le coach modifie la journée après 2h00 (jusqu'à minuit)
  21h05 quotidien          → dernier rappel si séance non renseignée (ou msg neutre
                             avec boutons si repos) ; la journée reste ouverte
  après minuit             → les boutons d'un message écrivent toujours dans SA
                             journée : un oubli de la veille se rattrape depuis
                             son message, cf. jour_du_message()
  21h00 dimanche           → résumé hebdomadaire + graphique Strava-like

Le suivi du second athlète (Enzo, musculation) vit dans enzo.py : autre classeur,
autres colonnes, custom_id préfixés, aucun croisement possible avec cette feuille.

La note du coach (colonne « Notes Nico ») accompagne la séance partout où celle-ci
est affichée, plutôt que dans un message séparé.
"""

import os, re, json, asyncio, io, datetime, time, threading, concurrent.futures
from datetime import date
from zoneinfo import ZoneInfo

import requests
import discord
from discord.ext import commands, tasks
from discord import ui
from google.oauth2 import service_account
from google.auth.transport.requests import Request as GoogleAuthRequest
from googleapiclient.discovery import build

try:
    import enzo                      # suivi du second athlete, module independant
except Exception as _e:              # pragma: no cover
    enzo = None
    print(f"⚠️ Module enzo indisponible : {_e}")

try:
    import coros_strength_api as coros_api   # envoi direct API COROS Training Hub (musculation)
except Exception as _e:                      # pragma: no cover
    coros_api = None
    print(f"⚠️ Module coros_strength_api indisponible : {_e}")

try:
    import gemini_assistant                  # traitement instantané !claude / !gemini (Gemini 4 Neon HIGH)
except Exception as _e:                      # pragma: no cover
    gemini_assistant = None
    print(f"⚠️ Module gemini_assistant indisponible : {_e}")

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# ── CONFIG ────────────────────────────────────────────────────────────────────
DISCORD_BOT_TOKEN  = os.environ["DISCORD_BOT_TOKEN"]
DISCORD_CHANNEL_ID = int(os.environ["DISCORD_CHANNEL_ID"])
DISCORD_USER_ID    = int(os.environ["DISCORD_USER_ID"])
SPREADSHEET_ID     = os.environ["SPREADSHEET_ID"]
SHEET_NAME         = "Données Loys"  # NE JAMAIS toucher à "Données Nico" (ni données, ni mise en forme, ni repli)
FORBIDDEN_SHEETS   = frozenset({"données nico", "donnees nico", "données solène", "donnees solene"})


def _assert_sheet_allowed(sheet_title: str) -> None:
    """Verrou absolu : interdit toute lecture/écriture/mise en forme sur Données Nico ou Données Solène."""
    if (sheet_title or "").strip().lower() in FORBIDDEN_SHEETS:
        raise PermissionError(f"Accès interdit à l'onglet protégé : {sheet_title!r}")


_assert_sheet_allowed(SHEET_NAME)
SA_JSON            = os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]

# Déclenchement immédiat (API trigger) de la routine cloud Claude Code pour
# pousser une séance muscu / synchroniser COROS sans attendre le prochain cron.
CLAUDE_ROUTINE_FIRE_URL = os.environ.get(
    "CLAUDE_ROUTINE_FIRE_URL",
    "https://api.anthropic.com/v1/claude_code/routines/trig_01BZnoPyeS64T9x7ajAvpdZD/fire",
).strip()
CLAUDE_ROUTINE_TOKEN = os.environ.get("CLAUDE_ROUTINE_TOKEN", "").strip()
CLAUDE_ROUTINE_BETA  = os.environ.get(
    "CLAUDE_ROUTINE_BETA", "experimental-cc-routine-2026-04-01"
).strip()

PARIS = ZoneInfo("Europe/Paris")
UTC   = ZoneInfo("UTC")

def aujourdhui() -> date:
    """Le jour vécu à Paris, pas celui du serveur. Railway tourne en UTC : entre
    minuit et 2h du matin, date.today() renverrait encore la veille."""
    return datetime.datetime.now(PARIS).date()

# Disposition « Données Loys » : A=date B=jour C=séance … F=ressentis
# G="Notes Nico" (colonne du COACH : NE JAMAIS écrire) H=km_journee I=km_semaine
COL_DATE       = 0   # A
COL_JOUR       = 1   # B
COL_SEANCE     = 2   # C
COL_DOUBLE     = 3   # D : Double (Oui/Non)
COL_TYPE       = 4   # E : type de séance (déduit de C si vide ; coach prioritaire)
COL_RESSENTIS  = 5   # F
COL_NOTES_NICO = 6   # G : coach, lecture seule
COL_KM_JOUR    = 7   # H : fallback ; la vraie colonne est résolue par km_jour_col()

JOURS_FR = {
    "Monday":"Lundi","Tuesday":"Mardi","Wednesday":"Mercredi",
    "Thursday":"Jeudi","Friday":"Vendredi","Saturday":"Samedi","Sunday":"Dimanche"
}
MOIS_FR = {
    "janvier":1,"février":2,"mars":3,"avril":4,"mai":5,"juin":6,
    "juillet":7,"août":8,"septembre":9,"octobre":10,"novembre":11,"décembre":12
}
MOIS_ABBR = {
    1:"JAN",2:"FÉV",3:"MAR",4:"AVR",5:"MAI",6:"JUIN",
    7:"JUI",8:"AOÛ",9:"SEP",10:"OCT",11:"NOV",12:"DÉC"
}

# ── GOOGLE SHEETS (CLIENT MIS EN CACHE THREAD-LOCAL + BATCHGET + CACHE TTL) ──
_http = requests.Session()
_sheets_creds = None
_sheets_creds_lock = threading.Lock()
_sheets_tls = threading.local()
_known_tabs: set[str] = set()

_CACHE_TTL = 45.0   # secondes : évite les lectures redondantes, invalidé à chaque écriture
_rows_cache: tuple[float, list] | None = None
_muscu_cache: tuple[float, dict[str, dict]] | None = None
_coros_log_cache: tuple[float, list] | None = None
_biblio_cache: tuple[float, list[dict]] | None = None
_cache_lock = threading.Lock()


def _get_sheets_creds():
    """Retourne des credentials Google Service Account partagés et rafraîchis sous verrou."""
    global _sheets_creds
    with _sheets_creds_lock:
        if _sheets_creds is None:
            _sheets_creds = service_account.Credentials.from_service_account_info(
                json.loads(SA_JSON), scopes=["https://www.googleapis.com/auth/spreadsheets"]
            )
        if not _sheets_creds.valid:
            _sheets_creds.refresh(GoogleAuthRequest(session=_http))
        return _sheets_creds


def sheets_svc():
    """Service Sheets v4 réutilisé par thread (évite rebuild + handshake OAuth2 à chaque appel)."""
    creds = _get_sheets_creds()
    svc = getattr(_sheets_tls, "svc", None)
    if svc is None:
        svc = build("sheets", "v4", credentials=creds, cache_discovery=False)
        _sheets_tls.svc = svc
    return svc


def _invalidate_rows_cache():
    global _rows_cache
    with _cache_lock:
        _rows_cache = None


def _invalidate_muscu_cache():
    global _muscu_cache
    with _cache_lock:
        _muscu_cache = None


def _invalidate_coros_log_cache():
    global _coros_log_cache
    with _cache_lock:
        _coros_log_cache = None


def _invalidate_biblio_cache():
    global _biblio_cache
    with _cache_lock:
        _biblio_cache = None


def _parse_muscu_rows(rows: list[list[str]]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for i, r in enumerate(rows[1:], start=2):
        if not r or not r[0].strip():
            continue
        g = lambda idx: r[idx].strip() if len(r) > idx else ""
        out[g(0)] = {
            "row_num": i,
            "date": g(0),
            "nom": g(1),
            "programme": g(2),
            "coros_workout_id": g(3),
            "statut_coros": g(4),
            "statut_seance": g(5),
            "ressentis": g(6),
            "charge_coros": g(7),
            "timestamp": g(8),
        }
    return out


def batch_get_tabs(ranges: list[str]) -> list[list[list[str]]]:
    """Lit plusieurs onglets Google Sheets en UN seul aller-retour HTTP (~0.3 s)."""
    res = sheets_svc().spreadsheets().values().batchGet(
        spreadsheetId=SPREADSHEET_ID,
        ranges=ranges,
    ).execute()
    vrs = res.get("valueRanges", [])
    return [vr.get("values", []) for vr in vrs]


def get_rows_and_muscu(fresh: bool = True) -> tuple[list, dict[str, dict]]:
    """Lit « Données Loys » + « Musculation » en un seul batchGet et alimente le cache."""
    global _rows_cache, _muscu_cache
    now = time.monotonic()
    if not fresh:
        with _cache_lock:
            if (_rows_cache and now - _rows_cache[0] < _CACHE_TTL
                    and _muscu_cache and now - _muscu_cache[0] < _CACHE_TTL):
                return _rows_cache[1], _muscu_cache[1]
    try:
        vals = batch_get_tabs([f"'{SHEET_NAME}'!A:K", f"'{MUSCU_SHEET}'!A:I"])
        rows = vals[0] if len(vals) > 0 else []
        m_rows = vals[1] if len(vals) > 1 else []
        muscu_map = _parse_muscu_rows(m_rows)
    except Exception:
        rows = get_rows(fresh=True)
        muscu_map = get_muscu_by_date(fresh=True)
        return rows, muscu_map
    now = time.monotonic()
    with _cache_lock:
        _rows_cache = (now, rows)
        _muscu_cache = (now, muscu_map)
    return rows, muscu_map


def _get_cached_rows_instant():
    """Renvoie le cache en mémoire de Données Loys s'il est encore frais (0 ms, sans HTTP)."""
    with _cache_lock:
        if _rows_cache and time.monotonic() - _rows_cache[0] < _CACHE_TTL:
            return _rows_cache[1]
    return None


def _get_cached_muscu_instant():
    """Renvoie le cache en mémoire de Musculation s'il est encore frais (0 ms, sans HTTP)."""
    with _cache_lock:
        if _muscu_cache and time.monotonic() - _muscu_cache[0] < _CACHE_TTL:
            return _muscu_cache[1]
    return None


def get_rows(fresh: bool = False):
    global _rows_cache
    now = time.monotonic()
    if not fresh:
        with _cache_lock:
            if _rows_cache and now - _rows_cache[0] < _CACHE_TTL:
                return _rows_cache[1]
    r = sheets_svc().spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID, range=f"'{SHEET_NAME}'!A:K").execute()
    rows = r.get("values", [])
    with _cache_lock:
        _rows_cache = (time.monotonic(), rows)
    return rows

def find_row(rows, d):
    for i, r in enumerate(rows):
        if r and r[0].strip() == d: return i
    return None

# FR jour → numéro de weekday (0 = lundi) pour reconstruire les dates manquantes.
JOUR_TO_WD = {"lundi":0,"mardi":1,"mercredi":2,"jeudi":3,
              "vendredi":4,"samedi":5,"dimanche":6}

def _row_set(row, col, val):
    while len(row) <= col: row.append("")
    row[col] = val

def seance_type(seance: str) -> str:
    """Déduit le « Type séance » (col E) depuis le libellé de la séance (col C).
    Vocabulaire aligné sur le coach (Footing / Repos) + types évidents."""
    t = (seance or "").strip().lower()
    if not t:
        return ""
    if "renfo" in t or "muscu" in t:
        return "Renfo"
    if "mobilit" in t:
        return "Mobilité"
    if t.startswith("repos"):
        return "Repos"
    return "Footing"   # toute séance de course (footing, gammes, fractionné, côtes…)

def backfill_types(rows, persist: bool = True) -> int:
    """Remplit la colonne E (Type séance) VIDE à partir de la séance (col C).
    Ne touche JAMAIS une cellule E déjà remplie (le coach reste prioritaire).
    Modifie `rows` en place ; renvoie le nombre de cellules complétées."""
    filled = 0
    for i, row in enumerate(rows):
        if i == 0 or not row:
            continue
        seance = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else ""
        if not seance:
            continue
        cur = row[COL_TYPE].strip() if len(row) > COL_TYPE else ""
        if cur:                        # déjà rempli (coach) → on respecte
            continue
        typ = seance_type(seance)
        if not typ:
            continue
        _row_set(row, COL_TYPE, typ)
        filled += 1
        if persist:
            try: write_cell(i, COL_TYPE, typ)
            except Exception as e: print(f"⚠️ backfill type ligne {i+1} : {e}")
    return filled

def backfill_dates(rows, persist: bool = True) -> int:
    """Complète les dates (col A) ET les jours (col B) manquants, et les écrit
    dans le Sheet.

    Le coach remplit parfois la séance (col C) du planning à venir mais laisse la
    date (A) et/ou le jour (B) vides. Sans date, find_row() ne retrouve pas la
    ligne du jour → « Aucune séance trouvée » et les boutons n'ont aucune ligne
    où écrire (rien n'arrive dans le Drive). Reconstruction :
      • jour manquant mais date présente   → jour déduit de la date ;
      • date manquante mais jour présent   → 1ʳᵉ date après la dernière connue
                                             dont le weekday == col B ;
      • date ET jour manquants (séance présente) → jour consécutif suivant.
    Les lignes entièrement vides (ni jour ni séance) sont ignorées (espaceurs /
    bas de planning). Modifie `rows` en place ; renvoie le nb de lignes touchées."""
    last_date = None
    filled = 0
    for i, row in enumerate(rows):
        if i == 0 or not row:
            continue
        a = row[0].strip() if len(row) > 0 else ""
        b = row[1].strip() if len(row) > 1 else ""
        c = row[2].strip() if len(row) > 2 else ""
        if a:                                   # ligne datée = ancre
            try: last_date = date.fromisoformat(a)
            except ValueError: continue
            if not b:                           # jour manquant → déduit de la date
                jr = JOURS_FR[last_date.strftime("%A")]
                _row_set(row, COL_JOUR, jr); filled += 1
                if persist:
                    try: write_cell(i, COL_JOUR, jr)
                    except Exception as e: print(f"⚠️ backfill jour ligne {i+1} : {e}")
            continue
        if last_date is None or (not b and not c):   # pas d'ancre / ligne vide
            continue
        wd = JOUR_TO_WD.get(b.lower()) if b else None
        cand = last_date
        if wd is not None:                      # jour connu → date du bon weekday
            for _ in range(7):
                cand += datetime.timedelta(days=1)
                if cand.weekday() == wd:
                    break
            else:
                continue
        else:                                   # jour absent → jour suivant consécutif
            cand += datetime.timedelta(days=1)
        _row_set(row, COL_DATE, cand.isoformat())
        if persist:
            try: write_cell(i, COL_DATE, cand.isoformat(), parse=True)
            except Exception as e: print(f"⚠️ backfill date ligne {i+1} : {e}")
        if not b:                               # jour aussi manquant → déduit
            jr = JOURS_FR[cand.strftime("%A")]
            _row_set(row, COL_JOUR, jr)
            if persist:
                try: write_cell(i, COL_JOUR, jr)
                except Exception as e: print(f"⚠️ backfill jour ligne {i+1} : {e}")
        last_date = cand
        filled   += 1
    return filled

def write_cell(row, col, val, parse: bool = False):
    """Écrit une cellule. parse=True → USER_ENTERED : Sheets interprète la valeur
    (nombre, date) au lieu de la stocker en texte.

    Indispensable pour la date (col A) et les km : en RAW, "4.22" est stocké comme
    TEXTE, or SUMIFS/SUM ignorent le texte → les colonnes d'agrégat I..L
    (Km_semaine / 7j / mois / annuel) sous-compteraient silencieusement.
    Laisser parse=False pour tout texte libre : un ressenti ou une séance
    commençant par « = » serait sinon interprété comme une formule."""
    _assert_sheet_allowed(SHEET_NAME)
    sheets_svc().spreadsheets().values().update(
        spreadsheetId=SPREADSHEET_ID,
        range=f"'{SHEET_NAME}'!{chr(65+col)}{row+1}",
        valueInputOption="USER_ENTERED" if parse else "RAW",
        body={"values": [[val]]}).execute()
    _invalidate_rows_cache()

def km_jour_col(rows, default: int = COL_KM_JOUR) -> int:
    """Index 0-based de la colonne « km_journee », résolu via l'en-tête (ligne 0).
    On cible la colonne par son NOM plutôt que par un index figé : l'ajout de
    « Notes Nico » en G a décalé les colonnes, et un index codé en dur recasse à
    chaque insertion. Ne matche jamais « km_semaine ». Fallback : COL_KM_JOUR (H)."""
    if rows and rows[0]:
        for i, raw in enumerate(rows[0]):
            n = (raw or "").strip().lower()
            if "km" in n and "jour" in n and "semaine" not in n:
                return i
    return default

def type_seance_col(rows, default: int = COL_TYPE) -> int:
    """Index 0-based de la colonne « Type séance », résolu via l'en-tête.
    Robuste aux décalages de colonnes. Fallback : COL_TYPE (E)."""
    if rows and rows[0]:
        for i, raw in enumerate(rows[0]):
            n = (raw or "").strip().lower()
            if "type" in n:
                return i
    return default


def type_de_ligne(rows, row_idx) -> str:
    """Contenu de la colonne « Type séance » (col E) pour une ligne donnée."""
    if row_idx is None or row_idx >= len(rows):
        return ""
    tc  = type_seance_col(rows)
    row = rows[row_idx]
    return row[tc].strip() if len(row) > tc else ""


# Types de course à pied (toujours détaillés en col C quand il y a une sortie) :
# ils classent la séance de course et ne sont pas des compléments cachés à ajouter.
_TYPES_COURSE = {
    "footing", "course",
    "puissance aérobie", "puissance aerobie",
    "capacité aérobie", "capacite aerobie",
    "puissance anaérobie lactique", "puissance anaerobie lactique",
    "capacité anaérobie lactique", "capacite anaerobie lactique",
}

_EMOJIS_COMPLEMENT = (
    ("muscu",   "💪"),
    ("renfo",   "💪"),
    ("mobilit", "🧘"),
    ("étir",    "🧘"),
    ("etir",    "🧘"),
    ("gainage", "🧱"),
    ("vélo",    "🚴"),
    ("velo",    "🚴"),
    ("natation","🏊"),
)


def tags_type(type_seance: str) -> list[str]:
    """Découpe « Type séance » (ex: 'Footing, Musculation') en tags propres."""
    return [t.strip() for t in (type_seance or "").split(",") if t.strip()]


def _emoji_complement(tag: str) -> str:
    low = tag.lower()
    for cle, emo in _EMOJIS_COMPLEMENT:
        if cle in low:
            return emo
    return "➕"


def _tag_deja_dans_seance(tag: str, seance_low: str) -> bool:
    """True si le libellé en col C mentionne déjà ce complément."""
    t = tag.lower()
    if t in seance_low:
        return True
    if t.startswith(("muscu", "renfo")) and ("muscu" in seance_low or "renfo" in seance_low):
        return True
    if t.startswith("mobilit") and "mobilit" in seance_low:
        return True
    return False


def complements_type(seance: str, type_seance: str) -> list[str]:
    """Tags non-course / non-repos présents dans « Type séance » (col E) mais
    absents du libellé en col C (ex: 'Footing, Musculation' ou 'Repos, Mobilité')."""
    seance_low = (seance or "").strip().lower()
    if "non réalisée" in seance_low:
        return []
    extras = []
    for tag in tags_type(type_seance):
        low = tag.lower()
        if low == "repos" or low in _TYPES_COURSE:
            continue
        if _tag_deja_dans_seance(tag, seance_low):
            continue
        extras.append(tag)
    return extras


def _est_libelle_repos(seance: str) -> bool:
    """True si le libellé en col C dit uniquement « repos » (sans autre précision)."""
    return (seance or "").strip().lower().rstrip(".") == "repos"


def seance_texte(seance: str, type_seance: str = "") -> str:
    """Libellé complet sur une ligne (col C + compléments de col E).
    Utilisé pour le récap semaine, la surveillance des modifs et les fallbacks."""
    s = (seance or "").strip()
    extras = complements_type(s, type_seance)
    if not extras:
        return s
    extras_fmt = " + ".join(f"{_emoji_complement(t)} {t}" for t in extras)
    if s and not _est_libelle_repos(s):
        return f"{s} + {extras_fmt}"
    a_repos = _est_libelle_repos(s) or any(
        t.lower() == "repos" for t in tags_type(type_seance)
    )
    return f"Repos course + {extras_fmt}" if a_repos else extras_fmt


def a_muscu(seance: str, type_seance: str = "") -> bool:
    """True si la journée comporte de la musculation / renfo (col E ou col C)."""
    s_low = (seance or "").strip().lower()
    if "non réalisée" in s_low and not any(
        t.lower().startswith(("muscu", "renfo")) for t in tags_type(type_seance)
    ):
        return False
    if any(t.lower().startswith(("muscu", "renfo")) for t in tags_type(type_seance)):
        return True
    return ("muscu" in s_low or "renfo" in s_low) and "non réalisée" not in s_low


def a_course(seance: str, type_seance: str = "") -> bool:
    """True si la journée comporte une séance de course à pied (indépendant de la muscu)."""
    s = (seance or "").strip()
    if any(t.lower() in _TYPES_COURSE for t in tags_type(type_seance)):
        return True
    return bool(s) and not _est_libelle_repos(s) and seance_type(s) == "Footing"


def _ressentis_course_present(ressentis: str) -> bool:
    """True s'il existe des ressentis hors blocs « 💪 ... » (musculation)."""
    for bloc in (ressentis or "").split("\n\n"):
        b = bloc.strip()
        if b and not b.startswith("💪"):
            return True
    return False


def _is_coros_running_block(b: str) -> bool:
    """True si le paragraphe provient d'un import automatique COROS course."""
    return b.startswith("⌚") or bool(re.match(r"^(?:⏱️?\s*)?coros\s*[—–\-:]", b, re.IGNORECASE))


def _is_coros_strength_block(b: str) -> bool:
    """True si le paragraphe provient d'un import automatique COROS musculation."""
    return b.startswith(("💪 COROS", "⌚")) or bool(
        re.match(r"^(?:💪\s*)?(?:⌚\s*|⏱️?\s*)?coros(?:\s+muscu)?\s*[—–\-:]", b, re.IGNORECASE)
    )


def _extract_user_running_ressentis(cell_text: str, *, before_import: bool = False) -> str:
    """Extrait les ressentis course saisis par Loys en col F, en ignorant les blocs
    auto-importés COROS (« ⌚ COROS — ... ») et les blocs musculation (« 💪 ... »).
    Si before_import=True et qu'un bloc COROS course existe déjà ce jour-là (double
    sortie), renvoie '' afin de laisser Loys commenter la 2e sortie."""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", (cell_text or "").strip()) if b.strip()]
    if before_import and any(_is_coros_running_block(b) for b in blocks):
        return ""
    user_blocks = []
    for b in blocks:
        if b.startswith("💪") or _is_coros_running_block(b):
            continue
        cleaned = re.sub(r"^ressentis\s*:\s*", "", b, flags=re.IGNORECASE).strip()
        if cleaned:
            user_blocks.append(cleaned)
    return "\n\n".join(user_blocks)


def _extract_user_strength_ressentis(cell_text: str, *, before_import: bool = False) -> str:
    """Extrait les ressentis muscu saisis par Loys dans l'onglet « Musculation » col G,
    en ignorant les blocs auto-importés COROS (« 💪 COROS Muscu — ... »)."""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", (cell_text or "").strip()) if b.strip()]
    if before_import and any(_is_coros_strength_block(b) for b in blocks):
        return ""
    user_blocks = []
    for b in blocks:
        if _is_coros_strength_block(b):
            continue
        cleaned = re.sub(r"^ressentis(?:\s+muscu)?\s*:\s*", "", b, flags=re.IGNORECASE).strip()
        if cleaned:
            user_blocks.append(cleaned)
    return "\n\n".join(user_blocks)


def _format_ressentis_quote(ressentis: str, max_chars: int = 400) -> str:
    txt = (ressentis or "").strip()
    if len(txt) > max_chars:
        txt = txt[:max_chars - 1].rstrip() + "…"
    return "\n".join(f"> {l}" for l in txt.splitlines() if l.strip())


def _format_bloc_muscu(muscu_entry: dict | None, show_hint: bool = True) -> list[str]:
    """Lignes Discord citées pour la partie musculation (séparée de la course)."""
    if not muscu_entry:
        return ["> 💪 **+ Musculation** _(clique sur « Prévoir ma muscu » pour la planifier)_"] if show_hint else []
    nom = muscu_entry.get("nom") or "Musculation"
    prog = (muscu_entry.get("programme") or "").strip()
    st_s = (muscu_entry.get("statut_seance") or "").lower()
    st_c = (muscu_entry.get("statut_coros") or "").lower()
    if st_s == "done":
        badge = "✅ faite"
    elif st_s == "skipped":
        badge = "❌ non réalisée"
    elif st_c == "done":
        badge = "⌚ planifiée COROS"
    elif st_c == "pending":
        badge = "⏳ synchro COROS en cours"
    elif st_c == "manual_only":
        badge = "📋 notée (à lancer sur montre)"
    else:
        badge = "📋 prévue"
    lignes = [f"> 💪 **Musculation : {nom}** _({badge})_"]
    if prog:
        extrait = prog if len(prog) <= 450 else prog[:449] + "…"
        for ln in extrait.splitlines():
            if ln.strip():
                lignes.append(f"> 　{ln.strip()}")
    return lignes


def bloc_seance(seance: str, type_seance: str = "", muscu_entry: dict | None = None) -> str:
    """Bloc cité Discord de la séance du jour (col C + compléments col E + détail muscu séparé)."""
    s = (seance or "").strip()
    extras = complements_type(s, type_seance)
    has_m = a_muscu(s, type_seance) or (muscu_entry is not None)
    lignes = []
    if s and not (extras and _est_libelle_repos(s)):
        if "\n" in s:
            lignes.extend(f"> {l}" for l in s.splitlines())
        else:
            lignes.append(f"> **{s}**")
        for tag in extras:
            if tag.lower().startswith(("muscu", "renfo")):
                continue   # affiché via le bloc muscu dédié juste en dessous
            lignes.append(f"> {_emoji_complement(tag)} **+ {tag}**")
        if has_m and a_course(s, type_seance):
            lignes.extend(_format_bloc_muscu(muscu_entry, show_hint=True))
        elif muscu_entry and not a_course(s, type_seance):
            lignes = _format_bloc_muscu(muscu_entry, show_hint=False)
        return "\n".join(lignes)
    if extras or muscu_entry:
        other_extras = [t for t in extras if not t.lower().startswith(("muscu", "renfo"))]
        if has_m:
            lignes.extend(_format_bloc_muscu(muscu_entry, show_hint=True))
        for tag in other_extras:
            lignes.append(f"> {_emoji_complement(tag)} **+ {tag}**")
        if lignes:
            a_repos = _est_libelle_repos(s) or any(
                t.lower() == "repos" for t in tags_type(type_seance)
            )
            if a_repos:
                lignes[0] += " _(repos course)_"
            return "\n".join(lignes)
    return f"> **{s}**" if s else ""


def notes_nico_col(rows, default: int = COL_NOTES_NICO) -> int:
    """Index 0-based de la colonne « Notes Nico » (coach), résolu via l'en-tête.
    Robuste aux décalages de colonnes. Fallback : COL_NOTES_NICO (G)."""
    if rows and rows[0]:
        for i, raw in enumerate(rows[0]):
            n = (raw or "").strip().lower()
            if "notes" in n and "nico" in n:
                return i
    return default


def note_coach(rows, row_idx) -> str:
    """Note du coach (colonne « Notes Nico ») pour une ligne donnée. '' si absente."""
    if row_idx is None or row_idx >= len(rows):
        return ""
    nc  = notes_nico_col(rows)
    row = rows[row_idx]
    return row[nc].strip() if len(row) > nc else ""


def bloc_note(note: str, limite: int = 900) -> str:
    """Bloc Discord de la note du coach, à coller sous une séance. '' si pas de note.

    Chaque ligne est préfixée par « > » : les notes de Nico sont souvent
    multi-lignes, et un seul « > » en tête ne citerait que la première ligne.
    La limite protège le plafond de 2000 caractères d'un message Discord."""
    if not note:
        return ""
    if len(note) > limite:
        note = note[:limite - 1] + "…"
    cite = "\n".join(f"> {ligne}" for ligne in note.splitlines())
    return f"\n\n📝 **Note du coach Nico**\n{cite}"


def parse_date(text):
    text = text.strip().lower(); y = aujourdhui().year
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m: return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.match(r"(\d{1,2})/(\d{1,2})(?:/(\d{4}))?", text)
    if m: return f"{int(m.group(3) or y):04d}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    m = re.search(r"(\d{1,2})\s+(\w+)", text)
    if m:
        mo = MOIS_FR.get(m.group(2))
        if mo: return f"{y}-{mo:02d}-{int(m.group(1)):02d}"
    return None


def parse_date_souple(text: str) -> date | None:
    """Accepte une date explicite OU 'aujourd'hui', 'demain', ou un jour de la semaine."""
    t = (text or "").strip().lower()
    if not t:
        return None
    today = aujourdhui()
    if t in ("ajd", "aujourd'hui", "aujourdhui", "today"):
        return today
    if t in ("demain", "tomorrow"):
        return today + datetime.timedelta(days=1)
    if t in JOUR_TO_WD:
        target_wd = JOUR_TO_WD[t]
        delta = (target_wd - today.weekday()) % 7
        return today + datetime.timedelta(days=delta)
    iso = parse_date(t)
    if iso:
        try:
            return date.fromisoformat(iso)
        except ValueError:
            return None
    return None

def format_sheet_context(rows) -> str:
    lines = []
    kmc = km_jour_col(rows)
    tc  = type_seance_col(rows)
    for row in rows[1:]:
        if not row or not row[0].strip(): continue
        date_s = row[0].strip() if len(row) > 0 else ""
        jour   = row[1].strip() if len(row) > 1 else ""
        seance = row[2].strip() if len(row) > 2 else ""
        typ    = row[tc].strip() if len(row) > tc else ""
        ress   = row[5].strip() if len(row) > 5 else ""
        km     = row[kmc].strip() if len(row) > kmc else ""
        lines.append(f"{date_s} | {jour} | Séance: {seance or '-'} | Type: {typ or '-'} | Ressentis: {ress or '-'} | Km: {km or '-'}")
    return "\n".join(lines[-60:])

# ── DONNÉES COROS (CHARGE D'ENTRAÎNEMENT, NIVEAU & MUSCULATION MULTI-ACTIVITÉ) ─
COROS_SHEET   = "Suivi COROS"
FITNESS_SHEET = "Fitness COROS"
MUSCU_SHEET   = "Musculation"
LIB_SHEET     = "Biblio COROS"

MUSCU_HEADERS = [
    "Date", "Nom", "Programme", "Coros_Workout_ID", "Statut_COROS",
    "Statut_Seance", "Ressentis", "Charge_COROS", "Timestamp",
]


def ensure_muscu_sheet(svc=None):
    if MUSCU_SHEET in _known_tabs:
        return
    svc = svc or sheets_svc()
    meta = svc.spreadsheets().get(
        spreadsheetId=SPREADSHEET_ID, fields="sheets.properties.title"
    ).execute()
    titles = {s["properties"]["title"] for s in meta.get("sheets", [])}
    _known_tabs.update(titles)
    if MUSCU_SHEET not in titles:
        svc.spreadsheets().batchUpdate(
            spreadsheetId=SPREADSHEET_ID,
            body={"requests": [{"addSheet": {"properties": {"title": MUSCU_SHEET}}}]},
        ).execute()
        svc.spreadsheets().values().update(
            spreadsheetId=SPREADSHEET_ID,
            range=f"'{MUSCU_SHEET}'!A1:I1",
            valueInputOption="RAW",
            body={"values": [MUSCU_HEADERS]},
        ).execute()
        _known_tabs.add(MUSCU_SHEET)


def get_muscu_by_date(fresh: bool = False) -> dict[str, dict]:
    """Lit l'onglet « Musculation » et retourne {date_iso: {...}} (jamais bloquant, avec cache)."""
    global _muscu_cache
    now = time.monotonic()
    if not fresh:
        with _cache_lock:
            if _muscu_cache and now - _muscu_cache[0] < _CACHE_TTL:
                return _muscu_cache[1]
    try:
        res = sheets_svc().spreadsheets().values().get(
            spreadsheetId=SPREADSHEET_ID, range=f"'{MUSCU_SHEET}'!A:I").execute()
        rows = res.get("values", [])
    except Exception:
        return {}
    out = _parse_muscu_rows(rows)
    with _cache_lock:
        _muscu_cache = (time.monotonic(), out)
    return out


def upsert_muscu_entry(
    date_iso: str,
    nom: str = None,
    programme: str = None,
    coros_workout_id: str = None,
    statut_coros: str = None,
    statut_seance: str = None,
    ressentis_append: str = None,
    charge_coros: str = None,
) -> dict:
    """Crée ou met à jour l'entrée musculation du jour dans « Musculation » sans
    JAMAIS toucher la séance course (col C) ni les km (col H) de « Données Loys »."""
    svc = sheets_svc()
    ensure_muscu_sheet(svc)
    res = svc.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID, range=f"'{MUSCU_SHEET}'!A:I").execute()
    rows = res.get("values", [])
    ts = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")

    found_row = None
    for i, r in enumerate(rows[1:], start=2):
        if r and r[0].strip() == date_iso:
            found_row = i

    if found_row:
        cur = list(rows[found_row - 1])
        while len(cur) < len(MUSCU_HEADERS):
            cur.append("")
        if nom is not None:              cur[1] = nom.strip()
        if programme is not None:        cur[2] = programme.strip()
        if coros_workout_id is not None: cur[3] = coros_workout_id.strip()
        if statut_coros is not None:     cur[4] = statut_coros.strip()
        if statut_seance is not None:    cur[5] = statut_seance.strip()
        if ressentis_append:
            prev_r = cur[6].strip()
            cur[6] = f"{prev_r}\n\n{ressentis_append.strip()}" if prev_r else ressentis_append.strip()
        if charge_coros is not None and str(charge_coros).strip():
            cur[7] = str(charge_coros).strip()
        cur[8] = ts
        svc.spreadsheets().values().update(
            spreadsheetId=SPREADSHEET_ID,
            range=f"'{MUSCU_SHEET}'!A{found_row}:I{found_row}",
            valueInputOption="RAW",
            body={"values": [cur[:len(MUSCU_HEADERS)]]},
        ).execute()
        row_vals = cur
    else:
        row_vals = [
            date_iso,
            (nom or "Musculation").strip(),
            (programme or "").strip(),
            (coros_workout_id or "").strip(),
            (statut_coros or "pending").strip(),
            (statut_seance or "planned").strip(),
            (ressentis_append or "").strip(),
            str(charge_coros).strip() if charge_coros is not None else "",
            ts,
        ]
        svc.spreadsheets().values().append(
            spreadsheetId=SPREADSHEET_ID,
            range=f"'{MUSCU_SHEET}'!A:I",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": [row_vals]},
        ).execute()

    _invalidate_muscu_cache()
    return {
        "date": row_vals[0], "nom": row_vals[1], "programme": row_vals[2],
        "coros_workout_id": row_vals[3], "statut_coros": row_vals[4],
        "statut_seance": row_vals[5], "ressentis": row_vals[6],
        "charge_coros": row_vals[7], "timestamp": row_vals[8],
    }


def get_coros_strength_library(fresh: bool = False) -> list[dict]:
    """Liste les modèles musculation synchronisés depuis la bibliothèque COROS (cache 10 min)."""
    global _biblio_cache
    now = time.monotonic()
    if not fresh:
        with _cache_lock:
            if _biblio_cache and now - _biblio_cache[0] < 600.0:
                return _biblio_cache[1]
    try:
        res = sheets_svc().spreadsheets().values().get(
            spreadsheetId=SPREADSHEET_ID, range=f"'{LIB_SHEET}'!A:D").execute()
        rows = res.get("values", [])
    except Exception:
        return []
    items = []
    for r in rows[1:]:
        if len(r) >= 2 and r[0].strip() and r[1].strip():
            items.append({
                "workout_id": r[0].strip(),
                "nom": r[1].strip(),
                "sport": r[2].strip() if len(r) > 2 else "Strength",
            })
    with _cache_lock:
        _biblio_cache = (time.monotonic(), items)
    return items


def _coros_direct_enabled() -> bool:
    return bool(coros_api and coros_api.is_configured())


def _log_suivi_coros_push_strength(date_iso: str, coros_id: str, nom: str):
    """Journalise un push musculation direct dans « Suivi COROS » (direction
    push_strength — jamais « push », pour rester isolé de la course)."""
    try:
        svc = sheets_svc()
        ts = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")
        svc.spreadsheets().values().append(
            spreadsheetId=SPREADSHEET_ID,
            range=f"'{COROS_SHEET}'!A:G",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": [[
                date_iso, "push_strength", str(coros_id or ""),
                (nom or "Musculation").strip(), "done", ts, "",
            ]]},
        ).execute()
        _invalidate_coros_log_cache()
    except Exception as e:
        print(f"⚠️ Log Suivi COROS push_strength : {e}")


def _parse_imported_coros_ids(rows: list[list[str]]) -> set[str]:
    ids: set[str] = set()
    for r in rows[1:]:
        if len(r) < 5:
            continue
        direction = r[1].strip().lower()
        cid = r[2].strip()
        statut = r[4].strip().lower()
        if direction in ("import", "import_strength") and statut == "done" and cid:
            ids.add(cid)
    return ids


def _get_coros_log_rows(fresh: bool = False) -> list[list[str]]:
    global _coros_log_cache
    now = time.monotonic()
    if not fresh:
        with _cache_lock:
            if _coros_log_cache and now - _coros_log_cache[0] < _CACHE_TTL:
                return _coros_log_cache[1]
    try:
        res = sheets_svc().spreadsheets().values().get(
            spreadsheetId=SPREADSHEET_ID, range=f"'{COROS_SHEET}'!A:G").execute()
        rows = res.get("values", [])
    except Exception:
        return []
    with _cache_lock:
        _coros_log_cache = (time.monotonic(), rows)
    return rows


def _get_imported_coros_ids(fresh: bool = True) -> set[str]:
    """IDs d'activités déjà importées dans « Suivi COROS » (anti-doublon strict)."""
    return _parse_imported_coros_ids(_get_coros_log_rows(fresh=fresh))


def _log_suivi_coros_import(date_iso: str, direction: str, coros_id: str,
                            libelle: str, charge=None):
    """Journalise un import direct (course ou muscu) + charge dans « Suivi COROS »."""
    try:
        svc = sheets_svc()
        ts = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")
        charge_str = str(int(round(float(charge)))) if charge and float(charge) > 0 else ""
        svc.spreadsheets().values().append(
            spreadsheetId=SPREADSHEET_ID,
            range=f"'{COROS_SHEET}'!A:G",
            valueInputOption="USER_ENTERED" if charge_str else "RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": [[
                date_iso, direction, str(coros_id or ""),
                (libelle or "")[:180], "done", ts, charge_str,
            ]]},
        ).execute()
        _invalidate_coros_log_cache()
    except Exception as e:
        print(f"⚠️ Log Suivi COROS {direction} : {e}")


def _normalize_coros_summary(summary: str) -> str:
    """Supprime les lignes vides internes d'un bloc COROS pour qu'il reste un seul
    paragraphe dans la col F (évite que les splits soient confondus avec les ressentis)."""
    return "\n".join(l.rstrip() for l in (summary or "").strip().splitlines() if l.strip())


def _select_discord_preview(summary: str, preview: str, max_chars: int = 1350) -> str:
    """Garantit que le message Discord conserve le détail complet (phases, intervalles,
    allures et FC) de `summary` si `preview` a été compressé, tout en restant < 2000 car."""
    def _strip_wrap(txt: str) -> str:
        lines = [l.rstrip() for l in (txt or "").strip().splitlines()]
        if lines:
            lines[0] = re.sub(
                r"^(?:💪\s*)?(?:⌚\s*)?(?:coros(?:\s+muscu)?\s*[—–\-:]\s*)",
                "",
                lines[0],
                flags=re.IGNORECASE,
            ).strip()
        if lines:
            lines[-1] = re.sub(
                r"\s*[·•\-]\s*charge\s*:?\s*\d+(?:[.,]\d+)?\s*$",
                "",
                lines[-1],
                flags=re.IGNORECASE,
            ).strip()
        return "\n".join(l for l in lines if l.strip())

    clean_sum = _strip_wrap(summary)
    clean_prev = _strip_wrap(preview)
    sum_lines = [l for l in clean_sum.splitlines() if l.strip()]
    prev_lines = [l for l in clean_prev.splitlines() if l.strip()]

    chosen = clean_prev
    if not chosen or (len(sum_lines) >= 2 and len(sum_lines) > len(prev_lines)):
        chosen = clean_sum

    if len(chosen) <= max_chars:
        return chosen
    kept = []
    total = 0
    for line in chosen.splitlines():
        add_len = len(line) + (1 if kept else 0)
        if total + add_len > max_chars - 30:
            kept.append("… (suite dans le tableur)")
            break
        kept.append(line)
        total += add_len
    return "\n".join(kept)


def _format_coros_running_discord_msg(jour: date, preview: str, km_str: str,
                                      training_load=None, existing_ressentis: str = "") -> str:
    jour_fr = JOURS_FR[jour.strftime("%A")]
    date_fr = jour.strftime("%d/%m/%Y")
    tl_str = str(int(round(float(training_load)))) if training_load and float(training_load) > 0 else ""
    charge_part = f" · ⚡ **Charge : {tl_str}**" if tl_str else ""
    corps = (
        "\n".join(f"> {l}" if l.strip() else ">" for l in preview.strip().splitlines())
        if preview.strip()
        else f"> **{km_str} km**"
    )
    header = (
        f"⌚ <@{DISCORD_USER_ID}> Séance COROS synchronisée !\n\n"
        f"**📅 {jour_fr} {date_fr}** — **{km_str} km**{charge_part}\n"
        f"{corps}\n\n"
    )
    if (existing_ressentis or "").strip():
        return (
            f"{header}"
            f"✅ **Séance complète dans le tableur** (fusionnée avec tes ressentis déjà enregistrés) :\n"
            f"{_format_ressentis_quote(existing_ressentis)}"
        )
    return f"{header}C'est déjà noté dans le tableur. Ajoute tes ressentis en 1 clic 👇"


def _format_coros_strength_discord_msg(jour: date, nom: str, preview: str,
                                       training_load=None, existing_ressentis: str = "") -> str:
    jour_fr = JOURS_FR[jour.strftime("%A")]
    date_fr = jour.strftime("%d/%m/%Y")
    tl_str = str(int(round(float(training_load)))) if training_load and float(training_load) > 0 else ""
    charge_part = f" · ⚡ **Charge : {tl_str}**" if tl_str else ""
    titre = f" — **{nom}**" if nom else ""
    corps = "\n".join(f"> {l}" for l in preview.strip().splitlines()) if preview.strip() else "> **Séance musculation terminée**"
    header = (
        f"💪⌚ <@{DISCORD_USER_ID}> Séance musculation COROS synchronisée !\n\n"
        f"**📅 {jour_fr} {date_fr}**{titre}{charge_part}\n"
        f"{corps}\n\n"
    )
    if (existing_ressentis or "").strip():
        return (
            f"{header}"
            f"✅ **Séance muscu complète dans le tableur** (km course intacts, fusionnée avec tes ressentis déjà enregistrés) :\n"
            f"{_format_ressentis_quote(existing_ressentis)}"
        )
    return f"{header}Notée séparément de ta course (km intacts). Ajoute tes ressentis muscu en 1 clic 👇"


def _is_simple_footing_for_fast_format(seance_prevue: str, full: dict) -> bool:
    """True si la sortie est un footing simple à auto-laps 1 km (formatage déterministe
    instantané 0 ms sans appeler Gemini)."""
    laps = full.get("laps") or []
    if not laps:
        return True
    is_auto_km = (full.get("lap_group_type") == 10) or (
        len(laps) >= 2 and all(850 <= l.get("distance_m", 0) <= 1150 for l in laps[:-1])
    )
    if not is_auto_km:
        return False
    low = (seance_prevue or "").lower()
    structured_markers = ("gamme", "côte", "cote", "seuil", "sv2", "sv1", "pyramide", "bloc", "fartlek", "fractio", "vma", "piste", "100m", "200m", "400m", "1000m")
    if any(k in low for k in structured_markers) or re.search(r"\d+\s*[x×]\s*\d+", low):
        return False
    return True


def _sync_coros_running_day_direct(
    jour: date,
    row_idx: int,
    rows: list,
    *,
    activities: list[dict] | None = None,
    imported_ids: set[str] | None = None,
    on_progress=None,
) -> dict:
    """Importe directement les sorties course COROS du jour exact `jour` via API Training Hub."""
    def _emit(done: str | None, nxt: str):
        if on_progress:
            try:
                on_progress(done, nxt)
            except Exception:
                pass

    date_iso = jour.isoformat()
    row = rows[row_idx]
    existing_ress_cell = row[COL_RESSENTIS].strip() if len(row) > COL_RESSENTIS else ""

    if imported_ids is None and activities is None:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_ids = pool.submit(_get_imported_coros_ids, True)
            f_acts = pool.submit(coros_api.list_activities, date_iso, date_iso)
            imported_ids = f_ids.result()
            activities = f_acts.result()
    else:
        imported_ids = imported_ids if imported_ids is not None else _get_imported_coros_ids(fresh=True)
        activities = activities if activities is not None else coros_api.list_activities(date_iso, date_iso)

    candidates = [
        a for a in activities
        if a.get("is_running") and a.get("date") == date_iso and a.get("coros_id") not in imported_ids
    ]
    if not candidates:
        already_day = [a for a in activities if a.get("is_running") and a.get("date") == date_iso]
        return {
            "status": "already_imported" if already_day else "not_found",
            "items": [],
            "existing_ressentis": _extract_user_running_ressentis(existing_ress_cell, before_import=False),
        }

    existing_user_ress = _extract_user_running_ressentis(existing_ress_cell, before_import=True)
    kmc = km_jour_col(rows)
    seance_prevue = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else ""
    existing_km_txt = row[kmc].strip() if len(row) > kmc else ""
    cumul_km = 0.0
    if existing_km_txt:
        try:
            cumul_km = float(existing_km_txt.replace(",", "."))
        except ValueError:
            cumul_km = 0.0

    results = []
    cur_ress = existing_ress_cell
    for idx_a, act in enumerate(candidates, 1):
        km_lbl = f"{float(act.get('km') or 0):.2f}".rstrip("0").rstrip(".") if act.get("km") else "?"
        act_name = (act.get("name") or "Course").strip()
        _emit(
            f"2/4 — Sortie trouvée : {act_name} ({km_lbl} km)" if idx_a == 1 else None,
            "3/4 — Récupération des laps détaillés COROS…",
        )
        detail = None
        try:
            detail = coros_api.get_activity_detail(act["coros_id"], act["sport_type"])
        except Exception as e:
            print(f"⚠️ COROS detail indisponible ({act['coros_id']}) : {e}")
        full = coros_api.merge_activity_with_detail(act, detail)

        formatted = None
        if (gemini_assistant and gemini_assistant.est_configure()
                and full.get("laps") and not _is_simple_footing_for_fast_format(seance_prevue, full)):
            _emit(None, "3/4 — Mise en forme des intervalles via Gemini 4 Neon (~15 s)…")
            try:
                formatted = gemini_assistant.formater_seance_coros(seance_prevue, full)
            except Exception as e:
                print(f"⚠️ Formatage Gemini laps ignoré : {e}")
        if formatted:
            summary, preview = formatted["summary"], formatted["discord_preview"]
        else:
            summary, preview = coros_api.format_running_activity_fallback(full)
        summary = _normalize_coros_summary(summary)
        preview = _select_discord_preview(summary, preview)

        tl = full.get("training_load") or 0
        if tl and "charge" not in summary.lower():
            summary = f"{summary} · Charge : {int(round(tl))}"

        _emit(
            "3/4 — Résumé & splits prêts" if idx_a == 1 else None,
            "4/4 — Enregistrement dans Données Loys…",
        )
        km_act = float(full.get("km") or 0.0)
        cumul_km = round(cumul_km + km_act, 2)
        km_written = f"{cumul_km:.2f}".rstrip("0").rstrip(".") if cumul_km else "0"
        if km_act > 0:
            write_cell(row_idx, kmc, km_written, parse=True)
        cur_ress = f"{cur_ress}\n\n{summary}" if cur_ress else summary
        write_cell(row_idx, COL_RESSENTIS, cur_ress)
        _log_suivi_coros_import(date_iso, "import", full["coros_id"], summary, charge=tl or None)
        imported_ids.add(full["coros_id"])
        results.append({
            "coros_id": full["coros_id"],
            "km": f"{km_act:.2f}".rstrip("0").rstrip(".") if km_act else km_written,
            "km_total": km_written,
            "training_load": tl,
            "summary": summary,
            "preview": preview,
        })

    return {"status": "imported", "items": results, "existing_ressentis": existing_user_ress}


def _sync_coros_strength_day_direct(
    jour: date,
    *,
    activities: list[dict] | None = None,
    imported_ids: set[str] | None = None,
    rows: list | None = None,
    muscu_map: dict[str, dict] | None = None,
    on_progress=None,
) -> dict:
    """Importe directement les séances de musculation COROS du jour exact `jour`
    sans JAMAIS toucher Km_journee (col H)."""
    def _emit(done: str | None, nxt: str):
        if on_progress:
            try:
                on_progress(done, nxt)
            except Exception:
                pass

    date_iso = jour.isoformat()
    muscu_map = muscu_map if muscu_map is not None else get_muscu_by_date(fresh=True)
    existing_m_ress = (muscu_map.get(date_iso) or {}).get("ressentis", "")

    if imported_ids is None and activities is None:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_ids = pool.submit(_get_imported_coros_ids, True)
            f_acts = pool.submit(coros_api.list_activities, date_iso, date_iso)
            imported_ids = f_ids.result()
            activities = f_acts.result()
    else:
        imported_ids = imported_ids if imported_ids is not None else _get_imported_coros_ids(fresh=True)
        activities = activities if activities is not None else coros_api.list_activities(date_iso, date_iso)

    candidates = [
        a for a in activities
        if a.get("is_strength") and a.get("date") == date_iso and a.get("coros_id") not in imported_ids
    ]
    if not candidates:
        already_day = [a for a in activities if a.get("is_strength") and a.get("date") == date_iso]
        return {
            "status": "already_imported" if already_day else "not_found",
            "items": [],
            "existing_ressentis": _extract_user_strength_ressentis(existing_m_ress, before_import=False),
        }

    existing_user_m_ress = _extract_user_strength_ressentis(existing_m_ress, before_import=True)
    rows = rows if rows is not None else get_rows(fresh=True)
    row_idx = find_row(rows, date_iso)
    results = []
    for idx_a, act in enumerate(candidates, 1):
        act_name = (act.get("name") or "Musculation").strip()
        _emit(
            f"2/3 — Séance trouvée : {act_name}" if idx_a == 1 else None,
            "3/3 — Récupération des détails & enregistrement dans le tableur…",
        )
        detail = None
        try:
            detail = coros_api.get_activity_detail(act["coros_id"], act["sport_type"])
        except Exception as e:
            print(f"⚠️ COROS detail muscu indisponible ({act['coros_id']}) : {e}")
        full = coros_api.merge_activity_with_detail(act, detail)
        summary, preview = coros_api.format_strength_activity(full)
        tl = full.get("training_load") or 0
        tl_str = str(int(round(tl))) if tl else ""
        if tl_str and "charge" not in summary.lower():
            summary = f"{summary} · Charge : {tl_str}"
        nom = full.get("name") or "Musculation"
        upsert_muscu_entry(
            date_iso, nom=nom, statut_coros="done", statut_seance="done",
            ressentis_append=summary, charge_coros=tl_str or None,
        )
        if row_idx is not None:
            _append_donnees_ressentis(row_idx, summary, rows)
            # Met à jour la copie locale de `rows` en cas de 2e séance le même jour
            _row_set(rows[row_idx], COL_RESSENTIS,
                     (rows[row_idx][COL_RESSENTIS].strip() + "\n\n" + summary).strip()
                     if len(rows[row_idx]) > COL_RESSENTIS and rows[row_idx][COL_RESSENTIS].strip() else summary)
        _log_suivi_coros_import(date_iso, "import_strength", full["coros_id"], summary, charge=tl or None)
        imported_ids.add(full["coros_id"])
        results.append({
            "coros_id": full["coros_id"],
            "nom": nom,
            "training_load": tl,
            "summary": summary,
            "preview": preview,
        })
    return {"status": "imported", "items": results, "existing_ressentis": existing_user_m_ress}


def _sync_biblio_coros_sheet(items: list[dict]):
    """Met à jour l'onglet « Biblio COROS » à partir de la liste des modèles COROS."""
    try:
        svc = sheets_svc()
        if LIB_SHEET not in _known_tabs:
            meta = svc.spreadsheets().get(
                spreadsheetId=SPREADSHEET_ID, fields="sheets.properties.title"
            ).execute()
            titles = {s["properties"]["title"] for s in meta.get("sheets", [])}
            _known_tabs.update(titles)
            if LIB_SHEET not in titles:
                svc.spreadsheets().batchUpdate(
                    spreadsheetId=SPREADSHEET_ID,
                    body={"requests": [{"addSheet": {"properties": {"title": LIB_SHEET, "hidden": True}}}]},
                ).execute()
                _known_tabs.add(LIB_SHEET)
        ts = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")
        values = [["Workout_ID", "Nom", "Sport", "Timestamp"]]
        for it in items:
            wid = str(it.get("workout_id", "")).strip()
            nom = str(it.get("nom", "")).strip()
            if wid and nom:
                values.append([wid, nom, str(it.get("sport", "Strength") or "Strength"), ts])
        svc.spreadsheets().values().clear(
            spreadsheetId=SPREADSHEET_ID, range=f"'{LIB_SHEET}'!A:D"
        ).execute()
        svc.spreadsheets().values().update(
            spreadsheetId=SPREADSHEET_ID,
            range=f"'{LIB_SHEET}'!A1:D{len(values)}",
            valueInputOption="RAW",
            body={"values": values},
        ).execute()
        _invalidate_biblio_cache()
    except Exception as e:
        print(f"⚠️ Synchro Biblio COROS sheet : {e}")


def _get_strength_library_live() -> list[dict]:
    """Récupère les modèles muscu directement depuis COROS Training Hub si configuré,
    sinon depuis l'onglet « Biblio COROS » du Google Sheet."""
    if _coros_direct_enabled():
        try:
            items = coros_api.list_strength_library()
            if items:
                return items
        except Exception as e:
            print(f"⚠️ Bibliothèque COROS directe indisponible (fallback sheet) : {e}")
    return get_coros_strength_library()


def _schedule_custom_strength_direct(
    nom_txt: str,
    prog_txt: str,
    date_iso: str,
    *,
    on_progress=None,
) -> dict:
    """Crée et planifie une séance muscu personnalisée (ou un modèle de la biblio si
    le programme est vide et que le nom correspond) directement via l'API COROS."""
    def _emit(done: str | None, nxt: str):
        if on_progress:
            try:
                on_progress(done, nxt)
            except Exception:
                pass

    if not prog_txt:
        lib = coros_api.list_strength_library()
        norm_q = coros_api._norm(nom_txt)
        match = next((w for w in lib if coros_api._norm(w["nom"]) == norm_q), None)
        if match:
            _emit("1/3 — Modèle trouvé dans ta bibliothèque COROS", "2/3 — Envoi sur ton calendrier COROS…")
            sched = coros_api.schedule_library_workout(match["workout_id"], date_iso)
            _emit("2/3 — Séance programmée sur COROS", "3/3 — Enregistrement dans le tableur…")
            return {
                **sched,
                "mode": "library",
                "name": match["nom"],
                "workout_id": match["workout_id"],
                "exercises": [],
                "unmatched": [],
            }
    res = coros_api.schedule_custom_strength_workout(
        nom_txt, prog_txt, date_iso, on_progress=on_progress
    )
    return {**res, "mode": "custom"}


def _append_donnees_ressentis(row_index: int, texte: str, rows: list | None = None):
    """Ajoute `texte` en col F (Ressentis) sans écraser le contenu existant
    (splits COROS de la course, autre activité du même jour…)."""
    t = (texte or "").strip()
    if not t:
        return
    rows = rows if rows is not None else get_rows(fresh=True)
    existant = ""
    if row_index < len(rows) and len(rows[row_index]) > COL_RESSENTIS:
        existant = rows[row_index][COL_RESSENTIS].strip()
    nouveau = f"{existant}\n\n{t}" if existant else t
    write_cell(row_index, COL_RESSENTIS, nouveau)


def fire_claude_routine(context_text: str) -> tuple[bool, str]:
    """Déclenche immédiatement la routine cloud Claude Code via son API Trigger
    pour pousser une séance muscu / synchroniser COROS sans attendre le cron."""
    if not CLAUDE_ROUTINE_TOKEN or not CLAUDE_ROUTINE_FIRE_URL:
        return False, "not_configured"
    headers = {
        "Authorization": f"Bearer {CLAUDE_ROUTINE_TOKEN}",
        "anthropic-beta": CLAUDE_ROUTINE_BETA,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }
    try:
        resp = _http.post(
            CLAUDE_ROUTINE_FIRE_URL,
            headers=headers,
            json={"text": context_text},
            timeout=12,
        )
        if resp.ok:
            return True, "ok"
        print(f"⚠️ Trigger API routine ({resp.status_code}) : {resp.text[:200]}")
        return False, f"HTTP {resp.status_code}"
    except Exception as e:
        print(f"⚠️ Trigger API routine exception : {e}")
        return False, str(e)


def _parse_coros_load_by_date(rows: list[list[str]]) -> dict[str, float]:
    by_date: dict[str, float] = {}
    seen_ids: set[str] = set()
    for r in rows[1:]:
        if len(r) < 7:
            continue
        d_iso     = r[0].strip()
        direction = r[1].strip().lower()
        cid       = r[2].strip()
        statut    = r[4].strip().lower()
        charge_s  = r[6].strip().replace(",", ".")
        if direction not in ("import", "import_strength", "load") or statut != "done" or not charge_s:
            continue
        if cid:
            if cid in seen_ids:
                continue
            seen_ids.add(cid)
        try:
            val = float(charge_s)
        except ValueError:
            continue
        if val > 0 and d_iso:
            by_date[d_iso] = by_date.get(d_iso, 0.0) + val
    return by_date


def get_coros_load_by_date(fresh: bool = False) -> dict[str, float]:
    """Somme la charge d'entraînement (col G de « Suivi COROS ») par date ISO.
    Déduplique par Coros_ID pour ne jamais compter deux fois la même séance."""
    return _parse_coros_load_by_date(_get_coros_log_rows(fresh=fresh))


def _parse_latest_fitness(rows: list[list[str]]) -> dict | None:
    if len(rows) <= 1:
        return None
    r = rows[-1]
    g = lambda i: r[i].strip() if len(r) > i else ""
    return {
        "date": g(0), "running_fitness": g(1), "vo2max": g(2),
        "threshold_pace": g(3), "threshold_hr": g(4), "pred_10k": g(5),
        "base_fitness": g(6), "load_impact": g(7), "recovery_status": g(8),
    }


def get_latest_fitness() -> dict | None:
    """Dernier relevé EvoLab dans « Fitness COROS » (ou None si absent)."""
    try:
        res = sheets_svc().spreadsheets().values().get(
            spreadsheetId=SPREADSHEET_ID, range=f"'{FITNESS_SHEET}'!A:J").execute()
        rows = res.get("values", [])
    except Exception:
        return None
    return _parse_latest_fitness(rows)


def format_fitness_line(fit: dict | None) -> str:
    """Ligne compacte du niveau COROS actuel pour le résumé hebdo / !stats."""
    if not fit:
        return ""
    parts = []
    if fit.get("running_fitness"): parts.append(f"🏅 Niveau : **{fit['running_fitness']}**")
    if fit.get("vo2max"):          parts.append(f"🫁 VO2max : **{fit['vo2max']}**")
    if fit.get("threshold_pace"):  parts.append(f"⚡ Seuil : **{fit['threshold_pace']}**")
    if fit.get("pred_10k"):        parts.append(f"🎯 10 km : **{fit['pred_10k']}**")
    return " · ".join(parts)


# ── GRAPHIQUES STRAVA / COROS ─────────────────────────────────────────────────
WEEKS_WINDOW = 13   # ~3 mois affichés (1 trimestre), 1 point = 1 semaine (vue type Strava)

def get_weekly_data(rows=None, load_by_date=None):
    if rows is None or load_by_date is None:
        try:
            vals = batch_get_tabs([f"'{SHEET_NAME}'!A:K", f"'{COROS_SHEET}'!A:G"])
            rows = vals[0] if len(vals) > 0 else []
            load_by_date = _parse_coros_load_by_date(vals[1] if len(vals) > 1 else [])
        except Exception:
            rows = get_rows(fresh=True)
            load_by_date = get_coros_load_by_date(fresh=True)
    kmc   = km_jour_col(rows)
    tc    = type_seance_col(rows)
    today = aujourdhui()
    week_start = today - datetime.timedelta(days=today.weekday())   # lundi de la semaine en cours
    week_end   = week_start + datetime.timedelta(days=6)
    prev_week  = week_start - datetime.timedelta(weeks=1)

    # Agrège km + séances + charge COROS par semaine (clé = lundi) en IGNORANT les semaines futures.
    km_by_week, seances_by_week, load_by_week = {}, {}, {}
    for row in rows[1:]:
        if not row or not row[0].strip(): continue
        try: d = date.fromisoformat(row[0].strip())
        except: continue
        wk = d - datetime.timedelta(days=d.weekday())   # lundi de la ligne
        if wk > week_start: continue                    # semaine future → exclue
        km_val = 0.0
        if len(row) > kmc and row[kmc].strip():
            try: km_val = float(row[kmc].strip().replace(",","."))
            except: pass
        seance = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else ""
        typ    = row[tc].strip()         if len(row) > tc         else ""
        ress   = row[COL_RESSENTIS].strip() if len(row) > COL_RESSENTIS else ""
        km_by_week[wk] = km_by_week.get(wk, 0.0) + km_val
        is_rest = est_repos(seance, typ) or "Non réalisée" in seance
        if km_val > 0 or (not is_rest and (seance or ress)):
            seances_by_week[wk] = seances_by_week.get(wk, 0) + 1

    for d_iso, val in load_by_date.items():
        try: d = date.fromisoformat(d_iso)
        except ValueError: continue
        wk = d - datetime.timedelta(days=d.weekday())
        if wk > week_start: continue
        load_by_week[wk] = load_by_week.get(wk, 0.0) + val

    data_weeks = sorted(set(km_by_week) | set(load_by_week))
    this_week  = {
        "km":          km_by_week.get(week_start, 0.0),
        "prev_km":     km_by_week.get(prev_week, 0.0),
        "seances":     seances_by_week.get(week_start, 0),
        "charge":      load_by_week.get(week_start, 0.0),
        "prev_charge": load_by_week.get(prev_week, 0.0),
    }
    if not data_weeks:
        return [], this_week, week_start, week_end

    # Fenêtre CONTINUE : finit sur la dernière semaine enregistrée, remonte ~WEEKS_WINDOW
    # semaines, trous comblés à 0 (1 point = 1 semaine, point le plus à droite = dernière semaine).
    right = data_weeks[-1]
    left  = max(data_weeks[0], right - datetime.timedelta(weeks=WEEKS_WINDOW - 1))
    sorted_weeks, wk = [], left
    while wk <= right:
        sorted_weeks.append((wk, {
            "km":      km_by_week.get(wk, 0.0),
            "charge":  load_by_week.get(wk, 0.0),
            "seances": seances_by_week.get(wk, 0),
            "start":   wk,
        }))
        wk += datetime.timedelta(weeks=1)
    return sorted_weeks, this_week, week_start, week_end


def _draw_panel(ax, x, vals, color, unit, title, x_ticks, x_labels, show_x_labels=True):
    BG = "#191919"; GRID = "#2a2a2a"
    ax.set_facecolor(BG)
    ax.fill_between(x, vals, color=color, alpha=0.22, zorder=1)
    ax.plot(x, vals, color=color, linewidth=2.2, zorder=3)
    ax.scatter(x, vals, color=color, s=38, zorder=4, edgecolors=BG, linewidths=1.5)
    if vals:
        peak_i = vals.index(max(vals))
        if vals[peak_i] > 0:
            suffix = f" {unit}" if unit else ""
            ax.annotate(f"{vals[peak_i]:.0f}{suffix}", xy=(peak_i, vals[peak_i]),
                        xytext=(0, 10), textcoords="offset points",
                        ha="center", color="white", fontsize=9, fontweight="bold")
        # Met en avant le dernier point (semaine en cours) si distinct du pic
        last_i = len(vals) - 1
        if last_i != peak_i and vals[last_i] > 0:
            suffix = f" {unit}" if unit else ""
            ax.annotate(f"{vals[last_i]:.0f}{suffix}", xy=(last_i, vals[last_i]),
                        xytext=(0, 10), textcoords="offset points",
                        ha="center", color="#cccccc", fontsize=8.5, fontweight="bold")
    ax.set_title(title, loc="left", color="#e0e0e0", fontsize=11, fontweight="bold", pad=10)
    ax.set_xticks(x_ticks)
    if show_x_labels:
        ax.set_xticklabels(x_labels, color="#888888", fontsize=10, fontweight="bold")
        ax.tick_params(axis="x", length=0, pad=8)
    else:
        ax.set_xticklabels([])
        ax.tick_params(axis="x", length=0)
    max_v = max(vals) if vals and max(vals) > 0 else 10
    ax.set_ylim(0, max_v * 1.28)
    yticks = [0, round(max_v / 2), round(max_v)]
    suffix = f" {unit}" if unit else ""
    ax.set_yticks(yticks)
    ax.set_yticklabels([f"{v}{suffix}" for v in yticks], color="#888888", fontsize=9)
    ax.tick_params(axis="y", length=0)
    ax.yaxis.grid(True, color=GRID, linewidth=0.8, zorder=0)
    ax.xaxis.grid(False)
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.set_xlim(-0.5, len(x) - 0.5)


def generate_chart(sorted_weeks) -> io.BytesIO:
    """Graphique dark-mode : volume hebdo (km) en haut + charge COROS en bas
    (2 panneaux alignés dès qu'au moins une charge existe, sinon 1 panneau km)."""
    labels  = [data["start"]  for _, data in sorted_weeks]
    kms     = [data["km"]     for _, data in sorted_weeks]
    charges = [data.get("charge", 0.0) for _, data in sorted_weeks]
    has_load = any(c > 0 for c in charges)
    x = list(range(len(kms)))
    x_ticks, x_labels, last_month = [], [], None
    for i, d in enumerate(labels):
        if d.month != last_month:
            x_ticks.append(i); x_labels.append(MOIS_ABBR[d.month]); last_month = d.month

    BG = "#191919"; ORANGE = "#FC4C02"; BLUE = "#3B82F6"
    if has_load:
        fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 7.2), sharex=False)
        fig.patch.set_facecolor(BG)
        _draw_panel(ax1, x, kms, ORANGE, "km", "Volume hebdomadaire (km)",
                    x_ticks, x_labels, show_x_labels=False)
        _draw_panel(ax2, x, charges, BLUE, "", "Charge d'entraînement hebdomadaire (COROS)",
                    x_ticks, x_labels, show_x_labels=True)
    else:
        fig, ax1 = plt.subplots(figsize=(11, 4.5))
        fig.patch.set_facecolor(BG)
        _draw_panel(ax1, x, kms, ORANGE, "km", "Volume hebdomadaire (km)",
                    x_ticks, x_labels, show_x_labels=True)

    plt.tight_layout(pad=1.6, h_pad=2.0)
    buf = io.BytesIO()
    plt.savefig(buf, format="png", dpi=150, facecolor=BG)
    plt.close(fig); buf.seek(0)
    return buf

# ── VUES DISCORD ──────────────────────────────────────────────────────────────
class RessentisModal(ui.Modal, title="🏃 Ta séance du jour"):
    ressentis = ui.TextInput(label="Ressentis + FC moyenne à l'effort",
        style=discord.TextStyle.paragraph,
        placeholder="Ex: Bonne séance, jambes légères. FC moy: 145 bpm",
        min_length=2, max_length=500)
    km = ui.TextInput(label="Kilomètres réalisés",
        placeholder="Ex: 5.2", min_length=1, max_length=10)

    def __init__(self, row_index, km_col=COL_KM_JOUR, jour: date = None,
                 default_km: str = None, multi: bool = False):
        super().__init__()
        self.row_index = row_index
        self.km_col    = km_col   # colonne km_journee résolue par en-tête
        self.jour      = jour
        self.multi     = multi
        if default_km is not None:
            self.km.default = default_km

    async def on_submit(self, interaction: discord.Interaction):
        r = str(self.ressentis).strip(); k = str(self.km).strip().replace(",", ".")
        await interaction.response.defer()
        await asyncio.to_thread(_append_donnees_ressentis, self.row_index, r)
        await asyncio.to_thread(write_cell, self.row_index, self.km_col, k, True)
        quand = ""
        if self.jour and self.jour != aujourdhui():     # rattrapage d'un oubli
            quand = f" pour ta séance de {JOURS_FR[self.jour.strftime('%A')].lower()} {self.jour.strftime('%d/%m')}"
        if self.multi:
            # Multi-activité : on conserve le message initial pour que la muscu reste gérable
            await interaction.followup.send(
                content=(f"🏃✅ <@{DISCORD_USER_ID}> Course notée{quand} ! 🎉\n"
                         f"**Ressentis :** {r}\n**Km :** {k} km\n"
                         f"_Ta musculation du jour reste indépendante._"))
        else:
            await interaction.edit_original_response(
                content=(f"<@{DISCORD_USER_ID}> Super, c'est noté{quand} ! 🎉\n"
                         f"**Ressentis :** {r}\n**Km :** {k} km\nBravo pour la séance ! 🏃‍♂️🔥"),
                view=None)


# ── CE QUI A ÉTÉ ANNONCÉ SUR DISCORD AUJOURD'HUI ─────────────────────────────
# Photo de la séance (col C) et de la consigne du coach (col G) au moment où le
# bot les a annoncées. seance_watch_task compare le Sheet à cette photo : si Nico
# retouche la journée après le rappel de 2h00, Loys est prévenu au lieu de courir
# la mauvaise séance. En mémoire seulement : après un redéploiement, le premier
# passage se contente de reprendre la photo, sans notifier.
_annonce: dict = {}

def set_annonce(seance: str, note: str = "", d: str = None, type_seance: str = ""):
    """Mémorise l'état annoncé. À appeler APRÈS chaque écriture du bot en col C/E,
    sinon la surveillance prendrait le bot lui-même pour le coach."""
    _annonce.update({"date":   d or aujourdhui().isoformat(),
                     "seance": (seance or "").strip(),
                     "type":   (type_seance or "").strip(),
                     "note":   (note or "").strip()})


def est_repos(seance: str, type_seance: str = "") -> bool:
    """Journée de repos complet : aucune séance (ni course, ni muscu, ni mobilité…)."""
    if any(t.lower() != "repos" for t in tags_type(type_seance)):
        return False
    return (not (seance or "").strip()) or seance_type(seance) == "Repos"


# ── CHAQUE MESSAGE APPARTIENT À SA JOURNÉE ───────────────────────────────────
# Les boutons sont persistants : un message reste cliquable après minuit. Ils
# écrivent dans la journée (Paris) où le message a été posté, pas dans celle du
# clic. Une séance oubliée la veille se rattrape donc depuis son propre message,
# et un clic tardif ne peut jamais écrire dans la journée suivante, qui a son
# propre message à 2h00.
def jour_du_message(interaction: discord.Interaction) -> date:
    msg = interaction.message
    return msg.created_at.astimezone(PARIS).date() if msg else aujourdhui()


def date_du_message_coros(interaction: discord.Interaction) -> date:
    """Extrait la date (DD/MM/YYYY) d'un message (synchro COROS, !muscu, rappel),
    avec repli sur jour_du_message(). Permet de commenter une sortie de la veille
    ou de planifier une séance future depuis !muscu <date>."""
    msg = interaction.message
    if msg and msg.content:
        m = re.search(r"(\d{2})/(\d{2})/(\d{4})", msg.content)
        if m:
            try:
                return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            except ValueError:
                pass
    return jour_du_message(interaction)


class CorosRessentisModal(ui.Modal, title="📝 Tes ressentis (synchro COROS)"):
    ressentis = ui.TextInput(
        label="Ressentis, douleurs, remarques",
        style=discord.TextStyle.paragraph,
        placeholder="Ex: Bonnes jambes, un peu de raideur bas du dos sur la fin",
        min_length=2, max_length=800)

    def __init__(self, row_index: int, jour: date, edit_original: bool = True):
        super().__init__()
        self.row_index     = row_index
        self.jour          = jour
        self.edit_original = edit_original

    async def on_submit(self, interaction: discord.Interaction):
        r = str(self.ressentis).strip()
        await interaction.response.defer()
        rows = await asyncio.to_thread(get_rows, True)
        existant = ""
        if self.row_index < len(rows) and len(rows[self.row_index]) > COL_RESSENTIS:
            existant = rows[self.row_index][COL_RESSENTIS].strip()
        nouveau = f"{existant}\n\nRessentis : {r}" if existant else r
        await asyncio.to_thread(write_cell, self.row_index, COL_RESSENTIS, nouveau)
        date_fr = self.jour.strftime("%d/%m/%Y")
        orig = interaction.message.content if (interaction.message and interaction.message.content) else ""
        if self.edit_original and "C'est déjà noté" in orig:
            base_msg = orig.split("\n\nC'est déjà noté")[0]
            await interaction.edit_original_response(
                content=f"{base_msg}\n\n✅ **Ressentis ajoutés ({date_fr}) :** {r}",
                view=None)
        elif self.edit_original and interaction.message and not interaction.message.flags.ephemeral:
            await interaction.edit_original_response(
                content=(f"🏃✅ <@{DISCORD_USER_ID}> Séance du **{date_fr}** complétée ! 🎉\n"
                         f"**Ressentis :** {r}\n_Tes données COROS (km, splits, FC, charge) sont conservées._"),
                view=None)
        else:
            await interaction.followup.send(
                content=f"🏃✅ <@{DISCORD_USER_ID}> **Ressentis ajoutés ({date_fr}) :** {r}")


async def _nettoyer_bouton_coros_recent(channel, date_fr: str, custom_id: str,
                                        split_marker: str, closing_line: str) -> bool:
    """Si une notif COROS pour `date_fr` vient d'arriver pendant que Loys saisissait
    ses ressentis dans une modale, retire son bouton « Ajouter mes ressentis » pour
    éviter toute demande en double."""
    if not channel or not bot.user:
        return False
    try:
        async for msg in channel.history(limit=10):
            if msg.author.id != bot.user.id:
                continue
            if date_fr not in (msg.content or ""):
                continue
            has_btn = any(
                getattr(child, "custom_id", None) == custom_id
                for row in (msg.components or [])
                for child in getattr(row, "children", [])
            )
            if not has_btn:
                continue
            base = (
                msg.content.split(split_marker)[0].rstrip()
                if split_marker in msg.content
                else msg.content
            )
            await msg.edit(content=f"{base}\n\n{closing_line}", view=None)
            return True
    except Exception as e:
        print(f"⚠️ Nettoyage bouton COROS ({date_fr}) ignoré : {e}")
    return False


class RessentisSeulsModal(ui.Modal, title="📝 Tes ressentis"):
    """Enregistre uniquement les ressentis en col F SANS toucher Km_journee (col H) :
    utile pour une séance sans course (Mobilité) ou pour noter ses sensations avant
    la synchro COROS sans bloquer l'import automatique des km/splits/FC."""
    ressentis = ui.TextInput(
        label="Ressentis, douleurs, remarques",
        style=discord.TextStyle.paragraph,
        placeholder="Ex: Bonnes sensations, jambes un peu lourdes au début",
        min_length=2, max_length=800)

    def __init__(self, row_index: int, jour: date, edit_original: bool = False,
                 non_course: bool = False):
        super().__init__()
        self.row_index     = row_index
        self.jour          = jour
        self.edit_original = edit_original
        self.non_course    = non_course

    async def on_submit(self, interaction: discord.Interaction):
        r = str(self.ressentis).strip()
        await interaction.response.defer()
        rows = await asyncio.to_thread(get_rows, True)
        existant = ""
        km_already = ""
        if self.row_index < len(rows):
            row = rows[self.row_index]
            if len(row) > COL_RESSENTIS:
                existant = row[COL_RESSENTIS].strip()
            kmc = km_jour_col(rows)
            if len(row) > kmc:
                km_already = row[kmc].strip()
        nouveau = f"{existant}\n\nRessentis : {r}" if existant else r
        await asyncio.to_thread(write_cell, self.row_index, COL_RESSENTIS, nouveau)
        date_fr = self.jour.strftime("%d/%m/%Y")
        if self.non_course:
            txt = f"✅ <@{DISCORD_USER_ID}> Séance du **{date_fr}** validée !\n**Ressentis :** {r}"
        elif km_already:
            # Cas rare : la synchro COROS s'est terminée pendant que Loys tapait dans la modale
            await _nettoyer_bouton_coros_recent(
                interaction.channel,
                date_fr,
                "btn_coros_ressentis",
                "\n\nC'est déjà noté",
                "✅ **Séance complète dans le tableur** (ressentis enregistrés ci-dessous).",
            )
            txt = (
                f"🏃✅ <@{DISCORD_USER_ID}> **Ressentis enregistrés ({date_fr}) :** {r}\n"
                f"_Séance complète avec tes données COROS ({km_already} km) déjà dans le tableur ! 🎉_"
            )
        else:
            txt = (f"📝 <@{DISCORD_USER_ID}> **Ressentis enregistrés ({date_fr}) :** {r}\n"
                   f"_Tes km, splits, FC et charge seront ajoutés automatiquement dès la synchro COROS._")
        if self.edit_original and interaction.message and not interaction.message.flags.ephemeral:
            await interaction.edit_original_response(content=txt, view=None)
        else:
            await interaction.followup.send(content=txt)


class CompleterRessentisView(ui.View):
    """Bouton secondaire (éphémère) si Loys clique sur ✅ Séance faite alors que la
    séance est déjà complète (km + ressentis), au cas où il voudrait ajouter une remarque."""
    def __init__(self, row_index: int, jour: date):
        super().__init__(timeout=180)
        self.row_index = row_index
        self.jour      = jour

    @ui.button(label="➕ Compléter mes ressentis", style=discord.ButtonStyle.secondary)
    async def completer(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_modal(
            CorosRessentisModal(self.row_index, self.jour, edit_original=False))


class SyncFallbackView(ui.View):
    """Options de secours (éphémères) quand une sortie n'est pas encore remontée sur COROS
    ou pour une sortie réalisée sans montre."""
    def __init__(self, row_index: int, km_col: int, jour: date,
                 multi: bool = False, has_ressentis: bool = False):
        super().__init__(timeout=180)
        self.row_index = row_index
        self.km_col    = km_col
        self.jour      = jour
        self.multi     = multi
        if has_ressentis:
            self.ressentis_seuls.label = "➕ Compléter mes ressentis"
            self.ressentis_seuls.style = discord.ButtonStyle.secondary

    @ui.button(label="📝 Noter mes ressentis seuls", style=discord.ButtonStyle.primary)
    async def ressentis_seuls(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_modal(
            RessentisSeulsModal(self.row_index, self.jour, edit_original=False))

    @ui.button(label="✍️ Saisie manuelle (+ km)", style=discord.ButtonStyle.secondary)
    async def saisie_manuelle(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_modal(
            RessentisModal(self.row_index, self.km_col, self.jour, multi=self.multi))


class MuscuRessentisFallbackView(ui.View):
    """Bouton de secours (éphémère) si aucune séance muscu n'est détectée sur COROS."""
    def __init__(self, jour: date, nom: str = "Musculation"):
        super().__init__(timeout=180)
        self.jour = jour
        self.nom  = nom or "Musculation"

    @ui.button(label="📝 Valider mes ressentis muscu", style=discord.ButtonStyle.primary)
    async def valider_muscu(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_modal(MuscuRessentisModal(self.jour, nom=self.nom))


# Verrou anti-double-clic en mémoire : empêche de lancer 2 synchros/créations
# concurrentes si Loys reclique pendant qu'une opération tourne déjà.
_active_ops: set[str] = set()


class _LiveProgress:
    """Message Discord mis à jour en temps réel étape par étape (<200 ms au clic)
    pour que Loys voie toujours exactement ce qui se passe en arrière-plan."""
    def __init__(self, msg: discord.Message, title: str, first_step: str = ""):
        self.msg = msg
        self.title = title
        self.done: list[str] = []
        self.current: str = first_step
        self._lock = asyncio.Lock()
        self._finished = False

    def render(self) -> str:
        lines = [f"⏳ **{self.title}**"]
        for d in self.done:
            lines.append(f"> ✅ {d}")
        if self.current:
            lines.append(f"> 🔄 **{self.current}**")
        return "\n".join(lines)

    async def step(self, current: str, mark_prev_done: str | None = None):
        async with self._lock:
            if self._finished:
                return
            if mark_prev_done:
                self.done.append(mark_prev_done)
            self.current = current
            try:
                await self.msg.edit(content=self.render())
            except Exception as e:
                print(f"⚠️ Progress edit ignoré : {e}")

    async def finish(self, content: str, view: ui.View | None = None):
        async with self._lock:
            self._finished = True
            try:
                await self.msg.edit(content=content, view=view)
            except Exception as e:
                print(f"⚠️ Progress finish edit ignoré : {e}")


def _make_progress_cb(prog: _LiveProgress, loop: asyncio.AbstractEventLoop):
    """Callback thread-safe à passer aux fonctions bloquantes dans asyncio.to_thread."""
    def _cb(done_label: str | None, next_label: str):
        try:
            asyncio.run_coroutine_threadsafe(
                prog.step(next_label, mark_prev_done=done_label), loop
            )
        except Exception:
            pass
    return _cb


class _OuvrirRessentisView(ui.View):
    """Bouton direct pour ouvrir RessentisSeulsModal (séance sans course après réponse initiale)."""
    def __init__(self, row_index: int, jour: date, non_course: bool = True):
        super().__init__(timeout=180)
        self.row_index = row_index
        self.jour = jour
        self.non_course = non_course

    @ui.button(label="📝 Noter mes ressentis", style=discord.ButtonStyle.primary)
    async def ouvrir(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_modal(
            RessentisSeulsModal(self.row_index, self.jour, edit_original=True, non_course=self.non_course)
        )


async def _traiter_seance_course_faite(interaction: discord.Interaction, multi: bool = False):
    """Flux principal du bouton « ✅ Séance faite » / « ✅ Course faite » :
    - Verrou anti-double-clic instantané si une synchro tourne déjà pour cette date.
    - Réponse visuelle immédiate (<200 ms) mise à jour en temps réel à chaque étape
      (lecture planning → connexion COROS → laps & formatage IA → écriture tableur).
    - Si déjà synchronisée (km déjà renseignés) → ouvre les ressentis seuls ou confirme."""
    jour = date_du_message_coros(interaction)
    date_iso = jour.isoformat()
    date_fr = jour.strftime("%d/%m/%Y")
    op_key = f"run:{date_iso}"

    if op_key in _active_ops:
        await interaction.response.send_message(
            f"⏳ Une synchro COROS est déjà en cours pour le **{date_fr}** — regarde le message d'avancement juste au-dessus !",
            ephemeral=True,
        )
        return

    # Chemin instantané (0 ms) si le cache mémoire montre déjà une séance sans course ou déjà synchronisée
    cached_rows = _get_cached_rows_instant()
    if cached_rows is not None:
        c_idx = find_row(cached_rows, date_iso)
        if c_idx is not None:
            c_row = cached_rows[c_idx]
            c_seance = c_row[COL_SEANCE].strip() if len(c_row) > COL_SEANCE else ""
            c_typ = type_de_ligne(cached_rows, c_idx)
            c_kmc = km_jour_col(cached_rows)
            c_km = c_row[c_kmc].strip() if len(c_row) > c_kmc else ""
            c_ress = c_row[COL_RESSENTIS].strip() if len(c_row) > COL_RESSENTIS else ""
            c_user_ress = _extract_user_running_ressentis(c_ress, before_import=False)
            if not multi:
                c_sans_course = (
                    not any(t.lower() in _TYPES_COURSE for t in tags_type(c_typ))
                    and (not c_seance or seance_type(c_seance) in ("Repos", "Renfo", "Mobilité"))
                )
                if c_sans_course:
                    await interaction.response.send_modal(
                        RessentisSeulsModal(c_idx, jour, edit_original=True, non_course=True))
                    return
            if c_km:
                if c_user_ress:
                    await interaction.response.send_message(
                        content=(
                            f"✅ Ta séance du **{date_fr}** est déjà complète (**{c_km} km** + ressentis enregistrés) :\n"
                            f"{_format_ressentis_quote(c_user_ress)}\n\n"
                            f"_Tu peux ajouter un complément si besoin :_"
                        ),
                        view=CompleterRessentisView(c_idx, jour),
                        ephemeral=True,
                    )
                    return
                await interaction.response.send_modal(
                    CorosRessentisModal(c_idx, jour, edit_original=not multi))
                return

    _active_ops.add(op_key)
    try:
        # Accusé de réception visible immédiat (<200 ms) — plus jamais de bouton silencieux !
        await interaction.response.send_message(
            content=f"⏳ **Synchro COROS — {date_fr}**\n> 🔄 **1/4 — Lecture du planning Google Sheets…**"
        )
        status_msg = await interaction.original_response()
        prog = _LiveProgress(status_msg, f"Synchro COROS — {date_fr}", "1/4 — Lecture du planning Google Sheets…")

        rows = await asyncio.to_thread(get_rows, True)
        row_idx = find_row(rows, date_iso)
        if row_idx is None:
            await prog.finish(f"❌ Aucune séance trouvée pour le **{date_fr}** dans `Données Loys`.")
            return

        row        = rows[row_idx]
        seance_txt = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else ""
        typ_txt    = type_de_ligne(rows, row_idx)
        kmc        = km_jour_col(rows)
        km_val     = row[kmc].strip() if len(row) > kmc else ""
        ress_cell  = row[COL_RESSENTIS].strip() if len(row) > COL_RESSENTIS else ""
        existing_user_ress = _extract_user_running_ressentis(ress_cell, before_import=False)

        if not multi:
            sans_course = (
                not any(t.lower() in _TYPES_COURSE for t in tags_type(typ_txt))
                and (not seance_txt or seance_type(seance_txt) in ("Repos", "Renfo", "Mobilité"))
            )
            if sans_course:
                await prog.finish(
                    f"🧘 Séance sans course (**{date_fr}**) — clique ci-dessous pour noter tes ressentis 👇",
                    view=_OuvrirRessentisView(row_idx, jour, non_course=True),
                )
                return

        if km_val:
            if existing_user_ress:
                await prog.finish(
                    content=(
                        f"✅ Ta séance du **{date_fr}** est déjà complète (**{km_val} km** + ressentis enregistrés) :\n"
                        f"{_format_ressentis_quote(existing_user_ress)}\n\n"
                        f"_Tu peux ajouter un complément si besoin :_"
                    ),
                    view=CompleterRessentisView(row_idx, jour),
                )
            else:
                await prog.finish(
                    content=(
                        f"⌚ Ta sortie COROS du **{date_fr}** (**{km_val} km**) est déjà enregistrée dans le tableur !\n"
                        f"Clique ci-dessous pour ajouter tes ressentis 👇"
                    ),
                    view=CorosRessentisView(),
                )
            return

        await prog.step("2/4 — Connexion à COROS & recherche de ta sortie…", mark_prev_done="1/4 — Planning vérifié")

        direct_err = ""
        if _coros_direct_enabled():
            try:
                cb = _make_progress_cb(prog, asyncio.get_running_loop())
                res = await asyncio.to_thread(_sync_coros_running_day_direct, jour, row_idx, rows, on_progress=cb)
                status = res.get("status")
                items = res.get("items") or []
                already_ress = res.get("existing_ressentis", "")
                if status == "imported" and items:
                    view_out = None if already_ress else CorosRessentisView()
                    first_it = items[0]
                    first_msg = _format_coros_running_discord_msg(
                        jour, first_it["preview"],
                        first_it["km_total"] if (not multi and len(items) == 1) else first_it["km"],
                        training_load=first_it.get("training_load"),
                        existing_ressentis=already_ress,
                    )
                    await prog.finish(content=first_msg, view=view_out)
                    for it in items[1:]:
                        extra_msg = _format_coros_running_discord_msg(
                            jour, it["preview"], it["km"],
                            training_load=it.get("training_load"),
                            existing_ressentis=already_ress,
                        )
                        if view_out is not None:
                            await interaction.channel.send(content=extra_msg, view=view_out)
                        else:
                            await interaction.channel.send(content=extra_msg)
                    # Retire les anciens boutons du rappel d'origine (hors multi-activité) pour éviter tout reclic
                    if not multi and interaction.message and not interaction.message.flags.ephemeral:
                        try:
                            await interaction.message.edit(view=None)
                        except Exception:
                            pass
                    return
                if status == "already_imported":
                    if already_ress:
                        await prog.finish(
                            content=(
                                f"✅ Ta sortie COROS du **{date_fr}** est déjà enregistrée dans le tableur "
                                f"avec tes ressentis :\n{_format_ressentis_quote(already_ress)}"
                            ),
                            view=None,
                        )
                    else:
                        await prog.finish(
                            content=(
                                f"⌚ Ta sortie COROS du **{date_fr}** est déjà enregistrée dans le tableur !\n"
                                f"Clique ci-dessous pour ajouter tes ressentis 👇"
                            ),
                            view=CorosRessentisView(),
                        )
                    return
                if status == "not_found":
                    if existing_user_ress:
                        txt_nf = (
                            f"⌚ **Aucune sortie course détectée sur COROS pour le {date_fr}.**\n"
                            f"Tes ressentis sont déjà enregistrés ✅. Ouvre l'app COROS sur ton téléphone "
                            f"pour synchroniser ta montre, puis reclique sur **✅ Séance faite** "
                            f"(ou saisis tes km manuellement si sortie sans montre) :"
                        )
                    else:
                        txt_nf = (
                            f"⌚ **Aucune sortie course détectée sur COROS pour le {date_fr}.**\n"
                            f"Ouvre l'app COROS sur ton téléphone pour synchroniser ta montre, "
                            f"puis reclique sur **✅ Séance faite**.\n\n"
                            f"Ou si tu veux noter tes ressentis tout de suite (ou sortie sans montre) :"
                        )
                    await prog.finish(
                        content=txt_nf,
                        view=SyncFallbackView(row_idx, kmc, jour, multi=multi, has_ressentis=bool(existing_user_ress)),
                    )
                    return
            except Exception as e:
                print(f"⚠️ Synchro directe COROS course échouée ({date_iso}) : {e}")
                direct_err = str(e)

        # Repli : déclenchement immédiat de la routine cloud (si CLAUDE_ROUTINE_TOKEN configuré)
        await prog.step(
            "Déclenchement de la routine de secours…",
            mark_prev_done="Synchro directe COROS indisponible" if direct_err else None,
        )
        fired, reason = await asyncio.to_thread(
            fire_claude_routine,
            f"SYNC_SEANCE_IMMEDIAT date={date_iso} (importer la sortie course/muscu COROS de cette date puis poster sur Discord)",
        )
        warn = f"\n_⚠️ Synchro directe COROS indisponible ({direct_err})_" if direct_err else ""
        if fired:
            if existing_user_ress:
                await prog.finish(
                    content=(
                        f"⌚ **Synchro COROS lancée pour le {date_fr} !**{warn}\n"
                        f"Tes ressentis sont déjà enregistrés ✅ — tes km, splits, FC et charge vont arriver "
                        f"ici dans ~20–30 s et compléter ta séance automatiquement."
                    ),
                )
            else:
                await prog.finish(
                    content=(
                        f"⌚ **Synchro COROS lancée pour le {date_fr} !**{warn}\n"
                        f"Tes km, splits, FC et charge vont arriver ici dans ~20–30 s avec le bouton "
                        f"**📝 Ajouter mes ressentis**.\n\n"
                        f"_Ou tu peux déjà noter tes ressentis seuls (sans km) ci-dessous — ils seront fusionnés automatiquement :_"
                    ),
                    view=SyncFallbackView(row_idx, kmc, jour, multi=multi),
                )
        else:
            run = int(next_routine_run().timestamp())
            if existing_user_ress:
                await prog.finish(
                    content=(
                        f"⌚ **Synchro COROS directe indisponible.**{warn}\n"
                        f"Prochain passage automatique : <t:{run}:t> (<t:{run}:R>).\n\n"
                        f"Tes ressentis sont déjà enregistrés ✅ — tes km, splits, FC et charge COROS "
                        f"seront ajoutés automatiquement au prochain passage :"
                    ),
                    view=SyncFallbackView(row_idx, kmc, jour, multi=multi, has_ressentis=True),
                )
            else:
                await prog.finish(
                    content=(
                        f"⌚ **Synchro COROS directe indisponible.**{warn}\n"
                        f"Prochain passage automatique : <t:{run}:t> (<t:{run}:R>).\n\n"
                        f"Tu peux déjà noter tes **ressentis seuls** maintenant — tes km, splits, FC et "
                        f"charge COROS seront ajoutés automatiquement sans rien écraser :"
                    ),
                    view=SyncFallbackView(row_idx, kmc, jour, multi=multi),
                )
    finally:
        _active_ops.discard(op_key)


class CorosRessentisView(ui.View):
    """Vue persistante sur les notifications de synchro COROS : ajoute les
    ressentis de Loys sans écraser les km/splits/FC déjà importés."""
    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="📝 Ajouter mes ressentis", style=discord.ButtonStyle.primary,
               custom_id="btn_coros_ressentis")
    async def ajouter_ressentis(self, interaction: discord.Interaction, button: ui.Button):
        jour = date_du_message_coros(interaction)
        rows = await asyncio.to_thread(get_rows)
        row_idx = find_row(rows, jour.isoformat())
        if row_idx is None:
            await interaction.response.send_message(
                f"❌ Aucune ligne trouvée pour le {jour.strftime('%d/%m/%Y')} dans le planning.",
                ephemeral=True)
            return
        await interaction.response.send_modal(CorosRessentisModal(row_idx, jour))


class CorosMuscuRessentisModal(ui.Modal, title="💪 Tes ressentis muscu (COROS)"):
    ressentis = ui.TextInput(
        label="Ressentis, charges, remarques muscu",
        style=discord.TextStyle.paragraph,
        placeholder="Ex: Bonnes sensations sur le DC 4x10, léger tiraillement épaule",
        min_length=2, max_length=800)

    def __init__(self, jour: date):
        super().__init__()
        self.jour = jour

    async def on_submit(self, interaction: discord.Interaction):
        r = str(self.ressentis).strip()
        date_iso = self.jour.isoformat()
        date_fr = self.jour.strftime("%d/%m/%Y")
        await interaction.response.defer()
        await asyncio.to_thread(
            upsert_muscu_entry, date_iso, statut_seance="done",
            ressentis_append=f"Ressentis : {r}",
        )
        rows = await asyncio.to_thread(get_rows)
        row_idx = find_row(rows, date_iso)
        if row_idx is not None:
            await asyncio.to_thread(_append_donnees_ressentis, row_idx, f"💪 Ressentis muscu : {r}", rows)
        base_msg = (interaction.message.content.split("\n\nNotée séparément")[0]
                    if interaction.message and interaction.message.content else f"💪⌚ Muscu du {date_fr}")
        await interaction.edit_original_response(
            content=f"{base_msg}\n\n✅ **Ressentis muscu ajoutés ({date_fr}) :** {r}",
            view=None)


class CorosMuscuRessentisView(ui.View):
    """Vue persistante sur les notifications d'import COROS musculation."""
    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="📝 Ajouter mes ressentis muscu", style=discord.ButtonStyle.primary,
               custom_id="btn_coros_muscu_ressentis")
    async def ajouter_ressentis_muscu(self, interaction: discord.Interaction, button: ui.Button):
        jour = date_du_message_coros(interaction)
        await interaction.response.send_modal(CorosMuscuRessentisModal(jour))


def _sync_status_line(fired: bool, reason: str) -> str:
    """Ligne claire sur l'envoi COROS (immédiat via API trigger ou prochain cron)."""
    if fired:
        return "⌚ **Envoi vers COROS lancé immédiatement** (résultat sur Discord dans ~20–30 s) !"
    run = int(next_routine_run().timestamp())
    if reason == "not_configured":
        return (f"⏳ **Synchro COROS prévue au prochain passage** : <t:{run}:t> (<t:{run}:R>).\n"
                f"_Astuce : ajoute `CLAUDE_ROUTINE_TOKEN` sur Railway pour un envoi instantané._")
    return (f"⚠️ Déclenchement immédiat indisponible ({reason}) — "
            f"synchro COROS au prochain passage : <t:{run}:t> (<t:{run}:R>).")


class PlanifMuscuModal(ui.Modal, title="💪 Prévoir ma séance de muscu"):
    """Planifie la musculation du jour (ou d'une date cible) dans l'onglet « Musculation »
    SANS jamais écraser la séance course de Nico dans « Données Loys », puis déclenche
    la synchro COROS immédiate."""
    nom = ui.TextInput(
        label="Nom de la séance (ou modèle COROS)",
        placeholder="Ex: Haut du corps, Renfo coureur, Full body",
        min_length=2, max_length=100)
    programme = ui.TextInput(
        label="Exercices / détails (optionnel)",
        style=discord.TextStyle.paragraph,
        placeholder="Ex: Gainage 3x1'30, DC barre 4x10 (3'), Tractions 4x8, Fentes 3x10",
        required=False, max_length=1000)

    def __init__(self, jour: date, default_nom: str = "", default_prog: str = ""):
        super().__init__()
        self.jour = jour
        if default_nom:
            self.nom.default = default_nom[:100]
        if default_prog:
            self.programme.default = default_prog[:1000]

    async def on_submit(self, interaction: discord.Interaction):
        nom_txt = str(self.nom).strip()
        prog_txt = str(self.programme).strip()
        date_iso = self.jour.isoformat()
        date_fr = f"{JOURS_FR[self.jour.strftime('%A')]} {self.jour.strftime('%d/%m/%Y')}"
        op_key = f"planif:{date_iso}"

        if op_key in _active_ops:
            await interaction.response.send_message(
                f"⏳ Création d'une séance muscu déjà en cours pour le **{date_fr}** — regarde le message d'avancement juste au-dessus !",
                ephemeral=True,
            )
            return

        _active_ops.add(op_key)
        try:
            first_step = f"1/3 — Préparation du programme « {nom_txt} »…"
            await interaction.response.send_message(
                content=f"⏳ **Création séance muscu — {date_fr}**\n> 🔄 **{first_step}**"
            )
            status_msg = await interaction.original_response()
            prog = _LiveProgress(status_msg, f"Création séance muscu — {date_fr}", first_step)

            if _coros_direct_enabled():
                try:
                    cb = _make_progress_cb(prog, asyncio.get_running_loop())
                    res = await asyncio.to_thread(
                        _schedule_custom_strength_direct, nom_txt, prog_txt, date_iso, on_progress=cb
                    )
                    coros_id = (
                        res.get("workout_id")
                        or res.get("plan_program_id")
                        or res.get("id_in_plan")
                        or res.get("entity_id")
                        or ""
                    )
                    await asyncio.gather(
                        asyncio.to_thread(
                            upsert_muscu_entry, date_iso,
                            nom=nom_txt, programme=prog_txt,
                            coros_workout_id=str(coros_id), statut_coros="done", statut_seance="planned",
                        ),
                        asyncio.to_thread(_log_suivi_coros_push_strength, date_iso, str(coros_id), nom_txt),
                    )

                    details = ""
                    if res.get("mode") == "custom" and res.get("exercises"):
                        summary = coros_api.format_exercises_summary(res["exercises"])
                        details = f"\n{summary}"
                        if res.get("unmatched"):
                            unm = ", ".join(res["unmatched"][:5])
                            details += f"\n_ℹ️ Non reconnus par le catalogue COROS (conservés dans le sheet) : {unm}_"
                    await prog.finish(
                        content=(
                            f"💪⌚ <@{DISCORD_USER_ID}> **Musculation créée et envoyée sur ton calendrier COROS ({date_fr}) :** **{nom_txt}**"
                            f"{details}\n\n"
                            f"✅ **Prête à synchroniser !** Ouvre ton app COROS pour l'envoyer sur ta montre.\n"
                            f"_Enregistrée dans `Musculation` — ta course du jour reste totalement intacte._"
                        )
                    )
                    return
                except Exception as e:
                    print(f"⚠️ Envoi direct COROS muscu échoué ({date_iso}) : {e}")
                    direct_err = str(e)
            else:
                direct_err = ""

            # Garde-fou anti-template : si Loys a saisi SES propres exercices (`prog_txt` non vide)
            # et que l'API directe COROS n'est pas active/dispo, ne JAMAIS déclencher la routine
            # MCP (qui ne peut pas créer d'exercices custom et risquerait de caler un template).
            prog_bloc = ""
            if prog_txt:
                prog_bloc = "\n" + "\n".join(f"> {l}" for l in prog_txt.splitlines() if l.strip())
            if prog_txt:
                await asyncio.to_thread(
                    upsert_muscu_entry, date_iso,
                    nom=nom_txt, programme=prog_txt,
                    coros_workout_id="", statut_coros="manual_only", statut_seance="planned",
                )
                raison = (
                    f"erreur API directe COROS (`{direct_err}`)"
                    if direct_err
                    else "`COROS_EMAIL` et `COROS_PASSWORD` non configurés"
                )
                await prog.finish(
                    content=(
                        f"💪 <@{DISCORD_USER_ID}> **Musculation enregistrée pour {date_fr} :** **{nom_txt}**"
                        f"{prog_bloc}\n\n"
                        f"⚠️ **Non envoyée sur ta montre COROS** ({raison}).\n"
                        f"_Je n'ai volontairement PAS mis un modèle pré-enregistré à la place pour ne pas fausser tes exercices._"
                    )
                )
                return

            await asyncio.to_thread(
                upsert_muscu_entry, date_iso,
                nom=nom_txt, programme=prog_txt,
                coros_workout_id="", statut_coros="pending", statut_seance="planned",
            )
            fired, reason = await asyncio.to_thread(
                fire_claude_routine,
                f"SYNC_MUSCU_IMMEDIAT date={date_iso} nom={nom_txt} (modèle exact biblio uniquement, ne pas toucher la course du jour)",
            )
            warn_bloc = f"\n⚠️ _Envoi direct COROS indisponible : {direct_err}_" if direct_err else ""
            await prog.finish(
                content=(
                    f"💪 <@{DISCORD_USER_ID}> **Musculation prévue pour {date_fr} :** **{nom_txt}**"
                    f"{prog_bloc}{warn_bloc}\n\n"
                    f"{_sync_status_line(fired, reason)}\n"
                    f"_Enregistrée dans l'onglet `Musculation` — ta course du jour reste intacte._"
                )
            )
        finally:
            _active_ops.discard(op_key)


class ChoixBiblioMuscuView(ui.View):
    """Sélecteur éphémère affiché quand la bibliothèque COROS contient des séances
    musculation prêtes à être planifiées en 1 clic sur la montre."""
    def __init__(self, jour: date, lib_items: list[dict], existing: dict | None = None):
        super().__init__(timeout=180)
        self.jour = jour
        self.lib_by_id = {it["workout_id"]: it["nom"] for it in lib_items[:25]}
        self.existing = existing

        options = [
            discord.SelectOption(label=it["nom"][:100], value=it["workout_id"])
            for it in lib_items[:25]
        ]
        sel = ui.Select(
            placeholder="⌚ Choisir une séance de ta bibliothèque COROS…",
            options=options, min_values=1, max_values=1,
        )
        sel.callback = self._on_select
        self.add_item(sel)

    async def _on_select(self, interaction: discord.Interaction):
        wid = interaction.data["values"][0]
        nom = self.lib_by_id.get(wid, "Musculation")
        date_iso = self.jour.isoformat()
        date_fr = f"{JOURS_FR[self.jour.strftime('%A')]} {self.jour.strftime('%d/%m/%Y')}"
        op_key = f"planif:{date_iso}"

        if op_key in _active_ops:
            await interaction.response.send_message(
                f"⏳ Planification muscu déjà en cours pour le **{date_fr}** — patience quelques secondes !",
                ephemeral=True,
            )
            return

        _active_ops.add(op_key)
        try:
            await interaction.response.edit_message(
                content=f"⏳ Envoi de **{nom}** sur ton calendrier COROS ({date_fr})…",
                view=None,
            )
            if _coros_direct_enabled():
                try:
                    await asyncio.to_thread(coros_api.schedule_library_workout, wid, date_iso)
                    await asyncio.gather(
                        asyncio.to_thread(
                            upsert_muscu_entry, date_iso,
                            nom=nom, coros_workout_id=wid, statut_coros="done", statut_seance="planned",
                        ),
                        asyncio.to_thread(_log_suivi_coros_push_strength, date_iso, wid, nom),
                    )
                    await interaction.edit_original_response(content="✅ Séance envoyée sur COROS !", view=None)
                    await interaction.channel.send(
                        content=(
                            f"💪⌚ <@{DISCORD_USER_ID}> **Musculation envoyée sur ton calendrier COROS ({date_fr}) :** **{nom}** _(modèle COROS)_\n"
                            f"✅ **Prête à synchroniser !** Ouvre ton app COROS pour l'envoyer sur ta montre.\n"
                            f"_Ta course du jour reste totalement séparée._"
                        )
                    )
                    return
                except Exception as e:
                    print(f"⚠️ Planification directe modèle COROS échouée ({wid}, {date_iso}) : {e}")

            await asyncio.to_thread(
                upsert_muscu_entry, date_iso,
                nom=nom, coros_workout_id=wid, statut_coros="pending", statut_seance="planned",
            )
            fired, reason = await asyncio.to_thread(
                fire_claude_routine,
                f"SYNC_MUSCU_IMMEDIAT date={date_iso} workout_id={wid} nom={nom} (scheduleWorkout sur COROS, ne pas toucher la course)",
            )
            await interaction.edit_original_response(content="✅ Séance sélectionnée !", view=None)
            await interaction.channel.send(
                content=(
                    f"💪⌚ <@{DISCORD_USER_ID}> **Musculation prévue pour {date_fr} :** **{nom}** _(modèle COROS)_\n"
                    f"{_sync_status_line(fired, reason)}\n"
                    f"_Ta course du jour reste totalement séparée._"
                )
            )
        finally:
            _active_ops.discard(op_key)

    @ui.button(label="✍️ Saisir un programme libre", style=discord.ButtonStyle.secondary)
    async def programme_libre(self, interaction: discord.Interaction, button: ui.Button):
        ex = self.existing or {}
        await interaction.response.send_modal(
            PlanifMuscuModal(self.jour, default_nom=ex.get("nom", ""), default_prog=ex.get("programme", ""))
        )


class MuscuRessentisModal(ui.Modal, title="💪 Valider ma séance de muscu"):
    """Valide UNIQUEMENT la séance de musculation (multi-activité safe : ne touche
    JAMAIS Km_journee ni les ressentis course dans Données Loys)."""
    ressentis = ui.TextInput(
        label="Ressentis / exercices réalisés",
        style=discord.TextStyle.paragraph,
        placeholder="Ex: Séance faite, bonnes sensations DC 4x10 + gainage 3x1'30",
        min_length=2, max_length=600)

    def __init__(self, jour: date, nom: str = "Musculation"):
        super().__init__()
        self.jour = jour
        self.nom = nom or "Musculation"

    async def on_submit(self, interaction: discord.Interaction):
        r = str(self.ressentis).strip()
        date_iso = self.jour.isoformat()
        date_fr = f"{JOURS_FR[self.jour.strftime('%A')]} {self.jour.strftime('%d/%m/%Y')}"

        await interaction.response.defer()
        await asyncio.to_thread(
            upsert_muscu_entry, date_iso,
            nom=self.nom, statut_seance="done", ressentis_append=r,
        )
        rows = await asyncio.to_thread(get_rows)
        row_idx = find_row(rows, date_iso)
        if row_idx is not None:
            titre = f"💪 Musculation ({self.nom})" if self.nom and self.nom.lower() != "musculation" else "💪 Musculation"
            await asyncio.to_thread(_append_donnees_ressentis, row_idx, f"{titre} : {r}", rows)
        await _nettoyer_bouton_coros_recent(
            interaction.channel,
            self.jour.strftime("%d/%m/%Y"),
            "btn_coros_muscu_ressentis",
            "\n\nNotée séparément",
            "✅ **Séance muscu complète dans le tableur** (ressentis enregistrés ci-dessous).",
        )
        await interaction.followup.send(
            content=(
                f"💪✅ <@{DISCORD_USER_ID}> **Musculation validée ({date_fr}) !**\n"
                f"**Ressentis :** {r}\n"
                f"_Notée séparément dans `Musculation` + visible pour Nico (tes km course ne sont pas touchés)._"
            )
        )


class ChoixNonRealiseView(ui.View):
    """Jour multi-activité : évite de marquer par erreur la course non réalisée
    quand on voulait seulement sauter la muscu (ou l'inverse)."""
    def __init__(self, jour: date):
        super().__init__(timeout=120)
        self.jour = jour

    async def _marquer_course_non_realisee(self):
        date_iso = self.jour.isoformat()
        rows = await asyncio.to_thread(get_rows)
        row_idx = find_row(rows, date_iso)
        if row_idx is None:
            return False
        row = rows[row_idx]
        seance_txt = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else ""
        typ_txt = type_de_ligne(rows, row_idx)
        if "non réalisée" not in seance_txt.lower():
            base = seance_txt or "Course"
            nouveau = f"{base} - ❌ Non réalisée"
            await asyncio.to_thread(write_cell, row_idx, COL_SEANCE, nouveau)
            invalidate_seance_cache()
            if self.jour == aujourdhui():
                set_annonce(nouveau, _annonce.get("note", ""), type_seance=typ_txt)
        return True

    async def _marquer_muscu_non_realisee(self):
        await asyncio.to_thread(
            upsert_muscu_entry, self.jour.isoformat(),
            statut_coros="skipped", statut_seance="skipped",
        )

    @ui.button(label="🏃❌ Course uniquement", style=discord.ButtonStyle.danger)
    async def skip_course(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.defer(ephemeral=True)
        await self._marquer_course_non_realisee()
        await interaction.edit_original_response(
            content=f"🏃❌ Course du {self.jour.strftime('%d/%m')} marquée non réalisée (musculation conservée).",
            view=None)

    @ui.button(label="💪❌ Muscu uniquement", style=discord.ButtonStyle.danger)
    async def skip_muscu(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.defer(ephemeral=True)
        await self._marquer_muscu_non_realisee()
        await interaction.edit_original_response(
            content=f"💪❌ Musculation du {self.jour.strftime('%d/%m')} marquée non réalisée (course conservée).",
            view=None)

    @ui.button(label="❌ Les deux", style=discord.ButtonStyle.secondary)
    async def skip_both(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.defer(ephemeral=True)
        await self._marquer_course_non_realisee()
        await self._marquer_muscu_non_realisee()
        await interaction.edit_original_response(
            content=f"❌ Course et musculation du {self.jour.strftime('%d/%m')} marquées non réalisées.",
            view=None)


async def _ouvrir_planif_muscu(interaction: discord.Interaction):
    """Ouvre soit le sélecteur de modèles COROS (si bibliothèque non vide),
    soit directement la modale PlanifMuscuModal."""
    jour = date_du_message_coros(interaction)
    lib_items, muscu_map = await asyncio.gather(
        asyncio.to_thread(_get_strength_library_live),
        asyncio.to_thread(get_muscu_by_date),
    )
    existing = muscu_map.get(jour.isoformat())
    if lib_items:
        date_fr = f"{JOURS_FR[jour.strftime('%A')]} {jour.strftime('%d/%m/%Y')}"
        await interaction.response.send_message(
            content=(
                f"💪 **Planifier ta muscu ({date_fr})**\n"
                f"Choisis un modèle de ta bibliothèque COROS (envoi direct sur la montre) "
                f"ou saisis un programme libre :"
            ),
            view=ChoixBiblioMuscuView(jour, lib_items, existing),
            ephemeral=True,
        )
    else:
        ex = existing or {}
        await interaction.response.send_modal(
            PlanifMuscuModal(jour, default_nom=ex.get("nom", ""), default_prog=ex.get("programme", ""))
        )


async def _ouvrir_valider_muscu(interaction: discord.Interaction):
    jour = date_du_message_coros(interaction)
    date_iso = jour.isoformat()
    date_fr = jour.strftime("%d/%m/%Y")
    op_key = f"muscu:{date_iso}"

    if op_key in _active_ops:
        await interaction.response.send_message(
            f"⏳ Une synchro muscu COROS est déjà en cours pour le **{date_fr}** — regarde le message d'avancement juste au-dessus !",
            ephemeral=True,
        )
        return

    cached_m = _get_cached_muscu_instant()
    if not _coros_direct_enabled():
        muscu_map = cached_m if cached_m is not None else await asyncio.to_thread(get_muscu_by_date)
        nom = (muscu_map.get(date_iso) or {}).get("nom", "Musculation") or "Musculation"
        await interaction.response.send_modal(MuscuRessentisModal(jour, nom=nom))
        return
    if cached_m is not None:
        c_ex = cached_m.get(date_iso) or {}
        if (c_ex.get("statut_seance") or "").lower() == "done":
            await interaction.response.send_modal(
                MuscuRessentisModal(jour, nom=c_ex.get("nom", "Musculation") or "Musculation")
            )
            return

    _active_ops.add(op_key)
    try:
        await interaction.response.send_message(
            content=f"⏳ **Synchro muscu COROS — {date_fr}**\n> 🔄 **1/3 — Vérification du suivi muscu…**"
        )
        status_msg = await interaction.original_response()
        prog = _LiveProgress(status_msg, f"Synchro muscu COROS — {date_fr}", "1/3 — Vérification du suivi muscu…")

        muscu_map = await asyncio.to_thread(get_muscu_by_date, True)
        existing = muscu_map.get(date_iso) or {}
        nom = existing.get("nom", "Musculation") or "Musculation"
        if (existing.get("statut_seance") or "").lower() == "done":
            await prog.finish(
                content=(
                    f"💪✅ Ta séance muscu (**{nom}**, {date_fr}) est déjà enregistrée !\n"
                    f"Clique ci-dessous pour ajouter ou compléter tes ressentis 👇"
                ),
                view=MuscuRessentisFallbackView(jour, nom=nom),
            )
            return

        await prog.step(
            "2/3 — Connexion à COROS & recherche de ta séance muscu…",
            mark_prev_done="1/3 — Suivi muscu vérifié",
        )
        try:
            cb = _make_progress_cb(prog, asyncio.get_running_loop())
            res = await asyncio.to_thread(
                _sync_coros_strength_day_direct, jour, muscu_map=muscu_map, on_progress=cb
            )
            items = res.get("items") or []
            if res.get("status") == "imported" and items:
                already_s = res.get("existing_ressentis", "")
                view_s = None if already_s else CorosMuscuRessentisView()
                first_it = items[0]
                first_msg = _format_coros_strength_discord_msg(
                    jour, first_it["nom"], first_it["preview"],
                    training_load=first_it.get("training_load"),
                    existing_ressentis=already_s,
                )
                await prog.finish(content=first_msg, view=view_s)
                for it in items[1:]:
                    extra_msg = _format_coros_strength_discord_msg(
                        jour, it["nom"], it["preview"],
                        training_load=it.get("training_load"),
                        existing_ressentis=already_s,
                    )
                    if view_s is not None:
                        await interaction.channel.send(content=extra_msg, view=view_s)
                    else:
                        await interaction.channel.send(content=extra_msg)
                return
        except Exception as e:
            print(f"⚠️ Synchro directe COROS muscu échouée ({date_iso}) : {e}")

        await prog.finish(
            content=(
                f"💪 Aucune nouvelle séance muscu détectée sur COROS pour le **{date_fr}**.\n"
                f"Ouvre l'app COROS puis reclique, ou valide tes ressentis muscu directement 👇"
            ),
            view=MuscuRessentisFallbackView(jour, nom=nom),
        )
    finally:
        _active_ops.discard(op_key)


class SeanceMultiView(ui.View):
    """Vue persistante des jours MULTI-ACTIVITÉ (Course + Musculation) : chaque
    activité a ses propres actions, impossible de mélanger km course et muscu."""
    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="✅ Course faite", style=discord.ButtonStyle.success,
               custom_id="btn_multi_course_faite")
    async def course_faite(self, interaction: discord.Interaction, button: ui.Button):
        await _traiter_seance_course_faite(interaction, multi=True)

    @ui.button(label="💪 Prévoir ma muscu", style=discord.ButtonStyle.primary,
               custom_id="btn_prevoir_muscu")
    async def prevoir_muscu(self, interaction: discord.Interaction, button: ui.Button):
        await _ouvrir_planif_muscu(interaction)

    @ui.button(label="💪✅ Muscu faite", style=discord.ButtonStyle.success,
               custom_id="btn_muscu_faite")
    async def muscu_faite(self, interaction: discord.Interaction, button: ui.Button):
        await _ouvrir_valider_muscu(interaction)

    @ui.button(label="❌ Non réalisée", style=discord.ButtonStyle.danger,
               custom_id="btn_multi_non_realise")
    async def non_realise(self, interaction: discord.Interaction, button: ui.Button):
        jour = date_du_message_coros(interaction)
        await interaction.response.send_message(
            content=f"Quelle activité du **{jour.strftime('%d/%m')}** n'as-tu pas réalisée ?",
            view=ChoixNonRealiseView(jour),
            ephemeral=True,
        )


class MuscuOnlyView(ui.View):
    """Vue persistante des jours Musculation sans course (ex: Repos + Musculation,
    rappel muscu seule quand la course est déjà faite, ou commande !muscu)."""
    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="💪 Prévoir ma muscu", style=discord.ButtonStyle.primary,
               custom_id="btn_muscu_only_prevoir")
    async def prevoir_muscu(self, interaction: discord.Interaction, button: ui.Button):
        await _ouvrir_planif_muscu(interaction)

    @ui.button(label="💪✅ Muscu faite", style=discord.ButtonStyle.success,
               custom_id="btn_muscu_only_faite")
    async def muscu_faite(self, interaction: discord.Interaction, button: ui.Button):
        await _ouvrir_valider_muscu(interaction)

    @ui.button(label="❌ Non réalisée", style=discord.ButtonStyle.danger,
               custom_id="btn_muscu_non_realise")
    async def non_realise(self, interaction: discord.Interaction, button: ui.Button):
        jour = date_du_message_coros(interaction)
        date_iso = jour.isoformat()
        await interaction.response.defer()
        await asyncio.to_thread(
            upsert_muscu_entry, date_iso,
            statut_coros="skipped", statut_seance="skipped",
        )
        rows = await asyncio.to_thread(get_rows)
        row_idx = find_row(rows, date_iso)
        if row_idx is not None:
            row = rows[row_idx]
            seance_txt = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else ""
            typ_txt = type_de_ligne(rows, row_idx)
            # Ne marque COL_SEANCE non réalisée QUE s'il n'y a pas de course ce jour-là
            if not a_course(seance_txt, typ_txt) and "non réalisée" not in seance_txt.lower():
                base = seance_txt or "Musculation"
                nouveau = f"{base} - ❌ Non réalisée"
                await asyncio.to_thread(write_cell, row_idx, COL_SEANCE, nouveau)
                invalidate_seance_cache()
                if jour == aujourdhui():
                    set_annonce(nouveau, _annonce.get("note", ""), type_seance=typ_txt)
        await interaction.edit_original_response(
            content=f"💪❌ <@{DISCORD_USER_ID}> Musculation du **{jour.strftime('%d/%m/%Y')}** marquée non réalisée.",
            view=None)


async def programmer_seance_repos(interaction: discord.Interaction, jour: date,
                                  texte: str, typ: str, emoji: str,
                                  muscu_programme: str | None = None):
    """Jour de repos : écrit dans la ligne de `jour` (le jour du message) la
    séance que Loys s'est programmée (col C + type en col E), puis affiche les
    boutons de validation."""
    date_iso = jour.isoformat()
    date_fr = f"{JOURS_FR[jour.strftime('%A')]} {jour.strftime('%d/%m/%Y')}"
    op_key = f"planif:{date_iso}"

    if op_key in _active_ops:
        await interaction.response.send_message(
            f"⏳ Programmation déjà en cours pour le **{date_fr}** — regarde le message d'avancement juste au-dessus !",
            ephemeral=True,
        )
        return

    _active_ops.add(op_key)
    try:
        first_step = (
            "1/3 — Enregistrement dans Données Loys…"
            if muscu_programme is not None
            else "Enregistrement dans Données Loys…"
        )
        await interaction.response.send_message(
            content=f"⏳ **Programmation séance — {date_fr}**\n> 🔄 **{first_step}**"
        )
        status_msg = await interaction.original_response()
        prog = _LiveProgress(status_msg, f"Programmation séance — {date_fr}", first_step)

        rows    = await asyncio.to_thread(get_rows)
        row_idx = find_row(rows, date_iso)
        if row_idx is None:
            await prog.finish(
                f"❌ Aucune ligne pour le {jour.strftime('%d/%m')} dans le planning, impossible d'écrire."
            )
            return
        # Le mot « repos » est volontairement remplacé : la journée devient une
        # vraie séance pour tout le reste du bot (relance 21h05, récap hebdo,
        # graphe) qui teste la présence de « repos » dans la col C.
        await asyncio.to_thread(write_cell, row_idx, COL_SEANCE, texte)
        await asyncio.to_thread(write_cell, row_idx, COL_TYPE, typ)
        invalidate_seance_cache()
        if jour == aujourdhui():
            set_annonce(texte, _annonce.get("note", ""), type_seance=typ)
        extra_sync = ""
        view_out: ui.View = SeanceView()
        if muscu_programme is not None:
            await prog.step(
                "1/3 — Analyse de tes exercices & envoi sur COROS…",
                mark_prev_done="Planning Données Loys mis à jour",
            )
            pushed_direct = False
            direct_err = ""
            if _coros_direct_enabled():
                try:
                    cb = _make_progress_cb(prog, asyncio.get_running_loop())
                    res = await asyncio.to_thread(
                        _schedule_custom_strength_direct,
                        "Musculation", muscu_programme, date_iso, on_progress=cb,
                    )
                    coros_id = (
                        res.get("workout_id")
                        or res.get("plan_program_id")
                        or res.get("id_in_plan")
                        or res.get("entity_id")
                        or ""
                    )
                    await asyncio.gather(
                        asyncio.to_thread(
                            upsert_muscu_entry, date_iso,
                            nom="Musculation", programme=muscu_programme,
                            coros_workout_id=str(coros_id), statut_coros="done", statut_seance="planned",
                        ),
                        asyncio.to_thread(_log_suivi_coros_push_strength, date_iso, str(coros_id), "Musculation"),
                    )
                    ex_summary = (
                        "\n" + coros_api.format_exercises_summary(res["exercises"])
                        if res.get("exercises") else ""
                    )
                    extra_sync = (
                        f"{ex_summary}\n\n"
                        f"⌚ **Créée et envoyée directement sur ton calendrier COROS !** "
                        f"Ouvre l'app COROS pour synchroniser ta montre."
                    )
                    pushed_direct = True
                except Exception as e:
                    print(f"⚠️ Envoi direct COROS muscu (repos) échoué : {e}")
                    direct_err = str(e)
            if not pushed_direct:
                await asyncio.to_thread(
                    upsert_muscu_entry, date_iso,
                    nom="Musculation", programme=muscu_programme,
                    coros_workout_id="", statut_coros="manual_only", statut_seance="planned",
                )
                raison = (
                    f"erreur API directe COROS (`{direct_err}`)"
                    if direct_err
                    else "`COROS_EMAIL` et `COROS_PASSWORD` non configurés"
                )
                extra_sync = (
                    f"\n\n⚠️ **Non envoyée sur ta montre COROS** ({raison}).\n"
                    f"_Aucun modèle pré-enregistré n'a été mis à la place pour ne pas fausser tes exercices._"
                )
            view_out = MuscuOnlyView()
        await prog.finish(
            content=(f"{emoji} <@{DISCORD_USER_ID}> C'est noté dans le planning !\n\n"
                     f"**📅 Séance : {date_fr}**\n"
                     f"> **{texte}**{extra_sync}\n\n"
                     f"Clique sur un bouton une fois la séance terminée 👇"),
            view=view_out)
        if interaction.message and not interaction.message.flags.ephemeral:
            try:
                await interaction.message.edit(view=None)
            except Exception:
                pass
    finally:
        _active_ops.discard(op_key)


class MuscuModal(ui.Modal, title="💪 Ta séance de muscu"):
    """Jour de repos : Loys saisit lui-même la muscu qu'il veut faire."""
    contenu = ui.TextInput(label="Ton programme",
        style=discord.TextStyle.paragraph,
        placeholder="Ex: Pompes 3x15, DC barre 4x10 (récup 3'), tractions 4x8, gainage 3x1'",
        min_length=3, max_length=1000)

    def __init__(self, jour: date):
        super().__init__()
        self.jour = jour

    async def on_submit(self, interaction: discord.Interaction):
        prog = str(self.contenu).strip()
        await programmer_seance_repos(
            interaction, self.jour, f"renfo muscu : {prog}", "Renfo", "💪",
            muscu_programme=prog)


class CourseModal(ui.Modal, title="🏃 Ta séance de course à pied"):
    """Jour de repos : Loys saisit lui-même la sortie qu'il veut faire."""
    contenu = ui.TextInput(label="Ta séance",
        style=discord.TextStyle.paragraph,
        placeholder="Ex: Footing 45min en EF, ou 10x400m récup 1'",
        min_length=3, max_length=1000)

    def __init__(self, jour: date):
        super().__init__()
        self.jour = jour

    async def on_submit(self, interaction: discord.Interaction):
        # Préfixe imposé : le texte libre pourrait commencer par « repos » ou
        # contenir « muscu », ce qui fausserait est_repos() / seance_type().
        await programmer_seance_repos(
            interaction, self.jour, f"course à pied : {str(self.contenu).strip()}", "Footing", "🏃")


class ChoixSeanceView(ui.View):
    """Vue persistante, 2e étape du jour de repos : quel type de séance ?"""
    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="💪 Muscu", style=discord.ButtonStyle.primary,
               custom_id="btn_choix_muscu")
    async def muscu(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_modal(MuscuModal(jour_du_message(interaction)))

    @ui.button(label="🏃 Course à pied", style=discord.ButtonStyle.primary,
               custom_id="btn_choix_course")
    async def course(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_modal(CourseModal(jour_du_message(interaction)))

    @ui.button(label="↩️ Retour", style=discord.ButtonStyle.secondary,
               custom_id="btn_choix_retour")
    async def retour(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.edit_message(view=ReposView())


class ReposView(ui.View):
    """Vue persistante des jours de repos : propose de programmer une séance."""
    def __init__(self):
        super().__init__(timeout=None)

    # custom_id historique conservé : les messages de repos déjà postés avec
    # l'ancien bouton « Je fais une muscu » restent cliquables.
    @ui.button(label="🏋️ Je fais une séance", style=discord.ButtonStyle.primary,
               custom_id="btn_repos_muscu")
    async def seance(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.edit_message(view=ChoixSeanceView())

    @ui.button(label="🛋️ Vraie récup", style=discord.ButtonStyle.secondary,
               custom_id="btn_repos_off")
    async def recup(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.edit_message(
            content=(f"🛋️ <@{DISCORD_USER_ID}> Repos complet aujourd'hui, "
                     f"la récup fait partie du plan. À demain !"),
            view=None)


class SeanceView(ui.View):
    """Vue persistante : trouve la ligne du jour du message dynamiquement."""
    def __init__(self):
        super().__init__(timeout=None)

    async def _ligne_du_message(self, interaction: discord.Interaction):
        jour = date_du_message_coros(interaction)
        rows = await asyncio.to_thread(get_rows)
        return rows, find_row(rows, jour.isoformat()), jour

    @ui.button(label="✅ Séance faite", style=discord.ButtonStyle.success, custom_id="btn_valider")
    async def valider(self, interaction: discord.Interaction, button: ui.Button):
        await _traiter_seance_course_faite(interaction, multi=False)

    @ui.button(label="❌ Non réalisée", style=discord.ButtonStyle.danger, custom_id="btn_non_realise")
    async def non_realise(self, interaction: discord.Interaction, button: ui.Button):
        rows, row_idx, jour = await self._ligne_du_message(interaction)
        if row_idx is None:
            await interaction.response.send_message(
                f"❌ Aucune séance trouvée pour le {jour.strftime('%d/%m')}.", ephemeral=True)
            return
        row        = rows[row_idx]
        seance_txt = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else ""
        typ_txt    = type_de_ligne(rows, row_idx)
        base       = seance_txt or " + ".join(complements_type(seance_txt, typ_txt))
        nouveau    = f"{base} - ❌ Non réalisée"
        await asyncio.to_thread(write_cell, row_idx, COL_SEANCE, nouveau)
        invalidate_seance_cache()
        if jour == aujourdhui():   # une veille modifiée ne doit pas fausser la surveillance du jour
            set_annonce(nouveau, _annonce.get("note", ""), type_seance=typ_txt)
        await interaction.response.edit_message(
            content=(f"<@{DISCORD_USER_ID}> Pas de souci, c'est noté ! 💪\n"
                     f"Séance marquée comme non réalisée. À demain !"),
            view=None)


def view_pour_journee(seance: str, type_seance: str = "", muscu_entry: dict | None = None) -> ui.View:
    """Choisit la vue adaptée : repos, multi-activité (course+muscu), muscu seule, ou course seule."""
    if est_repos(seance, type_seance) and not muscu_entry:
        return ReposView()
    has_c = a_course(seance, type_seance)
    has_m = a_muscu(seance, type_seance) or (muscu_entry is not None)
    if has_c and has_m:
        return SeanceMultiView()
    if has_m and not has_c:
        return MuscuOnlyView()
    return SeanceView()

# ── BOT ───────────────────────────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)


# ── CACHE SÉANCE DU JOUR ─────────────────────────────────────────────────────
# Le process Railway est always-on : un dict en mémoire suffit. Premier appel de
# la journée → lecture du Sheet ; appels suivants → réponse immédiate. Le cache
# expire tout seul au changement de jour (clé = date) et est invalidé quand la
# séance du jour est réécrite (!programme, /programme, bouton ❌).
_seance_cache: dict = {}

def invalidate_seance_cache():
    _seance_cache.clear()
    _invalidate_rows_cache()

async def get_today_seance() -> dict:
    """Renvoie {"date", "row_idx", "seance", "type", "jour"} pour aujourd'hui (avec cache)."""
    today_str = aujourdhui().isoformat()
    if _seance_cache.get("date") == today_str:
        return _seance_cache
    rows    = await asyncio.to_thread(get_rows, True)
    await asyncio.to_thread(backfill_dates, rows)   # complète les dates col A manquantes
    await asyncio.to_thread(backfill_types, rows)   # remplit la col E (type) si vide
    row_idx = find_row(rows, today_str)
    info = {"date": today_str, "row_idx": row_idx, "seance": "", "type": "", "jour": ""}
    if row_idx is not None:
        row = rows[row_idx]
        info["seance"] = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else ""
        info["type"]   = type_de_ligne(rows, row_idx)
        info["jour"]   = (row[COL_JOUR].strip() if len(row) > COL_JOUR else ""
                          ) or JOURS_FR[aujourdhui().strftime("%A")]
    _seance_cache.clear()
    _seance_cache.update(info)
    return _seance_cache


async def build_seance_response():
    """Construit (content, view) du message de séance du jour en UN seul batchGet (~0.3 s)."""
    today = aujourdhui()
    today_str = today.isoformat()
    date_fr = today.strftime("%d/%m/%Y")
    rows, muscu_map = await asyncio.to_thread(get_rows_and_muscu, True)
    row_idx = find_row(rows, today_str)
    if row_idx is None:
        await asyncio.to_thread(backfill_dates, rows)
        await asyncio.to_thread(backfill_types, rows)
        row_idx = find_row(rows, today_str)
    if row_idx is None:
        return (f"<@{DISCORD_USER_ID}> Aucune séance trouvée pour aujourd'hui ({today_str}) 🤔", None)
    row     = rows[row_idx]
    seance  = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else ""
    typ     = type_de_ligne(rows, row_idx)
    jour_fr = (row[COL_JOUR].strip() if len(row) > COL_JOUR else "") or JOURS_FR[today.strftime("%A")]
    note    = note_coach(rows, row_idx)
    _seance_cache.clear()
    _seance_cache.update({"date": today_str, "row_idx": row_idx, "seance": seance, "type": typ, "jour": jour_fr})
    muscu_entry = muscu_map.get(today_str)
    if est_repos(seance, typ) and not muscu_entry:
        return ((f"😴 <@{DISCORD_USER_ID}> Aujourd'hui c'est repos !\n\n"
                 f"**📅 Repos : {jour_fr} {date_fr}**"
                 f"{bloc_note(note)}\n\n"
                 f"Tu veux quand même faire une séance ? 👇"), ReposView())
    view = view_pour_journee(seance, typ, muscu_entry)
    cta = ("Prévois ta muscu ou valide tes séances ci-dessous 👇"
           if isinstance(view, (SeanceMultiView, MuscuOnlyView))
           else "Clique sur un bouton une fois ta séance terminée 👇")
    content = (f"🏃 Hey <@{DISCORD_USER_ID}> ! N'oublie pas de t'entraîner ! 💪\n\n"
               f"**📅 Séance : {jour_fr} {date_fr}**\n{bloc_seance(seance, typ, muscu_entry)}"
               f"{bloc_note(note)}\n\n{cta}")
    return (content, view)


async def send_seance_msg(channel):
    """Envoie le message de séance du jour avec boutons."""
    content, view = await build_seance_response()
    if view:
        await channel.send(content=content, view=view)
    else:
        await channel.send(content=content)


def lignes_semaine(rows, today: date, load_by_date: dict[str, float] | None = None,
                   muscu_by_date: dict[str, dict] | None = None):
    """Une ligne par jour (lundi → dimanche) de la semaine qui contient `today`.
    Partagé par !seance semaine et par le bloc du lundi matin.
    Renvoie (lundi, dimanche, lignes)."""
    kmc   = km_jour_col(rows)
    tc    = type_seance_col(rows)
    week_start = today - datetime.timedelta(days=today.weekday())   # lundi
    week_end   = week_start + datetime.timedelta(days=6)
    nc    = notes_nico_col(rows)
    load_by_date  = load_by_date or {}
    muscu_by_date = muscu_by_date or {}
    by_date = {row[0].strip(): row for row in rows[1:] if row and row[0].strip()}
    lines = []
    for i in range(7):
        d       = week_start + datetime.timedelta(days=i)
        d_iso   = d.isoformat()
        row     = by_date.get(d_iso)
        jour_fr = JOURS_FR[d.strftime("%A")]
        seance  = row[COL_SEANCE].strip() if row and len(row) > COL_SEANCE else ""
        typ     = row[tc].strip()         if row and len(row) > tc         else ""
        km      = row[kmc].strip()        if row and len(row) > kmc        else ""
        charge  = load_by_date.get(d_iso, 0.0)
        m_entry = muscu_by_date.get(d_iso)
        texte   = seance_texte(seance, typ)
        if not texte and not m_entry:
            body = "_rien de programmé_"
        elif est_repos(seance, typ) and not m_entry:
            body = f"{texte} 😴"
        else:
            badges = []
            if km:     badges.append(f"✅ {km} km")
            if charge: badges.append(f"⚡ {round(charge)}")
            if m_entry:
                m_nom = m_entry.get("nom") or "Muscu"
                m_st  = (m_entry.get("statut_seance") or "").lower()
                if m_st == "done":
                    badges.append(f"💪✅ {m_nom}")
                elif m_st == "skipped":
                    badges.append(f"💪❌ {m_nom}")
                else:
                    coros_tag = "⌚" if (m_entry.get("statut_coros") or "").lower() == "done" else "📋"
                    badges.append(f"💪{coros_tag} {m_nom}")
            base = texte or f"💪 {m_entry.get('nom') or 'Musculation'}"
            body = f"{base} ({' · '.join(badges)})" if badges else base
        marker = "👉 " if d == today else ""
        lines.append(f"{marker}**{jour_fr} {d.strftime('%d/%m')}** : {body}")
        # Note du coach en version compacte : sur 7 jours, les notes intégrales
        # feraient exploser le plafond de 2000 caractères d'un message Discord.
        note = row[nc].strip() if row and len(row) > nc else ""
        if note:
            court = " ".join(note.split())
            if len(court) > 160:
                court = court[:159] + "…"
            lines.append(f"　　📝 _{court}_")
    return week_start, week_end, lines


async def build_semaine_response() -> str:
    """Récap texte de toutes les séances de la semaine en cours (lundi → dimanche) en 1 batchGet."""
    try:
        vals = await asyncio.to_thread(
            batch_get_tabs,
            [f"'{SHEET_NAME}'!A:K", f"'{COROS_SHEET}'!A:G", f"'{MUSCU_SHEET}'!A:I"],
        )
        rows = vals[0] if len(vals) > 0 else []
        load = _parse_coros_load_by_date(vals[1] if len(vals) > 1 else [])
        muscu_map = _parse_muscu_rows(vals[2] if len(vals) > 2 else [])
    except Exception:
        rows, load, muscu_map = await asyncio.gather(
            asyncio.to_thread(get_rows, True),
            asyncio.to_thread(get_coros_load_by_date, True),
            asyncio.to_thread(get_muscu_by_date, True),
        )
    week_start, week_end, lines = lignes_semaine(rows, aujourdhui(), load, muscu_map)
    header = (f"📅 **Tes séances de la semaine du {week_start.strftime('%d/%m')} "
              f"au {week_end.strftime('%d/%m')}**")
    msg = header + "\n\n" + "\n".join(lines)
    if len(msg) > 1990:                      # filet de sécurité : Discord rejette au-delà de 2000
        msg = msg[:1989] + "…"
    return msg


def decouper_message(texte: str, limite: int = 1900) -> list:
    """Coupe un texte en messages Discord (plafond 2000 caractères), entre deux
    lignes pour ne jamais casser un jour en deux. Seule une ligne à elle seule
    plus longue que `limite` est coupée franchement."""
    morceaux, courant = [], ""
    for ligne in texte.split("\n"):
        while len(ligne) > limite:
            if courant:
                morceaux.append(courant); courant = ""
            morceaux.append(ligne[:limite]); ligne = ligne[limite:]
        if courant and len(courant) + 1 + len(ligne) > limite:
            morceaux.append(courant); courant = ligne
        else:
            courant = f"{courant}\n{ligne}" if courant else ligne
    if courant:
        morceaux.append(courant)
    return morceaux


async def envoyer_semaine_lundi(channel, rows):
    """Lundi matin : le programme de la semaine à venir, jour par jour.

    Contrairement à !seance semaine, jamais tronqué : 7 jours avec séance et
    consigne du coach dépassent facilement 2000 caractères, et perdre le
    dimanche en silence irait à l'encontre de l'objet du message. Au-delà, le
    texte part en plusieurs messages."""
    muscu_map = await asyncio.to_thread(get_muscu_by_date)
    week_start, week_end, lines = lignes_semaine(rows, aujourdhui(), muscu_by_date=muscu_map)
    texte = (f"🗓️ **Ta semaine à venir : du {week_start.strftime('%d/%m')} "
             f"au {week_end.strftime('%d/%m')}**\n\n" + "\n".join(lines))
    for morceau in decouper_message(texte):
        await channel.send(morceau)


_tree_synced = False

@bot.event
async def on_ready():
    global _tree_synced
    ia_info = gemini_assistant.backend_actif() if gemini_assistant else "indisponible"
    print(f"✅ Connecté : {bot.user} | IA : {ia_info} | COROS direct : {'actif' if _coros_direct_enabled() else 'inactif'}")
    # on_ready peut être rappelé à chaque reconnexion Gateway → tout doit être idempotent
    if not weekly_summary_task.is_running(): weekly_summary_task.start()
    if not evening_check_task.is_running():  evening_check_task.start()
    if not morning_reminder_task.is_running(): morning_reminder_task.start()
    if not seance_watch_task.is_running(): seance_watch_task.start()
    if not coros_dedup_task.is_running(): coros_dedup_task.start()
    bot.add_view(SeanceView())
    bot.add_view(SeanceMultiView())
    bot.add_view(MuscuOnlyView())
    bot.add_view(ReposView())
    bot.add_view(ChoixSeanceView())
    bot.add_view(CorosRessentisView())
    bot.add_view(CorosMuscuRessentisView())
    if enzo:
        try:
            enzo.init(bot, prochain_run=next_routine_run)
        except Exception as e:
            print(f"⚠️ Demarrage du suivi d'Enzo : {e}")
    # Les slash commands ont été retirées (tout passe par !seance / !programme /
    # !claude / !muscu / !sync) : on synchronise un arbre vide pour nettoyer le menu /.
    if not _tree_synced:
        try:
            channel = bot.get_channel(DISCORD_CHANNEL_ID)
            if channel and channel.guild:
                guild = discord.Object(id=channel.guild.id)
                bot.tree.clear_commands(guild=guild)
                await bot.tree.sync(guild=guild)
            bot.tree.clear_commands(guild=None)
            await bot.tree.sync()
            print("✅ Slash commands désenregistrées (menu / nettoyé)")
            _tree_synced = True
        except Exception as e:
            print(f"⚠️ Désenregistrement slash commands impossible : {e}")
    # Pré-chauffe les caches (Google Sheets + API directe COROS si configurée) en arrière-plan
    # pour que !seance, !sync et les boutons répondent quasi instantanément.
    try:
        await get_today_seance()
    except Exception as e:
        print(f"⚠️ Pré-chargement séance du jour : {e}")
    if _coros_direct_enabled():
        def _warmup_and_dedup():
            coros_api.warmup()
            try:
                removed = _dedup_coros_calendar_silent()
                if removed:
                    print(f"🧹 [démarrage] Doublons COROS supprimés silencieusement : {len(removed)} ({[x['date'] for x in removed]})")
            except Exception as _de:
                print(f"⚠️ Dédoublonnage COROS au démarrage ignoré : {_de}")
        asyncio.create_task(asyncio.to_thread(_warmup_and_dedup))
    else:
        asyncio.create_task(asyncio.to_thread(get_coros_strength_library))
    await bot.change_presence(
        status=discord.Status.online,
        activity=discord.Activity(type=discord.ActivityType.watching,
                                  name="ton plan d'entraînement 🏃"))


# ── AIGUILLAGE DES COMMANDES PAR SALON ───────────────────────────────────────
# Une commande tapee dans le salon d'un athlete ne doit toucher QUE cet athlete.
# salon_de(ctx) renvoie "loys", "enzo", ou None si la commande vient d'ailleurs
# (auquel cas le bot reste muet). C'est le seul endroit ou l'on decide a qui
# appartient une commande : chaque commande l'appelle en premiere ligne.
def salon_de(ctx):
    if ctx.channel.id == DISCORD_CHANNEL_ID:
        return "loys"
    if enzo and ctx.channel.id == enzo.CHANNEL_ID:
        return "enzo"
    return None


@bot.command(name="seance")
async def cmd_seance(ctx, *, arg: str = ""):
    """!seance → séance du jour (boutons) · !seance semaine → récap de la semaine.
    Fonctionne dans les deux salons, chacun sur SON planning."""
    salon = salon_de(ctx)
    if salon is None: return
    try: await ctx.message.delete()
    except: pass
    semaine = arg.strip().lower().startswith(("semaine", "sem", "week"))
    if salon == "enzo":
        if semaine:
            await enzo.commande_semaine(ctx.channel)
        else:
            await enzo.envoyer_seance(ctx.channel, rappel=False)
        return
    if semaine:
        await ctx.channel.send(await build_semaine_response())
    else:
        await send_seance_msg(ctx.channel)


@bot.command(name="muscu", aliases=["renfo"])
async def cmd_muscu(ctx, *, date_arg: str = ""):
    """!muscu [date|init] → planifier / voir / valider sa séance de musculation pour un jour donné
    (ex: !muscu, !muscu demain, !muscu dimanche, !muscu 06/12, !muscu init). Sans date, cible aujourd'hui
    ou la prochaine journée marquée Musculation si aujourd'hui n'en a pas."""
    if salon_de(ctx) != "loys":
        return
    try: await ctx.message.delete()
    except: pass

    if date_arg.strip().lower() in ("init", "modeles", "modèles", "templates"):
        if _coros_direct_enabled():
            try:
                created = await asyncio.to_thread(coros_api.ensure_starter_templates)
                lib = await asyncio.to_thread(coros_api.list_strength_library)
                await asyncio.to_thread(_sync_biblio_coros_sheet, lib)
                noms_lib = "\n".join(f"• **{w['nom']}**" for w in lib) or "_Aucun modèle_"
                intro = (
                    f"✅ **{len(created)} modèle(s) créé(s)** dans ta bibliothèque COROS !"
                    if created else "✅ Tous tes modèles de base sont déjà présents dans COROS."
                )
                await ctx.channel.send(
                    f"💪⌚ <@{DISCORD_USER_ID}> {intro}\n\n"
                    f"**Bibliothèque muscu COROS ({len(lib)}) :**\n{noms_lib}\n\n"
                    f"_Disponibles immédiatement en 1 clic via **💪 Prévoir ma muscu**._"
                )
            except Exception as e:
                await ctx.channel.send(f"❌ Impossible d'initialiser la bibliothèque COROS : `{e}`")
        else:
            fired, reason = await asyncio.to_thread(
                fire_claude_routine,
                "SYNC_BIBLIO_MUSCU demandé via !muscu init (synchroniser queryWorkoutLibrary sportType=4 dans Biblio COROS)",
            )
            await ctx.channel.send(
                f"💪 <@{DISCORD_USER_ID}> L'API directe COROS n'est pas encore activée "
                f"(`COROS_EMAIL` + `COROS_PASSWORD` sur Railway).\n"
                f"{_sync_status_line(fired, reason)}"
            )
        return

    rows, muscu_map = await asyncio.to_thread(get_rows_and_muscu, True)
    today = aujourdhui()
    target: date | None = None
    if date_arg.strip():
        target = parse_date_souple(date_arg)
        if target is None:
            await ctx.channel.send(
                f"❌ Date `{date_arg.strip()}` non reconnue. Essaie `!muscu`, `!muscu dimanche`, `!muscu 06/12` ou `!muscu 2026-12-06`."
            )
            return
    else:
        # Si aujourd'hui a Musculation (ou déjà une entrée muscu) → aujourd'hui ; sinon prochaine journée Musculation dans les 14 jours
        by_date = {r[0].strip(): r for r in rows[1:] if r and r[0].strip()}
        tc = type_seance_col(rows)
        for delta in range(0, 15):
            cand = today + datetime.timedelta(days=delta)
            c_iso = cand.isoformat()
            r = by_date.get(c_iso)
            seance_c = r[COL_SEANCE].strip() if r and len(r) > COL_SEANCE else ""
            typ_c    = r[tc].strip()         if r and len(r) > tc         else ""
            if a_muscu(seance_c, typ_c) or c_iso in muscu_map:
                target = cand
                break
        if target is None:
            target = today

    d_iso = target.isoformat()
    date_fr = f"{JOURS_FR[target.strftime('%A')]} {target.strftime('%d/%m/%Y')}"
    row_idx = find_row(rows, d_iso)
    seance_txt = rows[row_idx][COL_SEANCE].strip() if row_idx is not None and len(rows[row_idx]) > COL_SEANCE else ""
    typ_txt    = type_de_ligne(rows, row_idx) if row_idx is not None else ""
    m_entry    = muscu_map.get(d_iso)

    course_info = ""
    if a_course(seance_txt, typ_txt):
        course_info = f"\n_🏃 Course prévue le même jour (séparée) : {seance_txt}_"
    bloc_m = "\n".join(_format_bloc_muscu(m_entry, show_hint=True))
    await ctx.channel.send(
        content=(
            f"💪 <@{DISCORD_USER_ID}> **Musculation — {date_fr}**\n"
            f"{bloc_m}{course_info}\n\n"
            f"Prévois ou valide ta séance muscu 👇"
        ),
        view=MuscuOnlyView(),
    )


@bot.command(name="sync")
async def cmd_sync(ctx, *, arg: str = ""):
    """!sync → synchronise immédiatement les sorties COROS (aujourd'hui + hier) avec
    avancement temps réel (`!sync dedup` nettoie les doublons du planning COROS ;
    `!sync routine` force la routine cloud)."""
    if salon_de(ctx) != "loys":
        return
    try: await ctx.message.delete()
    except: pass

    mode = arg.strip().lower()
    if mode in ("dedup", "doublon", "doublons", "clean"):
        if not _coros_direct_enabled():
            await ctx.channel.send("⚠️ API directe COROS inactive : impossible de vérifier les doublons.")
            return
        status_msg = await ctx.channel.send(
            "⏳ **Nettoyage doublons calendrier COROS**\n> 🔄 **Analyse de J à J+14 en cours…**"
        )
        prog = _LiveProgress(status_msg, "Nettoyage doublons calendrier COROS", "Analyse de J à J+14 en cours…")
        try:
            today = aujourdhui()
            end_d = today + datetime.timedelta(days=14)
            rows = await asyncio.to_thread(get_rows, True)
            double_dates = {
                r[COL_DATE].strip()
                for r in rows[1:]
                if len(r) > COL_DOUBLE and r[COL_DATE].strip() and r[COL_DOUBLE].strip().lower() == "oui"
            }
            removed = await asyncio.to_thread(
                coros_api.deduplicate_running_schedule,
                today.isoformat(),
                end_d.isoformat(),
                double_dates,
            )
            if removed:
                lines = "\n".join(f"> 🗑️ {x['date']} — {x['name']}" for x in removed)
                await prog.finish(
                    f"🧹 <@{DISCORD_USER_ID}> **{len(removed)} doublon(s) supprimé(s) sur ton calendrier COROS :**\n{lines}"
                )
            else:
                await prog.finish(
                    f"✅ <@{DISCORD_USER_ID}> **Calendrier COROS propre** (0 doublon entre aujourd'hui et J+14)."
                )
        except Exception as e:
            await prog.finish(f"❌ Erreur nettoyage doublons COROS : `{e}`")
        return

    if "cmd_sync" in _active_ops:
        await ctx.channel.send("⏳ Une synchro `!sync` est déjà en cours — regarde le message d'avancement juste au-dessus !")
        return

    force_routine = mode in ("routine", "all", "full", "complet")
    if _coros_direct_enabled() and not force_routine:
        _active_ops.add("cmd_sync")
        status_msg = await ctx.channel.send(
            "⏳ **Synchro COROS (hier & aujourd'hui)**\n> 🔄 **1/3 — Lecture COROS & Google Sheets en parallèle…**"
        )
        prog = _LiveProgress(
            status_msg,
            "Synchro COROS (hier & aujourd'hui)",
            "1/3 — Lecture COROS & Google Sheets en parallèle…",
        )
        try:
            today = aujourdhui()
            yesterday = today - datetime.timedelta(days=1)
            # 1 seul appel COROS (hier..aujourd'hui) + 1 seul batchGet Google Sheets en parallèle
            activities, sheet_tabs = await asyncio.gather(
                asyncio.to_thread(coros_api.list_activities, yesterday.isoformat(), today.isoformat()),
                asyncio.to_thread(
                    batch_get_tabs,
                    [f"'{SHEET_NAME}'!A:K", f"'{COROS_SHEET}'!A:G", f"'{MUSCU_SHEET}'!A:I"],
                ),
            )
            rows = sheet_tabs[0] if len(sheet_tabs) > 0 else []
            imported_ids = _parse_imported_coros_ids(sheet_tabs[1] if len(sheet_tabs) > 1 else [])
            muscu_map = _parse_muscu_rows(sheet_tabs[2] if len(sheet_tabs) > 2 else [])

            new_acts = [
                a for a in activities
                if (a.get("is_running") or a.get("is_strength"))
                and a.get("date") in (yesterday.isoformat(), today.isoformat())
                and a.get("coros_id") not in imported_ids
            ]
            if not new_acts:
                await prog.finish(
                    f"⌚ <@{DISCORD_USER_ID}> **COROS est à jour** (aucune nouvelle séance aujourd'hui ni hier).\n"
                    f"_Si tu viens de finir, ouvre l'app COROS sur ton tel puis relance `!sync` ou clique sur **✅ Séance faite**._"
                )
                return

            await prog.step(
                f"2/3 — Traitement de {len(new_acts)} nouvelle(s) séance(s)…",
                mark_prev_done=f"1/3 — {len(new_acts)} nouvelle(s) séance(s) détectée(s)",
            )
            cb = _make_progress_cb(prog, asyncio.get_running_loop())
            imported_any = False
            used_status_msg = False
            for d in (yesterday, today):
                r_idx = find_row(rows, d.isoformat())
                if r_idx is not None:
                    res_r = await asyncio.to_thread(
                        _sync_coros_running_day_direct, d, r_idx, rows,
                        activities=activities, imported_ids=imported_ids,
                        on_progress=cb if not used_status_msg else None,
                    )
                    already_r = res_r.get("existing_ressentis", "")
                    view_r = None if already_r else CorosRessentisView()
                    for it in res_r.get("items") or []:
                        msg = _format_coros_running_discord_msg(
                            d, it["preview"], it["km"],
                            training_load=it.get("training_load"),
                            existing_ressentis=already_r,
                        )
                        if not used_status_msg:
                            await prog.finish(content=msg, view=view_r)
                            used_status_msg = True
                        elif view_r is not None:
                            await ctx.channel.send(content=msg, view=view_r)
                        else:
                            await ctx.channel.send(content=msg)
                        imported_any = True
                res_s = await asyncio.to_thread(
                    _sync_coros_strength_day_direct, d,
                    activities=activities, imported_ids=imported_ids,
                    rows=rows, muscu_map=muscu_map,
                    on_progress=cb if not used_status_msg else None,
                )
                already_s = res_s.get("existing_ressentis", "")
                view_s = None if already_s else CorosMuscuRessentisView()
                for it in res_s.get("items") or []:
                    msg = _format_coros_strength_discord_msg(
                        d, it["nom"], it["preview"],
                        training_load=it.get("training_load"),
                        existing_ressentis=already_s,
                    )
                    if not used_status_msg:
                        await prog.finish(content=msg, view=view_s)
                        used_status_msg = True
                    elif view_s is not None:
                        await ctx.channel.send(content=msg, view=view_s)
                    else:
                        await ctx.channel.send(content=msg)
                    imported_any = True
            if not imported_any:
                await prog.finish(
                    f"⌚ <@{DISCORD_USER_ID}> **COROS est à jour** (aucune nouvelle séance aujourd'hui ni hier).\n"
                    f"_Si tu viens de finir, ouvre l'app COROS sur ton tel puis relance `!sync` ou clique sur **✅ Séance faite**._"
                )
            return
        except Exception as e:
            print(f"⚠️ !sync direct COROS échoué (repli routine) : {e}")
            await prog.step("Repli vers la routine cloud…", mark_prev_done="Synchro directe COROS indisponible")
            fired, reason = await asyncio.to_thread(
                fire_claude_routine, "SYNC_IMMEDIAT demandé manuellement via !sync sur Discord"
            )
            if fired:
                await prog.finish(
                    f"⌚ <@{DISCORD_USER_ID}> **Synchro COROS lancée via la routine cloud !** "
                    f"Les nouvelles sorties / séances vont arriver dans ~20–30 s."
                )
            else:
                await prog.finish(f"⌚ <@{DISCORD_USER_ID}> {_sync_status_line(fired, reason)}")
            return
        finally:
            _active_ops.discard("cmd_sync")

    fired, reason = await asyncio.to_thread(
        fire_claude_routine, "SYNC_IMMEDIAT demandé manuellement via !sync sur Discord"
    )
    if fired:
        await ctx.channel.send(
            f"⌚ <@{DISCORD_USER_ID}> **Synchro COROS lancée immédiatement !** "
            f"Les nouvelles sorties / séances vont arriver dans ~20–30 s."
        )
    else:
        await ctx.channel.send(f"⌚ <@{DISCORD_USER_ID}> {_sync_status_line(fired, reason)}")


async def apply_programme(date_raw: str, seance: str) -> str:
    """Écrit une séance dans le planning, renvoie le message de confirmation/erreur."""
    date_iso = parse_date(date_raw)
    if not date_iso:
        return f"Date `{date_raw}` non reconnue. Essaie `16 juin`, `16/06` ou `2026-06-16`."
    rows    = await asyncio.to_thread(get_rows)
    row_idx = find_row(rows, date_iso)
    if row_idx is None:
        return f"Aucune ligne trouvée pour **{date_raw}** ({date_iso}) dans le planning."
    await asyncio.to_thread(write_cell, row_idx, COL_SEANCE, seance)
    if date_iso == aujourdhui().isoformat():
        invalidate_seance_cache()
        set_annonce(seance, _annonce.get("note", ""), type_seance=type_de_ligne(rows, row_idx))
    try:
        d = date.fromisoformat(date_iso)
        affiche = f"{JOURS_FR[d.strftime('%A')]} {d.strftime('%d/%m/%Y')}"
    except: affiche = date_iso
    return f"✅ **{affiche}** → **{seance}**\nC'est noté dans ton plan 📋"


@bot.command(name="programme")
async def cmd_programme(ctx, *, args: str = ""):
    """!programme <date> : <séance> → modifie une ligne du planning.
    Dans le salon d'Enzo, ecrit dans SON planning et seul le coach y a droit."""
    salon = salon_de(ctx)
    if salon is None: return
    m = re.match(r"(.+?)\s*:\s*(.+)", args)
    if not m:
        await ctx.reply("Format : `!programme <date> : <séance>`\nEx: `!programme mardi 16 juin : footing 30min`")
        return
    if salon == "enzo":
        await enzo.commande_programme(ctx.channel, ctx.author.id,
                                      m.group(1).strip(), m.group(2).strip())
        return
    await ctx.reply(await apply_programme(m.group(1).strip(), m.group(2).strip()))


COMMANDS_SHEET = "Commandes"

# Heures de passage (UTC) de la routine cloud claude.ai : cron `45 7,12,17,19 * * *` (UTC).
# Converties dynamiquement en heure de Paris : 08h45, 13h45, 18h45, 20h45 en hiver (UTC+1) ;
# 09h45, 14h45, 19h45, 21h45 en été (UTC+2).
ROUTINE_RUN_TIMES_UTC = (
    datetime.time(7, 45), datetime.time(12, 45),
    datetime.time(17, 45), datetime.time(19, 45),
)

def next_routine_run() -> datetime.datetime:
    """Prochain passage de la routine cloud (datetime aware, Paris)."""
    now_utc = datetime.datetime.now(UTC)
    for t in ROUTINE_RUN_TIMES_UTC:
        run_utc = now_utc.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if run_utc > now_utc:
            return run_utc.astimezone(PARIS)
    t = ROUTINE_RUN_TIMES_UTC[0]
    return (now_utc + datetime.timedelta(days=1)).replace(
        hour=t.hour, minute=t.minute, second=0, microsecond=0).astimezone(PARIS)


@bot.command(name="claude", aliases=["gemini", "ia"])
async def cmd_claude(ctx, *, request: str = ""):
    """!claude / !gemini / !ia <demande> → traitement instantané via Gemini 4 Neon (HIGH)
    (ou file Commandes en repli si GEMINI_API_KEY absente ou crédits AI Studio épuisés)."""
    salon = salon_de(ctx)
    if salon is None: return
    if salon == "enzo":
        await enzo.commande_claude(ctx.channel, ctx.author.id, request)
        return
    if not request:
        await ctx.reply(
            "Dis-moi ce que tu veux modifier ! 💬\n"
            "Ex: `!ia j'ai oublié mes km du lundi 30 nov, c'était 8.5 km`\n"
            "Ex: `!ia mon ressenti du 5 juin : FC moy 148, jambes lourdes`\n"
            "Ex: `!claude la séance du 10 juin était un footing 45min`"
        )
        return
    gemini_fallback_note = ""
    status_msg = None
    prog = None
    if gemini_assistant and gemini_assistant.est_configure():
        status_msg = await ctx.reply(
            "⏳ **Analyse de ta demande**\n> 🔄 **1/2 — Lecture du planning Google Sheets…**"
        )
        prog = _LiveProgress(status_msg, "Analyse de ta demande", "1/2 — Lecture du planning Google Sheets…")
        try:
            rows = await asyncio.to_thread(get_rows, True)
            today = aujourdhui()
            await prog.step(
                f"2/2 — Réflexion IA (`{gemini_assistant.backend_actif()}`)…",
                mark_prev_done="1/2 — Planning chargé",
            )
            plan = await asyncio.to_thread(gemini_assistant.planifier_modif_loys, request, rows, today)
            km_col = km_jour_col(rows)
            edits = plan.get("edits") or []
            if edits:
                await prog.step(
                    f"Écriture de {len(edits)} modification(s) dans Données Loys…",
                    mark_prev_done="2/2 — Plan prêt",
                )
            applied = []
            for e in edits:
                idx = find_row(rows, e["date"])
                if idx is None:
                    applied.append(f"date {e['date']} introuvable")
                    continue
                val = e["value"].replace(",", ".") if e["col"] == km_col else e["value"]
                await asyncio.to_thread(write_cell, idx, e["col"], val, parse=(e["col"] == km_col))
                applied.append(f"{chr(65 + e['col'])}@{e['date']}={val}")
            ts = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")
            try:
                await asyncio.to_thread(
                    lambda: sheets_svc().spreadsheets().values().append(
                        spreadsheetId=SPREADSHEET_ID,
                        range=f"'{COMMANDS_SHEET}'!A:D",
                        valueInputOption="RAW",
                        insertDataOption="INSERT_ROWS",
                        body={"values": [[ts, request, "done", "; ".join(applied) or "réponse seule"]]},
                    ).execute()
                )
            except Exception as _log_err:
                print(f"⚠️ Log Commandes ignoré : {_log_err}")
            reply = plan.get("reply") or ("✅ Modifié : " + ", ".join(applied) if applied else "✅ Traité.")
            if applied:
                reply = f"{reply}\n-# Modifié : `{', '.join(applied)}`"
            await prog.finish(reply[:1950])
            return
        except Exception as e:
            if "402" in str(e):
                gemini_fallback_note = f"⚠️ _{e}_\n"
            else:
                await prog.finish(f"❌ Erreur Gemini : {e}")
                return
    try:
        ts  = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")
        await asyncio.to_thread(
            lambda: sheets_svc().spreadsheets().values().append(
                spreadsheetId=SPREADSHEET_ID,
                range=f"'{COMMANDS_SHEET}'!A:C",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": [[ts, request, "pending"]]}
            ).execute()
        )
        fired, reason = await asyncio.to_thread(
            fire_claude_routine, f"COMMANDE_IMMEDIATE : {request[:200]}"
        )
        if fired:
            out_txt = f"{gemini_fallback_note}✍️ Demande transmise en secours à la routine cloud (~20–30 s) ⏳"
        else:
            run = int(next_routine_run().timestamp())
            out_txt = (
                f"{gemini_fallback_note}✍️ Demande reçue ! Je la traite au prochain passage de la routine : "
                f"<t:{run}:t>, soit <t:{run}:R> ⏳"
            )
        if prog is not None:
            await prog.finish(out_txt)
        else:
            await ctx.reply(out_txt)
    except Exception as e:
        if prog is not None:
            await prog.finish(f"❌ Erreur : {e}")
        else:
            await ctx.reply(f"❌ Erreur : {e}")
@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound): return
    print(f"Erreur commande : {error}")


# ── TÂCHE 1 : RAPPEL 21h05 (tous les jours) ──────────────────────────────────
@tasks.loop(time=datetime.time(hour=21, minute=5, tzinfo=PARIS))
async def evening_check_task():
    """Rappel si séance non renseignée (multi-activité aware : course et muscu
    sont vérifiées séparément pour ne jamais masquer l'une par l'autre)."""
    channel = bot.get_channel(DISCORD_CHANNEL_ID)
    if not channel: return

    today_str = aujourdhui().isoformat()
    date_fr   = aujourdhui().strftime("%d/%m/%Y")
    today_day = JOURS_FR[aujourdhui().strftime("%A")]

    rows, muscu_map = await asyncio.to_thread(get_rows_and_muscu, True)
    await asyncio.to_thread(backfill_dates, rows)   # complète les dates col A manquantes
    await asyncio.to_thread(backfill_types, rows)   # remplit la col E (type) si vide
    row_idx = find_row(rows, today_str)

    # Pas de ligne pour aujourd'hui
    if row_idx is None:
        await channel.send(f"📅 Aucune séance programmée aujourd'hui ({date_fr}).")
        return

    row        = rows[row_idx]
    seance_txt = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else ""
    typ_txt    = type_de_ligne(rows, row_idx)
    muscu_entry = muscu_map.get(today_str)

    # Case vide ou repos complet → dernier rappel neutre, pas de tag.
    if est_repos(seance_txt, typ_txt) and not muscu_entry:
        await channel.send(
            content=(f"😴 Dernier rappel : pas de séance programmée aujourd'hui, "
                     f"bonne récupération ! 🛋️\n"
                     f"Si tu t'y mets quand même, tu peux encore l'ajouter 👇"),
            view=ReposView())
        return

    kmc       = km_jour_col(rows)
    km_val    = row[kmc].strip()           if len(row) > kmc           else ""
    ressentis = row[COL_RESSENTIS].strip() if len(row) > COL_RESSENTIS else ""
    has_c = a_course(seance_txt, typ_txt)
    has_m = a_muscu(seance_txt, typ_txt) or (muscu_entry is not None)

    if has_c and has_m:
        course_ok = bool(km_val) or ("non réalisée" in seance_txt.lower()) or _ressentis_course_present(ressentis)
        muscu_ok  = (
            (muscu_entry is not None and (muscu_entry.get("statut_seance") or "").lower() in ("done", "skipped"))
            or ("💪" in ressentis)
        )
        if course_ok and muscu_ok:
            return
        if course_ok and not muscu_ok:
            bloc_m = "\n".join(_format_bloc_muscu(muscu_entry, show_hint=True))
            await channel.send(
                content=(f"⏰ <@{DISCORD_USER_ID}> Dernier rappel : ta course est notée ✅, "
                         f"il reste ta musculation à valider ! 💪\n\n"
                         f"**📅 Rappel muscu : {today_day} {date_fr}**\n{bloc_m}\n\n"
                         f"Valide ou prévois ta muscu avant de dormir 👇"),
                view=MuscuOnlyView())
            return
        if not course_ok and muscu_ok:
            await channel.send(
                content=(f"⏰ <@{DISCORD_USER_ID}> Dernier rappel : ta muscu est notée 💪✅, "
                         f"il reste ta course à renseigner ! 👀\n\n"
                         f"**📅 Rappel course : {today_day} {date_fr}**\n> **{seance_txt}**"
                         f"{bloc_note(note_coach(rows, row_idx))}\n\n"
                         f"Valide ta course avant de dormir 👇"),
                view=SeanceView())
            return
        # Les deux manquent
        await channel.send(
            content=(f"⏰ <@{DISCORD_USER_ID}> Dernier rappel : tu n'as pas encore renseigné tes séances du jour ! 👀\n\n"
                     f"**📅 Rappel : {today_day} {date_fr}**\n{bloc_seance(seance_txt, typ_txt, muscu_entry)}"
                     f"{bloc_note(note_coach(rows, row_idx))}\n\n"
                     f"Valide tes séances avant de dormir 👇"),
            view=SeanceMultiView())
        return

    if has_m and not has_c:
        muscu_ok = (
            (muscu_entry is not None and (muscu_entry.get("statut_seance") or "").lower() in ("done", "skipped"))
            or bool(ressentis)
            or ("non réalisée" in seance_txt.lower())
        )
        if muscu_ok:
            return
        await channel.send(
            content=(f"⏰ <@{DISCORD_USER_ID}> Dernier rappel : tu n'as pas encore renseigné ta séance muscu ! 👀\n\n"
                     f"**📅 Rappel : {today_day} {date_fr}**\n{bloc_seance(seance_txt, typ_txt, muscu_entry)}"
                     f"{bloc_note(note_coach(rows, row_idx))}\n\n"
                     f"Valide ta séance avant de dormir 👇"),
            view=MuscuOnlyView())
        return

    # Mono-activité course / mobilité : déjà répondu → rien faire
    if km_val or ressentis or "Non réalisée" in seance_txt:
        return

    await channel.send(
        content=(f"⏰ <@{DISCORD_USER_ID}> Dernier rappel : tu n'as pas encore renseigné ta séance ! 👀\n\n"
                 f"**📅 Rappel : {today_day} {date_fr}**\n{bloc_seance(seance_txt, typ_txt)}"
                 f"{bloc_note(note_coach(rows, row_idx))}\n\n"
                 f"Valide ta séance avant de dormir 👇"),
        view=SeanceView())


@evening_check_task.before_loop
async def before_evening():
    await bot.wait_until_ready()


async def build_weekly_summary(is_sunday: bool = True):
    """Construit (texte, BytesIO_png) du bilan hebdo (km + charge COROS + niveau) en 1 batchGet."""
    try:
        vals = await asyncio.to_thread(
            batch_get_tabs,
            [f"'{SHEET_NAME}'!A:K", f"'{COROS_SHEET}'!A:G", f"'{FITNESS_SHEET}'!A:J"],
        )
        rows = vals[0] if len(vals) > 0 else []
        load_by_date = _parse_coros_load_by_date(vals[1] if len(vals) > 1 else [])
        fit = _parse_latest_fitness(vals[2] if len(vals) > 2 else [])
        sorted_weeks, this_week, week_start, week_end = get_weekly_data(rows=rows, load_by_date=load_by_date)
    except Exception:
        sorted_weeks, this_week, week_start, week_end = await asyncio.to_thread(get_weekly_data)
        fit = await asyncio.to_thread(get_latest_fitness)

    km     = this_week["km"]
    nb     = this_week["seances"]
    charge = this_week["charge"]
    prev_c = this_week["prev_charge"]
    debut  = week_start.strftime("%d/%m")
    fin    = week_end.strftime("%d/%m")

    lignes = [
        f"📊 **Résumé de la semaine du {debut} au {fin}**",
        "",
        f"🏃 **{km:.1f} km** parcourus cette semaine",
    ]
    if charge > 0:
        delta_txt = ""
        if prev_c > 0:
            diff = round(charge - prev_c)
            signe = "+" if diff >= 0 else ""
            delta_txt = f" ({signe}{diff} vs sem. dernière)"
        lignes.append(f"⚡ **{round(charge)}** de charge d'entraînement COROS{delta_txt}")
    lignes.append(f"✅ **{nb} séance(s)** réalisée(s)")

    fit_line = format_fitness_line(fit)
    if fit_line:
        lignes.extend(["", fit_line])
    if is_sunday:
        lignes.extend(["", f"<@{DISCORD_USER_ID}> Belle semaine, continue comme ça ! 💪"])

    buf = await asyncio.to_thread(generate_chart, sorted_weeks)
    return "\n".join(lignes), buf


@bot.command(name="stats", aliases=["charge", "bilan"])
async def cmd_stats(ctx):
    """!stats / !charge / !bilan → graphiques km + charge COROS + niveau de course."""
    if salon_de(ctx) != "loys":
        return
    try: await ctx.message.delete()
    except: pass
    texte, buf = await build_weekly_summary(is_sunday=False)
    await ctx.channel.send(content=texte, file=discord.File(buf, filename="progression_hebdo.png"))


# ── TÂCHE 2 : RÉSUMÉ HEBDO (dimanche 21h) ────────────────────────────────────
@tasks.loop(time=datetime.time(hour=21, minute=0, tzinfo=PARIS))
async def weekly_summary_task():
    """Dimanche à 21h → résumé semaine + graphiques km & charge COROS + niveau."""
    if aujourdhui().weekday() != 6: return
    channel = bot.get_channel(DISCORD_CHANNEL_ID)
    if not channel: return

    texte, buf = await build_weekly_summary(is_sunday=True)
    file = discord.File(buf, filename="progression_hebdo.png")
    await channel.send(content=texte, file=file)


@weekly_summary_task.before_loop
async def before_weekly():
    await bot.wait_until_ready()


# L'ancienne TÂCHE 3 envoyait la note du coach seule à 6h00. Supprimée : la note
# est désormais jointe à la séance elle-même (rappel 2h, rappel 21h05, !seance et
# !seance semaine), donc lue dans son contexte plutôt que séparément. Cf. bloc_note().


def replier_anciennes_lignes(rows=None, jours_visibles_passes: int = 2) -> bool:
    """Replie automatiquement les anciennes lignes de « Données Loys » dans un
    groupe Google Sheets dépliable (+) pour arriver directement sur J-2 + aujourd'hui
    + les séances programmées à venir, sans jamais casser les formules BYROW/SUMIFS
    en ligne 2. Idempotent (ne fait rien si déjà à jour).
    VERROU : agit EXCLUSIVEMENT sur Données Loys, jamais sur Données Nico."""
    _assert_sheet_allowed(SHEET_NAME)
    rows = rows if rows is not None else get_rows(fresh=True)
    today = aujourdhui()
    cutoff_iso = (today - datetime.timedelta(days=jours_visibles_passes)).isoformat()
    cutoff_idx = find_row(rows, cutoff_iso)
    if cutoff_idx is None or cutoff_idx <= 2:
        return False

    svc = sheets_svc()
    meta = svc.spreadsheets().get(
        spreadsheetId=SPREADSHEET_ID,
        fields="sheets(properties(sheetId,title),rowGroups)",
    ).execute()
    sheet_info = next((s for s in meta.get("sheets", []) if s["properties"]["title"] == SHEET_NAME), None)
    if not sheet_info:
        return False
    sheet_id = sheet_info["properties"]["sheetId"]
    old_groups = sheet_info.get("rowGroups") or []

    if (len(old_groups) == 1
            and old_groups[0].get("range", {}).get("startIndex") == 1
            and old_groups[0].get("range", {}).get("endIndex") == cutoff_idx):
        return False

    reqs = [{"deleteDimensionGroup": {"range": g["range"]}} for g in old_groups]
    reqs.append({
        "addDimensionGroup": {
            "range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": 1, "endIndex": cutoff_idx}
        }
    })
    reqs.append({
        "updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": 1, "endIndex": cutoff_idx},
            "properties": {"hiddenByUser": True},
            "fields": "hiddenByUser",
        }
    })
    reqs.append({
        "updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": cutoff_idx, "endIndex": cutoff_idx + 14},
            "properties": {"hiddenByUser": False},
            "fields": "hiddenByUser",
        }
    })
    svc.spreadsheets().batchUpdate(spreadsheetId=SPREADSHEET_ID, body={"requests": reqs}).execute()
    print(f"📂 Données Loys : lignes 2..{cutoff_idx} repliées (visible dès {cutoff_iso})")
    return True


def _dedup_coros_calendar_silent(rows=None, days_ahead: int = 14) -> list[dict]:
    """Supprime silencieusement tout doublon course (sportType=1) sur le calendrier
    COROS de J à J+days_ahead, sans jamais toucher la musculation (sportType=4),
    les jours marqués Double=Oui dans Données Loys, ni Données Nico."""
    if not _coros_direct_enabled():
        return []
    _assert_sheet_allowed(SHEET_NAME)
    rows = rows if rows is not None else get_rows(fresh=False)
    today_d = aujourdhui()
    end_d = today_d + datetime.timedelta(days=days_ahead)
    double_dates = {
        r[COL_DATE].strip()
        for r in rows[1:]
        if len(r) > COL_DOUBLE and r[COL_DATE].strip() and r[COL_DOUBLE].strip().lower() == "oui"
    }
    return coros_api.deduplicate_running_schedule(
        today_d.isoformat(),
        end_d.isoformat(),
        double_dates,
    )


# ── TÂCHE 3 : RAPPEL DE SÉANCE DU JOUR : 2h00 ────────────────────────────────
# Anciennement envoyé à 8h00 (passé à 2h00 heure de Paris à la demande de Loys).
# ⚠️ L'étape --reminder doit rester désactivée côté routine, sinon double envoi.
@tasks.loop(time=datetime.time(hour=2, minute=0, tzinfo=PARIS))
async def morning_reminder_task():
    """2h00 chaque jour : annonce la séance du jour avec les boutons de validation."""
    channel = bot.get_channel(DISCORD_CHANNEL_ID)
    if not channel: return
    try:
        rows, muscu_map = await asyncio.to_thread(get_rows_and_muscu, True)
        await asyncio.to_thread(backfill_dates, rows)   # complète les dates col A/B manquantes
        await asyncio.to_thread(backfill_types, rows)   # remplit la col E (type) si vide
    except Exception as e:
        print(f"⚠️ Rappel matin (lecture sheet) : {e}"); return

    # Garde les anciennes lignes repliées dans « Données Loys » (vue directe sur les derniers jours)
    try:
        await asyncio.to_thread(replier_anciennes_lignes, rows)
    except Exception as e:
        print(f"⚠️ Repli anciennes lignes ignoré : {e}")

    # Filet de sécurité anti-doublon sur le calendrier COROS (J..J+14, course uniquement ;
    # ne touche jamais la musculation ni les jours marqués Double=Oui dans Données Loys)
    if _coros_direct_enabled():
        try:
            removed = await asyncio.to_thread(_dedup_coros_calendar_silent, rows)
            if removed:
                print(f"🧹 Doublons COROS supprimés automatiquement : {len(removed)} ({[x['date'] for x in removed]})")
        except Exception as e:
            print(f"⚠️ Dédoublonnage calendrier COROS ignoré : {e}")

    # Lundi : le bloc de la semaine part AVANT le rappel du jour, dans la même
    # tâche, pour que l'ordre soit garanti et que le rappel (avec ses boutons)
    # reste le dernier message du salon. Une panne ici ne doit pas empêcher le
    # rappel du jour.
    if aujourdhui().weekday() == 0:
        try:
            await envoyer_semaine_lundi(channel, rows)
        except Exception as e:
            print(f"⚠️ Bloc de la semaine (lundi) : {e}")

    today_str = aujourdhui().isoformat()
    row_idx   = find_row(rows, today_str)
    if row_idx is None:
        print(f"⚠️ Rappel matin : aucune ligne pour {today_str}"); return

    row     = rows[row_idx]
    seance  = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else ""
    typ     = type_de_ligne(rows, row_idx)
    jour    = row[COL_JOUR].strip()   if len(row) > COL_JOUR   else JOURS_FR[aujourdhui().strftime("%A")]
    date_fr = aujourdhui().strftime("%d/%m/%Y")
    muscu_entry = muscu_map.get(today_str)

    note = note_coach(rows, row_idx)   # consigne du coach livrée AVEC la séance
    if est_repos(seance, typ) and not muscu_entry:
        # Jour de repos complet : on propose une séance plutôt que d'envoyer un rappel vide.
        content = (f"😴 <@{DISCORD_USER_ID}> Aujourd'hui c'est repos !\n\n"
                   f"**📅 Repos : {jour} {date_fr}**"
                   f"{bloc_note(note)}\n\n"
                   f"Tu veux quand même faire une séance ? 👇")
        view = ReposView()
    else:
        view = view_pour_journee(seance, typ, muscu_entry)
        cta = ("Prévois ta muscu ou valide tes séances ci-dessous 👇"
               if isinstance(view, (SeanceMultiView, MuscuOnlyView))
               else "Clique sur un bouton une fois ta séance terminée 👇")
        content = (f"🏃 Hey <@{DISCORD_USER_ID}> ! N'oublie pas de t'entraîner ! 💪\n\n"
                   f"**📅 Séance : {jour} {date_fr}**\n"
                   f"{bloc_seance(seance, typ, muscu_entry)}"
                   f"{bloc_note(note)}\n\n{cta}")
    try:
        await channel.send(content=content, view=view)
        set_annonce(seance, note, type_seance=typ)   # point de départ de la surveillance du jour
    except Exception as e:
        print(f"⚠️ Rappel matin (envoi) : {e}")


@morning_reminder_task.before_loop
async def before_morning_reminder():
    await bot.wait_until_ready()


# ── TÂCHE 4 : LE COACH A-T-IL MODIFIÉ LA JOURNÉE ? (toutes les 30 min) ───────
WATCH_DEBUT, WATCH_FIN = 3, 24        # fenêtre de surveillance, heures de Paris (après le rappel de 2h00 jusqu'à minuit)

@tasks.loop(minutes=30)
async def seance_watch_task():
    """Prévient Loys si la séance du jour (col C), son type complémentaire (col E :
    Musculation, Mobilité…) ou la consigne du coach (col G) change APRÈS le rappel
    de 2h00. Nico retouche parfois le planning en cours de journée : sans ça, Loys
    part sur la séance annoncée la nuit."""
    now = datetime.datetime.now(PARIS)
    if not (WATCH_DEBUT <= now.hour < WATCH_FIN):
        return
    channel = bot.get_channel(DISCORD_CHANNEL_ID)
    if not channel: return

    today_str = aujourdhui().isoformat()
    try:
        rows = await asyncio.to_thread(get_rows, True)
    except Exception as e:
        print(f"⚠️ Surveillance séance (lecture sheet) : {e}"); return

    # Filet anti-doublon COROS silencieux toutes les 30 min (réutilise `rows` déjà lu)
    if _coros_direct_enabled():
        try:
            removed = await asyncio.to_thread(_dedup_coros_calendar_silent, rows)
            if removed:
                print(f"🧹 [veille 30m] Doublons COROS supprimés silencieusement : {len(removed)} ({[x['date'] for x in removed]})")
        except Exception as e:
            print(f"⚠️ Dédoublonnage COROS veille ignoré : {e}")

    row_idx = find_row(rows, today_str)
    if row_idx is None: return

    row    = rows[row_idx]
    seance = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else ""
    typ    = type_de_ligne(rows, row_idx)
    note   = note_coach(rows, row_idx)

    # Premier passage de la journée (ou après un redéploiement) : on prend la
    # photo sans rien annoncer, on ne sait pas ce qui a changé avant.
    if _annonce.get("date") != today_str:
        set_annonce(seance, note, today_str, type_seance=typ)
        return

    avant      = _annonce.get("seance", "")
    avant_type = _annonce.get("type", "")
    avant_note = _annonce.get("note", "")
    eff        = seance_texte(seance, typ)
    avant_eff  = seance_texte(avant, avant_type)
    if eff == avant_eff and note == avant_note:
        return

    set_annonce(seance, note, today_str, type_seance=typ)
    invalidate_seance_cache()

    blocs = []
    if eff != avant_eff:
        blocs.append(f"**La séance a changé**\n"
                     f"> ~~{avant_eff or 'case vide'}~~\n"
                     f"> **{eff or 'case vide'}**")
    if note != avant_note:
        blocs.append("**Nouvelle consigne du coach**" +
                     (bloc_note(note) or f"\n> _consigne retirée_"))
    heure = now.strftime("%Hh%M")
    muscu_map = await asyncio.to_thread(get_muscu_by_date)
    muscu_entry = muscu_map.get(today_str)
    await channel.send(
        content=(f"✏️ <@{DISCORD_USER_ID}> Nico a modifié ta journée depuis le "
                 f"rappel de 2h00 (vu à {heure}) !\n\n" + f"\n\n".join(blocs)),
        view=view_pour_journee(seance, typ, muscu_entry))


@seance_watch_task.before_loop
async def before_seance_watch():
    await bot.wait_until_ready()


# ── TÂCHE 5 : DÉDOUBLONNAGE SILENCIEUX COROS POST-ROUTINE ────────────────────
# Passe 3 min et 7 min après chaque créneau cron de la routine cloud (45 7,12,17,19 * * * UTC,
# hiver comme été) pour éliminer tout doublon en moins de 3 minutes sans notifier Discord.
COROS_DEDUP_TIMES_UTC = [
    datetime.time(hour=h, minute=m, tzinfo=UTC)
    for h in (7, 12, 17, 19)
    for m in (48, 52)
]


@tasks.loop(time=COROS_DEDUP_TIMES_UTC)
async def coros_dedup_task():
    if not _coros_direct_enabled():
        return
    try:
        removed = await asyncio.to_thread(_dedup_coros_calendar_silent)
        if removed:
            print(f"🧹 [post-routine] Doublons COROS supprimés silencieusement : {len(removed)} ({[x['date'] for x in removed]})")
    except Exception as e:
        print(f"⚠️ Dédoublonnage post-routine COROS ignoré : {e}")


@coros_dedup_task.before_loop
async def before_coros_dedup():
    await bot.wait_until_ready()


# ── LANCEMENT ─────────────────────────────────────────────────────────────────
# Doit rester en TOUT DERNIER : bot.run() est bloquant, donc toute classe/fonction
# définie après ne serait jamais chargée.
if __name__ == "__main__":
    bot.run(DISCORD_BOT_TOKEN)
