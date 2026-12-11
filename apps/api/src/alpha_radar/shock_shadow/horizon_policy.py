"""One fixed engineering policy; no historical parameter search."""

import hashlib
import json
from dataclasses import asdict, dataclass

VERSION = "event-horizon-paper-v1"
REVERSAL = "horizon-reversal-10m-v1"
PULLBACK = "horizon-pullback-30m-v1"
ENTRY_RULES = (REVERSAL, PULLBACK)


@dataclass(frozen=True)
class Policy:
    history_minutes: int = 1200
    rsi_history: int = 200
    volume_window: int = 20
    volume_multiple: float = 1.7
    rsi_low: float = 30
    rsi_high: float = 70
    reset_low: float = 45
    reset_high: float = 55
    ema_period: int = 20
    ema_history_bars: int = 30
    slope_bars: int = 3
    reversal_wait_minutes: int = 3
    pullback_wait_minutes: int = 5
    adverse_atr: float = 1
    max_reversal_retracement: float = 0.75
    pullback_zone_atr: float = 0.25
    pullback_close_atr: float = 0.5
    request_slippage_atr: float = 0.25


POLICY = Policy()
POLICY_HASH = hashlib.sha256(
    json.dumps(asdict(POLICY), sort_keys=True, separators=(",", ":")).encode()
).hexdigest()
