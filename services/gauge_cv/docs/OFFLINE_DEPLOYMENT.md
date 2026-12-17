# Автономное развёртывание GaugeVision AI в закрытом промышленном контуре

Инструкция описывает установку, защиту, резервное копирование и запуск GaugeVision AI без доступа к интернету (air-gapped). Базовая офлайн-сборка для Windows x64 проверена 26.11.2026 на чистом окружении (`reports/remediation/OFFLINE_INSTALLATION_REPORT.md`), а целевые зависимости зафиксированы в `requirements.lock` (проверено в `clean-c2` на ветке `next-gen/pilot-ready-v4`, база `8c1b31b`, при `torch 2.15.0+cpu`).

> **Назначение и границы готовности:** GaugeVision AI предназначен **исключительно для аналитического мониторинга и поддержки принятия решений**. Система **не является средством измерений утверждённого типа** (ФЗ-102) и **не является сертифицированной системой противоаварийной защиты (ПАЗ)**. Для ограниченного пилота на CPU целевым является консервативный профиль **1–4 камеры, 4–8 приборов, профиль CV `precision`** (`deploy/profiles/pilot-precision.env`, см. [`docs/CV_THREAD_PROFILES.md`](CV_THREAD_PROFILES.md) и [`docs/pilot/PILOT_DEPLOYMENT_GUIDE.md`](pilot/PILOT_DEPLOYMENT_GUIDE.md)).

---

## 1. Состав комплекта

| Компонент | Где | Назначение |
|---|---|---|
| `requirements.lock` | корень репозитория | Закреплённый набор из 61 пакета: FastAPI, OpenCV (`5.0.0.93`), `aiosqlite`, `cryptography`, `ultralytics 8.4.183`, **`torch 2.15.0+cpu`**, **`torchvision 0.29.2`** и зависимости |
| `wheels/` | создаётся скриптом подготовки | Колёса всех пакетов комплекта (Windows x64, Python 3.12 — около 307 МБ) и `SHA256SUMS.txt` |
| `models/registry.json` и веса `models/*.pt` | в репозитории | Манифест моделей (`registry.json`, SHA-256 `f387f2c7208e044ae66ee6da7a2dcaa9c52f654f8cc34835091d2ab4087120ce`), детектор `gauge_yolov8.pt` (`0bcc644b…`), оценщики `needle_keypoint_v31.pt` (`1ab9e7e0…`) и `needle_seg_v31.pt` (`ca570bd6…`) |
| `static/` | в репозитории | Весь интерфейс пульта: шрифты, иконки, JS и CSS; внешних CDN нет |
| `scripts/prepare_offline_bundle.ps1`, `scripts/install_offline.ps1`, `scripts/diagnose_env.py`, `scripts/backup_db.py` | в репозитории (пилотный пакет) | Подготовка wheelhouse, офлайн-установка, предполётная диагностика и резервное копирование обеих БД |
| `deploy/profiles/pilot-precision.env`, `deploy/windows/*` | в репозитории | Консервативный пилотный профиль и обёртка службы WinSW |

Без `ultralytics` и `torch` конвейер не падает, а переходит на OpenCV-fallback, поэтому оба пакета входят в lock-файл обязательно.

**Примечание по `requirements.lock` (`ER-08`):** в lock-файле отсутствуют встроенные строки `--hash=sha256:...` и одновременно присутствуют `opencv-python==5.0.0.93` и `opencv-python-headless==5.0.0.93` (делят пространство имён `cv2`). Контроль целостности wheelhouse выполняется по `wheels/SHA256SUMS.txt`, а после установки обязательна проверка `pip check` и тестовой загрузки CV.

---

## 2. Подготовка комплекта на машине с доступом к PyPI

Требуется Python 3.12 (версии в `requirements.lock` проверены на Python 3.12.9).

```powershell
powershell -ExecutionPolicy Bypass -File scripts/prepare_offline_bundle.ps1 -PythonExe "C:\Program Files\Python312\python.exe"
```

Скрипт скачивает колёса по `requirements.lock` (PyTorch — из CPU-индекса `download.pytorch.org/whl/cpu`, остальное — из PyPI), пишет `wheels/SHA256SUMS.txt` и проверяет наличие весов YOLOv8. Внутреннее зеркало задаётся параметрами `-PypiIndex` и `-TorchIndex`.

В закрытый контур переносится репозиторий вместе с каталогами `wheels/` и `models/` и контрольным файлом `wheels/SHA256SUMS.txt`.

---

## 3. Установка в закрытом контуре

```powershell
powershell -ExecutionPolicy Bypass -File scripts/install_offline.ps1 -BasePython "C:\Program Files\Python312\python.exe"
```

Скрипт сверяет SHA-256 колёс по `wheels/SHA256SUMS.txt`, создаёт `.venv_offline`, ставит пакеты с ключом `--no-index` (обращение к внешнему индексу невозможно), выполняет `pip check` и проверяет загрузку YOLOv8 на CPU. Ожидаемый вывод последнего шага: `YOLO True CPU`.

Ручной вариант:

```powershell
python -m venv .venv_offline
.venv_offline\Scripts\python.exe -m pip install --no-index --find-links=wheels -r requirements.lock
.venv_offline\Scripts\python.exe -m pip check
```

Для запуска под обёрткой службы Windows (`deploy/windows/run_service.ps1`) по умолчанию ожидается каталог `.venv` (либо явно передаётся `-Python .venv_offline\Scripts\python.exe`).

---

## 4. Настройка и усиление безопасности перед вводом в эксплуатацию

Для ограниченного пилота используйте консервативный шаблон [`deploy/profiles/pilot-precision.env`](../deploy/profiles/pilot-precision.env) (1–4 камеры, 4–8 приборов, CPU, профиль `precision`). Секреты (пароли и `GAUGEVISION_SECRET_KEY`) храните **вне репозитория**, например в `D:\GaugeVision\secrets\gaugevision.env`.

### Ключевые переменные окружения

| Переменная | Значение для пилота / промышленного режима | Назначение |
|---|---|---|
| `GAUGEVISION_DEMO` | `0` | Промышленный/пилотный режим (отдельные БД `data/gaugevision.db` и `data/store_forward.db`) |
| `GAUGEVISION_AUTH_REQUIRED` | `1` | Обязательная аутентификация (fail-closed) |
| `GAUGEVISION_DEVICE` | `cpu` | Исполнение строго на CPU в пилотном контуре |
| `GAUGEVISION_VISION_PROFILE` | `precision` | Ансамбль оценки стрелки (`NeedleKeypointNet` + `NeedleSegUNet` + `OpenCVNeedleV2`) |
| `GAUGEVISION_PI_CALIBRATION` | `0` | Экспериментальная онлайн-калибровка интервалов прогноза выключена (`I-01`/`I-02`) |
| `GAUGEVISION_AUTOCAL` | `0` | Экспериментальная автокалибровка выключена |
| `GAUGEVISION_ADMIN_PASS`, `GAUGEVISION_ENGINEER_PASS`, `GAUGEVISION_OPERATOR_PASS` | Уникальные пароли из хранилища секретов | Стендовые пароли из `.env.example` вне деморежима отклоняются |
| `GAUGEVISION_SECRET_KEY` | Длинный случайный ключ (Fernet) | Шифрование учётных данных RTSP в БД; без него ключ пишется в `data/.gv_secret.key` |
| `GAUGEVISION_HOST` / `GAUGEVISION_LAN_IP` | IP узла в технологическом VLAN | Привязка HTTPS (вместо `0.0.0.0` при `STRICT_NETWORK=1`) и стабильный LAN IP без зондов интерфейса |
| `GAUGEVISION_STREAM_CIDRS_EXCLUSIVE` | `1` | Исключительный allowlist сетей камер |
| `GAUGEVISION_ALLOWED_STREAM_CIDRS` | Например `10.20.30.0/24` | Точные подсети камер объекта в нотации CIDR (в исключительном режиме пустой/неверный список переходит в fail-closed — см. ниже) |
| `GAUGEVISION_STRICT_MODEL_INTEGRITY` | `1` | Обязательный строгий контроль целостности реестра моделей (при `DEMO=0`) |
| `GAUGEVISION_MODEL_REGISTRY_SHA256` | **Обязательно** 64-hex SHA-256 файла `models/registry.json` | Фиксирует доверенный манифест моделей (`ENG-MOD-01` / `F-4`), не позволяя подсунуть новый `model_id` |
| `VISION_EXECUTOR_WORKERS` | `2` (консервативный пилот) | Размер пула CV (`1–32`; значения `> 2` для пилота без проверки не применять) |
| `VISION_TORCH_INTRA_THREADS` | `0` при `workers=2` (рекомендуется `1`, если `workers > 2`) | Потоки intra-op PyTorch (`0` — штатно при `workers=2`; при `workers > 2` действует предупреждение и защитный лимит ленивого старта, но лучше задать `1` явно — см. `CV_THREAD_PROFILES.md`) |
| `VISION_TORCH_INTER_THREADS`, `VISION_OPENCV_THREADS` | `0` | Оставить штатные значения (`0`) |
| `GAUGEVISION_ALLOW_LOOPBACK_STREAMS`, `GAUGEVISION_ALLOW_EXTERNAL_STREAMS`, `GAUGEVISION_ALLOW_FAULT_INJECTION` | `0` | Защита от SSRF и запрет инъекции отказов |
| `GAUGEVISION_MQTT_*` | `QOS=1`, `TLS=1`, `CA_FILE=...` | Доставка в SCADA с подтверждением PUBACK и TLS вне loopback |
| `GAUGEVISION_MODBUS_*` | `HOST=...`, `PORT=15020`, `ALLOWED_CLIENTS=<IP_SCADA>` | Read-only Modbus TCP с явным белым списком клиентов |
| `OPENCV_IO_MAX_IMAGE_PIXELS`, `YOLO_OFFLINE` | `16777216`, `1` | Ограничение размера декодируемых изображений и запрет сетевых проверок Ultralytics |

**Контроль конфигурации перед запуском (`next-gen/pilot-ready-v4`):**
- **CIDR allowlist (`ENG-NEW-01` закрыт):** при `GAUGEVISION_STREAM_CIDRS_EXCLUSIVE=1` пустое или синтаксически ошибочное значение `GAUGEVISION_ALLOWED_STREAM_CIDRS` блокирует все сетевые потоки (fail-closed) и отклоняется проверкой `scripts/diagnose_env.py` как `ERROR`. Перед запуском замените немаршрутизируемую заглушку `192.0.2.0/24` из `pilot-precision.env` на реальные подсети камер объекта.
- **Переменные `VISION_*` (`ER-05`, `ER-06`, `CVP-03` закрыты):** `scripts/diagnose_env.py` проверяет типы, диапазоны и опечатки как `GAUGEVISION_*`, так и `VISION_*`; парсер `app/config.py` отклоняет пробелы и подчёркивания в целых значениях; при `VISION_EXECUTOR_WORKERS > 2` действует предупреждение о переподписке и защитный лимит ленивой загрузки PyTorch (`default_cap`), однако рекомендуется явно задавать `VISION_TORCH_INTRA_THREADS=1`. После запуска контролируйте строку `Потоки после прогрева:` в журнале.
- **SHA-256 манифеста моделей (`ENG-MOD-01`):** включите `GAUGEVISION_STRICT_MODEL_INTEGRITY=1`, вычислите актуальный хеш перед запуском и задайте его в секретах/профиле:
  ```powershell
  (Get-FileHash -Algorithm SHA256 models\registry.json).Hash.ToLower()
  # Для комплекта поставки: f387f2c7208e044ae66ee6da7a2dcaa9c52f654f8cc34835091d2ab4087120ce
  ```

### Жёсткое ограничение прав доступа (Windows ACL на `models/`, `secrets/`, `data/`)

Поскольку в установленной библиотеке `ultralytics==8.4.183` флаг `ULTRALYTICS_SAFE_LOAD` по умолчанию равен `False` (десериализация `pickle` при загрузке `.pt` YOLO — риск `R-17` / `ENG-MOD-01`), **каталог `models\` обязан быть доступен учётной записи службы исключительно на чтение**:

```powershell
# Пример для учётной записи службы NT SERVICE\GaugeVisionAI (запускать от Администратора):
icacls models /inheritance:r /grant:r "Administrators:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "NT SERVICE\GaugeVisionAI:(OI)(CI)RX"
icacls D:\GaugeVision\secrets /inheritance:r /grant:r "Administrators:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "NT SERVICE\GaugeVisionAI:(OI)(CI)R"
icacls data /inheritance:r /grant:r "Administrators:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "NT SERVICE\GaugeVisionAI:(OI)(CI)M"
icacls certs /inheritance:r /grant:r "Administrators:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "NT SERVICE\GaugeVisionAI:(OI)(CI)M"

# Проверка итоговых ACL (у службы не должно быть W/M/F на models\ и secrets\):
icacls models
```

---

## 5. Электропитание, ИБП и отключение Modern Standby

В ходе лабораторного 60-минутного soak-испытания (`FINAL_SOAK_REPORT.md`) первый прогон на Windows 11 завершился аварийной перезагрузкой (`Kernel-Power 41`), которой предшествовал переход ОС в современный режим ожидания Modern Standby (`Kernel-Power 506/507`) с заморозкой цикла событий на `55,96 с`. Кроме того, обе БД (`gaugevision.db` и `store_forward.db`) используют режим SQLite WAL с `PRAGMA synchronous=NORMAL` (`R-SAF-01`): это защищает от порчи при падении процесса, но при внезапном обесточивании ОС последние транзакции до контрольной точки WAL могут быть потеряны.

**Обязательные меры перед запуском на объекте:**
1. **ИБП (UPS):** подключите узел GaugeVision AI, сетевой коммутатор и PoE-питание камер к источнику бесперебойного питания с настроенным корректным завершением работы Windows при разряде батареи.
2. **План электропитания Windows:** переведите хост в режим максимальной производительности и запретите сон/гибернацию/отключение дисков от сети переменного тока:
   ```powershell
   powercfg /setactive 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c
   powercfg /change standby-timeout-ac 0
   powercfg /change hibernate-timeout-ac 0
   powercfg /change disk-timeout-ac 0
   powercfg /a
   ```
   Если `powercfg /a` показывает активный `Standby (S0 Low Power Idle) Network Connected` (Modern Standby), для 24/7 эксплуатации используйте промышленный ПК с отключённым S0ix / включённым серверным профилем питания без автоухода в ожидание.
3. **Временные стендовые прогоны (`keep_awake`):** для кратковременных стендовых прогонов на рабочей станции, где нельзя менять глобальную политику питания ОС, используйте удержание бодрствования процесса через Win32 API `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)` (аналогично утилите `keep_awake`, применявшейся в повторном 60-минутном soak). При 24/7 работе в виде службы WinSW это **не заменяет** ИБП и настройку плана питания ОС.

---

## 6. Запуск и проверка установки

Запуск с проверкой окружения (вручную, CPU):

```powershell
$env:CUDA_VISIBLE_DEVICES = ""
$env:GAUGEVISION_DEVICE = "cpu"
$env:YOLO_OFFLINE = "1"
.\.venv_offline\Scripts\python.exe -B scripts\diagnose_env.py --profile industrial --strict
.\.venv_offline\Scripts\python.exe -B run.py --host 10.20.30.10 --port 8443 --device cpu --no-demo
```

Запуск как службы Windows через WinSW (`deploy/windows/gaugevision-service.xml`): предварительно убедитесь, что `run_service.ps1` и файл секретов `D:\GaugeVision\secrets\gaugevision.env` содержат все настройки из `pilot-precision.env`, включая `VISION_*`, `GAUGEVISION_STRICT_MODEL_INTEGRITY=1`, `GAUGEVISION_MODEL_REGISTRY_SHA256` и реальный `GAUGEVISION_ALLOWED_STREAM_CIDRS`.

Ручная проверка после запуска:
- `https://<адрес>:8443/api/health` отвечает `{"ok": true, ...}`;
- в журнале старта присутствуют строки загрузки моделей и фактических потоков `Потоки после прогрева: ...` (или `Потоки (YOLO не загружена): ...`);
- автоматическая проверка чистого офлайн-комплекта:
  `python reports/remediation/tests/offline_install_check.py --wheels wheels --base-python "C:\Program Files\Python312\python.exe"`.

---

## 7. Резервное копирование и восстановление обеих БД (`ENG-ER-04`)

В системе работают **две независимые базы SQLite в режиме WAL**, которые необходимо копировать и восстанавливать согласованно:
1. **`data/gaugevision.db`** (`GAUGEVISION_DB`) — камеры, приборы, история ревизий калибровки (`calibration_history`), показания, события, пользователи, планы модернизации.
2. **`data/store_forward.db`** (`GAUGEVISION_SF_DB`) — локальная персистентная очередь `StoreAndForwardBuffer` для гарантированной доставки телеметрии и тревог в MQTT (`sf_queue`, `sf_batches`, `sf_overflow_log`).

> **Важно:** никогда не делайте резервную копию работающих WAL-баз простым копированием файлов `*.db` (`Copy-Item`), так как свежие транзакции находятся в файлах `-wal` и не попадают в `.db` без checkpoint или SQLite Online Backup API.

### 7.1. Резервное копирование (онлайн, без остановки службы)

Штатный инструмент — CLI-утилита `scripts/backup_db.py` (выполняет согласованную онлайн-копию **обеих БД** через SQLite Online Backup API и обязательную проверку `PRAGMA integrity_check` и `PRAGMA foreign_key_check`; перед настройкой задания в Планировщике Windows проверьте точные флаги установленного комплекта через `--help`):

```powershell
.\.venv_offline\Scripts\python.exe -B scripts\backup_db.py --help
# Типовое регулярное резервирование обеих БД (создаёт подкаталог gv-backup-<UTC> с проверкой integrity_check):
.\.venv_offline\Scripts\python.exe -B scripts\backup_db.py backup --backup-root D:\GaugeVision\backups
```

Минимальная проверка резервных копий и резервный ручной способ (через встроенные функции `app/db_migrations.py` и `sqlite3.Connection.backup()`, если требуется выполнить копию из-под PowerShell вручную):

```powershell
# Ручная согласованная онлайн-копия обеих БД и проверка integrity_check + foreign_key_check:
.\.venv_offline\Scripts\python.exe -B -c "
import datetime as dt, pathlib, sqlite3
from app import config, db_migrations
stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
out_dir = pathlib.Path('D:/GaugeVision/backups') / stamp
out_dir.mkdir(parents=True, exist_ok=True)
for label, src in (('gaugevision', config.get_db_path()), ('store_forward', config.get_sf_db_path())):
    dst = out_dir / src.name
    scon = sqlite3.connect(f'file:{src.as_posix()}?mode=ro', uri=True, timeout=30)
    dcon = sqlite3.connect(str(dst))
    try:
        scon.backup(dcon)
    finally:
        dcon.close(); scon.close()
    info = db_migrations.verify_database_file(dst)
    print(label, dst, info)
    assert info['integrity_check'] == 'ok' and info['foreign_key_violations'] == 0
"
```

Рекомендуемое расписание: ежедневное копирование на отдельный физический диск или защищённый сетевой каталог, а также обязательная внеочередная копия **до** каждого обновления кода, изменения калибровок партии приборов или работ на ОС.

### 7.2. Восстановление из резервной копии (только при остановленной службе!)

1. **Остановите службу** и дождитесь полного завершения процесса `python.exe` (в `next-gen/pilot-ready-v4` остановка потоков и пулов ограничена по времени — `CVP-04 / ENG-H03` закрыт, однако перед операциями с БД обязательно убедитесь, что процесс реально завершился и не удерживает файлы `data\*.db*`):
   ```powershell
   .\deploy\windows\gaugevision-service.exe stop
   Get-Process python -ErrorAction SilentlyContinue
   ```
2. **Проверьте целостность резервных копий ДО перезаписи рабочих файлов:**
   ```powershell
   .\.venv_offline\Scripts\python.exe -B -c "
   from pathlib import Path
   from app.db_migrations import verify_database_file
   for p in (Path(r'D:\GaugeVision\backups\<stamp>\gaugevision.db'), Path(r'D:\GaugeVision\backups\<stamp>\store_forward.db')):
       print(p, verify_database_file(p))
   "
   ```
   Продолжайте только при `integrity_check == 'ok'` и `foreign_key_violations == 0`.
3. **Выполните восстановление обеих БД** командой `scripts/backup_db.py restore --backup-dir D:\GaugeVision\backups\gv-backup-<UTC>` (в `next-gen/pilot-ready-v4` дефект меток времени в `app/db_migrations.py:restore_backup()` исправлен — `.db`, `-wal` и `-shm` переименовываются с единой временной меткой; при ручном сохранении также используйте общую метку):
   ```powershell
   $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
   foreach ($f in @("data\gaugevision.db", "data\gaugevision.db-wal", "data\gaugevision.db-shm", "data\store_forward.db", "data\store_forward.db-wal", "data\store_forward.db-shm")) {
       if (Test-Path $f) { Rename-Item -LiteralPath $f -NewName ((Split-Path $f -Leaf) + ".before-restore-$stamp") }
   }
   Copy-Item "D:\GaugeVision\backups\<stamp>\gaugevision.db" "data\gaugevision.db"
   Copy-Item "D:\GaugeVision\backups\<stamp>\store_forward.db" "data\store_forward.db"
   ```
4. **Проверьте восстановленные рабочие БД и запустите службу:**
   ```powershell
   .\.venv_offline\Scripts\python.exe -B -c "from pathlib import Path; from app.db_migrations import verify_database_file; print(verify_database_file(Path('data/gaugevision.db'))); print(verify_database_file(Path('data/store_forward.db')))"
   .\deploy\windows\gaugevision-service.exe start
   ```
5. Проверьте `/api/health`, актуальность ревизий калибровок (`calibration_rev`) и состояние очереди `/api/architecture/store-forward`.

---

## 8. Экспериментальный GPU-узел и Docker

- **GPU-узел (вне пилота, `GPU-HW-01 = BLOCKED`):** для экспериментов с NVIDIA GPU замените в `requirements.lock` строки `torch==2.15.0+cpu` и `torchvision==0.29.2` на совместимые сборки `+cu130` и подготовьте комплект с `-TorchIndex https://download.pytorch.org/whl/cu130`. Запуск — с `--device cuda:0`. Сценарий проверки производительности на GPU-станции: `reports/remediation/tests/gpu_validation_3090.py`.
- **Docker:** `Dockerfile` собирает CPU-образ из `requirements.lock`. Для автономной сборки нужен wheelhouse под Linux:
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts/prepare_offline_bundle.ps1 -Platform manylinux_2_28_x86_64
  docker build --build-arg OFFLINE_WHEELS=1 -t gaugevision-ai:offline .
  docker run -d -p 8443:8443 -p 15020:15020 -v ./data:/app/data --env-file .env gaugevision-ai:offline
  ```
  Сборка образа на стенде приёмки не выполнялась: Docker Engine на нём отсутствует.

---

## 9. Ограничения применения

GaugeVision AI — вспомогательная система оптического аналитического мониторинга и поддержки принятия решений. Она не является средством измерений утверждённого типа (ФЗ-102 «Об обеспечении единства измерений») и **не является сертифицированной системой ПАЗ / не заменяет штатные системы АСУ ТП и противоаварийной защиты**.
