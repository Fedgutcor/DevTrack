"""Un archivo de lenguaje desconocido es trabajo: cuenta en los totales del día.

`detect_language` devuelve `None` para toda extensión que no está en `EXT_MAP`
(`.mjs`, `.txt`, `.mdx`, `.cpp`, un `Makefile`…). Los totales separaban el
trabajo de la telemetría con `language != 'Telemetry'`, y para SQL un nulo no
es "distinto de" nada: esas filas quedaban fuera del agregado diario y del
informe del día, como si nadie las hubiera escrito.

Y el recálculo completo (`POST /aggregate`, `devtrack aggregate`) sólo pasaba
por los días con líneas: un día con eventos pero sin líneas conservaba para
siempre el agregado que tuviera guardado.
"""
import sqlite3
from datetime import datetime
from unittest.mock import patch

import pytest

import devtrack.db as db_module
import devtrack.main as main_module

DIA = "2026-03-04"
AHORA = datetime(2026, 3, 4, 15, 6, 7)

PY = {"event_type": "edit", "file_path": "/home/usuario/projects/demo/a.py",
      "details": {"lines_added": 10, "lines_deleted": 1}}
MJS = {"event_type": "edit", "file_path": "/home/usuario/projects/demo/escena.mjs",
       "details": {"lines_added": 7, "lines_deleted": 2}}
SIN_EXTENSION = {"event_type": "write", "file_path": "/home/usuario/projects/demo/Makefile",
                 "details": {"lines": 5}}
TELEMETRIA = {"event_type": "write", "file_path": "/home/usuario/projects/demo/logs/salida.log",
              "language": "Telemetry", "details": {"lines": 1000}}
COMANDO = {"event_type": "bash", "file_path": "", "details": {"command": "ls"}}


@pytest.fixture
def base(tmp_path):
    db_path = tmp_path / "lenguaje.sqlite3"
    with patch.object(db_module, "DB_PATH", db_path), \
            patch.object(main_module.db, "DB_PATH", db_path):
        yield db_path


async def _guardar(*eventos):
    with patch.object(main_module, "_local_now", return_value=AHORA):
        for ev in eventos:
            await main_module._record_event(ev)


def _agregado(base, dia=DIA):
    conn = sqlite3.connect(str(base))
    fila = conn.execute(
        "SELECT total_files_changed, total_lines_added, total_lines_deleted"
        " FROM daily_aggregates WHERE date=?", (dia,)).fetchone()
    conn.close()
    return fila


async def test_un_archivo_de_lenguaje_desconocido_cuenta_en_el_agregado(base):
    await db_module.init_db()
    await _guardar(PY, MJS, SIN_EXTENSION, TELEMETRIA, COMANDO)

    # Control: la siembra produce de verdad filas sin lenguaje (si un día
    # `.mjs` entra en EXT_MAP, queda el Makefile) y una de telemetría.
    conn = sqlite3.connect(str(base))
    lenguajes = dict(conn.execute("SELECT file_path, language FROM loc_deltas"))
    conn.close()
    assert lenguajes[SIN_EXTENSION["file_path"]] is None
    assert lenguajes[TELEMETRIA["file_path"]] == "Telemetry"

    # 3 archivos de trabajo (a.py, escena.mjs, Makefile); 10 + 7 + 5 líneas
    # añadidas y 1 + 2 borradas. Las 1000 de telemetría no entran.
    assert _agregado(base) == (3, 22, 3)


async def test_un_comando_no_cuenta_como_archivo(base):
    """Un comando llega sin ruta y sin lenguaje: no es un archivo cambiado."""
    await db_module.init_db()
    await _guardar(PY, COMANDO, COMANDO)

    assert _agregado(base) == (1, 10, 1)


async def test_el_informe_del_dia_cuenta_lo_mismo_que_el_agregado(base):
    await db_module.init_db()
    await _guardar(PY, MJS, SIN_EXTENSION, TELEMETRIA, COMANDO)

    informe = await main_module._get_day_report(DIA)

    totales = (informe["files_touched"], informe["lines_added"], informe["lines_deleted"])
    assert totales == (3, 22, 3) == _agregado(base)
    assert informe["telemetry_added"] == 1000
    assert informe["commands_run"] == 1
    assert {f["file"] for f in informe["top_files"]} == {
        PY["file_path"], MJS["file_path"], SIN_EXTENSION["file_path"]}
    assert informe["projects"] == [{"project": "demo", "lines": 22}]
    # El desglose por lenguaje sigue mostrando sólo lenguajes con nombre.
    assert informe["languages"] == [{"language": "Python", "lines": 10}]


async def test_recalcular_todo_alcanza_los_dias_sin_lineas(base):
    await db_module.init_db()
    await _guardar(PY, MJS)
    conn = sqlite3.connect(str(base))
    # Cada día llega al recálculo por una sola vía:
    #   01-15  sólo tiene un agregado guardado: de sus filas no queda ninguna;
    #   02-01  un comando y un agregado guardado que ya no corresponde;
    #   02-02  sólo un comando, sin agregado;
    #   02-03  sólo una línea suelta, sin evento y sin agregado.
    conn.executemany(
        "INSERT INTO file_events (session_id, timestamp, event_type, file_path, local_date)"
        " VALUES (1, ?, 'bash', '', ?)",
        [("2026-02-01T10:00:00", "2026-02-01"), ("2026-02-02T10:00:00", "2026-02-02")])
    conn.execute(
        "INSERT INTO loc_deltas (session_id, timestamp, file_path, lines_added, lines_deleted, local_date)"
        " VALUES (1, '2026-02-03T10:00:00', '/home/usuario/projects/demo/b.txt', 4, 0, '2026-02-03')")
    conn.executemany(
        "INSERT INTO daily_aggregates (date, total_sessions, total_files_changed,"
        " total_lines_added, total_lines_deleted, total_ai_requests) VALUES (?, 0, 9, 99, 9, 0)",
        [("2026-01-15",), ("2026-02-01",)])
    conn.execute("UPDATE daily_aggregates SET total_lines_added = 12345 WHERE date = ?", (DIA,))
    conn.commit()
    conn.close()

    resultado = await main_module.run_aggregate()

    assert resultado["dates"] == ["2026-01-15", "2026-02-01", "2026-02-02", "2026-02-03", DIA]
    assert resultado["days_processed"] == 5
    assert _agregado(base, "2026-01-15") == (0, 0, 0)
    assert _agregado(base, "2026-02-01") == (0, 0, 0)
    assert _agregado(base, "2026-02-02") == (0, 0, 0)
    assert _agregado(base, "2026-02-03") == (0, 4, 0)
    assert _agregado(base) == (2, 17, 3)
