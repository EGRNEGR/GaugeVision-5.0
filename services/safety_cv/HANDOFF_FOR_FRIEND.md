# Памятка для разработчика `services/safety_cv`

Короткая шпаргалка по интеграции контура ОТ и ТБ в платформу GaugeVision 5.0. Полная спецификация — в [CONTRACTS.md](../../CONTRACTS.md).

## 1. Что уже готово в репозитории

Писать инфраструктуру с нуля не нужно — она уже работает:

- **Строгие схемы данных:** `shared/schemas.py` (`EventEnvelope`, `EventSource.SAFETY_CV`, валидация всех 7 типов событий и их `payload`).
- **Приём инцидентов в `gateway`:**
  - `POST /api/v1/incidents` — принимает `EventEnvelope`, дедуплицирует по `event_id` (повторная доставка возвращает `200`, новая — `201`), сохраняет в SQLite и сразу рассылает событие в WebSocket `/ws/incidents`.
  - `GET /api/v1/safety/events` — лента событий с фиксированным `source=safety_cv`.
  - `GET /api/v1/incidents/{event_id}/crop` — раздача сохранённых обезличенных кропов из `CROP_ROOT`.
  - MQTT-подписка на топики `gaugevision/v1/events/safety_cv/{camera_id}` (QoS 1) и `gaugevision/v1/telemetry/safety_cv/{camera_id}` (QoS 0).
- **Видеопотоки и звук (`infra/go2rtc/go2rtc.yaml`):** готовы потоки `cam-01`, `cam-onvif-01`, динамический `demo_phone` и аудио-пресеты `alert_no_helmet`, `alert_zone_intrusion`.
- **Фронтенд:** вкладка **«Камеры ТБ»** в `#/supervisor`, тепловая карта и лента инцидентов уже подключены к `safety_cv`.

---

## 2. Какой JSON `EventEnvelope` нужно отправлять

Обязательные требования:
- `event_id`: UUID v4 (генерируется на стороне `safety_cv`, сохраняется при повторе);
- `timestamp`: строка UTC по RFC 3339, обязательно оканчивается на `Z`;
- `source`: `"safety_cv"`, `status`: `"new"`;
- `crop_path`: относительный путь внутри `CROP_ROOT` без сегментов `.` и `..` (или `null`).

### Пример запроса (`NO_HELMET`)

```json
{
  "event_id": "a1b2c3d4-1111-4222-8333-444455556666",
  "timestamp": "2026-12-17T08:20:10Z",
  "source": "safety_cv",
  "camera_id": "cam-02",
  "event_type": "NO_HELMET",
  "severity": "warning",
  "status": "new",
  "confidence": 0.88,
  "crop_path": "crops/cam-02/a1b2c3d4.jpg",
  "payload": {
    "track_id": "trk-14"
  }
}
```

Для отправки по HTTP: сначала авторизоваться через `POST /api/v1/auth/login` (учётка с ролью `supervisor`, по умолчанию `supervisor` / `supervisor`) и передать cookie `gv_session` в `POST /api/v1/incidents`.

### Допустимые `event_type` и обязательный `payload` для `safety_cv`

| `event_type` | Поля `payload` | Рекомендуемый `severity` |
| --- | --- | --- |
| `NO_HELMET` | `{"track_id": "trk-14"}` (строка или `null`) | `warning` |
| `NO_VEST` | `{"track_id": "trk-14"}` (строка или `null`) | `warning` |
| `FALL_DETECTED` | `{"track_id": "trk-14"}` (строка или `null`) | `critical` |
| `ZONE_INTRUSION` | `{"zone_id": "zone-B", "track_id": "trk-14"}` | `warning` или `critical` |
| `DROWSINESS_ALERT` | `{"track_id": "trk-14"}` (строка или `null`) | `warning` или `critical` |
| `FIRE_SMOKE` | `{"class": "fire" \| "smoke" \| "both"}` | `critical` |
| `LOW_LIGHT_DEGRADED` | `{"reason": "mean_luma_below_threshold"}` | `info` или `warning` |

---

## 3. Три стресс-теста, которые закрывает `safety_cv`

| № | Стресс-тест | Ожидаемое поведение `safety_cv` |
| --- | --- | --- |
| **№ 4** | **Нарушения СИЗ и опасной зоны** (`NO_HELMET`, `NO_VEST`, `ZONE_INTRUSION`) | Устойчивая детекция с антидребезгом (без спама дублями по одному треку), сохранение обезличенного JPEG-кропа в `CROP_ROOT`, корректные `zone_id` и `track_id`. |
| **№ 5** | **Критические ЧС и угрозы жизни** (`FALL_DETECTED`, `FIRE_SMOKE`, `DROWSINESS_ALERT`) | Мгновенная публикация с `severity: "critical"`, минимальная задержка доставки в `gateway`, точное поле `payload.class` (`fire` / `smoke` / `both`) для `FIRE_SMOKE`. |
| **№ 6** | **Деградация освещённости** (`LOW_LIGHT_DEGRADED`) | При падении яркости или сильной засветке кадра сервис подавляет ложные срабатывания СИЗ и отправляет событие `LOW_LIGHT_DEGRADED` с описанием причины в `payload.reason`. |
