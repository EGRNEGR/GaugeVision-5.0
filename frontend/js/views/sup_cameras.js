import { acquirePttLock, fetchSafetyCameras, releasePttLock, sendWebRtcOffer } from "../api.js";
import { TTS_PRESETS } from "../config.js";
import { escapeHtml, fmtNumber, showToast } from "../utils.js";

const PTT_TTL_S = 30;
const PTT_HOLD_MS = 300;
const PTT_READY = `Готов (TTL ${PTT_TTL_S} с)`;

function drawCameraCanvas(canvas, cam, tick) {
  const ctx = canvas.getContext("2d");
  const w = canvas.width;
  const h = canvas.height;
  ctx.fillStyle = "#080b0e";
  ctx.fillRect(0, 0, w, h);

  if (!cam.online) {
    ctx.fillStyle = "#161a1e";
    ctx.fillRect(0, 0, w, h);
    ctx.fillStyle = "#8d96a0";
    ctx.font = "bold 14px monospace";
    ctx.textAlign = "center";
    ctx.fillText(`КАМЕРА ${cam.camera_id} — ОФЛАЙН`, w / 2, h / 2);
    return;
  }

  // Simulated industrial workshop background
  ctx.strokeStyle = "#1b222a";
  ctx.lineWidth = 1;
  for (let x = 0; x < w; x += 36) {
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, h);
    ctx.stroke();
  }
  for (let y = 0; y < h; y += 36) {
    ctx.beginPath();
    ctx.moveTo(0, y);
    ctx.lineTo(w, y);
    ctx.stroke();
  }

  // Danger zone polygon
  ctx.strokeStyle = "rgba(231, 168, 58, 0.7)";
  ctx.setLineDash([6, 4]);
  ctx.strokeRect(26, h - 90, w - 52, 70);
  ctx.setLineDash([]);

  // Moving worker bbox
  const px = 60 + ((tick * 7 + cam.camera_id.charCodeAt(cam.camera_id.length - 1) * 19) % (w - 140));
  const py = h - 108;
  const isAlert = cam.camera_id === "cam-02";
  ctx.strokeStyle = isAlert ? "#f05a5f" : "#52b073";
  ctx.lineWidth = 2;
  ctx.strokeRect(px, py, 44, 82);
  ctx.fillStyle = isAlert ? "#f05a5f" : "#52b073";
  ctx.font = "bold 11px monospace";
  ctx.fillText(isAlert ? "NO_HELMET 0.92" : "PPE_OK 0.97", px, py - 5);

  // HUD overlay
  ctx.fillStyle = "rgba(15, 18, 21, 0.78)";
  ctx.fillRect(8, 8, 185, 22);
  ctx.fillStyle = "#e1e5e9";
  ctx.font = "11px monospace";
  ctx.textAlign = "left";
  ctx.fillText(`${cam.camera_id} | ${new Date().toLocaleTimeString("ru-RU")}`, 14, 23);
}

export function renderSupCamerasTab(container) {
  const state = {
    cameras: [],
    gridCols: 2,
    selectedId: null,
    ptt: null,
    disposed: false,
    peerConn: null,
    ttsLog: [],
    demoTick: 0,
  };

  container.innerHTML = `
    <div class="sup-cam-layout">
      <div class="block">
        <div class="block-head">
          <span class="block-title">Сетка камер ТБ (WebRTC / go2rtc)</span>
          <div class="toolbar-group">
            <div class="seg" id="cam-layout-seg">
              <button type="button" class="seg-btn" data-cols="1" aria-pressed="false">1</button>
              <button type="button" class="seg-btn" data-cols="2" aria-pressed="true">2×2</button>
              <button type="button" class="seg-btn" data-cols="3" aria-pressed="false">3×3</button>
            </div>
            <button type="button" class="btn sm" id="cam-refresh">Обновить</button>
          </div>
        </div>
        <div id="cam-grid" class="cam-grid" data-cols="2"></div>
      </div>

      <aside class="op-side-col">
        <div class="block">
          <div class="block-head">
            <span class="block-title">Крупный просмотр и связь</span>
            <span class="mono dim" id="cam-active-id">—</span>
          </div>
          <div class="block-body">
            <div class="cam-video-box" id="cam-focus-box">
              <video id="cam-focus-video" autoplay playsinline muted hidden></video>
              <canvas id="cam-focus-canvas" width="480" height="270"></canvas>
            </div>

            <div class="kv-grid" id="cam-focus-meta"></div>

            <div class="toolbar">
              <button type="button" class="btn" id="ptt-btn" aria-pressed="false">Push-to-Talk (удерживать / нажать)</button>
              <span class="mono dim" id="ptt-status">${PTT_READY}</span>
            </div>

            <div>
              <div class="field-label" style="margin-bottom:0.35rem;">Быстрые TTS-предупреждения в камеру</div>
              <div class="tts-grid" id="tts-presets">
                ${TTS_PRESETS.map(
                  (p) =>
                    `<button type="button" class="btn sm" data-tts-id="${escapeHtml(p.id)}" data-tts-text="${escapeHtml(p.text)}">${escapeHtml(p.text)}</button>`
                ).join("")}
              </div>
            </div>

            <div>
              <div class="field-label" style="margin-bottom:0.35rem;">Журнал голосовых оповещений</div>
              <div id="tts-log" class="feed-list" style="max-height:11rem;"></div>
            </div>
          </div>
        </div>
      </aside>
    </div>
  `;

  const pttButton = container.querySelector("#ptt-btn");
  const pttStatus = container.querySelector("#ptt-status");

  function selectedCam() {
    return state.cameras.find((c) => c.camera_id === state.selectedId) || state.cameras[0] || null;
  }

  function hasVideo(cam) {
    const video = container.querySelector("#cam-focus-video");
    return cam.camera_id === state.selectedId && !video?.hidden && video?.srcObject &&
      state.peerConn?.connectionState === "connected";
  }

  function renderGrid() {
    const grid = container.querySelector("#cam-grid");
    if (!grid) return;
    grid.dataset.cols = String(state.gridCols);
    grid.innerHTML = state.cameras
      .map((cam) => {
        const isSel = cam.camera_id === state.selectedId;
        return `
          <button type="button" class="cam-tile ${isSel ? "is-selected" : ""}" data-cam-id="${escapeHtml(cam.camera_id)}">
            <div class="cam-video-box">
              ${hasVideo(cam) ? '<video data-live-video autoplay playsinline muted></video>' :
                `<canvas width="360" height="202" data-cam-canvas="${escapeHtml(cam.camera_id)}"></canvas>`}
            </div>
            <div class="cam-foot">
              <div>
                <div class="mono" style="font-weight:700;">${escapeHtml(cam.camera_id)}</div>
                <div class="dim" style="font-size:0.75rem;">${escapeHtml(cam.zone || "Пост ТБ")}</div>
              </div>
              <div class="toolbar-group">
                <span class="tag">${hasVideo(cam) ? "WebRTC" : "Демо-превью"}</span>
                <span class="mono dim" style="font-size:0.75rem;">${cam.fps != null ? fmtNumber(cam.fps, 1) + " fps" : "—"}</span>
                <span class="tag ${cam.online ? "ok" : "stale"}">${cam.online ? "ONLINE" : "OFFLINE"}</span>
              </div>
            </div>
          </button>
        `;
      })
      .join("");

    const live = grid.querySelector("[data-live-video]");
    if (live) live.srcObject = container.querySelector("#cam-focus-video").srcObject;
    grid.querySelectorAll("[data-cam-id]").forEach((btn) => {
      btn.addEventListener("click", () => selectCamera(btn.dataset.camId));
    });
    drawAllCanvases();
  }

  function drawAllCanvases() {
    container.querySelectorAll("[data-cam-canvas]").forEach((canvas) => {
      const cam = state.cameras.find((c) => c.camera_id === canvas.dataset.camCanvas);
      if (cam) drawCameraCanvas(canvas, cam, state.demoTick);
    });
    const focusCanvas = container.querySelector("#cam-focus-canvas");
    const cam = selectedCam();
    if (focusCanvas && cam) {
      drawCameraCanvas(focusCanvas, cam, state.demoTick);
    }
  }

  function renderFocusMeta() {
    const cam = selectedCam();
    const idEl = container.querySelector("#cam-active-id");
    const metaEl = container.querySelector("#cam-focus-meta");
    if (!cam || !metaEl) return;
    idEl.textContent = cam.camera_id + (hasVideo(cam) ? " — WebRTC" : " — демо-превью");
    metaEl.innerHTML = `
      <div class="kv-cell"><div class="kv-k">Статус</div><div class="kv-v">${cam.online ? "ONLINE" : "OFFLINE"}</div></div>
      <div class="kv-cell"><div class="kv-k">FPS</div><div class="kv-v">${cam.fps != null ? fmtNumber(cam.fps, 1) : "—"}</div></div>
      <div class="kv-cell"><div class="kv-k">Инференс</div><div class="kv-v">${cam.inference_ms != null ? fmtNumber(cam.inference_ms, 1) + " мс" : "—"}</div></div>
    `;
  }

  function renderTtsLog() {
    const el = container.querySelector("#tts-log");
    if (!el) return;
    if (state.ttsLog.length === 0) {
      el.innerHTML = `<div class="dim">Оповещений за текущую сессию ещё не отправлялось.</div>`;
      return;
    }
    el.innerHTML = state.ttsLog
      .map(
        (entry) => `
          <div class="feed-item">
            <div class="toolbar">
              <span class="tag info">${escapeHtml(entry.camera_id)}</span>
              <span class="mono dim" style="font-size:0.6875rem;">${escapeHtml(entry.time)}</span>
            </div>
            <div>${escapeHtml(entry.text)}</div>
          </div>
        `
      )
      .join("");
  }

  function stopMic(ptt) {
    ptt.micStream?.getTracks().forEach((track) => track.stop());
    ptt.micStream = null;
  }

  async function negotiateWebRtc(cameraId, ptt = null) {
    if (state.peerConn) {
      state.peerConn.close();
      state.peerConn = null;
    }
    const videoEl = container.querySelector("#cam-focus-video");
    const focusCanvas = container.querySelector("#cam-focus-canvas");
    videoEl.hidden = true;
    videoEl.srcObject = null;
    focusCanvas.hidden = false;
    renderGrid();
    renderFocusMeta();
    if (typeof RTCPeerConnection === "undefined") return false;
    let pc;
    try {
      pc = new RTCPeerConnection();
      state.peerConn = pc;
      pc.addTransceiver("video", { direction: "recvonly" });
      pc.addTransceiver("audio", { direction: ptt ? "sendrecv" : "recvonly" });

      if (ptt?.presetStream) {
        const sender = pc.getTransceivers().find(t => t.receiver.track.kind === "audio").sender;
        await sender.replaceTrack(ptt.presetStream.getAudioTracks()[0]);
      } else if (ptt && navigator.mediaDevices?.getUserMedia) {
        try {
          const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
          if (ptt.stopped || state.peerConn !== pc) {
            stream.getTracks().forEach((track) => track.stop());
          } else {
            ptt.micStream = stream;
            stream.getAudioTracks().forEach((track) => pc.addTrack(track, stream));
          }
        } catch {
          if (!ptt.stopped) showToast("Микрофон недоступен", "warn");
        }
      }

      if (state.peerConn !== pc) return false;
      let videoTrack;
      function syncVideo() {
        if (state.peerConn !== pc || state.disposed) return;
        const active = pc.connectionState === "connected" && videoTrack?.readyState === "live" && !videoTrack.muted;
        videoEl.hidden = !active;
        focusCanvas.hidden = !!active;
        renderGrid();
        renderFocusMeta();
      }
      pc.onconnectionstatechange = syncVideo;
      pc.ontrack = ({ track }) => {
        if (state.peerConn !== pc || track.kind !== "video") return;
        videoTrack = track;
        videoEl.srcObject = new MediaStream([track]);
        track.onunmute = track.onmute = track.onended = syncVideo;
        syncVideo();
      };

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      // The offer is sent once over HTTP, with no separate ICE candidate endpoint.
      const iceDeadline = performance.now() + 2000;
      while (pc.iceGatheringState !== "complete" && performance.now() < iceDeadline) {
        if (state.peerConn !== pc || ptt?.stopped) return false;
        await new Promise(resolve => setTimeout(resolve, 50));
      }
      if (state.peerConn !== pc || ptt?.stopped) return false;
      const res = await sendWebRtcOffer(cameraId, {
        type: "offer",
        sdp: pc.localDescription?.sdp || offer.sdp,
      });
      if (state.peerConn !== pc) return false;
      if (res.answer?.sdp) {
        await pc.setRemoteDescription(res.answer);
        return state.peerConn === pc;
      }
    } catch {
      /* fallback to canvas */
    }
    if (ptt) stopMic(ptt);
    if (pc && state.peerConn !== pc) return false;
    pc?.close();
    state.peerConn = null;
    if (videoEl) videoEl.hidden = true;
    if (focusCanvas) focusCanvas.hidden = false;
    return false;
  }

  async function selectCamera(cameraId) {
    if (state.ptt) {
      if (cameraId === state.selectedId) return;
      void stopPtt();
    }
    state.selectedId = cameraId;
    renderGrid();
    renderFocusMeta();
    await negotiateWebRtc(cameraId);
  }

  function setPttActive(active) {
    pttButton.classList.toggle("ptt-active", active);
    pttButton.setAttribute("aria-pressed", String(active));
  }

  async function stopPtt(message = PTT_READY) {
    const ptt = state.ptt;
    if (!ptt || ptt.stopped) return;
    ptt.stopped = true;
    ptt.presetStream?.getTracks().forEach(track => track.stop());
    clearTimeout(ptt.timer);
    stopMic(ptt);
    setPttActive(false);
    pttButton.disabled = true;
    pttStatus.textContent = "Освобождаем канал…";

    // A release during acquisition must still unlock a late successful response.
    const result = await ptt.request;
    if (result.locked) {
      const release = await releasePttLock(ptt.cameraId);
      if (release.error || release.offline) {
        message = "Не удалось снять блокировку. Она снимется по TTL";
      }
    }
    state.ptt = null;
    if (!state.disposed) {
      pttButton.disabled = false;
      pttStatus.textContent = message;
    }
  }

  async function startPtt() {
    const cam = selectedCam();
    if (!cam || state.ptt || state.disposed) return;
    const requestStarted = performance.now();
    const ptt = { cameraId: cam.camera_id, request: acquirePttLock(cam.camera_id), stopped: false };
    state.ptt = ptt;
    pttStatus.textContent = "Запрашиваем канал…";
    const result = await ptt.request;
    if (ptt.stopped) return;
    if (result.status === 409 || result.error) {
      state.ptt = null;
      const warning = result.status === 409 ? "Канал занят другим оператором" : result.error;
      pttStatus.textContent = warning;
      showToast(warning, "warn");
      return;
    }

    const demo = result.offline === true;
    const deadline = demo ? performance.now() + PTT_TTL_S * 1000 : requestStarted + result.remaining_s * 1000;
    const label = demo ? "Демо-режим" : "Канал закреплён";
    setPttActive(true);
    function renderCountdown() {
      const remainingMs = deadline - performance.now();
      if (remainingMs <= 0) {
        void stopPtt(demo ? "Демо-режим завершён" : "Время Push-to-Talk истекло");
        return;
      }
      pttStatus.textContent = `${label} — ${ptt.cameraId} (${Math.ceil(remainingMs / 1000)} с)`;
      ptt.timer = setTimeout(renderCountdown, Math.min(1000, remainingMs));
    }
    renderCountdown();
    if (ptt.stopped) return;

    state.ttsLog.unshift({
      camera_id: ptt.cameraId,
      time: new Date().toLocaleTimeString("ru-RU"),
      text: demo ? "Демо-режим — имитация сеанса PTT" : "PTT — канал заблокирован на шлюзе",
    });
    renderTtsLog();
    if (!demo && !(await negotiateWebRtc(ptt.cameraId, ptt)) && !ptt.stopped) {
      showToast("Голосовой канал WebRTC недоступен", "warn");
    }
  }

  container.querySelectorAll("#cam-layout-seg [data-cols]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.gridCols = Number(btn.dataset.cols);
      container.querySelectorAll("#cam-layout-seg [data-cols]").forEach((b) => {
        b.setAttribute("aria-pressed", String(b === btn));
      });
      renderGrid();
    });
  });

  let pttPress = null;
  pttButton.addEventListener("pointerdown", (event) => {
    if (!event.isPrimary || event.button !== 0 || pttPress || !selectedCam()) return;
    if (state.ptt) {
      void stopPtt();
      return;
    }
    pttPress = { id: event.pointerId, started: performance.now() };
    pttButton.setPointerCapture(event.pointerId);
    void startPtt();
  });

  function finishPttPress(event) {
    if (pttPress?.id !== event.pointerId) return;
    const held = performance.now() - pttPress.started >= PTT_HOLD_MS;
    pttPress = null;
    if (held || event.type !== "pointerup") void stopPtt();
  }

  for (const name of ["pointerup", "pointercancel", "lostpointercapture"]) {
    pttButton.addEventListener(name, finishPttPress);
  }
  pttButton.addEventListener("click", (event) => {
    // Pointer activation was handled on pointerdown. Keyboard activation has no click count.
    if (event.detail !== 0) return;
    if (state.ptt) void stopPtt();
    else void startPtt();
  });

  // The gateway grants the exclusive PTT lease. Send the recorded phrase
  // over its negotiated WebRTC backchannel, never to the local speakers.
  async function sendPreset(cam, preset) {
    if (state.ptt) throw new Error("Голосовой канал занят");
    const started = performance.now();
    const audio = new AudioContext();
    const destination = audio.createMediaStreamDestination();
    const ptt = {
      cameraId: cam.camera_id, presetStream: destination.stream, stopped: false,
      request: acquirePttLock(cam.camera_id),
    };
    state.ptt = ptt;
    pttButton.disabled = true;
    pttStatus.textContent = "Запрашиваем канал для предупреждения…";
    try {
      await audio.resume();
      const lease = await ptt.request;
      if (!lease.locked || ptt.stopped) {
        throw new Error(lease.error || (lease.status === 409 ? "Канал занят" : "Нет доступа к PTT"));
      }
      ptt.timer = setTimeout(() => void stopPtt(), Math.max(0, started + lease.remaining_s * 1000 - performance.now()));
      const response = await fetch(new URL(`../alerts/${preset}.wav`, import.meta.url));
      if (!response.ok) throw new Error("Нет записи предупреждения");
      const phrase = audio.createBufferSource();
      phrase.buffer = await audio.decodeAudioData(await response.arrayBuffer());
      phrase.connect(destination);
      if (ptt.stopped || !await negotiateWebRtc(cam.camera_id, ptt)) throw new Error("Нет соединения WebRTC");
      const pc = state.peerConn;
      const deadline = performance.now() + 6000;
      while (!ptt.stopped && pc.connectionState !== "connected" && performance.now() < deadline) {
        await new Promise(resolve => setTimeout(resolve, 100));
      }
      const tx = pc.getTransceivers().find(t => t.sender.track?.kind === "audio");
      if (ptt.stopped || pc.connectionState !== "connected" || !tx?.currentDirection?.includes("send")) {
        throw new Error("Обратный аудиоканал недоступен");
      }
      pttStatus.textContent = "Передаём предупреждение…";
      await new Promise(resolve => {
        phrase.onended = resolve;
        phrase.start();
      });
      if (ptt.stopped || pc.connectionState !== "connected") throw new Error("Передача прервана");
      return "Передано в WebRTC, воспроизведение на камере не подтверждено";
    } finally {
      destination.stream.getTracks().forEach(track => track.stop());
      if (state.ptt === ptt) await stopPtt();
      await audio.close();
    }
  }

  container.querySelectorAll("[data-tts-text]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const cam = selectedCam();
      if (!cam) return;
      btn.disabled = true;
      let status;
      try {
        status = await sendPreset(cam, btn.dataset.ttsId);
        showToast(status, "info");
      } catch (err) {
        status = "Ошибка передачи — " + err.message;
        showToast(status, "alarm");
      } finally {
        btn.disabled = false;
      }
      state.ttsLog.unshift({
        camera_id: cam.camera_id, time: new Date().toLocaleTimeString("ru-RU"),
        text: `«${btn.dataset.ttsText}» — ${status}`,
      });
      renderTtsLog();
    });
  });

  async function load() {
    const res = await fetchSafetyCameras();
    if (state.disposed) return;
    state.cameras = res.items;
    if (!state.selectedId && state.cameras.length > 0) {
      state.selectedId = state.cameras[0].camera_id;
    }
    renderGrid();
    renderFocusMeta();
    renderTtsLog();
  }

  container.querySelector("#cam-refresh")?.addEventListener("click", load);
  load();

  const animTimer = setInterval(() => {
    state.demoTick += 1;
    drawAllCanvases();
  }, 550);

  return () => {
    state.disposed = true;
    clearInterval(animTimer);
    void stopPtt();
    if (state.peerConn) {
      state.peerConn.close();
      state.peerConn = null;
    }
  };
}
