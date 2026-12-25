#!/usr/bin/env python3
"""Загрузчик, валидатор и менеджер настроек интерфейса «Маша Т16 v.1.0».

Хранит все параметры внешнего вида (цвета тем, шрифты, размеры панелей, HUD,
состав и порядок кнопок правой панели, терминал, строку доп. параметров, сеть и
пути к профилям ввода) в одном JSON-файле `remote/ui_config.json`.

Модуль намеренно не зависит от PySide6/Qt, чтобы его можно было проверять в
любой среде (`--selftest`, юнит-тесты, CLI).
"""

from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

# Разрешаем прямой запуск `python3 remote/ui_config.py`.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from remote.protocol import MODE_NAMES, SOURCE_IDS

# Путь к штатному файлу настроек интерфейса рядом с модулем.
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "ui_config.json"

# Поддерживаемая версия схемы файла настроек.
SUPPORTED_SCHEMA_VERSION = 1

# Регулярное выражение для HEX-цветов #RRGGBB и #RRGGBBAA.
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$")

# Обязательные ключи цветовой палитры темы.
REQUIRED_COLOR_KEYS = (
    "window_bg",
    "header_bg",
    "panel_bg",
    "video_bg",
    "terminal_bg",
    "status_bar_bg",
    "card_bg",
    "button_bg",
    "button_hover_bg",
    "button_active_bg",
    "border",
    "border_focus",
    "text_primary",
    "text_secondary",
    "text_muted",
    "text_on_accent",
    "accent",
    "status_online",
    "status_offline",
    "status_online_bg",
    "status_offline_bg",
    "arm_idle",
    "arm_armed",
    "estop_bg",
    "estop_fg",
    "estop_border",
    "hud_fg",
    "hud_bg",
    "hud_accent",
    "hud_ok",
    "hud_warn",
    "hud_danger",
    "log_info",
    "log_ok",
    "log_warn",
    "log_err",
    "log_time",
)

# Допустимые значения режимов правой панели кнопок.
VALID_PANEL_MODES = ("all", "tabs")

# Допустимые стили логотипа в шапке.
VALID_LOGO_STYLES = ("quad", "text_only", "badge")

# Допустимые цветовые роли кнопок управления.
VALID_BUTTON_COLOR_ROLES = ("default", "accent", "warn", "danger", "mode", "reserved")

# Допустимые действия кнопок управления (новые действия добавляются здесь).
VALID_BUTTON_ACTIONS = (
    "arm_toggle",
    "set_mode",
    "cycle_input",
    "toggle_hud",
    "toggle_record",
    "screenshot",
    "video_ctrl",
    "esp_led",
    "reset_trim",
    "open_settings",
    "open_test",
    "reserved",
    "command",
)

VALID_VIDEO_PARAMS = ("", "cycle", "off", "ppp", "lte", "hd", "status")
VALID_ESP_LED_PARAMS = ("", "cycle", "off", "green", "yellow", "blue", "red", "test")

# Допустимые фильтры уровня сообщений в терминале.
VALID_LOG_FILTERS = ("ALL", "INFO", "OK", "WARN", "ERR")

# Допустимые идентификаторы элементов нижней строки состояния.
VALID_STATUS_ITEM_IDS = ("rtt", "loss", "fc", "battery", "opi_temp", "watchdog", "video", "input")

# Допустимые профили автозапуска видео при подключении пульта.
VALID_AUTO_VIDEO_PROFILES = ("off", "ppp", "lte", "hd")

# Допустимые флаги элементов наложения HUD.
VALID_HUD_ITEM_KEYS = (
    "mode",
    "heading",
    "arm_state",
    "horizon",
    "altitude",
    "input_source",
    "battery",
    "rec_indicator",
)


class UiConfigError(ValueError):
    """Ошибка чтения, проверки или сохранения настроек интерфейса."""


def _require_dict(obj: Any, path: str) -> dict[str, Any]:
    """Проверяет, что значение является словарём (JSON-объектом)."""
    if not isinstance(obj, dict):
        raise UiConfigError(f"{path}: ожидается объект JSON")
    return obj


def _require_list(obj: Any, path: str) -> list[Any]:
    """Проверяет, что значение является списком (JSON-массивом)."""
    if not isinstance(obj, list):
        raise UiConfigError(f"{path}: ожидается массив JSON")
    return obj


def _require_str(obj: Any, path: str, allow_empty: bool = False) -> str:
    """Проверяет, что значение является строкой (при необходимости непустой)."""
    if not isinstance(obj, str):
        raise UiConfigError(f"{path}: ожидается строка")
    if not allow_empty and not obj.strip():
        raise UiConfigError(f"{path}: строка не должна быть пустой")
    return obj


def _require_bool(obj: Any, path: str) -> bool:
    """Проверяет, что значение является булевым флагом."""
    if not isinstance(obj, bool):
        raise UiConfigError(f"{path}: ожидается true или false")
    return obj


def _require_int_range(obj: Any, minimum: int, maximum: int, path: str) -> int:
    """Проверяет целое число в заданном диапазоне [minimum, maximum]."""
    if isinstance(obj, bool) or not isinstance(obj, int):
        raise UiConfigError(f"{path}: ожидается целое число")
    if obj < minimum or obj > maximum:
        raise UiConfigError(f"{path}: значение {obj} вне диапазона [{minimum}, {maximum}]")
    return obj


def _require_float_range(obj: Any, minimum: float, maximum: float, path: str) -> float:
    """Проверяет число (int/float) в заданном диапазоне [minimum, maximum]."""
    if isinstance(obj, bool) or not isinstance(obj, (int, float)):
        raise UiConfigError(f"{path}: ожидается число")
    value = float(obj)
    if value < minimum or value > maximum:
        raise UiConfigError(f"{path}: значение {value} вне диапазона [{minimum}, {maximum}]")
    return value


def _validate_hex_color(value: Any, path: str) -> str:
    """Проверяет цвет в формате #RRGGBB или #RRGGBBAA."""
    text = _require_str(value, path)
    if not _HEX_COLOR_RE.match(text):
        raise UiConfigError(f"{path}: неверный цвет {text!r} (ожидается #RRGGBB или #RRGGBBAA)")
    return text.lower()


def validate_ui_config(config: Any) -> dict[str, Any]:
    """Полностью проверяет структуру и значения словаря настроек интерфейса."""
    root = _require_dict(config, "root")

    # Проверка версии схемы файла настроек.
    schema_version = _require_int_range(root.get("schema_version"), 1, 100, "schema_version")
    if schema_version != SUPPORTED_SCHEMA_VERSION:
        raise UiConfigError(
            f"schema_version={schema_version} не поддерживается "
            f"(ожидается {SUPPORTED_SCHEMA_VERSION})"
        )

    # Шапка и логотип.
    app = _require_dict(root.get("app"), "app")
    _require_str(app.get("title"), "app.title")
    _require_str(app.get("version"), "app.version")
    _require_str(app.get("subtitle"), "app.subtitle", allow_empty=True)
    logo = _require_dict(app.get("logo"), "app.logo")
    _require_bool(logo.get("visible"), "app.logo.visible")
    logo_style = _require_str(logo.get("style"), "app.logo.style")
    if logo_style not in VALID_LOGO_STYLES:
        raise UiConfigError(f"app.logo.style={logo_style!r} не входит в {VALID_LOGO_STYLES}")
    _require_int_range(logo.get("size_px"), 16, 96, "app.logo.size_px")
    _require_str(logo.get("color_role"), "app.logo.color_role")

    # Геометрия окна и пропорции секторов.
    win = _require_dict(root.get("window"), "window")
    min_w = _require_int_range(win.get("min_width"), 640, 3840, "window.min_width")
    min_h = _require_int_range(win.get("min_height"), 480, 2160, "window.min_height")
    _require_int_range(win.get("width"), min_w, 7680, "window.width")
    _require_int_range(win.get("height"), min_h, 4320, "window.height")
    _require_int_range(win.get("video_stretch"), 1, 10, "window.video_stretch")
    _require_int_range(win.get("controls_stretch"), 1, 10, "window.controls_stretch")
    _require_int_range(win.get("terminal_height"), 60, 600, "window.terminal_height")
    _require_bool(win.get("terminal_resizable"), "window.terminal_resizable")
    _require_bool(win.get("fullscreen_on_start"), "window.fullscreen_on_start")
    _require_bool(win.get("remember_geometry"), "window.remember_geometry")

    # Шрифты.
    fonts = _require_dict(root.get("fonts"), "fonts")
    _require_str(fonts.get("ui_family"), "fonts.ui_family")
    _require_str(fonts.get("mono_family"), "fonts.mono_family")
    for key in ("title_size", "ui_size", "button_size", "mono_size", "hud_size"):
        _require_int_range(fonts.get(key), 7, 36, f"fonts.{key}")

    # Темы и проверка всех HEX-цветов.
    themes = _require_dict(root.get("themes"), "themes")
    if not themes:
        raise UiConfigError("themes: должна быть хотя бы одна тема оформления")
    active_theme = _require_str(root.get("active_theme"), "active_theme")
    if active_theme not in themes:
        raise UiConfigError(f"active_theme={active_theme!r} отсутствует в themes")
    for theme_name, theme_data in themes.items():
        theme_obj = _require_dict(theme_data, f"themes.{theme_name}")
        _require_str(theme_obj.get("label"), f"themes.{theme_name}.label")
        colors = _require_dict(theme_obj.get("colors"), f"themes.{theme_name}.colors")
        for color_key in REQUIRED_COLOR_KEYS:
            if color_key not in colors:
                raise UiConfigError(f"themes.{theme_name}.colors.{color_key}: отсутствует цвет")
            _validate_hex_color(colors[color_key], f"themes.{theme_name}.colors.{color_key}")
        # Дополнительные пользовательские цвета тоже проверяем на формат.
        for color_key, color_val in colors.items():
            _validate_hex_color(color_val, f"themes.{theme_name}.colors.{color_key}")

    # Кнопка состояния связи в шапке.
    conn_btn = _require_dict(root.get("connection_button"), "connection_button")
    _require_str(conn_btn.get("online_text"), "connection_button.online_text")
    _require_str(conn_btn.get("offline_text"), "connection_button.offline_text")
    _require_bool(conn_btn.get("show_dot"), "connection_button.show_dot")
    _require_bool(conn_btn.get("show_address"), "connection_button.show_address")
    _require_int_range(conn_btn.get("dot_size_px"), 6, 28, "connection_button.dot_size_px")

    # Сектор видео и HUD.
    video = _require_dict(root.get("video"), "video")
    _require_str(video.get("placeholder_title"), "video.placeholder_title")
    _require_str(video.get("placeholder_subtitle"), "video.placeholder_subtitle", allow_empty=True)
    _require_str(video.get("default_stream_label"), "video.default_stream_label", allow_empty=True)
    _require_bool(video.get("show_grid"), "video.show_grid")
    _require_bool(video.get("hud_enabled"), "video.hud_enabled")
    _require_float_range(video.get("hud_opacity"), 0.1, 1.0, "video.hud_opacity")
    auto_prof = video.get("auto_start_profile", "off")
    auto_prof_str = _require_str(auto_prof, "video.auto_start_profile")
    if auto_prof_str not in VALID_AUTO_VIDEO_PROFILES:
        raise UiConfigError(
            f"video.auto_start_profile={auto_prof_str!r} не входит в {VALID_AUTO_VIDEO_PROFILES}"
        )
    hud_items = _require_dict(video.get("hud_items"), "video.hud_items")
    for key in VALID_HUD_ITEM_KEYS:
        if key not in hud_items:
            raise UiConfigError(f"video.hud_items.{key}: отсутствует флаг")
        _require_bool(hud_items[key], f"video.hud_items.{key}")

    # Правая панель кнопок управления.
    controls = _require_dict(root.get("controls"), "controls")
    columns = _require_int_range(controls.get("columns"), 1, 4, "controls.columns")
    panel_mode = _require_str(controls.get("panel_mode"), "controls.panel_mode")
    if panel_mode not in VALID_PANEL_MODES:
        raise UiConfigError(f"controls.panel_mode={panel_mode!r} не входит в {VALID_PANEL_MODES}")
    _require_bool(controls.get("show_estop_bar"), "controls.show_estop_bar")
    _require_str(controls.get("estop_label"), "controls.estop_label")
    _require_str(controls.get("estop_shortcut"), "controls.estop_shortcut", allow_empty=True)
    _require_int_range(controls.get("button_min_height_px"), 24, 120, "controls.button_min_height_px")
    _require_int_range(controls.get("button_spacing_px"), 0, 32, "controls.button_spacing_px")
    _require_int_range(controls.get("button_radius_px"), 0, 32, "controls.button_radius_px")

    # Группы (вкладки) кнопок.
    groups = _require_list(controls.get("groups"), "controls.groups")
    if not groups:
        raise UiConfigError("controls.groups: нужна хотя бы одна группа кнопок")
    group_ids: set[str] = set()
    for idx, grp in enumerate(groups):
        grp_obj = _require_dict(grp, f"controls.groups[{idx}]")
        gid = _require_str(grp_obj.get("id"), f"controls.groups[{idx}].id")
        if gid in group_ids:
            raise UiConfigError(f"controls.groups[{idx}].id: дубликат {gid!r}")
        group_ids.add(gid)
        _require_str(grp_obj.get("label"), f"controls.groups[{idx}].label")

    # Кнопки управления.
    buttons = _require_list(controls.get("buttons"), "controls.buttons")
    btn_ids: set[str] = set()
    valid_mode_names = set(MODE_NAMES.values())
    for idx, btn in enumerate(buttons):
        path = f"controls.buttons[{idx}]"
        btn_obj = _require_dict(btn, path)
        bid = _require_str(btn_obj.get("id"), f"{path}.id")
        if bid in btn_ids:
            raise UiConfigError(f"{path}.id: дубликат кнопки {bid!r}")
        btn_ids.add(bid)
        _require_str(btn_obj.get("label"), f"{path}.label")
        grp_ref = _require_str(btn_obj.get("group"), f"{path}.group")
        if grp_ref not in group_ids:
            raise UiConfigError(f"{path}.group={grp_ref!r} не объявлена в controls.groups")
        action = _require_str(btn_obj.get("action"), f"{path}.action")
        if action not in VALID_BUTTON_ACTIONS:
            raise UiConfigError(f"{path}.action={action!r} не входит в {VALID_BUTTON_ACTIONS}")
        param = _require_str(btn_obj.get("param"), f"{path}.param", allow_empty=True)
        if action == "set_mode" and param not in valid_mode_names:
            raise UiConfigError(
                f"{path}.param={param!r}: неизвестный режим полёта (ожидается {sorted(valid_mode_names)})"
            )
        if action == "video_ctrl" and param not in VALID_VIDEO_PARAMS:
            raise UiConfigError(
                f"{path}.param={param!r}: неверный параметр video_ctrl (ожидается {VALID_VIDEO_PARAMS})"
            )
        if action == "esp_led" and param not in VALID_ESP_LED_PARAMS:
            raise UiConfigError(
                f"{path}.param={param!r}: неверный параметр esp_led (ожидается {VALID_ESP_LED_PARAMS})"
            )
        _require_int_range(btn_obj.get("span"), 1, columns, f"{path}.span")
        color_role = _require_str(btn_obj.get("color_role"), f"{path}.color_role")
        if color_role not in VALID_BUTTON_COLOR_ROLES:
            raise UiConfigError(
                f"{path}.color_role={color_role!r} не входит в {VALID_BUTTON_COLOR_ROLES}"
            )
        _require_bool(btn_obj.get("enabled"), f"{path}.enabled")
        _require_bool(btn_obj.get("visible"), f"{path}.visible")
        _require_int_range(btn_obj.get("confirm_steps"), 1, 2, f"{path}.confirm_steps")
        _require_bool(btn_obj.get("lock_when_armed"), f"{path}.lock_when_armed")
        _require_str(btn_obj.get("shortcut"), f"{path}.shortcut", allow_empty=True)
        _require_str(btn_obj.get("tooltip"), f"{path}.tooltip", allow_empty=True)

    # Терминал вывода информации.
    term = _require_dict(root.get("terminal"), "terminal")
    _require_bool(term.get("visible"), "terminal.visible")
    _require_int_range(term.get("max_lines"), 50, 50000, "terminal.max_lines")
    _require_bool(term.get("auto_scroll"), "terminal.auto_scroll")
    _require_bool(term.get("show_timestamps"), "terminal.show_timestamps")
    _require_str(term.get("timestamp_format"), "terminal.timestamp_format")
    _require_bool(term.get("show_level"), "terminal.show_level")
    _require_bool(term.get("show_toolbar"), "terminal.show_toolbar")
    log_filter = _require_str(term.get("default_level_filter"), "terminal.default_level_filter")
    if log_filter not in VALID_LOG_FILTERS:
        raise UiConfigError(
            f"terminal.default_level_filter={log_filter!r} не входит в {VALID_LOG_FILTERS}"
        )

    # Строка состояния дополнительных параметров.
    bar = _require_dict(root.get("status_bar"), "status_bar")
    _require_bool(bar.get("visible"), "status_bar.visible")
    _require_bool(bar.get("show_channel_label"), "status_bar.show_channel_label")
    _require_str(bar.get("channel_label"), "status_bar.channel_label", allow_empty=True)
    items = _require_list(bar.get("items"), "status_bar.items")
    item_ids: set[str] = set()
    for idx, item in enumerate(items):
        path = f"status_bar.items[{idx}]"
        item_obj = _require_dict(item, path)
        iid = _require_str(item_obj.get("id"), f"{path}.id")
        if iid not in VALID_STATUS_ITEM_IDS:
            raise UiConfigError(f"{path}.id={iid!r} не входит в {VALID_STATUS_ITEM_IDS}")
        if iid in item_ids:
            raise UiConfigError(f"{path}.id: дубликат {iid!r}")
        item_ids.add(iid)
        _require_str(item_obj.get("label"), f"{path}.label")
        _require_bool(item_obj.get("visible"), f"{path}.visible")
        for thr_key in ("warn_threshold", "crit_threshold"):
            if thr_key in item_obj and item_obj[thr_key] is not None:
                _require_float_range(item_obj[thr_key], -1000.0, 100000.0, f"{path}.{thr_key}")

    # Сетевые настройки (без секретов).
    net = _require_dict(root.get("network"), "network")
    _require_str(net.get("target_host"), "network.target_host")
    _require_int_range(net.get("target_port"), 1, 65535, "network.target_port")
    _require_int_range(net.get("local_port"), 0, 65535, "network.local_port")
    _require_float_range(net.get("rate_hz"), 1.0, 60.0, "network.rate_hz")
    _require_int_range(net.get("stale_ms"), 200, 10000, "network.stale_ms")
    _require_int_range(net.get("video_port"), 1, 65535, "network.video_port")

    # Источник ввода и пути к профилям.
    inp = _require_dict(root.get("input"), "input")
    default_src = _require_str(inp.get("default_source"), "input.default_source")
    if default_src not in SOURCE_IDS:
        raise UiConfigError(
            f"input.default_source={default_src!r} не входит в {sorted(SOURCE_IDS)}"
        )
    _require_bool(inp.get("lock_source_when_armed"), "input.lock_source_when_armed")
    profiles = _require_dict(inp.get("profiles"), "input.profiles")
    for src_name in SOURCE_IDS:
        if src_name not in profiles:
            raise UiConfigError(f"input.profiles.{src_name}: отсутствует путь к профилю")
        _require_str(profiles[src_name], f"input.profiles.{src_name}")

    return root


def deep_merge_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Рекурсивно объединяет пользовательский словарь поверх базового."""
    result = deepcopy(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge_dict(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def load_ui_config(path: Path | str | None = None, merge_defaults: bool = True) -> dict[str, Any]:
    """Читает и проверяет JSON-файл настроек интерфейса.

    Если `merge_defaults=True` и передан пользовательский файл, отсутствующие поля
    аккуратно добираются из штатного `remote/ui_config.json`.
    """
    cfg_path = DEFAULT_CONFIG_PATH if path is None else Path(path)
    if not cfg_path.is_file():
        raise UiConfigError(f"Файл настроек интерфейса не найден: {cfg_path}")
    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except OSError as exc:
        raise UiConfigError(f"Не удалось прочитать {cfg_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise UiConfigError(f"Ошибка JSON в {cfg_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise UiConfigError(f"{cfg_path}: корень JSON должен быть объектом")

    # Если это отдельный пользовательский файл — подмешиваем недостающие поля из шаблона.
    if merge_defaults and cfg_path.resolve() != DEFAULT_CONFIG_PATH.resolve():
        if DEFAULT_CONFIG_PATH.is_file():
            base = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(base, dict):
                data = deep_merge_dict(base, data)

    return validate_ui_config(data)


def save_ui_config(config: dict[str, Any], path: Path | str | None = None) -> Path:
    """Атомарно сохраняет проверенный словарь настроек интерфейса в JSON."""
    validated = validate_ui_config(config)
    cfg_path = DEFAULT_CONFIG_PATH if path is None else Path(path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(validated, ensure_ascii=False, indent=2) + "\n"

    # Атомарная запись через временный файл в том же каталоге.
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(cfg_path.parent),
            prefix=f".{cfg_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(serialized)
        tmp_path.replace(cfg_path)
    except OSError as exc:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise UiConfigError(f"Не удалось сохранить {cfg_path}: {exc}") from exc
    return cfg_path


def get_active_colors(config: dict[str, Any], theme_name: str | None = None) -> dict[str, str]:
    """Возвращает словарь цветов активной (или указанной) темы оформления."""
    validated = validate_ui_config(config)
    name = validated["active_theme"] if theme_name is None else theme_name
    if name not in validated["themes"]:
        raise UiConfigError(f"Тема {name!r} не найдена")
    return dict(validated["themes"][name]["colors"])


def hex_to_rgba_css(color: str) -> str:
    """Преобразует #RRGGBB или #RRGGBBAA в CSS/QSS-строку для Qt."""
    clean = _validate_hex_color(color, "color")
    if len(clean) == 7:
        return clean
    red = int(clean[1:3], 16)
    green = int(clean[3:5], 16)
    blue = int(clean[5:7], 16)
    alpha = int(clean[7:9], 16)
    return f"rgba({red}, {green}, {blue}, {alpha})"


def run_selftest() -> int:
    """Проверяет штатный `ui_config.json`, все темы и все профили ввода."""
    cfg = load_ui_config(DEFAULT_CONFIG_PATH, merge_defaults=False)
    active_colors = get_active_colors(cfg)
    themes_count = len(cfg["themes"])
    buttons_count = len(cfg["controls"]["buttons"])
    groups_count = len(cfg["controls"]["groups"])

    # Проверяем, что все ссылки на профили ввода действительно существуют на диске.
    base_dir = DEFAULT_CONFIG_PATH.parent
    for src_name, rel_path in cfg["input"]["profiles"].items():
        prof_path = base_dir / rel_path
        if not prof_path.is_file():
            raise UiConfigError(f"Профиль ввода {src_name!r} не найден: {prof_path}")

    print(
        f"UI_CONFIG_SELFTEST_OK "
        f"title='{cfg['app']['title']} {cfg['app']['version']}' "
        f"theme='{cfg['active_theme']}' themes={themes_count} "
        f"colors={len(active_colors)} groups={groups_count} buttons={buttons_count}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI для проверки файла настроек интерфейса."""
    parser = argparse.ArgumentParser(description="Проверка настроек интерфейса «Маша Т16 v.1.0».")
    parser.add_argument("--config", type=Path, default=None, help="Путь к пользовательскому ui_config.json.")
    parser.add_argument("--selftest", action="store_true", help="Выполнить самопроверку штатного конфига.")
    args = parser.parse_args(argv)

    try:
        if args.selftest:
            return run_selftest()
        cfg = load_ui_config(args.config)
        print(
            f"OK: {args.config or DEFAULT_CONFIG_PATH} "
            f"(active_theme={cfg['active_theme']}, buttons={len(cfg['controls']['buttons'])})"
        )
        return 0
    except UiConfigError as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
