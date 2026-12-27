"""La suite de pruebas no puede contar como trabajo de quien la corre.

Las pruebas del vigilante necesitan archivos reales en una ruta que el
vigilante NO descarte, y por eso viven bajo `.espacio-tests/` del repo (ver
`conftest.py`). Pero el repo suele estar dentro de una raíz vigilada: el
servicio en marcha veía esos archivos y los registraba como trabajo real. En
un día de trabajo sobre el propio devtrack, 321.414 de las 524.400 líneas
«escritas» eran de la suite.

El arreglo tiene dos mitades y estas pruebas cuidan las dos: el servicio
descarta esa carpeta, y el fixture la habilita sólo dentro de la prueba que la
pide.
"""
import queue
from pathlib import Path

from watchdog.events import FileCreatedEvent

from devtrack import fswatcher
from devtrack.fswatcher import _Handler, _is_ignored

RAIZ = Path(__file__).resolve().parents[1]
CARPETA = ".espacio-tests"


def _crear_y_avisar(archivo: Path) -> "queue.Queue[dict]":
    """Un archivo nuevo, visto por un handler como el del servicio."""
    q: "queue.Queue[dict]" = queue.Queue()
    archivo.write_text("uno = 1\ndos = 2\n")
    _Handler(q).on_created(FileCreatedEvent(str(archivo)))
    return q


def test_dentro_de_la_prueba_el_vigilante_si_ve_el_espacio(espacio_trabajo):
    assert espacio_trabajo.parent == RAIZ / CARPETA
    assert not _is_ignored(espacio_trabajo / "modulo.py")


def test_fuera_de_la_prueba_el_servicio_lo_descarta():
    """Va DESPUÉS de una prueba que usó el fixture a propósito: lo que éste
    habilitó no puede quedar habilitado para el resto del proceso."""
    assert CARPETA in fswatcher.IGNORED_DIRS
    assert _is_ignored(RAIZ / CARPETA / "ws-abc123" / "modulo.py")


def test_un_archivo_de_la_suite_no_deja_evento_en_el_servicio():
    """El flujo que ensuciaba: archivo nuevo de la suite → evento → líneas «escritas»."""
    carpeta = RAIZ / CARPETA / "ws-como-lo-ve-el-servicio"
    carpeta.mkdir(parents=True, exist_ok=True)
    archivo = carpeta / "modulo.py"
    try:
        q = _crear_y_avisar(archivo)
    finally:
        archivo.unlink(missing_ok=True)
        carpeta.rmdir()
    assert q.empty(), f"el servicio registraría un archivo de la suite: {q.get_nowait()}"


def test_el_mismo_archivo_dentro_de_la_prueba_si_se_registra(espacio_trabajo):
    """Control: el handler sigue registrando archivos nuevos; lo que cambia es dónde."""
    q = _crear_y_avisar(espacio_trabajo / "modulo.py")
    assert q.qsize() == 1
    assert q.get_nowait()["details"]["lines_added"] == 2
