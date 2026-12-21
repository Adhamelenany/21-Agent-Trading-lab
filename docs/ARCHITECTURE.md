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
│  GET /api/backtest/status        GET /api/research        GET /api/health         │
├───────────────────────────────────────────────────────────────────────────────────┤
│                              Engine (backend/engine/engine.py)                    │
│  scheduler thread → engine.step() → run_cycle()                                   │
│    · حارس الشمعة الجديدة: symbol يُحلّل فقط عند bar_ts جديد                         │
│    · fault bell: note_fault() ← حلقة run.py، يُمسح بأول دورة ناجحة (R5)            │
│  backtest thread  → run_backtest() — بلا قفل المحرك، طقم وكيلين معزول (R2)        │
├───────────────────────────────────────────────────────────────────────────────────┤
│   EventBus (bus.py) ── agent.<id> outputs + trade.closed (تقييم ذاكرة الوكلاء)    │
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
│  Research:     ResearchLedger (state/research.json) — قبول/رفض موثق               │
└───────────────────────────────────────────────────────────────────────────────────┘
```

## Key design decisions

- **BaseAgent contract**: كل Agent يرث `BaseAgent` ويطبق `process(ctx)`؛ الإطار يتكفل
  بالحالة والتوقيت والنشر على الـ bus وsnapshot للـ API. منذ v1.3 يعلن كل محلل
  `hypothesis` ويحتفظ `memory` خاصة (أصوات + تقييمات `trade.closed`).
- **Context object**: تمر الدورة كلها عبر `ctx` (bars, features, news, votes, signal,
  order_result, last_bar_ts) فلا يحتاج أي Agent معرفة بالآخرين إلا عبر الـ ctx.
- **New-bar guard (R3/R6)**: الـ orchestrator يشغّل data_feed أولاً؛ إذا لم يتغير
  `bar_ts` للرمز عن آخر دورة، تُكبت الدورة كلياً (تحليل + طوابير أوامر). شمعة واحدة
  = إشارة واحدة مختومة بـ `bar_ts` = سهم واحد على اللوحة.
- **Fault bell re-armed (R5)**: حلقة `run.py` تلتقط استثناءات الدورة وتستدعي
  `engine.note_fault()` — الحلقة لا تموت، الإنذار النشط يظهر في `alarms` ويُمسح
  بأول دورة ناجحة، مع إنذار stall عند انعدام الدورات > 5×الفاصل.
- **Safety first**: Risk Manager يرفض أي إشارة ثقتها < 0.20، يرسّخ وقفاً بأفق
  `max(σ×√H, ATR%×2)` عند الدخول، يمنع انقلاب/تقليص مركز أحدث من
  `min_holding_bars` (الوقف والقاطع يتنافيان من الحظر)، يُسوّي المراكز عند تفعيل
  قاطع التراجع، ويسمح **دائماً** بالأوامر المقلّلة للتعرض عند سقف الـ gross.
- **Orders are targets**: أوامر الدخول أهداف موقّعة وأوامر الإغلاق تُشتق من الموقع
  الحالي وقت الملء — إعادة التسوية تمنع فتح مواقف مضاعفة في الاتجاه الخطأ.
- **No lookahead**: الباكتيست يزيح التنفيذ bar واحداً للأمام ويطبق عمولة + انزلاق
  لكل فئة أصول، ومقاييس Win Rate / Profit Factor تُحسب على **round trips مكتملة
  صافيةً من كل العمولات**.
- **Backtest isolation (R2/P2 #2)**: `build_agents()` يبني طقم 21 وكيل كاملاً
  للاختبار (محفظة، طابور، مجمّع، ذكريات خاصة)؛ `run_backtest` لا يمس قفل المحرك
  — قفل منفصل يمنع اختبارين متوازيين فقط، والحلقة الحية تستمر أثناءه.
- **Validation modes (P2 #5)**: `replay` + `out_of_sample` (تقسيم 70/30) +
  `walk_forward` (طيات منفصلة بلا حمل حالة) + `monte_carlo` (bootstrap كتلي →
  نطاق p5–p95 واحتمال خسارة)، وكل تشغيل مكتمل يُوثّق في سجل التجارب بقرار.
- **Dual + diverse data sources (P2 #4)**: محاكي t(6)+GARCH بمسار توليد واحد
  (`_next_row` يبني الـ bootstrap وكل خطوة حية بنفس القواعد — R1)، أسعار حقيقية
  عبر yfinance، وعناوين أخبار RSS لوكيل الشعور مع fallback صريح عند غيابها.
- **JSON-safe snapshots**: كل مخرج Agent قابل للتسلسل JSON مباشرة ليصل إلى اللوحة
  دون تحويلات؛ الـ snapshot يتضمن `alarms` و`last_bar_ts` وملخص `research`.

## Failure isolation

أي Agent يفشل لا يوقف الدورة: `BaseAgent.run()` يلتقط الاستثناء، يسجل
`status=error` و`last_error`، وتكمل بقية الـ Agents عملها؛ لوحة المراقبة (03)
تعرض الخطأ فوراً. حتى فشل الحلقة نفسها لم يعد يوقف المحرك — جرس العطل يرنّ
ويُعاد تسليحه تلقائياً.
