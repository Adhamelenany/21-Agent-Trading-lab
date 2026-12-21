"""Wires all 21 agents into a running Engine instance.

v1.3: build_agents() is a standalone factory so the backtester can build
a FULLY isolated 21-agent set (its own portfolio, execution queue,
aggregator, memories) - the replay shares nothing with the live engine
(R2 / P2 #2), and the engine lock is no longer needed for backtests.
"""
from .bus import EventBus
from .config import EngineConfig
from .engine import Engine
from .agents.agent_01_orchestrator import OrchestratorAgent
from .agents.agent_02_scheduler import SchedulerAgent
from .agents.agent_03_monitor import HealthMonitorAgent
from .agents.agent_04_data_feed import DataFeedAgent
from .agents.agent_05_data_quality import DataQualityAgent
from .agents.agent_06_feature_engineer import FeatureEngineerAgent
from .agents.agent_07_trend import TrendAgent
from .agents.agent_08_momentum import MomentumAgent
from .agents.agent_09_volatility import VolatilityAgent
from .agents.agent_10_volume import VolumeAgent
from .agents.agent_11_pattern import PatternAgent
from .agents.agent_12_mean_reversion import MeanReversionAgent
from .agents.agent_13_sentiment import SentimentAgent
from .agents.agent_14_anomaly import AnomalyAgent
from .agents.agent_15_regime import RegimeAgent
from .agents.agent_16_aggregator import SignalAggregatorAgent
from .agents.agent_17_risk import RiskManagerAgent
from .agents.agent_18_portfolio import PortfolioAgent
from .agents.agent_19_execution import ExecutionAgent
from .agents.agent_20_backtest import BacktestAgent
from .agents.agent_21_report import ReportAgent

AGENT_CLASSES = [
    OrchestratorAgent, SchedulerAgent, HealthMonitorAgent, DataFeedAgent,
    DataQualityAgent, FeatureEngineerAgent, TrendAgent, MomentumAgent,
    VolatilityAgent, VolumeAgent, PatternAgent, MeanReversionAgent,
    SentimentAgent, AnomalyAgent, RegimeAgent, SignalAggregatorAgent,
    RiskManagerAgent, PortfolioAgent, ExecutionAgent, BacktestAgent, ReportAgent,
]


def build_agents(bus=None, config=None):
    """Create the 21 agents dict (fresh state) on the given bus/config."""
    bus = bus or EventBus()
    agents = {}
    for cls in AGENT_CLASSES:
        agents[cls.id] = cls(bus, config)
    if len(agents) != 21:
        raise RuntimeError(f"expected 21 agents, got {len(agents)}")
    return agents


def build_engine(config=None):
    """Create the Engine with exactly 21 registered agents."""
    config = config or EngineConfig.load()
    bus = EventBus()
    agents = build_agents(bus, config)
    return Engine(config, bus, agents)
