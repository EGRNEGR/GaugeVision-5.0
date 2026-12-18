"""
Регрессионная матрица Master Acceptance Suite (QA-01).

Каждый случай: идентификатор, область, требование (как понимается приёмкой), уровень (tier), вид запуска и цель.
Уровни: fast ⊂ standard ⊂ extended выполняются включением; hardware / industrial / long / independent — отдельные
уровни, требующие оборудования, стенда, времени или запечатанных независимых данных.

Правило статусов: непроверяемое не получает PASS. Нет оборудования/стенда/независимых данных — BLOCKED (ресурс
недоступен), уровень не запускался — NOT_RUN. PASS ставится только по фактически выполненной проверке.

Цели `pytest` — идентификаторы узлов; цели `script` — файлы в tests/, запускаемые как программа (их `[PASS]/[FAIL]`
строки разбираются в подслучаи; pytest такие файлы не собирает); `manual` — протокол ручной/стендовой проверки.
"""
from __future__ import annotations

from dataclasses import dataclass, field

TIERS = ("fast", "standard", "extended", "hardware", "industrial", "long", "independent")
INCLUSIVE = {"fast": ("fast",), "standard": ("fast", "standard"), "extended": ("fast", "standard", "extended")}

AREAS = (
    "startup", "cpu_mode", "cameras", "calibration", "multigauge", "cv_profiles", "history", "diagnostics",
    "forecast", "optimization", "documents", "modbus", "mqtt", "roles", "restart", "no_llm",
    "contracts", "data_migration", "architecture",
)


@dataclass(frozen=True)
class Case:
    id: str
    area: str
    requirement: str
    tier: str
    kind: str                     # pytest | script | manual
    target: str
    requires: tuple[str, ...] = ()
    timeout_s: int = 900
    optional: bool = False
    """Цель может отсутствовать в ветке (тесты других веток, попадающие в интеграцию): тогда NOT_RUN, не FAIL."""
    notes: str = ""
    subcases: tuple[str, ...] = field(default_factory=tuple)


def _p(id_: str, area: str, req: str, tier: str, target: str, **kw) -> Case:
    return Case(id_, area, req, tier, "pytest", target, **kw)


def _s(id_: str, area: str, req: str, tier: str, target: str, **kw) -> Case:
    return Case(id_, area, req, tier, "script", target, **kw)


def _m(id_: str, area: str, req: str, tier: str, target: str, requires: tuple[str, ...], **kw) -> Case:
    return Case(id_, area, req, tier, "manual", target, requires=requires, **kw)


CASES: tuple[Case, ...] = (
    # --- контракты, архитектура, миграции (ветка architecture) ---
    _p("CON-01", "contracts", "Контракты NG валидируют реальные выводы продюсеров, None вместо фиктивных значений",
       "fast", "tests/test_ng_contracts.py"),
    _p("ARC-01", "architecture", "Границы модулей и отсутствие новых циклов импортов", "fast",
       "tests/test_architecture_rules.py"),
    _p("ACC-01", "architecture", "Каркас приёмки: матрица, реестры экспериментов и наборов данных, трассируемость",
       "fast", "tests/test_acceptance_framework.py"),
    _p("MIG-01", "data_migration", "Миграция БД 3.1 на копии, копия перед миграцией, откат, идемпотентность записи, "
       "история калибровки, агрегаты хранения", "standard", "tests/test_db_migrations.py"),
    _s("MIG-02", "data_migration", "Открытие баз прежних версий (1.0, 2.0, platform) новым кодом без потерь",
       "standard", "tests/test_final_integration.py", subcases=("migration_from_real_old_code",)),
    # --- запуск, CPU ---
    _p("START-01", "startup", "Сервер стартует, демопрофиль и сквозные контракты отдают данные", "standard",
       "tests/test_demo_dashboard.py::test_end_to_end_contracts"),
    _p("START-02", "startup", "Единицы, уставки, углы шкалы (юнит-проверки)", "fast",
       "tests/test_demo_dashboard.py::test_unit_thresholds_and_angles"),
    _p("CPU-01", "cpu_mode", "Конвейер CV работает на CPU (OpenCV-путь) и не принимает перекрытый циферблат",
       "standard", "tests/test_remediation_full.py::test_cv_overlay_and_occlusion",
       notes="весь набор исполняется с CUDA_VISIBLE_DEVICES='' и GAUGEVISION_DEVICE=cpu"),
    _p("CFG-01", "startup", "Разбор переменных окружения без падения импорта, флаги безопасности fail-closed; анализ кадра "
       "вне цикла событий; состояние подсистем, качество отсчётов, агрегат прибора; поля контрактов", "standard",
       "tests/test_requests_wave2.py"),
    # --- камеры ---
    _p("CAM-01", "cameras", "HTTP MJPEG-захват локального источника", "standard",
       "tests/test_remediation_full.py::test_local_http_mjpeg_capture"),
    _p("CAM-02", "cameras", "Потоки: кольцевой буфер, качество кадра, адаптивный FPS", "standard",
       "tests/test_remediation_full.py::test_streams_ring_quality_adaptive"),
    _m("CAM-HW-01", "cameras", "USB-камера: захват, потеря и восстановление", "hardware",
       "docs/OFFLINE_DEPLOYMENT.md", ("camera_usb",)),
    _m("CAM-HW-02", "cameras", "RTSP-камера: захват, переподключение", "hardware", "docs/OFFLINE_DEPLOYMENT.md",
       ("camera_rtsp",)),
    # --- калибровка ---
    _p("CAL-01", "calibration", "Предложение шкалы не применяется автоматически", "standard",
       "tests/test_wave9_scale.py::test_api_preview_does_not_mutate_instrument_or_setpoints"),
    _p("CAL-02", "calibration", "Автокалибровка: разбор чисел, отказ на пустом кадре, контракт на синтетике",
       "standard", "tests/test_autocal.py::test_parse_number"),
    _p("CAL-03", "calibration", "Смена шкалы — новая ревизия и неизменяемая история", "standard",
       "tests/test_db_migrations.py::test_calibration_history_records_each_revision_and_never_rewrites"),
    # --- Multi-Gauge / Multi-Camera ---
    _p("MG-01", "multigauge", "Трекер Multi-Gauge (юнит-проверки)", "standard",
       "tests/test_multigauge.py::test_tracker_units"),
    _s("MG-02", "multigauge", "Multi-Gauge через сервер: щит из 8 приборов, слоты, события, перезапуск", "standard",
       "tests/test_multigauge_api.py"),
    _p("MG-03", "multigauge", "Контракт v1.1: Multi-Gauge → DOCX, стабильность слотов Modbus, миграция", "standard",
       "tests/test_next_gen_integration_contract.py"),
    _s("MG-04", "multigauge", "Хранилище логических приборов (контракт § 4)", "standard",
       "tests/test_instruments_db.py"),
    # --- профили CV ---
    _p("CV-01", "cv_profiles", "Профили legacy/eco/balanced/precision сохранены в контракте", "fast",
       "tests/test_ng_contracts.py::test_runtime_profiles_mirror_vision_profiles_without_changes"),
    _s("CV-02", "cv_profiles", "Next Generation Vision Engine: реестр, оценщики, слияние, профили", "standard",
       "tests/test_cv_next_gen.py", requires=("torch",),
       notes="unittest-набор; требует PyTorch, которого нет в окружении architecture"),
    # --- история ---
    _p("HIS-01", "history", "Идемпотентная запись и NULL вместо фиктивных значений", "standard",
       "tests/test_db_migrations.py::test_insert_readings_is_idempotent_by_measurement_key_and_keeps_nulls"),
    _p("HIS-02", "history", "Агрегаты хранения сохраняют кратковременные превышения и суммарные величины",
       "standard", "tests/test_db_migrations.py::test_rollup_preserves_short_exceedance_and_totals"),
    _p("HIS-03", "history", "Инварианты данных (двойной источник истины, сироты, ревизии)", "standard",
       "tests/test_db_migrations.py::test_consistency_check_is_clean_on_migrated_db31_and_detects_injected_faults"),
    _p("HIS-04", "history", "Запись телеметрии: повтор пачки при сбое без дублей, интервалы недостоверности из конвейера",
       "standard", "tests/test_data_write_path.py"),
    # --- диагностика ---
    _p("DIA-01", "diagnostics", "Диспетчерский анализ: математика производных, здоровье, первопричины", "standard",
       "tests/test_remediation_full.py::test_dispatch_analyzer_real_math"),
    _s("DIA-02", "diagnostics", "Независимая приёмка: диспетчеризация, кольцевой буфер, продуктовый режим", "standard",
       "tests/test_acceptance_independent.py"),
    # --- прогноз ---
    _p("FOR-01", "forecast", "ETA на точных линейных рядах", "standard",
       "tests/test_predictive_analytics.py::test_exact_linear_eta_up_and_down"),
    _p("FOR-02", "forecast", "Покрытие 95 % интервала (Монте-Карло) и монотонность неопределённости", "standard",
       "tests/test_predictive_analytics.py::test_monte_carlo_pi95_coverage_and_monotonic_uncertainty"),
    _p("FOR-03", "forecast", "Робастность к выбросам, детекторы аномалий", "standard",
       "tests/test_predictive_analytics.py::test_theil_sen_robustness_and_anomaly_detectors"),
    _p("FOR-04", "forecast", "Честный отказ при нехватке данных и STALE", "standard",
       "tests/test_predictive_analytics.py::test_honest_insufficient_and_stale"),
    _p("FOR-05", "forecast", "Прогноз ↔ Multi-Gauge ↔ SQLite ↔ Modbus", "standard",
       "tests/test_predictive_analytics.py::test_multigauge_contract_sqlite_and_modbus_integration"),
    # --- оптимизация ---
    _p("OPT-01", "optimization", "ILP совпадает с полным перебором на 40 случайных задачах", "standard",
       "tests/test_modernization_optimizer.py::test_ilp_matches_bruteforce_40_random_instances"),
    _p("OPT-02", "optimization", "ILP не хуже жадного, диагностика недопустимости", "standard",
       "tests/test_modernization_optimizer.py::test_ilp_strictly_beats_greedy_and_infeasible_diagnostics"),
    _p("OPT-03", "optimization", "Оптическая деградация не ведёт к замене прибора; буст прогноза", "standard",
       "tests/test_modernization_optimizer.py::test_optical_separation_and_predictive_boost"),
    _p("OPT-04", "optimization", "API ↔ SQLite ↔ ТЗ DOCX", "standard",
       "tests/test_modernization_optimizer.py::test_full_api_sqlite_and_spec_docx_integration"),
    # --- документы, без LLM ---
    _p("DOC-01", "documents", "Генератор ТЗ не выдумывает данные и честно помечает пробелы", "standard",
       "tests/test_remediation_full.py::test_spec_generator_honesty"),
    _p("DOC-02", "documents", "Вычисленная сводка сохраняется в ТЗ", "standard",
       "tests/test_security_hardening_v31.py::test_spec_keeps_computed_summary"),
    _p("LLM-01", "no_llm", "Без LLM (адрес не задан) ТЗ формируется детерминированно; SSRF-защита LLM", "standard",
       "tests/test_security_hardening_v31.py::test_llm_and_industrial_security",
       notes="GAUGEVISION_LLM_BASE_URL по умолчанию пуст (config.LLM_BASE_URL)"),
    # --- Modbus / MQTT ---
    _p("MOD-01", "modbus", "Карта регистров v1 совместима, v2 расширена", "standard",
       "tests/test_modbus_register_map.py::test_v1_backward_compat_and_v2_extended_map"),
    _p("MOD-02", "modbus", "Modbus отключён — порт не занимается", "standard",
       "tests/test_modbus_register_map.py::test_modbus_disabled_does_not_bind"),
    _p("MOD-03", "modbus", "Строгий Modbus TCP (ошибки, границы)", "standard",
       "tests/test_remediation_full.py::test_modbus_tcp_strict"),
    _p("MQT-01", "mqtt", "MQTT QoS1, Store-and-Forward, идемпотентность", "standard",
       "tests/test_remediation_full.py::test_mqtt_qos1_sf_and_idempotency"),
    _s("E2E-01", "mqtt", "Треки 1–2: адаптивный FPS, S&F WAL, MQTT/Modbus, диспетчеризация, DOCX", "standard",
       "tests/test_tracks_e2e.py"),
    _m("IND-SCADA-01", "modbus", "Ignition: теги, heartbeat, STALE на реальном экземпляре", "industrial",
       "integrations/ignition/README.md", ("ignition",)),
    _m("IND-MQTT-01", "mqtt", "Реальный брокер MQTT (TLS, QoS1, обрыв/восстановление)", "industrial",
       "docs/OFFLINE_DEPLOYMENT.md", ("mqtt_broker",)),
    # --- тесты веток, принимаемых в интеграцию (цель может отсутствовать в ветке architecture) ---
    _p("IND-01", "roles", "Регрессии промышленного контура: SSRF-политика, ограничения декодирования кадров, жизненный "
       "цикл воркеров, S&F, теги Ignition, отказоустойчивая авторизация, диагностика окружения", "standard",
       "tests/industrial", optional=True, notes="тесты ветки industrial-v4"),
    _p("INT-01", "forecast", "Интеграция: безопасное декодирование кадра, калибровка интервалов (флаг), многопериодный план API",
       "standard", "tests/test_integration_wave2.py", optional=True, notes="тесты интеграционной ветки"),
    _p("PA-REG-02", "optimization", "Многопериодный планировщик MILP и ETA-защита (ветка analytics-v4)", "standard",
       "tests/test_investment_planner.py", optional=True),
    _p("PA-REG-03", "forecast", "Защита ETA от экстраполяции дальше 4x охвата", "standard",
       "tests/test_predictive_eta_guard.py", optional=True),
    _p("SEC-YOLO-01", "roles", "Целостность весов YOLO (IND-REQ-03): SHA-256 до загрузки, проверенная копия, отказ без закрепления, "
       "архивы, пути; только .pt, предел размера (F-1/F-2 исправлены)", "standard",
       "tests/test_yolo_weight_integrity.py", optional=True, notes="тест Sol (ветка vision-perf-v4)"),
    _p("SEC-YOLO-02", "roles", "Отрицательные тесты обходов проверки весов YOLO и реестра Needle (F-1…F-4), перечень путей загрузки", "standard",
       "tests/test_yolo_weight_bypass.py", optional=True),
    _p("CV-HOUGH-01", "cv_profiles", "Пропуск Hough без влияния на результат (эквивалентность ветвей)", "standard",
       "tests/test_vision_hough_dispatch.py", optional=True, notes="тест Sol (ветка vision-perf-v4)"),
    _p("PA-REG-01", "forecast", "Калибровка интервалов прогноза (ветка analytics-v4)", "standard",
       "tests/test_forecast_calibration.py", optional=True, notes="тесты ветки analytics-v4"),
    # --- роли, перезапуск ---
    _p("ROL-01", "roles", "RBAC, CSRF, DoS-пределы, журнал аудита", "standard",
       "tests/test_security_hardening_v31.py::test_api_rbac_csrf_dos_and_audit"),
    _p("ROL-02", "roles", "RBAC и персистентность учётных записей", "standard",
       "tests/test_remediation_full.py::test_security_rbac_and_persistence"),
    _p("ROL-03", "roles", "Фаззинг некорректных входов", "extended",
       "tests/test_security_hardening_v31.py::test_fuzzing_malformed_inputs"),
    _p("ROL-04", "roles", "Целостность реестра моделей (SHA-256) и безопасность ML", "standard",
       "tests/test_security_hardening_v31.py::test_ml_security_registry_integrity"),
    _p("ROL-05", "roles", "Лимиты тела запроса и потока", "standard",
       "tests/test_security_hardening_v31.py::test_request_stream_limit"),
    _s("RST-01", "restart", "Перезапуск: приборы, история и калибровка сохраняются; потеря/восстановление потока",
       "standard", "tests/test_final_integration.py",
       subcases=("restart_persistence", "stream_loss_and_recovery", "modbus_slots_lifecycle")),
    # --- GPU / длительные / независимые ---
    _m("GPU-HW-01", "cv_profiles", "Профили Balanced/Precision на GPU (RTX 3090/5060): скорость и совпадение с CPU",
       "hardware", "reports/next_generation/", ("gpu",)),
    _m("LONG-01", "restart", "Длительная работа (soak): память, рост БД, задержка цикла событий", "long",
       "cv_next_gen/run_soak_v31.py", ("cpu_heavy_lock",)),
    _m("IND-DATA-01", "calibration", "Независимая оценка CV на запечатанном наборе (одноразовая)", "independent",
       "reports/next_generation/architecture/DATASET_REGISTRY.json", ("sealed_independent_dataset",),
       notes="набор не запечатан, хранитель данных не назначен — BLOCKED"),
)


def by_id() -> dict[str, Case]:
    return {c.id: c for c in CASES}


def tier_of_node(nodeid: str) -> str | None:
    """Уровень для узла pytest (для автоматических маркеров). Самый частный случай выигрывает."""
    best: tuple[int, str] | None = None
    for c in CASES:
        if c.kind != "pytest":
            continue
        if nodeid == c.target or nodeid.startswith(c.target + "::") or (
                "::" not in c.target and nodeid.startswith(c.target + "::")):
            score = len(c.target)
            if best is None or score > best[0]:
                best = (score, c.tier)
    return best[1] if best else None
