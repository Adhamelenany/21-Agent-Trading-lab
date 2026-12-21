# Architecture — بنية المحرك

## Overview

```
┌──────────────────────────── Next.js Dashboard (JS) ────────────────────────────┐
│  PriceChart  |  SignalsPanel  |  PortfolioPanel  |  AgentsTable  | source switch  │
└───────────────────────────────────────▲───────────────────────────────────────────┘
                                        │ fetch /api/state every 2s (Next rewrites → :8000)
┌───────────────────────────────────────┴───────────────────────────────────────────┐
│                              FastAPI (backend/api/server.py)                      │
│   GET /api/state   POST /api/cycles/{n}   POST /api/config   POST /api/backtest   │
├───────────────────────────────────────────────────────────────────────────────────┤
│                              Engine (backend/engine/engine.py)                    │
│   scheduler thread → engine.step() → run_cycle() per symbol → snapshot()          │
├───────────────────────────────────────────────────────────────────────────────────┤
│   EventBus (bus.py) ── every agent publishes its output on agent.<id>             │
│                                                                                   │
│   Orchestration: 01 orchestrator · 02 scheduler · 03 monitor                      │
│   Data:          04 data_feed · 05 data_quality · 06 feature_engineer             │
│   Analytical:    07 trend · 08 momentum · 09 volatility · 10 volume               │
│                  11 pattern · 12 mean_reversion · 13 sentiment                    │
│                  14 anomaly · 15 regime · 16 aggregator                           │
│   Executive:     17 risk_manager · 18 portfolio · 19 execution · 20 backtest      │
│   Reporting:     21 report                                                        │
├───────────────────────────────────────────────────────────────────────────────────┤
│   Data sources: MarketSimulator (GBM, offline)  |  RealDataFeed (yfinance)        │
└───────────────────────────────────────────────────────────────────────────────────┘
```

## Key design decisions

- **BaseAgent contract**: كل Agent يرث `BaseAgent` ويطبق `process(ctx)` فقط؛ الإطار يتكفل بالحالة والتوقيت والنشر على الـ bus وsnapshot للـ API.
- **Context object**: تمر الدورة كلها عبر `ctx` (bars, features, votes, signal, order_result) فلا يحتاج أي Agent معرفة بالآخرين إلا عبر الـ ctx.
- **EventBus**: كل مخرج Agent يُنشر على `agent.<id>` ويمكن الاشتراك به للتوسعة (logging, alerts, ML training).
- **Safety first**: Risk Manager يرفض أي إشارة ثقتها < 0.20، ويحجب أي رمز بحد التعرض `max_position_pct`، ويحسب VaR تقريبي لكل صفقة.
- **No lookahead**: الباكتيست يزيح المراكز bar واحد للأمام ويطبق عمولة + انزلاق.
- **Dual data source**: المحاكي (GBM بجذور حتمية) للعمل دون إنترنت، والحقيقي عبر yfinance مع كاش 60 ثانية؛ التبديل من config أو من اللوحة مباشرة.
- **JSON-safe snapshots**: كل مخرج Agent قابل للتسلسل JSON مباشرة ليصل إلى اللوحة دون تحويلات.

## Failure isolation

أي Agent يفشل لا يوقف الدورة: `BaseAgent.run()` يلتقط الاستثناء، يسجل `status=error` و`last_error`، وتكمل بقية الـ Agents عملها؛ لوحة المراقبة (03) تعرض الخطأ فوراً.
