#!/usr/bin/env bash
# Цветной лаунчер живого симулятора AI_Video_Map для терминала

set -euo pipefail

PROJECT_DIR="/home/work/AI_Video_Map"
MAP_DIR="${PROJECT_DIR}/maps/avatar06_full"

# Цвета для информативного вывода
CYAN="\033[1;36m"
GREEN="\033[1;32m"
YELLOW="\033[1;33m"
RED="\033[1;31m"
RESET="\033[0m"

echo -e "${CYAN}========================================================${RESET}"
echo -e "${GREEN}  AI_Video_Map 2.0 — Живой симулятор навигации без GPS${RESET}"
echo -e "${CYAN}========================================================${RESET}"

if [[ ! -d "${MAP_DIR}" ]]; then
    echo -e "${RED}[ОШИБКА] Не найдена карта: ${MAP_DIR}${RESET}"
    exit 1
fi

CHOICE="${1:-}"
if [[ -z "${CHOICE}" ]]; then
    echo -e "${YELLOW}Выберите сценарий моделирования:${RESET}"
    echo "  1) Второй вылет (AvatarG0007.mp4, старт с 164с — перехваты маршрута)"
    echo "  2) Второй вылет (AvatarG0007.mp4, с начала 0с)"
    echo "  3) Первый вылет (AvatarG0006.mp4, пролёт по собственной карте с 0с)"
    read -rp "Ваш выбор [1/2/3, Enter = 1]: " CHOICE
    CHOICE="${CHOICE:-1}"
fi

case "${CHOICE}" in
    1)
        VIDEO_PATH="/home/work/video/AvatarG0007.mp4"
        START_SEC="164"
        ;;
    2)
        VIDEO_PATH="/home/work/video/AvatarG0007.mp4"
        START_SEC="0"
        ;;
    3)
        VIDEO_PATH="/home/work/video/AvatarG0006.mp4"
        START_SEC="0"
        ;;
    *)
        echo -e "${RED}[ОШИБКА] Неизвестный вариант: ${CHOICE}${RESET}"
        exit 1
        ;;
esac

echo -e "${GREEN}[Старт] Карта:${RESET} ${MAP_DIR}"
echo -e "${GREEN}[Старт] Видео:${RESET} ${VIDEO_PATH} (с ${START_SEC} сек)"
echo -e "${CYAN}[Веб]   Браузер: http://127.0.0.1:8095/${RESET}"
echo -e "${YELLOW}[Клавиши в окне] SPACE — пауза | Q / ESC — выход${RESET}"

cd "${PROJECT_DIR}"
exec python3 "${PROJECT_DIR}/sim_live.py" \
    --map "${MAP_DIR}" \
    --video "${VIDEO_PATH}" \
    --start-sec "${START_SEC}" \
    --port 8095
