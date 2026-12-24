"""Отдельное окно «ТЕСТ» для пульта «Маша Т16»: датчики/оборудование и двигатели.

Обеспечивает строгую безопасность по правилам проекта:
- «Проверить датчики и оборудование» — строго без вращения моторов;
- запуск двигателей M1..M4 заблокирован до явного подтверждения снятия винтов,
  наличия связи с полётником и состояния DISARM;
- схема креста соответствует BetaFlightX (M4 ПЛ, M2 ПП, M3 ЗЛ, M1 ЗП);
- мощность и время ограничены на уровне интерфейса и UDP-протокола (<= 15%, <= 3.0 с).
"""

from __future__ import annotations

import datetime
from typing import Any, Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from remote.protocol import (
    SVC_CMD_DIAG_SENSORS,
    SVC_CMD_MOTOR_STOP,
    SVC_CMD_MOTOR_TEST,
    SVC_MOTOR_MAX_PCT,
    SVC_STATUS_ERR,
    SVC_STATUS_OK,
    SVC_STATUS_WARN,
    ServiceRespPacket,
)
from remote.ui_config import get_active_colors

# Подписи датчиков и оборудования в порядке отображения на сетке.
SENSOR_LABELS: list[tuple[str, str]] = [
    ("gyro", "Гироскоп"),
    ("acc", "Акселерометр"),
    ("mag", "Компас"),
    ("baro", "Барометр"),
    ("ahrs", "AHRS"),
    ("prearm", "PreArm"),
    ("frame", "Рама / DShot"),
    ("rc", "Пульт RC"),
    ("cam", "Камера Brio 90"),
]

_STATUS_TEXT: dict[str, tuple[str, str]] = {
    "ok": ("ОК", "status_online"),
    "warn": ("ВНИМ.", "arm_idle"),
    "err": ("ОШИБКА", "status_offline"),
    "na": ("НЕТ", "text_muted"),
}


class TestBenchDialog(QDialog):
    """Отдельное немодальное окно проверки оборудования и безопасного теста моторов."""

    def __init__(
        self,
        config: dict[str, Any],
        on_diag_req: Callable[[], bool],
        on_motor_req: Callable[[int, int, float], bool],
        on_motor_stop: Callable[[], bool],
        parent: QWidget | None = None,
    ) -> None:
        """Создаёт элементы диагностики, предохранители и крест моторов M1..M4."""
        super().__init__(parent)
        self._config = config
        self._on_diag_req = on_diag_req
        self._on_motor_req = on_motor_req
        self._on_motor_stop = on_motor_stop

        self._session_open = False
        self._online = False
        self._fc_ok = False
        self._armed = True
        self._sensor_cards: dict[str, QLabel] = {}
        self._motor_btns: dict[int, QPushButton] = {}

        self.setWindowTitle("ТЕСТ — Проверка оборудования и двигателей")
        self.resize(720, 620)
        self.setMinimumSize(600, 520)
        self._build_ui()
        self.apply_theme(config)
        self._refresh_guards()

    def _build_ui(self) -> None:
        """Собирает карточку статуса, блок датчиков, блок моторов и журнал стенда."""
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        # Верхняя строка живого статуса стенда.
        self._hdr_banner = QLabel("Связь: нет подключения · Тест двигателей заблокирован")
        self._hdr_banner.setObjectName("BenchBanner")
        self._hdr_banner.setWordWrap(True)
        root.addWidget(self._hdr_banner)

        # Блок 1: диагностика датчиков и оборудования.
        diag_box = QGroupBox("1. Диагностика датчиков и оборудования (без вращения моторов)")
        diag_lay = QVBoxLayout(diag_box)
        diag_lay.setSpacing(8)

        top_diag = QHBoxLayout()
        self._btn_diag = QPushButton("Проверить датчики и оборудование")
        self._btn_diag.setObjectName("BenchDiagBtn")
        self._btn_diag.setMinimumHeight(38)
        self._btn_diag.clicked.connect(self._handle_diag_click)
        top_diag.addWidget(self._btn_diag, 1)
        diag_lay.addLayout(top_diag)

        grid = QGridLayout()
        grid.setSpacing(6)
        for idx, (key, title) in enumerate(SENSOR_LABELS):
            card = QFrame()
            card.setObjectName("SensorCard")
            card_lay = QHBoxLayout(card)
            card_lay.setContentsMargins(8, 5, 8, 5)
            name_lbl = QLabel(title)
            val_lbl = QLabel("НЕТ")
            val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            card_lay.addWidget(name_lbl, 1)
            card_lay.addWidget(val_lbl)
            self._sensor_cards[key] = val_lbl
            grid.addWidget(card, idx // 3, idx % 3)
        diag_lay.addLayout(grid)

        self._diag_note = QLabel("Примечание FC: ожидание запроса диагностики...")
        self._diag_note.setWordWrap(True)
        diag_lay.addWidget(self._diag_note)
        root.addWidget(diag_box)

        # Блок 2: безопасный запуск двигателей крестом BetaFlightX.
        mot_box = QGroupBox("2. Двигатели (вид сверху · BetaFlightX)")
        mot_lay = QVBoxLayout(mot_box)
        mot_lay.setSpacing(8)

        self._chk_no_props = QCheckBox(
            "Подтверждаю: ПРОПЕЛЛЕРЫ СНЯТЫ, рама закреплена, питание проверено"
        )
        self._chk_no_props.stateChanged.connect(self._refresh_guards)
        mot_lay.addWidget(self._chk_no_props)

        params_row = QHBoxLayout()
        params_row.addWidget(QLabel("Мощность (%):"))
        self._spin_pct = QSpinBox()
        self._spin_pct.setRange(1, SVC_MOTOR_MAX_PCT)
        self._spin_pct.setValue(5)
        self._spin_pct.setSuffix(" %")
        params_row.addWidget(self._spin_pct)

        params_row.addSpacing(12)
        params_row.addWidget(QLabel("Длительность:"))
        self._spin_dur = QDoubleSpinBox()
        self._spin_dur.setRange(0.5, 3.0)
        self._spin_dur.setSingleStep(0.5)
        self._spin_dur.setValue(2.0)
        self._spin_dur.setSuffix(" с")
        params_row.addWidget(self._spin_dur)
        params_row.addStretch(1)
        mot_lay.addLayout(params_row)

        cross = QGridLayout()
        cross.setSpacing(8)
        motor_defs = [
            (4, 0, 0, "M4 · Передний ЛЕВ\n(ПЛ · по час.)"),
            (2, 0, 2, "M2 · Передний ПРАВ\n(ПП · против час.)"),
            (3, 2, 0, "M3 · Задний ЛЕВ\n(ЗЛ · против час.)"),
            (1, 2, 2, "M1 · Задний ПРАВ\n(ЗП · по час.)"),
        ]
        for m_num, row, col, label in motor_defs:
            btn = QPushButton(label)
            btn.setMinimumHeight(52)
            btn.setObjectName("MotorBtn")
            btn.clicked.connect(lambda _=False, num=m_num: self._handle_motor_click(num))
            self._motor_btns[m_num] = btn
            cross.addWidget(btn, row, col)

        self._btn_stop_motors = QPushButton("■ СТОП\nМОТОРЫ")
        self._btn_stop_motors.setMinimumHeight(52)
        self._btn_stop_motors.setObjectName("MotorStopBtn")
        self._btn_stop_motors.clicked.connect(self._handle_motor_stop)
        cross.addWidget(self._btn_stop_motors, 1, 1)
        mot_lay.addLayout(cross)
        root.addWidget(mot_box)

        # Журнал ответов стенда.
        self._log_box = QPlainTextEdit()
        self._log_box.setReadOnly(True)
        self._log_box.setMaximumHeight(120)
        root.addWidget(self._log_box)

    def apply_theme(self, config: dict[str, Any]) -> None:
        """Применяет текущую цветовую схему пульта к окну теста."""
        self._config = config
        c = get_active_colors(config)
        self.setStyleSheet(
            f"""
            QDialog {{ background: {c["window_bg"]}; color: {c["text_primary"]}; }}
            QGroupBox {{
                background: {c["panel_bg"]}; border: 1px solid {c["border"]};
                border-radius: 8px; margin-top: 12px; padding: 10px;
                font-weight: 700; color: {c["text_secondary"]};
            }}
            QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 6px; }}
            QLabel#BenchBanner {{
                background: {c["card_bg"]}; border: 1px solid {c["border"]};
                border-radius: 8px; padding: 8px 10px; font-weight: 700;
            }}
            QFrame#SensorCard {{
                background: {c["card_bg"]}; border: 1px solid {c["border"]}; border-radius: 6px;
            }}
            QPushButton {{
                background: {c["button_bg"]}; color: {c["text_primary"]};
                border: 1px solid {c["border"]}; border-radius: 8px; padding: 6px 10px; font-weight: 600;
            }}
            QPushButton:hover:!disabled {{ background: {c["button_hover_bg"]}; border-color: {c["border_focus"]}; }}
            QPushButton:disabled {{ color: {c["text_muted"]}; }}
            QPushButton#BenchDiagBtn {{ background: {c["accent"]}; color: {c["text_on_accent"]}; border-color: {c["accent"]}; }}
            QPushButton#MotorStopBtn {{
                background: {c["estop_bg"]}; color: {c["estop_fg"]};
                border: 1px solid {c["estop_border"]}; font-weight: 800;
            }}
            QPlainTextEdit {{
                background: {c["terminal_bg"]}; color: {c["text_secondary"]};
                border: 1px solid {c["border"]}; border-radius: 6px;
            }}
            QSpinBox, QDoubleSpinBox {{
                background: {c["button_bg"]}; color: {c["text_primary"]};
                border: 1px solid {c["border"]}; border-radius: 6px; padding: 3px 6px;
            }}
            """
        )

    def _append_log(self, tag: str, msg: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self._log_box.appendPlainText(f"[{ts}] [{tag}] {msg}")

    def _set_sensor_card(self, key: str, state: str, text_override: str | None = None) -> None:
        lbl = self._sensor_cards.get(key)
        if lbl is None:
            return
        c = get_active_colors(self._config)
        default_text, color_key = _STATUS_TEXT.get(state, ("НЕТ", "text_muted"))
        lbl.setText(text_override if text_override is not None else default_text)
        lbl.setStyleSheet(f"color: {c[color_key]}; font-weight: 700;")

    def _refresh_guards(self) -> None:
        """Обновляет доступность кнопок стенда в зависимости от предохранителей."""
        can_motors = self._online and self._fc_ok and (not self._armed) and self._chk_no_props.isChecked()
        for btn in self._motor_btns.values():
            btn.setEnabled(can_motors)
        self._btn_diag.setEnabled(self._online)
        self._btn_stop_motors.setEnabled(self._online and self._fc_ok)

        c = get_active_colors(self._config)
        if not self._session_open:
            txt = "Нет подключения к борту · Сначала нажмите «Нет подключения» в шапке пульта"
            col = c["status_offline"]
        elif not self._online:
            txt = "Канал открыт · Ожидание ответа drone_agent на OPi5 (порт 14600)"
            col = c["arm_idle"]
        elif not self._fc_ok:
            txt = "Связь с OPi5 есть, но полётник TBF81 (UART) не отвечает · Проверьте питание FC"
            col = c["arm_idle"]
        elif self._armed:
            txt = "Полётник ARMED · Тест моторов строго заблокирован! Выполните DISARM"
            col = c["arm_armed"]
        elif not self._chk_no_props.isChecked():
            txt = "FC в DISARM и на связи · Для теста моторов подтвердите снятие пропеллеров"
            col = c["arm_idle"]
        else:
            txt = "Стенд готов (DISARM, винты сняты) · Можно проверять двигатели по одному"
            col = c["status_online"]
        self._hdr_banner.setText(txt)
        self._hdr_banner.setStyleSheet(
            f"background: {c['card_bg']}; border: 1px solid {col}; color: {col}; border-radius: 8px; padding: 8px 10px; font-weight: 700;"
        )

    def update_live_state(
        self,
        online: bool,
        fc_ok: bool,
        armed: bool,
        session_open: bool | None = None,
    ) -> None:
        """Обновляет флаги связи/безопасности при каждом тике главного окна."""
        sess = online if session_open is None else bool(session_open)
        changed = (
            (sess != self._session_open)
            or (online != self._online)
            or (fc_ok != self._fc_ok)
            or (armed != self._armed)
        )
        self._session_open = sess
        self._online = online
        self._fc_ok = fc_ok
        self._armed = armed
        if changed:
            self._refresh_guards()

    def _handle_diag_click(self) -> None:
        if self._on_diag_req():
            self._append_log("INFO", "Отправлен запрос диагностики датчиков и оборудования...")
        else:
            self._append_log("ERR", "Не удалось отправить запрос: нет активной UDP-сессии.")

    def _handle_motor_click(self, motor: int) -> None:
        if not self._chk_no_props.isChecked():
            self._refresh_guards()
            return
        pct = int(self._spin_pct.value())
        dur = float(self._spin_dur.value())
        if self._on_motor_req(motor, pct, dur):
            self._append_log("WARN", f"Запуск M{motor}: {pct}% на {dur:.1f} с...")
        else:
            self._append_log("ERR", "Не удалось отправить команду мотора.")

    def _handle_motor_stop(self) -> None:
        if self._on_motor_stop():
            self._append_log("WARN", "Отправлена экстренная остановка моторов.")

    def apply_service_response(self, resp: ServiceRespPacket) -> None:
        """Отображает результат диагностики датчиков или моторного теста от OPi5."""
        tag = {SVC_STATUS_OK: "OK", SVC_STATUS_WARN: "WARN", SVC_STATUS_ERR: "ERR"}.get(resp.status, "INFO")
        data = resp.data
        if resp.cmd == SVC_CMD_DIAG_SENSORS:
            sens = data.get("sens", {})
            for k in ("gyro", "acc", "mag", "baro", "ahrs", "prearm"):
                self._set_sensor_card(k, str(sens.get(k, "na")))

            frame = data.get("frame", {})
            srv = frame.get("srv")
            cls_id, f_type, pwm = frame.get("cls"), frame.get("type"), frame.get("pwm")
            if srv == [33, 34, 35, 36] and cls_id == 1:
                f_state = "ok" if f_type == 12 else "warn"
                self._set_sensor_card("frame", f_state, f"Quad {f_type} · pwm={pwm}")
            elif cls_id is not None:
                self._set_sensor_card("frame", "err", f"c{cls_id} t{f_type}")
            else:
                self._set_sensor_card("frame", "warn", "ожидание...")

            rc = data.get("rc", {})
            rc_n = int(rc.get("n", 0) or 0)
            rc_rssi = int(rc.get("rssi", 0) or 0)
            self._set_sensor_card("rc", "ok" if rc_n >= 4 else "warn", f"{rc_n} к. (rssi {rc_rssi})" if rc_n > 0 else "нет RC")

            opi = data.get("opi", {})
            cam_ok = bool(opi.get("cam"))
            self._set_sensor_card("cam", "ok" if cam_ok else "warn", "найдена" if cam_ok else "не видна")

            fc = data.get("fc", {})
            note = str(data.get("note") or "").strip()
            self._diag_note.setText(
                f"FC: {'OK' if fc.get('ok') else 'НЕТ'} · АКБ {fc.get('v', '--')} В · "
                f"OPi5 {opi.get('t', '--')} °C · Примечание: {note or 'без замечаний'}"
            )
            self._append_log(tag, f"Диагностика обновлена (PreArm={sens.get('prearm', 'na')}, FC={fc.get('mode', '?')}).")
        elif resp.cmd in (SVC_CMD_MOTOR_TEST, SVC_CMD_MOTOR_STOP):
            self._append_log(tag, str(data.get("msg", data)))
