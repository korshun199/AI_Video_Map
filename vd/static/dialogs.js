/* Обработчики кнопок пульта, журнала событий и модальных окон «ТЕСТ» / «Настройки». */
(function (global) {
  "use strict";

  // Загружает мини-ленту последних скриншотов с сервера.
  async function loadScreenshots(app) {
    const strip = app.$("shots-strip");
    if (!strip) return;
    try {
      const res = await app.apiFetch("api/screenshots?limit=4");
      const items = res.screenshots || [];
      strip.innerHTML = "";
      if (!items.length) {
        const empty = document.createElement("span");
        empty.className = "muted small";
        empty.textContent = "Снимков пока нет";
        strip.appendChild(empty);
        return;
      }
      items.forEach(function (rec) {
        const link = document.createElement("a");
        link.href = "api/screenshots/" + rec.id;
        link.target = "_blank";
        link.rel = "noopener";
        link.title = "#" + rec.id + " · " + (rec.created_at || "");
        const img = document.createElement("img");
        img.className = "shot-thumb";
        img.src = "api/screenshots/" + rec.id;
        img.alt = "Скриншот #" + rec.id;
        link.appendChild(img);
        strip.appendChild(link);
      });
    } catch (_err) {}
  }

  // Загружает журнал событий с сервера и рисует его в нижней панели.
  async function loadEvents(app) {
    const box = app.$("event-log");
    if (!box) return;
    try {
      const res = await app.apiFetch("api/events?limit=120");
      box.innerHTML = "";
      (res.events || []).forEach(function (ev) {
        const row = document.createElement("div");
        const lvl = ev.level || "INFO";
        row.className = "log-line lvl-" + lvl;
        const ts = ev.created_at || "";
        const src = ev.source || "sys";
        row.textContent = "[" + ts + "] [" + lvl + "] [" + src + "] " + (ev.message || "");
        box.appendChild(row);
      });
      box.scrollTop = box.scrollHeight;
    } catch (err) {
      app.logLocal("WARN", "Не удалось загрузить журнал: " + err.message);
    }
  }

  // Заполняет форму настроек текущими значениями из app.settings.
  function fillSettingsForm(app) {
    const s = app.settings || {};
    app.$("set-host").value = s.target_host || "10.77.0.2";
    app.$("set-port").value = s.target_port || 14600;
    app.$("set-vport").value = s.video_port || 14610;
    app.$("set-rate").value = s.rate_hz || 25;
    app.$("set-theme").value = s.active_theme || "dark_aviation";
    app.$("set-vprof").value = s.auto_start_profile || "ppp";
    app.$("set-hud").checked = s.hud_enabled !== false;
    app.$("set-grid").checked = !!s.show_grid;
  }

  // Один раз навешивает все обработчики интерфейса пульта.
  let initialized = false;
  function initVdDialogs(app) {
    if (initialized) {
      loadEvents(app);
      return;
    }
    initialized = true;
    const $ = app.$;

    // Закрытие модальных окон по кнопке ✕.
    document.querySelectorAll("[data-close]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const dlg = $(btn.getAttribute("data-close"));
        if (dlg && dlg.open) dlg.close();
      });
    });

    // Подключение / отключение UDP-моста и видео.
    $("btn-connect").addEventListener("click", async function () {
      try {
        if (app.state.connected) {
          const res = await app.apiFetch("api/disconnect", { method: "POST" });
          app.renderState(res.state);
          app.logLocal("INFO", "Канал отключён");
        } else {
          const s = app.settings || {};
          const res = await app.apiFetch("api/connect", {
            method: "POST",
            body: {
              target_host: s.target_host || "10.77.0.2",
              target_port: Number(s.target_port || 14600),
              video_port: Number(s.video_port || 14610),
              rate_hz: Number(s.rate_hz || 25),
            },
          });
          app.renderState(res.state);
          app.logLocal("OK", "Подключение запущено");
        }
      } catch (err) {
        app.logLocal("ERROR", "Ошибка соединения: " + err.message);
      }
    });

    // Выход из учётной записи.
    $("btn-logout").addEventListener("click", async function () {
      try {
        await app.apiFetch("api/logout", { method: "POST" });
      } catch (_err) {}
      app.user = null;
      if (app.ws) { try { app.ws.close(); } catch (_e) {} }
      $("app-view").hidden = true;
      $("login-view").hidden = false;
    });

    // Режимы полёта.
    document.querySelectorAll(".mode-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const mode = btn.getAttribute("data-mode");
        if (!app.wsSend({ type: "mode", mode: mode })) {
          app.logLocal("WARN", "WebSocket не подключён");
        }
      });
    });

    // ARM / DISARM / E-STOP / сброс стиков.
    $("btn-arm").addEventListener("click", function () {
      if (!app.wsSend({ type: "arm" })) app.logLocal("WARN", "WebSocket не подключён");
    });
    $("btn-disarm").addEventListener("click", function () {
      if (!app.wsSend({ type: "disarm" })) app.logLocal("WARN", "WebSocket не подключён");
    });
    $("btn-estop").addEventListener("click", async function () {
      if (app.axisCtrl) app.axisCtrl.reset(false);
      try {
        const res = await app.apiFetch("api/estop", { method: "POST" });
        app.renderState(res.state);
        app.logLocal("WARN", "E-STOP активирован");
      } catch (err) {
        app.logLocal("ERROR", "Ошибка E-STOP: " + err.message);
      }
    });
    $("btn-reset-axes").addEventListener("click", function () {
      if (app.axisCtrl) app.axisCtrl.reset(true);
    });

    // Профили видео.
    document.querySelectorAll("[data-video]").forEach(function (btn) {
      btn.addEventListener("click", async function () {
        const profile = btn.getAttribute("data-video");
        try {
          await app.apiFetch("api/video/ctrl", { method: "POST", body: { profile: profile } });
          app.logLocal("OK", "Профиль видео: " + profile);
        } catch (err) {
          app.logLocal("ERROR", "Ошибка видео: " + err.message);
        }
      });
    });

    // Скриншот с текущего видеокадра.
    $("btn-shot").addEventListener("click", async function () {
      try {
        const res = await app.apiFetch("api/screenshots", { method: "POST", body: { note: "web" } });
        app.logLocal("OK", "Скриншот сохранён (#" + res.screenshot.id + ")");
        loadScreenshots(app);
      } catch (err) {
        app.logLocal("ERROR", "Скриншот не сохранён: " + err.message);
      }
    });

    // Переключение размера окна видео (Компактно / Крупно).
    $("btn-video-size").addEventListener("click", function () {
      const grid = document.querySelector(".main-grid");
      if (!grid) return;
      const large = grid.classList.toggle("video-large");
      $("btn-video-size").textContent = large ? "Компактно" : "Крупно";
    });
    $("btn-refresh-shots").addEventListener("click", function () { loadScreenshots(app); });

    // Мобильные нижние вкладки: Пульт / Снимки / Журнал.
    const appShell = $("app-view");
    document.querySelectorAll("[data-mob-tab]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const tab = btn.getAttribute("data-mob-tab");
        appShell.classList.remove("mob-tab-pilot", "mob-tab-shots", "mob-tab-log");
        appShell.classList.add("mob-tab-" + tab);
        document.querySelectorAll("[data-mob-tab]").forEach(function (b) {
          b.classList.toggle("is-active", b === btn);
        });
        if (tab === "shots") loadScreenshots(app);
        if (tab === "log") loadEvents(app);
      });
    });

    // Светофор ESP32.
    async function triggerEspLed() {
      try {
        const res = await app.apiFetch("api/esp_led", { method: "POST", body: { mode: "cycle" } });
        app.logLocal("OK", "ESP LED: " + res.esp_led_state);
      } catch (err) {
        app.logLocal("ERROR", "ESP LED ошибка: " + err.message);
      }
    }
    $("btn-esp-led").addEventListener("click", triggerEspLed);
    $("btn-esp-cycle").addEventListener("click", triggerEspLed);

    // Окно ТЕСТ: автоопрос датчиков при открытии и безопасная проверка моторов.
    $("btn-open-test").addEventListener("click", function () {
      $("dlg-test").showModal();
      if (app.state.connected) {
        app.apiFetch("api/test/diag", { method: "POST" }).catch(function () {});
      }
    });
    $("btn-diag-sensors").addEventListener("click", async function () {
      try {
        const res = await app.apiFetch("api/test/diag", { method: "POST" });
        app.logLocal("OK", "Запрос DIAG_SENSORS отправлен (seq=" + res.seq + ")");
      } catch (err) {
        app.logLocal("ERROR", "DIAG_SENSORS: " + err.message);
      }
    });
    $("btn-motor-start").addEventListener("click", async function () {
      const propsRemoved = $("chk-props-removed").checked;
      if (!propsRemoved) {
        $("motor-result").textContent = "Ошибка: сначала подтвердите, что пропеллеры сняты.";
        return;
      }
      try {
        const res = await app.apiFetch("api/test/motor", {
          method: "POST",
          body: {
            motor: Number($("motor-idx").value),
            pct: Number($("motor-pct").value),
            duration_s: Number($("motor-sec").value),
            props_removed: true,
          },
        });
        $("motor-result").textContent = "Команда отправлена (seq=" + res.seq + ")";
        app.logLocal("WARN", "Запущен тест мотора #" + $("motor-idx").value);
      } catch (err) {
        $("motor-result").textContent = "Ошибка: " + err.message;
        app.logLocal("ERROR", "Тест мотора: " + err.message);
      }
    });
    $("btn-motor-stop").addEventListener("click", async function () {
      try {
        await app.apiFetch("api/test/motor", { method: "POST", body: { action: "stop" } });
        $("motor-result").textContent = "Отправлен СТОП моторов.";
      } catch (err) {
        $("motor-result").textContent = "Ошибка СТОП: " + err.message;
      }
    });

    // Окно Настройки и смена пароля.
    $("btn-open-settings").addEventListener("click", function () {
      fillSettingsForm(app);
      $("settings-msg").textContent = "";
      $("pwd-msg").textContent = "";
      $("dlg-settings").showModal();
    });
    $("settings-form").addEventListener("submit", async function (ev) {
      ev.preventDefault();
      try {
        const res = await app.apiFetch("api/settings", {
          method: "POST",
          body: {
            target_host: $("set-host").value.trim(),
            target_port: Number($("set-port").value),
            video_port: Number($("set-vport").value),
            rate_hz: Number($("set-rate").value),
            active_theme: $("set-theme").value,
            auto_start_profile: $("set-vprof").value,
            hud_enabled: $("set-hud").checked,
            show_grid: $("set-grid").checked,
          },
        });
        app.applyUiSettings(res.settings);
        $("settings-msg").textContent = "Сохранено!";
        app.logLocal("OK", "Настройки сохранены");
      } catch (err) {
        $("settings-msg").textContent = "Ошибка: " + err.message;
      }
    });
    $("btn-change-pwd").addEventListener("click", async function () {
      try {
        await app.apiFetch("api/password", {
          method: "POST",
          body: { old_password: $("pwd-old").value, new_password: $("pwd-new").value },
        });
        $("pwd-old").value = "";
        $("pwd-new").value = "";
        $("pwd-msg").textContent = "Пароль обновлён!";
        app.logLocal("OK", "Пароль изменён");
      } catch (err) {
        $("pwd-msg").textContent = "Ошибка: " + err.message;
      }
    });

    // Журнал событий.
    $("btn-refresh-events").addEventListener("click", function () { loadEvents(app); });
    $("btn-clear-events").addEventListener("click", async function () {
      try {
        await app.apiFetch("api/events/clear", { method: "POST" });
        $("event-log").innerHTML = "";
        app.logLocal("INFO", "Журнал очищен");
      } catch (err) {
        app.logLocal("ERROR", "Не удалось очистить журнал: " + err.message);
      }
    });

    loadEvents(app);
    loadScreenshots(app);
  }

  global.initVdDialogs = initVdDialogs;
})(window);
