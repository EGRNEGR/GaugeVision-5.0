# go2rtc — WebRTC, Two-Way Audio и Browser Ingest

Образ закреплён на стандартной (не slim) сборке `alexxit/go2rtc:1.11.0` (`GO2RTC_IMAGE` в `.env`), чтобы сохранить `ffmpeg` для TTS и аудио-оповещений.

1. Запустите `go2rtc` из корня репозитория: `docker compose up -d go2rtc` (порты `1984` API, `8554` RTSP, `8555` WebRTC TCP/UDP).
2. Для режима **Browser Ingest** со смартфона откройте страницу по **HTTPS** (через reverse-proxy gateway или TLS-туннель): браузер блокирует `getUserMedia` (камеру и микрофон) на небезопасном HTTP по локальной сети.
3. На смартфоне перейдите по ссылке ingest для потока `demo_phone`:
   `https://<хост>/webrtc.html?src=demo_phone&mode=webrtc&media=video+audio+microphone`
4. Проверьте появление потока в `GET http://127.0.0.1:1984/api/streams` и через `GET /api/v1/webrtc/streams`.
5. Подключите плеер оператора через `POST /api/v1/webrtc/demo_phone/offer` (или `webrtc.html?src=demo_phone` на ПК).
6. Для проверки **Two-Way Audio (`backchannel=1`)** удерживайте микрофон в `webrtc.html` или отправьте пресет через `POST /api/streams?dst=cam-01&src=ffmpeg:/config/alerts/no_helmet.wav#audio=opus`.
7. Перед передачей голоса с пульта запрашивайте эксклюзивную блокировку в `ptt_manager.PTTManager` (TTL 30 с — говорит только один начальник смены).

## Особенности go2rtc v1.11.0

- Именованные потоки `ffmpeg:` (`cam-01`, `cam-onvif-01`) по умолчанию работают через **NUT over pipes** в обе стороны. Если на живом стенде возникнет несовместимость с камерой или кодеком, добавьте `#input=rtsp` и/или `#output=rtsp`.
- Локальный `ffmpeg:/config/alerts/zone_intrusion.wav#audio=opus#audio=pcmu` читает файл напрямую (флаги RTSP не требуются).
- Для `exec`-backchannel (если будет добавлен) в v1.11.0 по умолчанию используется NUT; для raw PCM/WAV указывайте `#format=pcm` или `#format=wav`.
- Вместо `#killtimeout=0` для отключения принудительного завершения используется `#killtimeout=-1` (в текущей конфигурации параметр не задан).
- Консольные логи пишутся в `stderr`; для просмотра `stderr` дочерних `exec`-процессов требуется `log.level: trace`.
