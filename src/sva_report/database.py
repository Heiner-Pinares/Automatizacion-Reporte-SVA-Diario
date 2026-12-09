from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Sequence, Any

from .config import DatabaseSettings, read_secret
from .errors import ConfigurationError


SQL_PATH = Path(__file__).parent / "sql" / "report.sql"
_oracle_signature: tuple[str, str] | None = None


def report_sql() -> str:
    return SQL_PATH.read_text(encoding="utf-8")


def _driver(settings: DatabaseSettings):
    global _oracle_signature
    settings.validate()
    try:
        import oracledb
    except ImportError as exc:
        raise ConfigurationError("DEPENDENCIA_PENDIENTE: instale oracledb") from exc
    signature = (settings.mode, settings.client_lib_dir)
    if _oracle_signature is not None and _oracle_signature != signature:
        raise ConfigurationError("MODO_ORACLE_NO_CAMBIABLE: reinicie el proceso")
    if _oracle_signature is None:
        if settings.mode == "thick":
            oracledb.init_oracle_client(lib_dir=settings.client_lib_dir)
        elif not oracledb.is_thin_mode():
            raise ConfigurationError("MODO_ORACLE_INCOMPATIBLE")
        _oracle_signature = signature
    oracledb.defaults.fetch_decimals = True
    return oracledb


@contextmanager
def connect(settings: DatabaseSettings):
    driver = _driver(settings)
    password = read_secret(settings.password_file, "ODSCBIO_PASSWORD_FILE")
    params = driver.ConnectParams(
        host=settings.host,
        port=settings.port,
        service_name=settings.service_name,
        tcp_connect_timeout=settings.connect_timeout,
        retry_count=0,
    )
    try:
        with driver.connect(user=settings.user, password=password, params=params) as connection:
            connection.call_timeout = settings.call_timeout * 1000
            yield connection
    finally:
        password = ""


def iter_report_rows(
    connection: Any,
    period_start: str,
    batch_size: int,
) -> Iterator[Sequence[Any]]:
    with connection.cursor() as cursor:
        cursor.arraysize = batch_size
        cursor.prefetchrows = batch_size
        cursor.execute(
            report_sql(),
            {"period_start": period_start},
        )
        columns = [description[0].upper() for description in cursor.description]
        if len(columns) != len(set(columns)):
            raise ConfigurationError("COLUMNAS_DUPLICADAS_EN_CONSULTA")
        yield columns
        while True:
            rows = cursor.fetchmany(batch_size)
            if not rows:
                break
            for row in rows:
                yield tuple(value.read() if hasattr(value, "read") else value for value in row)


def diagnose(connection: Any) -> dict[str, str]:
    with connection.cursor() as cursor:
        cursor.execute("SELECT SYS_CONTEXT('USERENV', 'DB_NAME'), USER FROM DUAL")
        database_name, database_user = cursor.fetchone()
    return {"connection": "OK", "database": str(database_name), "user": str(database_user)}


def safe_database_error(exc: Exception) -> str:
    import re

    match = re.search(r"(?:ORA|DPY|DPI)-[0-9]+", str(exc))
    code = match.group() if match else type(exc).__name__
    return f"{code}: revise conectividad y configuracion de ODSCBIO"

