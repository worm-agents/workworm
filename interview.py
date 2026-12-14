"""Paquete de preparación para entrevistas: cuando una oferta pasa a «Entrevista agendada», el agente arma solo un
documento y se lo manda al dueño. Nadie lo pide.

Contenido (data/interview/<id>-<empresa>.md, y la misma cosa por mail):
  1. cuándo y dónde (fecha, link, formato; solo lo que está en el hilo o en la tabla applications);
  2. la empresa (research.company: qué hace, novedades, cultura, proceso);
  3. quiénes entrevistan: solo nombres que aparecen en el hilo de mails (se verifica contra el texto, nunca se inventan);
  4. lo que se mandó: el mail de postulación y el CV (applications + data/cv_tailored);
  5. preguntas probables mapeadas a ejemplos STAR del perfil, del CV y de los proyectos (también los de projects.py);
  6. temas técnicos del stack del aviso y qué repasar;
  7. preguntas para hacerles;
  8. posicionamiento salarial (research.salary_for).

Donde engancharlo en agent.py (dos opciones, alcanza con una):
  * run(): en la lista `steps`, justo después de ("seguimiento de correos", track):
        ("preparación de entrevistas", interview.step)       # y su label en `labels`
    La entrevista queda en 'interview' dentro de handle_inbound (radar.set_status(app["id"], "interview")), así que el
    paquete sale en el mismo ciclo, después de track.
  * handle_inbound(): tras `report["interviews"] += 1` (línea del aviso «Entrevista ...»), con
    `interview.prepare(app["id"], cfg, service)` dentro de un try/except que solo registre el error.
  * agent.SECTIONS: sumar ("prep", "Preparación de entrevistas", re.compile(r"^Preparación", re.I)) para que el aviso
    quede en su propia sección del resumen (notify() agrega solo el prefijo «[WorkWorm] » al armar el mail).

Idempotente: un paquete por oferta (evento 'interview_pack' con la fecha de la entrevista). Se arma otro solo si la
entrevista cambia a otra fecha después de que la anterior ya pasó (otra ronda); reprogramar una que todavía no ocurrió
no genera otro.

Claves de config.json (todas opcionales): interview.enabled (true), interview.per_cycle (3), interview.model
(autopilot.model o "sonnet"), interview.timeout (420).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import agent
import llm
import radar
import research

try:  # guard.py lo agrega otro paso; sin el, el texto pasa tal cual
    from guard import untrusted
except ImportError:  # pragma: no cover
    def untrusted(label: str, text: str, limit: int | None = None) -> str:
        return text if limit is None else (text or "")[:limit]

OUT = radar.ROOT / "data" / "interview"
MAX_ERRORS = 2  # intentos fallidos por oferta antes de dejarla (cada uno gasta una llamada a Claude)

PACK_SCHEMA = {
    "type": "object",
    "properties": {
        "interviewers": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "role": {"type": "string"},
            "evidence": {"type": "string", "description": "Frase del hilo donde aparece el nombre"}},
            "required": ["name", "role", "evidence"]},
            "description": "Solo personas nombradas en los mails del hilo. Vacío si no aparece ninguna."},
        "format": {"type": "string", "description": "Tipo y duración de la entrevista si el hilo lo dice (RRHH, técnica, "
                                                    "live coding...); vacío si no"},
        "likely_questions": {"type": "array", "items": {"type": "object", "properties": {
            "question": {"type": "string"},
            "why": {"type": "string", "description": "Por qué es probable en este puesto o esta ronda"},
            "example": {"type": "string", "description": "Experiencia o proyecto REAL del perfil que sirve de ejemplo"},
            "star": {"type": "object", "properties": {
                "situation": {"type": "string"}, "task": {"type": "string"},
                "action": {"type": "string"}, "result": {"type": "string"}},
                "required": ["situation", "task", "action", "result"]}},
            "required": ["question", "why", "example", "star"]}},
        "technical_topics": {"type": "array", "items": {"type": "object", "properties": {
            "topic": {"type": "string"}, "review": {"type": "string", "description": "Qué repasar, concreto"}},
            "required": ["topic", "review"]}},
        "questions_to_ask": {"type": "array", "items": {"type": "string"}},
        "salary_positioning": {"type": "string", "description": "Cómo responder si preguntan la pretensión, con los datos dados"},
        "gaps": {"type": "array", "items": {"type": "string"},
                 "description": "Lo que el puesto pide y el perfil no tiene, y cómo contestarlo con honestidad"},
    },
    "required": ["interviewers", "format", "likely_questions", "technical_topics", "questions_to_ask",
                 "salary_positioning", "gaps"],
}


def settings(cfg: dict) -> dict:
    s = {"enabled": True, "per_cycle": 3, "model": cfg.get("autopilot", {}).get("model", "sonnet"), "timeout": 420}
    s.update(cfg.get("interview") or {})
    return s


def pack_path(job: dict, round_no: int = 1) -> Path:
    suffix = f"-r{round_no}" if round_no > 1 else ""
    return OUT / f"{job['id']}-{research.slug(job.get('company', ''))}{suffix}.md"


def _packs(job_id: int) -> list[dict]:
    with radar.connect() as db:
        rows = db.execute("SELECT detail FROM events WHERE job_id=? AND kind='interview_pack' ORDER BY id", (job_id,)).fetchall()
    out = []
    for r in rows:
        try:
            out.append(json.loads(r["detail"]))
        except ValueError:
            continue
    return out


def with_body(job: dict) -> dict:
    """La oferta con el cuerpo del mail de postulación (radar.job no lo trae)."""
    with radar.connect() as db:
        row = db.execute("SELECT body FROM applications WHERE job_id=?", (job["id"],)).fetchone()
    return {**job, "body": row["body"] if row else ""}


def round_needed(job: dict) -> int:
    """Número de ronda a preparar (1, 2...) o 0 si ya hay un paquete que sirve."""
    packs = _packs(job["id"])
    if not packs:
        return 1
    last = packs[-1]
    at = job.get("interview_at") or ""
    if not (last.get("interview_at") or ""):
        return 0  # el paquete salió sin fecha y ahora llegó: es la misma ronda, no se manda otro mail
    if last.get("interview_at") == at:
        return 0
    before = radar.parse_time(last.get("interview_at") or "")
    if before and before > datetime.now(timezone.utc):
        return 0  # reprogramada antes de que ocurra: es la misma ronda
    return len(packs) + 1


# ---------- insumos ----------

def thread_text(job_id: int, limit: int = 10) -> tuple[str, str]:
    """(texto para el prompt, texto plano completo para verificar nombres). Solo el hilo real, cada mail como dato de terceros."""
    msgs = radar.thread(job_id)[-limit:]
    blocks, plain = [], []
    for m in msgs:
        who = "yo" if m["direction"] == "out" else (m["sender"] or "reclutador")
        body = (m["body"] or "")[:3000]
        blocks.append(untrusted(f"mail {m['direction']} de {who} ({m['at'][:10]})", f"De: {m['sender']}\nAsunto: {m['subject']}\n{body}"))
        plain.append(f"{m['sender']}\n{m['subject']}\n{m['body'] or ''}")
    return "\n\n".join(blocks), "\n".join(plain)


def sent_cv_text(job: dict, cfg: dict) -> str:
    """Texto del CV que se mandó: el PDF a medida (applications.cv_path, data/cv_tailored) o el CV base si no está."""
    path = Path(job.get("cv_path") or "")
    if path.is_file() and path.suffix.lower() == ".pdf":
        try:
            import pymupdf
            with pymupdf.open(path) as doc:
                return "".join(page.get_text() for page in doc)
        except Exception:
            pass
    try:
        texts = agent.cv_texts(cfg)
    except Exception:
        return ""
    name = job.get("cv_file") or ""
    for cv in cfg.get("cvs", []):
        if Path(cv["path"]).name == name:
            return texts.get(cv["id"], "")
    return next(iter(texts.values()), "")


def built_projects() -> list[dict]:
    """Proyectos propios armados por projects.py (los que se subieron bien)."""
    try:
        import projects
        return [p for p in projects._state()["built"] if p.get("ok") and p.get("repo_url")]
    except Exception:
        return []


def verified_interviewers(found: list[dict], plain: str) -> list[dict]:
    """Solo los nombres que aparecen de verdad en el hilo (todas sus palabras de 3+ letras)."""
    body = radar.normalize(plain)
    out = []
    for p in found or []:
        words = [w for w in re.findall(r"[a-z]+", radar.normalize(p.get("name", ""))) if len(w) > 2]
        if words and all(re.search(rf"\b{re.escape(w)}\b", body) for w in words):
            out.append(p)
    return out


def _salary_lines(sal: dict) -> list[str]:
    lines = []
    if sal["posted"]:
        lines.append(f"- Aviso: {sal['posted']['raw']} (≈ {sal['posted']['min_usd']}-{sal['posted']['max_usd']} USD bruto mensual)")
    if sal["market"]:
        m = sal["market"]
        lines.append(f"- Mercado: {m['raw']} (confianza {m['confidence']}). {m['notes']}".rstrip())
    if sal["expected"]:
        e = sal["expected"]
        ars = f" / {e['ars']} ARS" if e["ars"] else ""
        lines.append(f"- Tu pretensión: {e['usd']} USD{ars} bruto mensual (según {e['basis']})")
    lines.append(f"- Veredicto: {sal['verdict']}")
    return lines


def build_prompt(job: dict, cfg: dict, facts: dict | None, sal: dict, round_no: int) -> tuple[str, str]:
    thread, plain = thread_text(job["id"])
    cv = sent_cv_text(job, cfg)
    projs = "\n".join(f"- {p['name']} ({p['tech']}): {p['summary']} {p['repo_url']}" for p in built_projects()) or "(ninguno)"
    stack = ", ".join(radar.technologies(f"{job.get('title', '')} {job.get('description', '')}")) or "(no se detectó)"
    research_txt = untrusted("investigación web de la empresa", json.dumps(facts, ensure_ascii=False, indent=1)) if facts \
        else "(no hubo investigación disponible)"
    prompt = (
        f"Armá el paquete de preparación para la entrevista (ronda {round_no}) de {cfg['candidate_name']} al puesto "
        f"«{job['title']}» en {job['company']}.\n"
        "Reglas: todo ejemplo STAR sale de experiencias o proyectos REALES del perfil, el CV o la lista de proyectos; si "
        "no hay ejemplo real para una pregunta, decilo en `example` y proponé cómo contestar con honestidad. "
        "Los entrevistadores son solo personas con nombre en los mails de abajo; si no hay, lista vacía. "
        "10 a 12 preguntas probables (técnicas, de comportamiento, de motivación, de sueldo y de disponibilidad); "
        "temas técnicos según el stack del aviso, con qué repasar; 5 a 7 preguntas para hacerles, específicas de la "
        "empresa. Español rioplatense. Nada de relleno.\n\n"
        f"Stack detectado en el aviso: {stack}\n"
        f"Entrevista: {job.get('interview_at') or '(sin fecha)'} · {job.get('interview_link') or '(sin link)'}\n\n"
        "=== SALARIO ===\n" + "\n".join(_salary_lines(sal)) + "\n\n"
        "=== EMPRESA ===\n" + research_txt + "\n\n"
        "=== HILO DE MAILS ===\n" + (thread or "(sin mails)") + "\n\n"
        "=== MAIL DE POSTULACIÓN ENVIADO ===\n" + (job.get("body") or job.get("app_subject") or "(no hay)")[:3000] + "\n\n"
        "=== CV ENVIADO ===\n" + cv[:6000] + "\n\n"
        "=== PROYECTOS PROPIOS ===\n" + projs + "\n\n"
        "=== AVISO ===\n" + untrusted("aviso", job.get("description") or "", 7000))
    return prompt, plain


# ---------- armado ----------

def render(job: dict, facts: dict | None, sal: dict, pack: dict, round_no: int) -> str:
    L = [f"# Preparación: {job['title']} · {job['company']}" + (f" (ronda {round_no})" if round_no > 1 else ""), "",
         "## Logística",
         f"- Cuándo: {job.get('interview_at') or 'sin fecha todavía'}",
         f"- Link: {job.get('interview_link') or 'sin link todavía'}"]
    if pack.get("format"):
        L.append(f"- Formato: {pack['format']}")
    L += [f"- Aviso: {job.get('url', '')}", "", "## Quiénes entrevistan"]
    L += [f"- {p['name']}: {p['role'] or 'sin cargo en el mail'}" for p in pack["interviewers"]] \
        or ["- No aparecen nombres en el hilo todavía."]
    L += ["", "## La empresa"]
    if facts:
        L += [facts["company"], "", "Novedades:", *[f"- {x}" for x in facts["recent"]], "", f"Cultura: {facts['values']}",
              "", f"Equipo: {facts['team']}", "", f"Proceso: {facts['hiring_notes']}"]
        if facts.get("interviewers_hint"):
            L += ["", f"Quién suele entrevistar (de la web): {facts['interviewers_hint']}"]
    else:
        L.append("No pude investigarla esta vez.")
    L += ["", "## Lo que mandaste", f"- CV: {job.get('cv_file') or 'sin dato'}" + (f" ({job['cv_path']})" if job.get("cv_path") else ""),
          f"- Asunto: {job.get('app_subject') or 'sin dato'}", "", (job.get("body") or "").strip() or "(sin cuerpo guardado)", "",
          "## Preguntas probables"]
    for i, q in enumerate(pack["likely_questions"], 1):
        s = q["star"]
        L += ["", f"**{i}. {q['question']}**", f"Por qué: {q['why']}", f"Ejemplo: {q['example']}",
              f"- S: {s['situation']}", f"- T: {s['task']}", f"- A: {s['action']}", f"- R: {s['result']}"]
    L += ["", "## Temas técnicos a repasar", *[f"- **{t['topic']}**: {t['review']}" for t in pack["technical_topics"]]]
    if pack["gaps"]:
        L += ["", "## Huecos y cómo contestarlos", *[f"- {g}" for g in pack["gaps"]]]
    L += ["", "## Preguntas para hacerles", *[f"- {x}" for x in pack["questions_to_ask"]],
          "", "## Salario", *_salary_lines(sal), "", pack["salary_positioning"]]
    return "\n".join(L).rstrip() + "\n"


def prepare(job_id: int, cfg: dict, service=None, force: bool = False) -> Path | None:
    """Arma, guarda y manda el paquete de esa oferta. Devuelve la ruta, o None si ya había uno vigente (idempotente).
    force=True lo regenera aunque exista."""
    job = with_body(radar.job(job_id))
    round_no = round_needed(job) if not force else max(1, len(_packs(job_id)))
    if not round_no:
        return None
    s = settings(cfg)
    try:
        facts = research.company(job, cfg)
    except Exception as exc:  # el paquete sale igual, sin la ficha web
        facts = None
        agent.debug_log(job, f"preparación de entrevista: sin investigación ({exc})")
    sal = research.salary_for(job, cfg)
    prompt, plain = build_prompt(job, cfg, facts, sal, round_no)
    pack = llm.ask(agent.system_prompt(cfg), prompt, PACK_SCHEMA, model=s["model"], timeout=s["timeout"])
    pack["interviewers"] = verified_interviewers(pack.get("interviewers"), plain)
    text = render(job, facts, sal, pack, round_no)
    path = pack_path(job, round_no)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    with radar.connect() as db:
        radar.log_event(db, job_id, "interview_pack", json.dumps(
            {"path": str(path), "interview_at": job.get("interview_at") or "", "round": round_no}, ensure_ascii=False))
    agent.notify(service, cfg, f"Preparación: {job['company']} · {job['title']}" + (f" (ronda {round_no})" if round_no > 1 else ""),
                 f"{job['title']} en {job['company']} · {job.get('interview_at') or 'sin fecha'}\n"
                 f"Archivo: {path}\n\n{text[:14000]}")
    return path


def step(service, cfg: dict, report: dict) -> None:
    """Paso del ciclo: paquete para cada oferta en 'interview' que todavía no tiene uno. Ver el docstring del módulo."""
    s = settings(cfg)
    if not s["enabled"]:
        return
    with radar.connect() as db:
        ids = [r["id"] for r in db.execute("SELECT j.id FROM jobs j LEFT JOIN applications a ON a.job_id=j.id "
                                           "WHERE j.status='interview' ORDER BY a.interview_at")]
    done = 0
    now = datetime.now(timezone.utc)
    for job_id in ids:
        if done >= s["per_cycle"]:
            break
        job = radar.job(job_id)
        when = radar.parse_time(job.get("interview_at") or "")
        if not when or when <= now:
            continue  # sin fecha todavía, o ya pasó (ni paquetes de entrevistas viejas en el primer despliegue)
        if not round_needed(job):
            continue
        with radar.connect() as db:
            errors = db.execute("SELECT COUNT(*) FROM events WHERE job_id=? AND kind='interview_pack_error' AND detail LIKE ?",
                                (job_id, f"{job.get('interview_at') or ''}|%")).fetchone()[0]
        if errors >= MAX_ERRORS:
            continue
        agent.progress(f"Preparando la entrevista de {job['company']}")
        try:
            if prepare(job_id, cfg, service):
                report["interview_packs"] = report.get("interview_packs", 0) + 1
                done += 1
        except Exception as exc:
            with radar.connect() as db:
                radar.log_event(db, job_id, "interview_pack_error", f"{job.get('interview_at') or ''}|{exc}")
            report.setdefault("errors", []).append(f"preparación de entrevista {job['company']}: {exc}")
