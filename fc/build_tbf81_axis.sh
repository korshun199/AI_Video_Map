#!/usr/bin/env bash
# Изолированно собирает проверочный образ TBF81 с кандидатом ориентации BMI270.
set -euo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)" # Проект.
original="$project_dir/tmp/ardupilot" # Существующая копия исходника.
python_cmd="/home/oleg/venv-ardupilot/bin/python3" # Проверенное окружение ArduPilot.
board="AIVM-TBF81-F405-Direct" # Фактическая экспериментальная плата.
commit="d9c5097c3d8333435712ffed86bca8ce00c4bb46" # Основа установленной прошивки.
old_sha="9ac46df8dd6d06b128cfdb1b566a3fc6560ef72b7d8cd9e82ff38929f677cc91" # Сборка, записанная ранее.

# Отказываемся собирать из другого исходника или при изменении исходного профиля.
[[ -x "$python_cmd" ]] || { echo '[ОШИБКА] Не найден Python ArduPilot.' >&2; exit 1; }
[[ "$(git -C "$original" rev-parse HEAD)" == "$commit" ]] || { echo '[ОШИБКА] Неверный коммит ArduPilot.' >&2; exit 1; }
git -C "$original" diff --quiet HEAD -- libraries/AP_RCProtocol/AP_RCProtocol.cpp || { echo '[ОШИБКА] Драйвер RC уже изменён.' >&2; exit 1; }
cmp -s "$project_dir/fc/tbf81.hwdef" "$original/libraries/AP_HAL_ChibiOS/hwdef/$board/hwdef.dat" || { echo '[ОШИБКА] hwdef отличается от исходного профиля.' >&2; exit 1; }
cmp -s "$project_dir/fc/tbf81.defaults.parm" "$original/libraries/AP_HAL_ChibiOS/hwdef/$board/defaults.parm" || { echo '[ОШИБКА] defaults.parm отличается от исходного профиля.' >&2; exit 1; }
if git -C "$original" submodule status --recursive | grep -q '^[+-U]'; then
    echo '[ОШИБКА] Версии подмодулей не соответствуют коммиту.' >&2
    exit 1
fi

# Изолированная копия не меняет имеющийся исходник и предыдущие образы.
if [[ "${1:-}" == "--resume" && $# -eq 2 ]]; then
    build_root="$(realpath -e "$2")" # Незавершённая сборка внутри проекта.
    [[ "$build_root" == "$project_dir"/tmp/tbf81-axis.* ]] || { echo '[ОШИБКА] Неверный каталог сборки.' >&2; exit 1; }
    source_dir="$build_root/source"
    [[ "$(git -C "$source_dir" rev-parse HEAD)" == "$commit" ]] || { echo '[ОШИБКА] Неверный исходник прерванной сборки.' >&2; exit 1; }
    cmp -s "$project_dir/fc/tbf81.hwdef" "$source_dir/libraries/AP_HAL_ChibiOS/hwdef/$board/hwdef.dat" || { echo '[ОШИБКА] Неверная исходная ориентация в сборке.' >&2; exit 1; }
    grep -q 'RX2:%luB/s CRSF:%lu/s B:%lu baud:%lu' "$source_dir/libraries/AP_RCProtocol/AP_RCProtocol.cpp" || { echo '[ОШИБКА] Не найден ожидаемый RC-патч.' >&2; exit 1; }
    if grep -q '"CRAW:\|"RCIN:' "$source_dir/libraries/AP_RCProtocol/AP_RCProtocol.cpp"; then
        echo '[ОШИБКА] RC-патч не соответствует контрольной сборке.' >&2; exit 1
    fi
    echo "[Продолжение] $build_root"
elif [[ $# -eq 0 ]]; then
    build_root="$(mktemp -d "$project_dir/tmp/tbf81-axis.XXXXXXXX")" # Каталог новой сборки.
    source_dir="$build_root/source"
    echo "[Каталог] $build_root"
    echo '[Исходник] Создаю независимую копию внутри проекта.'
    cp -a --reflink=auto "$original" "$source_dir"
    git -C "$source_dir" apply --check "$project_dir/fc/tbf81_uart_diag.patch"
    git -C "$source_dir" apply "$project_dir/fc/tbf81_uart_diag.patch"

# В текущем патче дополнительно есть CRAW/RCIN; установленный образ их не содержит.
# Убираем только эти дополнительные сообщения, сохраняя известный RX2-счётчик.
"$python_cmd" - "$source_dir/libraries/AP_RCProtocol/AP_RCProtocol.cpp" <<'PY'
from pathlib import Path
import sys
path = Path(sys.argv[1])
data = path.read_text(encoding='utf-8')
start = '        AP_RCProtocol_Backend *crsf_backend = backend[AP_RCProtocol::CRSF];\n        if (crsf_backend) {\n'
end = '#endif\n#else\n        gcs().send_text(MAV_SEVERITY_INFO,\n                        "RX2:%luB/s B:%lu baud:%lu",'
if data.count(start) != 1 or data.count(end) != 1:
    raise SystemExit('Не удалось однозначно отделить дополнительные сообщения CRAW/RCIN')
left = data.index(start)
right = data.index(end, left)
data = data[:left] + data[right + len('#endif\n'):]
if '"CRAW:' in data or '"RCIN:' in data or '"RX2:%luB/s CRSF:%lu/s B:%lu baud:%lu"' not in data:
    raise SystemExit('Состав диагностических сообщений неожиданен')
path.write_text(data, encoding='utf-8')
PY
else
    echo 'Использование: bash fc/build_tbf81_axis.sh [--resume КАТАЛОГ]' >&2
    exit 2
fi
build_dir="$build_root/build" # Каталог Waf.
mkdir -p "$build_root/compile-tmp"
export TMPDIR="$build_root/compile-tmp" # Временные файлы компилятора внутри проекта.

# Сначала собираем контрольный вариант с прежней ориентацией IMU.
cd "$source_dir"
export CCACHE_DISABLE=1
export PYTHONDONTWRITEBYTECODE=1
echo '[Сборка] Контрольный образ с прежней ориентацией.'
"$python_cmd" ./waf configure --board "$board" --no-submodule-update --out="$build_dir" --define=AP_RC_PROTOCOL_UART_DIAG=1
"$python_cmd" ./waf --out="$build_dir" copter -j 4
mkdir "$build_root/baseline"
cp -a "$build_dir/$board/bin/arducopter" "$build_dir/$board/bin/arducopter.bin" "$build_dir/$board/bin/arducopter.apj" "$build_root/baseline/"
baseline_sha="$(sha256sum "$build_root/baseline/arducopter.bin" | cut -d' ' -f1)" # Хеш контрольного BIN.
echo "[Контроль] BIN SHA-256: $baseline_sha; ранее записанный: $old_sha"

# Меняется единственная строка ориентации BMI270 в изолированной копии.
"$python_cmd" - "$source_dir/libraries/AP_HAL_ChibiOS/hwdef/$board/hwdef.dat" <<'PY'
from pathlib import Path
import sys
path = Path(sys.argv[1])
data = path.read_text(encoding='utf-8')
before = 'IMU BMI270 SPI:bmi270 ROTATION_YAW_90'
after = 'IMU BMI270 SPI:bmi270 ROTATION_PITCH_180'
if data.count(before) != 1 or after in data:
    raise SystemExit('Не найдена единственная ожидаемая строка ориентации')
path.write_text(data.replace(before, after, 1), encoding='utf-8')
PY
echo '[Сборка] Кандидат: только BMI270 ROTATION_PITCH_180.'
"$python_cmd" ./waf configure --board "$board" --no-submodule-update --out="$build_dir" --define=AP_RC_PROTOCOL_UART_DIAG=1
"$python_cmd" ./waf --out="$build_dir" copter -j 4

# Проверяем упаковку, размер, ID и различие исключительно одной строки hwdef.
"$python_cmd" - "$project_dir/fc/tbf81.hwdef" "$source_dir/libraries/AP_HAL_ChibiOS/hwdef/$board/hwdef.dat" "$build_dir/$board/bin/arducopter.bin" "$build_dir/$board/bin/arducopter.apj" "$build_root/manifest.txt" "$old_sha" "$baseline_sha" <<'PY'
import base64, hashlib, json, sys, zlib
from pathlib import Path
original, candidate, binary, apj, manifest = map(Path, sys.argv[1:6])
old_sha, baseline_sha = sys.argv[6:8]
before = original.read_text(encoding='utf-8')
after = candidate.read_text(encoding='utf-8')
if before.replace('IMU BMI270 SPI:bmi270 ROTATION_YAW_90', 'IMU BMI270 SPI:bmi270 ROTATION_PITCH_180', 1) != after:
    raise SystemExit('hwdef изменился не только в одной строке IMU')
image = binary.read_bytes()
package = json.loads(apj.read_text(encoding='utf-8'))
if not image or len(image) > 768 * 1024:
    raise SystemExit(f'Размер {len(image)} выходит за границу области приложения')
if package.get('board_id') != 7150 or package.get('image_size') != len(image):
    raise SystemExit('Board ID или размер APJ не совпадают')
if zlib.decompress(base64.b64decode(package['image'])) != image:
    raise SystemExit('Содержимое APJ не соответствует BIN')
digest = hashlib.sha256(image).hexdigest()
manifest.write_text('\n'.join([
    'board=AIVM-TBF81-F405-Direct', 'board_id=7150',
    'source_commit=d9c5097c3d8333435712ffed86bca8ce00c4bb46',
    'imu_candidate=ROTATION_PITCH_180', f'size={len(image)}',
    f'candidate_sha256={digest}', f'baseline_sha256={baseline_sha}',
    f'installed_build_sha256={old_sha}',
    f'baseline_matches_installed={str(baseline_sha == old_sha).lower()}',
    f'bin={binary}', f'apj={apj}', 'flashed=no',
]) + '\n', encoding='utf-8')
print(f'[Проверено] Board ID 7150, размер {len(image)}, APJ содержит тот же BIN.')
print(f'[SHA-256] {digest}')
print(f'[Манифест] {manifest}')
print('[Важно] Образ не записан на полётник; ориентация требует проверки на стенде.')
PY
