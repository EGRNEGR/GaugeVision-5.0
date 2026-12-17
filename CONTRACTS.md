# Контракты GaugeVision 5.0 — v1

Публичный API принадлежит gateway. Адаптеры преобразуют внутренние модели сервисов в форматы v1. В JSON метки времени передаются в UTC по RFC 3339, неизвестные числовые значения — `null`. `camera_id` — общий ID источника видео, `instrument_id` — ID прибора. Одна камера может обслуживать несколько приборов.

## EventEnvelope

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "EventEnvelope",
  "type": "object",
  "additionalProperties": false,
  "required": ["event_id", "timestamp", "source", "camera_id", "event_type",
               "severity", "status", "confidence", "crop_path", "payload"],
  "properties": {
    "event_id": {"type": "string", "format": "uuid"},
    "timestamp": {"type": "string", "format": "date-time", "pattern": "Z$"},
    "source": {"enum": ["gauge_cv", "safety_cv"]},
    "camera_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]+$"},
    "event_type": {"type": "string"},
    "severity": {"enum": ["info", "warning", "critical"]},
    "status": {"enum": ["new", "ack", "resolved", "false_positive"]},
    "confidence": {"type": ["number", "null"], "minimum": 0, "maximum": 1},
    "crop_path": {"type": ["string", "null"], "minLength": 1},
    "payload": {"type": "object"}
  },
  "if": {"properties": {"source": {"const": "gauge_cv"}}},
  "then": {
    "properties": {
      "event_type": {"enum": ["GAUGE_THRESHOLD_BREACH", "GAUGE_STALE", "CAMERA_SHIFTED",
                             "REJECTED_RATE", "OCCLUDED"]}
    }
  },
  "else": {
    "properties": {
      "event_type": {"enum": ["NO_HELMET", "NO_VEST", "FALL_DETECTED", "ZONE_INTRUSION",
                             "DROWSINESS_ALERT", "FIRE_SMOKE", "LOW_LIGHT_DEGRADED"]}
    }
  }
}
```

Сервис создаёт UUID при регистрации события, публикует `status: new` и сохраняет ID при повторной доставке. Gateway дедуплицирует по `event_id` и ведёт статус инцидента. `timestamp` — время события, оно сохраняется при смене статуса. `confidence` — оценка детектора в диапазоне [0, 1] или `null`. `crop_path` — относительный путь в хранилище кадров без сегментов `.` и `..` или `null`. Клиенты получают кадр через API с проверкой доступа.

| Тип | Поля `payload` |
| --- | --- |
| `GAUGE_THRESHOLD_BREACH` | `instrument_id`, `value`, `unit`, `setpoint` (`LL\|L\|H\|HH`), `setpoint_value` |
| `GAUGE_STALE` | `instrument_id`, `last_valid_ts` (UTC или `null`) |
| `CAMERA_SHIFTED` | `reason` |
| `REJECTED_RATE` | `instrument_id`, `rejected_rate` (доля [0, 1]), `window_s` |
| `OCCLUDED` | `instrument_id`, `reason` |
| `NO_HELMET`, `NO_VEST`, `FALL_DETECTED`, `DROWSINESS_ALERT` | `track_id` (строка или `null`) |
| `ZONE_INTRUSION` | `zone_id`, `track_id` (строка или `null`) |
| `FIRE_SMOKE` | `class` (`fire\|smoke\|both`) |
| `LOW_LIGHT_DEGRADED` | `reason` |

Адаптер gauge_cv берёт показания из `gv.reading/1` (`Measurement`) и события из `EventLog`. Переход в зону уставки с уровнем `warning` или `alert` даёт `GAUGE_THRESHOLD_BREACH` с severity `warning` или `critical` соответственно. Подтверждённые `no_fresh_data` и `partial_occlusion` дают `GAUGE_STALE` и `OCCLUDED`. Порог доли брака и критерий сдвига камеры вычисляет gauge_cv. Маршруты 4.0 для сверки — `/api/instruments`, `/api/events`, `/api/events/{ev_id}/ack`, `/ws/dashboard`.

## MQTT

Тело — UTF-8 JSON. `{source}` и `{camera_id}` определяют адрес, и, если поля присутствуют в теле, их значения совпадают с темой. Все сообщения публикуются с `retain=false`. Производители пишут в собственные `events` и `telemetry`, gateway подписывается на них и публикует `commands`.

| Топик | QoS | Тело |
| --- | --- | --- |
| `gaugevision/v1/events/{source}/{camera_id}` | 1 | `EventEnvelope` со статусом `new` |
| `gaugevision/v1/telemetry/{source}/{camera_id}` | 0 | `timestamp`, `data`. В `data` для gauge_cv передаётся `gv.reading/1`, для safety_cv — `online` (bool), `fps` и `inference_ms` (числа или `null`) |
| `gaugevision/v1/commands/{source}/{camera_id}` | 1 | `command_id` (UUID), `timestamp`, `command`, `args` (объект) |

Сервис выполняет каждый `command_id` однократно. В v1 предусмотрены `restart_stream` для обоих CV-сервисов и `redetect_gauges` для gauge_cv, обе с `args: {}`. MQTT PUBACK подтверждает доставку сообщения брокеру.

```json
{"event_id":"72ad7f27-f3d4-4a15-baf5-7a1bfd733b6e","timestamp":"2026-12-17T08:15:02Z","source":"gauge_cv","camera_id":"cam-01","event_type":"GAUGE_THRESHOLD_BREACH","severity":"critical","status":"new","confidence":0.93,"crop_path":"crops/cam-01/72ad7f27.jpg","payload":{"instrument_id":"g-07","value":9.4,"unit":"МПа","setpoint":"HH","setpoint_value":9.0}}
```

```json
{"timestamp":"2026-12-17T08:15:02Z","data":{"schema":"gv.reading/1","instrument_id":"g-07","source_id":"cam-01","ts":"2026-12-17T08:15:02Z","value":9.4,"unit":"МПа","valid":true,"level":"alert","confidence":0.93,"quality":"ok"}}
```

```json
{"command_id":"b3ca10eb-57a7-4f03-8d0b-8cd8648578b4","timestamp":"2026-12-17T08:16:00Z","command":"redetect_gauges","args":{}}
```

Промышленный MQTT 4.0 использует `{GAUGEVISION_MQTT_TOPIC_PREFIX}/{channel}/{type}`. Топики v1 обслуживает адаптер.

## REST gateway

Маршруты в таблице имеют префикс `/api/v1`. Формат — JSON, кроме кадра инцидента. Ошибки возвращаются как `{"detail":"…"}` с кодом `401` для отсутствующей или просроченной сессии, `403` для недостаточных прав, `404` для неизвестного ресурса, `409` для запрещённого перехода состояния, `422` для невалидного запроса и `503` для недоступного сервиса.

| Метод и путь | Запрос / ответ | Минимальная роль |
| --- | --- | --- |
| `POST /auth/login` | `{username,password}` → `{username,role,expires_at}` и cookie `gv_session` | публичный |
| `POST /auth/logout`, `GET /auth/me` | Отозвать сессию и очистить cookie (`204)) / получить `{username,role,expires_at}` | operator |
| `GET /gauges`, `GET /gauges/{instrument_id}` | Список / прибор `{instrument_id,camera_id,name,gauge_type,unit,enabled,calibration,thresholds,reading}`. `reading` — `gv.reading/1` или `null` | operator |
| `GET /gauges/{instrument_id}/history` | `limit` (1–5000, по умолчанию 120) → массив записей `{timestamp,value,unit,level,calibration_rev}` | operator |
| `PATCH /gauges/{instrument_id}` | Частичное обновление `{name,enabled,calibration,thresholds}` → прибор. Поля шкалы и уставок из `CalibrationModel` и `ThresholdsModel` | supervisor |
| `GET /incidents`, `GET /incidents/{event_id}` | Массив `EventEnvelope` от новых к старым / один `EventEnvelope` | operator |
| `GET /incidents/{event_id}/crop` | Сохранённый кадр (`image/jpeg`) или `404` | operator |
| `PATCH /incidents/{event_id}/status` | `{status,reason?}` → обновлённый `EventEnvelope` | operator для `ack`, supervisor для `resolved` и `false_positive` |
| `GET /safety/cameras` | Массив `{camera_id,online,fps,inference_ms}` | operator |
| `GET /safety/events` | Как `GET /incidents`, с фиксированным `source=safety_cv` | operator |
| `POST /rag/query` | `{query,top_k?}` → `{answer,sources,claims,refused,is_reliable,faithfulness_score,refusal_reason}`. `top_k` от 1 до 100, по умолчанию 8 | operator |
| `POST /rag/summarize-multi` | `{document_ids}` → `{summary,sources,refused}`. `document_ids` — непустой массив ID индексированных документов | operator |
| `POST /rag/generate-report` | `{document_ids,instructions}` → `{report_markdown,sources,refused}` | supervisor |
| `GET /webrtc/streams` | Массив `{camera_id,online}` | operator |
| `POST /webrtc/{camera_id}/offer` | `{type:"offer",sdp}` → `{type:"answer",sdp}`. ICE-кандидаты передаются в SDP. Gateway связывает камеру с go2rtc | operator |

`GET /health` доступен без сессии, возвращает `{"status":"ok"}` при готовности gateway и `503` с `{"status":"unavailable"}` иначе. `GET /metrics` отдаёт метрики в текстовом формате Prometheus, минимальная роль — `admin`.

Фильтры списка инцидентов — `source`, `camera_id`, `event_type`, `severity`, `status` и `limit` (1–500, по умолчанию 100). Для `/safety/events` доступны те же фильтры, кроме `source`.

Переходы статуса — `new → ack`, `new|ack → resolved|false_positive`. Повтор текущего целевого статуса возвращает `200` без повторного изменения. Для `false_positive` обязательна непустая `reason`. Gateway сохраняет автора, время и причину действия. Возврат показания в норму учитывается в телеметрии, статус инцидента меняется через `PATCH`.

## WebSocket и RBAC

Оба канала — WSS с проверкой `gv_session` и `Origin`. При закрытии из-за отсутствующей или просроченной сессии после подключения используется код `4401`. Формат сообщения — `{"type":"…","data":…}`.

| Канал | Сообщения gateway | Минимальная роль |
| --- | --- | --- |
| `/ws/incidents` | `incident.created` и `incident.updated`, в `data` — `EventEnvelope`. Снимок списка загружается по REST при подключении и после обрыва | operator |
| `/ws/operator` | `telemetry`, в `data` поля `source`, `camera_id`, `timestamp`, `reading`. `reading` совпадает с полем `data` MQTT-телеметрии | operator |

Cookie сессии — `HttpOnly`, `Secure`, `SameSite=Strict`. Роли наследуются. `operator` смотрит телеметрию и инциденты, квитирует и запрашивает документы. `supervisor` также завершает и отклоняет инциденты, настраивает приборы и запрашивает отчёты. `admin` также управляет доступом и читает метрики. Роль 4.0 `engineer` на границе gateway соответствует `supervisor`.

## doc_rag и LLM

В FactRAG-NLI `POST /query` вызывает `RAGPipeline.query()` и возвращает `RAGResponse`. Публичный v1 использует проверенные `answer` и `claims`. Во всех ответах `sources` — массив цитат `{source_id,document_id,chunk_id,source,section_path,page_start,page_end,text}`. При штатном отказе модели возвращается `200` с `refused: true`. Для сводок базой служит `SummarizationPipeline.summarize(document_id)`. Сводка по набору документов и отчёт добавляются в 5.0.

| `RAG_LLM_BACKEND` | Конфигурация |
| --- | --- |
| `local` | `RAG_LLM_LOCAL_PROVIDER=ollama\|vllm`, `RAG_LLM_API_BASE` (локальный URL), `RAG_LLM_API_MODEL` |
| `openai_compat` | `RAG_LLM_API_BASE` (URL с `/v1`), `RAG_LLM_API_MODEL`, `RAG_LLM_API_KEY` при авторизации у провайдера |
| `mock` | Детерминированные ответы на тестовых данных, те же форматы ответов, `is_reliable: false` для `query`. Режим запускается без сети, GPU и файлов весов, включая `.gguf` |

Режим выбирается при старте по env. При неполной обязательной конфигурации запуск завершается ошибкой. HTTP-контракт совпадает во всех режимах.
