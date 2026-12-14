"""Disponibilidad para entrevistas: reglas de la nota del vault + calendarios en vivo. Nunca adivina."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import radar

DEFAULT_NOTE = "~/Vault/Docs/Disponibilidad de Jero.md"
DEFAULT_ZONE = "America/Argentina/Buenos_Aires"
STEP_MIN = 30  # los inicios candidatos van cada 30 minutos
DAY_KEYS = {"lun": 0, "mar": 1, "mie": 2, "jue": 3, "vie": 4, "sab": 5, "dom": 6}
DAY_ES = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
DAY_EN = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTH_EN = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
INTERVIEW_WORDS = ("entrevista", "interview")


def fold(text: str) -> str:
    """Minúsculas y sin acentos, para comparar títulos."""
    text = unicodedata.normalize("NFD", str(text or "").lower())
    return "".join(c for c in text if unicodedata.category(c) != "Mn")


def _note_path(cfg: dict | None = None) -> Path:
    try:
        cfg = cfg if cfg is not None else radar.config()
    except Exception:
        cfg = {}
    return Path((cfg.get("scheduling") or {}).get("availability_note") or DEFAULT_NOTE).expanduser()


def load_rules(path: Path | str | None = None) -> tuple[dict | None, str]:
    """Reglas del primer bloque ```yaml de la nota. (None, motivo) si no se pueden leer."""
    note = Path(path).expanduser() if path else _note_path()
    if not note.is_file():
        return None, f"no existe la nota de disponibilidad ({note})"
    try:
        import yaml
        block = re.search(r"```ya?ml\s*\n(.*?)```", note.read_text(encoding="utf-8"), re.S)
        if not block:
            return None, "la nota de disponibilidad no tiene un bloque yaml"
        rules = yaml.safe_load(block.group(1))
    except Exception as exc:
        return None, f"no pude leer la nota de disponibilidad: {exc}"
    if not isinstance(rules, dict) or not isinstance(rules.get("entrevistas"), dict):
        return None, "la nota de disponibilidad no define «entrevistas»"
    return rules, ""


def _jero_bin() -> str:
    return shutil.which("jero") or str(Path.home() / ".local" / "bin" / "jero")


def load_events(start: date, end: date) -> tuple[list[dict] | None, str]:
    """Eventos de ambos calendarios con `jero cal list`. (None, motivo) si falla."""
    try:
        out = subprocess.run([_jero_bin(), "cal", "list", "--from", start.isoformat(), "--to", end.isoformat(), "--json"],
                             capture_output=True, text=True, timeout=60)
        if out.returncode != 0:
            return None, f"no pude leer el calendario: {(out.stderr or out.stdout).strip()[:150]}"
        data = json.loads(out.stdout)
        return (data if isinstance(data, list) else []), ""
    except Exception as exc:
        return None, f"no pude leer el calendario: {type(exc).__name__}: {str(exc)[:150]}"


# ---------- piezas puras ----------

def _zone(rules: dict) -> ZoneInfo:
    return ZoneInfo(rules.get("zona") or DEFAULT_ZONE)


def _hm(value) -> tuple[int, int]:
    """'09:00' -> (9, 0). YAML 1.1 lee 09:00 sin comillas como minutos: se acepta también."""
    if isinstance(value, int):
        return divmod(value, 60)
    hours, minutes = str(value).strip().split(":")[:2]
    return int(hours), int(minutes)


def _to_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _days(keys) -> set[int]:
    return {DAY_KEYS[fold(k)[:3]] for k in (keys or []) if fold(k)[:3] in DAY_KEYS}


def _at(day: date, hm: tuple[int, int], zone: ZoneInfo) -> datetime:
    return datetime(day.year, day.month, day.day, hm[0], hm[1], tzinfo=zone)


def _event_span(ev: dict, zone: ZoneInfo):
    """('allday', fecha_ini, fecha_fin_exclusiva) o ('timed', inicio, fin). None si no se entiende."""
    start, end = str(ev.get("start") or ""), str(ev.get("end") or "")
    try:
        if len(start) == 10:
            return "allday", date.fromisoformat(start), date.fromisoformat(end[:10]) if end else date.fromisoformat(start) + timedelta(days=1)
        s = datetime.fromisoformat(start.replace("Z", "+00:00"))
        e = datetime.fromisoformat(end.replace("Z", "+00:00")) if end else s + timedelta(hours=1)
        s = s.astimezone(zone) if s.tzinfo else s.replace(tzinfo=zone)
        e = e.astimezone(zone) if e.tzinfo else e.replace(tzinfo=zone)
        return "timed", s, e
    except ValueError:
        return None


def _context(rules: dict, events: list[dict]) -> dict:
    """Intervalos ocupados (con margen), días bloqueados y entrevistas por día."""
    zone = _zone(rules)
    margin = timedelta(minutes=int(rules["entrevistas"].get("margen_min", 0)))
    busy: list[tuple[datetime, datetime]] = []
    blocked: set[date] = set()
    per_day: dict[date, int] = {}
    all_day_terms = [fold(t) for t in rules.get("todo_el_dia_bloquea") or []]
    before = [([fold(t) for t in (r.get("titulo_contiene") or [])], timedelta(minutes=int(r.get("minutos", 0))))
              for r in rules.get("antes_de_eventos") or []]
    for item in rules.get("fechas_bloqueadas") or []:
        try:
            first, last = _to_date(item["desde"]), _to_date(item.get("hasta") or item["desde"])
        except (KeyError, ValueError):
            continue
        for n in range((last - first).days + 1):
            blocked.add(first + timedelta(days=n))
    for ev in events or []:
        span = _event_span(ev, zone)
        if not span:
            continue
        title = fold(ev.get("title"))
        if span[0] == "allday":
            if any(t and t in title for t in all_day_terms):
                for n in range((span[2] - span[1]).days):
                    blocked.add(span[1] + timedelta(days=n))
            continue
        start, end = span[1], span[2]
        busy.append((start - margin, end + margin))
        for terms, minutes in before:  # traslado a la facultad: los N minutos antes del evento
            if any(t and t in title for t in terms):
                busy.append((start - minutes - margin, start))
        if any(w in title for w in INTERVIEW_WORDS):
            per_day[start.date()] = per_day.get(start.date(), 0) + 1
    return {"zone": zone, "busy": busy, "blocked": blocked, "per_day": per_day, "margin": margin}


def _why_not(start: datetime, minutes: int, rules: dict, ctx: dict, now: datetime) -> str:
    """Motivo por el que no se puede arrancar una entrevista a `start`, o ''."""
    zone, ent = ctx["zone"], rules["entrevistas"]
    start = start.astimezone(zone) if start.tzinfo else start.replace(tzinfo=zone)
    end = start + timedelta(minutes=minutes)
    day = start.date()
    if start.weekday() not in _days(ent.get("dias")):
        return f"{DAY_ES[start.weekday()]} no atiendo entrevistas"
    if start < _at(day, _hm(ent["desde"]), zone) or end > _at(day, _hm(ent["hasta"]), zone):
        return f"fuera del horario de entrevistas ({ent['desde']} a {ent['hasta']})"
    if day in ctx["blocked"]:
        return "día bloqueado"
    for block in rules.get("bloques_fijos") or []:
        if start.weekday() in _days(block.get("dias")):
            lo = _at(day, _hm(block["desde"]), zone) - ctx["margin"]
            hi = _at(day, _hm(block["hasta"]), zone) + ctx["margin"]
            if start < hi and end > lo:
                return "se pisa con un bloque fijo" + (f" ({block['motivo']})" if block.get("motivo") else "")
    if start < now + timedelta(hours=float(ent.get("aviso_minimo_horas", 0))):
        return f"falta menos de {ent.get('aviso_minimo_horas', 0)} h de aviso"
    for lo, hi in ctx["busy"]:
        if start < hi and end > lo:
            return "se pisa con otro evento del calendario"
    if ctx["per_day"].get(day, 0) >= int(ent.get("max_por_dia", 99)):
        return "ya hay el máximo de entrevistas ese día"
    return ""


def _load(rules, events, now, first: date, last: date):
    """Reglas, eventos y ahora, con el motivo si algo no se pudo leer."""
    if rules is None:
        rules, why = load_rules()
        if rules is None:
            return None, None, None, why
    if events is None:
        events, why = load_events(first - timedelta(days=1), last + timedelta(days=1))
        if events is None:
            return None, None, None, why
    zone = _zone(rules)
    now = now.astimezone(zone) if now else datetime.now(zone)
    return rules, events, now, ""


def slots_or_reason(days: int = 10, now: datetime | None = None, rules: dict | None = None,
                    events: list[dict] | None = None) -> tuple[list[tuple[datetime, datetime]], str]:
    """Horarios libres y, si no se pudo calcular, el motivo (nunca se adivina)."""
    today = (now or datetime.now(ZoneInfo(DEFAULT_ZONE))).date()
    rules, events, now, why = _load(rules, events, now, today, today + timedelta(days=days))
    if rules is None:
        return [], why
    ctx = _context(rules, events)
    ent = rules["entrevistas"]
    minutes = int(ent.get("duracion_min", 45))
    zone = ctx["zone"]
    slots = []
    for n in range(days + 1):
        day = now.date() + timedelta(days=n)
        cursor, limit = _at(day, _hm(ent["desde"]), zone), _at(day, _hm(ent["hasta"]), zone)
        while cursor + timedelta(minutes=minutes) <= limit:
            if not _why_not(cursor, minutes, rules, ctx, now):
                slots.append((cursor, cursor + timedelta(minutes=minutes)))
            cursor += timedelta(minutes=STEP_MIN)
    return slots, ""


def free_slots(days: int = 10, now: datetime | None = None, rules: dict | None = None,
               events: list[dict] | None = None) -> list[tuple[datetime, datetime]]:
    return slots_or_reason(days, now, rules, events)[0]


def is_free(start: datetime, minutes: int | None = None, now: datetime | None = None, rules: dict | None = None,
            events: list[dict] | None = None) -> tuple[bool, str]:
    """(libre, motivo). Si no se puede leer la nota o el calendario: (False, motivo)."""
    rules, events, now, why = _load(rules, events, now, start.date(), start.date())
    if rules is None:
        return False, why
    minutes = int(minutes or rules["entrevistas"].get("duracion_min", 45))
    reason = _why_not(start, minutes, rules, _context(rules, events), now)
    return (not reason), reason


# ---------- texto ----------

def _spread(slots: list[tuple[datetime, datetime]], count: int = 4) -> list[tuple[datetime, datetime]]:
    """3 o 4 opciones en días distintos, alternando mañana y tarde."""
    by_day: dict[date, list] = {}
    for slot in slots:
        by_day.setdefault(slot[0].date(), []).append(slot)
    chosen = []
    for i, day in enumerate(list(by_day)[:count]):
        target = 10 if i % 2 == 0 else 15
        chosen.append(min(by_day[day], key=lambda s: abs(s[0].hour + s[0].minute / 60 - target)))
    for day in list(by_day)[:count]:  # pocos días: se completa hasta 3 con un segundo horario del mismo día
        if len(chosen) >= 3:
            break
        extra = [s for s in by_day[day] if s not in chosen]
        if extra:
            chosen.append(extra[-1])
    return sorted(chosen)


def slots_text(slots: list[tuple[datetime, datetime]], lang: str = "es") -> str:
    """3 a 4 opciones para ofrecer, con la zona horaria explícita."""
    options = _spread(slots)
    if not options:
        return ""
    if lang == "en":
        lines = ["Options (Argentina time, ART / UTC-3):"]
        lines += [f"- {DAY_EN[s.weekday()]} {MONTH_EN[s.month - 1]} {s.day}, {s:%H:%M} to {e:%H:%M} (ART, UTC-3)"
                  for s, e in options]
    else:
        lines = ["Opciones (hora de Argentina, ART / UTC-3):"]
        lines += [f"- {DAY_ES[s.weekday()]} {s:%d/%m}, de {s:%H:%M} a {e:%H:%M} hs (ART, UTC-3)" for s, e in options]
    return "\n".join(lines)


def slots_summary(slots: list[tuple[datetime, datetime]]) -> str:
    """Todos los inicios posibles, compactados por día, para el prompt del modelo."""
    if not slots:
        return ""
    lines, by_day = [], {}
    for s, e in slots:
        by_day.setdefault(s.date(), []).append(s)
    minutes = int((slots[0][1] - slots[0][0]).total_seconds() // 60)
    for day, starts in by_day.items():
        ranges, first, prev = [], starts[0], starts[0]
        for s in starts[1:] + [None]:
            if s is None or s - prev > timedelta(minutes=STEP_MIN):
                ranges.append(f"{first:%H:%M}" if first == prev else f"{first:%H:%M} a {prev:%H:%M}")
                first = s
            prev = s if s else prev
        lines.append(f"{DAY_ES[day.weekday()]} {day:%d/%m}: inicios {', '.join(ranges)}")
    return f"Cada entrevista dura {minutes} min; estos son los horarios de inicio libres (hora ART, UTC-3):\n" + "\n".join(lines)
