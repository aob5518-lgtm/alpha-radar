"""Daily virtual-funds routing for the shock reversal journal."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta, timezone
from decimal import Decimal
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict

from alpha_radar.event_simulator.rules import cash_result, stake_for
from alpha_radar.event_simulator.schemas import ProfitProtectionSettings, SimulationSettings

from .rules import instant

LOCAL_ZONE = timezone(timedelta(hours=8))
TRIGGER = Decimal("0.03")
RECOVERY_WINS = 3
SETTINGS = SimulationSettings(
    starting_bankroll=Decimal("10000.00"),
    stake_mode="percentage",
    stake_percent=Decimal("1"),
    payout_10m=Decimal("1.80"),
    payout_30m=Decimal("1.80"),
)
POLICY = {
    "version": "shock-paper-profit-protection-v1",
    "timezone": "UTC+08:00",
    "starting_equity": str(SETTINGS.starting_bankroll),
    "stake_percent": str(SETTINGS.stake_percent),
    "payout_10m": str(SETTINGS.payout_10m),
    "payout_30m": str(SETTINGS.payout_30m),
    "profit_fraction": str(TRIGGER),
    "recovery_wins": RECOVERY_WINS,
}


class Ticket(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    route: Literal["paper", "recovery_shadow"]
    day: str
    cycle: int
    stake: Decimal
    payout: Decimal


@dataclass(frozen=True)
class DailyProtection:
    equity: Decimal = SETTINGS.starting_bankroll
    day_start: Decimal = SETTINGS.starting_bankroll
    day: str = ""
    mode: Literal["normal", "protected_paper", "recovery_shadow"] = "normal"
    cycle: int = 0
    shadow_wins: int = 0
    change: str = "initialized"
    settings: ProfitProtectionSettings = field(default_factory=ProfitProtectionSettings)
    settings_updated_at: str | None = None

    def on_date(self, at: int) -> Self:
        day = instant(at).astimezone(LOCAL_ZONE).date().isoformat()
        if day == self.day:
            return self
        if day < self.day:
            raise ValueError("paper_ledger_clock_reversed")
        return type(self)(
            equity=self.equity,
            day_start=self.equity,
            day=day,
            change="new_day",
            settings=self.settings,
            settings_updated_at=self.settings_updated_at,
        )

    def ticket(self, horizon: int) -> Ticket:
        if horizon not in (10, 30):
            raise ValueError("unsupported_paper_horizon")
        paper = self.mode != "recovery_shadow"
        return Ticket(
            route="paper" if paper else "recovery_shadow",
            day=self.day,
            cycle=self.cycle,
            stake=stake_for(SETTINGS, self.equity) if paper else Decimal(0),
            payout=SETTINGS.payout_10m if horizon == 10 else SETTINGS.payout_30m,
        )

    def settle(self, ticket: Ticket, outcome: str) -> Self:
        if outcome in ("tie", "missing_open", "missing_expiry"):
            return self
        if outcome not in ("win", "loss"):
            raise ValueError("invalid_paper_outcome")
        current_cycle = ticket.day == self.day and ticket.cycle == self.cycle
        if ticket.route == "recovery_shadow":
            if not self.settings.enabled or self.mode != "recovery_shadow" or not current_cycle:
                return self
            wins = self.shadow_wins + 1 if outcome == "win" else 0
            if wins >= self.settings.win_target:
                return replace(
                    self,
                    mode="protected_paper",
                    shadow_wins=0,
                    change="three_wins" if self.settings.win_target == 3 else "shadow_wins_reached",
                )
            return replace(self, shadow_wins=wins)

        _, pnl = cash_result(ticket.stake, ticket.payout, outcome)
        state = replace(self, equity=self.equity + pnl)
        if (
            self.settings.enabled
            and self.mode == "normal"
            and state.equity - self.day_start
            >= self.day_start * self.settings.profit_percent / Decimal(100)
        ):
            return replace(state, mode="protected_paper", change="profit_reached")
        if self.settings.enabled and self.mode == "protected_paper" and outcome == "loss":
            return replace(state, mode="recovery_shadow", cycle=self.cycle + 1, change="paper_loss")
        return state

    def report(self) -> dict[str, object]:
        result: dict[str, object] = {
            **asdict(self),
            "equity": str(self.equity),
            "day_start": str(self.day_start),
            "realized_today": str(self.equity - self.day_start),
            "settings": self.settings.model_dump(mode="json"),
        }
        # Keep the frozen default journal representation readable without rewriting archives.
        if self.settings_updated_at is None and self.settings == ProfitProtectionSettings():
            result.pop("settings")
            result.pop("settings_updated_at")
        return result
