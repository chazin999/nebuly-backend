#!/bin/sh
set -eu

: "${PORT:=10000}"
: "${COBALT_PUBLIC_URL:=https://nebuly-media.onrender.com/v1/cobalt}"
export API_PORT=9001
export API_LISTEN_ADDRESS=127.0.0.1
export API_URL="${COBALT_PUBLIC_URL%/}/"
export HOST=127.0.0.1
export PORT_UNIVERSAL=3000

(cd /app && node src/cobalt) &
COBALT_PID=$!
(cd /opt/universalDownloader && PORT="$PORT_UNIVERSAL" npm start) &
UNIVERSAL_PID=$!

cleanup() {
    kill "$COBALT_PID" "$UNIVERSAL_PID" 2>/dev/null || true
    wait "$COBALT_PID" "$UNIVERSAL_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

i=0
while [ "$i" -lt 90 ]; do
    if ! kill -0 "$COBALT_PID" 2>/dev/null || ! kill -0 "$UNIVERSAL_PID" 2>/dev/null; then
        echo "A inicialização de um provedor falhou." >&2
        exit 1
    fi
    if curl -fsS http://127.0.0.1:9001/ >/dev/null 2>&1 && curl -fsS http://127.0.0.1:3000/ >/dev/null 2>&1; then
        break
    fi
    i=$((i + 1))
    sleep 1
done
if [ "$i" -ge 90 ]; then
    echo "Tempo esgotado ao iniciar as APIs auxiliares." >&2
    exit 1
fi

cd /opt/nebuly-media
/opt/venv/bin/gunicorn wsgi:app --bind "0.0.0.0:$PORT" --worker-class gthread --workers 1 --threads 6 --timeout 900 &
APP_PID=$!
set +e
wait "$APP_PID"
result=$?
set -e
exit "$result"
