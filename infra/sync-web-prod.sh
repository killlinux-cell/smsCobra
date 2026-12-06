#!/bin/sh
# Copie le dashboard + fiche site dans le conteneur EN COURS (pas de recreate).
# Usage : cd /opt/cobra && sh infra/sync-web-prod.sh

set -e

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

export COMPOSE="docker compose --env-file infra/.env.prod -f infra/docker-compose.prod.yml"

echo "=== Copie correctif passation (conteneur déjà démarré) ==="
$COMPOSE cp backend/accounts/views.py api:/app/accounts/views.py
$COMPOSE cp backend/checkins/face_verify.py api:/app/checkins/face_verify.py
$COMPOSE cp backend/config/urls.py api:/app/config/urls.py
$COMPOSE cp backend/config/settings.py api:/app/config/settings.py
$COMPOSE cp backend/webadmin/views.py api:/app/webadmin/views.py
$COMPOSE cp backend/webadmin/urls.py api:/app/webadmin/urls.py
$COMPOSE cp backend/webadmin/pwa.py api:/app/webadmin/pwa.py
$COMPOSE cp backend/webadmin/site_guard_roles.py api:/app/webadmin/site_guard_roles.py
$COMPOSE cp backend/reports/controller_visits.py api:/app/reports/controller_visits.py
$COMPOSE cp backend/reports/activity_feed.py api:/app/reports/activity_feed.py
$COMPOSE cp backend/webadmin/templates/webadmin/dashboard.html api:/app/webadmin/templates/webadmin/dashboard.html
$COMPOSE cp backend/webadmin/templates/webadmin/site_detail.html api:/app/webadmin/templates/webadmin/site_detail.html
$COMPOSE cp backend/webadmin/templates/webadmin/_site_guard_table.html api:/app/webadmin/templates/webadmin/_site_guard_table.html
$COMPOSE cp backend/webadmin/templates/webadmin/rapports.html api:/app/webadmin/templates/webadmin/rapports.html

echo "=== Empreintes manquantes (une fois, hors du chemin selfie) ==="
$COMPOSE exec -T api python manage.py backfill_face_embeddings --only-missing || true

echo "=== Restart API (sans recreer) ==="
$COMPOSE restart api
sleep 6

echo "=== Verification dans le conteneur ==="
$COMPOSE exec -T api grep -F "cobra-kpi-rlt" /app/webadmin/templates/webadmin/dashboard.html
$COMPOSE exec -T api grep -F "Équipe actuelle" /app/webadmin/templates/webadmin/site_detail.html
$COMPOSE exec -T api grep -F '"roulement"' /app/webadmin/views.py

$COMPOSE exec -T api grep -F "face_compute_slot" /app/accounts/views.py

echo "=== HTTP dashboard (Host smsapp24.com) ==="
curl -s -o /dev/null -w "HTTP %{http_code}\n" \
  -H "Host: smsapp24.com" \
  http://127.0.0.1:8000/dashboard/login/

echo "OK. Ouvrez https://smsapp24.com/dashboard/ en navigation privée (Ctrl+Shift+N) pour éviter le cache PWA."
echo ""
echo "Pour appliquer GUNICORN_WORKERS=5 (compose) sans perdre les copies :"
echo "  $COMPOSE up -d --force-recreate api"
echo "  sh infra/sync-web-prod.sh"
echo "Ne jamais laisser l'API recreée sans re-lancer ce script ensuite."
