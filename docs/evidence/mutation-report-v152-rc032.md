# Mutation Report (RC-03.2 harness v2)

Generated: 20261229-015545

| Mutation | Classification | Expected test | Note |
|---|---|---|---|
| M01 | caught | test_rc031_unknown_finality_is_never_a_default_true | KeyError: 'reason' |
| M02 | caught | test_T02_redelivery_without_revision_id_is_refused_before_dq | AssertionError: re-quarantine must not inflate the total
assert 2 == 1
 +  where |
| M03 | caught | test_rc031_quarantine_rollback_is_exact | AssertionError: the guard is restored EXACTLY
assert {'BTC/USD': '...:55:00+00:0 |
| M04 | caught | test_rc031_quarantine_rollback_is_exact | AssertionError: the watermark is restored
assert {'BTC/USD|1m'...:55:00+00:00'}  |
| M05 | caught | test_T19_a_quarantined_event_never_enters_processed_events | AssertionError: assert 'evt:v2|BTC/USD|1m|2026-12-29T02:00:00+00:00' not in {'ev |
| M06 | caught | test_T12_run_cycle_persists_the_ledger_without_manual_save | AssertionError: the refusal evidence is on disk after run_cycle alone
assert 'ev |
| M07 | caught | test_T21_missing_attempt_conflict_is_unknown_never_clear | AssertionError: assert 'clear' == 'unknown'
  
  - unknown
  + clear |
| M08 | caught | test_T27_the_verdicts_match_the_truth_table | assert False is True |
| M09 | caught | test_T29_no_vacuous_or_true_assertions_in_the_test_tree | AssertionError: or True found: [{'kind': 'or_true_assert', 'file': '/home/z/my-p |
| M10 | caught | test_T34_collection_and_syntax_errors_are_invalid_run | AssertionError: an ImportError/CollectionError is NEVER a caught mutation
assert |

**caught 10/10** (invalid_run: 0, plant_failed: 0, not_caught: 0)
