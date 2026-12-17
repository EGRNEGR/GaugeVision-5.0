"""
Журнал интервалов недостоверности (DATA-01).

В `readings` пишутся только достоверные отсчёты, поэтому периоды недостоверности раньше были просто «дырами»
без причины. `QualityIntervalTracker` сворачивает последовательность отсчётов прибора в интервалы
`[start_ts, end_ts]` с постоянной причиной и состоянием качества; БД получает по одной записи на интервал
(а не по записи на кадр), что не раздувает хранилище при долгом отказе камеры.

Чистый модуль без обращений к БД: возвращает словари для `db.upsert_quality_intervals`. Время — UTC ISO.
Конец интервала — момент первого последующего отсчёта другого состояния (т. е. когда недостоверность
фактически закончилась); пока интервал открыт, `end_ts` обновляется не чаще `heartbeat_s`, поэтому при аварийной
остановке сервера конец интервала не позже последней отметки.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .ng_contracts.quality import classify_invalid_reason


@dataclass
class _Open:
    start_ts: str
    end_ts: str
    state: str | None
    reason: str | None
    rev: int | None
    n: int
    last_emit_mono: float


class QualityIntervalTracker:
    def __init__(self, heartbeat_s: float = 5.0) -> None:
        self.heartbeat_s = float(heartbeat_s)
        self._open: dict[str, _Open] = {}

    @staticmethod
    def _row(iid: str, o: _Open, *, closed: bool, end_ts: str | None = None) -> dict[str, Any]:
        return {
            "instrument_id": iid, "start_ts": o.start_ts, "end_ts": end_ts or o.end_ts,
            "quality_state": o.state, "reason": o.reason, "reason_class": classify_invalid_reason(o.reason),
            "calibration_rev": o.rev, "n_samples": o.n, "closed": closed,
        }

    def observe(self, instrument_id: str, ts: str, usable: bool, *, state: str | None = None,
                reason: str | None = None, calibration_rev: int | None = None,
                mono: float = 0.0) -> list[dict[str, Any]]:
        """Учитывает отсчёт; возвращает записи, которые нужно сохранить (может быть пусто)."""
        cur = self._open.get(instrument_id)
        out: list[dict[str, Any]] = []
        if usable:
            if cur is not None:
                out.append(self._row(instrument_id, cur, closed=True, end_ts=ts))
                del self._open[instrument_id]
            return out
        key = (state, reason, calibration_rev)
        if cur is not None and (cur.state, cur.reason, cur.rev) == key:
            cur.end_ts, cur.n = ts, cur.n + 1
            if mono - cur.last_emit_mono >= self.heartbeat_s:
                cur.last_emit_mono = mono
                out.append(self._row(instrument_id, cur, closed=False))
            return out
        if cur is not None:
            out.append(self._row(instrument_id, cur, closed=True, end_ts=ts))
        new = _Open(start_ts=ts, end_ts=ts, state=state, reason=reason, rev=calibration_rev, n=1,
                    last_emit_mono=mono)
        self._open[instrument_id] = new
        out.append(self._row(instrument_id, new, closed=False))
        return out

    def forget(self, instrument_id: str) -> None:
        self._open.pop(instrument_id, None)

    def open_ids(self) -> set[str]:
        return set(self._open)

    def flush_open(self) -> list[dict[str, Any]]:
        """Текущие открытые интервалы (для остановки сервера): закрываются по последней отметке."""
        return [self._row(i, o, closed=True) for i, o in self._open.items()]
