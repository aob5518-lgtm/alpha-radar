"""Model registry imported by Alembic."""

from alpha_radar.assets.models import Asset, AssetAlias, AssetProviderMapping
from alpha_radar.event_alerts.models import (
    AlertActivation,
    IntentAlert,
    PushDelivery,
    PushDevice,
    SignalAlert,
    SignalDelivery,
)
from alpha_radar.event_contracts.models import EventContractDecision
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_reviews.models import PaperAIReview, PaperReviewModel, WarningFact
from alpha_radar.event_semi_auto.models import ExecutionAudit, LiveIntent, RealBet, SemiAutoSettings
from alpha_radar.event_simulator.models import SimulationBet, SimulationDecision, SimulationSession
from alpha_radar.event_simulator.recovery_models import RecoveryBet, RecoveryEpisode, RecoverySwitch
from alpha_radar.events.models import Event, EventAsset, EventSourceReference
from alpha_radar.market_data.models import MarketCandle, MarketInstrument, MarketQuote
from alpha_radar.shock_shadow.models import ShockRequest
from alpha_radar.sources.models import Source, SourceDocument, SourceDocumentVersion

__all__ = [
    "AlertActivation",
    "Asset",
    "AssetAlias",
    "AssetProviderMapping",
    "Event",
    "EventAsset",
    "EventSourceReference",
    "EventContractDecision",
    "EventShadowSignal",
    "ExecutionAudit",
    "LiveIntent",
    "IntentAlert",
    "PushDelivery",
    "PaperAIReview",
    "PaperReviewModel",
    "PushDevice",
    "RealBet",
    "RecoveryBet",
    "RecoveryEpisode",
    "RecoverySwitch",
    "SemiAutoSettings",
    "SignalAlert",
    "ShockRequest",
    "SignalDelivery",
    "SimulationBet",
    "SimulationDecision",
    "SimulationSession",
    "MarketCandle",
    "MarketInstrument",
    "MarketQuote",
    "Source",
    "SourceDocument",
    "SourceDocumentVersion",
    "WarningFact",
]
