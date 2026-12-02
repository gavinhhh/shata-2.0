# 沙塔2.0

基于沙塔1.0升级的双版（上证180版 / 红利版）ETF 动量轮动看板。保持 Python 标准库零第三方依赖运行与原生网页架构。

## 核心升级（1.0 → 2.0）

- **多窗口排名集成**：由单一 25 日加权动量升级为 **20/25/30 日三窗口加权动量横截面排名均值**（1–4 名投票共识，同分按均值打破平局），消除短窗口极端指数得分失真并降低单参数过拟合风险。
- **18% 波动率目标控仓**：每日根据目标 ETF 近 20 日年化已实现波动率 $\sigma_{20}$ 动态缩放仓位 $w = \text{clip}(18\% / \sigma_{20},\ 20\%,\ 100\%)$，剩余资金停泊现金或短融/货币 ETF，将 2013–2026 全周期最大回撤压降至 **-16.6%（红利版）/ -18.0%（原版）**。
- **5% 调仓死区**：换标立刻执行；未换标时仅当目标仓位相对上次执行仓位偏离 $\ge 5\%$ 才加减仓，减少碎单与换手损耗。
- **最新核对底稿**：内置历史底稿已通过腾讯/新浪双源交叉核对更新至 **`2026-11-30`**。

## 快速启动

需要 Python 3.10 或更新版本（测试环境 Python 3.12）：

```shell
cd etf-momentum-dashboard
python -m unittest -v test_pilot test_shadow test_dual test_audit
python dashboard.py check
python dashboard.py serve --port 8765 --no-schedule
```

打开 http://127.0.0.1:8765/?v=10 。首次预览建议保留 `--no-schedule`；需要自动定时采集收盘和盘口时去掉该参数。

## 文件布局

- `etf-momentum-dashboard/`：看板服务（`dashboard.py`）、前瞻模拟（`shadow.py`）、实盘账本（`pilot.py`）、原生前端（`web/`）、测试与公开历史底稿（`data/`）。
- `outputs/etf-rotation-audit-20261115/build_shata2_seeds.py`：沙塔2.0历史底稿重建脚本（基于 `market_data.json`）。
