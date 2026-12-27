#!/usr/bin/env python3
"""Canario de cobertura: ¿devtrack REGISTRA lo que dice vigilar, y a tiempo?

Un test unitario de `declared_roots()` prueba que la config se lee. No prueba
que el watcher escriba un evento cuando el usuario guarda un archivo — que es
lo único que le importa al director. Este canario cierra esa brecha: escribe
un archivo real en cada raíz declarada y mira la base hasta que el evento
aparece.

Nació del defecto del 2026-09-05: el watcher llevaba semanas vigilando sólo
`~/projects` mientras el trabajo real (actas de cliente, propuestas, clases)
se escribía fuera y quedaba invisible. Nadie se enteró porque nada medía la
cobertura REAL — sólo se asumía.

CUATRO ESTADOS A PROPÓSITO (F7). Un canario que no puede medir NO dice "todo
mal" ni "todo bien": dice INCONCLUSO. Si el watcher está muerto o la base no
existe, un veredicto rojo mandaría a arreglar la raíz equivocada y un verde
sería una mentira. Los códigos de salida:

    0  OK          todas las raíces declaradas registran dentro del plazo
    1  FALLO       alguna raíz declarada NO registró antes del tope
                   (cobertura rota)
    2  INCONCLUSO  no se pudo medir (watcher caído, base ausente)
    3  LENTO       todas registran, pero alguna después del plazo: el
                   servicio guarda con atraso; la cobertura NO está rota

TARDE NO ES AUSENTE. La primera versión esperaba un plazo fijo y miraba la
base UNA vez. En diciembre de 2026 dio rojo cuatro semanas seguidas con el
texto "N raíces declaradas no registran" cuando las tres registraban: el
servicio guardaba la sonda uno a cinco minutos después, detrás de una cola de
guardado atrasada. Un rojo que dice "no registra" manda a revisar permisos y
raíces — el arreglo equivocado. Por eso ahora mira hasta que la sonda aparece
(con tope), dice cuánto tardó cada raíz y separa LENTO de FALLO.

CONTROL POSITIVO OBLIGATORIO. Antes de creerle a un cero, el canario verifica
que el watcher esté vivo y escribiendo. Sin eso, "ningún evento" es ambiguo:
el 2026-09-05 una sonda dio 0/4 y parecía exonerar a la hipótesis del acento
cuando en realidad el watcher ni miraba ese directorio.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from devtrack.fswatcher import declared_roots  # noqa: E402

DB = Path.home() / ".local" / "share" / "devtrack" / "devtrack.sqlite3"
PREFIJO = ".devtrack-canario-"

OK, FALLO, INCONCLUSO, LENTO = 0, 1, 2, 3
_ETIQUETA = {OK: "OK   ", LENTO: "LENTO", FALLO: "FALLO"}


@dataclass
class Sonda:
    """El archivo sembrado en una raíz y lo que se supo de él."""

    raiz: Path
    marca: str = ""
    archivo: Path | None = None
    sembrada: float = 0.0  # reloj monótono al escribirla
    demora: float | None = None  # segundos hasta verla en la base
    error: str | None = None  # no se pudo sembrar


def _seg(x: float) -> str:
    """Un plazo para leer: `45`, `0,5`."""
    return f"{x:.0f}" if float(x).is_integer() else f"{x:.1f}".replace(".", ",")


def _dec(x: float) -> str:
    """Una demora medida, siempre con un decimal: `1,2`."""
    return f"{x:.1f}".replace(".", ",")


def _conectar() -> sqlite3.Connection | None:
    if not DB.exists():
        return None
    try:
        return sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def _watcher_vivo(conn: sqlite3.Connection, ventana_min: int = 120) -> tuple[bool, str]:
    """Control positivo: ¿la base recibió algún evento reciente?

    No se usa `pgrep`: un proceso vivo que no escribe es indistinguible de uno
    muerto para lo que acá importa. La señal es la ESCRITURA, no el PID.
    """
    desde = (datetime.now() - timedelta(minutes=ventana_min)).isoformat()
    try:
        n = conn.execute(
            "SELECT count(*) FROM file_events WHERE timestamp >= ?", (desde,)
        ).fetchone()[0]
    except sqlite3.Error as exc:
        return False, f"no se pudo consultar file_events: {exc}"
    if n == 0:
        return False, (
            f"cero eventos en los últimos {ventana_min} min — el watcher no está "
            "escribiendo, así que un 'no registró' no probaría nada"
        )
    return True, f"{n} eventos recientes"


def _ultimo_id(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COALESCE(MAX(id), 0) FROM file_events").fetchone()[0]


def _ahora_ms() -> int:
    return int(time.time() * 1000)


def _sembrar(raiz: Path, orden: int) -> Sonda:
    """Escribe un archivo real en `raiz`."""
    sonda = Sonda(raiz=raiz)
    if not raiz.is_dir():
        sonda.error = "la raíz DECLARADA no existe en el disco"
        return sonda

    # El orden va en el nombre: dos sondas sembradas en el mismo milisegundo
    # no pueden compartir marca, o una raíz le prestaría su registro a otra.
    sonda.marca = f"{PREFIJO}{_ahora_ms()}-{orden}.md"
    archivo = raiz / sonda.marca
    try:
        archivo.write_text(
            f"# canario de cobertura devtrack\n\n{datetime.now().isoformat()}\n",
            encoding="utf-8",
        )
    except OSError as exc:
        sonda.error = f"no se pudo escribir la sonda: {exc}"
        return sonda
    sonda.archivo = archivo
    sonda.sembrada = time.monotonic()
    return sonda


def _aparecio(conn: sqlite3.Connection, marca: str, desde_id: int) -> bool:
    """¿Llegó a la base el evento de esa sonda?

    Sólo se miran las filas nuevas: buscar la marca en toda la historia es
    recorrer la tabla entera en cada vistazo.
    """
    fila = conn.execute(
        "SELECT 1 FROM file_events WHERE id > ? AND file_path LIKE ? LIMIT 1",
        (desde_id, f"%{marca}"),
    ).fetchone()
    return fila is not None


def _esperar(
    conn: sqlite3.Connection, sondas: list[Sonda], desde_id: int, tope: float, paso: float
) -> None:
    """Mira la base hasta que cada sonda aparece o se cumple el tope."""
    pendientes = [s for s in sondas if s.error is None]
    if not pendientes:
        return
    limite = max(s.sembrada for s in pendientes) + tope
    while True:
        for sonda in list(pendientes):
            if _aparecio(conn, sonda.marca, desde_id):
                sonda.demora = time.monotonic() - sonda.sembrada
                pendientes.remove(sonda)
        restante = limite - time.monotonic()
        if not pendientes or restante <= 0:
            return
        time.sleep(min(paso, restante))


def _veredicto(sonda: Sonda, plazo: float, tope: float) -> tuple[int, str]:
    if sonda.error:
        return FALLO, sonda.error
    if sonda.demora is None:
        return FALLO, f"no registrada en {_seg(tope)} s"
    if sonda.demora > plazo:
        return LENTO, f"registrada a los {_dec(sonda.demora)} s (plazo {_seg(plazo)} s)"
    return OK, f"registrada a los {_dec(sonda.demora)} s"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--espera",
        type=float,
        default=float(os.environ.get("CANARIO_ESPERA", "45")),
        help="plazo en segundos: una sonda guardada después cuenta como LENTO (default 45)",
    )
    ap.add_argument(
        "--tope",
        type=float,
        default=float(os.environ.get("CANARIO_TOPE", "300")),
        help="segundos que se sigue mirando antes de dar una sonda por no registrada (default 300)",
    )
    ap.add_argument(
        "--paso",
        type=float,
        default=0.25,
        help="segundos entre un vistazo a la base y el siguiente (default 0,25)",
    )
    args = ap.parse_args(argv)
    plazo = args.espera
    tope = max(args.tope, plazo)
    paso = max(args.paso, 0.01)

    # El log se acumula día tras día: sin fecha no se sabe de cuándo es un rojo.
    print(f"=== {datetime.now():%Y-%m-%d %H:%M:%S} · canario de cobertura ===", flush=True)

    conn = _conectar()
    if conn is None:
        print(f"INCONCLUSO: la base de devtrack no existe o no se puede abrir ({DB})")
        return INCONCLUSO

    vivo, detalle = _watcher_vivo(conn)
    if not vivo:
        print(f"INCONCLUSO: {detalle}")
        return INCONCLUSO
    print(f"control positivo OK — {detalle}\n")

    raices = declared_roots()
    if not raices:
        print("INCONCLUSO: ninguna raíz declarada")
        return INCONCLUSO

    # Todas las sondas se siembran juntas: con N raíces lentas el canario
    # tarda lo que la más lenta, no la suma, y todas se miden con la misma cola.
    sondas: list[Sonda] = []
    try:
        desde_id = _ultimo_id(conn)
        sondas = [_sembrar(raiz, i) for i, raiz in enumerate(raices)]
        _esperar(conn, sondas, desde_id, tope, paso)
        nuevos = _ultimo_id(conn) - desde_id
    except sqlite3.Error as exc:
        print(f"INCONCLUSO: no se pudo consultar la base: {exc}")
        return INCONCLUSO
    finally:
        for sonda in sondas:
            if sonda.archivo is not None:
                sonda.archivo.unlink(missing_ok=True)

    fallos: list[str] = []
    lentas: list[Sonda] = []
    for sonda in sondas:
        estado, detalle = _veredicto(sonda, plazo, tope)
        print(f"  [{_ETIQUETA[estado]}] {sonda.raiz} — {detalle}")
        if estado == FALLO:
            fallos.append(f"{sonda.raiz}: {detalle}")
        elif estado == LENTO:
            lentas.append(sonda)
    medidas = [s.demora for s in sondas if s.demora is not None]

    print()
    if fallos:
        print(f"FALLO: {len(fallos)} de {len(raices)} raíces declaradas sin registro.")
        for f in fallos:
            print(f"  · {f}")
        if any(s.error is None and s.demora is None for s in sondas):
            if nuevos > 0:
                print(
                    f"  durante la espera la base recibió {nuevos} "
                    f"evento{'' if nuevos == 1 else 's'}: el servicio escribe. O esa raíz "
                    f"no se vigila, o la cola de guardado supera los {_seg(tope)} s."
                )
            else:
                print(
                    "  durante la espera la base no recibió ningún evento: el servicio "
                    "dejó de escribir."
                )
        if lentas:
            print(f"  además, {len(lentas)} registran pasado el plazo de {_seg(plazo)} s.")
        return FALLO

    if lentas:
        print(
            f"LENTO: {len(lentas)} de {len(raices)} raíces registran pasado el plazo de "
            f"{_seg(plazo)} s (la más lenta, {_dec(max(medidas))} s). La cobertura está "
            "completa: el servicio guarda con atraso."
        )
        return LENTO

    print(
        f"OK: las {len(raices)} raíces declaradas registran eventos "
        f"(la más lenta, {_dec(max(medidas))} s)."
    )
    return OK


if __name__ == "__main__":
    sys.exit(main())
