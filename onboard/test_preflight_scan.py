"""Проверить предполётный опрос с heartbeat на виртуальном MAVLink."""

import os
import pty
import select
import threading
import time
import unittest
from unittest.mock import patch
from pymavlink import mavutil
from pymavlink.dialects.v20 import ardupilotmega as common
import preflight_scan


class ScanTest(unittest.TestCase):
    """Опрос должен запрашивать датчики и не управлять движением."""

    def test_only_diagnostics_and_matching_heartbeat(self):
        """Проверить сообщения и выдачу свежего SYS_STATUS."""
        master, slave = pty.openpty()
        stop = threading.Event()
        received, errors = [], []
        profile = {'FS_GCS_ENABLE': 5, 'FS_GCS_TIMEOUT': 5, 'FS_OPTIONS': 0,
                   'MAV_GCS_SYSID': 255, 'MAV_GCS_SYSID_HI': 0, 'BATT_MONITOR': 0}

        class Writer:
            """Записать MAVLink в виртуальный порт."""
            def write(self, data):
                return os.write(master, data)

        sender = common.MAVLink(Writer(), srcSystem=1, srcComponent=1)
        parser = common.MAVLink(None)
        parser.robust_parsing = True

        def controller():
            """Ответить на диагностические запросы и выдавать heartbeat."""
            next_hb = 0.0
            while not stop.is_set():
                try:
                    now = time.monotonic()
                    if now >= next_hb:
                        sender.heartbeat_send(common.MAV_TYPE_QUADROTOR, common.MAV_AUTOPILOT_ARDUPILOTMEGA,
                                              0, 0, common.MAV_STATE_STANDBY)
                        next_hb = now + .2
                    if not select.select([master], [], [], .03)[0]:
                        continue
                    for msg in parser.parse_buffer(os.read(master, 4096)) or []:
                        if msg.get_type() == 'HEARTBEAT':
                            received.append(('HEARTBEAT', msg.get_srcSystem()))
                        elif msg.get_type() == 'PARAM_REQUEST_READ' and msg.param_id in profile:
                            sender.param_value_send(msg.param_id.encode(), float(profile[msg.param_id]),
                                                    common.MAV_PARAM_TYPE_REAL32, len(profile), 0)
                        elif msg.get_type() == 'COMMAND_LONG':
                            received.append(('COMMAND', msg.command))
                            if msg.command == common.MAV_CMD_REQUEST_MESSAGE and msg.param1 == 1:
                                bit = 268435471
                                sender.sys_status_send(bit, bit, bit, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
                            elif msg.command == common.MAV_CMD_REQUEST_MESSAGE and msg.param1 == 36:
                                sender.servo_output_raw_send(0, 0, 1000, 1000, 1000, 1000, 0, 0, 0, 0)
                            elif msg.command == common.MAV_CMD_REQUEST_MESSAGE and msg.param1 == 11030:
                                sender.esc_telemetry_1_to_4_send([0]*4, [0]*4, [0]*4, [0]*4, [0]*4, [0]*4)
                except (OSError, ValueError, TypeError) as error:
                    errors.append(str(error))
                    break

        worker = threading.Thread(target=controller, daemon=True)
        worker.start()
        try:
            with patch.object(preflight_scan, 'find_port', return_value=os.ttyname(slave)), \
                 patch.object(preflight_scan, 'temperature', return_value=25.0):
                data = preflight_scan.scan()
            self.assertFalse(errors, errors)
            self.assertFalse(data['armed'])
            self.assertIn('SYS_STATUS', data['messages'])
            self.assertIn('SERVO_OUTPUT_RAW', data['messages'])
            if getattr(mavutil.mavlink, 'MAVLINK_MSG_ID_ESC_TELEMETRY_1_TO_4', None) is not None:
                self.assertIn('ESC_TELEMETRY_1_TO_4', data['messages'])
            self.assertEqual(data['messages']['BATT_MONITOR'], 0)
            self.assertTrue(any(x == ('HEARTBEAT', 255) for x in received))
            self.assertFalse([x for x in received if x[0] == 'COMMAND' and x[1] != common.MAV_CMD_REQUEST_MESSAGE])
        finally:
            stop.set()
            worker.join(timeout=2)
            os.close(master)
            os.close(slave)


if __name__ == '__main__':
    unittest.main()
