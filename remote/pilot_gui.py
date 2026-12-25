"""Графический пульт пилота «Маша Т16» на PySide6 для модуля `remote/`.

Собирает окно строго по схеме `remote/ui_config.json`:
- шапка: логотип, название, версия, кнопка подключения (с адресом и индикатором);
- центральная область: заглушка/окно видео с авиационным HUD и правая панель кнопок;
- нижняя часть: сворачиваемый/изменяемый терминал логов и строка состояния.

По умолчанию окно запускается БЕЗ автоподключения к борту и без подачи команд;
кнопка `ARM / DISARM` защищена двухшаговым подтверждением с таймаутом.
"""

from __future__ import annotations

import argparse
from collections import deque
import datetime
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QKeyEvent,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QShortcut,
    QKeySequence,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
    QDoubleSpinBox,
    QCheckBox,
)

from remote.ground_app import GroundSession, build_input_manager
from remote.ground_inputs import InputError, KeyboardAdapter
from remote.protocol import (
    MODE_ALT_HOLD,
    MODE_GUIDED_NOGPS,
    MODE_LAND,
    MODE_NAMES,
    MODE_STABILIZE,
    SVC_CMD_DIAG_SENSORS,
    SVC_CMD_ESP_LED,
    SVC_CMD_MOTOR_STOP,
    SVC_CMD_MOTOR_TEST,
    SVC_CMD_VIDEO_CTRL,
    SVC_LED_DEFAULT_HZ,
    SVC_LED_DEFAULT_SEC,
    SVC_STATUS_ERR,
    SVC_STATUS_OK,
    TLM_FLAG_ARMED,
    TLM_FLAG_FC_OK,
    TLM_FLAG_VIDEO_OK,
    TLM_FLAG_WATCHDOG,
    ServiceRespPacket,
    TelemetryPacket,
)
from remote.test_bench_dialog import TestBenchDialog
from remote.ui_config import (
    UiConfigError,
    get_active_colors,
    hex_to_rgba_css,
    load_ui_config,
    save_ui_config,
    validate_ui_config,
)
from remote.video_rx import UdpVideoReceiver

# Соответствие строкового имени режима из ui_config его числовому ID в MAVLink/протоколе.
MODE_NAME_TO_ID: dict[str, int] = {
    "STABILIZE": MODE_STABILIZE,
    "ALT_HOLD": MODE_ALT_HOLD,
    "GUIDED_NOGPS": MODE_GUIDED_NOGPS,
    "LAND": MODE_LAND,
}


def build_stylesheet(config: dict[str, Any]) -> str:
    """Формирует QSS-таблицу стилей окна по активной теме из `config`.

    Проверяет наличие всех нужных цветовых ключей через `get_active_colors`.
    """
    c = get_active_colors(config)
    fonts = config["fonts"]
    controls = config["controls"]
    radius = int(controls["button_radius_px"])
    ui_size = int(fonts["ui_size"])
    btn_size = int(fonts["button_size"])
    mono_size = int(fonts["mono_size"])
    mono_fam = str(fonts["mono_family"])
    ui_fam = str(fonts["ui_family"])
    return f"""
    QMainWindow, QDialog {{
        background-color: {c['window_bg']};
        color: {c['text_primary']};
        font-family: "{ui_fam}", sans-serif;
        font-size: {ui_size}px;
    }}
    QFrame#HeaderBar {{
        background-color: {c['header_bg']};
        border: 1px solid {c['border']};
        border-radius: 6px;
    }}
    QFrame#StatusBarFrame {{
        background-color: {c['status_bar_bg']};
        border: 1px solid {c['border']};
        border-radius: 6px;
    }}
    QFrame#ControlsPanel, QFrame#TerminalFrame {{
        background-color: {c['panel_bg']};
        border: 1px solid {c['border']};
        border-radius: 6px;
    }}
    QLabel {{
        color: {c['text_primary']};
    }}
    QLabel#SecondaryLabel {{
        color: {c['text_secondary']};
    }}
    QLabel#MutedLabel {{
        color: {c['text_muted']};
    }}
    QPushButton {{
        background-color: {c['button_bg']};
        color: {c['text_primary']};
        border: 1px solid {c['border']};
        border-radius: {radius}px;
        font-size: {btn_size}px;
        font-weight: 600;
        padding: 4px 10px;
    }}
    QPushButton:hover {{
        background-color: {c['button_hover_bg']};
        border-color: {c['border_focus']};
    }}
    QPushButton:disabled {{
        color: {c['text_muted']};
    }}
    QPushButton[role="accent"] {{
        background-color: {c['accent']};
        color: {c['text_on_accent']};
        border-color: {c['accent']};
    }}
    QPushButton[role="warn"] {{
        background-color: {c['arm_idle']};
        color: #11161d;
        border-color: {c['arm_idle']};
    }}
    QPushButton[role="armed"] {{
        background-color: {c['arm_armed']};
        color: {c['text_on_accent']};
        border-color: {c['arm_armed']};
    }}
    QPushButton[role="danger"], QPushButton#EstopButton {{
        background-color: {c['estop_bg']};
        color: {c['estop_fg']};
        border: 2px solid {c['estop_border']};
        font-weight: 800;
    }}
    QPushButton[role="mode"][active="true"] {{
        background-color: {c['button_active_bg']};
        color: {c['text_primary']};
        border-color: {c['accent']};
    }}
    QPushButton[role="reserved"] {{
        background-color: transparent;
        color: {c['text_muted']};
        border: 1px dashed {c['border']};
    }}
    QPlainTextEdit#TerminalView {{
        background-color: {c['terminal_bg']};
        color: {c['text_primary']};
        border: 1px solid {c['border']};
        border-radius: 4px;
        font-family: "{mono_fam}", monospace;
        font-size: {mono_size}px;
    }}
    QGroupBox {{
        color: {c['text_secondary']};
        border: 1px solid {c['border']};
        border-radius: 6px;
        margin-top: 8px;
        padding-top: 10px;
        font-weight: 600;
    }}
    QGroupBox::title {{
        subcontrol-origin: margin;
        left: 8px;
        padding: 0 4px;
    }}
    """


class QuadLogoWidget(QWidget):
    """Компактный векторный логотип квадрокоптера для шапки окна."""

    def __init__(self, size_px: int = 36, color_hex: str = "#3b82f6", parent: QWidget | None = None) -> None:
        """Создаёт виджет логотипа указанного размера и цвета."""
        super().__init__(parent)
        self._color = QColor(color_hex)
        self.setFixedSize(size_px, size_px)

    def apply_style(self, size_px: int, color_hex: str) -> None:
        """Обновляет размер и цвет логотипа при смене настроек/темы."""
        self._color = QColor(color_hex)
        self.setFixedSize(size_px, size_px)
        self.update()

    def paintEvent(self, _event: Any) -> None:
        """Рисует крест квадрокоптера с четырьмя роторами."""
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        cx, cy = w / 2.0, h / 2.0
        arm = min(w, h) * 0.28
        rot_r = min(w, h) * 0.14
        pen = QPen(self._color, max(1.8, w * 0.06))
        p.setPen(pen)
        corners = [
            QPointF(cx - arm, cy - arm),
            QPointF(cx + arm, cy - arm),
            QPointF(cx - arm, cy + arm),
            QPointF(cx + arm, cy + arm),
        ]
        for pt in corners:
            p.drawLine(QPointF(cx, cy), pt)
            p.drawEllipse(pt, rot_r, rot_r)
        p.setBrush(self._color)
        p.drawEllipse(QPointF(cx, cy), w * 0.09, h * 0.09)


class VideoHudWidget(QWidget):
    """Окно видеопотока с заглушкой и накладываемым авиационным HUD."""

    def __init__(self, config: dict[str, Any], parent: QWidget | None = None) -> None:
        """Инициализирует видеовиджет по разделу `video` из `config`."""
        super().__init__(parent)
        self._config = config
        self._hud_enabled = bool(config["video"]["hud_enabled"])
        self._telemetry: TelemetryPacket | None = None
        self._mode_label = "STABILIZE"
        self._source_label = "keyboard"
        self._armed = False
        self._recording = False
        self._online = False
        self._frame: QImage | None = None
        self.setMinimumSize(360, 240)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def set_frame(self, width: int, height: int, rgb_bytes: bytes) -> None:
        """Обновляет последний полученный кадр видеопотока и перерисовывает виджет."""
        img = QImage(rgb_bytes, width, height, width * 3, QImage.Format.Format_RGB888)
        self._frame = img.copy()
        self.update()

    def clear_frame(self) -> None:
        """Сбрасывает текущий видеокадр обратно к заглушке."""
        self._frame = None
        self.update()

    def current_frame(self) -> QImage | None:
        """Возвращает копию последнего видеокадра для сохранения скриншота."""
        return self._frame.copy() if self._frame is not None else None

    def apply_config(self, config: dict[str, Any]) -> None:
        """Применяет новую конфигурацию оформления и параметров HUD."""
        self._config = config
        self.update()

    def set_hud_enabled(self, enabled: bool) -> None:
        """Включает или выключает отображение оверлея HUD."""
        self._hud_enabled = bool(enabled)
        self.update()

    def hud_enabled(self) -> bool:
        """Возвращает текущее состояние видимости HUD."""
        return self._hud_enabled

    def update_state(
        self,
        telemetry: TelemetryPacket | None,
        mode_label: str,
        source_label: str,
        armed: bool,
        recording: bool,
        online: bool,
    ) -> None:
        """Обновляет отображаемые на HUD данные телеметрии и состояния пульта."""
        self._telemetry = telemetry
        self._mode_label = mode_label
        self._source_label = source_label
        self._armed = armed
        self._recording = recording
        self._online = online
        self.update()

    def paintEvent(self, _event: Any) -> None:
        """Отрисовывает фон видео, сетку прицела, заглушку и элементы HUD."""
        c = get_active_colors(self._config)
        vcfg = self._config["video"]
        hud_items = vcfg["hud_items"]
        hud_size = int(self._config["fonts"]["hud_size"])
        opacity = float(vcfg["hud_opacity"])

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect()
        p.fillRect(rect, QColor(c["video_bg"]))

        # Если есть живой кадр — рисуем с сохранением пропорций, иначе статичный самолётный авиагоризонт.
        has_live_frame = self._frame is not None and not self._frame.isNull()
        if has_live_frame:
            scaled = self._frame.scaled(
                rect.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            x = (rect.width() - scaled.width()) // 2
            y = (rect.height() - scaled.height()) // 2
            p.drawImage(x, y, scaled)
        else:
            self._draw_gyro_placeholder(p, rect, c, vcfg, hud_size)

        if not self._hud_enabled:
            return
        self._draw_hud(p, rect, c, hud_items, hud_size, opacity, show_hud_horizon=has_live_frame)

    def _draw_gyro_placeholder(
        self,
        p: QPainter,
        rect: Any,
        c: dict[str, str],
        vcfg: dict[str, Any],
        hud_size: int,
    ) -> None:
        """Рисует красивую статичную картинку самолётного гироскопа (авиагоризонта) без видео."""
        w, h = float(rect.width()), float(rect.height())
        cx, cy = w * 0.5, h * 0.48
        radius = max(72.0, min(w, h) * 0.36)

        # Лёгкая прицельная сетка приборной панели на фоне.
        if vcfg.get("show_grid"):
            grid_color = QColor(c["border"])
            grid_color.setAlpha(55)
            p.setPen(QPen(grid_color, 1))
            p.drawLine(int(cx), 0, int(cx), int(h))
            p.drawLine(0, int(cy), int(w), int(cy))

        # Корпус прибора и 4 винта по углам декоративной рамки.
        bezel_r = radius + 12.0
        p.setPen(QPen(QColor(c["border"]), 2))
        p.setBrush(QColor("#1a222d"))
        p.drawRoundedRect(QRectF(cx - bezel_r - 8, cy - bezel_r - 8, (bezel_r + 8) * 2, (bezel_r + 8) * 2), 18, 18)
        for sx in (-1, 1):
            for sy in (-1, 1):
                p.setBrush(QColor("#334155"))
                p.setPen(QPen(QColor("#0f172a"), 1))
                p.drawEllipse(QPointF(cx + sx * (bezel_r - 2), cy + sy * (bezel_r - 2)), 4.0, 4.0)

        # Внутренняя круглая сфера авиагоризонта: небо (синий градиент) и земля (коричневый градиент).
        p.save()
        clip_path = QPainterPath()
        clip_path.addEllipse(QPointF(cx, cy), radius, radius)
        p.setClipPath(clip_path)

        sky_grad = QLinearGradient(cx, cy - radius, cx, cy)
        sky_grad.setColorAt(0.0, QColor("#173d73"))
        sky_grad.setColorAt(1.0, QColor("#3b82d6"))
        p.fillRect(QRectF(cx - radius, cy - radius, radius * 2, radius), sky_grad)

        ground_grad = QLinearGradient(cx, cy, cx, cy + radius)
        ground_grad.setColorAt(0.0, QColor("#8f5324"))
        ground_grad.setColorAt(1.0, QColor("#3f200b"))
        p.fillRect(QRectF(cx - radius, cy, radius * 2, radius), ground_grad)

        # Ровная линия горизонта и статичная шкала тангажа (±10°, ±20°).
        p.setPen(QPen(QColor("#f8fafc"), 2.2))
        p.drawLine(QPointF(cx - radius, cy), QPointF(cx + radius, cy))
        pitch_font = QFont(self._config["fonts"]["mono_family"], max(8, hud_size - 3), QFont.Weight.Bold)
        p.setFont(pitch_font)
        step_px = radius * 0.24
        for idx, deg in ((-2, "20"), (-1, "10"), (1, "10"), (2, "20")):
            ly = cy + idx * step_px
            half_w = radius * (0.28 if abs(idx) == 2 else 0.16)
            p.setPen(QPen(QColor("#f1f5f9"), 1.6))
            p.drawLine(QPointF(cx - half_w, ly), QPointF(cx + half_w, ly))
            p.drawText(QRectF(cx + half_w + 4, ly - 8, 28, 16), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, deg)
            p.drawText(QRectF(cx - half_w - 32, ly - 8, 28, 16), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, deg)

        # Статичная дуга шкалы крена в верхней части циферблата.
        p.save()
        p.translate(cx, cy)
        for angle_deg in (-60, -45, -30, -20, -10, 0, 10, 20, 30, 45, 60):
            p.save()
            p.rotate(angle_deg)
            tick_len = 11.0 if angle_deg in (-60, -30, 0, 30, 60) else 6.0
            p.setPen(QPen(QColor("#f8fafc"), 2.0 if angle_deg == 0 else 1.4))
            p.drawLine(QPointF(0.0, -radius + 3.0), QPointF(0.0, -radius + 3.0 + tick_len))
            p.restore()
        p.restore()

        # Неподвижный центральный силуэт самолётика (золотисто-жёлтый с тёмным контуром).
        wing_poly = QPolygonF([
            QPointF(cx - radius * 0.42, cy - 2.0),
            QPointF(cx - radius * 0.14, cy - 2.0),
            QPointF(cx - radius * 0.08, cy + 9.0),
            QPointF(cx, cy + 1.0),
            QPointF(cx + radius * 0.08, cy + 9.0),
            QPointF(cx + radius * 0.14, cy - 2.0),
            QPointF(cx + radius * 0.42, cy - 2.0),
        ])
        p.setPen(QPen(QColor("#0f172a"), 5.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.drawPolyline(wing_poly)
        p.setPen(QPen(QColor("#facc15"), 2.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.drawPolyline(wing_poly)
        p.setBrush(QColor("#facc15"))
        p.setPen(QPen(QColor("#0f172a"), 1.5))
        p.drawEllipse(QPointF(cx, cy), 4.0, 4.0)
        p.restore()

        # Внешнее металлическое кольцо прибора.
        p.setPen(QPen(QColor("#94a3b8"), 2.5))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(cx, cy), radius, radius)

        # Компактная подпись статуса под циферблатом.
        sub_font = QFont(self._config["fonts"]["ui_family"], max(9, hud_size - 1))
        p.setFont(sub_font)
        p.setPen(QColor(c["text_secondary"]))
        status_note = str(vcfg["default_stream_label"]) if not self._online else "В сети · ожидание видео H.264"
        sub_y = min(h - 46.0, cy + bezel_r + 12.0)
        p.drawText(
            QRectF(0, sub_y, w, 24),
            Qt.AlignmentFlag.AlignCenter,
            f"АВИАГОРИЗОНТ · {vcfg['placeholder_title']} ({status_note})",
        )

    def _draw_hud(
        self,
        p: QPainter,
        rect: Any,
        c: dict[str, str],
        hud_items: dict[str, Any],
        hud_size: int,
        opacity: float,
        show_hud_horizon: bool = True,
    ) -> None:
        """Рисует накладываемые элементы авиационного HUD поверх кадра."""
        p.save()
        p.setOpacity(max(0.15, min(1.0, opacity)))
        fg = QColor(c["hud_fg"])
        accent = QColor(c["hud_accent"])
        bg = QColor(c["hud_bg"][:7]) if len(c["hud_bg"]) >= 7 else QColor(11, 15, 20)
        bg.setAlpha(175)
        font = QFont(self._config["fonts"]["mono_family"], hud_size, QFont.Weight.DemiBold)
        p.setFont(font)

        tlm = self._telemetry
        w, h = rect.width(), rect.height()
        pad = 12

        def draw_badge(x: int, y: int, text: str, text_color: QColor | None = None) -> int:
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(text) + 14
            th = fm.height() + 8
            p.fillRect(QRectF(x, y, tw, th), bg)
            p.setPen(text_color or fg)
            p.drawText(QRectF(x, y, tw, th), Qt.AlignmentFlag.AlignCenter, text)
            return tw + 6

        # Верхняя лента: режим, курс, ARM/DISARM, REC.
        lx = pad
        if hud_items.get("mode"):
            lx += draw_badge(lx, pad, self._mode_label, accent)
        if hud_items.get("arm_state"):
            arm_txt = "ARMED" if self._armed else "DISARMED"
            arm_col = QColor(c["hud_danger"] if self._armed else c["hud_ok"])
            lx += draw_badge(lx, pad, arm_txt, arm_col)
        if hud_items.get("rec_indicator") and self._recording:
            draw_badge(lx, pad, "● REC", QColor(c["hud_danger"]))

        # Правый верхний угол: курс и батарея.
        rx_text = []
        if hud_items.get("heading"):
            yaw_deg = (tlm.yaw_cd / 100.0) if tlm else None
            rx_text.append(f"HDG {yaw_deg:05.1f}°" if yaw_deg is not None else "HDG ---")
        if hud_items.get("battery"):
            batt_v = (tlm.batt_mv / 1000.0) if tlm else None
            rx_text.append(f"{batt_v:.1f}V" if batt_v is not None else "--.-V")
        if rx_text:
            label = "  |  ".join(rx_text)
            tw = p.fontMetrics().horizontalAdvance(label) + 14
            draw_badge(w - pad - tw, pad, label, fg)

        # Линия искусственного горизонта по roll/pitch (поверх живого видеокадра).
        if hud_items.get("horizon") and show_hud_horizon:
            roll = (tlm.roll_cd / 100.0) if tlm else 0.0
            pitch = (tlm.pitch_cd / 100.0) if tlm else 0.0
            p.save()
            p.translate(w / 2.0, h / 2.0)
            p.rotate(-roll)
            dy = max(-h * 0.25, min(h * 0.25, pitch * 2.2))
            p.setPen(QPen(accent, 1.8))
            p.drawLine(QPointF(-85, dy), QPointF(-24, dy))
            p.drawLine(QPointF(24, dy), QPointF(85, dy))
            p.restore()

        # Нижняя лента: высота и источник ввода.
        by = h - pad - (p.fontMetrics().height() + 8)
        if hud_items.get("altitude"):
            alt_m = (tlm.alt_cm / 100.0) if tlm else None
            alt_txt = f"ALT {alt_m:.2f} м" if alt_m is not None else "ALT --.-- м"
            draw_badge(pad, by, alt_txt, fg)
        if hud_items.get("input_source"):
            src_txt = f"Ввод: {self._source_label}"
            tw = p.fontMetrics().horizontalAdvance(src_txt) + 14
            draw_badge(w - pad - tw, by, src_txt, accent)
        p.restore()


class TerminalWidget(QFrame):
    """Панель встроенного терминала логов с фильтром уровней и очисткой."""

    LEVEL_RANK = {"INFO": 0, "OK": 1, "WARN": 2, "ERR": 3}

    def __init__(
        self,
        config: dict[str, Any],
        parent: QWidget | None = None,
        echo_stdout: bool | None = None,
        mirror_log_path: Path | None = None,
    ) -> None:
        """Создаёт панель лога согласно секции `terminal` из `config`."""
        super().__init__(parent)
        self.setObjectName("TerminalFrame")
        self._config = config
        self._entries: list[tuple[str, str, str]] = []
        is_offscreen = os.environ.get("QT_QPA_PLATFORM", "") == "offscreen"
        self._echo_stdout = (not is_offscreen) if echo_stdout is None else bool(echo_stdout)
        if mirror_log_path is not None:
            self._mirror_log_path: Path | None = mirror_log_path
        elif self._echo_stdout and os.environ.get("AIVM_PILOT_TEE") != "1":
            self._mirror_log_path = Path(__file__).resolve().parent.parent / "logs" / "pilot_gui.log"
        else:
            self._mirror_log_path = None
        self._build_ui()

    def _build_ui(self) -> None:
        """Строит панель инструментов и текстовое поле лога."""
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 4, 6, 6)
        root.setSpacing(4)

        self._toolbar = QWidget()
        tb = QHBoxLayout(self._toolbar)
        tb.setContentsMargins(0, 0, 0, 0)
        tb.setSpacing(6)
        tb.addWidget(QLabel("Терминал / Журнал"))
        tb.addStretch(1)
        self._filter_combo = QComboBox()
        self._filter_combo.addItems(["ALL", "INFO", "OK", "WARN", "ERR"])
        default_flt = str(self._config["terminal"].get("default_level_filter", "ALL"))
        idx = self._filter_combo.findText(default_flt)
        self._filter_combo.setCurrentIndex(max(0, idx))
        self._filter_combo.currentTextChanged.connect(self._render_all)
        tb.addWidget(self._filter_combo)
        self._clear_btn = QPushButton("Очистить")
        self._clear_btn.clicked.connect(self.clear)
        tb.addWidget(self._clear_btn)
        self._toolbar.setVisible(bool(self._config["terminal"].get("show_toolbar", True)))
        root.addWidget(self._toolbar)

        self._view = QPlainTextEdit()
        self._view.setObjectName("TerminalView")
        self._view.setReadOnly(True)
        self._view.setMaximumBlockCount(int(self._config["terminal"].get("max_lines", 400)))
        root.addWidget(self._view)

    def apply_config(self, config: dict[str, Any]) -> None:
        """Обновляет параметры терминала после сохранения настроек."""
        self._config = config
        tcfg = config["terminal"]
        self._toolbar.setVisible(bool(tcfg.get("show_toolbar", True)))
        self._view.setMaximumBlockCount(int(tcfg.get("max_lines", 400)))
        self.setVisible(bool(tcfg.get("visible", True)))
        self._render_all()

    def log(self, level: str, message: str) -> None:
        """Добавляет запись в журнал с учётом фильтра и автопрокрутки."""
        lvl = level.upper() if level.upper() in self.LEVEL_RANK else "INFO"
        tcfg = self._config["terminal"]
        fmt = str(tcfg.get("timestamp_format", "%H:%M:%S"))
        ts = datetime.datetime.now().strftime(fmt)
        self._entries.append((ts, lvl, str(message)))
        max_lines = int(tcfg.get("max_lines", 400))
        if len(self._entries) > max_lines:
            self._entries = self._entries[-max_lines:]
        line = self._format_line(ts, lvl, str(message))
        if self._echo_stdout:
            print(line, flush=True)
        if self._mirror_log_path is not None:
            try:
                self._mirror_log_path.parent.mkdir(parents=True, exist_ok=True)
                with self._mirror_log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass
        if self._matches_filter(lvl):
            self._view.appendPlainText(line)
            if tcfg.get("auto_scroll", True):
                sb = self._view.verticalScrollBar()
                sb.setValue(sb.maximum())

    def clear(self) -> None:
        """Очищает буфер и поле журнала."""
        self._entries.clear()
        self._view.clear()

    def _matches_filter(self, level: str) -> bool:
        """Проверяет, проходит ли уровень сообщения через текущий фильтр."""
        selected = self._filter_combo.currentText()
        if selected == "ALL":
            return True
        return level == selected

    def _format_line(self, ts: str, level: str, message: str) -> str:
        """Форматирует одну строку журнала согласно настройкам."""
        tcfg = self._config["terminal"]
        parts: list[str] = []
        if tcfg.get("show_timestamps", True):
            parts.append(f"[{ts}]")
        if tcfg.get("show_level", True):
            parts.append(f"[{level}]")
        parts.append(message)
        return " ".join(parts)

    def _render_all(self) -> None:
        """Перерисовывает журнал целиком при смене фильтра."""
        self._view.clear()
        for ts, lvl, msg in self._entries:
            if self._matches_filter(lvl):
                self._view.appendPlainText(self._format_line(ts, lvl, msg))


class SettingsDialog(QDialog):
    """Окно редактирования настроек интерфейса, темы и канала связи."""

    def __init__(self, config: dict[str, Any], config_path: Path | None, parent: QWidget | None = None) -> None:
        """Создаёт диалог настроек на основе глубокой копии `config`."""
        super().__init__(parent)
        self.setWindowTitle("Настройки — Маша Т16")
        self.setMinimumWidth(460)
        self._config_path = config_path
        import copy
        self._cfg = copy.deepcopy(config)
        self._build_ui()

    def _build_ui(self) -> None:
        """Собирает вкладки «Общее», «Сеть» и «Видео / Терминал»."""
        root = QVBoxLayout(self)
        tabs = QTabWidget()

        # Вкладка «Общее»
        tab_gen = QWidget()
        fg = QFormLayout(tab_gen)
        self._title_edit = QLineEdit(str(self._cfg["app"]["title"]))
        self._sub_edit = QLineEdit(str(self._cfg["app"]["subtitle"]))
        self._theme_combo = QComboBox()
        for tkey, tval in self._cfg["themes"].items():
            self._theme_combo.addItem(f"{tval.get('label', tkey)} ({tkey})", tkey)
        idx = self._theme_combo.findData(self._cfg["active_theme"])
        self._theme_combo.setCurrentIndex(max(0, idx))
        self._cols_spin = QSpinBox()
        self._cols_spin.setRange(1, 4)
        self._cols_spin.setValue(int(self._cfg["controls"]["columns"]))
        fg.addRow("Название пульта:", self._title_edit)
        fg.addRow("Подзаголовок:", self._sub_edit)
        fg.addRow("Тема оформления:", self._theme_combo)
        fg.addRow("Колонок кнопок:", self._cols_spin)
        tabs.addTab(tab_gen, "Общее")

        # Вкладка «Сеть»
        tab_net = QWidget()
        fn = QFormLayout(tab_net)
        net = self._cfg["network"]
        self._host_edit = QLineEdit(str(net["target_host"]))
        self._port_spin = QSpinBox()
        self._port_spin.setRange(1, 65535)
        self._port_spin.setValue(int(net["target_port"]))
        self._local_port_spin = QSpinBox()
        self._local_port_spin.setRange(0, 65535)
        self._local_port_spin.setValue(int(net["local_port"]))
        self._rate_spin = QDoubleSpinBox()
        self._rate_spin.setRange(1.0, 100.0)
        self._rate_spin.setValue(float(net["rate_hz"]))
        self._stale_spin = QSpinBox()
        self._stale_spin.setRange(100, 10000)
        self._stale_spin.setValue(int(net["stale_ms"]))
        fn.addRow("Адрес борта (WG):", self._host_edit)
        fn.addRow("UDP-порт борта:", self._port_spin)
        fn.addRow("Локальный UDP-порт:", self._local_port_spin)
        fn.addRow("Частота отправки, Гц:", self._rate_spin)
        fn.addRow("Таймаут связи, мс:", self._stale_spin)
        tabs.addTab(tab_net, "Сеть")

        # Вкладка «Видео / Терминал»
        tab_vt = QWidget()
        fv = QFormLayout(tab_vt)
        self._auto_vid_combo = QComboBox()
        for code, title in (
            ("ppp", "PPP (320×240 · 5 fps · 32 кбит/с)"),
            ("lte", "LTE (320×240 · 15 fps · 240 кбит/с)"),
            ("hd", "HD (640×480 · 15 fps · 600 кбит/с)"),
            ("off", "Выключено (запуск вручную)"),
        ):
            self._auto_vid_combo.addItem(title, code)
        cur_auto = str(self._cfg["video"].get("auto_start_profile", "off"))
        self._auto_vid_combo.setCurrentIndex(max(0, self._auto_vid_combo.findData(cur_auto)))
        self._hud_chk = QCheckBox("Показывать HUD поверх видео")
        self._hud_chk.setChecked(bool(self._cfg["video"]["hud_enabled"]))
        self._grid_chk = QCheckBox("Показывать сетку прицела")
        self._grid_chk.setChecked(bool(self._cfg["video"]["show_grid"]))
        self._term_chk = QCheckBox("Показывать нижний терминал")
        self._term_chk.setChecked(bool(self._cfg["terminal"]["visible"]))
        self._save_disk_chk = QCheckBox("Сохранить изменения в ui_config.json")
        self._save_disk_chk.setChecked(self._config_path is not None)
        fv.addRow("Видео при подключении:", self._auto_vid_combo)
        fv.addRow(self._hud_chk)
        fv.addRow(self._grid_chk)
        fv.addRow(self._term_chk)
        fv.addRow(self._save_disk_chk)
        tabs.addTab(tab_vt, "Видео / Терминал")

        root.addWidget(tabs)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _on_accept(self) -> None:
        """Проверяет поля, обновляет словарь настроек и при флаге сохраняет на диск."""
        self._cfg["app"]["title"] = self._title_edit.text().strip() or "Маша Т16"
        self._cfg["app"]["subtitle"] = self._sub_edit.text().strip()
        self._cfg["active_theme"] = str(self._theme_combo.currentData())
        self._cfg["controls"]["columns"] = int(self._cols_spin.value())
        net = self._cfg["network"]
        net["target_host"] = self._host_edit.text().strip()
        net["target_port"] = int(self._port_spin.value())
        net["local_port"] = int(self._local_port_spin.value())
        net["rate_hz"] = float(self._rate_spin.value())
        net["stale_ms"] = int(self._stale_spin.value())
        self._cfg["video"]["auto_start_profile"] = str(self._auto_vid_combo.currentData())
        self._cfg["video"]["hud_enabled"] = self._hud_chk.isChecked()
        self._cfg["video"]["show_grid"] = self._grid_chk.isChecked()
        self._cfg["terminal"]["visible"] = self._term_chk.isChecked()
        try:
            validate_ui_config(self._cfg)
            if self._save_disk_chk.isChecked() and self._config_path is not None:
                save_ui_config(self._cfg, self._config_path)
        except (UiConfigError, OSError) as exc:
            QMessageBox.critical(self, "Ошибка настроек", f"Не удалось применить настройки:\n{exc}")
            return
        self.accept()

    def result_config(self) -> dict[str, Any]:
        """Возвращает проверенную конфигурацию после нажатия «Сохранить»."""
        return self._cfg


class PilotMainWindow(QMainWindow):
    """Главное окно пульта «Маша Т16» с безопасным ручным подключением."""

    def __init__(
        self,
        config: dict[str, Any],
        config_path: Path | None = None,
        source: str | None = None,
        device_index: int = 0,
        target_host: str | None = None,
        target_port: int | None = None,
        local_port: int | None = None,
        auto_connect: bool = False,
    ) -> None:
        """Инициализирует окно без автоподключения к борту по умолчанию."""
        super().__init__()
        self._config = config
        self._config_path = config_path
        self._device_index = device_index
        self._override_host = target_host
        self._override_port = target_port
        self._override_local_port = local_port

        self._session: GroundSession | None = None
        self._video_rx: UdpVideoReceiver | None = None
        self._last_frame_seq: int = 0
        self._inputs = None
        self._kb_adapter: KeyboardAdapter | None = None
        self._recording = False
        self._esp_led_state = "off"
        self._video_profile = "off"
        self._video_running = False
        self._video_status_queried = False
        self._video_auto_start_pending = False
        self._rx_log_queue: deque[tuple[str, str]] = deque(maxlen=64)
        self._arm_confirm_until = 0.0
        self._active_mode_id = MODE_STABILIZE
        self._button_widgets: dict[str, QPushButton] = {}
        self._button_defs: dict[str, dict[str, Any]] = {}
        self._shortcuts: list[QShortcut] = []
        self._status_labels: dict[str, QLabel] = {}
        self._test_dialog: TestBenchDialog | None = None
        self._init_input(source or str(config["input"]["default_source"]))

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._on_tick)

        self._build_layout()
        self._apply_theme_and_geometry(initial=True)
        self._rebuild_controls()
        self._rebuild_status_bar()
        self._update_connection_ui()
        self._terminal.log(
            "INFO",
            f"Запущен интерфейс {config['app']['title']} {config['app']['version']} (без автоподключения).",
        )
        if auto_connect:
            self.toggle_connection()

    def _init_input(self, source: str) -> None:
        """Создаёт менеджер ввода; при ошибке устройства безопасно падает на клавиатуру."""
        try:
            self._inputs = build_input_manager(source=source, device_index=self._device_index)
        except Exception as exc:
            self._inputs = build_input_manager(source="keyboard", device_index=0)
            print(f"[pilot_gui] Fallback на keyboard: {exc}", file=sys.stderr)
        adapters = getattr(self._inputs, "_adapters", {})
        kb = adapters.get("keyboard")
        self._kb_adapter = kb if isinstance(kb, KeyboardAdapter) else None

    def _build_layout(self) -> None:
        """Создаёт базовый каркас: шапка, сплиттер (видео+кнопки / терминал), статус-бар."""
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # Шапка окна
        self._header = QFrame()
        self._header.setObjectName("HeaderBar")
        hl = QHBoxLayout(self._header)
        hl.setContentsMargins(10, 6, 10, 6)
        hl.setSpacing(10)
        self._logo = QuadLogoWidget(36, get_active_colors(self._config)["accent"])
        hl.addWidget(self._logo)
        title_box = QVBoxLayout()
        title_box.setSpacing(0)
        self._title_lbl = QLabel()
        self._sub_lbl = QLabel()
        self._sub_lbl.setObjectName("MutedLabel")
        title_box.addWidget(self._title_lbl)
        title_box.addWidget(self._sub_lbl)
        hl.addLayout(title_box)
        hl.addStretch(1)
        self._conn_btn = QPushButton()
        self._conn_btn.setMinimumHeight(34)
        self._conn_btn.clicked.connect(self.toggle_connection)
        hl.addWidget(self._conn_btn)
        root.addWidget(self._header)

        # Вертикальный сплиттер: верхняя рабочая область + нижний терминал
        self._vsplit = QSplitter(Qt.Orientation.Vertical)
        top_box = QWidget()
        top_layout = QHBoxLayout(top_box)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(6)

        self._video_widget = VideoHudWidget(self._config)
        self._controls_frame = QFrame()
        self._controls_frame.setObjectName("ControlsPanel")
        self._controls_outer = QVBoxLayout(self._controls_frame)
        self._controls_outer.setContentsMargins(8, 8, 8, 8)
        self._controls_outer.setSpacing(6)

        # Кнопка E-STOP вверху правой панели (при включении в конфиге)
        self._estop_btn = QPushButton()
        self._estop_btn.setObjectName("EstopButton")
        self._estop_btn.setMinimumHeight(40)
        self._estop_btn.clicked.connect(self._on_estop)
        self._controls_outer.addWidget(self._estop_btn)

        self._controls_scroll = QScrollArea()
        self._controls_scroll.setWidgetResizable(True)
        self._controls_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._controls_inner = QWidget()
        self._controls_inner_layout = QVBoxLayout(self._controls_inner)
        self._controls_inner_layout.setContentsMargins(0, 0, 0, 0)
        self._controls_inner_layout.setSpacing(6)
        self._controls_scroll.setWidget(self._controls_inner)
        self._controls_outer.addWidget(self._controls_scroll, 1)

        top_layout.addWidget(self._video_widget, int(self._config["window"]["video_stretch"]))
        top_layout.addWidget(self._controls_frame, int(self._config["window"]["controls_stretch"]))
        self._vsplit.addWidget(top_box)

        self._terminal = TerminalWidget(self._config)
        self._vsplit.addWidget(self._terminal)
        root.addWidget(self._vsplit, 1)

        # Строка состояния
        self._status_frame = QFrame()
        self._status_frame.setObjectName("StatusBarFrame")
        self._status_layout = QHBoxLayout(self._status_frame)
        self._status_layout.setContentsMargins(10, 4, 10, 4)
        self._status_layout.setSpacing(12)
        root.addWidget(self._status_frame)

    def _apply_theme_and_geometry(self, initial: bool = False) -> None:
        """Применяет тему QSS, заголовки, логотип, размеры окна и терминала."""
        cfg = self._config
        c = get_active_colors(cfg)
        self.setStyleSheet(build_stylesheet(cfg))
        app_cfg = cfg["app"]
        self.setWindowTitle(f"{app_cfg['title']} {app_cfg['version']}")
        self._title_lbl.setText(f"{app_cfg['title']}  {app_cfg['version']}")
        tfont = QFont(cfg["fonts"]["ui_family"], int(cfg["fonts"]["title_size"]), QFont.Weight.Bold)
        self._title_lbl.setFont(tfont)
        self._sub_lbl.setText(str(app_cfg["subtitle"]))
        logo_cfg = app_cfg["logo"]
        self._logo.setVisible(bool(logo_cfg["visible"]))
        logo_color = c.get(str(logo_cfg.get("color_role", "accent")), c["accent"])
        self._logo.apply_style(int(logo_cfg["size_px"]), logo_color)

        wcfg = cfg["window"]
        self.setMinimumSize(int(wcfg["min_width"]), int(wcfg["min_height"]))
        if initial:
            self.resize(int(wcfg["width"]), int(wcfg["height"]))
            if wcfg.get("fullscreen_on_start"):
                self.showFullScreen()
        term_h = int(wcfg["terminal_height"])
        self._terminal.setVisible(bool(cfg["terminal"]["visible"]))
        if initial:
            self._vsplit.setSizes([max(300, int(wcfg["height"]) - term_h - 110), term_h])
        self._video_widget.apply_config(cfg)
        self._video_widget.set_hud_enabled(bool(cfg["video"]["hud_enabled"]))
        self._terminal.apply_config(cfg)

    def _clear_layout(self, layout: Any) -> None:
        """Аккуратно удаляет все дочерние виджеты и вложенные компоновки."""
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())

    def _rebuild_controls(self) -> None:
        """Пересобирает правую панель кнопок и горячие клавиши из `config['controls']`."""
        for sc in self._shortcuts:
            sc.setParent(None)
            sc.deleteLater()
        self._shortcuts.clear()
        self._button_widgets.clear()
        self._button_defs.clear()
        self._clear_layout(self._controls_inner_layout)

        ccfg = self._config["controls"]
        self._estop_btn.setVisible(bool(ccfg.get("show_estop_bar", True)))
        self._estop_btn.setText(str(ccfg.get("estop_label", "E-STOP")))
        estop_key = str(ccfg.get("estop_shortcut", "")).strip()
        if estop_key:
            sc = QShortcut(QKeySequence(estop_key), self)
            sc.activated.connect(self._on_estop)
            self._shortcuts.append(sc)

        cols = max(1, int(ccfg.get("columns", 2)))
        min_h = int(ccfg.get("button_min_height_px", 40))
        spacing = int(ccfg.get("button_spacing_px", 6))

        for grp in ccfg.get("groups", []):
            gid = str(grp["id"])
            box = QGroupBox(str(grp["label"]))
            grid = QGridLayout(box)
            grid.setSpacing(spacing)
            row = 0
            col = 0
            count_in_group = 0
            for bdef in ccfg.get("buttons", []):
                if str(bdef.get("group")) != gid or not bdef.get("visible", True):
                    continue
                bid = str(bdef["id"])
                btn = QPushButton(str(bdef["label"]))
                btn.setMinimumHeight(min_h)
                btn.setEnabled(bool(bdef.get("enabled", True)))
                btn.setToolTip(str(bdef.get("tooltip", "")))
                btn.setProperty("role", str(bdef.get("color_role", "default")))
                btn.clicked.connect(lambda _chk=False, b=bid: self._dispatch_button(b))
                span = max(1, min(cols, int(bdef.get("span", 1))))
                if col + span > cols:
                    row += 1
                    col = 0
                grid.addWidget(btn, row, col, 1, span)
                col += span
                if col >= cols:
                    row += 1
                    col = 0
                self._button_widgets[bid] = btn
                self._button_defs[bid] = bdef
                sc_str = str(bdef.get("shortcut", "")).strip()
                if sc_str:
                    sc = QShortcut(QKeySequence(sc_str), self)
                    sc.activated.connect(lambda b=bid: self._dispatch_button(b))
                    self._shortcuts.append(sc)
                count_in_group += 1
            if count_in_group > 0:
                self._controls_inner_layout.addWidget(box)
            else:
                box.deleteLater()
        self._controls_inner_layout.addStretch(1)
        self._refresh_button_states()

    def _rebuild_status_bar(self) -> None:
        """Создаёт элементы нижней строки состояния по `config['status_bar']`."""
        self._clear_layout(self._status_layout)
        self._status_labels.clear()
        scfg = self._config["status_bar"]
        self._status_frame.setVisible(bool(scfg.get("visible", True)))
        if scfg.get("show_channel_label", True):
            ch_lbl = QLabel(str(scfg.get("channel_label", "Канал")))
            ch_lbl.setObjectName("MutedLabel")
            self._status_layout.addWidget(ch_lbl)
        for item in scfg.get("items", []):
            if not item.get("visible", True):
                continue
            iid = str(item["id"])
            lbl = QLabel(f"{item['label']}: --")
            self._status_layout.addWidget(lbl)
            self._status_labels[iid] = lbl
        self._status_layout.addStretch(1)

    def _current_target(self) -> tuple[str, int, int, float]:
        """Возвращает `(host, port, local_port, rate_hz)` с учётом CLI-переопределений."""
        net = self._config["network"]
        host = self._override_host or str(net["target_host"])
        port = self._override_port if self._override_port is not None else int(net["target_port"])
        lport = self._override_local_port if self._override_local_port is not None else int(net["local_port"])
        rate = float(net["rate_hz"])
        return host, port, lport, rate

    def _is_armed(self) -> bool:
        """Проверяет флаг ARMED из последней телеметрии."""
        if self._session is None or self._session.metrics.last_tlm is None:
            return False
        return bool(self._session.metrics.last_tlm.flags & TLM_FLAG_ARMED)

    def _is_online(self) -> bool:
        """Возвращает True, если сессия активна и телеметрия не устарела."""
        if self._session is None or self._session.metrics.last_tlm is None:
            return False
        stale_ms = float(self._config["network"]["stale_ms"])
        age = self._session.metrics.tlm_age_ms()
        return age is not None and age <= stale_ms

    def toggle_connection(self) -> None:
        """Подключает или отключает UDP-сессию `GroundSession` вручную."""
        if self._session is not None:
            self._timer.stop()
            self._stop_video_rx()
            self._session.close()
            self._session = None
            self._arm_confirm_until = 0.0
            self._video_profile = "off"
            self._video_running = False
            self._video_status_queried = False
            self._video_auto_start_pending = False
            self._esp_led_state = "off"
            self._terminal.log("INFO", "Канал отключён оператором.")
            self._update_connection_ui()
            self._update_status_bar()
            self._sync_test_bench_state()
            self._refresh_button_states()
            return

        host, port, lport, rate_hz = self._current_target()
        try:
            self._session = GroundSession(
                target_host=host,
                target_port=port,
                local_port=lport,
                inputs=self._inputs,
                rate_hz=rate_hz,
            )
        except Exception as exc:
            self._session = None
            self._terminal.log("ERR", f"Ошибка открытия UDP-сессии {host}:{port}: {exc}")
            QMessageBox.warning(self, "Ошибка подключения", f"Не удалось открыть канал {host}:{port}:\n{exc}")
            self._update_connection_ui()
            return

        self._start_video_rx()
        self._video_status_queried = False
        self._video_auto_start_pending = False
        interval_ms = max(10, int(round(1000.0 / max(1.0, rate_hz))))
        self._timer.start(interval_ms)
        vport = int(self._config["network"].get("video_port", 14610))
        self._terminal.log(
            "OK",
            f"Открыта UDP-сессия → {host}:{port} (порт {self._session.local_port}, {rate_hz:.1f} Гц) + видео UDP :{vport}.",
        )
        self._update_connection_ui()
        self._sync_test_bench_state()
        self._refresh_button_states()

    def _enqueue_video_log(self, level: str, text: str) -> None:
        """Потокобезопасно пересылает сообщения фонового приёмника видео в журнал GUI."""
        self._rx_log_queue.append((level, text))

    def _start_video_rx(self) -> None:
        """Запускает фоновый приёмник видеопотока на порту `network.video_port`."""
        self._stop_video_rx()
        vport = int(self._config["network"].get("video_port", 14610))
        self._last_frame_seq = 0
        self._video_rx = UdpVideoReceiver(port=vport, bind_host="0.0.0.0", on_log=self._enqueue_video_log)
        self._video_rx.start()

    def _stop_video_rx(self) -> None:
        """Останавливает фоновый приёмник видеопотока и очищает кадр."""
        if self._video_rx is not None:
            self._video_rx.stop()
            self._video_rx = None
        self._last_frame_seq = 0
        self._video_widget.clear_frame()

    def _update_connection_ui(self) -> None:
        """Обновляет вид кнопки подключения в шапке согласно состоянию связи."""
        c = get_active_colors(self._config)
        cb = self._config["connection_button"]
        host, port, _lport, _rate = self._current_target()
        addr = f" ({host}:{port})" if cb.get("show_address", True) else ""
        online = self._is_online()
        dot = "● " if cb.get("show_dot", True) else ""
        if self._session is None:
            text = f"{dot}{cb['offline_text']}{addr}"
            fg, bg, border = c["status_offline"], c["status_offline_bg"], c["status_offline"]
        elif online:
            text = f"{dot}{cb['online_text']}{addr}"
            fg, bg, border = c["status_online"], c["status_online_bg"], c["status_online"]
        else:
            text = f"{dot}Ожидание{addr}"
            fg, bg, border = c["arm_idle"], c["card_bg"], c["arm_idle"]
        self._conn_btn.setText(text)
        self._conn_btn.setStyleSheet(
            f"color: {fg}; background-color: {bg}; border: 1px solid {border}; font-weight: 700; padding: 4px 12px;"
        )

    def _refresh_button_states(self) -> None:
        """Обновляет подсветку активного режима, ARM-кнопки и блокировок при ARMED."""
        armed = self._is_armed()
        now = time.monotonic()
        for bid, btn in self._button_widgets.items():
            bdef = self._button_defs[bid]
            action = str(bdef.get("action", ""))
            locked = bool(bdef.get("lock_when_armed", False)) and armed
            btn.setEnabled(bool(bdef.get("enabled", True)) and not locked)
            if action == "set_mode":
                mid = MODE_NAME_TO_ID.get(str(bdef.get("param", "")), -1)
                btn.setProperty("active", "true" if mid == self._active_mode_id else "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)
            elif action == "arm_toggle":
                if armed:
                    btn.setText("DISARM")
                    btn.setProperty("role", "armed")
                elif now < self._arm_confirm_until:
                    btn.setText("ПОДТВЕРДИТЬ ARM")
                    btn.setProperty("role", "danger")
                else:
                    btn.setText(str(bdef["label"]))
                    btn.setProperty("role", str(bdef.get("color_role", "warn")))
                btn.style().unpolish(btn)
                btn.style().polish(btn)
            elif action == "video_ctrl" and str(bdef.get("param", "")) in ("", "cycle"):
                if self._video_running and self._video_profile != "off":
                    btn.setText(f"Видео: {self._video_profile.upper()} (ВКЛ)")
                    btn.setProperty("active", "true")
                else:
                    btn.setText("Видео: ВЫКЛ")
                    btn.setProperty("active", "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)
            elif action == "esp_led" and str(bdef.get("param", "")) in ("", "cycle"):
                if self._esp_led_state != "off":
                    btn.setText(f"Светофор: {self._esp_led_state.upper()}")
                    btn.setProperty("active", "true")
                else:
                    btn.setText(str(bdef["label"]))
                    btn.setProperty("active", "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)

    def _dispatch_button(self, bid: str) -> None:
        """Выполняет действие кнопки правой панели по её описанию из `ui_config.json`."""
        bdef = self._button_defs.get(bid)
        if not bdef:
            return
        action = str(bdef.get("action", ""))
        param = str(bdef.get("param", ""))
        if action == "arm_toggle":
            self._on_arm_toggle()
        elif action == "set_mode":
            self._on_set_mode(param)
        elif action == "cycle_input":
            self._on_cycle_input()
        elif action == "toggle_hud":
            self._video_widget.set_hud_enabled(not self._video_widget.hud_enabled())
            self._terminal.log("INFO", f"HUD {'включён' if self._video_widget.hud_enabled() else 'скрыт'}.")
        elif action == "toggle_record":
            self._recording = not self._recording
            self._terminal.log("INFO", f"Запись видео (заготовка): {'СТАРТ' if self._recording else 'СТОП'}.")
        elif action == "screenshot":
            self._save_screenshot()
        elif action == "video_ctrl":
            self._on_video_ctrl(param)
        elif action == "esp_led":
            self._on_esp_led(param)
        elif action == "reset_trim":
            if self._kb_adapter is not None:
                self._kb_adapter.reset()
            self._terminal.log("OK", "Программный ввод сброшен в нейтраль.")
        elif action == "open_settings":
            self._open_settings()
        elif action == "open_test":
            self._open_test_bench()
        elif action == "reserved":
            self._terminal.log("INFO", f"Резервный слот «{bdef['label']}» ({param}) пока не назначен.")
        else:
            self._terminal.log("WARN", f"Неизвестное действие кнопки: {action}")
        self._refresh_button_states()

    def _on_arm_toggle(self) -> None:
        """Двухшаговый запрос ARM (окно подтверждения 3 с) или немедленный DISARM."""
        if self._kb_adapter is None:
            self._terminal.log("WARN", "Команда ARM/DISARM через GUI доступна для keyboard-адаптера.")
            return
        if self._is_armed():
            self._kb_adapter.handle_key("x")
            self._arm_confirm_until = 0.0
            self._terminal.log("WARN", "Отправлен запрос DISARM.")
            return
        now = time.monotonic()
        if now < self._arm_confirm_until:
            self._arm_confirm_until = 0.0
            self._kb_adapter.handle_key("g")
            self._terminal.log("WARN", "Подтверждён запрос ARM (отправлена пара F→G в адаптер).")
        else:
            self._arm_confirm_until = now + 3.0
            self._kb_adapter.handle_key("f")
            self._terminal.log("WARN", "ARM взведён: подтвердите повторным нажатием в течение 3 с.")

    def _on_set_mode(self, mode_name: str) -> None:
        """Переключает целевой полётный режим (если известен его ID)."""
        mid = MODE_NAME_TO_ID.get(mode_name)
        if mid is None:
            self._terminal.log("WARN", f"Неизвестный режим полёта: {mode_name}")
            return
        self._active_mode_id = mid
        key_map = {MODE_STABILIZE: "1", MODE_ALT_HOLD: "2", MODE_GUIDED_NOGPS: "3", MODE_LAND: "4"}
        if self._kb_adapter is not None and mid in key_map:
            self._kb_adapter.handle_key(key_map[mid])
        self._terminal.log("INFO", f"Запрошен режим: {mode_name} ({mid}).")

    def _on_cycle_input(self) -> None:
        """Переключает активный источник ввода с блокировкой при ARMED."""
        if self._inputs is None:
            return
        sources = self._inputs.available_sources
        if not sources:
            self._terminal.log("WARN", "Нет доступных источников ввода.")
            return
        cur = self._inputs.active_source
        nxt = sources[(sources.index(cur) + 1) % len(sources)] if cur in sources else sources[0]
        try:
            self._inputs.switch_source(nxt, armed=self._is_armed(), allow_in_flight=False)
            self._terminal.log("OK", f"Источник ввода переключён: {cur} → {nxt}.")
        except InputError as exc:
            self._terminal.log("WARN", f"Переключение ввода заблокировано: {exc}")

    def _on_estop(self) -> None:
        """Аварийный стоп: немедленный сброс тяги/флаг ESTOP."""
        if self._kb_adapter is not None:
            self._kb_adapter.handle_key("space")
        self._arm_confirm_until = 0.0
        self._terminal.log("ERR", "АВАРИЙНЫЙ СТОП (E-STOP) активирован оператором!")

    def _on_video_ctrl(self, param: str) -> None:
        """Запускает, переключает профиль или останавливает передатчик видео на OPi5."""
        if self._session is None:
            self._terminal.log("WARN", "Видео OPi5: сначала подключитесь к борту.")
            return
        order = ["off", "ppp", "lte", "hd"]
        if param in ("", "cycle"):
            cur = self._video_profile if self._video_running and self._video_profile in order else "off"
            target = order[(order.index(cur) + 1) % len(order)]
        else:
            target = param
        try:
            self._session.send_video_ctrl(target)
        except Exception as exc:
            self._terminal.log("ERR", f"Видео OPi5: ошибка отправки команды ({exc}).")
            return
        if target != "status":
            self._video_profile = target
            self._video_auto_start_pending = False
        self._terminal.log("INFO", f"Видео БК: отправлен запрос «{target}»...")

    def _on_esp_led(self, param: str) -> None:
        """Отправляет реальную команду управления светофором ESP32 через OPi5."""
        if self._session is None:
            self._terminal.log("WARN", "Светофор ESP32: сначала подключитесь к борту.")
            return
        order = ["green", "yellow", "blue", "red", "test", "off"]
        if param in ("", "cycle"):
            cur = self._esp_led_state if self._esp_led_state in order else "off"
            target = order[(order.index(cur) + 1) % len(order)]
        else:
            target = param
        try:
            self._session.send_esp_led(target, duration_s=SVC_LED_DEFAULT_SEC, freq_hz=SVC_LED_DEFAULT_HZ)
        except Exception as exc:
            self._terminal.log("ERR", f"Светофор ESP32: ошибка отправки команды ({exc}).")
            return
        self._esp_led_state = target
        self._terminal.log("INFO", f"Светофор ESP32: отправлена команда «{target}»...")

    def _open_settings(self) -> None:
        """Открывает диалог настроек и применяет изменения без перезапуска."""
        dlg = SettingsDialog(self._config, self._config_path, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._config = dlg.result_config()
            self._apply_theme_and_geometry(initial=False)
            self._rebuild_controls()
            self._rebuild_status_bar()
            self._update_connection_ui()
            if self._test_dialog is not None:
                self._test_dialog.apply_theme(self._config)
            self._terminal.log("OK", "Настройки применены.")

    def _open_test_bench(self) -> None:
        """Открывает отдельное окно диагностики оборудования и теста двигателей."""
        if self._test_dialog is None:
            self._test_dialog = TestBenchDialog(
                config=self._config,
                on_diag_req=self._send_diag_request,
                on_motor_req=self._send_motor_test_request,
                on_motor_stop=self._send_motor_stop_request,
                parent=self,
            )
        self._sync_test_bench_state()
        self._test_dialog.show()
        self._test_dialog.raise_()
        self._test_dialog.activateWindow()

    def _sync_test_bench_state(self) -> None:
        """Передаёт окну ТЕСТ свежие флаги связи, FC и ARM."""
        if self._test_dialog is None:
            return
        tlm = self._session.metrics.last_tlm if self._session else None
        fc_ok = bool(tlm and (tlm.flags & TLM_FLAG_FC_OK))
        self._test_dialog.update_live_state(
            self._is_online(),
            fc_ok,
            self._is_armed(),
            session_open=(self._session is not None),
        )

    def _send_diag_request(self) -> bool:
        """Отправляет запрос диагностики датчиков на борт."""
        if self._session is None:
            return False
        self._session.send_diag_sensors()
        self._terminal.log("INFO", "ТЕСТ: отправлен запрос диагностики датчиков и оборудования.")
        return True

    def _send_motor_test_request(self, motor: int, pct: int, dur_s: float) -> bool:
        """Отправляет запрос ограниченного моторного теста (только при DISARM)."""
        if self._session is None or self._is_armed():
            return False
        self._session.send_motor_test(motor, pct, dur_s)
        self._terminal.log("WARN", f"ТЕСТ: запуск двигателя M{motor} ({pct}%, {dur_s:.1f} с).")
        return True

    def _send_motor_stop_request(self) -> bool:
        """Отправляет экстренную остановку моторного теста."""
        if self._session is None:
            return False
        self._session.send_motor_stop()
        self._terminal.log("WARN", "ТЕСТ: отправлена команда остановки моторов.")
        return True

    def _handle_service_response(self, resp: ServiceRespPacket) -> None:
        """Маршрутизирует ответ борта в окно ТЕСТ, кнопки и главный терминал."""
        if self._test_dialog is not None:
            self._test_dialog.apply_service_response(resp)
        lvl = "OK" if resp.status == SVC_STATUS_OK else ("ERR" if resp.status == SVC_STATUS_ERR else "WARN")
        if resp.cmd == SVC_CMD_DIAG_SENSORS:
            sens = resp.data.get("sens", {})
            self._terminal.log(lvl, f"ТЕСТ датчики: gyro={sens.get('gyro')} acc={sens.get('acc')} baro={sens.get('baro')} prearm={sens.get('prearm')}")
        elif resp.cmd in (SVC_CMD_MOTOR_TEST, SVC_CMD_MOTOR_STOP):
            self._terminal.log(lvl, f"ТЕСТ моторы: {resp.data.get('msg', resp.data)}")
        elif resp.cmd == SVC_CMD_VIDEO_CTRL:
            self._video_profile = str(resp.data.get("profile", self._video_profile))
            self._video_running = bool(resp.data.get("running", False))
            self._terminal.log(lvl, f"Видео БК: {resp.data.get('msg', resp.data)}")
            if self._video_auto_start_pending:
                self._video_auto_start_pending = False
                auto_prof = str(self._config["video"].get("auto_start_profile", "off"))
                if (not self._video_running) and auto_prof in ("ppp", "lte", "hd") and self._session is not None:
                    try:
                        self._session.send_video_ctrl(auto_prof)
                        self._video_profile = auto_prof
                        self._terminal.log("INFO", f"Видео БК: автозапуск «{auto_prof}» при подключении...")
                    except Exception as exc:
                        self._terminal.log("ERR", f"Видео БК: ошибка автозапуска ({exc}).")
            self._refresh_button_states()
        elif resp.cmd == SVC_CMD_ESP_LED:
            if "mode" in resp.data:
                self._esp_led_state = str(resp.data["mode"])
            self._terminal.log(lvl, f"Светофор ESP32: {resp.data.get('msg', resp.data)}")
            self._refresh_button_states()

    def _save_screenshot(self) -> None:
        """Сохраняет текущий видеокадр (или область видео) в PNG внутри `logs/screenshots/`."""
        shot_dir = Path(__file__).resolve().parent.parent / "logs" / "screenshots"
        shot_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = shot_dir / f"shot_{ts}.png"
        frame = self._video_widget.current_frame()
        if frame is not None and not frame.isNull():
            ok = frame.save(str(out_path))
        else:
            ok = self._video_widget.grab().save(str(out_path))
        if ok:
            self._terminal.log("OK", f"Скриншот сохранён: {out_path}")
        else:
            self._terminal.log("ERR", f"Не удалось сохранить скриншот: {out_path}")

    def _on_tick(self) -> None:
        """Периодический шаг UDP-сессии и обновление видео/HUD/статус-бара."""
        while self._rx_log_queue:
            lvl, msg = self._rx_log_queue.popleft()
            self._terminal.log(lvl, msg)
        if self._video_rx is not None:
            latest = self._video_rx.latest_frame()
            if latest is not None and latest[0] != self._last_frame_seq:
                self._last_frame_seq = latest[0]
                self._video_widget.set_frame(latest[1], latest[2], latest[3])
        if self._session is None:
            return
        try:
            self._session.step()
        except Exception as exc:
            self._terminal.log("ERR", f"Сбой шага сессии: {exc}")
            return
        tlm = self._session.metrics.last_tlm
        if tlm is not None and tlm.mode_id in MODE_NAMES:
            self._active_mode_id = tlm.mode_id
        if self._is_online() and not self._video_status_queried:
            self._video_status_queried = True
            self._video_auto_start_pending = True
            try:
                self._session.send_video_ctrl("status")
            except Exception:
                self._video_auto_start_pending = False
        self._video_widget.update_state(
            telemetry=tlm,
            mode_label=MODE_NAMES.get(self._active_mode_id, str(self._active_mode_id)),
            source_label=self._inputs.active_source if self._inputs else "none",
            armed=self._is_armed(),
            recording=self._recording,
            online=self._is_online(),
        )
        for resp in self._session.pop_service_responses():
            self._handle_service_response(resp)
        self._sync_test_bench_state()
        self._update_connection_ui()
        self._update_status_bar()
        self._refresh_button_states()

    def _update_status_bar(self) -> None:
        """Обновляет значения телеметрии и метрик связи в строке состояния."""
        tlm = self._session.metrics.last_tlm if self._session else None
        rtt = self._session.metrics.rtt_ms if self._session else None
        loss = self._session.tlm_loss_pct() if self._session else None
        items = {str(it["id"]): str(it["label"]) for it in self._config["status_bar"].get("items", [])}
        video_status = ("OK" if (tlm.flags & TLM_FLAG_VIDEO_OK) else "НЕТ") if tlm else "--"
        if self._video_rx is not None:
            rx_cnt, rx_age, _ = self._video_rx.stats()
            if rx_cnt > 0 and rx_age is not None and rx_age <= 2.5:
                video_status = f"OK ({rx_cnt})"
            elif rx_cnt > 0:
                video_status = "ПАУЗА"
            else:
                video_status = "ОЖИД."
        values: dict[str, str] = {
            "rtt": f"{rtt:.1f} мс" if rtt is not None else "--",
            "loss": f"{loss:.1f}%" if loss is not None else "--",
            "fc": ("OK" if (tlm.flags & TLM_FLAG_FC_OK) else "НЕТ") if tlm else "--",
            "battery": f"{tlm.batt_mv / 1000.0:.2f} В" if tlm else "--",
            "opi_temp": f"{tlm.opi_temp_c10 / 10.0:.1f} °C" if tlm else "--",
            "watchdog": ("СРАБ." if (tlm.flags & TLM_FLAG_WATCHDOG) else "OK") if tlm else "--",
            "video": video_status,
            "input": self._inputs.active_source if self._inputs else "--",
        }
        c = get_active_colors(self._config)
        for iid, lbl in self._status_labels.items():
            lbl.setText(f"{items.get(iid, iid)}: {values.get(iid, '--')}")
            if iid == "fc":
                if tlm is None:
                    lbl.setStyleSheet("")
                elif tlm.flags & TLM_FLAG_FC_OK:
                    lbl.setStyleSheet(f"color: {c['status_online']}; font-weight: 700;")
                else:
                    lbl.setStyleSheet(f"color: {c['status_offline']}; font-weight: 700;")

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """Передаёт нажатия клавиш управления клавиатурному адаптеру."""
        if self._kb_adapter is not None and not event.isAutoRepeat():
            qt_map = {
                Qt.Key.Key_Left: "left",
                Qt.Key.Key_Right: "right",
                Qt.Key.Key_Up: "up",
                Qt.Key.Key_Down: "down",
                Qt.Key.Key_Space: "space",
            }
            mapped = qt_map.get(event.key())
            if mapped is None:
                txt = event.text().lower()
                # Клавиши f/g (ARM) и x (DISARM) намеренно доступны и через кнопки.
                if txt in ("w", "s", "a", "d", "i", "k", "c"):
                    mapped = txt
            if mapped is not None:
                self._kb_adapter.handle_key(mapped)
        super().keyPressEvent(event)

    def closeEvent(self, event: Any) -> None:
        """Безопасно останавливает таймер, приём видео и закрывает UDP-сокет."""
        self._timer.stop()
        if self._test_dialog is not None:
            self._test_dialog.close()
        self._stop_video_rx()
        if self._session is not None:
            self._session.close()
            self._session = None
        super().closeEvent(event)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Разбирает аргументы командной строки графического пульта."""
    parser = argparse.ArgumentParser(description="Графический пульт пилота «Маша Т16» (PySide6)")
    parser.add_argument("--config", type=Path, default=None, help="Путь к ui_config.json")
    parser.add_argument("--source", type=str, default=None, help="Источник ввода: keyboard/gamepad/rc_usb")
    parser.add_argument("--device-index", type=int, default=0, help="Индекс HID-устройства")
    parser.add_argument("--host", type=str, default=None, help="Переопределить адрес борта")
    parser.add_argument("--port", type=int, default=None, help="Переопределить UDP-порт борта")
    parser.add_argument("--local-port", type=int, default=None, help="Переопределить локальный UDP-порт")
    parser.add_argument("--auto-connect", action="store_true", help="Подключиться сразу после запуска")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Точка входа графического пульта `python3 -m remote.pilot_gui`."""
    args = parse_args(argv)
    cfg_path = args.config or (Path(__file__).with_name("ui_config.json"))
    config = load_ui_config(cfg_path)
    app = QApplication.instance() or QApplication(sys.argv)
    win = PilotMainWindow(
        config=config,
        config_path=cfg_path,
        source=args.source,
        device_index=args.device_index,
        target_host=args.host,
        target_port=args.port,
        local_port=args.local_port,
        auto_connect=args.auto_connect,
    )
    win.show()
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
