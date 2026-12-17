# Веса CV для `services/safety_cv`

Папка содержит манифест лёгких моделей компьютерного зрения (`weights_manifest.json`) и правила `.gitignore` (сами бинарные веса `*.pt`, `*.onnx`, `*.engine` в Git не коммитятся).

## Базовые модели
- `yolo11n.pt` (~5.35 МБ, `detect`) — базовый детектор объектов/персон;
- `yolo11n-pose.pt` (~5.97 МБ, `pose`) — ключевые точки тела для детектора падений (`FallDetector`).

## Переменные окружения
- `SAFETY_CV_DETECTOR_MODE` (`auto` | `yolo` | `mock`, по умолчанию `auto`)
- `SAFETY_CV_DEVICE` (по умолчанию `cpu`)
- `SAFETY_CV_WEIGHTS_DETECT` — путь к весам детекции (переопределяет манифест)
- `SAFETY_CV_WEIGHTS_POSE` — путь к весам позы (переопределяет манифест)
