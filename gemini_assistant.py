"""gemini_assistant.py - Assistant IA temps réel via Antigravity CLI (`agy`, forfait Google AI Ultra
0,00 EUR API sur petitpc) ou API Gemini directe (`gemini-4-neon`, thinkingLevel=HIGH).

Backend automatique :
  - `GEMINI_BACKEND=agy` (ou auto-détection si `agy.exe` est présent sur la machine) :
    utilise `agy --model gemini-4-neon-high --output-format json --mode plan --disable-slash-commands`
    en retirant systématiquement toute clé API (`GEMINI_API_KEY`, `GOOGLE_API_KEY`,
    `GOOGLE_GENAI_USE_VERTEXAI`, `ANTHROPIC_API_KEY`) -> 0,00 EUR API, 100 % forfait Ultra.
  - `GEMINI_BACKEND=api` (ou fallback si `agy` absent) :
    appelle l'API HTTP Gemini (`gemini-4-neon`, thinkingLevel=HIGH, repli `gemini-3.8-flash`).
"""
import datetime
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import requests

MODELE = os.environ.get("GEMINI_MODEL", "gemini-4-neon").strip() or "gemini-4-neon"
MODELE_FALLBACK = "gemini-3.8-flash"
AGY_MODEL = os.environ.get("GEMINI_AGY_MODEL", "gemini-4-neon-high").strip() or "gemini-4-neon-high"
THINKING_LEVEL_DEFAULT = (os.environ.get("GEMINI_THINKING_LEVEL", "HIGH").strip().upper() or "HIGH")
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

# Session HTTP persistante (keep-alive TLS) pour éviter un handshake complet à chaque appel
_http = requests.Session()

SCHEMA_LOYS = {
    "type": "object",
    "properties": {
        "edits": {
            "type": "array",
            "description": "Liste des cellules à modifier (vide si c'est une simple question ou si rien à modifier).",
            "items": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "Date exacte YYYY-MM-DD présente dans le tableau."},
                    "col": {"type": "integer", "description": "Index 0-based de la colonne autorisée."},
                    "value": {"type": "string", "description": "Valeur à écrire (pour les km : nombre avec un point ex: 8.5)."},
                },
                "required": ["date", "col", "value"],
                "additionalProperties": False,
            },
        },
        "reply": {
            "type": "string",
            "description": "Réponse courte, claire et encourageante en français (tutoiement) pour Discord.",
        },
    },
    "required": ["edits", "reply"],
    "additionalProperties": False,
}


def find_agy_bin() -> str | None:
    """Localise le binaire Antigravity CLI (`agy` / `agy.exe`) s'il est installé."""
    override = os.environ.get("GEMINI_AGY_BIN", "").strip()
    if override and os.path.isfile(override):
        return override
    found = shutil.which("agy")
    if found:
        return found
    for cand in (
        pathlib.Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
        pathlib.Path(r"C:\Users\loysc\AppData\Local\agy\bin\agy.exe"),
    ):
        if cand.is_file():
            return str(cand)
    return None


def _use_agy() -> bool:
    backend = os.environ.get("GEMINI_BACKEND", "auto").strip().lower()
    if backend == "api":
        return False
    if backend == "agy":
        return find_agy_bin() is not None
    return find_agy_bin() is not None


def backend_actif() -> str:
    if _use_agy():
        return f"agy ({AGY_MODEL}, forfait Ultra)"
    if os.environ.get("GEMINI_API_KEY", "").strip():
        return f"api ({MODELE}, {THINKING_LEVEL_DEFAULT})"
    return "aucun"


def est_configure() -> bool:
    if _use_agy():
        return True
    if os.environ.get("GEMINI_BACKEND", "auto").strip().lower() == "agy":
        return False
    return bool(os.environ.get("GEMINI_API_KEY", "").strip())


def _clean_agy_env() -> dict[str, str]:
    """Garantie 0,00 EUR API : retire toute clé API payante du sous-processus `agy`."""
    env = os.environ.copy()
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "ANTHROPIC_API_KEY"):
        env.pop(k, None)
    return env


def _extract_agy_output(raw_stdout: str, expect_json: bool) -> str:
    txt = (raw_stdout or "").strip()
    if not txt:
        raise RuntimeError("Sortie agy vide")
    try:
        outer = json.loads(txt)
        if isinstance(outer, dict):
            if str(outer.get("status", "")).upper() == "ERROR":
                raise RuntimeError(f"agy: {outer.get('error') or 'erreur inconnue'}")
            for key in ("response", "result", "text", "content", "output"):
                val = outer.get(key)
                if isinstance(val, str) and val.strip():
                    txt = val.strip()
                    break
    except RuntimeError:
        raise
    except Exception:
        pass

    if not expect_json:
        return txt

    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt)
    txt_clean = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", txt).strip()
    try:
        obj = json.loads(txt_clean)
        if isinstance(obj, dict):
            return json.dumps(obj, ensure_ascii=False)
    except Exception:
        pass
    start = txt_clean.find("{")
    end = txt_clean.rfind("}")
    if start != -1 and end > start:
        cand = txt_clean[start : end + 1]
        obj = json.loads(cand)
        if isinstance(obj, dict):
            return json.dumps(obj, ensure_ascii=False)
    raise RuntimeError(f"JSON introuvable dans la sortie agy: {txt_clean[:250]}")


def _appeler_agy(
    system_text: str,
    user_text: str,
    schema: dict | None = None,
    timeout_s: int = 150,
    effort: str | None = None,
) -> str:
    """Exécute un appel one-shot via Antigravity CLI (`agy`) sur le forfait Google AI Ultra.
    Passe le prompt via stdin (évite WinError 206 sur Windows pour les longs prompts).
    Si `effort` est précisé (ex: 'low' pour le formatage rapide des laps), tente
    `--model gemini-4-neon --effort <effort>` avec repli automatique sur `AGY_MODEL`."""
    agy_bin = find_agy_bin()
    if not agy_bin:
        raise RuntimeError("Binaire Antigravity CLI (agy) introuvable")

    prompt = f"{system_text}\n\n{user_text}"
    if schema is not None:
        prompt += (
            "\n\n=== FORMAT DE SORTIE OBLIGATOIRE ===\n"
            "Réponds UNIQUEMENT par un objet JSON brut valide (aucun texte avant ou après, "
            "aucun bloc markdown ```json) respectant strictement ce schéma JSON :\n"
            + json.dumps(schema, ensure_ascii=False)
        )

    schema_file = None
    try:
        if schema is not None:
            fd, schema_file = tempfile.mkstemp(prefix="sportbot_schema_", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(schema, fh, ensure_ascii=False)

        model_attempts: list[list[str]] = []
        if effort and effort.lower() != "high":
            base_model = re.sub(r"-(?:none|low|medium|high|xhigh|max)$", "", AGY_MODEL)
            model_attempts.append(["--model", f"{base_model}-{effort.lower()}"])
        model_attempts.append(["--model", AGY_MODEL])

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        last_err = ""
        for model_args in model_attempts:
            cmd = [
                agy_bin,
                *model_args,
                "--output-format", "json",
                "--mode", "plan",
                "--disable-slash-commands",
                "--print-timeout", f"{max(30, timeout_s - 10)}s",
            ]
            if schema_file:
                cmd.extend(["--json-schema", schema_file])
            r = subprocess.run(
                cmd,
                input=prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                env=_clean_agy_env(),
                cwd=tempfile.gettempdir(),
                creationflags=creationflags,
            )
            out = (r.stdout or "").strip()
            err = (r.stderr or "").strip()
            if r.returncode == 0:
                return _extract_agy_output(out, expect_json=(schema is not None))
            last_err = f"agy rc={r.returncode}: {(err or out)[-400:]}"
        raise RuntimeError(last_err or "agy: échec inconnu")
    finally:
        if schema_file:
            try:
                os.remove(schema_file)
            except OSError:
                pass


def _appeler_gemini(
    system_text: str,
    user_text: str,
    schema: dict | None = None,
    max_tokens: int = 8192,
    thinking_level: str | None = None,
) -> str:
    if _use_agy():
        eff = thinking_level.lower() if thinking_level else None
        return _appeler_agy(system_text, user_text, schema=schema, effort=eff)
    cle = os.environ.get("GEMINI_API_KEY", "").strip()
    if not cle:
        raise RuntimeError("GEMINI_API_KEY absente et Antigravity CLI (agy) indisponible")
    level = (thinking_level or THINKING_LEVEL_DEFAULT).strip().upper()
    gen_cfg = {
        "maxOutputTokens": max_tokens,
        "thinkingConfig": {"thinkingLevel": level},
    }
    if schema is not None:
        gen_cfg["responseMimeType"] = "application/json"
        gen_cfg["responseJsonSchema"] = schema
    corps = {
        "systemInstruction": {"parts": [{"text": system_text}]},
        "contents": [{"role": "user", "parts": [{"text": user_text}]}],
        "generationConfig": gen_cfg,
    }
    models_to_try = [MODELE] + ([MODELE_FALLBACK] if MODELE != MODELE_FALLBACK else [])
    last_err = ""
    for model_id in models_to_try:
        url = f"{GEMINI_API_BASE}/{model_id}:generateContent"
        resp = _http.post(
            url,
            headers={"Content-Type": "application/json", "x-goog-api-key": cle},
            json=corps,
            timeout=90,
        )
        if resp.status_code == 402:
            raise RuntimeError(
                "Crédits prépayés Google AI Studio épuisés (HTTP 402) — recharge sur https://aistudio.google.com/projects"
            )
        if not resp.ok:
            last_err = f"Gemini ({model_id}) HTTP {resp.status_code}: {resp.text[:200]}"
            if resp.status_code in (404, 429, 500, 502, 503, 504):
                continue
            raise RuntimeError(last_err)
        data = resp.json()
        cand = (data.get("candidates") or [{}])[0]
        parts = (cand.get("content") or {}).get("parts") or []
        txt = "".join(
            p.get("text", "") for p in parts if not p.get("thought") and isinstance(p.get("text"), str)
        ).strip()
        if txt:
            return txt
        last_err = f"Réponse Gemini ({model_id}) vide ({cand.get('finishReason')})"
    raise RuntimeError(last_err or "Erreur Gemini inconnue")


def colonnes_protegees(rows: list[list[str]]) -> set[int]:
    protected = {0, 1, 8, 9, 10, 11}
    for i, name in enumerate(rows[0] if rows else []):
        n = (name or "").strip().lower()
        if "notes" in n and "nico" in n:
            protected.add(i)
    return protected


def planifier_modif_loys(request: str, rows: list[list[str]], today: datetime.date) -> dict:
    """Produit {'edits': [...], 'reply': '...'} à partir de la demande libre de Loys."""
    headers = rows[0] if rows else []
    protected = colonnes_protegees(rows)
    cols_desc = [
        f"col {i} ({chr(65+i)}) = {h or '?'}" + (" [PROTÉGÉE - NE JAMAIS MODIFIER]" if i in protected else " [modifiable]")
        for i, h in enumerate(headers)
    ]

    # Fenêtre -21j .. +21j autour d'aujourd'hui pour un contexte compact et exact
    d_min = (today - datetime.timedelta(days=21)).isoformat()
    d_max = (today + datetime.timedelta(days=21)).isoformat()
    lignes_fenetre = []
    for r in rows[1:]:
        if not r or not r[0].strip():
            continue
        d_str = r[0].strip()
        if d_min <= d_str <= d_max:
            lignes_fenetre.append(" | ".join(f"{i}:{v}" for i, v in enumerate(r) if v.strip()))

    system = (
        "Tu es l'assistant sportif de Loys sur Discord (objectif running 10 km sub 38 + musculation). "
        "Tu peux lire son Google Sheet 'Données Loys' et proposer des modifications précises en JSON.\n"
        "RÈGLES STRICTES :\n"
        "- Ne modifie JAMAIS une colonne marquée [PROTÉGÉE] (Date, Jour, agrégats Km_semaine/7j/mois/annuel, Notes Nico).\n"
        "- Si Loys demande d'ajouter un ressenti alors qu'il y en a déjà un, concatène proprement l'ancien et le nouveau.\n"
        "- Pour la colonne km_journee, utilise UNIQUEMENT un nombre avec un point décimal (ex: '8.5', jamais '8,5 km').\n"
        "- Si la demande est une question sans modification à faire, renvoie `edits: []` et réponds directement dans `reply`.\n"
        "- Si la date demandée est ambiguë ou absente du tableau, ne devine pas : renvoie `edits: []` et demande précision.\n"
        "- Ton direct, concis, tutoiement, français."
    )
    user = (
        f"Aujourd'hui : {today.isoformat()} ({today.strftime('%A')})\n\n"
        f"COLONNES :\n" + "\n".join(cols_desc) + "\n\n"
        f"EXTRAIT DU PLANNING ({d_min} au {d_max}) :\n" + ("\n".join(lignes_fenetre) or "(aucune ligne)") + "\n\n"
        f"DEMANDE DE LOYS :\n{request}"
    )
    raw = _appeler_gemini(system, user, schema=SCHEMA_LOYS, max_tokens=8192, thinking_level=THINKING_LEVEL_DEFAULT)
    plan = json.loads(raw)
    # Double filet sécurité sur les colonnes protégées
    clean_edits = []
    for e in plan.get("edits") or []:
        col = int(e["col"])
        if col not in protected:
            clean_edits.append({"date": str(e["date"]).strip(), "col": col, "value": str(e["value"]).strip()})
    return {"edits": clean_edits, "reply": str(plan.get("reply") or "").strip()}


def repondre_coach_enzo(qui: str, demande: str, contexte_recent: str, today: datetime.date) -> str:
    """Répond immédiatement à une question/demande dans le salon d'Enzo via Gemini 3.8 Flash."""
    system = (
        "Tu es l'assistant coach musculation d'Enzo (supervisé par son coach Loys) sur Discord. "
        "Réponds en français, tutoiement, clair, concis (3 à 6 phrases max), actionnable et bienveillant. "
        "Ne promets pas d'avoir modifié son Google Sheet : tu conseilles uniquement."
    )
    user = f"Aujourd'hui : {today.isoformat()}\nAuteur : {qui}\nDemande : {demande}\n\nHistorique récent d'Enzo :\n{contexte_recent}"
    return _appeler_gemini(system, user, schema=None, max_tokens=4096, thinking_level=THINKING_LEVEL_DEFAULT)


SCHEMA_FORMAT_COROS = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "Résumé complet phase par phase (allures + FC) pour la colonne Ressentis du Google Sheet, commençant par '⌚ COROS — ', sans ligne vide interne.",
        },
        "discord_preview": {
            "type": "string",
            "description": "Détail complet phase par phase (tous les intervalles, allures et FC) lisible sur Discord, sans le préfixe '⌚ COROS — '.",
        },
    },
    "required": ["summary", "discord_preview"],
    "additionalProperties": False,
}


def formater_seance_coros(seance_prevue: str, activity: dict) -> dict | None:
    """Croise une activité COROS (et ses laps) avec la séance prévue par Nico pour
    produire un résumé lisible (Sheet + aperçu Discord) au format exact de Loys."""
    if not est_configure():
        return None
    system = (
        "Tu formates les données brutes d'une sortie running COROS pour le tableau d'entraînement "
        "de Loys (lu par son coach Nico) et pour la notification Discord.\n"
        "RÈGLES STRICTES :\n"
        "- Ne JAMAIS inventer de chiffre, d'allure, de FC ou d'intervalle absent des laps fournis.\n"
        "- TOUJOURS indiquer l'allure (format français `4'38/km`) ET la FC moyenne (`- FC 169`) "
        "sur CHAQUE phase et CHAQUE intervalle dès que `avg_hr` > 0 dans le lap correspondant.\n"
        "- Séance structurée (fractionné, seuil, pyramide, côtes, fartlek, blocs) : reprendre "
        "exactement le format habituel de Loys :\n"
        "  ⌚ COROS — <nom séance> (<km> km · <durée> · <allure moy> · FC moy <fc>)\n"
        "  Échauffement <dist/durée> : <allure>/km - FC <fc>\n"
        "  Gammes (<durée>) - FC <fc>  (si lap de gammes présent)\n"
        "  Pour des intervalles de durées variées (ex: 8'-7'-6'-5'-4') :\n"
        "  8min : 4'38/km - FC 169 (R 1' trot : FC 159)\n"
        "  7min : 4'34/km - FC 171 (R 1' trot : FC 164)\n"
        "  Pour des répétitions identiques (ex: 7x4' ou 8x400m ou 2x(3x45'')) : regrouper par "
        "`Bloc 1 (...) :` / `Bloc 2 (...) :` si plusieurs blocs, puis numéroter `1.`, `2.`, ... "
        "avec durée/distance, allure et `- FC <fc>` (plus récup entre parenthèses si présente).\n"
        "  Récup <dist/durée> : <allure>/km - FC <fc>\n"
        "- Footing simple (auto-laps au km) : ligne globale `⌚ COROS — Footing <durée> : <km> km "
        "(<allure>/km - FC moy <fc>)` suivie de chaque km : `km 1 : 5'12/km - FC 148`, `km 2 : ...`.\n"
        "- `summary` commence toujours par `⌚ COROS — `, ne contient AUCUNE ligne vide interne "
        "(uniquement des sauts de ligne simples `\\n`), et n'inclut PAS la charge (ajoutée ensuite).\n"
        "- `discord_preview` contient le MÊME détail complet phase par phase et intervalle par "
        "intervalle (allures + FC), simplement sans le préfixe `⌚ COROS — `. NE JAMAIS le résumer "
        "en une seule ligne ni tronquer les intervalles.\n"
        "- Format français : allures `4'35/km`, durées `21'23` ou `1h03'10`."
    )
    user = (
        f"SÉANCE PRÉVUE PAR LE COACH NICO :\n{seance_prevue or '(non précisée)'}\n\n"
        f"DONNÉES BRUTES COROS (JSON) :\n{json.dumps(activity, ensure_ascii=False)}"
    )
    raw = _appeler_gemini(
        system, user, schema=SCHEMA_FORMAT_COROS, max_tokens=4096, thinking_level="LOW"
    )
    data = json.loads(raw)
    summary = "\n".join(l.rstrip() for l in str(data.get("summary") or "").strip().splitlines() if l.strip())
    preview = "\n".join(l.rstrip() for l in str(data.get("discord_preview") or "").strip().splitlines() if l.strip())
    if not summary:
        return None
    return {"summary": summary, "discord_preview": preview or summary}


SCHEMA_MUSCU = {
    "type": "object",
    "properties": {
        "exercises": {
            "type": "array",
            "description": "Liste ordonnée des exercices de musculation mappés sur les codes du catalogue COROS fourni.",
            "items": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Code exact du catalogue COROS (ex: T1010, T1289, T1064)."},
                    "sets": {"type": "integer", "description": "Nombre de séries (>= 1)."},
                    "target_type": {"type": "integer", "description": "2 = durée en secondes (gainage/planche/isométrie), 3 = nombre de répétitions."},
                    "target_value": {"type": "integer", "description": "Secondes si target_type=2, nombre de reps si target_type=3."},
                    "rest_seconds": {"type": "integer", "description": "Repos en secondes entre les séries (0 si aucun)."},
                    "weight_kg": {"type": ["number", "null"], "description": "Charge en kg si explicitement précisée (ex: 30), sinon null."},
                },
                "required": ["code", "sets", "target_type", "target_value", "rest_seconds", "weight_kg"],
                "additionalProperties": False,
            },
        },
        "unmatched": {
            "type": "array",
            "description": "Lignes purement descriptives (mobilité libre, échauffement général) ou exercices impossibles à associer.",
            "items": {"type": "string"},
        },
    },
    "required": ["exercises", "unmatched"],
    "additionalProperties": False,
}


def parser_programme_muscu(
    nom: str,
    programme_text: str,
    catalog: list[dict],
) -> tuple[list[dict], list[str]] | None:
    """Traduit un programme libre de musculation saisi par Loys sur Discord en liste
    d'exercices COROS exacts (gère fautes de frappe, lignes multi-exercices, x3/x4 séries,
    récups et poids) en choisissant uniquement des codes présents dans `catalog`."""
    if not est_configure() or not catalog:
        return None
    text = (programme_text or "").strip() or (nom or "").strip()
    if not text:
        return None

    by_code = {str(e.get("codeName") or ""): e for e in catalog if e.get("codeName")}
    cat_lines = []
    for e in catalog:
        code = e.get("codeName") or ""
        fr = e.get("fr_name") or ""
        en = e.get("en_name") or ""
        if not code:
            continue
        label = f"{fr} ({en})" if en and en.lower() != fr.lower() else fr
        cat_lines.append(f"{code}|{label}")

    system = (
        "Tu traduis un programme de musculation saisi en texte libre français sur Discord en "
        "liste exacte d'exercices du catalogue officiel COROS fourni.\n"
        "RÈGLES STRICTES :\n"
        "- Respecte SCRUPULEUSEMENT chaque exercice demandé par l'utilisateur et leur ordre exact. "
        "N'invente aucun exercice absent du texte et n'en supprime aucun.\n"
        "- Si UNE ligne contient DEUX exercices distincts (ex: 'Gainage planche 3x1min - 45s obliques "
        "droit puis gauche' ou 'crunch abdos 4x20 + renvoie de jambe'), génère DEUX entrées séparées "
        "avec les bonnes séries/durées/reps/récups.\n"
        "- Choisis UNIQUEMENT un `code` existant dans le CATALOGUE COROS ci-dessous. Corrige les fautes "
        "d'orthographe françaises courantes :\n"
        "  • 'hip trust' / 'hip thrust' -> Poussée des hanches (T1289 si présent)\n"
        "  • 'squat ketlebell' / 'squat kettlebell' / 'goblet squat' -> Squat Goblet (T1301 si présent)\n"
        "  • 'semi soulevé terre' / 'soulevé terre roumain' -> Levée de terre roumaine (T1287 si présent)\n"
        "  • 'obliques élastique' / 'élastiques obliques rotation' -> Rotation du câble (T1354) ou Coupe de bois oblique (T1250)\n"
        "  • 'renvoie de jambe' / 'relevé de jambe' -> Levée de jambe (T1034 ou T1035)\n"
        "  • 'fentes haltères' / 'fentes avec poids' -> Fentes Haltères (T1064)\n"
        "  • 'mollet debout' -> Extension mollets debout (T1070)\n"
        "  • 'gainage planche' -> Planche (T1010) ; 'obliques 45s' / 'gainage latéral' -> Gainage latéral (T1185)\n"
        "- Attention à 'x3' ou 'x4' en fin de ligne sans nombre de reps (ex: 'fentes unilatéral x4' ou "
        "'planche 1\' / obliques 45s x3') : c'est le NOMBRE DE SÉRIES (sets=4 ou sets=3), pas le nombre de reps !\n"
        "- Pour les exercices unilatéraux ('par côté', 'de chaque côté'), garde le nombre de reps indiqué "
        "par série (ne multiplie pas sauf si l'utilisateur écrit 'droit puis gauche' sur le gainage où tu peux garder la durée par côté).\n"
        "- Repos par défaut si non précisé : 150s (développé couché, tractions, squat barre, soulevé de terre), "
        "45s (gainage/planche), 60s (autres exercices).\n"
        "- Reps par défaut si non précisé : 10 reps (ou 60s pour une planche/gainage).\n"
        "- `weight_kg` : nombre en kg UNIQUEMENT si un poids chiffré est écrit (ex: '30kg' -> 30). "
        "'avec poids' / 'haltères' sans chiffre -> null.\n"
        "- Les notes générales sans exercice précis (ex: 'Mobilité jambes à 90° et quelques mouvements', "
        "'Échauffement élastiques') vont dans `unmatched`."
    )
    user = (
        f"NOM DE LA SÉANCE : {nom or 'Musculation'}\n\n"
        f"PROGRAMME SAISI PAR LOYS :\n{text}\n\n"
        f"CATALOGUE COROS (code|nom) :\n" + "\n".join(cat_lines)
    )
    raw = _appeler_gemini(
        system, user, schema=SCHEMA_MUSCU, max_tokens=8192, thinking_level=THINKING_LEVEL_DEFAULT
    )
    data = json.loads(raw)

    exercises: list[dict] = []
    unmatched = [str(u).strip() for u in (data.get("unmatched") or []) if str(u).strip()]
    for item in data.get("exercises") or []:
        code = str(item.get("code") or "").strip().upper()
        cat_entry = by_code.get(code)
        if not cat_entry:
            continue
        sets = max(1, int(item.get("sets") or 3))
        t_type = 2 if int(item.get("target_type") or 3) == 2 else 3
        t_val = max(1, int(item.get("target_value") or (60 if t_type == 2 else 10)))
        rest = max(0, int(item.get("rest_seconds") if item.get("rest_seconds") is not None else 60))
        w_raw = item.get("weight_kg")
        weight_kg = float(w_raw) if (w_raw is not None and float(w_raw) > 0) else None
        exercises.append({
            "origin_id": cat_entry["id"],
            "name": code,
            "display_name": cat_entry["fr_name"],
            "overview": cat_entry.get("overview") or "sid_strength_training",
            "sets": sets,
            "target_type": t_type,
            "target_value": t_val,
            "rest_seconds": rest,
            "weight_kg": weight_kg,
        })

    if not exercises:
        return None
    return exercises, unmatched
