#!/usr/bin/env bash
# Push periódico de la devtrack.sqlite3 local hacia un host "cerebro" de tu
# flota (ej. un servidor propio siempre encendido), como snapshot por-host
# bajo hosts/<hostname>.sqlite3.
#
# Por qué push y no pull: si el host remoto no puede iniciar SSH hacia esta
# máquina (no hay sshd escuchando), pero esta máquina SÍ puede alcanzar al
# remoto (ej. vía Tailscale o tu VPN), conviene correr el push desde el
# origen. Este script corre en la máquina ORIGEN e ignora fallos de red de
# forma silenciosa — si el remoto está offline o esta máquina está dormida
# cuando el LaunchAgent debería disparar, simplemente no hay sync en ese
# ciclo y el próximo intento (siguiente StartInterval) lo retoma. Nunca debe
# fallar de forma ruidosa: es un job de fondo, no un servicio crítico.
#
# Configurar con la variable de entorno DEVTRACK_FLEET_REMOTE, ej.:
#   export DEVTRACK_FLEET_REMOTE="user@your-remote-host"
set -uo pipefail

DEVTRACK_DB="$HOME/.local/share/devtrack/devtrack.sqlite3"
REMOTE_HOST="${DEVTRACK_FLEET_REMOTE:-}"
REMOTE_DIR="~/.local/share/devtrack/hosts"
LOCAL_HOSTNAME="$(hostname)"
LOG_FILE="$HOME/.local/share/devtrack/fleet-sync.log"

mkdir -p "$(dirname "$LOG_FILE")"

# Un fallo de CONFIGURACIÓN no es lo mismo que un fallo de RED. La red se cae
# sola y se arregla sola: ahí el silencio es correcto (ver cabecera). Pero una
# variable sin definir no se arregla nunca — y saliendo con 0, launchd reporta
# éxito para siempre. Pasó: 15 horas de corridas "exitosas" cada 30 min sin
# enviar un byte, mientras el panel de flota mostraba esta máquina como "sin
# actividad". Salir != 0 hace que `launchctl list` muestre el código y que el
# problema sea visible sin leer este log.
if [ -z "$REMOTE_HOST" ]; then
  echo "$(date -Iseconds) ERROR: DEVTRACK_FLEET_REMOTE no está configurado — nada que sincronizar" >> "$LOG_FILE"
  echo "devtrack-fleet-push: DEVTRACK_FLEET_REMOTE no está configurado" >&2
  exit 78  # EX_CONFIG (sysexits.h): error de configuración, no transitorio
fi

if [ ! -f "$DEVTRACK_DB" ]; then
  echo "$(date -Iseconds) ERROR: no existe $DEVTRACK_DB" >> "$LOG_FILE"
  echo "devtrack-fleet-push: no existe $DEVTRACK_DB" >&2
  exit 66  # EX_NOINPUT: falta el origen; tampoco se arregla solo
fi

ssh -o ConnectTimeout=8 -o BatchMode=yes "$REMOTE_HOST" "mkdir -p $REMOTE_DIR" >/dev/null 2>&1

# Snapshot consistente ANTES de transferir. Rsyncar la .sqlite3 viva falla con
# "failed verification -- update discarded": DevTrack escribe mientras rsync
# copia, el checksum del final no coincide con el del principio y la
# transferencia se descarta entera. Con 121MB de DB eso son minutos de red
# tirados cada 30 min, y el destino quedándose con el snapshot viejo.
# Un snapshot de sqlite3 produce una copia coherente (respeta el WAL) y, al
# ser un archivo estático, rsync sí puede verificarla.
# El snapshot va DENTRO de una carpeta temporal propia, a una ruta que todavía no
# existe (2026-12-26): `mktemp` de archivo lo deja creado, y el sqlite3 de macOS
# (3.43.2) rechaza `VACUUM INTO` sobre un archivo que ya existe aunque esté vacío
# ("output file already exists"). El de Linux lo acepta: por eso pasó la
# reproducción y pasó el CI, y el push salió con 74 en la máquina donde corre.
SNAPDIR="$(mktemp -d "${TMPDIR:-/tmp}/devtrack-snapshot.XXXXXX")" || exit 74  # EX_IOERR
SNAPSHOT="$SNAPDIR/devtrack.sqlite3"
SQ_PID=""
# Al salir se va la carpeta entera, con lo que sqlite3 haya dejado al lado del
# snapshot (2026-12-20: un snapshot cortado a mitad dejó su `-journal` en $TMPDIR).
# Y si launchd mata el script, el sqlite3 hijo no debe quedar huérfano copiando.
trap '[ -n "$SQ_PID" ] && kill "$SQ_PID" 2>/dev/null; rm -rf -- "$SNAPDIR"' EXIT

# Antes de copiar, mirar si cabe (2026-12-26). El snapshot es una copia ENTERA de la
# base (~600 MB ese día) que vive unos segundos en el temporal. Con el disco casi
# lleno, `VACUUM INTO` escribe hasta agotar el espacio y sólo entonces falla: mientras
# dura el intento la máquina no tiene un byte libre, y eso lo pagan los demás programas,
# cada media hora. La cuenta: lo que pesa la base más su -wal (cota por arriba: la copia
# sale compactada) más una reserva que tiene que QUEDAR libre mientras la copia existe
# (DEVTRACK_SNAPSHOT_RESERVE_MB, 1024 por defecto; 0 la apaga). Si no cabe, no se copia:
# renglón en el log y salida 73 (EX_CANTCREAT), distinta del 74 de un sqlite3 que falló,
# para que `launchctl list` diga cuál de las dos fue. Y si el espacio no se puede medir,
# tampoco se copia: una guarda que no midió no deja pasar.
RESERVE_MB="${DEVTRACK_SNAPSHOT_RESERVE_MB:-1024}"
case "$RESERVE_MB" in
  '' | *[!0-9]*)
    echo "$(date -Iseconds) ERROR: DEVTRACK_SNAPSHOT_RESERVE_MB debe ser un número entero de MB y vale '$RESERVE_MB'" >> "$LOG_FILE"
    echo "devtrack-fleet-push: DEVTRACK_SNAPSHOT_RESERVE_MB no es un número" >&2
    exit 78  # EX_CONFIG: tampoco se arregla solo
    ;;
esac
DB_BYTES="$(wc -c <"$DEVTRACK_DB")"
WAL_BYTES=0
if [ -f "$DEVTRACK_DB-wal" ]; then
  WAL_BYTES="$(wc -c <"$DEVTRACK_DB-wal")"
fi
NEED_KB=$(((DB_BYTES + WAL_BYTES) / 1024 + 1 + RESERVE_MB * 1024))
# `df -P` es el formato POSIX: una sola línea por sistema de archivos y la cuarta
# columna son los bloques libres; `-k` los da en KB en macOS y en Linux.
FREE_KB="$(df -Pk "$SNAPDIR" 2>/dev/null | awk 'NR == 2 { print $4 }')"
case "$FREE_KB" in
  '' | *[!0-9]*)
    echo "$(date -Iseconds) ERROR: no se pudo medir el espacio libre del temporal ($SNAPDIR) — no se copia la base" >> "$LOG_FILE"
    echo "devtrack-fleet-push: no se pudo medir el espacio libre del temporal" >&2
    exit 73  # EX_CANTCREAT
    ;;
esac
if [ "$FREE_KB" -lt "$NEED_KB" ]; then
  echo "$(date -Iseconds) ERROR: sin espacio para el snapshot: hacen falta $((NEED_KB / 1024)) MB libres en el temporal (la base más una reserva de $RESERVE_MB MB) y hay $((FREE_KB / 1024)) — no se copia la base" >> "$LOG_FILE"
  echo "devtrack-fleet-push: sin espacio para el snapshot ($((FREE_KB / 1024)) MB libres, hacen falta $((NEED_KB / 1024)))" >&2
  exit 73  # EX_CANTCREAT
fi

# `.timeout` NO es opcional (2026-08-10): sin el busy timeout, el snapshot falla con
# "Error: database is locked" en cuanto DevTrack esté escribiendo — que es SIEMPRE.
# El timer corrió durante días dejando un snapshot de CERO bytes con exit 0. El CLI no
# hereda el busy timeout de ningún driver: hay que pedírselo.
#
# `VACUUM INTO` y NO `.backup` (2026-12-20, backlog 6a2a1a09): el `.backup` del CLI
# copia de a 100 páginas, y la API de backup online REINICIA la copia cada vez que
# otra conexión escribe la base. DevTrack escribe sin parar, así que con ~500 MB la
# copia no terminaba nunca: la Mac quedó HORAS con sqlite3 al 45-99 % de CPU, y como
# launchd no dispara una corrida nueva mientras otra vive, el destino dejó de recibir
# snapshots. Reproducido 2026-12-23 (195 MB en WAL, un escritor cada 5 ms): `.backup`
# sin terminar a los 60 s, `VACUUM INTO` en <1 s con integrity_check ok. Sin escritor
# `.backup` tardaba 0 s — por eso las corridas viejas "andaban". `VACUUM INTO` es UNA
# transacción de lectura: en WAL no bloquea al escritor ni se reinicia, y además sale
# compactada y en modo rollback, sin -wal que viaje aparte. Lo fija
# tests/test_fleet_push.py.
#
# Y con tope (DEVTRACK_SNAPSHOT_TIMEOUT, 600 s por defecto): pase lo que pase, un
# snapshot no vuelve a ocupar la máquina por horas. macOS no trae `timeout(1)`, de ahí
# el vigilante en bash: sondea cada segundo, así que no deja procesos colgando.
SNAPSHOT_TIMEOUT="${DEVTRACK_SNAPSHOT_TIMEOUT:-600}"
sqlite3 -cmd ".timeout 30000" "$DEVTRACK_DB" "VACUUM INTO '$SNAPSHOT'" 2>>"$LOG_FILE" &
SQ_PID=$!
(
  i=0
  while [ "$i" -lt "$SNAPSHOT_TIMEOUT" ]; do
    sleep 1
    kill -0 "$SQ_PID" 2>/dev/null || exit 0
    i=$((i + 1))
  done
  kill -TERM "$SQ_PID" 2>/dev/null
) &
WD_PID=$!
wait "$SQ_PID"
SQ_RC=$?
SQ_PID=""
kill "$WD_PID" 2>/dev/null
wait "$WD_PID" 2>/dev/null

if [ "$SQ_RC" -ne 0 ]; then
  if [ "$SQ_RC" -eq 143 ]; then
    echo "$(date -Iseconds) ERROR: el snapshot superó el tope de ${SNAPSHOT_TIMEOUT}s y se cortó" >> "$LOG_FILE"
  fi
  echo "$(date -Iseconds) ERROR: no se pudo generar el snapshot consistente (sqlite3 rc=$SQ_RC)" >> "$LOG_FILE"
  echo "devtrack-fleet-push: el snapshot con sqlite3 falló (rc=$SQ_RC)" >&2
  exit 74  # EX_IOERR: problema local, no transitorio de red
fi

if rsync -az --timeout=15 -e "ssh -o ConnectTimeout=8 -o BatchMode=yes" \
    "$SNAPSHOT" "$REMOTE_HOST:$REMOTE_DIR/$LOCAL_HOSTNAME.sqlite3" 2>>"$LOG_FILE"; then
  echo "$(date -Iseconds) ok: sync $LOCAL_HOSTNAME -> $REMOTE_HOST ($(wc -c <"$SNAPSHOT") bytes)" >> "$LOG_FILE"
else
  # Acá sí el silencio es correcto: la red se cae sola y se arregla sola.
  echo "$(date -Iseconds) warn: rsync fallido (remoto inalcanzable o red caída) — reintenta en el próximo ciclo" >> "$LOG_FILE"
fi

exit 0
