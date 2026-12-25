/* Основная логика веб-пульта «Маша Т16 v.1.0»:
 * авторизация, WebSocket с переподключением, телеметрия, авиагоризонт и MJPEG-видео.
 */
(function (global) {
  "use strict";

  // Удобный помощник поиска DOM-элемента по id.
  function $(id) {
    return document.getElementById(id);
  }

  // Единая обёртка состояния приложения, доступная и для dialogs.js.
  const app = {
    user: null,
    settings: {},
    settingsSchema: null,
    deviceSettings: {},
    state: {},
    ws: null,
    wsReconnectTimer: null,
    hbTimer: null,
    axisCtrl: null,
    videoStreamKey: 0,
    lastVideoActive: false,
  };

  // Выполняет HTTP-запрос к JSON API с проверкой ошибок.
  async function apiFetch(url, options) {
    const opts = Object.assign({ credentials: "same-origin" }, options || {});
    if (opts.body && typeof opts.body === "object") {
      opts.headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
      opts.body = JSON.stringify(opts.body);
    }
    const resp = await fetch(url, opts);
    let data = {};
    try {
      data = await resp.json();
    } catch (_err) {
      data = {};
    }
    if (!resp.ok || data.ok === false) {
      const msg = data.error || ("HTTP " + resp.status);
      const err = new Error(msg);
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  // Добавляет строку в локальный просмотр журнала событий.
  function logLocal(level, text) {
    const box = $("event-log");
    if (!box) return;
    const row = document.createElement("div");
    const ts = new Date().toLocaleTimeString("ru-RU");
    row.className = "log-line lvl-" + level;
    row.textContent = "[" + ts + "] [" + level + "] " + text;
    box.appendChild(row);
    while (box.childElementCount > 200) {
      box.removeChild(box.firstChild);
    }
    box.scrollTop = box.scrollHeight;
  }

  // Отправляет JSON-команду в открытый WebSocket.
  function wsSend(payload) {
    if (app.ws && app.ws.readyState === WebSocket.OPEN) {
      app.ws.send(JSON.stringify(payload));
      return true;
    }
    return false;
  }

  // Применяет тему, цвета, шрифты, раскладку, HUD, сетку и параметры стиков из настроек.
  function applyUiSettings(s) {
    if (global.SettingsUI) {
      app.deviceSettings = global.SettingsUI.loadDeviceConfig();
      app.settings = global.SettingsUI.mergeSettings(app.settingsSchema, s || app.settings, app.deviceSettings);
      global.SettingsUI.applyVisualSettings(app, app.settings);
      const tlm = app.state && app.state.telemetry;
      drawHorizon(Number((tlm && tlm.roll_deg) || 0), Number((tlm && tlm.pitch_deg) || 0));
      return;
    }
    app.settings = Object.assign({}, app.settings, s || {});
    const theme = app.settings.active_theme === "light" ? "light_field" : (app.settings.active_theme || "dark_aviation");
    document.documentElement.setAttribute("data-theme", theme);
    const hud = $("video-hud");
    const grid = $("video-grid");
    if (hud) hud.hidden = app.settings.hud_enabled === false;
    if (grid) grid.hidden = !app.settings.show_grid;
  }

  // Рисует чёткий HiDPI авиагоризонт на canvas по крену (roll) и тангажу (pitch).
  function drawHorizon(rollDeg, pitchDeg) {
    const canvas = $("horizon-canvas");
    if (!canvas) return;
    const dpr = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
    const size = 190;
    if (canvas.width !== Math.round(size * dpr) || canvas.height !== Math.round(size * dpr)) {
      canvas.width = Math.round(size * dpr);
      canvas.height = Math.round(size * dpr);
    }
    const ctx = canvas.getContext("2d");
    const r = size / 2;

    ctx.save();
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, size, size);
    ctx.beginPath();
    ctx.arc(r, r, r - 3, 0, Math.PI * 2);
    ctx.clip();

    ctx.translate(r, r);
    ctx.rotate((-rollDeg * Math.PI) / 180);
    const pitchPx = Math.max(-62, Math.min(62, pitchDeg * 2.1));

    // Небо и земля (цвета берутся из CSS-переменных, управляемых через Настройки).
    const cs = window.getComputedStyle(document.documentElement);
    const skyCol = cs.getPropertyValue("--hud-sky").trim() || "#195180";
    const gndCol = cs.getPropertyValue("--hud-ground").trim() || "#5c3b21";
    ctx.fillStyle = skyCol;
    ctx.fillRect(-size, -size * 2 + pitchPx, size * 2, size * 2);
    ctx.fillStyle = gndCol;
    ctx.fillRect(-size, pitchPx, size * 2, size * 2);

    // Линия горизонта и риски тангажа.
    ctx.strokeStyle = "#f1f5f9";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(-size, pitchPx);
    ctx.lineTo(size, pitchPx);
    ctx.stroke();

    ctx.lineWidth = 1.2;
    ctx.strokeStyle = "rgba(241,245,249,0.72)";
    ctx.fillStyle = "rgba(241,245,249,0.8)";
    ctx.font = "9px ui-monospace, monospace";
    [-20, -10, 10, 20].forEach(function (deg) {
      const y = pitchPx - deg * 2.1;
      const half = Math.abs(deg) === 20 ? 24 : 15;
      ctx.beginPath();
      ctx.moveTo(-half, y);
      ctx.lineTo(half, y);
      ctx.stroke();
      ctx.fillText(String(deg), half + 4, y + 3);
    });
    ctx.restore();

    // Дуга углов крена и неподвижная метка самолёта.
    ctx.save();
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.strokeStyle = "rgba(241,245,249,0.45)";
    ctx.lineWidth = 1.2;
    [-45, -30, -15, 0, 15, 30, 45].forEach(function (ang) {
      const rad = ((ang - 90) * Math.PI) / 180;
      const r1 = r - 11;
      const r2 = r - 4;
      ctx.beginPath();
      ctx.moveTo(r + Math.cos(rad) * r1, r + Math.sin(rad) * r1);
      ctx.lineTo(r + Math.cos(rad) * r2, r + Math.sin(rad) * r2);
      ctx.stroke();
    });
    ctx.strokeStyle = "#fbbf24";
    ctx.lineWidth = 2.6;
    ctx.beginPath();
    ctx.moveTo(r - 30, r);
    ctx.lineTo(r - 8, r);
    ctx.moveTo(r + 8, r);
    ctx.lineTo(r + 30, r);
    ctx.moveTo(r, r - 4);
    ctx.lineTo(r, r + 4);
    ctx.stroke();
    ctx.restore();
  }

  // Переключает отображение MJPEG-потока при появлении/потере кадров.
  function syncVideoStream(active, running) {
    const img = $("video-img");
    const placeholder = $("video-placeholder");
    if (!img || !placeholder) return;
    if (running && !app.lastVideoActive && active) {
      app.videoStreamKey += 1;
      img.src = "video.mjpg?t=" + app.videoStreamKey + "_" + Date.now();
    }
    if (running && !img.getAttribute("src")) {
      app.videoStreamKey += 1;
      img.src = "video.mjpg?t=" + app.videoStreamKey + "_" + Date.now();
    }
    if (!running) {
      img.removeAttribute("src");
    }
    img.hidden = !active;
    placeholder.hidden = !!active;
    app.lastVideoActive = !!active;
  }

  // Рисует наглядную табличку диагностики датчиков, FC, камеры и рамы в окне ТЕСТ.
  function renderDiagSummary(diag) {
    const grid = $("diag-summary");
    const note = $("diag-note");
    if (!grid || !diag || !diag.data) return;
    const d = diag.data;
    const fc = d.fc || {};
    const opi = d.opi || {};
    const sens = d.sens || {};
    const frame = d.frame || {};
    const rows = [
      ["FC", fc.ok ? "OK" : "НЕТ", fc.ok ? "st-ok" : "st-err"],
      ["ARM", fc.arm ? "ARMED" : "DISARM", fc.arm ? "st-err" : "st-ok"],
      ["АКБ", fc.v != null ? Number(fc.v).toFixed(2) + " В" : "—", fc.ok ? "st-ok" : "st-na"],
      ["Камера OPi", opi.cam ? "OK" : "НЕТ", opi.cam ? "st-ok" : "st-err"],
      ["Temp OPi", opi.t != null ? Number(opi.t).toFixed(1) + "°C" : "—", "st-ok"],
      ["Рама", frame.cls != null ? "cls=" + frame.cls + " t=" + frame.type : "—", frame.cls === 1 ? "st-ok" : "st-na"],
    ];
    ["gyro", "acc", "mag", "baro", "ahrs", "prearm"].forEach(function (k) {
      const v = String(sens[k] || "na");
      const cls = v === "ok" ? "st-ok" : (v === "fail" || v === "err" ? "st-err" : "st-na");
      rows.push([k.toUpperCase(), v.toUpperCase(), cls]);
    });
    grid.innerHTML = "";
    rows.forEach(function (item) {
      const cell = document.createElement("div");
      cell.className = "diag-cell";
      const lbl = document.createElement("span");
      lbl.className = "muted";
      lbl.textContent = item[0];
      const val = document.createElement("span");
      val.className = item[2];
      val.textContent = item[1];
      cell.appendChild(lbl);
      cell.appendChild(val);
      grid.appendChild(cell);
    });
    if (note) {
      const srv = Array.isArray(d.srv_raw) ? d.srv_raw.join("/") : "—";
      note.textContent = (d.note ? d.note + " · " : "") + "SERVO1..4: " + srv;
    }
  }

  // Обновляет живые полосы CH1..CH4 (1000..2000 мкс) по текущим осям моста.
  function renderRcBars(axes) {
    const a = axes || { roll: 0, pitch: 0, yaw: 0, throttle: 0 };
    const vals = [
      Math.round(1500 + Number(a.roll || 0) * 500),
      Math.round(1500 + Number(a.pitch || 0) * 500),
      Math.round(1000 + Number(a.throttle || 0) * 1000),
      Math.round(1500 + Number(a.yaw || 0) * 500),
    ];
    vals.forEach(function (pwm, idx) {
      const clamped = Math.max(1000, Math.min(2000, pwm));
      const pct = ((clamped - 1000) / 1000) * 100;
      const bar = $("rc-bar-" + (idx + 1));
      const txt = $("rc-val-" + (idx + 1));
      if (bar) bar.style.width = pct.toFixed(1) + "%";
      if (txt) txt.textContent = String(clamped);
    });
  }

  // Обновляет весь интерфейс пульта по снимку состояния от сервера.
  function renderState(s) {
    if (!s) return;
    app.state = s;
    const tlm = s.telemetry || {};
    const vid = s.video || {};

    // Бейджи шапки.
    const link = $("badge-link");
    link.textContent = s.online ? "ONLINE" : (s.connected ? "ОЖИДАНИЕ" : "НЕТ СВЯЗИ");
    link.className = "badge " + (s.online ? "badge-ok" : (s.connected ? "badge-warn" : "badge-off"));

    const fc = $("badge-fc");
    fc.textContent = s.fc_ok ? "FC: OK" : "FC: НЕТ";
    fc.className = "badge " + (s.fc_ok ? "badge-ok" : "badge-off");

    const arm = $("badge-arm");
    arm.textContent = s.armed ? "ARMED" : (s.arm_confirm_pending ? "ПОДТВЕРДИ ARM" : "DISARM");
    arm.className = "badge " + (s.armed ? "badge-arm" : (s.arm_confirm_pending ? "badge-warn" : "badge-safe"));

    $("badge-wd").hidden = !tlm.watchdog;
    $("btn-connect").textContent = s.connected ? "Отключить" : "Подключить";

    // Метрики связи и питания.
    $("stat-rtt").textContent = "RTT: " + (s.rtt_ms != null ? s.rtt_ms + " мс" : "—");
    $("stat-loss").textContent = "Потери: " + (s.tlm_loss_pct != null ? s.tlm_loss_pct + "%" : "—");
    $("stat-batt").textContent = "АКБ: " + (tlm.batt_v != null ? tlm.batt_v.toFixed(2) + " В" : "—");
    $("stat-temp").textContent = "OPi: " + (tlm.opi_temp_c != null ? tlm.opi_temp_c.toFixed(1) + "°C" : "—");

    // Телеметрия и авиагоризонт.
    const roll = Number(tlm.roll_deg || 0);
    const pitch = Number(tlm.pitch_deg || 0);
    const yaw = Number(tlm.yaw_deg || 0);
    const alt = Number(tlm.alt_m || 0);
    $("t-roll").textContent = roll.toFixed(1) + "°";
    $("t-pitch").textContent = pitch.toFixed(1) + "°";
    $("t-yaw").textContent = yaw.toFixed(1) + "°";
    $("t-alt").textContent = alt.toFixed(2) + " м";
    $("t-volt").textContent = Number(tlm.batt_v || 0).toFixed(2) + " В";
    const voltEl = $("t-volt");
    const bv = Number(tlm.batt_v || 0);
    const warnV = Number(app.settings.batt_warn_v || 22.2);
    const dangerV = Number(app.settings.batt_danger_v || 21.0);
    voltEl.className = bv <= 0.1 ? "" : (bv < dangerV ? "val-danger" : (bv < warnV ? "val-warn" : "val-ok"));
    $("t-amp").textContent = Number(tlm.batt_a || 0).toFixed(2) + " А";
    drawHorizon(roll, pitch);

    // HUD и видео.
    $("hud-mode").textContent = s.mode_name || "STABILIZE";
    $("hud-alt").textContent = alt.toFixed(2) + " м";
    $("hud-yaw").textContent = yaw.toFixed(0) + "°";
    $("hud-rp").textContent = "R " + roll.toFixed(1) + "° / P " + pitch.toFixed(1) + "°";
    $("hud-fps").textContent = Number(vid.fps || 0).toFixed(1) + " fps";
    $("video-meta").textContent = "кадров: " + Number(vid.frames_rx || 0) + (s.video_profile ? " · " + s.video_profile : "");
    $("video-age").textContent = "возраст: " + (vid.age_ms != null ? vid.age_ms + " мс" : "—");
    const vBadge = $("badge-video");
    if (vid.active) {
      vBadge.textContent = "LIVE " + Number(vid.fps || 0).toFixed(0) + " FPS";
      vBadge.className = "badge badge-ok";
    } else if (vid.running) {
      vBadge.textContent = "ЖДЁМ КАДР";
      vBadge.className = "badge badge-warn";
    } else {
      vBadge.textContent = "НЕТ ПОТОКА";
      vBadge.className = "badge badge-off";
    }
    document.querySelectorAll(".video-prof-btn").forEach(function (btn) {
      btn.classList.toggle("is-active", btn.getAttribute("data-video") === s.video_profile);
    });
    $("esp-state").textContent = s.esp_led_state || "—";
    syncVideoStream(vid.active, vid.running);

    // Живые полосы RC PWM и счётчики пакетов.
    renderRcBars(s.axes);
    const meta = $("rc-link-meta");
    if (meta) {
      const age = tlm.rx_age_ms != null ? tlm.rx_age_ms + " мс" : "—";
      const loss = tlm.rx_loss_pct != null ? tlm.rx_loss_pct + "%" : "—";
      meta.textContent = "Пакеты: tx=" + Number(s.sent_ctrl || 0) + " · rx=" + Number(s.rx_tlm || 0) + " · age=" + age + " · loss=" + loss;
    }

    // Подсветка активного режима и умная блокировка ARM / DISARM / теста моторов.
    document.querySelectorAll(".mode-btn").forEach(function (btn) {
      btn.classList.toggle("is-active", btn.getAttribute("data-mode") === s.mode_name);
    });
    const axThr = Number((s.axes || {}).throttle || 0);
    const armBtn = $("btn-arm");
    const disarmBtn = $("btn-disarm");
    const motorBtn = $("btn-motor-start");
    const canArm = !!(s.connected && s.fc_ok && !s.armed && axThr <= 0.05);
    armBtn.disabled = !canArm;
    disarmBtn.disabled = !s.connected;
    if (motorBtn) {
      motorBtn.disabled = !(s.online && s.fc_ok && !s.armed && axThr <= 0.05);
    }

    if (s.arm_confirm_pending) {
      armBtn.disabled = false;
      armBtn.textContent = "ПОДТВЕРДИ (" + Number(s.arm_confirm_left_s || 0).toFixed(1) + "с)";
      $("arm-hint").textContent = "Нажмите ARM (или G) повторно для подтверждения!";
    } else if (!s.connected) {
      armBtn.textContent = "ARM";
      $("arm-hint").textContent = "Сначала нажмите «Подключить» вверху.";
    } else if (!s.fc_ok) {
      armBtn.textContent = "ARM";
      $("arm-hint").textContent = "ARM заблокирован: нет связи с полётником TBF81 (UART4).";
    } else if (s.armed) {
      armBtn.textContent = "ARMED";
      $("arm-hint").textContent = "ВНИМАНИЕ: двигатели вооружены (ARMED). Стики активны!";
    } else if (axThr > 0.05) {
      armBtn.textContent = "ARM";
      $("arm-hint").textContent = "ARM заблокирован: опустите газ (CH3) до 5% или ниже.";
    } else {
      armBtn.textContent = "ARM";
      $("arm-hint").textContent = "Готово: двухшаговый ARM (кнопка или клавиша G).";
    }

    // Обновление диагностики в окне ТЕСТ, если она пришла с борта.
    if (s.last_diag) {
      renderDiagSummary(s.last_diag);
      if ($("diag-output")) {
        $("diag-output").textContent = JSON.stringify(s.last_diag, null, 2);
      }
    }
    if (s.last_motor && $("motor-result")) {
      const mData = s.last_motor.data || {};
      $("motor-result").textContent = mData.msg || JSON.stringify(s.last_motor);
    }
  }

  // Открывает WebSocket и настраивает автопереподключение с heartbeat.
  function openWebSocket() {
    if (app.wsReconnectTimer) {
      clearTimeout(app.wsReconnectTimer);
      app.wsReconnectTimer = null;
    }
    if (app.ws) {
      try { app.ws.close(); } catch (_err) {}
    }
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const basePath = location.pathname.endsWith("/") ? location.pathname : (location.pathname + "/");
    const ws = new WebSocket(proto + "//" + location.host + basePath + "ws");
    app.ws = ws;
    $("ws-status").textContent = "WS: подключение...";

    ws.addEventListener("open", function () {
      $("ws-status").textContent = "WS: онлайн";
      logLocal("OK", "WebSocket подключён");
      if (app.hbTimer) clearInterval(app.hbTimer);
      app.hbTimer = setInterval(function () {
        wsSend({ type: "heartbeat" });
      }, 500);
    });

    ws.addEventListener("message", function (ev) {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "state") renderState(msg.data);
        else if (msg.type === "error") logLocal("ERROR", msg.error || "Ошибка команды");
      } catch (_err) {}
    });

    ws.addEventListener("close", function () {
      $("ws-status").textContent = "WS: переподключение...";
      if (app.hbTimer) { clearInterval(app.hbTimer); app.hbTimer = null; }
      if (app.user) {
        app.wsReconnectTimer = setTimeout(openWebSocket, 1500);
      }
    });
  }

  // Включает главный экран пульта после успешного входа.
  async function enterApp(user) {
    app.user = user;
    $("login-view").hidden = true;
    $("app-view").hidden = false;
    drawHorizon(0, 0);

    try {
      const sRes = await apiFetch("api/settings/schema");
      app.settingsSchema = sRes.schema;
    } catch (_err) {}
    try {
      const cfg = await apiFetch("api/settings");
      applyUiSettings(cfg.settings);
    } catch (err) {
      logLocal("WARN", "Настройки не загружены: " + err.message);
    }
    try {
      const st = await apiFetch("api/state");
      renderState(st.state);
    } catch (err) {
      logLocal("WARN", "Состояние не загружено: " + err.message);
    }

    if (!app.axisCtrl && global.createAxisController) {
      app.axisCtrl = global.createAxisController({
        leftPad: $("stick-left"),
        rightPad: $("stick-right"),
        leftLabel: $("stick-left-val"),
        rightLabel: $("stick-right-val"),
        onSend: function (ax) {
          if (app.state.connected) {
            wsSend(Object.assign({ type: "axes" }, ax));
          }
        },
        onEstop: function () {
          apiFetch("api/estop", { method: "POST" })
            .then(function () { logLocal("WARN", "E-STOP активирован (Пробел)"); })
            .catch(function (e) { logLocal("ERROR", "Ошибка E-STOP: " + e.message); });
        },
        onArmKey: function () {
          if (!wsSend({ type: "arm" })) {
            logLocal("WARN", "WebSocket не подключён");
          }
        },
      });
      if (typeof app.axisCtrl.configure === "function") {
        app.axisCtrl.configure(app.settings);
      }
    }

    openWebSocket();
    if (global.initVdDialogs) global.initVdDialogs(app);
  }

  // Экспорт общих утилит для dialogs.js.
  app.$ = $;
  app.apiFetch = apiFetch;
  app.logLocal = logLocal;
  app.wsSend = wsSend;
  app.renderState = renderState;
  app.applyUiSettings = applyUiSettings;
  global.VD_APP = app;

  // Обработка формы входа.
  $("login-form").addEventListener("submit", async function (ev) {
    ev.preventDefault();
    const errBox = $("login-error");
    errBox.hidden = true;
    try {
      const res = await apiFetch("api/login", {
        method: "POST",
        body: { password: $("login-password").value },
      });
      $("login-password").value = "";
      await enterApp(res.user);
    } catch (err) {
      errBox.textContent = err.message;
      errBox.hidden = false;
    }
  });

  // Автопроверка существующей сессии при открытии страницы.
  (async function bootstrap() {
    if (global.SettingsUI) {
      app.deviceSettings = global.SettingsUI.loadDeviceConfig();
      global.SettingsUI.applyVisualSettings(app, app.deviceSettings);
    }
    try {
      const me = await apiFetch("api/me");
      await enterApp(me.user);
    } catch (_err) {
      $("login-view").hidden = false;
      $("app-view").hidden = true;
    }
  })();
})(window);
