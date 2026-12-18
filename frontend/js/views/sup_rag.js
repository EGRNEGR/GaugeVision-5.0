import { downloadReport, fetchRagIncidents, ragGenerateReport, ragQuery, ragSummarizeMulti } from "../api.js";
import { escapeHtml, fmtNumber, showToast } from "../utils.js";

const UUID_RE = /[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/g;

function linkifyIncidentIds(text) {
  const escaped = escapeHtml(text);
  return escaped.replace(
    UUID_RE,
    (id) => `<button type="button" class="cite-chip is-incident" data-open-incident="${id}">Инцидент ${id.slice(0, 8)}</button>`
  );
}

export function renderSupRagTab(container, { onOpenIncident }) {
  const state = {
    messages: [],
    incidents: [],
    documents: new Map(),
    downloadUrl: null,
    loading: true,
    error: "",
    revision: 0,
  };

  container.innerHTML = `
    <div class="rag-layout">
      <div class="block">
        <div class="block-head">
          <span class="block-title">Чат по регламентам и инцидентам (FactRAG-NLI)</span>
          <span class="dim mono">POST /api/v1/rag/query</span>
        </div>
        <div class="block-body">
          <div class="toolbar-group">
            <button type="button" class="btn sm" data-quick-q="Что делать при превышении HH на К1-Р01 и срабатывании CAMERA_SHIFTED?">
              Регламент HH и CAMERA_SHIFTED
            </button>
            <button type="button" class="btn sm" data-quick-q="Какие нарушения ТБ зафиксированы в турбинном цехе за смену?">
              Нарушения ТБ за смену
            </button>
          </div>

          <div class="rag-chat" id="rag-chat">
            <div class="dim">Задайте вопрос по регламенту КИПиА, инструкциям ТБ или журналу инцидентов смены.</div>
          </div>

          <div id="rag-citation-box" class="block" hidden>
            <div class="block-head">
              <span class="block-title" id="rag-cite-title">Цитата источника</span>
              <button type="button" class="btn sm" id="rag-cite-close">Закрыть</button>
            </div>
            <div class="block-body" id="rag-cite-body"></div>
          </div>

          <form id="rag-query-form" class="toolbar">
            <input class="input" id="rag-query-input" style="flex:1 1 240px;" placeholder="Введите вопрос к FactRAG-NLI…" required>
            <button type="submit" class="btn primary" id="rag-query-submit">Спросить FactRAG</button>
          </form>
        </div>
      </div>

      <aside class="op-side-col">
        <div class="block">
          <div class="block-head">
            <span class="block-title">Сводка и генерация отчёта .docx</span>
            <span class="dim mono">summarize-multi / generate-report</span>
          </div>
          <div class="block-body">
            <div class="field">
              <span class="field-label">Источники отчёта и сводки</span>
              <div class="toolbar-group" id="rag-filters">
                <label>Смена<input class="input sm" name="shift_id" placeholder="ID смены"></label>
                <label>Контур<select class="select sm" name="contour">
                  <option value="">Все</option><option value="gauge_cv">КИПиА</option><option value="safety_cv">ТБ</option>
                </select></label>
                <label>Зона<input class="input sm" name="zone_id" placeholder="ID зоны"></label>
                <label>С (UTC)<input class="input sm" type="date" name="date_from"></label>
                <label>По (UTC)<input class="input sm" type="date" name="date_to"></label>
                <button type="button" class="btn sm" id="rag-reload">Обновить</button>
              </div>
              <div class="dim">До 500 последних инцидентов и документы из ответов поиска. Для общей сводки выберите 3–10 источников.</div>
              <div id="rag-load-state" role="status"></div>
              <div id="rag-doc-list" class="field" style="gap:0.35rem;max-height:14rem;overflow:auto;"></div>
            </div>
            <label class="field">Шаблон
              <select class="select" id="rag-template">
                <option value="shift_supervisor_report">Сменный рапорт</option>
                <option value="period_summary_report">Сводка за период</option>
                <option value="safety_incident_act">Акт нарушения ТБ</option>
              </select>
            </label>
            <div class="field">
              <span class="field-label">Инструкции для генерации отчёта</span>
              <textarea class="textarea" id="rag-instructions">Используй только выбранные источники и приведи ссылки на них.</textarea>
            </div>

            <div class="toolbar-group">
              <button type="button" class="btn sm" id="rag-summarize-btn">Составить сводку</button>
              <button type="button" class="btn primary sm" id="rag-generate-btn">Сгенерировать отчёт</button>
              <button type="button" class="btn sm" id="rag-download-docx" disabled>Скачать .docx</button>
            </div>

            <div id="rag-summary-box" class="field" hidden>
              <span class="field-label">Сводка по документам</span>
              <div class="report-preview" id="rag-summary-text"></div>
            </div>

            <div id="rag-report-box" class="field" hidden>
              <span class="field-label">Предпросмотр отчёта (report_markdown)</span>
              <div class="report-preview" id="rag-report-text"></div>
            </div>
          </div>
        </div>
      </aside>
    </div>
  `;

  function getSelectedDocIds() {
    return Array.from(container.querySelectorAll("[data-rag-doc]:checked")).map((el) => el.value);
  }

  const list = container.querySelector("#rag-doc-list");
  const status = container.querySelector("#rag-load-state");
  const filters = container.querySelector("#rag-filters");
  const download = container.querySelector("#rag-download-docx");
  const template = container.querySelector("#rag-template");

  function resetResults() {
    state.revision++;
    state.downloadUrl = null;
    download.disabled = true;
    container.querySelector("#rag-summary-box").hidden = true;
    container.querySelector("#rag-report-box").hidden = true;
  }

  function renderSources() {
    const selected = new Set(getSelectedDocIds());
    const f = Object.fromEntries(Array.from(filters.querySelectorAll("[name]"), el => [el.name, el.value.trim()]));
    const rows = new Map();
    for (const event of state.incidents) {
      const day = new Date(event.timestamp).toISOString().slice(0, 10);
      const payload = event.payload || {};
      if ((f.shift_id && String(payload.shift_id ?? "") !== f.shift_id) ||
          (f.contour && event.source !== f.contour && payload.contour !== f.contour) ||
          (f.zone_id && String(payload.zone_id ?? "") !== f.zone_id) ||
          (f.date_from && day < f.date_from) || (f.date_to && day > f.date_to)) continue;
      rows.set("incident:" + event.event_id,
        `${day} — ${event.camera_id} / ${event.event_type} (${event.event_id.slice(0, 8)})`);
    }
    if (!Object.values(f).some(Boolean)) {
      for (const [id, title] of state.documents) rows.set(id, title);
    }
    status.textContent = state.loading ? "Загрузка…" : state.error ||
      (rows.size ? `Источников в списке — ${rows.size}` : "Нет источников по выбранным условиям.");
    list.innerHTML = Array.from(rows, ([id, title]) => `
      <label><input type="checkbox" data-rag-doc value="${escapeHtml(id)}" ${selected.has(id) ? "checked" : ""}>
      ${escapeHtml(title)}</label>`).join("");
  }

  async function reload() {
    state.loading = true;
    state.error = "";
    state.incidents = [];
    resetResults();
    renderSources();
    const btn = container.querySelector("#rag-reload");
    btn.disabled = true;
    try {
      state.incidents = await fetchRagIncidents();
    } catch (err) {
      state.error = "Не удалось получить инциденты. " + err.message;
    } finally {
      state.loading = false;
      btn.disabled = false;
      renderSources();
    }
  }

  filters.addEventListener("input", () => { resetResults(); renderSources(); });
  list.addEventListener("change", resetResults);
  template.addEventListener("change", resetResults);
  container.querySelector("#rag-instructions").addEventListener("input", resetResults);
  container.querySelector("#rag-reload").addEventListener("click", reload);
  reload();

  function renderChat() {
    const chatEl = container.querySelector("#rag-chat");
    if (!chatEl) return;
    if (state.messages.length === 0) return;

    chatEl.innerHTML = state.messages
      .map((m, msgIdx) => {
        if (m.role === "user") {
          return `<div class="rag-msg is-user"><strong>Вопрос:</strong> ${escapeHtml(m.text)}</div>`;
        }
        const d = m.response;
        const faith =
          d.faithfulness_score != null ? `Достоверность: ${fmtNumber(d.faithfulness_score * 100, 0)}%` : "";
        return `
          <div class="rag-msg">
            <div class="toolbar">
              <span class="tag ${d.refused ? "warn" : d.is_reliable ? "ok" : "stale"}">
                ${d.refused ? "ОТКАЗ МОДЕЛИ" : d.is_reliable ? "VERIFIED" : "UNVERIFIED"}
              </span>
              <span class="mono dim" style="font-size:0.75rem;">${escapeHtml(faith)}</span>
            </div>
            <div>${linkifyIncidentIds(d.answer || d.refusal_reason || "Нет ответа")}</div>
            ${
              (d.claims || []).length > 0
                ? `<div class="dim" style="font-size:0.75rem;">Проверенные факты: ${d.claims.map((c) => escapeHtml(c.text || JSON.stringify(c))).join(" | ")}</div>`
                : ""
            }
            <div class="citation-list">
              ${(d.sources || [])
                .map(
                  (src, sIdx) =>
                    `<button type="button" class="cite-chip" data-msg-idx="${msgIdx}" data-src-idx="${sIdx}">[${escapeHtml(src.source_id)}] ${escapeHtml(src.source || src.document_id)}</button>`
                )
                .join("")}
            </div>
          </div>
        `;
      })
      .join("");

    chatEl.querySelectorAll("[data-open-incident]").forEach((btn) => {
      btn.addEventListener("click", () => {
        onOpenIncident?.(btn.dataset.openIncident);
      });
    });

    chatEl.querySelectorAll("[data-msg-idx]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const msg = state.messages[Number(btn.dataset.msgIdx)];
        const src = msg?.response?.sources?.[Number(btn.dataset.srcIdx)];
        if (!src) return;
        const box = container.querySelector("#rag-citation-box");
        const title = container.querySelector("#rag-cite-title");
        const body = container.querySelector("#rag-cite-body");
        if (box && title && body) {
          box.hidden = false;
          title.textContent = `[${src.source_id}] ${src.source || src.document_id}`;
          body.innerHTML = `
            <div class="mono dim" style="font-size:0.75rem;">
              document_id: ${escapeHtml(src.document_id)} | chunk_id: ${escapeHtml(src.chunk_id)}
              ${src.page_start ? ` | стр. ${src.page_start}` : ""}
            </div>
            <div>${linkifyIncidentIds(src.text)}</div>
          `;
          body.querySelectorAll("[data-open-incident]").forEach((incBtn) => {
            incBtn.addEventListener("click", () => onOpenIncident?.(incBtn.dataset.openIncident));
          });
        }
      });
    });
  }

  container.querySelector("#rag-cite-close")?.addEventListener("click", () => {
    const box = container.querySelector("#rag-citation-box");
    if (box) box.hidden = true;
  });

  async function submitQuery(text) {
    const q = String(text || "").trim();
    if (!q) return;
    state.messages.push({ role: "user", text: q });
    renderChat();
    const btn = container.querySelector("#rag-query-submit");
    if (btn) btn.disabled = true;
    try {
      const res = await ragQuery(q, 8);
      for (const src of res.sources || []) {
        if (src.document_id && !state.incidents.some(e => "incident:" + e.event_id === src.document_id)) {
          state.documents.set(src.document_id, src.source || src.document_id);
        }
      }
      renderSources();
      state.messages.push({ role: "assistant", response: res });
      renderChat();
    } catch (err) {
      showToast(err.message || "Ошибка запроса к FactRAG", "alarm");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  container.querySelector("#rag-query-form")?.addEventListener("submit", (evt) => {
    evt.preventDefault();
    const inp = container.querySelector("#rag-query-input");
    const val = inp?.value || "";
    if (inp) inp.value = "";
    submitQuery(val);
  });

  container.querySelectorAll("[data-quick-q]").forEach((btn) => {
    btn.addEventListener("click", () => submitQuery(btn.dataset.quickQ));
  });

  for (const kind of ["summary", "report"]) {
    const isReport = kind === "report";
    const btn = container.querySelector(isReport ? "#rag-generate-btn" : "#rag-summarize-btn");
    btn.addEventListener("click", async () => {
      const ids = getSelectedDocIds();
      if (!ids.length || ids.length > 10) return showToast("Выберите от 1 до 10 источников", "warn");
      const revision = state.revision;
      const box = container.querySelector(`#rag-${kind}-box`);
      const text = container.querySelector(`#rag-${kind}-text`);
      btn.disabled = true;
      if (isReport) {
        download.disabled = true;
        state.downloadUrl = null;
      }
      box.hidden = false;
      text.textContent = "Обработка источников…";
      try {
        const instructions = container.querySelector("#rag-instructions").value.trim() || template.selectedOptions[0].text;
        const data = isReport ? await ragGenerateReport(ids, instructions, template.value) : await ragSummarizeMulti(ids);
        if (revision !== state.revision) return;
        const draft = isReport ? data.report_markdown : data.summary;
        if (data.refused || !draft) throw new Error(draft || "Сервис не сформировал ответ");
        if (data.anchor_guard_passed === false) {
          throw new Error("Не подтверждены источниками — " + data.anchor_violations.join(", "));
        }
        const missing = ids.filter(id => !data.sources?.some(src => src.document_id === id));
        if (missing.length) throw new Error("Нет данных в индексе для " + missing.join(", "));
        text.textContent = draft;
        if (isReport) {
          if (!data.download_url) throw new Error("Сервер не вернул ссылку на DOCX");
          state.downloadUrl = data.download_url;
          download.disabled = false;
        }
      } catch (err) {
        if (revision === state.revision) text.textContent = err.message;
      } finally {
        btn.disabled = false;
      }
    });
  }
  download.addEventListener("click", async () => {
    if (!state.downloadUrl) return;
    download.disabled = true;
    try {
      await downloadReport(state.downloadUrl);
    } catch (err) {
      showToast(err.message, "alarm");
    } finally {
      download.disabled = !state.downloadUrl;
    }
  });

  return () => { state.revision++; };
}
