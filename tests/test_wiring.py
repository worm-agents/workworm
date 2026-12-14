"""Cableado de los módulos nuevos: pasos del ciclo en agent.run(), estados nuevos, resolve_redirects y app.py.
Sin red, sin Claude y con una base temporal (reusa el Base de test_features)."""

import base64
import inspect
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

try:
    import test_features as tf
except ImportError:  # python -m unittest tests.test_wiring
    from tests import test_features as tf

import agent
import followup
import interview
import radar
import upskill


def response(status=200, location=None):
    r = MagicMock()
    r.status_code = status
    r.headers = {"Location": location} if location else {}
    return r


class CycleStepsTests(tf.Base):
    CYCLE_FUNCS = ("track", "verify_emails", "detect_manual_applications", "auto_apply", "_top_drafts", "_video_scripts",
                   "followups", "auto_assist", "remind_pending", "send_digest", "tidy_screen")

    def run_cycle(self, **failing):
        """agent.run() con todo lo demás reemplazado por grabadores. failing = {nombre: Exception} para los pasos nuevos."""
        calls = []
        cfg = {**self.cfg, "autopilot": {**self.cfg["autopilot"], "enabled": True, "apply_hours": [0, 24],
                                         "reply_hours": [0, 24]}}

        def recorder(name):
            def fn(*args, **kwargs):
                calls.append(name)
                if name in failing:
                    raise failing[name]
            return fn

        patches = [patch.object(agent, "LOCK", self.root / "agent.lock"), patch.object(agent, "PROGRESS", self.root / "p.json"),
                   patch.object(radar, "config", return_value=cfg), patch.object(agent, "collect_due", return_value=False),
                   patch.object(agent, "missing_cvs", return_value=[]), patch.object(agent, "apply_exclusions", return_value=0),
                   patch.object(agent, "triage_manual", return_value=0), patch.object(agent, "queue_size", return_value=0),
                   patch.object(agent, "tanda_active", return_value=False), patch.object(agent.vigencia, "sweep", return_value=[]),
                   patch.object(radar, "gmail_service", return_value=MagicMock()),
                   patch.object(radar, "gmail_can_modify", return_value=False),
                   patch("linkedin_bot.resolve", side_effect=lambda *a, **k: calls.append("linkedin"))]
        patches += [patch.object(agent, n, side_effect=recorder(n)) for n in self.CYCLE_FUNCS]
        patches += [patch.object(interview, "step", side_effect=recorder("interview")),
                    patch.object(upskill, "step", side_effect=recorder("upskill"))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return agent.run(), calls

    def test_new_steps_are_in_the_cycle_in_order(self):
        report, calls = self.run_cycle()
        self.assertEqual(report["errors"], [])
        self.assertEqual(calls.index("interview"), calls.index("track") + 1)
        self.assertLess(calls.index("upskill"), calls.index("followups"))
        self.assertLess(calls.index("upskill"), calls.index("remind_pending"))

    def check_failure(self, name, label):
        report, calls = self.run_cycle(**{name: RuntimeError("boom")})
        self.assertTrue(any(label in e and "boom" in e for e in report["errors"]), report["errors"])
        for later in ("followups", "auto_assist", "remind_pending"):  # lo que va después sigue corriendo
            self.assertIn(later, calls)
        self.assertIn("finished", report)

    def test_interview_step_failing_does_not_break_the_cycle(self):
        self.check_failure("interview", "preparación de entrevistas")

    def test_upskill_step_failing_does_not_break_the_cycle(self):
        self.check_failure("upskill", "brechas de tecnologías")

    def test_followups_step_failing_does_not_break_the_cycle(self):
        self.check_failure("followups", "recordatorios")

    def test_followups_delegates_to_followup_step(self):
        with patch.object(followup, "step") as step:
            agent.followups("svc", {"x": 1}, {"r": 1})
        step.assert_called_once_with("svc", {"x": 1}, {"r": 1})

    def test_digest_sections_for_new_notices(self):
        keys = {k: rx for k, _, rx in agent.SECTIONS}
        self.assertTrue(keys["prep"].search("Preparación: Acme"))
        self.assertTrue(keys["gaps"].search("Brechas de tecnologías de la semana"))
        self.assertFalse(agent.URGENT_SUBJECT.search("Preparación: Acme"))


class NewStatusTests(tf.Base):
    def test_statuses_and_pipeline(self):
        names = list(radar.STATUSES)
        for key, label in followup.NEW_STATUSES.items():
            self.assertEqual(radar.STATUSES[key], label)
            self.assertIn(key, radar.PIPELINE)
            self.assertIn(key, radar.CLOSED)
            self.assertNotIn(key, agent.ACTIVE)
            self.assertGreater(names.index(key), names.index("rejected"))
        self.assertEqual([k for k in radar.PIPELINE if k in followup.NEW_STATUSES], list(followup.NEW_STATUSES))

    def test_closed_statuses_get_no_followups_and_no_auto_apply(self):
        ids = {key: self.add_job(company=f"Co{key}", status=key, sent_days=30) for key in followup.NEW_STATUSES}
        self.assertEqual({r["id"] for r in followup.due(self.cfg)}, set())
        self.assertEqual(followup.stale_candidates(self.cfg, 1), [])
        with radar.connect() as db:
            for jid in ids.values():
                db.execute("UPDATE jobs SET description='Python SQL' WHERE id=?", (jid,))
        self.assertEqual(agent.queue_size(), 0)
        service = MagicMock()
        with patch.object(agent, "send") as send:
            followup.step(service, self.cfg, {"followups": 0, "errors": []})
        send.assert_not_called()
        for key, jid in ids.items():
            self.assertEqual(radar.job(jid)["status"], key)

    def test_pipeline_listing_includes_closed_statuses(self):
        jid = self.add_job(status="hired", sent_days=30)
        self.assertIn(jid, [j["id"] for j in radar.jobs("pipeline")])

    def test_set_status_accepts_the_new_ones(self):
        jid = self.add_job(status="offer", sent_days=5)
        for key in ("withdrawn", "offer_declined", "hired"):
            radar.set_status(jid, key, "Marcada a mano")
            self.assertEqual(radar.job(jid)["status"], key)

    def test_stale_job_becomes_no_response_via_followup_step(self):
        old = self.add_job(company="Vieja", status="applied", sent_days=90)
        fresh = self.add_job(company="Nueva", status="applied", sent_days=3)
        cfg = {**self.cfg, "autopilot": {**self.cfg["autopilot"], "followups": False}}
        report = {"followups": 0, "errors": []}
        followup.step(MagicMock(), cfg, report)
        self.assertEqual(radar.job(old)["status"], "no_response")
        self.assertEqual(radar.job(fresh)["status"], "applied")
        self.assertEqual(report["no_response"], 1)

    def test_block_link_leaves_closed_offers_alone(self):
        jid = self.add_job(status="hired", sent_days=30)
        agent.block_link(radar.job(jid), "https://evil.example.org/x", "prueba")
        self.assertEqual(radar.job(jid)["status"], "hired")


class ResolveRedirectsTests(unittest.TestCase):
    DNS = {"url.sendgrid.net": "167.89.1.1", "boards.greenhouse.io": "52.1.1.1", "evil.example.org": "93.184.216.34",
           "internal.example.org": "10.0.0.5", "loop.example.org": "93.184.216.35", "local.example.org": "127.0.0.1",
           "meta.example.org": "169.254.169.254", "t2.example.org": "93.184.216.36", "acme.example": "93.184.216.37"}

    def setUp(self):
        def getaddrinfo(host, port, *a, **k):
            if host in self.DNS:
                return [(2, 1, 6, "", (self.DNS[host], 0))]
            if host.replace(".", "").isdigit():
                return [(2, 1, 6, "", (host, 0))]
            raise OSError("no resuelve")
        for p in (patch("socket.getaddrinfo", side_effect=getaddrinfo),):
            p.start()
            self.addCleanup(p.stop)

    def chain(self, mapping):
        """requests.head devuelve la respuesta que corresponde a cada URL."""
        return lambda url, **kw: mapping.get(url, response(200))

    def test_tracker_to_ats_is_accepted_without_requesting_the_destination(self):
        mapping = {"https://url.sendgrid.net/ls/click?upn=abc": response(302, "https://boards.greenhouse.io/acme/jobs/1?gh_src=x")}
        job = {"company": "Acme", "url": "https://acme.example/1"}
        url = "https://url.sendgrid.net/ls/click?upn=abc"
        self.assertFalse(agent.safe_link(url, job))
        with patch("requests.head", side_effect=self.chain(mapping)) as head, patch("requests.get") as get:
            final = agent.safe_link_resolved(url, job)
        self.assertEqual(final, "https://boards.greenhouse.io/acme/jobs/1?gh_src=x")
        self.assertEqual([c.args[0] for c in head.call_args_list], [url])  # el destino (token de un solo uso) nunca se pidió
        self.assertTrue(all(c.kwargs["allow_redirects"] is False for c in head.call_args_list))
        get.assert_not_called()

    def test_never_requests_a_url_that_passes_safe_link(self):
        t1, t2 = "https://url.sendgrid.net/a", "https://t2.example.org/b"
        mapping = {t1: response(302, t2), t2: response(302, "https://boards.greenhouse.io/acme/verify?token=ONE-TIME")}
        requested = []

        def head(url, **kw):
            requested.append(url)
            return mapping[url]

        with patch("requests.head", side_effect=head), patch("requests.get") as get:
            final = agent.safe_link_resolved(t1, {"company": "Acme"})
        self.assertEqual(final, "https://boards.greenhouse.io/acme/verify?token=ONE-TIME")
        self.assertEqual(requested, [t1, t2])
        get.assert_not_called()

    def test_relative_location_and_head_fallback_to_get_without_body(self):
        url = "https://url.sendgrid.net/a"
        heads = {url: response(405)}
        with patch("requests.head", side_effect=self.chain(heads)), \
             patch("requests.get", return_value=response(302, "https://boards.greenhouse.io/x")) as get:
            self.assertEqual(agent.resolve_redirects(url), "https://boards.greenhouse.io/x")
        self.assertTrue(get.call_args.kwargs["stream"])
        self.assertIs(get.call_args.kwargs["allow_redirects"], False)
        heads = {url: response(302, "/b"), "https://url.sendgrid.net/b": response(302, "https://boards.greenhouse.io/y")}
        with patch("requests.head", side_effect=self.chain(heads)):
            self.assertEqual(agent.resolve_redirects(url), "https://boards.greenhouse.io/y")

    def test_private_destinations_are_refused_at_every_hop(self):
        for target in ("http://169.254.169.254/latest/meta-data", "http://10.0.0.5/x", "https://internal.example.org/x",
                       "https://local.example.org/x", "https://meta.example.org/x", "http://127.0.0.1:8501/", "http://[::1]/"):
            with self.subTest(target=target):
                url = "https://url.sendgrid.net/x"
                with patch("requests.head", side_effect=self.chain({url: response(302, target)})) as head:
                    self.assertEqual(agent.resolve_redirects(url), url)
                    self.assertEqual(agent.safe_link_resolved(url, {"company": "Acme"}), "")
                self.assertEqual({c.args[0] for c in head.call_args_list}, {url})  # nunca se pidió el destino privado

    def test_private_first_host_is_never_requested(self):
        with patch("requests.head") as head, patch("requests.get") as get:
            self.assertEqual(agent.resolve_redirects("https://internal.example.org/x"), "https://internal.example.org/x")
            self.assertEqual(agent.resolve_redirects("http://10.1.2.3/x"), "http://10.1.2.3/x")
        head.assert_not_called()
        get.assert_not_called()

    def test_non_http_schemes_and_unresolvable_hosts_are_refused(self):
        url = "https://url.sendgrid.net/x"
        for target in ("file:///etc/passwd", "javascript:alert(1)", "ftp://boards.greenhouse.io/x", "https://nope.invalid/x"):
            with self.subTest(target=target), patch("requests.head", side_effect=self.chain({url: response(302, target)})):
                self.assertEqual(agent.resolve_redirects(url), url)
        with patch("requests.head") as head:
            self.assertEqual(agent.resolve_redirects("file:///etc/passwd"), "file:///etc/passwd")
        head.assert_not_called()

    def test_too_many_hops_loops_and_network_errors_return_the_original(self):
        url = "https://loop.example.org/a"
        with patch("requests.head", return_value=response(302, "https://loop.example.org/b")):
            self.assertEqual(agent.resolve_redirects(url, max_hops=3), url)
        with patch("requests.head", return_value=response(302, "https://loop.example.org/a")) as head:
            self.assertEqual(agent.resolve_redirects(url), url)
        self.assertEqual(head.call_count, 1)  # un ciclo se corta
        with patch("requests.head", side_effect=OSError("timeout")):
            self.assertEqual(agent.resolve_redirects("https://url.sendgrid.net/x"), "https://url.sendgrid.net/x")

    def test_time_budget_stops_slow_dns(self):
        import time
        gate = __import__("threading").Event()

        def slow(host, port, *a, **k):
            gate.wait(5)
            return [(2, 1, 6, "", ("93.184.216.34", 0))]

        started = time.monotonic()
        with patch("socket.getaddrinfo", side_effect=slow), patch("requests.head") as head:
            self.assertEqual(agent.resolve_redirects("https://url.sendgrid.net/x", budget=0.5), "https://url.sendgrid.net/x")
        gate.set()
        self.assertLess(time.monotonic() - started, 3)
        head.assert_not_called()

    def test_tracker_to_unknown_host_stays_blocked(self):
        url = "https://url.sendgrid.net/x"
        with patch("requests.head", side_effect=self.chain({url: response(302, "https://evil.example.org/phish")})):
            self.assertEqual(agent.safe_link_resolved(url, {"company": "Acme"}), "")

    def test_safe_links_and_odd_links_do_not_touch_the_network(self):
        with patch("requests.head") as head, patch("requests.get") as get:
            self.assertEqual(agent.safe_link_resolved("https://boards.greenhouse.io/acme/jobs/1", {"company": "Acme"}),
                             "https://boards.greenhouse.io/acme/jobs/1")
            self.assertEqual(agent.safe_link_resolved("https://user:pw@evil.example.org/x", {"company": "Acme"}), "")
            self.assertEqual(agent.safe_link_resolved("http://10.0.0.1/x", {"company": "Acme"}), "")
        head.assert_not_called()
        get.assert_not_called()

    def test_mail_link_flows_use_the_resolver(self):
        for fn in (agent.verify_emails, agent.recruiter_forms, agent.send_digest):
            self.assertIn("safe_link_resolved", inspect.getsource(fn), fn.__name__)


class VerifyEmailsRetryTests(tf.Base):
    """verify_emails con un link bloqueado: se reintenta al día siguiente (hasta 3 veces), no queda descartado para siempre."""

    def mail(self, link, sender="Acme RRHH <rrhh@acme-rrhh.example>", auth=True):
        headers = [{"name": "From", "value": sender}, {"name": "Subject", "value": "Confirm your email for Acme"}]
        if auth:
            headers.append({"name": "Authentication-Results",
                            "value": "mx.google.com; dkim=pass header.i=@acme-rrhh.example; spf=pass smtp.mailfrom=acme-rrhh.example"})
        body = base64.urlsafe_b64encode(f"Acme: please confirm your email {link}".encode()).decode()
        return {"id": "m1", "threadId": "t1", "payload": {"mimeType": "text/plain", "headers": headers, "body": {"data": body}}}

    def run_verify(self, message):
        service = MagicMock()
        service.users().messages().list().execute.return_value = {"messages": [{"id": "m1"}]}
        service.users().messages().get().execute.return_value = message
        with patch.object(agent, "cdp_open", return_value=True) as opened, \
                patch.object(agent, "resolve_redirects", side_effect=lambda url, **kw: url):
            agent.verify_emails(service, self.cfg, {})
        return opened

    def rows(self):
        with radar.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM verify_done")]

    def test_blocked_link_gets_a_retry_not_a_permanent_mark(self):
        self.add_job(status="applied", sent_days=1)
        with radar.connect() as db:
            db.execute("UPDATE jobs SET company='Acme'")
        link = "https://unknown.example.org/verify?token=abc"
        opened = self.run_verify(self.mail(link, sender="Soporte <x@unknown-sender.example>", auth=False))
        opened.assert_not_called()
        row = self.rows()[0]
        self.assertEqual(row["attempts"], 1)
        self.assertNotEqual(row["retry_after"], "")
        # mañana (retry_after vencido) se reintenta, y al tercer intento queda cerrado
        for expected in (2, 3):
            with radar.connect() as db:
                db.execute("UPDATE verify_done SET retry_after='2000-01-01 00:00:00' WHERE retry_after!=''")
            self.run_verify(self.mail(link, sender="Soporte <x@unknown-sender.example>", auth=False))
            self.assertEqual(self.rows()[0]["attempts"], expected)
        self.assertEqual(self.rows()[0]["retry_after"], "")
        before = self.rows()[0]["attempts"]
        self.run_verify(self.mail(link, sender="Soporte <x@unknown-sender.example>", auth=False))
        self.assertEqual(self.rows()[0]["attempts"], before)

    def test_retry_is_not_attempted_before_retry_after(self):
        self.add_job(status="applied", sent_days=1)
        with radar.connect() as db:
            db.execute("UPDATE jobs SET company='Acme'")
        link = "https://unknown.example.org/verify?token=abc"
        self.run_verify(self.mail(link, auth=False))
        self.run_verify(self.mail(link, auth=False))
        self.assertEqual(self.rows()[0]["attempts"], 1)

    def test_opened_link_is_marked_done_for_good(self):
        self.add_job(status="applied", sent_days=1)
        with radar.connect() as db:
            db.execute("UPDATE jobs SET company='Acme'")
        opened = self.run_verify(self.mail("https://boards.greenhouse.io/acme/verify?token=abc", auth=False))
        opened.assert_called_once()
        self.assertEqual(self.rows()[0]["retry_after"], "")

    def test_at_most_three_links_are_resolved_per_mail(self):
        self.add_job(status="applied", sent_days=1)
        with radar.connect() as db:
            db.execute("UPDATE jobs SET company='Acme'")
        links = " ".join(f"https://t{i}.unknown.example/verify?token={i}" for i in range(6))
        calls = []
        service = MagicMock()
        service.users().messages().list().execute.return_value = {"messages": [{"id": "m1"}]}
        service.users().messages().get().execute.return_value = self.mail(links, auth=False)
        with patch.object(agent, "cdp_open", return_value=True), \
                patch.object(agent, "resolve_redirects", side_effect=lambda url, **kw: calls.append(url) or url):
            agent.verify_emails(service, self.cfg, {})
        self.assertEqual(len(calls), 3)


class BlockLinkTests(tf.Base):
    def note(self, jid):
        with radar.connect() as db:
            return db.execute("SELECT note FROM applications WHERE job_id=?", (jid,)).fetchone()["note"]

    def test_applied_offer_keeps_its_status_and_unauthenticated_mail_only_logs_an_event(self):
        jid = self.add_job(status="applied", sent_days=3)
        before = self.note(jid)
        agent.block_link(radar.job(jid), "https://evil.example.org/x", "prueba", authenticated=False)
        self.assertEqual(radar.job(jid)["status"], "applied")
        self.assertEqual(self.note(jid), before)
        with radar.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) c FROM events WHERE kind='link_blocked'").fetchone()["c"], 1)

    def test_authenticated_mail_adds_a_bounded_deduped_note_but_never_moves_an_applied_offer(self):
        jid = self.add_job(status="applied", sent_days=3)
        agent.block_link(radar.job(jid), "https://evil.example.org/x", "prueba", authenticated=True)
        self.assertEqual(radar.job(jid)["status"], "applied")
        first = self.note(jid)
        self.assertIn("evil", first)
        agent.block_link(radar.job(jid), "https://evil.example.org/x", "otra", authenticated=True)  # mismo link, otro lugar
        self.assertEqual(first.count("evil.example.org/x"), self.note(jid).count("evil.example.org/x"))
        for i in range(20):
            agent.block_link(radar.job(jid), f"https://evil{i}.example.org/" + "a" * 190, "prueba", authenticated=True)
        self.assertLessEqual(len(self.note(jid)), agent.NOTE_LIMIT)

    def test_authenticated_mail_moves_a_new_offer_to_attention(self):
        jid = self.add_job(status="new", sent_days=0)
        agent.block_link(radar.job(jid), "https://evil.example.org/x", "prueba", authenticated=True)
        self.assertEqual(radar.job(jid)["status"], "action_needed")
        jid2 = self.add_job(status="new", sent_days=0)
        agent.block_link(radar.job(jid2), "https://evil.example.org/y", "prueba", authenticated=False)
        self.assertEqual(radar.job(jid2)["status"], "new")


class AppSourceTests(unittest.TestCase):
    def test_app_and_agent_compile(self):
        root = Path(__file__).resolve().parent.parent
        for name in ("app.py", "agent.py", "radar.py"):
            compile((root / name).read_text(encoding="utf-8"), name, "exec")

    def test_app_escapes_attacker_text_before_rendering_markdown(self):
        import re
        text = (Path(__file__).resolve().parent.parent / "app.py").read_text(encoding="utf-8")
        # cada aparición dentro de un f-string de st.markdown/info/caption va envuelta en agent.md_escape(...)
        for line in text.splitlines():
            if "md_escape" in line:
                continue
            if re.search(r"(markdown|\.info|\.caption)\(f?[\"']", line) and re.search(
                    r"\{[^}]*(?:\bj|\bjob|\br|\bx|\bmsg)(?:\.get\()?\[?\(?['\"](?:note|title|company|summary|location|detail)['\"]", line):
                self.fail("texto de terceros sin escapar: " + line.strip()[:120])
        self.assertGreaterEqual(text.count("agent.md_escape("), 15)

    def test_app_knows_every_pipeline_lane(self):
        text = (Path(__file__).resolve().parent.parent / "app.py").read_text(encoding="utf-8")
        for key in followup.NEW_STATUSES:
            self.assertIn(f'"{key}"', text)
        for kind in ("injection_suspected", "link_blocked"):
            self.assertIn(kind, text)


if __name__ == "__main__":
    unittest.main()
