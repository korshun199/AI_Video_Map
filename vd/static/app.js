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

  // Применяет тему, HUD и сетку из настроек.
  function applyUiSettings(s) {
    app.settings = Object.assign({}, app.settings, s || {});
    const theme = app.settings.active_theme === "light" ? "light" : "dark_aviation";
    document.documentElement.setAttribute("data-theme", theme);
    const hud = $("video-hud");
    const grid = $("video-grid");
    if (hud) hud.hidden = app.settings.hud_enabled === false;
    if (grid) grid.hidden = !app.settings.show_grid;
  }

  // Рисует авиагоризонт на canvas по крену (roll) и тангажу (pitch) в градусах.
  function drawHorizon(rollDeg, pitchDeg) {
    const canvas = $("horizon-canvas");
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    const w = canvas.width;
    const h = canvas.height;
    const r = w / 2;

    ctx.save();
    ctx.clearRect(0, 0, w, h);
    ctx.beginPath();
    ctx.arc(r, r, r - 2, 0, Math.PI * 2);
    ctx.clip();

    ctx.translate(r, r);
    ctx.rotate((-rollDeg * Math.PI) / 180);
    const pitchPx = Math.max(-55, Math.min(55, pitchDeg * 1.8));

    // Небо и земля.
    ctx.fillStyle = "#1d4f7a";
    ctx.fillRect(-w, -h * 2 + pitchPx, w * 2, h * 2);
    ctx.fillStyle = "#5c3d24";
    ctx.fillRect(-w, pitchPx, w * 2, h * 2);

    // Линия горизонта и риски тангажа.
    ctx.strokeStyle = "#e6edf5";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(-w, pitchPx);
    ctx.lineTo(w, pitchPx);
    ctx.stroke();

    ctx.lineWidth = 1;
    ctx.strokeStyle = "rgba(230,237,245,0.6)";
    [-20, -10, 10, 20].forEach(function (deg) {
      const y = pitchPx - deg * 1.8;
      ctx.beginPath();
      ctx.moveTo(-18, y);
      ctx.lineTo(18, y);
      ctx.stroke();
    });
    ctx.restore();

    // Неподвижная метка самолёта в центре.
    ctx.save();
    ctx.strokeStyle = "#fbbf24";
    ctx.lineWidth = 2.5;
    ctx.beginPath();
    ctx.moveTo(r - 24, r);
    ctx.lineTo(r - 6, r);
    ctx.moveTo(r + 6, r);
    ctx.lineTo(r + 24, r);
    ctx.moveTo(r, r - 3);
    ctx.lineTo(r, r + 3);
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
    $("t-amp").textContent = Number(tlm.batt_a || 0).toFixed(2) + " А";
    drawHorizon(roll, pitch);

    // HUD и видео.
    $("hud-mode").textContent = s.mode_name || "STABILIZE";
    $("hud-alt").textContent = alt.toFixed(2) + " м";
    $("hud-yaw").textContent = yaw.toFixed(0) + "°";
    $("hud-rp").textContent = "R " + roll.toFixed(1) + "° / P " + pitch.toFixed(1) + "°";
    $("hud-fps").textContent = Number(vid.fps || 0).toFixed(1) + " fps";
    $("video-meta").textContent = "кадров: " + Number(vid.frames_rx || 0) + (s.video_profile ? " · " + s.video_profile : "");
    $("esp-state").textContent = s.esp_led_state || "—";
    syncVideoStream(vid.active, vid.running);

    // Подсветка активного режима и подсказка ARM.
    document.querySelectorAll(".mode-btn").forEach(function (btn) {
      btn.classList.toggle("is-active", btn.getAttribute("data-mode") === s.mode_name);
    });
    const armBtn = $("btn-arm");
    if (s.arm_confirm_pending) {
      armBtn.textContent = "ПОДТВЕРДИ (" + Number(s.arm_confirm_left_s || 0).toFixed(1) + "с)";
      $("arm-hint").textContent = "Нажмите повторно для подтверждения ARM!";
    } else {
      armBtn.textContent = "ARM";
      $("arm-hint").textContent = s.armed
        ? "ВНИМАНИЕ: двигатели вооружены (ARMED)."
        : "Двухшаговый ARM работает только при газе ≤ 5%.";
    }

    // Обновление диагностики в окне ТЕСТ, если она пришла с борта.
    if (s.last_diag && $("diag-output")) {
      $("diag-output").textContent = JSON.stringify(s.last_diag, null, 2);
    }
    if (s.last_motor && $("motor-result")) {
      $("motor-result").textContent = "Последний тест мотора: " + JSON.stringify(s.last_motor);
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
      });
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
    try {
      const me = await apiFetch("api/me");
      await enterApp(me.user);
    } catch (_err) {
      $("login-view").hidden = false;
      $("app-view").hidden = true;
    }
  })();
})(window);
