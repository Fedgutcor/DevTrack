"""scripts/devtrack-fleet-push.sh contra una base que se escribe sin parar.

Por qué existe (backlog 6a2a1a09, 2026-12-20 y 2026-12-21): en la Mac el push quedó
horas con `sqlite3 .backup` al 45-99 % de CPU y sin enviar nada. El `.backup` del
CLI copia de a 100 páginas y la API de backup online REINICIA la copia cada vez que
otra conexión escribe la base; DevTrack escribe siempre, así que con ~500 MB la
copia no termina nunca (livelock). Reproducido el 2026-12-23 en Linux: 195 MB en
WAL con un escritor cada 5 ms → `.backup` sin terminar a los 60 s; `VACUUM INTO`
en menos de 1 s con `integrity_check` = ok. Sin escritor, `.backup` tardaba 0 s:
por eso las corridas viejas terminaban en segundos y el defecto no se veía.

El script corre de verdad: HOME falso, y `ssh`/`rsync` falsos en el PATH (el
`rsync` falso copia el snapshot a un lugar que el test inspecciona).
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "devtrack-fleet-push.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("sqlite3") is None or shutil.which("bash") is None,
    reason="necesita el CLI sqlite3 y bash",
)

ESCRITOR = """
import sqlite3, sys, time
c = sqlite3.connect(sys.argv[1], timeout=30)
while True:
    c.execute("insert into e(t) values('w')"); c.commit(); time.sleep(0.005)
"""


def _base(path: Path, filas: int) -> None:
    c = sqlite3.connect(path)
    c.execute("pragma journal_mode=wal")
    c.execute("create table e(id integer primary key, t text)")
    c.executemany("insert into e(t) values(?)", (("x" * 1000,) for _ in range(filas)))
    c.commit()
    c.close()


def _entorno(tmp_path: Path) -> tuple[dict, Path, Path]:
    home = tmp_path / "home"
    datos = home / ".local/share/devtrack"
    datos.mkdir(parents=True)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    recibido = tmp_path / "recibido.sqlite3"
    (bin_ / "ssh").write_text("#!/bin/sh\nexit 0\n")
    # rsync falso: el penúltimo argumento es el snapshot local.
    (bin_ / "rsync").write_text(
        '#!/bin/sh\nfor a in "$@"; do prev="$cur"; cur="$a"; done\n'
        f'cp "$prev" "{recibido}"\n'
    )
    for f in ("ssh", "rsync"):
        (bin_ / f).chmod(0o755)
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    env = dict(
        os.environ,
        HOME=str(home),
        PATH=f"{bin_}:{os.environ['PATH']}",
        DEVTRACK_FLEET_REMOTE="usuario@remoto",
        TMPDIR=str(tmpdir),
        # Sin reserva: estas pruebas sólo piden que quepa su propia base. La reserva
        # por defecto (1 GiB libre además de la copia) las haría depender del disco
        # de la máquina donde corren; la guarda tiene sus pruebas más abajo.
        DEVTRACK_SNAPSHOT_RESERVE_MB="0",
    )
    return env, datos / "devtrack.sqlite3", recibido


def test_snapshot_termina_con_escrituras_concurrentes(tmp_path):
    env, db, recibido = _entorno(tmp_path)
    _base(db, 120_000)  # ~120 MB: con .backup no termina mientras haya escritor
    escritor = subprocess.Popen([sys.executable, "-c", ESCRITOR, str(db)])
    try:
        time.sleep(0.5)
        t0 = time.monotonic()
        r = subprocess.run(
            ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=45
        )
        dur = time.monotonic() - t0
    finally:
        escritor.kill()
        escritor.wait()
    assert r.returncode == 0, r.stderr
    assert dur < 30, f"el snapshot tardó {dur:.1f} s"
    c = sqlite3.connect(f"file:{recibido}?mode=ro", uri=True)
    assert c.execute("pragma integrity_check").fetchone()[0] == "ok"
    assert c.execute("select count(*) from e").fetchone()[0] >= 120_000
    c.close()
    # Ni el snapshot ni sus laterales (-journal incluido) quedan en el temporal.
    assert list(Path(env["TMPDIR"]).iterdir()) == []


def test_snapshot_colgado_se_corta_con_tope(tmp_path):
    """Si el snapshot se cuelga por cualquier causa, el tope lo corta: nunca horas."""
    env, db, _ = _entorno(tmp_path)
    _base(db, 10)
    # sqlite3 falso que no termina nunca: simula el cuelgue sea cual sea la causa, y
    # deja un -journal al lado del snapshot como el que quedó en la Mac el 2026-12-20.
    falso = Path(env["PATH"].split(":")[0]) / "sqlite3"
    falso.write_text(
        '#!/bin/sh\nfor d in "$TMPDIR"/devtrack-snapshot.*; do\n'
        '  : > "$d/devtrack.sqlite3-journal"\ndone\n'
        "exec sleep 300\n"
    )
    falso.chmod(0o755)
    env["DEVTRACK_SNAPSHOT_TIMEOUT"] = "2"
    t0 = time.monotonic()
    r = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30
    )
    dur = time.monotonic() - t0
    assert r.returncode == 74, (r.returncode, r.stderr)
    assert dur < 15, f"el tope no cortó: {dur:.1f} s"
    log = (Path(env["HOME"]) / ".local/share/devtrack/fleet-sync.log").read_text()
    assert "tope" in log
    assert list(Path(env["TMPDIR"]).iterdir()) == []


def test_snapshot_sale_a_una_ruta_que_todavia_no_existe(tmp_path):
    """`VACUUM INTO` exige, según la versión de sqlite3, que el archivo de salida no exista.

    El sqlite3 que trae macOS (3.43.2) lo rechaza aunque esté vacío: «output file already
    exists». El de Linux acepta un archivo vacío, y por eso ni la reproducción ni el CI lo
    vieron: el 2026-12-26 el push quedó saliendo con 74 en la única máquina donde corre,
    porque `mktemp` deja el archivo creado. Este sqlite3 de mentira se porta como el
    estricto en cualquier máquina y, si la ruta está libre, le pasa la orden al de verdad.
    """
    env, db, recibido = _entorno(tmp_path)
    _base(db, 50)
    real = shutil.which("sqlite3")
    estricto = Path(env["PATH"].split(":")[0]) / "sqlite3"
    estricto.write_text(
        f"#!{sys.executable}\n"
        "import os, re, sys\n"
        "m = re.match(r\"VACUUM INTO '(.*)'$\", sys.argv[-1])\n"
        "if m and os.path.exists(m.group(1)):\n"
        "    sys.stderr.write('Error: stepping, output file already exists\\n')\n"
        "    sys.exit(1)\n"
        f"os.execv({real!r}, ['sqlite3', *sys.argv[1:]])\n"
    )
    estricto.chmod(0o755)
    r = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=45
    )
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(f"file:{recibido}?mode=ro", uri=True)
    assert c.execute("pragma integrity_check").fetchone()[0] == "ok"
    assert c.execute("select count(*) from e").fetchone()[0] == 50
    c.close()
    assert list(Path(env["TMPDIR"]).iterdir()) == []


# ── La guarda de espacio: no se copia la base si no cabe ─────────────────────
#
# El snapshot es una copia ENTERA de la base que vive unos segundos en el temporal.
# El 2026-12-26 la base pesaba ~600 MB y el disco de la máquina quedó con menos de
# 1 GB libre: `VACUUM INTO` escribe hasta agotar el espacio y sólo entonces falla,
# así que cada media hora el equipo se habría quedado sin un byte libre mientras
# durara el intento, y eso lo pagan todos los demás programas. Antes de copiar se
# mide; si no cabe (o no se puede medir), no se copia.

DF_CABECERA = "Filesystem 1024-blocks Used Available Capacity Mounted on"


def _df_falso(env: dict, salida: str, rc: int = 0) -> None:
    """Un `df` de mentira al frente del PATH: dice lo que se le pida, sea cual sea el disco."""
    falso = Path(env["PATH"].split(":")[0]) / "df"
    falso.write_text(f"#!/bin/sh\ncat <<'FIN'\n{salida}\nFIN\nexit {rc}\n")
    falso.chmod(0o755)


def _df_con(env: dict, libres_kb: int) -> None:
    total = 244_000_000
    _df_falso(env, f"{DF_CABECERA}\n/dev/disk1s1 {total} {total - libres_kb} {libres_kb} 99% /")


def _sqlite3_que_avisa(env: dict, tmp_path: Path) -> Path:
    """sqlite3 que deja constancia de que lo llamaron y le pasa la orden al de verdad."""
    marca = tmp_path / "sqlite3-llamado"
    real = shutil.which("sqlite3")
    falso = Path(env["PATH"].split(":")[0]) / "sqlite3"
    falso.write_text(f'#!/bin/sh\n: > "{marca}"\nexec "{real}" "$@"\n')
    falso.chmod(0o755)
    return marca


def _correr(env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=45
    )


def _log(env: dict) -> str:
    f = Path(env["HOME"]) / ".local/share/devtrack/fleet-sync.log"
    return f.read_text() if f.exists() else ""


def _pesa_kb(db: Path) -> int:
    wal = db.with_name(db.name + "-wal")
    return (db.stat().st_size + (wal.stat().st_size if wal.exists() else 0)) // 1024 + 1


def test_sin_espacio_para_la_copia_no_se_copia(tmp_path):
    env, db, recibido = _entorno(tmp_path)
    _base(db, 2000)  # ~2 MB
    marca = _sqlite3_que_avisa(env, tmp_path)
    _df_con(env, 1024)  # 1 MB libre: la base no cabe
    r = _correr(env)
    assert r.returncode == 73, (r.returncode, r.stderr)  # EX_CANTCREAT, no el 74 de sqlite3
    assert not marca.exists(), "con el disco lleno sqlite3 no debía ni arrancar"
    assert not recibido.exists()
    assert "sin espacio" in _log(env)
    assert list(Path(env["TMPDIR"]).iterdir()) == []


def test_la_reserva_se_suma_a_lo_que_pesa_la_base(tmp_path):
    """No basta con que la copia quepa: después de escribirla tiene que QUEDAR la reserva."""
    env, db, recibido = _entorno(tmp_path)
    _base(db, 2000)
    marca = _sqlite3_que_avisa(env, tmp_path)
    _df_con(env, _pesa_kb(db) + 50 * 1024)  # cabe la base y sobran 50 MB
    env["DEVTRACK_SNAPSHOT_RESERVE_MB"] = "100"  # pero deben quedar 100
    r = _correr(env)
    assert r.returncode == 73, (r.returncode, r.stderr)
    assert not marca.exists()
    env["DEVTRACK_SNAPSHOT_RESERVE_MB"] = "10"  # con 10 de reserva sí alcanza
    r = _correr(env)
    assert r.returncode == 0, r.stderr
    assert marca.exists() and recibido.exists()


@pytest.mark.parametrize(
    "salida, rc",
    [
        ("df: /ruta: No such file or directory", 1),  # df falló
        (DF_CABECERA, 0),  # sólo la cabecera
        (f"{DF_CABECERA}\n/dev/disk1s1 100 50 muchos 50% /", 0),  # la columna no es un número
    ],
)
def test_si_el_espacio_no_se_puede_medir_tampoco_se_copia(tmp_path, salida, rc):
    """Una guarda que no pudo medir no deja pasar: lo dice y sale distinto de cero."""
    env, db, recibido = _entorno(tmp_path)
    _base(db, 50)
    marca = _sqlite3_que_avisa(env, tmp_path)
    _df_falso(env, salida, rc)
    r = _correr(env)
    assert r.returncode == 73, (r.returncode, r.stderr)
    assert not marca.exists() and not recibido.exists()
    assert "no se pudo medir" in _log(env)
    assert list(Path(env["TMPDIR"]).iterdir()) == []


def test_el_df_de_esta_maquina_se_lee_como_un_numero(tmp_path):
    """Con el `df` de verdad y una reserva imposible, el motivo es «sin espacio».

    Si la salida del `df` de esta plataforma no se entendiera, el renglón diría «no se
    pudo medir»: así la prueba cuida la lectura real en macOS y en Linux, que es donde
    se han escondido las diferencias (ver la prueba de la ruta que todavía no existe).
    """
    env, db, recibido = _entorno(tmp_path)
    _base(db, 50)
    marca = _sqlite3_que_avisa(env, tmp_path)
    env["DEVTRACK_SNAPSHOT_RESERVE_MB"] = str(10**9)  # mil millones de MB: nadie los tiene
    r = _correr(env)
    assert r.returncode == 73, (r.returncode, r.stderr)
    assert not marca.exists() and not recibido.exists()
    log = _log(env)
    assert "sin espacio" in log and "no se pudo medir" not in log


def test_reserva_mal_escrita_es_un_error_de_configuracion(tmp_path):
    env, db, recibido = _entorno(tmp_path)
    _base(db, 50)
    marca = _sqlite3_que_avisa(env, tmp_path)
    env["DEVTRACK_SNAPSHOT_RESERVE_MB"] = "mucho"
    r = _correr(env)
    assert r.returncode == 78, (r.returncode, r.stderr)  # EX_CONFIG, como el remoto sin definir
    assert not marca.exists() and not recibido.exists()
    assert "DEVTRACK_SNAPSHOT_RESERVE_MB" in _log(env)

