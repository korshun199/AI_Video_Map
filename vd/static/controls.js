/* Модуль управления осями: виртуальные стики (мышь/тач) и клавиатура.
 * Все значения нормализованы: roll/pitch/yaw в [-1..1], throttle в [0..1].
 */
(function (global) {
  "use strict";

  // Ограничивает число заданным диапазоном [min, max].
  function clamp(val, min, max) {
    return Math.max(min, Math.min(max, val));
  }

  // Создаёт контроллер виртуальных стиков и клавиатуры для веб-пульта.
  function createAxisController(options) {
    // Текущие значения осей управления.
    const axes = { roll: 0, pitch: 0, yaw: 0, throttle: 0 };
    // Состояние зажатых клавиш клавиатуры.
    const pressedKeys = new Set();
    // Элементы интерфейса стиков.
    const leftPad = options.leftPad;
    const rightPad = options.rightPad;
    const leftKnob = leftPad ? leftPad.querySelector(".stick-knob") : null;
    const rightKnob = rightPad ? rightPad.querySelector(".stick-knob") : null;
    const leftLabel = options.leftLabel;
    const rightLabel = options.rightLabel;
    // Активные идентификаторы касаний для раздельного мультитача двумя пальцами.
    const activePointers = { left: null, right: null };
    const dragging = { left: false, right: false };
    // Колбэки отправки осей, аварийной остановки и клавиши ARM/DISARM.
    const onSend = options.onSend || function () {};
    const onEstop = options.onEstop || function () {};
    const onArmKey = options.onArmKey || function () {};
    // Настраиваемые параметры кривой, чувствительности и возврата стиков.
    const tuning = {
      deadzone: 0.04,
      expo: 0.0,
      rateScale: 1.0,
      throttleStep: 0.02,
      springReturn: true,
    };

    // Применяет мёртвую зону, экспоненту и масштаб к центрированной оси [-1..1].
    function shapeAxis(raw) {
      const dz = clamp(Number(tuning.deadzone) || 0, 0, 0.25);
      const abs = Math.abs(raw);
      if (abs <= dz) return 0;
      const norm = (abs - dz) / Math.max(0.01, 1 - dz);
      const expo = clamp(Number(tuning.expo) || 0, 0, 0.8);
      const curved = norm * (1 - expo) + norm * norm * norm * expo;
      const scale = clamp(Number(tuning.rateScale) || 1, 0.3, 1.0);
      return Math.sign(raw) * clamp(curved * scale, 0, 1);
    }

    // Обновляет настройки стиков на лету из окна «Настройки».
    function configure(cfg) {
      if (!cfg) return;
      if (cfg.stick_deadzone !== undefined) tuning.deadzone = clamp(Number(cfg.stick_deadzone) || 0, 0, 0.25);
      if (cfg.stick_expo !== undefined) tuning.expo = clamp(Number(cfg.stick_expo) || 0, 0, 0.8);
      if (cfg.stick_rate_scale !== undefined) tuning.rateScale = clamp(Number(cfg.stick_rate_scale) || 1, 0.3, 1.0);
      if (cfg.throttle_step !== undefined) tuning.throttleStep = clamp(Number(cfg.throttle_step) || 0.02, 0.005, 0.08);
      if (cfg.stick_spring_return !== undefined) tuning.springReturn = cfg.stick_spring_return !== false;
    }

    // Обновляет положение ручек стиков и текстовые подписи осей.
    function render() {
      if (leftKnob && leftPad) {
        const lx = 50 + axes.yaw * 38;
        const ly = 50 + (1 - axes.throttle * 2) * 38;
        leftKnob.style.left = clamp(lx, 12, 88) + "%";
        leftKnob.style.top = clamp(ly, 12, 88) + "%";
      }
      if (rightKnob && rightPad) {
        const rx = 50 + axes.roll * 38;
        const ry = 50 - axes.pitch * 38;
        rightKnob.style.left = clamp(rx, 12, 88) + "%";
        rightKnob.style.top = clamp(ry, 12, 88) + "%";
      }
      if (leftLabel) {
        leftLabel.textContent = "T:" + axes.throttle.toFixed(2) + " Y:" + axes.yaw.toFixed(2);
      }
      if (rightLabel) {
        rightLabel.textContent = "R:" + axes.roll.toFixed(2) + " P:" + axes.pitch.toFixed(2);
      }
    }

    // Немедленно сбрасывает все оси в безопасное нулевое состояние.
    function resetAxes(sendNow) {
      axes.roll = 0;
      axes.pitch = 0;
      axes.yaw = 0;
      axes.throttle = 0;
      render();
      if (sendNow !== false) {
        onSend({ roll: 0, pitch: 0, yaw: 0, throttle: 0, source: "reset" });
      }
    }

    // Преобразует координаты указателя внутри площадки стика в оси.
    function applyPointer(side, pad, clientX, clientY) {
      const rect = pad.getBoundingClientRect();
      const radius = Math.max(10, rect.width / 2 - 14);
      const nx = clamp((clientX - (rect.left + rect.width / 2)) / radius, -1, 1);
      const ny = clamp((clientY - (rect.top + rect.height / 2)) / radius, -1, 1);
      if (side === "left") {
        axes.yaw = shapeAxis(nx);
        axes.throttle = clamp((1 - ny) / 2, 0, 1);
      } else {
        axes.roll = shapeAxis(nx);
        axes.pitch = shapeAxis(-ny);
      }
      render();
    }

    // Подключает pointer-события (мышь и мультитач двумя пальцами) к площадке стика.
    function bindPad(side, pad) {
      if (!pad) return;
      pad.addEventListener("pointerdown", function (ev) {
        if (activePointers[side] !== null) return;
        ev.preventDefault();
        activePointers[side] = ev.pointerId;
        dragging[side] = true;
        try { pad.setPointerCapture(ev.pointerId); } catch (_err) {}
        applyPointer(side, pad, ev.clientX, ev.clientY);
      });
      pad.addEventListener("pointermove", function (ev) {
        if (activePointers[side] !== ev.pointerId) return;
        ev.preventDefault();
        applyPointer(side, pad, ev.clientX, ev.clientY);
      });
      function release(ev) {
        if (ev && activePointers[side] !== null && activePointers[side] !== ev.pointerId) return;
        if (!dragging[side]) return;
        activePointers[side] = null;
        dragging[side] = false;
        // Пружинный возврат (если включён): yaw/roll/pitch в 0, газ оставляем как есть.
        if (tuning.springReturn) {
          if (side === "left") {
            axes.yaw = 0;
          } else {
            axes.roll = 0;
            axes.pitch = 0;
          }
        }
        render();
      }
      pad.addEventListener("pointerup", release);
      pad.addEventListener("pointercancel", release);
      pad.addEventListener("lostpointercapture", release);
    }

    // Проверяет, находится ли фокус в текстовом поле ввода.
    function isTypingTarget(el) {
      if (!el) return false;
      const tag = (el.tagName || "").toUpperCase();
      return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
    }

    // Обновляет оси с клавиатуры (газ — плавное удержание W/S, остальное — мгновенно).
    function stepKeyboard(_dt) {
      const thStep = clamp(Number(tuning.throttleStep) || 0.02, 0.005, 0.08);
      if (pressedKeys.has("KeyW")) axes.throttle = clamp(axes.throttle + thStep, 0, 1);
      if (pressedKeys.has("KeyS")) axes.throttle = clamp(axes.throttle - thStep, 0, 1);

      const kMag = 0.6 * clamp(Number(tuning.rateScale) || 1, 0.3, 1.0);
      if (!dragging.left) {
        const yRaw = (pressedKeys.has("KeyD") ? 1 : 0) - (pressedKeys.has("KeyA") ? 1 : 0);
        if (yRaw !== 0 || tuning.springReturn) axes.yaw = yRaw * kMag;
      }
      if (!dragging.right) {
        const rRaw = (pressedKeys.has("ArrowRight") ? 1 : 0) - (pressedKeys.has("ArrowLeft") ? 1 : 0);
        const pRaw = (pressedKeys.has("ArrowUp") ? 1 : 0) - (pressedKeys.has("ArrowDown") ? 1 : 0);
        if (rRaw !== 0 || tuning.springReturn) axes.roll = rRaw * kMag;
        if (pRaw !== 0 || tuning.springReturn) axes.pitch = pRaw * kMag;
      }
      render();
    }

    document.addEventListener("keydown", function (ev) {
      if (isTypingTarget(ev.target)) return;
      if (ev.code === "Space") {
        ev.preventDefault();
        resetAxes(false);
        onEstop();
        return;
      }
      if (ev.code === "KeyG" && !ev.repeat) {
        ev.preventDefault();
        onArmKey();
        return;
      }
      if (["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].indexOf(ev.code) >= 0) {
        ev.preventDefault();
      }
      pressedKeys.add(ev.code);
    });

    document.addEventListener("keyup", function (ev) {
      pressedKeys.delete(ev.code);
    });

    window.addEventListener("blur", function () {
      pressedKeys.clear();
      activePointers.left = null;
      activePointers.right = null;
      dragging.left = false;
      dragging.right = false;
      axes.yaw = 0;
      axes.roll = 0;
      axes.pitch = 0;
      render();
    });

    bindPad("left", leftPad);
    bindPad("right", rightPad);
    render();

    // Таймер 20 Гц для плавного шага клавиатуры и отправки осей по WebSocket.
    const timer = window.setInterval(function () {
      stepKeyboard(0.05);
      const source = dragging.left || dragging.right ? "touch" : "keyboard";
      onSend({
        roll: Number(axes.roll.toFixed(3)),
        pitch: Number(axes.pitch.toFixed(3)),
        yaw: Number(axes.yaw.toFixed(3)),
        throttle: Number(axes.throttle.toFixed(3)),
        source: source,
      });
    }, 50);

    return {
      getAxes: function () { return Object.assign({}, axes); },
      reset: resetAxes,
      configure: configure,
      destroy: function () { window.clearInterval(timer); },
    };
  }

  global.createAxisController = createAxisController;
})(window);
