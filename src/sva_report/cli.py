from __future__ import annotations

import argparse
from datetime import date, datetime
import json
from zoneinfo import ZoneInfo

from .audit import AuditStore, operation_lock
from .config import Settings
from .database import connect, diagnose, safe_database_error
from .errors import AutomationError
from .logging_setup import configure_logging
from .mail import SSHSendmailAdapter
from .periods import seven_month_window
from .pipeline import generate_report, load_manifest, scheduled_run, send_report, send_test_email


def _date(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD") from exc


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(description="Tráfico depurado de BSCS IX de SVA desde ODSCBIO")
    sub = command.add_subparsers(dest="command", required=True)
    periods = sub.add_parser("periods", help="mostrar la ventana móvil de siete meses")
    periods.add_argument("--as-of", type=_date, required=True)
    sub.add_parser("diagnose-db", help="probar ODSCBIO sin ejecutar el reporte")
    run = sub.add_parser("run", help="consultar ODSCBIO y generar ZIP/CSV; no envía correo")
    run.add_argument("--as-of", type=_date)
    send = sub.add_parser("send", help="enviar una corrida ya generada")
    send.add_argument("--run-id", required=True)
    send.add_argument("--retry-failed", action="store_true")
    sub.add_parser("scheduled", help="ejecutar los viernes y diariamente durante los últimos siete días")
    status = sub.add_parser("status", help="consultar el manifest de una corrida")
    status.add_argument("--run-id", required=True)
    sub.add_parser("test-mail-connection", help="probar SSH sin enviar correo")
    test_send = sub.add_parser("send-test-email", help="enviar una prueba al destinatario configurado")
    test_send.add_argument("--retry-failed", action="store_true")
    return command


def _print(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    if args.command == "periods":
        window = seven_month_window(args.as_of)
        _print({"as_of": args.as_of, "period_start": window.start, "period_end": window.end})
        return 0
    audit = None
    try:
        settings = Settings.load()
        configure_logging(settings.log_dir)
        audit = AuditStore(settings.output_dir)
        if args.command == "diagnose-db":
            settings.database.validate()
            with connect(settings.database) as connection:
                _print(diagnose(connection))
            return 0
        if args.command == "status":
            _, manifest = load_manifest(audit, args.run_id)
            _print(manifest)
            return 0
        if args.command == "test-mail-connection":
            _print(SSHSendmailAdapter(settings.mail).test_connection())
            return 0
        with operation_lock(settings.output_dir):
            if args.command == "run":
                settings.database.validate()
                as_of = args.as_of or datetime.now(ZoneInfo(settings.timezone)).date()
                run_id, directory, manifest = generate_report(settings, audit, as_of=as_of)
                _print({"run_id": run_id, "directory": str(directory), "state": manifest["state"]})
                return 0
            if args.command == "send":
                result = send_report(settings, audit, args.run_id, retry_failed=args.retry_failed)
                _print(result.__dict__)
                return 0 if result.status == "accepted_by_relay" else 2
            if args.command == "scheduled":
                settings.database.validate()
                today = datetime.now(ZoneInfo(settings.timezone)).date()
                result = scheduled_run(settings, audit, today=today)
                _print(result)
                return 0 if result["status"] in {
                    "NOT_SCHEDULED_DATE",
                    "REPORT_READY_MAIL_DISABLED",
                    "accepted_by_relay",
                    "NOT_RESENT",
                } else 2
            if args.command == "send-test-email":
                result = send_test_email(settings, audit, retry_failed=args.retry_failed)
                _print(result.__dict__)
                return 0 if result.status == "accepted_by_relay" else 2
        raise AutomationError("COMANDO_NO_IMPLEMENTADO")
    except AutomationError as exc:
        print(str(exc))
        return 2
    except Exception as exc:
        print(safe_database_error(exc))
        return 3
    finally:
        if audit is not None:
            audit.close()

