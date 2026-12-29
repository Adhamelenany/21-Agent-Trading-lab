"""Developer 3 test suite (spec P1-1): the isolated Paper Trading layer.

Covers the documented order cycle and every P1-1 acceptance fact:
- independent paper account (separate cash/positions from the engine's
  simulator portfolio);
- intent -> risk decision -> queued -> paper fill/reject -> position
  update -> trade/ledger -> audit event, with reason codes;
- ASSUMED costs (commission/spread/slippage) labelled cost_basis;
- unique ids + client-order-id idempotency (retry, and RESTART);
- restore WITHOUT re-executing old orders (queued -> cancelled);
- reconciliation: tamper -> breach -> new entries blocked + alert,
  risk-reducing orders still possible;
- kill switch blocks new exposure, keeps reductions;
- stale/missing/non-final price data can never produce an entry fill;
- session order budget;
- NO BROKER TRANSPORT: no network-capable imports anywhere in the
  paper package, and register_adapter refuses live adapters (the
  shipped build cannot send a single order to any broker).

Run (from repo root):  python -m pytest backend/tests/test_dev3_paper.py -v
"""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))

from paper.broker import PaperBroker, PaperOrderError  # noqa: E402
from paper import adapter as paper_adapter  # noqa: E402
from paper import settings as paper_settings  # noqa: E402


def make_broker(tmp_path=None, **kw):
    kw.setdefault("symbols", ["BTC/USD", "AAPL"])
    kw.setdefault("initial_cash", 100000.0)
    kw.setdefault("max_price_age_sec", 60.0)
    kw.setdefault("order_ttl_sec", 60.0)
    if tmp_path is not None:
        kw["state_path"] = str(tmp_path / "paper_state.json")
    return PaperBroker(**kw)


# v1.6-closure (C2): the event-clock contract - orders fill only on a
# candle STRICTLY NEWER than the one they were decided on, at that new
# candle's OPEN. These helpers feed explicit, increasing bar timestamps.
def _ts(i):
    return f"2026-01-01T00:{i:02d}:00+00:00"


def feed(b, sym, price, i, final=True, source="test"):
    b.observe_price(sym, price, ts=_ts(i), final=final,
                    bar={"open": price, "high": price * 1.001,
                         "low": price * 0.999, "close": price,
                         "volume": 10.0}, source=source)


# ----------------------------------------------------------------------
# the order cycle
# ----------------------------------------------------------------------
def test_order_cycle_queued_fill_ledger_audit():
    b = make_broker()
    feed(b, "BTC/USD", 60000.0, 1)                 # candle 1 (final)
    o = b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.2,
                         "client_order_id": "c1"})
    assert o["status"] == "queued"          # phase 3: queued
    assert b.tick() == []                    # C2: same candle NEVER fills
    feed(b, "BTC/USD", 60100.0, 2)                 # candle 2 (final)
    fills = b.tick()                        # phase 4: paper fill
    assert len(fills) == 1
    f = fills[0]
    # C2: filled at candle 2's OPEN (60100) + half-spread (1bps) +
    # slippage (2bps) = 60100 * 1.0003 under the default cost table
    assert f["exec_price"] == pytest.approx(60100.0 * 1.0003, rel=1e-9)
    assert f["commission"] > 0
    assert f["cost_basis"] == "assumed"     # never presented as real
    assert f["fill_id"].startswith("PF-") and f["order_id"].startswith("PO-")
    assert f["bar_ts"] == _ts(2) and f["bar_final"] is True
    # phase 5: position update from the ledger
    assert b.positions["BTC/USD"]["qty"] == pytest.approx(0.2)
    # phase 6: cash debited notional + commission
    assert b.cash < 100000.0
    # phase 7: audit events for the full cycle
    events = [a["event"] for a in b.export_audit()]
    assert "order_queued" in events and "order_filled" in events


def test_reject_reasons_are_explicit_not_silent():
    b = make_broker()
    # entry without any price data
    r = b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.1})
    assert r["status"] == "rejected" and r["reason_code"] == "no_valid_price_data"
    # stale price is not a fill price
    feed(b, "BTC/USD", 60000.0, 1)
    b.last_final_bar["BTC/USD"]["received_at"] = time.time() - 9999
    r = b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.1})
    assert r["reason_code"] == "no_valid_price_data"
    # non-final (in-progress) candle is not a fill price either
    feed(b, "BTC/USD", 60000.0, 2, final=False)
    r = b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.1})
    assert r["reason_code"] == "no_valid_price_data"


def test_idempotency_retry_never_executes_twice():
    b = make_broker()
    feed(b, "BTC/USD", 60000.0, 1)
    first = b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.1,
                             "client_order_id": "dup-1"})
    feed(b, "BTC/USD", 60100.0, 2)
    b.tick()
    again = b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.1,
                             "client_order_id": "dup-1"})
    assert again["order_id"] == first["order_id"]
    assert len(b.trades) == 1
    assert b.export_audit()[-1]["event"] == "duplicate_intent_ignored"


def test_strict_intent_validation():
    b = make_broker()
    for bad in ({"symbol": "X", "side": "buy", "qty": 0.1},
                {"symbol": "BTC/USD", "side": "hold", "qty": 0.1},
                {"symbol": "BTC/USD", "side": "buy", "qty": -1},
                {"symbol": "BTC/USD", "side": "buy", "qty": True},
                {"symbol": "BTC/USD", "side": "buy", "qty": float("nan")},
                {"symbol": "BTC/USD", "side": "buy", "qty": 0.1,
                 "reduce_only": "yes"}):
        with pytest.raises(PaperOrderError):
            b.submit_intent(bad)


def test_position_and_gross_caps():
    b = make_broker()  # max_position_pct 0.25, gross cap 0.75 default
    feed(b, "BTC/USD", 60000.0, 1)
    r = b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.5})
    assert r["reason_code"] == "position_cap_exceeded"
    assert r["status"] == "rejected"


def test_session_order_budget():
    b = make_broker(max_orders_per_session=2)
    feed(b, "BTC/USD", 60000.0, 1)
    assert b.submit_intent({"symbol": "BTC/USD", "side": "buy",
                            "qty": 0.001})["status"] == "queued"
    feed(b, "BTC/USD", 60100.0, 2)
    b.tick()                              # the buy fills on candle 2
    assert b.submit_intent({"symbol": "BTC/USD", "side": "sell",
                            "qty": 0.001,
                            "reduce_only": True})["status"] == "queued"
    r = b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.001})
    assert r["reason_code"] == "session_order_budget_exhausted"


# ----------------------------------------------------------------------
# kill switch
# ----------------------------------------------------------------------
def test_kill_switch_blocks_new_exposure_allows_reduction():
    b = make_broker()
    feed(b, "BTC/USD", 60000.0, 1)
    b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.2})
    feed(b, "BTC/USD", 60000.0, 2)
    b.tick()                              # the buy fills on candle 2
    b.activate_kill_switch("ops", "circuit test")
    feed(b, "AAPL", 200.0, 3)
    assert b.submit_intent({"symbol": "AAPL", "side": "buy",
                            "qty": 5})["reason_code"] == "kill_switch_active"
    grow = b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.2})
    assert grow["reason_code"] == "kill_switch_active"
    reduce = b.submit_intent({"symbol": "BTC/USD", "side": "sell", "qty": 0.1,
                              "reduce_only": True})
    assert reduce["status"] == "queued"       # risk reduction stays possible
    feed(b, "BTC/USD", 60000.0, 4)
    b.tick()
    assert b.positions["BTC/USD"]["qty"] == pytest.approx(0.1)
    b.deactivate_kill_switch("ops", "restored")
    feed(b, "AAPL", 200.0, 5)
    ok = b.submit_intent({"symbol": "AAPL", "side": "buy", "qty": 1})
    assert ok["status"] == "queued"


def test_reduce_only_cannot_increase():
    b = make_broker()
    feed(b, "BTC/USD", 60000.0, 1)
    b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.2})
    feed(b, "BTC/USD", 60000.0, 2)
    b.tick()                              # the buy fills on candle 2
    r = b.submit_intent({"symbol": "BTC/USD", "side": "sell", "qty": 0.9,
                         "reduce_only": True})
    assert r["reason_code"] == "reduce_only_violation"
    flip = b.submit_intent({"symbol": "BTC/USD", "side": "sell", "qty": 0.5,
                             "reduce_only": True})
    assert flip["reason_code"] == "reduce_only_violation"  # flips to short


# ----------------------------------------------------------------------
# reconciliation
# ----------------------------------------------------------------------
def test_reconciliation_ok_by_default():
    b = make_broker()
    b.observe_price("BTC/USD", 60000.0, final=True)
    b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.2})
    b.tick()
    b.observe_price("BTC/USD", 61000.0, final=True)
    b.submit_intent({"symbol": "BTC/USD", "side": "sell", "qty": 0.1,
                     "reduce_only": True})
    b.tick()
    r = b.reconcile()
    assert r["ok"] is True


def test_reconciliation_breach_blocks_entries_not_reductions():
    b = make_broker()
    feed(b, "BTC/USD", 60000.0, 1)
    b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.2})
    feed(b, "BTC/USD", 60000.0, 2)
    b.tick()
    b.cash += 1234.5                        # tamper: ledger disagrees
    r = b.reconcile()
    assert r["ok"] is False
    assert r["breach"]["mismatches"]
    feed(b, "BTC/USD", 60000.0, 3)
    entry = b.submit_intent({"symbol": "AAPL", "side": "buy", "qty": 1})
    assert entry["reason_code"] == "reconciliation_breach"
    reduce = b.submit_intent({"symbol": "BTC/USD", "side": "sell",
                              "qty": 0.1, "reduce_only": True})
    assert reduce["status"] == "queued"


# ----------------------------------------------------------------------
# persistence: restore WITHOUT re-executing old orders
# ----------------------------------------------------------------------
def test_restore_preserves_account_and_cancels_queued(tmp_path):
    b = make_broker(tmp_path)
    feed(b, "BTC/USD", 60000.0, 1)
    b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.2,
                     "client_order_id": "r-1"})
    feed(b, "BTC/USD", 60000.0, 2)
    b.tick()                                 # the buy fills on candle 2
    # a queued order that must NOT survive as executable
    b.submit_intent({"symbol": "BTC/USD", "side": "sell", "qty": 0.05,
                     "reduce_only": True, "client_order_id": "r-2"})
    b.save_state()

    b2 = PaperBroker.restore(str(tmp_path / "paper_state.json"),
                             symbols=["BTC/USD", "AAPL"])
    assert b2.restored_from["queued_orders_cancelled"] == 1
    assert [o for o in b2.orders.values()
            if o["reason_code"] == "cancelled_on_restore"]
    assert b2.positions["BTC/USD"]["qty"] == pytest.approx(0.2)
    assert b2.cash == pytest.approx(b.cash)
    # replayed intent after the restart: original outcome, no re-execution
    replay = b2.submit_intent({"symbol": "BTC/USD", "side": "buy",
                               "qty": 0.2, "client_order_id": "r-1"})
    assert replay["status"] == "filled"
    assert len(b2.trades) == 1
    assert b2.export_audit()[-1]["event"] == "duplicate_intent_ignored"


def test_save_is_atomic_and_versioned(tmp_path):
    b = make_broker(tmp_path)
    b.save_state()
    raw = json.load(open(str(tmp_path / "paper_state.json")))
    assert raw["schema_version"] == 2        # v1.6-closure (C5/C8) schema
    assert not os.path.exists(str(tmp_path / "paper_state.json.tmp"))


# ----------------------------------------------------------------------
# NO BROKER TRANSPORT (acceptance: paper never sends an order anywhere)
# ----------------------------------------------------------------------
FORBIDDEN_MODULES = ("socket", "ssl", "urllib", "http", "requests",
                    "httpx", "aiohttp", "websocket", "smtplib", "ftplib",
                    "telnetlib", "paramiko", "ftx", "ccxt", "binance",
                    "alpaca", "ib_insync", "oandapy", "zerodha")


def test_paper_package_has_no_network_or_broker_imports():
    """Static proof: the paper layer cannot even build a socket or load
    a broker SDK - there is no code path that could send an order."""
    import ast
    pkg_dir = os.path.join(os.path.dirname(__file__), "..", "paper")
    for fname in os.listdir(pkg_dir):
        if not fname.endswith(".py"):
            continue
        tree = ast.parse(open(os.path.join(pkg_dir, fname)).read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for n in names:
                root = n.split(".")[0]
                assert root not in FORBIDDEN_MODULES, \
                    f"forbidden import {root!r} in paper/{fname}"


def test_adapter_registry_ships_paper_only_and_refuses_live():
    assert set(paper_adapter.registered_adapters()) == {"paper"}
    with pytest.raises(PermissionError):
        paper_adapter.register_adapter("acme_live", object,
                                       allow_live=True)
    assert paper_adapter.LIVE_TRADING_ALLOWED is False


def test_paper_settings_reject_unknown_keys(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"paper": {"nonsense_key": 1}}))
    with pytest.raises(ValueError):
        paper_settings.load_paper_settings(str(cfg))


def test_paper_settings_defaults_and_merge(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"paper": {"initial_cash": 50000.0}}))
    s = paper_settings.load_paper_settings(str(cfg))
    assert s["initial_cash"] == 50000.0
    assert s["max_orders_per_session"] == 200   # default survives
    empty = tmp_path / "empty.json"
    empty.write_text("{}")
    s2 = paper_settings.load_paper_settings(str(empty))
    assert s2 == paper_settings.DEFAULTS
