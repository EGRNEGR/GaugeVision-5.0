const winCfg = (typeof window !== "undefined" && window.__GV5_CONFIG__) || {};

function readStoredBase(key, fallback) {
  try {
    const val = localStorage.getItem(key);
    return val ? val.replace(/\/+$/, "") : fallback;
  } catch {
    return fallback;
  }
}

const defaultApiBase = winCfg.API_BASE || readStoredBase("gv5_api_base", window.location.origin);
const defaultWsBase =
  winCfg.WS_BASE ||
  defaultApiBase.replace(/^https:/i, "wss:").replace(/^http:/i, "ws:");

export const RUNTIME = {
  API_BASE: defaultApiBase,
  WS_BASE: defaultWsBase,
  GAUGE_CV_BASE: winCfg.GAUGE_CV_BASE || readStoredBase("gv5_gauge_cv_base", "https://127.0.0.1:8443"),
  GO2RTC_BASE: winCfg.GO2RTC_BASE || readStoredBase("gv5_go2rtc_base", "http://127.0.0.1:1984"),
};

export const ENDPOINTS = {
  HEALTH: "/health",
  AUTH_LOGIN: "/api/v1/auth/login",
  AUTH_LOGOUT: "/api/v1/auth/logout",
  AUTH_ME: "/api/v1/auth/me",
  GAUGES: "/api/v1/gauges",
  gaugeDetail: (instrumentId) => `/api/v1/gauges/${encodeURIComponent(instrumentId)}`,
  gaugeHistory: (instrumentId, limit = 120) =>
    `/api/v1/gauges/${encodeURIComponent(instrumentId)}/history?limit=${encodeURIComponent(limit)}`,
  INCIDENTS: "/api/v1/incidents",
  incidentDetail: (eventId) => `/api/v1/incidents/${encodeURIComponent(eventId)}`,
  incidentCrop: (eventId) => `/api/v1/incidents/${encodeURIComponent(eventId)}/crop`,
  incidentStatus: (eventId) => `/api/v1/incidents/${encodeURIComponent(eventId)}/status`,
  incidentComments: (eventId) => `/api/v1/incidents/${encodeURIComponent(eventId)}/comments`,
  SAFETY_CAMERAS: "/api/v1/safety/cameras",
  SAFETY_EVENTS: "/api/v1/safety/events",
  SCALE_PREVIEW: "/api/v1/gauge/calibration/ocr-suggest",
  ALIGNMENT_TEST: "/api/v1/gauge/alignment/test",
  RAG_SUMMARIZE: "/api/v1/rag/summarize",
  RAG_QUERY: "/api/v1/rag/query",
  RAG_SUMMARIZE_MULTI: "/api/v1/rag/summarize-multi",
  RAG_GENERATE_REPORT: "/api/v1/rag/generate-report",
  WEBRTC_STREAMS: "/api/v1/webrtc/streams",
  webrtcOffer: (cameraId) => `/api/v1/webrtc/${encodeURIComponent(cameraId)}/offer`,
  webrtcPtt: (cameraId) => `/api/v1/webrtc/${encodeURIComponent(cameraId)}/ptt`,
  WS_OPERATOR: "/ws/operator",
  WS_INCIDENTS: "/ws/incidents",
};

export const GAUGE_CV_LINKS = {
  reducedUi: () => `${RUNTIME.GAUGE_CV_BASE}/reduced`,
  hardCasesZip: () => `${RUNTIME.API_BASE}/api/v1/hard-cases/export.zip`,
};

export const TTS_PRESETS = [
  { id: "no_helmet", text: "Наденьте каску!" },
  { id: "zone_intrusion", text: "Покиньте опасную зону!" },
  { id: "no_vest", text: "Наденьте сигнальный жилет!" },
];
