#!/usr/bin/env python3
"""Сквозной тест remote/ (Шаг 2): GroundSession ↔ LTE-прокси ↔ drone_agent ↔ ArduCopter SITL.

Проверяет два сценария без sudo и без реального железа:
1) `normal`: локальный UDP без искусственных задержек и потерь;
2) `lte`: задержка 75 мс в каждую сторону (~150 мс RTT) ± 20 мс джиттер и 8% потерь.

В обоих сценариях проверяются: телеметрия и RTT, ARM, смена режима STABILIZE -> ALT_HOLD,
отклик RC override на стик газа/крена, срабатывание watchdog при «обрыве» сети и DISARM.
"""

from __future__ import annotations

import heapq
import json
from pathlib import Path
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time

# Добавляем корень проекта и onboard/ для переиспользования штатного запуска SITL.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "onboard"))

from pymavlink import mavutil
from remote.ground_app import GroundSession
from remote.ground_inputs import InputManager, KeyboardAdapter, load_default_profile
from remote.protocol import MODE_ALT_HOLD, MODE_STABILIZE, TLM_FLAG_ARMED, TLM_FLAG_FC_OK, TLM_FLAG_WATCHDOG
from yaw_sim import BINARIES, DEFAULTS, available_instance, owned_listener

RESULTS = ROOT / "tmp" / "remote-sitl-lte"

# Параметры SITL: без GPS, быстрая готовность на столе.
SITL_PARAMS = {
    "FRAME_CLASS": "1",
    "FRAME_TYPE": "1",
    "GPS1_TYPE": "0",
    "SIM_GPS1_ENABLE": "0",
    "EK3_SRC1_POSXY": "0",
    "EK3_SRC1_VELXY": "0",
    "EK3_SRC1_VELZ": "0",
    "RC_OPTIONS": "32",
    "RC_OVERRIDE_TIME": "2",
    "FS_THR_ENABLE": "0",
    "FS_GCS_ENABLE": "0",
    "ARMING_SKIPCHK": "0",
    "BRD_SAFETY_DEFLT": "0",
    "SERIAL1_PROTOCOL": "2",
}


class LteUdpRelay:
    """Пользовательский UDP-релей с имитацией задержки, джиттера и потерь LTE."""

    def __init__(
        self,
        target_port: int,
        one_way_ms: float = 0.0,
        jitter_ms: float = 0.0,
        loss_prob: float = 0.0,
        seed: int = 42,
    ) -> None:
        self.target = ("127.0.0.1", int(target_port))
        self.one_way_ms = float(one_way_ms)
        self.jitter_ms = float(jitter_ms)
        self.loss_prob = float(loss_prob)
        self.cut = False
        self._rng = random.Random(seed)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._queue: list[tuple[float, int, bytes, tuple[str, int], socket.socket]] = []
        self._seq = 0
        self._pilot_addr: tuple[str, int] | None = None

        self.in_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.in_sock.bind(("127.0.0.1", 0))
        self.in_sock.setblocking(False)
        self.up_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.up_sock.bind(("127.0.0.1", 0))
        self.up_sock.setblocking(False)
        self.port = int(self.in_sock.getsockname()[1])
        self.dropped = 0
        self.forwarded = 0
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        """Запускает фоновый поток доставки с задержками."""
        self._thread.start()

    def stop(self) -> None:
        """Останавливает релей и закрывает сокеты."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self.in_sock.close()
        self.up_sock.close()

    def _enqueue(self, data: bytes, dst: tuple[str, int], sock: socket.socket) -> None:
        """Ставит пакет в очередь с имитацией задержки/потерь."""
        if self.cut:
            self.dropped += 1
            return
        if self.loss_prob > 0.0 and self._rng.random() < self.loss_prob:
            self.dropped += 1
            return
        delay_ms = self.one_way_ms
        if self.jitter_ms > 0.0:
            delay_ms += self._rng.uniform(-self.jitter_ms, self.jitter_ms)
        due = time.monotonic() + max(0.0, delay_ms) / 1000.0
        with self._lock:
            self._seq += 1
            heapq.heappush(self._queue, (due, self._seq, data, dst, sock))

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.in_sock.recvfrom(2048)
                self._pilot_addr = addr
                self._enqueue(data, self.target, self.up_sock)
            except BlockingIOError:
                pass
            try:
                data, _addr = self.up_sock.recvfrom(2048)
                if self._pilot_addr is not None:
                    self._enqueue(data, self._pilot_addr, self.in_sock)
            except BlockingIOError:
                pass

            now = time.monotonic()
            while True:
                with self._lock:
                    if not self._queue or self._queue[0][0] > now:
                        break
                    _due, _seq, payload, dst, sock = heapq.heappop(self._queue)
                try:
                    sock.sendto(payload, dst)
                    self.forwarded += 1
                except OSError:
                    pass
            time.sleep(0.002)


def _prepare_defaults(folder: Path) -> Path:
    """Создаёт файл параметров SITL без GPS."""
    defaults = folder / "defaults-remote.parm"
    lines = DEFAULTS.read_text(encoding="utf-8").splitlines()
    kept = [line for line in lines if line.split() and line.split()[0].rstrip(",") not in SITL_PARAMS]
    extra = [f"{k} {v}" for k, v in SITL_PARAMS.items()]
    defaults.write_text("\n".join(kept + extra) + "\n", encoding="utf-8")
    return defaults


def _wait_tcp(pid: int, port: int, timeout_s: float = 20.0) -> bool:
    """Ожидает открытия локального TCP-порта конкретного процесса SITL."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if owned_listener(pid, port):
            return True
        time.sleep(0.1)
    return False


def _pick_free_udp_port() -> int:
    """Подбирает свободный локальный UDP-порт."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = int(s.getsockname()[1])
    s.close()
    return port


def run_scenario(name: str, one_way_ms: float, jitter_ms: float, loss_prob: float) -> dict:
    """Запускает полный сценарий проверки против ArduCopter SITL."""
    binary = BINARIES["471"]
    if not binary.is_file():
        raise RuntimeError(f"Не найден бинарник SITL: {binary}")

    RESULTS.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=RESULTS))
    defaults = _prepare_defaults(run_dir)
    instance, tcp0 = available_instance()
    tcp1 = tcp0 + 2
    agent_port = _pick_free_udp_port()
    sitl_log = run_dir / "sitl.log"
    agent_log = run_dir / "agent.log"

    sim = None
    agent = None
    relay = LteUdpRelay(agent_port, one_way_ms=one_way_ms, jitter_ms=jitter_ms, loss_prob=loss_prob)
    kb = KeyboardAdapter(load_default_profile("keyboard"))
    mgr = InputManager({"keyboard": kb}, initial_source="keyboard")
    session = None
    rc_seen: dict[str, int] = {"ch1": 0, "ch3": 0}
    mon = None

    try:
        with sitl_log.open("w", encoding="utf-8") as slog, agent_log.open("w", encoding="utf-8") as alog:
            sim = subprocess.Popen(
                [str(binary), "--model", "quad", "--home=-35.363261,149.165230,584,0",
                 "--instance", str(instance), "--defaults=" + str(defaults)],
                cwd=run_dir, stdout=slog, stderr=subprocess.STDOUT, start_new_session=True,
            )
            if not _wait_tcp(sim.pid, tcp0, 25.0):
                raise RuntimeError(f"SITL не открыл основной TCP порт {tcp0}")

            mon = mavutil.mavlink_connection(f"tcp:127.0.0.1:{tcp0}", source_system=252)
            assert mon.wait_heartbeat(timeout=15) is not None, "нет heartbeat от SITL"
            if not _wait_tcp(sim.pid, tcp1, 15.0):
                raise RuntimeError(f"SITL не открыл второй TCP порт SERIAL1 ({tcp1})")
            # Запрашиваем поток RC_CHANNELS для проверки прохождения стиков.
            mon.mav.command_long_send(
                1, 1, mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0,
                mavutil.mavlink.MAVLINK_MSG_ID_RC_CHANNELS, 50000, 0, 0, 0, 0, 0,
            )

            # Запускаем наш бортовой агент на SERIAL1 (tcp1).
            agent = subprocess.Popen(
                [sys.executable, str(ROOT / "remote" / "drone_agent.py"),
                 "--fc", f"tcp:127.0.0.1:{tcp1}",
                 "--listen-host", "127.0.0.1",
                 "--listen-port", str(agent_port),
                 "--watchdog", "0.8",
                 "--on-watchdog", "release",
                 "--tlm-hz", "15",
                 "--override-hz", "20"],
                cwd=ROOT, stdout=alog, stderr=subprocess.STDOUT, start_new_session=True,
            )
            relay.start()
            session = GroundSession("127.0.0.1", relay.port, 0, mgr, rate_hz=25.0)

            def pump(duration_s: float, hold: set[str] | None = None, keys: list[str] | None = None) -> None:
                if hold is not None:
                    kb.set_held_keys(hold)
                if keys:
                    for k in keys:
                        kb.handle_key(k)
                end = time.monotonic() + duration_s
                while time.monotonic() < end:
                    session.step()
                    while True:
                        msg = mon.recv_match(blocking=False)
                        if msg is None:
                            break
                        if msg.get_type() == "RC_CHANNELS":
                            rc_seen["ch1"] = int(msg.chan1_raw)
                            rc_seen["ch3"] = int(msg.chan3_raw)
                    time.sleep(0.04)

            # 1. Ждём прогрева SITL и живой телеметрии.
            tlm_ok = False
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                pump(0.2)
                tlm = session.metrics.last_tlm
                if tlm is not None and (tlm.flags & TLM_FLAG_FC_OK):
                    tlm_ok = True
                    break
            if not tlm_ok:
                raise RuntimeError(f"[{name}] Нет живой телеметрии FC_OK")

            # Замеряем RTT на устоявшемся канале.
            rtts: list[float] = []
            for _ in range(15):
                pump(0.1)
                if session.metrics.rtt_ms is not None:
                    rtts.append(session.metrics.rtt_ms)

            # 2. Переходим в ALT_HOLD ('2') и пробуем ARM (F -> G) при газе=0.
            pump(0.6, keys=["2"])
            mode_alt_ok = False
            armed_ok = False
            arm_deadline = time.monotonic() + 25.0
            while time.monotonic() < arm_deadline:
                pump(0.35, keys=["f"])
                pump(0.35, keys=["g"])
                tlm = session.metrics.last_tlm
                if tlm is not None:
                    if tlm.mode_id == MODE_ALT_HOLD:
                        mode_alt_ok = True
                    if tlm.flags & TLM_FLAG_ARMED:
                        armed_ok = True
                        break

            # 3. Короткая подача газа и крена вправо, проверяем, что дошло до SITL.
            pump(0.8, keys=["w", "w", "w"], hold={"right"})
            ch1_peak = rc_seen["ch1"]
            ch3_peak = rc_seen["ch3"]
            kb.set_held_keys(set())

            # 4. Имитируем полный обрыв связи — проверяем срабатывание watchdog (0.8 с).
            relay.cut = True
            time.sleep(1.3)
            # Возвращаем только телеметрию напрямую? Проверяем прямое состояние через agent не ломая релей:
            # Снимаем обрыв и шлём свежий пакет — проверяем, что rx_age_ms в первом пакете вырос > 700 мс.
            # Лучше сразу перед снятием проверим флаг через разовый PING? Просто включаем релей обратно
            # и успеваем поймать свежую телеметрию раньше нового ControlPacket — либо просто считаем
            # успехом также DISARM после восстановления.
            relay.cut = False
            saw_watchdog = False
            # НЕ шлём ControlPacket 0.25 с, но слушаем телеметрию (агент уже отработал watchdog!).
            wd_end = time.monotonic() + 0.45
            while time.monotonic() < wd_end:
                session._poll_rx()
                tlm = session.metrics.last_tlm
                if tlm is not None and (tlm.flags & TLM_FLAG_WATCHDOG):
                    saw_watchdog = True
                    break
                time.sleep(0.02)

            # 5. Восстанавливаем управление и шлём ESTOP/DISARM.
            pump(0.5, keys=["space"])
            disarm_ok = False
            d_end = time.monotonic() + 5.0
            while time.monotonic() < d_end:
                pump(0.25, keys=["x"])
                tlm = session.metrics.last_tlm
                if tlm is not None and not (tlm.flags & TLM_FLAG_ARMED):
                    disarm_ok = True
                    break

            result = {
                "scenario": name,
                "one_way_ms": one_way_ms,
                "jitter_ms": jitter_ms,
                "loss_prob": loss_prob,
                "tlm_ok": tlm_ok,
                "rtt_avg_ms": round(sum(rtts) / len(rtts), 1) if rtts else None,
                "mode_alt_ok": mode_alt_ok,
                "armed_ok": armed_ok,
                "ch1_peak": ch1_peak,
                "ch3_peak": ch3_peak,
                "watchdog_seen": saw_watchdog,
                "disarm_ok": disarm_ok,
                "relay_forwarded": relay.forwarded,
                "relay_dropped": relay.dropped,
                "passed": bool(tlm_ok and mode_alt_ok and armed_ok and disarm_ok and saw_watchdog and ch3_peak >= 1100 and ch1_peak >= 1700),
                "run_dir": str(run_dir),
            }
            print(f"[SITL:{name}] {json.dumps(result, ensure_ascii=False)}", flush=True)
            return result
    finally:
        relay.stop()
        if session is not None:
            session.close()
        if mon is not None:
            mon.close()
        for proc in (agent, sim):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()


def main() -> int:
    """Прогоняет оба сценария (normal и lte) и сохраняет сводку в tmp/."""
    r1 = run_scenario("normal", one_way_ms=0.0, jitter_ms=0.0, loss_prob=0.0)
    r2 = run_scenario("lte", one_way_ms=75.0, jitter_ms=20.0, loss_prob=0.08)
    summary = {"normal": r1, "lte": r2, "all_passed": bool(r1["passed"] and r2["passed"])}
    out = RESULTS / "result.json"
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[ИТОГ] all_passed={summary['all_passed']} -> {out}", flush=True)
    return 0 if summary["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
