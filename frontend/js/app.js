import {
  getSession,
  logout,
  onServiceStatusChange,
  serviceStatus,
} from "./api.js";
import {
  currentRoute,
  navigateTo,
  resolveGuardedRoute,
} from "./router.js";
import { escapeHtml, showToast } from "./utils.js";
import { renderLoginView } from "./views/login_view.js";
import { renderOperatorView } from "./views/operator_view.js";
import { renderSupervisorView } from "./views/supervisor_view.js";

const THEME_KEY = "gv5_theme";
let activeCleanup = () => {};

function getTheme() {
  try {
    return localStorage.getItem(THEME_KEY) === "light" ? "light" : "dark";
  } catch {
    return "dark";
  }
}

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  try {
    localStorage.setItem(THEME_KEY, theme);
  } catch {
    /* ignore */
  }
}

function stateLabel(st) {
  if (st === "online") return "онлайн";
  if (st === "demo") return "демо";
  if (st === "offline") return "офлайн";
  return "…";
}

function renderHeader(session, activeRoute) {
  const header = document.getElementById("app-header");
  if (!header) return;
  if (!session || activeRoute === "/login") {
    header.hidden = true;
    header.innerHTML = "";
    return;
  }

  header.hidden = false;
  const theme = getTheme();
  const isAdmin = session.role === "admin";

  header.innerHTML = `
    <div class="head-left">
      <div class="head-brand">
        <span class="brand-mark">GV5</span>
        <div>
          <div class="brand-title">GaugeVision 5.0</div>
          <div class="brand-sub">Промышленный пульт КИПиА и ТБ</div>
        </div>
      </div>

      <div class="service-strip" id="svc-strip">
        ${Object.entries(serviceStatus)
          .map(
            ([name, st]) =>
              `<span class="svc-pill" data-svc="${escapeHtml(name)}" data-state="${escapeHtml(st)}"><span class="svc-dot"></span>${escapeHtml(name)}: ${stateLabel(st)}</span>`
          )
          .join("")}
      </div>
    </div>

    <div class="head-right">
      ${
        isAdmin
          ? `<div class="role-switch" aria-label="Переключатель режима администратора">
               <button type="button" data-nav="/operator" aria-pressed="${activeRoute === "/operator"}">Оператор</button>
               <button type="button" data-nav="/supervisor" aria-pressed="${activeRoute === "/supervisor"}">Начальник смены</button>
             </div>`
          : ""
      }

      <button type="button" class="btn sm" id="theme-toggle">
        ${theme === "dark" ? "Светлая тема" : "Тёмная тема"}
      </button>

      <div class="user-chip">
        <span class="mono" style="font-weight:700;">${escapeHtml(session.username)}</span>
        <span class="tag info">${escapeHtml(session.role)}</span>
      </div>

      <button type="button" class="btn sm danger" id="logout-btn">Выйти</button>
    </div>
  `;

  header.querySelectorAll("[data-nav]").forEach((btn) => {
    btn.addEventListener("click", () => navigateTo(btn.dataset.nav));
  });

  header.querySelector("#theme-toggle")?.addEventListener("click", () => {
    const next = getTheme() === "dark" ? "light" : "dark";
    applyTheme(next);
    renderHeader(getSession(), currentRoute());
  });

  header.querySelector("#logout-btn")?.addEventListener("click", async () => {
    await logout();
    showToast("Сессия завершена", "info");
    navigateTo("/login");
  });
}

function mountCurrentRoute() {
  const root = document.getElementById("app-root");
  if (!root) return;

  const requested = currentRoute();
  const resolved = resolveGuardedRoute(requested);
  if (location.hash !== `#${resolved}`) {
    history.replaceState(null, "", `#${resolved}`);
  }

  activeCleanup();
  activeCleanup = () => {};

  const session = getSession();
  renderHeader(session, resolved);

  try {
    if (resolved === "/login") {
      activeCleanup = renderLoginView(root);
    } else if (resolved === "/operator") {
      activeCleanup = renderOperatorView(root);
    } else {
      activeCleanup = renderSupervisorView(root);
    }
  } catch (err) {
    root.innerHTML = `
      <div class="page-body">
        <div class="block">
          <div class="block-head"><span class="block-title">Аварийное восстановление интерфейса</span></div>
          <div class="block-body">
            <div>Не удалось отобразить экран ${escapeHtml(resolved)}: ${escapeHtml(err?.message || err)}</div>
            <button type="button" class="btn primary sm" id="recover-login">Вернуться ко входу</button>
          </div>
        </div>
      </div>
    `;
    root.querySelector("#recover-login")?.addEventListener("click", () => navigateTo("/login"));
  }
}

function bootstrap() {
  applyTheme(getTheme());
  onServiceStatusChange(() => {
    renderHeader(getSession(), resolveGuardedRoute(currentRoute()));
  });
  window.addEventListener("hashchange", mountCurrentRoute);
  window.addEventListener("popstate", mountCurrentRoute);
  mountCurrentRoute();
}

bootstrap();
