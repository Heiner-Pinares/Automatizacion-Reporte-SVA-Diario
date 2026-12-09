from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os
import re

from .errors import ConfigurationError, SecurityError


ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError as exc:
        raise ConfigurationError("DEPENDENCIA_PENDIENTE: instale python-dotenv") from exc
    load_dotenv(ROOT / ".env", override=False)


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigurationError(f"CONFIGURACION_PENDIENTE: {name}")
    return value


def _integer(name: str, default: int, minimum: int = 1, maximum: int | None = None) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"CONFIGURACION_INVALIDA: {name}") from exc
    if value < minimum or (maximum is not None and value > maximum):
        raise ConfigurationError(f"CONFIGURACION_INVALIDA: {name}")
    return value


def _boolean(name: str, default: bool) -> bool:
    raw = os.getenv(name, "true" if default else "false").strip().lower()
    if raw not in {"true", "false", "1", "0", "yes", "no"}:
        raise ConfigurationError(f"CONFIGURACION_INVALIDA: {name}")
    return raw in {"true", "1", "yes"}


def project_path(value: str) -> Path:
    path = Path(value)
    return (path if path.is_absolute() else ROOT / path).resolve()


def _recipient_values(name: str, fallback: str = "", required: bool = False) -> tuple[str, ...]:
    raw = os.getenv(name, fallback)
    values = tuple(value.strip() for value in raw.split(",") if value.strip())
    if required and not values:
        raise ConfigurationError(f"CONFIGURACION_PENDIENTE: {name}")
    return values


def _cycle_values(name: str, fallback: str) -> tuple[int, ...]:
    raw_values = tuple(value.strip() for value in os.getenv(name, fallback).split(",") if value.strip())
    try:
        values = tuple(int(value) for value in raw_values)
    except ValueError as exc:
        raise ConfigurationError(f"CONFIGURACION_INVALIDA: {name}") from exc
    if not values or len(values) != len(set(values)) or any(value < 1 or value > 31 for value in values):
        raise ConfigurationError(f"CONFIGURACION_INVALIDA: {name}")
    return tuple(sorted(values))


def read_secret(path: Path, label: str) -> str:
    try:
        resolved = path.resolve(strict=True)
    except FileNotFoundError as exc:
        raise ConfigurationError(f"ARCHIVO_SECRETO_AUSENTE: {label}") from exc
    if not resolved.is_file():
        raise ConfigurationError(f"ARCHIVO_SECRETO_INVALIDO: {label}")
    if os.name != "nt" and resolved.stat().st_mode & 0o077:
        raise SecurityError(f"PERMISOS_INSEGUROS_EN_ARCHIVO_SECRETO: {label}")
    try:
        value = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ConfigurationError(f"ARCHIVO_SECRETO_NO_LEIBLE: {label}") from exc
    if value.endswith("\r\n"):
        value = value[:-2]
    elif value.endswith("\n"):
        value = value[:-1]
    if not value or "\r" in value or "\n" in value:
        raise ConfigurationError(f"ARCHIVO_SECRETO_VACIO_O_MULTILINEA: {label}")
    return value


@dataclass(frozen=True)
class DatabaseSettings:
    host: str
    port: int
    service_name: str
    user: str
    password_file: Path
    mode: str
    client_lib_dir: str
    connect_timeout: int
    call_timeout: int
    batch_size: int

    def validate(self) -> None:
        if not self.host or not self.service_name or not self.user:
            raise ConfigurationError("CONFIGURACION_ODSCBIO_INCOMPLETA")
        if self.mode not in {"thin", "thick"}:
            raise ConfigurationError("ODSCBIO_MODE_INVALIDO")
        if self.mode == "thick" and not self.client_lib_dir:
            raise ConfigurationError("ODSCBIO_CLIENT_LIB_DIR_PENDIENTE")
        if self.batch_size > 10000:
            raise ConfigurationError("ODSCBIO_BATCH_SIZE_INVALIDO")


@dataclass(frozen=True)
class MailSettings:
    enabled: bool
    host: str
    port: int
    user: str
    password_file: Path
    known_hosts_file: Path
    sendmail_command: str
    from_email: str
    from_name: str
    reply_to: str
    connect_timeout: int
    auth_timeout: int
    banner_timeout: int
    command_timeout: int
    max_recipients: int
    max_subject_length: int
    max_message_bytes: int
    max_output_bytes: int
    test_mode: bool
    test_recipient: str
    test_subject_prefix: str
    retry_attempts: int
    log_recipients: bool

    def validate_connection(self) -> None:
        if not self.enabled:
            raise ConfigurationError("ENVIO_DESHABILITADO: MAIL_ENABLED=false")
        if not self.host or not self.user:
            raise ConfigurationError("CONFIGURACION_MAIL_INCOMPLETA")
        if self.retry_attempts != 0:
            raise ConfigurationError("MAIL_RETRY_ATTEMPTS_DEBE_SER_0")
        if not self.known_hosts_file.is_file():
            raise ConfigurationError("MAIL_KNOWN_HOSTS_AUSENTE")

    def validate_for_send(self) -> None:
        self.validate_connection()
        if not self.from_email:
            raise ConfigurationError("MAIL_FROM_PENDIENTE")
        if self.test_mode and not self.test_recipient:
            raise ConfigurationError("MAIL_TEST_RECIPIENT_PENDIENTE")
        if not re.fullmatch(r"[A-Za-z0-9_./-]+", self.sendmail_command):
            raise SecurityError("MAIL_SENDMAIL_COMMAND_INVALIDO")


@dataclass(frozen=True)
class Settings:
    database: DatabaseSettings
    mail: MailSettings
    report_to: tuple[str, ...]
    report_cc: tuple[str, ...]
    report_bcc: tuple[str, ...]
    timezone: str
    output_dir: Path
    log_dir: Path
    report_version: str
    schedule_weekday: int
    daily_close_days: int
    valid_cycles: tuple[int, ...]

    @classmethod
    def load(cls) -> "Settings":
        _load_dotenv()
        db = DatabaseSettings(
            host=os.getenv("ODSCBIO_HOST", "").strip(),
            port=_integer("ODSCBIO_PORT", 1521, 1, 65535),
            service_name=os.getenv("ODSCBIO_SERVICE_NAME", "").strip(),
            user=os.getenv("ODSCBIO_USER", "").strip(),
            password_file=project_path(os.getenv("ODSCBIO_PASSWORD_FILE", "secrets/odscbio_password.txt")),
            mode=os.getenv("ODSCBIO_MODE", "thick").strip().lower(),
            client_lib_dir=os.getenv("ODSCBIO_CLIENT_LIB_DIR", "").strip(),
            connect_timeout=_integer("ODSCBIO_CONNECT_TIMEOUT", 15, 1, 300),
            call_timeout=_integer("ODSCBIO_CALL_TIMEOUT", 300, 1, 3600),
            batch_size=_integer("ODSCBIO_BATCH_SIZE", 1000, 1, 10000),
        )
        mail = MailSettings(
            enabled=_boolean("MAIL_ENABLED", False),
            host=os.getenv("MAIL_SSH_HOST", "").strip(),
            port=_integer("MAIL_SSH_PORT", 22, 1, 65535),
            user=os.getenv("MAIL_SSH_USER", "").strip(),
            password_file=project_path(os.getenv("MAIL_SSH_PASSWORD_FILE", "secrets/mail_ssh_password.txt")),
            known_hosts_file=project_path(os.getenv("MAIL_SSH_KNOWN_HOSTS_FILE", "secrets/mail_ssh_known_hosts")),
            sendmail_command=os.getenv("MAIL_SENDMAIL_COMMAND", "sendmail").strip(),
            from_email=os.getenv("MAIL_FROM", "").strip(),
            from_name=os.getenv("MAIL_FROM_NAME", "Tráfico depurado SVA").strip(),
            reply_to=os.getenv("MAIL_REPLY_TO", "").strip(),
            connect_timeout=_integer("MAIL_CONNECT_TIMEOUT", 10, 1, 300),
            auth_timeout=_integer("MAIL_AUTH_TIMEOUT", 10, 1, 300),
            banner_timeout=_integer("MAIL_BANNER_TIMEOUT", 10, 1, 300),
            command_timeout=_integer("MAIL_COMMAND_TIMEOUT", 30, 1, 3600),
            max_recipients=_integer("MAIL_MAX_RECIPIENTS", 10, 1, 100),
            max_subject_length=_integer("MAIL_MAX_SUBJECT_LENGTH", 200, 1, 998),
            max_message_bytes=_integer("MAIL_MAX_MESSAGE_BYTES", 10485760, 1024),
            max_output_bytes=_integer("MAIL_MAX_OUTPUT_BYTES", 65536, 1024, 1048576),
            test_mode=_boolean("MAIL_TEST_MODE", True),
            test_recipient=os.getenv("MAIL_TEST_RECIPIENT", "").strip(),
            test_subject_prefix=os.getenv("MAIL_TEST_SUBJECT_PREFIX", "[PRUEBA]").strip(),
            retry_attempts=_integer("MAIL_RETRY_ATTEMPTS", 0, 0, 0),
            log_recipients=_boolean("MAIL_LOG_RECIPIENTS", False),
        )
        legacy_recipient = os.getenv("REPORT_RECIPIENT", "")
        return cls(
            database=db,
            mail=mail,
            report_to=_recipient_values("REPORT_TO", legacy_recipient, required=True),
            report_cc=_recipient_values("REPORT_CC"),
            report_bcc=_recipient_values("REPORT_BCC"),
            timezone=os.getenv("REPORT_TIMEZONE", "America/Lima").strip(),
            output_dir=project_path(os.getenv("REPORT_OUTPUT_DIR", "SALIDAS")),
            log_dir=project_path(os.getenv("REPORT_LOG_DIR", "LOGS")),
            report_version=os.getenv("REPORT_VERSION", "v1").strip(),
            schedule_weekday=_integer("REPORT_SCHEDULE_WEEKDAY", 5, 1, 7),
            daily_close_days=_integer("REPORT_DAILY_CLOSE_DAYS", 7, 1, 14),
            valid_cycles=_cycle_values(
                "REPORT_VALID_CYCLES",
                "01,03,04,05,06,08,09,10,11,12,14,16,18,19,20,22,24,25,26,28",
            ),
        )

