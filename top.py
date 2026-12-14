"""Empresas top: avisos de las empresas marcadas con "top": true en config.json -> boards.

Nunca se postulan solos. Por cada aviso nuevo que pasa los filtros:
1. Investigacion (research.company, con cache de 30 dias): una sesion de Claude con solo WebSearch y WebFetch recibe
   empresa, cargo y link (no el texto del aviso) y junta que hace la empresa, novedades, cultura, salario de mercado
   y que valoran en una postulacion.
2. Borrador: una llamada sin herramientas cruza el aviso, la investigacion, el perfil y los CV y arma la carta,
   las respuestas a las preguntas tipicas, los proyectos para destacar y los huecos honestos.
3. Queda en data/top/<id>-<empresa>.md, el aviso pasa a 'top_ready' y llega un mail [WorkWorm] con el borrador.
El candidato revisa y postula a mano. Tope por ciclo en config.json -> top_companies.per_cycle.
"""

from __future__ import annotations

import json
import re

import agent
import llm
import radar
import research as research_mod

try:  # guard.py: texto de terceros marcado como dato
    from guard import untrusted
except ImportError:  # pragma: no cover
    def untrusted(label, text, limit=None):
        return text if limit is None else (text or "")[:limit]

try:
    import guard as _guard
except ImportError:  # pragma: no cover
    _guard = None

OUT = radar.ROOT / "data" / "top"


def _short(value, limit: int = 150) -> str:
    """Título o empresa de un aviso (texto de terceros) para un prompt, un asunto de mail o un log: limpio y corto."""
    text = str(value or "")
    if _guard is not None:
        text = _guard.clean(text)[0]
    return re.sub(r"\s+", " ", text).strip()[:limit]

DRAFT_SCHEMA = {
    "type": "object",
    "properties": {
        "language": {"type": "string", "enum": ["es", "en"]},
        "fit": {"type": "string", "description": "Por qué encaja y por qué no, honesto, 3 a 5 oraciones"},
        "worth_it": {"type": "boolean", "description": "false si hay un bloqueo claro (exige vivir en EEUU, 8 años, título)"},
        "blockers": {"type": "array", "items": {"type": "string"}},
        "highlights": {"type": "array", "items": {"type": "string"},
                       "description": "Experiencias y proyectos reales del perfil para destacar, cada uno con el motivo"},
        "cover_letter": {"type": "string"},
        "answers": {"type": "array", "items": {"type": "object", "properties": {
            "question": {"type": "string"}, "answer": {"type": "string"}}, "required": ["question", "answer"]}},
        "gaps": {"type": "array", "items": {"type": "string"},
                 "description": "Lo que piden y el perfil no tiene, y qué hacer (proyecto chico, curso) si vale la pena"},
    },
    "required": ["language", "fit", "worth_it", "blockers", "highlights", "cover_letter", "answers", "gaps"],
}


def settings(cfg: dict) -> dict:
    s = {"enabled": True, "per_cycle": 2, "model": "sonnet", "research_model": "sonnet", "research_timeout": 600}
    s.update(cfg.get("top_companies") or {})
    return s


def research(job: dict, s: dict, cfg: dict | None = None) -> dict:
    """Company research (web, with cache): moved to research.company; kept here for the old callers."""
    return research_mod.company(job, cfg if cfg is not None else {"top_companies": s})


def draft(job: dict, facts: dict, cfg: dict, s: dict) -> dict:
    """Tool-less call: posting + research + profile + CVs -> letter, answers, highlights and honest gaps."""
    cvs = agent.cv_texts(cfg)
    prompt = (
        "Prepará una postulación hecha a mano para una empresa que al candidato le importa mucho. No es una carta "
        "genérica: tiene que nombrar cosas concretas de la empresa y del puesto (de la investigación) y conectarlas "
        "con experiencias y proyectos reales del perfil. Nada inventado: si el perfil no lo dice, no existe.\n"
        "- cover_letter: 180 a 300 palabras, primera persona, en el idioma del aviso, sin frases de relleno "
        "(«I am excited to apply», «me apasiona»). Abrí con algo específico de la empresa o del equipo.\n"
        "- answers: respondé las preguntas que este formulario probablemente pida (por qué esta empresa, por qué "
        "este puesto, un proyecto del que estés orgulloso, más las que mencione la investigación). 80 a 150 palabras "
        "cada una.\n"
        "- Si la empresa pide no usar IA para escribir la postulación, ponelo primero en blockers.\n"
        "- worth_it=false solo si hay un bloqueo claro para el candidato según su CV y su perfil (dónde vive, "
        "años de experiencia, estudios).\n\n"
        "=== INVESTIGACIÓN ===\n" + untrusted("investigación web", json.dumps(facts, ensure_ascii=False, indent=1))
        + "\n\n" + "\n\n".join(f"=== CV {k} ===\n{v}" for k, v in cvs.items())
        + f"\n\n=== AVISO ===\nCargo: {_short(job['title'])}\nEmpresa: {_short(job['company'])}\nUbicación: {job['location']}\n"
          f"Link: {job['url']}\n\n" + untrusted("aviso", job.get("description") or "", 12000))
    return llm.ask(agent.system_prompt(cfg), prompt, DRAFT_SCHEMA, model=s["model"], timeout=420)


def render(job: dict, facts: dict, d: dict) -> str:
    lines = [f"# {_short(job['title'])} · {_short(job['company'])}", "", f"Aviso: {job['url']}", f"Ubicación: {job['location']}", "",
             "## Encaje", d["fit"], ""]
    if d["blockers"]:
        lines += ["## Bloqueos", *[f"- {x}" for x in d["blockers"]], ""]
    lines += ["## Qué destacar", *[f"- {x}" for x in d["highlights"]], "",
              "## Carta", d["cover_letter"], "", "## Respuestas"]
    for qa in d["answers"]:
        lines += ["", f"**{qa['question']}**", qa["answer"]]
    if d["gaps"]:
        lines += ["", "## Huecos", *[f"- {x}" for x in d["gaps"]]]
    lines += ["", "## La empresa", facts["company"], "", "Novedades:", *[f"- {x}" for x in facts["recent"]], "",
              f"Cultura: {facts['values']}", "", f"Equipo: {facts['team']}", "", f"Proceso: {facts['hiring_notes']}"]
    sal = facts.get("salary") or {}
    if sal.get("range_usd_month_gross"):
        lines += ["", f"Salario de mercado: {sal['range_usd_month_gross']} (confianza {sal.get('confidence', 'baja')}). "
                      f"{sal.get('source_notes', '')}"]
    if facts.get("interviewers_hint"):
        lines += ["", f"Quién suele entrevistar: {facts['interviewers_hint']}"]
    lines += ["", "Fuentes:", *[f"- {x}" for x in facts["sources"]]]
    return "\n".join(lines) + "\n"


def prepare(service, cfg: dict, report: dict) -> None:
    """Cycle step: researched drafts for new top-company offers. Sends nothing to companies."""
    s = settings(cfg)
    if not s["enabled"]:
        return
    with radar.connect() as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM jobs WHERE status='top' ORDER BY score DESC, seen_at DESC")]
    done = 0
    for row in rows:
        reason = agent.excluded(row, cfg)
        if reason:
            with radar.connect() as db:
                db.execute("UPDATE jobs SET status='skipped', updated_at=? WHERE id=?", (radar.now(), row["id"]))
                radar.log_event(db, row["id"], "status", reason)
            continue
        if done >= s["per_cycle"]:
            continue
        agent.progress(f"Empresa top: investigando {_short(row['company'])} para {_short(row['title'])}")
        try:  # a failing company must not starve the other rows
            facts = research_mod.company(row, cfg)
            d = draft(row, facts, cfg, s)
        except Exception as exc:
            agent.progress(f"Empresa top: {_short(row['company'])} falló ({type(exc).__name__}: {str(exc)[:120]})")
            continue
        OUT.mkdir(parents=True, exist_ok=True)
        path = OUT / f"{row['id']}-{re.sub(r'[^a-z0-9]+', '-', radar.normalize(row['company']))[:40]}.md"
        text = render(row, facts, d)
        path.write_text(text, encoding="utf-8")
        with radar.connect() as db:
            db.execute("UPDATE jobs SET status='top_ready', updated_at=? WHERE id=?", (radar.now(), row["id"]))
            radar.log_event(db, row["id"], "top_draft", str(path))
        flag = "" if d["worth_it"] else " (ojo: tiene bloqueos)"
        agent.notify(service, cfg, f"Empresa top: {_short(row['company'])} · {_short(row['title'])}{flag}",
                     "Borrador investigado para que postules vos. No mandé nada a la empresa.\n"
                     f"Oferta: {row['url']}\nArchivo con el detalle: {path}\n")
        report["top_drafts"] = report.get("top_drafts", 0) + 1
        done += 1
