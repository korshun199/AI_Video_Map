# Модуль `remote/` — управление дроном по интернету (`LTE + WireGuard + VPS + ПК`)

Изолированный пакет, не затрагивающий проверенные скрипты Этапа 0 (`onboard/check_uart.py`) и Этапа 1 (`onboard/demo_turn180.py`).

## Состав Шага 1 и Шага 2 (выполнено)
- `protocol.py` — компактный бинарный UDP-протокол v1 (`ControlPacket=27 Б`, `TelemetryPacket=45 Б`, `PingPacket=16 Б`, проверка `CRC32`, валидация диапазонов, `SequenceTracker`).
- `ground_inputs.py` — единый слой ввода (`InputManager` + 3 сменных адаптера):
  - `KeyboardAdapter` — клавиатура с шаговым газом, автовозвратом стиков и двухшаговым `ARM` (`F → G`).
  - `JoystickAdapter` — геймпад/джойстик `HID` (`pygame`) с поддержкой подпружиненного центра газа (`centered_throttle: true`).
  - `RcUsbAdapter` — USB-радиопульт (`EdgeTX`/`OpenTX`/`RadioMaster`/`ELRS`) с раскладкой `AETR`/`TAER` и аппаратными тумблерами.
- `profiles/` — шаблоны JSON-профилей (`default_keyboard.json`, `default_gamepad.json`, `default_rc_usb.json`).
- `ground_app.py` — пульт пилота на ПК с `curses` HUD (связь, `RTT`, потери, возраст телеметрии, `АКБ`, `OPi5`, активный источник).
- `ui_config.py` / `ui_config.json` — единый JSON-конфиг тем, шрифтов, сетки кнопок, HUD, терминала и сети для графического пульта с валидацией.
- `pilot_gui.py` — графический пульт пилота «Маша Т16» на `PySide6` (по умолчанию БЕЗ автоподключения; логотип, кнопка связи, видео с авиационным HUD, настраиваемая панель кнопок, двухшаговый `ARM` `F → G`, `E-STOP`, терминал с фильтром, строка состояния, сохранение скриншотов в `logs/screenshots/`, редактор настроек; единый лаунчер в корне: [`../start_pilot.sh`](../start_pilot.sh)).
- `video_tx.py` / `video_rx.py` — передатчик и приёмник видео `H.264/MPEG-TS` по UDP (`pkt_size=1128` под `MTU=1280` `WireGuard`, профили `ppp` `320×240 @ 8 fps ~55 кбит/с` и `lte` `320×240 @ 15 fps 240 кбит/с`, фоновое декодирование `ffmpeg` в `RGB24` без накопления очереди).
- `test_ui_config.py` / `test_pilot_gui.py` — юнит- и offscreen smoke-тесты конфига, GUI и видео-loopback.
- `drone_agent.py` — бортовой агент (`UDP ↔ MAVLink2`, `source_system=255` под `MAV_GCS_SYSID=255`, watchdog `0.8 с` `release`/`neutral`/`land`, защита `ARM` при газе `> 5%`, `--dry-run`, `--selftest`).
- `test_remote.py` — юнит-тесты и локальный UDP loopback-тест (`14/14 OK`).
- `test_sitl_lte.py` — сквозной прогон в `ArduCopter SITL 4.7.1` (`normal` и `lte` с задержкой `75±20 мс` в сторону и `8%` потерь; `all_passed=True`).

## Проверки и запуск
```bash
./start_pilot.sh --check
./start_pilot.sh --test
./start_pilot.sh
python3 -m remote.video_tx --selftest
python3 -m remote.video_rx --selftest
# На OPi5 для передачи видео с Brio 90 на ПК (через WireGuard):
# python3 -m remote.video_tx --device /dev/video0 --host 10.77.0.3 --port 14610 --profile ppp
python3 -m unittest remote/test_remote.py -v
python3 remote/ground_app.py --selftest
python3 remote/drone_agent.py --selftest
python3 remote/test_sitl_lte.py
```

## Безопасность ввода
- В любой момент активен **ровно один** источник (`keyboard` / `gamepad` / `rc_usb`).
- Переключение источника запрещено в состоянии `ARM` (а при явном разрешении в полёте — требует нейтральных стиков и газа `<= 5%`).
- Запрос `ARM` блокируется, если газ выше `5%`.
- `Пробел` / кнопка `estop` немедленно сбрасывают газ в `0` и шлют `DISARM`.

## Следующие шаги
- **Шаг 2:** `drone_agent.py` (`UDP ↔ MAVLink2`, жёсткий watchdog `0.5–1.0 с`) + прогон в `ArduCopter SITL` с имитацией задержки `150 мс` и потерь `5–10%`.
- **Шаг 3:** шаблоны `WireGuard` (`remote/wg/`, без секретов) + команды с `sudo` через `/home/work/AI_Video_Map1/run`.
- **Шаг 4:** LTE-модем на `OPi5`.
- **Шаг 5:** минимальное видео (`H.264 320×240 / 10–15 fps / 150–300 кбит/с`) отдельным процессом.
- **Шаг 6:** стол **без винтов** → живой подлёт с живым `ELRS`-пультом на перехвате.
