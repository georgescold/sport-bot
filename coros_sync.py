"""coros_sync.py - Pont Google Sheets <-> MCP COROS pour la routine cloud.

Utilisé par la routine Claude Code cloud (connectée au MCP officiel COROS
`https://mcp.coros.com/mcp`) afin de :
  1. détecter les jours récents sans km enregistrés à synchroniser depuis COROS ;
  2. détecter les séances de course à venir de Nico pas encore poussées sur COROS ;
  3. écrire proprement une activité COROS dans « Données Loys » (km + splits/FC)
     avec anti-doublon + charge d'entraînement dans « Suivi COROS » et bouton
     Discord « 📝 Ajouter mes ressentis » ;
  4. enregistrer les séances poussées vers le calendrier COROS ;
  5. enregistrer l'historique des charges d'entraînement (pour le graphique hebdo) ;
  6. suivre l'évolution du niveau de course COROS (Running Fitness, VO2max,
     allure seuil, prédiction 10 km) dans « Fitness COROS » et notifier Discord
     à chaque évolution.

Usage :
  python3 coros_sync.py --status
  python3 coros_sync.py --apply-import   < plan.json
  python3 coros_sync.py --mark-pushed    < plan.json
  python3 coros_sync.py --record-load    < plan.json
  python3 coros_sync.py --update-fitness < plan.json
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

COROS_HEADERS = ["Date", "Direction", "Coros_ID", "Libelle", "Statut", "Timestamp", "Charge"]
FITNESS_HEADERS = [
    "Date", "Niveau_course", "VO2max", "Allure_seuil", "FC_seuil",
    "Pred_10km", "Condition_base", "Impact_charge", "Statut_recup", "Timestamp",
]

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


def _ensure_tab(svc, title: str, headers: list[str]):
    meta = svc.spreadsheets().get(spreadsheetId=sb.SPREADSHEET_ID).execute()
    titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
    end_col = chr(ord("A") + len(headers) - 1)
    if title not in titles:
        svc.spreadsheets().batchUpdate(
            spreadsheetId=sb.SPREADSHEET_ID,
            body={"requests": [{"addSheet": {"properties": {"title": title}}}]},
        ).execute()
        svc.spreadsheets().values().update(
            spreadsheetId=sb.SPREADSHEET_ID,
            range=f"'{title}'!A1:{end_col}1",
            valueInputOption="RAW",
            body={"values": [headers]},
        ).execute()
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


def cmd_status(days_back: int = 2, days_ahead: int = 7) -> dict:
    svc = sb.get_sheets_service()
    rows = sb.get_all_rows()
    log = get_coros_log(svc)
    fit_log = get_fitness_log(svc)

    kmc = sb.km_jour_col(rows)
    tc = _header_col(rows, "type", sb.COL_TYPE)
    nc = _header_col(rows, "nico", sb.COL_NOTES_NICO)

    imported_ids: set[str] = set()
    load_ids: set[str] = set()
    load_count = 0
    imported_by_date: dict[str, list[str]] = {}
    last_pushed_by_date: dict[str, tuple[str, str]] = {}

    for r in log[1:]:
        if len(r) < 2:
            continue
        d_iso = r[0].strip()
        direction = r[1].strip().lower()
        cid = r[2].strip() if len(r) > 2 else ""
        lib = r[3].strip() if len(r) > 3 else ""
        statut = r[4].strip().lower() if len(r) > 4 else ""
        charge = _parse_float(r[6]) if len(r) > 6 else None
        if direction == "import" and statut == "done":
            if cid:
                imported_ids.add(cid)
            imported_by_date.setdefault(d_iso, []).append(cid or lib)
        elif direction == "push" and statut in ("done", "skipped"):
            last_pushed_by_date[d_iso] = (lib, statut)
        if direction in ("import", "load") and statut == "done" and charge is not None and charge > 0:
            load_count += 1
            if cid:
                load_ids.add(cid)

    today = aujourdhui()
    by_date = {r[0].strip(): r for r in rows[1:] if r and r[0].strip()}

    # 1) Jours récents (J-2..J) sans km saisis → à vérifier dans COROS (DATE EXACTE uniquement)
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
        if prev and prev[0] == seance:
            continue
        workouts_to_push.append({
            "date": d_iso,
            "jour": sb.JOURS_FR[d.strftime("%A")],
            "seance": seance,
            "type": typ,
            "note_coach": note,
            "reason": "modifie" if prev else "nouveau",
        })

    last_fitness = _fitness_row_to_dict(fit_log[-1]) if len(fit_log) > 1 else None
    backfill_start = (today - timedelta(weeks=13)).isoformat()

    return {
        "today": today.isoformat(),
        "days_to_import": days_to_import,
        "imported_coros_ids": sorted(imported_ids),
        "workouts_to_push": workouts_to_push,
        "needs_load_backfill": load_count < 10,
        "load_backfill_since": backfill_start,
        "load_coros_ids": sorted(load_ids),
        "load_entries_count": load_count,
        "last_fitness": last_fitness,
    }


def build_coros_discord_payload(date_iso: str, preview: str, km_str: str,
                                training_load=None) -> dict:
    """Message Discord post-synchro COROS avec bouton « 📝 Ajouter mes ressentis ».
    Le custom_id `btn_coros_ressentis` est géré par CorosRessentisView dans bot.py."""
    d = date.fromisoformat(date_iso)
    jour_fr = sb.JOURS_FR[d.strftime("%A")]
    date_fr = d.strftime("%d/%m/%Y")
    tl_str = _fmt_num(training_load)
    charge_part = f" · ⚡ **Charge : {tl_str}**" if tl_str else ""
    corps = "\n".join(f"> {l}" for l in preview.strip().splitlines()) if preview.strip() else f"> **{km_str} km**"
    return {
        "content": (
            f"⌚ <@{sb.USER_ID}> Séance COROS synchronisée automatiquement !\n\n"
            f"**📅 {jour_fr} {date_fr}** — **{km_str} km**{charge_part}\n"
            f"{corps}\n\n"
            f"C'est déjà noté dans le tableur. Ajoute tes ressentis en 1 clic 👇"
        ),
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
    summary = str(plan.get("summary") or "").strip()
    preview = str(plan.get("discord_preview") or summary).strip()
    skip_discord = bool(plan.get("skip_discord", False))

    svc = sb.get_sheets_service()
    log = get_coros_log(svc)
    if coros_id:
        for r in log[1:]:
            if (len(r) >= 5 and r[1].strip().lower() == "import"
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
        if tl_str and "charge" not in summary.lower():
            summary = f"{summary} · Charge : {tl_str}"
        new_ress = f"{existing_ress}\n\n{summary}" if existing_ress else summary
        with contextlib.redirect_stdout(sys.stderr):
            sb.update_cell(svc, idx, sb.COL_RESSENTIS, new_ress, parse=False)

    append_coros_log(svc, date_iso, "import", coros_id, summary[:180], "done", charge=tl_str or None)

    discord_id = None
    if not skip_discord:
        payload = build_coros_discord_payload(date_iso, preview, km_written or "0", training_load=tl_str)
        sent = sb.send_payload(payload)
        discord_id = sent.get("id")

    return {
        "status": "imported",
        "date": date_iso,
        "coros_id": coros_id,
        "km": km_written,
        "training_load": tl_str,
        "discord_message_id": discord_id,
    }


def cmd_mark_pushed(plan: dict) -> dict:
    date_iso = str(plan["date"]).strip()
    seance = str(plan.get("seance") or "").strip()
    coros_id = str(plan.get("coros_id") or "").strip()
    statut = str(plan.get("status") or "done").strip()
    svc = sb.get_sheets_service()
    append_coros_log(svc, date_iso, "push", coros_id, seance, statut)
    return {"status": "marked", "date": date_iso, "coros_id": coros_id}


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
        if direction in ("import", "load") and cid:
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
    parser.add_argument("--days-back", type=int, default=2)
    parser.add_argument("--days-ahead", type=int, default=7)
    parser.add_argument("--apply-import", action="store_true")
    parser.add_argument("--mark-pushed", action="store_true")
    parser.add_argument("--record-load", action="store_true")
    parser.add_argument("--update-fitness", action="store_true")
    args = parser.parse_args()

    if args.status:
        out = cmd_status(days_back=args.days_back, days_ahead=args.days_ahead)
    elif args.apply_import:
        out = cmd_apply_import(json.load(sys.stdin))
    elif args.mark_pushed:
        out = cmd_mark_pushed(json.load(sys.stdin))
    elif args.record_load:
        out = cmd_record_load(json.load(sys.stdin))
    elif args.update_fitness:
        out = cmd_update_fitness(json.load(sys.stdin))
    else:
        parser.print_help()
        sys.exit(1)

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
