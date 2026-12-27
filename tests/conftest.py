"""Fixtures compartidos.

`espacio_trabajo` reemplaza a `tmp_path` en los tests del watcher.

Por que: `IGNORED_DIRS` incluye "tmp" y `_is_ignored()` compara **por segmento
de ruta**, asi que cualquier archivo bajo `/tmp/...` se descarta — que es el
comportamiento correcto del producto. Pero el `tmp_path` de pytest vive en
`/tmp/pytest-of-<user>/...` en Linux y en `/private/var/folders/...` en macOS:
los mismos tests pasaban en una plataforma y fallaban en la otra, y el CI
llevaba en rojo desde el 2026-09-04 por esto. El defecto estaba en el arnes,
no en el watcher.

Por eso el espacio vive dentro del repo. Y como el repo suele estar dentro de
una raiz vigilada, el servicio en marcha veia estos archivos y los contaba
como trabajo real de quien corria la suite. Ahora la carpeta esta en
`IGNORED_DIRS` (el servicio la descarta) y el fixture la habilita solo para
la prueba que la pide, en este proceso.
"""
import shutil
import tempfile
from pathlib import Path

import pytest

from devtrack import fswatcher
from devtrack.fswatcher import _is_ignored


@pytest.fixture
def espacio_trabajo(monkeypatch):
    """Directorio temporal que el watcher BAJO PRUEBA si ve.

    `monkeypatch` devuelve la lista a su valor al terminar la prueba: lo que
    se habilita aca no queda habilitado para el resto del proceso."""
    base = Path(__file__).resolve().parent.parent / fswatcher.TEST_WORKSPACE_DIR
    base.mkdir(exist_ok=True)
    d = Path(tempfile.mkdtemp(prefix="ws-", dir=base))
    try:
        monkeypatch.setattr(
            fswatcher, "IGNORED_DIRS", fswatcher.IGNORED_DIRS - {fswatcher.TEST_WORKSPACE_DIR}
        )
        assert not _is_ignored(d / "x.py"), (
            f"el propio espacio de trabajo cae en IGNORED_DIRS: {d}"
        )
        yield d
    finally:
        # Tambien si la comprobacion de arriba falla: antes cada fallo dejaba
        # su carpeta vacia en el repo.
        shutil.rmtree(d, ignore_errors=True)
