"""
Онлайн-калибровка предиктивных интервалов PredictiveAnalyzer (конформный трекинг квантиля).

Зачем: на реальных рядах параметрический PI95 модели GV покрывает 88–91 % (holdout P4) и
82,7–90,5 % (исторический LOCKED TEST), а не 95 %. Калибратор масштабирует полуширину интервала
множителем q_h, который:
  * стартует с априорного значения (квантиль нормированной ошибки |y − ŷ| / se на dev P4);
  * обновляется онлайн по РЕАЛИЗОВАННЫМ ошибкам прибора: log q ← log q + η · (промах − α)
    (трекинг квантиля, Angelopoulos, Candès, Tibshirani, 2023, «Conformal PID control»);
  * обновляется только после наступления целевого момента t + h (без утечки будущего).

Нормировка: se_eq = (hi95 − lo95) / (2 · 1,959964) из forecast_points анализатора.
Выход: копия прогноза с полями lo95_cal / hi95_cal / lo80_cal / hi80_cal и блоком
`interval_calibration`. Исходные поля не меняются (обратная совместимость контракта).

Доказательства: reports/next_generation/mathematical (E-PA-2x, E-PA-28). Модуль без ввода-вывода;
состояние сериализуется в dict (state_dict / load_state_dict) для хранения вне процесса.
"""
from __future__ import annotations

import datetime as _dt
import math
from dataclasses import dataclass, field
from typing import Any

Z95 = 1.959964
CAL_HORIZONS: tuple[float, ...] = (5.0, 15.0, 30.0, 60.0)
# Априорные квантили |e|/se_eq для GV v3.2 (dev P4, 33 881 origin; runs/P4_FROZEN_PARAMS.json)
PRIOR_Q: dict[float, tuple[float, ...]] = {
    0.95: (3.08623, 3.53891, 4.60824, 6.2199),
    0.80: (1.25041, 1.32031, 1.45359, 1.57317),
}
DEFAULT_ETA = 0.05
Q_MIN, Q_MAX = 0.05, 50.0


def _interp_log(h: float, hs: tuple[float, ...], qs: list[float]) -> float:
    """Кусочно-линейная интерполяция log q по log h; вне диапазона — крайние значения."""
    if h <= hs[0]:
        return qs[0]
    if h >= hs[-1]:
        return qs[-1]
    for (h0, q0), (h1, q1) in zip(zip(hs, qs), zip(hs[1:], qs[1:])):
        if h0 <= h <= h1:
            w = (math.log(h) - math.log(h0)) / (math.log(h1) - math.log(h0))
            return math.exp((1 - w) * math.log(q0) + w * math.log(q1))
    return qs[-1]


@dataclass
class _Pending:
    t_target: float
    yhat: float
    se_eq: float
    h_idx: int
    q_used: dict[float, float]
    rev: Any = None  # ревизия калибровки прибора на момент прогноза (MATH-FIX-01)


@dataclass
class _InstrumentState:
    log_q: dict[float, list[float]]
    pending: list[_Pending] = field(default_factory=list)
    last_reg_t: dict[int, float] = field(default_factory=dict)
    resolved: int = 0
    misses: dict[float, int] = field(default_factory=dict)


class IntervalCalibrator:
    """Онлайн-калибратор PI по приборам (ключ — instrument_id)."""

    def __init__(
        self,
        *,
        prior_q: dict[float, tuple[float, ...]] | None = None,
        horizons: tuple[float, ...] = CAL_HORIZONS,
        eta: float = DEFAULT_ETA,
        min_spacing_s: float = 60.0,
        match_tol_s: float = 90.0,
        max_pending: int = 2000,
    ) -> None:
        pq = prior_q or PRIOR_Q
        for lv, qs in pq.items():
            if len(qs) != len(horizons) or not (0.0 < lv < 1.0):
                raise ValueError("prior_q: число квантилей должно совпадать с числом горизонтов, уровень в (0, 1)")
            if any((not math.isfinite(q)) or q <= 0 for q in qs):
                raise ValueError("prior_q: квантили должны быть конечными и положительными")
        if eta < 0 or not math.isfinite(eta):
            raise ValueError("eta должна быть неотрицательной")
        self.prior_q = {float(k): tuple(float(x) for x in v) for k, v in pq.items()}
        self.horizons = tuple(float(h) for h in horizons)
        self.eta = float(eta)
        self.min_spacing_s = float(min_spacing_s)
        self.match_tol_s = float(match_tol_s)
        self.max_pending = int(max_pending)
        self._st: dict[str, _InstrumentState] = {}

    # ------------------------------------------------------------------ состояние
    def _state(self, iid: str) -> _InstrumentState:
        st = self._st.get(iid)
        if st is None:
            st = _InstrumentState(log_q={lv: [math.log(q) for q in qs] for lv, qs in self.prior_q.items()},
                                  misses={lv: 0 for lv in self.prior_q})
            self._st[iid] = st
        return st

    def multiplier(self, iid: str, h_min: float, level: float = 0.95) -> float:
        st = self._state(iid)
        return _interp_log(float(h_min), self.horizons, [math.exp(x) for x in st.log_q[level]])

    def reset(self, iid: str) -> None:
        """Сброс состояния прибора (смена калибровки шкалы, замена прибора)."""
        self._st.pop(iid, None)

    # ------------------------------------------------------------------ обучение онлайн
    def register(self, pred: dict[str, Any], *, t_origin: float, rev: Any = None) -> int:
        """Запоминает прогнозы на калибровочных горизонтах для последующей проверки.
        Не чаще одного раза в min_spacing_s на горизонт (соседние оценки сильно коррелированы).

        MATH-FIX-01 (I-01, частично): целевой момент — объявленная моделью метка точки прогноза `ts`
        (t_ref + h, начало траектории — последний отсчёт), а не t_origin + h; `rev` — ревизия шкалы прогноза,
        наблюдение другой ревизии ожидание не закрывает."""
        if pred.get("status") != "ok":
            return 0
        iid = str(pred.get("instrument_id"))
        st = self._state(iid)
        pts = {round(float(p["h_min"]), 2): p for p in pred.get("forecast_points") or []}
        fh = pred.get("forecast_at_horizon")
        if fh:
            pts.setdefault(round(float(fh["h_min"]), 2), fh)
        n = 0
        for hi, h in enumerate(self.horizons):
            p = pts.get(round(h, 2))
            if p is None:
                continue
            last = st.last_reg_t.get(hi)
            if last is not None and t_origin - last < self.min_spacing_s:
                continue
            se_eq = (float(p["hi95"]) - float(p["lo95"])) / (2 * Z95)
            if not (math.isfinite(se_eq) and se_eq > 0):
                continue
            t_target = t_origin + h * 60.0
            if p.get("ts"):
                try:
                    t_target = _dt.datetime.fromisoformat(str(p["ts"]).replace("Z", "+00:00")).timestamp()
                except ValueError:
                    pass
            st.pending.append(_Pending(t_target, float(p["yhat"]), se_eq, hi,
                                       {lv: math.exp(st.log_q[lv][hi]) for lv in st.log_q}, rev))
            st.last_reg_t[hi] = t_origin
            n += 1
        if len(st.pending) > self.max_pending:
            st.pending = st.pending[-self.max_pending:]
        return n

    def observe(self, iid: str, t: float, value: float, rev: Any = None) -> int:
        """Фактическое показание прибора: закрывает прогнозы с целевым временем ≤ t.
        Прогноз, для которого нет показания в пределах match_tol_s, отбрасывается без обновления.
        Прогноз другой ревизии шкалы (`rev` задан у обоих) отбрасывается без обновления (MATH-FIX-01)."""
        st = self._st.get(str(iid))
        if st is None or not math.isfinite(float(value)):
            return 0
        keep: list[_Pending] = []
        done = 0
        for p in st.pending:
            if p.t_target > t:
                keep.append(p)
                continue
            if t - p.t_target > self.match_tol_s:
                continue
            if rev is not None and p.rev is not None and rev != p.rev:
                continue
            score = abs(float(value) - p.yhat) / p.se_eq
            for lv, q in p.q_used.items():
                miss = 1.0 if score > q else 0.0
                alpha = 1.0 - lv
                x = st.log_q[lv][p.h_idx] + self.eta * (miss - alpha)
                st.log_q[lv][p.h_idx] = min(math.log(Q_MAX), max(math.log(Q_MIN), x))
                st.misses[lv] = st.misses.get(lv, 0) + int(miss)
            done += 1
        st.pending = keep
        st.resolved += done
        return done

    # ------------------------------------------------------------------ применение
    def calibrate(self, pred: dict[str, Any]) -> dict[str, Any]:
        """Возвращает копию прогноза с калиброванными границами 80 % и 95 %."""
        out = dict(pred)
        if pred.get("status") != "ok":
            out["interval_calibration"] = None
            return out
        iid = str(pred.get("instrument_id"))
        st = self._state(iid)

        def _cal(p: dict[str, Any]) -> dict[str, Any]:
            q = dict(p)
            se_eq = (float(p["hi95"]) - float(p["lo95"])) / (2 * Z95)
            h = max(float(p.get("h_min", 0.0)), 1e-6)
            hw95 = self.multiplier(iid, h, 0.95) * se_eq if 0.95 in st.log_q else None
            for lv, tag in ((0.95, "95"), (0.80, "80")):
                if lv not in st.log_q:
                    continue
                hw = self.multiplier(iid, h, lv) * se_eq
                if lv == 0.80 and hw95 is not None:
                    hw = min(hw, hw95)  # вложенность интервалов 80 % ⊆ 95 %
                q[f"lo{tag}_cal"] = round(float(p["yhat"]) - hw, 4)
                q[f"hi{tag}_cal"] = round(float(p["yhat"]) + hw, 4)
            return q

        out["forecast_points"] = [_cal(p) for p in pred.get("forecast_points") or []]
        if pred.get("forecast_at_horizon"):
            out["forecast_at_horizon"] = _cal(pred["forecast_at_horizon"])
        out["interval_calibration"] = {
            "method": "conformal_quantile_tracking",
            "method_id": "pi_cal_qt_v1",
            "baseline_id": "gv_v3.2_param_pi",
            "experiment_id": "E-PA-2x/E-PA-28",
            "eta": self.eta,
            "resolved_forecasts": st.resolved,
            "multipliers_95": {f"H{int(h)}": round(math.exp(x), 4) for h, x in zip(self.horizons, st.log_q[0.95])},
            "prior_only": st.resolved == 0,
        }
        return out

    # ------------------------------------------------------------------ сериализация
    def state_dict(self) -> dict[str, Any]:
        return {
            "horizons": list(self.horizons), "eta": self.eta,
            "instruments": {
                iid: {"log_q": {str(lv): v for lv, v in s.log_q.items()}, "resolved": s.resolved}
                for iid, s in self._st.items()
            },
        }

    def load_state_dict(self, d: dict[str, Any]) -> None:
        if tuple(float(h) for h in d.get("horizons", ())) != self.horizons:
            raise ValueError("Несовместимые горизонты состояния калибратора")
        for iid, s in (d.get("instruments") or {}).items():
            st = self._state(iid)
            for lv_s, v in s["log_q"].items():
                lv = float(lv_s)
                if lv in st.log_q and len(v) == len(self.horizons):
                    st.log_q[lv] = [min(math.log(Q_MAX), max(math.log(Q_MIN), float(x))) for x in v]
            st.resolved = int(s.get("resolved", 0))
