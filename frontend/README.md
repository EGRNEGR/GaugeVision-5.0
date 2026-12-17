# Фронтенд GaugeVision 5.0

Лёгкий модульный SPA на HTML5 + CSS3 + ES6-модулях без `node_modules` и сборщиков.

## Запуск для локальной проверки и демо

Порт `5173` совпадает со списком `CORS_ORIGINS` в `gateway/config.py`:

```powershell
python -m http.server 5173 --directory frontend
```

Открыть в браузере: `http://localhost:5173/#/login`

## Роуты и роли

- `#/login` — вход через `POST /api/v1/auth/login` или быстрый демо-вход;
- `#/operator` — пульт КИПиА, мастер 2 реперов, ссылки на Reduced UI / ZIP трудных кропов, лента `/ws/operator`;
- `#/supervisor` — 3 вкладки («Камеры ТБ» с WebRTC/PTT/TTS, «Внештатные ситуации» с кропами и тепловой картой, «Документы (FactRAG)» с цитатами и выгрузкой `.docx`).
