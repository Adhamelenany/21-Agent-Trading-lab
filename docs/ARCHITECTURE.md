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
│  GET /api/health (derived: healthy/degraded/critical + reason codes)              │
├───────────────────────────────────────────────────────────────────────────────────┤
│                              Engine (backend/engine/engine.py)                    │
│  scheduler thread → engine.step() → run_cycle()                                   │
│    · حارس الشمعة النهائية: symbol يُحلّل فقط عند آخر طابع نهائي جديد               │
│    · دورة ثنائية المراحل: fill عند الافتتاح لكل الرموز → تقييم متزامن → قرارات    │
│  backtest thread  → run_backtest() — بلا قفل المحرك، طقم وكلاء معزول (R2)          │
│  research thread  → run_research(modes=[...]) — كل وضع يشغّل تجربته فقط            │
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
│  Data sources: MarketSimulator (t(6)+GARCH، بذور لكل رمز، إطار محدود) | RealDataFeed │
│                (yfinance، finality بالفائق) | NewsFeed (RSS، حداثة + إزالة تكرار)   │
│  Research:     Research Validation Lab — أوضاع صريحة + manifest لكل نتيجة          │
└───────────────────────────────────────────────────────────────────────────────────┘
```

## Key design decisions

- **BaseAgent contract**: كل Agent يرث `BaseAgent` ويطبق `process(ctx)`؛ الإطار يتكفل
  بالحالة والتوقيت والنشر على الـ bus وsnapshot للـ API. منذ v1.4 يخرج كل محلل
  بعقد موحد: `evidence` و`horizon` و`invalidation` و`abstain_reason` — الامتناع
  قيمة من الدرجة الأولى لا تصوّت على خصائص تالفة. منذ v1.5 كل ناتج يحمل
  `status: success/abstain/error/skipped` — الخطأ لا يدخل مقام التصويت أبداً (4.5).
- **Context object**: تمر الدورة كلها عبر `ctx` (bars, features, votes, signal,
  order_result, bar_meta, data_quality_state, agent_failures) فلا يحتاج أي Agent
  معرفة بالآخرين إلا عبر الـ ctx.
- **Final bar guard (v1.5/5.2)**: مفتاح الحارس هو آخر شمعة **نهائية** (finality
  بالفائق: شمعة yfinance الأخيرة غير المكتملة لا تُخدم للقرار أبداً)، وتُكبت الدورة
  عند غياب شمعة نهائية جديدة. شمعة واحدة = إشارة واحدة مختومة بـ `bar_ts`.
- **Safety first (v1.5)**: مدير المخاطر يستخدم عقد RiskDecision — بوابات
  التعارض (3 مستويات: high يحظر، medium يخفض الحجم ×0.5)، الحصة العائلية
  (`min_families_agree` عائلات مستقلة مؤيدة)، بوابة جودة البيانات الراكدة
  (severity monotonic: فساد OHLC/طوابع مكررة/شمعة متقادمة = حظر، نقص الحجم = خصم
  ثقة فقط)، وبوابة فشل الوكلاء الحرجين — والجميع يسمح دائماً بأوامر تقليص/إغلاق
  المخاطر. وقاطع التراجع يصفّي المراكز فلا يكتفي بالحجب.
- **Orders are targets**: أوامر الدخول أهداف موقّعة وأوامر الإغلاق تُشتق من الموقع
  الحالي وقت الملء — إعادة التسوية تمنع فتح مواقف مضاعفة في الاتجاه الخطأ.
- **Intrabar stop fill (v1.5/4.7)**: الوقف يُقيّم داخل نطاق الشمعة نفسها في مرحلة
  الملء: لمس → تنفيذ بسعر الوقف؛ فجوة عبر الوقف عند الافتتاح → تنفيذ بالافتتاح
  (الأسوأ القابل للتنفيذ) — بوقم انزلاق مضاعف، ولا يمنح المحاكي سعراً أفضل بعد
  الارتداد (T12). نموذج التنفيذ معلن كـ OHLC approximation.
- **Split flip ledger (v1.5/4.3)**: الملء العابر للصفر يسجل سجلَّي محاسبة — إغلاق
  الجزء القديم على معرّفه بربحه المحقق ورسمه المخصص ومدته وMAE/MFE، ثم فتح
  المتبقي بمعرّف جديد — الإغلاق الجزئي يحتفظ بنفس المعرف.
- **No lookahead**: التنفيذ عند open الشمعة التالية بوقم signal_ts guard، عمولة +
  انزلاق لكل فئة أصول، ومقاييس Win Rate / Profit Factor على round trips مكتملة
  صافيةً من كل العمولات.
- **Backtest isolation (R2/P2 #2)**: `_isolated_agents()` يبني طقم وكلاء كاملاً
  للاختبار بمحفظة مشتركة واحدة؛ بلا قفل المحرك — والحلقة الحية تستمر أثناءه.
- **Research Validation Lab (v1.5/5.8)**: كل وضع بحثي يشغّل تجربته فقط
  (out_of_sample / walk_forward / monte_carlo / ablation / cost_stress /
  regime_breakdown / asset_attribution)، والمجموعة الكاملة اسمها الصريح
  `research_suite`؛ الوضع المجهول = 400 مع وصف كل وضع؛ وكل نتيجة تحمل
  ExperimentManifest (نسخة الكود، hash الإعدادات، نموذج التكاليف، seed).
  الـ bootstrap هو Politis-Romano حرفياً (أطوال كتل هندسية بمتوسط موثق)،
  وattribution مفصول صراحة: عائد المحفظة المشروط بنظام الرمز ≠ عائد الأصل.
- **JSON-safe snapshots**: كل مخرج Agent قابل للتسلسل JSON مباشرة ليصل إلى اللوحة
  دون تحويلات؛ الـ snapshot يتضمن `candle_guard` و`semantics_version` و`health`
  (المشتقة من مؤشرات فعلية: أخطاء الوكلاء، طزاجة البيانات، شدة DQ، أخطاء
  الاستمرارية، القاطع — لا `ok` ثابت).

## Failure isolation

أي Agent يفشل لا يوقف الدورة: `BaseAgent.run()` يلتقط الاستثناء، يسجل
`status=error` و`last_error`، وتكمل بقية الـ Agents عملها؛ فشل وكيل حرج
(data_feed/data_quality/feature_engineer/execution) يحظر الدخول الجديد للدورة
مع إبقاء خفض/إغلاق المراكز ممكناً (4.5)، ويظهر فوراً في `/api/health`.


## v1.5 execution semantics | دلالات التنفيذ في v1.5

```
per event timestamp T (one FINAL bar per symbol; candle guard):
  1. FILL phase for EVERY symbol with a new final bar at T
       data_feed (envelope: source/venue/is_final/volume_type, finality by supersession)
       data_quality (monotonic DataQualityState: ok/warn/degraded/blocked)
       feature_engineer
       execution.fill_phase -> pending orders at T's open
                               + intrabar stop fill (stop level, or open on gap)
  2. synchronized portfolio marking (all symbols' fresh closes)
  3. DECIDE phase
       9 analysts -> votes (status contract: error/abstain excluded)
       aggregator -> ConsensusResult (conflict_level, families_agreeing)
       risk_manager -> RiskDecision (conflict/quorum/DQ/failure gates)
       execution.queue_phase -> orders for the next bar's open
       portfolio.process (mark + MAE/MFE)
  4. ONE equity point per T
end of backtest: terminal liquidation (same costs) + FINAL equity point
```

Shared layers: contracts.py (DataQualityState, status contract, critical
agents), the two-phase loop driven identically by engine.run_cycle and
agent_20, research.py mode contract (each mode runs ONLY its experiment;
research_suite is the explicit full mode).
