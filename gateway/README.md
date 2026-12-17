# Gateway GaugeVision 5.0

Точка входа — `gateway.main:app`. Зависимости перечислены в `gateway/requirements.txt`. Запуск из корня репозитория за HTTPS-прокси — `python -m uvicorn gateway.main:app --port 8000`. Для сессий и рассылки используется один процесс. Клиент отправляет cookie `gv_session` с HTTPS-запросами и WSS-подключениями.

| Переменные | Назначение |
| --- | --- |
| `JWT_SECRET`, `JWT_TTL_SECONDS` | Ключ от 32 байт и срок сессии в секундах. При пустом ключе генерируется ключ на время работы процесса |
| `GATEWAY_OPERATOR_USERNAME/PASSWORD`, `GATEWAY_SUPERVISOR_USERNAME/PASSWORD`, `GATEWAY_ADMIN_USERNAME/PASSWORD` | Учётки стенда. По умолчанию имя и пароль совпадают с названием роли |
| `SQLITE_DB_PATH`, `CROP_ROOT` | Путь к БД и каталог кадров. По умолчанию БД — `gateway/data/incidents.db`, кадры читаются из каталога рядом с БД |
| `CORS_ORIGINS` | Разрешённые origin через запятую. По умолчанию localhost и 127.0.0.1 на порту 5173 |
| `GAUGE_CV_URL`, `GAUGE_CV_TOKEN`, `GAUGE_CV_CA_FILE` | Адрес Gauge CV 4.0, токен отдельной сессии Gauge CV и CA-сертификат для проверки HTTPS. Для обновления прибора сессии Gauge CV нужна роль `engineer` или `admin` |
| `SAFETY_CV_URL`, `DOC_RAG_URL`, `DOC_RAG_TIMEOUT_SECONDS`, `GO2RTC_URL` | Адреса сервисов и таймаут запросов к RAG |
| `MQTT_HOST`, `MQTT_PORT`, `MQTT_TOPIC_PREFIX` | При заданном хосте шлюз подписывается на события и телеметрию v1. Для MQTT в Windows требуется selector event loop |

`POST /api/v1/incidents` принимает новый `EventEnvelope` и возвращает текущий инцидент при повторной доставке. Приём через HTTP и смена статуса доступны ролям `supervisor` и `admin`.

`POST /api/v1/incidents/{event_id}/comments` принимает `{"body":"Проверьте камеру","kind":"task","operator":"operator"}`. Поле `kind` по умолчанию равно `comment`. Без поля `operator` сообщение получает каждый подключённый оператор. Gateway сохраняет запись и публикует `operator.comment` или `operator.task` в `/ws/operator`. Для событий безопасности `GET /api/v1/safety/events` читает ту же БД с фиксированным источником `safety_cv`.
