#!/usr/bin/env bash
# Единый цветной лаунчер графического пульта «Маша Т16 v.1.0» (PySide6).
# Запускает интерфейс БЕЗ автоподключения, проверяет среду и пишет лог в logs/pilot_gui.log.

set -euo pipefail

# Определяем корень проекта от расположения самого скрипта.
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LOG_DIR="${PROJECT_DIR}/logs"
LOG_FILE="${LOG_DIR}/pilot_gui.log"
CFG_FILE="${PROJECT_DIR}/remote/ui_config.json"

mkdir -p "${LOG_DIR}"

# Цвета для информативного вывода в терминале.
CYAN="\033[1;36m"
GREEN="\033[1;32m"
YELLOW="\033[1;33m"
RED="\033[1;31m"
GRAY="\033[0;37m"
RESET="\033[0m"

# Подавляем лишнее приветствие pygame в консоли при старте.
export PYGAME_HIDE_SUPPORT_PROMPT=1
export PYTHONPATH="${PROJECT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"

# Выводит красивую шапку лаунчера.
print_banner() {
    echo -e "${CYAN}========================================================${RESET}"
    echo -e "${GREEN}   Маша Т16 v.1.0 — Графический пульт управления БПЛА   ${RESET}"
    echo -e "${CYAN}========================================================${RESET}"
}

# Выводит справку по аргументам запуска.
show_help() {
    print_banner
    echo -e "${YELLOW}Использование:${RESET}"
    echo "  ./start_pilot.sh                — запуск окна пульта (без автоподключения)"
    echo "  ./start_pilot.sh --check        — проверка Python, PySide6, конфига и сети"
    echo "  ./start_pilot.sh --test         — быстрый прогон тестов конфига и GUI (offscreen)"
    echo "  ./start_pilot.sh --help         — показать эту подсказку"
    echo ""
    echo -e "${YELLOW}Флаги пульта (пробрасываются в remote.pilot_gui):${RESET}"
    echo "  --source keyboard|gamepad|rc_usb  выбор источника ввода"
    echo "  --host <IP> --port <UDP>          адрес борта (по умолчанию из ui_config.json)"
    echo "  --config <путь>                   альтернативный ui_config.json"
    echo "  --auto-connect                    автоматически открыть UDP при старте"
}

# Ищет интерпретатор Python 3 с установленным PySide6.
find_gui_python() {
    local candidates=(
        "${PROJECT_DIR}/.venv/bin/python3"
        "${HOME}/venv-ardupilot/bin/python3"
        "${HOME}/venv/bin/python3"
        "$(command -v python3 2>/dev/null || true)"
        "/usr/bin/python3"
    )
    local py
    for py in "${candidates[@]}"; do
        if [[ -n "${py}" && -x "${py}" ]]; then
            if "${py}" -c "import PySide6" >/dev/null 2>&1; then
                echo "${py}"
                return 0
            fi
        fi
    done
    return 1
}

# Проверяет окружение, конфиг и доступность дисплея (read-only).
run_checks() {
    local py="$1"
    local mode="${2:-strict}"

    echo -e "${CYAN}[1/4] Python и PySide6:${RESET} ${py}"
    local versions
    versions="$("${py}" -c "import PySide6; import pygame; print(f'PySide6 {PySide6.__version__}, pygame {pygame.__version__}')" 2>/dev/null || true)"
    if [[ -z "${versions}" ]]; then
        versions="$("${py}" -c "import PySide6; print(f'PySide6 {PySide6.__version__} (без pygame)')" 2>/dev/null)"
    fi
    echo -e "      ${GREEN}OK${RESET}: ${versions}"

    echo -e "${CYAN}[2/4] Проверка конфигурации:${RESET} ${CFG_FILE}"
    if [[ ! -f "${CFG_FILE}" ]]; then
        echo -e "      ${RED}[ОШИБКА]${RESET} Не найден файл настроек ${CFG_FILE}"
        return 1
    fi
    "${py}" "${PROJECT_DIR}/remote/ui_config.py" --selftest >/dev/null
    echo -e "      ${GREEN}OK${RESET}: ui_config.json валиден"

    echo -e "${CYAN}[3/4] Интерфейс WireGuard (read-only):${RESET}"
    if ip link show pc_wg0 >/dev/null 2>&1; then
        echo -e "      ${GREEN}OK${RESET}: туннель pc_wg0 поднят"
    else
        echo -e "      ${YELLOW}ИНФО${RESET}: туннель pc_wg0 не поднят (для канала с OPi5: ./run wg-up-pc)"
    fi

    echo -e "${CYAN}[4/4] Графический экран:${RESET}"
    if [[ -n "${DISPLAY:-}" || -n "${WAYLAND_DISPLAY:-}" ]]; then
        echo -e "      ${GREEN}OK${RESET}: DISPLAY=${DISPLAY:-} WAYLAND=${WAYLAND_DISPLAY:-}"
    elif [[ "${mode}" == "check" ]]; then
        echo -e "      ${YELLOW}ПРЕДУПРЕЖДЕНИЕ${RESET}: DISPLAY/WAYLAND_DISPLAY не задан (для запуска без экрана используйте --test)"
    else
        echo -e "      ${RED}[ОШИБКА]${RESET} Не найден графический сервер (DISPLAY и WAYLAND_DISPLAY пусты)"
        return 1
    fi
    return 0
}

# Разбор специальных флагов лаунчера (остальные уходят в pilot_gui).
ACTION="launch"
case "${1:-}" in
    -h|--help)
        show_help
        exit 0
        ;;
    --check)
        ACTION="check"
        shift
        ;;
    --test)
        ACTION="test"
        shift
        ;;
esac

print_banner

GUI_PY="$(find_gui_python || true)"
if [[ -z "${GUI_PY}" ]]; then
    echo -e "${RED}[ОШИБКА] Не найден python3 с библиотекой PySide6.${RESET}"
    echo -e "${GRAY}Установите PySide6 в окружение проекта или системный Python.${RESET}"
    exit 1
fi

cd "${PROJECT_DIR}"

if [[ "${ACTION}" == "check" ]]; then
    run_checks "${GUI_PY}" "check"
    echo -e "${GREEN}[ГОТОВО] Предпусковая проверка завершена.${RESET}"
    exit 0
fi

if [[ "${ACTION}" == "test" ]]; then
    echo -e "${CYAN}[Тест] Запуск offscreen smoke-тестов пульта и конфига...${RESET}"
    QT_QPA_PLATFORM=offscreen "${GUI_PY}" -m unittest \
        remote/test_ui_config.py remote/test_pilot_gui.py -v 2>&1 | tee "${LOG_FILE}"
    echo -e "${GREEN}[ГОТОВО] Все тесты пульта пройдены. Лог: ${LOG_FILE}${RESET}"
    exit 0
fi

run_checks "${GUI_PY}" "launch"
echo -e "${GREEN}[Старт] Лог запуска:${RESET} ${LOG_FILE}"
echo -e "${YELLOW}[Подсказка]${RESET} Пульт стартует БЕЗ автоподключения. Пробел — E-STOP."
echo -e "${CYAN}--------------------------------------------------------${RESET}"

# Запускаем графический пульт с записью вывода в logs/pilot_gui.log.
export AIVM_PILOT_TEE=1
printf '\n=== Запуск %s ===\n' "$(date '+%Y-%m-%d %H:%M:%S')" >> "${LOG_FILE}"
exec > >(tee -a "${LOG_FILE}") 2>&1
exec "${GUI_PY}" -m remote.pilot_gui "$@"
