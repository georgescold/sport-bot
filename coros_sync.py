"""coros_sync.py - Pont Google Sheets <-> MCP COROS pour la routine cloud.

Utilisé par la routine Claude Code cloud (connectée au MCP officiel COROS
`https://mcp.coros.com/mcp`) afin de :
  1. détecter les jours récents sans km enregistrés à synchroniser depuis COROS (course)
     ET les séances de musculation terminées (indépendantes des km, compatible multi-activité) ;
  2. détecter les séances de course à venir de Nico pas encore poussées sur COROS ;
  3. détecter les séances de musculation prévues par Loys sur Discord (onglet « Musculation »)
     à planifier dans COROS sans toucher la séance de course du même jour ;
  4. synchroniser la bibliothèque musculation COROS (onglet « Biblio COROS ») pour
     sélection en 1 clic sur Discord ;
  5. écrire proprement une activité course dans « Données Loys » (km + splits/FC) ou une
     activité muscu dans « Musculation » + append dans « Données Loys » col F (sans jamais
     toucher Km_journee) avec anti-doublon + charge dans « Suivi COROS » ;
  6. enregistrer l'historique des charges d'entraînement et suivre l'évolution EvoLab
     dans « Fitness COROS ».

Usage :
  python3 coros_sync.py --status
  python3 coros_sync.py --apply-import          < plan.json
  python3 coros_sync.py --apply-strength-import < plan.json
  python3 coros_sync.py --mark-pushed           < plan.json
  python3 coros_sync.py --mark-strength-pushed  < plan.json
  python3 coros_sync.py --sync-library          < plan.json
  python3 coros_sync.py --record-load           < plan.json
  python3 coros_sync.py --update-fitness        < plan.json
"""

import argparse
import contextlib
import datetime
import json
import re
import sys
from datetime import date, timedelta
from zoneinfo import ZoneInfo

import sport_bot as sb

PARIS = ZoneInfo("Europe/Paris")
COROS_SHEET = "Suivi COROS"
FITNESS_SHEET = "Fitness COROS"
MUSCU_SHEET = "Musculation"
LIB_SHEET = "Biblio COROS"

COROS_HEADERS = ["Date", "Direction", "Coros_ID", "Libelle", "Statut", "Timestamp", "Charge"]
FITNESS_HEADERS = [
    "Date", "Niveau_course", "VO2max", "Allure_seuil", "FC_seuil",
    "Pred_10km", "Condition_base", "Impact_charge", "Statut_recup", "Timestamp",
]
MUSCU_HEADERS = [
    "Date", "Nom", "Programme", "Coros_Workout_ID", "Statut_COROS",
    "Statut_Seance", "Ressentis", "Charge_COROS", "Timestamp",
]
LIB_HEADERS = ["Workout_ID", "Nom", "Sport", "Timestamp"]

# Types purement non-course : on ne les pousse pas comme séances de course sur la montre
_NON_RUNNING_ONLY = {"repos", "musculation", "renfo", "mobilité", "mobilite"}


def aujourdhui() -> date:
    return datetime.datetime.now(PARIS).date()


def _parse_float(val) -> float | None:
    if val is None:
        return None
    s = str(val).strip().replace(",", ".")
    if not s:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def _fmt_num(val) -> str:
    f = _parse_float(val)
    if f is None:
        return ""
    if abs(f - round(f)) < 1e-6:
        return str(int(round(f)))
    return f"{f:.1f}".rstrip("0").rstrip(".")


def _parse_duration_sec(txt: str) -> int | None:
    """Convertit '39:15', '39m15s', '4\'10/km', '1:25:10' en secondes pour comparer."""
    s = (txt or "").strip()
    if not s:
        return None
    m = re.search(r"(\d+):(\d{2}):(\d{2})", s)
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    m = re.search(r"(\d+)\s*[:'m]\s*(\d{2})", s)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    return None


_KNOWN_TABS: set[str] = set()
_TECHNICAL_TABS = {COROS_SHEET, LIB_SHEET}


def _ensure_tab(svc, title: str, headers: list[str], *, hidden: bool | None = None):
    if title in _KNOWN_TABS:
        return
    meta = svc.spreadsheets().get(
        spreadsheetId=sb.SPREADSHEET_ID,
        fields="sheets.properties.title",
    ).execute()
    titles = {s["properties"]["title"] for s in meta.get("sheets", [])}
    _KNOWN_TABS.update(titles)
    end_col = chr(ord("A") + len(headers) - 1)
    if title not in titles:
        props = {"title": title}
        if hidden if hidden is not None else (title in _TECHNICAL_TABS):
            props["hidden"] = True
        svc.spreadsheets().batchUpdate(
            spreadsheetId=sb.SPREADSHEET_ID,
            body={"requests": [{"addSheet": {"properties": props}}]},
        ).execute()
        svc.spreadsheets().values().update(
            spreadsheetId=sb.SPREADSHEET_ID,
            range=f"'{title}'!A1:{end_col}1",
            valueInputOption="RAW",
            body={"values": [headers]},
        ).execute()
        _KNOWN_TABS.add(title)
        return
    # Si de nouvelles colonnes ont été ajoutées au schéma (ex: Charge en G), complète l'en-tête
    res = svc.spreadsheets().values().get(
        spreadsheetId=sb.SPREADSHEET_ID,
        range=f"'{title}'!A1:{end_col}1",
    ).execute()
    cur = res.get("values", [[]])[0] if res.get("values") else []
    if len(cur) < len(headers):
        svc.spreadsheets().values().update(
            spreadsheetId=sb.SPREADSHEET_ID,
            range=f"'{title}'!A1:{end_col}1",
            valueInputOption="RAW",
            body={"values": [headers]},
        ).execute()


def ensure_coros_sheet(svc=None):
    svc = svc or sb.get_sheets_service()
    _ensure_tab(svc, COROS_SHEET, COROS_HEADERS)


def ensure_fitness_sheet(svc=None):
    svc = svc or sb.get_sheets_service()
    _ensure_tab(svc, FITNESS_SHEET, FITNESS_HEADERS)


def ensure_muscu_sheet(svc=None):
    svc = svc or sb.get_sheets_service()
    _ensure_tab(svc, MUSCU_SHEET, MUSCU_HEADERS)


def ensure_library_sheet(svc=None):
    svc = svc or sb.get_sheets_service()
    _ensure_tab(svc, LIB_SHEET, LIB_HEADERS)


def get_coros_log(svc=None) -> list[list[str]]:
    svc = svc or sb.get_sheets_service()
    ensure_coros_sheet(svc)
    res = svc.spreadsheets().values().get(
        spreadsheetId=sb.SPREADSHEET_ID,
        range=f"'{COROS_SHEET}'!A:G",
    ).execute()
    return res.get("values", [])


def get_fitness_log(svc=None) -> list[list[str]]:
    svc = svc or sb.get_sheets_service()
    ensure_fitness_sheet(svc)
    res = svc.spreadsheets().values().get(
        spreadsheetId=sb.SPREADSHEET_ID,
        range=f"'{FITNESS_SHEET}'!A:J",
    ).execute()
    return res.get("values", [])


def get_muscu_rows(svc=None) -> list[list[str]]:
    svc = svc or sb.get_sheets_service()
    ensure_muscu_sheet(svc)
    res = svc.spreadsheets().values().get(
        spreadsheetId=sb.SPREADSHEET_ID,
        range=f"'{MUSCU_SHEET}'!A:I",
    ).execute()
    return res.get("values", [])


def get_library_rows(svc=None) -> list[list[str]]:
    svc = svc or sb.get_sheets_service()
    ensure_library_sheet(svc)
    res = svc.spreadsheets().values().get(
        spreadsheetId=sb.SPREADSHEET_ID,
        range=f"'{LIB_SHEET}'!A:D",
    ).execute()
    return res.get("values", [])


def _muscu_row_to_dict(r: list[str], row_num: int) -> dict:
    g = lambda i: r[i].strip() if len(r) > i else ""
    return {
        "row_num": row_num,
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


def append_coros_log(svc, date_iso: str, direction: str, coros_id: str,
                     libelle: str, statut: str = "done", charge=None):
    ensure_coros_sheet(svc)
    ts = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")
    charge_str = _fmt_num(charge) if charge is not None else ""
    svc.spreadsheets().values().append(
        spreadsheetId=sb.SPREADSHEET_ID,
        range=f"'{COROS_SHEET}'!A:G",
        valueInputOption="USER_ENTERED" if charge_str else "RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": [[date_iso, direction, str(coros_id or ""),
                          (libelle or "")[:300], statut, ts, charge_str]]},
    ).execute()


def _header_col(rows, needle: str, default: int) -> int:
    if rows and rows[0]:
        for i, raw in enumerate(rows[0]):
            if needle in (raw or "").strip().lower():
                return i
    return default


def _norm_seance(txt: str) -> str:
    """Normalise les espaces/retours à la ligne pour comparer deux libellés de séance sans faux positif."""
    return " ".join((txt or "").split()).strip()


def _is_running_workout(seance: str, typ: str) -> bool:
    """True si la séance comporte de la course à pied à pousser sur la montre."""
    s = (seance or "").strip()
    if not s or "non réalisée" in s.lower():
        return False
    low = s.lower().rstrip(".")
    if low == "repos":
        return False
    tags = [t.strip().lower() for t in (typ or "").split(",") if t.strip()]
    if tags:
        if all(t in _NON_RUNNING_ONLY for t in tags):
            return False
        return True
    return sb.seance_type(s) == "Footing"


def _fitness_row_to_dict(r: list[str]) -> dict:
    def g(i):
        return r[i].strip() if len(r) > i else ""
    return {
        "date": g(0),
        "running_fitness": g(1),
        "vo2max": g(2),
        "threshold_pace": g(3),
        "threshold_hr": g(4),
        "pred_10k": g(5),
        "base_fitness": g(6),
        "load_impact": g(7),
        "recovery_status": g(8),
        "timestamp": g(9),
    }


PUSH_LOCK_TTL_SECONDS = 900  # 15 min : évite qu'une 2e routine pousse en double le même créneau


def _parse_paris_ts(ts_str: str) -> datetime.datetime | None:
    s = (ts_str or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.datetime.strptime(s, fmt).replace(tzinfo=PARIS)
        except ValueError:
            continue
    return None


def cmd_status(days_back: int = 2, days_ahead: int = 7, strength_days_ahead: int = 14,
               readonly: bool = False) -> dict:
    svc = sb.get_sheets_service()
    ensure_coros_sheet(svc)
    ensure_fitness_sheet(svc)
    ensure_muscu_sheet(svc)
    ensure_library_sheet(svc)
    batch = svc.spreadsheets().values().batchGet(
        spreadsheetId=sb.SPREADSHEET_ID,
        ranges=[
            f"'{sb.SHEET_NAME}'!A:K",
            f"'{COROS_SHEET}'!A:G",
            f"'{FITNESS_SHEET}'!A:J",
            f"'{MUSCU_SHEET}'!A:I",
            f"'{LIB_SHEET}'!A:D",
        ],
    ).execute()
    vrs = batch.get("valueRanges", [])
    rows       = vrs[0].get("values", []) if len(vrs) > 0 else []
    log        = vrs[1].get("values", []) if len(vrs) > 1 else []
    fit_log    = vrs[2].get("values", []) if len(vrs) > 2 else []
    muscu_rows = vrs[3].get("values", []) if len(vrs) > 3 else []
    lib_rows   = vrs[4].get("values", []) if len(vrs) > 4 else []

    kmc = sb.km_jour_col(rows)
    tc = _header_col(rows, "type", sb.COL_TYPE)
    nc = _header_col(rows, "nico", sb.COL_NOTES_NICO)

    imported_ids: set[str] = set()
    imported_strength_ids: set[str] = set()
    load_ids: set[str] = set()
    load_count = 0
    imported_by_date: dict[str, list[str]] = {}
    imported_strength_by_date: dict[str, list[str]] = {}
    last_pushed_by_date: dict[str, tuple[str, str]] = {}
    active_push_locks: dict[str, str] = {}
    now_paris = datetime.datetime.now(PARIS)

    for r in log[1:]:
        if len(r) < 2:
            continue
        d_iso = r[0].strip()
        direction = r[1].strip().lower()
        cid = r[2].strip() if len(r) > 2 else ""
        lib = r[3].strip() if len(r) > 3 else ""
        statut = r[4].strip().lower() if len(r) > 4 else ""
        ts_raw = r[5].strip() if len(r) > 5 else ""
        charge = _parse_float(r[6]) if len(r) > 6 else None
        if direction == "import" and statut == "done":
            if cid:
                imported_ids.add(cid)
            imported_by_date.setdefault(d_iso, []).append(cid or lib)
        elif direction == "import_strength" and statut == "done":
            if cid:
                imported_ids.add(cid)
                imported_strength_ids.add(cid)
            imported_strength_by_date.setdefault(d_iso, []).append(cid or lib)
        elif direction == "push" and statut in ("done", "skipped"):
            last_pushed_by_date[d_iso] = (lib, statut)
        elif direction == "push_lock":
            dt_lock = _parse_paris_ts(ts_raw)
            if dt_lock and 0 <= (now_paris - dt_lock).total_seconds() <= PUSH_LOCK_TTL_SECONDS:
                active_push_locks[d_iso] = _norm_seance(lib)
        if direction in ("import", "import_strength", "load") and statut == "done" and charge is not None and charge > 0:
            load_count += 1
            if cid:
                load_ids.add(cid)

    today = aujourdhui()
    by_date = {r[0].strip(): r for r in rows[1:] if r and r[0].strip()}

    # Index Musculation par date ISO (dernière entrée active pour cette date)
    muscu_by_date: dict[str, dict] = {}
    for i, mr in enumerate(muscu_rows[1:], start=2):
        if mr and mr[0].strip():
            muscu_by_date[mr[0].strip()] = _muscu_row_to_dict(mr, i)

    # 1) Jours récents (J-2..J) sans km saisis → course à vérifier dans COROS (DATE EXACTE uniquement)
    days_to_import = []
    for delta in range(days_back, -1, -1):
        d = today - timedelta(days=delta)
        d_iso = d.isoformat()
        r = by_date.get(d_iso)
        if not r:
            continue
        seance = r[sb.COL_SEANCE].strip() if len(r) > sb.COL_SEANCE else ""
        typ = r[tc].strip() if len(r) > tc else ""
        km = r[kmc].strip() if len(r) > kmc else ""
        ress = r[sb.COL_RESSENTIS].strip() if len(r) > sb.COL_RESSENTIS else ""
        if "non réalisée" in seance.lower():
            continue
        if km:
            continue
        days_to_import.append({
            "date": d_iso,
            "jour": sb.JOURS_FR[d.strftime("%A")],
            "seance": seance,
            "type": typ,
            "has_ressentis": bool(ress),
            "already_imported": imported_by_date.get(d_iso, []),
            "has_planned_muscu": d_iso in muscu_by_date,
        })

    # 1 bis) Jours récents (J-2..J) pour import MUSCULATION (indépendant de km_journee → multi-activité safe)
    strength_days_to_import = []
    for delta in range(days_back, -1, -1):
        d = today - timedelta(days=delta)
        d_iso = d.isoformat()
        r = by_date.get(d_iso)
        seance = r[sb.COL_SEANCE].strip() if r and len(r) > sb.COL_SEANCE else ""
        typ = r[tc].strip() if r and len(r) > tc else ""
        m_entry = muscu_by_date.get(d_iso)
        strength_days_to_import.append({
            "date": d_iso,
            "jour": sb.JOURS_FR[d.strftime("%A")],
            "has_running_same_day": _is_running_workout(seance, typ),
            "muscu_prevue": bool(m_entry) or ("muscu" in typ.lower() or "renfo" in typ.lower()),
            "planned_nom": m_entry["nom"] if m_entry else "",
            "planned_programme": m_entry["programme"] if m_entry else "",
            "muscu_statut": m_entry["statut_seance"] if m_entry else "",
            "already_imported_strength": imported_strength_by_date.get(d_iso, []),
        })

    # 2) Séances de course à venir (J..J+7) pas encore poussées sur COROS (ou modifiées)
    workouts_to_push = []
    for delta in range(0, days_ahead + 1):
        d = today + timedelta(days=delta)
        d_iso = d.isoformat()
        r = by_date.get(d_iso)
        if not r:
            continue
        seance = r[sb.COL_SEANCE].strip() if len(r) > sb.COL_SEANCE else ""
        typ = r[tc].strip() if len(r) > tc else ""
        note = r[nc].strip() if len(r) > nc else ""
        if not _is_running_workout(seance, typ):
            continue
        prev = last_pushed_by_date.get(d_iso)
        if prev and _norm_seance(prev[0]) == _norm_seance(seance):
            continue
        if active_push_locks.get(d_iso) == _norm_seance(seance):
            continue
        workouts_to_push.append({
            "date": d_iso,
            "jour": sb.JOURS_FR[d.strftime("%A")],
            "seance": seance,
            "type": typ,
            "note_coach": note,
            "reason": "modifie" if prev else "nouveau",
        })

    # Verrou distribué (15 min) dans Suivi COROS : empêche 2 routines concurrentes de pousser en double
    if workouts_to_push and not readonly:
        try:
            ts_lock = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M:%S")
            lock_rows = [
                [w["date"], "push_lock", "", _norm_seance(w["seance"])[:300], "locking", ts_lock, ""]
                for w in workouts_to_push
            ]
            svc.spreadsheets().values().append(
                spreadsheetId=sb.SPREADSHEET_ID,
                range=f"'{COROS_SHEET}'!A:G",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": lock_rows},
            ).execute()
        except Exception as _lk_err:
            print(f"⚠️ Verrou push_lock ignoré : {_lk_err}", file=sys.stderr)

    # 2 bis) Séances de musculation prévues par Loys (J..J+14) en attente de planification COROS
    strength_to_push = []
    max_strength_date = today + timedelta(days=strength_days_ahead)
    for d_iso, m in sorted(muscu_by_date.items()):
        try:
            md = date.fromisoformat(d_iso)
        except ValueError:
            continue
        if md < today or md > max_strength_date:
            continue
        if m["statut_coros"].lower() != "pending":
            continue
        if m["statut_seance"].lower() not in ("", "planned"):
            continue
        r = by_date.get(d_iso)
        seance = r[sb.COL_SEANCE].strip() if r and len(r) > sb.COL_SEANCE else ""
        typ = r[tc].strip() if r and len(r) > tc else ""
        is_custom = bool(m["programme"].strip() and not m["coros_workout_id"].strip())
        strength_to_push.append({
            "row_num": m["row_num"],
            "date": d_iso,
            "jour": sb.JOURS_FR[md.strftime("%A")],
            "nom": m["nom"],
            "programme": m["programme"],
            "coros_workout_id": m["coros_workout_id"],
            "is_custom_programme": is_custom,
            "has_running_same_day": _is_running_workout(seance, typ),
            "running_seance": seance if _is_running_workout(seance, typ) else "",
        })

    # 3) Bibliothèque musculation COROS en cache (pour sélection en 1 clic sur Discord)
    strength_library = []
    latest_lib_ts = None
    for lr in lib_rows[1:]:
        if not lr or not lr[0].strip():
            continue
        ts_s = lr[3].strip() if len(lr) > 3 else ""
        strength_library.append({
            "workout_id": lr[0].strip(),
            "nom": lr[1].strip() if len(lr) > 1 else "",
            "sport": lr[2].strip() if len(lr) > 2 else "Strength",
            "timestamp": ts_s,
        })
        if ts_s and (latest_lib_ts is None or ts_s > latest_lib_ts):
            latest_lib_ts = ts_s

    needs_lib_sync = bool(strength_to_push) or (not strength_library)
    if not needs_lib_sync and latest_lib_ts:
        try:
            last_dt = datetime.datetime.strptime(latest_lib_ts, "%Y-%m-%d %H:%M").replace(tzinfo=PARIS)
            if (datetime.datetime.now(PARIS) - last_dt).total_seconds() > 24 * 3600:
                needs_lib_sync = True
        except ValueError:
            needs_lib_sync = True

    last_fitness = _fitness_row_to_dict(fit_log[-1]) if len(fit_log) > 1 else None
    backfill_start = (today - timedelta(weeks=13)).isoformat()

    return {
        "today": today.isoformat(),
        "days_to_import": days_to_import,
        "imported_coros_ids": sorted(imported_ids),
        "strength_days_to_import": strength_days_to_import,
        "imported_strength_ids": sorted(imported_strength_ids),
        "workouts_to_push": workouts_to_push,
        "coros_push_rules": [
            "SYNCHRO SILENCIEUSE SUR DISCORD (OBLIGATOIRE) : NE POSTE AUCUNE notification Discord quand tu pousses, ajoutes ou modifies une séance de Nico vers le calendrier COROS (ni récap, ni alerte de doublon — le bot local nettoie automatiquement les doublons COROS).",
            "ANTI-DOUBLON OBLIGATOIRE : AVANT de créer la moindre séance course (`createScheduledWorkout`), appelle TOUJOURS `queryTrainingSchedule(startDate=J, endDate=J+7)` pour vérifier les séances déjà présentes sur le calendrier COROS. Si une séance de course existe déjà à la date D : si c'est déjà la même séance, NE LA RECRÉE PAS (appelle uniquement `--mark-pushed`) ; si Nico l'a modifiée, utilise `updateScheduledWorkout` sur son `idInPlan` existant au lieu d'en créer une 2e !",
            "INTERDICTION ABSOLUE d'enchaîner des répétitions sans repos dans un intervalGroup (repeats > 1) : si le coach ne précise pas de repos (ex: 5x100m accélérations, lignes droites, côtes), TOUJOURS ajouter une étape de récupération manuelle ouverte appui bouton Lap (sectionType=3, targetType=4, sans targetValue ni cible d'allure) dans sets.",
            "Idem entre deux blocs si aucune récup n'est indiquée : insérer une récup manuelle (sectionType=3, targetType=4).",
            "Gammes et retour au calme sans chiffre -> étape ouverte appui bouton Lap (targetType=4).",
        ],
        "coros_import_rules": [
            "OBLIGATOIRE pour chaque sortie course importée : appeler `queryActivityLapData` (en plus de `getActivityDetail`) pour récupérer TOUS les laps avec leur allure ET leur FC moyenne (`avgHr`). Priorité au groupe de laps structurés/manuels (`type: 2`) s'il existe et comporte plusieurs étapes, sinon auto-laps au km (`type: 10`).",
            "FORMAT OBLIGATOIRE pour `summary` (reprendre exactement le style de suivi de Loys pour le coach Nico — PAS de ligne vide à l'intérieur du bloc COROS) : commencer par `⌚ COROS — <nom séance> (<km> km · <durée> · <allure moy> · FC moy <fc>)`, puis noter CHAQUE phase et CHAQUE intervalle avec son allure (format français `4'38/km`) ET sa FC (`- FC <bpm>`) :",
            "  • Séance structurée (échauffement + gammes + intervalles/blocs + récup) : `Échauffement 3 km : 5'22/km - FC 154`, `Gammes (8'32) - FC 134`, puis chaque intervalle sur sa ligne (`8min : 4'38/km - FC 169 (R 1' trot : FC 159)` pour des durées variées ; ou `1. 4'47/km - FC 166`, `2. ...` pour des reps identiques ; ou `1. 1'36 (4'00/km - FC 170)` pour des distances courtes, regroupées par `Bloc 1` / `Bloc 2` si plusieurs blocs), puis `Récup 2 km : 5'59/km - FC 157`. NE JAMAIS omettre la FC d'une phase ou d'un intervalle dès qu'elle existe dans les laps.",
            "  • Footing simple (auto-laps au km) : `⌚ COROS — Footing <durée> : <km> km (<allure>/km - FC moy <fc>)` puis chaque km (`km 1 : 5'12/km - FC 148`, `km 2 : 5'05/km - FC 160`, ...).",
            "OBLIGATOIRE pour `discord_preview` : reprendre le MÊME détail complet phase par phase / intervalle par intervalle avec allures et FC (sans le préfixe `⌚ COROS — ` ni la charge). INTERDICTION de résumer `discord_preview` en une seule ligne.",
        ],
        "strength_to_push": strength_to_push,
        "coros_strength_rules": [
            "INTERDICTION ABSOLUE de planifier un modèle de la bibliothèque COROS (scheduleWorkout) si `is_custom_programme` est true (Loys a saisi ses propres exercices à la main) : ne JAMAIS substituer un template approximatif ! Marquer `status: 'manual_only'`.",
            "Planifier un modèle de la bibliothèque UNIQUEMENT si `coros_workout_id` est explicitement renseigné OU si `programme` est vide et que `nom` correspond EXACTEMENT à un modèle de `Biblio COROS`.",
        ],
        "strength_library": strength_library,
        "needs_strength_library_sync": needs_lib_sync,
        "needs_load_backfill": load_count < 10,
        "load_backfill_since": backfill_start,
        "load_coros_ids": sorted(load_ids),
        "load_entries_count": load_count,
        "last_fitness": last_fitness,
    }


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


def _normalize_coros_summary(summary: str) -> str:
    """Supprime les lignes vides internes d'un bloc COROS pour qu'il reste un seul
    paragraphe dans la col F (évite que les splits soient confondus avec les ressentis)."""
    lines = [l.rstrip() for l in (summary or "").strip().splitlines() if l.strip()]
    return "\n".join(lines)


def _strip_coros_wrapper(text: str) -> str:
    """Retire le préfixe `⌚ COROS — ` / `💪 COROS Muscu — ` et le suffixe redondant `· Charge : ...` pour Discord."""
    lines = [l.rstrip() for l in (text or "").strip().splitlines()]
    if lines:
        lines[0] = re.sub(
            r"^(?:💪\s*)?(?:⌚\s*)?(?:coros(?:\s+muscu)?\s*[—–\-:]\s*)",
            "",
            lines[0],
            flags=re.IGNORECASE,
        ).strip()
    if lines:
        lines[-1] = re.sub(r"\s*[·•\-]\s*charge\s*:?\s*\d+(?:[.,]\d+)?\s*$", "", lines[-1], flags=re.IGNORECASE).strip()
    return "\n".join(l for l in lines if l.strip())


def _select_discord_preview(summary: str, preview: str, max_chars: int = 1350) -> str:
    """Garantit que l'aperçu Discord conserve bien le détail complet (phases, intervalles,
    allures et FC) de `summary` si `discord_preview` a été compressé en 1 ligne."""
    clean_sum = _strip_coros_wrapper(summary)
    clean_prev = _strip_coros_wrapper(preview)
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


def build_coros_discord_payload(date_iso: str, preview: str, km_str: str,
                                training_load=None, existing_ressentis: str = "") -> dict:
    """Message Discord post-synchro COROS.
    Si Loys a déjà saisi ses ressentis avant la synchro, confirme la fusion sans
    redemander ses ressentis ni afficher le bouton « 📝 Ajouter mes ressentis ».
    Sinon, affiche le bouton `btn_coros_ressentis` géré par CorosRessentisView."""
    d = date.fromisoformat(date_iso)
    jour_fr = sb.JOURS_FR[d.strftime("%A")]
    date_fr = d.strftime("%d/%m/%Y")
    tl_str = _fmt_num(training_load)
    charge_part = f" · ⚡ **Charge : {tl_str}**" if tl_str else ""
    corps = (
        "\n".join(f"> {l}" if l.strip() else ">" for l in preview.strip().splitlines())
        if preview.strip()
        else f"> **{km_str} km**"
    )
    header = (
        f"⌚ <@{sb.USER_ID}> Séance COROS synchronisée automatiquement !\n\n"
        f"**📅 {jour_fr} {date_fr}** — **{km_str} km**{charge_part}\n"
        f"{corps}\n\n"
    )
    if (existing_ressentis or "").strip():
        quote = _format_ressentis_quote(existing_ressentis)
        return {
            "content": (
                f"{header}"
                f"✅ **Séance complète dans le tableur** (fusionnée avec tes ressentis déjà enregistrés) :\n"
                f"{quote}"
            ),
        }
    return {
        "content": f"{header}C'est déjà noté dans le tableur. Ajoute tes ressentis en 1 clic 👇",
        "components": [
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 1,
                        "label": "📝 Ajouter mes ressentis",
                        "custom_id": "btn_coros_ressentis",
                    }
                ],
            }
        ],
    }


def cmd_apply_import(plan: dict) -> dict:
    date_iso = str(plan["date"]).strip()
    coros_id = str(plan.get("coros_id") or "").strip()
    km_raw = plan.get("km")
    tl_raw = plan.get("training_load") if "training_load" in plan else plan.get("charge")
    summary = _normalize_coros_summary(str(plan.get("summary") or ""))
    raw_preview = str(plan.get("discord_preview") or "").strip()
    preview = _select_discord_preview(summary, raw_preview)
    skip_discord = bool(plan.get("skip_discord", False))

    svc = sb.get_sheets_service()
    log = get_coros_log(svc)
    if coros_id:
        for r in log[1:]:
            if (len(r) >= 5 and r[1].strip().lower() in ("import", "import_strength")
                    and r[2].strip() == coros_id and r[4].strip().lower() == "done"):
                return {"status": "duplicate", "coros_id": coros_id, "date": date_iso}

    rows = sb.get_all_rows()
    idx = sb.find_row_for_date(rows, date_iso)
    if idx is None:
        return {"status": "error", "error": f"date {date_iso} introuvable dans Données Loys"}

    kmc = sb.km_jour_col(rows)
    row = rows[idx]
    existing_km_txt = row[kmc].strip() if len(row) > kmc else ""
    existing_ress = row[sb.COL_RESSENTIS].strip() if len(row) > sb.COL_RESSENTIS else ""
    existing_user_ress = _extract_user_running_ressentis(existing_ress, before_import=True)

    km_written = ""
    if km_raw is not None and str(km_raw).strip() != "":
        km_val = float(str(km_raw).replace(",", "."))
        if existing_km_txt:
            try:
                km_val = round(float(existing_km_txt.replace(",", ".")) + km_val, 2)
            except ValueError:
                pass
        km_written = f"{km_val:.2f}".rstrip("0").rstrip(".")
        with contextlib.redirect_stdout(sys.stderr):
            sb.update_cell(svc, idx, kmc, km_written, parse=True)

    tl_str = _fmt_num(tl_raw)
    if summary:
        if not _is_coros_running_block(summary):
            summary = f"⌚ COROS — {summary}"
        if tl_str and "charge" not in summary.lower():
            summary = f"{summary} · Charge : {tl_str}"
        new_ress = f"{existing_ress}\n\n{summary}" if existing_ress else summary
        with contextlib.redirect_stdout(sys.stderr):
            sb.update_cell(svc, idx, sb.COL_RESSENTIS, new_ress, parse=False)

    append_coros_log(svc, date_iso, "import", coros_id, summary[:180], "done", charge=tl_str or None)

    discord_id = None
    if not skip_discord:
        payload = build_coros_discord_payload(
            date_iso, preview, km_written or "0",
            training_load=tl_str,
            existing_ressentis=existing_user_ress,
        )
        sent = sb.send_payload(payload)
        discord_id = sent.get("id")

    return {
        "status": "imported",
        "date": date_iso,
        "coros_id": coros_id,
        "km": km_written,
        "training_load": tl_str,
        "has_existing_ressentis": bool(existing_user_ress),
        "discord_message_id": discord_id,
    }


def cmd_mark_pushed(plan: dict) -> dict:
    date_iso = str(plan["date"]).strip()
    seance = _norm_seance(str(plan.get("seance") or ""))
    coros_id = str(plan.get("coros_id") or "").strip()
    statut = str(plan.get("status") or "done").strip()
    svc = sb.get_sheets_service()
    # Anti-doublon sur Suivi COROS si déjà marqué identique
    log = get_coros_log(svc)
    for r in reversed(log[1:]):
        if len(r) >= 5 and r[0].strip() == date_iso and r[1].strip().lower() == "push":
            if _norm_seance(r[3]) == seance and r[4].strip().lower() == statut.lower():
                return {"status": "already_marked", "date": date_iso, "coros_id": r[2].strip() or coros_id}
            break
    append_coros_log(svc, date_iso, "push", coros_id, seance, statut)
    return {"status": "marked", "date": date_iso, "coros_id": coros_id}


def build_coros_strength_discord_payload(date_iso: str, nom: str, preview: str,
                                         training_load=None, existing_ressentis: str = "") -> dict:
    """Message Discord post-synchro COROS MUSCULATION.
    Si Loys a déjà saisi ses ressentis muscu avant la synchro, confirme la fusion sans
    redemander ses ressentis ni afficher le bouton `btn_coros_muscu_ressentis`."""
    d = date.fromisoformat(date_iso)
    jour_fr = sb.JOURS_FR[d.strftime("%A")]
    date_fr = d.strftime("%d/%m/%Y")
    tl_str = _fmt_num(training_load)
    charge_part = f" · ⚡ **Charge : {tl_str}**" if tl_str else ""
    titre = f" — **{nom}**" if nom else ""
    corps = "\n".join(f"> {l}" for l in preview.strip().splitlines()) if preview.strip() else "> **Séance musculation terminée**"
    header = (
        f"💪⌚ <@{sb.USER_ID}> Séance musculation COROS synchronisée automatiquement !\n\n"
        f"**📅 {jour_fr} {date_fr}**{titre}{charge_part}\n"
        f"{corps}\n\n"
    )
    if (existing_ressentis or "").strip():
        quote = _format_ressentis_quote(existing_ressentis)
        return {
            "content": (
                f"{header}"
                f"✅ **Séance muscu complète dans le tableur** (km course intacts, fusionnée avec tes ressentis déjà enregistrés) :\n"
                f"{quote}"
            ),
        }
    return {
        "content": f"{header}Notée séparément de ta course (km intacts). Ajoute tes ressentis muscu en 1 clic 👇",
        "components": [
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 1,
                        "label": "📝 Ajouter mes ressentis muscu",
                        "custom_id": "btn_coros_muscu_ressentis",
                    }
                ],
            }
        ],
    }


def cmd_sync_library(plan: dict) -> dict:
    """Met à jour l'onglet « Biblio COROS » avec les séances musculation existantes
    dans la bibliothèque COROS (renvoyées par queryWorkoutLibrary sportType=4)."""
    items = plan.get("items") if isinstance(plan, dict) else plan
    if not isinstance(items, list):
        return {"status": "error", "error": "items doit être une liste"}

    svc = sb.get_sheets_service()
    ensure_library_sheet(svc)
    ts = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")

    values = [LIB_HEADERS]
    seen: set[str] = set()
    for it in items:
        wid = str(it.get("workout_id") or it.get("id") or "").strip()
        nom = str(it.get("name") or it.get("nom") or "").strip()
        sport = str(it.get("sport") or "Strength").strip()
        if not wid or not nom or wid in seen:
            continue
        seen.add(wid)
        values.append([wid, nom[:120], sport[:40], ts])

    svc.spreadsheets().values().clear(
        spreadsheetId=sb.SPREADSHEET_ID,
        range=f"'{LIB_SHEET}'!A:D",
    ).execute()
    svc.spreadsheets().values().update(
        spreadsheetId=sb.SPREADSHEET_ID,
        range=f"'{LIB_SHEET}'!A1:D{len(values)}",
        valueInputOption="RAW",
        body={"values": values},
    ).execute()
    return {"status": "ok", "count": len(values) - 1}


def _find_muscu_row_num(muscu_rows: list[list[str]], date_iso: str) -> int | None:
    """Retourne le numéro de ligne (1-based) de la dernière entrée Musculation pour date_iso."""
    found = None
    for i, r in enumerate(muscu_rows[1:], start=2):
        if r and r[0].strip() == date_iso:
            found = i
    return found


def cmd_mark_strength_pushed(plan: dict) -> dict:
    """Met à jour l'onglet « Musculation » et loggue `push_strength` dans « Suivi COROS »
    (jamais `push`, afin de ne jamais interférer avec la course du même jour)."""
    date_iso = str(plan["date"]).strip()
    nom = str(plan.get("nom") or plan.get("name") or "Musculation").strip()
    coros_id = str(plan.get("coros_workout_id") or plan.get("coros_id") or "").strip()
    statut = str(plan.get("status") or "done").strip().lower()
    note_msg = str(plan.get("discord_note") or "").strip()
    skip_discord = bool(plan.get("skip_discord", statut == "done"))
    row_num = plan.get("row_num")

    svc = sb.get_sheets_service()
    muscu_rows = get_muscu_rows(svc)
    ts = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")

    if not row_num:
        row_num = _find_muscu_row_num(muscu_rows, date_iso)

    if row_num and 2 <= int(row_num) <= len(muscu_rows):
        idx = int(row_num) - 1
        cur = list(muscu_rows[idx])
        while len(cur) < len(MUSCU_HEADERS):
            cur.append("")
        if coros_id:
            cur[3] = coros_id
        cur[4] = statut
        cur[8] = ts
        svc.spreadsheets().values().update(
            spreadsheetId=sb.SPREADSHEET_ID,
            range=f"'{MUSCU_SHEET}'!A{row_num}:I{row_num}",
            valueInputOption="RAW",
            body={"values": [cur[:len(MUSCU_HEADERS)]]},
        ).execute()

    append_coros_log(svc, date_iso, "push_strength", coros_id, nom, statut)

    discord_id = None
    if not skip_discord:
        d = date.fromisoformat(date_iso)
        date_fr = f"{sb.JOURS_FR[d.strftime('%A')]} {d.strftime('%d/%m/%Y')}"
        if statut == "done":
            lib_name = ""
            if coros_id:
                for lr in get_library_rows(svc)[1:]:
                    if len(lr) >= 2 and lr[0].strip() == coros_id:
                        lib_name = lr[1].strip()
                        break
            titre_affiche = (
                f"{lib_name} _(modèle bibliothèque COROS)_"
                if lib_name and lib_name.lower() != nom.lower()
                else nom
            )
            txt = (
                f"💪⌚ <@{sb.USER_ID}> Séance musculation **{titre_affiche}** planifiée sur ton calendrier COROS "
                f"pour le **{date_fr}** !\n"
                f"_Ouvre l'app COROS sur ton téléphone pour synchroniser ta montre._"
            )
            if note_msg:
                txt += f"\n{note_msg}"
            discord_id = sb.send_message(txt).get("id")
        elif statut == "manual_only":
            txt = (
                f"💪 <@{sb.USER_ID}> Ta séance musculation personnalisée **{nom}** ({date_fr}) est enregistrée dans ton planning.\n"
                f"ℹ️ _Je n'ai PAS mis de modèle pré-enregistré à la place pour ne pas fausser tes exercices. "
                f"Pour que tes séances libres soient créées automatiquement sur ta montre COROS, ajoute `COROS_EMAIL` et `COROS_PASSWORD` sur Railway._"
            )
            if note_msg:
                txt += f"\n{note_msg}"
            discord_id = sb.send_message(txt).get("id")

    return {"status": "marked", "date": date_iso, "statut_coros": statut, "coros_id": coros_id, "discord_message_id": discord_id}


def cmd_apply_strength_import(plan: dict) -> dict:
    """Importe une séance de musculation terminée depuis COROS :
    - anti-doublon par coros_id ;
    - écrit dans l'onglet « Musculation » (Statut_Seance=done, Ressentis, Charge) ;
    - ajoute en append une ligne propre « 💪 COROS Muscu — ... » en col F de « Données Loys »
      SANS JAMAIS toucher Km_journee (col H) ni écraser les splits course ;
    - enregistre la charge dans « Suivi COROS » (direction=import_strength) ;
    - notifie Discord avec le bouton « 📝 Ajouter mes ressentis muscu »."""
    date_iso = str(plan["date"]).strip()
    coros_id = str(plan.get("coros_id") or "").strip()
    nom = str(plan.get("nom") or plan.get("name") or "Musculation").strip()
    tl_raw = plan.get("training_load") if "training_load" in plan else plan.get("charge")
    summary = _normalize_coros_summary(str(plan.get("summary") or ""))
    raw_preview = str(plan.get("discord_preview") or "").strip()
    preview = _select_discord_preview(summary, raw_preview)
    skip_discord = bool(plan.get("skip_discord", False))

    svc = sb.get_sheets_service()
    log = get_coros_log(svc)
    if coros_id:
        for r in log[1:]:
            if (len(r) >= 5 and r[1].strip().lower() in ("import", "import_strength")
                    and r[2].strip() == coros_id and r[4].strip().lower() == "done"):
                return {"status": "duplicate", "coros_id": coros_id, "date": date_iso}

    tl_str = _fmt_num(tl_raw)
    if summary and not _is_coros_strength_block(summary):
        body_s = summary.lstrip("💪 ").strip()
        summary = f"💪 COROS Muscu — {body_s}" if body_s else "💪 COROS Muscu"
    if summary and tl_str and "charge" not in summary.lower():
        summary = f"{summary} · Charge : {tl_str}"

    ts = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")

    # 1) Mise à jour / ajout dans l'onglet « Musculation »
    muscu_rows = get_muscu_rows(svc)
    row_num = _find_muscu_row_num(muscu_rows, date_iso)
    existing_m_ress = ""
    if row_num:
        cur = list(muscu_rows[row_num - 1])
        while len(cur) < len(MUSCU_HEADERS):
            cur.append("")
        if not cur[1].strip():
            cur[1] = nom
        cur[5] = "done"
        existing_m_ress = cur[6].strip()
        if summary:
            cur[6] = f"{existing_m_ress}\n\n{summary}" if existing_m_ress else summary
        if tl_str:
            cur[7] = tl_str
        cur[8] = ts
        svc.spreadsheets().values().update(
            spreadsheetId=sb.SPREADSHEET_ID,
            range=f"'{MUSCU_SHEET}'!A{row_num}:I{row_num}",
            valueInputOption="RAW",
            body={"values": [cur[:len(MUSCU_HEADERS)]]},
        ).execute()
    else:
        new_m = [date_iso, nom, "", "", "done", "done", summary, tl_str, ts]
        svc.spreadsheets().values().append(
            spreadsheetId=sb.SPREADSHEET_ID,
            range=f"'{MUSCU_SHEET}'!A:I",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": [new_m]},
        ).execute()

    existing_user_m_ress = _extract_user_strength_ressentis(existing_m_ress, before_import=True)

    # 2) Append propre dans « Données Loys » col F (pour visibilité coach Nico), SANS toucher col H (km)
    rows = sb.get_all_rows()
    idx = sb.find_row_for_date(rows, date_iso)
    if idx is not None and summary:
        row = rows[idx]
        existing_ress = row[sb.COL_RESSENTIS].strip() if len(row) > sb.COL_RESSENTIS else ""
        new_ress = f"{existing_ress}\n\n{summary}" if existing_ress else summary
        with contextlib.redirect_stdout(sys.stderr):
            sb.update_cell(svc, idx, sb.COL_RESSENTIS, new_ress, parse=False)

    # 3) Trace + charge dans « Suivi COROS » (alimente le graphique bleu hebdo)
    append_coros_log(svc, date_iso, "import_strength", coros_id, (summary or nom)[:180], "done", charge=tl_str or None)

    discord_id = None
    if not skip_discord:
        payload = build_coros_strength_discord_payload(
            date_iso, nom, preview,
            training_load=tl_str,
            existing_ressentis=existing_user_m_ress,
        )
        sent = sb.send_payload(payload)
        discord_id = sent.get("id")

    return {
        "status": "imported_strength",
        "date": date_iso,
        "coros_id": coros_id,
        "nom": nom,
        "training_load": tl_str,
        "has_existing_ressentis": bool(existing_user_m_ress),
        "discord_message_id": discord_id,
    }


def cmd_record_load(plan: dict) -> dict:
    """Enregistre en lot des charges d'entraînement (backfill historique ou sorties
    déjà saisies manuellement dans Données Loys) dans Suivi COROS sans doublon."""
    items = plan.get("items") if isinstance(plan, dict) else plan
    if not isinstance(items, list):
        return {"status": "error", "error": "items doit être une liste"}

    svc = sb.get_sheets_service()
    log = get_coros_log(svc)

    # Index existant par coros_id (ligne 0-based dans `log`)
    row_by_cid: dict[str, tuple[int, list[str]]] = {}
    for i, r in enumerate(log):
        if i == 0 or len(r) < 3:
            continue
        direction = r[1].strip().lower()
        cid = r[2].strip()
        if direction in ("import", "import_strength", "load") and cid:
            row_by_cid[cid] = (i, r)

    ts = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")
    to_append = []
    updated = 0
    skipped = 0

    for item in items:
        d_iso = str(item.get("date") or "").strip()
        cid = str(item.get("coros_id") or "").strip()
        tl_raw = item.get("training_load") if "training_load" in item else item.get("charge")
        tl_str = _fmt_num(tl_raw)
        label = str(item.get("label") or item.get("summary") or "Séance COROS").strip()
        if not d_iso or not tl_str or (_parse_float(tl_str) or 0) <= 0:
            skipped += 1
            continue
        if cid and cid in row_by_cid:
            row_i, existing = row_by_cid[cid]
            cur_charge = _parse_float(existing[6]) if len(existing) > 6 else None
            if cur_charge is not None and cur_charge > 0:
                skipped += 1
                continue
            # Complète la charge manquante sur la ligne import existante
            svc.spreadsheets().values().update(
                spreadsheetId=sb.SPREADSHEET_ID,
                range=f"'{COROS_SHEET}'!G{row_i + 1}",
                valueInputOption="USER_ENTERED",
                body={"values": [[tl_str]]},
            ).execute()
            updated += 1
            continue
        to_append.append([d_iso, "load", cid, label[:180], "done", ts, tl_str])
        if cid:
            row_by_cid[cid] = (-1, [d_iso, "load", cid, label, "done", ts, tl_str])

    if to_append:
        svc.spreadsheets().values().append(
            spreadsheetId=sb.SPREADSHEET_ID,
            range=f"'{COROS_SHEET}'!A:G",
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": to_append},
        ).execute()

    return {"status": "ok", "added": len(to_append), "updated": updated, "skipped": skipped}


def _describe_delta(label: str, emoji: str, old_s: str, new_s: str,
                    lower_is_better: bool = False) -> str | None:
    """Renvoie une ligne formatée si la métrique a réellement évolué, sinon None."""
    if not new_s or not old_s or old_s == new_s:
        return None
    if lower_is_better:
        o_sec, n_sec = _parse_duration_sec(old_s), _parse_duration_sec(new_s)
        if o_sec is not None and n_sec is not None:
            if o_sec == n_sec:
                return None
            diff = n_sec - o_sec
            signe = "-" if diff < 0 else "+"
            fleche = "📈" if diff < 0 else "📉"
            return f"{fleche} {emoji} **{label}** : {old_s} → **{new_s}** ({signe}{abs(diff)}s)"
        return f"🔄 {emoji} **{label}** : {old_s} → **{new_s}**"
    o_f, n_f = _parse_float(old_s), _parse_float(new_s)
    if o_f is not None and n_f is not None:
        if abs(o_f - n_f) < 1e-6:
            return None
        diff = n_f - o_f
        fleche = "📈" if diff > 0 else "📉"
        d_txt = _fmt_num(abs(diff))
        signe = "+" if diff > 0 else "-"
        return f"{fleche} {emoji} **{label}** : {old_s} → **{new_s}** ({signe}{d_txt})"
    return f"🔄 {emoji} **{label}** : {old_s} → **{new_s}**"


def cmd_update_fitness(plan: dict) -> dict:
    """Enregistre un point EvoLab dans « Fitness COROS » et notifie Discord
    dès que le Niveau de course, la VO2max, l'allure seuil ou la prédiction 10 km évolue."""
    today_iso = str(plan.get("date") or aujourdhui().isoformat()).strip()
    rf = _fmt_num(plan.get("running_fitness")) or str(plan.get("running_fitness") or "").strip()
    vo2 = _fmt_num(plan.get("vo2max")) or str(plan.get("vo2max") or "").strip()
    t_pace = str(plan.get("threshold_pace") or "").strip()
    t_hr = _fmt_num(plan.get("threshold_hr")) or str(plan.get("threshold_hr") or "").strip()
    pred_10k = str(plan.get("pred_10k") or "").strip()
    base_fit = _fmt_num(plan.get("base_fitness")) or str(plan.get("base_fitness") or "").strip()
    load_imp = _fmt_num(plan.get("load_impact")) or str(plan.get("load_impact") or "").strip()
    recov = str(plan.get("recovery_status") or "").strip()
    skip_discord = bool(plan.get("skip_discord", False))

    if not any((rf, vo2, t_pace, pred_10k, base_fit)):
        return {"status": "empty", "notified": False}

    svc = sb.get_sheets_service()
    fit_log = get_fitness_log(svc)
    prev = _fitness_row_to_dict(fit_log[-1]) if len(fit_log) > 1 else None
    ts = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")

    # Conserve la dernière valeur connue si un champ est absent de ce relevé
    if prev:
        rf = rf or prev["running_fitness"]
        vo2 = vo2 or prev["vo2max"]
        t_pace = t_pace or prev["threshold_pace"]
        t_hr = t_hr or prev["threshold_hr"]
        pred_10k = pred_10k or prev["pred_10k"]
        base_fit = base_fit or prev["base_fitness"]
        load_imp = load_imp or prev["load_impact"]
        recov = recov or prev["recovery_status"]

    changes = []
    if prev:
        for line in (
            _describe_delta("Niveau de course", "🏅", prev["running_fitness"], rf, lower_is_better=False),
            _describe_delta("VO2max", "🫁", prev["vo2max"], vo2, lower_is_better=False),
            _describe_delta("Allure seuil", "⚡", prev["threshold_pace"], t_pace, lower_is_better=True),
            _describe_delta("Prédiction 10 km", "🎯", prev["pred_10k"], pred_10k, lower_is_better=True),
        ):
            if line:
                changes.append(line)

    new_row = [today_iso, rf, vo2, t_pace, t_hr, pred_10k, base_fit, load_imp, recov, ts]
    is_baseline = prev is None
    should_write = is_baseline or bool(changes) or (prev["date"] != today_iso)

    if should_write:
        if prev and prev["date"] == today_iso and not is_baseline:
            # Met à jour la ligne du jour plutôt que d'empiler plusieurs lignes le même jour
            row_num = len(fit_log)
            svc.spreadsheets().values().update(
                spreadsheetId=sb.SPREADSHEET_ID,
                range=f"'{FITNESS_SHEET}'!A{row_num}:J{row_num}",
                valueInputOption="RAW",
                body={"values": [new_row]},
            ).execute()
        else:
            svc.spreadsheets().values().append(
                spreadsheetId=sb.SPREADSHEET_ID,
                range=f"'{FITNESS_SHEET}'!A:J",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": [new_row]},
            ).execute()

    notified = False
    if not skip_discord and (is_baseline or changes):
        resume_parts = []
        if rf: resume_parts.append(f"🏅 Niveau : **{rf}**")
        if vo2: resume_parts.append(f"🫁 VO2max : **{vo2}**")
        if t_pace: resume_parts.append(f"⚡ Seuil : **{t_pace}**" + (f" ({t_hr} bpm)" if t_hr else ""))
        if pred_10k: resume_parts.append(f"🎯 Prédiction 10 km : **{pred_10k}**")
        forme_parts = []
        if base_fit: forme_parts.append(f"Condition de base : **{base_fit}**")
        if load_imp: forme_parts.append(f"Impact charge : **{load_imp}**")
        if recov: forme_parts.append(f"Récup : **{recov}**")

        if is_baseline:
            msg = (
                f"🏅 <@{sb.USER_ID}> **Suivi niveau COROS activé !** (point de départ)\n\n"
                + "\n".join(resume_parts)
                + ("\n\n" + " · ".join(forme_parts) if forme_parts else "")
                + "\n\n_Tu seras notifié automatiquement à chaque évolution de ton niveau, VO2max, allure seuil ou prédiction 10 km._"
            )
        else:
            msg = (
                f"🚀 <@{sb.USER_ID}> **Ton niveau de course COROS a évolué !**\n\n"
                + "\n".join(changes)
                + ("\n\n" + " · ".join(forme_parts) if forme_parts else "")
            )
        sb.send_message(msg)
        notified = True

    return {
        "status": "baseline" if is_baseline else ("changed" if changes else "unchanged"),
        "changes": changes,
        "notified": notified,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--readonly", action="store_true", help="Avec --status : n'écrit pas de verrou push_lock")
    parser.add_argument("--days-back", type=int, default=2)
    parser.add_argument("--days-ahead", type=int, default=7)
    parser.add_argument("--apply-import", action="store_true")
    parser.add_argument("--apply-strength-import", action="store_true")
    parser.add_argument("--mark-pushed", action="store_true")
    parser.add_argument("--mark-strength-pushed", action="store_true")
    parser.add_argument("--sync-library", action="store_true")
    parser.add_argument("--record-load", action="store_true")
    parser.add_argument("--update-fitness", action="store_true")
    parser.add_argument("--file", type=str, default="", help="Chemin d'un fichier JSON d'entrée (sinon stdin)")
    args = parser.parse_args()

    def _load_plan():
        if args.file:
            with open(args.file, "r", encoding="utf-8") as fh:
                return json.load(fh)
        return json.load(sys.stdin)

    if args.status:
        out = cmd_status(days_back=args.days_back, days_ahead=args.days_ahead, readonly=args.readonly)
    elif args.apply_import:
        out = cmd_apply_import(_load_plan())
    elif args.apply_strength_import:
        out = cmd_apply_strength_import(_load_plan())
    elif args.mark_pushed:
        out = cmd_mark_pushed(_load_plan())
    elif args.mark_strength_pushed:
        out = cmd_mark_strength_pushed(_load_plan())
    elif args.sync_library:
        out = cmd_sync_library(_load_plan())
    elif args.record_load:
        out = cmd_record_load(_load_plan())
    elif args.update_fitness:
        out = cmd_update_fitness(_load_plan())
    else:
        parser.print_help()
        sys.exit(1)

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
