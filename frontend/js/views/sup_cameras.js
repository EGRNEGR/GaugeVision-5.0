import { fetchSafetyCameras, sendWebRtcOffer } from "../api.js";
import { TTS_PRESETS } from "../config.js";
import { escapeHtml, fmtNumber, showToast } from "../utils.js";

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
    pttActive: false,
    pttTimer: null,
    pttRemaining: 0,
    micStream: null,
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
              <button type="button" class="btn" id="ptt-btn">Push-to-Talk (удерживать / нажать)</button>
              <span class="mono dim" id="ptt-status">Готов (TTL 30 с)</span>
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

  function selectedCam() {
    return state.cameras.find((c) => c.camera_id === state.selectedId) || state.cameras[0] || null;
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
              <canvas width="360" height="202" data-cam-canvas="${escapeHtml(cam.camera_id)}"></canvas>
            </div>
            <div class="cam-foot">
              <div>
                <div class="mono" style="font-weight:700;">${escapeHtml(cam.camera_id)}</div>
                <div class="dim" style="font-size:0.75rem;">${escapeHtml(cam.zone || "Пост ТБ")}</div>
              </div>
              <div class="toolbar-group">
                <span class="mono dim" style="font-size:0.75rem;">${cam.fps != null ? fmtNumber(cam.fps, 1) + " fps" : "—"}</span>
                <span class="tag ${cam.online ? "ok" : "stale"}">${cam.online ? "ONLINE" : "OFFLINE"}</span>
              </div>
            </div>
          </button>
        `;
      })
      .join("");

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
    idEl.textContent = cam.camera_id;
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

  async function negotiateWebRtc(cameraId, withMic = false) {
    if (state.peerConn) {
      state.peerConn.close();
      state.peerConn = null;
    }
    const videoEl = container.querySelector("#cam-focus-video");
    const focusCanvas = container.querySelector("#cam-focus-canvas");
    if (typeof RTCPeerConnection === "undefined") {
      return { demo: true };
    }
    try {
      const pc = new RTCPeerConnection();
      state.peerConn = pc;
      pc.addTransceiver("video", { direction: "recvonly" });
      pc.addTransceiver("audio", { direction: withMic ? "sendrecv" : "recvonly" });

      if (withMic && navigator.mediaDevices?.getUserMedia) {
        try {
          state.micStream = await navigator.mediaDevices.getUserMedia({ audio: true });
          state.micStream.getAudioTracks().forEach((track) => pc.addTrack(track, state.micStream));
        } catch {
          showToast("Микрофон недоступен — используется сигнальный канал PTT", "warn");
        }
      }

      pc.ontrack = (evt) => {
        if (videoEl && evt.streams?.[0]) {
          videoEl.srcObject = evt.streams[0];
          videoEl.hidden = false;
          if (focusCanvas) focusCanvas.hidden = true;
        }
      };

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      const res = await sendWebRtcOffer(cameraId, {
        type: "offer",
        sdp: pc.localDescription?.sdp || offer.sdp,
      });
      if (res.answer?.sdp) {
        await pc.setRemoteDescription(res.answer);
        return { demo: false };
      }
      pc.close();
      state.peerConn = null;
    } catch {
      /* fallback to canvas */
    }
    if (videoEl) videoEl.hidden = true;
    if (focusCanvas) focusCanvas.hidden = false;
    return { demo: true };
  }

  async function selectCamera(cameraId) {
    state.selectedId = cameraId;
    renderGrid();
    renderFocusMeta();
    await negotiateWebRtc(cameraId, false);
  }

  function stopPtt() {
    if (state.pttTimer) {
      clearInterval(state.pttTimer);
      state.pttTimer = null;
    }
    if (state.micStream) {
      state.micStream.getTracks().forEach((t) => t.stop());
      state.micStream = null;
    }
    state.pttActive = false;
    state.pttRemaining = 0;
    const btn = container.querySelector("#ptt-btn");
    const st = container.querySelector("#ptt-status");
    if (btn) btn.classList.remove("ptt-active");
    if (st) st.textContent = "Готов (TTL 30 с)";
  }

  async function togglePtt() {
    const cam = selectedCam();
    if (!cam) return;
    if (state.pttActive) {
      stopPtt();
      showToast(`Push-to-Talk на ${cam.camera_id} завершён`, "info");
      return;
    }
    state.pttActive = true;
    state.pttRemaining = 30;
    const btn = container.querySelector("#ptt-btn");
    const st = container.querySelector("#ptt-status");
    if (btn) btn.classList.add("ptt-active");
    if (st) st.textContent = `Эфир -> ${cam.camera_id} (${state.pttRemaining} с)`;
    await negotiateWebRtc(cam.camera_id, true);
    state.ttsLog.unshift({
      camera_id: cam.camera_id,
      time: new Date().toLocaleTimeString("ru-RU"),
      text: "PTT: открыт двусторонний голосовой канал (backchannel=1)",
    });
    renderTtsLog();

    state.pttTimer = setInterval(() => {
      state.pttRemaining -= 1;
      if (state.pttRemaining <= 0) {
        stopPtt();
        showToast("PTT автоматически освобождён по TTL (30 с)", "warn");
      } else if (st) {
        st.textContent = `Эфир -> ${cam.camera_id} (${state.pttRemaining} с)`;
      }
    }, 1000);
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

  container.querySelector("#ptt-btn")?.addEventListener("click", togglePtt);

  container.querySelectorAll("[data-tts-text]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const cam = selectedCam();
      const text = btn.dataset.ttsText;
      if (!cam) return;
      if ("speechSynthesis" in window) {
        try {
          window.speechSynthesis.cancel();
          const utt = new SpeechSynthesisUtterance(text);
          utt.lang = "ru-RU";
          window.speechSynthesis.speak(utt);
        } catch {
          /* ignore */
        }
      }
      await sendWebRtcOffer(cam.camera_id, { type: "offer", sdp: "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=tts\r\n" }).catch(
        () => {}
      );
      state.ttsLog.unshift({
        camera_id: cam.camera_id,
        time: new Date().toLocaleTimeString("ru-RU"),
        text: `TTS: «${text}»`,
      });
      renderTtsLog();
      showToast(`Отправлено в ${cam.camera_id}: ${text}`, "ok");
    });
  });

  async function load() {
    const res = await fetchSafetyCameras();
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
    clearInterval(animTimer);
    stopPtt();
    if (state.peerConn) {
      state.peerConn.close();
      state.peerConn = null;
    }
  };
}
