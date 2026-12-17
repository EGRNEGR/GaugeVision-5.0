# Руководство по пилотному развёртыванию и эксплуатации GaugeVision AI

**Редакция документа:** под пилотную сборку ветки `next-gen/pilot-ready-v4` (база `8c1b31b` + пилотный пакет исправлений и эксплуатационной документации).  
**Целевой пилотный диапазон (предварительный, для проверки на объекте):** **1–4 камеры, 4–8 приборов (в т. ч. Multi-Gauge), CPU, профиль CV `precision`** ([`deploy/profiles/pilot-precision.env`](../../deploy/profiles/pilot-precision.env)).

> **Важное ограничение назначения:** GaugeVision AI предназначен **исключительно для аналитического мониторинга и поддержки принятия решений**. Система **не является средством измерений утверждённого типа** (ФЗ-102 «Об обеспечении единства измерений») и **не является сертифицированной системой противоаварийной защиты (ПАЗ)**. Подключение выходов GaugeVision AI к контурам автоматических технологических защит, блокировок и управления оборудованием запрещено.

---

## 1. Установка и настройка (CPU-only, offline bundle / `clean-c2`, WinSW, ACL)

### 1.1. Офлайн-комплект и целевое окружение (`clean-c2`)
Рабочие зависимости зафиксированы в `requirements.lock` (61 пакет, проверено на Python 3.12.9 в изолированном окружении `clean-c2`: **`torch==2.15.0+cpu`**, **`torchvision==0.29.2`**, `opencv-python-headless==5.0.0.93`, `ultralytics==8.4.183`, `fastapi==0.163.2`, `aiosqlite==0.22.1`). Полная процедура сборки wheelhouse описана в [`docs/OFFLINE_DEPLOYMENT.md`](../OFFLINE_DEPLOYMENT.md).

1. На узле с доступом к PyPI (или внутреннему зеркалу) соберите wheelhouse и контрольные суммы `wheels/SHA256SUMS.txt`:
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts/prepare_offline_bundle.ps1 -PythonExe "C:\Program Files\Python312\python.exe"
   ```
2. Перенесите архив репозитория с каталогами `wheels\` и `models\` на целевой сервер (например, `D:\GaugeVision\app\`) и установите виртуальное окружение без выхода в сеть:
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts/install_offline.ps1 -BasePython "C:\Program Files\Python312\python.exe" -VenvDir ".venv"
   ```
   Ожидаемый итог проверки загрузки: `YOLO True CPU`. Если установка проводилась в `.venv_offline`, приведите имя каталога к `.venv` либо передавайте `-Python` в `deploy\windows\run_service.ps1`.
3. Сверьте SHA-256 файла `models\registry.json` и весов моделей:
   ```powershell
   (Get-FileHash -Algorithm SHA256 models\registry.json).Hash.ToLower()
   # Для комплекта поставки: f387f2c7208e044ae66ee6da7a2dcaa9c52f654f8cc34835091d2ab4087120ce
   ```

### 1.2. Настройка секретов и защита прав доступа Windows ACL на `models\`
Поскольку `ultralytics==8.4.183` по умолчанию загружает `.pt` при `ULTRALYTICS_SAFE_LOAD=False` (`pickle`-десериализация, риск `R-17` / `ENG-MOD-01`), **обязательно** совместить `GAUGEVISION_STRICT_MODEL_INTEGRITY=1` и фиксацию `GAUGEVISION_MODEL_REGISTRY_SHA256` с жёсткими правами Windows ACL:

1. Создайте внешний каталог секретов `D:\GaugeVision\secrets\` (вне репозитория!) и поместите туда файл `D:\GaugeVision\secrets\gaugevision.env` на базе шаблона `deploy\profiles\pilot-precision.env` с уникальными паролями, `GAUGEVISION_SECRET_KEY`, адресами узла, CIDR камер, SCADA, `GAUGEVISION_STRICT_MODEL_INTEGRITY=1` и `GAUGEVISION_MODEL_REGISTRY_SHA256`.
2. Выделите учётную запись службы `NT SERVICE\GaugeVisionAI` и ограничьте права (`models\` и `secrets\` — **только чтение** для службы; запись разрешена только в `data\` и `certs\`):
   ```powershell
   icacls D:\GaugeVision\app\models /inheritance:r /grant:r "Administrators:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "NT SERVICE\GaugeVisionAI:(OI)(CI)RX"
   icacls D:\GaugeVision\secrets /inheritance:r /grant:r "Administrators:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "NT SERVICE\GaugeVisionAI:(OI)(CI)R"
   icacls D:\GaugeVision\app\data /inheritance:r /grant:r "Administrators:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "NT SERVICE\GaugeVisionAI:(OI)(CI)M"
   icacls D:\GaugeVision\app\certs /inheritance:r /grant:r "Administrators:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "NT SERVICE\GaugeVisionAI:(OI)(CI)M"
   ```

### 1.3. Установка и настройка службы WinSW
Конфигурация обёртки службы находится в `deploy\windows\gaugevision-service.xml` и `deploy\windows\run_service.ps1`:
1. Поместите подписанный/проверенный по SHA-256 бинарный файл WinSW как `deploy\windows\gaugevision-service.exe`.
2. В `deploy\windows\gaugevision-service.xml` проверьте путь `-SecretsFile "D:\GaugeVision\secrets\gaugevision.env"`. При необходимости передайте `-Profile industrial` (так как `run_service.ps1` валидирует значения `demo|edge|industrial`, а все параметры из `pilot-precision.env` загружаются из `-SecretsFile` и перекрывают `industrial.env`).
3. Установите службу и привяжите виртуальную учётную запись (от Администратора):
   ```powershell
   .\deploy\windows\gaugevision-service.exe install
   sc.exe config GaugeVisionAI obj= "NT SERVICE\GaugeVisionAI"
   ```

---

## 2. Рекомендуемая конфигурация для 1–4 камер и 4–8 приборов

Для пилотного контура используется профиль [`deploy/profiles/pilot-precision.env`](../../deploy/profiles/pilot-precision.env):

- **Объём контура:** **1–4 камеры**, суммарно **4–8 приборов** (отдельные приборы или щиты Multi-Gauge).
- **Устройство и профиль CV:** `GAUGEVISION_DEVICE=cpu`, `GAUGEVISION_VISION_PROFILE=precision` (ансамбль `NeedleKeypointNet` + `NeedleSegUNet` + `OpenCVNeedleV2`).
- **Потоки CV:** `VISION_EXECUTOR_WORKERS=2`, `VISION_TORCH_INTRA_THREADS=0`, `VISION_TORCH_INTER_THREADS=0`, `VISION_OPENCV_THREADS=0`.
  - На 1–4 камерах 16-ядерного стенда `workers=2` укладывается в порог свежести `P95 ≤ 6 с` (`capture_age_s.p95 = 0,6–2,5 с` в `clean-c2`, `0,7–4,0 с` в `perf-final`), не создаёт конкуренции на 4–8 ядрах (`H-02`) и в `next-gen/pilot-ready-v4` дополнено ограниченным завершением потоков и пулов (`CVP-04 / ENG-H03` закрыт).
- **Запрет экспериментальных опций в пилоте:** `GAUGEVISION_PI_CALIBRATION=0` (`I-01/I-02`), `GAUGEVISION_AUTOCAL=0`, `GAUGEVISION_ALLOW_FAULT_INJECTION=0`.

> **Явный статус конфигураций `> 4` камер (см. [`docs/CV_THREAD_PROFILES.md`](../CV_THREAD_PROFILES.md)):**
> - **8+ камер по умолчанию (`workers=2`):** не поддерживается (`IND-PERF-003 = FAILED`, `CVP-01`, `capture_age_s.p95 = 7,2–38,8 с`).
> - **16 камер (`VISION_EXECUTOR_WORKERS=12..16`, `VISION_TORCH_INTRA_THREADS=1`):** **Experimental (в пилоте не поддерживается)** — проверялась только на одном 16-ядерном хосте без эталона `--truth`, без теста 4–8 ядер (`H-02`) и без теста `_YOLO_INFER_LOCK` (`H-01`).
> - **32 камеры (любой профиль):** **Experimental / не поддерживается (`CVP-02`)** — истинный возраст отсчёта `capture_age_s.p95 = 6,72–7,29 с` нарушает порог свежести `6,0 с`.
> - При любом экспериментальном запуске с `VISION_EXECUTOR_WORKERS > 2` рекомендуется явно задавать `VISION_TORCH_INTRA_THREADS=1` (в `next-gen/pilot-ready-v4` дополнительно действуют предупреждение о переподписке и защитное ограничение ленивого старта PyTorch `CVP-03`).

---

## 3. Предварительные требования к оборудованию, камерам и освещению

| Категория | Требование на объекте пилота | Зачем и как проверить |
|---|---|---|
| **Сервер / Edge IPC** | Windows 10/11 / Server x64, рекомендуется не менее 8–16 логических ядер CPU (для 1–4 камер проверено на 16 ядрах, 4–8 ядер проверять по факту на объекте), ОЗУ ≥ 8–16 ГБ (под сервис ~0,6–1,2 ГБ + ОС), локальный SSD/NVMe (НЕ сетевая шара — SQLite WAL не работает по SMB) | Проверить `diagnose_env.py` поддержку WAL и свободное место ≥ 10 ГБ |
| **Камеры и оптика** | Фиксированный фокус и ручная экспозиция (отключённый автофокус «дыхания»); разрешение `1280×720` (достаточно: кадры шире `1280 px` масштабируются по `MAX_PROCESS_WIDTH=1280`); стабильный RTSP-поток H.264/MJPEG (`≥ 3–10 к/с`), постоянный битрейт без резкого падения качества | Угол наклона к плоскости шкалы — по возможности прямой (на синтетическом стенде проверено до `≈41°`, на реальных приборах избегать сильного перспективного искажения) |
| **Освещение, блики и тени** | Равномерное рассеянное освещение без прямых точечных бликов на защитном стекле прибора и без резких движущихся теней от труб/персонала; достаточный контраст стрелки и шкалы (если дуга шкалы не видна, срабатывает отказ `scale_not_visible` или `partial_occlusion`) | Проверить кадр в разное время суток / смены освещения цеха; при бликах — изменить угол камеры или установить козырёк/рассеиватель |
| **Вибрация** | Жёсткое крепление кронштейна камеры к неподвижной конструкции (не к вибрирующему трубопроводу), чтобы исключить смещение ROI и ложные `partial_occlusion` | При вибрации самого прибора — проверить стабильность удержания `EMA (α = 0,25)` и отсутствие сбросов локализации |
| **Сеть** | Выделенный VLAN/подсеть камер, известные статические IP камер; разрешённый порт RTSP (по умолчанию `554`, НЕ попадает в `_DEFAULT_DENIED_STREAM_PORTS`) и открытый порт `8443` (HTTPS) / `15020` (Modbus) / `1883` или `8883` (MQTT) согласно матрице доступа | Настроить `GAUGEVISION_ALLOWED_STREAM_CIDRS` точными подсетями (в `next-gen/pilot-ready-v4` при `EXCLUSIVE=1` пустой/ошибочный список переходит в fail-closed и отклоняется `diagnose_env.py`, см. `ENG-NEW-01`) |
| **Питание, ИБП и ОС** | **Обязателен ИБП (UPS)** с автозавершением Windows; план питания **Высокая производительность**; отключены сон, гибернация, отключение дисков и Modern Standby (`standby-timeout-ac 0`, `hibernate-timeout-ac 0`, проверка `powercfg /a`) | Исключает аварию `Kernel-Power 506/507` / `Kernel-Power 41` (зафиксирована в первом soak) и потерю последних транзакций WAL при обесточивании (`R-SAF-01`) |

---

## 4. Калибровка и проверка точности каждого прибора

В пилотном режиме (`GAUGEVISION_DEMO=0`) приборы **не имеют** заранее известного эталона — калибровка и уставки задаются индивидуально для каждого физического прибора на объекте (нельзя оставлять `DEFAULT_CALIBRATION` `0..10 МПа`, `135°..45°`).

1. **Добавьте источник видео** на вкладке «Камеры» (RTSP URL с учётными данными шифруется в БД через `GAUGEVISION_SECRET_KEY`; убедитесь, что IP камеры входит в `GAUGEVISION_ALLOWED_STREAM_CIDRS`).
2. **Для многоприборного щита (4–8 приборов в одном кадре):** откройте вкладку «Щит», выберите камеру и нажмите «Найти приборы на кадре» (`POST /api/sources/{source_id}/instruments/detect`). Зарегистрируйте только целевые приборы, присвойте каждому уникальный код позиции и проверьте закреплённый `modbus_slot`.
3. **Настройка области циферблата (ROI)** на вкладке «Настройка прибора» (`view-calibration`):
   - Режим «Автоматически (YOLO / эллипс)» подходит при чётком круглом корпусе и отсутствии мешающих объектов в кадре.
   - Если локализация прыгает из-за бликов, обвязки или соседних приборов (риск смены `roi_source` и `partial_occlusion`, см. `CVP-05`), переключите ROI в режим **«Ручная окружность»**, задайте **Центр X** (`0,05…0,95`), **Центр Y** (`0,05…0,95`) и **Радиус R** (`0,05…1,00`) или подведите рамку кнопкой «Двигать ROI» строго по ободку циферблата.
4. **Калибровка шкалы (две опорные точки и направление):**
   - Выберите тип прибора КИПиА и единицу измерения шкалы.
   - Помните систему координат кадра: **`0°` — «3 часа», `90°` — «6 часов», `180°` — «9 часов», `270°` — «12 часов»**.
   - Задайте `Vmin` и угол `θmin` (начальная отметка шкалы, можно указать кликом на изображении или кнопкой взятия текущего угла стрелки), затем `Vmax` и угол `θmax` (конечная отметка).
   - Выберите направление возрастания шкалы: **По часовой стрелке (`CW`)** или **Против часовой (`CCW`)**; проверьте расчётный угол дуги (`Дуга …°`).
5. **Уставки сигнализации (`LL ≤ L ≤ H ≤ HH`):** задайте границы `H` и `HH` (и при необходимости двусторонних зон — `LL` и `L`) строго по технологическому регламенту цеха, помня, что сигнализация в GaugeVision AI носит исключительно информационный характер.
6. **Сохранение и ревизия (`calibration_rev`):** нажмите **«Сохранить конфигурацию прибора»** — сервер автоматически увеличит `calibration_rev`, сбросит старое окно сглаживания EMA/прогноза (`P-02`) и начнёт накопление отсчётов новой ревизии.
7. **Сверка точности по месту (обязательно!):**
   - Визуально сравните показание на физическом приборе КИПиА и значение на плитке GaugeVision AI (поле «Сырое знач.» и сглаженное значение после стабилизации EMA `3–5 с`) минимум в трёх точках режима или при изменении нагрузки.
   - Проверьте, что при смене `calibration_rev` в архиве и на экране отображается актуальная величина, а отклонение от визуального отсчёта по месту укладывается в критерий приёмки пилота (раздел 3 [`FIELD_ACCEPTANCE_PROTOCOL.md`](FIELD_ACCEPTANCE_PROTOCOL.md)).

---

## 5. Диагностика окружения (`diagnose_env.py --strict`)

Перед каждым запуском и после любого изменения переменных окружения, моделей или сетей камер выполните предполётную диагностику:

```powershell
# Загрузите переменные из pilot-precision.env и секретов объекта в текущий процесс, затем:
.\.venv\Scripts\python.exe -B scripts\diagnose_env.py --profile industrial --strict --json data\diagnose_last.json
```

Коды возврата: `0` — всё `OK`, `1` — критические `ERROR` (запуск службы блокируется), `2` — есть предупреждения `WARN` при `--strict`.

**Дополнительные контрольные проверки конфигурации (в `next-gen/pilot-ready-v4` дефекты `ENG-NEW-01`, `ENG-MOD-01` и `ER-05` закрыты в коде и диагностике):**
1. **Проверка синтаксиса CIDR (`ENG-NEW-01` закрыт):** `app/security.py` и `diagnose_env.py` переводят пустой/неверный `GAUGEVISION_ALLOWED_STREAM_CIDRS` при `EXCLUSIVE=1` в fail-closed (`ERROR`), однако обязательно убедитесь, что заглушка `192.0.2.0/24` заменена на реальные подсети камер объекта:
   ```powershell
   .\.venv\Scripts\python.exe -B -c "import ipaddress, os; nets = [ipaddress.ip_network(x.strip(), strict=False) for x in os.environ['GAUGEVISION_ALLOWED_STREAM_CIDRS'].split(',') if x.strip()]; assert nets; print('CIDRs OK:', nets)"
   ```
2. **Проверка реестра моделей (`ENG-MOD-01`):** проверьте, что `GAUGEVISION_STRICT_MODEL_INTEGRITY=1`, `GAUGEVISION_MODEL_REGISTRY_SHA256` совпадает с фактическим SHA-256 `models\registry.json`, и тест `ModelRegistry` не возвращает пустой список моделей:
   ```powershell
   .\.venv\Scripts\python.exe -B -c "from app.vision_engine.registry import ModelRegistry; r = ModelRegistry(); ms = r.list_models(); assert len(ms) == 3, ms; print('Models OK:', [m['model_id'] for m in ms])"
   ```
3. **Проверка переменных `VISION_*` (`ER-05` закрыт):** `scripts/diagnose_env.py` в `next-gen/pilot-ready-v4` уже проверяет типы, диапазоны и опечатки `VISION_*`; для прямой сверки загруженных в сервис значений можно выполнить:
   ```powershell
   .\.venv\Scripts\python.exe -B -c "from app import config; print('VISION cfg:', config.VISION_EXECUTOR_WORKERS, config.VISION_OPENCV_THREADS, config.VISION_TORCH_INTRA_THREADS, config.VISION_TORCH_INTER_THREADS, 'problems:', config._env_problems)"
   ```

---

## 6. Резервное копирование и восстановление (`gaugevision.db` и `store_forward.db`)

В контуре функционируют две БД SQLite в режиме WAL: основная `data\gaugevision.db` и очередь доставки `data\store_forward.db`. Обе базы должны резервироваться и восстанавливаться **совместно**.

- **Регулярное онлайн-резервирование (без остановки службы):**
  Используйте штатную утилиту `scripts/backup_db.py` (выполняет копирование через SQLite Online Backup API с обязательной проверкой `PRAGMA integrity_check` и `PRAGMA foreign_key_check` для обеих БД; точный синтаксис команд комплекта проверьте через `--help`):
  ```powershell
  .\.venv\Scripts\python.exe -B scripts\backup_db.py --help
  .\.venv\Scripts\python.exe -B scripts\backup_db.py backup --backup-root D:\GaugeVision\backups
  ```
  *Примечание:* подробная ручная fallback-процедура с прямым вызовом `sqlite3.Connection.backup()` и `app.db_migrations.verify_database_file()` приведена в [`docs/OFFLINE_DEPLOYMENT.md`](../OFFLINE_DEPLOYMENT.md#7-резервное-копирование-и-восстановление-обеих-бд-eng-er-04).
- **Восстановление:** выполняется **исключительно после полной остановки службы** (с контролем завершения процесса `python.exe`), предварительной проверкой `integrity_check == "ok"` и `foreign_key_violations == 0` у копии, сохранением текущих `.db`, `-wal`, `-shm` с единой меткой `.before-restore-<UTC>` и последующей проверкой обеих восстановленных БД перед запуском службы.

---

## 7. Настройка интеграций: MQTT, Modbus TCP и Ignition SCADA

### 7.1. MQTT 3.1.1 (QoS 1, Store-and-Forward, persistence брокера и `clean session=0`)
- **На стороне GaugeVision (издатель):** задайте `GAUGEVISION_MQTT_ENABLED=1`, `GAUGEVISION_MQTT_QOS=1`, `GAUGEVISION_MQTT_HOST`, `GAUGEVISION_MQTT_PORT`, при выходе за `127.0.0.1` — обязательно `GAUGEVISION_MQTT_TLS=1` и `GAUGEVISION_MQTT_CA_FILE`, а также `GAUGEVISION_MQTT_USERNAME`/`_PASSWORD`. Адаптер `MqttAsyncAdapter` (`app/scada_gateway.py`) ожидает `PUBACK` по `QoS 1`, повторяет доставку с флагом `DUP=1`, а при обрыве связи буферизует пачки в `data/store_forward.db` с монотонным `seq_id` и уникальным `event_uuid`.
- **На стороне брокера и SCADA-подписчика (критично!):**
  - В брокере MQTT (например, Mosquitto / EMQX) **обязательно включите дисковую персистентность** (`persistence true` в конфигурации брокера), чтобы подтверждённые (`PUBACK`), но ещё не вычитанные подписчиком сообщения QoS 1 не терялись при перезапуске брокера.
  - Потребитель SCADA обязан подключаться с **постоянным `client_id`**, подпиской **`QoS 1`** и флагом **`clean session = 0`** (`CleanSession = False`), иначе брокер удалит подписку при отключении SCADA и потеряет сообщения, отправленные во время разрыва.
  - На принимающей стороне рекомендуется учитывать `event_uuid` для дедупликации при повторной доставке (`at-least-once`).
  - Помните: проверка реального объектового брокера с `clean session=0` в лабораторной приёмке имела статус `BLOCKED` (`IND-MQTT-01`) и должна быть выполнена по протоколу объектовых испытаний.

### 7.2. Modbus TCP (только чтение)
- Полная регистровая карта описана в [`docs/MODBUS_REGISTER_MAP.md`](../MODBUS_REGISTER_MAP.md).
- Включите `GAUGEVISION_MODBUS_ENABLED=1`, `GAUGEVISION_MODBUS_HOST=<IP узла>`, `GAUGEVISION_MODBUS_PORT=15020`, `GAUGEVISION_MODBUS_UNIT_ID=1` и **обязательно** задайте `GAUGEVISION_MODBUS_ALLOWED_CLIENTS=<IP_SCADA_сервера>` (без белого списка запуск вне `127.0.0.1` блокируется политикой `net_policy.modbus_bind_error()`).
- **Контроль свежести в Modbus:** шлюз перед публикацией вызывает `reading_is_live(inst)` (`app/demo.py:588`). При устаревших или недостоверных данных в базовый блок (`idx*4`) пишется IEEE-754 quiet `NaN` (`0x7FC00000`, никогда не `0.0`), статус `3` (`STALE`), а в расширенный блок (`2000 + idx*8`) — возраст `reading_age_s` (`ext+0`) и флаг `FLAG_READING_STALE` (`0x0040` в `ext+2`).
- **Контроль зависания обработчика:** SCADA обязана контролировать системный регистр `HR 906` (`40907`, `heartbeat`, инкремент каждые 2 с). Отсутствие инкремента дольше 8–10 с при живом TCP означает зависание цикла — все теги должны переводиться в недостоверный статус.

### 7.3. Ignition 8.3 SCADA
- Переносимый шаблон устройства (`device_config_template.json`), дерево read-only тегов (`tags/gaugevision_tags.json`) и мнемосхема Perspective (`projects/GaugeVisionLab.zip`) размещены в [`integrations/ignition/`](../../integrations/ignition/README.md).
- Ключевые параметры драйвера Ignition Modbus v2: `Zero-Based Addressing = true`, `Reverse Word Order = false`, запись запрещена (`writeMultipleRegistersRequestAllowed = false`).
- В промышленном пилоте обновите `Hostname` устройства `GaugeVisionModbus` с `127.0.0.1` на IP узла GaugeVision, привяжите только реальные `modbus_slot` пилотных приборов (при отключённом деморежиме неиспользуемые слоты содержат `NaN`/`STALE`) и убедитесь в срабатывании выражения `System/DataStale` при заморозке `Heartbeat`.

---

## 8. Правила обработки устаревших и недостоверных измерений

Каждому живому прибору в `/api/instruments` и на пульте раздельно вычисляются статус связи `conn_state` и статус измерения `meas_state` (`app/demo.py:compute_live_states`, порог свежести `GAUGEVISION_STALE_SECONDS = 6.0` с):

| Состояние / код | Условие возникновения | Поведение UI, API, Modbus и MQTT |
|---|---|---|
| `valid` (`ok`) | Свежий кадр (`frame_age <= 6 с`), стрелка распознана с `confidence >= 0,25` (`MIN_NEEDLE_CONFIDENCE`), `value` в шкале | Значение обновляется с EMA (`α = 0,25`), `reading_is_live() = True`, запись в `readings` и MQTT |
| `hold` | Свежий кадр поступает, но в текущем кадре распознавание не удалось (`valid = False`), при этом последний достоверный отсчёт не старше `6,0 с` (`valid_age <= 6,0 с`) | Кратковременное удержание последнего достоверного значения в окне ≤ 6 с (`reading_is_live()` зависит от `rd.get("valid")`: в Modbus при `valid=False` уже выставляется `NaN`/`STALE`) |
| `no_fresh_data` / `stale` | Кадров от камеры нет дольше `PHONE_TIMEOUT = 6,0 с` или возраст последнего достоверного отсчёта превысил `GAUGEVISION_STALE_SECONDS = 6,0 с` | **`reading_is_live() = False`**: в `/api/instruments` выдаётся `meas_state="no_fresh_data"`, в Modbus — **quiet `NaN` (`0x7FC00000`)** и статус `3` (`STALE`), старое значение **не выдаётся как текущее** |
| `no_data` / `disconnected` | Камера не выходила на связь или после запуска не получено ни одного достоверного отсчёта | `value = None` / `NaN`, статус `STALE` |
| `partial_occlusion` | Признак частичного перекрытия циферблата / блика / дефекта локализации в `assess_dial_suitability()` (`app/vision.py:684–700`) | Отсчёт бракуется (`valid = False`), не попадает в тренд достоверных значений; при 3 подряд промахах (`_miss_streak >= 3`) перезапускается поиск ROI |
| `scale_not_visible` / `out_of_scale` / `awaiting_post_cal` | Шкала не читается на рабочей дуге, угол вне рабочей дуги шкалы (`needs_calibration`), либо только что обновлена калибровка | До первого нового достоверного кадра после смены шкалы держится `awaiting_post_cal` (`shown_val = None`) |

> **Контракт свежести `/api/architecture/streams` (`ER-02` закрыт):** в `next-gen/pilot-ready-v4` диагностический маршрут `/api/architecture/streams` (используется на вкладке «Видеоаналитика») пересчитывает свежесть через `demo.compute_live_states()` и при `meas_state`, отличном от `valid` и `hold`, отдаёт **`value = None`**, `confidence = None`, `valid = False` и **`level = "stale"`**, а также передаёт `reading_age_s`, `frame_age_s` и `last_valid_ts`. В качестве первичных оперативных индикаторов объекта используйте `/api/instruments`, Modbus (`reading_is_live` / `NaN` / `STALE`) и Ignition.

---

## 9. Процедура запуска, остановки и восстановления приложения

### 9.1. Штатный запуск
1. Убедитесь, что ИБП работает и план питания Windows настроен (раздел 5).
2. Выполните предполётную проверку `diagnose_env.py --profile industrial --strict` и ручные проверки CIDR / `models/registry.json` / `VISION_*` (раздел 5).
3. Запустите службу:
   ```powershell
   .\deploy\windows\gaugevision-service.exe start
   # или: Start-Service GaugeVisionAI
   ```
4. Проверьте готовность:
   - `GET https://<LAN_IP>:8443/api/health` → `{"ok": true, ...}`;
   - в журнале службы есть строка `Потоки после прогрева: ...` и нет сообщений `ERROR`;
   - на пульте и в Ignition приборы перешли в `online` / `valid`, `Modbus Heartbeat (HR 906)` инкрементируется.

### 9.2. Корректная остановка
1. Выполните штатную остановку службы:
   ```powershell
   .\deploy\windows\gaugevision-service.exe stop
   # или: Stop-Service GaugeVisionAI
   ```
2. **Контроль завершения процесса (`CVP-04 / ENG-H03` закрыт):** в `next-gen/pilot-ready-v4` при остановке `GaugeService.stop()` явно завершает пулы `executor`, `analytics_executor` и `multigauge`, а `StreamManager.stop_all()` параллельно ждёт потоки захвата с ограниченным бюджетом (`≤ 3,0 с`), чтобы уложиться в `<stoptimeout>20 sec</stoptimeout>` WinSW. Тем не менее перед любыми операциями с БД или обновлением обязательно проверьте, что процесс `python.exe` службы полностью завершился и не удерживает файлы `data\*.db*`:
   ```powershell
   Get-Process python -ErrorAction SilentlyContinue
   ```
   При сохранении в очереди `store_forward.db` неотправленных записей они останутся на диске и будут досланы после следующего старта службы.

### 9.3. Восстановление после сбоя или неудачного изменения
1. Остановите службу и убедитесь, что `python.exe` завершён.
2. Если сбой возник после изменения `.env` / секретов или `VISION_*`: откатите файл конфигурации, выполните `diagnose_env.py --strict` и запустите службу заново.
3. Если сбой затронул данные (ошибочная калибровка, порча БД при потере питания без ИБП): выполните восстановление **обеих** БД (`gaugevision.db` и `store_forward.db`) из последней проверенной резервной копии по разделу 6 и `docs/OFFLINE_DEPLOYMENT.md` § 7.2, проверьте `integrity_check == "ok"`, затем запустите службу.

---

## 10. Разграничение ответственности и отказ от функций ПАЗ

1. GaugeVision AI является **вспомогательным инструментом аналитического мониторинга, визуализации и поддержки принятия инженерных решений** (уровень L2 / информационный контур).
2. Система **не является сертифицированным средством измерений** по ФЗ-102 и **не является сертифицированной системой ПАЗ / противоаварийной автоматики** (ГОСТ Р МЭК 61508 / 61511).
3. Все шлюзы в АСУ ТП (Modbus TCP, проекты Ignition) работают **строго в режиме чтения (`readOnly`)**; любые оперативные переключения, регулирование и действия при авариях выполняются дежурным оперативным персоналом исключительно по показаниям штатных поверенных приборов КИПиА и штатной АСУ ТП/ПАЗ.
4. Запрещается использовать модули прогноза (`predictive_analytics`) и оптимизатора (`optimizer`) для автоматических решений без проверки инженером (в `next-gen/pilot-ready-v4` устранены математические дефекты планировщика и сохранения/ТЗ `M-09`, `M-01-SP`, однако полнота прогноза на ретроспективе ограничена — `H30 Recall = 7,98 %`).
