"""Link de un mail reciente por la API de Gmail (cuenta principal de WorkWorm). Lo usa Sync/rutinas/gmail_leer.py
(login.py) en vez de leer Gmail en una pestaña de fondo, donde la lista de mails no carga (Gupy 30/11).

    python mail_link.py --desde=<epoch> --tipo=verificacion|acceso|reset --pistas=gupy,stefaninilatam [--espera=180]

Imprime el link o nada. Solo lee; no abre nada."""
from __future__ import annotations

import base64
import html as html_lib
import re
import sys
import time

import radar

QUERIES = {
    "verificacion": "(verify OR verification OR confirm OR activate OR validate OR verificar OR confirmar OR activar OR validar)",
    "acceso": ('("access link" OR "sign in" OR "log in" OR login OR "magic link" OR acceso OR acceder OR ingresar '
               'OR "iniciar sesión" OR entrar)'),
    # 13/12: reset de contraseña de una cuenta por empresa (Workday de Assurant), con el sí de Jero
    "reset": '(reset OR "forgot password" OR password OR contraseña OR restablecer)',
}
UTIL_RESET = re.compile(r"reset|password|passwd|token", re.I)
UTIL = re.compile(r"verif|confirm|activat|validat|token|registration|register|account|login|signin|magic|access", re.I)
UTIL_TEXTO = re.compile(r"verif|confirm|activ|validat|access|acceder|acceso|ingres|entrar|sign ?in|log ?in|"
                        r"iniciar sesi|my account|mi cuenta|continue|continuar", re.I)
BASURA = re.compile(r"unsubscribe|optout|opt-out|privacy|terms|preferences|support\.google|fonts\.googleapis|"
                    r"\.(png|jpe?g|gif|css)(\?|$)", re.I)


def _partes(p):
    yield p
    for c in p.get("parts", []) or []:
        yield from _partes(c)


def _cuerpo(msg) -> str:
    out = []
    for p in _partes(msg["payload"]):
        data = (p.get("body") or {}).get("data")
        if data and p.get("mimeType", "").startswith("text/"):
            out.append(base64.urlsafe_b64decode(data).decode("utf-8", "replace"))
    return "\n".join(out)


def buscar(desde: float, tipo: str, pistas: list[str]) -> str | None:
    s = radar.gmail_service()
    q = f"after:{int(desde) - 60} {QUERIES.get(tipo, QUERIES['verificacion'])}"
    ids = s.users().messages().list(userId="me", q=q, maxResults=5).execute().get("messages", [])
    pistas = [p.lower() for p in pistas if p and len(p) >= 3]
    for m in ids:
        msg = s.users().messages().get(userId="me", id=m["id"], format="full").execute()
        cuerpo = _cuerpo(msg)
        bajo = cuerpo.lower()
        remitente = next((h["value"].lower() for h in msg["payload"].get("headers", []) if h["name"] == "From"), "")
        anclas = [(html_lib.unescape(h), re.sub(r"<[^>]+>", " ", t).strip())
                  for h, t in re.findall(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', cuerpo, re.I | re.S)]
        anclas += [(u, "") for u in re.findall(r"https?://[^\s<>\"')]+", cuerpo) if "<a" not in cuerpo]
        for h, rotulo in anclas:
            util = (UTIL_RESET.search(h) or UTIL_RESET.search(rotulo)) if tipo == "reset" else \
                (UTIL.search(h) or UTIL_TEXTO.search(rotulo))
            if BASURA.search(h) or not util:
                continue
            if not pistas or any(p in h.lower() or p in bajo or p in remitente for p in pistas):
                return h
    return None


def main():
    op = dict(a[2:].split("=", 1) for a in sys.argv[1:] if a.startswith("--") and "=" in a)
    desde = float(op.get("desde", time.time() - 600))
    fin = time.time() + int(op.get("espera", 0))
    pistas = [x for x in op.get("pistas", "").split(",") if x]
    while True:
        link = buscar(desde, op.get("tipo", "verificacion"), pistas)
        if link or time.time() >= fin:
            break
        time.sleep(10)
    if link:
        print(link)


if __name__ == "__main__":
    main()
