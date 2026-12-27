"""El agregado diario se recalcula en CADA evento: no puede recorrer la historia.

`_record_event` llama a `_upsert_daily_aggregate` después de cada inserción
(watcher y hooks). Sin índices sobre `local_date`/`start_time` cada consulta
era un SCAN de la tabla entera: medido el 2026-12-26 sobre la copia real de la
base de la Mac (986.570 file_events, 731.313 loc_deltas, 116.032 sessions),
200 ms por evento, con ~26.000 eventos ese día. Es carga que crece con la
base, no con el trabajo — la firma del daemon a 52-81 % de CPU sostenido.

Estos tests fijan dos cosas:
  1. el plan de cada consulta del agregado BUSCA por índice, no recorre;
  2. el resultado es el de su definición, escrita aquí de otra forma: todo lo
     que no es telemetría cuenta, también las filas sin lenguaje (ver
     `test_lenguaje_desconocido.py`), y un comando sin ruta no es un archivo.
"""
import sqlite3

import pytest
from unittest.mock import patch

import devtrack.db as db_module
import devtrack.main as main_module

FECHA = "2026-12-26"

#: La definición del agregado, escrita sin apoyarse en las consultas del
#: producto: recorre las tablas (aquí no importa la velocidad) y dice el caso
#: del nulo con todas las letras.
_DEFINICION = {
    "total_sessions": ("SELECT COUNT(*) FROM sessions WHERE DATE(start_time) = ?", 1),
    "total_files_changed": (
        "SELECT COUNT(DISTINCT file_path) FROM file_events "
        "WHERE local_date = ? AND file_path != '' "
        "AND (language IS NULL OR language != 'Telemetry')", 1),
    "lineas": (
        "SELECT COALESCE(SUM(lines_added),0), COALESCE(SUM(lines_deleted),0) "
        "FROM loc_deltas WHERE local_date = ? "
        "AND (language IS NULL OR language != 'Telemetry')", 1),
    "total_ai_requests": ("SELECT COUNT(*) FROM ai_usage WHERE DATE(timestamp) = ?", 1),
}


@pytest.fixture
def base(tmp_path):
    db_path = tmp_path / "agg.sqlite3"
    with patch.object(db_module, "DB_PATH", db_path), \
            patch.object(main_module.db, "DB_PATH", db_path):
        yield db_path


def _sembrar(db_path):
    conn = sqlite3.connect(str(db_path))
    for fecha in ("2026-12-25", FECHA, "2026-12-27"):
        for hora in ("00:00:00", "12:30:00.123456", "23:59:59.999999"):
            conn.execute(
                "INSERT INTO sessions (start_time, host) VALUES (?, 'h')",
                (f"{fecha}T{hora}",),
            )
            conn.execute(
                "INSERT INTO ai_usage (timestamp, model) VALUES (?, 'm')",
                (f"{fecha}T{hora}",),
            )
        for i, lang in enumerate(["Python", "Python", "Telemetry", None, "JSON"]):
            conn.execute(
                "INSERT INTO file_events (session_id, timestamp, event_type, file_path,"
                " local_date, language) VALUES (1, ?, 'edit', ?, ?, ?)",
                (f"{fecha}T10:00:00", f"/p/f{i % 3}.x", fecha, lang),
            )
            conn.execute(
                "INSERT INTO loc_deltas (session_id, timestamp, file_path, lines_added,"
                " lines_deleted, local_date, language) VALUES (1, ?, ?, ?, ?, ?, ?)",
                (f"{fecha}T10:00:00", f"/p/f{i}.x", 10 + i, i, fecha, lang),
            )
    # Sesión con separador espacio: DATE() la acepta igual que la 'T'.
    conn.execute("INSERT INTO sessions (start_time, host) VALUES (?, 'h')", (f"{FECHA} 08:00:00",))
    conn.commit()
    conn.close()


def _plan(conn, sql, params):
    return " | ".join(r[-1] for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params))


async def test_init_db_crea_los_indices_del_agregado(base):
    await db_module.init_db()
    conn = sqlite3.connect(str(base))
    indices = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    conn.close()
    for nombre in db_module.INDICES:
        assert nombre in indices, f"falta el índice {nombre}"


async def test_ninguna_consulta_del_agregado_recorre_su_tabla(base):
    await db_module.init_db()
    _sembrar(base)
    conn = sqlite3.connect(str(base))
    conn.execute("ANALYZE")
    for sql, params in main_module._consultas_agregado(FECHA):
        plan = _plan(conn, sql, params)
        # SEARCH va directo a las filas del día; SCAN recorre la historia
        # completa en cada evento. También cuenta como recorrido el
        # "SCAN ... USING COVERING INDEX": es leer el índice entero, y es lo
        # que sale si un índice se declara sobre la columna en vez de sobre la
        # expresión DATE(columna) que usa la consulta.
        assert "SEARCH" in plan and "SCAN" not in plan, f"recorre la historia: {sql}\n  plan: {plan}"
    conn.close()


async def test_el_agregado_da_lo_que_dice_su_definicion(base):
    await db_module.init_db()
    _sembrar(base)
    import aiosqlite

    async with aiosqlite.connect(base) as conn:
        await main_module._upsert_daily_aggregate(conn, FECHA)
        await conn.commit()

    conn = sqlite3.connect(str(base))
    fila = conn.execute(
        "SELECT total_sessions, total_files_changed, total_lines_added,"
        " total_lines_deleted, total_ai_requests FROM daily_aggregates WHERE date=?",
        (FECHA,),
    ).fetchone()
    definido = {k: conn.execute(sql, (FECHA,)).fetchone() for k, (sql, _) in _DEFINICION.items()}
    conn.close()

    esperado = (
        definido["total_sessions"][0],
        definido["total_files_changed"][0],
        definido["lineas"][0],
        definido["lineas"][1],
        definido["total_ai_requests"][0],
    )
    assert fila == esperado
    # Control de que la siembra discrimina: hay datos de otros días, una fila
    # de telemetría (12 líneas, 2 borradas) y una sin lenguaje (13 y 3).
    # 4 sesiones (3 con 'T' + 1 con espacio); 2 archivos; 10+11+13+14 líneas.
    assert esperado == (4, 2, 48, 8, 3)
