# GaugeVision 5.0

Промышленная платформа видеоаналитики КИПиА, охраны труда и промышленной безопасности (ОТ и ТБ) с локальным RAG-ассистентом и генерацией отчётных документов `.docx`.

Контракты взаимодействия описаны в [CONTRACTS.md](CONTRACTS.md). Сценарий 3-минутной демонстрации — в [DEMO_SCRIPT.md](DEMO_SCRIPT.md), атрибуция заимствованных решений и лицензий — в [NOTICE](NOTICE), памятка для разработчика контура ТБ — в [services/safety_cv/HANDOFF_FOR_FRIEND.md](services/safety_cv/HANDOFF_FOR_FRIEND.md).

## Архитектура

Платформа объединяет три прикладных контура, единый шлюз, медиа-ретранслятор WebRTC и модульный фронтенд:

```text
+-----------------------+      +-----------------------+      +-----------------------+
|   services/gauge_cv   |      |   services/safety_cv  |      |   services/doc_rag    |
|  КИПиА, 2 репера, CV  |      |   СИЗ, зоны, ЧС, ТБ   |      |  FactRAG-NLI + .docx  |
|       порт 8443       |      |       порт 8002       |      |       порт 8003       |
+-----------+-----------+      +-----------+-----------+      +-----------+-----------+
            |                              |                              |
            +--------------+---------------+------------------------------+
                           |  MQTT (mosquitto:1883) / REST / SQLite
                           v
+---------------------------------------------------------------------------------+
|                             gateway (порт 8000)                                 |
|   REST /api/v1/*  |  WebSocket /ws/operator, /ws/incidents  |  RBAC + SQLite    |
+--------------------------+----------------------------------+-------------------+
                           |                                  |
                           v                                  v
            +-----------------------------+    +-----------------------------+
            |      infra/go2rtc           |    |         frontend            |
            |  WebRTC / Two-Way Audio /   |    |  SPA через шлюз (HTTPS)     |
            |  Browser Ingest (1984/8555) |    |  /operator  | /supervisor   |
            +-----------------------------+    +-----------------------------+
```

### Основные модули репозитория

| Каталог | Назначение |
| --- | --- |
| `gateway/` | Единая точка входа: аутентификация (`gv_session`), RBAC (`operator`, `supervisor`, `admin`), REST `/api/v1/*`, WebSocket `/ws/operator` и `/ws/incidents`, подписка на MQTT, хранение инцидентов в SQLite. |
| `services/gauge_cv/` | Контур КИПиА: считывание стрелочных приборов (OpenCV + нейросетевой детектор), 2-реперное выравнивание перспективы, пост-процессинг, кольцевой буфер трудных кропов (`hard_collector.py`), аварийный `/reduced` UI и `/metrics` (Prometheus). |
| `services/safety_cv/` | Контур ОТ и ТБ: фиксация `NO_HELMET`, `NO_VEST`, `FALL_DETECTED`, `ZONE_INTRUSION`, `DROWSINESS_ALERT`, `FIRE_SMOKE`, `LOW_LIGHT_DEGRADED` по схеме `EventEnvelope`. |
| `services/doc_rag/` | Контур документации: гибридный поиск (BM25 + векторный/TF-IDF fallback), автоиндексатор таблицы `incidents`, двухэтапный Map-Reduce по 3–10 отчётам (`/api/v1/rag/summarize-multi`) и генерация `.docx` с таблицами и вставкой кропа (`/api/v1/rag/generate-report`). |
| `shared/` | Общие Pydantic-схемы (`shared/schemas.py`), SQLite-слой (`shared/db.py`) и миграции (`shared/migrations/`). |
| `infra/` | Конфигурация `mosquitto` (`infra/mosquitto/`) и `go2rtc` (`infra/go2rtc/go2rtc.yaml`, `ptt_manager.py`). |
| `frontend/` | Лёгкий SPA на HTML5/CSS3/ES6 без `node_modules` с двумя режимами работы: `/operator` и `/supervisor`. |
| `scripts/` | Скрипты локального запуска (`run_local_dev.ps1`), офлайн-бенчмарки (`benchmark_5_0.py`) и уведомления. |

### Два режима пользовательского интерфейса

- **`/operator`** — пульт дежурного оператора КИПиА: живые показания приборов по `/ws/operator`, мастер калибровки по 2 реперам, диагностические статусы (`VALID`, `STALE`, `CAMERA_SHIFTED`, `REJECTED_RATE`, `OCCLUDED`), быстрый переход в аварийный `/reduced` UI и выгрузка ZIP с трудными кропами.
- **`/supervisor`** — рабочее место начальника смены с тремя вкладками:
  1. **Камеры ТБ** — WebRTC-потоки через `go2rtc`, Push-to-Talk (`PTTManager`, блокировка 30 с) и голосовые оповещения;
  2. **Внештатные ситуации** — единая лента инцидентов КИПиА и ТБ (`/ws/incidents`), просмотр обезличенных кропов, смена статусов `new -> ack -> resolved / false_positive` и тепловая карта «день недели × час» по текущей выборке.
  3. **Документы (FactRAG)** — вопросы по регламентам и инцидентам с проверяемыми цитатами `[S#]`, сводка смены и выгрузка готовых `.docx`-отчётов.

---

## Быстрый старт на Windows

### Вариант 1: локальный dev-стенд через `scripts/run_local_dev.ps1`

Подготовьте конфигурацию окружения (при первом запуске):

```powershell
Copy-Item .env.example .env
```

Запустите локальный стенд одной командой из корня репозитория:

```powershell
.\scripts\run_local_dev.ps1
```

Шлюз раздаёт интерфейс по HTTPS. Откройте [пульт оператора](https://127.0.0.1:8000/operator) или [рабочее место начальника смены](https://127.0.0.1:8000/supervisor). Скрипт запускает также `gauge_cv` на порту 8443, `safety_cv` на 8002 и `doc_rag` на 8003.

Для Browser Ingest опубликуйте веб-интерфейс go2rtc (порт 1984) через отдельный защищённый HTTPS-прокси с поддержкой WebSocket. На смартфоне откройте `https://<хост-go2rtc>/webrtc.html?dst=demo_phone&media=camera+microphone`, разрешите доступ к камере и микрофону. Это [страница публикации go2rtc](https://github.com/AlexxIT/go2rtc/blob/master/www/links.html), её обслуживает медиасервер. Проверьте доступность WebRTC-порта 8555 с телефона и выберите `demo_phone` на вкладке камер.

### Вариант 2: запуск через Docker Compose

Базовая инфраструктура (`mosquitto` на порту `1883` и `go2rtc` на портах `1984`, `8554`, `8555`):

```powershell
docker compose up -d
```

Полный стек прикладных сервисов (профиль `apps`):

```powershell
docker compose --profile apps up -d
```

### Режимы LLM для `services/doc_rag` (`LLM_BACKEND` / `RAG_LLM_BACKEND`)

| Значение | Назначение | Обязательные переменные |
| --- | --- | --- |
| `mock` | Дефолт для Windows, CI и офлайн-демо без GPU, сети и `.gguf`-файлов. Возвращает детерминированные ответы строго по найденным фрагментам с цитатами `[S#]` и `is_reliable: false`. | Не требуются |
| `openai_compat` | Подключение к любому OpenAI-совместимому API. | `OPENAI_BASE_URL` (или `RAG_LLM_API_BASE`), `OPENAI_API_KEY`, `RAG_LLM_API_MODEL` |
| `local` | Подключение к локальному серверу Ollama или vLLM без загрузки весов при старте сервиса. | `RAG_LLM_LOCAL_PROVIDER=ollama\|vllm`, `RAG_LLM_API_BASE`, `RAG_LLM_API_MODEL` |

---

## Реализованные возможности и офлайн-метрики

Приведены результаты локального офлайн-прогона `scripts/benchmark_5_0.py` и регрессии `gauge_cv`. Для КИПиА использовали синтетические кадры со сдвигом, для шлюза — TestClient и временную SQLite, для FactRAG — `LLM_BACKEND=mock`. Время ответа FactRAG относится к запросу, генерация DOCX в этот замер не входит.

Задержку WebRTC и воспроизведение звука проверяют с физической камерой или телефоном в целевой сети. Для оценки пропускной способности на нескольких камерах и скорости локальных нейросетей нужен отдельный прогон с реальными потоками, моделями и целевым GPU.

| Подсистема / функция | Измеренный показатель / статус |
| --- | --- |
| Пайплайн КИПиА (`gauge_cv`) | **16,81 FPS**, задержка **P95 71,28 мс** |
| Реперное выравнивание (2 репера) | Погрешность **≤ 0,25% шкалы** (в тесте 0,249%) |
| Шлюз `gateway` (запись инцидента в SQLite) | **22,41 мс** |
| `doc_rag` FactRAG (`LLM_BACKEND=mock`) | **5,09 мс** |
| Сборщик трудных кропов (`hard_collector.py`) | Кольцевой буфер с авторотацией и выгрузкой `GET /api/v1/hard-cases/export.zip` |
| Аварийный интерфейс и мониторинг | `GET /reduced` (без JS-фреймворков) и `GET /metrics` (Prometheus / OpenMetrics) |
| Сводка смен и генерация `.docx` | Map-Reduce по 3–10 отчётам (`/api/v1/rag/summarize-multi`) + 3 шаблона `.docx` со вставкой кропа (`/api/v1/rag/generate-report`) |
| Медиа и обратная связь | WebRTC, Browser Ingest (`demo_phone`), Two-Way Audio (`backchannel=1`) и Push-to-Talk (`PTTManager`) |
