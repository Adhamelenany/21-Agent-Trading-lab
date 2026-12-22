# Quantitative Engine — مختبر التداول الكمي | Quantitative Trading Lab

مختبر تداول كمي متكامل يعمل بـ **21 وكيل ذكي (Agent)**، لكل واحد وظيفة تحليلية أو تنفيذية، بلغة **Python** للمحرك و **JavaScript/Next.js** للوحة التحكم.

A full quantitative-trading lab powered by **21 agents** (each with its own analytical or executive function): a **Python** engine + a **Next.js** dashboard.

> ⚠️ **للتعليم والبحث فقط — ليس نظام تداول حقيقي ولا نصيحة استثمارية** | **Education & research only — NOT a live-trading system and not investment advice.**
>
> جرّب المشروع بأموال وهمية فقط. بعد المراجعة النقدية العكسية v1.2 نعلم ونقر: (1) الـ 9 محللين يقرؤون **نفس سلسلة الأسعار** — بعد التجميع العائلي المصدر الفعلي للإشارات ≈ إشارتان مرتبطتان لا 21 مصدراً مستقلاً؛ (2) بيانات الوضع الحقيقي (`yfinance` مجاني) تصلح للاستكشاف لا للتحقق الإحصائي؛ (3) كل الأرقام المعروضة على بيانات 1 دقيقة معلّقة على تردد الشموع المضبوط في `bar_minutes`. لا تشغّل هذا بأموال حقيقية.
>
> Run with paper money only. After the adversarial v1.2 review we state plainly: the 9 analysts all read the **same price series** (after family aggregation the true signal sources ≈ 2 correlated signals, not 21 independent ones), the free yfinance window is for exploration, not statistical validation, and every displayed metric is annualized on the configured bar frequency (`bar_minutes`).

## ما الجديد في v1.3 | What's new in v1.3 — Research Integrity Release

الإصدار الذي نفّذ إصلاحات المراجعة النقدية الخارجية (P0→P2): صدقية الزمن والقياس قبل كل شيء.

1. **حارس الشمعة الجديدة**: الدورة لم تعد تعيد تحليل الشمعة نفسها كل 1.5 ثانية (~40 دورة مكررة لكل شمعة) — كل شمعة تُحلَّل مرة واحدة عبر `last_bar_ts`، والتنفيذ عند افتتاح شمعة **جديدة** فعلاً فقط.
2. **تنفيذ صارم في الشمعة التالية**: كل أمر يحمل `signal_ts`؛ إذا طابق `bar_ts` رُفض الملء — لا يمكن أن يستخدم ملءٌ سعراً وُجد قبل الإشارة.
3. **إيقاف داخل الشمعة**: الوقف يُفحص على open/low/high وليس close فقط، مع تمييز `stop_gap` (فتحة عبر المستوى) عن ملامسة الذيل، وأوامر الوقف تدفع انزلاق مضاعف (أمر سوق).
4. **اختبار تاريخي بمحفظة مشتركة**: محفظة واحدة ومخاطر واحدة وطابور تنفيذ واحد عبر كل الرموز على خطها الزمني المشترك، مع تصفية قسرية بتكاليف في النهاية، وbuy-and-hold بتكاليف دخول وخروج.
5. **تقويم سنوي لكل فئة أصول**: BTC ‏525,600 / فوركس 374,400 / أسهم 98,280 شمعة-دقيقة سنوياً — تقلب BTC لم يعد مخفَّضاً بمعامل ~2.31×.
6. **مقاييس صافية بعد العمولات**، وبوابة جودة بيانات كاملة (بنية OHLC، تكرارات، فجوات، تقادم).
7. **مجموعة بحث معزولة**: Ablation (بناء عائلي تدريجي) + Walk-Forward (طيات خارج العينة بمحفظة جديدة لكل طية) + Monte Carlo (block bootstrap) — عبر `POST /api/research`، بلا لمس للحالة الحية.
8. **وكيل 13 بأخبار حقيقية**: عناوين Yahoo Finance RSS بمعجم حتمي — والبديل السعري كان سيُستبدل في v1.4 بالامتناع الكامل.
9. **اختبارات**: المجموعة 52 اختباراً، منها اختبار إفساد (مشية عشوائية: `sharpe_per_bar < 0.05`) واختبار تباين (سلسلة متجهة تُصدر إشارات اتجاهية أكثر من الضوضاء).

## ما الجديد في v1.4 | What's new in v1.4 — Review Compliance (الأقسام التطويرية)

بقية بنود تقرير المراجعة بعد سجل المشكلات: عقد المحلل، دمج الأدلة، دورة حياة الصفقة، المقاييس الموسّعة، اختبارات المتانة الناقصة، ونموذج البيانات.

1. **عقد المحلل الموحد (القسم 5)**: كل مخرج تحليلي يحمل الآن `agent_id, symbol, timeframe, bar_id, as_of, evidence[], horizon, invalidation, data_quality, uncertainty, version, regime_context` — مخرجات قابلة للتفسير والمقارنة والتدقيق.
2. **الامتناع قيمة أولى (القسم 6.1)**: المحلل بلا دليل صالح يُصدر `direction="abstain"` مع `abstain_reason` بدل تصويت محايد اصطناعي؛ المجمّع **يستبعد** الممتنعين من درجات العائلات (لا تُخفِّف المقام) ويعرض `n_voting / n_abstained / abstained`.
3. **التعارض يظهر لا يُخفى**: `conflict=true` عندما تتضارب عائلات قوية في الاتجاه.
4. **التسمية الصادقة (القسم 6.3)**: `confidence = abs(score)` ليست احتمالاً — المفتاح الأساسي صار `signal_strength` (والقديم معكوس للتوافق)، مع `fusion_score`، والمعايرة شرط لقراءتها كاحتمال.
5. **شذوذ بيانات ≠ صدمة سوق (القسم 14 المستهدف)**: عائد مستحيل لنطاق الشمعة يُصنَّف `anomaly_type="data"` ويُحوَّل لبوابة الجودة؛ نصف الثقة للصدمات السوقية فقط.
6. **بوابة جودة البيانات تمنع الأوامر الجديدة (معيار القبول 2)**: بيانات `degraded/empty` تمنع أي تعرّض جديد — بينما أوامر تقليل المخاطر (وقف/تسوية القاطع) تمر دائماً.
7. **دورة حياة الصفقة (القسم 7.2)**: `trade_id` موحد، دخول/خروج ومدة بالشموع و`mae/mfe` من قمم/قيعان الشمعة، وعلامة `closed` — معيار القبول 5 محقق.
8. **المقاييس الموسّعة (القسم 8.1)**: `expectancy, avg_win/avg_loss, avg_duration_bars, n_completed_trades, max_consecutive_wins/losses, avg_mae_pct, avg_mfe_pct, exposure_pct, turnover_x` — وWin Rate/PF تُحسب على **الصفقات المكتملة** (الأساس معلن: `win_rate_basis`).
9. **اختبارات المتانة (الجدول 7)**: `cost_stress` (‏1x/1.5x/2x تكاليف) و`regime_breakdown` (أداء لكل رمز ولكل نظام سوقي) أُضيفتا إلى مجموعة البحث.
10. **سياق متعدد الأطر بلا تسرب (القسم 9.2)**: `htf15_trend/htf15_rsi/htf1h_trend` من **الجِرَف المكتملة فقط** — الجِرف الذي يحتوي الشمعة الحالية ما زال يتشكل فيُسقط، واختبار يحصر خاصية عدم التسرب.
11. **`feature_validity`**: كل خاصية نافذتها التاريخية غير كافية معلَّمة؛ المحلل يعتمن بدل التصويت على صفر اصطناعي.
12. **إصلاح خلل حقيقي اكتُشف أثناء التنفيذ**: بوابة جودة البيانات كانت تُعيد ضبط الفهرس الزمني صامتةً — فتكسر VWAP الجلسي وتمنع أي سياق زمني أعلى؛ الفهرس يُحفظ الآن من البداية للنهاية.
13. **بيانات وصفية للشمعة (القسم 9.1)**: `bar_meta {symbol, venue, timeframe, timezone, is_final, volume_type}` — حجم الفوركس tick_volume لا يُقرأ كحجم أساسي.
14. **اختبارات**: المجموعة الآن **78 اختباراً** (52 + 26 التزام جديد).

## ما الجديد في v1.2 | What's new in v1.2

مراجعة نقدية وعكسية ثانية (فحص الكود سطراً بسطر) — عشرة إصلاحات، بعضها أخطاء حقيقية اكتُشفت بالتتبع:

1. **تصحيح التعويض السنوي للمقاييس (annualization)**: كان Sharpe يُحسب بـ `sqrt(252)` على عوائد شموع 1 دقيقة — رقم خاطئ بعامل ~19.75×. الآن يُعوّض حسب تردد الشموع (`bar_minutes` → `bars_per_year`)، ويُعرض `sharpe_per_bar` معه، و`volatility_pct` صارت سنوية فعلاً.
2. **وقف خسارة مُنفَّذ فعلاً**: سابقاً كان تحجيم المخاطرة يَعِد بخسارة 2σ كحد أقصى دون أي أمر خروج — وعدٌ لا أحد يفي به. الآن كل أمر دخول يحمل `stop_dist`، المحفظة ترسّخ `stop_price` عند الملء، ومدير المخاطر يُصدر إغلاقاً كاملاً عند كسره.
3. **قاطع التراجع يُسوّي المراكز**: كان يمنع الأوامر الجديدة فقط بينما المراكز القديمة تستمر في النزيف، وحالته غير محفوظة (إعادة التشغيل كانت تُعيد تسليحه أثناء الخسارة). الآن يُصدر أوامر تصفية و`breaker_tripped` يُحفظ في state.json.
4. **الأوامر أهداف لا دلتا + إعادة تسوية وقت الملء**: خلل حقيقي اكتُشف بتتبع السجل — أمر close عتيق لدورة واحدة كان يقلب المركز ويفتح موقفاً مضاعفاً في الاتجاه الخطأ. الآن أوامر الإغلاق تُشتق من الموقع الحالي عند الملء، وأوامر الدخول أهداف موقّعة يُعاد حساب delta ضد الموقع الفعلي.
5. **مفاتيح regime عائليّة فعلاً**: hints كانت تحمل أسماء Agents بينما المجمّع يقرأ أسماء العائلات — أوزان العائلات كانت 1.0 صامتة دائماً. أُضيفت مفاتيح العائلات وحُذف hint الشذوذ الميت.
6. **محاكي بأذرع سمينة + تجمّع تذبذب**: GBM الغاوسي كان يجعل وكيل الشذوذ (|z|>3.5) ونظام high_volatility كوداً ميتاً لا يُفعّل أبداً. الآن ابتكارات Student-t(6) + GARCH(1,1) — وكلا المسارين محتبسان بالاختبارات.
7. **تكاليف لكل فئة أصول**: عمولة/انزلاق عالمي واحد كان خاطئاً ثلاث مرات (BTC ~10bps، أسهم ~1bp، فوركس 0). الآن `symbol_class` + `class_costs` في config.
8. **الـ Backtest يعمل كخلفية + واجهة كاملة**: كان endpoint متزامناً يجمّد الخادم دقائق، والواجهة لم تكن تستطيع الوصول إليه أصلاً (`runBacktest` معرّفة وغير مستخدمة). الآن `POST /api/backtest` يبدأ خيطاً خلفياً و`GET /api/backtest/status` للنتيجة، ولوحة Backtest تعرض الاستراتيجية مقابل buy-and-hold.
9. **حظر تبديل المصدر مع مراكز مفتوحة**: كان زر واحد يخلط ملء محاكى بأسعار حقيقية فيفسد المحفظة — الآن 409 مع رسالة واضحة، والواجهة تعرض أخطاء الـ API.
10. **بيانات حقيقية أطول + اختبارات**: نافذة `real` صارت 5 أيام من شموع الدقيقة (كانت يوماً واحداً ≈ 6.7 ساعة تداول)، والمجموعة الآن **28 اختباراً** شاملة إعادة التسوية، الوقف، حفظ القاطع، التكاليف، والتعويض السنوي.

> تفاصيل مراجعة v1.1 أدناه | v1.1 notes below.

## ما الجديد في v1.1 | What's new in v1.1

نتيجة مراجعة نقدية صارمة للكود، أُصلحت التسعة نقاط التالية (مع 20 اختبار وحدة/عكسي جديد في `backend/tests/`):

1. **الاختبار العكسي (falsification test)**: المحرك الآن يُختبر على مشيئة عشوائية — لا يجوز أن يبدو رابحاً على ضوضاء، ويجب أن يصدر إشارات اتجاهية أكثر على سلسلة اتجاهية منها على عشوائية (`test_random_walk_does_not_print_money`).
2. **الباك-تست يمرر نفس الـ pipeline الحي** شمعةً بشمعة (كان يختبر استراتيجية موازية مختلفة)، مع **مقارنة buy-and-hold** إلزامية لكل نتيجة.
3. **تجميع الأصوات في عائلات إشارة**: الأصوات المرتبطة (trend/momentum/sentiment…) تُحتسب مرة واحدة كعائلة، و regime/anomaly أصبحا مُعدِّلين لا مصوّتين — أُصلح خلل تخفيف الناتج في المقام.
4. **التنفيذ عند open الشمعة التالية** عبر طابور أوامر، لا عند close الشمعة التي أنتجت الإشارة (كان انحياز lookahead).
5. **إدارة مخاطر حقيقية**: تفعيل `risk_per_trade` (تحجيم بمسافة 2σ)، سقف تعرض إجمالي عبر كل الرموز `gross_exposure_cap`، وقاطع تراجع تلقائي `max_drawdown_pct` (10%) بحالة رجوع (hysteresis).
6. **حفظ الحالة (persistence)** إلى JSON + قفل تزامن `threading.Lock` حول كل نقاط دخول المحرك + API key اختياري (`api_key` في config، حماية نقاط POST عبر `X-API-Key`).
7. **بذرة المحاكي حتمية فعلاً**: `zlib.crc32(symbol)` بدل `hash()` المعشوَن لكل عملية تشغيل.
8. **إصلاح RSI الحقيقي**: سلسلة صاعدة بحتة كانت تُعيد 50 بدل 100 (NaN مُقنّع بـ `fillna`) — اكتشفه اختبار الوحدة الجديد.
9. **20 اختباراً** للمؤشرات، وعقد المجمّع، وحواجز المخاطر، والتنفيذ المؤجل، والحفظ/الاستعادة.

---

## المميزات | Features

- محرك بايثون بـ 21 Agent: تحليل فني، تذبذب، حجم، أنماط شموع، ارتداد للمتوسط، شعور، كشف شذوذ، كشف نظام السوق، تجميع إشارات، إدارة مخاطر، محفظة، تنفيذ، اختبار تاريخي، وتقارير.
- مصدران للبيانات: **محاكي أسعار بأذرع سمينة (Student-t) وتجمّع تذبذب GARCH** يعمل دون إنترنت، و **بيانات حقيقية** عبر `yfinance` (زر تبديل في اللوحة، يُرفض إذا كانت هناك مراكز مفتوحة).
- لوحة تحكم Next.js: شارت الأسعار، جدول الـ 21 Agent، إشارات التداول، المحفظة و PnL، منحنى رأس المال، **ولوحة Backtest (استراتيجية مقابل buy-and-hold)**.
- اختبار تاريخي (Backtest) غير معطل للخادم + مقاييس أداء معلقة على تردد الشموع: Sharpe, Sortino, Max Drawdown, Win Rate, Profit Factor.
- وقف خسارة مُنفَّذ + قاطع تراجع يُسوّي المراكز + تكاليف لكل فئة أصول.
- REST API كامل عبر FastAPI (توثيق تفاعلي على `/docs`).

## البدء السريع | Quickstart

### 1) المحرك الخلفي (Python)

```bash
cd backend
pip install -r ../requirements.txt
python run.py
# API: http://localhost:8000  — Swagger: http://localhost:8000/docs
```

### 2) لوحة التحكم (Next.js)

```bash
cd frontend
npm install
npm run dev
# Dashboard: http://localhost:3000
```

### 3) التبديل بين المحاكاة والبيانات الحقيقية

- من اللوحة: أزرار `simulator` / `real` أعلى الصفحة.
- من الملف: عدّل `config/config.json` → `"source": "simulator" | "real"`.
- وضع `real` يحتاج تثبيت `yfinance` (موجود في requirements كحزمة اختيارية) واتصالاً بالإنترنت.

## الـ 21 Agent | The 21 Agents

| # | Agent | الدور | الوظيفة |
|---|-------|------|---------|
| 01 | Master Orchestrator | Orchestration | تنسيق دورة التحليل→التنفيذ الكاملة لكل رمز |
| 02 | Scheduler | Orchestration | إطلاق دورة كاملة كل فاصل زمني محدد |
| 03 | Health Monitor | Orchestration | مراقبة صحة وسرعة وأخطاء كل الـ Agents |
| 04 | Data Feed | Executive | جلب/توليد بيانات OHLCV (محاكي أو حقيقي) |
| 05 | Data Quality | Analytical | فحص وتنظيف البيانات (NaN، فجوات، أسعار خاطئة) |
| 06 | Feature Engineer | Analytical | بناء متجه المؤشرات (MA/RSI/MACD/ATR/ADX/...) |
| 07 | Trend Analyst | Analytical | اتجاه السوق عبر تقاطع SMA + قوة ADX |
| 08 | Momentum Analyst | Analytical | زخم عبر RSI و MACD و Stochastic |
| 09 | Volatility Analyst | Analytical | انضغاط/تمدد Bollinger + سياق ATR |
| 10 | Volume Analyst | Analytical | تأكيد الحركة عبر OBV و VWAP |
| 11 | Pattern Analyst | Analytical | أنماط الشموع (Engulfing/Hammer) وكسر المستويات |
| 12 | Mean Reversion | Analytical | ارتداد السعر عند انحراف Z-Score متطرف |
| 13 | Sentiment Analyst | Analytical | شعور السوق (وكيل أخبار جاهز للربط بـ API) |
| 14 | Anomaly Detection | Analytical | كشف عوائد شاذة إحصائياً وخفض الثقة |
| 15 | Regime Detection | Analytical | تصنيف نظام السوق وضبط أوزان التصويت |
| 16 | Signal Aggregator | Analytical | دمج الأصوات التسعة في قرار نهائي + ثقة |
| 17 | Risk Manager | Executive | تحجيم المراكز، VaR، حد أقصى للتعرض، رفض الصفقات |
| 18 | Portfolio | Executive | النقد، المراكز، PnL، سجل الصفقات، منحنى رأس المال |
| 19 | Order Execution | Executive | تنفيذ الأوامر بانزلاق سعري وعمولة |
| 20 | Backtester | Executive | إعادة تشغيل تاريخية بدون lookahead + مقارنة buy-and-hold |
| 21 | Reporting | Analytical | Sharpe/Sortino/Drawdown/Win Rate/Profit Factor |

التفاصيل الكاملة في [docs/AGENTS.md](docs/AGENTS.md) والبنية في [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## REST API

| Endpoint | Method | الوظيفة |
|----------|--------|---------|
| `/api/state` | GET | الحالة الكاملة (أسعار، إشارات، Agents، محفظة) |
| `/api/cycles/{n}` | POST | تشغيل n دورة يدوياً |
| `/api/config` | POST | تبديل مصدر البيانات (يُرفض 409 مع مراكز مفتوحة) |
| `/api/backtest` | POST | بدء اختبار تاريخي كخلفية غير معطلة |
| `/api/backtest/status` | GET | حالة/نتيجة الـ Backtest |
| `/api/health` | GET | فحص جاهزية المحرك |

## الإعدادات | Configuration

`config/config.json`:

```json
{
  "source": "simulator",
  "symbols": ["BTC/USD", "AAPL", "EUR/USD"],
  "initial_capital": 100000,
  "symbol_class": {"BTC/USD": "crypto", "AAPL": "equity", "EUR/USD": "fx"},
  "class_costs": {
    "crypto": {"commission_bps": 10.0, "slippage_bps": 4.0},
    "equity": {"commission_bps": 1.0, "slippage_bps": 2.0},
    "fx": {"commission_bps": 0.0, "slippage_bps": 0.5}
  },
  "bar_minutes": 1,
  "real_period": "5d",
  "real_interval": "1m",
  "cycle_seconds": 1.5,
  "max_position_pct": 0.25
}
```

## بنية المشروع | Project structure

```
quantitative-engine/
├── backend/
│   ├── run.py               # نقطة التشغيل (مجدول + FastAPI)
│   ├── api/server.py        # REST API
│   └── engine/
│       ├── engine.py        # حلقة الدورات + snapshot + backtest خلفي
│       ├── pipeline.py      # تجميع الـ 21 Agent
│       ├── bus.py           # EventBus داخلي
│       ├── base_agent.py    # الصنف الأساسي لكل Agent
│       ├── indicators.py    # مؤشرات فنية (pandas)
│       ├── data/            # محاكي Student-t + GARCH + تغذية yfinance
│       └── agents/          # 21 ملف: agent_01 ... agent_21
├── frontend/                # لوحة تحكم Next.js + Recharts
├── config/config.json       # إعدادات المحرك
├── docs/                    # AGENTS.md + ARCHITECTURE.md
└── requirements.txt
```

## الترخيص | License

MIT
