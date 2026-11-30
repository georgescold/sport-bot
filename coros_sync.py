"""coros_sync.py - Pont Google Sheets <-> MCP COROS pour la routine cloud.

Utilisé par la routine Claude Code cloud (qui a accès au connecteur MCP officiel
COROS `https://mcp.coros.com/mcp`) afin de :
  1. détecter les jours récents sans km enregistrés à synchroniser depuis COROS ;
  2. détecter les séances de course à venir de Nico pas encore poussées sur COROS ;
  3. écrire proprement une activité COROS dans « Données Loys » (km + splits/FC)
     avec anti-doublon dans l'onglet « Suivi COROS » et bouton Discord
     « 📝 Ajouter mes ressentis » ;
  4. enregistrer les séances poussées vers le calendrier COROS.

Usage :
  python3 coros_sync.py --status
  python3 coros_sync.py --apply-import   < plan.json
  python3 coros_sync.py --mark-pushed    < plan.json
"""

import argparse
import contextlib
import datetime
import json
import sys
from datetime import date, timedelta
from zoneinfo import ZoneInfo

import sport_bot as sb

PARIS = ZoneInfo("Europe/Paris")
COROS_SHEET = "Suivi COROS"

# Types purement non-course : on ne les pousse pas comme séances de course sur la montre
_NON_RUNNING_ONLY = {"repos", "musculation", "renfo", "mobilité", "mobilite"}


def aujourdhui() -> date:
    return datetime.datetime.now(PARIS).date()


def ensure_coros_sheet(svc=None):
    svc = svc or sb.get_sheets_service()
    meta = svc.spreadsheets().get(spreadsheetId=sb.SPREADSHEET_ID).execute()
    titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
    if COROS_SHEET in titles:
        return
    svc.spreadsheets().batchUpdate(
        spreadsheetId=sb.SPREADSHEET_ID,
        body={"requests": [{"addSheet": {"properties": {"title": COROS_SHEET}}}]},
    ).execute()
    svc.spreadsheets().values().update(
        spreadsheetId=sb.SPREADSHEET_ID,
        range=f"'{COROS_SHEET}'!A1:F1",
        valueInputOption="RAW",
        body={"values": [["Date", "Direction", "Coros_ID", "Libelle", "Statut", "Timestamp"]]},
    ).execute()


def get_coros_log(svc=None) -> list[list[str]]:
    svc = svc or sb.get_sheets_service()
    ensure_coros_sheet(svc)
    res = svc.spreadsheets().values().get(
        spreadsheetId=sb.SPREADSHEET_ID,
        range=f"'{COROS_SHEET}'!A:F",
    ).execute()
    return res.get("values", [])


def append_coros_log(svc, date_iso: str, direction: str, coros_id: str,
                     libelle: str, statut: str = "done"):
    ensure_coros_sheet(svc)
    ts = datetime.datetime.now(PARIS).strftime("%Y-%m-%d %H:%M")
    svc.spreadsheets().values().append(
        spreadsheetId=sb.SPREADSHEET_ID,
        range=f"'{COROS_SHEET}'!A:F",
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": [[date_iso, direction, str(coros_id or ""),
                          (libelle or "")[:300], statut, ts]]},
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
        # Si la colonne Type ne contient que des tags non-course, ne pas pousser
        if all(t in _NON_RUNNING_ONLY for t in tags):
            return False
        return True
    return sb.seance_type(s) == "Footing"


def cmd_status(days_back: int = 2, days_ahead: int = 7) -> dict:
    svc = sb.get_sheets_service()
    rows = sb.get_all_rows()
    log = get_coros_log(svc)

    kmc = sb.km_jour_col(rows)
    tc = _header_col(rows, "type", sb.COL_TYPE)
    nc = _header_col(rows, "nico", sb.COL_NOTES_NICO)

    imported_ids: set[str] = set()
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
        if direction == "import" and statut == "done":
            if cid:
                imported_ids.add(cid)
            imported_by_date.setdefault(d_iso, []).append(cid or lib)
        elif direction == "push" and statut in ("done", "skipped"):
            last_pushed_by_date[d_iso] = (lib, statut)

    today = aujourdhui()
    by_date = {r[0].strip(): r for r in rows[1:] if r and r[0].strip()}

    # 1) Jours récents (aujourd'hui et hier/J-2) sans km saisis → à vérifier dans COROS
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
            continue   # déjà renseigné (manuellement ou déjà importé)
        days_to_import.append({
            "date": d_iso,
            "jour": sb.JOURS_FR[d.strftime("%A")],
            "seance": seance,
            "type": typ,
            "has_ressentis": bool(ress),
            "already_imported": imported_by_date.get(d_iso, []),
        })

    # 2) Séances de course à venir (J à J+7) pas encore poussées sur COROS (ou modifiées)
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
            continue   # déjà poussée à l'identique
        workouts_to_push.append({
            "date": d_iso,
            "jour": sb.JOURS_FR[d.strftime("%A")],
            "seance": seance,
            "type": typ,
            "note_coach": note,
            "reason": "modifie" if prev else "nouveau",
        })

    return {
        "today": today.isoformat(),
        "days_to_import": days_to_import,
        "imported_coros_ids": sorted(imported_ids),
        "workouts_to_push": workouts_to_push,
    }


def build_coros_discord_payload(date_iso: str, preview: str, km_str: str) -> dict:
    """Message Discord post-synchro COROS avec bouton « 📝 Ajouter mes ressentis ».
    Le custom_id `btn_coros_ressentis` est géré par CorosRessentisView dans bot.py."""
    d = date.fromisoformat(date_iso)
    jour_fr = sb.JOURS_FR[d.strftime("%A")]
    date_fr = d.strftime("%d/%m/%Y")
    corps = "\n".join(f"> {l}" for l in preview.strip().splitlines()) if preview.strip() else f"> **{km_str} km**"
    return {
        "content": (
            f"⌚ <@{sb.USER_ID}> Séance COROS synchronisée automatiquement !\n\n"
            f"**📅 {jour_fr} {date_fr}** — **{km_str} km**\n"
            f"{corps}\n\n"
            f"C'est déjà noté dans le tableur. Ajoute tes ressentis en 1 clic 👇"
        ),
        "components": [
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 1,   # bleu (Primary)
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

    if summary:
        new_ress = f"{existing_ress}\n\n{summary}" if existing_ress else summary
        with contextlib.redirect_stdout(sys.stderr):
            sb.update_cell(svc, idx, sb.COL_RESSENTIS, new_ress, parse=False)

    append_coros_log(svc, date_iso, "import", coros_id, summary[:180], "done")

    discord_id = None
    if not skip_discord:
        payload = build_coros_discord_payload(date_iso, preview, km_written or "0")
        sent = sb.send_payload(payload)
        discord_id = sent.get("id")

    return {
        "status": "imported",
        "date": date_iso,
        "coros_id": coros_id,
        "km": km_written,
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--days-back", type=int, default=2)
    parser.add_argument("--days-ahead", type=int, default=7)
    parser.add_argument("--apply-import", action="store_true")
    parser.add_argument("--mark-pushed", action="store_true")
    args = parser.parse_args()

    if args.status:
        out = cmd_status(days_back=args.days_back, days_ahead=args.days_ahead)
    elif args.apply_import:
        out = cmd_apply_import(json.load(sys.stdin))
    elif args.mark_pushed:
        out = cmd_mark_pushed(json.load(sys.stdin))
    else:
        parser.print_help()
        sys.exit(1)

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
