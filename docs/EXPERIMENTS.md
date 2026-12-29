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

## E17 — دفعة معالجة v1.5.2 (P0-01..P0-07) | v1.5.2 remediation batch

المواصفة: "21-Agent Trading Lab v1.5.2 Remediation and v1.6 Development Spec" على baseline main@9b25ad6. لكل فرضية إصلاح اختبار يثبت المسار القديم المعيب والسلوك الجديد المطلوب:

| # | الفرضية / العيب | الاختبار | النتيجة | القرار |
|---|---|---|---|---|
| E17-1 | التحقق العددي غير شامل: float()/int() يقبلان NaN/Infinity/bool، ومحلل JSON يقبل الثوابت غير القياسية | T60–T63: 19+ حالة فساد بارامترية (NaN/Inf literals، bool، سلاسل فارغة/غير رقمية، تسلسلات متراجعة، معرفات مكررة/مشوهة، رجوع زمني للمنحنى، حارس يسبق الطابع النهائي) | كل حالة ترفض الاستعادة بالكامل في SAFE mode ولا يُطبق شيء | accepted |
| E17-2 | رفض الاستعادة قد يفقد الدليل | T64: نسخة تشخيصية `state.json.corrupt-<ts>` على القرص + مساواة snapshot كامل مع محرك نظيف | الدليل محفوظ والرفض ذري | accepted |
| E17-3 | البوابة الأصرم قد ترفض عقوداً شرعية | T65: كميات موقعة (مراكز/أهداف قصيرة)، أرقام كسلاسل، تسلسلات عادية | تُقبل كلها — القواعد من العقد لا من افتراض | accepted |
| E17-4 | guard_before يُلتقط بعد تحديث الحارس → تقدم الحارس الوحيد لا يُحفظ | T70: دورة بلا أوامر/ملء/قاطع | checkpoint بسبب مسمّى bar_guard_advanced والحارس على القرص | accepted |
| E17-5 | لا شمعة جديدة → كتابة بلا داعٍ | T71 | صفر checkpoint جديد في دورة متجمدة | accepted |
| E17-6 | دورة فاشلة قد تحفظ حارساً فوق حدث غير معالج | T72: انفجار بعد تقدم الحارس وقبل المعالجة | الملف يحتفظ بالحارس القديم — إعادة التشغيل تعيد المعالجة لا تتخطاها؛ T73: restart لا يعيد تحليل الشمعة المحفوظة | accepted |
| E17-7 | فئة تقويم مجهولة قد تنتج حكم طزاجة | T80 | calendar_unknown صريح، لا stale، لا fault | accepted |
| E17-8 | تقويم ثابت 13:30–20:00 UTC يخطئ DST/العطل/الإغلاق المبكر | T81 + T54d/T54e الجديدة | إغلاق شتاء 21:00 UTC وصيف 20:00 UTC، عطلة closed_holiday، إغلاق مبكر 18:00 UTC، نهاية أسبوع تبحث الجلسة الفعلية | accepted |
| E17-9 | health متدهورة بعد التعافي (الخطأ التاريخي = عطل نشط) | T90–T92: فشل→تعافٍ→فشل عبر supervised_loop الحقيقية | النشط فقط يخفض الحالة؛ التاريخ يبقى في checks بأوقاته؛ استثناء on_exit لا يفسد النتيجة | accepted |
| E17-10 | شمعة as-of محمولة تشغّل fill/decision في الـ Backtester | T100: أمر مزروع في طابور رمز انتهت شموعه | ينجو من نافذة as-of كاملة بلا ملء ولا قرار؛ معرفات الملء بلا تكرار | accepted |
| E17-11 | ملء إشارة طابعها لاحق على شريط الملء (lookahead مستقبلي) | T100 + حارس جديد في agent_19 | الرفض قبل أن يصل الخط الزمني لشريط الإشارة | accepted |
| E17-12 | عزم/استقرار العد | T101–T103 | replay حتمي (equity متطابقة)، خط زمني رتيب لا يرجع، unavailable بعد حد الطزاجة، عدادات event_clock معلنة | accepted |
| E17-13 | تقرير اختبارات بSHA غير موجود وادعاء عزل شبكة | إعادة توليد run_full_tests.sh فعلياً | tested_source_commit + حالة الشجرة (dirty موثق) + أرقام مستخرجة آلياً + وصف شبكة دقيق | accepted |
| E17-14 | تشغيل 300 دورة بلا artifact | scripts/smoke_run_300.py | SR-20261223-044907: 300 دورة، 194 fill event، net −397.78، كل الـ invariants PASS، بصمات إدخال sha256 | accepted |

> نطاق E17: سلامة/زمن/تقارير فقط — **لا تغيير في عتبات الإشارات أو الأوزان أو أي Agent جديد**، وSEMANTICS_VERSION بدون تغيير (لا أثر على ملفات الحالة السابقة). تقرير الاختبار: docs/test-report-v1.5.2.md (218/218 في venv نظيف).

## E18 — دفعة الإغلاق النهائي v1.5.2 (P0-08..P0-13) | v1.5.2 final closure batch

**التاريخ:** 2026-12-23 | **المصدر:** main بعد E17 + هذه الدفعة | **التصنيف:** سلامة هندسية — لا تغيير عتبات/استراتيجية.

ثمان فرضيات قابلة للتكذيب عن ثغرات متبقية، كل واحدة أُغلقت بإصلاح + اختبار يفشل عند تعطيل الإصلاح (mutation review 8/8):

| # | الفرضية (الثغرة) | الاختبار المكسور قبل الإصلاح | الإصلاح | النتيجة |
|---|---|---|---|---|
| H1 | استثناء منتصف الدورة يترك حارس الشمعة متقدماً في الذاكرة — الشمعة تضيع عند التعافي داخل العملية | T110/T111 | لقطة/استرجاع شاملة لكل الحالة المتغيرة (engine/portfolio/execution/feed+sim/DQ/regime/bus) | مغلقة |
| H2 | أثر مالي جزئي (fill رمز 1 ثم فشل رمز 2) | T111 | المعاملة الذرية | مغلقة |
| H3 | فشل حفظ الحالة يسمح بمزيد من الدخول على حالة غير مثبتة | T113 | `durable_commit_pending` يمنع الدخول حتى ينجح الحفظ | مغلقة |
| H4 | حدث معتمد يُعالج مرة ثانية بعد retry/restart | T115/T142 | دفتر idempotency (event_id) مع persist | مغلقة |
| H5 | تقويم خارج التغطية يسمح بدخول جديد (open + note نصي) | T120/T121 | calendar_trust بوابة فعلية عبر DQ→Risk | مغلقة |
| H6 | JSON صالح نحوياً غير كائن ينهار بAttributeError؛ `"false"` يسلّح القاطع | T130/T131 | مراحل الاستعادة الأربع + boolean صارم | مغلقة |
| H7 | invariant شكلي (len==len) وبصمة repr[:16] لا تثبتان شيئاً | T140/T143/T146 | فحوص معاد حسابها + بصمة SHA-256 معيارية كاملة | مغلقة |
| H8 | untracked غير مرئي لعداء الاختبارات؛ مقارنة صامتة عبر الدلالات | T152/T161 | report_lib بتصنيف كامل + assert_same_semantics | مغلقة |

**النتيجة:** 269 مجمعاً / 269 ناجحاً في بيئة نظيفة؛ مراجعة عكسية 8/8 طفرات مكتشفة؛ Smoke Run حتمي (300 دورة × مرتين) متطابق.

## E19 — الإغلاق النهائي للنزاهة v1.5.2 (FIC-01..FIC-14) | Final Integrity Closure

**التاريخ:** 2026-12-23 | **المصدر المختبر:** main@c1faf51c0ed50772896e0fe48776989b5d908a41 | **التصنيف:** سلامة هندسية — لا تغيير عتبات/استراتيجية/وكلاء.

أربعة عشر بنود عيوب (FIC-01..FIC-14) من مراجعة main@114e0066، كل واحد: فحص فعلي → تصنيف → إصلاح → اختبارات نجاح وفشل مزروع:

| البند | الخلل | الإغلاق |
|---|---|---|
| FIC-01/02 | لا watermark؛ هوية بـ timeframe افتراضي صامت | watermark رتيب لكل (رمز،إطار) + هوية `evt:v2|SYM|TF|TS` إلزامية مع ترحيل صريح |
| FIC-03 | استثناء التقويم → verified قديم/not_applicable مسموح | reset-to-unknown + fail-closed حتى Risk حسب execution_mode |
| FIC-04/05 | snapshot ناقص؛ rollback بعد الحفظ | جرد كامل (frames/_last_eq_key/order_seq/aggregator/Bus بالمحتوى) + حد Commit معلن |
| FIC-06/12 | float/int مباشرة؛ ترحيل ضمني | محقق مشترك + schema 5 + ترحيل journaled للمعرفات والwatermarks |
| FIC-07/08/09 | فرز يخفي الرجوع؛ بصمة تقريبية؛ فحوص نصية | ترتيب الوصول + بصمة exact IEEE-754 + إعادة حساب slippage/fees من مدخلات الدفتر |
| FIC-10/11 | SHA غير قابل للتحقق | تقرير جديد على c1faf51 + ثنائي 300 دورة بشجرة نظيفة متطابق |
| FIC-13/14 | خلط المحاولة بالمعتمد | telemetry_kind=attempt + حقول health مستقلة |

**الأدلة:** 334/334 في venv نظيف (`docs/test-report-v1.5.2-closure.md`، raw log في `docs/evidence/` بـ sha256)؛ ثنائي smoke 300×2 متطابق (`SR-20261223-131737` + `SR-20261223-131757`، شجرة نظيفة قبل كليهما، كل الـ invariants PASS)؛ G01–G16 كلها PASS — التفاصيل في `docs/v1.5.2-integrity-closure-report.md`. القرار: **CLOSED**. SEMANTICS_VERSION ارتقى (ترحيل 4→5 صريح journaled) — لا مقارنة صامتة عبر الحد.

## E20 — دفعة v1.5.2-RC-02: حاجز العلام وعقد الأهلية (RC01–RC16) | Mark Barrier & Eligibility Contract

**التاريخ:** 2026-12-24 | **المرجع:** مواصفة TIL-v1.5.2-RC-02 على main@2b7011c | **التصنيف:** سلامة هندسية — صفر تغيير على الاستراتيجية/العتبات/الوكلاء/التكاليف.

الخلل المثبت (P0-01): `_cycle_body` كان يعلّم المحفظة من آخر صف خام لكل إطار **قبل** تصنيف الحدث — شمعة سترفض لاحقاً (late/duplicate/revision/invalid/provisional) تكون قد حرّكت last_price/equity/peak/مدخلات breaker. الإصلاح: إزالة العلامة المبكرة، بوابة سلامة سعرية للمحرك قبل أي mutation، عقد أهلية DQ صريح (mark_eligible افتراضه **False**)، حاجز علام موحد للرموز المؤهلة فقط، و`held_last_valid` مع عمر العلام عند غياب شمعة مؤهلة. ثم P1: attempt/committed metadata مع snapshot/rollback، سياسة الجلسات (منع OPEN/INCREASE/REVERSE في جلسة مغلقة live/paper، تأجيل REDUCE/CLOSE بـ TTL بلا أسعار قديمة)، execution_mode صريح من config بلا live مثبت، حرس Bus مفروض قبل أي mutation، عقد تعريف أداة + بوابة رفض XAUUSD (RC16) وتصميم المرحلة F بفجوات معلنة.

**الأدلة:** 374/374 في venv نظيف بشجرة نظيفة (`docs/test-report-v1.5.2-rc02.md`، منها 40 اختبار RC جديد؛ raw log بـ sha256)؛ عدوي 8/8 مكتشفة (`docs/evidence/mutation-log-v152-rc02.json`)؛ ثنائي smoke 300×2 متطابق (`SR-20261224-015652` + `SR-20261224-015707`)؛ **سلبي** `NR-20261224-015854`: 7 حقن مرفوضة بأسعار متطرفة → الحالة المالية بلا أي تغيير وصفر أحداث في الـ ledger. البوابات RC01–RC16 كلها PASS — التفاصيل في `docs/v1.5.2-rc02-closure-report.md`. SEMANTICS_VERSION ارتقى (ترحيل 5→6 صريح journaled؛ أوامر الدلالات السابقة تُلغى معلنة). لا إعلان ربحية ولا Paper/Live readiness.
## E21 — دفعة Developer 2: البيانات السوقية والتحقق الكمي (v1.6-dev2) | Quant Data & Research Validation

**التاريخ:** 2026-12-28 | **المرجع:** وثيقة مطوّر 2 على baseline `main@f8a51fd` | **الفرع:** `work/dev2-quant-data-research`
**التصنيف:** منهجية بحث وبيانات — **لا تغيير في عتبات الإشارات أو الأوزان أو حدود المخاطر أو عدد الوكلاء.**

| # | الفرضية / الإصلاح | الاختبار | النتيجة | القرار |
|---|---|---|---|---|
| E21-1 | حدود IS/OOS وطيات WF بلا حاجز تقييم تتقاطع فيها آفاق الصفقات | Embargo صريح (`oos_embargo_bars=20`, `wf_embargo_bars=10` في الإعداد؛ الافتراض البرمجي 0 يحفظ إعادة إنتاج النتائج القديمة) + اختبارات سلبيات | شموع الحاجز لا يقيّمها أي طرف؛ الـ lookback قبل الطية للمؤشرات فقط | accepted (as methodology) |
| E21-2 | تسرب مستقبلي محتمل في التقسيم | سلبي: تحوير الشموع بعد القطع لا يغيّر مقاييس IS | لا أثر — التقسيم محكم زمنياً | accepted (as guard) |
| E21-3 | التكلفة قناة واحدة (commission+slippage) والسبريد غير ممثل | فصل spread_bps عن commission عن slippage؛ الملء يعبر نصف السبريد كل اتجاه؛ السبريد افتراض معلن (COST_BASIS) وليس اقتباس مزود | القنوات الثلاث مفصولة ومطبقة مرة واحدة؛ سجل الملء يحمل spread_bps والسعر يُشتق من مدخلاته | accepted (as methodology) |
| E21-4 | مقارنة buy-and-hold قد تكون على أساس غير متكافئ | الدخول والخروج يدفعان نفس القنوات الثلاث | الأساس المعياري يدفع 30bps ذهاباً وإياباً في اختبار التكاليف الثقيلة | accepted (as methodology) |
| E21-5 | الأخبار بلا بصمة/رابط/معرّف — والخبر المكرر يضاعف وزنه | كل عنصر يحمل link/guid/fingerprint (sha256)؛ dedup بالبصمة؛ المعدَّل لاحقاً بصمة جديدة | التكرار يُسقط، والتعديل يبقي النسختين قابلتين للتدقيق | accepted (as methodology) |
| E21-6 | عدّ الوكلاء يُقرأ كعدّ مصادر أدلة | تقرير `signal_independence`: مصدر معلومات كل محلل + مصفوفات ترابط الأصوات والعائلات + العدد الفعّال المستقل `n_eff = k/(1+(k-1)ρ̄)` | تسع خوارزميات على OHLCV واحد ≈ مصادر مترابطة — العدد الفعّال يكمّم الفجوة | accepted (as measurement) |
| E21-7 | لا إطار قرار صريح للتجارب | `experiment_verdict` بقواعد مجمّدة (طبقة البيانات → حجم العينة → التفوق على buy-and-hold المكلف → انهيار/احتفاظ OOS → متانة bootstrap) مع ملاحظة multiple-testing إلزامية | كل نتيجة suite تنتهي بقرار معلّل؛ المحاكي لا يستطيع إنتاج "accepted" بنيوياً | accepted (as policy) |
| E21-8 | البيانات بلا سجل مصادر ولا بصمات | Data Source Register (`docs/DATA_SOURCES.md`) + طبقات بيانات (`DATA_TIERS`) + manifest ببصمات sha256 لكل رمز + سكربت بناء/تحقق | أي تعديل للبيانات بعد النتيجة يُكشف بـ `verify_manifest` (اختبار سلبي) | accepted (as policy) |

**نطاق الدفعة:** منهجية وقياس وتوثيق فقط. عتبات الإشارات، أوزان العائلات، `risk_per_trade`، `max_drawdown_pct`، وتوزيع الوكلاء — كلها بلا تغيير.

**قرارات الفرضيات القائمة تحت الدفعة:** كل نتائج المحاكي/النوافذ القصيرة تبقى **inconclusive بنيوياً** (طبقة البيانات) — لا ادعاء ربحية جديد، ولا تراجع عن أي قرار سابق.

**ملاحظات تنسيق:** تعديل سطر واحد في `agent_18_portfolio.py` (إضافة `spread_bps` إلى قائمة provenance البيضاء) مطلوب ليدخل السبريد دفتر الحسابات — تنسيق مع Developer 1 عند الدمج.

## E22 — دفعة إغلاق dev2 (v1.6-closure): تصحيح False Acceptance والصفقات المكتملة وتوحيد نموذج التكلفة | Closure Batch B

**التاريخ:** 2026-12-29 | **المرجع:** التكليف التنفيذي الموحّد (Unified Final Developer Brief) أقسام B1–B6 | **الفرع:** `work/dev2-quant-data-research` محدّث على `main@6e74807`
**التصنيف:** تصحيح منهجية وتصلب تحقق — **لا تغيير في العتبات أو الأوزان أو حدود المخاطر أو عدد الوكلاء.**

| # | الخلل المُصلَح | الإصلاح | الاختبار |
|---|---|---|---|
| E22-1 (B1) | `experiment_verdict` يقبل ضمنياً عند غياب أدلة إلزامية: `beats_buy_hold=None` يمر، وغياب `mc.p5` يمر، وNaN/Inf تعبر المقارنات | كل دليل مفقود/غير صالح ⇒ `inconclusive` بقاعدة قرار مسماة (`buy_hold_unavailable`, `mc_unavailable`, `mc_invalid`, `oos_invalid`, `full_metrics_invalid`) + تحقق finite إلزامي لكل مقياس | `test_verdict_b1_*` (4 اختبارات) |
| E22-2 (B2) | قاعدة `min_closed_trades` كانت تستقبل `n_trades` = عدد أحداث التنفيذ في الدفتر، لا الصفقات المكتملة | عدّ صريح `n_closed_round_trips` من سجلات `trade_closed` + فصل مسميات `n_fill_events`/`n_orders`/`n_open_positions`؛ الحكم لا يقبل عدّاً مفقوداً ولا يعود للأحداث | `test_b2_*` (3 اختبارات: قلب/إغلاق جزئي/تسميات المحرك) |
| E22-3 (B3) | `rules` override كان يسمح بتخفيف القواعد المجمدة (R.update) | `_stricten_rules`: تخفيف أي قاعدة ⇒ `ValueError` صريح؛ التشديد فقط مسموح ومسجل في النتيجة | `test_verdict_b3_weakening_overrides_are_rejected` |
| E22-4 (B4) | لا مسار متكامل لتحميل Dataset تاريخي مُتحقق منه قبل البحث | `engine/data/dataset.py`: mapping صريح → تحميل → تحقق بنيوي (أعمدة/ترتيب/Inf/OHLC) → `verify_manifest` للـ Manifest المحفوظ → هوية بيانات تسافر مع النتيجة؛ الطبقة `historical_research` تُكتسب بتحقق فعل لا بنص من المستخدم | `test_b4_*` (2 اختباران: roundtrip + رفض كل فشل) |
| E22-5 (B5) | `audit_frames`: تسريب cadence بين الرموز، فحص NaN فقط، manifest_sha256 مقتطع 16 خانة، verify لا يفحص الملخص الكامل | cadence محلي لكل رمز (scalar/dict/استدلال ذاتي)، فحص Inf/سالب/OHLC مستحيل، تصنيف فجوات Session-aware بتقويم معلن (بلا تخمين)، بصمة 64 خانة، verify يشمل digest كامل + رموز ناقصة/زائدة | `test_b5_*` (4 اختبارات) |
| E22-6 (B6) | Paper كان يطبق spread كاملاً + سبريد ثابت 1.0 لكل رمز بعيداً عن جدول المحرك | Paper وBacktest يقرآن `cost_detail_for` نفسها؛ نصف السبريد لكل اتجاه + Slippage + Commission مرة واحدة؛ سجل الملء يحمل `spread_bps/slippage_bps/commission_bps/cost_multiplier` | `test_b6_*` (2 اختباران) |
| E22-7 (A1) | M07 mutation anchor اختفى بعد إعادة هيكلة PR #11 (المُصادق المركزي) | إعادة تأصيل M07 إلى `contracts.py::validate_attempt_conflict_evidence` — غياب التصريح يصبح "clear" ويجب أن يُكتشف | mutation 10/10 بلا plant_failed |

**الأدلة:** 47/47 في `test_dev2_quant_data.py`؛ المجموعة الكاملة 491 passed / 15 failed (الفشل الخمسة عشر مطابقة حرفياً لـ main@6e74807 — مُسجّلة كخط الأساس، لا شيء منها من هذه الدفعة)؛ lint نظيف؛ Negative Smoke RC-032 **18/18**؛ Mutation **10/10** (`not_caught 0, invalid_run 0, plant_failed 0`).

**قرارات الفرضيات:** لا قرار قبول جديد — التصحيح يزيل مسارات قبول زائفة فقط. كل نتيجة سابقة بقيت على قرارها؛ أي نتيجة كانت ستُقبل بنقص أدلة ستصبح الآن `inconclusive` بقرار مسمى.
