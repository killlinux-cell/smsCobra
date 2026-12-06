#!/bin/sh
# Synchronise le code applicatif dans le conteneur EN COURS (pas de recreate).
# Usage : cd /opt/cobra && sh infra/sync-web-prod.sh
#
# IMPORTANT :
# - ne pas copier docker-entrypoint.sh
# - docker cp d'un dossier vers un dossier existant crée un sous-dossier
#   (accounts/accounts) : on copie donc le contenu avec « /. »

set -e

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

export COMPOSE="docker compose --env-file infra/.env.prod -f infra/docker-compose.prod.yml"

sync_pkg() {
  pkg="$1"
  echo "--- sync $pkg ---"
  # Contenu du dossier (trailing /.) pour écraser /app/<pkg>/ sans imbriquer.
  $COMPOSE cp "backend/${pkg}/." "api:/app/${pkg}/"
}

echo "=== Copie contenu des paquets Python (sans imbrication) ==="
sync_pkg accounts
sync_pkg shifts
sync_pkg reports
sync_pkg checkins
sync_pkg webadmin
sync_pkg config
sync_pkg alerts
sync_pkg sites

echo "=== Nettoyage éventuels dossiers imbriqués (accounts/accounts, etc.) ==="
$COMPOSE exec -T api sh -c '
for p in accounts shifts reports checkins webadmin config alerts sites; do
  if [ -d "/app/$p/$p" ]; then
    echo "Fix nested /app/$p/$p"
    cp -a "/app/$p/$p/." "/app/$p/"
    rm -rf "/app/$p/$p"
  fi
done
'

echo "=== Même code sur Celery worker (best effort) ==="
for pkg in accounts shifts reports checkins alerts; do
  $COMPOSE cp "backend/${pkg}/." "celery_worker:/app/${pkg}/" 2>/dev/null || true
done
$COMPOSE restart celery_worker 2>/dev/null || true

echo "=== Restart API (sans recreer) ==="
$COMPOSE restart api
sleep 15

echo "=== Verification structure ==="
$COMPOSE exec -T api test -f /app/shifts/assignment_pick.py
$COMPOSE exec -T api test -f /app/reports/controller_visits.py
$COMPOSE exec -T api test -f /app/accounts/views.py
$COMPOSE exec -T api python -c "import shifts.assignment_pick, reports.controller_visits, accounts.views; print('imports_ok')"
$COMPOSE ps api
$COMPOSE logs api --tail=30

echo "=== HTTP dashboard ==="
curl -s -o /dev/null -w "HTTP %{http_code}\n" \
  -H "Host: smsapp24.com" \
  http://127.0.0.1:8000/dashboard/login/ || true

echo "OK si imports_ok + HTTP 200/302."
