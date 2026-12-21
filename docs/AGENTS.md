# The 21 Agents — طبقة وكيلة المحرك

## Layers (الطبقات)

1. **Orchestration (01–03)**: التنسيق والجدولة والمراقبة.
2. **Data (04–06)**: التغذية والجودة والهندسة الخصائصية.
3. **Analytical (07–16)**: عشرة محللات تصوّت في مجلس الإشارات.
4. **Executive (17–19 + 20)**: المخاطر → التنفيذ → المحفظة، ومختبر تاريخي.
5. **Reporting (21)**: مقاييس الأداء.

## Data flow (مسار البيانات داخل كل دورة)

```
Scheduler (02)
   └─► Orchestrator (01)
         ├─► Data Feed (04)          bars
         ├─► Data Quality (05)       clean bars
         ├─► Feature Engineer (06)   features
         ├─► Trend (07) ─┐
         ├─► Momentum (08)│
         ├─► Volatility (09)│
         ├─► Volume (10) │
         ├─► Pattern (11)│  9 votes
         ├─► MeanRev (12)│  ─────►  Aggregator (16)
         ├─► Sentiment (13)│          │  consensus (direction + confidence)
         ├─► Anomaly (14) │          ▼
         ├─► Regime (15) ─┘     Risk Manager (17)
         │                          │  sized order or veto
         │                      Execution (19)
         │                          │  fill (slippage + commission)
         │                      Portfolio (18)  → equity curve, PnL
         └─► Monitor (03)  →  Report (21) → metrics
```

## Agent reference

| # | id | Class | Layer | Type | Function |
|---|----|-------|-------|------|----------|
| 01 | `orchestrator` | OrchestratorAgent | orchestration | executive | Runs the 16-step pipeline per symbol/cycle |
| 02 | `scheduler` | SchedulerAgent | orchestration | executive | Triggers `engine.run_cycle()` every interval |
| 03 | `monitor` | HealthMonitorAgent | orchestration | analytical | Aggregates status/latency/errors of all agents |
| 04 | `data_feed` | DataFeedAgent | data | executive | t(6)+GARCH fat-tailed simulator or yfinance OHLCV supply |
| 05 | `data_quality` | DataQualityAgent | data | analytical | NaN/gap/bad-price validation and cleaning |
| 06 | `feature_engineer` | FeatureEngineerAgent | data | analytical | 24-feature indicator vector |
| 07 | `trend` | TrendAgent | analytical | analytical | SMA20/50 cross + ADX filter |
| 08 | `momentum` | MomentumAgent | analytical | analytical | RSI + MACD hist + Stochastic vote |
| 09 | `volatility` | VolatilityAgent | analytical | analytical | Bollinger squeeze/stretch + ATR note |
| 10 | `volume` | VolumeAgent | analytical | analytical | OBV slope x VWAP deviation confirmation |
| 11 | `pattern` | PatternAgent | analytical | analytical | Engulfing/hammer + 60-bar breakout |
| 12 | `mean_reversion` | MeanReversionAgent | analytical | analytical | Z-score fade (±1.5σ) |
| 13 | `sentiment` | SentimentAgent | analytical | analytical | Narrative proxy (news-API hook ready) |
| 14 | `anomaly` | AnomalyAgent | analytical | analytical | |z|>3.5 return anomalies → halves confidence |
| 15 | `regime` | RegimeAgent | analytical | analytical | trending_up/down, ranging, high_volatility + weights |
| 16 | `aggregator` | SignalAggregatorAgent | analytical | analytical | Regime-weighted consensus vote |
| 17 | `risk_manager` | RiskManagerAgent | executive | executive | Position sizing, VaR proxy, exposure cap, veto |
| 18 | `portfolio` | PortfolioAgent | executive | executive | Cash/positions/PnL/trades/equity curve |
| 19 | `execution` | ExecutionAgent | executive | executive | Fill simulation with slippage + commission |
| 20 | `backtest` | BacktestAgent | executive | executive | Vectorized no-lookahead historical replay |
| 21 | `report` | ReportAgent | analytical | analytical | Sharpe/Sortino/maxDD/win-rate/profit-factor |

## Adding your own agent (إضافة وكيل جديد)

1. أنشئ `agent_22_mine.py` يمتد `BaseAgent` (`id`, `name`, `role`, `process(ctx)`).
2. أضف الصنف إلى `AGENT_CLASSES` في `engine/pipeline.py`.
3. إن كان محللاً، أضف `id` الخاص به في `ANALYTICAL` داخل `agent_01_orchestrator.py` وقائمة `ORDER` ليصوّت تلقائياً في المجلس.
