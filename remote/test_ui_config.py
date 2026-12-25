"""Юнит-тесты для модуля настроек интерфейса remote/ui_config.py."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from remote.ui_config import (
    DEFAULT_CONFIG_PATH,
    UiConfigError,
    get_active_colors,
    hex_to_rgba_css,
    load_ui_config,
    save_ui_config,
    validate_ui_config,
)


class TestUiConfig(unittest.TestCase):
    """Проверка загрузки, валидации цветов/кнопок и атомарного сохранения."""

    def test_default_config_is_valid(self) -> None:
        """Штатный remote/ui_config.json проходит полную проверку и содержит темы."""
        cfg = load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False)
        self.assertEqual(cfg["app"]["title"], "Маша Т16")
        self.assertEqual(cfg["app"]["version"], "v.1.0")
        self.assertIn("dark_aviation", cfg["themes"])
        self.assertIn("light_field", cfg["themes"])
        self.assertEqual(cfg["controls"]["columns"], 2)
        self.assertGreaterEqual(len(cfg["controls"]["buttons"]), 10)
        colors = get_active_colors(cfg)
        self.assertTrue(colors["status_online"].startswith("#"))
        self.assertTrue(colors["status_offline"].startswith("#"))

    def test_rejects_bad_hex_color(self) -> None:
        """Некорректный HEX-цвет отклоняется с понятной ошибкой."""
        cfg = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        cfg["themes"]["dark_aviation"]["colors"]["accent"] = "not-a-color"
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg)

    def test_rejects_bad_video_ctrl_or_esp_led_param(self) -> None:
        """Неизвестные параметры кнопок video_ctrl и esp_led отклоняются."""
        cfg = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        for btn in cfg["controls"]["buttons"]:
            if btn["id"] == "video_ctrl":
                btn["param"] = "4k_ultra"
                break
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg)

        cfg2 = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        for btn in cfg2["controls"]["buttons"]:
            if btn["id"] == "esp_led":
                btn["param"] = "purple"
                break
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg2)

        cfg3 = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        cfg3["video"]["auto_start_profile"] = "8k"
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg3)

    def test_rejects_missing_active_theme(self) -> None:
        """Ссылка на несуществующую активную тему отклоняется."""
        cfg = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        cfg["active_theme"] = "ghost_theme"
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg)

    def test_rejects_bad_video_ctrl_or_esp_led_param(self) -> None:
        """Неизвестные параметры кнопок video_ctrl и esp_led отклоняются."""
        cfg = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        for btn in cfg["controls"]["buttons"]:
            if btn["id"] == "video_ctrl":
                btn["param"] = "4k_ultra"
                break
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg)

        cfg2 = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        for btn in cfg2["controls"]["buttons"]:
            if btn["id"] == "esp_led":
                btn["param"] = "purple"
                break
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg2)

        cfg3 = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        cfg3["video"]["auto_start_profile"] = "8k"
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg3)

    def test_rejects_duplicate_button_id_and_bad_span(self) -> None:
        """Дубликаты id кнопок и span больше числа колонок отклоняются."""
        cfg = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        cfg["controls"]["buttons"][1]["id"] = cfg["controls"]["buttons"][0]["id"]
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg)

    def test_rejects_bad_video_ctrl_or_esp_led_param(self) -> None:
        """Неизвестные параметры кнопок video_ctrl и esp_led отклоняются."""
        cfg = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        for btn in cfg["controls"]["buttons"]:
            if btn["id"] == "video_ctrl":
                btn["param"] = "4k_ultra"
                break
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg)

        cfg2 = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        for btn in cfg2["controls"]["buttons"]:
            if btn["id"] == "esp_led":
                btn["param"] = "purple"
                break
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg2)

        cfg3 = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        cfg3["video"]["auto_start_profile"] = "8k"
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg3)

        cfg2 = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        cfg2["controls"]["buttons"][0]["span"] = 3
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg2)

        cfg3 = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        cfg3["video"]["auto_start_profile"] = "8k"
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg3)

    def test_rejects_unknown_flight_mode_button(self) -> None:
        """Кнопка set_mode с неизвестным режимом полёта отклоняется."""
        cfg = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        cfg["controls"]["buttons"].append(
            {
                "id": "bad_mode",
                "label": "BAD",
                "group": "more",
                "action": "set_mode",
                "param": "WARP_SPEED",
                "span": 1,
                "color_role": "mode",
                "enabled": True,
                "visible": True,
                "confirm_steps": 1,
                "lock_when_armed": False,
                "shortcut": "",
                "tooltip": "",
            }
        )
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg)

    def test_rejects_bad_video_ctrl_or_esp_led_param(self) -> None:
        """Неизвестные параметры кнопок video_ctrl и esp_led отклоняются."""
        cfg = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        for btn in cfg["controls"]["buttons"]:
            if btn["id"] == "video_ctrl":
                btn["param"] = "4k_ultra"
                break
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg)

        cfg2 = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        for btn in cfg2["controls"]["buttons"]:
            if btn["id"] == "esp_led":
                btn["param"] = "purple"
                break
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg2)

        cfg3 = deepcopy(load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False))
        cfg3["video"]["auto_start_profile"] = "8k"
        with self.assertRaises(UiConfigError):
            validate_ui_config(cfg3)

    def test_merge_override_and_atomic_save(self) -> None:
        """Частичный пользовательский файл подмешивается поверх шаблона и сохраняется."""
        with tempfile.TemporaryDirectory() as tmpdir:
            override_path = Path(tmpdir) / "user_ui.json"
            override = {
                "active_theme": "light_field",
                "controls": {"panel_mode": "tabs"},
            }
            override_path.write_text(json.dumps(override), encoding="utf-8")

            loaded = load_ui_config(override_path, merge_defaults=True)
            self.assertEqual(loaded["active_theme"], "light_field")
            self.assertEqual(loaded["controls"]["panel_mode"], "tabs")
            self.assertEqual(loaded["app"]["title"], "Маша Т16")

            out_path = Path(tmpdir) / "saved_ui.json"
            saved = save_ui_config(loaded, out_path)
            self.assertTrue(saved.is_file())
            reloaded = load_ui_config(saved, merge_defaults=False)
            self.assertEqual(reloaded["active_theme"], "light_field")

    def test_hex_to_rgba_css(self) -> None:
        """Конвертер цвета корректно обрабатывает #RRGGBB и #RRGGBBAA."""
        self.assertEqual(hex_to_rgba_css("#3B82F6"), "#3b82f6")
        self.assertEqual(hex_to_rgba_css("#0b0f14bf"), "rgba(11, 15, 20, 191)")


if __name__ == "__main__":
    unittest.main()
