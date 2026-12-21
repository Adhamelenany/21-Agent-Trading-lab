# The 21 Agents — طبقة وكيلة المحرك

## Layers (الطبقات)

1. **Orchestration (01–03)**: التنسيق والجدولة والمراقبة (+ جرس العطل).
2. **Data (04–06)**: التغذية (أسعار + أخبار) والجودة والهندسة الخصائصية.
3. **Analytical (07–16)**: عشرة محللات تصوّت في مجلس الإشارات — كلٌّ بفرضية وذاكرة خاصة.
4. **Executive (17–19 + 20)**: المخاطر → التنفيذ → المحفظة، ومختبر تاريخي معزول.
5. **Reporting (21)**: مقاييس الأداء على الصفقات المكتملة صافيةً من التكاليف.

## Data flow (مسار البيانات داخل كل دورة — عند شمعة جديدة فقط)

```
Scheduler (02)
   └─► Orchestrator (01)
         ├─► Data Feed (04)          bars + bar_ts (+ news headlines)
         │        └─ حارس الشمعة الجديدة: نفس الطابع ⇒ تكبت الدورة
         ├─► Data Quality (05)       clean bars
         ├─► Feature Engineer (06)   features
         ├─► Trend (07) ─┐
         ├─► Momentum (08)│
         ├─► Volatility (09)│
         ├─► Volume (10) │
         ├─► Pattern (11)│  9 votes (كل وكيل يوثّق صوته في ذاكرته)
         ├─► MeanRev (12)│  ─────►  Aggregator (16)
         ├─► Sentiment (13)│          │  consensus (direction + confidence + bar_ts)
         ├─► Anomaly (14) │          ▼
         ├─► Regime (15) ─┘     Risk Manager (17)
         │                          │  sized order (أفق σ×√H/ATR + فترة احتفاظ دنيا)
         │                      Execution (19)
         │                          │  fill (slippage + commission, next open)
         │                      Portfolio (18)  → equity, PnL, round trips
         │                          │  publish "trade.closed"
         │                          └─► كل محلل يقيّم صوته الأخير في ذاكرته الخاصة
         └─► Monitor (03)  →  Report (21) → metrics
```

## Agent reference

| # | id | Class | Layer | Function | الفرضية (hypothesis) |
|---|----|-------|-------|----------|----------------------|
| 01 | `orchestrator` | OrchestratorAgent | orchestration | Pipeline per symbol/cycle، حارس الشمعة الجديدة | — |
| 02 | `scheduler` | SchedulerAgent | orchestration | Triggers `engine.run_cycle()` every interval | — |
| 03 | `monitor` | HealthMonitorAgent | orchestration | Status/latency/errors + **alarms (fault/stall)** | — |
| 04 | `data_feed` | DataFeedAgent | data | t(6)+GARCH simulator / yfinance + **RSS news** + `bar_ts` | — |
| 05 | `data_quality` | DataQualityAgent | data | NaN/gap/bad-price validation | — |
| 06 | `feature_engineer` | FeatureEngineerAgent | data | 24-feature indicator vector | — |
| 07 | `trend` | TrendAgent | analytical | SMA20/50 cross + ADX filter | تقاطعات SMA تستمر عندما ADX>18 |
| 08 | `momentum` | MomentumAgent | analytical | RSI + MACD hist + Stochastic vote | استمرارية الزخم بضعة شموع قبل الانعكاس |
| 09 | `volatility` | VolatilityAgent | analytical | Bollinger squeeze/stretch + ATR note | عرض بولنجر يرتد: انضغاط←اختراق، تمدد←ارتداد |
| 10 | `volume` | VolumeAgent | analytical | OBV slope x VWAP deviation | الحركة مع OBV الحقيقي تدوم، وعكسها فخ |
| 11 | `pattern` | PatternAgent | analytical | Engulfing/hammer + 60-bar breakout | أنماط الشمعة وكسور المدى تعكس تبديل مبادرة |
| 12 | `mean_reversion` | MeanReversionAgent | analytical | Z-score fade (±1.5σ) | الانحرافات >1.5σ تعود للمتوسط ضمن الأفق |
| 13 | `sentiment` | SentimentAgent | analytical | **تحليل عناوين أخبار حقيقية** + fallback سعري صريح | نبرة الأخبار تسبق الحركة؛ الزخم بديل ضعيف معلَن |
| 14 | `anomaly` | AnomalyAgent | analytical | \|z\|>3.5 return anomalies → halves confidence | الشموع الشاذة أحداث بيانات/سيولة لا فرص |
| 15 | `regime` | RegimeAgent | analytical | trending/ranging/high-vol + family weights | موثوقية العائلات تعتمد على نظام السوق |
| 16 | `aggregator` | SignalAggregatorAgent | analytical | Regime-weighted family consensus | — |
| 17 | `risk_manager` | RiskManagerAgent | executive | Sizing بأفق الوقف، فترة احتفاظ دنيا، سقف تعرض يسمح بالتقليل، breaker flatten | — |
| 18 | `portfolio` | PortfolioAgent | executive | Cash/positions/PnL/trades/**round trips**/equity | — |
| 19 | `execution` | ExecutionAgent | executive | Next-open fill + reconciliation + slippage/commission | — |
| 20 | `backtest` | BacktestAgent | executive | **Replay معزول + OOS + Walk-Forward + Monte Carlo** + توثيق القرار | لا edge إلا ما نجا من OOS/WF/MC وتفوق buy&hold |
| 21 | `report` | ReportAgent | analytical | Sharpe/Sortino/maxDD/win-rate(net, completed) | المقاييس لا قرار لها إلا مكتملةً صافيةً |

## الذاكرة البحثية المستقلة | Independent research memory

- كل Agent يملك `memory` (deque خاصة به): أصواته `{kind: vote}` لكل رمز ودورة.
- عند إغلاق صفقة كاملة يصدر الـ Portfolio حدث `trade.closed` على الـ bus؛
  كل وكيل يطابق آخر صوت له لذلك الرمز ويضيف `{kind: outcome, net_pnl, bars_held}`.
- `snapshot()` لكل وكيل يعرض `hypothesis` و`memory` (عدد الأصوات، الصفقات المقيّمة،
  معدل ربحه الذاتي) — تظهر في جدول الوكلاء على اللوحة.
- لا حالة مشتركة: وكيلان يقرآن نفس الشمعة يحتفظان بأحكام وتقييمات منفصلين.

## Adding your own agent (إضافة وكيل جديد)

1. أنشئ `agent_22_mine.py` يمتد `BaseAgent` (`id`, `name`, `role`, `hypothesis`, `process(ctx)`)
   واستدعِ `self.remember_vote(ctx, d, s)` ليوثّق صوته في ذاكرته.
2. أضف الصنف إلى `AGENT_CLASSES` في `engine/pipeline.py`.
3. إن كان محللاً، أضف `id` الخاص به في `ANALYTICAL` داخل `agent_01_orchestrator.py`
   وقائمة `ORDER` ليصوّت تلقائياً في المجلس (وعائلة في `agent_16_aggregator.py` إن لزم).
