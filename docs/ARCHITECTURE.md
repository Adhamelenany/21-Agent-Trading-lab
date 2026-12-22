# Architecture — بنية المحرك

## Overview

```
┌────────────────────────────── Next.js Dashboard (JS) ─────────────────────────────┐
│  PriceChart (سهم واحد لكل شمعة) | SignalsPanel | PortfolioPanel | BacktestPanel   │
└───────────────────────────────────────▲───────────────────────────────────────────┘
                                        │ fetch /api/state every 2s (Next rewrites → :8000)
┌───────────────────────────────────────┴───────────────────────────────────────────┐
│                              FastAPI (backend/api/server.py)                      │
│  GET /api/state  POST /api/cycles/{n}  POST /api/config  POST /api/backtest       │
│  GET /api/backtest/status  POST /api/research  GET /api/research/status           │
│  GET /api/health                                                                 │
├───────────────────────────────────────────────────────────────────────────────────┤
│                              Engine (backend/engine/engine.py)                    │
│  scheduler thread → engine.step() → run_cycle()                                   │
│    · حارس الشمعة الجديدة: symbol يُحلّل فقط عند bar_ts جديد                         │
│    · MTM قبل أي قرار: إعادة تقييم كل المراكز بالأسعار الأخيرة أولاً                │
│  backtest thread  → run_backtest() — بلا قفل المحرك، طقم وكلاء معزول (R2)          │
│  research thread  → run_research_suite() — إبطال + طيات + مونت كارلو معزولة        │
├───────────────────────────────────────────────────────────────────────────────────┤
│   EventBus (bus.py) ── مخرجات الوكلاء agent.<id>                                  │
│                                                                                   │
│   Orchestration: 01 orchestrator · 02 scheduler · 03 monitor                      │
│   Data:          04 data_feed(+news) · 05 data_quality · 06 feature_engineer      │
│   Analytical:    07 trend · 08 momentum · 09 volatility · 10 volume               │
│                  11 pattern · 12 mean_reversion · 13 sentiment                    │
│                  14 anomaly · 15 regime · 16 aggregator                           │
│   Executive:     17 risk_manager · 18 portfolio · 19 execution · 20 backtest      │
│   Reporting:     21 report                                                        │
├───────────────────────────────────────────────────────────────────────────────────┤
│  Data sources: MarketSimulator (t(6)+GARCH، مسار توليد واحد) | RealDataFeed       │
│                (yfinance) | NewsFeed (RSS قياسي، كاش 5 دقائق، فشل رشيق)           │
│  Research:     Research Validation Lab — إبطال + WF + MC + إجهاد التكاليف         │
└───────────────────────────────────────────────────────────────────────────────────┘
```

## Key design decisions

- **BaseAgent contract**: كل Agent يرث `BaseAgent` ويطبق `process(ctx)`؛ الإطار يتكفل
  بالحالة والتوقيت والنشر على الـ bus وsnapshot للـ API. منذ v1.4 يخرج كل محلل
  بعقد موحد: `evidence` و`horizon` و`invalidation` و`abstain_reason` — الامتناع
  قيمة من الدرجة الأولى لا تصوّت على خصائص تالفة.
- **Context object**: تمر الدورة كلها عبر `ctx` (bars, features, news, votes, signal,
  order_result, last_bar_ts) فلا يحتاج أي Agent معرفة بالآخرين إلا عبر الـ ctx.
- **New-bar guard (R3/R6)**: الـ orchestrator يشغّل data_feed أولاً؛ إذا لم يتغير
  `bar_ts` للرمز عن آخر دورة، تُكبت الدورة كلياً (تحليل + طوابير أوامر). شمعة واحدة
  = إشارة واحدة مختومة بـ `bar_ts` = سهم واحد على اللوحة.
- **Safety first (v1.4)**: Risk Manager يقرأ `signal_strength` (قوة إجماع غير
  معايَرة، ليست احتمال نجاح)، وبوابة جودة البيانات تحجب أي **تعرّض جديد** على
  بيانات متدهورة مع السماح دائماً بأوامر تقليص المخاطر (الوقف وتصفية القاطع
  تعملان قبل البوابة)، الوقف يُفحص داخل الشمعة (open/low/high) ويُملأ عند افتتاح
  الشمعة التالية بانزلاق وقف، وقاطع التراجع يصفّي المراكز فلا يكتفي بالحجب.
- **Orders are targets**: أوامر الدخول أهداف موقّعة وأوامر الإغلاق تُشتق من الموقع
  الحالي وقت الملء — إعادة التسوية تمنع فتح مواقف مضاعفة في الاتجاه الخطأ.
- **No lookahead**: الباكتيست يزيح التنفيذ bar واحداً للأمام ويطبق عمولة + انزلاق
  لكل فئة أصول، ومقاييس Win Rate / Profit Factor تُحسب على **round trips مكتملة
  صافيةً من كل العمولات**.
- **Backtest isolation (R2/P2 #2)**: `_isolated_agents()` يبني طقم وكلاء كاملاً
  للاختبار، ويستبدل المحفظة وطابور التنفيذ بنسخة **محفظة مشتركة** واحدة لكل
  الرموز؛ `run_backtest` لا يمس قفل المحرك — قفل منفصل يمنع اختبارين متوازيين
  فقط، والحلقة الحية تستمر أثناءه.
- **Research Validation Lab (P2/v1.4)**: `/api/research` يشغّل على طقم وكلاء
  معزول: إبطال تراكمي للعائلات (كل عائلة تُضاف وتُقاس قيمتها)، طيات walk-forward
  متتالية بلا حمل حالة، مونت كارلو bootstrap كتلي (نطاق p5–p95)، إجهاد التكاليف
  (إعادة تشغيل نفس الاختبار عند 1x/1.5x/2x)، وتقسيم الأداء حسب نظام السوق لكل
  رمز — كل ذلك في خيط منفصل لا يمس الحلقة الحية.
- **Dual + diverse data sources (P2 #4)**: محاكي t(6)+GARCH بمسار توليد واحد
  (`_next_row` يبني الـ bootstrap وكل خطوة حية بنفس القواعد — R1)، أسعار حقيقية
  عبر yfinance، وعناوين أخبار RSS لوكيل الشعور مع fallback صريح عند غيابها.
- **JSON-safe snapshots**: كل مخرج Agent قابل للتسلسل JSON مباشرة ليصل إلى اللوحة
  دون تحويلات؛ الـ snapshot يتضمن `candle_guard` و`last_bar_ts` و`health`.

## Failure isolation

أي Agent يفشل لا يوقف الدورة: `BaseAgent.run()` يلتقط الاستثناء، يسجل
`status=error` و`last_error`، وتكمل بقية الـ Agents عملها؛ لوحة المراقبة (03)
تعرض الخطأ فوراً في الـ snapshot عبر `health`.
