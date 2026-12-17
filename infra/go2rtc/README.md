# go2rtc — WebRTC, Two-Way Audio и Browser Ingest

1. Запустите `go2rtc` из корня репозитория: `docker compose up -d go2rtc` (порты `1984` API, `8554` RTSP, `8555` WebRTC TCP/UDP).
2. Для режима **Browser Ingest** со смартфона откройте страницу по **HTTPS** (через reverse-proxy gateway или TLS-туннель): браузер блокирует `getUserMedia` (камеру и микрофон) на небезопасном HTTP по локальной сети.
3. На смартфоне перейдите по ссылке ingest для потока `demo_phone`:
   `https://<хост>/webrtc.html?src=demo_phone&mode=webrtc&media=video+audio+microphone`
4. Проверьте появление потока в `GET http://127.0.0.1:1984/api/streams` и через `GET /api/v1/webrtc/streams`.
5. Подключите плеер оператора через `POST /api/v1/webrtc/demo_phone/offer` (или `webrtc.html?src=demo_phone` на ПК).
6. Для проверки **Two-Way Audio (`backchannel=1`)** удерживайте микрофон в `webrtc.html` или отправьте пресет через `POST /api/streams?dst=cam-01&src=ffmpeg:/config/alerts/no_helmet.wav#audio=opus`.
7. Перед передачей голоса с пульта запрашивайте эксклюзивную блокировку в `ptt_manager.PTTManager` (TTL 30 с — говорит только один начальник смены).
