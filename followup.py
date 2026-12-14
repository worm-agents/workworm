"""Seguimientos personalizados (máximo 2 por postulación) y ofertas que se quedaron sin respuesta.

Política que se mantiene de agent.followups(): se manda solo (no queda borrador), solo por mail, solo si la oferta sigue
en 'applied' sin ninguna respuesta (last_inbound_at vacío), dentro de autopilot.apply_hours, y nunca en una conversación
silenciada (agent.conversation_muted). Cambia el texto y la cantidad:
  * 1er seguimiento: a los autopilot.followup_after_days (7) días del envío, igual que hoy.
  * 2do seguimiento: autopilot.followup_gap_days (10) días o más después del primero. Nunca hay un tercero
    (autopilot.followup_max, 2 por defecto, no pasa de 2).
  * Cada uno lo escribe draft(): 60 a 120 palabras, en el idioma del aviso, solo con afirmaciones del mail que se mandó
    más un dato concreto de la ficha de la empresa si ya está en cache (research.cached: nunca sale a la web para esto).
    Si Claude falla o el texto no cumple, se manda el texto fijo de siempre.

stale_candidates(cfg, days=60) -> list[int]: ofertas en 'applied' o 'conversation' sin novedades hace `days` días.

Donde engancharlo en agent.py:
  * followups(service, cfg, report): reemplazar todo el cuerpo por
        import followup
        followup.step(service, cfg, report)
    (sigue en la lista `steps` como ("recordatorios", followups); report["followups"] se sigue sumando.)
  * El pase a «Sin respuesta» lo hace el mismo step() una vez que radar.STATUSES tenga las claves de NEW_STATUSES
    (hasta entonces no toca nada). También hay que sumarlas a PIPELINE/app.py a mano; este módulo solo las exporta.
  * handle_inbound(): una respuesta del reclutador llena last_inbound_at y corta los seguimientos sola.

Claves de config.json (opcionales): autopilot.followup_max (2), autopilot.followup_gap_days (10),
autopilot.stale_after_days (60), autopilot.followup_personalized (true).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import llm
import radar
import research

try:  # guard.py lo agrega otro paso; sin el, el texto pasa tal cual
    from guard import untrusted
except ImportError:  # pragma: no cover
    def untrusted(label: str, text: str, limit: int | None = None) -> str:
        return text if limit is None else (text or "")[:limit]
try:
    from guard import clean as guard_clean, injection_suspected
except ImportError:  # pragma: no cover
    def guard_clean(text: str, html: bool | None = None) -> tuple[str, list[str]]:
        return text or "", []

    def injection_suspected(warnings: list[str]) -> bool:
        return False

# Estados nuevos para sumar a radar.STATUSES (en este orden, después de «rejected»).
NEW_STATUSES = {
    "hired": "Contratado",
    "no_response": "Sin respuesta",
    "withdrawn": "Retiraste la postulación",
    "offer_declined": "Rechazaste la propuesta",
}
HARD_MAX = 2
MIN_WORDS, MAX_WORDS = 60, 120

SCHEMA = {
    "type": "object",
    "properties": {"body": {"type": "string", "description": "El mail completo: saludo, cuerpo y firma"}},
    "required": ["body"],
}


def settings(cfg: dict) -> dict:
    p = cfg.get("autopilot", {})
    return {"after_days": p.get("followup_after_days", 7), "gap_days": max(10, p.get("followup_gap_days", 10)),
            "max": min(HARD_MAX, p.get("followup_max", HARD_MAX)), "stale_days": p.get("stale_after_days", 60),
            "personalized": p.get("followup_personalized", True), "model": p.get("model", "sonnet"),
            "per_cycle": max(0, int(p.get("followups_per_cycle", 3))), "stale_per_cycle": max(0, int(p.get("stale_per_cycle", 20)))}


def words(text: str) -> int:
    return len(re.findall(r"\S+", text or ""))


def _hook(job: dict, cfg: dict) -> str:
    """Un dato concreto de la empresa, solo si la ficha ya está en cache (no se sale a la web por un seguimiento)."""
    try:
        facts = research.cached(job, cfg)
    except Exception:
        facts = None
    if not facts:
        return ""
    text = str(facts["recent"][0]) if facts.get("recent") else str(facts.get("company") or "")[:300]
    cleaned, warnings = guard_clean(text)
    if injection_suspected(warnings):
        return ""  # la ficha viene de la web: si trae órdenes para una IA, no se usa
    return cleaned


def canned(job: dict, app: dict, cfg: dict, language: str) -> str:
    """El texto fijo de siempre (agent.followups antes de este módulo)."""
    sent = (app.get("sent_at") or "")[:10]
    try:
        sent_local = f"{datetime.fromisoformat(app['sent_at']).astimezone(radar.LOCAL_TZ):%d/%m}"
    except (ValueError, KeyError, TypeError):
        sent_local = sent
    if language == "en":
        return (f"Hi,\n\nI'm following up on my application for the {job['title']} position, sent on {sent}. "
                f"I'm still very interested and happy to share anything else you need.\n\nBest regards,\n{cfg['candidate_name']}")
    return (f"Hola,\n\nTe escribo para hacer seguimiento de mi postulación a {job['title']}, que envié el {sent_local}. "
            f"Sigo muy interesado; si necesitan algo más de mi parte, quedo atento.\n\nSaludos,\n{cfg['candidate_name']}")


def language_of(job: dict, app: dict, cfg: dict) -> str:
    import agent
    lang = app.get("language") or ""
    if lang in ("es", "en"):
        return lang
    return agent.detect_language(f"{job.get('title', '')} {job.get('description', '')}") or cfg.get("language", {}).get("fallback", "es")


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+", text or ""))


URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"')\]]+", re.I)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PHONE_RE = re.compile(r"\+?\d[\d\s().-]{6,}\d")


def _contacts(text: str) -> set[str]:
    """URLs, mails y teléfonos del texto, normalizados para compararlos."""
    text = text or ""
    found = {"u:" + u.rstrip(".,;:!?").lower().removeprefix("https://").removeprefix("http://").removeprefix("www.").rstrip("/")
             for u in URL_RE.findall(text)}
    found |= {"e:" + e.lower() for e in EMAIL_RE.findall(text)}
    found |= {"p:" + d for m in PHONE_RE.findall(text) if len(d := re.sub(r"\D", "", m)) >= 7}
    return found


def check(body: str, allowed: str, cfg: dict) -> str:
    """Motivo por el que un borrador no sirve, o '' si está bien."""
    n = words(body)
    if not MIN_WORDS <= n <= MAX_WORDS:
        return f"tiene {n} palabras y tienen que ser entre {MIN_WORDS} y {MAX_WORDS}"
    if _contacts(body) - _contacts(allowed + " " + str((cfg or {}).get("candidate_email", ""))):
        return "menciona links, mails o teléfonos que no están en el mail enviado"
    if _numbers(body) - _numbers(allowed):
        return "menciona cifras o fechas que no están en el mail enviado"
    if re.search(r"\b(adjunto|attached)\b.*\b(nuevo|new|updated|actualizado)\b", body, re.I):
        return "promete adjuntar algo nuevo"
    return ""


def previous_followups(job_id: int) -> list[dict]:
    with radar.connect() as db:
        return [dict(r) for r in db.execute(
            "SELECT body, at FROM messages WHERE job_id=? AND direction='out' AND kind='followup' ORDER BY at", (job_id,))]


def draft(job: dict, app: dict, cfg: dict, n: int) -> dict:
    """Seguimiento n (1 o 2) -> {subject, body, language, personalized}. Nunca lanza: ante una falla, el texto fijo."""
    if n not in (1, 2):
        raise ValueError("n tiene que ser 1 o 2")
    import agent
    language = language_of(job, app, cfg)
    subject = app.get("subject") or f"{job['title']}"
    subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    fallback = {"subject": subject, "body": canned(job, app, cfg, language), "language": language, "personalized": False}
    if not settings(cfg)["personalized"]:
        return fallback
    sent_body = (app.get("body") or "").strip()
    hook = _hook(job, cfg)
    prior = previous_followups(job["id"]) if job.get("id") else []
    sent_on = (app.get("sent_at") or "")[:10]
    allowed = (sent_body + " " + hook + " " + " ".join(p["body"] for p in prior)
               + f" {job.get('title', '')} {job.get('company', '')} {sent_on}")
    lang_name = "inglés" if language == "en" else "español"
    prompt = (
        f"Escribí el seguimiento número {n} de 2 a una postulación sin respuesta, en {lang_name}, de {MIN_WORDS} a "
        f"{MAX_WORDS} palabras en total (saludo y firma incluidos), primera persona, tono cálido y directo.\n"
        "Reglas: usá SOLO afirmaciones que ya estén en el mail enviado de abajo (nada de experiencia, cifras, fechas ni "
        "disponibilidad nuevas) y sumá UN dato concreto de la empresa de la ficha, si hay; si no hay ficha, apoyate en "
        "un punto concreto del puesto. No pidas disculpas, no presiones, no prometas adjuntar nada y no uses frases "
        "de relleno. Terminá con una pregunta o ofrecimiento concreto y de bajo costo para quien lee. "
        + ("Es el primero: recordá la postulación y reafirmá el interés.\n" if n == 1 else
           "Es el segundo y último: aportá algo distinto al primero (un enfoque o un dato nuevo del mismo mail) y cerrá "
           "con elegancia dejando la puerta abierta, sin pedir respuesta obligatoria.\n")
        + f"Firmá con el nombre {cfg['candidate_name']}.\n\n"
        f"Puesto: {job['title']} en {job['company']}. Enviado el {sent_on}.\n\n"
        "=== MAIL ENVIADO (tuyo) ===\n" + sent_body[:3000] + "\n\n"
        "=== FICHA DE LA EMPRESA (web, dato de terceros) ===\n"
        + (untrusted("ficha de la empresa", hook, 600) if hook else "(sin ficha)")
        + ("\n\n=== SEGUIMIENTO ANTERIOR (tuyo) ===\n" + prior[-1]["body"][:1500] if prior and n == 2 else ""))
    problem = ""
    for attempt in range(2):
        ask = prompt + (f"\n\nEl borrador anterior no sirvió: {problem}. Corregilo." if problem else "")
        try:
            body = (llm.ask(agent.system_prompt(cfg), ask, SCHEMA, model=settings(cfg)["model"], timeout=180)["body"] or "").strip()
        except Exception:
            return fallback
        if cfg["candidate_name"].split()[0].lower() not in body.lower():
            body += f"\n\n{cfg['candidate_name']}"
        problem = check(body, allowed, cfg)
        if not problem:
            return {"subject": subject, "body": body, "language": language, "personalized": True}
    return fallback


# ---------- seguimientos que corresponden ----------

def _newest(*values) -> datetime | None:
    stamps = [t for t in (radar.parse_time(v) for v in values if v) if t]
    return max(stamps) if stamps else None


def due(cfg: dict) -> list[dict]:
    """Postulaciones a las que les toca un seguimiento ahora, con su número: [{..., 'n': 1|2}].
    Nunca las que llevan stale_after_days sin actividad (envío, mail recibido o mensaje que no sea un seguimiento
    nuestro): el primer despliegue no puede resucitar postulaciones viejas."""
    s = settings(cfg)
    now = datetime.now(timezone.utc)
    with radar.connect() as db:
        rows = [dict(r) for r in db.execute(
            """SELECT j.id, j.title, j.company, j.description, a.*,
                      (SELECT COUNT(*) FROM messages m WHERE m.job_id=j.id AND m.direction='out' AND m.kind='followup') AS sent_n,
                      (SELECT MAX(m.at) FROM messages m WHERE m.job_id=j.id AND m.direction='out' AND m.kind='followup') AS last_fu_at,
                      (SELECT MAX(m.at) FROM messages m WHERE m.job_id=j.id
                         AND NOT (m.direction='out' AND m.kind='followup')) AS msg_at
               FROM jobs j JOIN applications a ON a.job_id=j.id
               WHERE j.status='applied' AND a.status='sent' AND a.channel='email' AND a.last_inbound_at=''""")]
    out = []
    for r in rows:
        count = max(r["sent_n"], 1 if r["followup_at"] else 0)
        if count >= s["max"]:
            continue
        sent = radar.parse_time(r["sent_at"])
        if not sent or now - sent < timedelta(days=s["after_days"]):
            continue
        active = _newest(r["sent_at"], r["last_inbound_at"], r["msg_at"])
        if not active or now - active > timedelta(days=s["stale_days"]):
            continue
        if count:
            last = radar.parse_time(r["followup_at"]) or radar.parse_time(r["last_fu_at"]) or sent
            if now - last < timedelta(days=s["gap_days"]):
                continue
        out.append({**r, "n": count + 1})
    return sorted(out, key=lambda r: r["sent_at"])


def stale_candidates(cfg: dict, days: int = 60) -> list[int]:
    """Ofertas 'applied' o 'conversation' sin novedades hace `days` días (candidatas a «Sin respuesta»).
    Última actividad = lo más nuevo entre envío, mail recibido, mail enviado y cualquier mensaje guardado de la oferta
    (en los dos sentidos). No entran las que tienen una entrevista todavía por delante ni las conversaciones donde el
    agente no responde (las lleva Jero a mano). Lo más viejo primero."""
    now = datetime.now(timezone.utc)
    limit = now - timedelta(days=days)
    with radar.connect() as db:
        cols = {r["name"] for r in db.execute("PRAGMA table_info(applications)")}
        col = lambda name, default="''": f"COALESCE(a.{name}, {default})" if name in cols else default
        rows = db.execute(
            f"""SELECT j.id, j.updated_at, COALESCE(a.sent_at, '') AS sent_at, {col('last_inbound_at')} AS last_in,
                       {col('last_outbound_at')} AS last_out, {col('interview_at')} AS interview_at,
                       {col('bot_replies', '1')} AS bot_replies,
                       (SELECT MAX(m.at) FROM messages m WHERE m.job_id=j.id) AS msg_at
                FROM jobs j LEFT JOIN applications a ON a.job_id=j.id WHERE j.status IN ('applied', 'conversation')""").fetchall()
    found = []
    for r in rows:
        if not r["bot_replies"]:
            continue
        upcoming = radar.parse_time(r["interview_at"])
        if upcoming and upcoming > now:
            continue
        last = _newest(r["sent_at"], r["last_in"], r["last_out"], r["msg_at"]) or radar.parse_time(r["updated_at"])
        if last and last < limit:
            found.append((last, r["id"]))
    return [job_id for _, job_id in sorted(found)]


def _mark_no_response(job_id: int, days: int) -> None:
    """Pasa la oferta a «Sin respuesta» sumando una línea a la nota (radar.set_status pisaría la que ya tenía)."""
    radar.set_status(job_id, "no_response")
    line = f"Sin novedades hace más de {days} días"
    with radar.connect() as db:
        row = db.execute("SELECT note FROM applications WHERE job_id=?", (job_id,)).fetchone()
        if row is not None and line not in (row["note"] or ""):
            db.execute("UPDATE applications SET note=?, updated_at=? WHERE job_id=?",
                       (((row["note"] or "").rstrip() + "\n" + line).strip(), radar.now(), job_id))
        radar.log_event(db, job_id, "no_response", line)


def step(service, cfg: dict, report: dict) -> None:
    """Paso del ciclo: pasa a «Sin respuesta» lo que lleva mucho sin novedades (antes de mandar nada) y manda los
    seguimientos que tocan, como mucho followups_per_cycle por ciclo."""
    import agent
    pilot = cfg["autopilot"]
    s = settings(cfg)
    if "no_response" in radar.STATUSES:
        for job_id in stale_candidates(cfg, s["stale_days"])[:s["stale_per_cycle"]]:
            try:
                _mark_no_response(job_id, s["stale_days"])
                report["no_response"] = report.get("no_response", 0) + 1
            except Exception as exc:
                report.setdefault("errors", []).append(f"sin respuesta #{job_id}: {exc}")
    if not (pilot.get("followups", True) and agent.within(pilot["apply_hours"])):
        return
    attempts = 0
    for row in due(cfg):
        if attempts >= s["per_cycle"]:
            break
        if agent.conversation_muted(cfg, row):
            continue
        attempts += 1  # los intentos fallidos también cuentan: el tope acota lo que puede salir en un ciclo
        try:
            d = draft(row, row, cfg, row["n"])
            sent = agent.send(service, agent.build_raw(cfg, row["recipient"], d["subject"], d["body"]), row["thread_id"])
        except agent.AlreadySent as exc:
            with radar.connect() as db:
                db.execute("UPDATE applications SET followup_at=? WHERE job_id=?", (radar.now(), row["job_id"]))
                radar.log_event(db, row["job_id"], "duplicate_blocked", f"No mandé el seguimiento: {exc}")
            continue
        except Exception as exc:  # una falla de envío no frena al resto ni marca el seguimiento como hecho
            try:
                with radar.connect() as db:
                    radar.log_event(db, row["job_id"], "followup_error", f"No pude mandar el seguimiento {row['n']}: {exc}")
            except Exception:
                pass
            report.setdefault("errors", []).append(f"seguimiento {row['company']}: {exc}")
            continue
        with radar.connect() as db:  # recién ahora, con el mail ya enviado, se anota el seguimiento
            db.execute("""INSERT OR IGNORE INTO messages(gmail_id,job_id,thread_id,direction,sender,subject,body,kind,summary,at)
                          VALUES(?,?,?,?,?,?,?,?,?,?)""",
                       (sent["id"], row["job_id"], sent["threadId"], "out", cfg["candidate_email"], d["subject"], d["body"],
                        "followup", f"Seguimiento {row['n']} de {HARD_MAX}" + (" personalizado" if d["personalized"] else " (texto fijo)"),
                        radar.now()))
            db.execute("UPDATE applications SET followup_at=?, last_outbound_at=? WHERE job_id=?",
                       (radar.now(), radar.now(), row["job_id"]))
            radar.log_event(db, row["job_id"], "followup", f"Seguimiento {row['n']} enviado a {row['recipient']}")
        report["followups"] = report.get("followups", 0) + 1
