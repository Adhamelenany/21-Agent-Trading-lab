# Experiments — سجل التجارب والفرضيات

هذا الملف هو السجل البشري المقروء للتجارب والفرضيات. التحقق الآلي يعيش في
**Research Validation Lab** (`POST /api/research`): إبطال تراكمي للعائلات،
طيات walk-forward خارج العينة، مونت كارلو bootstrap كتلي، إجهاد تكاليف
1x/1.5x/2x، وتقسيم الأداء حسب نظام السوق — وتُستكمل النتيجة بأرقامها هنا
بقرار **accepted/rejected** والسبب.

> القاعدة المنزلية: لا فكرة تدخل التداول الحي دون قيد هنا أو في السجل الآلي
> يحمل فرضية صريحة، اختباراً محدداً، نتيجة رقمية، وقراراً معلّل السبب.

## سياسة القبول | Acceptance policy

يُقبل التغيير/الفرضية فقط إذا:
1. اجتاز الـ replay على نفس الـ pipeline الحي (لا استراتيجية موازية)،
2. تفوق **buy-and-hold بعد التكاليف** على النافذة المختبرة،
3. لم يتدهور كثيراً **خارج العينة** (تقسيم 70/30 وWalk-Forward)،
4. نجا من perturbation عشوائي (Monte Carlo stationary bootstrap حرفي)،
5. ولم يبدو رابحاً على ضوضاء صرفة (الاختبار العكسي `test_random_walk_does_not_print_money`).

## القيود المؤسسة (من مراجعات v1.1–v1.3) | Founding entries

| # | الفرضية / التغيير | الاختبار | النتيجة | القرار | السبب |
|---|---|---|---|---|---|
| E01 | متوسط 9 أصوات مرتبطة كدليل مستقل (v1.0) | تتبع عائلات الإشارة | تكرار عدّ نفس المعلومة + تخفيف بالأصوات المحايدة | rejected → replaced | التجميع العائلي (v1.1) هو البديل المعتمد |
| E02 | التنفيذ عند close الشمعة المُصدِرة | فحص lookahead | انحياز ربح وهمي | rejected → replaced | التنفيذ عند open الشمعة التالية (v1.1) |
| E03 | Sharpe بـ sqrt(252) على شموع دقيقة | وحدة annualization | خطأ ~19.75× | rejected → replaced | `bars_per_year` من `bar_minutes` (v1.2) |
| E04 | تحجيم 2σ دون وقف منفّذ | تتبع السجل | وعد مخاطرة بلا خروج | rejected → replaced | وقف مرسّخ عند الدخول يثبّته الـ Portfolio عند الملء (v1.2+) |
| E05 | وقف شمعة واحدة للاحتفاظ متعدد الشموع | اختبارات الوقف داخل الشمعة | وقف يُضرب حتماً بالضوضاء التراكمية | rejected → replaced | وقف 2σ يُفحص داخل الشمعة ويُملأ فوراً بسعر الوقف (أو الافتتاح عند الفجوة) بانزلاق وقف مضاعف — v1.5 أغلق شمعة التعرض الفائضة (انظر E15) |
| E06 | الـ backtest يشارك حالات الـ Agents الحية | `test_backtest_does_not_touch_live_state` | تلوث محتمل للمحفظة/الطوابير | rejected → replaced | طقم 21 وكيل معزول + بلا قفل المحرك (v1.3) |
| E07 | الدورة كل 1.5 ثانية بغض النظر عن الشموع | `test_new_bar_guard_suppresses_duplicate_cycles` | إشارات وأوامر مكررة من نفس الشمعة | rejected → replaced | حارس الشمعة النهائية (v1.3 + v1.5 finality بالفائق) |
| E08 | وكيل الشعور = زخم سعر 20 شمعة | فحص المخرجات | ادعاء زائف بشعور | rejected → replaced | عناوين RSS حقيقية فقط، وامتناع معلن عند غيابها — لا وكيل سعر متنكر (v1.4) |
| E09 | سقف التعرض يرفض كل الأوامر | `test_exposure_cap_allows_risk_reducing_orders` | حبس التعرض عند السقف ومنع تقليله | rejected → replaced | الأوامر المقلّلة تمر دائماً (v1.3) |
| E10 | Win Rate على الملء الفردي | `test_round_trip_metrics_net_of_costs` | تكرار الخروج الجزئي + تجاهل عمولة الدخول | rejected → replaced | مقاييس على round trips صافية (v1.3) |
| E11 | المحاكي GBM غاوسي ثابت التذبذب | `test_simulator_fat_tails_and_vol_clustering` | مسارات دفاعية ميتة لا تُختبر | rejected → replaced | t(6) + GARCH(1,1) بمسار توليد موحد (v1.2 + R1 في v1.3) |
| E12 | حلقة الجدولة تموت عند أول استثناء غير معالج | عزل الفشل في `BaseAgent.run` | الخطأ يتوقف عند الوكيل الذي وقع فيه | accepted (as policy) | `BaseAgent.run` يلتقط استثناء كل وكيل، يسجل `status=error`، وتكمل الدورة؛ فشل وكيل حرج يحظر الدخول الجديد (v1.5/4.5) |
| E13 | الاستراتيجية الحية لديها edge على ضوضاء صرفة | `test_random_walk_does_not_print_money` | sharpe_per_bar < 0.05 على مشيئة عشوائية | accepted (as guard) | الاختبار العكسي يبقى حارس باب دائم |
| E14 | أي استراتيجية يجب أن تفوق buy-and-hold بعد التكاليف | مقارنة إلزامية في كل backtest | تُسجّل كل نتيجة بقرارها في السجل الآلي | accepted (as policy) | لا يُقبل ما يخسر أمام الأسهل بعد التكاليف |

## كيف تضيف تجربة | How to add an experiment

1. صِغ الفرضية قابلة للتكذيب (حقل `invalidation` في الوكيل يعلن ما يكذّب دليله).
2. حدد الاختبار (اختبار pytest جديد أو تشغيل Research Validation Lab).
3. شغّل وسجّل الأرقام: العائد، Sharpe، Win Rate صافية، التدهور OOS، نطاق MC،
   سلوك الـ Sharpe تحت إجهاد التكاليف.
4. قرر: `accepted` / `rejected` / `inconclusive` مع السبب، وأضف صف هنا.

## E15 - v1.5 Adversarial Audit & Research Integrity (2026-12-22)

Spec: "21-Agent Trading Lab v1.5 - Adversarial Audit & Research Integrity"
audited against main@c43dc8d. 19 fixes, all P0 items closed:

- Intrabar stop FILL model replaces trigger-at-close/fill-next-open (4.7);
  two-phase cycles (fill at open -> synchronized marking -> decisions).
- Flip ledger split into close+open records with allocated fees (4.3).
- Conflict gate (3 levels) + family quorum + critical-failure gate +
  monotonic DataQualityState consumed by the risk manager (4.4/4.5/4.6).
- Terminal liquidation appends a final equity point into metrics (4.2).
- Real-feed finality by supersession; no silent real->simulator fallback (5.2/5.3).
- Persistence v2 (queue, timestamps, equity curve, trade_seq, fsync,
  consistency check), derived health, loopback bind + restricted CORS (5.5-5.7).
- Literal Politis-Romano stationary bootstrap; separated portfolio-
  conditioned vs per-asset attribution; real trend-only ablation baseline;
  explicit research-mode contract (5.8, 6.7, 4.8, 4.9).
- one_bar_parametric_loss_proxy naming; target_vol removed (6.5).
- 44 adversarial tests T01-T28 added; v1.4 suite updated where the
  semantics change was the fix itself (120/120 passing locally).
- Honest-metric renames: one_bar_parametric_loss_proxy + ES (6.5);
  per-symbol simulator seeds + bounded frames (6.9); news recency+dedup
  with replay abstain (6.1); Agreement Strength label without % (5.9).
- Not verified (spec 16 disclosure): Paper-trading and operational
  failover drills remain future work; backtest aligns on the common
  timeline (intersection) - the strictest form of the 4.1 freshness rule;
  news event-classification/negation stays out until a point-in-time
  historical source exists.

## E16 — دفعة تحصين v1.5.1 (استعادة/استمرارية/إشراف) | v1.5.1 hardening batch

| # | الفرضية / التغيير | الاختبار | النتيجة | القرار | السبب |
|---|---|---|---|---|---|
| E16-1 | DQ تُفك أثناء مرحلة تطبيق الاستعادة → استعادة جزئية ممكنة | T41a–T41j: فساد كل جزء من الحالة على حدة | كل جزء يرفض الاستعادة بالكامل؛ cash/positions/pending لا تُطبق أبداً | accepted | التحقق الكامل في مرحلة staging (engine.py) |
| E16-2 | أمر معلق مستعاد قد يُملأ على الشمعة القديمة نفسها | T39b/T39c: تجميد الشمعة بعد restart | لا ملء ولا قرار على الشمعة القديمة؛ الملء على افتتاح شمعة جديدة فقط | accepted | حارس last_bar_ts + signal_ts؛ اختبار إثبات جديد |
| E16-3 | طابور الأوامر يُحفظ فقط عند fill أو كل 20 دورة | T55b/T55c: طابور فوري ثم قراءة ملف الحالة | pending_orders وlast_bar_ts على القرص في نفس الدورة | accepted | checkpoint عند أي تغير في الطابور أو الحارس |
| E16-4 | حلقة scheduler غير قابلة للاختبار كحلقة فعلية | T47c/T48b: قيادة supervised_loop الحقيقية من run.py | استثناء واحد يسجل ويتعافى؛ تكرار يفعّل latch ويحظر الدخول؛ الإيقاف يكتب checkpoint | accepted | `supervised_loop` مستخرجة وmain() تستخدمها نفسها |
| E16-5 | أوقات إغلاق الجلسات بلا اختبار دقائق حقيقية | T54d/T54e | أسهم 20:00 UTC / fx جمعة 22:00 / fx أحد 22:00 / crypto 24/7 مؤكدة على مستوى الدقيقة | accepted | جلسات واعية موثقة (P1-06) |
| E16-6 | لا fill_id — الأحداث التنفيذية غير قابلة للتدقيق الفردي | T46b/T46c | fill_id رتيب على كل fill وسجل دفتر؛ لا إعادة استخدام بعد restart؛ n_fill_events في المقاييس | accepted | عقد 6.3: intent/queued/fill أحداث منفصلة |
| E16-7 | شدة DQ تتغير بلا سجل تدقيق تشغيلي | T41k/T41l/T41m | audit trail على الحالة (ينجو restart، يظهر في snapshot) + dq_transition في journal المحرك | accepted | P1-02: كل reset/استرداد موثق |
| E16-8 | عدد الاختبارات المعلن يدوي | scripts/run_full_tests.sh + docs/test-report-v1.5.1.md | 187 collected = 187 passed بيئة نظيفة (توليد آلي من pytest) | accepted | G6: لا أرقام يدوية |

> نطاق E16: إصلاح سلامة فقط — لم تتغير عتبات الإشارات أو الأوزان (قاعدة المواصفة: افصل إصلاح السلوك عن تحسين الاستراتيجية).
