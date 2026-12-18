# doc_rag (GaugeVision 5.0)

Сервис гибридного поиска и верифицируемой генерации ответов по нормативно-технической документации (RU/EN) и инцидентам смены SQLite (`EventEnvelope`), перенесённый из `FactRAG-NLI` и адаптированный под контракты [CONTRACTS.md](../../CONTRACTS.md).

## Режимы LLM (`LLM_BACKEND` / `RAG_LLM_BACKEND`)

- `mock` (по умолчанию) — детерминированный режим без GPU, сети и `.gguf`-весов: извлекает дословные фрагменты из найденных чанков и возвращает ответ со ссылками `[S1]`, `citations` и `is_reliable: false`.
- `openai_compat` — вызов любого OpenAI-совместимого API через `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL`.
- `local` — подключение к локальному Ollama (`RAG_LLM_LOCAL_PROVIDER=ollama`) или vLLM (`RAG_LLM_LOCAL_PROVIDER=vllm`) без обязательной загрузки весов при старте сервиса.

## Эндпоинты

- `GET /health` — состояние сервиса, активный `llm_backend`, количество документов, чанков и проиндексированных инцидентов.
- `POST /api/v1/rag/query` (и алиас `POST /query`) — `{query, top_k?}` → `answer`, `sources`, `citations` (с `incident_id` для событий смены), `claims`, `refused`, `is_reliable`, `faithfulness_score`.
- `POST /summarize` и `POST /api/v1/rag/summarize` принимают `document_id` для одиночной сводки.
- `POST /summarize/multi` и `POST /api/v1/rag/summarize-multi` принимают суммарно до 10 источников в `document_ids`, `event_ids` и `reports`. Для 1–2 документов ответ содержит предупреждение.
- `POST /reports/generate` и `POST /api/v1/rag/generate-report` возвращают Markdown и при выборе `template_type` ссылку `download_url`. Для получения самого DOCX задайте `response_format=docx`.
- `POST /api/v1/rag/sync-incidents` — ручная синхронизация SQLite-таблицы `incidents`.
- `POST /ingest`, `POST /ingest/text` — индексация локальных документов и текста.

Для поиска, сводок и отчётов можно передать объект `filters` с полями `shift_id`, `zone_id`, `contour`, `date_from`, `date_to`. Даты без времени включают весь указанный день по UTC. Для инцидентов контур по умолчанию совпадает с источником (`gauge_cv` или `safety_cv`).

Если задан `DOC_RAG_API_TOKEN`, передавайте `Authorization: Bearer <токен>` на всех маршрутах, кроме `/health`. Проверка `RAG_NLI_ANCHOR_GUARD` по умолчанию включена. При расхождениях смотрите `anchor_guard_passed` и `anchor_violations`.

Сервис ищет JPEG и PNG внутри `CROP_ROOT` или `RAG_DOCUMENT_ROOT/crops`. Задайте `RAG_GENERATED_REPORTS_DIR` вне корня документов. По умолчанию каталог `generated_reports` находится рядом с ним. Для OCR сканов включите `RAG_PDF_OCR_ENABLED=true` и установите `pytesseract`, `pdf2image`, Poppler и Tesseract с языками `rus` и `eng`.

## Локальный запуск (Windows)

```powershell
$env:LLM_BACKEND="mock"
C:\C1\GaugeVS\.venv\Scripts\python.exe -m uvicorn api:app --app-dir services/doc_rag --host 127.0.0.1 --port 8003
```

Зависимости перечислены в `requirements.txt` (`qdrant-client`, `rank-bm25`, `pydantic-settings` опциональны — при их отсутствии используются встроенные Pure-Python/NumPy реализации).
