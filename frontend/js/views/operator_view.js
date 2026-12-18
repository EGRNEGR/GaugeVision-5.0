import {
  connectChannelWs,
  fetchGaugeHistory,
  fetchGauges,
  loadLocalOperatorFeed,
  patchGauge,
  getSession,
  previewScale,
  testAlignment,
  pushLocalOperatorMessage,
  saveLocalOperatorFeed,
} from "../api.js";
import { ENDPOINTS, GAUGE_CV_LINKS } from "../config.js";
import {
  decimalsForRange,
  escapeHtml,
  fmtDateTime,
  fmtNumber,
  fmtTime,
  resolveGaugeStatus,
  showToast,
} from "../utils.js";

const WIZARD_STEPS = [
  "1. Эталонный кадр",
  "2. Выбор 2 реперов",
  "3. Разметка ROI",
  "4. Тест и сохранение",
];

function calibrationFor(gauge, state, canvas) {
  const { scale_min, scale_max, ...cal } = gauge.calibration || {};
  const { x, y, w, h } = state.roi;
  if (w <= 0 || h <= 0 || x < 0 || y < 0 || x + w > canvas.width || y + h > canvas.height) {
    throw new Error("Выделите область прибора внутри кадра");
  }
  return {
    ...cal,
    v_min: cal.v_min ?? scale_min ?? 0,
    v_max: cal.v_max ?? scale_max ?? 10,
    fiducials: state.fiducials.map(({ x, y }) => ({ x, y })),
    roi: {
      mode: "manual",
      cx: (x + w / 2) / canvas.width, cy: (y + h / 2) / canvas.height,
      r: Math.min(w, h) / (2 * Math.min(canvas.width, canvas.height)),
    },
  };
}

function scaleCard(p) {
  if (p.status !== "PROPOSED") {
    return `<p role="alert">Нужна ручная проверка. ${escapeHtml(p.reasons.join(" "))}</p>`;
  }
  const names = { pressure: "Давление", temperature: "Температура", electrical: "Электрический",
    draft: "Тяга", level: "Уровень", flow: "Расход" };
  const rows = [
    ["Тип", names[p.gauge_type]], ["Минимум", p.v_min], ["Максимум", p.v_max],
    ["Единица", p.unit], ["Цена деления", p.step], ["Начало, °", p.angle_min],
    ["Конец, °", p.angle_max], ["Направление", p.clockwise ? "По часовой" : "Против часовой"],
    ["Показание", p.current_reading == null ? null : Number(p.current_reading.toPrecision(5))],
  ];
  return `<h4>Предложение по фото</h4>
    <table><tbody>${rows.map(([key, value]) =>
      `<tr><th scope="row">${key}</th><td>${escapeHtml(String(value ?? "Не определено"))}</td></tr>`
    ).join("")}</tbody></table>
    <p>${escapeHtml(p.warnings.join(" "))}</p>
    <p>Сверьте пределы и углы с фото. Уставки LL, L, H, HH задаются отдельно и останутся без изменений.</p>`;
}

function drawSyntheticGaugeFrame(ctx, w, h, gauge) {
  ctx.save();
  ctx.fillStyle = "#0b0e12";
  ctx.fillRect(0, 0, w, h);

  // Subtle grid background (steel panel)
  ctx.strokeStyle = "#1d242c";
  ctx.lineWidth = 1;
  for (let gx = 0; gx < w; gx += 32) {
    ctx.beginPath();
    ctx.moveTo(gx, 0);
    ctx.lineTo(gx, h);
    ctx.stroke();
  }
  for (let gy = 0; gy < h; gy += 32) {
    ctx.beginPath();
    ctx.moveTo(0, gy);
    ctx.lineTo(w, gy);
    ctx.stroke();
  }

  // Two fiducial AprilTag-like markers on panel
  const fid1 = gauge?.calibration?.fiducials?.[0] || { x: 132, y: 84 };
  const fid2 = gauge?.calibration?.fiducials?.[1] || { x: 508, y: 88 };
  for (const [idx, pt] of [fid1, fid2].entries()) {
    ctx.fillStyle = "#e1e5e9";
    ctx.fillRect(pt.x - 16, pt.y - 16, 32, 32);
    ctx.fillStyle = "#0f1215";
    ctx.fillRect(pt.x - 10, pt.y - 10, 20, 20);
    ctx.fillStyle = "#e1e5e9";
    ctx.fillRect(pt.x - 4, pt.y - 4, 8, 8);
    ctx.font = "11px monospace";
    ctx.fillStyle = "#a9b2ba";
    ctx.fillText(`M${idx + 1}`, pt.x - 8, pt.y - 22);
  }

  // Dial
  const cx = w / 2;
  const cy = h / 2 + 12;
  const r = 116;
  ctx.beginPath();
  ctx.arc(cx, cy, r, 0, Math.PI * 2);
  ctx.fillStyle = "#181d22";
  ctx.fill();
  ctx.lineWidth = 4;
  ctx.strokeStyle = "#5a6572";
  ctx.stroke();

  ctx.beginPath();
  ctx.arc(cx, cy, r - 10, 0, Math.PI * 2);
  ctx.fillStyle = "#eceff2";
  ctx.fill();

  // Ticks
  for (let i = 0; i <= 10; i++) {
    const ang = ((135 + i * 27) * Math.PI) / 180;
    const x1 = cx + Math.cos(ang) * (r - 28);
    const y1 = cy + Math.sin(ang) * (r - 28);
    const x2 = cx + Math.cos(ang) * (r - 14);
    const y2 = cy + Math.sin(ang) * (r - 14);
    ctx.strokeStyle = i >= 8 ? "#c4282d" : "#11161b";
    ctx.lineWidth = 2.5;
    ctx.beginPath();
    ctx.moveTo(x1, y1);
    ctx.lineTo(x2, y2);
    ctx.stroke();
  }

  // Needle
  const val = gauge?.reading?.value ?? 6.2;
  const min = gauge?.calibration?.v_min ?? gauge?.calibration?.scale_min ?? 0;
  const max = gauge?.calibration?.v_max ?? gauge?.calibration?.scale_max ?? 16;
  const ratio = Math.max(0, Math.min(1, (val - min) / Math.max(1e-6, max - min)));
  const needleAng = ((135 + ratio * 270) * Math.PI) / 180;
  ctx.strokeStyle = "#c4282d";
  ctx.lineWidth = 3;
  ctx.beginPath();
  ctx.moveTo(cx, cy);
  ctx.lineTo(cx + Math.cos(needleAng) * (r - 30), cy + Math.sin(needleAng) * (r - 30));
  ctx.stroke();

  ctx.beginPath();
  ctx.arc(cx, cy, 8, 0, Math.PI * 2);
  ctx.fillStyle = "#11161b";
  ctx.fill();

  ctx.fillStyle = "#11161b";
  ctx.font = "bold 12px monospace";
  ctx.textAlign = "center";
  ctx.fillText(gauge?.unit || "МПа", cx, cy + 44);
  ctx.restore();
}

function renderRuler(gauge) {
  const min = Number(gauge.calibration?.v_min ?? gauge.calibration?.scale_min ?? 0);
  const max = Number(gauge.calibration?.v_max ?? gauge.calibration?.scale_max ?? 100);
  const span = Math.max(1e-6, max - min);
  const pct = (v) => Math.max(0, Math.min(100, ((v - min) / span) * 100));
  const th = gauge.thresholds || {};
  const val = gauge.reading?.value;
  const pos = val !== null && val !== undefined ? pct(val) : null;

  const zones = [];
  if (th.LL !== undefined) zones.push({ left: 0, width: pct(th.LL), cls: "alarm" });
  if (th.LL !== undefined && th.L !== undefined) {
    zones.push({ left: pct(th.LL), width: Math.max(0, pct(th.L) - pct(th.LL)), cls: "warn" });
  }
  const okStart = th.L !== undefined ? pct(th.L) : 0;
  const okEnd = th.H !== undefined ? pct(th.H) : 100;
  zones.push({ left: okStart, width: Math.max(0, okEnd - okStart), cls: "ok" });
  if (th.H !== undefined && th.HH !== undefined) {
    zones.push({ left: pct(th.H), width: Math.max(0, pct(th.HH) - pct(th.H)), cls: "warn" });
  }
  if (th.HH !== undefined) {
    zones.push({ left: pct(th.HH), width: Math.max(0, 100 - pct(th.HH)), cls: "alarm" });
  }

  return `
    <div class="ruler">
      <div class="ruler-track">
        ${zones
          .map((z) => `<span class="ruler-zone ${z.cls}" style="left:${z.left}%;width:${z.width}%;"></span>`)
          .join("")}
        ${pos !== null ? `<span class="ruler-pointer" style="left:${pos}%;"></span>` : ""}
      </div>
    </div>
    <div class="ruler-meta">
      <span>${fmtNumber(min, decimalsForRange(span))}</span>
      <span>LL ${fmtNumber(th.LL, 1)} / H ${fmtNumber(th.H, 1)} / HH ${fmtNumber(th.HH, 1)}</span>
      <span>${fmtNumber(max, decimalsForRange(span))}</span>
    </div>
  `;
}

function renderTrendSvg(history) {
  const valid = (history || []).filter((p) => p.value !== null && p.value !== undefined);
  if (valid.length < 2) {
    return `<div class="dim" style="padding:1rem;">Недостаточно точек истории для построения тренда.</div>`;
  }
  const w = 460;
  const h = 110;
  const vals = valid.map((p) => Number(p.value));
  const minV = Math.min(...vals);
  const maxV = Math.max(...vals);
  const span = Math.max(1e-6, maxV - minV);
  const pts = valid
    .map((p, idx) => {
      const x = (idx / (valid.length - 1)) * (w - 16) + 8;
      const y = h - 12 - ((Number(p.value) - minV) / span) * (h - 24);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");

  return `
    <svg viewBox="0 0 ${w} ${h}" style="width:100%;height:110px;background:var(--bg);border:1px solid var(--line);">
      <polyline fill="none" stroke="var(--ok)" stroke-width="2" points="${pts}" />
    </svg>
  `;
}

export function renderOperatorView(root) {
  const state = {
    gauges: [],
    selectedId: null,
    statusFilter: "ALL",
    history: [],
    feed: loadLocalOperatorFeed(),
    wsState: "connecting",
    wizardStep: 0,
    uploadedImage: null,
    fiducials: [
      { x: 132, y: 84 },
      { x: 508, y: 88 },
    ],
    roi: { x: 180, y: 90, w: 280, h: 280 },
    testResult: "",
  };

  root.innerHTML = `
    <div class="subbar">
      <div class="toolbar-group">
        <span class="block-title">Пульт оператора КИПиА</span>
        <span class="tag info mono" id="op-ws-badge">WS /ws/operator: подключение…</span>
      </div>
      <div class="subbar-actions">
        <a class="btn sm" href="${escapeHtml(GAUGE_CV_LINKS.reducedUi())}" target="_blank" rel="noopener">
          Аварийный Reduced UI
        </a>
        <a class="btn sm" href="${escapeHtml(GAUGE_CV_LINKS.hardCasesZip())}" target="_blank" rel="noopener">
          Скачать ZIP трудных кропов
        </a>
      </div>
    </div>

    <div class="page-body">
      <div class="summary-strip" id="op-summary"></div>

      <div class="op-grid">
        <div class="op-main-col">
          <div class="block">
            <div class="block-head">
              <span class="block-title">Приборы КИПиА и статусы CV-конвейера</span>
              <div class="seg" id="op-filter-seg">
                <button class="seg-btn" type="button" data-filter="ALL" aria-pressed="true">Все</button>
                <button class="seg-btn" type="button" data-filter="VALID" aria-pressed="false">VALID</button>
                <button class="seg-btn" type="button" data-filter="STALE" aria-pressed="false">STALE</button>
                <button class="seg-btn" type="button" data-filter="CAMERA_SHIFTED" aria-pressed="false">CAMERA_SHIFTED</button>
                <button class="seg-btn" type="button" data-filter="REJECTED_RATE" aria-pressed="false">REJECTED_RATE</button>
                <button class="seg-btn" type="button" data-filter="OCCLUDED" aria-pressed="false">OCCLUDED</button>
              </div>
            </div>
            <div id="op-gauge-matrix" class="gauge-matrix"></div>
          </div>

          <div class="block" id="op-wizard-block">
            <div class="block-head">
              <span class="block-title">Пошаговый мастер настройки 2 реперов и ROI</span>
              <span class="dim mono" id="op-wiz-target">Прибор не выбран</span>
            </div>
            <div class="block-body">
              <div class="stepper" id="op-wiz-stepper"></div>
              <div class="canvas-stage">
                <canvas id="op-wiz-canvas" width="640" height="380"></canvas>
              </div>
              <div id="op-wiz-controls"></div>
            </div>
          </div>
        </div>

        <aside class="op-side-col">
          <div class="block" id="op-detail-block">
            <div class="block-head">
              <span class="block-title">Карточка прибора</span>
              <span class="dim mono" id="op-det-id">—</span>
            </div>
            <div class="block-body" id="op-detail-body">
              <div class="dim">Выберите прибор в матрице слева.</div>
            </div>
          </div>

          <div class="block">
            <div class="block-head">
              <span class="block-title">Задания и комментарии начальника смены</span>
              <button class="btn sm" type="button" id="op-sim-task">Тест WS-задания</button>
            </div>
            <div class="block-body">
              <div class="feed-list" id="op-feed-list"></div>
            </div>
          </div>
        </aside>
      </div>
    </div>
  `;

  function selectedGauge() {
    return state.gauges.find((g) => g.instrument_id === state.selectedId) || state.gauges[0] || null;
  }

  function renderSummary() {
    const el = root.querySelector("#op-summary");
    if (!el) return;
    const total = state.gauges.length;
    const alarms = state.gauges.filter((g) => g.reading?.level === "alert").length;
    const warns = state.gauges.filter((g) => g.reading?.level === "warning").length;
    const degraded = state.gauges.filter((g) => resolveGaugeStatus(g) !== "VALID").length;
    el.innerHTML = `
      <div class="summary-card"><span class="summary-label">Всего приборов</span><span class="summary-val">${total}</span></div>
      <div class="summary-card ${alarms > 0 ? "is-alarm" : ""}"><span class="summary-label">Аварийные уставки (HH/LL)</span><span class="summary-val">${alarms}</span></div>
      <div class="summary-card ${warns > 0 ? "is-warn" : ""}"><span class="summary-label">Предупреждения (H/L)</span><span class="summary-val">${warns}</span></div>
      <div class="summary-card"><span class="summary-label">Деградация CV (STALE / SHIFT / OCCLUDED)</span><span class="summary-val">${degraded}</span></div>
    `;
  }

  function renderMatrix() {
    const el = root.querySelector("#op-gauge-matrix");
    if (!el) return;
    const list = state.gauges.filter(
      (g) => state.statusFilter === "ALL" || resolveGaugeStatus(g) === state.statusFilter
    );
    if (list.length === 0) {
      el.innerHTML = `<div style="padding:1rem;" class="dim">Нет приборов с фильтром ${escapeHtml(state.statusFilter)}.</div>`;
      return;
    }
    el.innerHTML = list
      .map((g) => {
        const cvStatus = resolveGaugeStatus(g);
        const level = g.reading?.level || "normal";
        const span = (g.calibration?.v_max ?? g.calibration?.scale_max ?? 100) - (g.calibration?.v_min ?? g.calibration?.scale_min ?? 0);
        const dec = decimalsForRange(span);
        const isSel = g.instrument_id === state.selectedId;
        const cls = [
          "gauge-tile",
          isSel ? "is-selected" : "",
          level === "alert" ? "is-alert" : level === "warning" ? "is-warn" : "",
          cvStatus !== "VALID" ? "is-degraded" : "",
        ]
          .filter(Boolean)
          .join(" ");
        return `
          <button type="button" class="${cls}" data-gauge-id="${escapeHtml(g.instrument_id)}">
            <div class="tile-top">
              <span class="tile-code">${escapeHtml(g.instrument_id)} / ${escapeHtml(g.camera_id)}</span>
              <span class="tag ${escapeHtml(cvStatus)}">${escapeHtml(cvStatus)}</span>
            </div>
            <div class="tile-name">${escapeHtml(g.name)}</div>
            <div class="tile-readout">
              <span class="tile-val">${fmtNumber(g.reading?.value, dec)}</span>
              <span class="tile-unit">${escapeHtml(g.unit || "")}</span>
            </div>
            ${renderRuler(g)}
          </button>
        `;
      })
      .join("");

    el.querySelectorAll("[data-gauge-id]").forEach((btn) => {
      btn.addEventListener("click", () => selectGauge(btn.dataset.gaugeId));
    });
  }

  function renderDetail() {
    const g = selectedGauge();
    const idEl = root.querySelector("#op-det-id");
    const bodyEl = root.querySelector("#op-detail-body");
    if (!g || !bodyEl) return;
    idEl.textContent = `${g.instrument_id} (${g.camera_id})`;
    const cvStatus = resolveGaugeStatus(g);
    const span = (g.calibration?.v_max ?? g.calibration?.scale_max ?? 100) - (g.calibration?.v_min ?? g.calibration?.scale_min ?? 0);
    const dec = decimalsForRange(span);
    bodyEl.innerHTML = `
      <div class="toolbar">
        <strong>${escapeHtml(g.name)}</strong>
        <span class="tag ${escapeHtml(cvStatus)}">${escapeHtml(cvStatus)}</span>
      </div>
      <div class="kv-grid">
        <div class="kv-cell"><div class="kv-k">Показание</div><div class="kv-v">${fmtNumber(g.reading?.value, dec)} ${escapeHtml(g.unit || "")}</div></div>
        <div class="kv-cell"><div class="kv-k">Уровень</div><div class="kv-v">${escapeHtml(g.reading?.level || "—")}</div></div>
        <div class="kv-cell"><div class="kv-k">Достоверность</div><div class="kv-v">${g.reading?.confidence != null ? fmtNumber(g.reading.confidence * 100, 0) + "%" : "—"}</div></div>
        <div class="kv-cell"><div class="kv-k">Обновлено</div><div class="kv-v">${fmtTime(g.reading?.ts)}</div></div>
      </div>
      ${renderRuler(g)}
      <div>
        <div class="field-label" style="margin-bottom:0.35rem;">Тренд показаний (GET /api/v1/gauges/${escapeHtml(g.instrument_id)}/history)</div>
        ${renderTrendSvg(state.history)}
      </div>
    `;
  }

  function drawWizardCanvas() {
    const canvas = root.querySelector("#op-wiz-canvas");
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    const g = selectedGauge();
    if (state.uploadedImage) {
      ctx.drawImage(state.uploadedImage, 0, 0, canvas.width, canvas.height);
    } else {
      drawSyntheticGaugeFrame(ctx, canvas.width, canvas.height, g);
    }

    // Draw fiducials
    state.fiducials.forEach((pt, idx) => {
      ctx.save();
      ctx.strokeStyle = idx === 0 ? "#52b073" : "#e7a83a";
      ctx.lineWidth = 2;
      ctx.strokeRect(pt.x - 24, pt.y - 24, 48, 48);
      ctx.beginPath();
      ctx.moveTo(pt.x - 10, pt.y);
      ctx.lineTo(pt.x + 10, pt.y);
      ctx.moveTo(pt.x, pt.y - 10);
      ctx.lineTo(pt.x, pt.y + 10);
      ctx.stroke();
      ctx.fillStyle = idx === 0 ? "#52b073" : "#e7a83a";
      ctx.font = "bold 12px monospace";
      ctx.fillText(`R${idx + 1} (${Math.round(pt.x)}, ${Math.round(pt.y)})`, pt.x - 24, pt.y - 28);
      ctx.restore();
    });

    // Draw ROI on step >= 2
    if (state.wizardStep >= 2) {
      const { x, y, w, h } = state.roi;
      ctx.save();
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 2;
      ctx.setLineDash([6, 4]);
      ctx.strokeRect(x, y, w, h);
      ctx.fillStyle = "rgba(255,255,255,0.08)";
      ctx.fillRect(x, y, w, h);
      ctx.fillStyle = "#ffffff";
      ctx.font = "bold 12px monospace";
      ctx.fillText(`ROI ${Math.round(w)}x${Math.round(h)}`, x + 4, y - 6);
      ctx.restore();
    }
  }

  function renderWizard() {
    const g = selectedGauge();
    const targetEl = root.querySelector("#op-wiz-target");
    const stepperEl = root.querySelector("#op-wiz-stepper");
    const ctrlEl = root.querySelector("#op-wiz-controls");
    if (!targetEl || !stepperEl || !ctrlEl) return;

    targetEl.textContent = g ? `${g.instrument_id} — ${g.camera_id}` : "Нет прибора";
    stepperEl.innerHTML = WIZARD_STEPS.map((label, idx) => {
      const current = idx === state.wizardStep ? 'aria-current="step"' : "";
      const done = idx < state.wizardStep ? "is-done" : "";
      return `<button type="button" class="step-pill ${done}" ${current} data-step="${idx}">${escapeHtml(label)}</button>`;
    }).join("");

    stepperEl.querySelectorAll("[data-step]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.wizardStep = Number(btn.dataset.step);
        renderWizard();
      });
    });

    const dx = state.fiducials[1].x - state.fiducials[0].x;
    const dy = state.fiducials[1].y - state.fiducials[0].y;
    const basePx = Math.hypot(dx, dy);
    const angleDeg = (Math.atan2(dy, dx) * 180) / Math.PI;

    if (state.wizardStep !== 3) state.testResult = "";
    if (state.wizardStep === 0) {
      ctrlEl.innerHTML = `
        <div class="toolbar">
          <div class="toolbar-group">
            <button type="button" class="btn primary sm" id="wiz-capture">Показать учебный кадр</button>
            <label class="btn sm">
              Загрузить файл
              <input type="file" id="wiz-file" accept="image/*" class="sr-only">
            </label>
          </div>
          <button type="button" class="btn sm" id="wiz-next">Далее: 2 репера</button>
        </div>
      `;
      ctrlEl.querySelector("#wiz-capture")?.addEventListener("click", () => {
        state.uploadedImage = null;
        canvas.height = 380;
        drawWizardCanvas();
        showToast("Показан синтетический кадр", "ok");
      });
      ctrlEl.querySelector("#wiz-file")?.addEventListener("change", (evt) => {
        const file = evt.target.files?.[0];
        if (!file) return;
        const img = new Image();
        img.onload = () => {
          URL.revokeObjectURL(img.src);
          if (!ctrlEl.querySelector("#wiz-file") || selectedGauge() !== g) return;
          // Координаты ROI и углы должны соответствовать исходному соотношению сторон.
          const aspect = img.naturalHeight / img.naturalWidth;
          if (!Number.isFinite(aspect) || aspect < 0.1 || aspect > 10) {
            showToast("Обрежьте снимок вокруг прибора", "alarm");
            return;
          }
          canvas.height = Math.round(canvas.width * aspect);
          const size = Math.round(Math.min(canvas.width, canvas.height) * 0.9);
          state.roi = { x: (canvas.width - size) / 2, y: (canvas.height - size) / 2, w: size, h: size };
          state.uploadedImage = img;
          drawWizardCanvas();
          showToast(`Загружен эталон: ${file.name}`, "ok");
        };
        img.onerror = () => {
          URL.revokeObjectURL(img.src);
          showToast("Не удалось открыть фотографию", "alarm");
        };
        img.src = URL.createObjectURL(file);
      });
    } else if (state.wizardStep === 1) {
      ctrlEl.innerHTML = `
        <div class="toolbar">
          <div class="mono" style="font-size:0.75rem;">
            Кликните по эталонному кадру для расстановки R1 и R2. База: ${fmtNumber(basePx, 1)} px, угол: ${fmtNumber(angleDeg, 2)}°
          </div>
          <div class="toolbar-group">
            <button type="button" class="btn sm" id="wiz-reset-pts">Сбросить R1/R2</button>
            <button type="button" class="btn primary sm" id="wiz-next">Далее: ROI</button>
          </div>
        </div>
      `;
      ctrlEl.querySelector("#wiz-reset-pts")?.addEventListener("click", () => {
        state.fiducials = [
          { x: 132, y: 84 },
          { x: 508, y: 88 },
        ];
        renderWizard();
      });
    } else if (state.wizardStep === 2) {
      ctrlEl.innerHTML = `
        <div class="toolbar">
          <div class="toolbar-group">
            <label class="field">
              <span class="field-label">X</span>
              <input class="input sm num" style="width:4.5rem;" id="roi-x" type="number" value="${Math.round(state.roi.x)}">
            </label>
            <label class="field">
              <span class="field-label">Y</span>
              <input class="input sm num" style="width:4.5rem;" id="roi-y" type="number" value="${Math.round(state.roi.y)}">
            </label>
            <label class="field">
              <span class="field-label">W</span>
              <input class="input sm num" style="width:4.5rem;" id="roi-w" type="number" value="${Math.round(state.roi.w)}">
            </label>
            <label class="field">
              <span class="field-label">H</span>
              <input class="input sm num" style="width:4.5rem;" id="roi-h" type="number" value="${Math.round(state.roi.h)}">
            </label>
          </div>
          <button type="button" class="btn primary sm" id="wiz-next">Далее: Тест выравнивания</button>
        </div>
      `;
      for (const k of ["x", "y", "w", "h"]) {
        ctrlEl.querySelector(`#roi-${k}`)?.addEventListener("input", (evt) => {
          state.roi[k] = Number(evt.target.value) || 0;
          drawWizardCanvas();
        });
      }
    } else {
      ctrlEl.innerHTML = `
        <div class="toolbar">
          <div class="mono" style="font-size:0.75rem;">
            ${escapeHtml(state.testResult || "Запустите проверку выравнивания на сервере КИПиА.")}
          </div>
          <div class="toolbar-group">
            <button type="button" class="btn sm" id="wiz-auto">Автокалибровка</button>
            <button type="button" class="btn sm" id="wiz-run-test">Проверить</button>
            <button type="button" class="btn primary sm" id="wiz-save">Сохранить в калибровку</button>
          </div>
        </div>
        <div id="wiz-preview" aria-live="polite"></div>
      `;
      const preview = ctrlEl.querySelector("#wiz-preview");
      const save = ctrlEl.querySelector("#wiz-save");
      const canWrite = ["supervisor", "admin"].includes(getSession()?.role);
      const auto = ctrlEl.querySelector("#wiz-auto");
      save.disabled = !canWrite;
      if (!canWrite) save.title = "Для сохранения нужна роль начальника смены или администратора";
      let proposal = null;
      auto.addEventListener("click", async () => {
        if (!g || !state.uploadedImage) {
          preview.textContent = "Загрузите фотографию прибора на первом шаге.";
          return;
        }
        proposal = null;
        save.disabled = auto.disabled = true;
        preview.textContent = "Распознаём деления и подписи…";
        try {
          const { roi } = calibrationFor(g, state, canvas);
          const photo = document.createElement("canvas");
          const ratio = Math.min(1, 1800 / Math.max(state.uploadedImage.width, state.uploadedImage.height));
          photo.width = Math.round(state.uploadedImage.width * ratio);
          photo.height = Math.round(state.uploadedImage.height * ratio);
          photo.getContext("2d").drawImage(state.uploadedImage, 0, 0, photo.width, photo.height);
          const result = await previewScale(photo.toDataURL("image/jpeg", 0.96), roi);
          if (!auto.isConnected || selectedGauge() !== g) return;
          preview.innerHTML = scaleCard(result);
          if (result.status === "PROPOSED") {
            proposal = result;
            if (proposal.unit && proposal.unit !== g.unit) {
              preview.append(`Единица изменится с ${g.unit || "—"} на ${proposal.unit}. Проверьте уставки вручную. `);
            }
            if (!canWrite) preview.append("Сохранить калибровку может начальник смены или администратор.");
          }
        } catch (err) {
          preview.textContent = err.message;
        } finally {
          auto.disabled = false;
          save.textContent = proposal ? "Подтвердить и сохранить шкалу" : "Сохранить ручную калибровку";
          save.disabled = !canWrite;
        }
      });
      ctrlEl.querySelector("#wiz-run-test").addEventListener("click", async ({ currentTarget: btn }) => {
        if (!g) return;
        btn.disabled = true;
        btn.textContent = "Проверка…";
        try {
          const calibration = calibrationFor(g, state, canvas);
          const result = await testAlignment({ instrument_id: g.instrument_id, calibration });
          if (!btn.isConnected || selectedGauge() !== g) return;
          const error = result.error_pct ?? result.scale_error_pct ?? result.error_percent ?? result.error_pct_scale ?? result.error_percent_of_scale ?? result.scale_error_percent;
          if (!result.status) throw new Error("Нет статуса проверки от gauge_cv");
          state.testResult = `${result.status} — ${Number.isFinite(error) ? "ошибка " + fmtNumber(error, 3) + "% шкалы" : "ошибка не измерена"}`;
        } catch (err) {
          if (!btn.isConnected || selectedGauge() !== g) return;
          state.testResult = "Проверка не выполнена. " + err.message;
        }
        renderWizard();
      });
      ctrlEl.querySelector("#wiz-save").addEventListener("click", async ({ currentTarget: btn }) => {
        if (!g) return;
        btn.disabled = true;
        try {
          const calibration = calibrationFor(g, state, canvas);
          const patch = { calibration };
          if (proposal) {
            Object.assign(calibration, { v_min: proposal.v_min, v_max: proposal.v_max,
              theta_min: proposal.angle_min, theta_max: proposal.angle_max,
              direction: proposal.clockwise ? "cw" : "ccw" });
            if (proposal.unit && proposal.gauge_type) {
              patch.unit = proposal.unit;
              patch.gauge_type = proposal.gauge_type;
            }
          }
          auto.disabled = true;
          const saved = await patchGauge(g.instrument_id, patch);
          if (!saved.calibration?.fiducials) throw new Error("Сервер не подтвердил сохранение реперов");
          Object.assign(g, { calibration: saved.calibration, unit: saved.unit, gauge_type: saved.gauge_type });
          if (selectedGauge() === g) {
            renderDetail();
            renderMatrix();
            renderWizard();
          }
          showToast(`Калибровка ${g.instrument_id} сохранена`, "ok");
        } catch (err) {
          showToast(err.status === 403 ? "Сохранение доступно начальнику смены" : err.message, "alarm");
        } finally {
          auto.disabled = btn.disabled = false;
        }
      });
    }

    ctrlEl.querySelector("#wiz-next")?.addEventListener("click", () => {
      state.wizardStep = Math.min(3, state.wizardStep + 1);
      renderWizard();
    });

    drawWizardCanvas();
  }

  function renderFeed() {
    const el = root.querySelector("#op-feed-list");
    if (!el) return;
    if (state.feed.length === 0) {
      el.innerHTML = `<div class="dim">Новых комментариев и заданий пока нет.</div>`;
      return;
    }
    el.innerHTML = state.feed
      .map((item, idx) => {
        const isTask = item.kind === "task";
        const cls = ["feed-item", isTask ? "is-task" : "", item.acked ? "is-acked" : ""]
          .filter(Boolean)
          .join(" ");
        return `
          <div class="${cls}">
            <div class="toolbar">
              <span class="tag ${isTask ? "warn" : "info"}">${isTask ? "ЗАДАНИЕ" : "КОММЕНТАРИЙ"}</span>
              <span class="mono dim" style="font-size:0.6875rem;">${escapeHtml(item.author || "supervisor")} — ${fmtDateTime(item.timestamp)}</span>
            </div>
            <div>${escapeHtml(item.body)}</div>
            <div class="toolbar">
              <span class="mono dim" style="font-size:0.6875rem;">Инцидент: ${escapeHtml(item.event_id || "—")}</span>
              ${
                item.acked
                  ? `<span class="tag ok">Принято</span>`
                  : `<button type="button" class="btn sm" data-ack-feed="${idx}">Принять к исполнению</button>`
              }
            </div>
          </div>
        `;
      })
      .join("");

    el.querySelectorAll("[data-ack-feed]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const i = Number(btn.dataset.ackFeed);
        if (state.feed[i]) {
          state.feed[i].acked = true;
          saveLocalOperatorFeed(state.feed);
          renderFeed();
          showToast("Задание отмечено как принятое", "ok");
        }
      });
    });
  }

  async function selectGauge(instrumentId) {
    state.selectedId = instrumentId;
    const g = selectedGauge();
    state.testResult = "";
    state.uploadedImage = null;
    canvas.height = 380;
    state.fiducials = g?.calibration?.fiducials?.length === 2
      ? g.calibration.fiducials.map(pt => ({ ...pt }))
      : [{ x: 132, y: 84 }, { x: 508, y: 88 }];
    const roi = g?.calibration?.roi;
    const radius = roi?.r * Math.min(canvas.width, canvas.height);
    state.roi = Number.isFinite(radius)
      ? { x: roi.cx * canvas.width - radius, y: roi.cy * canvas.height - radius, w: radius * 2, h: radius * 2 }
      : { x: 180, y: 90, w: 280, h: 280, ...roi };
    renderMatrix();
    renderWizard();
    renderDetail();
    if (g) {
      const hist = await fetchGaugeHistory(g.instrument_id, 60);
      if (selectedGauge() !== g) return;
      state.history = hist.items;
      renderDetail();
    }
  }

  // Canvas interactions for step 1 (2 fiducials) & step 2 (ROI box)
  let clickIndex = 0;
  let roiDragStart = null;
  const canvas = root.querySelector("#op-wiz-canvas");
  canvas?.addEventListener("mousedown", (evt) => {
    const rect = canvas.getBoundingClientRect();
    const x = ((evt.clientX - rect.left) / rect.width) * canvas.width;
    const y = ((evt.clientY - rect.top) / rect.height) * canvas.height;
    if (state.wizardStep === 1) {
      state.fiducials[clickIndex % 2] = { x: Math.round(x), y: Math.round(y) };
      clickIndex += 1;
      renderWizard();
    } else if (state.wizardStep === 2) {
      roiDragStart = { x, y };
    }
  });
  canvas?.addEventListener("mousemove", (evt) => {
    if (state.wizardStep !== 2 || !roiDragStart) return;
    const rect = canvas.getBoundingClientRect();
    const x = ((evt.clientX - rect.left) / rect.width) * canvas.width;
    const y = ((evt.clientY - rect.top) / rect.height) * canvas.height;
    state.roi = {
      x: Math.round(Math.min(roiDragStart.x, x)),
      y: Math.round(Math.min(roiDragStart.y, y)),
      w: Math.max(20, Math.round(Math.abs(x - roiDragStart.x))),
      h: Math.max(20, Math.round(Math.abs(y - roiDragStart.y))),
    };
    drawWizardCanvas();
  });
  window.addEventListener("mouseup", () => {
    if (roiDragStart) {
      roiDragStart = null;
      renderWizard();
    }
  });

  root.querySelectorAll("#op-filter-seg [data-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.statusFilter = btn.dataset.filter;
      root.querySelectorAll("#op-filter-seg [data-filter]").forEach((b) => {
        b.setAttribute("aria-pressed", String(b === btn));
      });
      renderMatrix();
    });
  });

  root.querySelector("#op-sim-task")?.addEventListener("click", () => {
    const g = selectedGauge();
    pushLocalOperatorMessage({
      type: "operator.task",
      data: {
        event_id: "72ad7f27-f3d4-4a15-baf5-7a1bfd733b6e",
        author: "supervisor",
        timestamp: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
        body: `Осмотреть прибор ${g?.instrument_id || "g-01"} на месте и подтвердить уставку.`,
        kind: "task",
      },
    });
  });

  const wsBadge = root.querySelector("#op-ws-badge");
  const disconnectWs = connectChannelWs(
    ENDPOINTS.WS_OPERATOR,
    (msg) => {
      if (msg.type === "operator.task" || msg.type === "operator.comment") {
        if (!msg.data?.body) return;
        const item = { ...msg.data, kind: msg.type === "operator.task" ? "task" : "comment", acked: false };
        const duplicate = state.feed.some(m => m.timestamp === item.timestamp && m.event_id === item.event_id &&
          m.author === item.author && m.body === item.body && m.kind === item.kind);
        if (duplicate) return;
        state.feed = [item, ...state.feed].slice(0, 60);
        saveLocalOperatorFeed(state.feed);
        renderFeed();
        showToast(`Новое сообщение от ${msg.data?.author || "начальника смены"}`, "warn");
      } else if (msg.data?.source === "gauge_cv") {
        const r = msg.data.reading || msg.data.payload;
        if (!r?.instrument_id) return;
        const target = state.gauges.find(g => g.instrument_id === r.instrument_id);
        if (target) {
          target.reading = {
            ...(msg.data.reading ? {} : target.reading), ...r,
            invalid_reason: r.invalid_reason ?? msg.data.invalid_reason,
            diagnostic_status: r.diagnostic_status ?? msg.data.diagnostic_status,
            event_type: r.event_type ?? msg.data.event_type,
          };
          renderSummary();
          renderMatrix();
          if (target.instrument_id === state.selectedId) renderDetail();
        }
      }
    },
    (wsState) => {
      state.wsState = wsState;
      if (!wsBadge) return;
      wsBadge.textContent =
        wsState === "online" ? "WS /ws/operator: подключён" : "WS /ws/operator: демо-канал";
    }
  );

  fetchGauges().then(({ items }) => {
    state.gauges = items;
    state.selectedId = items[0]?.instrument_id || null;
    renderSummary();
    renderMatrix();
    renderFeed();
    if (state.selectedId) {
      selectGauge(state.selectedId);
    } else {
      renderWizard();
    }
  });

  return () => {
    disconnectWs();
  };
}
