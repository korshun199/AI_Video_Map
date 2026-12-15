"""Проверить последовательность ARM/DISARM на виртуальном MAVLink-порту."""

import contextlib
import io
import os
import pty
import select
import threading
import time
import unittest
from unittest.mock import patch
from pymavlink.dialects.v20 import common
import arm_bench


class ArmBenchTest(unittest.TestCase):
    """Проверить фактические команды без подключения дрона."""

    def scenario(self, deny_arm):
        """Эмулировать телеметрию, состояния и отклонение команды ARM."""
        master, slave = pty.openpty()
        stop = threading.Event()
        commands, errors = [], []
        profile = {'FS_GCS_ENABLE': 5, 'FS_GCS_TIMEOUT': 5, 'FS_OPTIONS': 0,
                   'MAV_GCS_SYSID': 255, 'MAV_GCS_SYSID_HI': 0}

        class Writer:
            """Записать бинарное сообщение в виртуальный порт."""
            def write(self, data):
                return os.write(master, data)

        class Model:
            """Подставить модель Orange для виртуального теста."""
            def read_bytes(self):
                return b'Orange Pi 5\0'

        sender = common.MAVLink(Writer(), srcSystem=1, srcComponent=1)
        parser = common.MAVLink(None)
        parser.robust_parsing = True

        def controller():
            """Ответить на запросы и отразить состояние ARM в heartbeat."""
            next_hb = 0.0
            armed = False
            while not stop.is_set():
                try:
                    now = time.monotonic()
                    if now >= next_hb:
                        sender.heartbeat_send(common.MAV_TYPE_QUADROTOR, common.MAV_AUTOPILOT_ARDUPILOTMEGA,
                                              common.MAV_MODE_FLAG_SAFETY_ARMED if armed else 0,
                                              0, common.MAV_STATE_STANDBY)
                        next_hb = now + .2
                    if not select.select([master], [], [], .03)[0]:
                        continue
                    for msg in parser.parse_buffer(os.read(master, 4096)) or []:
                        if msg.get_type() == 'PARAM_REQUEST_READ' and msg.param_id in profile:
                            sender.param_value_send(msg.param_id.encode(), float(profile[msg.param_id]),
                                                    common.MAV_PARAM_TYPE_REAL32, len(profile), 0)
                        elif msg.get_type() == 'COMMAND_LONG':
                            if msg.command == common.MAV_CMD_REQUEST_MESSAGE and msg.param1 == 1:
                                bit = 268435456
                                sender.sys_status_send(bit, bit, bit, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
                            elif msg.command == common.MAV_CMD_REQUEST_MESSAGE and msg.param1 == 245:
                                sender.extended_sys_state_send(0, common.MAV_LANDED_STATE_ON_GROUND)
                            elif msg.command == common.MAV_CMD_COMPONENT_ARM_DISARM:
                                commands.append((msg.param1, msg.param2))
                                accepted = not (deny_arm and msg.param1 == 1)
                                if accepted:
                                    armed = bool(msg.param1)
                                sender.command_ack_send(msg.command, common.MAV_RESULT_ACCEPTED if accepted else common.MAV_RESULT_DENIED)
                except (OSError, ValueError, TypeError) as error:
                    errors.append(str(error))
                    break

        worker = threading.Thread(target=controller, daemon=True)
        worker.start()
        try:
            with patch.object(arm_bench, 'Path', return_value=Model()), \
                 patch.object(arm_bench, 'find_port', return_value=os.ttyname(slave)), \
                 patch.object(arm_bench, 'temperature', return_value=25.0), \
                 contextlib.redirect_stdout(io.StringIO()):
                if deny_arm:
                    with self.assertRaises(RuntimeError):
                        arm_bench.run_test(True, False)
                else:
                    self.assertEqual(arm_bench.run_test(True, False), 0)
            time.sleep(.2)
            self.assertFalse(errors, errors)
            return commands
        finally:
            stop.set()
            worker.join(timeout=2)
            os.close(master)
            os.close(slave)

    def test_arm_followed_by_disarm_without_force(self):
        """Подтвердить ARM, затем DISARM и отсутствие обхода проверок."""
        self.assertEqual(self.scenario(False), [(1.0, 0.0), (0.0, 0.0)])

    def test_denial_also_requests_disarm(self):
        """При отказе ARM попытаться вернуть состояние DISARM."""
        self.assertEqual(self.scenario(True), [(1.0, 0.0), (0.0, 0.0)])


if __name__ == '__main__':
    unittest.main()
