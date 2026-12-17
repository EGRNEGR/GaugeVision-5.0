# doc_rag

Референс Контура 3 — локальный репозиторий `C:\Hakatons\FactRAG-NLI`.

- `api.py` (`uvicorn api:app`) — `GET /health`, `POST /ingest` по локальному пути, `POST /ingest/text` для текста и `POST /query` с полями `query`, `top_k`.
- `pipeline.py` — `RAGPipeline.query()` и модель `RAGResponse` с источниками, результатами проверки утверждений и признаком отказа.
- `app.py` — интерфейс Streamlit. `web_bridge.py` связывает его с поиском и `SummarizationPipeline.summarize(document_id)` из `summarization.py`.
- `settings.py` и `.env.example` — настройки текущих бэкендов `llama_cpp` и `vllm`.

Публичные маршруты, включая сводку по нескольким документам и генерацию отчёта, и переключение LLM для 5.0 описаны в [CONTRACTS.md](../../CONTRACTS.md).

