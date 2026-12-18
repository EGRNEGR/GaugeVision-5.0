import { checkHealth, login, loginDemo } from "../api.js";
import { RUNTIME } from "../config.js";
import { defaultRouteForRole, navigateTo } from "../router.js";
import { escapeHtml, showToast } from "../utils.js";

export function renderLoginView(root) {
  root.innerHTML = `
    <section class="login-page">
      <div class="login-hero">
        <div>
          <span class="brand-mark">GAUGEVISION 5.0</span>
          <h1 class="login-hero-title">Промышленный пульт КИПиА и видеоаналитики ТБ</h1>
          <p class="login-hero-lead">
            Единый контур контроля аналоговых приборов, автовыравнивания кадра по реперам,
            WebRTC-наблюдения с двусторонней связью и проверки регламентов через FactRAG-NLI.
          </p>
        </div>

        <div class="login-specs">
          <div class="login-spec-cell">
            <div class="login-spec-label">Контракт API</div>
            <div class="login-spec-val">${escapeHtml(RUNTIME.API_BASE)}/api/v1</div>
          </div>
          <div class="login-spec-cell">
            <div class="login-spec-label">Шлюз / Статус</div>
            <div class="login-spec-val" id="login-health-val">Проверка /health…</div>
          </div>
          <div class="login-spec-cell">
            <div class="login-spec-label">Роли доступа</div>
            <div class="login-spec-val">operator / supervisor / admin</div>
          </div>
          <div class="login-spec-cell">
            <div class="login-spec-label">Режим устойчивости</div>
            <div class="login-spec-val">Автоматический Demo Fallback</div>
          </div>
        </div>
      </div>

      <div class="login-panel">
        <div>
          <div class="block-title" style="font-size:1.125rem;">Вход в систему</div>
          <div class="muted" style="margin-top:0.25rem;">
            Авторизация через POST /api/v1/auth/login (cookie gv_session + JWT в localStorage)
          </div>
        </div>

        <form id="login-form" class="field" style="gap:0.85rem;">
          <label class="field">
            <span class="field-label">Логин (учётка стенда)</span>
            <input class="input" id="login-user" name="username" autocomplete="username" value="operator" required>
          </label>
          <label class="field">
            <span class="field-label">Пароль</span>
            <input class="input" id="login-pass" name="password" type="password" autocomplete="current-password" placeholder="Введите пароль" required>
          </label>
          <div id="login-error" class="muted" style="color:var(--alarm);min-height:1.1rem;"></div>
          <button class="btn primary" type="submit" id="login-submit">Войти в пульт</button>
        </form>

        <div class="block">
          <div class="block-head">
            <span class="block-title">Быстрый демо-вход (для жюри / офлайн-стенда)</span>
          </div>
          <div class="block-body">
            <div class="toolbar-group">
              <button class="btn sm" type="button" data-demo-role="operator">Оператор (/operator)</button>
              <button class="btn sm" type="button" data-demo-role="supervisor">Начальник смены (/supervisor)</button>
              <button class="btn sm" type="button" data-demo-role="admin">Администратор (оба режима)</button>
            </div>
            <div class="dim" style="font-size:0.75rem;">
              Если gateway или один из CV-сервисов временно недоступен, интерфейс продолжит работу на контрольных данных.
            </div>
          </div>
        </div>
      </div>
    </section>
  `;

  const healthEl = root.querySelector("#login-health-val");
  checkHealth().then((res) => {
    if (!healthEl) return;
    healthEl.textContent = res.ok ? "Онлайн (200 OK)" : "Офлайн — готов Demo Fallback";
    healthEl.style.color = res.ok ? "var(--ok)" : "var(--warn)";
  });

  const form = root.querySelector("#login-form");
  const errEl = root.querySelector("#login-error");
  const submitBtn = root.querySelector("#login-submit");

  form?.addEventListener("submit", async (evt) => {
    evt.preventDefault();
    errEl.textContent = "";
    submitBtn.disabled = true;
    try {
      const username = root.querySelector("#login-user").value;
      const password = root.querySelector("#login-pass").value;
      const session = await login(username, password);
      showToast(
        session.demo
          ? `Вход в демо-режим: ${session.username} (${session.role})`
          : `Вход выполнен: ${session.username} (${session.role})`,
        session.demo ? "warn" : "ok"
      );
      navigateTo(defaultRouteForRole(session.role));
    } catch (err) {
      errEl.textContent = err.message || "Не удалось выполнить вход";
    } finally {
      submitBtn.disabled = false;
    }
  });

  root.querySelectorAll("[data-demo-role]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const role = btn.dataset.demoRole;
      const session = loginDemo(role, role);
      showToast(`Активен демо-режим: ${session.role}`, "warn");
      navigateTo(defaultRouteForRole(session.role));
    });
  });

  return () => {};
}
