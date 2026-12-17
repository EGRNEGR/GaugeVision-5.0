# Ревью безопасности загрузки весов (IND-REQ-03, F-1…F-4)

Ветка `review/model-security` от `0f3ac06` (integration-v4 с перенесёнными CV-патчами). Область: `app/vision.py` (`_load_yolo` и проверки), `app/vision_engine/*` (реестр, оценщики Needle, детектор), `app/multigauge.py`, `models/registry.json`, `tests/test_yolo_weight_*.py`, `scripts/diagnose_env.py`.

## Проверенные пункты

| Пункт | Результат |
| --- | --- |
| SHA-256 YOLO | Чтение блоками 1 МиБ, хеш и копия в один проход; загрузчик получает именно проверенную копию; `hexdigest()` в нижнем регистре, закрепление нормализуется (`strip().lower()`, ровно 64 hex), сравнение `hmac.compare_digest`. OK |
| SHA-256 реестра (Needle) | До ревью: `read_bytes()` целиком, `!=`, проверялась только длина 64. Исправлено (F-2/F-3): ограниченное чтение, regex 64 hex, `compare_digest`, загрузка из тех же байт |
| Нет хеша | YOLO и Needle: отказ, откат на OpenCV (fail-closed). OK |
| Несовпадение | Отказ до вызова загрузчика. OK |
| Приоритет реестра над `GAUGEVISION_YOLO_SHA256` | Для штатного пути переменная игнорируется. OK |
| Пути | `..`, относительные: `resolve(strict=True)`, хеш по содержимому. Симлинк: разыменовывается, формат проверяется у цели (F-1). UNC: читается как файл, нужен закреплённый SHA. Остаётся только риск доступности: зависание сети под `_YOLO_LOCK`. NTFS ADS (`a.pt:s`, `a:s.pt`): отказ (F-1). Длинные имена: копия названа фиксированно `weights.pt`, ошибка открытия — отказ. Каталог вместо файла: отказ (`S_ISREG`) |
| TOCTOU | YOLO: копия в temp, OK. Needle (F-3): хеш и `torch.load` читали файл дважды. Исправлено |
| Архивы | Битый, усечённый, без `data.pkl`/`version`, два корня — отказ. Zip-бомба: объявленный распакованный объём больше предела — отказ (F-2). Вложенные архивы загрузчик не разбирает. Проверка читает только центральный каталог, без распаковки |
| Размер | Предела не было (F-2). Добавлен `MODEL_MAX_WEIGHTS_BYTES` (256 МиБ, `GAUGEVISION_MODEL_MAX_BYTES`) |
| Реестр отсутствует / испорчен | Нет файла → пустой реестр, YOLO без env-закрепления отключён. Битый JSON раньше давал частично заполненный реестр. Теперь манифест принимается атомарно: при битом JSON, повторе `model_id` или некорректной записи реестр пуст (F-4) |
| Точки десериализации в `app/` | `YOLO(` — только `vision._load_yolo`; `torch.load` — 2 места в `estimators.py`, оба с `weights_only=True`; `onnxruntime.InferenceSession` — 2 места (записей ONNX в реестре нет); `pickle`/`dill`/`joblib`/`marshal` — нет. `load_state_dict` в `main.py` — калибратор прогнозов (dict из БД), к весам не относится |
| Обходы | Multi-Gauge (`yolo_gauge_boxes`) и `vision_engine/detector.py` используют `vision._load_yolo`. Других загрузчиков в `app/` нет (AST-тесты). `cv_next_gen/*.py` и `training_package_3090` — офлайн-скрипты вне рантайма: `verify_and_resolve` и `YOLO(path)` с окном TOCTOU, обучение — без проверки |
| `ULTRALYTICS_SAFE_LOAD` | Приложение не включает (тест фиксирует) |

## Дефекты

| ID | Суть | Статус | Коммит |
| --- | --- | --- | --- |
| F-1 | Не `.pt` при совпавшем SHA проходил; ZIP-проверка только для `.pt`; ADS; формат в реестре не сверялся с расширением | Исправлено, expectedFailure снят | `b941e13` |
| F-2 | Нет предела размера: копирование огромного файла (диск), `read_bytes()` в реестре (память), zip-бомба | Исправлено, expectedFailure снят | `765857b` |
| F-3 | TOCTOU Needle: `verify_and_resolve` → путь → повторное чтение `torch.load` | Исправлено (`verify_and_read`, загрузка из `BytesIO`/bytes) | `2044b53` |
| F-4 | Манифест без подписи: запись в `models/` позволяет заменить файл и хеш | Смягчено: `BUILTIN_SHA256_PINS` (SHA трёх штатных моделей в коде; запись с другим хешем отключается), необязательный `GAUGEVISION_MODEL_REGISTRY_SHA256`, атомарный разбор. PKI нет | `d4586ce` |
| D-5 | `diagnose_env` сообщал «грузятся без проверки SHA-256» (устарело) | Исправлено | `1fdab46` |

Штатные SHA сверены с `registry.json`: YOLO `0bcc644b…ea9e68`, keypoint `1ab9e7e0…1192fe`, seg `ca570bd6…d605ba`. Все три модели загружаются: YOLO на CPU, Needle — `pytorch_cpu`.

## Остаточные риски

- SHA подтверждает только совпадение с эталоном, а не безопасность или происхождение весов. Для исторического YOLO нет подписанного исходного манифеста, а состав обучения неизвестен.
- Проверка ZIP-структуры не равна безопасной десериализации: Ultralytics грузит `.pt` через pickle. `ULTRALYTICS_SAFE_LOAD=1` по умолчанию не включён и зависит от версий пакетов.
- F-4 смягчён, но не закрыт: при праве записи в код приложения закрепление снимается. Нестандартные модели (новые `model_id`, ONNX) защищены только SHA манифеста или необязательным закреплением манифеста. Права на `models/` не проверяются: на Windows это ACL, их нужно задать при развёртывании.
- Обновление штатных весов теперь требует правки `BUILTIN_SHA256_PINS` или нового `model_id`.
- UNC/сетевой путь может надолго занять `_YOLO_LOCK` (доступность).
- Офлайн-скрипты `cv_next_gen/*` используют `verify_and_resolve` (окно TOCTOU), а `training_package_3090` загружает веса без проверки.
- Закрепление ONNX с внешними тензорами не реализовано: `InferenceSession(bytes)` внешние данные не подхватит, такая модель просто не загрузится.

## Тесты

- Целевые (venv architecture): `tests/test_yolo_weight_integrity.py`, `tests/test_yolo_weight_bypass.py` (13 → 28 тестов), реестр в `test_security_hardening_v31.py` и `test_ng_contracts.py` — 61 passed, 0 xfailed.
- `tests/test_cv_next_gen.py` (C:/C1/GaugeVS, реальные веса) — 8/8 OK; там же весовые тесты — 34 OK.
- Полный прогон без `test_cv_next_gen.py`: база `0f3ac06` (экспорт `git archive`, то же окружение) — 226 passed, 1 skipped, 2 xfailed. После правок — 243 passed, 1 skipped, 0 xfailed (+15 новых тестов, 2 бывших xfail проходят), регрессии нет. В задании для базы указано 234/1/2: расхождение объясняется окружением; в одном окружении сравнение 229 → 244 собранных тестов.

```powershell
$py = "C:/Hakatons/GaugeVision AI/Research/ng-v4/_venvs/architecture/Scripts/python.exe"
& $py -m pytest -q -o asyncio_mode=auto tests/test_yolo_weight_integrity.py tests/test_yolo_weight_bypass.py
& $py -m pytest -q -o asyncio_mode=auto --ignore=tests/test_cv_next_gen.py
C:/C1/GaugeVS/.venv/Scripts/python.exe -m unittest tests.test_cv_next_gen
```

## Перенос (cherry-pick по порядку)

`b941e13` (F-1) → `765857b` (F-2) → `2044b53` (F-3) → `d4586ce` (F-4) → `1fdab46` (diagnose_env, матрица) → коммит этого отчёта. F-2 зависит от F-1 (общий файл тестов), F-3 — от F-2 (`_read_verified`), F-4 — от F-3.
