# AI_Video_Map — Текущий проект

> **Архив:** прежняя трёхкамерная схема (`2× IMX500` + камера карты) и визуальная навигация по карте (`SuperPoint` + `LightGlue`) бережно сохранены в [PROJECT_old.md](PROJECT_old.md) — мы к ней обязательно вернёмся!
> **Подробная хроника и замеры:** [chat_history.md](chat_history.md).
> **Правила и команда:** [GEMINI.md](GEMINI.md) (прежняя копия — [GEMINI_old.md](GEMINI_old.md)).

## Текущая точка (2026-12-25)

**Главная задача сейчас:** довести до ума **удалённое управление и веб-пульт на VPS** (`vd/` + `remote/`), проверить связку `OPi5 ↔ TBF81` на столе без винтов и перейти к USB LTE и тестам Этапа 1.

- **Веб-пульт на VPS (`vd/`):**
  - **В БОЮ (25.12.2026):** **`https://systemio.ru/vd/`** (`HTTP 200`, на VPS сейчас `style.css?v=4`, локально готово **`?v=5`** с единым движком настроек), служба `aivm-vd.service` (`enabled`, `active`, `127.0.0.1:8092`), `ffmpeg` (`/usr/bin/ffmpeg`) установлен, `nginx` проксирует `/vd/`, `/vd/ws`, `/vd/video.mjpg` (бэкап в `/home/work/backups/`). Деплой: `./run vd-deploy`, управление на VPS: `/home/work/run` (копия в [vd/deploy/vps_run](vd/deploy/vps_run)).
  - **Единый реестр настроек (`?v=5`, локально проверено, ждёт выкатки на VPS):** [remote/settings_schema.json](remote/settings_schema.json) (`65` параметров, `7` вкладок + `Пароль / JSON`, `3` пресета тем: `dark_aviation`, `light_field`, `sun_contrast`), разделение `server` (SQLite) и `device` (`localStorage`), валидация по схеме в [vd/db.py](vd/db.py) (починен баг `light` → `light_field`, проверка `batt_danger_v < batt_warn_v`), `GET /api/settings/schema` + `POST /api/settings/reset` + авторестарт `ffmpeg` при смене `video_quality`/`video_fifo_size`/`video_probesize` в [vd/server.py](vd/server.py)/[vd/video_bridge.py](vd/video_bridge.py), живой CSS-движок [vd/static/settings_ui.js](vd/static/settings_ui.js) (цвета, шрифты, раскладка, положение видео, размеры горизонта/стиков/журнала, видимость блоков, live-preview, экспорт/импорт JSON), настройка мёртвой зоны/экспоненты/чувствительности/пружинного возврата/смены сторон в [vd/static/controls.js](vd/static/controls.js). Проверки: `11/11` `OK`, HTTP smoke `OK`, `node --check` `OK`, DOM-аудит `98/82/0`.
  - **Качество, мобильный и стендовый интерфейс (`?v=4`):** компактное окно видео (`4:3`, до `440×300 px`, `Крупно/Компактно`), профиль `hd` вместо `wifi`, `quality=3` и `fifo_size=262144` в [vd/video_bridge.py](vd/video_bridge.py), HiDPI авиагоризонт `190×190`, мини-лента скриншотов, мобильная адаптация + мультитач-стики (`pointerId`), живые полосы `CH1..CH4` (`1000..2000 мкс`), умная блокировка `ARM`/`DISARM`/`Крутить`, клавиша `G` и наглядная табличка `DIAG_SENSORS` с автоопросом при открытии `ТЕСТ`.
  - **Живой read-only тест `VPS ↔ OPi5 ↔ TBF81` (25.12.2026, без ARM/моторов):** `fc_ok=True`, `RTT=150 мс`, `STABILIZE`, `DISARM`, **`23.82 В` (`6S LiPo`), `0.06 А`**, `temp OPi=33.3 °C`, `cam=True`, `gyro/acc/mag/baro/ahrs=ok` (`991.6 гПа`), `roll=-1.6°`, `pitch=-2.0°`, `yaw=127.7°`, `cls=1`, `type=12`, `srv=[33, 34, 35, 36]`, `srv_raw=[1000,1000,1000,1000]`. Единственная блокировка `ARM` без `ELRS`: `PreArm: RC not found` (`rc: n=0`).
  - **Синхронизация 3 узлов (25.12.2026, SHA-256):** Ноут ↔ VPS (`17/17` файлов `vd/`, `diffs=0`), Ноут ↔ БК `OPi5` (`remote/__init__.py`, `drone_agent.py`, `protocol.py`, `video_tx.py` — `MATCH`; копия юнита в [remote/aivm-drone-agent.service](remote/aivm-drone-agent.service)).
  - **Проверки:** `11/11` локально, `9/9` на VPS `OK`, DOM-аудит `94/84/0`, `node --check` `OK`.
  - **Среда ПК:** `inotify` поднят до `524288` / `1024` (`./run fix-inotify`, `/etc/sysctl.d/99-inotify.conf`).
  - **Следующий шаг:** сменить тестовый пароль `1111` в Настройках, пройти тест `ELRS` + `ARM`/`DISARM`/стиков/`M1..M4` на столе строго без винтов и перейти к USB LTE (Шаг 4).
- **Удалённое управление (`remote/`):** работает и проверено вживую по Wi-Fi/`ppp0` без `TBF81` (подробности ниже).
- **Стенд `OPi5 ↔ TBF81`:** Этап 0 и сухой стенд Этапа 1 готовы; ждём подключения `TBF81` без винтов для сквозного теста через пульт/VPS.

---

## Что уже сделано и проверено

### 1. Железо, стенд `OPi5` и полётник `TBF81`
- **Этап 0 (`./run check-uart`):** проверен на столе без винтов ([onboard/check_uart.py](onboard/check_uart.py)); двусторонний обмен `OPi5 UART4 ↔ TBF81 UART1` (`MAVLink2`, `57600` бод).
- **Этап 1 (`demo_turn180.py`):** пройден в `SITL` (`passed=true`) и на сухом стенде `TBF81`.
- **Ключевые проверенные параметры `TBF81`:**
  - `RC6 → GUIDED_NOGPS`, `FLTMODE_CH=6`, `ARMING_RUDDER=0`;
  - `BATT_VOLT_MULT=11.0168`, `FRAME_TYPE=12.0` (`BetaFlightX`), `RC2_REVERSED=1.0`, `SERVO1..4_FUNCTION=33..36`;
  - Осталось подтвердить: `6S LiPo` / `BATT_FS_*`, `COMPASS_ORIENT=6`, `AHRS_TRIM_Y≈3.4°`.
- **Встроенный `ESP32-C3` (`TBF81`):** `gpio_tx=3 / gpio_rx=2 ↔ TBF81 SERIAL3` (`2/57`). Образ `DroneBridge v2.4.1` скачан в `tmp/dronebridge_c3/` (ждёт возврата дрона, бэкапа и прошивки).
- **Камера `Logitech Brio 90`:** работает на `OPi5` (`640×480 @ ~30 fps` и профиль `ppp 320×240`).
- **Светофор `ESP32`:** откликается по `192.168.11.1:41414` (включая удалённое управление через пульт).

### 2. Удалённое управление (`remote/`)
- **Сеть:** `WireGuard` (`VPS 10.77.0.1` ↔ `ПК 10.77.0.2` ↔ `OPi5 10.77.0.3`), `chrony` для синхронизации `UTC` на `OPi5`.
- **Бортовой агент:** `aivm-drone-agent.service` (`enabled`, `active`, `/dev/ttyS4`, `0.0.0.0:14600`, автодеплой `./run opi-remote-deploy`, служба `./run opi-agent-service`).
- **Наземный пульт:** «Маша Т16 v.1.0» на `PySide6` ([remote/pilot_gui.py](remote/pilot_gui.py), `./start_pilot.sh`, конфиг [remote/ui_config.json](remote/ui_config.json)): двухшаговый `ARM`, `E-STOP`, авиагоризонт, видео `Brio 90`, `Светофор ESP`, окно `ТЕСТ`, зеркало вывода в `logs/pilot_gui.log`.
- **Проверки:** `36/36` тестов `OK`, `SITL ArduCopter 4.7.1` (`all_passed=True`), **живой E2E через VPS без `TBF81`** (телеметрия, `DIAG_SENSORS`, светофор `ESP32`, горячее переподключение за `0.37 с`, живое видео `ppp` с автозапуском).
- **Наблюдение по `ppp0` NAT:** при тишине >15–20 с вход со стороны ПК закрывается — для мгновенного старта стоит снизить `PersistentKeepalive` с `20` до `10` с (скрипт [remote/wg/set_wg_keepalive.py](remote/wg/set_wg_keepalive.py)).

### 3. Веб-пульт на VPS (`vd/`)
- **Задача 1 — SQLite ([vd/db.py](vd/db.py)):** пользователи (`PBKDF2`, тестовый `pilot`/`1111`), сессии, настройки (из `remote/ui_config.json`), события, скриншоты (`0700`/`0600`). Тесты `test_db.py` `OK`.
- **Задача 2 — UDP-мост ([vd/drone_bridge.py](vd/drone_bridge.py)):** `14600/UDP`, `25 Гц`, ресинк `SequenceTracker.update_resync()`, двухшаговый `ARM` при газе `≤5%`, `E-STOP`, автосброс стиков, окно `ТЕСТ` (`props_removed` + `DISARM`), `ESP32`. Тесты `test_bridge.py` `OK`.
- **Задача 3 — видео-мост ([vd/video_bridge.py](vd/video_bridge.py)):** `14610/UDP`, `ffmpeg` → потоковый JPEG-парсер, скриншоты в `shots_dir` + SQLite. Тесты `test_video.py` `OK`.
- **Задача 4 — сервер ([vd/server.py](vd/server.py)):** `asyncio` HTTP + WebSocket + MJPEG (`127.0.0.1:8092`), cookie-сессии и rate-limit. Тесты `test_server.py` `OK` (`11/11` общих тестов `vd/`).

---

## План (ближайшие шаги)

1. **Веб-пульт `vd/` — Задачи 5–8:**
   - Задача 5 (`5а`/`5б`/`5в`): фронтенд в `vd/static/`.
   - Задачи 6–8: интеграционный прогон, деплой/прокси на VPS и безопасный сквозной тест.
2. **Стенд с `TBF81` (строго без винтов):**
   - Проверить окно `./start_pilot.sh` (переподключение, видео, `ESP32`, `ТЕСТ`, статус `FC`);
   - Снизить `PersistentKeepalive` до `10` с на `OPi5`;
   - Подключить `TBF81` и пройти сквозной тест через `OPi5`/`VPS`.
3. **USB LTE (Шаг 4) и стенд Шаг 6:**
   - Маршрут LTE без поломки Wi-Fi SSH, видео `lte` (`240 кбит/с @ 15 fps`);
   - Проверка `PreArm`, `ARM`/стики/`DISARM`/watchdog (`release` под перехват `ELRS`) **строго без винтов**.
4. **Этап 1 и `ESP32-C3`:**
   - Подтвердить `6S LiPo`/`BATT_FS_*`, живой подлёт в штиль (`demo_turn180.py --rc6-min 1800 --rc6-max 2200`), калибровка `BATT_AMP_PERVLT`;
   - Бэкап и прошивка `DroneBridge v2.4.1` на `ESP32-C3`.
5. **Уборка хвостов:** почистить старые временные копии `wg-drone.conf` / `wireguard-tools_arm64.deb` на VPS и `OPi5`, при желании разобрать `tmp/` (сейчас ~`21 ГБ`).

## Архив (отложено, вернёмся позже)
- Трёхкамерная схема (`2× IMX500` + камера карты), переходные платы `rev B/C`, «Картограф» (`build_map.py`), «Пилот» (`navigate.py`), планировщик (`planner.py`), стенд Gazebo (`rooms.py`) — всё сохранено в [PROJECT_old.md](PROJECT_old.md) и исходниках в корне / `onboard/` / `maps/`.

## Структура актуальных каталогов
- `vd/` — веб-пульт на VPS (`db.py`, `drone_bridge.py`, `video_bridge.py`, `server.py`, тесты; скоро `static/`).
- `remote/` — протокол, бортовой агент `OPi5`, наземный `PySide6`-пульт, видео, `wg/`.
- `onboard/` — скрипты и тесты стенда `OPi5 ↔ TBF81`, `UART`, `ESP32`.
- `fc/` — заметки и скрипты прошивки `TBF81`.
- `run` — единый скрипт с цветным выводом и логированием в `logs/latest.log`.
- `start_pilot.sh` — запуск наземного пульта пилота.
- `logs/`, `tmp/` — логи и временные файлы (в `tmp/` ничего не хранить навечно).
