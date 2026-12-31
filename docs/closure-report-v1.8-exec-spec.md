# v1.8 Closure Report — Developer Execution & Closure Specification (2026-12-31)

**الوثيقة المُنفَّذة:** 21 Agent Trading Lab — Developer Execution &
Closure Specification, 2026-12-31
**الفرع:** `work/v19-exec-closure` (من رأس `work/v18-closure` @ `926915f`)
**الأساس:** main @ `2bcafeb5d8954b04bd22acc521d0f155488e22b7`
**تاريخ التقرير:** 2026-12-31

---

## 1. نقطة الانطلاق — إعادة الفحص على HEAD منشور (لا تقارير قديمة)

القاعدة 2 من الوثيقة: «لا تعتبر أي تقرير قديم دليلاً على المصدر الحالي».
تم إعادة الفحص فعلياً على رأس `work/v18-closure` (`926915f`) — وهو أحدث
SHA منشور بعد PR #12 (`2bdb81f`):

| البند | القيمة المقاسة (لا المعلنة) |
|---|---|
| جمع الاختبارات | **609** (وليس 611 كما أعلن وصف PR #12) |
| تشغيل كامل (lock venv نظيف, Python 3.12.16, Linux) | **608 ناجح / 1 فاشل** |
| الفشل الوحيد | `test_T38_T39` (Source Identity) — **فشل حقيقي** |
| السبب الجذري | ملف الهوية المنشور في `926915f` وُلِّد على شجرة `2bdb81f` ثم تغيّرت 20 ملفاً بعد ذلك بلا إعادة توليد ⇒ **97 انحراف blob** (78 source + 18 build + 1 data) |
| تعارض إضافي مكتشف | رسالة commit تدّعي "T38/T39 green" — **غير صحيح على SHA المنشور** |
| BOM في workflow | `.github/workflows/quality-gates.yml` كان يبدأ بـ UTF-8 BOM |

**الخلاصة:** الوثيقة كانت محقة — كانت هناك عدم تطابقات بين المعلن
والمنشور. عولجت جميعها أو وُثّق مسار علاجها الصريح في هذه الدفعة
(القسم 3 والقسم 5).

## 2. تسوية العدد (القاعدة 14.3)

| المجموعة | العدد |
|---|---|
| أساس v1.7 (رأس v18-closure، مُقاس) | 609 |
| + اختبارات v1.8 الجديدة (`test_v18_exec_spec.py`) | +16 |
| **الإجمالي (مجموع backend pytest)** | **625** |
| نتيجة التشغيل الكامل على شجرة هذه الدفعة | 625/625 (بعد إعادة توليد الهوية على الشجرة النهائية) |

- الرقم 611 المعلن في PR #12 لم يكن قابلاً للإعادة على أي SHA منشور؛
  العدد الموثق هنا هو **625** (backend فقط). لا اختبارات متخطاة/xfail.
- لم تُخفَّض أي جودة للحفاظ على رقم: أُضيفت 16 اختباراً جديدة.
- negative smoke (18) وmutation (10) وtest-quality lint (0 findings)
  **خارج** الـ625 وهي بوابات CI مستقلة.

## 3. ما نُفِّذ في هذه الدفعة (Gate A — إغلاق عقود Paper/Execution)

### P0-04 — Stop Model: النتيجة المنظمة (spec §4)

| Requirement | الحالة | الدليل |
|---|---|---|
| fail-closed بلا floor اصطناعي | PASS (موروث v1.7 + مؤكد) | `test_p0_04_zero_vol_blocks...`, `test_p0_04_v18_negative_and_neg_inf...` |
| النتيجة المنظمة: `available, stop_ratio, basis, horizon_bars, terms, unavailable_terms, validation_errors, model_version, calculation_timestamp, input_data_identity` | **PASS (جديد v1.8)** | `test_p0_04_v18_structured_result_on_a_valid_model` / `..._on_a_failed_model` |
| vol صفر/سالب/NaN/±Inf | PASS | v17 tests + `test_p0_04_v18_negative_and_neg_inf_sigma_are_explicit_errors` |
| ATR غير متاح/غير صالح كحقيقة معلنة | **PASS (جديد)** | `test_p0_04_v18_atr_term_states_are_declared` |
| `stop_ratio_max` عند التحميل والحساب | PASS (موروث R4-04) | `test_p0_04_out_of_range_ratio_is_refused`, `test_p0_04_stop_ratio_max_is_validated_at_load` |
| OPEN/INCREASE ترفض، REVERSE تُقصّ إلى flat، REDUCE/CLOSE تمر | **PASS (مُوسَّع)** | `test_p0_04_v18_increase_refused_reverse_clamped_reduce_close_allowed` |
| property: مدخلات موجبة محدودة ⇒ نسبة موجبة محدودة، monotone، وsizing وexecution يستخدمان النسبة نفسها | **PASS (جديد)** | `test_p0_04_v18_property_grid_finite_positive_inputs` |

الملفات: `backend/engine/agents/agent_17_risk.py` (حقول النتيجة
المنظمة + هوية المدخلات الحتمية `input_data_identity` = SHA-256
canonical على symbol/آخر شمعة/عدد الشموع/sigma/السعر/المعاملات).

### P0-03 — Paper Stops lifecycle (spec §5)

| Requirement | الحالة | الدليل |
|---|---|---|
| تثبيت من fill price الفعلي، إعادة تثبيت عند الزيادة، إبقاء عند التخفيض، إلغاء عند الإغلاق | PASS (موروث) | `test_p0_03_increase_reanchors...`, `test_p0_03_partial_reduce_keeps...` (v17) |
| **هوية التدقيق الكاملة**: `stop_id, position_id, position_generation, source_event_id, trigger_bar_ts, trigger_reason, stop_ratio, execution_price, slippage, status` على السجل والـaudit | **PASS (جديد v1.8)** | `test_p0_03_v18_anchor_and_trigger_carry_the_full_audit_identity` |
| reverse يفتح **generation** جديدة + إلغاء مسموع للstop القديم | **PASS (جديد)** | `test_p0_03_v18_reverse_opens_a_new_generation_and_reanchors` |
| تقييم واحد لكل (symbol, bar instant, **position generation**) مع احترام مفاتيح v1.7 القديمة بعد الترقية | **PASS (جديد)** | `test_p0_03_v18_legacy_stop_eval_key_is_still_honoured` |
| gap-through على الافتتاح، touch على High/Low، non-final لا تنفذ، duplicate bar لا يكرر | PASS (موروث) | v17: `test_p0_03_gap_through...`, `..._non_final...`, `..._repeated_ticks...` |
| restart قبل/بعد trigger | PASS (موروث) | `test_p0_03_restart_restores_the_open_stop` |

الملفات: `backend/paper/broker.py` (stop_id/position_id/position_generation/
source_event_id + أحداث `stop_anchored`/`stop_reanchored`/`stop_cancelled`
بأسباب `position_closed`/`position_reversed`/`stop_triggered` + مفتاح
تقييم بجيل المركز).

### P0-07 — Durable Strategy Delivery Outbox (spec §7)

| Requirement | الحالة | الدليل |
|---|---|---|
| الحقول: `event_id, symbol, created_at, bar_ts, target_position, delivery_status, client_order_id, payload_hash, attempt_count, last_error, broker_order_id, delivered_at, schema_version` | **PASS (جديد v1.8)** | `test_p0_07_v18_delivered_record_carries_the_spec_field_set` |
| payload_hash يربط **المحتوى المسلَّم** (نفس بصمة intent) | **PASS (جديد)** | نفس الاختبار + `test_p0_07_v18_retry_after_crash_keeps_the_same_payload_hash` |
| عدّ المحاولات عبر إعادة التشغيل، hash نفسه لنفس المحتوى، لا تكرار أمر | **PASS (جديد)** | `test_p0_07_v18_retry_after_crash_keeps_the_same_payload_hash` |
| تسلسل crash: engine commit ⇒ mirror، crash قبل إغلاق السجل ⇒ resume واحد | PASS (موروث) | v17: `test_p0_07_crash_after_engine_commit_before_mirror`, `..._before_the_outbox_closes` |
| `state` هو الحقل الحاكم الوحيد؛ `delivery_status` اسم spec يُكتب معه ذرّياً ولا يمكن أن يقود أمراً ثانياً | **PASS (جديد)** | `test_p0_07_v18_state_is_canonical_and_the_alias_never_diverges` |
| newest-undelivered-per-symbol + supersede موثق | PASS (موروث) | v17: `test_p0_07_resume_delivers_the_newest_event_per_symbol` |

الملفات: `backend/paper/settings.py` (الحقول + `_outbox_attempt`). تصميم مقصود: استعادة المحرك (v1.7) تتحقق من staged state كاملاً (قيم state/symbol/client_order_id/engine_order/created_at)؛ حقول v1.8 الجديدة إضافية وكل مستهلكيها يقرأون `state` — لا حاجة لتغيير `engine.py` (بلا انحدار، بلا bump schema).

### P0-06 — Persistence Commit Contract (spec §6)

حالة v1.7 مؤكدة (لم تُخفَّض): submit/fill rollback كامل عند فشل الحفظ
(`test_p0_06_submit_failure_rolls_back_completely`,
`test_p0_06_fill_failure_rolls_the_books_back`)، إعادة تشغيل بعد فشل
حفظ تبقي الحالة القديمة، kill switch لا يُلغى rollback، atomic write
(tmp+fsync+replace)، validation كامل قبل الاستعادة. نافذة crash
إضافية مغطاة الآن باختبار retry الجديد (بعد قبول الوسيط قبل إغلاق
outbox). **PASS.**

### P0-09 — Source Identity (spec §14.4)

**العيب المكتشف وعلاجه:** الهوية المنشورة كانت على شجرة قديمة (97
انحراف). أُعيد توليدها على الشجرة النهائية لهذه الدفعة نفسها، ويشهد
`test_T38_T39` الأخضر على ذلك. توليد الهوية داخل CI (spec §14.5) يجري
على SHA الاختبار في كل تشغيل (القسم 5).

## 4. الثوابت المعمارية (spec §1) — لم تُكسر

- لم تُغيَّر أوزان الوكلاء/عتبات/حدود المخاطر لتمرير اختبارات.
- كل الإضافات additive: state schemas متوافقة رجعياً (سجلات v1.7
  تستعاد كما هي؛ مفاتيح تقييم stop القديمة محترمة).
- لا مسار جديد إلى الوسيط: كل شيء يمر Orchestrator→Risk→Execution→
  PaperBroker (الاستعادة ترفض السجل المتناقض — لا استئناف من حالة مجهولة).

## 5. CI وإثبات الاختبارات على SHA واحد (spec §14)

- **workflow مفعّل فعلياً** في `.github/workflows/quality-gates.yml`
  (نسخة v1.7 المنشورة) يشغّل كل البوابات الأساسية على كل PR/push إلى
  main: collection → full suite (JUnit artifact) → test-quality lint →
  negative smoke (18) → mutation (10) → identity verify → artifacts
  upload + job مستقل للـfrontend (npm ci + next build). لا
  continue-on-error على أي بوابة.
- **قيد صلاحية App التكامل:** الكتابة في `.github/workflows/` تتطلب
  صلاحية Workflows التي لا يملكها ال App (403 — موثقة منذ v1.6).
  تحسينات v1.8 تسكن القالب القانوني `docs/ci/quality-gates.yml`
  (خطوة تنشيط واحدة من المالك): بوابة compileall (بلا تبعيات جديدة)،
  وتوليد الهوية داخل ال workflow على SHA الاختبار وربطها بـ
  `--expected-commit "$GITHUB_SHA"` ورفعها artifact — مطابق للقاعدة
  «تُنتج الملفات من workflow لا يدوياً».
- **إصلاح دلالة بوابة الهوية على مستوى السكربت** (ساري على ال workflow
  المفعّل الآن): `scripts/verify_source_identity.py` يميّز الربط
  الصريح (`--expected-commit` — خطأ قاسٍ) من الربط البيئي
  (GITHUB_SHA/PR_HEAD_SHA — ملاحظة استشارية)، لأن ملف هوية مضمّن
  في commit لا يستطيع بنيوياً تسجيل رقم commit نفسه (استحالة
  ذاتية — البوابة كانت ستفشل على كل تشغيل)؛ انحراف الملفات يبقى
  خطأً قاسياً في كل الأوضاع. BOM الموجود في الملف المفعّل تسامحه
  محللات YAML الشائعة؛ القالب نظيف منه.
- حماية main والـrequired checks: **إجراء مالك المستودع** — راجع
  `docs/BRANCH_PROTECTION.md` (أداة التكامل الحالية لا تملك صلاحية
  إدارة الحماية). هذا قيد موثق لا ادعاء.

## 6. مصفوفة الحالة للبوابات الكبرى (تقرير تقدم صادق)

| Requirement ID | Status | ملاحظات |
|---|---|---|
| P0-04 Stop Model | **PASS** | القسم 3؛ الاختبارات مرتبطة بهذه الدفعة |
| P0-03 Paper Stops | **PASS** | lifecycle كامل + restart-safe + هوية تدقيق كاملة |
| P0-06 Persistence | **PASS** | crash windows المغطاة بالاختبارات |
| P0-07 Outbox | **PASS** | حقول spec كاملة + payload_hash ملزم |
| P0-08 Idempotency | PASS | content-bound عبر الوسيط (موروث v1.7، مؤكد) |
| P0-05 Origin integrity | PASS | موروث v1.7، مؤكد |
| P0-09 Source Identity | **PASS** (بعد إعادة التوليد على الشجرة النهائية) | T38/T39 أخضر |
| CI workflow | **PASS** (محلياً؛ كل البوابات الأساسية على ال workflow المفعّل + تحسينات v1.8 في القالب) | إثبات Actions على SHA منشور يتطلب تشغيل الـworkflow على الـPR — راجعه في checks الـPR |
| Frontend build | **NOT RUN محلياً** (لا Node في بيئة التنفيذ) | يعمل في CI؛ يتطلب artifact الـPR |
| Windows clean-machine | **NOT RUN** | يتطلب جهاز Windows فعلي — خارج بيئة التنفيذ |
| Gate B — Live Trading Demo | **IN PROGRESS** | `backend/live/demo_adapter.py` مسودة (618 سطراً) موجودة على الفرع؛ إثبات sandbox فعلي **NOT RUN** (يتطلب وسيطاً تجريبياً حقيقياً وcredentials — ولا يجوز قانوناً استبداله بـmock) |
| Gate C — Strategy Builder | **NOT STARTED** | يتطلب DSL schema/compiler/validator كاملين |
| Gate D — AI Assistant + MCP | **NOT STARTED** | يتطلب tool registry/scopes/voice |
| Gate E — Live Trading Real | **NOT STARTED (مغلق افتراضياً)** | يتطلب إغلاق Demo + موافقة operator + credentials حقيقية |

**لا يُعلن إغلاق المشروع الكامل.** Gate A مُغلق على SHA هذه الدفعة؛
Gates B–E فوق مفتوحة بمساراتها المذكورة، وأي ادعاء بإغلاقها لاحق
يتطلب أدلة كل بوابة على SHA منشور.

## 7. القواعد التي تمنع الإغلاق الشكلي — التزام

- لم يُستخدم mock لإثبات اتصال Demo (لم يُدَّع إطلاقاً).
- Paper لم تُسمَّ Demo؛ لا اختلاط credentials (لا توجدcredentials في
  المستودع).
- لا fallback stop اصطناعي؛ لا lifecycle بلا restart recovery؛ لا
  success قبل commit؛ لا outbox في الذاكرة فقط؛ لا fingerprint يتجاهل
  معاملات stop؛ لا عدد اختبارات بلا collection/JUnit (القسم 2)؛ لا
  evidence من SHA مختلف؛ لا CI في docs بدل workflow؛ لا اختبار غير
  مشغّل يُحسب PASS؛ لا Real mode قابل للتفعيل من AI/Builder/MCP.
- probe `test_push_files_probe.txt` أُزيل (في v18-closure) ولم يعد
  موجوداً — مؤكد على الشجرة.

## 8. أوامر الإعادة (على SHA هذه الدفعة)

```bash
python -m venv .venv && .venv/bin/pip install -r requirements-lock.txt pytest
.venv/bin/python -m pytest --collect-only -q backend/tests   # 625 collected
.venv/bin/python -m pytest backend/tests -q                  # 625 passed
.venv/bin/python scripts/test_quality_lint.py                # 0 findings
.venv/bin/python scripts/negative_smoke_rc032.py --json /tmp/ns.json --md /tmp/ns.md  # 18/18
.venv/bin/python scripts/mutation_rc03.py --json /tmp/m.json --md /tmp/m.md          # 10/10
.venv/bin/python scripts/verify_source_identity.py --generate   # على الشجرة نفسها
.venv/bin/python scripts/verify_source_identity.py --verify     # all_matched: true
```

## 9. حدود معروفة

1. حماية main/required checks: تتطلب صلاحية مالك (موثقة في
   `docs/BRANCH_PROTECTION.md`).
2. ال App لا يستطيع الكتابة في `.github/workflows/` (صلاحية
   Workflows) — تحسينات v1.8 (compileall + توليد الهوية على SHA
   الاختبار) تسكن `docs/ci/quality-gates.yml` وتُفعَّل بنسخة واحدة
   من المالك؛ البوابات الأساسية تعمل على ال workflow المفعّل الآن.
3. إثبات Actions يتطلب تشغيل الـworkflow على الـPR (تلقائي عند فتح
   PR إلى main).
4. Gates B–E كما في القسم 6 — أرقامها وأدلتها تتطلب موارد خارجية
   (وسيط sandbox، جهاز Windows، مزود صوت/نموذج).
5. `payload_hash`/`attempt_count` في سجلات outbox القديمة (v1.7)
   تُقرأ كغياب وتُملأ عند أول إعادة تسليم فعلية — لا إعادة كتابة
   تاريخية.
