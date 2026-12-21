# Experiments — سجل التجارب والفرضيات

هذا الملف هو النسخة البشرية المقروءة من سجل التجارب؛ السجل الآلي يعيش في
`backend/state/research.json` (يكتبه `engine/research.py` ويقرأه
`GET /api/research`)، وكل backtest مكتمل يضيف له قيداً تلقائياً بقرار
**accepted/rejected** والسبب.

> القاعدة المنزلية: لا فكرة تدخل التداول الحي دون قيد هنا أو في السجل الآلي
> يحمل فرضية صريحة، اختباراً محدداً، نتيجة رقمية، وقراراً معلّل السبب.

## سياسة القبول | Acceptance policy

يُقبل التغيير/الفرضية فقط إذا:
1. اجتاز الـ replay على نفس الـ pipeline الحي (لا استراتيجية موازية)،
2. تفوق **buy-and-hold بعد التكاليف** على النافذة المختبرة،
3. لم يتدهور كثيراً **خارج العينة** (تقسيم 70/30 وWalk-Forward)،
4. نجا من perturbation عشوائي (Monte Carlo block bootstrap)،
5. ولم يبدو رابحاً على ضوضاء صرفة (الاختبار العكسي `test_random_walk_does_not_print_money`).

## القيود المؤسسة (من مراجعات v1.1–v1.3) | Founding entries

| # | الفرضية / التغيير | الاختبار | النتيجة | القرار | السبب |
|---|---|---|---|---|---|
| E01 | متوسط 9 أصوات مرتبطة كدليل مستقل (v1.0) | تتبع عائلات الإشارة | تكرار عدّ نفس المعلومة + تخفيف بالأصوات المحايدة | rejected → replaced | التجميع العائلي (v1.1) هو البديل المعتمد |
| E02 | التنفيذ عند close الشمعة المُصدِرة | فحص lookahead | انحياز ربح وهمي | rejected → replaced | التنفيذ عند open الشمعة التالية (v1.1) |
| E03 | Sharpe بـ sqrt(252) على شموع دقيقة | وحدة annualization | خطأ ~19.75× | rejected → replaced | `bars_per_year` من `bar_minutes` (v1.2) |
| E04 | تحجيم 2σ دون وقف منفّذ | تتبع السجل | وعد مخاطرة بلا خروج | rejected → replaced | وقف مرسّخ عند الدخول (v1.2) ثم أفق σ×√H/ATR (v1.3) |
| E05 | وقف شمعة واحدة للاحتفاظ متعدد الشموع | `test_stop_distance_horizon_and_atr_floor` | وقف يُضرب حتماً بالضوضاء التراكمية | rejected → replaced | `max(2σ√H, 2×ATR%)` + فترة احتفاظ دنيا (v1.3) |
| E06 | الـ backtest يشارك حالات الـ Agents الحية | `test_backtest_does_not_touch_live_state` | تلوث محتمل للمحفظة/الطوابير | rejected → replaced | طقم 21 وكيل معزول + بلا قفل المحرك (v1.3) |
| E07 | الدورة كل 1.5 ثانية بغض النظر عن الشموع | `test_new_bar_guard_suppresses_duplicate_cycles` | إشارات وأوامر مكررة من نفس الشمعة | rejected → replaced | حارس الشمعة الجديدة (v1.3) |
| E08 | وكيل الشعور = زخم سعر 20 شمعة | فحص المخرجات | ادعاء زائف بشعور | rejected → replaced | RSS حقيقي + معجم، والـ fallback صريح التسمية (v1.3) |
| E09 | سقف التعرض يرفض كل الأوامر | `test_exposure_cap_allows_risk_reducing_orders` | حبس التعرض عند السقف ومنع تقليله | rejected → replaced | الأوامر المقلّلة تمر دائماً (v1.3) |
| E10 | Win Rate على الملء الفردي | `test_round_trip_metrics_net_of_costs` | تكرار الخروج الجزئي + تجاهل عمولة الدخول | rejected → replaced | مقاييس على round trips صافية (v1.3) |
| E11 | المحاكي GBM غاوسي ثابت التذبذب | `test_simulator_fat_tails_and_vol_clustering` | مسارات دفاعية ميتة لا تُختبر | rejected → replaced | t(6) + GARCH(1,1) بمسار توليد موحد (v1.2 + R1 في v1.3) |
| E12 | حلقة الجدولة بلا معالجة استثناءات | `test_fault_bell_rearms_and_auto_clears` | موت صامت للمحرك بعد جرس واحد | rejected → replaced | جرس يعيد تسليح نفسه ويُمسح بأول دورة ناجحة (v1.3) |
| E13 | الاستراتيجية الحية لديها edge على ضوضاء صرفة | `test_random_walk_does_not_print_money` | sharpe_per_bar < 0.05 على مشيئة عشوائية | accepted (as guard) | الاختبار العكسي يبقى حارس باب دائم |
| E14 | أي استراتيجية يجب أن تفوق buy-and-hold بعد التكاليف | مقارنة إلزامية في كل backtest | تُسجّل كل نتيجة بقرارها في السجل الآلي | accepted (as policy) | لا يُقبل ما يخسر أمام الأسهل بعد التكاليف |

## كيف تضيف تجربة | How to add an experiment

1. صِغ الفرضية قابلة للتكذيب (سطر واحد في `hypothesis` داخل الوكيل).
2. حدد الاختبار (اختبار pytest جديد أو نمط backtest مع الأوضاع).
3. شغّل وسجّل الأرقام: العائد، Sharpe، Win Rate صافية، التدهور OOS، احتمال خسارة MC.
4. قرر: `accepted` / `rejected` / `inconclusive` مع السبب — آلياً عبر
   `ResearchLedger.record(...)` أو يدوياً بإضافة صف هنا.
