# The 21 Agents — طبقة وكيلة المحرك

## Layers (الطبقات)

1. **Orchestration (01–03)**: التنسيق والجدولة والمراقبة الصحية.
2. **Data (04–06)**: التغذية (أسعار + أخبار) والجودة والهندسة الخصائصية.
3. **Analytical (07–16)**: عشرة محللات تصوّت في مجلس الإشارات — كلٌّ بعقد موحد
   (أدلة، أفق، شرط إبطال، امتناع معلن).
4. **Executive (17–19 + 20)**: المخاطر → التنفيذ → المحفظة، ومختبر تاريخي معزول.
5. **Reporting (21)**: مقاييس الأداء على الصفقات المكتملة صافيةً من التكاليف.

## Data flow (مسار البيانات داخل كل دورة — عند شمعة جديدة فقط)

```
Scheduler (02)
   └─► Orchestrator (01)
         ├─► Data Feed (04)          bars + bar_ts (+ news headlines)
         │        └─ حارس الشمعة الجديدة: نفس الطابع ⇒ تكبت الدورة
         ├─► Data Quality (05)       clean bars + علم الصلاحية
         ├─► Feature Engineer (06)   features + feature_validity (بلا تحويل صامت لصفر)
         ├─► Trend (07) ─┐
         ├─► Momentum (08)│
         ├─► Volatility (09)│
         ├─► Volume (10) │
         ├─► Pattern (11)│  9 محللات تصوّت أو تمتنع (امتناع بسببه)
         ├─► MeanRev (12)│  ─────►  Aggregator (16)
         ├─► Sentiment (13)│          │  consensus (direction + signal_strength + bar_ts)
         ├─► Anomaly (14) │          │  العائلات تُقسّم بمصدر المعلومة لا بالأداة
         ├─► Regime (15) ─┘     Risk Manager (17)
         │                          │  بوابة جودة البيانات → sizing σ، وقف داخل الشمعة
         │                      Execution (19)
         │                          │  fill (slippage + commission, next open)
         │                      Portfolio (18)  → equity, PnL, round trips
         └─► Monitor (03)  →  Report (21) → metrics
```

## Agent reference

| # | id | Class | Layer | Function | الفرضية (hypothesis) |
|---|----|-------|-------|----------|----------------------|
| 01 | `orchestrator` | OrchestratorAgent | orchestration | Pipeline per symbol/cycle، حارس الشمعة الجديدة، MTM قبل القرار | — |
| 02 | `scheduler` | SchedulerAgent | orchestration | Triggers `engine.run_cycle()` every interval | — |
| 03 | `monitor` | HealthMonitorAgent | orchestration | Status/latency/errors/uptime لكل الوكلاء | — |
| 04 | `data_feed` | DataFeedAgent | data | t(6)+GARCH simulator / yfinance + **RSS news** + `bar_ts` | — |
| 05 | `data_quality` | DataQualityAgent | data | NaN/gap/bad-price validation + علم حالة جودة تُقرأه البوابة | — |
| 06 | `feature_engineer` | FeatureEngineerAgent | data | 24-feature vector + **feature_validity** (وإعادة زمنية بلا نظرة للأمام htf15/htf1h) | — |
| 07 | `trend` | TrendAgent | analytical | SMA20/50 cross + ADX filter، يمتنع على تاريخ قصير | تقاطعات SMA تستمر عندما ADX>18 |
| 08 | `momentum` | MomentumAgent | analytical | RSI + MACD hist (بلا انعكاس من التشبع) | استمرارية الزخم بضعة شموع قبل الانعكاس |
| 09 | `volatility` | VolatilityAgent | analytical | Bollinger squeeze/stretch (بلا اتجاه من الانكماش وحده) | عرض بولنجر يرتد: انضغاط←اختراق، تمدد←ارتداد |
| 10 | `volume` | VolumeAgent | analytical | OBV slope x VWAP session (نوع الحجم لكل فئة أصول) | الحركة مع OBV الحقيقي تدوم، وعكسها فخ |
| 11 | `pattern` | PatternAgent | analytical | Engulfing/hammer + 60-bar breakout | أنماط الشمعة وكسور المدى تعكس تبديل مبادرة |
| 12 | `mean_reversion` | MeanReversionAgent | analytical | Z-score fade (±1.5σ) | الانحرافات >1.5σ تعود للمتوسط ضمن الأفق |
| 13 | `sentiment` | SentimentAgent | analytical | **عناوين أخبار حقيقية فقط** — يمتنع دون عناوين (لا وكيل سعر متنكر) | نبرة الأخبار تسبق الحركة |
| 14 | `anomaly` | AnomalyAgent | analytical | \|z\|>3.5: يميز تلف بيانات من صدمة سوق قبل القرار | الشموع الشاذة أحداث بيانات/سيولة لا فرص |
| 15 | `regime` | RegimeAgent | analytical | trending/ranging/high-vol + أوزان العائلات | موثوقية العائلات تعتمد على نظام السوق |
| 16 | `aggregator` | SignalAggregatorAgent | analytical | دمج واعٍ بالتعارض، عائلات بمصدر المعلومة، مخرج `signal_strength` | — |
| 17 | `risk_manager` | RiskManagerAgent | executive | بوابة جودة البيانات تحجب التعرض الجديد فقط، وقف 2σ داخل الشمعة، سقف يسمح بالتقليل، breaker flatten | — |
| 18 | `portfolio` | PortfolioAgent | executive | Cash/positions/PnL/trades/**round trips**/equity | — |
| 19 | `execution` | ExecutionAgent | executive | Next-open fill + reconciliation + slippage/commission | — |
| 20 | `backtest` | BacktestAgent | executive | **Replay معزول بمحفظة مشتركة** + buy&hold مكلف + دورة حياة الصفقة | لا edge إلا ما تجاوز buy&hold صافياً |
| 21 | `report` | ReportAgent | analytical | Sharpe/Sortino/maxDD/win-rate(net, completed) | المقاييس لا قرار لها إلا مكتملةً صافيةً |

## عقد المحلل الموحد | Unified analyst contract (v1.4, Section 5)

- كل مخرج محلل يُزيَّن تلقائياً بالحقول القابلة للتفسير والتدقيق: `agent_id`,
  `symbol`, `timeframe`, `bar_id`, `as_of`, `evidence[]`, `horizon`,
  `invalidation`, `regime_context`, `data_quality`, `uncertainty`,
  `abstain_reason`, `version`.
- **الامتناع قيمة من الدرجة الأولى**: محلل بلا دليل صالح يعيد
  `direction="abstain"` مع سببه، والدمج يستبعد المتضرّعين من بسط العائلة
  ومقامها فلا يمتص صوتُه دليلَ الوكلاء الآخرين.
- **`signal_strength` وليس الثقة**: قوة الإجماع في [-1, 1] غير معايَرة خارج
  العينة — لا تُقرأ كاحتمال نجاح صفقة، ومفتاح `confidence` القديم مرآة
  للتوافق فقط.
- لا حالة مشتركة بين الوكلاء: كل محلل يبني دليله من مخرجات الوكلاء 04–06
  في نفس الـ `ctx` فقط.

## Adding your own agent (إضافة وكيل جديد)

1. أنشئ `agent_22_mine.py` يمتد `BaseAgent` (`id`, `name`, `role`, `horizon`,
   `invalidation`, `process(ctx)`) — الإطار يزيّن مخرج المحلل بعقد v1.4 تلقائياً.
2. على خصائص غير صالحة امتنع: `direction="abstain"` + `abstain_reason`، ولا
   تصوّت على قيم محوَّلة صامتة إلى صفر.
3. أضف الصنف إلى `AGENT_CLASSES` في `engine/pipeline.py`، وإن كان محللاً أضف
   `id` الخاص به في `ANALYTICAL` داخل `agent_01_orchestrator.py` وقائمة `ORDER`
   (وعائلة بمصدر المعلومة في `agent_16_aggregator.py` إن لزم).
