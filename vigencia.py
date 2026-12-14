"""Vigencia de lo que espera a Jero (2026-12-09, pedido de Jero).

«La tanda de captchas tiene que tener postulaciones que sigan de pie»: cada oferta en «Requiere tu atención» guarda su
fecha límite (jobs.expires_at) y, antes de entrar a la tanda o al mail de pendientes, se fija que el aviso siga abierto.
Lo vencido o cerrado sale solo a «Descartada por el agente» con el motivo; no se le vuelve a pedir nada a Jero.

Fecha límite, en este orden:
  1. la que dice el aviso (JSON-LD validThrough) o el mail («Vence: ...», alert_action);
  2. si no hay ninguna, la primera vez que se le pidió algo a Jero + vigencia.dias_sin_fecha (14 por defecto).

Aviso cerrado: la API pública del ATS (Greenhouse, Lever, Ashby, Workday, SmartRecruiters) o la página (404/410 o un
texto de «ya no acepta postulaciones»). Ante la duda (Cloudflare, timeout) cuenta como abierto: solo la fecha lo vence.

    python vigencia.py          # muestra qué vencería, sin tocar nada
    python vigencia.py --apply  # lo aplica
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta, timezone

import requests

import radar
from radar import connect, log_event, now

CLOSED_TEXT = re.compile(
    r"no longer (accepting|available|open)|position (has been|is) (filled|closed)|job (is )?(closed|expired|not found)|"
    r"this job (posting )?(has|is) (expired|closed|no longer)|posting (has )?(expired|closed)|"
    r"(ya no|no) (acepta|recibe) (m[aá]s )?postulaciones|(oferta|aviso|b[uú]squeda) (finalizada|cerrada|vencida|expirada)|"
    r"la oferta (ya )?no (est[aá] disponible|existe)", re.I)
CHALLENGE = re.compile(r"cloudflare|just a moment|security verification|verificaci[oó]n de seguridad|captcha", re.I)
VALID_THROUGH = re.compile(r'"validThrough"\s*:\s*"([^"]+)"')
DEFAULT_DAYS = 14


def ensure_column() -> None:
    with connect() as db:
        cols = {r[1] for r in db.execute("PRAGMA table_info(jobs)")}
        if "expires_at" not in cols:
            db.execute("ALTER TABLE jobs ADD COLUMN expires_at TEXT DEFAULT ''")


def _parse(value: str) -> datetime | None:
    """ISO o 'YYYY-MM-DD HH:MM' (hora de Buenos Aires si no trae zona)."""
    value = (value or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        d = datetime.fromisoformat(value.replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        try:
            d = datetime.fromisoformat(value[:10])
        except ValueError:
            return None
        d = d.replace(hour=23, minute=59)
    if d.tzinfo is None:
        d = d.replace(tzinfo=radar.LOCAL_TZ)
    return d.astimezone(timezone.utc)


def set_deadline(job_id: int, deadline: str, only_if_sooner: bool = True) -> bool:
    """Guarda la fecha límite si se entiende; con only_if_sooner no estira una que ya vence antes."""
    d = _parse(deadline)
    if not d or not job_id:
        return False
    ensure_column()
    with connect() as db:
        row = db.execute("SELECT expires_at FROM jobs WHERE id=?", (job_id,)).fetchone()
        old = _parse(row["expires_at"]) if row else None
        if old and only_if_sooner and old <= d:
            return False
        db.execute("UPDATE jobs SET expires_at=? WHERE id=?", (d.isoformat(timespec="seconds"), job_id))
    return True


def _get(url: str, **kw):
    return requests.get(url, timeout=20, headers={"User-Agent": radar.BROWSER_UA,
                                                  "Accept-Language": "en-US,en;q=0.9,es;q=0.8"}, **kw)


def _api_check(job: dict) -> tuple[bool | None, str]:
    """True abierto, False cerrado, None no se sabe. Usa la API pública del ATS cuando el aviso es de uno."""
    url, ext, src = job.get("url") or "", job.get("external_id") or "", job.get("source") or ""
    gh = re.search(r"greenhouse\.io/([^/?#]+)/jobs/(\d+)", url)
    if src == "greenhouse" and ":" in ext:
        token, jid = ext.split(":", 1)
    elif gh:
        token, jid = gh.groups()
    else:
        token = jid = ""
    if token and jid.isdigit():
        r = _get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{jid}")
        if r.status_code == 404:
            return False, "Greenhouse dice que el aviso ya no existe"
        if r.ok:
            return True, ""
    lv = re.search(r"jobs\.lever\.co/([^/?#]+)/([0-9a-f-]{36})", url)
    if lv:
        r = _get(f"https://api.lever.co/v0/postings/{lv.group(1)}/{lv.group(2)}")
        if r.status_code == 404:
            return False, "Lever dice que el aviso ya no existe"
        if r.ok:
            return True, ""
    ab = re.search(r"jobs\.ashbyhq\.com/([^/?#]+)/([0-9a-f-]{36})", url)
    if ab:
        r = _get(f"https://api.ashbyhq.com/posting-api/job-board/{ab.group(1)}")
        if r.ok:
            ids = {j.get("id") for j in r.json().get("jobs", [])}
            return (True, "") if ab.group(2) in ids else (False, "El aviso ya no figura en el board de Ashby")
    wd = re.search(r"https://([^.]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([^/]+)(/job/[^?#]+)", url)
    if wd:
        tenant, w, site, path = wd.groups()
        r = requests.get(f"https://{tenant}.{w}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{path}", timeout=20,
                         headers={"User-Agent": radar.BROWSER_UA, "Accept": "application/json"})
        if r.status_code in (404, 410):
            return False, "Workday dice que el aviso ya no existe"
        if r.ok:
            info = r.json().get("jobPostingInfo", {})
            if info.get("canApply") is False:
                return False, "Workday ya no acepta postulaciones a este aviso"
            if info.get("endDate"):
                set_deadline(job["id"], info["endDate"])
            return True, ""
    sr = re.search(r"jobs\.smartrecruiters\.com/([^/?#]+)/(\d+)", url)
    if sr:
        r = _get(f"https://api.smartrecruiters.com/v1/companies/{sr.group(1)}/postings/{sr.group(2)}")
        if r.status_code == 404:
            return False, "SmartRecruiters dice que el aviso ya no existe"
        if r.ok:
            return (True, "") if r.json().get("active", True) else (False, "SmartRecruiters marca el aviso como inactivo")
    return None, ""


def check(job: dict) -> tuple[bool | None, str]:
    """(True abierto | False cerrado | None no se sabe, motivo)."""
    try:
        state, why = _api_check(job)
        if state is not None:
            return state, why
    except Exception:
        pass
    url = job.get("url") or ""
    if not url.startswith("http") or "linkedin.com" in url:
        return None, ""
    try:
        r = _get(url, allow_redirects=True)
    except Exception:
        return None, ""
    if r.status_code in (404, 410):
        return False, f"La página del aviso da {r.status_code}"
    text = r.text[:400_000]
    if r.status_code >= 400 or CHALLENGE.search(text[:5000]):
        return None, ""  # Cloudflare o similar: no se puede saber
    m = VALID_THROUGH.search(text)
    if m:
        set_deadline(job["id"], m.group(1))
    hit = CLOSED_TEXT.search(re.sub(r"<[^>]+>", " ", text))
    if hit:
        return False, f"La página dice «{hit.group(0)}»"
    return True, ""


def days_without_date() -> int:
    return int(radar.config().get("vigencia", {}).get("dias_sin_fecha", DEFAULT_DAYS))


def waiting_since(job: dict) -> datetime | None:
    """La primera vez que esta oferta le pidió algo a Jero."""
    with connect() as db:
        first = db.execute("""SELECT MIN(at) FROM events WHERE job_id=? AND (kind='action_alert'
                              OR (kind='status' AND detail LIKE 'Movida a «Requiere tu atención»%'))""",
                           (job["id"],)).fetchone()[0]
    return radar.parse_time(first) if first else radar.parse_time(job.get("updated_at") or "")


def from_mail(job: dict) -> bool:
    """Lo que espera a Jero salió de un mail (assessment, agenda, screening), no de un formulario del aviso."""
    with connect() as db:
        row = db.execute("SELECT channel, status FROM applications WHERE job_id=?", (job["id"],)).fetchone()
        alert = db.execute("SELECT 1 FROM events WHERE job_id=? AND kind='action_alert' AND detail NOT LIKE 'tanda%'",
                           (job["id"],)).fetchone()
    return bool(alert) and not (row and row["channel"] == "form" and row["status"] in ("not_sent", ""))


def expire(job_id: int, why: str) -> None:
    radar.set_status(job_id, "skipped", "Vencida: " + why)
    with connect() as db:
        log_event(db, job_id, "expired", why)
        try:
            db.execute("UPDATE tanda SET state='skipped', detail=?, updated_at=? WHERE job_id=?", ("Vencida: " + why, now(), job_id))
        except Exception:
            pass
    try:
        import agent
        agent.clear_hold(job_id)
    except Exception:
        pass


def still_standing(job: dict, apply: bool = True, look: bool = True) -> tuple[bool, str]:
    """¿Sigue de pie? Con apply, lo que no sale de «Tu atención» con el motivo.
    1. Fecha límite guardada (aviso o mail) pasada: vencida.
    2. El aviso está cerrado (API del ATS o la página): vencida.
    3. Sin fecha, y el aviso no se puede confirmar abierto o lo pendiente vino de un mail: vencida a los dias_sin_fecha
       de esperar a Jero (un assessment o una agenda de hace semanas ya no sirve aunque el aviso siga publicado)."""
    ensure_column()
    why = ""
    d = _parse(job.get("expires_at") or "")
    if d and d < datetime.now(timezone.utc):
        why = f"la fecha límite era el {d.astimezone(radar.LOCAL_TZ):%d/%m}"
    is_open = None
    if not why and look:
        is_open, closed_why = check(job)
        if is_open is False:
            why = closed_why
        d = _parse(job.get("expires_at") or "") or d
        with connect() as db:  # check() pudo encontrar un validThrough
            row = db.execute("SELECT expires_at FROM jobs WHERE id=?", (job["id"],)).fetchone()
        d2 = _parse(row["expires_at"]) if row else None
        if d2 and d2 < datetime.now(timezone.utc):
            why = f"la fecha límite era el {d2.astimezone(radar.LOCAL_TZ):%d/%m}"
    if not why and not d and (is_open is not True or from_mail(job)):
        since = waiting_since(job)
        days = days_without_date()
        if since and since + timedelta(days=days) < datetime.now(timezone.utc):
            why = f"te esperaba desde el {since.astimezone(radar.LOCAL_TZ):%d/%m} sin fecha límite (más de {days} días)"
    if why and apply:
        expire(job["id"], why)
    return not why, why


def sweep(apply: bool = True, look: bool = True) -> list[tuple[str, str]]:
    """Revisa todo «Requiere tu atención». Devuelve [(empresa · cargo, motivo)] de lo que venció."""
    ensure_column()
    with connect() as db:
        jobs = [dict(r) for r in db.execute("SELECT * FROM jobs WHERE status='action_needed'")]
    out = []
    for j in jobs:
        ok, why = still_standing(j, apply=apply, look=look)
        if not ok:
            out.append((f"{j['company']} · {j['title'][:60]}", why))
    return out


if __name__ == "__main__":
    gone = sweep(apply="--apply" in sys.argv, look="--sin-mirar" not in sys.argv)
    print(json.dumps(gone, ensure_ascii=False, indent=1))
    print(f"{len(gone)} vencidas" + ("" if "--apply" in sys.argv else " (sin aplicar)"))
