# Quantitative Engine — مختبر التداول الكمي | Quantitative Trading Lab

مختبر تداول كمي متكامل يعمل بـ **21 وكيل ذكي (Agent)**، لكل واحد وظيفة تحليلية أو تنفيذية، بلغة **Python** للمحرك و **JavaScript/Next.js** للوحة التحكم.

A full quantitative-trading lab powered by **21 agents** (each with its own analytical or executive function): a **Python** engine + a **Next.js dashboard**.

> ⚠️ **للتعليم والبحث فقط — ليس نظام تداول حقيقي ولا نصيحة استثمارية** | **Education & research only — NOT a live-trading system and not investment advice.**
>
> جرّب المشروع بأموال وهمية فقط. بعد المراجعة النقدية العكسية v1.2 نعلم ونقر: (1) الـ 9 محللين يقرؤون **نفس سلسلة الأسعار** — بعد التجميع العائلي المصدر الفعلي للإشارات ≈ إشارتان مرتبطتان لا 21 مصدراً مستقلاً؛ (2) بيانات الوضع الحقيقي (`yfinance` مجاني) تصلح للاستكشاف لا للتحقق الإحصائي؛ (3) كل الأرقام المعروضة على بيانات 1 دقيقة معلّقة على تردد الشموع المضبوط في `bar_minutes`. لا تشغّل هذا بأموال حقيقية.
>
> Run with paper money only. After the adversarial v1.2 review we state plainly: the 9 analysts all read the **same price series** (after family aggregation the true signal sources ≈ 2 correlated signals, not 21 independent ones), the free yfinance window is for exploration, not statistical validation, and every displayed metric is annualized on the configured bar frequency (`bar_minutes`).

## ما الجديد في v1.3 | What's new in v1.3

مراجعة تشغيلية ثالثة — R1..R6 + قائمة P2 كاملة، مع **44 اختباراً** (كانت 28):

1. **مزامنة مسارات توليد الشموع الأربعة (R1)**: التاريخ الابتدائي للمحاكي وخطوة `step()` الحية كانت **مولّدين مختلفين** (فوائل عشوائية وحجم lognormal مقابل فوائل ثابتة 0.1%) — أي إحصاء معايَر على الـ bootstrap كان ينحرف فور بدء البارات الحية. الآن مسار توليد واحد (`_next_row`) يبني الاثنين، مع اختبار انحدار سريع يتحقق من تطابق schema/dtypes/الفوائل والحتمية عبر إعادة التشغيل.
2. **إخلاء قفل المحرك من الـ backtest (R2)**: الـ replay كان يمسك `engine._lock` دقائق فيجمّد كل شيء. الآن يبني **طقم 21 وكيل معزولاً بالكامل** (`build_agents`) ولا يمس القفل أصلاً — قفل منفصل يمنع تشغيل اختبارين معاً فقط، والدورات الحية تستمر أثناء الاختبار. اختبار جديد يثبت عدم المساس بالنقد/المراكز/السجل/الإشارات الحية.
3. **حارس الشمعة الجديدة (R3)**: المحرك كان يعمل كل 1.5 ثانية حتى في الوضع الحقيقي حيث تصل الشمعة الجديدة كل دقيقة — نفس الشمعة كانت تولّد إشارات وأوامر مكررة. الآن الـ orchestrator يقارن طابع آخر شمعة مع آخر شمعة معالَجة لكل رمز ويكبت الدورة إلا عند شمعة جديدة. **شمعة واحدة ← دورة واحدة ← إشارة واحدة**.
4. **أفق الوقف + فترة احتفاظ دنيا (R4)**: الوقف كان 2σ لشمعة واحدة — يُضرب حتماً في الاحتفاظ المتعدد الشموع. الآن `stop_dist = max(2σ×√H, ATR%×المضاعف)` مع `H = stop_horizon_bars` (30 افتراضياً)، والتحجيم يتبعه تلقائياً. وتضيف `min_holding_bars` (10) حق النقض على الانقلابات الإجماعية لمرحلة شابة — الوقف والقاطع يعملان فوراً دائماً.
5. **إعادة تسليح جرس العطل (R5)**: حلقة الجدولة كانت تموت صامتة عند أي استثناء خارج `BaseAgent.run` — الجرس يرن مرة والمحرك ميت. الآن `run.py` يلتقط الخطأ ويرنّ `note_fault()` ويكمل، وال latch يُمسح بأول دورة ناجحة، والمراقب يعيد إصدار الإنذار في كل snapshot ما دام نشطاً + إنذار توقف (stall) عند انعدام الدورات > 5×الفاصل.
6. **سهم واحد لكل دورة (R6)**: الإشارة الآن مختومة بـ `bar_ts` الشمعة التي ولدتها، ولوحة الأسعار ترسم سهمها **مثبتاً على تلك الشمعة** — لا تكرار مهما تكرر الاستطلاع، ولا سهم للحالة المحايدة.
7. **أخبار حقيقية لوكيل Sentiment (P2 #4)**: تغذية RSS حقيقية (Yahoo Finance، مكتبة قياسية فقط، كاش 5 دقائق) + معجم مالي للتحليل، مع fallback سعري صريح التسمية عند غياب الأخبار — لم يعد وكيل "الشعور" يتنكر في حركة السعر.
8. **استقلالية الوكلاء + ذاكرة بحثية (P2 #3)**: كل محلل الآن يعلن **فرضيته القابلة للتكذيب** (`hypothesis`) ويحتفظ بـ **ذاكرة خاصة** (`memory`): أصواته لكل رمز، وعند كل إغلاق صفقة كاملة يصدر الـ portfolio حدث `trade.closed` على الـ bus فيقيّم كل وكيل صوته الأخير بنفسه — لا حالة مشتركة.
9. **التحقق العميق (P2 #5)**: الـ backtest الآن يشغّل **Out-of-Sample** (تقسيم 70/30 بمقارنة IS/OOS)، **Walk-Forward** (4 طيات منفصلة بلا حمل حالة)، و**Monte Carlo** (bootstrap كتلي — نطاق p5..p95 لرأس المال النهائي واحتمال الخسارة) — إضافة إلى مقارنة buy-and-hold.
10. **مقاييس الصفقات المكتملة صافيةً من التكاليف (P2 #6)**: Win Rate وProfit Factor كانا يُحسبان على الملء الفردي (تكرار الخروج الجزئي وتجاهل عمولة الدخول). الآن كل إغلاق كامل يولّد **round trip** (عمولة حياة المركز كاملة، PnL صافٍ، مدة الاحتفاظ) والمقاييس تُبنى عليه + **ملخص محفظة متعدد الأصول** للـ backtest.
11. **السماح بتقليل المراكز عند حد التعرض (P2 #5-fix)**: سقف التعرض الإجمالي كان يرفض **أي** أمر — بما فيه الإغلاق/الانقلاب المقلّل للمخاطر فيحبس التعرض عند السقف. الآن الأوامر المقلّلة تمر دائماً، والسقف يعاقب الإضافة فقط.
12. **سجل التجارب (P2 #8)**: كل backtest مكتمل يُوثَّق تلقائياً في `state/research.json` (فرضية، اختبار، نتيجة، قرار **accepted/rejected** مع السبب) ويُعرض عبر `GET /api/research` وفي الـ snapshot — الأساس الموثق لقبول أي فكرة أو رفضها.

> تفاصيل مراجعتي v1.2 وv1.1 أدناه | v1.2 and v1.1 notes below.

## ما الجديد في v1.2 | What's new in v1.2

1. **تصحيح التعويض السنوي للمقاييس (annualization)**: كان Sharpe يُحسب بـ `sqrt(252)` على عوائد شموع 1 دقيقة — رقم خاطئ بعامل ~19.75×. الآن يُعوّض حسب تردد الشموع (`bar_minutes` → `bars_per_year`)، ويُعرض `sharpe_per_bar` معه، و`volatility_pct` صارت سنوية فعلاً.
2. **وقف خسارة مُنفّذ فعلاً**: كل أمر دخول يحمل `stop_dist`، المحفظة ترسّخ `stop_price` عند الملء، ومدير المخاطر يُصدر إغلاقاً كاملاً عند كسره.
3. **قاطع التراجع يُسوّي المراكز**: يُصدر أوامر تصفية و`breaker_tripped` يُحفظ في state.json.
4. **الأوامر أهداف لا دلتا + إعادة تسوية وقت الملء**: أوامر الإغلاق تُشتق من الموقع الحالي عند الملء، وأوامر الدخول أهداف موقّعة يُعاد حساب delta ضد الموقع الفعلي.
5. **مفاتيح regime عائليّة فعلاً**: أوزان العائلات في المجمّع أصبحت مربوطة فعلاً.
6. **محاكي بأذرع سمينة + تجمّع تذبذب**: ابتكارات Student-t(6) + GARCH(1,1) — مسارا الشذوذ والـ high_volatility صارا محتبسين بالاختبارات.
7. **تكاليف لكل فئة أصول**: `symbol_class` + `class_costs` في config.
8. **الـ Backtest يعمل كخلفية + واجهة كاملة**: `POST /api/backtest` يبدأ خيطاً خلفياً و`GET /api/backtest/status` للنتيجة.
9. **حظر تبديل المصدر مع مراكز مفتوحة**: 409 مع رسالة واضحة.
10. **بيانات حقيقية أطول + اختبارات**: نافذة `real` 5 أيام من شموع الدقيقة.

## ما الجديد في v1.1 | What's new in v1.1

1. **الاختبار العكسي (falsification test)**: لا يجوز أن يبدو المحرك رابحاً على ضوضاء، ويجب أن يصدر إشارات اتجاهية أكثر على سلسلة اتجاهية منها على عشوائية.
2. **الباك-تست يمرر نفس الـ pipeline الحي** شمعةً بشمعة، مع مقارنة buy-and-hold إلزامية.
3. **تجميع الأصوات في عائلات إشارة** + regime/anomaly مُعدّلان لا مصوّتان.
4. **التنفيذ عند open الشمعة التالية** عبر طابور أوامر.
5. **إدارة مخاطر حقيقية**: تحجيم، سقف تعرض إجمالي، قاطع تراجع بحالة رجوع.
6. **حفظ الحالة + قفل تزامن + API key اختياري**.
7. **بذرة المحاكي حتمية فعلاً** (`zlib.crc32`).
8. **إصلاح RSI الحقيقي**.
9. **20 اختباراً** للمؤشرات وعقود المحرك.

---

## المميزات | Features

- محرك بايثون بـ 21 Agent: تحليل فني، تذبذب، حجم، أنماط شموع، ارتداد للمتوسط، **شعور من أخبار حقيقية**، كشف شذوذ، كشف نظام السوق، تجميع إشارات، إدارة مخاطر، محفظة، تنفيذ، اختبار تاريخي، وتقارير — وكل وكيل يعلن **فرضيته** ويحتفظ **بذاكرة بحثية خاصة** تُقيّم على نتائج صفقاته.
- **المحرك يعمل عند شمعة جديدة فقط** (حارس الشمعة الجديدة)، لا كل 1.5 ثانية — لا إشارات أو أوامر مكررة.
- مصادر بيانات متنوعة: محاكي **Student-t + GARCH** بمسار توليد واحد موحّد، أسعار حقيقية عبر `yfinance`، و**عناوين أخبار RSS** لوكيل الشعور.
- اختبار تاريخي **معزول تماماً عن المحرك الحي** بأنماط: replay + **Out-of-Sample + Walk-Forward + Monte Carlo**، مع ملخص محفظة متعدد الأصول، وسجل تجارب يقبل/يرفض تلقائياً.
- وقف خسارة بأفق زمني (`σ×√H` أو ATR) + فترة احتفاظ دنيا + قاطع تراجع يُسوّي المراكز + تكاليف لكل فئة أصول + سماح دائم بتقليل المراكز عند حد التعرض.
- مقاييس على **الصفقات المكتملة صافيةً من كل العمولات** + تعويض سنوي مضبوط على تردد الشموع.
- جرس عطل يعيد تسليح نفسه (الإنذار النشط + إنذار التوقف + تاريخ الأعطال في `alarms`).
- REST API كامل عبر FastAPI (توثيق تفاعلي على `/docs`) + لوحة Next.js.

## البدء السريع | Quickstart

### 1) المحرك الخلفي (Python)

```bash
cd backend
pip install -r ../requirements.txt
python run.py
# API: http://localhost:8000  — Swagger: http://localhost:8000/docs
```

> لبداية نظيفة تماماً (محفظة صفرية): احذف `backend/state/state.json` و`backend/state/research.json` قبل التشغيل.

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
- وضع `real` يحتاج تثبيت `yfinance` واتصالاً بالإنترنت.
- الأخبار تعمل في الوضعين (`news_enabled` في config)، وعند غيابها يعود وكيل الشعور لوكيل السعر الصريح.

## الـ 21 Agent | The 21 Agents

| # | Agent | الدور | الوظيفة |
|---|-------|------|---------|
| 01 | Master Orchestrator | Orchestration | تنسيق دورة التحليل→التنفيذ لكل رمز **عند شمعة جديدة فقط** |
| 02 | Scheduler | Orchestration | إطلاق دورة كاملة كل فاصل زمني محدد |
| 03 | Health Monitor | Orchestration | مراقبة الصحة والأخطاء + **جرس العطل والإنذارات** |
| 04 | Data Feed | Executive | بيانات OHLCV (محاكي/حقيقي) + **عناوين الأخبار** + طابع `bar_ts` |
| 05 | Data Quality | Analytical | فحص وتنظيف البيانات (NaN، فجوات، أسعار خاطئة) |
| 06 | Feature Engineer | Analytical | بناء متجه المؤشرات (MA/RSI/MACD/ATR/ADX/...) |
| 07 | Trend Analyst | Analytical | اتجاه السوق عبر تقاطع SMA + قوة ADX |
| 08 | Momentum Analyst | Analytical | زخم عبر RSI و MACD و Stochastic |
| 09 | Volatility Analyst | Analytical | انضغاط/تمدد Bollinger + سياق ATR |
| 10 | Volume Analyst | Analytical | تأكيد الحركة عبر OBV و VWAP |
| 11 | Pattern Analyst | Analytical | أنماط الشموع (Engulfing/Hammer) وكسر المستويات |
| 12 | Mean Reversion | Analytical | ارتداد السعر عند انحراف Z-Score متطرف |
| 13 | Sentiment Analyst | Analytical | **تحليل عناوين الأخبار الفعلية** (معجم مالي) مع fallback سعري صريح |
| 14 | Anomaly Detection | Analytical | كشف عوائد شاذة إحصائياً وخفض الثقة |
| 15 | Regime Detection | Analytical | تصنيف نظام السوق وضبط أوزان التصويت |
| 16 | Signal Aggregator | Analytical | دمج الأصوات في قرار نهائي + ثقة |
| 17 | Risk Manager | Executive | تحجيم بأفق الوقف، فترة احتفاظ دنيا، سقف تعرض (يسمح بالتقليل)، رفض الصفقات |
| 18 | Portfolio | Executive | النقد، المراكز، PnL، سجل الصفقات، **الصفقات المكتملة (round trips)** |
| 19 | Order Execution | Executive | تنفيذ الأوامر بانزلاق سعري وعمولة عند open الشمعة التالية |
| 20 | Backtester | Executive | replay معزول + **OOS / Walk-Forward / Monte Carlo** + توثيق القرار |
| 21 | Reporting | Analytical | Sharpe/Sortino/Drawdown/Win Rate (مكتملة، صافية)/Profit Factor |

التفاصيل الكاملة في [docs/AGENTS.md](docs/AGENTS.md)، البنية في [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)، وسجل التجارب في [docs/EXPERIMENTS.md](docs/EXPERIMENTS.md).

## REST API

| Endpoint | Method | الوظيفة |
|----------|--------|---------|
| `/api/state` | GET | الحالة الكاملة (أسعار، إشارات، Agents، محفظة، **alarms، research، last_bar_ts**) |
| `/api/cycles/{n}` | POST | تشغيل n دورة يدوياً |
| `/api/config` | POST | تبديل مصدر البيانات (يُرفض 409 مع مراكز مفتوحة) |
| `/api/backtest` | POST | بدء اختبار تاريخي كخلفية، مع `{bars, modes}` اختيارية |
| `/api/backtest/status` | GET | حالة/نتيجة الـ Backtest |
| `/api/research` | GET | **سجل التجارب** (الفرضيات المقبولة/المرفوضة) |
| `/api/health` | GET | فحص جاهزية المحرك + الإنذارات النشطة |

أنماط الـ backtest المقبولة: `replay`, `out_of_sample`, `walk_forward`, `monte_carlo` (الافتراضي: الأربعة من config).

## الإعدادات | Configuration

`config/config.json`:

```json
{
  "source": "simulator",
  "symbols": ["BTC/USD", "AAPL", "EUR/USD"],
  "initial_capital": 100000,
  "bar_minutes": 1,
  "cycle_seconds": 1.5,
  "max_position_pct": 0.25,
  "risk_per_trade": 0.01,
  "gross_exposure_cap": 0.75,
  "max_drawdown_pct": 0.10,
  "stop_horizon_bars": 30,
  "atr_stop_mult": 2.0,
  "min_holding_bars": 10,
  "news_enabled": true,
  "news_refresh_seconds": 300,
  "research_path": "state/research.json",
  "backtest_modes": ["replay", "out_of_sample", "walk_forward", "monte_carlo"],
  "mc_paths": 200,
  "mc_block": 5,
  "wf_folds": 4,
  "persist_path": "state/state.json"
}
```

## الاختبارات | Tests

```bash
# من جذر المستودع، ببدء نظيف (لا state.json):
rm -f backend/state/state.json backend/state/research.json
python -m pytest backend/tests/test_engine_suite.py -v   # 44 اختباراً
```

## بنية المشروع | Project structure

```
21-Agent-Trading-lab/
├── backend/
│   ├── run.py               # نقطة التشغيل (مجدول بجرس عطل + FastAPI)
│   ├── api/server.py        # REST API (+ /api/research)
│   ├── state/               # state.json + research.json (runtime، غير مرفوع)
│   └── engine/
│       ├── engine.py        # حلقة الدورات + حارس الشمعة + backtest معزول + جرس العطل
│       ├── pipeline.py      # build_agents() / build_engine()
│       ├── research.py      # سجل التجارب (قبول/رفض موثق)
│       ├── bus.py           # EventBus داخلي (incl. trade.closed)
│       ├── base_agent.py    # فرضية + ذاكرة بحثية لكل Agent
│       ├── indicators.py    # مؤشرات فنية (pandas)
│       ├── data/            # محاكي موحد + yfinance + newsfeed RSS
│       └── agents/          # 21 ملف: agent_01 ... agent_21
├── frontend/                # لوحة تحكم Next.js + Recharts (سهم لكل شمعة)
├── config/config.json       # إعدادات المحرك
├── docs/                    # AGENTS.md + ARCHITECTURE.md + EXPERIMENTS.md
└── requirements.txt
```

## الترخيص | License

MIT
