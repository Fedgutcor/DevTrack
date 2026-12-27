"""El canario de cobertura tiene que decir la verdad sobre lo que mide.

Durante semanas dijo «N raíces declaradas no registran» cuando sí registraban:
el servicio guardaba la sonda, pero después de los 45 s que el canario
esperaba antes de mirar UNA sola vez. Un rojo que dice «no registra» manda a
revisar permisos y raíces; lo que había era una cola de guardado atrasada.

Estas pruebas corren el canario de verdad (su `main`) contra una base
temporal y un «servicio» de mentira que registra cada sonda con la demora que
la prueba decide. Nivel: el flujo completo sembrar → esperar → veredicto →
limpiar, que es lo que lee quien abre el log.
"""
import importlib.util
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from devtrack.db import SCHEMA

RUTA = Path(__file__).resolve().parents[1] / "scripts" / "canario_cobertura.py"
OK, FALLO, INCONCLUSO, LENTO = 0, 1, 2, 3


def _cargar():
    spec = importlib.util.spec_from_file_location("canario_cobertura", RUTA)
    mod = importlib.util.module_from_spec(spec)
    # Registrado antes de ejecutarlo, como hace `import`: `dataclasses` busca
    # el módulo de la clase en `sys.modules`.
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class ServicioDeMentira:
    """Registra en la base cada sonda que aparece en sus raíces.

    `demoras[raiz]` son los segundos que tarda en guardarla; `None` es una
    raíz que el servicio no vigila.
    """

    def __init__(self, base: Path, demoras: dict):
        self.base, self.demoras = base, demoras
        self._vistas: dict[Path, float] = {}
        self._guardadas: set[Path] = set()
        self._parar = threading.Event()
        self._hilo = threading.Thread(target=self._correr, daemon=True)

    def __enter__(self):
        self._hilo.start()
        return self

    def __exit__(self, *exc):
        self._parar.set()
        self._hilo.join(timeout=5)

    def _correr(self):
        conn = sqlite3.connect(str(self.base), timeout=10)
        while not self._parar.is_set():
            ahora = time.monotonic()
            for raiz, demora in self.demoras.items():
                if demora is None or not raiz.is_dir():
                    continue
                for sonda in raiz.glob(".devtrack-canario-*"):
                    visto = self._vistas.setdefault(sonda, ahora)
                    if sonda not in self._guardadas and ahora - visto >= demora:
                        conn.execute(
                            "INSERT INTO file_events (session_id, timestamp, event_type,"
                            " file_path, language) VALUES (1, ?, 'write', ?, 'Telemetry')",
                            (datetime.now().isoformat(), str(sonda)),
                        )
                        conn.commit()
                        self._guardadas.add(sonda)
            time.sleep(0.02)
        conn.close()


@pytest.fixture
def entorno(tmp_path, monkeypatch):
    """El canario cargado, una base con un evento reciente y dos raíces."""
    canario = _cargar()
    base = tmp_path / "devtrack.sqlite3"
    conn = sqlite3.connect(str(base))
    for sql in SCHEMA:
        conn.execute(sql)
    conn.execute(
        "INSERT INTO file_events (session_id, timestamp, event_type, file_path)"
        " VALUES (1, ?, 'edit', '/home/usuario/projects/demo/a.py')",
        (datetime.now().isoformat(),),
    )
    conn.commit()
    conn.close()
    raices = [tmp_path / "proyectos", tmp_path / "documentos"]
    for r in raices:
        r.mkdir()
    monkeypatch.setenv("DEVTRACK_WATCH_ROOTS", ",".join(str(r) for r in raices))
    monkeypatch.setattr(canario, "DB", base)
    return canario, base, raices


def _correr(canario, capsys, *args):
    rc = canario.main([str(a) for a in args])
    return rc, capsys.readouterr().out


def _renglon(salida: str, raiz: Path) -> str:
    """El renglón del informe que habla de esa raíz."""
    hallados = [ln for ln in salida.splitlines() if ln.lstrip().startswith("[") and str(raiz) in ln]
    assert len(hallados) == 1, f"se esperaba un renglón para {raiz}:\n{salida}"
    return hallados[0]


def _demora(renglon: str) -> float:
    m = re.search(r"registrada a los (\d+(?:,\d+)?) s", renglon)
    assert m, f"el renglón no dice cuánto tardó: {renglon}"
    return float(m.group(1).replace(",", "."))


def _sin_sondas(raices):
    return all(not list(r.glob(".devtrack-canario-*")) for r in raices if r.is_dir())


def test_a_tiempo_sale_en_cero_y_dice_cuanto_tardo_cada_raiz(entorno, capsys):
    canario, base, raices = entorno
    with ServicioDeMentira(base, {raices[0]: 0.1, raices[1]: 0.1}):
        rc, salida = _correr(canario, capsys, "--espera", 3, "--tope", 8, "--paso", 0.05)

    assert rc == OK, salida
    for raiz in raices:
        renglon = _renglon(salida, raiz)
        assert "OK" in renglon
        assert _demora(renglon) < 3
    assert _sin_sondas(raices)


def test_si_registra_tarde_dice_lento_y_no_que_no_registra(entorno, capsys):
    canario, base, raices = entorno
    with ServicioDeMentira(base, {raices[0]: 0.1, raices[1]: 1.5}):
        rc, salida = _correr(canario, capsys, "--espera", 0.5, "--tope", 8, "--paso", 0.05)

    assert rc == LENTO, salida
    tardia = _renglon(salida, raices[1])
    assert "LENTO" in tardia
    assert _demora(tardia) >= 1.5
    # El defecto: una raíz que registra tarde se reportaba como cobertura rota.
    assert "no registr" not in salida.lower(), salida
    assert "FALLO" not in salida, salida
    assert _sin_sondas(raices)


def test_si_no_aparece_dentro_del_tope_es_fallo_y_dice_el_plazo(entorno, capsys, monkeypatch):
    canario, base, raices = entorno
    # El peor caso para las marcas: las dos sondas nacen en el mismo milisegundo.
    monkeypatch.setattr(canario, "_ahora_ms", lambda: 1789000000000)
    with ServicioDeMentira(base, {raices[0]: 0.1, raices[1]: None}):
        rc, salida = _correr(canario, capsys, "--espera", 1.5, "--tope", 2, "--paso", 0.05)

    assert rc == FALLO, salida
    ausente = _renglon(salida, raices[1])
    assert "FALLO" in ausente
    assert "no registrada en 2 s" in ausente, ausente
    # La sonda de la otra raíz SÍ se guardó: no puede prestarle su registro.
    assert "OK" in _renglon(salida, raices[0])
    # Y dice qué pasó en la base mientras esperaba, para no mandar a adivinar:
    # aquí entró el evento de la otra sonda, así que el servicio escribe.
    assert re.search(r"durante la espera la base recibió 1 evento\b", salida), salida
    assert _sin_sondas(raices)


def test_si_nada_llega_a_la_base_durante_la_espera_lo_dice(entorno, capsys):
    """El otro rojo posible: no es una raíz sin vigilar, el servicio dejó de escribir."""
    canario, base, raices = entorno
    with ServicioDeMentira(base, {raices[0]: None, raices[1]: None}):
        rc, salida = _correr(canario, capsys, "--espera", 0.3, "--tope", 0.6, "--paso", 0.05)

    assert rc == FALLO, salida
    assert "durante la espera la base no recibió ningún evento" in salida, salida
    assert _sin_sondas(raices)


def test_fallo_pesa_mas_que_lento(entorno, capsys):
    canario, base, raices = entorno
    with ServicioDeMentira(base, {raices[0]: 1.0, raices[1]: None}):
        rc, salida = _correr(canario, capsys, "--espera", 0.4, "--tope", 2.5, "--paso", 0.05)

    assert rc == FALLO, salida
    assert "LENTO" in _renglon(salida, raices[0])
    assert "FALLO" in _renglon(salida, raices[1])


def test_una_raiz_declarada_que_no_existe_es_fallo(entorno, capsys, monkeypatch, tmp_path):
    canario, base, raices = entorno
    fantasma = tmp_path / "no-existe"
    monkeypatch.setenv("DEVTRACK_WATCH_ROOTS", f"{raices[0]},{fantasma}")
    with ServicioDeMentira(base, {raices[0]: 0.1}):
        rc, salida = _correr(canario, capsys, "--espera", 3, "--tope", 8, "--paso", 0.05)

    assert rc == FALLO, salida
    assert "no existe" in _renglon(salida, fantasma)
    assert "OK" in _renglon(salida, raices[0])


def test_las_raices_se_sondean_a_la_vez(entorno, capsys):
    """Con N raíces lentas el canario tarda lo que la más lenta, no la suma."""
    canario, base, raices = entorno
    with ServicioDeMentira(base, {raices[0]: 1.0, raices[1]: 1.0}):
        t0 = time.monotonic()
        rc, salida = _correr(canario, capsys, "--espera", 5, "--tope", 8, "--paso", 0.05)
        duracion = time.monotonic() - t0

    assert rc == OK, salida
    assert duracion < 1.8, f"tardó {duracion:.1f} s: sondea una raíz después de la otra"


def test_sin_eventos_recientes_es_inconcluso_y_no_siembra_nada(entorno, capsys):
    canario, base, raices = entorno
    conn = sqlite3.connect(str(base))
    conn.execute("DELETE FROM file_events")
    conn.commit()
    conn.close()

    rc, salida = _correr(canario, capsys, "--espera", 0.3, "--tope", 0.6, "--paso", 0.05)

    assert rc == INCONCLUSO, salida
    assert "INCONCLUSO" in salida
    assert _sin_sondas(raices)


def test_cada_corrida_dice_cuando_fue(entorno, capsys):
    """El log se acumula día tras día: sin fecha no se sabe de cuándo es un rojo."""
    canario, base, raices = entorno
    with ServicioDeMentira(base, {raices[0]: 0.1, raices[1]: 0.1}):
        _, salida = _correr(canario, capsys, "--espera", 3, "--tope", 8, "--paso", 0.05)

    primera = salida.lstrip().splitlines()[0]
    assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", primera), primera
