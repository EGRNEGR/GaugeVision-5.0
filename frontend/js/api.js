import { ENDPOINTS, RUNTIME } from "./config.js";
import {
  DEMO_CAMERAS,
  DEMO_GAUGES,
  DEMO_INCIDENTS,
  DEMO_OPERATOR_FEED,
  DEMO_RAG_RESPONSES,
} from "./demo_data.js";

const SESSION_KEY = "gv5_session";
const JWT_KEY = "gv5_jwt";
const LOCAL_FEED_KEY = "gv5_local_operator_feed";

const clone = (obj) => JSON.parse(JSON.stringify(obj));

export const serviceStatus = {
  gateway: "unknown",
  gauge_cv: "unknown",
  safety_cv: "unknown",
  doc_rag: "unknown",
  webrtc: "unknown",
};

const statusListeners = new Set();
const localOperatorListeners = new Set();
const localIncidentListeners = new Set();

function notifyServiceStatus() {
  for (const cb of statusListeners) {
    try {
      cb({ ...serviceStatus });
    } catch {
      /* ignore listener errors */
    }
  }
}

export function onServiceStatusChange(cb) {
  statusListeners.add(cb);
  return () => statusListeners.delete(cb);
}

export function setServiceState(name, state) {
  if (serviceStatus[name] !== state) {
    serviceStatus[name] = state;
    notifyServiceStatus();
  }
}

function makeDemoJwt(username, role, expiresAtIso) {
  const encode = (obj) =>
    btoa(unescape(encodeURIComponent(JSON.stringify(obj))))
      .replace(/=+$/, "")
      .replace(/\+/g, "-")
      .replace(/\//g, "_");
  const header = encode({ alg: "HS256", typ: "JWT" });
  const payload = encode({
    iss: "gaugevision-demo",
    sub: username,
    role,
    exp: Math.floor(new Date(expiresAtIso).getTime() / 1000),
  });
  return `${header}.${payload}.demo-signature`;
}

export function getSession() {
  try {
    const raw = localStorage.getItem(SESSION_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || !parsed.role || !parsed.username) return null;
    return parsed;
  } catch {
    return null;
  }
}

export function getStoredJwt() {
  try {
    return localStorage.getItem(JWT_KEY);
  } catch {
    return null;
  }
}

function saveSession(session, jwtToken) {
  localStorage.setItem(SESSION_KEY, JSON.stringify(session));
  localStorage.setItem(JWT_KEY, jwtToken);
}

export function clearSession() {
  localStorage.removeItem(SESSION_KEY);
  localStorage.removeItem(JWT_KEY);
}

async function apiFetch(path, options = {}, timeoutMs = 4500) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  const headers = { ...(options.headers || {}) };
  if (options.body && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  try {
    const res = await fetch(`${RUNTIME.API_BASE}${path}`, {
      ...options,
      headers,
      credentials: "include",
      signal: ctrl.signal,
    });
    return res;
  } finally {
    clearTimeout(timer);
  }
}

export async function checkHealth() {
  try {
    const res = await apiFetch(ENDPOINTS.HEALTH, { method: "GET" }, 2500);
    if (res.ok) {
      setServiceState("gateway", "online");
      return { ok: true, data: await res.json() };
    }
    setServiceState("gateway", "demo");
    return { ok: false, status: res.status };
  } catch {
    setServiceState("gateway", "demo");
    return { ok: false, status: 0 };
  }
}

export async function login(username, password) {
  const cleanUser = String(username || "").trim();
  const cleanPass = String(password || "");
  if (!cleanUser || !cleanPass) {
    throw new Error("Укажите логин и пароль");
  }
  try {
    const res = await apiFetch(ENDPOINTS.AUTH_LOGIN, {
      method: "POST",
      body: JSON.stringify({ username: cleanUser, password: cleanPass }),
    });
    if (res.ok) {
      const data = await res.json();
      setServiceState("gateway", "online");
      const session = {
        username: data.username,
        role: data.role,
        expires_at: data.expires_at,
        demo: false,
      };
      const token = data.access_token || data.token || makeDemoJwt(data.username, data.role, data.expires_at);
      saveSession(session, token);
      return session;
    }
    const errBody = await res.json().catch(() => ({}));
    throw new Error(errBody.detail || `Ошибка авторизации (${res.status})`);
  } catch (err) {
    if (err instanceof TypeError || err.name === "AbortError") {
      setServiceState("gateway", "demo");
      const inferredRole = ["operator", "supervisor", "admin"].includes(cleanUser)
        ? cleanUser
        : "operator";
      return loginDemo(inferredRole, cleanUser);
    }
    throw err;
  }
}

export function loginDemo(role = "operator", username = role) {
  const validRole = ["operator", "supervisor", "admin"].includes(role) ? role : "operator";
  const expiresAt = new Date(Date.now() + 8 * 3600_000).toISOString();
  const session = {
    username: username || validRole,
    role: validRole,
    expires_at: expiresAt,
    demo: true,
  };
  saveSession(session, makeDemoJwt(session.username, validRole, expiresAt));
  if (serviceStatus.gateway === "unknown") {
    setServiceState("gateway", "demo");
  }
  return session;
}

export async function logout() {
  try {
    await apiFetch(ENDPOINTS.AUTH_LOGOUT, { method: "POST" }, 1500);
  } catch {
    /* ignore */
  }
  clearSession();
}

export async function fetchGauges() {
  try {
    const res = await apiFetch(ENDPOINTS.GAUGES);
    if (res.ok) {
      const data = await res.json();
      setServiceState("gauge_cv", "online");
      return { items: data, demo: false };
    }
    setServiceState("gauge_cv", "demo");
  } catch {
    setServiceState("gauge_cv", "demo");
  }
  return { items: clone(DEMO_GAUGES), demo: true };
}

export async function fetchGaugeHistory(instrumentId, limit = 120) {
  try {
    const res = await apiFetch(ENDPOINTS.gaugeHistory(instrumentId, limit));
    if (res.ok) {
      setServiceState("gauge_cv", "online");
      return { items: await res.json(), demo: false };
    }
  } catch {
    /* fallback */
  }
  const found = DEMO_GAUGES.find((g) => g.instrument_id === instrumentId);
  return { items: clone(found?.history || []), demo: true };
}

export async function patchGauge(instrumentId, payload) {
  try {
    const res = await apiFetch(ENDPOINTS.gaugeDetail(instrumentId), {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
    if (res.ok) {
      setServiceState("gauge_cv", "online");
      return { item: await res.json(), demo: false };
    }
    const err = await res.json().catch(() => ({}));
    if (res.status === 403) {
      return { error: err.detail || "Недостаточно прав (требуется роль supervisor)", status: 403, demo: true };
    }
  } catch {
    setServiceState("gauge_cv", "demo");
  }
  return { item: { instrument_id: instrumentId, ...payload }, demo: true };
}

export async function fetchSafetyCameras() {
  try {
    const [safetyRes, rtcRes] = await Promise.allSettled([
      apiFetch(ENDPOINTS.SAFETY_CAMERAS),
      apiFetch(ENDPOINTS.WEBRTC_STREAMS),
    ]);
    let safetyList = null;
    let rtcList = null;
    if (safetyRes.status === "fulfilled" && safetyRes.value.ok) {
      safetyList = await safetyRes.value.json();
      setServiceState("safety_cv", "online");
    } else {
      setServiceState("safety_cv", "demo");
    }
    if (rtcRes.status === "fulfilled" && rtcRes.value.ok) {
      rtcList = await rtcRes.value.json();
      setServiceState("webrtc", "online");
    } else {
      setServiceState("webrtc", "demo");
    }
    if (safetyList || rtcList) {
      const merged = new Map();
      for (const cam of rtcList || []) {
        merged.set(cam.camera_id, {
          camera_id: cam.camera_id,
          online: Boolean(cam.online),
          fps: null,
          inference_ms: null,
          zone: cam.camera_id === "demo_phone" ? "Смартфон Browser Ingest" : `Пост ${cam.camera_id}`,
        });
      }
      for (const cam of safetyList || []) {
        const prev = merged.get(cam.camera_id) || {};
        merged.set(cam.camera_id, { ...prev, ...cam, zone: prev.zone || `Пост ${cam.camera_id}` });
      }
      if (merged.size > 0) {
        return { items: Array.from(merged.values()), demo: !(safetyList && rtcList) };
      }
    }
  } catch {
    setServiceState("safety_cv", "demo");
    setServiceState("webrtc", "demo");
  }
  return { items: clone(DEMO_CAMERAS), demo: true };
}

export async function sendWebRtcOffer(cameraId, offer) {
  try {
    const res = await apiFetch(ENDPOINTS.webrtcOffer(cameraId), {
      method: "POST",
      body: JSON.stringify(offer),
    });
    if (res.ok) {
      setServiceState("webrtc", "online");
      return { answer: await res.json(), demo: false };
    }
    setServiceState("webrtc", "demo");
  } catch {
    setServiceState("webrtc", "demo");
  }
  return { answer: null, demo: true };
}

async function requestPttLock(cameraId, action) {
  let response;
  try {
    response = await apiFetch(ENDPOINTS.webrtcPtt(cameraId), {
      method: "POST",
      body: JSON.stringify({ action }),
    });
  } catch (err) {
    if (err instanceof TypeError) return { offline: true };
    return { error: err.name === "AbortError" ? "Шлюз не ответил вовремя" : "Ошибка запроса PTT" };
  }

  if (response.status === 409) return { status: 409 };
  if (response.status === 401) return { error: "Войдите в систему для доступа к Push-to-Talk" };
  if (response.status === 403) return { error: "Недостаточно прав для Push-to-Talk" };
  if (response.status !== 200) return { error: `Ошибка PTT (${response.status})` };

  const result = await response.json().catch(() => null);
  if (result?.camera_id !== cameraId || result.locked !== (action === "lock") ||
      !Number.isFinite(result.remaining_s) || result.remaining_s < 0) {
    return { error: "Некорректный ответ шлюза PTT" };
  }
  return result;
}

export function acquirePttLock(cameraId) {
  return requestPttLock(cameraId, "lock");
}

export function releasePttLock(cameraId) {
  return requestPttLock(cameraId, "unlock");
}

export async function fetchIncidents(filters = {}) {
  const params = new URLSearchParams();
  for (const key of ["source", "camera_id", "event_type", "severity", "status", "limit"]) {
    if (filters[key]) params.set(key, String(filters[key]));
  }
  const qs = params.toString();
  const path = qs ? `${ENDPOINTS.INCIDENTS}?${qs}` : ENDPOINTS.INCIDENTS;
  try {
    const res = await apiFetch(path);
    if (res.ok) {
      setServiceState("gateway", "online");
      return { items: await res.json(), demo: false };
    }
  } catch {
    setServiceState("gateway", "demo");
  }
  let items = clone(DEMO_INCIDENTS);
  if (filters.source) items = items.filter((e) => e.source === filters.source);
  if (filters.status) items = items.filter((e) => e.status === filters.status);
  if (filters.severity) items = items.filter((e) => e.severity === filters.severity);
  if (filters.camera_id) items = items.filter((e) => e.camera_id === filters.camera_id);
  return { items, demo: true };
}

export async function updateIncidentStatus(eventId, status, reason = null) {
  const body = { status };
  if (reason && reason.trim()) {
    body.reason = reason.trim();
  }
  try {
    const res = await apiFetch(ENDPOINTS.incidentStatus(eventId), {
      method: "PATCH",
      body: JSON.stringify(body),
    });
    if (res.ok) {
      const updated = await res.json();
      emitLocalIncident({ type: "incident.updated", data: updated });
      return { item: updated, demo: false };
    }
    const err = await res.json().catch(() => ({}));
    if (res.status >= 400 && res.status < 500) {
      throw new Error(err.detail || `Ошибка смены статуса (${res.status})`);
    }
  } catch (err) {
    if (!(err instanceof TypeError || err.name === "AbortError")) {
      throw err;
    }
  }
  const found = DEMO_INCIDENTS.find((e) => e.event_id === eventId) || { event_id: eventId };
  const updated = { ...found, status };
  emitLocalIncident({ type: "incident.updated", data: updated });
  return { item: updated, demo: true };
}

export async function postIncidentComment(eventId, { body, kind = "comment", operator = null }) {
  const payload = { body, kind };
  if (operator) payload.operator = operator;
  try {
    const res = await apiFetch(ENDPOINTS.incidentComments(eventId), {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (res.ok) {
      const msg = await res.json();
      pushLocalOperatorMessage({ type: `operator.${kind}`, data: msg });
      return { item: msg, demo: false };
    }
    const err = await res.json().catch(() => ({}));
    if (res.status >= 400 && res.status < 500) {
      throw new Error(err.detail || `Ошибка отправки (${res.status})`);
    }
  } catch (err) {
    if (!(err instanceof TypeError || err.name === "AbortError")) {
      throw err;
    }
  }
  const session = getSession();
  const msg = {
    event_id: eventId,
    author: session?.username || "supervisor",
    timestamp: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
    body,
    kind,
    operator,
  };
  pushLocalOperatorMessage({ type: `operator.${kind}`, data: msg });
  return { item: msg, demo: true };
}

export function loadLocalOperatorFeed() {
  try {
    const raw = localStorage.getItem(LOCAL_FEED_KEY);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed) && parsed.length > 0) return parsed;
    }
  } catch {
    /* ignore */
  }
  return clone(DEMO_OPERATOR_FEED);
}

export function saveLocalOperatorFeed(items) {
  try {
    localStorage.setItem(LOCAL_FEED_KEY, JSON.stringify(items.slice(0, 60)));
  } catch {
    /* ignore */
  }
}

export function pushLocalOperatorMessage(envelope) {
  const item = { ...envelope.data, kind: envelope.type === "operator.task" ? "task" : "comment", acked: false };
  const current = loadLocalOperatorFeed();
  saveLocalOperatorFeed([item, ...current]);
  for (const cb of localOperatorListeners) {
    try {
      cb(envelope);
    } catch {
      /* ignore */
    }
  }
}

function emitLocalIncident(envelope) {
  for (const cb of localIncidentListeners) {
    try {
      cb(envelope);
    } catch {
      /* ignore */
    }
  }
}

export async function ragQuery(query, topK = 8) {
  try {
    const res = await apiFetch(
      ENDPOINTS.RAG_QUERY,
      {
        method: "POST",
        body: JSON.stringify({ query, top_k: topK }),
      },
      12000
    );
    if (res.ok) {
      setServiceState("doc_rag", "online");
      return { data: await res.json(), demo: false };
    }
    setServiceState("doc_rag", "demo");
  } catch {
    setServiceState("doc_rag", "demo");
  }
  const resp = clone(DEMO_RAG_RESPONSES.defaultQuery);
  return {
    data: {
      ...resp,
      answer: `По запросу «${query}»: ${resp.answer}`,
    },
    demo: true,
  };
}

export async function ragSummarizeMulti(documentIds) {
  try {
    const res = await apiFetch(
      ENDPOINTS.RAG_SUMMARIZE_MULTI,
      {
        method: "POST",
        body: JSON.stringify({ document_ids: documentIds }),
      },
      15000
    );
    if (res.ok) {
      setServiceState("doc_rag", "online");
      return { data: await res.json(), demo: false };
    }
    setServiceState("doc_rag", "demo");
  } catch {
    setServiceState("doc_rag", "demo");
  }
  return { data: clone(DEMO_RAG_RESPONSES.summary), demo: true };
}

export async function ragGenerateReport(documentIds, instructions) {
  try {
    const res = await apiFetch(
      ENDPOINTS.RAG_GENERATE_REPORT,
      {
        method: "POST",
        body: JSON.stringify({ document_ids: documentIds, instructions }),
      },
      20000
    );
    if (res.ok) {
      setServiceState("doc_rag", "online");
      return { data: await res.json(), demo: false };
    }
    const err = await res.json().catch(() => ({}));
    if (res.status === 403) {
      throw new Error(err.detail || "Генерация отчёта доступна ролям supervisor и admin");
    }
    setServiceState("doc_rag", "demo");
  } catch (err) {
    if (!(err instanceof TypeError || err.name === "AbortError")) {
      throw err;
    }
    setServiceState("doc_rag", "demo");
  }
  const rep = clone(DEMO_RAG_RESPONSES.report);
  rep.report_markdown += `\n\n> Инструкции: ${instructions}\n> Документы: ${documentIds.join(", ")}\n`;
  return { data: rep, demo: true };
}

export function connectChannelWs(channelPath, onMessage, onState) {
  let socket = null;
  let closed = false;
  let retryTimer = null;
  const isOperator = channelPath === ENDPOINTS.WS_OPERATOR;
  const localSet = isOperator ? localOperatorListeners : localIncidentListeners;
  localSet.add(onMessage);

  const open = () => {
    if (closed) return;
    try {
      socket = new WebSocket(`${RUNTIME.WS_BASE}${channelPath}`);
      onState?.("connecting");
      socket.onopen = () => {
        onState?.("online");
      };
      socket.onmessage = (evt) => {
        try {
          onMessage(JSON.parse(evt.data));
        } catch {
          /* ignore invalid json */
        }
      };
      socket.onclose = () => {
        if (closed) return;
        onState?.("demo");
        retryTimer = setTimeout(open, 6000);
      };
      socket.onerror = () => {
        onState?.("demo");
      };
    } catch {
      onState?.("demo");
    }
  };

  open();

  return () => {
    closed = true;
    localSet.delete(onMessage);
    if (retryTimer) clearTimeout(retryTimer);
    if (socket && socket.readyState <= 1) {
      socket.close();
    }
  };
}
