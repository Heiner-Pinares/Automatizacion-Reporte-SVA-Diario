from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import closing
from email import policy
from email.parser import BytesParser
from io import TextIOWrapper
from zipfile import ZipFile
import csv
import json
import os
import sqlite3
import unittest

from sva_report.audit import AuditStore
from sva_report.config import DatabaseSettings, MailSettings, Settings, read_secret
from sva_report.database import report_sql
from sva_report.errors import ConfigurationError, DuplicateOperationError, SecurityError
from sva_report.mail import MailResult, prepare_email
from sva_report.periods import cut_reference, is_month_end, schedule_reason, seven_month_window
from sva_report.pipeline import generate_report, scheduled_run, send_report, send_test_email


class FakeAdapter:
    def __init__(self, status="accepted_by_relay"):
        self.status = status
        self.calls = 0
        self.last_prepared = None

    def send(self, prepared):
        self.calls += 1
        self.last_prepared = prepared
        return MailResult(self.status, prepared.message_id, 0 if self.status == "accepted_by_relay" else None, 12)


class SequenceAdapter:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = 0

    def send(self, prepared):
        status = self.statuses[self.calls]
        self.calls += 1
        return MailResult(status, prepared.message_id, 0 if status == "accepted_by_relay" else 1, 12)


class SecurityAdapter:
    def __init__(self):
        self.calls = 0

    def send(self, _prepared):
        self.calls += 1
        raise SecurityError("CLAVE_SSH_MODIFICADA")


def settings_for(root: Path, *, test_mode=False, mail_enabled=True) -> Settings:
    known_hosts = root / "secrets" / "known_hosts"
    known_hosts.parent.mkdir(parents=True, exist_ok=True)
    known_hosts.write_text("host ssh-ed25519 AAAATEST\n", encoding="utf-8")
    password = root / "secrets" / "mail_password.txt"
    password.write_text("secret\n", encoding="utf-8")
    password.chmod(0o600)
    db_password = root / "secrets" / "db_password.txt"
    db_password.write_text("secret\n", encoding="utf-8")
    db_password.chmod(0o600)
    return Settings(
        database=DatabaseSettings(
            host="db.internal",
            port=1521,
            service_name="ODSCBIO",
            user="reader",
            password_file=db_password,
            mode="thin",
            client_lib_dir="",
            connect_timeout=10,
            call_timeout=30,
            batch_size=100,
        ),
        mail=MailSettings(
            enabled=mail_enabled,
            host="mail.internal",
            port=22,
            user="technical",
            password_file=password,
            known_hosts_file=known_hosts,
            sendmail_command="sendmail",
            from_email="reportes@claro.com.pe",
            from_name="Reporte SVA",
            reply_to="",
            connect_timeout=10,
            auth_timeout=10,
            banner_timeout=10,
            command_timeout=30,
            max_recipients=10,
            max_subject_length=300,
            max_message_bytes=10 * 1024 * 1024,
            max_output_bytes=65536,
            test_mode=test_mode,
            test_recipient="pruebas@claro.com.pe",
            test_subject_prefix="[PRUEBA]",
            retry_attempts=0,
            log_recipients=False,
        ),
        report_to=("c27826@claro.com.pe",),
        report_cc=("copia@claro.com.pe",),
        report_bcc=(),
        timezone="America/Lima",
        output_dir=root / "SALIDAS",
        log_dir=root / "LOGS",
        report_version="semanal-v1",
        schedule_weekday=5,
        daily_close_days=7,
        valid_cycles=(1, 3, 4, 5, 6, 8, 9, 10, 11, 12, 14, 16, 18, 19, 20, 22, 24, 25, 26, 28),
    )


def fake_rows(_window):
    yield [
        "ESCENARIO",
        "LINEA",
        "PERIODO",
        "CICLO",
        "DESC_PROD_USAGE_LONG_DESC",
        "TARRIF",
        "PROVEEDOR",
        "IMPORTE_SIN_IGV",
        "IMPORTE_IGV",
    ]
    yield ["DEPURADO", "0990000001", "202607", "06", "123|Producto", "123", "Proveedor", Decimal("10.50"), Decimal("12.39")]
    yield ["DEPURADO", "0990000002", "202612", "12", "=RIESGO", "456", "Proveedor", Decimal("20.00"), Decimal("23.60")]


class PeriodTests(unittest.TestCase):
    def test_seven_month_window_includes_current_month(self):
        self.assertEqual(seven_month_window(date(2026, 12, 31)).start, "202606")
        self.assertEqual(seven_month_window(date(2026, 12, 31)).end, "202612")
        self.assertEqual(seven_month_window(date(2026, 2, 28)).start, "202508")

    def test_month_end(self):
        self.assertTrue(is_month_end(date(2026, 2, 28)))
        self.assertFalse(is_month_end(date(2026, 12, 30)))
        self.assertTrue(is_month_end(date(2026, 12, 31)))

    def test_query_uses_dynamic_period_without_cycle_filter(self):
        sql = report_sql()
        self.assertIn("T.PERIODO >= :period_start", sql)
        self.assertNotIn("202606", sql)
        self.assertNotIn("T.CICLO", sql)

    def test_cut_reference_uses_sunday_to_saturday_and_valid_cycles(self):
        cycles = (1, 3, 4, 5, 6, 8, 9, 10, 11, 12, 14, 16, 18, 19, 20, 22, 24, 25, 26, 28)
        second = cut_reference(date(2026, 12, 11), cycles)
        self.assertEqual(second.number, 2)
        self.assertEqual(second.week_start, date(2026, 12, 6))
        self.assertEqual(second.week_end, date(2026, 12, 12))
        self.assertEqual(second.cycles, (6, 8, 9, 10, 11, 12))
        third = cut_reference(date(2026, 12, 18), cycles)
        self.assertEqual(third.number, 3)
        self.assertEqual(third.cycles, (14, 16, 18, 19))

    def test_schedule_is_friday_or_last_seven_days(self):
        self.assertEqual(schedule_reason(date(2026, 12, 11), 5, 7), "weekly")
        self.assertIsNone(schedule_reason(date(2026, 12, 24), 5, 7))
        self.assertEqual(schedule_reason(date(2026, 12, 25), 5, 7), "daily_close")
        self.assertEqual(schedule_reason(date(2026, 12, 31), 5, 7), "daily_close")


class SecretTests(unittest.TestCase):
    def test_secret_reads_one_line_without_logging_value(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "secret.txt"
            path.write_text("private-value\n", encoding="utf-8")
            path.chmod(0o600)
            self.assertEqual(read_secret(path, "TEST"), "private-value")

    def test_secret_rejects_multiline_and_insecure_permissions(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "secret.txt"
            path.write_text("one\ntwo\n", encoding="utf-8")
            path.chmod(0o600)
            with self.assertRaises(ConfigurationError):
                read_secret(path, "TEST")
            if os.name != "nt":
                path.write_text("one\n", encoding="utf-8")
                path.chmod(0o644)
                with self.assertRaises(SecurityError):
                    read_secret(path, "TEST")


class MailTests(unittest.TestCase):
    def test_mime_has_attachment_and_hides_bcc(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            settings = settings_for(root)
            attachment = root / "report.xlsx"
            attachment.write_bytes(b"xlsx")
            prepared = prepare_email(
                settings.mail,
                to="c27826@claro.com.pe",
                cc="cc@claro.com.pe",
                bcc="hidden@claro.com.pe",
                subject="Reporte",
                text_body="Contenido",
                attachment=attachment,
            )
            self.assertIn(b"report.xlsx", prepared.payload)
            self.assertNotIn(b"Bcc:", prepared.payload)
            self.assertEqual(len(prepared.envelope_recipients), 3)

    def test_header_injection_is_rejected(self):
        with TemporaryDirectory() as temp:
            settings = settings_for(Path(temp))
            with self.assertRaises(SecurityError):
                prepare_email(
                    settings.mail,
                    to="c27826@claro.com.pe\nBcc:x@claro.com.pe",
                    subject="Reporte",
                    text_body="Contenido",
                )
            with self.assertRaises(SecurityError):
                prepare_email(
                    settings.mail,
                    to="c27826@claro.com.pe",
                    subject="Reporte\nBcc: x",
                    text_body="Contenido",
                )

    def test_test_mode_redirects_original_recipient(self):
        with TemporaryDirectory() as temp:
            settings = settings_for(Path(temp), test_mode=True)
            prepared = prepare_email(
                settings.mail,
                to="c27826@claro.com.pe",
                subject="Reporte",
                text_body="Contenido",
            )
            self.assertEqual(prepared.envelope_recipients, ("pruebas@claro.com.pe",))
            self.assertIn(b"Destinatario original", prepared.payload)

    def test_missing_authorized_sender_blocks_send(self):
        with TemporaryDirectory() as temp:
            settings = settings_for(Path(temp))
            invalid_mail = MailSettings(**{**settings.mail.__dict__, "from_email": ""})
            with self.assertRaises(ConfigurationError):
                prepare_email(
                    invalid_mail,
                    to="c27826@claro.com.pe",
                    subject="Reporte",
                    text_body="Contenido",
                )

    def test_connection_check_does_not_require_sender(self):
        with TemporaryDirectory() as temp:
            settings = settings_for(Path(temp))
            connection_only = MailSettings(**{**settings.mail.__dict__, "from_email": "", "test_recipient": ""})
            connection_only.validate_connection()


class PipelineTests(unittest.TestCase):
    def test_report_zip_csv_evidence_and_manifest(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            settings = settings_for(root)
            audit = AuditStore(settings.output_dir)
            try:
                run_id, directory, manifest = generate_report(
                    settings,
                    audit,
                    as_of=date(2026, 12, 31),
                    row_source=fake_rows,
                )
                self.assertEqual(manifest["row_count"], 2)
                self.assertEqual(manifest["query_binds"], {"period_start": "202606"})
                archive_path = directory / manifest["archive"]["file"]
                with ZipFile(archive_path) as archive:
                    self.assertEqual(archive.namelist(), [manifest["archive"]["inner_file"]])
                    with archive.open(manifest["archive"]["inner_file"]) as binary:
                        rows = list(csv.reader(TextIOWrapper(binary, encoding="utf-8-sig", newline="")))
                self.assertEqual(rows[1][1], "0990000001")
                self.assertEqual(rows[2][4], "'=RIESGO")
                self.assertEqual(manifest["archive"]["format"], "zip-csv")
                with closing(sqlite3.connect(directory / "evidencia.sqlite")) as database:
                    self.assertEqual(database.execute("SELECT COUNT(*) FROM report_rows").fetchone()[0], 2)
                self.assertTrue(run_id.startswith("20"))
            finally:
                audit.close()

    def test_send_is_idempotent(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            settings = settings_for(root)
            audit = AuditStore(settings.output_dir)
            adapter = FakeAdapter()
            try:
                run_id, _, _ = generate_report(settings, audit, as_of=date(2026, 12, 31), row_source=fake_rows)
                result = send_report(settings, audit, run_id, adapter=adapter)
                self.assertEqual(result.status, "accepted_by_relay")
                self.assertIn(b'text/html', adapter.last_prepared.payload)
                message = BytesParser(policy=policy.default).parsebytes(adapter.last_prepared.payload)
                self.assertEqual(str(message["To"]), "c27826@claro.com.pe")
                self.assertEqual(str(message["Cc"]), "copia@claro.com.pe")
                self.assertIsNone(message["Bcc"])
                attachments = list(message.iter_attachments())
                self.assertEqual(len(attachments), 1)
                self.assertEqual(attachments[0].get_content_type(), "application/zip")
                html = next(
                    part.get_content()
                    for part in message.walk()
                    if part.get_content_type() == "text/html"
                )
                self.assertIn("Tráfico depurado de BSCS IX de SVA", html)
                self.assertIn("junio de 2026", html)
                self.assertIn("CORTE 5", str(message["Subject"]))
                with self.assertRaises(DuplicateOperationError):
                    send_report(settings, audit, run_id, adapter=adapter)
                self.assertEqual(adapter.calls, 1)
            finally:
                audit.close()

    def test_scheduler_only_runs_on_configured_day(self):
        with TemporaryDirectory() as temp:
            settings = settings_for(Path(temp))
            audit = AuditStore(settings.output_dir)
            try:
                result = scheduled_run(settings, audit, today=date(2027, 1, 2), row_source=fake_rows, adapter=FakeAdapter())
                self.assertEqual(result["status"], "NOT_SCHEDULED_DATE")
                self.assertEqual(result["weekly_iso_day"], 5)
                self.assertEqual(audit.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)
            finally:
                audit.close()

    def test_scheduler_does_not_reuse_manual_run_from_same_month(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            settings = settings_for(root)
            audit = AuditStore(settings.output_dir)
            try:
                manual_run, _, manual_manifest = generate_report(
                    settings,
                    audit,
                    as_of=date(2027, 1, 8),
                    row_source=fake_rows,
                )
                self.assertEqual(manual_manifest["trigger"], "manual")
                result = scheduled_run(
                    settings,
                    audit,
                    today=date(2027, 1, 8),
                    row_source=fake_rows,
                    adapter=FakeAdapter(),
                )
                self.assertNotEqual(result["run_id"], manual_run)
                scheduled_path, _ = audit.run(result["run_id"])
                scheduled_manifest = json.loads((scheduled_path / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(scheduled_manifest["trigger"], "scheduled")
                self.assertEqual(scheduled_manifest["as_of"], "2027-01-08")
                self.assertEqual(scheduled_manifest["scheduled_on"], "2027-01-08")
                self.assertEqual(scheduled_manifest["schedule_reason"], "weekly")
            finally:
                audit.close()

    def test_daily_close_allows_one_delivery_per_day(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            settings = settings_for(root)
            audit = AuditStore(settings.output_dir)
            try:
                first = scheduled_run(
                    settings,
                    audit,
                    today=date(2026, 12, 25),
                    row_source=fake_rows,
                    adapter=FakeAdapter(),
                )
                duplicate = scheduled_run(
                    settings,
                    audit,
                    today=date(2026, 12, 25),
                    row_source=fake_rows,
                    adapter=FakeAdapter(),
                )
                next_day = scheduled_run(
                    settings,
                    audit,
                    today=date(2026, 12, 26),
                    row_source=fake_rows,
                    adapter=FakeAdapter(),
                )
                self.assertEqual(first["status"], "accepted_by_relay")
                self.assertEqual(duplicate["status"], "NOT_RESENT")
                self.assertEqual(next_day["status"], "accepted_by_relay")
                self.assertNotEqual(first["run_id"], next_day["run_id"])
            finally:
                audit.close()

    def test_test_email_exception_is_recorded_and_can_retry(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            settings = settings_for(root, test_mode=True)
            audit = AuditStore(settings.output_dir)
            try:
                with self.assertRaises(SecurityError):
                    send_test_email(settings, audit, SecurityAdapter())
                result = send_test_email(
                    settings,
                    audit,
                    FakeAdapter(),
                    retry_failed=True,
                )
                self.assertEqual(result.status, "accepted_by_relay")
            finally:
                audit.close()

    def test_uncertain_result_is_never_resent(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            settings = settings_for(root)
            audit = AuditStore(settings.output_dir)
            adapter = FakeAdapter("uncertain")
            try:
                run_id, _, _ = generate_report(settings, audit, as_of=date(2026, 12, 31), row_source=fake_rows)
                self.assertEqual(send_report(settings, audit, run_id, adapter=adapter).status, "uncertain")
                with self.assertRaises(DuplicateOperationError):
                    send_report(settings, audit, run_id, retry_failed=True, adapter=adapter)
                self.assertEqual(adapter.calls, 1)
            finally:
                audit.close()

    def test_failed_result_requires_explicit_retry(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            settings = settings_for(root)
            audit = AuditStore(settings.output_dir)
            adapter = SequenceAdapter(["failed", "accepted_by_relay"])
            try:
                run_id, _, _ = generate_report(settings, audit, as_of=date(2026, 12, 31), row_source=fake_rows)
                self.assertEqual(send_report(settings, audit, run_id, adapter=adapter).status, "failed")
                with self.assertRaises(DuplicateOperationError):
                    send_report(settings, audit, run_id, adapter=adapter)
                self.assertEqual(
                    send_report(settings, audit, run_id, retry_failed=True, adapter=adapter).status,
                    "accepted_by_relay",
                )
                self.assertEqual(adapter.calls, 2)
            finally:
                audit.close()

    def test_security_error_cancels_and_blocks_retry(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            settings = settings_for(root)
            audit = AuditStore(settings.output_dir)
            adapter = SecurityAdapter()
            try:
                run_id, _, _ = generate_report(settings, audit, as_of=date(2026, 12, 31), row_source=fake_rows)
                with self.assertRaises(SecurityError):
                    send_report(settings, audit, run_id, adapter=adapter)
                with self.assertRaises(DuplicateOperationError):
                    send_report(settings, audit, run_id, retry_failed=True, adapter=adapter)
                self.assertEqual(adapter.calls, 1)
            finally:
                audit.close()


if __name__ == "__main__":
    unittest.main()

