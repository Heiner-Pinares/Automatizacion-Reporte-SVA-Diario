from __future__ import annotations

from contextlib import closing
from datetime import date, datetime
from hashlib import sha256
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo
import json
import logging
import sqlite3
import uuid

from . import __version__
from .audit import AuditStore
from .config import Settings
from .database import connect, iter_report_rows, report_sql
from .errors import AutomationError, DuplicateOperationError, SecurityError
from .export import create_report_xlsx
from .mail import MailResult, PreparedMail, SSHSendmailAdapter, prepare_email
from .model import decode_row, encode_row
from .periods import PeriodWindow, cut_reference, schedule_reason, seven_month_window


LOGGER = logging.getLogger("sva_report")
MONTH_NAMES = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)


def _period_label(period: str) -> str:
    value = str(period)
    if len(value) != 6 or not value.isdigit():
        return value
    month = int(value[4:6])
    if not 1 <= month <= 12:
        return value
    return f"{MONTH_NAMES[month - 1]} de {value[:4]}"


def _write_json(path: Path, payload: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, default=str),
        encoding="utf-8",
    )
    temporary.replace(path)


def _file_hash(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def _rows_from_evidence(path: Path):
    with closing(sqlite3.connect(path)) as database:
        for (payload,) in database.execute("SELECT payload FROM report_rows ORDER BY seq"):
            yield decode_row(payload)


def _default_row_source(settings: Settings, window: PeriodWindow):
    with connect(settings.database) as connection:
        yield from iter_report_rows(
            connection,
            window.start,
            settings.database.batch_size,
        )


def generate_report(
    settings: Settings,
    audit: AuditStore,
    *,
    as_of: date,
    row_source=None,
    trigger: str = "manual",
) -> tuple[str, Path, dict]:
    if trigger not in {"manual", "scheduled"}:
        raise AutomationError("TIPO_DE_EJECUCION_INVALIDO")
    window = seven_month_window(as_of)
    now = datetime.now(ZoneInfo(settings.timezone))
    run_id = f"{now:%Y%m%dT%H%M%S}_{window.start}_{window.end}_{uuid.uuid4().hex[:8]}"
    directory = settings.output_dir / run_id
    directory.mkdir(parents=True, exist_ok=False)
    audit.register_run(run_id, directory, window.start, window.end)
    evidence_path = directory / "evidencia.sqlite"
    excel_path = directory / f"trafico_depurado_bscs_ix_sva_{window.start}_{window.end}.xlsx"
    manifest_path = directory / "manifest.json"
    query_hash = sha256(report_sql().encode("utf-8")).hexdigest()
    manifest = {
        "run_id": run_id,
        "state": "STARTED",
        "version": __version__,
        "period_start": window.start,
        "period_end": window.end,
        "as_of": as_of.isoformat(),
        "trigger": trigger,
        "timezone": settings.timezone,
        "started_at": now.isoformat(),
        "query_sha256": query_hash,
        "query_binds": {"period_start": window.start},
        "source": "ODSCBIO",
        "mail": {
            "status": "pending",
            "recipient_count": len(settings.report_to) + len(settings.report_cc) + len(settings.report_bcc),
        },
    }
    _write_json(manifest_path, manifest)
    LOGGER.info("inicio de corrida", extra={"run_id": run_id, "stage": "query"})

    database: sqlite3.Connection | None = sqlite3.connect(evidence_path)
    try:
        database.execute("CREATE TABLE report_rows(seq INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        database.execute("CREATE TABLE metadata(name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        source = row_source(window) if row_source is not None else _default_row_source(settings, window)
        iterator = iter(source)
        try:
            columns = [str(value).upper() for value in next(iterator)]
        except StopIteration as exc:
            raise AutomationError("CONSULTA_NO_DEVOLVIO_METADATOS") from exc
        if not columns or len(columns) != len(set(columns)):
            raise AutomationError("COLUMNAS_DE_CONSULTA_INVALIDAS")
        database.execute("INSERT INTO metadata VALUES('columns',?)", (json.dumps(columns),))
        count = 0
        batch = []
        for row in iterator:
            count += 1
            if len(row) != len(columns):
                raise AutomationError("FILA_CON_NUMERO_DE_COLUMNAS_INVALIDO")
            batch.append((count, encode_row(row)))
            if len(batch) >= 500:
                database.executemany("INSERT INTO report_rows VALUES(?,?)", batch)
                database.commit()
                batch.clear()
        if batch:
            database.executemany("INSERT INTO report_rows VALUES(?,?)", batch)
        database.commit()
        database.close()
        database = None

        excel = create_report_xlsx(
            excel_path,
            columns,
            _rows_from_evidence(evidence_path),
            period_start=window.start,
            period_end=window.end,
            generated_at=now,
            row_count=count,
            query_sha256=query_hash,
        )
        state = "COMPLETE" if count else "NO_DATA"
        manifest.update(
            state=state,
            row_count=count,
            columns=columns,
            excel=excel,
            evidence={
                "file": evidence_path.name,
                "sha256": _file_hash(evidence_path),
                "bytes": evidence_path.stat().st_size,
            },
        )
        audit.event(run_id, state, {"row_count": count})
        LOGGER.info(
            "reporte generado",
            extra={"run_id": run_id, "stage": "export", "status": state, "row_count": count},
        )
    except Exception as exc:
        if database is not None:
            database.rollback()
        manifest.update(state="INCOMPLETE", error_type=type(exc).__name__)
        audit.event(run_id, "INCOMPLETE", {"error_type": type(exc).__name__})
        LOGGER.error(
            "corrida incompleta",
            extra={"run_id": run_id, "stage": "query_or_export", "status": "INCOMPLETE"},
        )
        raise
    finally:
        if database is not None:
            database.close()
        manifest["finished_at"] = datetime.now(ZoneInfo(settings.timezone)).isoformat()
        _write_json(manifest_path, manifest)
    return run_id, directory, manifest


def load_manifest(audit: AuditStore, run_id: str) -> tuple[Path, dict]:
    directory, _ = audit.run(run_id)
    path = directory / "manifest.json"
    if not path.is_file():
        raise AutomationError("MANIFEST_NO_ENCONTRADO")
    return directory, json.loads(path.read_text(encoding="utf-8"))


def _verify_artifact(directory: Path, descriptor: dict) -> Path:
    path = directory / descriptor["file"]
    if not path.is_file() or _file_hash(path) != descriptor["sha256"]:
        raise AutomationError("EVIDENCIA_CAMBIO: genere una nueva corrida")
    return path


def _mail_key(settings: Settings, manifest: dict) -> str:
    mode = "test" if settings.mail.test_mode else "real"
    destinations = (
        (settings.mail.test_recipient,)
        if settings.mail.test_mode
        else settings.report_to + settings.report_cc + settings.report_bcc
    )
    recipient_fingerprint = sha256(
        "|".join(address.casefold() for address in destinations).encode("utf-8")
    ).hexdigest()[:16]
    return ":".join(
        [
            "trafico-depurado-bscs-ix-sva",
            manifest["period_start"],
            manifest["period_end"],
            manifest.get("scheduled_on", manifest["as_of"]),
            recipient_fingerprint,
            mode,
            settings.report_version,
        ]
    )


def _mail_reference(settings: Settings, manifest: dict):
    reference_day = date.fromisoformat(manifest.get("scheduled_on", manifest["as_of"]))
    reference = cut_reference(reference_day, settings.valid_cycles)
    if reference.first_cycle is None or reference.last_cycle is None:
        cycle_label = "SIN CICLOS VALIDOS"
    else:
        cycle_label = f"CICLO {reference.first_cycle:02d} - CICLO {reference.last_cycle:02d}"
    subject = (
        "Trafico depurado de bscs IX de SVA - "
        f"CORTE {reference.number} ({cycle_label})"
    )
    return reference_day, reference, subject


def send_report(
    settings: Settings,
    audit: AuditStore,
    run_id: str,
    *,
    retry_failed: bool = False,
    adapter=None,
) -> MailResult:
    directory, manifest = load_manifest(audit, run_id)
    if manifest.get("state") not in {"COMPLETE", "NO_DATA"}:
        raise AutomationError("CORRIDA_NO_ENVIABLE")
    excel_path = _verify_artifact(directory, manifest["excel"])
    _verify_artifact(directory, manifest["evidence"])
    start_label = _period_label(manifest["period_start"])
    end_label = _period_label(manifest["period_end"])
    row_count = f"{int(manifest['row_count']):,}".replace(",", ".")
    reference_day, reference, subject = _mail_reference(settings, manifest)
    cycle_range = (
        f"{reference.first_cycle:02d} al {reference.last_cycle:02d}"
        if reference.first_cycle is not None and reference.last_cycle is not None
        else "sin ciclos válidos"
    )
    body = (
        "Estimados,\n\n"
        "Adjuntamos el reporte actualizado de tráfico depurado de BSCS IX de SVA, "
        "obtenido de ODSCBIO.\n\n"
        f"Corte: {reference.number}\n"
        f"Semana referencial: {reference.week_start:%d/%m/%Y} al {reference.week_end:%d/%m/%Y}\n"
        f"Ciclos referenciales: {cycle_range}\n"
        f"Fecha de actualización: {reference_day:%d/%m/%Y}\n"
        f"Periodo: {start_label} a {end_label}\n"
        f"Total de registros: {row_count}\n\n"
        "El detalle completo se encuentra en el archivo Excel adjunto.\n\n"
        "Saludos,\n"
        "Automatización Tráfico Depurado SVA\n\n"
        f"Referencia de ejecución: {run_id}"
    )
    html_body = f"""\
<!doctype html>
<html lang="es">
  <body style="margin:0;padding:0;background-color:#f3f4f6;font-family:Arial,Helvetica,sans-serif;color:#1f2937;">
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color:#f3f4f6;">
      <tr>
        <td align="center" style="padding:28px 12px;">
          <table role="presentation" width="640" cellspacing="0" cellpadding="0" border="0" style="width:640px;max-width:640px;background-color:#ffffff;border:1px solid #e5e7eb;">
            <tr>
              <td style="background-color:#c8102e;padding:18px 28px;color:#ffffff;">
                <div style="font-size:22px;line-height:28px;font-weight:bold;">Tráfico depurado de BSCS IX de SVA</div>
                <div style="font-size:13px;line-height:20px;margin-top:4px;color:#ffe5e9;">Corte {reference.number} · Actualización {reference_day:%d/%m/%Y}</div>
              </td>
            </tr>
            <tr>
              <td style="padding:28px;">
                <p style="margin:0 0 16px 0;font-size:15px;line-height:23px;">Estimados,</p>
                <p style="margin:0 0 22px 0;font-size:15px;line-height:23px;">Adjuntamos el reporte actualizado de tráfico depurado de BSCS IX de SVA obtenido de ODSCBIO.</p>
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="border-collapse:collapse;margin:0 0 22px 0;">
                  <tr>
                    <td style="width:42%;padding:11px 14px;background-color:#f9fafb;border:1px solid #e5e7eb;font-size:13px;font-weight:bold;">Semana referencial</td>
                    <td style="padding:11px 14px;border:1px solid #e5e7eb;font-size:14px;">{reference.week_start:%d/%m/%Y} al {reference.week_end:%d/%m/%Y}</td>
                  </tr>
                  <tr>
                    <td style="padding:11px 14px;background-color:#f9fafb;border:1px solid #e5e7eb;font-size:13px;font-weight:bold;">Ciclos referenciales</td>
                    <td style="padding:11px 14px;border:1px solid #e5e7eb;font-size:14px;">{escape(cycle_range)}</td>
                  </tr>
                  <tr>
                    <td style="padding:11px 14px;background-color:#f9fafb;border:1px solid #e5e7eb;font-size:13px;font-weight:bold;">Periodo inicial</td>
                    <td style="padding:11px 14px;border:1px solid #e5e7eb;font-size:14px;">{escape(start_label)}</td>
                  </tr>
                  <tr>
                    <td style="padding:11px 14px;background-color:#f9fafb;border:1px solid #e5e7eb;font-size:13px;font-weight:bold;">Periodo final</td>
                    <td style="padding:11px 14px;border:1px solid #e5e7eb;font-size:14px;">{escape(end_label)}</td>
                  </tr>
                  <tr>
                    <td style="padding:11px 14px;background-color:#f9fafb;border:1px solid #e5e7eb;font-size:13px;font-weight:bold;">Total de registros</td>
                    <td style="padding:11px 14px;border:1px solid #e5e7eb;font-size:14px;font-weight:bold;color:#c8102e;">{escape(row_count)}</td>
                  </tr>
                </table>
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color:#fff7ed;border-left:4px solid #f59e0b;">
                  <tr>
                    <td style="padding:12px 14px;font-size:13px;line-height:20px;color:#7c2d12;">El detalle completo se encuentra en el archivo Excel adjunto.</td>
                  </tr>
                </table>
                <p style="margin:24px 0 0 0;font-size:14px;line-height:22px;">Saludos,<br><strong>Automatización Tráfico Depurado SVA</strong></p>
              </td>
            </tr>
            <tr>
              <td style="padding:14px 28px;background-color:#f9fafb;border-top:1px solid #e5e7eb;font-size:11px;line-height:17px;color:#6b7280;">Referencia de ejecución: {escape(run_id)}</td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </body>
</html>"""
    prepared = prepare_email(
        settings.mail,
        to=settings.report_to,
        cc=settings.report_cc,
        bcc=settings.report_bcc,
        subject=subject,
        text_body=body,
        html_body=html_body,
        attachment=excel_path,
    )
    idempotency_key = _mail_key(settings, manifest)
    audit.reserve_mail(
        idempotency_key,
        run_id,
        prepared.message_id,
        allow_retry_failed=retry_failed,
    )
    sender = adapter or SSHSendmailAdapter(settings.mail)
    try:
        result = sender.send(prepared)
    except SecurityError:
        audit.update_mail(idempotency_key, "cancelled", {"error_type": "SECURITY_ERROR"})
        manifest["mail"] = {
            "status": "cancelled",
            "message_id": prepared.message_id,
            "error_type": "SECURITY_ERROR",
        }
        _write_json(directory / "manifest.json", manifest)
        audit.event(run_id, "MAIL_CANCELLED", {"message_id": prepared.message_id})
        raise
    except Exception:
        audit.update_mail(idempotency_key, "failed", {"error_type": "ADAPTER_EXCEPTION"})
        manifest["mail"] = {
            "status": "failed",
            "message_id": prepared.message_id,
            "error_type": "ADAPTER_EXCEPTION",
        }
        _write_json(directory / "manifest.json", manifest)
        audit.event(run_id, "MAIL_FAILED", {"message_id": prepared.message_id})
        raise

    audit.update_mail(
        idempotency_key,
        result.status,
        {"exit_code": result.exit_code, "error_type": result.error_type},
    )
    manifest["mail"] = {
        "status": result.status,
        "message_id": result.message_id,
        "exit_code": result.exit_code,
        "duration_ms": result.duration_ms,
        "error_type": result.error_type,
        "test_mode": settings.mail.test_mode,
    }
    _write_json(directory / "manifest.json", manifest)
    stage = {
        "accepted_by_relay": "ACCEPTED_BY_RELAY",
        "failed": "MAIL_FAILED",
        "uncertain": "MAIL_UNCERTAIN",
    }[result.status]
    audit.event(run_id, stage, {"message_id": result.message_id, "exit_code": result.exit_code})
    LOGGER.info(
        "resultado de correo",
        extra={
            "run_id": run_id,
            "stage": "mail",
            "status": result.status,
            "duration_ms": result.duration_ms,
            "message_id": result.message_id,
        },
    )
    return result


def scheduled_run(
    settings: Settings,
    audit: AuditStore,
    *,
    today: date,
    row_source=None,
    adapter=None,
) -> dict:
    reason = schedule_reason(today, settings.schedule_weekday, settings.daily_close_days)
    if reason is None:
        return {
            "status": "NOT_SCHEDULED_DATE",
            "date": today.isoformat(),
            "weekly_iso_day": settings.schedule_weekday,
            "daily_close_days": settings.daily_close_days,
        }
    report_as_of = today
    window = seven_month_window(report_as_of)
    run_id = None
    existing = audit.latest_complete(window.start, window.end)
    if existing is not None:
        _, existing_manifest = load_manifest(audit, existing)
        if (
            existing_manifest.get("trigger") == "scheduled"
            and existing_manifest.get("as_of") == report_as_of.isoformat()
            and existing_manifest.get("scheduled_on") == today.isoformat()
        ):
            run_id = existing
    if run_id is None:
        run_id, _, _ = generate_report(
            settings,
            audit,
            as_of=report_as_of,
            row_source=row_source,
            trigger="scheduled",
        )
        directory, generated_manifest = load_manifest(audit, run_id)
        generated_manifest["scheduled_on"] = today.isoformat()
        generated_manifest["schedule_reason"] = reason
        reference = cut_reference(today, settings.valid_cycles)
        generated_manifest["cut"] = {
            "number": reference.number,
            "week_start": reference.week_start.isoformat(),
            "week_end": reference.week_end.isoformat(),
            "cycles": [f"{cycle:02d}" for cycle in reference.cycles],
        }
        _write_json(directory / "manifest.json", generated_manifest)
    if not settings.mail.enabled:
        return {"status": "REPORT_READY_MAIL_DISABLED", "run_id": run_id}
    try:
        result = send_report(settings, audit, run_id, adapter=adapter)
        return {"status": result.status, "run_id": run_id, "message_id": result.message_id}
    except DuplicateOperationError as exc:
        return {"status": "NOT_RESENT", "run_id": run_id, "reason": str(exc)}


def send_test_email(
    settings: Settings,
    audit: AuditStore,
    adapter=None,
    *,
    retry_failed: bool = False,
) -> MailResult:
    if not settings.mail.test_mode:
        raise AutomationError("PRUEBA_BLOQUEADA: MAIL_TEST_MODE debe ser true")
    now = datetime.now(ZoneInfo(settings.timezone))
    prepared = prepare_email(
        settings.mail,
        to=settings.mail.test_recipient,
        subject=f"Prueba controlada de correo SVA {now:%Y-%m-%d %H:%M}",
        text_body=(
            "Esta es una prueba controlada del canal SSH/sendmail de la automatizacion SVA.\n"
            "No contiene datos de clientes ni adjuntos."
        ),
    )
    key = f"mail-test:{now:%Y%m%d%H}:{settings.mail.test_recipient.casefold()}"
    audit.reserve_mail(
        key,
        "MAIL_TEST",
        prepared.message_id,
        allow_retry_failed=retry_failed,
    )
    sender = adapter or SSHSendmailAdapter(settings.mail)
    try:
        result = sender.send(prepared)
    except Exception as exc:
        audit.update_mail(key, "failed", {"error_type": type(exc).__name__})
        raise
    audit.update_mail(key, result.status, {"exit_code": result.exit_code, "error_type": result.error_type})
    return result

