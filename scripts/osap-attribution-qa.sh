#!/bin/bash
# Limpieza determinista de atribuciones (sin IA, sin tocar personas ni URLs).
# Se ejecuta desde systemd; deja informe CSV y log.
set -euo pipefail

ROOT="/home/ocw/openmusicrepository.com/osap-storage"
cd "$ROOT"
export OSAP_ENV=production
export OSAP_CONFIG=config.yaml

mkdir -p var
{
  echo "[$(date -Is)] attribution QA"
  .venv/bin/python scripts/audit_multi_composers.py \
    --apply-exact --apply-source --apply-covered --allow-prod
} >> var/attribution_qa.log 2>&1
