from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, uuid5

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.assets.seed import seed_assets
from alpha_radar.config import get_settings
from alpha_radar.event_alerts.early_dispatch import warning_payload
from alpha_radar.event_alerts.models import PushDevice
from alpha_radar.event_alerts.service import active_feed, enqueue, push_payload
from alpha_radar.event_contracts.service import seed_indices
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_strategy import Candle
from alpha_radar.event_contracts.strategy import Bar
from alpha_radar.event_simulator import recovery
from alpha_radar.event_simulator.models import SimulationBet
from alpha_radar.event_simulator.recovery_models import RecoveryBet
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import SimulationStats
from alpha_radar.event_simulator.schemas import (
    DoublingSettings,
    MoneyManagementSettings,
    RecoverySettings,
    SimulationSettings,
)
from alpha_radar.event_simulator.service import build_run, save_money_management
from alpha_radar.market_data.seed import seed_market_instruments
from alpha_radar.shock_shadow import formal
from alpha_radar.shock_shadow.correction import reconcile_last_refund
from alpha_radar.shock_shadow.formal import reserve, touch
from alpha_radar.shock_shadow.half_entry import HalfEntry, Update
from alpha_radar.shock_shadow.journal import Journal
from alpha_radar.shock_shadow.models import ShockRequest
from alpha_radar.shock_shadow.monitor import ScanFrame, board, describe
from alpha_radar.shock_shadow.protection import DailyProtection
from alpha_radar.shock_shadow.public import Quotes
from alpha_radar.shock_shadow.rules import (
    ASSETS,
    VERSION,
    WARMUP,
    Alert,
    M,
    Snapshot,
    Tick,
    detect,
    instant,
)
from alpha_radar.shock_shadow.settlement import MINUTE_BOUND_SOURCE
from alpha_radar.signal_broadcast.schemas import BroadcastEvent, timestamp

B = 6000 * M


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("minute_win", "win"),
        ("minute_loss", "loss"),
        ("straddles", "void"),
        ("touches", "void"),
        ("late_tick", "win"),
        ("repair", "win"),
    ],
)
async def test_missing_expiry_settlement(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, case: str, expected: str
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    monkeypatch.setattr(get_settings(), "event_shock_paper_enabled", True)
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    run = build_run(
        SimulationSettings(doubling=DoublingSettings(enabled=case == "repair")),
        instant(B),
        "strong",
    )
    if case == "repair":
        run.stats = SimulationStats(doubling_step=2).model_dump(mode="json")
    session.add(run)
    await session.commit()
    a = candidate(higher=False)
    assert await reserve(session, a, snapshot(a, a.close_ms + 1500), a.close_ms + 1500)
    opening = a.close_ms + 2000
    expiry = opening + 10 * M
    await touch(session, a.symbol, Tick(Decimal(100), opening, opening), opening)
    (bet,) = await SimulatorRepository(session).active(run.id)
    assert await touch(session, a.symbol, None, expiry + 1000) == 1
    minute = expiry // M * M
    lo, hi = {"minute_loss": (101, 102), "straddles": (99, 101), "touches": (99, 100)}.get(
        case, (98, 99)
    )
    index = Bar(
        open_time=instant(minute),
        close_time=instant(minute + M),
        open=Decimal(lo),
        close=Decimal(hi),
        low=Decimal(lo),
        high=Decimal(hi),
    )
    if case == "late_tick":
        assert (
            await touch(
                session, a.symbol, Tick(Decimal(99), expiry + 900, expiry + 1500), expiry + 1500
            )
            == 0
        )
    else:
        assert (
            await touch(
                session, a.symbol, None, minute + M - 1, minute=index, expiry=instant(expiry)
            )
            == 1
        )
        assert (
            await touch(
                session,
                a.symbol,
                None,
                minute + M,
                minute=index.model_copy(update={"is_closed": False}),
                expiry=instant(expiry),
            )
            == 1
        )
        assert (
            await touch(
                session, a.symbol, None, minute + M, minute=index, expiry=instant(expiry + M)
            )
            == 1
        )
        end = minute + 2 * M
        if case == "repair":
            await touch(session, a.symbol, None, end, expiry=instant(expiry), finalize_expired=True)
            assert bet.status == "void"
            await reconcile_last_refund(session, bet.id, index, end + 1000)
            await session.commit()
            assert bet.assessment["original_refund"]
            with pytest.raises(ValueError, match="expected_missing_price_refund"):
                await reconcile_last_refund(session, bet.id, index, end + 2000)
            await session.rollback()
            await session.refresh(bet)
            await session.refresh(run)
        else:
            assert await touch(
                session,
                a.symbol,
                None,
                minute + M,
                minute=index,
                expiry=instant(expiry),
                finalize_expired=True,
            ) == (1 if expected == "void" else 0)
            for _ in range(2):
                assert (
                    await touch(
                        session,
                        a.symbol,
                        None,
                        end,
                        minute=index,
                        expiry=instant(expiry),
                        finalize_expired=True,
                    )
                    == 0
                )
    assert bet.status == expected
    assert run.total_bets == run.settled_bets == bet.settlement_sequence == 1
    assert bet.settlement_price == (Decimal(99) if case == "late_tick" else None)
    assert (bet.settlement_source == MINUTE_BOUND_SOURCE) == (
        case in ("minute_win", "minute_loss", "repair")
    )
    stats = SimulationStats.model_validate(run.stats).overall
    assert (stats.wins, stats.losses, stats.voids) == (
        int(expected == "win"),
        int(expected == "loss"),
        int(expected == "void"),
    )
    assert bet.net_pnl is not None
    assert run.current_bankroll == run.starting_bankroll + bet.net_pnl
    if case == "repair":
        assert SimulationStats.model_validate(run.stats).doubling_step == 0
    assert (
        run.shock_protection
        and Decimal(str(run.shock_protection["equity"])) == run.current_bankroll
    )


async def test_volume_watch_is_separate_from_entries(session: AsyncSession) -> None:
    from uuid import uuid4

    h, m, _ = series(5, True)
    both = replace(m[0], high=105, low=95)
    item = describe("BTCUSDT", 5, B + M, h, [both], triggered=False)
    assert item.reason == "both_extremes" and item.notice
    assert item.notice == describe("BTCUSDT", 5, B + M, h, [both], triggered=False).notice
    assert "观察" in warning_payload(PushDevice(locale="zh-CN", detailed=True), item.notice)["body"]
    assert describe("BTCUSDT", 30, B + M, h, [both], triggered=False).notice is None
    assert (
        describe("BTCUSDT", 5, B + M, h, [replace(both, volume=16.9)], triggered=False).notice
        is None
    )
    redis = AsyncMock()
    redis.get.return_value = ScanFrame(scan_ms=B + M, slots=[item]).model_dump_json()
    sid = uuid4()
    assert (await board(session, redis, instant(B + M + 1000), sid)).warnings == [item.notice]
    assert not (await board(session, redis, instant(B + 2 * M), sid)).warnings
    assert not (await board(session, redis, instant(B + 3 * M), sid)).slots


def bar(start: int, width: int, lo: float, hi: float, price: float, vol: float) -> Candle:
    return Candle(instant(start), instant(start + width * M), price, hi, lo, price, vol)


def series(width: int, higher: bool) -> tuple[list[Candle], list[Candle], list[Bar]]:
    hist = [bar(B - (WARMUP - i) * width * M, width, 99, 101, 100, 10) for i in range(WARMUP)]
    low, high, close = (96, 100, 96.01) if higher else (100, 104, 103.99)
    minutes = [bar(B, 1, low, high, close, 17)]
    indices = [
        Bar(
            open_time=instant(B),
            close_time=instant(B + M),
            open=Decimal(str(close)),
            close=Decimal(str(close)),
            low=Decimal(low),
            high=Decimal(high),
            is_closed=True,
        )
    ]
    return hist, minutes, indices


def candidate(w: int = 5, higher: bool = True) -> Alert:
    a = detect("BTCUSDT", w, B + M, *series(w, higher))
    assert a is not None
    return a


def snapshot(a: Alert, at: int) -> Snapshot:
    t = Tick(Decimal(str(a.close)), at, at)
    return Snapshot(t, t, a.close_ms, a.close, a.close, a.close, a.close, True)


@pytest.mark.parametrize(("width", "horizon"), [(5, 10), (15, 30)])
@pytest.mark.parametrize("higher", [True, False])
def test_shock_requires_all_conditions(width: int, horizon: int, higher: bool) -> None:
    a = candidate(width, higher)
    assert a.horizon == horizon and a.multiple == 1.7
    assert a.direction == ("higher" if higher else "lower")
    h, m, i = series(width, higher)
    for changed in (
        replace(m[0], volume=16.99),
        replace(m[0], close=100),
        bar(B, 1, 99, 101, 100, 20),
        bar(B, 1, 95, 105, 104, 20),
    ):
        assert detect("BTCUSDT", width, B + M, h, [changed], i) is None
    with pytest.raises(ValueError, match="incomplete"):
        detect("BTCUSDT", width, B + M, h[1:], m, i)
    with pytest.raises(ValueError, match="incomplete"):
        detect("BTCUSDT", width, B + M, h, m, [i[0].model_copy(update={"is_closed": False})])
    with pytest.raises(ValueError):
        detect("BTCUSDT", width, B + M, h, [replace(m[0], confirmed=False)], i)
    more = replace(m[0], opened=instant(B + M), closed=instant(B + 2 * M))
    index2 = i[0].model_copy(update={"open_time": more.opened, "close_time": more.closed})
    assert detect("BTCUSDT", width, B + 2 * M, h, [*m, more], [*i, index2]) is None


def test_request_checks_visible_prices() -> None:
    a = candidate()
    now = a.close_ms + 1250
    s = snapshot(a, now)
    assert s.reason(a, now) == "requested"
    assert replace(s, low=a.tip - 0.01).reason(a, now) == "new_extreme"
    assert replace(s, index_low=a.index_tip - 0.01).reason(a, now) == "new_extreme"
    assert replace(s, index=Tick(Decimal(100), now, now)).reason(a, now) == "request_outside_band"
    assert s.reason(replace(a, index_close=101), now) == "alert_outside_band"
    assert s.reason(a, now + 3000) == "quote_gap"
    assert replace(s, covered=False).reason(a, now) == "quote_gap"
    assert replace(s, start=B).reason(a, now) == "quote_gap"


@pytest.mark.parametrize("higher", [True, False])
async def test_intrabar_half_entry_uses_formal_account(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, higher: bool
) -> None:
    async def lock(repo: SimulatorRepository) -> None:
        pass

    monkeypatch.setattr(SimulatorRepository, "lock", lock)
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    run = build_run(SimulationSettings(), instant(B), "strong")
    session.add(run)
    await session.commit()
    tracker = HalfEntry("BTCUSDT")
    hist = series(5, higher)[0]

    def tick(at: int, price: float) -> Tick:
        return Tick(Decimal(str(price)), at, at)

    tracker.trade(Update(hist[-1], tick(B - 10, 100), B - 5 * M))
    tracker.set_history(hist, B)
    tracker.observe(tick(B - 900, 100), B - 900)
    tracker.observe(tick(B + 100, 100), B + 100)
    extreme = 96 if higher else 104
    step = 1 if higher else -1
    c = replace(
        bar(B, 5, min(100, extreme), max(100, extreme), extreme, 18), opening=100, confirmed=False
    )
    tracker.trade(Update(c, tick(B + 900, extreme), B))
    assert tracker.observe(tick(B + 1000, extreme), B + 1000) is None
    tracker.trade(Update(replace(c, close=extreme + step), tick(B + 1900, extreme + step), B))
    a = tracker.observe(tick(B + 2000, extreme + step), B + 2000)
    assert a and a.armed_ms == B + 1000 and a.close_ms == B + 2000
    assert not a.near(extreme + 2.01 * step, extreme + step)
    assert tracker.observe(tick(B + 2100, extreme + step), B + 2100) is None
    snap = tracker.snapshot()
    assert snap and snap.reason(a, B + 4101) == "quote_gap"
    assert await reserve(session, a, snap, B + 2100)
    assert not await reserve(session, a, snap, B + 2100)
    assert await touch(session, a.symbol, tick(B + 3000, 100), B + 3000) == 1
    assert run.total_bets == 1
    assert (
        await touch(session, a.symbol, tick(B + 3000 + 10 * M, 100 + step), B + 3000 + 10 * M) == 0
    )
    assert run.settled_bets == 1 and run.current_bankroll > 10000
    assert not list(await session.scalars(select(RecoveryBet)))


def test_half_requires_continuous_index_from_bucket_open() -> None:
    tracker = HalfEntry("ETHUSDT")
    for offset in (3000, 4000, 5000):
        t = Tick(Decimal(100), B + offset, B + offset)
        assert tracker.observe(t, t.received) is None and not tracker.covered


@pytest.mark.parametrize(("settle", "outcome"), [("98", "win"), ("94", "loss"), ("97", "tie")])
def test_restart_dedup_and_slippage(tmp_path: Path, settle: str, outcome: str) -> None:
    a = candidate()
    at = a.close_ms + 1500
    path = tmp_path / "paper.ndjson"
    with path.open("a+") as f:
        first = Journal(f)
        first.decide(a, snapshot(a, at), at)
        start = first.pending[a.key].target
        first.price(a.symbol, Tick(Decimal("97"), start, start + 5), None)
        assert first.pending[a.key].opening == 97
    with path.open("a+") as f:
        again = Journal(f)
        again.decide(a, snapshot(a, at), at)
        later = replace(a, bucket=a.bucket + 5 * M, close_ms=a.close_ms + 5 * M)
        again.decide(later, snapshot(later, at + 5 * M), at + 5 * M)
        assert again.stats[10, "overlap"] == 1
        expiry = again.pending[a.key].expiry
        again.price(a.symbol, Tick(Decimal(settle), expiry, expiry + 40), None)
        again.price(a.symbol, Tick(Decimal(settle), expiry, expiry + 40), None)
        assert not again.pending and again.stats[10, outcome] == 1
        assert again.stats[10, "requested"] == 1 and again.stats[10, "alerts"] == 2


def test_missing_target_second(tmp_path: Path) -> None:
    a = candidate()
    at = a.close_ms + 350
    with (tmp_path / "paper").open("a+") as f:
        j = Journal(f)
        j.decide(a, snapshot(a, at), at)
        target = j.pending[a.key].target
        j.price(a.symbol, Tick(Decimal("96"), target - 1, target + 100), None)
        assert j.pending[a.key].opening is None
        j.expire_missing(target + 1000)
        assert not j.pending and j.stats[10, "missing_open"] == 1
        later = replace(a, bucket=a.bucket + 5 * M, close_ms=a.close_ms + 5 * M)
        j.decide(later, snapshot(later, at + 5 * M), at + 5 * M)
        assert j.stats[10, "overlap"] == 1


def test_index_stream_gap_and_field_identity() -> None:
    q = Quotes()
    for t in (B - 1000, B, B + 3000):
        tick = q.consume(
            "BTCUSDT",
            {
                "stream": "btcusdt@markPrice@1s",
                "data": {"s": "BTCUSDT", "E": t, "e": "markPriceUpdate", "i": "90", "p": "999"},
            },
            t + 5,
        )
        assert tick and tick.price == 90
        assert q.covered == (t == B)


def test_exact_profit_threshold_and_cash_only_on_settlement() -> None:
    base = DailyProtection().on_date(B)
    ticket = base.ticket(10)
    assert ticket.stake == 100 and base.settle(ticket, "loss").mode == "normal"
    below = replace(base, equity=Decimal("10219.99")).settle(ticket, "win")
    assert below.equity == Decimal("10299.99") and below.mode == "normal"
    at = replace(base, equity=Decimal("10220")).settle(ticket, "win")
    assert at.equity == 10300 and at.mode == "protected_paper"
    shadow = at.settle(ticket, "loss")
    assert shadow.equity == 10200 and shadow.mode == "recovery_shadow"


def test_two_protection_cycles_through_requests_prices_and_restart(tmp_path: Path) -> None:
    path = tmp_path / "cash.ndjson"
    template = candidate()
    outcomes = (
        "win win win win win loss win loss win tie win missing_expiry win loss win win win win"
    ).split()
    routes = (
        ["paper"] * 6 + ["recovery_shadow"] * 7 + ["paper"] + ["recovery_shadow"] * 3 + ["paper"]
    )
    for i, (outcome, route) in enumerate(zip(outcomes, routes, strict=True)):
        # Reopen after every settlement; reopen once more between request and opening.
        a = replace(template, bucket=B + i * 15 * M, close_ms=B + (i * 15 + 1) * M)
        at = a.close_ms + 1250
        with path.open("a+") as file:
            book = Journal(file)
            book.decide(a, snapshot(a, at), at)
            order = book.pending[a.key]
            assert order.ticket and order.ticket.route == route
            assert (order.ticket.stake > 0) == (route == "paper")
            before = book.account.equity
        with path.open("a+") as file:
            book = Journal(file)
            book.decide(a, snapshot(a, at), at)
            book.price(a.symbol, Tick(Decimal(100), order.target, order.target), None)
            if outcome == "missing_expiry":
                book.expire_missing(order.expiry + 1000)
            else:
                tick = Tick(
                    Decimal({"win": 101, "loss": 99, "tie": 100}[outcome]),
                    order.expiry,
                    order.expiry,
                )
                book.price(a.symbol, tick, None)
                book.price(a.symbol, tick, None)
            if route != "paper":
                assert book.account.equity == before
            if i == 2:
                assert book.account.mode == "normal"
            if i in (3, 4, 12, 16):
                assert book.account.mode == "protected_paper"
            if i in (5, 7, 13):
                assert book.account.mode == "recovery_shadow" and book.account.shadow_wins == 0
    with path.open("a+") as file:
        book = Journal(file)
        assert book.account.mode == "protected_paper" and book.account.cycle == 2
        assert book.route_stats["paper"]["loss"] == 2
        assert book.route_stats["paper"]["win"] == 6
        assert book.stats[10, "requested"] == len(outcomes)


def test_pending_tickets_keep_their_route_across_cycles_and_utc8_midnight() -> None:
    midnight = int(datetime(2026, 12, 10, 16, tzinfo=UTC).timestamp()) * 1000
    old = DailyProtection().on_date(midnight - 1)
    old = replace(old, mode="protected_paper", equity=Decimal("10310.00"))
    paper = old.ticket(30)
    first = old.settle(paper, "loss")
    shadow = first.ticket(10)
    recovered = first.settle(shadow, "win").settle(shadow, "win").settle(shadow, "win")
    assert recovered.mode == "protected_paper"
    late_result = recovered.settle(paper, "loss")
    assert late_result.equity < recovered.equity and late_result.mode == "recovery_shadow"
    second = late_result
    assert second.cycle == 2 and second.settle(shadow, "win") == second
    end = second.settle(second.ticket(30), "win")
    new = end.on_date(midnight)
    assert new.day == "2026-12-11" and new.day_start == end.equity
    assert new.mode == "normal" and new.shadow_wins == new.cycle == 0
    assert new.settle(shadow, "win") == new
    assert new.settle(paper, "win").equity == new.day_start + paper.stake * Decimal("0.8")
    assert new.on_date(midnight + 1) == new


def test_pre_upgrade_request_never_becomes_a_cash_bet(tmp_path: Path) -> None:
    a = candidate()
    target = a.close_ms + 2000
    expiry = target + a.horizon * M
    old = dict(
        version=VERSION,
        kind="decision",
        key=a.key,
        alert=asdict(a),
        reason="requested",
        observed_at=target - 10,
        target=target,
        expiry=expiry,
    )
    path = tmp_path / "legacy.ndjson"
    path.write_text(json.dumps(old) + "\n", encoding="utf-8")
    with path.open("a+") as file:
        book = Journal(file)
        assert book.pending[a.key].ticket is None
        book.price(a.symbol, Tick(Decimal(100), target, target), None)
        book.price(a.symbol, Tick(Decimal(110), expiry, expiry), None)
    with path.open("a+") as file:
        book = Journal(file)
        assert book.account.equity == 10000 and book.route_stats["legacy_shadow"]["win"] == 1
        assert book.stats[10, "win"] == 1


def test_clock_rollback_does_not_poison_saved_day(tmp_path: Path) -> None:
    path = tmp_path / "clock.ndjson"
    with path.open("a+") as file:
        book = Journal(file)
        book.write("started", at=B)
        with pytest.raises(ValueError, match="clock_reversed"):
            book.write("started", at=B - 24 * 60 * M)
    with path.open("a+") as file:
        assert Journal(file).account.day == DailyProtection().on_date(B).day


async def test_formal_account_switch_and_profit_cycle(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def sqlite_lock(repo: SimulatorRepository) -> None:
        pass

    monkeypatch.setattr(SimulatorRepository, "lock", sqlite_lock)
    monkeypatch.setattr(get_settings(), "event_shock_paper_enabled", True)
    monkeypatch.setattr(get_settings(), "event_simulator_enabled", True)
    monkeypatch.setattr(get_settings(), "signal_broadcast_enabled", True)
    sent: list[BroadcastEvent] = []

    async def publish(events: tuple[BroadcastEvent, ...]) -> None:
        assert not session.in_transaction()
        sent.extend(events)

    monkeypatch.setattr(formal, "publish_qualified", publish)
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    run = build_run(SimulationSettings(), instant(B), "strong")
    session.add(run)
    await session.commit()
    template = candidate()
    assert await enqueue(session, instant(B), False) == 0
    for i, outcome in enumerate([1, 1, 1, 1, -1, 1, 1, 1, 0]):
        a = replace(template, bucket=B + i * 15 * M, close_ms=B + (i * 15 + 1) * M)
        ms = a.close_ms + 1500
        assert await reserve(session, a, snapshot(a, ms), ms)
        assert not await reserve(session, a, snapshot(a, ms), ms)
        start = (ms // 1000 + 1) * 1000
        end = start + 10 * M
        before = run.current_bankroll
        assert await touch(session, a.symbol, Tick(Decimal(100), start, start), start) == 1
        assert await enqueue(session, instant(start), False) == 1
        assert await enqueue(session, instant(start), False) == 0
        (entry,) = (await active_feed(session, instant(start))).signals
        assert entry.route == ("shadow" if 5 <= i <= 7 else "paper")
        record = await session.get(EventShadowSignal, entry.signal_id)
        assert record is not None
        assert (
            "/100"
            not in push_payload(
                PushDevice(locale="zh-CN", detailed=True), record, entry.expires_at
            )["body"]
        )
        assert await touch(session, a.symbol, Tick(Decimal(100 + outcome), end, end), end) == 0
        assert await touch(session, a.symbol, None, end + 1000) == 0
        if 5 <= i <= 7:
            assert run.current_bankroll == before
        assert run.shock_protection
        if i == 4:
            assert run.shock_protection["mode"] == "recovery_shadow"
        if i == 7:
            assert run.shock_protection["mode"] == "protected_paper"
    bets = list(await session.scalars(select(SimulationBet)))
    assert len(bets) == run.total_bets == run.settled_bets == 6
    assert bets[-1].status == "void"
    assert len(list(await session.scalars(select(RecoveryBet)))) == 3
    for width, horizon in ((30, 60), (240, 1440)):
        a = replace(
            template,
            bucket=B + 10 * 15 * M,
            close_ms=B + (10 * 15 + 1) * M,
            period=width,
            horizon=horizon,
        )
        ms = a.close_ms + 1500
        assert not await reserve(session, a, snapshot(a, ms), ms)
    run.status = "paused"
    await session.commit()
    a = replace(template, bucket=B + 11 * 15 * M, close_ms=B + (11 * 15 + 1) * M)
    assert not await reserve(session, a, snapshot(a, a.close_ms + 1000), a.close_ms + 1000)
    assert [item.message.data.id for item in sent] == [bet.event_signal_id.hex for bet in bets]
    assert all(item.message.data.score == "0" for item in sent)


async def test_doubling_shadow_and_account_wide_slot(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    monkeypatch.setattr(get_settings(), "event_shock_paper_enabled", True)
    monkeypatch.setattr(get_settings(), "signal_broadcast_enabled", True)
    publish = AsyncMock()
    monkeypatch.setattr(formal, "publish_qualified", publish)
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    run = build_run(
        SimulationSettings(doubling=DoublingSettings(enabled=True, initial_stake=Decimal(25))),
        instant(B),
        "strong",
    )
    session.add(run)
    await session.flush()
    await recovery.configure(session, run, instant(B), RecoverySettings(), [])
    await session.commit()
    template = candidate()
    other = replace(candidate(15), symbol="ETHUSDT", asset=ASSETS["ETHUSDT"])
    for i, (outcome, step, stake, factor) in enumerate(
        [(-1, 1, 25, 1), (-1, 2, 50, 2), (1, 2, None, None), (1, 0, 100, 4), (1, 0, 25, 1)]
    ):
        close = B + (i * 15 + 1) * M
        a = replace(template, bucket=close - M, close_ms=close)
        simultaneous = replace(other, bucket=close - M, close_ms=close)
        now = close + 1500
        assert await reserve(session, a, snapshot(a, now), now)
        assert not await reserve(session, simultaneous, snapshot(simultaneous, now), now)
        rejected = await session.get(ShockRequest, uuid5(NAMESPACE_URL, simultaneous.key))
        assert rejected is not None and rejected.status == "position_busy"
        start = close + 2000
        publish.reset_mock()
        await touch(session, a.symbol, Tick(Decimal(100), start, start), start)
        active = await SimulatorRepository(session).active(run.id)
        assert [bet.virtual_stake for bet in active] == ([] if stake is None else [stake])
        if factor is None:
            publish.assert_not_awaited()
        else:
            publish.assert_awaited_once()
            assert publish.await_args is not None
            (event,) = publish.await_args.args[0]
            assert event.message.data.doubling_multiplier == factor
        assert bool(await recovery.pending_shadow(session, run.id)) == (stake is None)
        end = start + 10 * M
        bankroll = run.current_bankroll
        await touch(session, a.symbol, Tick(Decimal(100 + outcome), end, end), end)
        await session.refresh(run)
        assert SimulationStats.model_validate(run.stats).doubling_step == step
        if stake is None:
            assert run.current_bankroll == bankroll
        # A delayed candidate confirmed while the prior position was still open.
        stale = replace(other, bucket=end - M, close_ms=end - 500)
        assert not await reserve(session, stale, snapshot(stale, end + 500), end + 500)
        rejected = await session.get(ShockRequest, uuid5(NAMESPACE_URL, stale.key))
        assert rejected is not None and rejected.status == "before_position_closed"
    assert run.total_bets == run.settled_bets == 4


@pytest.mark.parametrize(("multiplier", "step", "expected"), [(2, 2, 4), (1.5, 1, 1.5), (3, 2, 9)])
async def test_doubling_settings_do_not_reprice_reserved_order(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    multiplier: int | float,
    step: int,
    expected: int | float,
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    monkeypatch.setattr(get_settings(), "event_shock_paper_enabled", True)
    monkeypatch.setattr(get_settings(), "signal_broadcast_enabled", True)
    publish = AsyncMock()
    monkeypatch.setattr(formal, "publish_qualified", publish)
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    original = SimulationSettings(
        doubling=DoublingSettings(enabled=True, multiplier=Decimal(str(multiplier)))
    )
    run = build_run(original, instant(B), "strong")
    run.stats = SimulationStats(doubling_step=step).model_dump(mode="json")
    session.add(run)
    await session.commit()
    a = candidate()
    now = a.close_ms + 1500
    assert await reserve(session, a, snapshot(a, now), now)
    await save_money_management(
        session,
        run.id,
        MoneyManagementSettings(
            markets=original.markets,
            stake_mode=original.stake_mode,
            fixed_stake=original.fixed_stake,
            stake_percent=original.stake_percent,
            max_daily_loss_percent=original.max_daily_loss_percent,
            doubling=DoublingSettings(
                enabled=True, initial_stake=Decimal(50), multiplier=Decimal(4)
            ),
        ),
    )
    start = a.close_ms + 2000
    await touch(session, a.symbol, Tick(Decimal(100), start, start), start)
    (bet,) = await SimulatorRepository(session).active(run.id)
    assert bet.virtual_stake == Decimal(str(expected))
    publish.assert_awaited_once()
    assert publish.await_args is not None
    (event,) = publish.await_args.args[0]
    data = event.message.data
    assert data.doubling_multiplier == expected
    assert type(data.doubling_multiplier) is type(expected)
    expiry = start + 10 * M
    await touch(session, a.symbol, Tick(Decimal(99), expiry, expiry), expiry)
    await session.refresh(run)
    assert SimulationStats.model_validate(run.stats).doubling_step == 0
    assert SimulationSettings.model_validate(run.settings_snapshot).doubling.initial_stake == 50
    assert run.current_bankroll == 10000 - Decimal(str(expected))


@pytest.mark.parametrize("case", ["committed", "rollback", "missing_open", "relay_error"])
async def test_shock_broadcast_follows_funded_commit(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    monkeypatch.setattr(get_settings(), "signal_broadcast_enabled", True)
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    session.add(build_run(SimulationSettings(), instant(B), "strong"))
    await session.commit()
    a = candidate(15, False)
    ms = a.close_ms + 1500
    start = (ms // 1000 + 1) * 1000
    publish = AsyncMock(side_effect=RuntimeError("relay down") if case == "relay_error" else None)
    monkeypatch.setattr(formal, "publish_qualified", publish)
    assert await reserve(session, a, snapshot(a, ms), ms)
    publish.assert_not_awaited()
    price = Decimal("100.01234567")
    tick = Tick(price, start, start)
    if case == "rollback":
        with monkeypatch.context() as patch:
            patch.setattr(session, "commit", AsyncMock(side_effect=RuntimeError("commit failed")))
            with pytest.raises(RuntimeError, match="commit failed"):
                await touch(session, a.symbol, tick, start)
        await session.rollback()
        publish.assert_not_awaited()
        assert await session.scalar(select(SimulationBet)) is None
    if case == "missing_open":
        assert await touch(session, a.symbol, None, start + 1000) == 0
        publish.assert_not_awaited()
        return
    await touch(session, a.symbol, tick, start)
    await touch(session, a.symbol, tick, start)
    publish.assert_awaited_once()
    bet = await session.scalar(select(SimulationBet))
    assert bet is not None
    assert publish.await_args is not None
    (event,) = publish.await_args.args[0]
    data = event.message.data
    assert (data.id, data.timeframe, data.direction) == (bet.event_signal_id.hex, "30m", "down")
    assert (data.reference_price, data.occurred_at) == (str(price), timestamp(instant(ms)))
