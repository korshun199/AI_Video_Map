# Архитектура и паспорт узлов контура `remote/` (состояние на 2026-12-25)

Документ описывает реальную схему стенда из трёх узлов (**Ноутбук пилота ↔ VPS-роутер WireGuard ↔ Orange Pi 5 + TBF81**), установленные службы, сетевые маршруты и способы воспроизведения/восстановления.
**Секреты, приватные ключи WireGuard и внешний IP/домен VPS в этот документ и Git не включаются** (хранятся только в закрытой архивной копии на ноутбуке).

---

## 1. Схема туннеля и потоков данных

```text
  [Ноутбук пилота]                [VPS (Финляндия)]               [Борт: Orange Pi 5 + TBF81]
  pc_wg0: 10.77.0.3/24   <===>    wg-drone: 10.77.0.1/24  <===>   wg-drone: 10.77.0.2/24
  (wlp0s20f3 / маршруты)          (UDP/51820, ip_forward=1)       (поверх ppp0 ESP32 или LTE)
         |                                                                 |
         |--- UDP/14600: управление 25 Гц + телеметрия 10 Гц + окно ТЕСТ ->| drone_agent.py <-> /dev/ttyS4 @ 57600 (TBF81)
         |<-- UDP/14610: видеопоток H.264/MPEG-TS (pkt_size=1128) ---------| video_tx.py    <-- /dev/video0 (Brio 90)
```

- **Разделение потоков:** управление/телеметрия (`14600/UDP`) и видео (`14610/UDP`) работают отдельными процессами (`video_tx.py` запускается как изолированный дочерний процесс под контролем `drone_agent.py` и автоматически останавливается при выходе); падение видео не влияет на управление.
- **Защита и живучесть канала:** `MTU=1280` на всех интерфейсах WireGuard, `PersistentKeepalive=20` (замечено: `ESP32 ppp0` NAT при тишине >15–20 с закрывает вход со стороны ПК, при активном пульте `25 Гц` окно держится), `AllowedIPs = 10.77.0.0/24` (локальный Wi-Fi SSH `192.168.20.109` и основной интернет не перенаправляются через VPN), горячее переподключение при перезапуске пульта или борта (`SequenceTracker.update_resync()`).

---

## 2. Паспорт узла 1: Ноутбук пилота (`lenovo73`)

- **ОС и ядро:** `Ubuntu 24.04.5 LTS` (`noble`), ядро `7.0.0-43-generic x86_64`.
- **Сеть и маршруты:**
  - Основной Wi-Fi: `wlp0s20f3` (`192.168.20.126/24`).
  - Поверх может быть активен `happ-xray` (`default metric 1`), поэтому для WireGuard добавляется точечный маршрут `<VPS_IP>/32 via 192.168.20.1 dev wlp0s20f3` командой `./run wg-route-vps` (`action_wg_route_vps` в `run` игнорирует маршруты без `via`, такие как `happ-xray` и `pc_wg0`).
  - Туннель: `pc_wg0` (`10.77.0.3/24`, `mtu 1280`), запуск/остановка — `./run wg-up-pc` / `./run wg-down-pc`.
- **ПО и библиотеки:**
  - Python-окружение: `/home/oleg/venv-ardupilot/bin/python3` (`PySide6 6.11.0`, `pygame 2.6.1`, `pymavlink 2.4.49`, `opencv-python 5.0.0.93`, `numpy 2.5.3`, `PyYAML 6.0.3`).
  - Системные пакеты: `wireguard-tools 1.0.20210914-1ubuntu4`, `ffmpeg 7:6.1.1-3ubuntu5`.
- **Точки входа:**
  - `./start_pilot.sh` (`--check`, `--test`, зеркало всех сообщений терминала GUI в `logs/pilot_gui.log`) — графический пульт «Маша Т16 v.1.0» с авиагоризонтом без видео, автозапуском видеопрофиля `auto_start_profile: "ppp"` при подключении, управлением светофором `ESP32` и окном `ТЕСТ`.
  - Конфиги и шаблоны: `remote/ui_config.json`, `remote/profiles/*.json`, шаблоны генератора ключей `remote/wg/*.tpl` и `remote/wg/gen_configs.py`.

---

## 3. Паспорт узла 2: Бортовой компьютер (`orangepi5`)

- **ОС и ядро:** `Orange Pi 1.2.4 Bookworm` (`Debian 12`), ядро `6.1.99-rockchip-rk3588 aarch64`, корневая ФС `15 ГБ` (`8.5 ГБ` свободно).
- **Аппаратные интерфейсы (`/boot/orangepiEnv.txt`):**
  - `fdtfile=rockchip/rk3588s-orangepi-5.dtb`, `overlays=uart0-m2 uart4-m0`:
    - `UART0` (`/dev/ttyS0`) ↔ мост `ESP32` (`pppd call opi-esp32-wifi nodetach`, `ppp0: 192.168.11.2 -> 192.168.11.1`, IP Wi-Fi моста `192.168.20.109`);
    - `UART4` (`/dev/ttyS4 @ 57600`) ↔ полётник `TBF81` (`ArduCopter 4.7.1`, `FRAME_CLASS=1`, `FRAME_TYPE=12 BetaFlightX`, `MOT_PWM_TYPE=5 DShot300`, `SERVO1..4_FUNCTION=33..36`);
    - `/dev/video0` ↔ USB-камера `Logitech Brio 90`.
- **Сеть и автозапуск WireGuard:**
  - Скрипт маршрута PPP: `/etc/ppp/ip-up.d/opi-esp-wifi` (`default dev ppp0 metric 500`).
  - Сервис: `wg-quick@wg-drone.service` (`enabled`, интерфейс `wg-drone 10.77.0.2/24`, `mtu 1280`).
- **Синхронизация часов без батарейки RTC (`chrony 4.3`):**
  - При старте без батарейки RTC `fake-hwclock` откатывал время, и `VPS` отсекал рукопожатия WireGuard по анти-replay метке `TAI64N`.
  - Установлено командой `./run opi-fix-time` (скрипт [wg/fix_opi_time.py](wg/fix_opi_time.py), откат `./run opi-fix-time-rollback`):
    - `/etc/chrony/sources.d/aivm-ip.sources` — прямые IP NTP (`162.159.200.1`, `162.159.200.123`, `216.239.35.0`, работают без DNS);
    - `/etc/chrony/conf.d/aivm-makestep.conf` — `makestep 1 -1`;
    - `/etc/ppp/ip-up.d/aivm-chrony-wg` — синхронизация при поднятии `ppp0`, `fake-hwclock save` и перезапуск `wg-quick@wg-drone`.
- **ПО, службы и рабочие процессы:**
  - Пакеты: `wireguard-tools 1.0.20210914-1+b1`, `chrony 4.3-2+deb12u2`, `ppp 2.4.9-1+1.1+b1`, `ffmpeg 7:5.1.3-4` (`arm64`).
  - Python venv: `/home/work/AI_Video_Map1/tmp/venv` (`pymavlink 2.4.50`, `pyserial 3.5`).
  - Рабочий код и деплой: `/home/work/AI_Video_Map1/remote/` (`protocol.py`, `drone_agent.py`, `video_tx.py`, `wg/fix_opi_time.py`, `wg/install_drone_agent_service.py`), обновляется с ноутбука командой `./run opi-remote-deploy`.
  - Автозапуск бортового агента: `aivm-drone-agent.service` (`enabled`, `active`, `User=orangepi`, `SupplementaryGroups=dialout video`, `KillSignal=SIGINT`, управляется через `./run opi-agent-service [install|status|rollback]`); при старте без `TBF81` не падает и ждёт `/dev/ttyS4`.
  - Живые замеры (`2026-12-24` с `TBF81`, `2026-12-25` без `TBF81` с автозапуском `systemd`): переподключение нового пульта за `0.37 с`, `RTT=122.0 мс`, видео `Brio 90` (`ppp 320×240 @ 5 fps, 32 кбит/с`) автоматически стартует из `./start_pilot.sh` и сохраняется при переподключении, светофор `ESP32` (`192.168.11.1:41414`) подтверждается через БК.

---

## 4. Паспорт узла 3: Промежуточный сервер (`VPS`)

- **ОС и ядро:** `Ubuntu 22.04.5 LTS` (`jammy`), ядро `5.15.0-208-generic x86_64`.
- **Назначение:** чистый маршрутизатор WireGuard с белым IP (`<VPS_IP>`, SSH `<SSH_PORT>`), воспроизводимый шаблон — [wg/vps_wg0.conf.tpl](wg/vps_wg0.conf.tpl).
- **Сетевые параметры (проверено 2026-12-25):**
  - `net.ipv4.ip_forward = 1` (в `proc/sys`; задаётся также в `PostUp` шаблона `vps_wg0.conf.tpl`).
  - Интерфейс `wg-drone`: `10.77.0.1/24`, `ListenPort = 51820/UDP`, `MTU = 1280`, служба `wg-quick@wg-drone.service` (`enabled`, `active`).
  - Пакеты: `wireguard 1.0.20210914-1ubuntu2`, `wireguard-tools 1.0.20210914-1ubuntu2`.

---

## 5. Локальная архивная копия (на ноутбуке, вне Git)

Полная архивная копия всех трёх узлов (с конфигами WireGuard из `tmp/wg_secrets/`, читаемыми системными файлами `OPi5`, снимками окружения ПК/OPi5/VPS, логами и исходниками `remote/`) сохранена локально с правами `0600` (исключена из Git правилом `/tmp/` в `.gitignore`):

- Каталог: `tmp/backups/stand_20261224/`
- Архив: `tmp/backups/ai_video_map_stand_20261224.tar.gz` (`315 КБ`)
- `SHA-256`: `b7bbf3e8a6f5ab0f352263cd16ff685cf9af1bea48e051f1a6a60549f40ccce9`
