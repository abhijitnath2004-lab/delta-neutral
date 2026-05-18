"""
Delta-Neutral Monthly Bot (NIFTY)
=================================

Same logic flow as the intraday bot, but adapted for the monthly expiry cycle:

  - Entry  : Trading day AFTER the previous monthly expiry, at 10:00 AM.
  - Holding: ~30 days, until the next monthly expiry day.
  - Adjust : Up to 3 times for the entire trade (thresholds 0.35 / 0.45 / 0.55).
  - Exit   : 15:15 on expiry day, OR on Hard SL, OR on Profit-Protector trigger.

Decision cadence: every 15 minutes on the grid 09:30, 09:45, ..., 15:15.
The 09:15 (open) and 15:30 (close) candles are deliberately skipped because
their data is unreliable at the boundaries of the session.

State is persisted to disk so the bot can be stopped/restarted across days
without losing the active position context.
"""

import requests
import os
import time
import json
import csv
import sys
import calendar
from datetime import datetime, timedelta, date

# ==========================================
# CONFIGURATION
# ==========================================
INSTRUMENT_KEY = "NSE_INDEX|Nifty 50"

LOTS         = 1
QTY_PER_LOT  = 65                       # NIFTY monthly lot size (current contract spec)
LOT_SIZE     = LOTS * QTY_PER_LOT

# --- Delta strategy parameters ---
TARGET_DELTA          = 0.20
MIN_ENTRY_GAP         = 500             # Wider gap (monthly options span more strikes)
ADJUST_TO_DELTA       = 0.30
REBALANCE_THRESHOLDS  = [0.35, 0.45, 0.55]   # one threshold per adjustment slot
MAX_ADJUSTMENTS       = 3
RECOVERY_DELTA        = 0.20

# --- Risk (scaled up for monthly premiums) ---
RISK_PER_LOT     = 5000
TOTAL_FIXED_SL   = RISK_PER_LOT * LOTS

# --- Profit Protection (per-lot, scaled up for monthly) ---
P_TIER_1_AMT     = 3000
P_TIER_2_AMT     = 5000
P_TIER_1_LEASH   = 0.15
P_TIER_2_LEASH   = 0.10
P_RESET          = 500

# --- Timings ---
ENTRY_TIME       = "10:00"
ENTRY_CUTOFF     = "14:00"
EOD_EXIT_TIME    = "15:15"      # Only used on the expiry day itself
MARKET_OPEN      = "09:30"      # First reliable 15-min slot
MARKET_CLOSE     = "15:15"      # Last reliable 15-min slot before close

# 15-minute decision grid: 09:30, 09:45, 10:00, ..., 15:15
# 09:15 (opening auction) and 15:30 (closing auction) are skipped on purpose.
DECISION_MINUTES = {0, 15, 30, 45}

# --- Files ---
STATE_FILE = "monthly_state.json"
LOG_FILE   = "delta_neutral_monthly_log.csv"

# --- AUTH ---
home_dir   = os.path.expanduser("~")
vault_path = os.path.join(home_dir, "TOKEN", "upstox_token.txt")
try:
    with open(vault_path, "r") as f:
        access_token = f.read().strip()
except Exception:
    sys.exit("Token file missing.")

# ==========================================
# STATE
# ==========================================
DEFAULT_STATE = {
    "is_active":                False,
    "expiry_date":              None,        # ISO yyyy-mm-dd of the monthly expiry being traded
    "entry_date":               None,
    "adj_count":                0,
    "initial_credit":           0,
    "realized_pnl":             0,
    "ce_strike":                None,
    "pe_strike":                None,
    "ce_token":                 None,
    "pe_token":                 None,
    "ce_book_price":            0,
    "pe_book_price":            0,
    "active_leash":             999.0,
    "leash_tier":               0,
    "last_warn":                None,
    "last_triggered_threshold": 0
}
state = dict(DEFAULT_STATE)


def save_state():
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, default=str)


def load_state():
    global state
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                loaded = json.load(f)
            # Merge defaults so new keys don't break older state files
            merged = dict(DEFAULT_STATE)
            merged.update(loaded)
            state = merged
            print(f"Loaded existing state | Active={state['is_active']} | "
                  f"Expiry={state['expiry_date']} | Adj={state['adj_count']}")
            return True
        except Exception as e:
            print(f"State file unreadable ({e}). Starting clean.")
    return False


# ==========================================
# DATE / EXPIRY HELPERS
# ==========================================
def last_tuesday(year, month):
    """Last Tuesday of a given month (NIFTY monthly expiry day)."""
    last_day = calendar.monthrange(year, month)[1]
    d = date(year, month, last_day)
    while d.weekday() != 1:                 # Tuesday == 1
        d -= timedelta(days=1)
    return d


def upcoming_monthly_expiry(today=None):
    """Next monthly expiry on/after `today` (i.e. the one we want to trade)."""
    today = today or date.today()
    exp   = last_tuesday(today.year, today.month)
    if today > exp:                         # rolled past it
        nm_year  = today.year + (1 if today.month == 12 else 0)
        nm_month = 1 if today.month == 12 else today.month + 1
        exp      = last_tuesday(nm_year, nm_month)
    return exp


def previous_monthly_expiry(today=None):
    """Most recent monthly expiry that has already passed."""
    today = today or date.today()
    exp   = last_tuesday(today.year, today.month)
    if today <= exp:
        pm_year  = today.year - (1 if today.month == 1 else 0)
        pm_month = 12 if today.month == 1 else today.month - 1
        return last_tuesday(pm_year, pm_month)
    return exp


def expected_entry_date(today=None):
    """First trading day after previous monthly expiry (skip weekends)."""
    today = today or date.today()
    d     = previous_monthly_expiry(today) + timedelta(days=1)
    while d.weekday() >= 5:                 # 5=Sat, 6=Sun
        d += timedelta(days=1)
    return d


# ==========================================
# UPSTOX HELPERS  (preserved from original)
# ==========================================
def get_option_chain(token, expiry_iso):
    url     = "https://api.upstox.com/v2/option/chain"
    params  = {"instrument_key": INSTRUMENT_KEY, "expiry_date": expiry_iso}
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    try:
        res = requests.get(url, params=params, headers=headers, timeout=10)
        return res.json().get("data", []) if res.status_code == 200 else []
    except Exception:
        return []


def find_best_strike(data, target, side="CE"):
    key = "call_options" if side == "CE" else "put_options"
    return sorted(
        data,
        key=lambda x: abs(abs(x[key]["option_greeks"]["delta"]) - target)
    )[0]


def log_to_diary(action, spot, ce_s, pe_s, pnl, adj_count, details):
    file_exists = os.path.isfile(LOG_FILE)
    day_name    = datetime.now().strftime("%A")
    with open(LOG_FILE, "a", newline="") as f:
        w = csv.writer(f)
        if not file_exists:
            w.writerow(["Timestamp", "Day", "Expiry", "Action", "Spot",
                        "CE_Strike", "PE_Strike", "PnL", "Adj_Count", "Details"])
        w.writerow([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            day_name,
            state.get("expiry_date") or "-",
            action,
            int(round(spot)),
            int(ce_s) if ce_s else 0,
            int(pe_s) if pe_s else 0,
            int(round(pnl)),
            adj_count,
            details
        ])


def place_v3_order_get_ids(instrument_token, quantity, transaction_type):
    url = "https://api-hft.upstox.com/v3/order/place"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {access_token}"
    }
    payload = {
        "quantity": int(quantity),
        "product": "D",
        "validity": "DAY",
        "price": 0,
        "tag": "DeltaBotMonthly",
        "instrument_token": instrument_token,
        "order_type": "MARKET",
        "transaction_type": transaction_type,
        "disclosed_quantity": 0,
        "trigger_price": 0,
        "is_amo": False,
        "slice": True
    }
    try:
        res      = requests.post(url, json=payload, headers=headers, timeout=10)
        res_json = res.json()
        if res.status_code == 200 and res_json.get("status") == "success":
            order_ids = res_json.get("data", {}).get("order_ids", [])
            print(f"OK {transaction_type} | IDs: {order_ids}")
            return order_ids
        err = res_json.get("errors", [{}])[0].get("message", "Unknown Error")
        print(f"FAIL {transaction_type} | {err}")
        return []
    except Exception as e:
        print(f"Conn Err: {e}")
        return []


def get_avg_price(order_ids, api_access_token):
    if not order_ids:
        return 0
    url     = "https://api.upstox.com/v2/order/details"
    headers = {"Accept": "application/json",
               "Authorization": f"Bearer {api_access_token}"}
    total_val, total_qty = 0, 0
    for oid in order_ids:
        try:
            res = requests.get(url, headers=headers,
                               params={"order_id": oid}, timeout=5)
            od = res.json().get("data", {})
            if od.get("status") == "complete":
                total_val += od.get("average_price", 0) * od.get("quantity", 0)
                total_qty += od.get("quantity", 0)
            else:
                print(f"Order {oid} status: {od.get('status')}")
        except Exception as e:
            print(f"Detail fetch err {oid}: {e}")
    return total_val / total_qty if total_qty > 0 else 0


def exit_total_strategy(ce_token, pe_token, qty):
    print("SQUARING OFF ALL POSITIONS...")
    ce_exit_ids = place_v3_order_get_ids(ce_token, qty, "BUY")
    pe_exit_ids = place_v3_order_get_ids(pe_token, qty, "BUY")
    return ce_exit_ids, pe_exit_ids


def finalize_exit(reason, spot):
    """Square off both legs, log, persist, and exit process."""
    c_ids, p_ids = exit_total_strategy(state["ce_token"],
                                       state["pe_token"], LOT_SIZE)
    time.sleep(2)
    if c_ids and p_ids:
        avg_ce = get_avg_price(c_ids, access_token)
        avg_pe = get_avg_price(p_ids, access_token)
        final_open = (state["initial_credit"] - (avg_ce + avg_pe)) * LOT_SIZE
        final_total = state["realized_pnl"] + final_open
        print(f"[{reason}] Final PnL: Rs.{int(final_total)}")
        log_to_diary(reason, spot, state["ce_strike"], state["pe_strike"],
                     int(final_total), state["adj_count"], reason)
        # Mark inactive so a stale state file won't be reused next month
        state.update(dict(DEFAULT_STATE))
        save_state()
        sys.exit(0)
    print("ERROR: SQUARE-OFF FAILED. CHECK MANUALLY!")


# ==========================================
# EXECUTION ENGINE
# ==========================================
def run_strategy():
    global state
    load_state()
    print(f"NIFTY Monthly Engine Online | {LOTS} lot(s) | "
          f"Hard SL: Rs.{TOTAL_FIXED_SL}")

    while True:
        # ------------------------------------------------------------
        # Sleep precisely to the next 15-min decision slot.
        # Slots: HH:00, HH:15, HH:30, HH:45 (with 5s buffer for data freshness).
        # ------------------------------------------------------------
        now = datetime.now()
        # Next minute that is a multiple of 15
        mins_to_next = 15 - (now.minute % 15)
        next_slot = (now + timedelta(minutes=mins_to_next)).replace(
            second=5, microsecond=0)
        sleep_s = (next_slot - datetime.now()).total_seconds()
        if sleep_s > 0:
            time.sleep(sleep_s)

        now      = datetime.now()
        now_str  = now.strftime("%H:%M")
        today    = now.date()

        # ---- Off-hours / weekend short-circuit ----
        if today.weekday() >= 5 or not (MARKET_OPEN <= now_str <= MARKET_CLOSE):
            # Outside the 09:30 - 15:15 reliable window. Sleep ~5 min.
            time.sleep(300)
            continue

        # ---- Skip non-grid minutes defensively (e.g. clock drift) ----
        if now.minute % 15 != 0:
            continue

        # Decide which expiry's chain to query
        target_expiry_iso = (
            state["expiry_date"]
            if state["is_active"]
            else upcoming_monthly_expiry(today).isoformat()
        )

        data = get_option_chain(access_token, target_expiry_iso)
        if not data:
            continue
        spot = data[0]["underlying_spot_price"]

        # ============================================================
        # PHASE 1: ENTRY  (only on the day after previous monthly expiry,
        #                  at 10:00 AM, with cutoff at 14:00)
        # ============================================================
        if not state["is_active"]:
            entry_day = expected_entry_date(today)
            if today != entry_day:
                # Not the entry day - just idle
                if state.get("last_warn") != now_str:
                    print(f"[{now_str}] Idle. Next entry day: {entry_day} "
                          f"(target expiry: {target_expiry_iso})")
                    state["last_warn"] = now_str
                continue

            if now_str < ENTRY_TIME or now_str > ENTRY_CUTOFF:
                if state.get("last_warn") != now_str:
                    print(f"[{now_str}] Entry day. Waiting for {ENTRY_TIME}.")
                    state["last_warn"] = now_str
                continue

            ce_b = find_best_strike(data, TARGET_DELTA, "CE")
            pe_b = find_best_strike(data, TARGET_DELTA, "PE")

            if (ce_b["strike_price"] - pe_b["strike_price"]) < MIN_ENTRY_GAP:
                print(f"NO TRADE: Gap < {MIN_ENTRY_GAP}. Waiting...")
                continue

            ce_ids = place_v3_order_get_ids(
                ce_b["call_options"]["instrument_key"], LOT_SIZE, "SELL")
            pe_ids = place_v3_order_get_ids(
                pe_b["put_options"]["instrument_key"], LOT_SIZE, "SELL")

            if ce_ids and pe_ids:
                time.sleep(2)
                avg_ce = get_avg_price(ce_ids, access_token)
                avg_pe = get_avg_price(pe_ids, access_token)

                state.update({
                    "is_active":      True,
                    "expiry_date":    target_expiry_iso,
                    "entry_date":     today.isoformat(),
                    "ce_strike":      ce_b["strike_price"],
                    "pe_strike":      pe_b["strike_price"],
                    "ce_token":       ce_b["call_options"]["instrument_key"],
                    "pe_token":       pe_b["put_options"]["instrument_key"],
                    "initial_credit": avg_ce + avg_pe,
                    "ce_book_price":  avg_ce,
                    "pe_book_price":  avg_pe,
                    "adj_count":      0,
                    "realized_pnl":   0,
                    "active_leash":   999.0,
                    "leash_tier":     0,
                    "last_triggered_threshold": 0
                })
                save_state()
                print(f"ENTRY: CE {state['ce_strike']} | PE {state['pe_strike']} "
                      f"| Credit: {state['initial_credit']:.2f} "
                      f"| Expiry: {state['expiry_date']}")
                log_to_diary("ENTRY", spot, state["ce_strike"],
                             state["pe_strike"], 0, 0,
                             f"Credit: {state['initial_credit']:.2f} "
                             f"Expiry: {state['expiry_date']}")
            else:
                sys.exit("ENTRY FAILED: Check Upstox for partial fills!")

        # ============================================================
        # PHASE 2: MONITORING & DEFENSE
        # ============================================================
        else:
            try:
                cur_ce = next(x for x in data
                              if x["strike_price"] == state["ce_strike"])["call_options"]
                cur_pe = next(x for x in data
                              if x["strike_price"] == state["pe_strike"])["put_options"]
            except StopIteration:
                continue

            ce_d   = abs(cur_ce["option_greeks"]["delta"])
            pe_d   = abs(cur_pe["option_greeks"]["delta"])
            ce_ltp = cur_ce["market_data"]["ltp"]
            pe_ltp = cur_pe["market_data"]["ltp"]

            combined_ltp        = ce_ltp + pe_ltp
            open_pnl            = (state["initial_credit"] - combined_ltp) * LOT_SIZE
            total_strategy_pnl  = state["realized_pnl"] + open_pnl
            profit_per_lot      = total_strategy_pnl / LOTS
            delta_diff          = abs(ce_d - pe_d)

            expiry_day     = date.fromisoformat(state["expiry_date"])
            is_expiry_day  = today == expiry_day

            # ---- FIREWALL 1: Hard SL anytime, EOD only on expiry day ----
            if total_strategy_pnl <= -TOTAL_FIXED_SL:
                finalize_exit("SL_EXIT", spot)
            if is_expiry_day and now_str >= EOD_EXIT_TIME:
                finalize_exit("EXPIRY_EXIT", spot)

            # ---- FIREWALL 2: Profit Protector ----
            if profit_per_lot >= P_TIER_2_AMT:
                if state["leash_tier"] < 2:
                    print(f"\n[{now_str}] TIER 2 LOCKED (>= Rs.{P_TIER_2_AMT}) "
                          f"| Leash: {P_TIER_2_LEASH}")
                    state["leash_tier"]   = 2
                    state["active_leash"] = P_TIER_2_LEASH
                    save_state()
            elif profit_per_lot >= P_TIER_1_AMT:
                if state["leash_tier"] < 1:
                    print(f"\n[{now_str}] TIER 1 LOCKED (>= Rs.{P_TIER_1_AMT}) "
                          f"| Leash: {P_TIER_1_LEASH}")
                    state["leash_tier"]   = 1
                    state["active_leash"] = P_TIER_1_LEASH
                    save_state()

            if profit_per_lot < P_RESET and state["leash_tier"] != 0:
                print(f"[{now_str}] PROFIT ERODED (Rs.{profit_per_lot:.0f}) "
                      f"| Resetting leash to 999.0")
                state["leash_tier"]   = 0
                state["active_leash"] = 999.0
                save_state()

            if delta_diff > state["active_leash"]:
                reason = f"PROFIT_LOCK Tier {state['leash_tier']} diff={delta_diff:.2f}"
                finalize_exit("PROFIT_EXIT", spot)

            # ---- FIREWALL 3: Recovery (only meaningful before all adjusts used) ----
            if (state["adj_count"] >= 1
                    and state["last_triggered_threshold"] > 0
                    and ce_d <= RECOVERY_DELTA and pe_d <= RECOVERY_DELTA):
                state["last_triggered_threshold"] = 0
                save_state()
                print(f"RECOVERY: Deltas calm. Threshold pointer reset.")

            # ---- FIREWALL 4: Three-Shift Defense ----
            if state["adj_count"] < MAX_ADJUSTMENTS:
                current_threshold = REBALANCE_THRESHOLDS[state["adj_count"]]

                if ((ce_d >= current_threshold or pe_d >= current_threshold)
                        and current_threshold > state["last_triggered_threshold"]):

                    side_breached = "CE" if ce_d >= current_threshold else "PE"
                    target_side   = "PE" if side_breached == "CE" else "CE"

                    old_token = (state["pe_token"] if target_side == "PE"
                                 else state["ce_token"])
                    new_leg   = find_best_strike(data, ADJUST_TO_DELTA, target_side)
                    if not new_leg:
                        print(f"CRITICAL: No strike for {target_side} "
                              f"at delta {ADJUST_TO_DELTA}")
                        continue

                    new_strike = new_leg["strike_price"]
                    chain_key  = ("call_options" if target_side == "CE"
                                  else "put_options")
                    new_token  = new_leg[chain_key]["instrument_key"]

                    print(f"[ADJ {state['adj_count']+1}/{MAX_ADJUSTMENTS}] "
                          f"{side_breached} breach -> shift {target_side} "
                          f"to {new_strike}")

                    # SQUARE OFF OLD LEG
                    exit_ids = place_v3_order_get_ids(old_token, LOT_SIZE, "BUY")
                    time.sleep(2)
                    if not exit_ids:
                        print(f"ALERT: Challenged leg {old_token} BUY failed!")
                        continue

                    avg_exit_price  = get_avg_price(exit_ids, access_token)
                    old_book_price  = (state["ce_book_price"]
                                       if target_side == "CE"
                                       else state["pe_book_price"])
                    leg_realized    = (old_book_price - avg_exit_price) * LOT_SIZE
                    state["realized_pnl"] += leg_realized

                    # SELL NEW LEG
                    entry_ids = place_v3_order_get_ids(new_token, LOT_SIZE, "SELL")
                    time.sleep(2)
                    if not entry_ids:
                        print(f"ALERT: New {target_side} {new_strike} "
                              f"SELL failed! Account unbalanced.")
                        save_state()
                        continue

                    avg_new_entry = get_avg_price(entry_ids, access_token)
                    if avg_new_entry <= 0:
                        print("Sold leg avg-price fetch failed!")
                        save_state()
                        continue

                    if target_side == "CE":
                        state["ce_book_price"] = avg_new_entry
                        state["ce_strike"]     = new_strike
                        state["ce_token"]      = new_token
                    else:
                        state["pe_book_price"] = avg_new_entry
                        state["pe_strike"]     = new_strike
                        state["pe_token"]      = new_token

                    state["initial_credit"]           = (state["ce_book_price"]
                                                         + state["pe_book_price"])
                    state["last_triggered_threshold"] = current_threshold
                    state["adj_count"]               += 1
                    save_state()

                    print(f"BENCHMARK RESET: Credit={state['initial_credit']:.2f} "
                          f"| Realized=Rs.{int(state['realized_pnl'])}")
                    log_to_diary("ADJUST", spot, state["ce_strike"],
                                 state["pe_strike"], state["realized_pnl"],
                                 state["adj_count"], f"Shift to {new_strike}")

            # ---- TELEMETRY ----
            if state.get("last_warn") != now_str:
                msg = (
                    f"{today} {now_str} | Spot:{int(spot)} | "
                    f"CE:{int(state['ce_strike'])} ({ce_ltp:>6.1f}) D:{ce_d:.2f} | "
                    f"PE:{int(state['pe_strike'])} ({pe_ltp:>6.1f}) D:{pe_d:.2f} | "
                    f"Diff:{delta_diff:.2f} | "
                    f"R-PnL:Rs.{int(state['realized_pnl']):>6} | "
                    f"T-PnL:Rs.{int(total_strategy_pnl):>6} | "
                    f"Adj:{state['adj_count']}/{MAX_ADJUSTMENTS}"
                )
                print("\n" + "=" * 90)
                print(msg)
                print(f"Init Credit:{state['initial_credit']:>7.2f} | "
                      f"CE_Entry:{state['ce_book_price']:>6.2f} | "
                      f"PE_Entry:{state['pe_book_price']:>6.2f} | "
                      f"Leash:{state['active_leash']} | "
                      f"Tier:{state['leash_tier']} | "
                      f"LastThr:{state['last_triggered_threshold']} | "
                      f"Expiry:{state['expiry_date']}")
                state["last_warn"] = now_str
                save_state()


if __name__ == "__main__":
    run_strategy()
