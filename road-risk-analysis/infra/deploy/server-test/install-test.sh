#!/usr/bin/env bash
# Install / update the VIASafe TEST instance (run ON the server, in ~/viasafe-test/infra/deploy/server-test).
# Own project (viasafe-test), own volumes, own ports; production (viasafe-v2) is never stopped or changed.
#   ./install-test.sh            build + start          ./install-test.sh --status | --down | --logs [service]
set -euo pipefail
cd "$(dirname "$0")"
P="viasafe-test"
DC=(docker compose -p "$P" -f docker-compose.test.yml --env-file .env)
PROD_ENV="$HOME/viasafe-v2/infra/deploy/server-v2/.env"
case "${1:-}" in
  --status) "${DC[@]}" ps; exit 0 ;;
  --logs)   "${DC[@]}" logs --tail 100 -f ${2:-}; exit 0 ;;
  --down)   "${DC[@]}" down; echo "stopped (data kept)"; exit 0 ;;
esac
rand() { openssl rand -hex "${1:-16}"; }
val() { grep -E "^$1=" "$PROD_ENV" | tail -1 | cut -d= -f2-; }
if [ ! -f .env ]; then
  host_ip="$(val PUBLIC_HOST)"; host_ip="${host_ip:-$(hostname -I | awk '{print $1}')}"
  ( umask 077; cat > .env <<ENV
# VIASafe TEST instance — generated $(date -Is). Keep private (chmod 600).
PUBLIC_HOST=${host_ip}
API_PORT=28080
WEB_PORT=23000
MEDIA_PORT=29200
LS_PORT=28085
WORKER_CONCURRENCY=1
OMP_NUM_THREADS=4
# same sign-in and same key for stored secrets as production: the drive connection copied from it stays readable
ADMIN_EMAIL=$(val ADMIN_EMAIL)
ADMIN_PASSWORD=$(val ADMIN_PASSWORD)
SECRET_KEY=$(val SECRET_KEY)
DB_PASSWORD=$(rand 16)
MINIO_USER=viasafetest$(rand 3)
MINIO_PASSWORD=$(rand 16)
ENV
  )
  echo "▶ .env created"
fi
set -a; . ./.env; set +a
export WEB_URL="http://${PUBLIC_HOST}:${WEB_PORT}" PUBLIC_API_URL="http://${PUBLIC_HOST}:${API_PORT}"
export MEDIA_URL="http://${PUBLIC_HOST}:${MEDIA_PORT}"
LS_PORT="${LS_PORT:-28085}"; export LS_PORT LS_PUBLIC_URL="http://${PUBLIC_HOST}:${LS_PORT}"
# Label Studio of the test instance (box review of the training data): settings made once, kept private
LS_ENV=../../secrets/labelstudio.env
if [ ! -f "$LS_ENV" ]; then
  mkdir -p ../../secrets
  ( umask 077; cat > "$LS_ENV" <<LSENV
# Label Studio of the TEST instance - generated $(date -Is). Keep private.
# Read by the labelstudio container (env_file) and by the API (/app/secrets/labelstudio.env).
LABEL_STUDIO_USERNAME=${ADMIN_EMAIL:-admin@viasafe.local}
LABEL_STUDIO_PASSWORD=Ls-$(rand 8)
LABEL_STUDIO_USER_TOKEN=$(rand 20)
LABEL_STUDIO_ENABLE_LEGACY_API_TOKEN=true
LABEL_STUDIO_DISABLE_SIGNUP_WITHOUT_LINK=true
VIASAFE_LS_URL=http://labelstudio:8080
VIASAFE_LS_PUBLIC_URL=${LS_PUBLIC_URL}
VIASAFE_PUBLIC_API_URL=${PUBLIC_API_URL}
LSENV
  )
  echo "▶ Label Studio settings created: $(cd ../../secrets && pwd)/labelstudio.env"
fi
running_here="$(docker ps --filter "label=com.docker.compose.project=$P" -q | wc -l)"
for port in "$API_PORT" "$WEB_PORT" "$MEDIA_PORT" "$LS_PORT"; do
  if ss -ltn | awk '{print $4}' | grep -Eq "[:.]${port}$" && [ "$running_here" -eq 0 ]; then
    echo "✖ port ${port} is already in use — choose another one in .env"; exit 1
  fi
done
# routing data: a copy of production's volume (read only there), made once
if ! docker volume inspect "${P}_osrm_data" >/dev/null 2>&1; then
  echo "▶ copying the Cameroon routing data from production (read only) …"
  docker volume create --label com.docker.compose.project="$P" --label com.docker.compose.volume=osrm_data "${P}_osrm_data" >/dev/null
  docker run --rm -v viasafe-v2_osrm_data:/from:ro -v "${P}_osrm_data":/to alpine sh -c 'cp -a /from/. /to/ && du -sh /to'
fi
echo "▶ building images …"
nice -n 10 "${DC[@]}" build
echo "▶ starting …"
"${DC[@]}" up -d
echo -n "▶ waiting for the API "
for _ in $(seq 1 120); do curl -sf "http://127.0.0.1:${API_PORT}/health" >/dev/null && break; echo -n "."; sleep 5; done
curl -sf "http://127.0.0.1:${API_PORT}/health" >/dev/null && echo " ok" || { echo " ✖ not answering"; exit 1; }
echo "✔ TEST instance running — web ${WEB_URL}   API ${PUBLIC_API_URL}   Label Studio ${LS_PUBLIC_URL}"
echo "  Label Studio login: grep LABEL_STUDIO_ ../../secrets/labelstudio.env   (Training data page → Send to Label Studio)"
