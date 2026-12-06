#!/bin/sh
# Synchronise le code applicatif dans le conteneur EN COURS (pas de recreate).
# Usage : cd /opt/cobra && sh infra/sync-web-prod.sh
#
# IMPORTANT : ne pas copier docker-entrypoint.sh ; ne pas faire up -d api
# sans relancer ce script juste après.

set -e

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

export COMPOSE="docker compose --env-file infra/.env.prod -f infra/docker-compose.prod.yml"

echo "=== Copie paquets Python (conteneur api déjà démarré) ==="
# Dossiers entiers = plus de ModuleNotFoundError fichier par fichier.
$COMPOSE cp backend/accounts api:/app/accounts
$COMPOSE cp backend/shifts api:/app/shifts
$COMPOSE cp backend/reports api:/app/reports
$COMPOSE cp backend/checkins api:/app/checkins
$COMPOSE cp backend/webadmin api:/app/webadmin
$COMPOSE cp backend/config api:/app/config
$COMPOSE cp backend/alerts api:/app/alerts
$COMPOSE cp backend/sites api:/app/sites

echo "=== Même code sur Celery (si le conteneur tourne) ==="
$COMPOSE cp backend/accounts celery_worker:/app/accounts 2>/dev/null || true
$COMPOSE cp backend/shifts celery_worker:/app/shifts 2>/dev/null || true
$COMPOSE cp backend/reports celery_worker:/app/reports 2>/dev/null || true
$COMPOSE cp backend/checkins celery_worker:/app/checkins 2>/dev/null || true
$COMPOSE cp backend/alerts celery_worker:/app/alerts 2>/dev/null || true
$COMPOSE restart celery_worker 2>/dev/null || true

echo "=== Empreintes manquantes (hors chemin selfie) ==="
$COMPOSE exec -T api python manage.py backfill_face_embeddings --only-missing || true

echo "=== Restart API (sans recreer) ==="
$COMPOSE restart api
sleep 12

echo "=== Verification ==="
$COMPOSE exec -T api test -f /app/reports/controller_visits.py
$COMPOSE exec -T api test -f /app/shifts/assignment_pick.py
$COMPOSE exec -T api grep -F "face_compute_slot" /app/accounts/views.py
$COMPOSE exec -T api grep -F "cobra-kpi-rlt" /app/webadmin/templates/webadmin/dashboard.html || true
$COMPOSE ps api
$COMPOSE logs api --tail=25

echo "=== HTTP dashboard ==="
curl -s -o /dev/null -w "HTTP %{http_code}\n" \
  -H "Host: smsapp24.com" \
  http://127.0.0.1:8000/dashboard/login/ || true

echo "OK si HTTP 200 ou 302. Sinon : $COMPOSE logs api --tail=80"
echo "APK / navigation privée : https://smsapp24.com/dashboard/"
