/* Совмещение слоя ориентиров с Google Maps и поиск стоп-кадра. */
'use strict';
const $ = id => document.getElementById(id);
const state = {
  mapName: '', nodes: [], center: {x: 0, y: 0}, span: 1,
  layer: 'y', mode: 'gmap', gmap: {nx: .61, ny: .35, zoom: 14, rotDeg: 0},
  track: {cx: 0, cy: 0, scale: 80}, tiles: new Map(), marker: null,
  drag: null, scene: {}, seeking: false, opened: false, locating: false, centeredResult: null
};

/* Выполняет запрос и передаёт человеку понятную ошибку сервера. */
async function api(url, body) {
  const response = await fetch(url, body === undefined ? {} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `Ошибка сервера ${response.status}`);
  return data;
}
function report(message, error = false) {
  $('statusLine').textContent = message;
  $('statusLine').style.color = error ? '#fca5a5' : '#22c55e';
}
function safely(fn) { return async (...args) => { try { await fn(...args); } catch (e) { report(e.message, true); } }; }
function worldSize(zoom) { return 256 * Math.pow(2, zoom); }
function latLonToNorm(lat, lon) {
  const sin = Math.sin(Math.max(-85.05, Math.min(85.05, lat)) * Math.PI / 180);
  return [(lon + 180) / 360, .5 - Math.log((1 + sin) / (1 - sin)) / (4 * Math.PI)];
}
function normToLatLon(nx, ny) {
  return [180 / Math.PI * Math.atan(Math.sinh(Math.PI - 2 * Math.PI * ny)), nx * 360 - 180];
}
function screenToNorm(dx, dy) {
  const rad = -state.gmap.rotDeg * Math.PI / 180, size = worldSize(state.gmap.zoom);
  return [(dx * Math.cos(rad) - dy * Math.sin(rad)) / size, (dx * Math.sin(rad) + dy * Math.cos(rad)) / size];
}
function nodeToScreen(node, w, h) {
  return [w / 2 + state.track.cx + (node.pose.x - state.center.x) * state.track.scale,
    h / 2 + state.track.cy + (node.pose.y - state.center.y) * state.track.scale];
}
/* Перемещает оба слоя так, чтобы найденный узел оказался в центре карты. */
function centerFoundNode(nodeId) {
  const node = state.nodes.find(n => n.id === nodeId);
  const rect = $('mapCanvas').parentElement.getBoundingClientRect();
  if (!node || !rect.width || !rect.height) return false;
  const [x, y] = nodeToScreen(node, rect.width, rect.height);
  const dx = x - rect.width / 2, dy = y - rect.height / 2;
  const [nx, ny] = screenToNorm(dx, dy);
  state.track.cx -= dx; state.track.cy -= dy;
  state.gmap.nx += nx; state.gmap.ny += ny;
  syncControls(); autosave();
  return true;
}
function resetPoints() {
  const r = $('mapCanvas').parentElement.getBoundingClientRect();
  state.track = {cx: 0, cy: 0, scale: Math.max(120, Math.min(r.width || 600, r.height || 500) - 90) / Math.max(state.span, .1)};
}
function tile(layer, z, x, y) {
  const key = `${layer}/${z}/${x}/${y}`;
  if (!state.tiles.has(key)) {
    const img = new Image(), entry = {img, ready: false};
    state.tiles.set(key, entry);
    img.onload = () => { entry.ready = true; drawMap(); };
    img.src = `/gmap/${key}`;
  }
  const entry = state.tiles.get(key);
  return entry.ready ? entry.img : null;
}
function drawGoogle(ctx, w, h) {
  if (state.layer === 'off') return;
  const z = Math.max(2, Math.min(19, Math.round(state.gmap.zoom))), count = 1 << z;
  const size = worldSize(state.gmap.zoom), tileSize = size / count, radius = Math.hypot(w, h) / 2;
  const minX = Math.max(0, Math.floor((state.gmap.nx * size - radius) / tileSize));
  const maxX = Math.min(count - 1, Math.floor((state.gmap.nx * size + radius) / tileSize));
  const minY = Math.max(0, Math.floor((state.gmap.ny * size - radius) / tileSize));
  const maxY = Math.min(count - 1, Math.floor((state.gmap.ny * size + radius) / tileSize));
  if ((maxX - minX + 1) * (maxY - minY + 1) > 81) return;
  ctx.save(); ctx.translate(w / 2, h / 2); ctx.rotate(state.gmap.rotDeg * Math.PI / 180);
  for (let x = minX; x <= maxX; x++) for (let y = minY; y <= maxY; y++) {
    const px = x * tileSize - state.gmap.nx * size, py = y * tileSize - state.gmap.ny * size;
    const img = tile(state.layer, z, x, y);
    if (img) ctx.drawImage(img, px, py, tileSize + .6, tileSize + .6);
    else { ctx.strokeStyle = 'rgba(100,116,139,.2)'; ctx.strokeRect(px, py, tileSize, tileSize); }
  }
  ctx.restore();
}
/* Рисует оси от найденного узла, а до определения — от центра слоя точек. */
function drawAxes(ctx, w, h) {
  const scale = state.track.scale;
  if (!Number.isFinite(scale) || scale <= 0 || !state.nodes.length) return;
  const foundNode = state.nodes.find(n => n.id === state.marker);
  const [originX, originY] = foundNode ? nodeToScreen(foundNode, w, h) : [w / 2 + state.track.cx, h / 2 + state.track.cy];
  const rawStep = 70 / scale, magnitude = Math.pow(10, Math.floor(Math.log10(rawStep)));
  const fraction = rawStep / magnitude;
  const step = (fraction <= 1 ? 1 : fraction <= 2 ? 2 : fraction <= 5 ? 5 : 10) * magnitude;
  const pixelStep = step * scale;
  if (!Number.isFinite(pixelStep) || pixelStep <= 0) return;

  ctx.save();
  ctx.lineWidth = 1.3;
  ctx.strokeStyle = 'rgba(125, 211, 252, 0.85)';
  ctx.beginPath();
  ctx.moveTo(0, originY); ctx.lineTo(w, originY);
  ctx.moveTo(originX, 0); ctx.lineTo(originX, h);
  ctx.stroke();
  ctx.font = '11px sans-serif';
  ctx.fillStyle = '#e0f2fe';
  ctx.lineWidth = 3;
  ctx.strokeStyle = 'rgba(0, 0, 0, 0.85)';
  const label = (value, x, y) => {
    const text = Math.abs(value) < step / 1000 ? '0' : String(Number(value.toPrecision(4)));
    ctx.strokeText(text, x, y); ctx.fillText(text, x, y);
  };
  if (originY >= 0 && originY <= h) {
    for (let i = Math.ceil(-originX / pixelStep); i <= Math.floor((w - originX) / pixelStep); i++) {
      const x = originX + i * pixelStep;
      ctx.beginPath(); ctx.moveTo(x, originY - 5); ctx.lineTo(x, originY + 5);
      ctx.lineWidth = 1.3; ctx.strokeStyle = 'rgba(125, 211, 252, 0.85)'; ctx.stroke();
      ctx.lineWidth = 3; ctx.strokeStyle = 'rgba(0, 0, 0, 0.85)';
      label(i * step, x + 3, Math.min(h - 3, originY + 18));
    }
  }
  if (originX >= 0 && originX <= w) {
    for (let i = Math.ceil(-originY / pixelStep); i <= Math.floor((h - originY) / pixelStep); i++) {
      if (i === 0) continue;
      const y = originY + i * pixelStep;
      ctx.beginPath(); ctx.moveTo(originX - 5, y); ctx.lineTo(originX + 5, y);
      ctx.lineWidth = 1.3; ctx.strokeStyle = 'rgba(125, 211, 252, 0.85)'; ctx.stroke();
      ctx.lineWidth = 3; ctx.strokeStyle = 'rgba(0, 0, 0, 0.85)';
      label(i * step, Math.min(w - 32, originX + 8), y - 3);
    }
  }
  ctx.restore();
}
/* Отрисовывает оси, точки ИИ и найденный узел поверх подложки. */
function drawMap() {
  const canvas = $('mapCanvas'), rect = canvas.parentElement.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1, w = rect.width, h = rect.height;
  canvas.width = Math.max(1, Math.floor(w * dpr)); canvas.height = Math.max(1, Math.floor(h * dpr));
  const ctx = canvas.getContext('2d'); ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, w, h);
  drawGoogle(ctx, w, h);
  drawAxes(ctx, w, h);
  for (const n of state.nodes) {
    const [x, y] = nodeToScreen(n, w, h);
    ctx.beginPath(); ctx.arc(x, y, 3.2, 0, Math.PI * 2); ctx.fillStyle = '#e2e8f0'; ctx.fill();
    ctx.strokeStyle = '#0f172a'; ctx.lineWidth = 1; ctx.stroke();
  }
  const node = state.nodes.find(n => n.id === state.marker);
  if (node) {
    const [x, y] = nodeToScreen(node, w, h);
    ctx.fillStyle = 'rgba(34,197,94,.3)'; ctx.beginPath(); ctx.arc(x, y, 18, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = '#22c55e'; ctx.beginPath(); ctx.arc(x, y, 9, 0, Math.PI * 2); ctx.fill();
    ctx.strokeStyle = '#fff'; ctx.lineWidth = 2; ctx.stroke();
    ctx.fillStyle = '#fff'; ctx.font = 'bold 13px sans-serif'; ctx.fillText(`ИИ #${node.id}`, x + 13, y - 10);
  }
}
function syncControls() {
  $('rotRange').value = Math.round(state.gmap.rotDeg); $('rotVal').textContent = `${Math.round(state.gmap.rotDeg)}°`;
  $('pointsZoom').value = Math.log2(Math.max(1, Math.min(20000, state.track.scale)));
  $('pointsZoomVal').textContent = `×${Number(state.track.scale.toPrecision(3))}`;
  const zoom = $('zoomRange');
  if (state.mode === 'track') { zoom.min = '1'; zoom.max = '20000'; zoom.step = '1'; zoom.value = state.track.scale; $('zoomVal').textContent = `×${Math.round(state.track.scale)}`; }
  else { zoom.min = '2'; zoom.max = '19'; zoom.step = '.05'; zoom.value = state.gmap.zoom; $('zoomVal').textContent = state.gmap.zoom.toFixed(1); }
  const [lat, lon] = normToLatLon(state.gmap.nx, state.gmap.ny); $('coordInput').value = `${lat.toFixed(5)}, ${lon.toFixed(5)}`;
}
function setMode(mode) {
  state.mode = mode;
  for (const [id, value] of [['modeGmapBtn','gmap'], ['modeTrackBtn','track'], ['modeBothBtn','both']]) $(id).classList.toggle('btn-active', mode === value);
  $('mapHint').textContent = mode === 'gmap' ? 'Google Maps: ЛКМ — сдвиг | колесо — масштаб | ПКМ или Shift — поворот' :
    mode === 'track' ? 'Точки ИИ: ЛКМ — сдвиг | колесо — масштаб' : 'Слои сцеплены: ЛКМ — сдвиг | колесо — общий масштаб';
  syncControls();
}
function autosave() {
  try { if (state.mapName) localStorage.setItem(`aimap_view_${state.mapName}`, JSON.stringify({layer:state.layer, gmap:state.gmap, track:state.track})); } catch (_) { /* Доступ к локальному хранилищу необязателен. */ }
}
function applyView(view) {
  if (view.layer) { state.layer = view.layer; $('layerSelect').value = view.layer; }
  if (view.gmap && Number.isFinite(view.gmap.nx)) state.gmap = {...view.gmap};
  if (view.track && Number.isFinite(view.track.scale)) state.track = {...view.track};
  syncControls(); drawMap();
}
async function loadMap(name, skipAutosave = false) {
  if (!name) return;
  const data = await api(`/api/map?name=${encodeURIComponent(name)}`);
  state.mapName = name; state.nodes = data.graph.nodes || []; state.marker = null; state.centeredResult = null; state.scene = {};
  if (state.nodes.length) {
    const xs = state.nodes.map(n => n.pose.x), ys = state.nodes.map(n => n.pose.y);
    const minX = Math.min(...xs), maxX = Math.max(...xs), minY = Math.min(...ys), maxY = Math.max(...ys);
    state.center = {x:(minX + maxX) / 2, y:(minY + maxY) / 2}; state.span = Math.max(maxX - minX, maxY - minY, .1);
  }
  resetPoints();
  const [nx, ny] = latLonToNorm(47.2357, 39.7015); state.gmap = {nx, ny, zoom:13, rotDeg:0}; state.layer = 'y';
  let view = data.alignment;
  if (!skipAutosave) { try { view = JSON.parse(localStorage.getItem(`aimap_view_${name}`)) || view; } catch (_) {} }
  if (view) applyView(view); else applyView({layer:'y'});
  // Общая карта содержит список видео, у старых карт сохранено имя одного файла.
  const sourceLabel = data.manifest.sources?.length > 1
    ? `видео: ${data.manifest.sources.length}`
    : data.manifest.source_video;
  $('mapSummary').textContent = `${state.nodes.length} точек | ${sourceLabel}`;
  setMode('gmap'); drawMap();
}
async function savesList() {
  const data = await api('/api/saves'); const select = $('saveSelect'); select.replaceChildren(new Option('— Сцены —', ''));
  for (const item of data.saves || []) select.add(new Option(`${item.name} (${item.map_name})`, item.name));
}
async function applyScene(scene) {
  if (scene.map_name && scene.map_name !== state.mapName) {
    if (![...$('mapSelect').options].some(o => o.value === scene.map_name)) throw new Error('Карта сцены не найдена');
    $('mapSelect').value = scene.map_name; await loadMap(scene.map_name, true);
  }
  state.scene = {...scene}; applyView(scene); autosave();
}
function sceneData(name) { return {...state.scene, name, map_name:state.mapName, layer:state.layer, gmap:state.gmap, track:state.track}; }
/* Показывает только подтверждённое совпадение и время анализируемого кадра. */
function applyPlayer(st) {
  state.opened = st.opened; state.locating = st.locating;
  $('videoTitleLbl').textContent = st.video_name || 'Не открыто';
  $('playerTimeLbl').textContent = `${Number(st.video_time || 0).toFixed(1)}с`;
  $('playerDurLbl').textContent = `${Number(st.duration_sec || 0).toFixed(1)}с`;
  $('playerRange').max = st.duration_sec || 1;
  if (!state.seeking) $('playerRange').value = st.video_time || 0;
  for (const id of ['playBtn','stopBtn','locateBtn','playerRange']) $(id).disabled = !st.opened || st.locating;
  $('openLocalVideoBtn').disabled = st.locating; $('mapSelect').disabled = st.locating;
  const loc = st.loc || {}, locked = String(loc.status || '').startsWith('LOCKED') && loc.map_name === state.mapName;
  state.marker = locked ? loc.node_id : null;
  if (!locked) state.centeredResult = null;
  else {
    const resultKey = JSON.stringify([loc.map_name, loc.node_id, loc.video_time]);
    if (resultKey !== state.centeredResult && centerFoundNode(loc.node_id)) state.centeredResult = resultKey;
  }
  if (st.locating) $('resStatus').textContent = `Определяю позицию кадра ${Number(loc.video_time || 0).toFixed(1)}с…`;
  else if (locked) $('resStatus').textContent = `Точка ИИ #${loc.node_id} · кадр ${Number(loc.video_time || 0).toFixed(1)}с · совпадений: ${loc.inliers}`;
  else if (loc.status === 'ERROR') $('resStatus').textContent = `Ошибка: ${loc.error || 'не удалось определить позицию'}`;
  else if (loc.status === 'LOST' || loc.status === 'BLUR') $('resStatus').textContent = 'Позиция не определена. Выберите другой кадр.';
  else $('resStatus').textContent = st.opened ? 'Остановите видео и нажмите «Определить позицию».' : 'Откройте видео и остановите его в нужном месте.';
  drawMap();
}
async function pollPlayer() { applyPlayer(await api('/api/player/status')); }
async function openVideo(path) {
  if (!path) return;
  const st = await api('/api/player/open', {path, map_name:state.mapName}); applyPlayer(st);
  $('playerImg').src = `/player.mjpg?t=${Date.now()}`; report('Видео открыто.');
}

$('openLocalVideoBtn').onclick = safely(async () => { const data = await api('/api/player/pick_file', {}); if (data.path) await openVideo(data.path); });
$('playBtn').onclick = safely(async () => applyPlayer(await api('/api/player/play', {})));
$('stopBtn').onclick = safely(async () => applyPlayer(await api('/api/player/stop', {})));
$('locateBtn').onclick = safely(async () => applyPlayer(await api('/api/player/locate_now', {map_name:state.mapName})));
$('playerRange').oninput = () => { state.seeking = true; $('playerTimeLbl').textContent = `${Number($('playerRange').value).toFixed(1)}с`; };
$('playerRange').onchange = safely(async () => { try { applyPlayer(await api('/api/player/seek', {time_sec:Number($('playerRange').value)})); } finally { state.seeking = false; } });
$('mapSelect').onchange = safely(async () => loadMap($('mapSelect').value));
$('layerSelect').onchange = () => { state.layer = $('layerSelect').value; autosave(); drawMap(); };
$('modeGmapBtn').onclick = () => setMode('gmap'); $('modeTrackBtn').onclick = () => setMode('track'); $('modeBothBtn').onclick = () => setMode('both');
$('resetTrackBtn').onclick = () => { resetPoints(); syncControls(); autosave(); drawMap(); };
$('goCoordBtn').onclick = () => {
  const v = $('coordInput').value.trim().split(/[\s,;]+/).map(Number);
  if (v.length !== 2 || !v.every(Number.isFinite) || Math.abs(v[0]) > 85.05 || Math.abs(v[1]) > 180) { report('Введите широту и долготу в допустимом диапазоне.', true); return; }
  [state.gmap.nx, state.gmap.ny] = latLonToNorm(v[0], v[1]); autosave(); drawMap();
};
$('rotRange').oninput = () => { state.gmap.rotDeg = Number($('rotRange').value); syncControls(); autosave(); drawMap(); };
$('resetRotBtn').onclick = () => { state.gmap.rotDeg = 0; syncControls(); autosave(); drawMap(); };
function changeZoom(value) {
  if (state.mode === 'track') scalePoints(value);
  else {
    const zoom = Math.max(2, Math.min(19, value)), factor = Math.pow(2, zoom - state.gmap.zoom);
    if (state.mode === 'both') { state.track.scale *= factor; state.track.cx *= factor; state.track.cy *= factor; }
    state.gmap.zoom = zoom;
  }
  syncControls(); autosave(); drawMap();
}
/* Масштабирует слой ИИ вокруг найденного узла, сохраняя его положение. */
function scalePoints(value) {
  if (!Number.isFinite(value)) return;
  const scale = Math.max(1, Math.min(20000, value));
  const node = state.nodes.find(n => n.id === state.marker);
  if (node) {
    state.track.cx -= (node.pose.x - state.center.x) * (scale - state.track.scale);
    state.track.cy -= (node.pose.y - state.center.y) * (scale - state.track.scale);
  }
  state.track.scale = scale;
}
function changePointsZoom(value) {
  scalePoints(value); syncControls(); autosave(); drawMap();
}
$('pointsZoomOut').onclick = () => changePointsZoom(state.track.scale / 1.2);
$('pointsZoomIn').onclick = () => changePointsZoom(state.track.scale * 1.2);
$('pointsZoom').oninput = () => changePointsZoom(Math.pow(2, Number($('pointsZoom').value)));
$('zoomRange').oninput = () => changeZoom(Number($('zoomRange').value));
$('saveAlignBtn').onclick = safely(async () => { await api('/api/alignment', {map_name:state.mapName, layer:state.layer, gmap:state.gmap, track:state.track}); autosave(); report('Совмещение слоёв сохранено.'); });
$('saveSceneBtn').onclick = safely(async () => { const name = ($('saveNameInput').value || $('saveSelect').value || `scene_${state.mapName}`).trim(); await api('/api/saves/save', sceneData(name)); await savesList(); $('saveSelect').value = name; report(`Сцена «${name}» сохранена.`); });
$('loadSceneBtn').onclick = safely(async () => { const name = $('saveSelect').value; if (!name) return; const data = await api(`/api/saves/load?name=${encodeURIComponent(name)}`); await applyScene(data.scene); $('saveNameInput').value = name; report(`Сцена «${name}» загружена.`); });
$('delSceneBtn').onclick = safely(async () => { const name = $('saveSelect').value; if (!name || !confirm(`Удалить сцену «${name}»?`)) return; await api('/api/saves/delete', {name}); await savesList(); report(`Сцена «${name}» удалена.`); });
$('exportJsonBtn').onclick = () => { const name = $('saveNameInput').value || state.mapName; const url = URL.createObjectURL(new Blob([JSON.stringify(sceneData(name), null, 2)], {type:'application/json'})); const a = document.createElement('a'); a.href = url; a.download = `${name}.json`; a.click(); setTimeout(() => URL.revokeObjectURL(url), 1000); };
$('importJsonBtn').onclick = () => $('importJsonFile').click();
$('importJsonFile').onchange = safely(async event => { const file = event.target.files[0]; if (!file) return; try { await applyScene(JSON.parse(await file.text())); report(`Сцена из ${file.name} загружена.`); } finally { event.target.value = ''; } });
const canvas = $('mapCanvas');
canvas.addEventListener('contextmenu', event => event.preventDefault());
canvas.addEventListener('mousedown', event => { state.drag = {x:event.clientX, y:event.clientY, rotation:event.button === 2 || event.shiftKey, nx:state.gmap.nx, ny:state.gmap.ny, rot:state.gmap.rotDeg, cx:state.track.cx, cy:state.track.cy}; });
window.addEventListener('mousemove', event => {
  const d = state.drag; if (!d) return; const dx = event.clientX - d.x, dy = event.clientY - d.y;
  if (d.rotation && state.mode !== 'track') state.gmap.rotDeg = ((d.rot + dx * .4 + 180) % 360 + 360) % 360 - 180;
  else if (!d.rotation) {
    if (state.mode !== 'track') { const [x,y] = screenToNorm(dx,dy); state.gmap.nx = d.nx - x; state.gmap.ny = d.ny - y; }
    if (state.mode !== 'gmap') { state.track.cx = d.cx + dx; state.track.cy = d.cy + dy; }
  }
  syncControls(); drawMap();
});
window.addEventListener('mouseup', () => { if (state.drag) { state.drag = null; autosave(); } });
canvas.addEventListener('wheel', event => { event.preventDefault(); const step = event.deltaY < 0 ? .12 : -.12; changeZoom(state.mode === 'track' ? state.track.scale * Math.pow(2, step) : state.gmap.zoom + step); }, {passive:false});
window.addEventListener('resize', drawMap);
/* Загружает доступные карты и состояние видео при открытии страницы. */
(async () => {
  try {
    const data = await api('/api/maps'); const select = $('mapSelect');
    for (const name of data.maps || []) select.add(new Option(name, name));
    if (!select.options.length) throw new Error('В папке maps нет карт');
    select.value = (data.maps || []).includes('avatar06_full') ? 'avatar06_full' : data.maps[0];
    await loadMap(select.value); await savesList(); await pollPlayer();
    if (state.opened) $('playerImg').src = `/player.mjpg?t=${Date.now()}`;
    setInterval(() => { pollPlayer().catch(e => report(e.message, true)); }, 500);
  } catch (e) { report(e.message, true); }
})();
