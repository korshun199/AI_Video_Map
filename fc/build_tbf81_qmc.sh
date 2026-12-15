#!/usr/bin/env bash
# Собирает ArduPilot 4.7.1 для TBF81 под установленный загрузчик SpeedyBee.
set -euo pipefail
project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)" # Корень проекта.
source_dir="$project_dir/tmp/ardupilot471-qmc" # Отдельный исходник версии 4.7.1.
board_name="AIVM-TBF81-QMC" # Название экспериментальной цели.
source_commit="dbe792162d06cab66c3475fd5556bf7a120f119e" # Коммит версии Copter 4.7.1.
python_cmd="/home/oleg/venv-ardupilot/bin/python3" # Окружение сборки.
board_dir="$source_dir/libraries/AP_HAL_ChibiOS/hwdef/$board_name" # Каталог цели.
build_dir="$project_dir/tmp/build-tbf81-qmc" # Артефакты и временные файлы.
[[ -x "$python_cmd" ]] || { echo '[ОШИБКА] Не найден Python сборки.' >&2; exit 1; }
[[ "$(git -C "$source_dir" rev-parse HEAD)" == "$source_commit" ]] || { echo '[ОШИБКА] Неверная версия исходников.' >&2; exit 1; }
if [[ "$(git -C "$source_dir" diff --name-only)" != "libraries/GCS_MAVLink/GCS_DeviceOp.cpp" ]]; then
    echo '[ОШИБКА] В исходниках есть неизвестные изменения.' >&2; exit 1
fi
if ! git -C "$source_dir" diff -- libraries/GCS_MAVLink/GCS_DeviceOp.cpp | cmp -s - "$project_dir/fc/tbf81_i2c_diag.patch"; then
    echo '[ОШИБКА] Диагностический патч не совпадает с проверенным.' >&2; exit 1
fi
if git -C "$source_dir" submodule status --recursive | grep -q '^[+-U]'; then
    echo '[ОШИБКА] Подмодули не соответствуют коммиту 4.7.1.' >&2; exit 1
fi
if [[ -e "$board_dir/hwdef.dat" ]] && ! cmp -s "$project_dir/fc/tbf81_qmc.hwdef" "$board_dir/hwdef.dat"; then
    echo '[ОШИБКА] Существующая цель отличается; не перезаписываю.' >&2; exit 1
fi
if [[ -e "$board_dir/defaults.parm" ]] && ! cmp -s "$project_dir/fc/tbf81.defaults.parm" "$board_dir/defaults.parm"; then
    echo '[ОШИБКА] Существующие параметры цели отличаются; не перезаписываю.' >&2; exit 1
fi
mkdir -p "$board_dir" "$build_dir/compile-tmp"
cp "$project_dir/fc/tbf81_qmc.hwdef" "$board_dir/hwdef.dat"
cp "$project_dir/fc/tbf81.defaults.parm" "$board_dir/defaults.parm"
export TMPDIR="$build_dir/compile-tmp" # Компилятор хранит временные файлы в проекте.
export PYTHONDONTWRITEBYTECODE=1
export CCACHE_DISABLE=1
cd "$source_dir"
echo '[Сборка] ArduCopter 4.7.1, профиль TBF81-QMC, загрузчик SpeedyBee.'
"$python_cmd" ./waf configure --board "$board_name" --no-submodule-update --out="$build_dir"
"$python_cmd" ./waf --out="$build_dir" copter -j 4
"$python_cmd" - "$build_dir/$board_name/bin/arducopter.bin" "$build_dir/$board_name/bin/arducopter.apj" "$build_dir/manifest.txt" <<'PY'
import base64, hashlib, json, sys, zlib
from pathlib import Path
binary, apj, manifest = map(Path, sys.argv[1:])
image = binary.read_bytes()  # Образ приложения после загрузчика и области настроек.
package = json.loads(apj.read_text())  # Метаданные упакованной прошивки.
limit = 1024 * 1024 - 48 * 1024  # Область 0x0800C000–0x080FFFFF.
if not image or len(image) > limit:
    raise SystemExit(f'Размер {len(image)} не помещается в {limit} байт.')
if package.get('board_id') != 1082 or package.get('image_size') != len(image):
    raise SystemExit('Board ID или размер APJ не соответствуют загрузчику.')
if zlib.decompress(base64.b64decode(package['image'])) != image:
    raise SystemExit('Данные APJ и BIN не совпадают.')
digest = hashlib.sha256(image).hexdigest()
manifest.write_text(f'version=ArduCopter-4.7.1\ncommit=dbe792162d06cab66c3475fd5556bf7a120f119e\nboard=TBF81-QMC-custom\nbootloader_board_id=1082\napplication_base=0x0800C000\nsize={len(image)}\nsha256={digest}\ninstalled=no\n')
print(f'[ГОТОВО] BIN {len(image)} / {limit} байт; SHA-256 {digest}')
print(f'[ГОТОВО] APJ распакован и совпал с BIN; board ID 1082. Манифест: {manifest}')
print('[ВАЖНО] Образ не записан и не проверен на плате.')
PY
# Сохраняем состав зависимостей и инструментов для повторения этой сборки.
git -C "$source_dir" submodule status --recursive > "$build_dir/submodules.txt"
arm-none-eabi-gcc --version > "$build_dir/toolchain.txt"
sha256sum "$project_dir/fc/tbf81_qmc.hwdef" "$project_dir/fc/tbf81.defaults.parm" > "$build_dir/config-sha256.txt"
