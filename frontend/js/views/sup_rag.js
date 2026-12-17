import { ragGenerateReport, ragQuery, ragSummarizeMulti } from "../api.js";
import { DEMO_DOCUMENTS } from "../demo_data.js";
import { downloadDocxReport } from "../docx_export.js";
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
    selectedDocs: DEMO_DOCUMENTS.map((d) => d.document_id),
    summaryText: "",
    reportMarkdown: "",
    reportSources: [],
    activeCitation: null,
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
              <span class="field-label">Документы для анализа (document_ids)</span>
              <div id="rag-doc-list" class="field" style="gap:0.35rem;">
                ${DEMO_DOCUMENTS.map(
                  (doc) => `
                    <label style="display:flex;align-items:center;gap:0.45rem;">
                      <input type="checkbox" value="${escapeHtml(doc.document_id)}" checked data-rag-doc>
                      <span>${escapeHtml(doc.title)}</span>
                      <span class="mono dim" style="font-size:0.6875rem;">(${escapeHtml(doc.document_id)})</span>
                    </label>
                  `
                ).join("")}
              </div>
            </div>

            <div class="field">
              <span class="field-label">Инструкции для генерации отчёта</span>
              <textarea class="textarea" id="rag-instructions">Подготовь сводный сменный отчёт: критические уставки КИПиА, события CAMERA_SHIFTED, нарушения ТБ и план действий следующей смены.</textarea>
            </div>

            <div class="toolbar-group">
              <button type="button" class="btn sm" id="rag-summarize-btn">Собрать сводный отчёт</button>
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
      state.messages.push({ role: "assistant", response: res.data });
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

  container.querySelector("#rag-summarize-btn")?.addEventListener("click", async () => {
    const docIds = getSelectedDocIds();
    if (docIds.length === 0) {
      showToast("Выберите хотя бы один документ", "warn");
      return;
    }
    const res = await ragSummarizeMulti(docIds);
    state.summaryText = res.data.summary;
    const box = container.querySelector("#rag-summary-box");
    const txt = container.querySelector("#rag-summary-text");
    if (box && txt) {
      box.hidden = false;
      txt.textContent = state.summaryText;
    }
    showToast("Сводный отчёт собран", "ok");
  });

  container.querySelector("#rag-generate-btn")?.addEventListener("click", async () => {
    const docIds = getSelectedDocIds();
    const instructions = container.querySelector("#rag-instructions")?.value.trim() || "Сменный отчёт";
    if (docIds.length === 0) {
      showToast("Выберите хотя бы один документ", "warn");
      return;
    }
    try {
      const res = await ragGenerateReport(docIds, instructions);
      state.reportMarkdown = res.data.report_markdown;
      state.reportSources = res.data.sources || [];
      const box = container.querySelector("#rag-report-box");
      const txt = container.querySelector("#rag-report-text");
      const dlBtn = container.querySelector("#rag-download-docx");
      if (box && txt) {
        box.hidden = false;
        txt.textContent = state.reportMarkdown;
      }
      if (dlBtn) dlBtn.disabled = false;
      showToast("Отчёт сформирован и готов к выгрузке в .docx", "ok");
    } catch (err) {
      showToast(err.message || "Ошибка генерации отчёта", "alarm");
    }
  });

  container.querySelector("#rag-download-docx")?.addEventListener("click", () => {
    if (!state.reportMarkdown) return;
    downloadDocxReport(state.reportMarkdown, state.reportSources, "gaugevision_shift_report.docx");
    showToast("Файл .docx сформирован и скачан", "ok");
  });

  return () => {};
}
