/* Динамический движок настроек веб-пульта «Маша Т16»:
 * строит вкладки из /api/settings/schema, применяет CSS-переменные и раскладку на лету,
 * разделяет настройки сервера (SQLite) и конкретного устройства (localStorage).
 */
(function (global) {
  "use strict";

  const DEVICE_KEY = "aivm_vd_device_cfg_v1";

  const FONT_UI_MAP = {
    system: 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
    inter: 'Arial, Helvetica, sans-serif',
    dejavu: '"DejaVu Sans", sans-serif',
    ubuntu: 'Ubuntu, Roboto, "Segoe UI", sans-serif',
    mono: 'ui-monospace, "DejaVu Sans Mono", monospace',
  };

  const FONT_MONO_MAP = {
    system_mono: 'ui-monospace, "Cascadia Mono", "DejaVu Sans Mono", monospace',
    dejavu_mono: '"DejaVu Sans Mono", monospace',
    liberation_mono: '"Liberation Mono", monospace',
    courier: '"Courier New", monospace',
  };

  function $(id) {
    return document.getElementById(id);
  }

  // Читает локальные настройки текущего устройства (ПК или смартфона).
  function loadDeviceConfig() {
    try {
      const raw = global.localStorage.getItem(DEVICE_KEY);
      const parsed = raw ? JSON.parse(raw) : {};
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch (_err) {
      return {};
    }
  }

  // Сохраняет локальные настройки текущего устройства в localStorage.
  function saveDeviceConfig(cfg) {
    try {
      global.localStorage.setItem(DEVICE_KEY, JSON.stringify(cfg || {}));
    } catch (_err) {}
  }

  // Собирает единый словарь актуальных значений: дефолты схемы + сервер + устройство.
  function mergeSettings(schema, serverCfg, deviceCfg) {
    const out = {};
    const fields = (schema && schema.fields) || [];
    fields.forEach(function (f) {
      if (f && f.key !== undefined && f.default !== undefined) {
        out[f.key] = f.default;
      }
    });
    Object.assign(out, serverCfg || {});
    Object.assign(out, deviceCfg || {});
    if (out.active_theme === "light") out.active_theme = "light_field";
    return out;
  }

  // Применяет тему, цвета, шрифты, размеры, раскладку, видимость и брендинг на лету.
  function applyVisualSettings(app, cfg) {
    const root = document.documentElement;
    const schema = app.settingsSchema || { theme_presets: {}, fields: [] };
    const theme = (cfg.active_theme === "light" ? "light_field" : cfg.active_theme) || "dark_aviation";
    root.setAttribute("data-theme", theme);

    // Сбрасываем или применяем пользовательскую палитру поверх выбранного пресета.
    const fields = schema.fields || [];
    const customColors = Boolean(cfg.color_custom_enabled);
    fields.forEach(function (f) {
      if (!f.css_var) return;
      if (f.type === "color") {
        if (customColors && cfg[f.key]) {
          root.style.setProperty(f.css_var, String(cfg[f.key]));
        } else {
          root.style.removeProperty(f.css_var);
        }
        return;
      }
      if (cfg[f.key] !== undefined && cfg[f.key] !== "") {
        root.style.setProperty(f.css_var, String(cfg[f.key]) + (f.unit || ""));
      }
    });

    // Шрифты и режим масштабирования видео.
    root.style.setProperty("--font-ui", FONT_UI_MAP[cfg.font_ui] || FONT_UI_MAP.system);
    root.style.setProperty("--font-mono", FONT_MONO_MAP[cfg.font_mono] || FONT_MONO_MAP.system_mono);
    root.style.setProperty("--video-fit", cfg.video_fit === "cover" ? "cover" : "contain");

    // Положение окна видео, порядок стиков и скрытие вспомогательных блоков.
    root.setAttribute("data-video-pos", ["left", "right", "top"].includes(cfg.layout_video_pos) ? cfg.layout_video_pos : "left");
    root.setAttribute("data-swap-sticks", cfg.stick_swap_sides ? "1" : "0");
    root.setAttribute("data-hide-log", cfg.show_log_panel === false ? "1" : "0");
    root.setAttribute("data-hide-rc", cfg.show_rc_bars === false ? "1" : "0");
    root.setAttribute("data-hide-pkt", cfg.show_pkt_stats === false ? "1" : "0");
    root.setAttribute("data-hide-shots", cfg.show_shots_strip === false ? "1" : "0");
    root.setAttribute("data-hide-hints", cfg.show_kbd_hints === false ? "1" : "0");

    // HUD и сетка поверх видеопотока.
    const hud = $("video-hud");
    const grid = $("video-grid");
    if (hud) hud.hidden = cfg.hud_enabled === false;
    if (grid) grid.hidden = !cfg.show_grid;

    // Брендинг и подпись канала.
    const title = cfg.app_title || "Маша Т16";
    const ver = cfg.app_version || "v.1.0";
    const sub = cfg.app_subtitle || "Пульт управления БПЛА";
    [["brand-login-title", title], ["brand-top-title", title], ["brand-login-ver", ver],
      ["brand-top-ver", ver], ["brand-login-sub", sub], ["brand-channel", cfg.channel_label || ""]].forEach(function (pair) {
      const el = $(pair[0]);
      if (el) el.textContent = pair[1];
    });
    document.title = title + " " + ver + " — Веб-пульт";

    // Цвет meta theme-color на мобильных браузерах.
    const preset = (schema.theme_presets && schema.theme_presets[theme]) || null;
    const bgHex = (customColors && cfg.color_bg) || (preset && preset.colors && preset.colors.color_bg) || "#0f141b";
    const metaTheme = document.querySelector('meta[name="theme-color"]');
    if (metaTheme) metaTheme.setAttribute("content", bgHex);

    // Параметры стиков и клавиатуры в живом контроллере.
    if (app.axisCtrl && typeof app.axisCtrl.configure === "function") {
      app.axisCtrl.configure(cfg);
    }
  }

  // Читает текущее значение поля из сгенерированной формы.
  function readInputValue(field, container) {
    const el = container.querySelector('[data-cfg-key="' + field.key + '"]');
    if (!el) return undefined;
    if (field.type === "bool") return Boolean(el.checked);
    if (field.type === "number" || field.type === "range") return Number(el.value);
    return String(el.value);
  }

  // Рисует одно поле настройки по описанию из схемы.
  function buildFieldElement(field, value, onDraftChange) {
    const key = field.key;
    if (field.type === "bool") {
      const label = document.createElement("label");
      label.className = "check-row";
      const inp = document.createElement("input");
      inp.type = "checkbox";
      inp.checked = Boolean(value);
      inp.setAttribute("data-cfg-key", key);
      inp.addEventListener("change", onDraftChange);
      label.appendChild(inp);
      const span = document.createElement("span");
      span.textContent = field.label + (field.scope === "device" ? " (экран)" : "");
      label.appendChild(span);
      return label;
    }

    const wrap = document.createElement("label");
    wrap.className = "field";
    const title = document.createElement("span");
    title.textContent = field.label;
    wrap.appendChild(title);

    if (field.type === "select") {
      const sel = document.createElement("select");
      sel.setAttribute("data-cfg-key", key);
      (field.options || []).forEach(function (opt) {
        const o = document.createElement("option");
        o.value = String(opt[0]);
        o.textContent = String(opt[1]);
        sel.appendChild(o);
      });
      sel.value = String(value !== undefined ? value : field.default);
      sel.addEventListener("change", onDraftChange);
      wrap.appendChild(sel);
      return wrap;
    }

    if (field.type === "range") {
      const row = document.createElement("div");
      row.className = "range-row";
      const inp = document.createElement("input");
      inp.type = "range";
      inp.min = String(field.min);
      inp.max = String(field.max);
      inp.step = String(field.step || 1);
      inp.value = String(value !== undefined ? value : field.default);
      inp.setAttribute("data-cfg-key", key);
      const badge = document.createElement("span");
      badge.className = "range-val";
      badge.textContent = inp.value + (field.unit || "");
      inp.addEventListener("input", function () {
        badge.textContent = inp.value + (field.unit || "");
        onDraftChange();
      });
      row.appendChild(inp);
      row.appendChild(badge);
      wrap.appendChild(row);
      return wrap;
    }

    if (field.type === "color") {
      const row = document.createElement("div");
      row.className = "color-row";
      const picker = document.createElement("input");
      picker.type = "color";
      const txt = document.createElement("input");
      txt.type = "text";
      txt.setAttribute("data-cfg-key", key);
      const valStr = String(value || field.default || "#000000");
      picker.value = /^#[0-9a-fA-F]{6}$/.test(valStr) ? valStr : "#000000";
      txt.value = valStr;
      picker.addEventListener("input", function () {
        txt.value = picker.value;
        onDraftChange();
      });
      txt.addEventListener("input", function () {
        if (/^#[0-9a-fA-F]{6}$/.test(txt.value)) picker.value = txt.value;
        onDraftChange();
      });
      row.appendChild(picker);
      row.appendChild(txt);
      wrap.appendChild(row);
      return wrap;
    }

    const inp = document.createElement("input");
    inp.type = field.type === "number" ? "number" : "text";
    if (field.type === "number") {
      if (field.min !== undefined) inp.min = String(field.min);
      if (field.max !== undefined) inp.max = String(field.max);
      if (field.step !== undefined) inp.step = String(field.step);
    }
    inp.value = String(value !== undefined ? value : (field.default !== undefined ? field.default : ""));
    inp.setAttribute("data-cfg-key", key);
    inp.addEventListener("input", onDraftChange);
    wrap.appendChild(inp);
    return wrap;
  }

  // Перерисовывает вкладки и содержимое окна «Настройки» с живым предпросмотром.
  function renderSettingsDialog(app) {
    const tabsBox = $("settings-tabs");
    const panesBox = $("settings-panes");
    if (!tabsBox || !panesBox) return;
    const schema = app.settingsSchema || { groups: [], fields: [], theme_presets: {} };
    const draft = Object.assign({}, app.settings);
    tabsBox.innerHTML = "";
    panesBox.innerHTML = "";

    const groups = (schema.groups || []).concat([{ id: "security", label: "Пароль / JSON" }]);
    let activeTab = groups[0] ? groups[0].id : "appearance";

    function switchTab(tabId) {
      activeTab = tabId;
      Array.prototype.forEach.call(tabsBox.children, function (btn) {
        btn.classList.toggle("is-active", btn.getAttribute("data-tab") === tabId);
      });
      Array.prototype.forEach.call(panesBox.children, function (pane) {
        pane.hidden = pane.getAttribute("data-pane") !== tabId;
      });
      if (tabId === "security") {
        const ta = $("settings-json-area");
        if (ta) ta.value = JSON.stringify(collectDraft(), null, 2);
      }
    }

    function collectDraft() {
      const next = Object.assign({}, draft);
      (schema.fields || []).forEach(function (f) {
        const v = readInputValue(f, panesBox);
        if (v !== undefined) next[f.key] = v;
      });
      return next;
    }

    function onDraftChange(ev) {
      const next = collectDraft();
      // При смене пресета темы обновляем color-picker'ы под него, если не включены свои цвета.
      if (ev && ev.target && ev.target.getAttribute("data-cfg-key") === "active_theme") {
        const preset = schema.theme_presets && schema.theme_presets[next.active_theme];
        if (preset && preset.colors && !next.color_custom_enabled) {
          Object.keys(preset.colors).forEach(function (ck) {
            next[ck] = preset.colors[ck];
            const el = panesBox.querySelector('[data-cfg-key="' + ck + '"]');
            if (el) el.value = preset.colors[ck];
          });
        }
      }
      applyVisualSettings(app, next);
    }

    groups.forEach(function (g) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn";
      btn.textContent = g.label;
      btn.setAttribute("data-tab", g.id);
      btn.addEventListener("click", function () { switchTab(g.id); });
      tabsBox.appendChild(btn);

      const pane = document.createElement("div");
      pane.setAttribute("data-pane", g.id);
      pane.hidden = g.id !== activeTab;

      if (g.id === "security") {
        pane.innerHTML =
          '<div class="grid-2">' +
          '  <label class="field"><span>Старый пароль</span><input id="pwd-old" type="password"></label>' +
          '  <label class="field"><span>Новый пароль</span><input id="pwd-new" type="password"></label>' +
          '</div>' +
          '<div class="row" style="margin:8px 0"><button id="btn-change-pwd" type="button" class="btn">Сменить пароль</button><span id="pwd-msg" class="muted small"></span></div>' +
          '<hr>' +
          '<label class="field"><span>Сырой JSON настроек (можно править и нажать «Импорт JSON»)</span>' +
          '<textarea id="settings-json-area" class="json-area"></textarea></label>';
      } else {
        pane.className = "settings-pane";
        (schema.fields || []).filter(function (f) { return f.group === g.id; }).forEach(function (f) {
          pane.appendChild(buildFieldElement(f, draft[f.key], onDraftChange));
        });
      }
      panesBox.appendChild(pane);
    });

    const pwdBtn = $("btn-change-pwd");
    if (pwdBtn) {
      pwdBtn.addEventListener("click", async function () {
        $("pwd-msg").textContent = "Сохраняем…";
        try {
          await app.apiFetch("api/password", {
            method: "POST",
            body: { old_password: $("pwd-old").value, new_password: $("pwd-new").value },
          });
          $("pwd-old").value = "";
          $("pwd-new").value = "";
          $("pwd-msg").textContent = "Пароль изменён!";
        } catch (err) {
          $("pwd-msg").textContent = "Ошибка: " + err.message;
        }
      });
    }

    app._collectSettingsDraft = collectDraft;
    switchTab(activeTab);
  }

  // Подключает обработчики сохранения, сброса, экспорта и импорта JSON.
  function bindSettingsActions(app) {
    const form = $("settings-form");
    const openBtn = $("btn-open-settings");
    const dlg = $("dlg-settings");
    if (!form || !openBtn || !dlg) return;

    openBtn.addEventListener("click", async function () {
      if (!app.settingsSchema || !(app.settingsSchema.fields || []).length) {
        try {
          const sRes = await app.apiFetch("api/settings/schema");
          app.settingsSchema = sRes.schema;
        } catch (_err) {}
      }
      renderSettingsDialog(app);
      $("settings-msg").textContent = "";
      dlg.showModal();
    });

    dlg.addEventListener("close", function () {
      // Если закрыли без сохранения — откатываем live-preview к сохранённому состоянию.
      applyVisualSettings(app, app.settings);
    });

    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      if (!app._collectSettingsDraft) return;
      const draft = app._collectSettingsDraft();
      const schema = app.settingsSchema || { fields: [] };
      const serverPatch = {};
      const devicePatch = {};
      (schema.fields || []).forEach(function (f) {
        if (draft[f.key] === undefined) return;
        if (f.scope === "device") devicePatch[f.key] = draft[f.key];
        else serverPatch[f.key] = draft[f.key];
      });
      try {
        const res = await app.apiFetch("api/settings", { method: "POST", body: serverPatch });
        saveDeviceConfig(devicePatch);
        app.deviceSettings = devicePatch;
        app.settings = mergeSettings(schema, res.settings, devicePatch);
        applyVisualSettings(app, app.settings);
        $("settings-msg").textContent = "Сохранено!";
        app.logLocal("OK", "Настройки сохранены (сервер + экран)");
      } catch (err) {
        $("settings-msg").textContent = "Ошибка: " + err.message;
      }
    });

    $("btn-settings-reset").addEventListener("click", async function () {
      try {
        const res = await app.apiFetch("api/settings/reset", { method: "POST", body: {} });
        saveDeviceConfig({});
        app.deviceSettings = {};
        app.settings = mergeSettings(app.settingsSchema, res.settings, {});
        applyVisualSettings(app, app.settings);
        renderSettingsDialog(app);
        $("settings-msg").textContent = "Сброшено к заводским!";
      } catch (err) {
        $("settings-msg").textContent = "Ошибка: " + err.message;
      }
    });

    $("btn-settings-export").addEventListener("click", function () {
      const data = app._collectSettingsDraft ? app._collectSettingsDraft() : app.settings;
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "masha_t16_settings.json";
      a.click();
      URL.revokeObjectURL(url);
      $("settings-msg").textContent = "Экспортировано в JSON";
    });

    $("btn-settings-import").addEventListener("click", async function () {
      const ta = $("settings-json-area");
      const rawText = ta && ta.value.trim() ? ta.value.trim() : global.prompt("Вставьте JSON настроек:");
      if (!rawText) return;
      try {
        const parsed = JSON.parse(rawText);
        const schema = app.settingsSchema || { fields: [] };
        const serverPatch = {};
        const devicePatch = Object.assign({}, app.deviceSettings || {});
        (schema.fields || []).forEach(function (f) {
          if (parsed[f.key] === undefined) return;
          if (f.scope === "device") devicePatch[f.key] = parsed[f.key];
          else serverPatch[f.key] = parsed[f.key];
        });
        const res = await app.apiFetch("api/settings", { method: "POST", body: serverPatch });
        saveDeviceConfig(devicePatch);
        app.deviceSettings = devicePatch;
        app.settings = mergeSettings(schema, res.settings, devicePatch);
        applyVisualSettings(app, app.settings);
        renderSettingsDialog(app);
        $("settings-msg").textContent = "Импортировано!";
      } catch (err) {
        $("settings-msg").textContent = "Ошибка JSON: " + err.message;
      }
    });
  }

  global.SettingsUI = {
    loadDeviceConfig: loadDeviceConfig,
    saveDeviceConfig: saveDeviceConfig,
    mergeSettings: mergeSettings,
    applyVisualSettings: applyVisualSettings,
    bindSettingsActions: bindSettingsActions,
  };
})(window);
