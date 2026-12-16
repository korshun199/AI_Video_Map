#!/usr/bin/env bash
# Изолированно собирает экспериментальную OSD-цель для TBF81-QMC.
set -euo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)" # Корень проекта.
base_source="$project_dir/tmp/ardupilot471-qmc" # Проверенная исходная копия.
source_commit='dbe792162d06cab66c3475fd5556bf7a120f119e' # Закреплённый ArduPilot 4.7.1.
profile="$project_dir/fc/tbf81_qmc_osd.hwdef" # Новый отдельный hwdef с MAX7456.
defaults="$project_dir/fc/tbf81.defaults.parm" # Те же параметры рамы и моторов.
board_name='AIVM-TBF81-QMC-OSD' # Новая цель; существующая цель не переиспользуется.
board_id='1082' # Тот же проверенный ID загрузчика.
python_cmd='/home/oleg/venv-ardupilot/bin/python3' # Окружение закреплённой сборки.
build_root="$(mktemp -d "$project_dir/tmp/tbf81-osd.XXXXXXXX")" # Изолированные исходники и результат.
source_dir="$build_root/source" # Независимая копия исходников ArduPilot.
board_dir="$source_dir/libraries/AP_HAL_ChibiOS/hwdef/$board_name" # Новый каталог платы.
build_dir="$build_root/build" # Отдельный каталог Waf.
manifest="$build_root/manifest.txt" # Манифест только локальной экспериментальной сборки.

[[ -x "$python_cmd" ]] || { echo '[ОШИБКА] Не найден Python сборки.' >&2; exit 1; }
[[ -d "$base_source/.git" ]] || { echo '[ОШИБКА] Не найдена сохранённая копия исходников.' >&2; exit 1; }
[[ -f "$profile" && -f "$defaults" ]] || { echo '[ОШИБКА] Не найден отдельный профиль или defaults.' >&2; exit 1; }
[[ "$(git -C "$base_source" rev-parse HEAD)" == "$source_commit" ]] || { echo '[ОШИБКА] Исходник не совпадает с ArduPilot 4.7.1.' >&2; exit 1; }

# Разрешаем только известный диагностический патч в исходной копии.
if [[ "$(git -C "$base_source" diff --name-only)" != 'libraries/GCS_MAVLink/GCS_DeviceOp.cpp' ]]; then
    echo '[ОШИБКА] В исходной копии есть неизвестные изменения; её не копирую.' >&2
    exit 1
fi
if ! git -C "$base_source" diff -- libraries/GCS_MAVLink/GCS_DeviceOp.cpp | cmp -s - "$project_dir/fc/tbf81_i2c_diag.patch"; then
    echo '[ОШИБКА] Проверенный диагностический патч отличается.' >&2
    exit 1
fi
if git -C "$base_source" submodule status --recursive | grep -q '^[+-U]'; then
    echo '[ОШИБКА] Подмодули не соответствуют закреплённому коммиту.' >&2
    exit 1
fi

# Копируем исходник отдельно, чтобы сборка не меняла проверенную базу.
echo "[Изоляция] Каталог результата: $build_root"
cp -a --reflink=auto "$base_source" "$source_dir"
[[ ! -e "$board_dir" ]] || { echo '[ОШИБКА] Новая цель уже существует в изолированной копии.' >&2; exit 1; }
mkdir -p "$board_dir"
cp "$profile" "$board_dir/hwdef.dat"
cp "$defaults" "$board_dir/defaults.parm"

# Компилятор хранит временные файлы рядом с изолированной сборкой.
mkdir -p "$build_root/compile-tmp"
export TMPDIR="$build_root/compile-tmp"
export PYTHONDONTWRITEBYTECODE=1
export CCACHE_DISABLE=1
cd "$source_dir"

echo '[Сборка] Отдельная цель TBF81-QMC с аналоговым OSD MAX7456.'
echo '[Сборка] Исходная цель AIVM-TBF81-QMC и установленный образ не изменяются.'
"$python_cmd" ./waf configure --board "$board_name" --no-submodule-update --out="$build_dir"
"$python_cmd" ./waf --out="$build_dir" copter -j 4

# Проверяем размер, board ID, наличие OSD-конфигурации и точность APJ.
"$python_cmd" - "$build_dir/$board_name/bin/arducopter.bin" "$build_dir/$board_name/bin/arducopter.apj" "$build_dir/$board_name/hwdef.h" "$manifest" "$board_id" "$source_commit" "$board_name" <<'PY'
import base64, hashlib, json, sys, zlib
from pathlib import Path

image_path, apj_path, hwdef_path, manifest_path = map(Path, sys.argv[1:5])
board_id, commit, board_name = sys.argv[5:8]
image = image_path.read_bytes()
package = json.loads(apj_path.read_text(encoding='utf-8'))
hwdef = hwdef_path.read_text(encoding='utf-8')
limit = 1024 * 1024 - 48 * 1024
if not image or len(image) > limit:
    raise SystemExit(f'Размер {len(image)} не помещается в {limit} байт приложения.')
if package.get('board_id') != int(board_id) or package.get('image_size') != len(image):
    raise SystemExit('Board ID или размер APJ не соответствуют собранной цели.')
if zlib.decompress(base64.b64decode(package['image'])) != image:
    raise SystemExit('Распакованный APJ не совпадает с BIN.')
for setting in ('#define OSD_ENABLED 1', '#define HAL_OSD_TYPE_DEFAULT 1'):
    if setting not in hwdef:
        raise SystemExit(f'В собранном hwdef отсутствует {setting}.')
digest = hashlib.sha256(image).hexdigest()
manifest_path.write_text('\n'.join([
    'version=ArduCopter-4.7.1', f'commit={commit}', f'board={board_name}',
    f'bootloader_board_id={board_id}', 'application_base=0x0800C000',
    f'app_limit={limit}', f'size={len(image)}', f'sha256={digest}',
    'osd=MAX7456 on SPI2', 'osd_enabled=1', 'font=font0.bin',
    'source_copied_to=separate_tmp_directory', 'installed=no', 'flashed=no',
]) + '\n', encoding='utf-8')
print(f'[ГОТОВО] BIN {len(image)} / {limit} байт; запас {limit-len(image)} байт.')
print(f'[ГОТОВО] APJ совпадает с BIN; board ID {board_id}; OSD MAX7456 включён.')
print(f'[SHA-256] {digest}')
print(f'[Манифест] {manifest_path}')
print('[ВАЖНО] Образ собран только локально; на полётник он не записан.')
PY

# Сохраняем состав зависимостей и сведения о компиляторе рядом с образом.
git -C "$source_dir" submodule status --recursive > "$build_root/submodules.txt"
arm-none-eabi-gcc --version > "$build_root/toolchain.txt"
sha256sum "$profile" "$defaults" > "$build_root/config-sha256.txt"
