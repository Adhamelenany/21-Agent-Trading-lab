# Quantitative Engine — مختبر التداول الكمي | Quantitative Trading Lab

مختبر تداول كمي متكامل يعمل بـ **21 وكيل ذكي (Agent)**، لكل واحد وظيفة تحليلية أو تنفيذية، بلغة **Python** للمحرك و **JavaScript/Next.js** للوحة التحكم.

A full quantitative-trading lab powered by **21 agents** (each with its own analytical or executive function): a **Python** engine + a **Next.js** dashboard.

## ما الجديد في v1.1 | What's new in v1.1

نتيجة مراجعة نقدية صارمة للكود، أُصلحت التسعة نقاط التالية (مع 20 اختبار وحدة/عكسي جديد في `backend/tests/`):

1. **الاختبار العكسي (falsification test)**: المحرك الآن يُختبر على مشيئة عشوائية — لا يجوز أن يبدو رابحاً على ضوضاء، ويجب أن يصدر إشارات اتجاهية أكثر على سلسلة اتجاهية منها على عشوائية (`test_random_walk_does_not_print_money`).
2. **الباك-تست يمرر نفس الـ pipeline الحي** شمعةً بشمعة (كان يختبر استراتيجية موازية مختلفة)، مع **مقارنة buy-and-hold** إلزامية لكل نتيجة.
3. **تجميع الأصوات في عائلات إشارة**: الأصوات المرتبطة (trend/momentum/sentiment…) تُحتسب مرة واحدة كعائلة، و regime/anomaly أصبحا مُعدِّلين لا مصوّتين — أُصلح خلل تخفيف الناتج في المقام.
4. **التنفيذ عند open الشمعة التالية** عبر طابور أوامر، لا عند close الشمعة التي أنتجت الإشارة (كان انحياز lookahead).
5. **إدارة مخاطر حقيقية**: تفعيل `risk_per_trade` (تحجيم بمسافة 2σ)، سقف تعرض إجمالي عبر كل الرموز `gross_exposure_cap`، وقاطع تراجع تلقائي `max_drawdown_pct` (10%) بحالة رجوع (hysteresis).
6. **حفظ الحالة (persistence)** إلى JSON + قفل تزامن `threading.Lock` حول كل نقاط دخول المحرك + API key اختياري (`api_key` في config، حماية نقاط POST عبر `X-API-Key`).
7. **بذرة المحاكي حتمية فعلاً**: `zlib.crc32(symbol)` بدل `hash()` المعشوَن لكل عملية تشغيل.
8. **إصلاح RSI الحقيقي**: سلسلة صاعدة بحتة كانت تُعيد 50 بدل 100 (NaN مُقنَّع بـ `fillna`) — اكتشفه اختبار الوحدة الجديد.
9. **20 اختباراً** للمؤشرات، وعقد المجمّع، وحواجز المخاطر، والتنفيذ المؤجل، والحفظ/الاستعادة.

> ⚠️ للتعليم والبحث فقط — ليس نصيحة استثمارية | For education & research only — not investment advice.

---

## المميزات | Features

- محرك بايثون بـ 21 Agent: تحليل فني، تذبذب، حجم، أنماط شموع، ارتداد للمتوسط، شعور، كشف شذوذ، كشف نظام السوق، تجميع إشارات، إدارة مخاطر، محفظة، تنفيذ، اختبار تاريخي، وتقارير.
- مصدران للبيانات: **محاكي أسعار GBM** يعمل دون إنترنت، و **بيانات حقيقية** عبر `yfinance` (زر تبديل في اللوحة).
- لوحة تحكم Next.js: شارت الأسعار، جدول الـ 21 Agent، إشارات التداول، المحفظة و PnL، ومنحنى رأس المال.
- اختبار تاريخي (Backtest) مدمج + مقاييس أداء: Sharpe, Sortino, Max Drawdown, Win Rate, Profit Factor.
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
| 20 | Backtester | Executive | إعادة تشغيل تاريخية متجهية بدون lookahead |
| 21 | Reporting | Analytical | Sharpe/Sortino/Drawdown/Win Rate/Profit Factor |

التفاصيل الكاملة في [docs/AGENTS.md](docs/AGENTS.md) والبنية في [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## REST API

| Endpoint | Method | الوظيفة |
|----------|--------|---------|
| `/api/state` | GET | الحالة الكاملة (أسعار، إشارات، Agents، محفظة) |
| `/api/cycles/{n}` | POST | تشغيل n دورة يدوياً |
| `/api/config` | POST | تبديل مصدر البيانات `{"source": "simulator"|"real"}` |
| `/api/backtest` | POST | تشغيل اختبار تاريخي لكل الرموز |
| `/api/health` | GET | فحص جاهزية المحرك |

## الاختبارات | Tests

```bash
# من جذر المستودع: 20 اختبار وحدة + اختبار عكسي (falsification)
python -m pytest backend/tests/test_engine_suite.py -v
```

## الإعدادات | Configuration

`config/config.json`:

```json
{
  "source": "simulator",
  "symbols": ["BTC/USD", "AAPL", "EUR/USD"],
  "initial_capital": 100000,
  "commission_bps": 5,
  "slippage_bps": 2,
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
│   ├── tests/               # 20 اختبار وحدة + اختبار عكسي
│   └── engine/
│       ├── engine.py        # حلقة الدورات + snapshot + persistence
│       ├── pipeline.py      # تجميع الـ 21 Agent
│       ├── bus.py           # EventBus داخلي
│       ├── base_agent.py    # الصنف الأساسي لكل Agent
│       ├── indicators.py    # مؤشرات فنية (pandas)
│       ├── data/            # محاكي GBM + تغذية yfinance
│       └── agents/          # 21 ملف: agent_01 ... agent_21
├── frontend/                # لوحة تحكم Next.js + Recharts
├── config/config.json       # إعدادات المحرك
├── docs/                    # AGENTS.md + ARCHITECTURE.md
└── requirements.txt
```

## الترخيص | License

MIT
