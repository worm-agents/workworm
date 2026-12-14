"""Brechas de tecnologías: qué piden las ofertas que el perfil no tiene, ordenado por frecuencia x score.

analyze(cfg, days=60) -> dict
    Junta las tecnologías de las ofertas vistas en los últimos `days` días (radar.technologies sobre título y aviso,
    más lo que tailor.py agregó a los CV en applications.added_skills, que es lo que el aviso pedía y el CV base no
    tenía), se queda con las que ni el perfil ni los CV nombran, y las rankea por la suma de scores (frecuencia x score;
    las ofertas con las que ya se postuló o avanzaron pesan el doble). Cada brecha trae su decisión:
      "proyecto": se puede armar un prototipo local y gratis (lo consume projects.py, ver next_projects);
      "estudiar": conceptos, nubes pagas y herramientas de licencia, con un plan corto;
      "cubierta": ya hay un proyecto armado para esa tecnología (projects.existing).
next_projects(cfg, n) -> list[str]
    Los n nombres de tecnología más rankeados con decisión «proyecto» y sin proyecto armado, ya limpios
    (projects.clean): es la entrada de projects.build(tech, cfg). No hace falta tocar projects.py: build_next() la usa.
build_next(cfg, n=1) -> list[dict]
    Llama a projects.build() para esas tecnologías (respeta projects.enabled, el tope diario y que no se arme dos veces).
write_report(result, path) / step(service, cfg, report)
    Escribe data/upskill.md (tabla tipo mapa de calor + plan de estudio) y, una vez por semana, arma el proyecto de la
    brecha número uno y manda un aviso corto.

Donde engancharlo en agent.py: run(), en la lista `steps`, antes de ("recordatorios", followups):
    ("brechas de tecnologías", upskill.step)      # y su label en `labels`
Corre una vez cada upskill.every_days (guarda la fecha en data/upskill_state.json), así que puede ir en todos los ciclos.
Opcional: agent.SECTIONS ("upskill", "Qué te falta aprender", re.compile(r"^Brechas", re.I)).

Claves de config.json (opcionales): upskill.enabled (true), upskill.days (60), upskill.every_days (7),
upskill.top (10 brechas en el informe), upskill.build_projects (true; igual lo frena projects.enabled),
upskill.llm_plans (true: una llamada para los planes de estudio; si falla queda el plan genérico).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import llm
import radar

OUT = radar.ROOT / "data" / "upskill.md"
STATE = radar.ROOT / "data" / "upskill_state.json"
ACTIVE_WEIGHT = 2  # una oferta con la que ya se avanzó pesa el doble
PROGRESSED = ("applied", "conversation", "action_needed", "interview", "offer", "rejected")
# Lo que no se arma como prototipo gratis y local: conceptos, nubes, herramientas con licencia o cuenta paga.
STUDY_ONLY = {"etl", "elt", "data lake", "data warehouse", "lakehouse", "ci/cd", "git", "aws", "azure", "gcp",
              "google cloud", "azure data factory", "synapse", "fabric", "kubernetes", "power bi", "tableau", "looker",
              "snowflake", "databricks", "redshift", "bigquery", "glue", "lambda", "s3", "delta lake", "sql server",
              "fivetran"}
CATEGORY = {"etl": "concepto", "elt": "concepto", "data lake": "concepto", "data warehouse": "concepto",
            "lakehouse": "concepto", "ci/cd": "práctica", "git": "práctica"}

PLAN_SCHEMA = {
    "type": "object",
    "properties": {"plans": {"type": "array", "items": {"type": "object", "properties": {
        "tech": {"type": "string"},
        "plan": {"type": "string", "description": "Plan de 2 semanas en 3 a 4 pasos concretos, con recurso oficial gratuito"}},
        "required": ["tech", "plan"]}}},
    "required": ["plans"],
}


def settings(cfg: dict) -> dict:
    s = {"enabled": True, "days": 60, "every_days": 7, "top": 10, "build_projects": True, "llm_plans": True}
    s.update(cfg.get("upskill") or {})
    return s


def _body(text: str) -> str:
    return " " + radar.normalize(text) + " "


def has_tech(body: str, tech: str) -> bool:
    """La tecnología figura en el texto ya normalizado (todas sus palabras significativas, con límites de palabra)."""
    words = [w for w in re.findall(r"[a-z0-9+#./]+", radar.normalize(tech)) if len(w) > 1 and w not in ("and", "the", "con")]
    return bool(words) and all(re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", body) for w in words)


def known_text(cfg: dict) -> str:
    """Perfil + CV configurados, en un solo texto."""
    import agent
    parts = [agent.profile(cfg)]
    try:
        parts += list(agent.cv_texts(cfg).values())
    except Exception:
        pass
    return "\n".join(parts)


def default_plan(tech: str, category: str = "") -> str:
    if category in ("concepto", "práctica"):
        return (f"1) Leer una guía de referencia de {tech} y anotar los términos que aparecen en las ofertas. "
                f"2) Reconocerlo en un proyecto propio que ya tengas y sumarlo al README. "
                f"3) Preparar dos respuestas de entrevista con ejemplos propios.")
    return (f"1) Hacer el tutorial oficial de {tech} (capa gratuita). 2) Repetir un ejercicio chico con datos propios. "
            f"3) Anotarlo en el perfil solo cuando lo hayas usado de verdad.")


def analyze(cfg: dict, days: int = 60, known: str | None = None) -> dict:
    """Ranking de brechas. `known` reemplaza el texto del perfil y los CV (para pruebas)."""
    import projects
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    with radar.connect() as db:
        rows = [dict(r) for r in db.execute(
            """SELECT j.id, j.title, j.company, j.description, j.score, j.status, COALESCE(a.added_skills, '') AS added_skills
               FROM jobs j LEFT JOIN applications a ON a.job_id = j.id
               WHERE j.seen_at >= ? AND j.score > 0 AND j.status NOT IN ('discarded')""", (since,))]
    body = _body(known if known is not None else known_text(cfg))
    gaps: dict[str, dict] = {}
    for r in rows:
        techs = set(radar.technologies(f"{r['title']} {r['description']}"))
        techs |= {radar.normalize(t) for t in re.split(r"[,;]", r["added_skills"]) if t.strip()}
        weight = r["score"] * (ACTIVE_WEIGHT if r["status"] in PROGRESSED else 1)
        for t in techs:
            if has_tech(body, t):
                continue
            g = gaps.setdefault(t, {"tech": t, "jobs": 0, "score_sum": 0, "weight": 0, "companies": []})
            g["jobs"] += 1
            g["score_sum"] += r["score"]
            g["weight"] += weight
            if r["company"] and r["company"] not in g["companies"]:
                g["companies"].append(r["company"])
    ranked = sorted(gaps.values(), key=lambda g: (-g["weight"], -g["jobs"], g["tech"]))
    for g in ranked:
        g["companies"] = g["companies"][:3]
        g["avg_score"] = round(g["score_sum"] / g["jobs"])
        g["category"] = CATEGORY.get(g["tech"], "tecnología")
        if projects.existing(g["tech"]):
            g["decision"] = "cubierta"
        elif g["tech"] in STUDY_ONLY or not projects.clean(g["tech"]):
            g["decision"] = "estudiar"
        else:
            g["decision"] = "proyecto"
        g["plan"] = default_plan(g["tech"], g["category"]) if g["decision"] == "estudiar" else ""
    return {"days": days, "jobs": len(rows), "generated": radar.now(), "gaps": ranked}


FAIL_COOLDOWN_DAYS = 28  # una tecnología cuyo proyecto no salió no se reintenta antes de 4 semanas
BUILD_EVERY_DAYS = 7     # upskill arma como mucho un proyecto por semana


def _state() -> dict:
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(**changes) -> None:
    """Suma `changes` al estado sin perder lo que ya había (last_run, fallas, último armado)."""
    state = _state()
    state.update(changes)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def _recent(value: str, days: float) -> bool:
    at = radar.parse_time(value or "")
    return bool(at) and datetime.now(timezone.utc) - at < timedelta(days=days)


def failed_techs() -> set[str]:
    """Tecnologías cuyo armado falló hace menos de 4 semanas."""
    return {f["tech"].lower() for f in _state().get("failed_builds", []) if _recent(f.get("at", ""), FAIL_COOLDOWN_DAYS)}


def _record_failure(tech: str) -> None:
    keep = [f for f in _state().get("failed_builds", []) if _recent(f.get("at", ""), FAIL_COOLDOWN_DAYS)
            and f.get("tech", "").lower() != tech.lower()]
    _save(failed_builds=keep + [{"tech": tech, "at": radar.now()}])


def next_projects(cfg: dict, n: int = 1, result: dict | None = None) -> list[str]:
    """Tecnologías para armar como proyecto, de mayor a menor peso, sin las que fallaron hace poco.
    Entrada de projects.build()."""
    import projects
    result = result or analyze(cfg, settings(cfg)["days"])
    skip = failed_techs()
    out = []
    for g in result["gaps"]:
        if g["decision"] == "proyecto" and (tech := projects.clean(g["tech"])) and tech not in out \
                and tech.lower() not in skip:
            out.append(tech)
        if len(out) >= n:
            break
    return out


def build_next(cfg: dict, n: int = 1, result: dict | None = None) -> list[dict]:
    """Arma los proyectos de next_projects() con projects.build. Solo llama a build si el tope diario de projects lo
    permite y no armó otro hace menos de una semana; anota las fallas (tecnología y fecha) para no reintentarlas."""
    import projects
    built = []
    if _recent(_state().get("last_build_at", ""), BUILD_EVERY_DAYS):
        return built
    if projects.built_today() >= projects.settings(cfg)["max_per_day"]:
        return built
    for tech in next_projects(cfg, min(n, 1), result):
        started, previous = radar.now(), _state().get("last_build_at", "")
        _save(last_build_at=started)  # antes de armar: si el proceso se cae a mitad, no se reintenta cada hora
        try:
            record = projects.build(tech, cfg)
        except Exception as exc:  # una falla de proyecto nunca frena el ciclo
            _record_failure(tech)
            with radar.connect() as db:
                radar.log_event(db, None, "project_error", f"Brecha {tech}: {exc}")
            continue
        if not record:
            ran = any(p["tech"].lower() == tech.lower() and p.get("at", "") >= started
                      for p in projects._state().get("built", []))
            if ran:
                _record_failure(tech)
            else:  # projects.build ni lo intentó (apagado, sin claude): no cuenta como armado ni como falla
                _save(last_build_at=previous)
            continue
        if record:
            built.append(record)
            with radar.connect() as db:
                radar.log_event(db, None, "project_built", f"Proyecto en {tech} por brecha recurrente: {record['repo_url']}")
    return built


def heat(weight: int, top: int, width: int = 10) -> str:
    filled = max(1, round(width * weight / top)) if top else 0
    return "█" * filled + "░" * (width - filled)


def render(result: dict, top: int = 10) -> str:
    gaps = result["gaps"][:top]
    peak = gaps[0]["weight"] if gaps else 0
    L = [f"# Brechas de tecnologías (últimos {result['days']} días)", "",
         f"Generado {result['generated'][:10]} sobre {result['jobs']} ofertas con score. "
         "Peso = suma de scores de las ofertas que la piden (x2 si avanzaste con esa oferta).", ""]
    if not gaps:
        return "\n".join(L + ["Sin brechas: el perfil nombra todo lo que piden las ofertas."]) + "\n"
    L += ["| Tecnología | Mapa | Ofertas | Score medio | Decisión | Algunas empresas |", "|---|---|---|---|---|---|"]
    for g in gaps:
        L.append(f"| {g['tech']} | {heat(g['weight'], peak)} | {g['jobs']} | {g['avg_score']} | {g['decision']} | "
                 f"{', '.join(g['companies'])} |")
    projs = [g for g in gaps if g["decision"] == "proyecto"]
    study = [g for g in gaps if g["decision"] == "estudiar"]
    if projs:
        L += ["", "## Para armar como proyecto (lo hace el agente, uno por semana)"]
        L += [f"- {g['tech']}: {g['jobs']} ofertas" for g in projs]
    if study:
        L += ["", "## Para estudiar"]
        L += [f"- **{g['tech']}** ({g['category']}): {g['plan']}" for g in study]
    return "\n".join(L) + "\n"


def llm_plans(cfg: dict, gaps: list[dict]) -> None:
    """Un plan concreto por cada brecha de estudio (una sola llamada). Si falla, queda el plan genérico."""
    import agent
    study = [g for g in gaps if g["decision"] == "estudiar"][:6]
    if not study:
        return
    prompt = ("Para cada tecnología armá un plan de estudio de 2 semanas, concreto, con recursos oficiales y gratuitos, "
              "para alguien con experiencia en datos y desarrollo full stack. Sin humo.\n"
              + "\n".join(f"- {g['tech']} ({g['category']}); la piden {g['jobs']} ofertas" for g in study))
    out = llm.ask(agent.system_prompt(cfg), prompt, PLAN_SCHEMA, model=cfg.get("autopilot", {}).get("model", "sonnet"))
    by = {p["tech"].lower(): p["plan"] for p in out.get("plans", []) if p.get("plan")}
    for g in study:
        g["plan"] = by.get(g["tech"].lower(), g["plan"])


def write_report(result: dict, path: Path | None = None, top: int = 10) -> Path:
    path = path or OUT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(result, top), encoding="utf-8")
    return path


def _last_run() -> datetime | None:
    try:
        return radar.parse_time(json.loads(STATE.read_text(encoding="utf-8")).get("last_run", ""))
    except (OSError, ValueError, AttributeError):
        return None


def due(cfg: dict) -> bool:
    last = _last_run()
    return not last or datetime.now(timezone.utc) - last >= timedelta(days=settings(cfg)["every_days"])


def step(service, cfg: dict, report: dict) -> None:
    """Paso del ciclo, una vez por semana: informe data/upskill.md, un proyecto de la brecha número uno y un aviso corto."""
    import agent
    s = settings(cfg)
    if not s["enabled"] or not due(cfg):
        return
    result = analyze(cfg, s["days"])
    if s["llm_plans"]:
        try:
            llm_plans(cfg, result["gaps"])
        except Exception as exc:
            agent.debug_log(None, f"upskill: planes de estudio sin LLM ({exc})")
    path = write_report(result, OUT, s["top"])
    built = build_next(cfg, 1, result) if s["build_projects"] else []
    report["upskill"] = len(result["gaps"])
    if result["gaps"]:
        top = ", ".join(f"{g['tech']} ({g['jobs']})" for g in result["gaps"][:5])
        extra = f"\nProyecto nuevo: {built[0]['repo_url']}" if built else ""
        agent.notify(service, cfg, "Brechas de tecnologías de la semana",
                     f"Lo que más piden las ofertas y no figura en tu perfil: {top}.{extra}\nDetalle: {path}")
    _save(last_run=radar.now(), gaps=len(result["gaps"]))  # al final: si algo se cayó antes, reintenta en el próximo ciclo
