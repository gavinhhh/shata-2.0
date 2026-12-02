"""Build all Shata 2.0 historical seed files through 2026-11-30.

Strategy: 20/25/30-day WLS rank-mean ensemble + 18% realized-vol target (20d, [20%, 100%]) + 5% rebalance deadband.
Generates:
  - outputs/etf-rotation-audit-20261115/market_data.json (extended to 2026-11-30)
  - etf-momentum-dashboard/data/history.csv
  - etf-momentum-dashboard/data/dual_history.csv
  - etf-momentum-dashboard/data/momentum_history.csv
  - etf-momentum-dashboard/data/dividend_trade_prices.csv
  - etf-momentum-dashboard/data/shadow_red_seed.csv (31 sessions ending 2026-11-30)
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import csv
import json
import math
import re
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
DASH_DATA = ROOT.parents[1] / "etf-momentum-dashboard" / "data"

SYMBOLS = ("sh518880", "sh513100", "sz159915", "sh510180", "sh510300", "sh000300", "sh513500", "sh510880")
ORIG_POOL = ("sh518880", "sh513100", "sz159915", "sh510180")
DIV_POOL = ("sh518880", "sh513100", "sz159915", "sh510880")
ALL_ETFS = ("sh518880", "sh513100", "sz159915", "sh510180", "sh510880")
INDEX = "sh000300"

OLD_END = "2026-11-13"
NEW_END = "2026-11-30"
FEE = 0.0002
WINDOWS = (20, 25, 30)
TARGET_VOL = 0.18
VOL_WINDOW = 20
MIN_WEIGHT = 0.20
MAX_WEIGHT = 1.00
DEADBAND = 0.05

SPLIT_RE = re.compile(r"<td>(\d{4}-\d\d-\d\d)</td>\s*<td>份额(?:折算|分拆|拆分|合并)</td>\s*<td>1:([\d.]+)</td>")
DIV_RE = re.compile(r"<td>\d{4}-\d\d-\d\d</td>\s*<td>(\d{4}-\d\d-\d\d)</td>\s*<td>每10份派现金([\d.]+)元</td>")


def http_get(url: str) -> str:
    for attempt in range(3):
        try:
            with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=18) as resp:
                return resp.read().decode("utf-8-sig")
        except OSError:
            if attempt == 2:
                raise


def fetch_tencent_recent(symbol: str):
    raw = json.loads(http_get(f"https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,2026-11-14,{NEW_END},100,"))
    assert raw["code"] == 0, symbol
    rows = raw["data"].get(symbol, {}).get("day", [])
    return symbol, [r[:6] for r in rows if OLD_END < r[0] <= NEW_END]


def fetch_sina_recent(symbol: str):
    body = http_get(
        "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20k=/CN_MarketDataService.getKLineData"
        f"?symbol={symbol}&scale=240&ma=no&datalen=60"
    )
    m = re.search(r"var k=\((\[.*\])\);", body, re.S)
    assert m, symbol
    rows = [[r["day"], str(r["open"]), str(r["close"]), str(r["high"]), str(r["low"]), str(r["volume"])]
            for r in json.loads(m[1]) if OLD_END < r["day"] <= NEW_END]
    return symbol, rows


def fetch_events(symbol: str):
    html = http_get(f"https://fundf10.eastmoney.com/fhsp_{symbol[2:]}.html")
    assert "分红送配" in html, symbol
    dividends = {d: float(a) / 10 for d, a in DIV_RE.findall(html)}
    splits = {d: float(a) for d, a in SPLIT_RE.findall(html)}
    return symbol, {"dividends": dividends, "splits": splits}


def fetch_nav_513100():
    body = http_get("https://fund.eastmoney.com/pingzhongdata/513100.js")
    return json.loads(re.search(r"Data_netWorthTrend\s*=\s*(\[.*?\]);", body, re.S)[1])


def extend_market_data():
    path = ROOT / "market_data.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    if raw["tencent"][INDEX][-1][0] >= NEW_END:
        print(f"[market_data] Already up to {raw['tencent'][INDEX][-1][0]}")
        return raw

    with ThreadPoolExecutor(max_workers=10) as pool:
        tx_new = dict(pool.map(fetch_tencent_recent, SYMBOLS))
        sn_new = dict(pool.map(fetch_sina_recent, SYMBOLS))
        ev_new = dict(pool.map(fetch_events, [s for s in SYMBOLS if s != INDEX]))
        nav_new = pool.submit(fetch_nav_513100).result()

    for s in SYMBOLS:
        tx_map = {r[0]: (float(r[1]), float(r[2])) for r in tx_new[s]}
        sn_map = {r[0]: (float(r[1]), float(r[2])) for r in sn_new[s]}
        assert set(tx_map) == set(sn_map), f"Date mismatch {s}"
        for d in tx_map:
            for a, b in zip(tx_map[d], sn_map[d]):
                assert abs(a - b) / max(a, b) < 1e-3, f"Price mismatch {s} {d}"
        seen_tx = {r[0] for r in raw["tencent"][s]}
        raw["tencent"][s].extend([r for r in tx_new[s] if r[0] not in seen_tx])
        seen_sn = {r[0] for r in raw["sina"][s]}
        raw["sina"][s].extend([r for r in sn_new[s] if r[0] not in seen_sn])

    for s, ev in ev_new.items():
        old_ev = raw["events"].setdefault(s, {"dividends": {}, "splits": {}})
        for kind in ("dividends", "splits"):
            for k, v in ev[kind].items():
                if k > OLD_END:
                    old_ev.setdefault(kind, {})[k] = v
    raw["nav_513100"] = nav_new
    path.write_text(json.dumps(raw, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[market_data] Extended cleanly to {NEW_END}")
    return raw


def wls_momentum(values):
    n = len(values)
    if n < 2 or any(v is None or v <= 0 for v in values):
        return None
    xs = range(n)
    ws = [1.0 + x / (n - 1) for x in xs]
    ys = [math.log(v) for v in values]
    wsum = sum(ws)
    xm = sum(w * x for w, x in zip(ws, xs)) / wsum
    ym = sum(w * y for w, y in zip(ws, ys)) / wsum
    xx = sum(w * (x - xm) ** 2 for w, x in zip(ws, xs))
    xy = sum(w * (x - xm) * (y - ym) for w, x, y in zip(ws, xs, ys))
    slope = xy / xx
    total = sum(w * (y - ym) ** 2 for w, y in zip(ws, ys))
    residual = sum(w * (y - ym - slope * (x - xm)) ** 2 for w, x, y in zip(ws, xs, ys))
    return math.expm1(252 * slope) * max(0.0, min(1.0, 1.0 - residual / total)) if total else 0.0


def realized_vol(values):
    """20-day annualized realized volatility from 21 adjusted closes."""
    if len(values) < VOL_WINDOW + 1 or any(v is None or v <= 0 for v in values):
        return None
    rets = [values[i] / values[i - 1] - 1.0 for i in range(1, len(values))]
    n = len(rets)
    mean = sum(rets) / n
    var = sum((r - mean) ** 2 for r in rets) / (n - 1)
    return math.sqrt(var * 252.0)


def target_weight_from_vol(vol):
    if vol is None or vol <= 0:
        return MAX_WEIGHT
    return max(MIN_WEIGHT, min(MAX_WEIGHT, TARGET_VOL / vol))


def rank_ensemble(scores_by_window, pool):
    """Compute 20/25/30 average rank (1=worst..4=best) and tie-break by mean score."""
    rank_sums = {s: 0.0 for s in pool}
    score_sums = {s: 0.0 for s in pool}
    valid_windows = 0
    for w, sc_map in scores_by_window.items():
        if all(sc_map.get(s) is not None for s in pool):
            valid_windows += 1
            ordered = sorted(pool, key=lambda s: sc_map[s])
            # Average ranks for ties
            i = 0
            while i < len(ordered):
                j = i
                while j + 1 < len(ordered) and sc_map[ordered[j + 1]] == sc_map[ordered[i]]:
                    j += 1
                avg_r = (i + 1 + j + 1) / 2.0
                for k in range(i, j + 1):
                    rank_sums[ordered[k]] += avg_r
                i = j + 1
            for s in pool:
                score_sums[s] += sc_map[s]
    if valid_windows == 0:
        return None, {s: 0.0 for s in pool}, {s: 0.0 for s in pool}
    rank_mean = {s: rank_sums[s] / valid_windows for s in pool}
    score_mean = {s: score_sums[s] / valid_windows for s in pool}
    best = max(pool, key=lambda s: (rank_mean[s], score_mean[s]))
    return best, rank_mean, score_mean


def step_portfolio(equity, held_sym, actual_w, applied_w, target_sym, raw_target_w,
                   prev_close, op, close, fee=FEE):
    """One-day Shata 2.0 execution with 5% deadband & self-financing rebalance."""
    need_switch = target_sym != held_sym
    need_resize = (not need_switch) and (abs(raw_target_w - applied_w) >= DEADBAND)
    want_trade = need_switch or need_resize

    # Check tradability
    can_trade = True
    if want_trade:
        if held_sym and op.get(held_sym) is None:
            can_trade = False
        if target_sym and op.get(target_sym) is None:
            can_trade = False

    trade = want_trade and can_trade
    blocked = want_trade and not can_trade
    cost = 0.0

    if trade:
        etf_open = equity * actual_w * (op[held_sym] / prev_close[held_sym]) if held_sym else 0.0
        cash_open = equity * (1.0 - actual_w)
        gross = etf_open + cash_open
        if need_switch:
            total = (gross - fee * etf_open) / (1.0 + fee * raw_target_w)
            cost = gross - total
        else:
            # Same ETF weight adjustment (fixed-point solve)
            total = gross
            for _ in range(12):
                traded = abs(total * raw_target_w - etf_open)
                total = gross - fee * traded
            cost = gross - total
        etf_close = total * raw_target_w * (close[target_sym] / op[target_sym])
        cash_close = total * (1.0 - raw_target_w)
        new_equity = etf_close + cash_close
        new_actual_w = etf_close / new_equity if new_equity > 0 else 0.0
        new_applied_w = raw_target_w
        new_held = target_sym
    else:
        etf_close = equity * actual_w * (close[held_sym] / prev_close[held_sym]) if held_sym else 0.0
        cash_close = equity * (1.0 - actual_w)
        new_equity = etf_close + cash_close
        new_actual_w = etf_close / new_equity if new_equity > 0 else 0.0
        new_applied_w = applied_w
        new_held = held_sym

    return new_equity, new_held, new_actual_w, new_applied_w, trade, blocked, cost


def build_bars_from_market_data(raw):
    days = [r[0] for r in raw["tencent"][INDEX]]
    op = {s: {} for s in ALL_ETFS}
    cl = {s: {} for s in ALL_ETFS}
    raw_op = {s: {} for s in ALL_ETFS}
    raw_cl = {s: {} for s in ALL_ETFS}
    for s in ALL_ETFS:
        rows = [r for r in raw["tencent"][s] if float(r[5]) > 0]
        dates_s = [r[0] for r in rows]
        opens = [float(r[1]) for r in rows]
        closes = [float(r[2]) for r in rows]
        e = raw["events"].get(s, {})
        factor = 1.0
        for i, d in enumerate(dates_s):
            if i > 0:
                prev_d, prev_c = dates_s[i - 1], closes[i - 1]
                before = prev_c
                for ex, val in sorted(e.get("splits", {}).items()):
                    if prev_d < ex <= d:
                        before = before / val
                for ex, val in sorted(e.get("dividends", {}).items()):
                    if prev_d < ex <= d:
                        before = before - val
                factor *= prev_c / before
            op[s][d] = opens[i] * factor
            cl[s][d] = closes[i] * factor
            raw_op[s][d] = opens[i]
            raw_cl[s][d] = closes[i]
    idx_close = {r[0]: float(r[2]) for r in raw["tencent"][INDEX]}
    return days, op, cl, raw_op, raw_cl, idx_close


def rebuild_all():
    raw = extend_market_data()
    days, adj_op, adj_cl, raw_op, raw_cl, idx_close = build_bars_from_market_data(raw)

    # 1. Load original history.csv to preserve 2013-01-04..2013-07-30 proxy prices, then extend to 2026-11-30
    with (DASH_DATA / "history.csv").open(encoding="utf-8", newline="") as f:
        orig_rows = list(csv.DictReader(f))

    # Build unified price series for ORIG_POOL from 2013-01-04 through 2026-11-30
    # Keep existing rows through OLD_END, append new rows from OLD_END+1..NEW_END
    base_rows = []
    for r in orig_rows:
        if r["date"] <= OLD_END:
            rec = {"date": r["date"], "000300": float(r["000300"])}
            for s in ORIG_POOL:
                rec[s + "_open"] = float(r[s + "_open"]) if r[s + "_open"] else None
                rec[s + "_close"] = float(r[s + "_close"]) if r[s + "_close"] else None
                rec[s + "_adj_open"] = float(r[s + "_adj_open"]) if r[s + "_adj_open"] else None
                rec[s + "_adj_close"] = float(r[s + "_adj_close"]) if r[s + "_adj_close"] else None
                rec[s + "_orig_score"] = float(r[s + "_score"])
            base_rows.append(rec)

    last_idx = idx_close[OLD_END]
    last_bench = base_rows[-1]["000300"]
    for d in days:
        if not (OLD_END < d <= NEW_END):
            continue
        prev = base_rows[-1]
        bench = last_bench * (idx_close[d] / last_idx)
        last_bench, last_idx = bench, idx_close[d]
        rec = {"date": d, "000300": bench}
        for s in ORIG_POOL:
            if d in raw_cl[s]:
                prev_raw_c = next(x[s + "_close"] for x in reversed(base_rows) if x[s + "_close"] is not None)
                prev_adj_c = prev[s + "_adj_close"]
                # No events between 2026-11-14 and 2026-11-30 (verified)
                rec[s + "_open"] = raw_op[s][d]
                rec[s + "_close"] = raw_cl[s][d]
                rec[s + "_adj_open"] = prev_adj_c * (raw_op[s][d] / prev_raw_c)
                rec[s + "_adj_close"] = prev_adj_c * (raw_cl[s][d] / prev_raw_c)
            else:
                rec[s + "_open"] = None
                rec[s + "_close"] = None
                rec[s + "_adj_open"] = None
                rec[s + "_adj_close"] = prev[s + "_adj_close"]
            rec[s + "_orig_score"] = None
        base_rows.append(rec)

    # Simulate Shata 2.0 on history.csv (2013-01-04..2026-11-30)
    out_hist = []
    equity, held, actual_w, applied_w, peak = 1.0, "", 0.0, 0.0, 1.0
    adj_series = {s: [] for s in ORIG_POOL}

    for i, rec in enumerate(base_rows):
        d = rec["date"]
        for s in ORIG_POOL:
            adj_series[s].append(rec[s + "_adj_close"])

        if i == 0:
            # First day uses original 2013-01-04 signal (sh510180, full weight 1.0)
            target_sym = "sh510180"
            raw_w = 1.0
            op_map = {s: rec[s + "_adj_open"] for s in ORIG_POOL}
            cl_map = {s: rec[s + "_adj_close"] for s in ORIG_POOL}
            prev_cl_map = {s: rec[s + "_adj_close"] for s in ORIG_POOL}
        else:
            prev_row = out_hist[-1]
            target_sym = prev_row["_next_target"]
            raw_w = prev_row["_next_raw_w"]
            op_map = {s: rec[s + "_adj_open"] for s in ORIG_POOL}
            cl_map = {s: rec[s + "_adj_close"] for s in ORIG_POOL}
            prev_cl_map = {s: base_rows[i - 1][s + "_adj_close"] for s in ORIG_POOL}

        prev_eq = equity
        old_held = held
        equity, held, actual_w, applied_w, trade, blocked, cost = step_portfolio(
            equity, held, actual_w, applied_w, target_sym, raw_w, prev_cl_map, op_map, cl_map
        )
        peak = max(peak, equity)

        # Compute end-of-day signals for next session
        sc_by_w = {}
        for w in WINDOWS:
            if i + 1 >= w:
                sc_by_w[w] = {s: wls_momentum(adj_series[s][-w:]) for s in ORIG_POOL}
        if sc_by_w:
            next_target, rank_mean, _ = rank_ensemble(sc_by_w, ORIG_POOL)
            sc25_map = sc_by_w.get(25) or {s: rec[s + "_orig_score"] for s in ORIG_POOL}
        else:
            sc25_map = {s: rec[s + "_orig_score"] for s in ORIG_POOL}
            next_target = max(ORIG_POOL, key=lambda s: sc25_map[s])
            _, rank_mean, _ = rank_ensemble({25: sc25_map}, ORIG_POOL)

        vol_map = {s: realized_vol(adj_series[s][-(VOL_WINDOW + 1):]) for s in ORIG_POOL}
        next_raw_w = target_weight_from_vol(vol_map[next_target])

        row_out = {
            "date": d,
            "rotation": equity,
            "000300": rec["000300"],
            "ret": equity / prev_eq - 1.0,
            "dd": equity / peak - 1.0,
            "old": old_held,
            "target": target_sym,
            "holding": held,
            "trade": trade,
            "blocked": blocked,
            "fee": cost,
            "weight": actual_w,
            "applied_weight": applied_w,
            "target_weight": next_raw_w,
            "target_vol": vol_map[next_target] if vol_map[next_target] is not None else "",
            "_next_target": next_target,
            "_next_raw_w": next_raw_w,
        }
        for s in ORIG_POOL:
            row_out[s + "_open"] = "" if rec[s + "_open"] is None else rec[s + "_open"]
            row_out[s + "_close"] = "" if rec[s + "_close"] is None else rec[s + "_close"]
            row_out[s + "_adj_open"] = "" if rec[s + "_adj_open"] is None else rec[s + "_adj_open"]
            row_out[s + "_adj_close"] = rec[s + "_adj_close"]
            row_out[s + "_score"] = sc25_map[s]
            row_out[s + "_rank"] = rank_mean[s]
        out_hist.append(row_out)

    hist_fields = [
        "date", "rotation", "000300", "ret", "dd", "old", "target", "holding", "trade", "blocked", "fee",
        "weight", "applied_weight", "target_weight", "target_vol",
    ]
    for s in ORIG_POOL:
        hist_fields.extend([s + "_open", s + "_close", s + "_adj_open", s + "_adj_close", s + "_score", s + "_rank"])

    with (DASH_DATA / "history.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=hist_fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(out_hist)
    print(f"[history.csv] {len(out_hist)} rows ({out_hist[0]['date']}..{out_hist[-1]['date']}), final NAV={out_hist[-1]['rotation']:.4f}, MDD={min(r['dd'] for r in out_hist)*100:.2f}%")

    # 2. Rebuild dual_history.csv, momentum_history.csv, dividend_trade_prices.csv, shadow_red_seed.csv
    # Common real-ETF series from first day where all 5 ETFs have 30 trading days of adjusted close
    ff_cl = {s: [] for s in ALL_ETFS}
    valid_cnt = {s: 0 for s in ALL_ETFS}
    dual_start_idx = None
    for idx_d, d in enumerate(days):
        for s in ALL_ETFS:
            if d in adj_cl[s]:
                ff_cl[s].append(adj_cl[s][d])
                valid_cnt[s] += 1
            else:
                ff_cl[s].append(ff_cl[s][-1] if ff_cl[s] else None)
        # Signal computed on day t-1 close -> first trading day is t
        if dual_start_idx is None and all(valid_cnt[s] >= max(WINDOWS) for s in ALL_ETFS):
            dual_start_idx = idx_d + 1

    print(f"[dual_history] Common 30-day start date: {days[dual_start_idx]}")

    # Precompute daily scores & vols for all 5 ETFs from dual_start_idx - 1 onward
    dual_rows = []
    mom_rows = []
    trade_prices = {}

    state_o = [1.0, "", 0.0, 0.0]  # equity, held, actual_w, applied_w
    state_d = [1.0, "", 0.0, 0.0]

    for idx_d in range(dual_start_idx, len(days)):
        d = days[idx_d]
        prev_d = days[idx_d - 1]
        # Yesterday's signals (for today's execution)
        prev_sc_w = {w: {s: wls_momentum(ff_cl[s][idx_d - w:idx_d]) for s in ALL_ETFS} for w in WINDOWS}
        prev_vol = {s: realized_vol(ff_cl[s][idx_d - VOL_WINDOW - 1:idx_d]) for s in ALL_ETFS}
        tgt_o, _, _ = rank_ensemble(prev_sc_w, ORIG_POOL)
        tgt_d, _, _ = rank_ensemble(prev_sc_w, DIV_POOL)
        raw_wo = target_weight_from_vol(prev_vol[tgt_o])
        raw_wd = target_weight_from_vol(prev_vol[tgt_d])

        prev_cl_map = {s: ff_cl[s][idx_d - 1] for s in ALL_ETFS}
        op_map = {s: adj_op[s].get(d) for s in ALL_ETFS}
        cl_map = {s: ff_cl[s][idx_d] for s in ALL_ETFS}

        old_d_held = state_d[1]
        eq_o, h_o, aw_o, apw_o, tr_o, _, _ = step_portfolio(*state_o, tgt_o, raw_wo, prev_cl_map, op_map, cl_map)
        eq_d, h_d, aw_d, apw_d, tr_d, _, _ = step_portfolio(*state_d, tgt_d, raw_wd, prev_cl_map, op_map, cl_map)
        state_o = [eq_o, h_o, aw_o, apw_o]
        state_d = [eq_d, h_d, aw_d, apw_d]

        if tr_d:
            for sym in {old_d_held, h_d} - {""}:
                trade_prices[(d, sym)] = (raw_op[sym][d], op_map[sym] / prev_cl_map[sym])

        asset_ret = cl_map[h_d] / prev_cl_map[h_d] - 1.0 if h_d else None
        dual_rows.append({
            "date": d,
            "original_nav": f"{eq_o:.12f}",
            "original_holding": h_o,
            "original_weight": f"{aw_o:.8f}",
            "original_applied_weight": f"{apw_o:.8f}",
            "dividend_nav": f"{eq_d:.12f}",
            "dividend_holding": h_d,
            "dividend_weight": f"{aw_d:.8f}",
            "dividend_applied_weight": f"{apw_d:.8f}",
            "dividend_asset_ret": f"{asset_ret:.12f}" if asset_ret is not None else "",
        })

        # Today's closing 25d WLS scores for momentum_history.csv
        today_sc25 = {s: wls_momentum(ff_cl[s][idx_d - 24:idx_d + 1]) for s in ALL_ETFS}
        mom_rows.append({"date": d, **{s: f"{today_sc25[s]:.12f}" for s in ALL_ETFS}})

    with (DASH_DATA / "dual_history.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=[
            "date", "original_nav", "original_holding", "original_weight", "original_applied_weight",
            "dividend_nav", "dividend_holding", "dividend_weight", "dividend_applied_weight", "dividend_asset_ret",
        ])
        w.writeheader()
        w.writerows(dual_rows)

    with (DASH_DATA / "momentum_history.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["date", *ALL_ETFS])
        w.writeheader()
        w.writerows(mom_rows)

    with (DASH_DATA / "dividend_trade_prices.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "symbol", "open", "overnight"])
        for (d, sym), (op_v, ov_v) in sorted(trade_prices.items()):
            w.writerow([d, sym, f"{op_v:.6f}", f"{ov_v:.12f}"])

    # 3. Rebuild shadow_red_seed.csv with 31 sessions ending 2026-11-30
    div_dates = days[-31:]
    base_adj = adj_cl["sh510880"][div_dates[0]]
    with (DASH_DATA / "shadow_red_seed.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "close", "adjusted"])
        for d in div_dates:
            w.writerow([d, f"{raw_cl['sh510880'][d]:.3f}", f"{adj_cl['sh510880'][d] / base_adj:.12f}"])

    # Print summary stats for dual_history
    for label, col in [("原版 2.0", "original_nav"), ("红利 2.0", "dividend_nav")]:
        navs = [float(r[col]) for r in dual_rows]
        pk, mdd = 1.0, 0.0
        for v in navs:
            pk = max(pk, v)
            mdd = min(mdd, v / pk - 1.0)
        print(f"[{label}] {len(dual_rows)} sessions ({dual_rows[0]['date']}..{dual_rows[-1]['date']}): final NAV={navs[-1]:.4f}, MDD={mdd*100:.2f}%")


if __name__ == "__main__":
    rebuild_all()
