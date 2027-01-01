"""v1.9 P0-06 close-out: the durable API contract for the kill switch
and reconciliation - a failed save is NEVER reported as durable
success, while the live account itself stays in the safe state.

The gap (external review 2026-12-31): PaperBroker.activate_kill_switch()
and deactivate_kill_switch() called ``_persist()`` without checking the
result, and the API returned ``{"ok": True, "kill_switch": ...}`` - a
failed disk write therefore produced a misleading success response
with no proof the switch survived to disk. The same applied to the
reconciliation breach save. The prior test
(test_p0_06_kill_switch_survives_a_failed_save) proved the in-memory
safety direction; it did NOT prove the API refuses to claim durable
success - the exact acceptance the review demanded:

    "اختبار API يحاكي فشل الحفظ، ويتأكد من أن الاستجابة لا تعلن
     نجاحاً durable، وأن النظام يظل في وضع آمن"

The contract under test (v1.9):
- POST /api/paper/kill with a broken save: ``ok=True`` (the switch IS
  active in the live account - the safe direction), ``durable=False`` +
  ``persistence_ok=False`` + a warning; a restart genuinely loses the
  switch; a retry with a healthy write reports ``durable=True``.
- POST /api/paper/kill/clear with a broken save: ``ok=True``,
  ``durable=False`` and a restart comes back SAFE (active).
- POST /api/paper/reconcile with a breach + broken save: ``ok=False``,
  ``durable=False`` + warning; the breach still blocks new exposure in
  memory; after a restart the breach is gone (what the warning
  promised), and once a write succeeds it IS durable.
- The healthy-write paths report ``durable=True`` with no warning.

Run (from repo root):
    python -m pytest backend/tests/test_v19_p006_killswitch_api_contract.py -v
"""
import json
import os
import sys

import pytest

pytest.importorskip("httpx")

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))
sys.path.insert(0, os.path.dirname(__file__))

from engine.config import EngineConfig           # noqa: E402
from engine.pipeline import build_engine         # noqa: E402
from paper import PaperOrderError                # noqa: E402
from paper import settings as paper_settings     # noqa: E402


# ---------------------------------------------------------------- helpers

def _mk(tmp_path):
    """An engine + an ISOLATED paper broker (own state paths under the
    tmp dir) - never the shared state/ account."""
    eng = build_engine(EngineConfig(
        persist_path=str(tmp_path / "engine_state.json"),
        execution_mode="paper", sim_anchor="2026-06-01T12:00:00Z"))
    cfg_path = str(tmp_path / "paper_settings.json")
    with open(cfg_path, "w") as f:
        json.dump({"paper": {"enabled": True,
                             "state_path": str(tmp_path /
                                               "paper_state.json")}}, f)
    b = paper_settings.build_paper_broker(eng, config_path=cfg_path)
    return eng, b, cfg_path


def _break_save(b):
    def boom(path=None):
        raise OSError("disk full")
    b.save_state = boom


def _fix_save(b):
    del b.save_state            # restore the class method


def _api(tmp_path, monkeypatch):
    """Engine + isolated broker + a TestClient whose app uses THAT
    broker (never the shared state/ account). Returns the REAL
    build_paper_broker as well - the monkeypatch only covers the app's
    construction path, restart-reload checks must use the real one."""
    from fastapi.testclient import TestClient
    from api.server import create_app
    real_build = paper_settings.build_paper_broker
    eng, b, cfg = _mk(tmp_path)
    monkeypatch.setattr(
        paper_settings, "build_paper_broker",
        lambda engine, settings=None,
        config_path="config/config.json": b)
    return eng, b, cfg, real_build, TestClient(create_app(eng))


# =================================================================
# POST /api/paper/kill - the activation contract
# =================================================================

def test_p0_06_kill_api_never_claims_durable_success_on_save_failure(
        tmp_path, monkeypatch):
    eng, b, cfg, real_build, client = _api(tmp_path, monkeypatch)
    assert b._persist() is True            # a durable baseline exists
    _break_save(b)
    r = client.post("/api/paper/kill",
                    json={"operator": "ops", "reason": "circuit"})
    assert r.status_code == 200
    body = r.json()
    # the switch IS active in the live account (safe direction) ...
    assert body["ok"] is True
    assert body["kill_switch"]["active"] is True
    assert b.kill_switch["active"] is True
    # ... but the response never claims durable success
    assert body["durable"] is False
    assert body["persistence_ok"] is False
    assert "warning" in body
    # the broker recorded the degraded write
    assert any(e["event"] == "persistence_failure" for e in b.audit)
    # proof the honesty matters: a restart loses the switch
    _fix_save(b)
    reloaded = real_build(eng, config_path=cfg)
    assert reloaded.kill_switch["active"] is False
    # retry once the write works: durable success, no warning
    r2 = client.post("/api/paper/kill",
                     json={"operator": "ops", "reason": "retry"})
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["ok"] is True
    assert body2["durable"] is True
    assert "warning" not in body2
    reloaded2 = real_build(eng, config_path=cfg)
    assert reloaded2.kill_switch["active"] is True


def test_p0_06_kill_clear_api_reports_non_durable_and_safe_restart(
        tmp_path, monkeypatch):
    eng, b, cfg, real_build, client = _api(tmp_path, monkeypatch)
    r0 = client.post("/api/paper/kill",
                     json={"operator": "ops", "reason": "circuit"})
    assert r0.json()["durable"] is True   # durable ACTIVE baseline
    _break_save(b)
    r = client.post("/api/paper/kill/clear",
                    json={"operator": "ops", "reason": "restored"})
    assert r.status_code == 200
    body = r.json()
    # the in-memory deactivation worked ...
    assert body["ok"] is True
    assert body["kill_switch"]["active"] is False
    assert b.kill_switch["active"] is False
    # ... but it is NOT durably saved, and the API says so
    assert body["durable"] is False
    assert "warning" in body
    # the safety asymmetry is real: a restart comes back ACTIVE (safe)
    _fix_save(b)
    reloaded = real_build(eng, config_path=cfg)
    assert reloaded.kill_switch["active"] is True
    # a durable clear (healthy write) is reported honestly too
    r2 = client.post("/api/paper/kill/clear",
                     json={"operator": "ops", "reason": "retry"})
    body2 = r2.json()
    assert body2["durable"] is True
    assert "warning" not in body2
    reloaded2 = real_build(eng, config_path=cfg)
    assert reloaded2.kill_switch["active"] is False


# =================================================================
# POST /api/paper/reconcile - the breach save contract
# =================================================================

def test_p0_06_reconcile_breach_save_failure_is_surfaced_not_swallowed(
        tmp_path, monkeypatch):
    eng, b, cfg, real_build, client = _api(tmp_path, monkeypatch)
    assert b._persist() is True            # durable pre-breach baseline
    b.cash += 500.0            # force a ledger-vs-account cash breach
    _break_save(b)
    r = client.post("/api/paper/reconcile")
    assert r.status_code == 200
    body = r.json()
    # the breach itself is reported ...
    assert body["ok"] is False
    assert body["reconciliation"]["breach"] is not None
    # ... and the FAILED breach save is surfaced, never claimed durable
    assert body["durable"] is False
    assert "warning" in body
    # the restart reality the warning promised: AT THIS MOMENT the
    # breach is LOST from the durable copy (the failed save left the
    # pre-breach baseline on disk)
    reloaded = real_build(eng, config_path=cfg)
    assert reloaded.reconciliation["ok"] is True
    assert reloaded.cash == pytest.approx(reloaded.initial_cash)
    # in memory the system stays safe: the degraded write latch makes
    # the broker REFUSE new exposure outright (rollback + exception,
    # the documented durability contract - never a silent pass)
    with pytest.raises(PaperOrderError) as ei:
        b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.1})
    assert "durability_failure" in str(ei.value)
    # with the write healed the BREACH itself keeps blocking exposure
    _fix_save(b)
    assert b._persist() is True
    order2 = b.submit_intent({"symbol": "BTC/USD", "side": "buy",
                              "qty": 0.1})
    assert order2["status"] == "rejected"
    assert order2["reason_code"] == "reconciliation_breach"
    # and once a write succeeds the breach IS durable - a restart now
    # keeps the block (the C7 contract the v1.9 response relies on)
    reloaded2 = real_build(eng, config_path=cfg)
    assert reloaded2.reconciliation["ok"] is False


def test_p0_06_healthy_writes_report_durable_true_with_no_warning(
        tmp_path, monkeypatch):
    eng, b, cfg, real_build, client = _api(tmp_path, monkeypatch)
    rec = client.post("/api/paper/reconcile").json()
    assert rec["ok"] is True
    assert rec["durable"] is True
    assert "warning" not in rec
    k = client.post("/api/paper/kill",
                    json={"operator": "ops", "reason": "drill"}).json()
    assert k["durable"] is True
    assert "warning" not in k
    kc = client.post("/api/paper/kill/clear",
                     json={"operator": "ops", "reason": "drill done"}
                     ).json()
    assert kc["durable"] is True
    assert "warning" not in kc
    # the durable copy agrees with every claim
    reloaded = real_build(eng, config_path=cfg)
    assert reloaded.kill_switch["active"] is False
    assert reloaded.persistence_ok is True
