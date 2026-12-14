import tempfile
import unittest
import base64
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from pathlib import Path
from unittest.mock import MagicMock, patch

import agent
import tailor
import radar


ALERT = """Tu alerta de empleo para Ingeniero de datos en Argentina
Databricks Developer
QualityAI
Argentina

3 personas estudiaron en la misma institución educativa que tú

Ver anuncio de empleo: https://www.linkedin.com/comm/jobs/view/4472487644/?trackingId=abc

---------------------------------------------------------

Senior Data Engineer
SunnyData
Argentina

Solicitar con perfil y CV

Ver anuncio de empleo: https://www.linkedin.com/comm/jobs/view/4473957301/?trackingId=def
"""


class RadarTests(unittest.TestCase):
    def test_linkedin_digest_extracts_real_email_shape(self):
        jobs = radar.parse_linkedin_email(ALERT, "2026-10-01")
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0]["title"], "Databricks Developer")
        self.assertEqual(jobs[0]["company"], "QualityAI")
        self.assertEqual(jobs[0]["location"], "Argentina")
        self.assertEqual(jobs[0]["external_id"], "4472487644")
        self.assertEqual(jobs[0]["url"], "https://www.linkedin.com/jobs/view/4472487644/")

    def test_senior_role_scores_below_junior_role(self):
        base = {"description": "Python SQL Azure Data Factory PostgreSQL ETL", "location": "Argentina"}
        junior = radar.job_score({**base, "title": "Data Engineer"})[0]
        senior = radar.job_score({**base, "title": "Senior Data Engineer"})[0]
        self.assertGreater(junior, senior)
        self.assertGreaterEqual(junior - senior, 30)

    def test_upsert_keeps_application_status_on_rescan(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(radar, "DB_PATH", Path(temp) / "radar.sqlite3"):
                job = {"source": "linkedin_alert", "external_id": "123", "title": "Data Engineer",
                       "company": "Empresa", "location": "Argentina", "url": "https://example.org/job/123"}
                with radar.connect() as db:
                    self.assertTrue(radar.upsert(db, job))
                with radar.connect() as db:
                    job_id = db.execute("SELECT id FROM jobs").fetchone()["id"]
                radar.set_status(job_id, "discarded")
                with radar.connect() as db:
                    self.assertFalse(radar.upsert(db, job))
                    self.assertEqual(db.execute("SELECT status FROM jobs").fetchone()["status"], "discarded")

    def test_email_does_not_accept_multiple_recipients(self):
        self.assertTrue(radar.valid_recipient("jobs@example.org"))
        self.assertFalse(radar.valid_recipient("jobs@example.org,other@example.org"))
        self.assertFalse(radar.valid_recipient("jobs@example.org\nBcc:other@example.org"))

    def test_remote_boards_require_argentina_eligibility(self):
        job = {"source": "himalayas", "remote": "remote"}
        self.assertTrue(radar.eligible_location({**job, "location": "Argentina, Chile"}))
        self.assertTrue(radar.eligible_location({**job, "location": "Worldwide"}))
        self.assertFalse(radar.eligible_location({**job, "location": "Mexico"}))
        self.assertTrue(radar.eligible_location({"source": "bumeran", "location": "Munro, Buenos Aires"}))

    def test_duplicate_detects_same_offer_across_ids_and_platforms(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(radar, "DB_PATH", Path(temp) / "radar.sqlite3"):
                base = {"title": "Data Engineer GCP", "company": "Aliantec", "location": "Argentina",
                        "url": "https://example.org/1"}
                with radar.connect() as db:
                    radar.upsert(db, {**base, "source": "bumeran", "external_id": "1"})
                    self.assertTrue(radar.duplicate(db, {**base, "source": "bumeran", "external_id": "2"}))
                    self.assertTrue(radar.duplicate(db, {**base, "source": "linkedin_alert", "external_id": "9"}))
                    self.assertFalse(radar.duplicate(db, {**base, "source": "bumeran", "external_id": "1"}))
                    self.assertFalse(radar.duplicate(db, {**base, "company": "Confidencial", "source": "x", "external_id": "3"}))

    def test_date_sort_uses_available_date_and_keeps_missing_last(self):
        offers = [
            {"title": "Sin fecha", "posted_at": "", "seen_at": ""},
            {"title": "Antigua", "posted_at": "2026-09-01", "seen_at": ""},
            {"title": "Reciente", "posted_at": "2026-10-01T12:00:00Z", "seen_at": ""},
        ]
        self.assertEqual([j["title"] for j in radar.sort_jobs(offers, "date_new")],
                         ["Reciente", "Antigua", "Sin fecha"])
        self.assertEqual([j["title"] for j in radar.sort_jobs(offers, "date_old")],
                         ["Antigua", "Reciente", "Sin fecha"])

    def test_modality_and_location_sort(self):
        offers = [
            {"title": "Uno", "location": "Zárate", "remote": ""},
            {"title": "Dos", "location": "Buenos Aires", "remote": "remote"},
            {"title": "Tres", "location": "Mendoza", "remote": "hybrid"},
        ]
        self.assertEqual([j["title"] for j in radar.sort_jobs(offers, "remote_first")],
                         ["Dos", "Tres", "Uno"])
        self.assertEqual([j["title"] for j in radar.sort_jobs(offers, "location_asc")],
                         ["Dos", "Tres", "Uno"])

    def test_rescan_keeps_enriched_description(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(radar, "DB_PATH", Path(temp) / "radar.sqlite3"):
                alert = {"source": "linkedin_alert", "external_id": "9", "title": "Data Engineer",
                         "company": "Acme", "location": "Argentina", "url": "https://example.org/9"}
                with radar.connect() as db:
                    radar.upsert(db, dict(alert))
                    radar.upsert(db, {**alert, "description": "Python SQL. Enviar CV a talento@acme.com.ar"})
                    radar.upsert(db, dict(alert))
                    row = db.execute("SELECT description, contact_email FROM jobs").fetchone()
                self.assertIn("Python", row["description"])
                self.assertEqual(row["contact_email"], "talento@acme.com.ar")

    def test_exit_reason_groups_free_text(self):
        cases = {
            "Excluida por palabra en el cargo: «Senior»": "Seniority / años",
            "Excluida por experiencia: pide 5+ años (máximo configurado 3)": "Seniority / años",
            "Excluida por nube (no es ecosistema Microsoft): AWS, Glue": "Nube no Microsoft",
            "El aviso es remoto solo para residentes en Chile": "Ubicación / residencia",
            "Exige 5+ años, aunque el stack Azure y la ubicación en Argentina encajan.": "Seniority / años",
            "Exige permiso de trabajo vigente para Noruega y noruego profesional": "Permiso de trabajo",
            "El aviso exige sueco fluido, oral y escrito": "Idioma",
            "El aviso ya no acepta solicitudes": "Aviso cerrado",
            "Se postula por el link externo (oferta #207)": "Link externo",
        }
        for detail, expected in cases.items():
            self.assertEqual(radar.exit_reason("skipped", detail), expected, detail)
        self.assertEqual(radar.exit_reason("rejected", ""), "Rechazada por la empresa")
        self.assertEqual(radar.exit_reason("discarded", "Link de alerta cargado por error"), "Descartada por vos")


class TailorTests(unittest.TestCase):
    FACTS = {"summary": "Data Engineer con Python y SQL.",
             "skills": [{"label": "Lenguajes", "value": "Python, SQL (T-SQL, MySQL)"},
                        {"label": "Herramientas", "value": "Git, Docker"}],
             "roles": [{"header": "Data Engineer - Initech", "bullets": ["ETL con Python.", "Dashboards en Power BI."]}]}
    CFG = {"tailoring": {"max_added_skills": 2}}

    def test_new_technology_in_experience_is_reverted(self):
        proposal = {"summary": "Data Engineer con Python, SQL y Databricks.",
                    "skills": self.FACTS["skills"],
                    "roles": [{"bullets": ["ETL con Python y Snowflake.", "Dashboards en Power BI."]}]}
        content, added, reverted = tailor.guard(self.FACTS, proposal, self.CFG)
        self.assertEqual(content["summary"], self.FACTS["summary"])
        self.assertEqual(content["roles"][0]["bullets"], self.FACTS["roles"][0]["bullets"])
        self.assertEqual(len(reverted), 2)

    def test_rephrasing_known_facts_is_kept(self):
        proposal = {"summary": "Data Engineer enfocado en SQL y Python.", "skills": self.FACTS["skills"],
                    "roles": [{"bullets": ["Dashboards ejecutivos en Power BI.", "Pipelines ETL en Python."]}]}
        content, _, reverted = tailor.guard(self.FACTS, proposal, self.CFG)
        self.assertEqual(content["roles"][0]["bullets"][0], "Dashboards ejecutivos en Power BI.")
        self.assertEqual(reverted, [])

    def test_missing_skills_go_only_to_skills_with_limit_and_off_role_dropped(self):
        # Jero 2026-12-10: las habilidades de otras ramas se sacan (quedan en la experiencia); no se reponen.
        proposal = {"summary": self.FACTS["summary"], "roles": [{"bullets": self.FACTS["roles"][0]["bullets"]}],
                    "skills": [{"label": "Lenguajes", "value": "SQL (T-SQL, MySQL), Python, Scala"},
                               {"label": "Otras tecnologías", "value": "Databricks, Snowflake, dbt"}]}
        content, added, _ = tailor.guard(self.FACTS, proposal, self.CFG)
        self.assertEqual(added, ["Scala", "Databricks"])
        items = [i for x in content["skills"] for i in tailor.split_items(x["value"])]
        for kept in ("Python", "SQL (T-SQL, MySQL)"):
            self.assertIn(kept, items)
        for dropped in ("Git", "Docker"):  # Claude no las devolvio: no vuelven
            self.assertNotIn(dropped, items)
        self.assertNotIn("dbt", items)

    def test_empty_skills_fall_back_to_original(self):
        proposal = {"summary": self.FACTS["summary"], "roles": [{"bullets": self.FACTS["roles"][0]["bullets"]}],
                    "skills": []}
        content, _, _ = tailor.guard(self.FACTS, proposal, self.CFG)
        self.assertEqual([x["label"] for x in content["skills"]], [x["label"] for x in self.FACTS["skills"]])


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.cv = root / "cv.pdf"
        self.cv.write_bytes(b"%PDF-1.4 example")
        self.cfg = {"candidate_name": "Ana Pérez", "candidate_email": "me@example.org", "profile_path": "profile.md",
                    "cvs": [{"id": "es", "language": "es", "focus": "general", "path": str(self.cv)}],
                    "autopilot": {"model": "sonnet", "max_applications_per_day": 1,
                                  "apply_hours": [0, 24], "reply_hours": [0, 24], "notify_email": "me@example.org"}}
        self.patches = [patch.object(radar, "DB_PATH", root / "radar.sqlite3"),
                        patch.object(agent, "PROGRESS", root / "progress.json"),
                        patch.object(radar, "gmail_service", return_value=None),  # never touch real Gmail in tests
                        patch.object(agent, "LOCK", root / "agent.lock"),
                        patch.object(agent, "HOLD", root / "edge_hold.json"),
                        patch.object(agent, "cv_texts", return_value={"es": "CV text"})]
        for p in self.patches:
            p.start()
        self.service = MagicMock()
        msgs = self.service.users.return_value.messages.return_value
        msgs.send.return_value.execute.side_effect = [{"id": f"m{i}", "threadId": "t1"} for i in range(10)]
        self.msgs = msgs

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.temp.cleanup()

    def add(self, external_id, description):
        with radar.connect() as db:
            radar.upsert(db, {"source": "indeed", "external_id": external_id, "title": "Data Engineer",
                              "company": "Acme", "location": "Argentina", "url": "https://example.org/" + external_id,
                              "description": description})
            return db.execute("SELECT id FROM jobs WHERE external_id=?", (external_id,)).fetchone()["id"]

    def decision(self, recipient="cv@acme.com"):
        return {"should_apply": True, "reason": "ok", "recipient": recipient, "language": "es", "cv_id": "es",
                "subject": "Data Engineer – Ana Pérez", "body": "Hola"}

    def test_auto_apply_sends_cv_once_and_respects_daily_cap(self):
        # Same seen_at for all three, so a clock tick between inserts can't put another offer first.
        with patch.object(radar, "now", return_value="2026-10-01T12:00:00+00:00"):
            first = self.add("1", "Python SQL ETL. Enviar CV a cv@acme.com")
            self.add("2", "Python SQL ETL. Enviar CV a jobs@other.com")
            self.add("3", "Python SQL ETL. Postulate en el formulario")
        report = {"applied": 0, "skipped": 0, "errors": []}
        with patch.object(agent.llm, "ask", return_value=self.decision()):
            agent.auto_apply(self.service, self.cfg, report)
        self.assertEqual(report["applied"], 1)
        self.assertEqual(self.msgs.send.call_count, 1)
        raw = self.msgs.send.call_args.kwargs["body"]["raw"]
        email = message_from_bytes(base64.urlsafe_b64decode(raw))
        self.assertEqual(email["To"], "cv@acme.com")
        self.assertEqual(email.get_payload()[-1].get_filename(), "cv.pdf")
        statuses = {j["external_id"]: j["status"] for j in radar.jobs("all")}
        self.assertEqual(statuses, {"1": "applied", "2": "new", "3": "new"})
        self.assertEqual(radar.job(first)["thread_id"], "t1")

    def test_address_not_in_posting_falls_back_to_form(self):
        job_id = self.add("1", "Python SQL ETL. Enviar CV a cv@acme.com")
        with (patch.object(agent.llm, "ask", return_value=self.decision("ceo@acme.com")),
              patch.object(agent, "apply_form", return_value="blocked") as form):
            status = agent.apply(self.service, radar.job(job_id), self.cfg)
        self.assertEqual(status, "blocked")
        form.assert_called_once()
        self.msgs.send.assert_not_called()

    def test_form_application_is_recorded_and_edge_closed(self):
        job_id = self.add("1", "Python SQL ETL. Postulate en el sitio")
        form = {"status": "applied", "reason": "Enviado", "site": "linkedin.com",
                "final_url": "https://www.linkedin.com/jobs/view/1", "answers": [{"question": "Inglés", "answer": "C1"}]}
        with (patch.object(agent.llm, "ask", side_effect=[self.decision(""), form]) as ask,
              patch.object(agent, "upload_copy", return_value=self.cv),
              patch.object(agent, "close_agent_edge") as close):
            status = agent.apply(self.service, radar.job(job_id), self.cfg)
        self.assertEqual(status, "applied")
        close.assert_called_once()
        self.assertIn("--mcp-config", ask.call_args.kwargs["extra"])
        record = radar.job(job_id)
        self.assertEqual((record["status"], record["channel"]), ("applied", "form"))
        self.msgs.send.assert_not_called()

    def test_account_wall_goes_to_attention_and_can_be_retried(self):
        job_id = self.add("1", "Python SQL ETL.")
        form = {"status": "blocked", "reason": "Redirige a register/talent: hay que crear una cuenta nueva.",
                "site": "unlp.talentia.com", "final_url": "", "answers": []}
        with (patch.object(agent.llm, "ask", side_effect=[self.decision(""), form]),
              patch.object(agent, "upload_copy", return_value=self.cv), patch.object(agent, "close_agent_edge")):
            self.assertEqual(agent.apply(self.service, radar.job(job_id), self.cfg), "action_needed")
        record = radar.job(job_id)
        self.assertEqual((record["status"], agent.attention_kind(record)), ("action_needed", "account"))
        agent.needs_account(self.service, record, self.cfg, "unlp.talentia.com", "pide cuenta",
                            {"login_url": "https://unlp.talentia.com/login", "login_google": True})
        record = radar.job(job_id)
        self.assertEqual((record["login_url"], record["login_google"]), ("https://unlp.talentia.com/login", 1))
        with patch.object(agent, "open_agent_edge") as opened:
            self.assertEqual(agent.open_login_pages([job_id]), 1)
        self.assertEqual(opened.call_args.args[0], ("https://unlp.talentia.com/login",))
        agent.retry_after_account(job_id)
        self.assertEqual(radar.job(job_id)["status"], "new")

    def test_form_login_required_keeps_offer_new(self):
        job_id = self.add("1", "Python SQL ETL.")
        form = {"status": "login_required", "reason": "Pide sesión", "site": "linkedin.com", "final_url": "", "answers": []}
        with (patch.object(agent.llm, "ask", side_effect=[self.decision(""), form]),
              patch.object(agent, "upload_copy", return_value=self.cv), patch.object(agent, "close_agent_edge")):
            status = agent.apply(self.service, radar.job(job_id), self.cfg)
        self.assertEqual(status, "login_required:linkedin.com")
        self.assertEqual(radar.job(job_id)["status"], "new")

    def test_interview_reply_moves_to_interview_and_replies_in_thread(self):
        job_id = self.add("1", "Python SQL ETL. Enviar CV a cv@acme.com")
        with patch.object(agent.llm, "ask", return_value=self.decision()):
            agent.apply(self.service, radar.job(job_id), self.cfg)
        message = {"id": "in1", "threadId": "t1", "internalDate": "1790000000000",
                   "payload": {"mimeType": "text/plain", "headers": [
                       {"name": "From", "value": "Ana <cv@acme.com>"}, {"name": "Subject", "value": "Entrevista"},
                       {"name": "Message-ID", "value": "<abc@acme.com>"},
                       {"name": "Authentication-Results", "value": "mx.google.com; dkim=pass header.i=@acme.com; spf=pass smtp.mailfrom=cv@acme.com"}],
                       "body": {"data": base64.urlsafe_b64encode("¿Podés el martes 15hs?".encode()).decode()}}}
        result = {"kind": "interview_proposed", "summary": "Proponen martes 15hs", "needs_human": False,
                  "needs_human_reason": "", "should_reply": True, "reply_body": "Perfecto, confirmo.",
                  "interview_at": "2026-10-06T15:00:00-03:00", "interview_link": "", "scheduling_only": True}
        report = {"inbound": 0, "replied": 0, "interviews": 0, "action_needed": 0, "errors": []}
        app = {**radar.job(job_id)}
        import lifeprime
        from datetime import datetime
        slot = (datetime(2026, 10, 6, 15, 0, tzinfo=agent.LOCAL_TZ), datetime(2026, 10, 6, 15, 45, tzinfo=agent.LOCAL_TZ))
        with (patch.object(agent.llm, "ask", return_value=result),
              patch.object(agent.availability, "slots_or_reason", return_value=([slot], "")),
              patch.object(agent.availability, "is_free", return_value=(True, "")),
              patch.object(lifeprime, "add_interview", return_value={"created": True, "already_existed": False,
                                                                     "event_id": "e1", "error": ""}) as calendar):
            cfg = {**self.cfg, "lifeprime": {"enabled": True, "url": "https://example.org/mcp"},
                   "scheduling": {"auto_send": True}}
            agent.handle_inbound(self.service, cfg, app, message, report)
        self.assertEqual(calendar.call_args.args[2], "2026-10-06T15:00:00-03:00")
        self.assertEqual(radar.job(job_id)["status"], "interview")
        self.assertEqual(radar.job(job_id)["interview_at"], "2026-10-06T15:00:00-03:00")
        reply = self.msgs.send.call_args_list[1].kwargs["body"]
        self.assertEqual(reply["threadId"], "t1")
        email = message_from_bytes(base64.urlsafe_b64decode(reply["raw"]))
        self.assertEqual(email["In-Reply-To"], "<abc@acme.com>")
        self.assertEqual(report["interviews"], 1)

    def scheduling_case(self, headers, auto_send):
        """Una consulta de horarios de cv@acme.com; devuelve (job_id, report) tras handle_inbound."""
        job_id = self.add("1", "Python SQL ETL. Enviar CV a cv@acme.com")
        with patch.object(agent.llm, "ask", return_value=self.decision()):
            agent.apply(self.service, radar.job(job_id), self.cfg)
        message = {"id": "in1", "threadId": "t1", "internalDate": "1790000000000",
                   "payload": {"mimeType": "text/plain", "headers": [
                       {"name": "From", "value": "Ana <cv@acme.com>"}, {"name": "Subject", "value": "Entrevista"},
                       {"name": "Message-ID", "value": "<abc@acme.com>"}] + headers,
                       "body": {"data": base64.urlsafe_b64encode("¿Qué horarios tenés?".encode()).decode()}}}
        result = {"kind": "availability_request", "summary": "Piden horarios", "needs_human": False,
                  "needs_human_reason": "", "should_reply": True, "reply_body": "Martes 10 hs ART.",
                  "interview_at": "", "interview_link": "", "scheduling_only": True}
        report = {"inbound": 0, "replied": 0, "interviews": 0, "action_needed": 0, "errors": []}
        from datetime import datetime
        slot = (datetime(2026, 10, 6, 10, 0, tzinfo=agent.LOCAL_TZ), datetime(2026, 10, 6, 10, 45, tzinfo=agent.LOCAL_TZ))
        cfg = {**self.cfg, "scheduling": {"auto_send": auto_send}}
        with (patch.object(agent.llm, "ask", return_value=result),
              patch.object(agent.availability, "slots_or_reason", return_value=([slot], "")),
              patch.object(agent, "_dead_link", return_value=False),
              patch.object(agent, "DEBUG_LOG", Path(self.temp.name) / "debug.log")):
            agent.handle_inbound(self.service, cfg, radar.job(job_id), message, report)
        return job_id, report

    AUTH_OK = [{"name": "Authentication-Results", "value": "mx.google.com; dkim=pass header.i=@acme.com"}]

    def test_scheduling_reply_without_auto_send_stays_a_draft(self):
        sends_before = self.msgs.send.call_count
        job_id, report = self.scheduling_case(self.AUTH_OK, auto_send=False)
        drafts = self.service.users.return_value.drafts.return_value.create
        self.assertEqual(drafts.call_args.kwargs["body"]["message"]["threadId"], "t1")
        self.assertEqual(report["replied"], 0)
        self.assertEqual(radar.job(job_id)["status"], "action_needed")
        self.assertEqual(report.get("drafted"), 1)
        with radar.connect() as db:
            self.assertTrue(db.execute("SELECT 1 FROM events WHERE kind='draft_created'").fetchone())

    def test_verified_scheduling_reply_is_sent_with_auto_send(self):
        job_id, report = self.scheduling_case(self.AUTH_OK, auto_send=True)
        self.assertEqual(report["replied"], 1)
        self.assertFalse(self.service.users.return_value.drafts.return_value.create.called)

    def test_unverified_sender_gets_a_draft_even_if_scheduling(self):
        job_id, report = self.scheduling_case([], auto_send=True)  # sin Authentication-Results
        self.assertEqual(report["replied"], 0)
        self.assertEqual(report.get("drafted"), 1)
        with radar.connect() as db:
            self.assertIn("autenticar", db.execute("SELECT detail FROM events WHERE kind='draft_created'").fetchone()[0])

    def test_linkedin_offers_wait_for_manual_application(self):
        with radar.connect() as db:
            radar.upsert(db, {"source": "linkedin_alert", "external_id": "77", "title": "Data Engineer",
                              "company": "Acme", "location": "Argentina", "url": "https://www.linkedin.com/jobs/view/77/",
                              "description": "Python SQL ETL"})
            job_id = db.execute("SELECT id FROM jobs").fetchone()["id"]
        self.assertEqual(agent.triage_manual(self.cfg), 1)
        self.assertEqual(radar.job(job_id)["status"], "manual")
        with patch.object(agent.llm, "ask") as ask:
            self.assertEqual(agent.apply(self.service, radar.job(job_id), self.cfg), "manual")
            ask.assert_not_called()
        agent.mark_applied_manually(job_id)
        record = radar.job(job_id)
        self.assertEqual((record["status"], record["channel"]), ("applied", "manual"))
        self.msgs.send.assert_not_called()

    def test_user_link_inherits_linkedin_offer_and_is_applied_with_priority(self):
        with radar.connect() as db:
            radar.upsert(db, {"source": "linkedin_alert", "external_id": "5", "title": "Data Engineer", "company": "Acme",
                              "location": "Argentina", "url": "https://www.linkedin.com/jobs/view/5/",
                              "description": "Python SQL ETL"})
            li = db.execute("SELECT id FROM jobs").fetchone()["id"]
        with patch.object(radar, "page_summary", return_value={"title": "", "company": "", "description": ""}):
            with self.assertRaisesRegex(ValueError, "LinkedIn"):
                radar.add_link("https://www.linkedin.com/jobs/view/5/")
            link = radar.add_link("https://acme.com/careers/42", linked_job_id=li)
            with self.assertRaisesRegex(ValueError, "ya está cargado"):
                radar.add_link("https://acme.com/careers/42")
        record = radar.job(link)
        self.assertEqual((record["title"], record["company"], record["status"]), ("Data Engineer", "Acme", "new"))
        self.assertEqual(radar.job(li)["status"], "skipped")
        rejected = {**self.decision(""), "should_apply": False}
        with (patch.object(agent.llm, "ask", return_value=rejected),
              patch.object(agent, "apply_form", return_value="applied") as form):
            self.assertEqual(agent.apply(self.service, record, self.cfg), "applied")
        form.assert_called_once()

    def test_language_follows_posting_and_picks_matching_cv(self):
        en_pdf = Path(self.temp.name) / "en.pdf"
        en_pdf.write_bytes(b"%PDF-1.4")
        cfg = {"cvs": [{"id": "es", "language": "es", "path": str(self.cv)}, {"id": "en", "language": "en", "path": str(en_pdf)}],
               "language": {"mode": "auto"}}
        en_job = {"title": "Data Engineer", "description": "We are looking for a data engineer to join our team. "
                  "You will work with the data platform and the analytics team, with experience in SQL and Python."}
        es_job = {"title": "Data Engineer", "description": "Buscamos un data engineer para sumarse a la empresa. "
                  "Requisitos: experiencia de dos años con SQL y Python, conocimientos de la nube y de los procesos de datos."}
        self.assertEqual(agent.application_language(en_job, cfg, "es"), "en")
        self.assertEqual(agent.application_language(es_job, cfg, "en"), "es")
        self.assertEqual(agent.application_language({"title": "x", "description": ""}, cfg, "en"), "en")
        self.assertEqual(agent.cv_for(cfg, "en")["id"], "en")
        en_pdf.unlink()  # renamed/deleted CV: fall back to the one that exists and report it
        self.assertEqual(agent.cv_for(cfg, "en")["id"], "es")
        self.assertEqual(agent.missing_cvs(cfg), [str(en_pdf)])
        self.assertEqual(agent.application_language(en_job, {**cfg, "language": {"mode": "es"}}, "en"), "es")

    def test_ban_company_matches_whole_words_and_skips_pending(self):
        cfg = {**self.cfg, "exclusions": {"companies": []}}
        self.assertTrue(agent.ban_company(cfg, "IT"))
        self.assertFalse(agent.ban_company(cfg, "it"))  # already banned
        self.assertFalse(agent.ban_company(cfg, "  "))
        self.assertEqual(agent.banned_company("IT Solutions", cfg), "IT")
        self.assertEqual(agent.banned_company("Globant", cfg), "")  # «it» inside a word does not count
        self.assertTrue(agent.ban_company(cfg, "Talent Connect"))
        self.assertIn("Talent Connect", agent.excluded({"title": "Data Engineer", "company": "Talent-Connect SRL"}, cfg))
        job = self.add("1", "Python")
        with radar.connect() as db:
            db.execute("UPDATE jobs SET company='Talent Connect', status='blocked' WHERE id=?", (job,))
        self.assertEqual(agent.apply_exclusions(cfg, agent.BAN_STATUSES), 1)
        self.assertEqual(radar.job(job)["status"], "skipped")

    def test_exclusions_from_config_skip_offers_but_not_user_links(self):
        cfg = {**self.cfg, "exclusions": {"title_keywords": ["Lead", "Sr"], "companies": ["Globant"], "rules": ""}}
        self.assertIn("Lead", agent.excluded({"title": "Lead Data Engineer", "company": "Acme"}, cfg))
        self.assertIn("Sr", agent.excluded({"title": "Sr. Data Engineer", "company": "Acme"}, cfg))
        self.assertEqual(agent.excluded({"title": "Data Engineer (Leading bank)", "company": "Acme"}, cfg), "")
        self.assertIn("Globant", agent.excluded({"title": "Data Engineer", "company": "Globant S.A."}, cfg))
        lead = self.add("1", "Python")
        with radar.connect() as db:
            db.execute("UPDATE jobs SET title='Lead Data Engineer' WHERE id=?", (lead,))
            radar.upsert(db, {"source": "link", "external_id": "https://x.com/1", "title": "Lead Data Engineer",
                              "company": "Acme", "url": "https://x.com/1", "description": "Python"})
        self.assertEqual(agent.apply_exclusions(cfg), 1)
        self.assertEqual(radar.job(lead)["status"], "skipped")
        self.assertEqual([j["status"] for j in radar.jobs("all") if j["source"] == "link"], ["new"])

    def test_cloud_filter_keeps_azure_or_unspecified_and_blocks_aws_gcp(self):
        job = lambda d: {"title": "Data Engineer", "company": "Acme", "description": d}
        self.assertEqual(agent.excluded(job("Pipelines en AWS con Glue y Redshift."), self.cfg), "")  # off by default
        cfg = {**self.cfg, "cloud_filter": {"enabled": True}}
        job = lambda d: {"title": "Data Engineer", "company": "Acme", "description": d}
        self.assertEqual(agent.excluded(job("Python, SQL y PySpark. Experiencia en la nube."), cfg), "")
        self.assertEqual(agent.excluded(job("Azure Data Factory, Databricks y Synapse."), cfg), "")
        self.assertIn("AWS", agent.excluded(job("Pipelines en AWS con Glue y Redshift."), cfg))
        self.assertIn("BigQuery", agent.excluded({"title": "Data Engineer - GCP", "company": "X",
                                                  "description": "BigQuery y Cloud Composer."}, cfg))
        self.assertEqual(agent.excluded(job("Azure y AWS, multicloud."), cfg), "")
        strict = {**cfg, "cloud_filter": {"enabled": True, "allow_if_microsoft_too": False}}
        self.assertIn("AWS", agent.excluded(job("Azure y AWS, multicloud."), strict))
        self.assertEqual(agent.excluded(job("Power BI dataflows y SQL."), cfg), "")

    def test_tailoring_never_adds_aws_or_gcp_skills(self):
        facts = TailorTests.FACTS
        proposal = {"summary": facts["summary"], "roles": [{"bullets": facts["roles"][0]["bullets"]}],
                    "skills": facts["skills"] + [{"label": "Otras", "value": "AWS S3, BigQuery, Databricks"}]}
        _, added, _ = tailor.guard(facts, proposal, {"tailoring": {"max_added_skills": 5},
                                                     "cloud_filter": {"enabled": True}})
        self.assertEqual(added, ["Databricks"])

    def test_user_completes_missing_form_data_and_offer_returns_to_queue(self):
        profile = Path(self.temp.name) / "profile.md"
        profile.write_text("# Perfil\n", encoding="utf-8")
        cfg = {**self.cfg, "profile_path": str(profile)}
        job_id = self.add("1", "Python SQL ETL")
        needs = {"status": "needs_human", "reason": "Pide años en fintech", "site": "ashby", "final_url": "", "answers": []}
        with (patch.object(agent.llm, "ask", side_effect=[self.decision(""), needs]),
              patch.object(agent, "upload_copy", return_value=self.cv), patch.object(agent, "close_agent_edge")):
            self.assertEqual(agent.apply(self.service, radar.job(job_id), cfg), "action_needed")
        record = radar.job(job_id)
        self.assertEqual(agent.attention_kind(record), "form")
        agent.resolve_form(job_id, "No trabajé en fintech.\n1 año en roles similares.", cfg, remember=True)
        record = radar.job(job_id)
        self.assertEqual(record["status"], "new")
        self.assertIn("fintech", record["user_input"])
        self.assertIn("- No trabajé en fintech.", profile.read_text(encoding="utf-8"))

    def test_user_answer_to_recruiter_is_sent_in_thread(self):
        job_id = self.add("1", "Python SQL ETL. Enviar CV a cv@acme.com")
        with patch.object(agent.llm, "ask", return_value=self.decision()):
            agent.apply(self.service, radar.job(job_id), self.cfg)
        with radar.connect() as db:
            db.execute("UPDATE applications SET last_outbound_at='2026-10-01' WHERE job_id=?", (job_id,))
            db.execute("""INSERT INTO messages(gmail_id,job_id,thread_id,direction,sender,subject,body,kind,summary,at)
                          VALUES('in9',?,'t1','in','Ana <cv@acme.com>','Pretensión','¿Cuál es tu pretensión?','question','','2026-10-03')""",
                       (job_id,))
        radar.set_status(job_id, "action_needed", "Pregunta la pretensión")
        msgs = self.service.users.return_value.messages.return_value
        msgs.get.return_value.execute.return_value = {"payload": {"headers": [
            {"name": "Message-ID", "value": "<q@acme.com>"}, {"name": "From", "value": "Ana <cv@acme.com>"}]}}
        self.assertEqual(agent.attention_kind(radar.job(job_id)), "reply")
        agent.resolve_reply(self.service, job_id, "Mi pretensión es X.", self.cfg, remember=False, verbatim=True)
        sent = msgs.send.call_args.kwargs["body"]
        email = message_from_bytes(base64.urlsafe_b64decode(sent["raw"]))
        self.assertEqual((sent["threadId"], email["In-Reply-To"]), ("t1", "<q@acme.com>"))
        self.assertEqual(radar.job(job_id)["status"], "conversation")
        sends = msgs.send.call_count
        with self.assertRaises(ValueError):
            agent.resolve_reply(self.service, job_id, "Mi pretensión es X.", self.cfg, remember=False, verbatim=True)
        self.assertEqual(msgs.send.call_count, sends)

    def test_senior_and_years_exclusions(self):
        cfg = {**self.cfg, "exclusions": {"title_keywords": ["Senior", "Sr"], "max_years": 3,
                                          "title_exceptions": ["Semi Senior", "SSr"], "companies": [], "rules": ""}}
        self.assertIn("Senior", agent.excluded({"title": "Senior Data Engineer", "company": "A"}, cfg))
        self.assertIn("Sr", agent.excluded({"title": "Sr. Data Engineer", "company": "A"}, cfg))
        self.assertEqual(agent.excluded({"title": "Semi Senior Data Engineer", "company": "A"}, cfg), "")
        self.assertIn("5+", agent.excluded({"title": "Data Engineer", "company": "A",
                                             "description": "Requirements: 5+ years of experience with SQL."}, cfg))
        self.assertEqual(agent.excluded({"title": "Data Engineer", "company": "A",
                                         "description": "Experiencia de 2 a 3 años. 5 años de experiencia deseable."}, cfg), "")
        for text in ("Entre 3 y 5 años de experiencia como ingeniero de datos", "3-5 years of experience", "3 to 6 years experience"):
            self.assertEqual(agent.required_years(text), 3, text)

    def test_mail_organizer_detects_job_mail_only(self):
        import mail_organizer as mo
        job = lambda sender, subject, thread="t", known=set(): mo.is_job_mail(sender, subject, thread, known, set(), "m")
        self.assertTrue(job("no-reply <no-reply@us.greenhouse-mail.io>", "We Appreciate You Applying to DoiT"))
        self.assertTrue(job("Get on Board <hola@getonbrd.com>", "Completa tu aplicación"))
        self.assertTrue(job("Metrica España <rrhh@metrica.es>", "Confirmación candidatura"))
        self.assertTrue(job("Ana <ana@empresa.com>", "Hola", thread="t9", known={"t9"}))
        self.assertFalse(job("Airbnb <automated@airbnb.com>", "Booking request sent for Suite Maracanã"))
        self.assertFalse(job("Superprof Argentina <hola@superprof.com>", "Nuevo mensaje Elsa"))
        self.assertFalse(job("Deel <no-reply@deel.com>", "Resumen diario para Oct 2nd"))

    def test_country_from_location(self):
        self.assertEqual(radar.country({"location": "Capital Federal, Buenos Aires"}), "Argentina")
        self.assertEqual(radar.country({"location": "Córdoba, X, AR"}), "Argentina")
        self.assertEqual(radar.country({"location": "Toronto, Ontario, Canadá"}), "Canadá")
        self.assertEqual(radar.country({"location": "Netherlands"}), "Países Bajos")
        self.assertEqual(radar.country({"location": "Worldwide"}), "Remoto global")

    def test_linkedin_external_button_becomes_queued_offer_and_easy_apply_stays(self):
        import linkedin_bot
        ids = []
        for n in ("1", "2"):
            with radar.connect() as db:
                radar.upsert(db, {"source": "linkedin_alert", "external_id": n, "title": "Data Engineer", "company": f"Co{n}",
                                  "location": "Argentina", "url": f"https://www.linkedin.com/jobs/view/{n}/",
                                  "description": "Python SQL Azure"})
                ids.append(db.execute("SELECT id FROM jobs WHERE external_id=?", (n,)).fetchone()["id"])
        agent.triage_manual(self.cfg)
        results = {f"https://www.linkedin.com/jobs/view/{n}/": r for n, r in (
            ("1", {"kind": "external", "url": "https://boards.greenhouse.io/co1/jobs/9", "detail": ""}),
            ("2", {"kind": "easy", "url": "", "detail": ""}))}
        cfg = {**self.cfg, "linkedin_external": {"pause_seconds": 0, "max_visits": 5}}
        with (patch.object(linkedin_bot, "visit", side_effect=lambda job, cfg: results[job["url"]]),
              patch.object(radar, "page_summary", return_value={"title": "", "company": "", "description": ""})):
            report = {"errors": []}
            linkedin_bot.resolve(cfg, report)
        self.assertEqual(radar.job(ids[1])["status"], "manual")
        self.assertEqual(radar.job(ids[1])["linkedin_apply"], "easy")
        external = [j for j in radar.jobs("all") if j["source"] == "linkedin_ext"]
        self.assertEqual((len(external), external[0]["status"], external[0]["company"]), (1, "new", "Co1"))
        self.assertFalse(agent.is_manual(external[0]))
        self.assertEqual(linkedin_bot.visits_in_window(cfg), 2)

    def test_linkedin_visits_respect_window_limit(self):
        import linkedin_bot
        with radar.connect() as db:
            for _ in range(5):
                radar.log_event(db, None, "linkedin_visit", "external: x")
        cfg = {**self.cfg, "linkedin_external": {"max_visits": 5, "window_hours": 4}}
        self.assertIsNotNone(linkedin_bot.next_slot(cfg))
        with patch.object(linkedin_bot, "visit") as visit:
            linkedin_bot.resolve(cfg, {"errors": []})
            visit.assert_not_called()

    def test_match_job_by_address_domain_and_company(self):
        apps = [{"recipient": "cv@acme.com", "company": "Acme"}, {"recipient": "x@gmail.com", "company": "Globant"}]
        self.assertIs(agent.match_job("Ana <ana@acme.com>", "", apps), apps[0])
        self.assertIsNone(agent.match_job("Bob <bob@gmail.com>", "hola", apps))
        self.assertIs(agent.match_job("rrhh@talent.io", "Proceso en Globant", apps), apps[1])
        self.assertIsNone(agent.match_job("jobalerts-noreply@linkedin.com", "Globant", apps))

    def mail(self, gmail_id, thread_id, sender, subject, text):
        return {"id": gmail_id, "threadId": thread_id, "internalDate": "1790000000000",
                "payload": {"mimeType": "text/plain", "headers": [
                    {"name": "From", "value": sender}, {"name": "Subject", "value": subject},
                    {"name": "Message-ID", "value": f"<{gmail_id}@mail>"}],
                    "body": {"data": base64.urlsafe_b64encode(text.encode()).decode()}}}

    def recruiter_sends(self, address):
        raws = [c.kwargs["body"]["raw"] for c in self.msgs.send.call_args_list]
        return [r for r in raws if address in message_from_bytes(base64.urlsafe_b64decode(r))["To"]]

    def test_muted_conversation_is_followed_but_never_answered(self):
        job_id = self.add("1", "Python SQL ETL. Enviar CV a cv@acme.com")
        with patch.object(agent.llm, "ask", return_value=self.decision()):
            agent.apply(self.service, radar.job(job_id), self.cfg)
        agent.set_bot_replies(job_id, False)
        threads = self.service.users.return_value.threads.return_value
        threads.get.return_value.execute.return_value = {"messages": [
            self.mail("in1", "t1", "Ana <cv@acme.com>", "Re: Data Engineer", "¿Podés el martes 15hs?")]}
        self.msgs.list.return_value.execute.return_value = {"messages": []}
        result = {"kind": "interview_proposed", "summary": "Proponen martes 15hs", "needs_human": True,
                  "needs_human_reason": "x", "should_reply": True, "reply_body": "Confirmo.",
                  "interview_at": "2026-10-06T15:00:00-03:00", "interview_link": ""}
        report = {"inbound": 0, "replied": 0, "interviews": 0, "action_needed": 0, "errors": []}
        with patch.object(agent.llm, "ask", return_value=result):
            agent.track(self.service, self.cfg, report)
        self.assertEqual(len(self.recruiter_sends("cv@acme.com")), 1)  # only the application itself
        self.assertEqual((report["replied"], report["action_needed"]), (0, 0))
        self.assertEqual(radar.job(job_id)["status"], "interview")

    def test_writing_from_gmail_mutes_the_conversation(self):
        job_id = self.add("1", "Python SQL ETL. Enviar CV a cv@acme.com")
        with patch.object(agent.llm, "ask", return_value=self.decision()):
            agent.apply(self.service, radar.job(job_id), self.cfg)
        threads = self.service.users.return_value.threads.return_value
        question = self.mail("in1", "t1", "Ana <cv@acme.com>", "Re: Data Engineer", "¿Cuál es tu pretensión?")
        answer = self.mail("me1", "t1", "Ana Pérez <me@example.org>", "Re: Data Engineer", "Hola Ana, te llamo mañana.")
        answer["internalDate"] = "1790000060000"  # the user answered after the question, both unseen
        threads.get.return_value.execute.return_value = {"messages": [question, answer]}
        self.msgs.list.return_value.execute.return_value = {"messages": []}
        result = {"kind": "question", "summary": "Pregunta la pretensión", "needs_human": False, "needs_human_reason": "",
                  "should_reply": True, "reply_body": "Mi pretensión es X.", "interview_at": "", "interview_link": ""}
        report = {"inbound": 0, "replied": 0, "interviews": 0, "action_needed": 0, "errors": []}
        with patch.object(agent.llm, "ask", return_value=result):
            agent.track(self.service, self.cfg, report)
        self.assertEqual(radar.job(job_id)["bot_replies"], 0)
        self.assertEqual(len(self.recruiter_sends("cv@acme.com")), 1)  # only the application itself

    def test_recruiter_who_writes_first_becomes_a_drafted_conversation(self):
        first = self.mail("r1", "t9", "Laura Gómez <laura@talentco.com.ar>", "Oportunidad laboral: Data Engineer",
                          "Hola, vi tu perfil y tengo una búsqueda que te puede interesar.")
        self.msgs.list.return_value.execute.return_value = {"messages": [{"id": "r1", "threadId": "t9"}]}
        self.msgs.get.return_value.execute.return_value = first
        result = {"kind": "question", "summary": "Ofrece una búsqueda", "needs_human": False, "needs_human_reason": "",
                  "should_reply": True, "reply_body": "Gracias, me interesa.", "interview_at": "", "interview_link": ""}
        report = {"inbound": 0, "replied": 0, "interviews": 0, "action_needed": 0, "errors": []}
        with patch.object(agent.llm, "ask", return_value=result):
            agent.track(self.service, self.cfg, report)
        contact = next(j for j in radar.jobs("all") if j["source"] == "contact")
        self.assertEqual((contact["company"], contact["recipient"], contact["channel"], contact["bot_replies"]),
                         ("Talentco", "laura@talentco.com.ar", "inbound", 1))  # 2026-12-11: borrador, no mudo
        self.msgs.send.assert_not_called()  # sin postulación previa nunca sale solo: queda como borrador

    def test_bulk_and_platform_mail_does_not_open_a_conversation(self):
        alert = self.mail("a1", "t8", "LinkedIn <jobs-noreply@linkedin.com>", "Oportunidad laboral", "Nuevas ofertas")
        self.assertFalse(agent.recruiter_first(alert))
        bulk = self.mail("b1", "t7", "Talent <hola@talentco.com>", "Oportunidad laboral", "Newsletter")
        bulk["payload"]["headers"].append({"name": "List-Unsubscribe", "value": "<mailto:x@talentco.com>"})
        self.assertFalse(agent.recruiter_first(bulk))

    def test_muted_contacts_block_replies_and_followups(self):
        cfg = {**self.cfg, "autopilot": {**self.cfg["autopilot"], "muted_contacts": ["acme.com", "Globant"],
                                         "followup_after_days": 0}}
        self.assertTrue(agent.conversation_muted(cfg, {"recipient": "rrhh@jobs.acme.com", "company": "X"}))
        self.assertTrue(agent.conversation_muted(cfg, {"recipient": "a@b.com", "company": "Globant Argentina"}))
        self.assertFalse(agent.conversation_muted(cfg, {"recipient": "a@b.com", "company": "Otra"}))
        self.assertFalse(agent.may_reply({**cfg, "autopilot": {"reply_to_recruiters": False}}, {"recipient": "a@b.com"}))
        job_id = self.add("1", "Python SQL ETL. Enviar CV a cv@acme.com")
        with patch.object(agent.llm, "ask", return_value=self.decision()):
            agent.apply(self.service, radar.job(job_id), self.cfg)
        with radar.connect() as db:
            # 10 días: más de 60 pasaría a «Sin respuesta» (followup.step) en vez de recibir seguimiento
            db.execute("UPDATE applications SET sent_at=? WHERE job_id=?",
                       ((datetime.now(timezone.utc) - timedelta(days=10)).isoformat(), job_id))
        report = {"followups": 0}
        agent.followups(self.service, cfg, report)
        self.assertEqual(report["followups"], 0)
        agent.followups(self.service, {**cfg, "autopilot": {**cfg["autopilot"], "muted_contacts": []}}, report)
        self.assertEqual(report["followups"], 1)

    def test_manual_application_starts_muted(self):
        job_id = self.add("1", "Python SQL ETL")
        agent.mark_applied_manually(job_id)
        self.assertEqual(radar.job(job_id)["bot_replies"], 0)


class GmailExpiryTests(unittest.TestCase):
    def test_revoked_token_raises_gmail_expired_and_cycle_reports_it(self):
        from google.auth.exceptions import RefreshError
        with tempfile.TemporaryDirectory() as temp:
            secrets = Path(temp)
            (secrets / "credentials.json").write_text("{}", encoding="utf-8")
            (secrets / "token_main.json").write_text("{}", encoding="utf-8")
            creds = MagicMock(expired=True, refresh_token="r")
            creds.refresh.side_effect = RefreshError("invalid_grant: Token has been expired or revoked.")
            with patch.object(radar, "SECRETS", secrets), \
                 patch.object(radar, "gmail_account", return_value="me@example.org"), \
                 patch("google.oauth2.credentials.Credentials.from_authorized_user_file", return_value=creds):
                with self.assertRaises(radar.GmailExpired) as caught:
                    radar.gmail_service()
                self.assertIn("me@example.org", str(caught.exception))
                with patch.object(agent, "LOCK", secrets / "agent.lock"), \
                     patch.object(agent, "PROGRESS", secrets / "progress.json"), \
                     patch.object(radar, "DB_PATH", secrets / "radar.sqlite3"), \
                     patch.object(agent.vigencia, "sweep", return_value=[]), \
                     patch.object(radar, "config", return_value={"autopilot": {}}), \
                     patch.object(agent, "collect_due", return_value=False), \
                     patch.object(agent, "missing_cvs", return_value=[]), \
                     patch.object(agent, "apply_exclusions", return_value=0), \
                     patch.object(agent, "triage_manual", return_value=0), \
                     patch.object(agent, "progress"), patch.object(agent, "queue_size", return_value=0):
                    report = agent.run()
        self.assertTrue(any("Venció la autorización de Gmail" in e for e in report["errors"]))


FIXTURES = Path(__file__).parent / "fixtures"


class StartupsArgentinaTests(unittest.TestCase):
    def fixture(self, name: str) -> str:
        return (FIXTURES / name).read_text(encoding="utf-8")

    def test_list_page_cards_and_page_count(self):
        jobs, pages = radar.parse_startupsargentina_list(self.fixture("startupsargentina_list.html"))
        self.assertEqual(pages, 18)
        self.assertEqual(len(jobs), 3)
        first = jobs[0]
        self.assertEqual(first["external_id"], "51a67401-4d9e-4549-9d4d-534b7d2b77df")
        self.assertEqual(first["title"], "Junior Software Engineer")
        self.assertEqual(first["company"], "Canals")
        self.assertEqual(first["location"], "Colombia / Argentina / Brazil")
        self.assertEqual(first["remote"], "remote")
        self.assertEqual(first["url"], "https://www.startupsargentina.com/empleos/canals/"
                                       "51a67401-4d9e-4549-9d4d-534b7d2b77df/junior-software-engineer")
        self.assertEqual(jobs[1]["remote"], "onsite")
        self.assertEqual(jobs[2]["location"], "Argentina (Remote); Buenos Aires, Buenos Aires, Argentina")
        self.assertTrue(radar.eligible_location(jobs[2]))

    def test_detail_page_description_date_and_apply_link(self):
        detail = radar.parse_startupsargentina_detail(self.fixture("startupsargentina_detail.html"))
        self.assertIn("Python, TypeScript and React", detail["description"])
        self.assertIn("Tipo: FullTime", detail["description"])
        self.assertNotIn("Aplicar", detail["description"])
        self.assertTrue(detail["posted_at"].startswith("2026-10-22"))
        self.assertEqual(detail["apply_url"], "https://jobs.ashbyhq.com/canals/f5be2674-0d4b-406d-bc29-be5e657b8ac5/application")
        empty = radar.parse_startupsargentina_detail(self.fixture("startupsargentina_detail_empty.html"))
        self.assertNotIn("todavía no publicó", empty["description"])
        self.assertEqual(empty["apply_url"], "https://careers-meli.mercadolibre.com/es/positions?id=45017013")

    def test_fetch_reads_details_only_for_target_roles(self):
        pages = {"list": self.fixture("startupsargentina_list.html"),
                 "detail": self.fixture("startupsargentina_detail.html")}
        session = MagicMock()

        def get(url, params=None, timeout=None):
            response = MagicMock()
            response.text = pages["list"] if url.endswith("/empleos") else pages["detail"]
            return response
        session.get.side_effect = get
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(radar, "DB_PATH", Path(temp) / "radar.sqlite3"), \
             patch.object(radar, "browser_session", return_value=session), \
             patch.object(radar, "target_role", side_effect=lambda job: "engineer" in job["title"].lower()), \
             patch("time.sleep"):
            jobs = radar.fetch_startupsargentina({"startupsargentina": {"enabled": True, "max_pages": 2}})
        list_calls = [c for c in session.get.call_args_list if c.args[0].endswith("/empleos")]
        self.assertEqual(len(list_calls), 2)  # capped by max_pages, not the 18 pages of the site
        self.assertEqual(len(jobs), 3)  # same cards on both pages are not repeated
        canals = jobs[0]
        self.assertEqual(canals["url"], "https://jobs.ashbyhq.com/canals/f5be2674-0d4b-406d-bc29-be5e657b8ac5/application")
        self.assertIn("PostgreSQL", canals["description"])
        self.assertEqual(jobs[2]["description"], "")  # not a searched role: no detail request
        self.assertEqual(session.get.call_count, 3)

    def test_fetch_reuses_offers_whose_detail_was_already_read(self):
        session = MagicMock()
        session.get.return_value.text = self.fixture("startupsargentina_list.html")
        with tempfile.TemporaryDirectory() as temp,              patch.object(radar, "DB_PATH", Path(temp) / "radar.sqlite3"),              patch.object(radar, "browser_session", return_value=session),              patch.object(radar, "target_role", return_value=True),              patch("time.sleep"):
            with radar.connect() as db:
                radar.upsert(db, {"source": "startupsargentina", "external_id": "51a67401-4d9e-4549-9d4d-534b7d2b77df",
                                  "title": "Junior Software Engineer", "company": "Canals",
                                  "url": "https://jobs.ashbyhq.com/canals/x/application", "description": "Python"})
            jobs = radar.fetch_startupsargentina({"startupsargentina": {"max_pages": 1, "details_per_run": 1}})
        self.assertEqual(jobs[0]["url"], "https://jobs.ashbyhq.com/canals/x/application")
        self.assertEqual(jobs[0]["description"], "Python")
        self.assertEqual(session.get.call_count, 2)  # list page + the one detail allowed (second card), none for Canals


class SameOfferAndManualApplyTests(unittest.TestCase):
    setUp, tearDown, decision = AgentTests.setUp, AgentTests.tearDown, AgentTests.decision

    def job(self, external_id, title, company, source="indeed"):
        with radar.connect() as db:
            radar.upsert(db, {"source": source, "external_id": external_id, "title": title, "company": company,
                              "location": "Argentina", "url": "https://example.org/" + external_id,
                              "description": "Python SQL"})
            return db.execute("SELECT id FROM jobs WHERE source=? AND external_id=?",
                              (source, external_id)).fetchone()["id"]

    def test_company_key_joins_portal_spellings(self):
        self.assertEqual(radar.company_key("Mercado Livre"), radar.company_key("Mercado Libre"))
        self.assertEqual(radar.company_key("Acme S.A."), radar.company_key("ACME"))
        self.assertNotEqual(radar.company_key("Acme"), radar.company_key("Acmex"))

    def test_same_posting_on_two_portals_is_applied_once(self):
        first = self.job("1", "Data & Analytics Engineer", "Mercado Livre")
        second = self.job("2", "Data & Analytics Engineer", "Mercado Libre", source="startupsargentina")
        agent.mark_applied_manually(first)
        with patch.object(agent.llm, "ask") as ask:
            status = agent.apply(self.service, radar.job(second), self.cfg)
        self.assertEqual(status, "skipped")
        ask.assert_not_called()  # decided before spending tokens
        self.assertEqual(radar.job(second)["status"], "skipped")
        self.assertTrue(any("mismo aviso" in e["detail"] for e in radar.events()))

    def test_ack_goes_to_the_offer_it_names(self):
        apps = [{"id": 1, "title": "Software Engineer - Traffic & Platform Security", "company": "Mercado Libre",
                 "recipient": "", "sent_at": "2026-11-04T10:00:00+00:00"},
                {"id": 2, "title": "Data & Analytics Engineer", "company": "Mercado Libre", "recipient": "",
                 "sent_at": "2026-11-03T10:00:00+00:00"}]
        text = "Registramos tu aplicación para Mercado Libre. Puesto: Data & Analytics Engineer"
        self.assertEqual(agent.match_job("MELI People <noreplypeople@mercadolibre.com>", text, apps)["id"], 2)

    def test_ack_for_offer_left_to_the_user_marks_it_applied(self):
        job_id = self.job("7", "Data Engineer", "Mutt Data")
        with radar.connect() as db:
            db.execute("""INSERT INTO applications(job_id,recipient,subject,body,status,channel,updated_at)
                          VALUES(?,?,?,?,?,?,?)""", (job_id, "", "", "", "not_sent", "form", "2026-11-05T10:00:00+00:00"))
        radar.set_status(job_id, "action_needed", "No se pudo postular: hCaptcha")
        body = base64.urlsafe_b64encode("Hey Ana, thank you for applying to Data Engineer at Mutt Data".encode()).decode()
        message = {"id": "g1", "threadId": "th1", "internalDate": "1793990000000",
                   "payload": {"mimeType": "text/plain", "body": {"data": body},
                               "headers": [{"name": "From", "value": "Muttdata <no-reply@hire.lever.co>"},
                                           {"name": "Subject", "value": "Thank you for applying to Data Engineer"}]}}
        self.msgs.list.return_value.execute.return_value = {"messages": [{"id": "g1", "threadId": "th1"}]}
        self.msgs.get.return_value.execute.return_value = message
        report = {"errors": []}
        self.assertEqual(agent.detect_manual_applications(self.service, self.cfg, report), 1)
        record = radar.job(job_id)
        self.assertEqual((record["status"], record["channel"]), ("applied", "manual"))

    def test_portal_ack_and_ack_for_another_role(self):
        apps = [{"id": 1, "title": "Analista de Datos", "company": "Obra Social Union Personal",
                 "url": "https://www.bumeran.com.ar/empleos/1.html",
                 "login_url": "https://www.zonajobs.com.ar/login?returnTo=/empleos/1"},
                {"id": 2, "title": "Fullstack developer Specialist", "company": "Accenture", "url": "https://x.org/2"}]
        portal = agent.via_portal("Zonajobs <no_reply@zonajobs.com.ar>", "Te postulaste a Analista de Datos", apps)
        self.assertEqual(portal["id"], 1)
        other = agent.match_job("Accenture <accenture@myworkday.com>",
                                "Thanks for applying for the role of Changemakers Program at Accenture", apps)
        self.assertEqual(other["id"], 2)  # company matches...
        self.assertNotIn(radar.title_key(other["title"]), radar.title_key("Changemakers Program"))  # ...title doesn't

    def test_form_left_for_the_user_survives_cycles_until_it_expires(self):
        held = self.job("5", "Data Engineer", "Hold Co")  # a hold only lasts while its offer waits for the user
        radar.set_status(held, "action_needed")
        agent.set_hold(held, 60)
        with patch.object(agent, "IS_WINDOWS", True):  # on Linux the shared Chrome is never closed nor blocked
            with patch("subprocess.run") as kill:
                agent.close_agent_edge()
                kill.assert_not_called()
                agent.close_agent_edge(force=True)
                kill.assert_called_once()
            self.assertEqual(agent.apply_form(self.service, {"id": 9}, self.cfg, self.decision(""), {}), "new")
        agent.mark_applied_manually(self.job("8", "Data Engineer", "Acme"))
        self.assertIsNotNone(agent.hold_info())  # another offer: the hold stays
        agent.clear_hold(held)
        self.assertIsNone(agent.hold_info())


SA_ROWS_2026_11 = (
    '<main><p>Página 1 de 19</p><ul class="QJqgLW_list">'
    '<li><a class="QJqgLW_row" href="/empleos/mercado-libre/15493dab-b11b-4d76-8886-49f1554771a1/analista-de-datos">'
    '<div class="startup-logo"><span>ML</span><img alt=""/></div><div><strong>Analista de Datos</strong>'
    '<span><b>Mercado Libre</b> · Capital Federal, Argentina · Híbrido · hoy</span></div></a></li>'
    '<li><a class="QJqgLW_row" href="/empleos/technisys/81f28a04-afd4-4431-b8f1-0c62195e38ff/software-analyst">'
    '<div class="startup-logo"><span>T</span></div><div><strong>Software Analyst</strong>'
    '<span><b>Technisys</b> · Argentina · Colombia · hace 5 meses</span></div></a></li>'
    '</ul></main>')


class StartupsArgentina2026Tests(unittest.TestCase):
    def test_list_rows_layout_of_november_2026(self):
        jobs, pages = radar.parse_startupsargentina_list(SA_ROWS_2026_11)
        self.assertEqual(pages, 19)
        self.assertEqual([j["company"] for j in jobs], ["Mercado Libre", "Technisys"])
        self.assertEqual(jobs[0]["title"], "Analista de Datos")
        self.assertEqual(jobs[0]["location"], "Capital Federal, Argentina")
        self.assertEqual(jobs[0]["remote"], "hybrid")
        self.assertEqual(jobs[0]["external_id"], "15493dab-b11b-4d76-8886-49f1554771a1")
        self.assertEqual(jobs[1]["location"], "Argentina / Colombia")  # the age is not a place
        self.assertTrue(jobs[1]["posted_at"])


class LocationRules2026Tests(unittest.TestCase):
    RULES = {"local_places": ["caba", "capital federal", "buenos aires", "gba"],
             "residency_regions": ["us", "united states", "uk"],
             "work_permit_patterns": [r"authorized to work in (the )?(us|united states)\b"]}

    def block(self, **job):
        return agent.location_block({"title": "Data Engineer", "description": "", **job}, self.RULES) or \
            agent.work_permit_block({"title": "Data Engineer", "description": "", **job}, self.RULES)

    def test_remote_abroad_and_hybrid_in_caba_are_fine(self):
        self.assertEqual(self.block(location="New York", remote="remote"), "")
        self.assertEqual(self.block(location="Capital Federal", remote="Híbrido",
                                    description="Híbrido: 2 días presencial en la oficina"), "")

    def test_onsite_or_hybrid_outside_caba_gba_and_country_only_remote_are_out(self):
        self.assertIn("fuera de CABA/GBA", self.block(location="Córdoba", remote="Presencial"))
        self.assertIn("fuera de CABA/GBA", self.block(location="Bristol", description="Hybrid, 3 days in office"))
        self.assertIn("residentes", self.block(location="Remote - US"))
        self.assertIn("permiso", self.block(location="Remote", description="Must be authorized to work in the US."))



class AvailabilityTests(unittest.TestCase):
    """Disponibilidad para entrevistas (reglas e eventos inyectados: sin red, sin Gmail ni calendario)."""

    def setUp(self):
        import availability
        from datetime import datetime
        from zoneinfo import ZoneInfo
        self.av = availability
        self.zone = ZoneInfo("America/Argentina/Buenos_Aires")
        self.now = datetime(2026, 12, 7, 8, 0, tzinfo=self.zone)  # lunes 07/12
        self.rules = {
            "zona": "America/Argentina/Buenos_Aires",
            "entrevistas": {"dias": ["lun", "mar", "mie", "jue", "vie"], "desde": "09:00", "hasta": "18:00",
                            "duracion_min": 45, "margen_min": 15, "aviso_minimo_horas": 20, "max_por_dia": 2},
            "bloques_fijos": [{"dias": ["mar"], "desde": "17:00", "hasta": "18:30", "motivo": "cursada"}],
            "fechas_bloqueadas": [{"desde": "2026-12-10", "hasta": "2026-12-11", "motivo": "viaje"}],
            "todo_el_dia_bloquea": ["viaje", "surf"],
            "antes_de_eventos": [{"titulo_contiene": ["UTN", "Final", "Recu", "Parcial"], "minutos": 120}],
        }

    def at(self, day, hour, minute=0):
        from datetime import datetime
        return datetime(2026, 12, day, hour, minute, tzinfo=self.zone)

    def starts(self, slots, day):
        return [f"{s:%H:%M}" for s, _ in slots if s.day == day]

    def test_window_weekdays_and_notice(self):
        slots = self.av.free_slots(10, now=self.now, rules=self.rules, events=[])
        self.assertTrue(slots)
        self.assertEqual({s.weekday() for s, _ in slots} & {5, 6}, set())  # sin fin de semana
        self.assertTrue(all(s >= self.at(8, 4) for s, _ in slots))  # 20 h de aviso desde lun 08:00: martes 04:00 en adelante
        self.assertEqual(self.starts(slots, 7), [])  # hoy no alcanza el aviso
        tuesday = self.starts(slots, 8)
        self.assertEqual(tuesday[0], "09:00")
        self.assertEqual(int((slots[0][1] - slots[0][0]).total_seconds()), 45 * 60)
        self.assertTrue(all(h <= "17:15" for h in tuesday))  # termina a las 18:00 como máximo

    def test_fixed_block_and_blocked_dates(self):
        slots = self.av.free_slots(10, now=self.now, rules=self.rules, events=[])
        self.assertNotIn("16:30", self.starts(slots, 8))  # martes: bloque 17:00 a 18:30 con margen
        self.assertEqual(self.starts(slots, 10), [])  # fecha bloqueada
        self.assertEqual(self.starts(slots, 11), [])
        self.assertIn("16:30", self.starts(slots, 9))  # el miércoles no hay bloque

    def test_timed_event_blocks_with_margin(self):
        events = [{"calendar": "ritzy", "start": "2026-12-09T11:00:00-03:00", "end": "2026-12-09T12:00:00-03:00", "title": "Daily"}]
        starts = self.starts(self.av.free_slots(10, now=self.now, rules=self.rules, events=events), 9)
        self.assertNotIn("10:30", starts)  # 10:30 a 11:15 pisa el margen de 15 min antes
        self.assertNotIn("12:00", starts)  # y el de después
        self.assertIn("12:30", starts)
        self.assertIn("09:30", starts)  # 09:30 a 10:15 llega con margen

    def test_all_day_events_block_only_by_title(self):
        events = [{"calendar": "personal", "start": "2026-12-09", "end": "2026-12-10", "title": "Surf en Mar del Plata"},
                  {"calendar": "personal", "start": "2026-12-08", "end": "2026-12-09", "title": "Cumpleaños de Ana"}]
        slots = self.av.free_slots(10, now=self.now, rules=self.rules, events=events)
        self.assertEqual(self.starts(slots, 9), [])  # «surf», sin importar mayúsculas
        self.assertTrue(self.starts(slots, 8))  # el cumpleaños no bloquea
        accent = {**self.rules, "todo_el_dia_bloquea": ["cumpleaños"]}
        self.assertEqual(self.starts(self.av.free_slots(10, now=self.now, rules=accent, events=events), 8), [])
        multi = [{"start": "2026-12-08", "end": "2026-12-10", "title": "VIAJE a Córdoba", "calendar": "personal"}]
        slots = self.av.free_slots(10, now=self.now, rules=self.rules, events=multi)
        self.assertEqual(self.starts(slots, 8) + self.starts(slots, 9), [])  # fin exclusivo: el 10 ya está bloqueado por fecha
        self.assertEqual(self.starts(slots, 10), [])

    def test_max_per_day_counts_interview_events(self):
        events = [{"start": "2026-12-09T10:00:00-03:00", "end": "2026-12-09T10:45:00-03:00", "title": "Entrevista Acme", "calendar": "personal"},
                  {"start": "2026-12-09T15:00:00-03:00", "end": "2026-12-09T15:45:00-03:00", "title": "Interview with Beta", "calendar": "personal"}]
        self.assertEqual(self.starts(self.av.free_slots(10, now=self.now, rules=self.rules, events=events), 9), [])
        one = events[:1]
        self.assertTrue(self.starts(self.av.free_slots(10, now=self.now, rules=self.rules, events=one), 9))

    def test_travel_time_before_university_events(self):
        # Parcial a las 17:00: las 2 h anteriores (más margen) no se ofrecen; con otro título, sí.
        event = {"start": "2026-12-09T17:00:00-03:00", "end": "2026-12-09T19:00:00-03:00", "title": "Parcial de Sistemas Operativos", "calendar": "personal"}
        starts = self.starts(self.av.free_slots(10, now=self.now, rules=self.rules, events=[event]), 9)
        self.assertNotIn("15:30", starts)
        self.assertNotIn("15:00", starts)
        self.assertNotIn("16:00", starts)
        self.assertIn("13:30", starts)  # 13:30 a 14:15 queda antes de las 14:45 (17:00 - 2 h - 15 min margen)
        other = {**event, "title": "Cena con amigos"}
        starts = self.av.free_slots(10, now=self.now, rules=self.rules, events=[other])
        self.assertIn("15:00", self.starts(starts, 9))
        recu = {**event, "title": "RECUPERATORIO de física"}  # sin importar mayúsculas
        self.assertNotIn("15:00", self.starts(self.av.free_slots(10, now=self.now, rules=self.rules, events=[recu]), 9))

    def test_all_day_does_not_trigger_travel_block(self):
        event = {"start": "2026-12-09", "end": "2026-12-10", "title": "UTN: Turno de exámenes finales", "calendar": "personal"}
        self.assertTrue(self.starts(self.av.free_slots(10, now=self.now, rules=self.rules, events=[event]), 9))

    def test_is_free_reasons(self):
        free, why = self.av.is_free(self.at(9, 10, 15), 45, now=self.now, rules=self.rules, events=[])
        self.assertTrue(free, why)  # no hace falta que caiga en la grilla de 30 min
        for day, hour, minute, expected in [(12, 10, 0, "sábado"), (9, 8, 0, "horario"), (9, 17, 30, "horario"),
                                            (10, 10, 0, "bloqueado"), (8, 16, 30, "bloque fijo"), (7, 10, 0, "aviso")]:
            free, why = self.av.is_free(self.at(day, hour, minute), 45, now=self.now, rules=self.rules, events=[])
            self.assertFalse(free)
            self.assertIn(expected, why)
        busy = [{"start": "2026-12-09T10:00:00-03:00", "end": "2026-12-09T11:00:00-03:00", "title": "Reunión", "calendar": "ritzy"}]
        free, why = self.av.is_free(self.at(9, 10, 30), 45, now=self.now, rules=self.rules, events=busy)
        self.assertFalse(free)
        self.assertIn("calendario", why)

    def test_unreadable_sources_never_guess(self):
        with patch.object(self.av, "load_rules", return_value=(None, "no existe la nota")):
            self.assertEqual(self.av.free_slots(10, now=self.now, events=[]), [])
            free, why = self.av.is_free(self.at(9, 10), 45, now=self.now, events=[])
            self.assertFalse(free)
            self.assertIn("nota", why)
            self.assertEqual(self.av.slots_or_reason(10, now=self.now, events=[])[1], "no existe la nota")
        with patch.object(self.av, "load_events", return_value=(None, "no pude leer el calendario")):
            slots, why = self.av.slots_or_reason(10, now=self.now, rules=self.rules)
            self.assertEqual(slots, [])
            self.assertIn("calendario", why)
            self.assertFalse(self.av.is_free(self.at(9, 10), 45, now=self.now, rules=self.rules)[0])

    def test_load_rules_reads_first_yaml_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            note = Path(tmp) / "Disponibilidad.md"
            note.write_text("# Disponibilidad\n\n```yaml\nzona: America/Argentina/Buenos_Aires\nentrevistas: {dias: [lun], desde: \"09:00\", "
                            "hasta: \"12:00\", duracion_min: 30}\nfechas_bloqueadas:\n  - {desde: 2026-12-04, hasta: 2026-12-06}\n```\n\n```yaml\notro: 1\n```\n",
                            encoding="utf-8")
            rules, why = self.av.load_rules(note)
            self.assertEqual(why, "")
            self.assertEqual(rules["entrevistas"]["duracion_min"], 30)
            self.assertNotIn("otro", rules)
            self.assertEqual(self.av.load_rules(Path(tmp) / "no-existe.md")[0], None)
            note.write_text("sin bloque", encoding="utf-8")
            self.assertIn("yaml", self.av.load_rules(note)[1])
        from datetime import date
        # el YAML sin comillas entrega objetos date: también bloquean
        rules = {**self.rules, "fechas_bloqueadas": [{"desde": date(2026, 12, 8), "hasta": date(2026, 12, 8)}]}
        self.assertEqual(self.starts(self.av.free_slots(10, now=self.now, rules=rules, events=[]), 8), [])

    def test_slots_text_spreads_days_with_timezone(self):
        slots = self.av.free_slots(10, now=self.now, rules=self.rules, events=[])
        text = self.av.slots_text(slots, "es")
        lines = [x for x in text.splitlines() if x.startswith("- ")]
        self.assertIn(len(lines), (3, 4))
        self.assertIn("ART", text)
        self.assertIn("UTC-3", text)
        self.assertEqual(len({x.split(",")[0] for x in lines}), len(lines))  # días distintos
        english = self.av.slots_text(slots, "en")
        self.assertIn("ART / UTC-3", english)
        self.assertIn(" to ", english)
        self.assertRegex(english, r"- (Monday|Tuesday|Wednesday|Thursday|Friday) ")
        self.assertEqual(self.av.slots_text([], "es"), "")
        self.assertIn("inicios 09:00 a", self.av.slots_summary(slots))


def _mail(sender, auth, reply_to="", thread="t1"):
    headers = [{"name": "From", "value": sender}]
    if auth:
        headers.append({"name": "Authentication-Results", "value": auth})
    if reply_to:
        headers.append({"name": "Reply-To", "value": reply_to})
    return {"id": "m1", "threadId": thread, "payload": {"headers": headers}}


class VerifySenderTests(unittest.TestCase):
    GOOD = "mx.google.com; dkim=pass header.i=@{d} header.s=s1; spf=pass smtp.mailfrom=ana@{d}; dmarc=pass (p=NONE) header.from={d}"
    APP = {"id": 1, "company": "Acme Robotics", "recipient": "jobs@acme.com", "channel": "email",
           "sent_at": "2026-11-20T10:00:00+00:00", "thread_id": "t1"}

    def check(self, sender, auth, app=None, reply_to=""):
        return agent.verify_sender(_mail(sender, auth, reply_to), app or self.APP)

    def test_application_domain_authenticated(self):
        ok, why = self.check("Ana <ana@acme.com>", self.GOOD.format(d="acme.com"))
        self.assertTrue(ok, why)

    def test_company_name_in_domain(self):
        app = {**self.APP, "recipient": "jobs@otra.com"}
        ok, why = self.check("Ana <ana@acmerobotics.io>", self.GOOD.format(d="acmerobotics.io"), app)
        self.assertTrue(ok, why)

    def test_known_ats_domain(self):
        app = {**self.APP, "recipient": "x@otra.com", "company": "Zeta"}
        ok, why = self.check("Zeta <no-reply@hire.lever.co>", self.GOOD.format(d="hire.lever.co"), app)
        self.assertTrue(ok, why)

    def test_unrelated_domain_rejected(self):
        ok, why = self.check("Ana <ana@malicioso.xyz>", self.GOOD.format(d="malicioso.xyz"))
        self.assertFalse(ok)
        self.assertIn("malicioso.xyz", why)

    def test_free_mail_is_not_coherent(self):
        app = {**self.APP, "recipient": "yo@gmail.com", "company": "Gmail Corp"}
        ok, _ = self.check("Ana <ana@gmail.com>", self.GOOD.format(d="gmail.com"), app)
        self.assertFalse(ok)

    def test_failed_or_missing_authentication(self):
        ok, why = self.check("Ana <ana@acme.com>", "mx.google.com; dkim=pass header.i=@acme.com; dmarc=fail header.from=acme.com")
        self.assertFalse(ok)
        self.assertIn("DMARC", why)
        self.assertFalse(self.check("Ana <ana@acme.com>", "")[0])
        self.assertFalse(self.check("Ana <ana@acme.com>", "mx.google.com; dkim=none; spf=softfail smtp.mailfrom=ana@acme.com")[0])
        # dkim pass pero de otro dominio: no autentica al From
        self.assertFalse(self.check("Ana <ana@acme.com>", "mx.google.com; dkim=pass header.i=@spammer.net")[0])
        # un Authentication-Results falsificado por otro servidor no vale
        self.assertFalse(self.check("Ana <ana@acme.com>", "evil.example.org; dkim=pass header.i=@acme.com")[0])

    def test_reply_to_must_also_be_coherent(self):
        ok, why = self.check("Ana <ana@acme.com>", self.GOOD.format(d="acme.com"), reply_to="Ana <ana@captura.xyz>")
        self.assertFalse(ok)
        self.assertIn("captura.xyz", why)

    def test_outreach_goes_to_the_human(self):
        app = {**self.APP, "channel": "inbound", "sent_at": "2026-11-20T10:00:00+00:00"}
        ok, why = self.check("Ana <ana@agileengineqq.us>", self.GOOD.format(d="agileengineqq.us"), {**app, "company": "AgileEngine"})
        self.assertFalse(ok)
        self.assertEqual(why, "outreach sin postulación: verificá que el puesto exista en la web oficial")

    def test_authentication_results_parsing_via_arc(self):
        message = _mail("Ana <ana@acme.com>", "")
        message["payload"]["headers"].append({"name": "ARC-Authentication-Results",
                                              "value": "i=1; mx.google.com; spf=pass smtp.mailfrom=ana@acme.com; dmarc=pass header.from=acme.com"})
        self.assertTrue(agent.verify_sender(message, self.APP)[0])


class PendingReminderTests(unittest.TestCase):
    def test_reminder_text_lists_everything(self):
        from datetime import datetime, timezone
        rows = [{"id": 1, "company": "Acme", "title": "Data Engineer", "thread_id": "abc123", "note": "Entrevista con IA: https://x.test/i",
                 "first_at": "2026-11-23T15:00:00+00:00", "alert": "abc123:Entrevista con IA"},
                {"id": 2, "company": "Beta", "title": "", "thread_id": "", "note": "", "first_at": "2026-12-01T12:00:00+00:00",
                 "alert": "abc:Elegí horario en el link"}]
        subject, body = agent.reminder_text(rows, datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc))
        self.assertEqual(subject, "Pendientes tuyos (2)")
        self.assertIn("Acme · Data Engineer", body)
        self.assertIn("Esperando desde 23/11 (8 días)", body)
        self.assertIn("Entrevista con IA: https://x.test/i", body)
        self.assertIn("https://mail.google.com/mail/u/0/#all/abc123", body)
        self.assertIn("Esperando desde 01/12 (0 días)", body)
        self.assertIn("Elegí horario en el link", body)  # sin nota: sale del texto de la alerta


if __name__ == "__main__":
    unittest.main()
