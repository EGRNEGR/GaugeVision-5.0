import { renderSupCamerasTab } from "./sup_cameras.js";
import { renderSupIncidentsTab } from "./sup_incidents.js";
import { renderSupRagTab } from "./sup_rag.js";

const TABS = [
  { id: "cameras", label: "Камеры ТБ" },
  { id: "incidents", label: "Внештатные ситуации" },
  { id: "rag", label: "Документы (FactRAG)" },
];

export function renderSupervisorView(root) {
  let activeTab = "cameras";
  let focusedIncidentId = null;
  let cleanupTab = () => {};

  root.innerHTML = `
    <div class="subbar">
      <nav class="tabs" id="sup-tabs" aria-label="Разделы начальника смены">
        ${TABS.map(
          (t) =>
            `<button type="button" class="tab-btn" data-sup-tab="${t.id}" aria-selected="${t.id === activeTab}">${t.label}</button>`
        ).join("")}
      </nav>
      <div class="subbar-actions">
        <span class="dim mono">Контур начальника смены (/supervisor)</span>
      </div>
    </div>
    <div class="page-body" id="sup-tab-body"></div>
  `;

  function mountTab(tabId) {
    cleanupTab();
    activeTab = tabId;
    root.querySelectorAll("[data-sup-tab]").forEach((btn) => {
      btn.setAttribute("aria-selected", String(btn.dataset.supTab === activeTab));
    });
    const host = root.querySelector("#sup-tab-body");
    if (!host) return;
    if (activeTab === "cameras") {
      cleanupTab = renderSupCamerasTab(host);
    } else if (activeTab === "incidents") {
      cleanupTab = renderSupIncidentsTab(host, { initialEventId: focusedIncidentId });
    } else {
      cleanupTab = renderSupRagTab(host, {
        onOpenIncident: (eventId) => {
          focusedIncidentId = eventId;
          mountTab("incidents");
        },
      });
    }
  }

  root.querySelectorAll("[data-sup-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      focusedIncidentId = null;
      mountTab(btn.dataset.supTab);
    });
  });

  mountTab("cameras");

  return () => {
    cleanupTab();
  };
}
