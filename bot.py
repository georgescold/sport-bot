"""
bot.py - Bot Discord "Road to sub 38"
  !seance                  → séance du jour avec boutons (instantané, cache du jour)
  !seance semaine          → récap de toutes les séances de la semaine (lun→dim)
  !programme <date> : <s>  → modifie le planning
  !claude <demande>        → modification IA du sheet (langage naturel)
  Bouton ✅                → modale ressentis + km
  Bouton ❌                → séance non réalisée
  8h00 quotidien           → séance du jour + note du coach + boutons de validation
                             (jour de repos → propose une séance à saisir :
                              muscu ou course à pied)
  8h00 le lundi            → en plus, juste avant : bloc de la semaine à venir,
                             toutes les séances jour par jour (lun→dim)
  toutes les 30 min        → prévient si le coach modifie la journée après 8h00 (jusqu'à minuit)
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

import os, re, json, asyncio, io, datetime
from datetime import date
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks
from discord import ui
from google.oauth2 import service_account
from googleapiclient.discovery import build

try:
    import enzo                      # suivi du second athlete, module independant
except Exception as _e:              # pragma: no cover
    enzo = None
    print(f"⚠️ Module enzo indisponible : {_e}")

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# ── CONFIG ────────────────────────────────────────────────────────────────────
DISCORD_BOT_TOKEN  = os.environ["DISCORD_BOT_TOKEN"]
DISCORD_CHANNEL_ID = int(os.environ["DISCORD_CHANNEL_ID"])
DISCORD_USER_ID    = int(os.environ["DISCORD_USER_ID"])
SPREADSHEET_ID     = os.environ["SPREADSHEET_ID"]
SHEET_NAME         = "Données Loys"  # NE JAMAIS écrire dans "Données Nico"
SA_JSON            = os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]

PARIS = ZoneInfo("Europe/Paris")

def aujourdhui() -> date:
    """Le jour vécu à Paris, pas celui du serveur. Railway tourne en UTC : entre
    minuit et 2h du matin, date.today() renverrait encore la veille."""
    return datetime.datetime.now(PARIS).date()

# Disposition « Données Loys » : A=date B=jour C=séance … F=ressentis
# G="Notes Nico" (colonne du COACH : NE JAMAIS écrire) H=km_journee I=km_semaine
COL_DATE       = 0   # A
COL_JOUR       = 1   # B
COL_SEANCE     = 2   # C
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

# ── GOOGLE SHEETS ─────────────────────────────────────────────────────────────
def sheets_svc():
    creds = service_account.Credentials.from_service_account_info(
        json.loads(SA_JSON), scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return build("sheets", "v4", credentials=creds)

def get_rows():
    r = sheets_svc().spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID, range=f"'{SHEET_NAME}'!A:K").execute()
    return r.get("values", [])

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
    sheets_svc().spreadsheets().values().update(
        spreadsheetId=SPREADSHEET_ID,
        range=f"'{SHEET_NAME}'!{chr(65+col)}{row+1}",
        valueInputOption="USER_ENTERED" if parse else "RAW",
        body={"values": [[val]]}).execute()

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


def bloc_seance(seance: str, type_seance: str = "") -> str:
    """Bloc cité Discord de la séance du jour (col C + compléments col E mis en avant)."""
    s = (seance or "").strip()
    extras = complements_type(s, type_seance)
    lignes = []
    if s and not (extras and _est_libelle_repos(s)):
        if "\n" in s:
            lignes.extend(f"> {l}" for l in s.splitlines())
        else:
            lignes.append(f"> **{s}**")
        for tag in extras:
            lignes.append(f"> {_emoji_complement(tag)} **+ {tag}**")
        return "\n".join(lignes)
    if extras:
        a_repos = _est_libelle_repos(s) or any(
            t.lower() == "repos" for t in tags_type(type_seance)
        )
        corps = " + ".join(f"{_emoji_complement(t)} **{t}**" for t in extras)
        return f"> {corps}" + (" _(repos course)_" if a_repos else "")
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

# ── DONNÉES COROS (CHARGE D'ENTRAÎNEMENT & NIVEAU DE COURSE) ─────────────────
COROS_SHEET   = "Suivi COROS"
FITNESS_SHEET = "Fitness COROS"


def get_coros_load_by_date() -> dict[str, float]:
    """Somme la charge d'entraînement (col G de « Suivi COROS ») par date ISO.
    Déduplique par Coros_ID pour ne jamais compter deux fois la même séance."""
    try:
        res = sheets_svc().spreadsheets().values().get(
            spreadsheetId=SPREADSHEET_ID, range=f"'{COROS_SHEET}'!A:G").execute()
        rows = res.get("values", [])
    except Exception:
        return {}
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
        if direction not in ("import", "load") or statut != "done" or not charge_s:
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


def get_latest_fitness() -> dict | None:
    """Dernier relevé EvoLab dans « Fitness COROS » (ou None si absent)."""
    try:
        res = sheets_svc().spreadsheets().values().get(
            spreadsheetId=SPREADSHEET_ID, range=f"'{FITNESS_SHEET}'!A:J").execute()
        rows = res.get("values", [])
    except Exception:
        return None
    if len(rows) <= 1:
        return None
    r = rows[-1]
    g = lambda i: r[i].strip() if len(r) > i else ""
    return {
        "date": g(0), "running_fitness": g(1), "vo2max": g(2),
        "threshold_pace": g(3), "threshold_hr": g(4), "pred_10k": g(5),
        "base_fitness": g(6), "load_impact": g(7), "recovery_status": g(8),
    }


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

def get_weekly_data():
    rows  = get_rows()
    kmc   = km_jour_col(rows)
    tc    = type_seance_col(rows)
    load_by_date = get_coros_load_by_date()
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

    BG = "#191919"; ORANGE = "#FC4C02"; CYAN = "#00D2D3"
    if has_load:
        fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 7.2), sharex=False)
        fig.patch.set_facecolor(BG)
        _draw_panel(ax1, x, kms, ORANGE, "km", "Volume hebdomadaire (km)",
                    x_ticks, x_labels, show_x_labels=False)
        _draw_panel(ax2, x, charges, CYAN, "", "Charge d'entraînement hebdomadaire (COROS)",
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

    def __init__(self, row_index, km_col=COL_KM_JOUR, jour: date = None, default_km: str = None):
        super().__init__()
        self.row_index = row_index
        self.km_col    = km_col   # colonne km_journee résolue par en-tête
        self.jour      = jour
        if default_km is not None:
            self.km.default = default_km

    async def on_submit(self, interaction: discord.Interaction):
        r = str(self.ressentis); k = str(self.km).replace(",", ".")
        await asyncio.to_thread(write_cell, self.row_index, COL_RESSENTIS, r)
        await asyncio.to_thread(write_cell, self.row_index, self.km_col, k, True)
        quand = ""
        if self.jour and self.jour != aujourdhui():     # rattrapage d'un oubli
            quand = f" pour ta séance de {JOURS_FR[self.jour.strftime('%A')].lower()} {self.jour.strftime('%d/%m')}"
        await interaction.response.edit_message(
            content=(f"<@{DISCORD_USER_ID}> Super, c'est noté{quand} ! 🎉\n"
                     f"**Ressentis :** {r}\n**Km :** {k} km\nBravo pour la séance ! 🏃‍♂️🔥"),
            view=None)


# ── CE QUI A ÉTÉ ANNONCÉ SUR DISCORD AUJOURD'HUI ─────────────────────────────
# Photo de la séance (col C) et de la consigne du coach (col G) au moment où le
# bot les a annoncées. seance_watch_task compare le Sheet à cette photo : si Nico
# retouche la journée après le rappel de 8h00, Loys est prévenu au lieu de courir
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
# propre message à 8h00.
def jour_du_message(interaction: discord.Interaction) -> date:
    msg = interaction.message
    return msg.created_at.astimezone(PARIS).date() if msg else aujourdhui()


def date_du_message_coros(interaction: discord.Interaction) -> date:
    """Extrait la date (DD/MM/YYYY) d'un message de synchro COROS, avec repli
    sur jour_du_message(). Permet de commenter une sortie de la veille même si
    la synchro a tourné le lendemain."""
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

    def __init__(self, row_index: int, jour: date):
        super().__init__()
        self.row_index = row_index
        self.jour      = jour

    async def on_submit(self, interaction: discord.Interaction):
        r = str(self.ressentis).strip()
        rows = await asyncio.to_thread(get_rows)
        existant = ""
        if self.row_index < len(rows) and len(rows[self.row_index]) > COL_RESSENTIS:
            existant = rows[self.row_index][COL_RESSENTIS].strip()
        nouveau = f"{existant}\n\nRessentis : {r}" if existant else r
        await asyncio.to_thread(write_cell, self.row_index, COL_RESSENTIS, nouveau)
        date_fr = self.jour.strftime("%d/%m/%Y")
        base_msg = (interaction.message.content.split("\n\nC'est déjà noté")[0]
                    if interaction.message and interaction.message.content else f"⌚ Séance du {date_fr}")
        await interaction.response.edit_message(
            content=f"{base_msg}\n\n✅ **Ressentis ajoutés ({date_fr}) :** {r}",
            view=None)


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


async def programmer_seance_repos(interaction: discord.Interaction, jour: date,
                                  texte: str, typ: str, emoji: str):
    """Jour de repos : écrit dans la ligne de `jour` (le jour du message) la
    séance que Loys s'est programmée (col C + type en col E), puis affiche les
    boutons de validation."""
    rows    = await asyncio.to_thread(get_rows)
    row_idx = find_row(rows, jour.isoformat())
    if row_idx is None:
        await interaction.response.send_message(
            f"❌ Aucune ligne pour le {jour.strftime('%d/%m')} dans le planning, impossible d'écrire.",
            ephemeral=True)
        return
    # Le mot « repos » est volontairement remplacé : la journée devient une
    # vraie séance pour tout le reste du bot (relance 21h05, récap hebdo,
    # graphe) qui teste la présence de « repos » dans la col C.
    await asyncio.to_thread(write_cell, row_idx, COL_SEANCE, texte)
    await asyncio.to_thread(write_cell, row_idx, COL_TYPE, typ)
    invalidate_seance_cache()
    if jour == aujourdhui():
        set_annonce(texte, _annonce.get("note", ""), type_seance=typ)
    await interaction.response.edit_message(
        content=(f"{emoji} <@{DISCORD_USER_ID}> C'est noté dans le planning !\n\n"
                 f"**📅 Séance : {JOURS_FR[jour.strftime('%A')]} {jour.strftime('%d/%m/%Y')}**\n"
                 f"> **{texte}**\n\n"
                 f"Clique sur un bouton une fois la séance terminée 👇"),
        view=SeanceView())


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
        await programmer_seance_repos(
            interaction, self.jour, f"renfo muscu : {str(self.contenu).strip()}", "Renfo", "💪")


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
        jour = jour_du_message(interaction)
        rows = await asyncio.to_thread(get_rows)
        return rows, find_row(rows, jour.isoformat()), jour

    @ui.button(label="✅ Séance faite", style=discord.ButtonStyle.success, custom_id="btn_valider")
    async def valider(self, interaction: discord.Interaction, button: ui.Button):
        rows, row_idx, jour = await self._ligne_du_message(interaction)
        if row_idx is None:
            await interaction.response.send_message(
                f"❌ Aucune séance trouvée pour le {jour.strftime('%d/%m')}.", ephemeral=True)
            return
        row        = rows[row_idx]
        seance_txt = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else ""
        typ_txt    = type_de_ligne(rows, row_idx)
        sans_course = (
            not any(t.lower() in _TYPES_COURSE for t in tags_type(typ_txt))
            and (not seance_txt or seance_type(seance_txt) in ("Repos", "Renfo", "Mobilité"))
        )
        await interaction.response.send_modal(
            RessentisModal(row_idx, km_jour_col(rows), jour,
                           default_km="0" if sans_course else None))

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

async def get_today_seance() -> dict:
    """Renvoie {"date", "row_idx", "seance", "type", "jour"} pour aujourd'hui (avec cache)."""
    today_str = aujourdhui().isoformat()
    if _seance_cache.get("date") == today_str:
        return _seance_cache
    rows    = await asyncio.to_thread(get_rows)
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
    """Construit (content, view) du message de séance du jour. view=None si pas de boutons."""
    info    = await get_today_seance()
    date_fr = aujourdhui().strftime("%d/%m/%Y")
    if info["row_idx"] is None:
        return (f"<@{DISCORD_USER_ID}> Aucune séance trouvée pour aujourd'hui ({info['date']}) 🤔", None)
    # Relecture fraîche de la ligne (séance, type, note du coach) : Nico peut
    # ajouter une note ou cocher « Musculation » / « Mobilité » en col E à tout moment.
    rows    = await asyncio.to_thread(get_rows)
    row_idx = info["row_idx"]
    row     = rows[row_idx] if row_idx < len(rows) else []
    seance  = row[COL_SEANCE].strip() if len(row) > COL_SEANCE else info["seance"]
    typ     = type_de_ligne(rows, row_idx) if row else info.get("type", "")
    note    = await asyncio.to_thread(note_coach, rows, row_idx)
    if est_repos(seance, typ):
        return ((f"😴 <@{DISCORD_USER_ID}> Aujourd'hui c'est repos !\n\n"
                 f"**📅 Repos : {info['jour']} {date_fr}**"
                 f"{bloc_note(note)}\n\n"
                 f"Tu veux quand même faire une séance ? 👇"), ReposView())
    content = (f"🏃 Hey <@{DISCORD_USER_ID}> ! N'oublie pas de t'entraîner ! 💪\n\n"
               f"**📅 Séance : {info['jour']} {date_fr}**\n{bloc_seance(seance, typ)}"
               f"{bloc_note(note)}\n\n"
               f"Clique sur un bouton une fois ta séance terminée 👇")
    return (content, SeanceView())


async def send_seance_msg(channel):
    """Envoie le message de séance du jour avec boutons."""
    content, view = await build_seance_response()
    if view:
        await channel.send(content=content, view=view)
    else:
        await channel.send(content=content)


def lignes_semaine(rows, today: date, load_by_date: dict[str, float] | None = None):
    """Une ligne par jour (lundi → dimanche) de la semaine qui contient `today`.
    Partagé par !seance semaine et par le bloc du lundi matin.
    Renvoie (lundi, dimanche, lignes)."""
    kmc   = km_jour_col(rows)
    tc    = type_seance_col(rows)
    week_start = today - datetime.timedelta(days=today.weekday())   # lundi
    week_end   = week_start + datetime.timedelta(days=6)
    nc    = notes_nico_col(rows)
    load_by_date = load_by_date or {}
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
        texte   = seance_texte(seance, typ)
        if not texte:
            body = "_rien de programmé_"
        elif est_repos(seance, typ):
            body = f"{texte} 😴"
        else:
            badges = []
            if km:     badges.append(f"✅ {km} km")
            if charge: badges.append(f"⚡ {round(charge)}")
            body = f"{texte} ({' · '.join(badges)})" if badges else texte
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
    """Récap texte de toutes les séances de la semaine en cours (lundi → dimanche)."""
    rows = await asyncio.to_thread(get_rows)
    load = await asyncio.to_thread(get_coros_load_by_date)
    week_start, week_end, lines = lignes_semaine(rows, aujourdhui(), load)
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
    week_start, week_end, lines = lignes_semaine(rows, aujourdhui())
    texte = (f"🗓️ **Ta semaine à venir : du {week_start.strftime('%d/%m')} "
             f"au {week_end.strftime('%d/%m')}**\n\n" + "\n".join(lines))
    for morceau in decouper_message(texte):
        await channel.send(morceau)


_tree_synced = False

@bot.event
async def on_ready():
    global _tree_synced
    print(f"✅ Connecté : {bot.user}")
    # on_ready peut être rappelé à chaque reconnexion Gateway → tout doit être idempotent
    if not weekly_summary_task.is_running(): weekly_summary_task.start()
    if not evening_check_task.is_running():  evening_check_task.start()
    if not morning_reminder_task.is_running(): morning_reminder_task.start()
    if not seance_watch_task.is_running(): seance_watch_task.start()
    bot.add_view(SeanceView())
    bot.add_view(ReposView())
    bot.add_view(ChoixSeanceView())
    bot.add_view(CorosRessentisView())
    if enzo:
        try:
            enzo.init(bot, prochain_run=next_routine_run)
        except Exception as e:
            print(f"⚠️ Demarrage du suivi d'Enzo : {e}")
    # Les slash commands ont été retirées (tout passe par !seance / !programme /
    # !claude) : on synchronise un arbre vide pour les désenregistrer de Discord.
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
    # Pré-chauffe le cache du jour pour que le premier /seance soit instantané
    try:
        await get_today_seance()
    except Exception as e:
        print(f"⚠️ Pré-chargement séance du jour : {e}")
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

# Heures de passage (Paris) de la routine cloud qui traite l'onglet Commandes.
# À garder synchro avec le cron de la routine claude.ai : 45 7,12,17,18,21 * * *
# (Ces passages ne servent plus qu'à l'onglet Commandes : le rappel de séance est
#  désormais envoyé par morning_reminder_task à 8h00, cf. plus bas.)
ROUTINE_RUN_TIMES = (
    datetime.time(7, 45), datetime.time(12, 45), datetime.time(17, 45),
    datetime.time(18, 45), datetime.time(21, 45),
)

def next_routine_run() -> datetime.datetime:
    """Prochain passage de la routine cloud (datetime aware, Paris)."""
    now = datetime.datetime.now(PARIS)
    for t in ROUTINE_RUN_TIMES:
        run = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if run > now:
            return run
    t = ROUTINE_RUN_TIMES[0]
    return (now + datetime.timedelta(days=1)).replace(
        hour=t.hour, minute=t.minute, second=0, microsecond=0)


@bot.command(name="claude")
async def cmd_claude(ctx, *, request: str = ""):
    """!claude <demande> → enregistre dans l'onglet Commandes pour traitement Cowork.
    Dans le salon d'Enzo, la demande part dans SON onglet Commandes."""
    salon = salon_de(ctx)
    if salon is None: return
    if salon == "enzo":
        await enzo.commande_claude(ctx.channel, ctx.author.id, request)
        return
    if not request:
        await ctx.reply(
            "Dis-moi ce que tu veux modifier ! 💬\n"
            "Ex: `!claude j'ai oublié mes km du lundi 3 juin, c'était 8.5 km`\n"
            "Ex: `!claude mon ressenti du 5 juin : FC moy 148, jambes lourdes`\n"
            "Ex: `!claude la séance du 10 juin était un footing 45min`"
        )
        return
    try:
        ts  = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")
        svc = sheets_svc()
        svc.spreadsheets().values().append(
            spreadsheetId=SPREADSHEET_ID,
            range=f"'{COMMANDS_SHEET}'!A:C",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": [[ts, request, "pending"]]}
        ).execute()
        run = int(next_routine_run().timestamp())
        await ctx.reply(
            f"✍️ Demande reçue ! Je la traite au prochain passage de la routine : "
            f"<t:{run}:t>, soit <t:{run}:R> ⏳"
        )
    except Exception as e:
        await ctx.reply(f"❌ Erreur : {e}")
@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound): return
    print(f"Erreur commande : {error}")


# ── TÂCHE 1 : RAPPEL 21h05 (tous les jours) ──────────────────────────────────
@tasks.loop(time=datetime.time(hour=21, minute=5, tzinfo=PARIS))
async def evening_check_task():
    """Rappel si séance non renseignée ; message neutre si aucune séance programmée."""
    channel = bot.get_channel(DISCORD_CHANNEL_ID)
    if not channel: return

    today_str = aujourdhui().isoformat()
    date_fr   = aujourdhui().strftime("%d/%m/%Y")
    today_day = JOURS_FR[aujourdhui().strftime("%A")]

    rows    = await asyncio.to_thread(get_rows)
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

    # Case vide ou repos complet → dernier rappel neutre, pas de tag. La journée reste
    # ouverte : on laisse les boutons pour ajouter une séance.
    if est_repos(seance_txt, typ_txt):
        await channel.send(
            content=(f"😴 Dernier rappel : pas de séance programmée aujourd'hui, "
                     f"bonne récupération ! 🛋️\n"
                     f"Si tu t'y mets quand même, tu peux encore l'ajouter 👇"),
            view=ReposView())
        return

    # Déjà répondu → rien faire
    kmc       = km_jour_col(rows)
    km_val    = row[kmc].strip()           if len(row) > kmc           else ""
    ressentis = row[COL_RESSENTIS].strip() if len(row) > COL_RESSENTIS else ""
    if km_val or ressentis or "Non réalisée" in seance_txt:
        return

    # Séance prévue mais pas encore renseignée → retag avec boutons
    view = SeanceView()
    await channel.send(
        content=(f"⏰ <@{DISCORD_USER_ID}> Dernier rappel : tu n'as pas encore renseigné ta séance ! 👀\n\n"
                 f"**📅 Rappel : {today_day} {date_fr}**\n{bloc_seance(seance_txt, typ_txt)}"
                 f"{bloc_note(note_coach(rows, row_idx))}\n\n"
                 f"Valide ta séance avant de dormir 👇"),
        view=view)


@evening_check_task.before_loop
async def before_evening():
    await bot.wait_until_ready()


async def build_weekly_summary(is_sunday: bool = True):
    """Construit (texte, BytesIO_png) du bilan hebdo (km + charge COROS + niveau)."""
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
# est désormais jointe à la séance elle-même (rappel 8h, rappel 21h05, !seance et
# !seance semaine), donc lue dans son contexte plutôt que 2h avant. Cf. bloc_note().


# ── TÂCHE 3 : RAPPEL DE SÉANCE DU MATIN : 8h00 ───────────────────────────────
# Anciennement envoyé par la routine cloud claude.ai (`sport_bot.py --reminder`,
# fenêtre 17h-18h). Rapatrié ici : le bot Railway tourne déjà 24/7, c'est plus
# fiable et la planification est versionnée avec le code.
# ⚠️ L'étape --reminder doit rester désactivée côté routine, sinon double envoi.
@tasks.loop(time=datetime.time(hour=8, minute=0, tzinfo=PARIS))
async def morning_reminder_task():
    """8h00 chaque jour : annonce la séance du jour avec les boutons de validation."""
    channel = bot.get_channel(DISCORD_CHANNEL_ID)
    if not channel: return
    try:
        rows = await asyncio.to_thread(get_rows)
        await asyncio.to_thread(backfill_dates, rows)   # complète les dates col A/B manquantes
        await asyncio.to_thread(backfill_types, rows)   # remplit la col E (type) si vide
    except Exception as e:
        print(f"⚠️ Rappel matin (lecture sheet) : {e}"); return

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

    note = note_coach(rows, row_idx)   # consigne du coach livrée AVEC la séance
    if est_repos(seance, typ):
        # Jour de repos complet : on propose une séance plutôt que d'envoyer un rappel vide.
        content = (f"😴 <@{DISCORD_USER_ID}> Aujourd'hui c'est repos !\n\n"
                   f"**📅 Repos : {jour} {date_fr}**"
                   f"{bloc_note(note)}\n\n"
                   f"Tu veux quand même faire une séance ? 👇")
        view = ReposView()
    else:
        content = (f"🏃 Hey <@{DISCORD_USER_ID}> ! N'oublie pas de t'entraîner ! 💪\n\n"
                   f"**📅 Séance : {jour} {date_fr}**\n"
                   f"{bloc_seance(seance, typ)}"
                   f"{bloc_note(note)}\n\n"
                   f"Clique sur un bouton une fois ta séance terminée 👇")
        view = SeanceView()
    try:
        await channel.send(content=content, view=view)
        set_annonce(seance, note, type_seance=typ)   # point de départ de la surveillance du jour
    except Exception as e:
        print(f"⚠️ Rappel matin (envoi) : {e}")


@morning_reminder_task.before_loop
async def before_morning_reminder():
    await bot.wait_until_ready()


# ── TÂCHE 4 : LE COACH A-T-IL MODIFIÉ LA JOURNÉE ? (toutes les 30 min) ───────
WATCH_DEBUT, WATCH_FIN = 9, 24        # fenêtre de surveillance, heures de Paris (jusqu'à minuit)

@tasks.loop(minutes=30)
async def seance_watch_task():
    """Prévient Loys si la séance du jour (col C), son type complémentaire (col E :
    Musculation, Mobilité…) ou la consigne du coach (col G) change APRÈS le rappel
    de 8h00. Nico retouche parfois le planning en cours de journée : sans ça, Loys
    part sur la séance annoncée le matin."""
    now = datetime.datetime.now(PARIS)
    if not (WATCH_DEBUT <= now.hour < WATCH_FIN):
        return
    channel = bot.get_channel(DISCORD_CHANNEL_ID)
    if not channel: return

    today_str = aujourdhui().isoformat()
    try:
        rows = await asyncio.to_thread(get_rows)
    except Exception as e:
        print(f"⚠️ Surveillance séance (lecture sheet) : {e}"); return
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
    await channel.send(
        content=(f"✏️ <@{DISCORD_USER_ID}> Nico a modifié ta journée depuis le "
                 f"rappel de 8h00 (vu à {heure}) !\n\n" + f"\n\n".join(blocs)),
        view=ReposView() if est_repos(seance, typ) else SeanceView())


@seance_watch_task.before_loop
async def before_seance_watch():
    await bot.wait_until_ready()


# ── LANCEMENT ─────────────────────────────────────────────────────────────────
# Doit rester en TOUT DERNIER : bot.run() est bloquant, donc toute classe/fonction
# définie après ne serait jamais chargée.
if __name__ == "__main__":
    bot.run(DISCORD_BOT_TOKEN)
