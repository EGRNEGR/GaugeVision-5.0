export function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function decimalsForRange(span) {
  const abs = Math.abs(Number(span) || 0);
  if (abs <= 2.5) return 3;
  if (abs <= 25) return 2;
  if (abs <= 250) return 1;
  return 0;
}

export function fmtNumber(value, decimals = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "—";
  }
  const num = Number(value);
  const absStr = new Intl.NumberFormat("ru-RU", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  }).format(Math.abs(num));
  return num < 0 ? `−${absStr}` : absStr;
}

export function fmtTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleTimeString("ru-RU", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export function fmtDateTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleString("ru-RU", {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export const EVENT_TYPE_LABELS = {
  GAUGE_THRESHOLD_BREACH: "Выход за уставку",
  GAUGE_STALE: "Нет свежих данных",
  CAMERA_SHIFTED: "Смещение камеры",
  REJECTED_RATE: "Фильтр выбросов",
  OCCLUDED: "Перекрытие прибора",
  NO_HELMET: "Нет каски",
  NO_VEST: "Нет жилета",
  FALL_DETECTED: "Падение работника",
  ZONE_INTRUSION: "Вход в опасную зону",
  DROWSINESS_ALERT: "Признаки усталости",
  FIRE_SMOKE: "Огонь или дым",
  LOW_LIGHT_DEGRADED: "Низкая освещённость",
};

export const STATUS_LABELS = {
  new: "Новый",
  ack: "Квитирован",
  resolved: "Закрыт",
  false_positive: "Ложное",
};

export const SEVERITY_LABELS = {
  info: "Инфо",
  warning: "Предупр.",
  critical: "Авария",
};

export const GAUGE_STATUS_LABELS = {
  VALID: "VALID",
  STALE: "STALE",
  CAMERA_SHIFTED: "CAMERA_SHIFTED",
  REJECTED_RATE: "REJECTED_RATE",
  OCCLUDED: "OCCLUDED",
};

export function resolveGaugeStatus(gauge) {
  if (!gauge) return "STALE";
  const reading = gauge.reading;
  const codes = [reading, gauge].flatMap(item => [
    item?.diagnostic_status, item?.invalid_reason, item?.event_type,
    item?.quality, item?.level, item?.cv_status, item?.status,
  ]).map(value => String(value || "").toUpperCase());
  for (const code of codes) {
    if (["PARTIAL_OCCLUSION", "SEVERE_GLARE", "UNREADABLE_DIAL", "SCALE_NOT_VISIBLE"].includes(code)) return "OCCLUDED";
    if (["CAMERA_SHIFTED", "REJECTED_RATE", "OCCLUDED"].includes(code)) return code;
  }
  if (reading?.valid === false || codes.some(c => ["STALE", "GAUGE_STALE", "NO_FRESH_DATA"].includes(c))) {
    return "STALE";
  }
  if (!reading && !codes.includes("VALID")) return "STALE";
  return "VALID";
}

export function showToast(message, kind = "info", timeoutMs = 4200) {
  const host = document.getElementById("toast-host");
  if (!host) return;
  const el = document.createElement("div");
  el.className = "toast";
  el.dataset.kind = kind;
  el.innerHTML = `<span>${escapeHtml(message)}</span><button class="btn sm" type="button" aria-label="Закрыть">×</button>`;
  const close = () => el.remove();
  el.querySelector("button")?.addEventListener("click", close);
  host.appendChild(el);
  if (timeoutMs > 0) {
    setTimeout(close, timeoutMs);
  }
}
