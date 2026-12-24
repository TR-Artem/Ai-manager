#!/usr/bin/env bash
# Восстановление PostgreSQL из файла, созданного scripts/backup_db.sh.
# Использование: ./scripts/restore_db.sh <файл.sql> [--yes]
# ВНИМАНИЕ: перезаписывает объекты в БД. На время восстановления остановите api/worker/beat.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [ $# -lt 1 ]; then
  echo "Использование: $0 <файл.sql> [--yes]" >&2
  exit 1
fi

SOURCE="$1"
CONFIRM="${2:-}"
if [ ! -f "$SOURCE" ]; then
  echo "Ошибка: файл резервной копии не найден: $SOURCE" >&2
  exit 1
fi
if [ ! -s "$SOURCE" ]; then
  echo "Ошибка: файл резервной копии пустой: $SOURCE" >&2
  exit 1
fi

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

DB_USER="${POSTGRES_USER:-ai_manager}"
DB_NAME="${POSTGRES_DB:-ai_manager}"

if ! docker compose ps --status running --services 2>/dev/null | grep -qx "db"; then
  echo "Ошибка: контейнер db не запущен. Сначала выполните: docker compose up -d db" >&2
  exit 1
fi

if [ "$CONFIRM" != "--yes" ] && [ "$CONFIRM" != "-y" ]; then
  if [ -t 0 ]; then
    read -r -p "Восстановить БД '$DB_NAME' из '$SOURCE'? Данные будут перезаписаны [y/N]: " ANSWER
    case "$ANSWER" in
      y|Y|yes|YES) ;;
      *) echo "Отменено."; exit 1 ;;
    esac
  else
    echo "Ошибка: неинтерактивный запуск требует флаг --yes." >&2
    exit 1
  fi
fi

echo "Восстанавливаю БД '$DB_NAME' из $SOURCE ..."
if ! docker compose exec -T db psql -v ON_ERROR_STOP=1 -U "$DB_USER" -d "$DB_NAME" < "$SOURCE"; then
  echo "Ошибка: psql завершился с ошибкой. Проверьте лог выше." >&2
  exit 1
fi

echo "Готово: БД '$DB_NAME' восстановлена. Перезапустите api/worker/beat при необходимости."
