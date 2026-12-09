# Automatización de tráfico depurado BSCS IX de SVA

Aplicación Python 3.11+ para consultar ODSCBIO, generar un ZIP auditable con un CSV
completo de siete periodos mensuales y enviarlo por el canal corporativo SSH/`sendmail`.

## Consulta y periodos

La consulta no filtra ciclos:

```sql
SELECT T.*
  FROM USRVALCBIO.KPI_TRAFICO_DEPURADO_SVA T
 WHERE T.PERIODO >= :period_start
```

`period_start` se calcula automáticamente para incluir el mes actual y los seis meses
anteriores. Por ejemplo, una corrida de diciembre de 2026 usa `202606`.

## Programación

El Programador de tareas debe invocar `scripts\lanzar_programado.ps1` **todos los días**.
El programa decide si corresponde trabajar:

- Todos los viernes (`REPORT_SCHEDULE_WEEKDAY=5`).
- Todos los días durante los últimos siete días calendario del mes
  (`REPORT_DAILY_CLOSE_DAYS=7`).
- En cualquier otra fecha termina con `NOT_SCHEDULED_DATE` sin consultar Oracle y sin
  enviar correo.

Las semanas del asunto se consideran de domingo a sábado. El número de corte es la
posición de esa semana dentro del mes. Los ciclos configurados se usan solo como referencia
del asunto; nunca restringen la consulta.

Ejemplos para diciembre de 2026:

| Fecha | Asunto calculado |
|---|---|
| Viernes 11 | `... CORTE 2 (CICLO 06 - CICLO 12)` |
| Viernes 18 | `... CORTE 3 (CICLO 14 - CICLO 19)` |

Durante el cierre, cada día genera un ZIP/CSV completo y actualizado. La auditoría permite
un único envío por fecha y bloquea duplicados de esa misma fecha.

## Instalación en Windows

```powershell
Set-Location -LiteralPath 'D:\Automatizaciones H\Reporte SVA 2\Automatizacion-Reporte-SVA-2'
Set-ExecutionPolicy -Scope Process Bypass
& '.\scripts\instalar.ps1'
Copy-Item '.env.example' '.env'
```

Complete `.env` y cree los archivos privados descritos en `secrets\LEEME.txt`. Nunca suba
`.env`, `secrets`, `SALIDAS` ni `LOGS` al repositorio.

## Configuración particular

```dotenv
REPORT_VERSION=semanal-csv-v1
REPORT_SCHEDULE_WEEKDAY=5
REPORT_DAILY_CLOSE_DAYS=7
REPORT_VALID_CYCLES=01,03,04,05,06,08,09,10,11,12,14,16,18,19,20,22,24,25,26,28
```

`REPORT_TO`, `REPORT_CC` y `REPORT_BCC` funcionan igual que en la automatización anterior.
Las contraseñas siguen almacenadas únicamente en archivos dentro de `secrets`.

## Validaciones manuales

```powershell
& '.\.venv\Scripts\python.exe' -m unittest discover -s tests -v
& '.\.venv\Scripts\python.exe' -m sva_report periods --as-of 2026-12-31
& '.\.venv\Scripts\python.exe' -m sva_report diagnose-db
& '.\.venv\Scripts\python.exe' -m sva_report test-mail-connection
```

Generar el ZIP/CSV sin enviar:

```powershell
& '.\.venv\Scripts\python.exe' -m sva_report run
```

Enviar una corrida revisada:

```powershell
& '.\.venv\Scripts\python.exe' -m sva_report send --run-id RUN_ID
```

Ejecutar la lógica programada:

```powershell
& '.\.venv\Scripts\python.exe' -m sva_report scheduled
```

## Programador de tareas

Cree una tarea diaria, por ejemplo a las 08:00:

- Programa: `C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe`
- Argumentos: `-NoProfile -ExecutionPolicy Bypass -File "D:\Automatizaciones H\Reporte SVA 2\Automatizacion-Reporte-SVA-2\scripts\lanzar_programado.ps1"`
- Iniciar en: `D:\Automatizaciones H\Reporte SVA 2\Automatizacion-Reporte-SVA-2`
- Frecuencia: diaria.
- Si ya se está ejecutando: no iniciar una instancia nueva.
- Ejecutar con la cuenta autorizada aunque el usuario no haya iniciado sesión.

## Seguridad y auditoría

El programa valida el ZIP y el CSV interno, conserva evidencia SQLite y manifiesto, usa `known_hosts`
estricto, no registra contraseñas y evita reenvíos automáticos. `accepted_by_relay` significa
que el relay aceptó el mensaje; no confirma entrega final, lectura ni ausencia de cuarentena.
