"""Opt-in, demo-account-only XAUUSD execution loop."""
from __future__ import annotations
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
import sys
import math
import time as time_module
from app.config import load_settings
from app.market_data import rates_to_frame
from app.mt5_client import MT5Client, MT5Error
from app.strategy import generate_signal
MAGIC = 26111601
COMMENT = "GOLD_DEMO_BOT"
TRADE_VOLUME = 0.01

def _daily_net_profit(mt5) -> float:
    """Today's realised net P/L for this bot, including trading costs."""
    now_local = datetime.now(ZoneInfo("Africa/Nairobi"))
    local_start = datetime.combine(now_local.date(), time.min, tzinfo=now_local.tzinfo)
    start = local_start.astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    deals = mt5.history_deals_get(start, now)
    if deals is None:
        raise MT5Error(f"Could not read today's deal history: {mt5.last_error()}")
    return sum(float(getattr(d, "profit", 0.0)) + float(getattr(d, "commission", 0.0))
        + float(getattr(d, "swap", 0.0)) + float(getattr(d, "fee", 0.0))
        for d in deals if getattr(d, "magic", None) == MAGIC)

def _already_traded_this_candle(mt5, candle_epoch: int) -> bool:
    now = datetime.now(timezone.utc)
    start = datetime.combine(now.date(), time.min, tzinfo=timezone.utc)
    orders = mt5.history_orders_get(start, now)
    if orders is None:
        raise MT5Error(f"Could not read order history: {mt5.last_error()}")
    return any(getattr(o, "magic", None) == MAGIC and int(getattr(o, "time_setup", 0)) >= candle_epoch for o in orders)

def _normalise_price(price: float, info, direction: str = "nearest") -> float:
    """Align a price to the broker's tradable tick size, not just display digits."""
    digits = int(info.digits)
    tick_size = float(getattr(info, "trade_tick_size", 0.0) or info.point)
    if not math.isfinite(tick_size) or tick_size <= 0:
        raise MT5Error("Invalid broker trade tick size")
    scaled = price / tick_size
    if direction == "down":
        units = math.floor(scaled + 1e-10)
    elif direction == "up":
        units = math.ceil(scaled - 1e-10)
    elif direction == "nearest":
        units = round(scaled)
    else:
        raise ValueError(f"Unsupported price rounding direction: {direction}")
    return round(units * tick_size, digits)


TRAILING_TRIGGER_USD = 2.00
TRAILING_GIVEBACK_USD = 1.00


def _profit_at_close_price(mt5, position, symbol: str, close_price: float) -> float:
    order_type = (mt5.ORDER_TYPE_BUY if position.type == mt5.POSITION_TYPE_BUY
        else mt5.ORDER_TYPE_SELL)
    result = mt5.order_calc_profit(
        order_type, symbol, float(position.volume), float(position.price_open), close_price)
    if result is None:
        raise MT5Error(f"Could not calculate trailing-stop P/L: {mt5.last_error()}")
    value = float(result)
    if not math.isfinite(value):
        raise MT5Error("Broker returned a non-finite trailing-stop P/L")
    return value


def _trailing_stop_price(mt5, position, symbol: str, tick, info,
                         target_profit: float) -> float | None:
    """Return a broker-valid stop, falling back to the best legal positive-profit stop.

    Stop/freeze distances are treated conservatively and prices are rounded
    away from the market to the symbol's actual trade tick size.
    """
    digits = int(info.digits)
    point = float(info.point)
    tick_size = float(getattr(info, "trade_tick_size", 0.0) or point)
    stops_level = float(getattr(info, "trade_stops_level", 0))
    freeze_level = float(getattr(info, "trade_freeze_level", 0))
    # Add one trade tick as a race-condition buffer beyond the broker boundary.
    min_distance = max(stops_level, freeze_level) * point + tick_size
    epsilon = tick_size * 1e-8

    def round_down(price: float) -> float:
        return round(math.floor((price + epsilon) / tick_size) * tick_size, digits)

    def round_up(price: float) -> float:
        return round(math.ceil((price - epsilon) / tick_size) * tick_size, digits)

    if position.type == mt5.POSITION_TYPE_BUY:
        # A BUY position closes at Bid. Its SL must remain below Bid.
        legal_boundary = round_down(float(tick.bid) - min_distance)
        if legal_boundary <= float(position.price_open):
            return None
        boundary_profit = _profit_at_close_price(mt5, position, symbol, legal_boundary)
        if boundary_profit <= 0:
            return None
        if boundary_profit + 1e-8 < target_profit:
            # The requested cash lock is unreachable; protect the maximum
            # positive amount the broker currently permits instead.
            return legal_boundary
        low, high = float(position.price_open), legal_boundary
        for _ in range(60):
            mid = (low + high) / 2
            if _profit_at_close_price(mt5, position, symbol, mid) >= target_profit:
                high = mid
            else:
                low = mid
        candidate = round_down(high)
        if candidate > legal_boundary:
            candidate = legal_boundary
    else:
        # A SELL position closes at Ask. Its SL must remain above Ask.
        legal_boundary = round_up(float(tick.ask) + min_distance)
        if legal_boundary >= float(position.price_open):
            return None
        boundary_profit = _profit_at_close_price(mt5, position, symbol, legal_boundary)
        if boundary_profit <= 0:
            return None
        if boundary_profit + 1e-8 < target_profit:
            return legal_boundary
        low, high = legal_boundary, float(position.price_open)
        for _ in range(60):
            mid = (low + high) / 2
            if _profit_at_close_price(mt5, position, symbol, mid) >= target_profit:
                low = mid
            else:
                high = mid
        candidate = round_up(low)
        if candidate < legal_boundary:
            candidate = legal_boundary

    if _profit_at_close_price(mt5, position, symbol, candidate) <= 0:
        return None
    return candidate


def _manage_trailing_stops(mt5, symbol: str) -> None:
    """After +$2 floating P/L, trail the broker-side SL with a $1 cash giveback.

    No fixed take-profit is used: the stop progressively locks more profit
    while allowing a winning position to continue running.
    """
    positions = mt5.positions_get(symbol=symbol)
    if positions is None:
        raise MT5Error(f"Could not inspect positions for trailing stops: {mt5.last_error()}")
    owned = [p for p in positions if getattr(p, "magic", None) == MAGIC]
    if not owned:
        return
    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if info is None or tick is None:
        raise MT5Error(f"Missing symbol/tick data for trailing stop: {mt5.last_error()}")
    for position in owned:
        floating_profit = float(getattr(position, "profit", 0.0))
        if floating_profit < TRAILING_TRIGGER_USD:
            continue
        # At +$2, aim to protect +$1; increase the protected amount as
        # floating profit grows, while keeping the broker-side TP disabled.
        lock_target = max(0.0, floating_profit - TRAILING_GIVEBACK_USD)
        new_stop = _trailing_stop_price(mt5, position, symbol, tick, info, lock_target)
        if new_stop is None:
            print(f"TRAILING WAIT: ticket={position.ticket}; +{floating_profit:.2f} USD reached, "
                  "but broker stop/freeze distance does not yet permit a positive-profit SL.")
            continue
        protected_profit = _profit_at_close_price(mt5, position, symbol, new_stop)
        if protected_profit + 1e-8 < lock_target:
            print(f"TRAILING ADJUSTED: ticket={position.ticket}; requested lock=+{lock_target:.2f} USD, "
                  f"using closest broker-permitted SL protecting approximately +{protected_profit:.2f} USD.")
        old_stop = float(getattr(position, "sl", 0.0))
        point = float(info.point)
        improves = (new_stop > old_stop + point / 2 if position.type == mt5.POSITION_TYPE_BUY
            else old_stop == 0.0 or new_stop < old_stop - point / 2)
        if not improves:
            continue
        request = {"action": mt5.TRADE_ACTION_SLTP, "symbol": symbol,
            "position": int(position.ticket), "sl": new_stop,
            "tp": float(getattr(position, "tp", 0.0))}
        result = mt5.order_send(request)
        if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
            print(f"TRAILING UPDATE FAILED: ticket={position.ticket}; "
                  f"retcode={getattr(result, 'retcode', None)}; "
                  f"comment={getattr(result, 'comment', None)}; last_error={mt5.last_error()}")
            continue
        refreshed = mt5.positions_get(symbol=symbol)
        if refreshed is None:
            print(f"TRAILING VERIFY FAILED: ticket={position.ticket}; MT5 accepted the request "
                  f"but the position could not be re-read: {mt5.last_error()}")
            continue
        confirmed = next((p for p in refreshed if int(p.ticket) == int(position.ticket)), None)
        if confirmed is None:
            print(f"TRAILING VERIFY FAILED: ticket={position.ticket}; position was not returned after modification.")
            continue
        actual_stop = float(getattr(confirmed, "sl", 0.0))
        tolerance = max(float(info.point), float(getattr(info, "trade_tick_size", 0.0) or info.point)) / 2
        if abs(actual_stop - new_stop) > tolerance:
            print(f"TRAILING VERIFY FAILED: ticket={position.ticket}; requested SL={new_stop:.{int(info.digits)}f}, "
                  f"broker reports SL={actual_stop:.{int(info.digits)}f}.")
            continue
        locked = _profit_at_close_price(mt5, confirmed, symbol, actual_stop)
        print(f"TRAILING STOP UPDATED: ticket={position.ticket}; floating=+{floating_profit:.2f} USD; "
              f"confirmed SL={actual_stop:.{int(info.digits)}f}; "
              f"approx. price P/L protected=+{locked:.2f} USD; fixed TP disabled.")



def _detect_closed_bot_positions(mt5, symbol: str, previous_tickets: set[int]) -> set[int]:
    """Report bot positions that disappeared from MT5, including SL-triggered exits.

    MT5's live positions list is authoritative for whether exposure remains.
    Deal history explains why a previously open bot position disappeared.
    """
    positions = mt5.positions_get(symbol=symbol)
    if positions is None:
        raise MT5Error(f"Could not reconcile open positions: {mt5.last_error()}")
    current_bot_tickets = {
        int(p.ticket) for p in positions if getattr(p, "magic", None) == MAGIC
    }
    closed_tickets = previous_tickets - current_bot_tickets
    if closed_tickets:
        now = datetime.now(timezone.utc)
        deals = mt5.history_deals_get(now - timedelta(days=7), now)
        if deals is None:
            raise MT5Error(f"Could not inspect deal history after a position closed: {mt5.last_error()}")
        for ticket in sorted(closed_tickets):
            exits = [
                deal for deal in deals
                if int(getattr(deal, "position_id", 0)) == ticket
                and getattr(deal, "magic", None) == MAGIC
                and getattr(deal, "entry", None) in (
                    getattr(mt5, "DEAL_ENTRY_OUT", 1),
                    getattr(mt5, "DEAL_ENTRY_OUT_BY", 3),
                    getattr(mt5, "DEAL_ENTRY_INOUT", 2),
                )
            ]
            if exits:
                net = sum(
                    float(getattr(d, "profit", 0.0))
                    + float(getattr(d, "commission", 0.0))
                    + float(getattr(d, "swap", 0.0))
                    + float(getattr(d, "fee", 0.0))
                    for d in exits
                )
                stop_reason = getattr(mt5, "DEAL_REASON_SL", 4)
                if any(getattr(d, "reason", None) == stop_reason for d in exits):
                    print(f"TRADE CLOSED BY PROTECTED STOP: ticket={ticket}; "
                          f"realised net={net:+.2f} USD.")
                else:
                    print(f"TRADE CLOSED: ticket={ticket}; realised net={net:+.2f} USD.")
            else:
                print(f"TRADE NO LONGER OPEN: ticket={ticket}; MT5 no longer lists this bot position.")
        if not positions:
            print("POSITION CLEAR: MT5 confirms there are no open positions on this gold symbol. "
                  "The bot can evaluate the next completed candle for a new entry.")
        else:
            remaining = ", ".join(
                f"ticket={getattr(p, 'ticket', 'unknown')} "
                f"owner={'THIS BOT' if getattr(p, 'magic', None) == MAGIC else 'MANUAL/OTHER EA'}"
                for p in positions
            )
            print("POSITION STILL ACTIVE: new entries remain blocked until every XAUUSD position closes. "
                  + remaining)
    return current_bot_tickets

def _filling_mode(mt5, info):
    flags = int(getattr(info, "filling_mode", 0))
    if flags & getattr(mt5, "SYMBOL_FILLING_IOC", 2):
        return mt5.ORDER_FILLING_IOC
    if flags & getattr(mt5, "SYMBOL_FILLING_FOK", 1):
        return mt5.ORDER_FILLING_FOK
    return mt5.ORDER_FILLING_RETURN

def _try_trade(mt5, client, settings, symbol: str, last_candle_epoch: int) -> None:
    account = client.account_summary()
    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if info is None or tick is None:
        raise MT5Error(f"Missing symbol/tick data: {mt5.last_error()}")
    daily_profit = _daily_net_profit(mt5)
    if daily_profit >= settings.daily_profit_target_usd:
        print(f"DAILY TARGET REACHED: realised net profit {daily_profit:.2f} USD; no more entries today.")
        return
    floor = settings.starting_balance_usd - settings.max_cumulative_loss_usd
    if account["equity"] <= floor:
        print(f"MAXIMUM CUMULATIVE LOSS REACHED: equity {account['equity']:.2f}; hard floor {floor:.2f}. Bot stopped.")
        raise SystemExit(0)
    if account["balance"] >= settings.target_balance_usd:
        print(f"GROWTH TARGET REACHED: balance {account['balance']:.2f}; bot stopped.")
        raise SystemExit(0)
    spread = float(tick.ask) - float(tick.bid)
    if spread > settings.max_spread_price:
        print(f"NO TRADE: spread {spread:.3f} exceeds limit {settings.max_spread_price:.3f}")
        return
    positions = mt5.positions_get(symbol=symbol)
    if positions is None:
        raise MT5Error(f"Could not inspect open positions: {mt5.last_error()}")
    if len(positions):
        # Keep the single-position safety rule, but identify the exact live
        # position(s) reported by MT5. This distinguishes a still-open bot
        # position from a manual trade or another EA's position.
        blockers = []
        for position in positions:
            magic = getattr(position, "magic", None)
            owner = "THIS BOT" if magic == MAGIC else "MANUAL/OTHER EA"
            side = "BUY" if getattr(position, "type", None) == mt5.POSITION_TYPE_BUY else "SELL"
            blockers.append(
                f"ticket={getattr(position, 'ticket', 'unknown')} "
                f"owner={owner} magic={magic} side={side} "
                f"volume={float(getattr(position, 'volume', 0.0)):.2f} "
                f"profit={float(getattr(position, 'profit', 0.0)):.2f} USD"
            )
        print("NO TRADE: MT5 currently reports an open position on this gold symbol: "
              + " | ".join(blockers))
        print("POSITION CHECK: entries remain paused until MT5 returns no open XAUUSD positions.")
        return
    if _already_traded_this_candle(mt5, last_candle_epoch):
        print("NO TRADE: this candle already has a bot order.")
        return
    frame = rates_to_frame(client.candles(symbol, settings.timeframe, settings.candle_count))
    signal = generate_signal(frame)
    if signal is None:
        print("NO SIGNAL: strategy conditions are not aligned.")
        return
    is_buy = signal.side == "BUY"
    entry = float(tick.ask if is_buy else tick.bid)
    stop_distance = signal.atr * 0.5
    stop = entry - stop_distance if is_buy else entry + stop_distance
    # Fixed volume: this must never be increased or dynamically resized.
    # If the broker cannot accept exactly 0.01 lots, skip the trade.
    volume_min = float(info.volume_min)
    volume_max = float(info.volume_max)
    volume_step = float(info.volume_step)
    if (not math.isclose((TRADE_VOLUME - volume_min) / volume_step,
                         round((TRADE_VOLUME - volume_min) / volume_step), abs_tol=1e-8)
            or TRADE_VOLUME < volume_min - 1e-8
            or TRADE_VOLUME > volume_max + 1e-8):
        print(f"REJECTED: broker volume rules do not support the fixed {TRADE_VOLUME:.2f} lot size "
              f"(min={volume_min:g}, max={volume_max:g}, step={volume_step:g}). No order was sent.")
        return

    remaining_loss = account["equity"] - floor
    if remaining_loss <= 0:
        print("MAXIMUM CUMULATIVE LOSS REACHED: no equity buffer remains.")
        raise SystemExit(0)
    order_type = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL

    def broker_stop_loss_cash(candidate_volume: float) -> float:
        result = mt5.order_calc_profit(order_type, symbol, candidate_volume, entry, stop)
        if result is None:
            raise RuntimeError(f"MT5 order_calc_profit failed: {mt5.last_error()}")
        result = float(result)
        if not result < 0:
            raise RuntimeError(f"MT5 returned a non-loss value for the stop price: {result}")
        return abs(result)

    verified_risk = broker_stop_loss_cash(TRADE_VOLUME)
    if verified_risk > remaining_loss + 1e-8:
        print(f"REJECTED: fixed {TRADE_VOLUME:.2f} lot stop risk {verified_risk:.2f} USD "
              f"exceeds remaining equity buffer {remaining_loss:.2f} USD. "
              "Volume will not be increased or reduced.")
        return
    digits = int(info.digits)
    stop = _normalise_price(stop, info, "down" if is_buy else "up")
    min_stop = float(getattr(info, "trade_stops_level", 0)) * float(info.point)
    if abs(entry - stop) < min_stop:
        print("REJECTED: calculated stop is inside the broker's minimum stop distance.")
        return
    # TP=0 disables a fixed broker-side take-profit. The trailing manager
    # progressively adjusts the broker-side SL as the position gains.
    request = {"action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": TRADE_VOLUME,
        "type": order_type,
        "price": _normalise_price(entry, info), "sl": stop, "tp": 0.0,
        "deviation": 30, "magic": MAGIC, "comment": COMMENT,
        "type_time": mt5.ORDER_TIME_GTC, "type_filling": _filling_mode(mt5, info)}
    checked = mt5.order_check(request)
    if checked is None or getattr(checked, "retcode", None) not in (0, mt5.TRADE_RETCODE_DONE):
        print(f"ORDER CHECK REJECTED: {getattr(checked, 'comment', None) or mt5.last_error()}")
        return
    result = mt5.order_send(request)
    if result is None:
        print(f"ORDER FAILED: {mt5.last_error()}")
        return
    if result.retcode not in (mt5.TRADE_RETCODE_DONE, getattr(mt5, "TRADE_RETCODE_PLACED", -1)):
        print(f"ORDER REJECTED: retcode={result.retcode}, comment={result.comment}")
        return
    print(f"DEMO ORDER {signal.side} accepted: ticket={result.order}, volume={TRADE_VOLUME:.2f}, "
        f"entry={entry:.{digits}f}, SL={stop:.{digits}f}, fixed TP=disabled, "
        f"broker-calculated risk={verified_risk:.2f} USD. Daily net={daily_profit:.2f}; "
        f"daily target={settings.daily_profit_target_usd:.2f}. Signal: {signal.reason}")

def main() -> int:
    try:
        settings = load_settings()
        if settings.trading_mode != "DEMO" or not settings.enable_demo_trading:
            raise ValueError("Trading is disabled. Set TRADING_MODE=DEMO and ENABLE_DEMO_TRADING=true in .env.")
        if not settings.require_demo_account:
            raise ValueError("REQUIRE_DEMO_ACCOUNT must remain true for this demo trading build.")
        import MetaTrader5 as mt5
        with MT5Client(settings.mt5_path, require_demo=True) as client:
            account = client.account_summary()
            if account["trade_mode"] != mt5.ACCOUNT_TRADE_MODE_DEMO:
                raise MT5Error("Hard safety stop: MT5 does not identify this as a demo account.")
            if account["currency"] != "USD":
                raise MT5Error(f"This small-account plan requires a USD account, not {account['currency']}.")
            symbol = client.resolve_symbol(settings.symbol)
            floor = settings.starting_balance_usd - settings.max_cumulative_loss_usd
            print(f"DEMO TRADING ACTIVE | server={account['server']} | balance={account['balance']:.2f} "
                f"| equity={account['equity']:.2f} USD | symbol={symbol} | timeframe={settings.timeframe}")
            print(f"Fixed position size: {TRADE_VOLUME:.2f} lots on every trade; volume never scales with balance.")
            print(f"Small-account plan: daily realised net target USD {settings.daily_profit_target_usd:.2f}; "
                f"hard equity floor USD {floor:.2f}; stop at balance USD {settings.target_balance_usd:.2f}.")
            print("Demo account only. Every order requires a broker-side SL; fixed TP is disabled. "
                  "Trailing protection starts at +$2 floating profit with a $1 giveback. Ctrl+C stops new entries.")
            timeframe_seconds = {"M5": 300, "M15": 900, "M30": 1800,
                "H1": 3600, "H4": 14400, "D1": 86400}[settings.timeframe]
            last_checked_candle = None
            initial_positions = mt5.positions_get(symbol=symbol)
            if initial_positions is None:
                raise MT5Error(f"Could not inspect positions at startup: {mt5.last_error()}")
            tracked_bot_tickets = {
                int(p.ticket) for p in initial_positions
                if getattr(p, "magic", None) == MAGIC
            }
            while True:
                account = client.account_summary()
                _manage_trailing_stops(mt5, symbol)
                tracked_bot_tickets = _detect_closed_bot_positions(
                    mt5, symbol, tracked_bot_tickets
                )
                if account["equity"] <= floor:
                    print(f"MAXIMUM CUMULATIVE LOSS REACHED: equity {account['equity']:.2f}; floor {floor:.2f}. Bot stopped.")
                    break
                if account["balance"] >= settings.target_balance_usd:
                    print(f"GROWTH TARGET REACHED: balance {account['balance']:.2f} USD. Bot stopped.")
                    break
                frame = rates_to_frame(client.candles(symbol, settings.timeframe, settings.candle_count))
                candle_epoch = int(frame.iloc[-2]["time"].timestamp())
                if candle_epoch != last_checked_candle:
                    last_checked_candle = candle_epoch
                    print(f"\nChecking completed candle: {frame.iloc[-2]['time']}")
                    _try_trade(mt5, client, settings, symbol, candle_epoch + timeframe_seconds)
                # Refresh after entry evaluation so a newly opened position is
                # tracked on the very next polling cycle.
                live_positions = mt5.positions_get(symbol=symbol)
                if live_positions is None:
                    raise MT5Error(f"Could not refresh position tracking: {mt5.last_error()}")
                tracked_bot_tickets = {
                    int(p.ticket) for p in live_positions
                    if getattr(p, "magic", None) == MAGIC
                }
                time_module.sleep(settings.poll_seconds)
    except KeyboardInterrupt:
        print("\nDemo trader stopped by user. Any open position retains its broker-side SL; "
              "the bot's trailing management stops until restarted.")
        return 0
    except (MT5Error, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
if __name__ == "__main__":
    raise SystemExit(main())
