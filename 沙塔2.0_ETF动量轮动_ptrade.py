# -*- coding: utf-8 -*-
"""
沙塔2.0 · 四资产 ETF 动量轮动策略（PTrade 严格规范版）
================================================================================
核心策略逻辑：
  1. 资产池（支持一键切换）：
     - 红利版（默认）：黄金ETF(518880.SS)、纳指ETF(513100.SS)、创业板ETF(159915.SZ)、红利ETF(510880.SS)
     - 上证180原版  ：将红利ETF替换为 上证180ETF(510180.SS)
  2. 20/25/30 日多窗口加权动量排名均值（盘前基于截至昨日收盘前复权价计算，杜绝未来函数）：
     - 对每个窗口 n ∈ (20, 25, 30)，线性递增权重 w_i = 1 + i/(n-1) 做对数价格 WLS 回归：
       Score_n = (exp(252 * slope) - 1) * R^2
     - 分别在 4 只 ETF 内按得分升序排名（1~4分，同分取均排），取三窗口平均排名第 1 名；
       若平均排名相同，按三窗口原始得分均值打破平局。
  3. 18% 波动率目标控仓：
     - 目标仓位 = clip(18% / 目标ETF近20日年化已实现波动率, 20%, 100%)
     - 剩余仓位停泊至短融ETF(511360.SS)或保留现金。
  4. 5% 调仓死区：
     - 换标：次日开盘先卖旧仓，再按目标仓位买新仓；
     - 未换标：仅当 |目标仓位 - 上次执行仓位| >= 5% 时才加减仓，否则保持不动。
  5. 实盘风控保护：
     - 涨跌停/停牌检测；
     - 纳指ETF(513100.SS)买入前若快照含有效 IOPV 且溢价 >= 3.0% 自动拦截（不降级买第2名）；
     - 可选 15% 账户回撤止线（默认关闭以对齐历史回测，实盘试验可设 ENABLE_DD_STOP = True）。

兼容说明：
  - 推荐使用 PTrade「分钟回测」或「实盘/模拟交易」运行（09:26打印计划、09:31先卖、09:32后买并停泊闲钱）；
  - 亦内置日线回测兜底（handle_data 检测当日未执行时自动按开盘撮合），回测/实盘一套代码无缝运行。
================================================================================
"""

import math
from datetime import datetime
import numpy as np
import pandas as pd

# ==============================================================================
# 一、 核心策略参数（集中配置）
# ==============================================================================
POOL_MODE = 'dividend'        # 'dividend'=红利版(510880.SS) | 'original'=上证180原版(510180.SS)
BENCH_CODE = '000300.SS'      # 业绩比较基准：沪深300

# 沙塔2.0 核心信号与仓位参数
WINDOWS = (20, 25, 30)        # 多窗口加权动量周期（交易日）
VOL_WINDOW = 20               # 已实现波动率统计窗口（交易日）
TARGET_VOL = 0.18             # 年化目标波动率（18%；极度稳健可设为 0.15）
MIN_WEIGHT = 0.20             # 单次持仓仓位下限（20%）
MAX_WEIGHT = 1.00             # 单次持仓仓位上限（100%）
DEADBAND = 0.05               # 同标的调仓死区（5%）

# 闲置资金管理与交易过滤
SAFE_ETF = '511360.SS'        # 闲置现金停泊标的（短融ETF）；设为 None 则保留现金
NASDAQ_CODE = '513100.SS'     # 纳指ETF代码（用于3%溢价拦截）
NASDAQ_PREMIUM_CAP = 0.03     # 纳指买入溢价上限 3.0%（仅在快照提供有效 IOPV 时生效）
MIN_TRADE_VAL = 2000.0        # 单笔最小交易金额（元），避免碎单
CASH_BUFFER = 0.005           # 买入预留 0.5% 现金缓冲，防滑点与手续费不足
IGNORE_CODES = []             # 不纳入策略管理的原有手工持仓白名单

# 可选账户级风控（历史回测默认 False；50万实盘试验可设为 True）
ENABLE_DD_STOP = False        # 是否启用 15% 收盘回撤止线
STOP_DD_LIMIT = 0.15          # 止线回撤阈值（15%）

# 交易时点（分钟回测 / 实盘生效）
PLAN_TIME = '09:26'           # 集合竞价后打印当日信号与计划
SELL_TIME = '09:31'           # 先卖旧仓 / 减仓 / 卖短融腾资金
BUY_TIME = '09:32'            # 后买新仓 / 加仓 / 闲置资金买短融ETF


def _get_pool():
    fourth = '510880.SS' if POOL_MODE == 'dividend' else '510180.SS'
    return ['518880.SS', '513100.SS', '159915.SZ', fourth]


# ==============================================================================
# 二、 PTrade 生命周期入口
# ==============================================================================
def initialize(context):
    set_benchmark(BENCH_CODE)
    # 设置 ETF 交易费用（单边万二，免印花税；仅回测生效）
    try:
        set_commission(commission_ratio=0.0002, min_commission=5.0, type='ETF')
    except Exception:
        try:
            set_commission(commission_ratio=0.0002, min_commission=5.0, type='STOCK')
        except Exception:
            pass
    try:
        set_fixed_slippage(0.001)  # 回测滑点 0.1%（实盘自动忽略）
    except Exception:
        pass

    g.pool = _get_pool()
    g.applied_weight = 0.0     # 上次实际执行的目标仓位（用于 5% 死区判定）
    g.peak_nav = 0.0           # 账户净值历史峰值（用于 15% 止线监测）
    g.stopped = False          # 是否已触发 15% 止线

    # 每日盘前生成的计划状态
    g.today_str = ''
    g.plan_target = None       # 今日目标 ETF 代码
    g.plan_raw_weight = 0.0    # 今日按 18% 波动率算出的原始目标仓位
    g.plan_vol20 = None        # 目标 ETF 近 20 日年化波动率
    g.plan_action = 'hold'     # 'switch' / 'resize' / 'hold' / 'stop_exit'
    g.plan_ranks = []          # 排名明细（用于日志）
    g.sell_done = False
    g.buy_done = False

    _register_daily(context, on_pre_open_plan, PLAN_TIME)
    _register_daily(context, on_sell_phase, SELL_TIME)
    _register_daily(context, on_buy_phase, BUY_TIME)

    _log('info', '沙塔2.0初始化完成 | 模式=%s | 标的池=%s | 窗口=%s | 目标波动=%.0f%% | 死区=%.0f%% | 闲钱=%s'
         % (POOL_MODE, ','.join(g.pool), str(WINDOWS), TARGET_VOL * 100, DEADBAND * 100, str(SAFE_ETF)))


def before_trading_start(context, data):
    """
    每日盘前运行：
      严格使用截至昨日收盘的前复权价格计算 20/25/30 日排名均值与 20 日波动率，
      结合当前真实持仓与 5% 死区，生成今日执行计划。
    """
    g.today_str = _today(context)
    g.plan_target = None
    g.plan_raw_weight = 0.0
    g.plan_vol20 = None
    g.plan_action = 'hold'
    g.plan_ranks = []
    g.sell_done = False
    g.buy_done = False

    # 1. 检查是否已触发 15% 止线
    held_sym, held_val, total_val = _get_active_holding(context)
    if g.peak_nav <= 0 and total_val > 0:
        g.peak_nav = total_val
    if ENABLE_DD_STOP and g.stopped:
        g.plan_action = 'stop_exit' if held_sym else 'hold'
        _log('warn', '[%s] 账户已触发 %.0f%% 止线，今日仅执行退出或保持空仓' % (g.today_str, STOP_DD_LIMIT * 100))
        return

    # 2. 若重启时已有持仓但 g.applied_weight 为 0，按当前实际市值占比自动同步
    if held_sym and g.applied_weight <= 0 and total_val > 0:
        g.applied_weight = max(MIN_WEIGHT, min(MAX_WEIGHT, held_val / total_val))
        _log('info', '[重启同步] 检测到已有持仓 %s，自动同步上次执行仓位=%.1f%%'
             % (held_sym, g.applied_weight * 100.0))
    elif not held_sym:
        g.applied_weight = 0.0

    # 3. 拉取截至昨日收盘的前复权日线（include=False 严防未来函数）
    need_bars = max(max(WINDOWS), VOL_WINDOW + 1) + 5
    closes_map = _fetch_history_closes(g.pool, need_bars)

    # 校验所有 4 只 ETF 数据长度是否满足 30 日窗口
    for code in g.pool:
        arr = closes_map.get(code)
        if arr is None or len(arr) < max(WINDOWS):
            _log('warn', '[%s] %s 历史收盘不足 %d 日（当前 %d 日），今日暂停调仓'
                 % (g.today_str, code, max(WINDOWS), 0 if arr is None else len(arr)))
            return

    # 4. 计算 20/25/30 日加权动量得分与横截面排名均值
    scores_by_w = {}
    for w in WINDOWS:
        scores_by_w[w] = {code: _wls_momentum(closes_map[code][-w:]) for code in g.pool}

    best_code, rank_mean, score_mean = _rank_ensemble(scores_by_w, g.pool)
    vols = {code: _realized_vol(closes_map[code][-(VOL_WINDOW + 1):]) for code in g.pool}
    raw_w = _target_weight_from_vol(vols[best_code])

    g.plan_target = best_code
    g.plan_raw_weight = raw_w
    g.plan_vol20 = vols[best_code]
    g.plan_ranks = sorted(
        [(c, rank_mean[c], scores_by_w[25][c], vols[c], _target_weight_from_vol(vols[c])) for c in g.pool],
        key=lambda x: (x[1], score_mean[x[0]]),
        reverse=True,
    )

    # 5. 判定今日动作：换标 / 5% 死区外调仓 / 死区内观望
    if best_code != held_sym:
        g.plan_action = 'switch'
    elif abs(raw_w - g.applied_weight) >= DEADBAND:
        g.plan_action = 'resize'
    else:
        g.plan_action = 'hold'


def on_pre_open_plan(context):
    """每日 09:26 集合竞价结束后打印清晰执行计划"""
    if not g.plan_ranks and g.plan_action != 'stop_exit':
        return
    held_sym, held_val, total_val = _get_active_holding(context)
    cur_w = (held_val / total_val) if total_val > 0 else 0.0

    action_cn = {
        'switch': '换仓（先卖后买）',
        'resize': '同标调仓（仓位偏离>=5%）',
        'hold': '5%死区内，保持原仓不动',
        'stop_exit': '已触发止线，清仓退出',
    }.get(g.plan_action, g.plan_action)

    _log('info', '========== [%s 09:26 沙塔2.0 早盘计划] ==========' % g.today_str)
    _log('info', '总资产=%.0f元 | 当前持仓=%s(%.1f%%, 基准仓=%.1f%%) | 今日动作=%s'
         % (total_val, held_sym or '空仓', cur_w * 100, g.applied_weight * 100, action_cn))
    if g.plan_target:
        vol_s = '%.1f%%' % (g.plan_vol20 * 100) if g.plan_vol20 else 'N/A'
        _log('info', '目标冠军=%s | 20日波动=%s | 目标仓位=%.1f%%'
             % (g.plan_target, vol_s, g.plan_raw_weight * 100))
        for idx, (c, rk, sc25, v20, tw) in enumerate(g.plan_ranks, 1):
            v_str = '%.1f%%' % (v20 * 100) if v20 else 'N/A'
            _log('info', '  %d) %s | 均排=%.2f | 25日动量=%+.1f%% | 波动=%s | 建议仓=%.0f%%'
                 % (idx, c, rk, sc25 * 100, v_str, tw * 100))
    _log('info', '==================================================')


def on_sell_phase(context):
    """每日 09:31 执行卖出阶段：先卖旧仓 / 减仓 / 卖出短融ETF腾挪资金"""
    if g.sell_done:
        return
    g.sell_done = True

    held_sym, held_val, total_val = _get_active_holding(context)
    if total_val <= 0:
        return

    # 情形 A：触发止线，清仓退出
    if g.plan_action == 'stop_exit':
        if held_sym and not _is_limit_down_now(held_sym):
            if _order_target(held_sym, 0):
                g.applied_weight = 0.0
                _log('warn', '[止线清仓] 卖出 %s 全部持仓' % held_sym)
        return

    if g.plan_action == 'hold' or not g.plan_target:
        return

    # 情形 B：换仓 —— 检查新旧两腿可交易性，先卖旧仓，并视需卖短融ETF
    if g.plan_action == 'switch':
        if held_sym and _is_limit_down_now(held_sym):
            _log('warn', '[换仓受阻] 旧仓 %s 跌停，今日保留原仓' % held_sym)
            g.plan_action = 'hold'
            return
        if _is_limit_up_now(g.plan_target):
            _log('warn', '[换仓受阻] 目标 %s 涨停，今日保留原仓' % g.plan_target)
            g.plan_action = 'hold'
            return
        if g.plan_target == NASDAQ_CODE and _is_nasdaq_over_premium():
            _log('warn', '[溢价拦截] %s 实时溢价 >= %.1f%%，今日跳过换仓'
                 % (NASDAQ_CODE, NASDAQ_PREMIUM_CAP * 100))
            g.plan_action = 'hold'
            return

        if held_sym:
            if _order_target(held_sym, 0):
                _log('info', '[换仓-卖旧] 卖出 %s 全部份额' % held_sym)
        # 若持有短融ETF且买入新仓需要更多现金，先卖出多余短融
        _release_safe_etf_if_needed(context, total_val * g.plan_raw_weight)
        return

    # 情形 C：同标调仓（仓位偏离 >= 5%）
    if g.plan_action == 'resize':
        target_val = total_val * g.plan_raw_weight
        diff_val = target_val - held_val
        if diff_val < -MIN_TRADE_VAL:
            # 减仓
            if _is_limit_down_now(held_sym):
                _log('warn', '[减仓受阻] %s 跌停，暂缓减仓' % held_sym)
                g.plan_action = 'hold'
                return
            px = _get_current_price(held_sym)
            if px and px > 0:
                target_shares = int(target_val / px / 100.0) * 100
                cur_shares = _get_pos_shares(context, held_sym)
                if cur_shares - target_shares >= 100:
                    if _order_target(held_sym, target_shares):
                        g.applied_weight = g.plan_raw_weight
                        _log('info', '[控仓-减仓] %s 减至 %d 股 (目标仓位 %.1f%%)'
                             % (held_sym, target_shares, g.plan_raw_weight * 100))
        elif diff_val > MIN_TRADE_VAL:
            # 加仓前先确保现金充足（必要时卖短融ETF）
            _release_safe_etf_if_needed(context, diff_val)


def on_buy_phase(context):
    """每日 09:32 执行买入阶段：买新仓 / 加仓，并将剩余闲置现金停泊至短融ETF"""
    if g.buy_done:
        return
    g.buy_done = True

    if ENABLE_DD_STOP and g.stopped:
        return

    held_sym, held_val, total_val = _get_active_holding(context)
    if total_val <= 0:
        return

    # 1. 换仓买入或同标加仓
    if g.plan_action in ('switch', 'resize') and g.plan_target:
        target = g.plan_target
        target_val = total_val * g.plan_raw_weight
        cur_shares = _get_pos_shares(context, target)
        px = _get_current_price(target)

        need_buy = (g.plan_action == 'switch') or (target_val - held_val > MIN_TRADE_VAL)
        if need_buy and px and px > 0:
            if _is_limit_up_now(target):
                _log('warn', '[买入受阻] %s 涨停，跳过买入' % target)
            elif target == NASDAQ_CODE and _is_nasdaq_over_premium():
                _log('warn', '[溢价拦截] %s 实时溢价 >= %.1f%%，跳过买入'
                     % (NASDAQ_CODE, NASDAQ_PREMIUM_CAP * 100))
            else:
                avail_cash = float(context.portfolio.cash) * (1.0 - CASH_BUFFER)
                if g.plan_action == 'switch':
                    buy_budget = min(target_val, avail_cash)
                    target_shares = int(buy_budget / px / 100.0) * 100
                else:
                    add_budget = min(target_val - held_val, avail_cash)
                    add_shares = int(add_budget / px / 100.0) * 100
                    target_shares = cur_shares + max(0, add_shares)

                if target_shares > cur_shares and (target_shares - cur_shares) * px >= MIN_TRADE_VAL:
                    if _order_target(target, target_shares):
                        g.applied_weight = g.plan_raw_weight
                        _log('info', '[%s-买入] %s -> %d 股 @ %.3f (目标仓位 %.1f%%)'
                             % ('换仓' if g.plan_action == 'switch' else '控仓',
                                target, target_shares, px, g.plan_raw_weight * 100))

    # 2. 将闲置现金停泊至短融ETF（SAFE_ETF）
    _park_idle_cash(context)


def handle_data(context, data):
    """
    兜底入口：
      - 分钟回测 / 实盘模式下，09:31 与 09:32 由 run_daily 精确触发，此处直接跳过；
      - 若在 PTrade「日线回测」模式下 run_daily 未触发，则由本函数按先卖后买自动执行。
    """
    if not g.sell_done:
        on_sell_phase(context)
    if not g.buy_done:
        on_buy_phase(context)


def after_trading_end(context, data):
    """收盘后更新净值峰值、回撤与可选 15% 止线状态"""
    total_val = float(context.portfolio.portfolio_value)
    if total_val <= 0:
        return
    if total_val > g.peak_nav:
        g.peak_nav = total_val
    dd = total_val / g.peak_nav - 1.0 if g.peak_nav > 0 else 0.0
    if ENABLE_DD_STOP and (not g.stopped) and dd <= -STOP_DD_LIMIT:
        g.stopped = True
        _log('warn', '[%s 触发止线] 收盘回撤 %.2f%% <= -%.0f%%，下一交易日将清仓退出'
             % (g.today_str, dd * 100, STOP_DD_LIMIT * 100))


# ==============================================================================
# 三、 沙塔2.0 核心数学计算（纯数值，无未来函数）
# ==============================================================================
def _wls_momentum(values):
    """线性递增权重的对数价格 WLS 回归动量：(exp(252*slope)-1) * R^2"""
    arr = np.asarray(values, dtype=float)
    n = len(arr)
    if n < 2 or np.any(~np.isfinite(arr)) or np.any(arr <= 0):
        return -1e9
    x = np.arange(n, dtype=float)
    w = np.linspace(1.0, 2.0, n)
    y = np.log(arr)
    xm = np.average(x, weights=w)
    ym = np.average(y, weights=w)
    dx = x - xm
    dy = y - ym
    xx = float(np.dot(w, dx * dx))
    if xx <= 1e-20:
        return 0.0
    slope = float(np.dot(w, dx * dy)) / xx
    tot = float(np.dot(w, dy * dy))
    if tot <= 1e-20:
        return 0.0
    r2 = max(0.0, min(1.0, (slope * slope * xx) / tot))
    return float(math.expm1(252.0 * slope) * r2)


def _realized_vol(values):
    """近 20 个交易日年化已实现波动率（输入 21 个前复权收盘价）"""
    arr = np.asarray(values, dtype=float)
    if len(arr) < VOL_WINDOW + 1 or np.any(~np.isfinite(arr)) or np.any(arr <= 0):
        return None
    tail = arr[-(VOL_WINDOW + 1):]
    rets = tail[1:] / tail[:-1] - 1.0
    return float(np.std(rets, ddof=1) * math.sqrt(252.0))


def _target_weight_from_vol(vol):
    if vol is None or vol <= 0 or not math.isfinite(vol):
        return MAX_WEIGHT
    return max(MIN_WEIGHT, min(MAX_WEIGHT, TARGET_VOL / vol))


def _rank_ensemble(scores_by_window, pool):
    """计算 20/25/30 三窗口横截面平均排名（1=最弱..4=最强），平局按得分均值打破"""
    rank_sums = {c: 0.0 for c in pool}
    score_sums = {c: 0.0 for c in pool}
    n_win = float(len(scores_by_window))
    for sc_map in scores_by_window.values():
        ordered = sorted(pool, key=lambda c: sc_map[c])
        i = 0
        while i < len(ordered):
            j = i
            while j + 1 < len(ordered) and sc_map[ordered[j + 1]] == sc_map[ordered[i]]:
                j += 1
            avg_r = (i + 1 + j + 1) / 2.0
            for k in range(i, j + 1):
                rank_sums[ordered[k]] += avg_r
            i = j + 1
        for c in pool:
            score_sums[c] += sc_map[c]
    rank_mean = {c: rank_sums[c] / n_win for c in pool}
    score_mean = {c: score_sums[c] / n_win for c in pool}
    best = max(pool, key=lambda c: (rank_mean[c], score_mean[c]))
    return best, rank_mean, score_mean


# ==============================================================================
# 四、 闲置资金管理与 PTrade API 兼容封装
# ==============================================================================
def _release_safe_etf_if_needed(context, required_cash):
    """若当前可用资金不足 required_cash 且持有 SAFE_ETF，先卖出对应份额腾挪资金"""
    if not SAFE_ETF:
        return
    avail = float(context.portfolio.cash)
    shortfall = required_cash * (1.0 + CASH_BUFFER) - avail
    if shortfall <= 0:
        return
    safe_shares = _get_pos_shares(context, SAFE_ETF)
    if safe_shares < 100:
        return
    px = _get_current_price(SAFE_ETF)
    if not px or px <= 0:
        return
    sell_shares = int(math.ceil(shortfall / px / 100.0)) * 100
    target_shares = max(0, safe_shares - sell_shares)
    if _order_target(SAFE_ETF, target_shares):
        _log('info', '[闲钱腾挪] 卖出 %s %d 股以备建仓' % (SAFE_ETF, safe_shares - target_shares))


def _park_idle_cash(context):
    """将剩余闲置现金停泊至短融ETF（SAFE_ETF）"""
    if not SAFE_ETF:
        return
    avail = float(context.portfolio.cash) * (1.0 - CASH_BUFFER)
    if avail < MIN_TRADE_VAL:
        return
    px = _get_current_price(SAFE_ETF)
    if not px or px <= 0 or _is_limit_up_now(SAFE_ETF):
        return
    add_shares = int(avail / px / 100.0) * 100
    if add_shares < 100 or add_shares * px < MIN_TRADE_VAL:
        return
    cur_shares = _get_pos_shares(context, SAFE_ETF)
    if _order_target(SAFE_ETF, cur_shares + add_shares):
        _log('info', '[闲钱停泊] 买入 %s %d 股 (约 %.0f 元)' % (SAFE_ETF, add_shares, add_shares * px))


def _fetch_history_closes(codes, count):
    """兼容 PTrade 各版本 get_history 返回格式，严格使用 include=False 取截至昨日收盘"""
    result = {}
    for code in codes:
        try:
            df = get_history(count, '1d', field=['close'], security_list=[code], fq='pre', include=False)
            if isinstance(df, pd.DataFrame) and len(df) > 0:
                if 'close' in df.columns:
                    vals = df['close'].dropna().values.astype(float)
                elif code in df.columns:
                    vals = df[code].dropna().values.astype(float)
                else:
                    vals = df.iloc[:, 0].dropna().values.astype(float)
                if len(vals) > 0:
                    result[code] = vals
            elif isinstance(df, dict) and code in df and len(df[code]) > 0:
                sub = df[code]
                vals = sub['close'].dropna().values.astype(float) if 'close' in sub else np.asarray(sub, dtype=float)
                if len(vals) > 0:
                    result[code] = vals
        except Exception as e:
            _log('warn', 'get_history 异常 %s: %s' % (code, e))
    return result


def _get_active_holding(context):
    """返回策略池内当前主仓 (code, market_value, portfolio_value)"""
    total_val = float(context.portfolio.portfolio_value)
    ignore = set(IGNORE_CODES) if IGNORE_CODES else set()
    best_code, best_val = '', 0.0
    for code in g.pool:
        if code in ignore:
            continue
        pos = context.portfolio.positions.get(code)
        if pos is None:
            continue
        sh = _amount(pos)
        if sh <= 0:
            continue
        mv = _pos_market_value(pos, code, sh)
        if mv > best_val:
            best_code, best_val = code, mv
    return best_code, best_val, total_val


def _pos_market_value(pos, code, shares):
    for attr in ('market_value', 'value'):
        try:
            v = getattr(pos, attr)
            if v is not None and float(v) > 0:
                return float(v)
        except Exception:
            continue
    px = _get_current_price(code)
    return shares * px if (px and px > 0) else 0.0


def _get_pos_shares(context, code):
    pos = context.portfolio.positions.get(code)
    return _amount(pos) if pos is not None else 0


def _amount(p):
    for attr in ('amount', 'enable_amount', 'quantity'):
        try:
            v = getattr(p, attr)
            if v is not None:
                return int(v)
        except Exception:
            continue
    return 0


def _get_current_price(code):
    try:
        snap = get_snapshot(code)
        if isinstance(snap, dict):
            d = snap.get(code, snap)
            for k in ('last_px', 'open_px', 'close', 'price'):
                if k in d and d[k] and float(d[k]) > 0:
                    return float(d[k])
    except Exception:
        pass
    try:
        df = get_history(1, '1d', field=['close'], security_list=[code], fq='pre', include=True)
        if isinstance(df, pd.DataFrame) and len(df) > 0:
            return float(df['close'].iloc[-1])
        if isinstance(df, dict) and code in df and len(df[code]) > 0:
            return float(df[code]['close'].iloc[-1])
    except Exception:
        pass
    return None


def _is_nasdaq_over_premium():
    """检查纳指ETF实时溢价是否 >= 3.0%（若快照无 IOPV 字段则返回 False，不误拦截回测）"""
    try:
        snap = get_snapshot(NASDAQ_CODE)
        d = snap.get(NASDAQ_CODE, snap) if isinstance(snap, dict) else {}
        iopv = float(d.get('iopv', 0) or d.get('IOPV', 0) or 0)
        ask_px = float(d.get('offer_grp', [[0]])[0][0] if isinstance(d.get('offer_grp'), list) else 0)
        px = ask_px if ask_px > 0 else float(d.get('last_px', 0) or d.get('open_px', 0) or 0)
        if iopv > 0 and px > 0 and (px / iopv - 1.0) >= NASDAQ_PREMIUM_CAP:
            return True
    except Exception:
        pass
    return False


def _is_limit_up_now(code):
    try:
        snap = get_snapshot(code)
        d = snap.get(code, snap) if isinstance(snap, dict) else {}
        up_px = float(d.get('up_px', 0) or 0)
        last_px = float(d.get('last_px', 0) or d.get('open_px', 0) or 0)
        if up_px > 0 and last_px >= up_px * 0.999:
            return True
    except Exception:
        pass
    return False


def _is_limit_down_now(code):
    try:
        snap = get_snapshot(code)
        d = snap.get(code, snap) if isinstance(snap, dict) else {}
        down_px = float(d.get('down_px', 0) or 0)
        last_px = float(d.get('last_px', 0) or d.get('open_px', 0) or 0)
        if down_px > 0 and last_px <= down_px * 1.001:
            return True
    except Exception:
        pass
    return False


def _order_target(code, shares):
    try:
        order_target(code, int(shares))
        return True
    except Exception as e:
        _log('warn', '下单失败 %s -> %d 股: %s' % (code, shares, e))
        return False


def _register_daily(context, func, time_str):
    try:
        run_daily(context, func, time=time_str)
        return
    except TypeError:
        pass
    except Exception:
        pass
    try:
        run_daily(func, time=time_str)
    except Exception as e:
        _log('error', 'run_daily 注册失败: %s' % e)


def _today(context):
    dt = None
    try:
        dt = context.blotter.current_dt
    except Exception:
        dt = None
    if dt is None:
        for name in ('current_dt', 'now', 'datetime'):
            dt = getattr(context, name, None)
            if dt is not None:
                break
    if dt is None:
        dt = datetime.now()
    return str(dt)[:10]


_LOG_MAP = {'debug': 'debug', 'info': 'info', 'warn': 'warning', 'warning': 'warning', 'error': 'error'}


def _log(level, msg):
    try:
        getattr(log, _LOG_MAP.get(level, 'info'))('[沙塔2.0] %s' % msg)
    except Exception:
        pass
