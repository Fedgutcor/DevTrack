"""La hora de un evento es la del CAMBIO, no la del momento en que se guardó.

El vigilante detecta el cambio en un hilo y lo deja en una cola; otra tarea lo
guarda. Cuando la cola se atrasa (una ráfaga de cientos de archivos, una base
lenta) el evento se guarda minutos después. Si la hora se pone al guardar, lo
registrado queda con la hora corrida, y con la fecha del día siguiente si la
espera cruza la medianoche: el reporte por hora y por día cuenta el trabajo
donde no ocurrió.
"""
import queue
import sqlite3
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from watchdog.events import FileCreatedEvent

import devtrack.db as db_module
import devtrack.main as main_module
from devtrack.fswatcher import _Handler


@pytest.fixture
def base(tmp_path):
    db_path = tmp_path / "hora.sqlite3"
    with patch.object(db_module, "DB_PATH", db_path), \
            patch.object(main_module.db, "DB_PATH", db_path):
        yield db_path


def _un_cambio(espacio_trabajo):
    """Un archivo nuevo visto por el handler: (evento, antes, después)."""
    q: "queue.Queue[dict]" = queue.Queue()
    h = _Handler(q)
    f = espacio_trabajo / "nota.md"
    antes = datetime.now()
    f.write_text("uno\ndos\n")
    h.on_created(FileCreatedEvent(str(f)))
    despues = datetime.now()
    eventos = []
    while not q.empty():
        eventos.append(q.get_nowait())
    assert len(eventos) == 1, "el fixture tiene que producir exactamente un evento"
    return eventos[0], antes, despues


def test_el_evento_sale_del_vigilante_con_la_hora_del_cambio(espacio_trabajo):
    ev, antes, despues = _un_cambio(espacio_trabajo)

    assert ev.get("timestamp"), (
        "el evento sale sin hora: se la pondrá quien lo guarde, cuando lo guarde"
    )
    cuando = datetime.fromisoformat(ev["timestamp"])
    assert antes <= cuando <= despues
    assert ev.get("local_date") == cuando.strftime("%Y-%m-%d")
    assert ev.get("local_hour") == cuando.hour


async def test_un_evento_guardado_con_retraso_conserva_la_hora_del_cambio(espacio_trabajo, base):
    await db_module.init_db()
    ev, antes, despues = _un_cambio(espacio_trabajo)

    # La cola se atrasó: cuando por fin se guarda ya es otro día y otra hora.
    tarde = (despues + timedelta(days=1, hours=3)).replace(microsecond=0)
    with patch.object(main_module, "_local_now", return_value=tarde):
        await main_module._record_event(ev)

    conn = sqlite3.connect(str(base))
    filas = conn.execute("SELECT timestamp, local_date, local_hour FROM file_events").fetchall()
    filas += conn.execute("SELECT timestamp, local_date, local_hour FROM loc_deltas").fetchall()
    agregados = [r[0] for r in conn.execute("SELECT date FROM daily_aggregates")]
    conn.close()

    assert len(filas) == 2, "un archivo nuevo deja una fila en file_events y otra en loc_deltas"
    for marca, fecha, hora in filas:
        cuando = datetime.fromisoformat(marca)
        assert antes <= cuando <= despues, (
            f"quedó con la hora del guardado ({marca}), no con la del cambio"
        )
        assert fecha == cuando.strftime("%Y-%m-%d")
        assert hora == cuando.hour
    # El agregado que se recalcula es el del día en que ocurrió el cambio.
    assert agregados == [cuando.strftime("%Y-%m-%d")]


async def test_un_evento_que_llega_sin_hora_se_guarda_con_la_del_guardado(base):
    """Contrato que NO cambia: los hooks mandan el evento sin hora y al instante."""
    await db_module.init_db()
    ahora = datetime(2026, 3, 4, 15, 6, 7)
    with patch.object(main_module, "_local_now", return_value=ahora):
        await main_module._record_event({
            "event_type": "edit",
            "file_path": "/home/usuario/projects/demo/a.py",
            "details": {"lines_added": 2, "lines_deleted": 1},
        })

    conn = sqlite3.connect(str(base))
    fila = conn.execute("SELECT timestamp, local_date, local_hour FROM file_events").fetchone()
    conn.close()
    assert fila == (ahora.isoformat(), "2026-03-04", 15)
