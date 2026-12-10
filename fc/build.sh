#!/usr/bin/env bash
# Собирает экспериментальный ArduCopter с запуском напрямую из Flash.
set -euo pipefail

# Корень проекта и временный каталог исходников.
project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source_dir="$project_dir/tmp/ardupilot"
source_commit='d9c5097c3d8333435712ffed86bca8ce00c4bb46'
board_name='AIVM-HAKRCF405V2-Direct'

# Для Waf нужен Python с empy; на этом ноутбуке он уже установлен в venv.
python_cmd="${ARDUPILOT_PYTHON:-python3}"
if ! "$python_cmd" -c 'import em' >/dev/null 2>&1; then
    if [[ -x /home/oleg/venv-ardupilot/bin/python3 ]]; then
        python_cmd=/home/oleg/venv-ardupilot/bin/python3
    else
        echo 'Нужен Python с empy 3.3.4; укажите ARDUPILOT_PYTHON' >&2
        exit 1
    fi
fi

if [[ ! -d "$source_dir/.git" ]]; then
    git clone --filter=blob:none --single-branch --depth=1 \
        --branch Copter-4.7.3 https://github.com/ArduPilot/ardupilot.git "$source_dir"
fi
if [[ "$(git -C "$source_dir" rev-parse HEAD)" != "$source_commit" ]]; then
    echo 'Неверная версия ArduPilot в tmp/ardupilot' >&2
    exit 1
fi

git -C "$source_dir" submodule update --init --recursive --depth 1
mkdir -p "$source_dir/libraries/AP_HAL_ChibiOS/hwdef/$board_name"
cp "$project_dir/fc/hwdef.dat" "$source_dir/libraries/AP_HAL_ChibiOS/hwdef/$board_name/hwdef.dat"

# Регистрирует идентификатор платы только в локальной копии исходников.
python3 - "$source_dir/Tools/AP_Bootloader/board_types.txt" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
text = path.read_text()
entry = 'AP_HW_AIVM_HAKRCF405V2              4202\n'
marker = 'AP_HW_HAKRC_F405Wing                 4201\n'
if entry not in text:
    if marker not in text:
        raise SystemExit('Не найдена строка HAKRC 4201 в board_types.txt')
    if any(line.split()[-1:] == ['4202'] for line in text.splitlines()):
        raise SystemExit('Идентификатор 4202 уже занят')
    path.write_text(text.replace(marker, marker + entry, 1))
PY

cd "$source_dir"
"$python_cmd" ./waf configure --board "$board_name" --no-submodule-update
"$python_cmd" ./waf copter -j 4

# Сектора 10 и 11 нужны для хранения параметров; приложение должно закончиться раньше.
image_file="$source_dir/build/$board_name/bin/arducopter.bin"
python3 - "$image_file" <<'PY'
from pathlib import Path
import sys

image = Path(sys.argv[1])
limit = 768 * 1024
size = image.stat().st_size
if size > limit:
    raise SystemExit(f'Образ {size} байт превышает доступные {limit} байт')
print(f'Сборка готова: {image} ({size} байт; запас {limit - size} байт)')
PY
