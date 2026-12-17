# doc_rag (GaugeVision 5.0)

Сервис гибридного поиска и верифицируемой генерации ответов по нормативно-технической документации (RU/EN) и инцидентам смены SQLite (`EventEnvelope`), перенесённый из `FactRAG-NLI` и адаптированный под контракты [CONTRACTS.md](../../CONTRACTS.md).

## Режимы LLM (`LLM_BACKEND` / `RAG_LLM_BACKEND`)

- `mock` (по умолчанию) — детерминированный режим без GPU, сети и `.gguf`-весов: извлекает дословные фрагменты из найденных чанков и возвращает ответ со ссылками `[S1]`, `citations` и `is_reliable: false`.
- `openai_compat` — вызов любого OpenAI-совместимого API через `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL`.
- `local` — подключение к локальному Ollama (`RAG_LLM_LOCAL_PROVIDER=ollama`) или vLLM (`RAG_LLM_LOCAL_PROVIDER=vllm`) без обязательной загрузки весов при старте сервиса.

## Эндпоинты

- `GET /health` — состояние сервиса, активный `llm_backend`, количество документов, чанков и проиндексированных инцидентов.
- `POST /api/v1/rag/query` (и алиас `POST /query`) — `{query, top_k?}` → `answer`, `sources`, `citations` (с `incident_id` для событий смены), `claims`, `refused`, `is_reliable`, `faithfulness_score`.
- `POST /api/v1/rag/summarize-multi` — `{document_ids}` → сводка по нескольким документам/инцидентам.
- `POST /api/v1/rag/generate-report` — `{document_ids, instructions}` → отчёт в Markdown.
- `POST /api/v1/rag/sync-incidents` — ручная синхронизация SQLite-таблицы `incidents`.
- `POST /ingest`, `POST /ingest/text` — индексация локальных документов и текста.

## Локальный запуск (Windows)

```powershell
$env:LLM_BACKEND="mock"
C:\C1\GaugeVS\.venv\Scripts\python.exe -m uvicorn api:app --app-dir services/doc_rag --host 127.0.0.1 --port 8000
```

Зависимости перечислены в `requirements.txt` (`qdrant-client`, `rank-bm25`, `pydantic-settings` опциональны — при их отсутствии используются встроенные Pure-Python/NumPy реализации).
