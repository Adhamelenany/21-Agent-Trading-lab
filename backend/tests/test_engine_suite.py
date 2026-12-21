def test_all_neutral_is_zero():
    agg = _agg()
    out = agg.process({"symbol": "X", "votes": [
        {"agent": a, "direction": "neutral", "strength": 0.0}
        for a in ("trend", "momentum", "sentiment", "mean_reversion",
                  "pattern", "volume", "volatility")]}])
    assert out["score"] == 0.0 and out["direction"] == "neutral"
    assert out["confidence"] == 0.0
