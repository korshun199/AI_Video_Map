#!/usr/bin/env bash
# Одноразовая активация автозапуска веб-пульта «Маша Т16 v.1.0» на VPS (требует sudo).
# Ставит ffmpeg (если отсутствует), включает systemd-службу aivm-vd.service
# и подключает https://systemio.ru/vd/ в nginx с резервной копией и автооткатом при ошибке.
set -euo pipefail

# Каталоги и файлы на VPS.
APP_DIR="/home/work/aivm-vd"
SERVICE_SRC="${APP_DIR}/vd/deploy/aivm-vd.service"
SERVICE_DST="/etc/systemd/system/aivm-vd.service"
NGINX_INC="${APP_DIR}/vd/deploy/nginx-vd-location.conf"
NGINX_SITE="/etc/nginx/sites-available/systemio"
BACKUP_DIR="/home/work/backups"
TS="$(date +%Y%m%d_%H%M%S)"
INCLUDE_LINE="    include ${NGINX_INC};"

if [[ "$(id -u)" -ne 0 ]]; then
    echo "[ОШИБКА] Запустите скрипт через sudo: sudo bash $0" >&2
    exit 1
fi

test -f "${SERVICE_SRC}" || { echo "[ОШИБКА] Нет файла ${SERVICE_SRC}" >&2; exit 1; }
test -f "${NGINX_INC}" || { echo "[ОШИБКА] Нет файла ${NGINX_INC}" >&2; exit 1; }
test -f "${NGINX_SITE}" || { echo "[ОШИБКА] Нет файла ${NGINX_SITE}" >&2; exit 1; }

# 1. Проверяем ffmpeg для приёма и перекодирования видеопотока H.264/MPEG-TS -> MJPEG.
if ! command -v ffmpeg >/dev/null 2>&1; then
    echo "[VD] Устанавливаю ffmpeg..."
    apt-get update && apt-get install -y ffmpeg
else
    echo "[VD] ffmpeg уже установлен: $(command -v ffmpeg)"
fi

# 2. Устанавливаем и запускаем systemd-службу в автозагрузке.
echo "[VD] Устанавливаю ${SERVICE_DST}..."
install -m 0644 "${SERVICE_SRC}" "${SERVICE_DST}"
systemctl daemon-reload
systemctl enable --now aivm-vd.service
systemctl --no-pager --full status aivm-vd.service | head -n 15

# 3. Подключаем nginx /vd/ с обязательной резервной копией и проверкой nginx -t.
mkdir -p "${BACKUP_DIR}"
NGINX_BAK="${BACKUP_DIR}/nginx-systemio.${TS}.bak"
cp "${NGINX_SITE}" "${NGINX_BAK}"
echo "[VD] Резервная копия nginx: ${NGINX_BAK}"

if ! grep -Fq "${NGINX_INC}" "${NGINX_SITE}"; then
    # Вставляем include прямо перед первым 'location / {' в SSL-блоке systemio.
    python3 - "${NGINX_SITE}" "${INCLUDE_LINE}" <<'PY'
import pathlib, sys
site = pathlib.Path(sys.argv[1])
inc_line = sys.argv[2]
txt = site.read_text(encoding="utf-8")
marker = "    location / {"
if marker not in txt:
    raise SystemExit("Не найден блок '    location / {' в конфиге nginx")
txt = txt.replace(marker, f"    # AI_Video_Map Web Cockpit (/vd/)\n{inc_line}\n{marker}", 1)
site.write_text(txt, encoding="utf-8")
PY
    echo "[VD] Добавлен include ${NGINX_INC} в ${NGINX_SITE}"
else
    echo "[VD] Include уже подключён в ${NGINX_SITE}"
fi

# Проверяем конфиг nginx; при ошибке откатываем бэкап.
if ! nginx -t; then
    echo "[ОШИБКА] nginx -t не прошёл — откатываю ${NGINX_BAK}" >&2
    cp "${NGINX_BAK}" "${NGINX_SITE}"
    exit 1
fi
systemctl reload nginx

# 4. Локальная и внешняя проверка готовности.
echo "[VD] Проверяю health-check..."
sleep 1
curl -fsS http://127.0.0.1:8092/health && echo
echo "[ГОТОВО] Веб-пульт запущен в автозагрузке: https://systemio.ru/vd/"
echo "[НАПОМИНАНИЕ] Тестовый пароль по умолчанию: 1111 (смени его сразу в Настройках!)"
