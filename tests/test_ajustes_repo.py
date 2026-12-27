"""Los ajustes de repo de Claude Code apagan entera la atribución del arnés.

Mientras `attribution.sessionUrl` no sea `false` (vale verdadero si no se dice
nada), el arnés añade al mensaje de un commit un trailer con la dirección de la
sesión; con `commit` y `pr` sin vaciar añade además su propia firma. El ajuste
de usuario de cada equipo ya lo apaga, pero una sesión que no lo tiene (un
equipo nuevo, una sesión en la nube) sólo lee los ajustes del repo.

Estos tests fijan dos cosas:
  1. la clave está completa y en forma de objeto (un `true`/`false` suelto ahí
     hace que las versiones viejas del arnés se salten el archivo entero);
  2. el archivo no lleva nada más: este repo es público, y permisos, variables
     de entorno o rutas de un equipo no tienen por qué viajar en él.
"""
import json
from pathlib import Path

AJUSTES = Path(__file__).resolve().parents[1] / ".claude" / "settings.json"


def _ajustes() -> dict:
    return json.loads(AJUSTES.read_text(encoding="utf-8"))


def test_la_atribucion_del_arnes_esta_apagada_entera():
    assert _ajustes()["attribution"] == {"commit": "", "pr": "", "sessionUrl": False}


def test_el_archivo_no_lleva_nada_mas():
    assert set(_ajustes()) == {"attribution"}
