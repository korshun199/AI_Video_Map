#!/usr/bin/env bash
# Собирает локальный диагностический ArduCopter для счётчика UART2 RX.
set -euo pipefail

# Пути проекта и закреплённого исходника ArduPilot.
project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)" # Корень проекта.
source_dir="$project_dir/tmp/ardupilot" # Закреплённая копия исходника.
source_commit='d9c5097c3d8333435712ffed86bca8ce00c4bb46' # Ожидаемый релиз ArduPilot.
board_name='AIVM-TBF81-F405-Direct' # Локальная цель TBF81.
board_id='7150' # ID цели в APJ.
board_dir="$source_dir/libraries/AP_HAL_ChibiOS/hwdef/$board_name" # Папка цели hwdef.
protocol_file="$source_dir/libraries/AP_RCProtocol/AP_RCProtocol.cpp" # Абсолютный путь исходника UART-сканера.
protocol_rel='libraries/AP_RCProtocol/AP_RCProtocol.cpp' # Путь исходника относительно Git-корня.
diag_patch="$project_dir/fc/tbf81_uart_diag.patch" # Маленький обратимый патч диагностики.
python_cmd="${ARDUPILOT_PYTHON:-/home/oleg/venv-ardupilot/bin/python3}" # Python с empy.
patch_applied=0 # Признак временно применённого патча.

# Возвращает исходник ArduPilot к чистому состоянию после сборки или ошибки.
restore_source() {
    if [[ "$patch_applied" -eq 1 ]]; then
        if git -C "$source_dir" apply --reverse "$diag_patch"; then
            patch_applied=0
            echo '[Исходник] Временный диагностический патч снят.'
        else
            echo '[ОШИБКА] Не удалось автоматически снять патч; исходник оставлен для ручной проверки.' >&2
            return 1
        fi
    fi
}

# Снимает патч при любом штатном завершении shell-скрипта.
cleanup() {
    local result=$? # Сохраняет код завершения сборки до очистки.
    restore_source || result=1
    exit "$result"
}
trap cleanup EXIT

# Проверяет, что исходник и временная плата соответствуют закреплённому проекту.
if [[ ! -d "$source_dir/.git" ]]; then
    echo '[ОШИБКА] Не найдена локальная копия tmp/ardupilot.' >&2
    exit 1
fi
if [[ "$(git -C "$source_dir" rev-parse HEAD)" != "$source_commit" ]]; then
    echo '[ОШИБКА] Коммит ArduPilot отличается от закреплённого 4.7.3.' >&2
    exit 1
fi
if ! git -C "$source_dir" diff --quiet HEAD -- "$protocol_rel"; then
    echo '[ОШИБКА] AP_RCProtocol.cpp уже изменён; отказываюсь затереть чужую правку.' >&2
    exit 1
fi
if [[ ! -f "$board_dir/hwdef.dat" ]] || ! cmp -s "$project_dir/fc/tbf81.hwdef" "$board_dir/hwdef.dat"; then
    echo '[ОШИБКА] Временный hwdef не совпадает с fc/tbf81.hwdef.' >&2
    exit 1
fi
if [[ ! -f "$board_dir/defaults.parm" ]] || ! cmp -s "$project_dir/fc/tbf81.defaults.parm" "$board_dir/defaults.parm"; then
    echo '[ОШИБКА] Временный defaults.parm не совпадает с проектом.' >&2
    exit 1
fi
if [[ ! -x "$python_cmd" ]] || ! "$python_cmd" -c 'import em' >/dev/null 2>&1; then
    echo '[ОШИБКА] Не найден Python ArduPilot с модулем empy.' >&2
    exit 1
fi

# Создаёт новую папку вывода, чтобы не менять обычную сборку.
build_root="$(mktemp -d "$project_dir/tmp/tbf81-uartdiag.XXXXXXXX")" # Уникальная папка артефактов.
build_dir="$build_root/build" # Отдельный каталог Waf.
manifest="$build_root/manifest.txt" # Сводка размера и хеша образа.
echo "[Диагностика] Вывод сборки: $build_root"
echo '[Диагностика] Сборка считает UART2/CRSF и показывает CRSF-значения каналов до и после RCInput; моторное управление не меняется.'

# Применяет патч только на время изолированной сборки.
git -C "$source_dir" apply --check "$diag_patch"
git -C "$source_dir" apply "$diag_patch"
patch_applied=1
cd "$source_dir"
"$python_cmd" ./waf configure --board "$board_name" --no-submodule-update \
    --out="$build_dir" --define=AP_RC_PROTOCOL_UART_DIAG=1
"$python_cmd" ./waf --out="$build_dir" copter -j 4
restore_source

# Проверяет BIN и APJ и записывает локальный манифест сборки.
image_file="$build_dir/$board_name/bin/arducopter.bin" # Raw-образ приложения.
apj_file="$build_dir/$board_name/bin/arducopter.apj" # Упакованный образ ArduPilot.
python3 - "$image_file" "$apj_file" "$manifest" "$board_name" "$board_id" <<'PY'
import base64
from hashlib import sha256
import json
from pathlib import Path
import sys
import zlib

# Читает пути, имя платы и ожидаемый APJ Board ID.
image_path, apj_path, manifest_path = map(Path, sys.argv[1:4])
board_name, expected_board_id = sys.argv[4], int(sys.argv[5])
image_limit = 768 * 1024
if not image_path.is_file() or not apj_path.is_file():
    raise SystemExit("Не созданы ожидаемые arducopter.bin и arducopter.apj.")
image = image_path.read_bytes()
apj = json.loads(apj_path.read_text(encoding="utf-8"))
apj_image = zlib.decompress(base64.b64decode(apj["image"]))
if not image or len(image) > image_limit:
    raise SystemExit(f"Размер BIN {len(image)} превышает лимит приложения {image_limit}.")
if apj.get("board_id") != expected_board_id or apj.get("image_size") != len(image):
    raise SystemExit("Board ID или размер APJ не совпадает с целью и BIN.")
if apj_image != image:
    raise SystemExit("Распакованный образ APJ не совпадает с raw BIN.")
digest = sha256(image).hexdigest()
manifest = "\n".join([
    f"board={board_name}",
    f"board_id={expected_board_id}",
    f"size={len(image)}",
    f"sha256={digest}",
    f"raw_image={image_path}",
    f"apj_image={apj_path}",
    "diagnostic_only=UART2 byte/frame counters plus CRSF and RCInput channel samples; no motor-control changes",
    "flashed=no",
]) + "\n"
manifest_path.write_text(manifest, encoding="utf-8")
print(f"[BIN] {image_path}")
print(f"[Размер] {len(image)} / {image_limit} байт")
print(f"[SHA-256] {digest}")
print(f"[APJ] {apj_path}")
print(f"[Манифест] {manifest_path}")
PY
