#!/usr/bin/env bash
# Собрать отдельную лабораторную ArduCopter для TBF81 из закреплённого исходника.
set -euo pipefail

# Корни проекта и локальной копии ArduPilot.
project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
source_dir="$project_dir/tmp/ardupilot"
source_commit='d9c5097c3d8333435712ffed86bca8ce00c4bb46'
board_name='AIVM-TBF81-F405-Direct'
board_symbol='AP_HW_AIVM_TBF81_F405'
board_id='7150'
board_dir="$source_dir/libraries/AP_HAL_ChibiOS/hwdef/$board_name"
defaults_source="$project_dir/fc/tbf81.defaults.parm"

# Находим Python ArduPilot с установленным empy.
python_cmd="${ARDUPILOT_PYTHON:-python3}"
if ! "$python_cmd" -c 'import em' >/dev/null 2>&1; then
    if [[ -x /home/oleg/venv-ardupilot/bin/python3 ]]; then
        python_cmd=/home/oleg/venv-ardupilot/bin/python3
    else
        echo '[ОШИБКА] Нужен Python с empy; задайте ARDUPILOT_PYTHON.' >&2
        exit 1
    fi
fi

# Проверяем неизменность источника, чтобы сборка была воспроизводимой.
if [[ ! -d "$source_dir/.git" ]]; then
    echo '[ОШИБКА] Не найдена локальная копия tmp/ardupilot.' >&2
    exit 1
fi
if [[ "$(git -C "$source_dir" rev-parse HEAD)" != "$source_commit" ]]; then
    echo '[ОШИБКА] Коммит ArduPilot отличается от закреплённого 4.7.3.' >&2
    exit 1
fi

# Проверяем и добавляем локальный board ID только во временную копию исходника.
python3 - "$source_dir/Tools/AP_Bootloader/board_types.txt" "$board_symbol" "$board_id" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
symbol, wanted_id = sys.argv[2], sys.argv[3]
text = path.read_text(encoding="utf-8")
lines = text.splitlines()
for line in lines:
    fields = line.split()
    if not fields or fields[0].startswith("#") or len(fields) < 2:
        continue
    if fields[0] == symbol:
        if fields[-1] != wanted_id:
            raise SystemExit(f"{symbol} уже назначен ID {fields[-1]}.")
        break
    if fields[-1] == wanted_id:
        raise SystemExit(f"Board ID {wanted_id} уже занят: {line}")
else:
    marker = "# please fill gaps in the above ranges rather than adding past ID #7199"
    if marker not in text:
        raise SystemExit("Не найдено безопасное место для локального board ID.")
    text = text.replace(marker, f"{symbol:<36} {wanted_id}\n{marker}", 1)
    path.write_text(text, encoding="utf-8")
PY

# Копируем цель, не затрагивая конфигурацию HAKRCF405V2.
mkdir -p "$board_dir"
target_hwdef="$board_dir/hwdef.dat"
if [[ -f "$target_hwdef" ]] && ! cmp -s "$project_dir/fc/tbf81.hwdef" "$target_hwdef"; then
    if ! grep -q '^APJ_BOARD_ID AP_HW_AIVM_TBF81_F405$' "$target_hwdef"; then
        echo "[ОШИБКА] Временная цель принадлежит другой плате; оставляю её без изменений: $target_hwdef" >&2
        exit 1
    fi
fi
cp "$project_dir/fc/tbf81.hwdef" "$target_hwdef"
target_defaults="$board_dir/defaults.parm"
if [[ -f "$target_defaults" ]] && ! cmp -s "$defaults_source" "$target_defaults"; then
    echo "[ОШИБКА] Временная цель содержит другой defaults.parm; не перезаписываю: $target_defaults" >&2
    exit 1
fi
cp "$defaults_source" "$target_defaults"

# Обновляем только подмодули ArduPilot во временном каталоге.
git -C "$source_dir" submodule update --init --recursive --depth 1
cd "$source_dir"
"$python_cmd" ./waf configure --board "$board_name" --no-submodule-update
"$python_cmd" ./waf copter -j 4

# Проверяем границы 1 МиБ Flash и сохраняем хеш собранного raw-образа.
image_file="$source_dir/build/$board_name/bin/arducopter.bin"
apj_file="$source_dir/build/$board_name/bin/arducopter.apj"
manifest="$project_dir/tmp/tbf81_manifest.txt"
python3 - "$image_file" "$apj_file" "$manifest" "$source_commit" "$board_name" "$board_symbol" "$board_id" <<'PY'
import base64
from hashlib import sha256
import json
from pathlib import Path
import sys
import zlib

image, apj, manifest = map(Path, sys.argv[1:4])
commit, board, symbol, board_id = sys.argv[4:]
limit = 768 * 1024  # Сектора параметров начинаются с 0x080C0000.
if not image.is_file() or not apj.is_file():
    raise SystemExit("Не созданы ожидаемые arducopter.bin и arducopter.apj.")
data = image.read_bytes()
if not data or len(data) > limit:
    raise SystemExit(f"Образ имеет недопустимый размер {len(data)} байт; предел {limit}.")
apj_data = json.loads(apj.read_text(encoding="utf-8"))
apj_image = zlib.decompress(base64.b64decode(apj_data["image"]))
if apj_data.get("board_id") != int(board_id) or apj_data.get("image_size") != len(data):
    raise SystemExit("Board ID или размер APJ не совпадает с целью и raw BIN.")
if apj_image != data:
    raise SystemExit("Распакованный образ APJ не совпадает с arducopter.bin.")
digest = sha256(data).hexdigest()
lines = [
    f"board={board}", f"board_symbol={symbol}", f"board_id={board_id}",
    f"ardupilot_commit={commit}", f"raw_image={image}",
    f"size={len(data)}", f"sha256={digest}",
    "flash_base=0x08000000", f"app_limit={limit}",
    "bootloader=none; update_interface=STM32 ROM DFU",
]
manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
print(f"[Образ] {image}")
print(f"[Размер] {len(data)} / {limit} байт; запас {limit-len(data)} байт")
print(f"[SHA-256] {digest}")
print(f"[APJ] {apj}")
print(f"[Манифест] {manifest}")
PY
