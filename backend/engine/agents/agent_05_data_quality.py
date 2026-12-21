"""Agent 05/21 - Data Quality (analytical).

Validates and cleans the bars: drops NaN rows, removes non-positive
prices, reports how many rows were removed.
"""
from ..base_agent import BaseAgent


class DataQualityAgent(BaseAgent):
    id = "data_quality"
    name = "Data Quality"
    role = "analytical"
    description = "Validates OHLCV data (NaNs, gaps, bad prices) before analysis."

    def process(self, ctx):
        df = ctx["bars"]
        rows_in = len(df)
        bad = int(df["close"].isna().sum() + (df["close"] <= 0).sum())
        df = df.dropna()
        df = df[df["close"] > 0].reset_index(drop=True)
        ctx["bars"] = df
        return {"agent": "data_quality", "rows_in": int(rows_in),
                "rows_out": int(len(df)), "bad_values": bad,
                "status": "ok" if rows_in == len(df) else "cleaned"}
