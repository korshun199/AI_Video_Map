#!/usr/bin/env python3
"""Независимый процесс аварийного DISARM для стенда без пропеллеров."""

import os
import select
import signal
import socket
import time


class BenchGuard:
    """Следить за процессом проверки, унаследовав уже открытый порт полётника."""

    def __init__(self, connection, target, safe_channels, timeout=4.0, indicator=None):
        if len(safe_channels) != 8 or not 1.0 <= timeout <= 5.0:
            raise ValueError('некорректные данные стендовой защиты')
        self.connection = connection
        self.target = target
        self.safe_channels = tuple(safe_channels)
        self.timeout = timeout
        self.indicator = indicator
        self.pid = None
        self.writer = None

    def start(self):
        """Запустить защиту до ARM и получить подтверждение готовности процесса."""
        if self.pid is not None:
            raise RuntimeError('защита уже запущена')
        read_fd, write_fd = os.pipe()
        ready_read, ready_write = os.pipe()
        parent = os.getpid()
        pidfd = os.pidfd_open(parent) if hasattr(os, 'pidfd_open') else None
        try:
            pid = os.fork()
        except BaseException:
            for fd in (read_fd, write_fd, ready_read, ready_write):
                os.close(fd)
            if pidfd is not None:
                os.close(pidfd)
            raise
        if pid == 0:
            os.close(write_fd)
            os.close(ready_read)
            try:
                signal.signal(signal.SIGHUP, signal.SIG_IGN)
                os.write(ready_write, b'R')
                os.close(ready_write)
                self._watch(read_fd, parent, pidfd)
            except BaseException as error:
                print(f'[ЗАЩИТА] Ошибка защиты: {error}. Отключи аккумулятор!', flush=True)
                os._exit(1)
            os._exit(0)
        os.close(read_fd)
        os.close(ready_write)
        if pidfd is not None:
            os.close(pidfd)
        self.pid, self.writer = pid, write_fd
        try:
            readable, _, _ = select.select([ready_read], [], [], 2.0)
            if not readable or os.read(ready_read, 1) != b'R':
                raise RuntimeError('процесс защиты не подтвердил готовность')
        finally:
            os.close(ready_read)
        self.beat()

    def beat(self):
        """Подтвердить, что основной цикл продолжает выполняться."""
        if self.writer is None:
            raise RuntimeError('защита не запущена')
        os.write(self.writer, b'.')

    def finish(self):
        """Остановить защиту только после подтверждённого DISARM."""
        if self.writer is None:
            return
        os.write(self.writer, b'D')
        os.close(self.writer)
        self.writer = None
        _, status = os.waitpid(self.pid, 0)
        self.pid = None
        if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
            raise RuntimeError('процесс защиты завершился с ошибкой')

    def abort(self):
        """Передать защитнику аварийное управление при ошибке процесса теста."""
        if self.writer is not None:
            try:
                os.write(self.writer, b'X')
            except OSError:
                pass

    def _watch(self, fd, parent, pidfd):
        """Запустить аварийную остановку при зависании, выходе или ошибке."""
        while True:
            readable, _, _ = select.select([fd], [], [], self.timeout)
            data = os.read(fd, 4096) if readable else b''
            if b'D' in data:
                return
            if not data or b'X' in data:
                break
        print('[ЗАЩИТА] Потерян цикл теста: аварийный DISARM.', flush=True)
        if self.indicator is not None:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as indicator:
                    indicator.sendto(b'msg red 3 3', self.indicator)
            except OSError:
                print('[ЗАЩИТА] Красный сигнал не передан.', flush=True)
        try:
            if pidfd is not None and hasattr(signal, 'pidfd_send_signal'):
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            elif os.getppid() == parent:
                os.kill(parent, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self._stop()

    def _stop(self):
        """Повторять минимум и DISARM; принудительный DISARM только при аварии."""
        from pymavlink import mavutil

        start = time.monotonic()
        last_sent = 0.0
        while time.monotonic() - start < 12.0:
            now = time.monotonic()
            if now - last_sent >= .25:
                try:
                    self.connection.mav.rc_channels_override_send(*self.target, *self.safe_channels)
                    forced = 21196 if now - start >= 1.0 else 0
                    self.connection.mav.command_long_send(
                        *self.target, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                        0, 0, forced, 0, 0, 0, 0, 0)
                except (OSError, ValueError) as error:
                    print(f'[ЗАЩИТА] Нет связи с полётником: {error}. Отключи аккумулятор!', flush=True)
                    return
                last_sent = now
            msg = self.connection.recv_match(type='HEARTBEAT', blocking=True, timeout=.1)
            if (time.monotonic() - start >= 2.0 and msg is not None and
                    (msg.get_srcSystem(), msg.get_srcComponent()) == self.target and
                    not msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED):
                print('[ЗАЩИТА] Полётник подтвердил DISARM.', flush=True)
                return
        print('[ЗАЩИТА] DISARM не подтверждён. Отключи аккумулятор!', flush=True)
