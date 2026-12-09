from __future__ import annotations

from dataclasses import dataclass
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path
from typing import Iterable
import re
import shlex
import time

from .config import MailSettings, read_secret
from .errors import ConfigurationError, SecurityError


ALLOWED_STATUSES = {
    "pending",
    "processing",
    "accepted_by_relay",
    "failed",
    "uncertain",
    "cancelled",
}


@dataclass(frozen=True)
class PreparedMail:
    payload: bytes
    message_id: str
    envelope_recipients: tuple[str, ...]
    original_recipients: tuple[str, ...]


@dataclass(frozen=True)
class MailResult:
    status: str
    message_id: str
    exit_code: int | None
    duration_ms: int
    stdout_summary: str = ""
    stderr_summary: str = ""
    error_type: str | None = None

    def __post_init__(self):
        if self.status not in ALLOWED_STATUSES:
            raise ValueError("Estado de correo invalido")


def _validate_email(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError("DIRECCION_DE_CORREO_VACIA")
    value = value.strip()
    if any(character in value for character in ("\r", "\n", "\x00")) or value.startswith("-"):
        raise SecurityError("DIRECCION_DE_CORREO_INVALIDA")
    try:
        from email_validator import EmailNotValidError, validate_email
    except ImportError as exc:
        raise ConfigurationError("DEPENDENCIA_PENDIENTE: instale email-validator") from exc
    try:
        return validate_email(value, check_deliverability=False).normalized
    except EmailNotValidError as exc:
        raise ConfigurationError("DIRECCION_DE_CORREO_INVALIDA") from exc


def _recipient_list(values: str | Iterable[str] | None) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        address = _validate_email(value)
        key = address.casefold()
        if key not in seen:
            seen.add(key)
            result.append(address)
    return result


def _validate_subject(subject: str, maximum: int) -> str:
    if not isinstance(subject, str) or not subject.strip():
        raise ConfigurationError("ASUNTO_VACIO")
    subject = subject.strip()
    if "\r" in subject or "\n" in subject:
        raise SecurityError("ASUNTO_CON_INYECCION_DE_CABECERA")
    if len(subject) > maximum:
        raise ConfigurationError("ASUNTO_EXCEDE_LIMITE")
    return subject


def prepare_email(
    settings: MailSettings,
    *,
    to: str | Iterable[str],
    subject: str,
    text_body: str,
    attachment: Path | None = None,
    html_body: str | None = None,
    cc: str | Iterable[str] | None = None,
    bcc: str | Iterable[str] | None = None,
) -> PreparedMail:
    settings.validate_for_send()
    from_email = _validate_email(settings.from_email)
    reply_to = _validate_email(settings.reply_to) if settings.reply_to else ""
    to_list = _recipient_list(to)
    cc_list = _recipient_list(cc)
    bcc_list = _recipient_list(bcc)
    original = tuple(dict.fromkeys(to_list + cc_list + bcc_list))
    if not original:
        raise ConfigurationError("SIN_DESTINATARIOS")

    if settings.test_mode:
        test_recipient = _validate_email(settings.test_recipient)
        to_list, cc_list, bcc_list = [test_recipient], [], []
        original_label = ", ".join(original)
        subject = f"{settings.test_subject_prefix} Destinatario original: {original_label} - {subject}"
        text_body = f"Modo de prueba. Destinatario original: {original_label}\n\n{text_body}"

    envelope = tuple(dict.fromkeys(to_list + cc_list + bcc_list))
    if len(envelope) > settings.max_recipients:
        raise ConfigurationError("LIMITE_DE_DESTINATARIOS_EXCEDIDO")
    subject = _validate_subject(subject, settings.max_subject_length)
    if not isinstance(text_body, str) or not text_body:
        raise ConfigurationError("CUERPO_TEXTO_VACIO")

    message = EmailMessage(policy=SMTP)
    message["From"] = formataddr((settings.from_name, from_email))
    message["To"] = ", ".join(to_list)
    if cc_list:
        message["Cc"] = ", ".join(cc_list)
    if reply_to:
        message["Reply-To"] = reply_to
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    domain = from_email.rsplit("@", 1)[1]
    message_id = make_msgid(domain=domain)
    message["Message-ID"] = message_id
    message.set_content(text_body)
    if html_body:
        message.add_alternative(html_body, subtype="html")

    if attachment is not None:
        resolved = attachment.resolve(strict=True)
        if not resolved.is_file() or resolved.suffix.lower() not in {".xlsx", ".zip"}:
            raise ConfigurationError("ADJUNTO_INVALIDO: solo se admite XLSX o ZIP")
        if resolved.suffix.lower() == ".xlsx":
            maintype = "application"
            subtype = "vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            maintype = "application"
            subtype = "zip"
        message.add_attachment(
            resolved.read_bytes(),
            maintype=maintype,
            subtype=subtype,
            filename=resolved.name,
        )

    payload = message.as_bytes(policy=SMTP)
    if len(payload) > settings.max_message_bytes:
        raise ConfigurationError("MENSAJE_EXCEDE_MAIL_MAX_MESSAGE_BYTES")
    return PreparedMail(payload, message_id, envelope, original)


def _summary(data: bytes, maximum: int = 2048) -> str:
    text = data[:maximum].decode("utf-8", errors="replace")
    return re.sub(r"[^\x09\x0A\x0D\x20-\x7E\u00A0-\uFFFF]", "?", text).strip()


class SSHSendmailAdapter:
    def __init__(self, settings: MailSettings):
        self.settings = settings

    def _client(self, password: str):
        try:
            import paramiko
        except ImportError as exc:
            raise ConfigurationError("DEPENDENCIA_PENDIENTE: instale paramiko") from exc
        client = paramiko.SSHClient()
        client.load_host_keys(str(self.settings.known_hosts_file))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        client.connect(
            hostname=self.settings.host,
            port=self.settings.port,
            username=self.settings.user,
            password=password,
            timeout=self.settings.connect_timeout,
            banner_timeout=self.settings.banner_timeout,
            auth_timeout=self.settings.auth_timeout,
            allow_agent=False,
            look_for_keys=False,
        )
        return client

    def test_connection(self) -> dict[str, str | int]:
        self.settings.validate_connection()
        password = read_secret(self.settings.password_file, "MAIL_SSH_PASSWORD_FILE")
        started = time.monotonic()
        client = None
        try:
            client = self._client(password)
            return {
                "status": "connection_ok",
                "duration_ms": round((time.monotonic() - started) * 1000),
            }
        except Exception as exc:
            self._raise_safe_connection_error(exc)
            raise AssertionError("unreachable")
        finally:
            password = ""
            if client is not None:
                client.close()

    @staticmethod
    def _raise_safe_connection_error(exc: Exception) -> None:
        try:
            import paramiko
        except ImportError:
            raise ConfigurationError("DEPENDENCIA_PENDIENTE: instale paramiko") from exc
        if isinstance(exc, paramiko.BadHostKeyException):
            raise SecurityError("CLAVE_SSH_MODIFICADA: Infraestructura debe confirmar el cambio") from exc
        if isinstance(exc, paramiko.AuthenticationException):
            raise SecurityError("AUTENTICACION_SSH_FALLIDA") from exc
        if isinstance(exc, paramiko.SSHException):
            raise SecurityError("CONEXION_SSH_RECHAZADA_O_CLAVE_DESCONOCIDA") from exc
        raise ConfigurationError("CONEXION_MAIL_NO_DISPONIBLE") from exc

    def send(self, prepared: PreparedMail) -> MailResult:
        self.settings.validate_for_send()
        started = time.monotonic()
        password = read_secret(self.settings.password_file, "MAIL_SSH_PASSWORD_FILE")
        client = None
        transmitted = False
        try:
            client = self._client(password)
            command = self.settings.sendmail_command + " -i " + " ".join(
                shlex.quote(address) for address in prepared.envelope_recipients
            )
            stdin, stdout, stderr = client.exec_command(
                command,
                timeout=self.settings.command_timeout,
            )
            stdin.write(prepared.payload)
            stdin.flush()
            stdin.channel.shutdown_write()
            stdin.close()
            transmitted = True
            channel = stdout.channel
            output = bytearray()
            errors = bytearray()
            deadline = time.monotonic() + self.settings.command_timeout
            while True:
                if channel.recv_ready():
                    output.extend(channel.recv(65536))
                if channel.recv_stderr_ready():
                    errors.extend(channel.recv_stderr(65536))
                if len(output) + len(errors) > self.settings.max_output_bytes:
                    return MailResult(
                        "uncertain",
                        prepared.message_id,
                        None,
                        round((time.monotonic() - started) * 1000),
                        error_type="RESPUESTA_REMOTA_EXCEDE_LIMITE",
                    )
                if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                    break
                if time.monotonic() > deadline:
                    return MailResult(
                        "uncertain",
                        prepared.message_id,
                        None,
                        round((time.monotonic() - started) * 1000),
                        _summary(bytes(output)),
                        _summary(bytes(errors)),
                        "TIMEOUT_DESPUES_DE_TRANSMITIR",
                    )
                time.sleep(0.05)
            exit_code = channel.recv_exit_status()
            status = "accepted_by_relay" if exit_code == 0 else "failed"
            return MailResult(
                status,
                prepared.message_id,
                exit_code,
                round((time.monotonic() - started) * 1000),
                _summary(bytes(output)),
                _summary(bytes(errors)),
                None if exit_code == 0 else "SENDMAIL_RECHAZO_MENSAJE",
            )
        except (ConfigurationError, SecurityError):
            raise
        except Exception as exc:
            if transmitted:
                return MailResult(
                    "uncertain",
                    prepared.message_id,
                    None,
                    round((time.monotonic() - started) * 1000),
                    error_type="CONEXION_PERDIDA_DESPUES_DE_TRANSMITIR",
                )
            try:
                self._raise_safe_connection_error(exc)
            except SecurityError:
                raise
            except ConfigurationError as safe_exc:
                return MailResult(
                    "failed",
                    prepared.message_id,
                    None,
                    round((time.monotonic() - started) * 1000),
                    error_type=str(safe_exc),
                )
            raise AssertionError("unreachable")
        finally:
            password = ""
            if client is not None:
                client.close()

