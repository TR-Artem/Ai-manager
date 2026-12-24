#!/usr/bin/env bash
# Резервная копия PostgreSQL через pg_dump внутри контейнера db.
# Использование: ./scripts/backup_db.sh [каталог]
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

BACKUP_DIR="${1:-${BACKUP_DIR:-backups}}"
DB_USER="${POSTGRES_USER:-ai_manager}"
DB_NAME="${POSTGRES_DB:-ai_manager}"
mkdir -p "$BACKUP_DIR"
STAMP="$(date +%Y%m%d_%H%M%S)"
TARGET="$BACKUP_DIR/ai_manager_${STAMP}.sql"

if ! docker compose ps --status running --services 2>/dev/null | grep -qx "db"; then
  echo "Ошибка: контейнер db не запущен. Сначала выполните: docker compose up -d" >&2
  exit 1
fi

echo "Создаю резервную копию БД '$DB_NAME' -> $TARGET ..."
if ! docker compose exec -T db pg_dump -U "$DB_USER" -d "$DB_NAME" --clean --if-exists > "$TARGET"; then
  rm -f "$TARGET"
  echo "Ошибка: pg_dump завершился неудачно, файл не создан." >&2
  exit 1
fi

if [ ! -s "$TARGET" ]; then
  rm -f "$TARGET"
  echo "Ошибка: pg_dump создал пустой файл." >&2
  exit 1
fi

SIZE="$(wc -c < "$TARGET" | tr -d ' ')"
echo "Готово: $TARGET ($SIZE байт)"
