"""Recompute P4 metrics and inspect data lineage using local historical cache files."""
from collections import Counter, deque
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import pickle

import numpy as np
from scipy.special import expit
from sklearn.metrics import average_precision_score

ROOT = Path(__file__).resolve().parents[1]
CACHE = Path(os.environ["GV_ANALYTICS_CACHE"])
HORIZONS = (5, 15, 30, 60)


def load(role):
    with (CACHE / f"p4_{role}.pkl").open("rb") as f:
        series = pickle.load(f)
    with np.load(CACHE / f"p4_raw_{role}.npz", allow_pickle=False) as f:
        raw = {n: f[n] for n in ("si", "origin", "gv_ok", "ytrue", "yhat", "se", "ynow",
                                 "first_up", "first_dn", "gv_warn30", "gv_prob30")}
    sid = raw["si"]
    spans = np.array([s["span_ref"] for s in series])
    spread = np.array([np.quantile(s["values"], .995) - np.quantile(s["values"], .005) for s in series])
    raw["valid"] = raw["gv_ok"] & (spans[sid] >= 0.05 * np.maximum(spread[sid], 1e-12)) & (spans[sid] >= 1e-6)
    raw["scale"] = spans[sid]
    raw["ds"] = np.array([s["dataset"] for s in series])[sid]
    raw["center"] = raw["yhat"][:, -1]
    raw["se"] = np.maximum(raw["se"][:, -1], 0.001 * raw["scale"][:, None])
    raw["error"] = np.abs(raw["ytrue"] - raw["center"])
    h = sha256()
    for s in series:
        h.update(s["series_id"].encode())
        h.update(np.asarray(s["values"], dtype=np.float64).tobytes())
    return series, raw, dict(series=len(series), origins=len(sid), scored=int(raw["valid"].sum()),
                             sha256=h.hexdigest(), counts=dict(Counter(s["dataset"] for s in series)),
                             labelled_anomaly_origins=int(sum(s["anomaly"][o] > 0.5 for s, o in
                                                             zip((series[i] for i in sid), raw["origin"]))))


def multiplier(raw, h, scores, q):
    out = np.empty(len(scores))
    for sid in np.unique(raw["si"]):
        order = np.flatnonzero(raw["si"] == sid)
        queue = deque()
        logq = math.log(q)
        for i in order:
            while queue and queue[0][0] <= raw["origin"][i]:
                _, past, bound = queue.popleft()
                logq += .05 * ((scores[past] > bound) - .05)
            bound = out[i] = math.exp(logq)
            queue.append((raw["origin"][i] + h, i, bound))
    return out


def metrics(raw, j, q, mask):
    halfwidth = q * raw["se"][:, j]
    error, scale = raw["error"][:, j], raw["scale"]
    hit = error <= halfwidth
    width = 2 * halfwidth / scale
    winkler = width + 40 * np.maximum(error - halfwidth, 0) / scale
    return dict(n=int(mask.sum()), covered=int(hit[mask].sum()), coverage_pct=float(hit[mask].mean()*100),
                width_pct=float(width[mask].mean()*100), winkler_pct=float(winkler[mask].mean()*100),
                by_dataset={s: float(hit[mask & (raw["ds"] == s)].mean() * 100)
                            for s in np.unique(raw["ds"][mask])})


def crossing_inputs(raw, series):
    valid = raw["valid"].copy()
    for i, s in enumerate(series):
        own = raw["si"] == i
        valid[own] &= (raw["ynow"][own] > s["thresholds"]["l_warn"]) & (raw["ynow"][own] < s["thresholds"]["h_warn"])
    event = ((raw["first_up"] > 0) & (raw["first_up"] <= 30)) | ((raw["first_dn"] > 0) & (raw["first_dn"] <= 30))
    return valid, event


def crossing(raw, series):
    valid, event = crossing_inputs(raw, series)
    alarm = raw["gv_warn30"]
    tp, fp, fn, tn = [int((valid & a & b).sum()) for a, b in
                      ((alarm, event), (alarm, ~event), (~alarm, event), (~alarm, ~event))]
    return dict(confusion=[tp, fp, fn, tn], recall=tp/(tp+fn), precision=tp/(tp+fp), fpr=fp/(fp+tn))


def baselines(raw, series):
    used = raw["valid"]
    errors = abs(raw["ytrue"][:,None,:] - raw["yhat"])[used]
    normalized = 100 * (errors/raw["scale"][used,None,None]).mean(axis=0)
    buckets = raw["si"][used]
    series_err = np.array([errors[buckets == j].mean(axis=0) for j in np.unique(buckets)])
    base = series_err[:,0,:]
    names = ("naive","ses","holt_damped","kalman_llt","gv")
    rel = {}
    for k, name in enumerate(names):
        x = series_err[:,k,:]
        rel[name] = [float(np.exp(np.log(x[m,j]/base[m,j]).mean()))
                     for j in range(len(HORIZONS))
                     for m in ((x[:,j] > 1e-12) & (base[:,j] > 1e-12),)]
    params_file = ROOT / "research/reports/next_generation/mathematical/runs/P4_FROZEN_PARAMS.json"
    p = json.loads(params_file.read_bytes())["logit"]
    with np.load(CACHE / "p4_raw_holdout.npz",allow_pickle=False) as f:
        features = [f[k][:,1] for k in ("feat_up","feat_dn")]
    means, scales, coef, intercept = [np.array(p[k]) for k in ("mean","scale","coef","intercept")]
    up, dn = [expit((np.nan_to_num(np.clip(a,-1000,1000))-means)/scales @ coef[0]+intercept[0])
              for a in features]
    combined = 1 - (1-up) * (1-dn)
    valid, event = crossing_inputs(raw, series)
    avg_prec = {name: float(average_precision_score(event[valid],prob[valid]))
                for name,prob in (("gv",raw["gv_prob30"]), ("frozen_logit",combined))}
    return dict(nmae_pct=dict(zip(names, normalized.tolist())), geo_rel_mae_vs_persistence=rel,
                h30_average_precision=avg_prec)


def group_overlap(dev, holdout):
    dev_skab = {s["series_id"].split(":")[1] for s in dev if s["dataset"] == "SKAB"}
    hold_skab = {s["series_id"].split(":")[0] for s in holdout if s["dataset"] == "SKAB"}
    aliases = {"v1":"valve1", "v2":"valve2", "oth":"other"}
    dev_skab = {"_".join(("skab", aliases.get(parts[1], parts[1]), parts[2])) for parts in
                (s.split("_") for s in dev_skab)}
    return dict(skab_shared_file_ids=sorted(dev_skab & hold_skab), shared_count=len(dev_skab & hold_skab),
                holdout_files=len(hold_skab))


def block_sensitivity(raw, series, j, q):
    """Paired bootstrap within observed sources. Blocks include simultaneous channels."""
    def key(s):
        unit = s["series_id"].split(":")[0]
        if s["dataset"] == "Hydraulic":
            return "hydraulic_single_campaign"
        return unit
    keys = np.array([key(s) for s in series])[raw["si"]]
    good = raw["valid"]
    scores = []
    for band in (1.959964, q):
        hw = band * raw["se"][:, j]
        e = raw["error"][:, j]
        scores.extend(((e <= hw).astype(float), (2*hw + 40*np.maximum(e-hw,0))/raw["scale"]))
    scores = np.array([np.ones(len(good)), *scores]).T
    rng = np.random.default_rng(9074 + j)
    sample_totals = np.zeros((3000, scores.shape[1]))
    sizes = {}
    for ds in np.unique(raw["ds"]):
        m = good & (raw["ds"] == ds)
        blocks = np.unique(keys[m])
        block_values = np.array([scores[m & (keys == b)].sum(axis=0) for b in blocks])
        sizes[ds] = len(blocks)
        sample_totals += block_values[rng.integers(len(blocks), size=(3000,len(blocks)))].sum(axis=1)
    _, bc, bw, ac, aw = sample_totals.T
    return dict(clusters=sizes, coverage_increase_pp=np.quantile((ac-bc)/sample_totals[:,0]*100,[.025,.975]).tolist(),
                winkler_change_pct=np.quantile((aw/bw-1)*100,[.025,.975]).tolist())


def main():
    dev, d, d_info = load("dev")
    _, _, c_info = load("calib")
    hold, r, r_info = load("holdout")
    official, of, of_info = load("holdout_official")
    output = dict(splits=dict(dev=d_info, calib=c_info, holdout=r_info, holdout_official=of_info),
                  crossing=dict(holdout=crossing(r, hold), holdout_official=crossing(of, official)),
                  split_units=group_overlap(dev, hold))
    output["metropt_holdout_annotated_points"] = int(sum(np.count_nonzero(s["anomaly"]) for s in hold
                                                         if s["dataset"] == "MetroPT3"))
    output["official_predictions_before_scale_prefix_end"] = int(sum(o < int(len(official[i]["values"])*.25)
                                                                        for i, o in zip(of["si"], of["origin"])))
    output["baselines"] = baselines(r, hold)
    output["pi"] = {}
    for j, h in enumerate(HORIZONS):
        scores = d["error"][d["valid"], j] / d["se"][d["valid"], j]
        n = len(scores)
        prior = float(np.quantile(scores, min(1.0, math.ceil((n + 1) * .95) / n)))
        online = multiplier(r, h, r["error"][:, j] / r["se"][:, j], prior)
        one = metrics(r, j, 1.959964, r["valid"])
        two = metrics(r, j, online, r["valid"])
        output["pi"][f"H{h}"] = dict(prior_q=prior, param=one, online=two,
                                     width_change_pct=(two["width_pct"]/one["width_pct"] - 1)*100,
                                     winkler_change_pct=(two["winkler_pct"]/one["winkler_pct"] - 1)*100,
                                     paired_cluster_sensitivity=block_sensitivity(r,hold,j,online))
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
