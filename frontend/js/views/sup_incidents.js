import {
  connectChannelWs,
  fetchIncidents,
  postIncidentComment,
  updateIncidentStatus,
} from "../api.js";
import { ENDPOINTS, RUNTIME } from "../config.js";
import {
  EVENT_TYPE_LABELS,
  SEVERITY_LABELS,
  STATUS_LABELS,
  escapeHtml,
  fmtDateTime,
  showToast,
} from "../utils.js";

const WEEK_DAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];

function buildHeatmapSvg(incidents) {
  const counts = Array.from({ length: 7 }, () => Array(24).fill(0));
  for (const inc of incidents) {
    const d = new Date(inc.timestamp);
    if (Number.isNaN(d.getTime())) continue;
    const jsDay = d.getDay(); // 0=Sun..6=Sat
    const dayIdx = jsDay === 0 ? 6 : jsDay - 1;
    const hour = d.getHours();
    counts[dayIdx][hour] += 1;
  }
  let maxVal = 1;
  for (const row of counts) {
    for (const v of row) {
      if (v > maxVal) maxVal = v;
    }
  }

  const cellW = 18;
  const cellH = 18;
  const leftPad = 28;
  const topPad = 20;
  const width = leftPad + 24 * cellW + 10;
  const height = topPad + 7 * cellH + 10;

  let rects = "";
  for (let h = 0; h < 24; h += 2) {
    rects += `<text x="${leftPad + h * cellW + 2}" y="13" fill="var(--text-3)" font-size="10" font-family="monospace">${String(h).padStart(2, "0")}</text>`;
  }

  for (let d = 0; d < 7; d++) {
    rects += `<text x="4" y="${topPad + d * cellH + 13}" fill="var(--text-2)" font-size="10" font-family="monospace">${WEEK_DAYS[d]}</text>`;
    for (let h = 0; h < 24; h++) {
      const cnt = counts[d][h];
      const alpha = cnt === 0 ? 0.08 : 0.25 + (cnt / maxVal) * 0.75;
      const fill = cnt === 0 ? "var(--line-2)" : cnt >= maxVal ? "var(--alarm)" : "var(--warn)";
      const x = leftPad + h * cellW;
      const y = topPad + d * cellH;
      rects += `<rect x="${x}" y="${y}" width="${cellW - 2}" height="${cellH - 2}" fill="${fill}" fill-opacity="${alpha.toFixed(2)}" stroke="var(--bg)" stroke-width="1"><title>${WEEK_DAYS[d]} ${String(h).padStart(2, "0")}:00 — инцидентов: ${cnt}</title></rect>`;
    }
  }

  return `<svg viewBox="0 0 ${width} ${height}" style="width:100%;min-width:460px;height:auto;display:block;">${rects}</svg>`;
}

function drawFallbackCrop(canvas, inc) {
  const ctx = canvas.getContext("2d");
  const w = canvas.width;
  const h = canvas.height;
  ctx.fillStyle = "#090c10";
  ctx.fillRect(0, 0, w, h);

  ctx.strokeStyle = "#2a3037";
  ctx.strokeRect(10, 10, w - 20, h - 20);

  // Anonymized silhouette / gauge frame
  ctx.strokeStyle = inc.severity === "critical" ? "#f05a5f" : "#e7a83a";
  ctx.lineWidth = 2;
  ctx.strokeRect(w / 2 - 58, 34, 116, 116);

  ctx.fillStyle = "#737c86";
  ctx.fillRect(w / 2 - 22, 54, 44, 24); // anonymized head/zone mask

  ctx.fillStyle = "#e1e5e9";
  ctx.font = "bold 12px monospace";
  ctx.fillText(`CROP: ${inc.event_type}`, 18, h - 34);
  ctx.fillStyle = "#a9b2ba";
  ctx.font = "11px monospace";
  ctx.fillText(`cam: ${inc.camera_id} | id: ${inc.event_id.slice(0, 8)}`, 18, h - 16);
}

export function renderSupIncidentsTab(container, { initialEventId = null } = {}) {
  const state = {
    incidents: [],
    selectedId: initialEventId,
    filters: { source: "", status: "", severity: "" },
    wsState: "connecting",
  };

  container.innerHTML = `
    <div class="inc-layout">
      <div class="op-main-col">
        <div class="block">
          <div class="block-head">
            <span class="block-title">Единая лента инцидентов (КИПиА + ТБ)</span>
            <span class="tag info mono" id="inc-ws-badge">WS /ws/incidents: подключение…</span>
          </div>
          <div class="block-body">
            <div class="toolbar">
              <div class="toolbar-group">
                <select class="select sm" id="flt-source" aria-label="Источник">
                  <option value="">Все источники</option>
                  <option value="gauge_cv">gauge_cv (КИПиА)</option>
                  <option value="safety_cv">safety_cv (ТБ)</option>
                </select>
                <select class="select sm" id="flt-status" aria-label="Статус">
                  <option value="">Все статусы</option>
                  <option value="new">Новый (new)</option>
                  <option value="ack">Квитирован (ack)</option>
                  <option value="resolved">Закрыт (resolved)</option>
                  <option value="false_positive">Ложное (false_positive)</option>
                </select>
                <select class="select sm" id="flt-severity" aria-label="Критичность">
                  <option value="">Любая критичность</option>
                  <option value="critical">Авария (critical)</option>
                  <option value="warning">Предупр. (warning)</option>
                  <option value="info">Инфо (info)</option>
                </select>
              </div>
              <button type="button" class="btn sm" id="inc-reload">Обновить</button>
            </div>
            <div class="inc-list" id="inc-list"></div>
          </div>
        </div>

        <div class="block">
          <div class="block-head">
            <span class="block-title">Тепловая карта инцидентов (день × час)</span>
            <span class="dim mono" id="heatmap-total">0 событий</span>
          </div>
          <div class="block-body">
            <div class="heatmap-wrap" id="inc-heatmap"></div>
          </div>
        </div>
      </div>

      <aside class="op-side-col">
        <div class="block">
          <div class="block-head">
            <span class="block-title">Детали инцидента и реагирование</span>
            <span class="mono dim" id="inc-det-id">—</span>
          </div>
          <div class="block-body" id="inc-detail-body">
            <div class="dim">Выберите инцидент из ленты слева.</div>
          </div>
        </div>
      </aside>
    </div>
  `;

  function selectedIncident() {
    return state.incidents.find((i) => i.event_id === state.selectedId) || state.incidents[0] || null;
  }

  function renderList() {
    const listEl = container.querySelector("#inc-list");
    const hmEl = container.querySelector("#inc-heatmap");
    const hmTotal = container.querySelector("#heatmap-total");
    if (!listEl) return;

    if (hmTotal) hmTotal.textContent = `${state.incidents.length} событий`;
    if (hmEl) hmEl.innerHTML = buildHeatmapSvg(state.incidents);

    if (state.incidents.length === 0) {
      listEl.innerHTML = `<div style="padding:1rem;" class="dim">Инциденты по выбранным фильтрам не найдены.</div>`;
      return;
    }

    listEl.innerHTML = state.incidents
      .map((inc) => {
        const isSel = inc.event_id === state.selectedId;
        const label = EVENT_TYPE_LABELS[inc.event_type] || inc.event_type;
        return `
          <button type="button" class="inc-row ${isSel ? "is-selected" : ""}" data-inc-id="${escapeHtml(inc.event_id)}">
            <div>
              <div style="font-weight:700;">${escapeHtml(label)} <span class="mono dim">(${escapeHtml(inc.camera_id)})</span></div>
              <div class="mono dim" style="font-size:0.75rem;">${escapeHtml(inc.source)} | ${fmtDateTime(inc.timestamp)} | ${escapeHtml(inc.event_id.slice(0, 8))}</div>
            </div>
            <div class="toolbar-group">
              <span class="tag ${escapeHtml(inc.severity)}">${escapeHtml(SEVERITY_LABELS[inc.severity] || inc.severity)}</span>
              <span class="tag status-${escapeHtml(inc.status)}">${escapeHtml(STATUS_LABELS[inc.status] || inc.status)}</span>
            </div>
          </button>
        `;
      })
      .join("");

    listEl.querySelectorAll("[data-inc-id]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.selectedId = btn.dataset.incId;
        renderList();
        renderDetail();
      });
    });
  }

  function renderDetail() {
    const inc = selectedIncident();
    const idEl = container.querySelector("#inc-det-id");
    const bodyEl = container.querySelector("#inc-detail-body");
    if (!bodyEl) return;
    if (!inc) {
      idEl.textContent = "—";
      bodyEl.textContent = "Нет событий по выбранным фильтрам.";
      return;
    }
    idEl.textContent = inc.event_id;

    const cropUrl = `${RUNTIME.API_BASE}${ENDPOINTS.incidentCrop(inc.event_id)}`;
    const canAck = inc.status === "new";
    const canResolve = inc.status === "new" || inc.status === "ack";

    bodyEl.innerHTML = `
      <div class="toolbar">
        <strong>${escapeHtml(EVENT_TYPE_LABELS[inc.event_type] || inc.event_type)}</strong>
        <span class="tag status-${escapeHtml(inc.status)}">${escapeHtml(STATUS_LABELS[inc.status] || inc.status)}</span>
      </div>

      <div class="kv-grid">
        <div class="kv-cell"><div class="kv-k">Источник</div><div class="kv-v">${escapeHtml(inc.source)}</div></div>
        <div class="kv-cell"><div class="kv-k">Камера</div><div class="kv-v">${escapeHtml(inc.camera_id)}</div></div>
        <div class="kv-cell"><div class="kv-k">Уверенность</div><div class="kv-v">${inc.confidence != null ? Math.round(inc.confidence * 100) + "%" : "—"}</div></div>
        <div class="kv-cell"><div class="kv-k">Время</div><div class="kv-v">${fmtDateTime(inc.timestamp)}</div></div>
      </div>

      <div class="crop-box" id="inc-crop-box">
        <img id="inc-crop-img" src="${escapeHtml(cropUrl)}" alt="Обезличенный кроп инцидента">
        <canvas id="inc-crop-canvas" width="380" height="210" hidden></canvas>
      </div>

      <div class="field">
        <span class="field-label">Полезная нагрузка (payload)</span>
        <pre class="report-preview" style="max-height:7rem;margin:0;">${escapeHtml(JSON.stringify(inc.payload, null, 2))}</pre>
      </div>

      <div class="field">
        <span class="field-label">Причина закрытия / ложного срабатывания (обязательно для false_positive)</span>
        <input class="input" id="inc-reason" placeholder="Например: блик солнца на кожухе или подтверждено обходом">
      </div>

      <div class="toolbar-group">
        <button type="button" class="btn warn sm" id="act-ack" ${canAck ? "" : "disabled"}>ack (Квитировать)</button>
        <button type="button" class="btn primary sm" id="act-resolved" ${canResolve ? "" : "disabled"}>resolved (Закрыть)</button>
        <button type="button" class="btn danger sm" id="act-fp" ${canResolve ? "" : "disabled"}>false_positive (Ложное)</button>
      </div>

      <form id="inc-comment-form" class="field" style="border-top:1px solid var(--line);padding-top:0.65rem;">
        <span class="field-label">Отправить комментарий / задание оператору (WS /ws/operator)</span>
        <div class="toolbar-group">
          <select class="select sm" id="inc-msg-kind">
            <option value="task">Задание оператору (task)</option>
            <option value="comment">Комментарий (comment)</option>
          </select>
          <input class="input sm" id="inc-msg-operator" value="operator" placeholder="Логин оператора" style="width:8rem;">
        </div>
        <textarea class="textarea" id="inc-msg-body" placeholder="Текст поручения или комментария для смены…" required></textarea>
        <button type="submit" class="btn primary sm">Отправить оператору</button>
      </form>
    `;

    const img = bodyEl.querySelector("#inc-crop-img");
    const canvas = bodyEl.querySelector("#inc-crop-canvas");
    const fallbackToCanvas = () => {
      if (img) img.hidden = true;
      if (canvas) {
        canvas.hidden = false;
        drawFallbackCrop(canvas, inc);
      }
    };
    if (!inc.crop_path) {
      fallbackToCanvas();
    } else {
      img?.addEventListener("error", fallbackToCanvas);
    }

    const changeStatus = async (targetStatus) => {
      const reason = bodyEl.querySelector("#inc-reason")?.value || "";
      if (targetStatus === "false_positive" && !reason.trim()) {
        showToast("Для статуса false_positive обязательно укажите причину", "alarm");
        return;
      }
      try {
        const res = await updateIncidentStatus(inc.event_id, targetStatus, reason);
        applyIncident(res.item);
        renderList();
        renderDetail();
        showToast(`Статус инцидента обновлён: ${targetStatus}`, "ok");
      } catch (err) {
        showToast(err.message || "Не удалось обновить статус", "alarm");
      }
    };

    bodyEl.querySelector("#act-ack")?.addEventListener("click", () => changeStatus("ack"));
    bodyEl.querySelector("#act-resolved")?.addEventListener("click", () => changeStatus("resolved"));
    bodyEl.querySelector("#act-fp")?.addEventListener("click", () => changeStatus("false_positive"));

    bodyEl.querySelector("#inc-comment-form")?.addEventListener("submit", async (evt) => {
      evt.preventDefault();
      const body = bodyEl.querySelector("#inc-msg-body")?.value.trim();
      const kind = bodyEl.querySelector("#inc-msg-kind")?.value || "task";
      const operator = bodyEl.querySelector("#inc-msg-operator")?.value.trim() || null;
      if (!body) return;
      try {
        await postIncidentComment(inc.event_id, { body, kind, operator });
        bodyEl.querySelector("#inc-msg-body").value = "";
        showToast("Сообщение отправлено в ленту оператора", "ok");
      } catch (err) {
        showToast(err.message || "Ошибка отправки сообщения", "alarm");
      }
    });
  }

  let pending = null;
  let connectedBefore = false;
  function applyIncident(event) {
    if (!event?.event_id) return;
    pending?.set(event.event_id, event);
    const matches = Object.entries(state.filters).every(([key, value]) => !value || event[key] === value);
    const index = state.incidents.findIndex(i => i.event_id === event.event_id);
    if (index !== -1) state.incidents.splice(index, 1);
    if (matches) {
      state.incidents.unshift(event);
      state.incidents.sort((a, b) => Date.parse(b.timestamp) - Date.parse(a.timestamp));
      state.incidents.length = Math.min(state.incidents.length, 100);
    }
    state.selectedId = selectedIncident()?.event_id || null;
  }

  async function load() {
    const changes = new Map();
    pending = changes;
    const res = await fetchIncidents({ ...state.filters });
    if (pending !== changes) return;
    pending = null;
    state.incidents = res.items;
    for (const event of changes.values()) applyIncident(event);
    state.selectedId = selectedIncident()?.event_id || null;
    renderList();
    renderDetail();
  }

  for (const key of ["source", "status", "severity"]) {
    container.querySelector(`#flt-${key}`)?.addEventListener("change", (evt) => {
      state.filters[key] = evt.target.value;
      load();
    });
  }
  container.querySelector("#inc-reload")?.addEventListener("click", load);

  const wsBadge = container.querySelector("#inc-ws-badge");
  const disconnectWs = connectChannelWs(
    ENDPOINTS.WS_INCIDENTS,
    (msg) => {
      if (!["incident.created", "incident.updated"].includes(msg.type) || !msg.data) return;
      const previous = state.selectedId;
      applyIncident(msg.data);
      renderList();
      if (previous !== state.selectedId || msg.data.event_id === state.selectedId) renderDetail();
    },
    (wsState) => {
      if (wsState === "online") {
        if (connectedBefore) load();
        connectedBefore = true;
      }
      state.wsState = wsState;
      if (wsBadge) {
        wsBadge.textContent =
          wsState === "online" ? "WS /ws/incidents: подключён" : "WS /ws/incidents: демо-канал";
      }
    }
  );

  load();
  return () => { pending = null; disconnectWs(); };
}
