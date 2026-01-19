#################
# Crypto Fund Watcher
# Version: 2025-06-09
#
# This strategy:
# - scans market candidates,
# - creates a pending fund,
# - removes weak coins during a delay window,
# - waits for "bottoming out" confirmation,
# - promotes to LIVE fund,
# - tracks profit/loss thresholds and sells automatically,
# - sends updates to a PHP dashboard endpoint,
# - includes a simple Tkinter GUI button to force-promote.
#
# NOTE:
# This script demonstrates strategy logic and system architecture.
# Live trading execution is not included here.
#################

import requests
import math
import pandas as pd
import os
import time
import json
from datetime import datetime
from sklearn.linear_model import LinearRegression
import numpy as np
import threading
import tkinter as tk
from tkinter import messagebox

# =====================================================
# FILES / ENDPOINTS
# =====================================================
LIVE_FUND = "live_fund.csv"
FUND_HISTORY = "fund_history.jsonl"
PENDING_FUND = "pending_fund.csv"

PHP_API_ENDPOINT = "https://aishares.io/fund_update.php"

# =====================================================
# STRATEGY PARAMETERS
# =====================================================
MAX_FUND_SIZE = 12
PROFIT_THRESHOLD = 0.3     # average % change threshold to sell in profit
LOSS_THRESHOLD = -0.6      # average % change threshold to sell in loss
FUND_MIN_SIZE = 7
FUND_CLEAN_DELAY = 250     # number of pending checks before final validation
UPDATE_INTERVAL = 5

# Optional / legacy variables (kept for compatibility)
TRAIL_STOP = 1.5
last_avg_values = []
peak_value = None
peak_time = None

# Runtime trackers
fund_checks = 0
avg_history = []

# =====================================================
# FORECASTING (simple linear regression on avg history)
# =====================================================
def forecast_next_avg(trend_list, look_back=5):
    """
    Forecast the next average value based on the last 'look_back' samples.
    Returns (predicted_next_value, slope).
    """
    if len(trend_list) < look_back:
        return None, None

    X = np.arange(len(trend_list[-look_back:])).reshape(-1, 1)
    y = np.array(trend_list[-look_back:])

    model = LinearRegression()
    model.fit(X, y)

    next_index = np.array([[look_back]])  # predict next step
    predicted = model.predict(next_index)[0]
    slope = model.coef_[0]

    return round(predicted, 2), round(slope, 4)

# =====================================================
# PHP NOTIFICATIONS
# =====================================================
def send_update_to_php(payload):
    """
    Send JSON updates to the PHP dashboard endpoint.
    Also saves payloads locally into php_logs/ for debugging.
    """
    try:
        if not os.path.exists("php_logs"):
            os.makedirs("php_logs")

        log_filename = f"php_logs/{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        with open(log_filename, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        headers = {"Content-Type": "application/json"}
        json_data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        requests.post(PHP_API_ENDPOINT, data=json_data, headers=headers, timeout=10)

        # Optional debug output:
        # print(f"📤 Sent to PHP: {response.status_code} | {response.text}")

    except Exception as e:
        print(f"❌ PHP update failed: {e}")

def check_manual_sell():
    """
    Manual sell flag (remote).
    If https://aishares.io/force_sell.txt returns '1' -> sell now.
    """
    try:
        url = "https://aishares.io/force_sell.txt"
        response = requests.get(url, timeout=5)
        return response.text.strip() == "1"
    except Exception:
        return False

# =====================================================
# SYMBOL FILTER (CoinGecko market caps) + CACHE
# =====================================================
binance_symbol_cache = None

def get_binance_symbols():
    """
    Fetch top market-cap coins from CoinGecko and return symbols that pass filters.
    Caches results in memory for faster repeated scans.
    """
    global binance_symbol_cache
    if binance_symbol_cache is not None:
        return binance_symbol_cache

    url = "https://api.coingecko.com/api/v3/coins/markets"
    params = {
        "vs_currency": "usd",
        "order": "market_cap_desc",
        "per_page": 250,
        "page": 1,
        "sparkline": False
    }

    # ❌ Exclude stablecoins (and any symbols you want to avoid)
    stable_keywords = {
        "USD", "USDT", "TETHER", "STABLE", "BUSD", "DAI", "USDC", "FDUSD", "TUSD",
        "GUSD", "USDP", "EURS", "USDN", "UST"
    }

    # Also excluded manually (your choice)
    excluded_top = {"BTC", "ETH", "SEI", "FET", "APT", "MOVE", "KAITO", "BCH", "PEPE"}

    try:
        response = requests.get(url, params=params, timeout=10)
        coins = response.json()

        if not isinstance(coins, list):
            print("❌ Invalid response structure from CoinGecko")
            return set()

        allowed = set()
        for coin in coins:
            name = str(coin.get("name", "")).upper()
            symbol = str(coin.get("symbol", "")).upper()
            market_cap = coin.get("market_cap", 0) or 0

            # ❌ Exclude stablecoins by name or symbol
            if any(stable in name or stable == symbol for stable in stable_keywords):
                continue

            # Extra manual excludes (optional)
            if symbol in excluded_top:
                continue

            # Market cap filter
            if 50_000_000 <= market_cap < 500_000_000_000:
                allowed.add(symbol)

        print(f"✅ Found {len(allowed)} eligible symbols (50M–500B market cap, no stablecoins)")
        binance_symbol_cache = allowed
        return allowed

    except Exception as e:
        print(f"❌ Error fetching market caps: {e}")
        return set()

# =====================================================
# BINANCE LIVE PRICE MAP
# =====================================================
def get_binance_live_prices():
    """
    Get Binance ticker prices for all USDT pairs.
    Returns dict: { 'BTC': 12345.0, 'ETH': 3456.0, ... } with USDT removed.
    """
    url = "https://api.binance.com/api/v3/ticker/price"
    response = requests.get(url, timeout=10).json()
    return {
        item["symbol"].replace("USDT", ""): float(item["price"])
        for item in response
        if item.get("symbol", "").endswith("USDT")
    }

# =====================================================
# MARKET SCAN
# =====================================================
def scan_market111(data):
    """
    Alternative scan: Select top coins by 1H gain and send to PHP.
    """
    binance_symbols = get_binance_symbols()
    price_map = get_binance_live_prices()
    candidates = []

    for coin in data:
        symbol = coin["symbol"].upper()
        if symbol not in binance_symbols:
            continue

        quotes = coin["quotes"]["USD"]
        price = price_map.get(symbol, quotes.get("price", 0))
        change1h = quotes.get("percent_change_1h", 0)
        change24h = quotes.get("percent_change_24h", 0)
        change7d = quotes.get("percent_change_7d", 0)
        volume = quotes.get("volume_24h", 0)
        market_cap = quotes.get("market_cap", 0)

        if price is None or price <= 0:
            continue

        candidates.append({
            "Symbol": symbol,
            "Price": round(price, 6),
            "1H %": round(change1h, 2),
            "24H %": round(change24h, 2),
            "7D %": round(change7d, 2),
            "Volume": int(volume),
            "Market Cap": int(market_cap),
            "Signal": "✅ STRONG BUY"
        })

    # Select top coins by 1-hour percentage gain
    top_20 = sorted(candidates, key=lambda x: x["1H %"], reverse=True)[:16]

    print(f"[{datetime.now()}] 🟢 Top Gainers Scan: Found {len(top_20)} coins")
    send_update_to_php({"event": "scan_market", "candidates": top_20})

    return top_20

def scan_market(data):
    """
    Main scan: calculate a score from 1H/24H/7D changes and volume.
    Return top MAX_FUND_SIZE candidates.
    """
    binance_symbols = get_binance_symbols()
    price_map = get_binance_live_prices()
    candidates = []

    for coin in data:
        symbol = coin["symbol"].upper()
        if symbol not in binance_symbols:
            continue

        quotes = coin["quotes"]["USD"]
        price = price_map.get(symbol, quotes.get("price", 0))
        change1h = quotes.get("percent_change_1h", 0)
        change24h = quotes.get("percent_change_24h", 0)
        change7d = quotes.get("percent_change_7d", 0)
        volume = quotes.get("volume_24h", 0)
        market_cap = quotes.get("market_cap", 0)

        # Market cap filter
        if market_cap < 50_000_000 or market_cap > 200_000_000_000:
            continue

        if price is None or price <= 0:
            continue

        # Score calculation
        score = (
            change1h * 2.5 +
            change24h * 1.5 +
            change7d * 0.5 +
            math.log10(volume + 1) * 1.2
        )

        # Signal tagging
        extras = []
        positive_trend = sum([change1h > 0, change24h > 0, change7d > 0])

        if positive_trend >= 1:
            score += 0.8
            extras.append("💪 RSI Mixed Positive")

        if volume > 1_000_000 and change24h > 1:
            score += 0.6
            extras.append("📊 Volume Surge")

        # Decision thresholds
        if score >= 9:
            signal = "✅ SUPER STRONG BUY"
        elif score >= 7.5:
            signal = "✅ STRONG BUY"
        elif score >= 6:
            signal = "⚠️ Watch"
        else:
            signal = "⛔ Ignore"

        if score >= 7:
            candidates.append({
                "Symbol": symbol,
                "Price": round(price, 6),
                "1H %": round(change1h, 2),
                "24H %": round(change24h, 2),
                "7D %": round(change7d, 2),
                "Volume": int(volume),
                "Market Cap": int(market_cap),
                "Score": round(score, 2),
                "Extras": ", ".join(extras),
                "Signal": signal
            })

    print(f"[{datetime.now()}] 📈 Checked: {len(data)}, Found: {len(candidates)} candidates")
    send_update_to_php({"event": "scan_market", "candidates": candidates})

    # Return top candidates by score
    return sorted(candidates, key=lambda x: x["Score"], reverse=True)[:MAX_FUND_SIZE]

# =====================================================
# PENDING FUND -> LIVE FUND
# =====================================================
def promote_to_live(df):
    """
    Promote pending fund to LIVE.
    - Remove duplicate symbols
    - Replace buy price with current live price (fix baseline)
    - Create Fund ID / timestamps
    - Save to live_fund.csv
    - Delete pending_fund.csv
    - Notify PHP
    """
    # ⛔ Safety: remove duplicate coins by symbol
    df = df.drop_duplicates(subset=["Symbol"]).copy()

    price_map = get_binance_live_prices()
    updated_prices = []
    changes = []
    total = 0

    for _, row in df.iterrows():
        symbol = row["Symbol"]
        buy_price = float(row["Price"])
        live_price = float(price_map.get(symbol, buy_price))
        change = ((live_price - buy_price) / buy_price) * 100 if buy_price else 0.0
        updated_prices.append(round(live_price, 8))
        changes.append(f"{change:.2f}%")
        total += change

    # Attach live prices and percentage changes
    df["Live Price"] = updated_prices
    df["% Change"] = changes

    # Reset baseline to current (your chosen approach)
    df["Price"] = updated_prices

    df["Fund ID"] = f"FUND_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    df["Created At"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if "Extras" in df.columns:
        df["Extras"] = df["Extras"].fillna("No info")

    df.to_csv(LIVE_FUND, index=False)

    # Remove pending fund and notify PHP dashboard
    if os.path.exists(PENDING_FUND):
        os.remove(PENDING_FUND)

    send_update_to_php({"event": "promoted", "fund": df.to_dict(orient="records")})

def save_pending_fund(candidates):
    """
    Save a candidate list as pending_fund.csv with tracking columns.
    """
    for c in candidates:
        c["Checks"] = 0
        c["Avg Growth"] = 0.0

    df = pd.DataFrame(candidates)
    df = df.drop_duplicates(subset=["Symbol"])  # remove duplicate symbols
    df["Live Price"] = df["Price"]

    df.to_csv(PENDING_FUND, index=False, encoding="utf-8-sig")
    send_update_to_php({"event": "pending_created", "fund": candidates})
    print(f"[{datetime.now()}] 🕒 Pending fund created ({len(df)} coins)")

def update_pending_fund():
    """
    Update pending fund:
    - refresh live prices
    - track per-coin change and cumulative change
    - remove severely losing coins during early phase
    - after FUND_CLEAN_DELAY, confirm bottoming-out and promote
    """
    global fund_checks, avg_history

    if not os.path.exists(PENDING_FUND):
        return False

    df = pd.read_csv(PENDING_FUND)
    price_map = get_binance_live_prices()

    total = 0
    updated_prices = []
    changes = []

    # Compute live changes from baseline Price
    for _, row in df.iterrows():
        symbol = row["Symbol"]
        orig = row["Price"]
        live = price_map.get(symbol, orig)

        if orig == 0:
            continue

        chg = ((live - orig) / orig) * 100
        total += chg
        updated_prices.append(live)
        changes.append(chg)

    if len(updated_prices) == 0 or len(df) == 0:
        os.remove(PENDING_FUND)
        print(f"[{datetime.now()}] 🚨 No valid prices found. Pending fund deleted.")
        return False

    df["Checks"] = df["Checks"] + 1
    df["Live Price"] = updated_prices
    df["Change"] = changes

    # Track cumulative change
    if "Cumulative Change" not in df.columns:
        df["Cumulative Change"] = df["Change"]
    else:
        df["Cumulative Change"] += df["Change"]

    # Early drop protection: overwrite baseline if early sharp drop detected
    if df["Checks"].max() <= 3 and (df["Change"] < -0.4).any():
        df["Price"] = df["Live Price"]
        df["Refreshed"] = True
        print(f"[{datetime.now()}] 🔄 Price overwritten (early drop detected in first 3 checks)")

    # Remove coins with strong cumulative losses during pending phase
    if df["Checks"].max() < FUND_CLEAN_DELAY:
        before_len = len(df)
        df = df[df["Cumulative Change"] > -0.6].copy()
        after_len = len(df)

        if before_len != after_len:
            print(f"[{datetime.now()}] ❌ Removed {before_len - after_len} severely dropping coins (< -0.6%)")

        if len(df) < FUND_MIN_SIZE:
            os.remove(PENDING_FUND)
            print(f"[{datetime.now()}] 🚨 Fund too small after cleaning. Deleted.")
            return False

    # Average growth of current pending snapshot
    avg = total / len(df)
    df["Avg Growth"] = avg

    df.to_csv(PENDING_FUND, index=False)
    print(f"[{datetime.now()}] ⏮ Pending Check #{df['Checks'].max()}: Avg Growth = {avg:.2f}%")

    fund_checks += 1

    # Track average fund performance history
    avg_history.append(avg)
    if len(avg_history) > 20:
        avg_history.pop(0)

    def fund_bottoming_out(history, lookback=7, confirmation=2):
        """
        Simple bottom confirmation:
        - find local minimum in recent window
        - require 'confirmation' consecutive rises after the minimum
        """
        if len(history) < lookback + confirmation:
            return False

        recent = history[-(lookback + confirmation):]
        local_min_idx = int(np.argmin(recent))

        if local_min_idx + confirmation < len(recent):
            following = recent[local_min_idx + 1:]
            return all(following[i] > following[i - 1] for i in range(1, len(following)))

        return False

    # Final validation after cleaning delay
    if df["Checks"].max() >= FUND_CLEAN_DELAY:
        df["Negatives"] = df["Change"].apply(lambda x: 1 if x < 0 else 0)

        if "NegCount" not in df.columns:
            df["NegCount"] = df["Negatives"]
        else:
            df["NegCount"] += df["Negatives"]

        # Remove coins that are negative too often
        df_cleaned = df[df["NegCount"] < 2].drop(columns=["Change", "Negatives"])

        if len(df_cleaned) < FUND_MIN_SIZE:
            os.remove(PENDING_FUND)
            print(f"[{datetime.now()}] 🚩 Not enough strong coins left. Pending fund discarded.")
            return False

        # Promotion condition: small positive avg + bottom confirmed
        if avg >= 0.05 and fund_bottoming_out(avg_history, lookback=7, confirmation=2):
            print(f"[{datetime.now()}] ✅ Clean and bottomed-out fund. Promoting to LIVE (Avg = {avg:.2f}%)")
            promote_to_live(df_cleaned)
            return True
        else:
            print(f"[{datetime.now()}] ⏳ Delay passed but avg {avg:.2f}% not enough or no confirmed bottom yet.")
            return False

    return False

# =====================================================
# LIVE FUND MANAGEMENT
# =====================================================
def update_fund_live():
    """
    Update live fund:
    - refresh live prices
    - compute avg and total
    - send to PHP
    - auto-sell on profit/loss/manual flag
    """
    global fund_checks

    if not os.path.exists(LIVE_FUND):
        return False

    df = pd.read_csv(LIVE_FUND)
    price_map = get_binance_live_prices()

    total = 0
    updated = []
    percent = []

    for _, row in df.iterrows():
        symbol = row["Symbol"]
        orig = row["Price"]
        live = price_map.get(symbol, orig)
        chg = ((live - orig) / orig) * 100 if orig else 0.0
        total += chg
        updated.append(round(live, 6))
        percent.append(f"{chg:.2f}%")

    df["Live Price"] = updated
    df["% Change"] = percent

    avg = total / len(df) if len(df) else 0.0
    fund_checks += 1

    # Preserve fund metadata
    fund_id = df["Fund ID"].iloc[0] if "Fund ID" in df.columns else "UNKNOWN"
    created_at = df["Created At"].iloc[0] if "Created At" in df.columns else datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    df["Fund ID"] = fund_id
    df["Created At"] = created_at

    df.to_csv(LIVE_FUND, index=False)

    print(f"[{datetime.now()}] 🔄 Fund Update: Avg = {avg:.2f}%, Total = {total:.2f}%")
    send_update_to_php({"event": "live_update", "avg": avg, "total": total, "coins": df.to_dict(orient="records")})

    force_sell = check_manual_sell()
    if force_sell:
        print(f"[{datetime.now()}] 🚩 Manual sell trigger detected.")

    # Auto-sell decision
    if avg >= PROFIT_THRESHOLD or avg <= LOSS_THRESHOLD or force_sell:
        status = "profit" if avg >= PROFIT_THRESHOLD else "loss" if avg <= LOSS_THRESHOLD else "manual"

        df["Sold At"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        df["Fund Total %"] = f"{total:.2f}%"
        df["Fund Avg %"] = f"{avg:.2f}%"

        sold_records = df.to_dict(orient="records")

        # Append to history file
        with open(FUND_HISTORY, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "event": "fund_sold",
                "status": status,
                "sold_at": datetime.now().isoformat(),
                "avg": avg,
                "total": total,
                "fund": sold_records
            }, ensure_ascii=False) + "\n")

        # Remove LIVE file
        try:
            os.remove(LIVE_FUND)
            print(f"[{datetime.now()}] 💰 Fund closed and archived ({status}): Avg={avg:.2f}%")
        except Exception as e:
            print(f"[{datetime.now()}] ⚠️ Could not remove LIVE_FUND after selling: {e}")

        # Notify PHP
        send_update_to_php({
            "event": "fund_sold",
            "status": status,
            "avg": avg,
            "total": total,
            "sold_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "fund": sold_records
        })

        # Reset remote manual sell flag (if used)
        if force_sell:
            try:
                requests.post("https://aishares.io/reset_force_sell.php", timeout=10)
            except Exception as e:
                print(f"⚠️ Couldn't reset manual sell flag: {e}")

        fund_checks = 0
        return True

    return False

# =====================================================
# FORCE PROMOTION (GUI BUTTON)
# =====================================================
def force_promote_pending_to_live():
    """
    Force promote the pending fund to LIVE (manual override).
    """
    if not os.path.exists(PENDING_FUND):
        print(f"[{datetime.now()}] 🚫 No pending fund to promote.")
        return False

    df = pd.read_csv(PENDING_FUND)
    if len(df) < FUND_MIN_SIZE:
        print(f"[{datetime.now()}] ⚠️ Force-promoting fund with only {len(df)} coins!")

    df["Forced"] = True
    print(f"[{datetime.now()}] ⚡ Forced promotion initiated.")
    promote_to_live(df)
    return True

def launch_interface():
    """
    Simple Tkinter UI:
    - shows current status
    - allows force promotion of pending fund
    """
    def on_force_promote():
        success = force_promote_pending_to_live()
        if success:
            messagebox.showinfo("Success", "Pending fund was promoted to LIVE.")
        else:
            messagebox.showwarning("Error", "No pending fund to promote.")

    def check_fund_status():
        if os.path.exists(LIVE_FUND):
            status_label.config(text="🟢 Fund Active", fg="green")
        elif os.path.exists(PENDING_FUND):
            status_label.config(text="🟡 Pending Fund", fg="orange")
        else:
            status_label.config(text="🔄 Fund Sold. Searching...", fg="orange")

        # Check fund status every 3 seconds
        window.after(3000, check_fund_status)

    window = tk.Tk()
    window.title("Crypto Fund Manager")
    window.geometry("360x200")

    label = tk.Label(window, text="Fund Manager Interface", font=("Arial", 14))
    label.pack(pady=10)

    promote_btn = tk.Button(
        window,
        text="💥 Force Promote to LIVE",
        command=on_force_promote,
        bg="green",
        fg="white",
        font=("Arial", 12)
    )
    promote_btn.pack(pady=10)

    status_label = tk.Label(window, text="", font=("Arial", 11))
    status_label.pack(pady=10)

    check_fund_status()
    window.mainloop()

# =====================================================
# BINANCE DATA MOCK (24hr endpoint -> used as "market data")
# =====================================================
def get_binance_mocked_data():
    """
    Build an internal data structure similar to CoinPaprika style, using Binance 24hr ticker.
    Note: 1H is approximated as (24h change / 24).
    Market cap is not provided by Binance here -> placeholder used.
    """
    url = "https://api.binance.com/api/v3/ticker/24hr"
    response = requests.get(url, timeout=10).json()

    data = []
    allowed_symbols = get_binance_symbols()

    for item in response:
        symbol = item.get("symbol", "")
        if not symbol.endswith("USDT"):
            continue

        short = symbol.replace("USDT", "")
        if short not in allowed_symbols:
            continue

        try:
            last_price = float(item.get("lastPrice", 0))
            change24 = float(item.get("priceChangePercent", 0))
            quote_volume = float(item.get("quoteVolume", 0))

            data.append({
                "symbol": short,
                "quotes": {
                    "USD": {
                        "price": last_price,
                        "percent_change_1h": change24 / 24.0,  # approximation
                        "percent_change_24h": change24,
                        "percent_change_7d": 0,               # not available from this endpoint
                        "volume_24h": quote_volume,
                        "market_cap": 1_000_000_000          # placeholder (not from Binance here)
                    }
                }
            })
        except Exception:
            continue

    return data

# =====================================================
# MAIN LOOP (thread-safe)
# =====================================================
run_lock = threading.Lock()
already_running = False

def run():
    """
    Main worker loop:
    - if pending exists -> update pending
    - if live exists -> update live
    - else scan market -> create pending when enough candidates appear
    """
    global already_running

    with run_lock:
        if already_running:
            print("⚠️ Crypto Fund Watcher already running, skipping duplicate.")
            return
        already_running = True

    print("🔍 Crypto Fund Watcher Started")

    # Start fresh (optional behavior)
    for f in [LIVE_FUND, PENDING_FUND]:
        if os.path.exists(f):
            os.remove(f)
            print(f"[{datetime.now()}] 🧹 Removed existing {f} to start fresh.")

    while True:
        try:
            if os.path.exists(PENDING_FUND):
                update_pending_fund()
                time.sleep(11)

            elif os.path.exists(LIVE_FUND):
                update_fund_live()
                time.sleep(5)

            else:
                data = get_binance_mocked_data()
                candidates = scan_market(data)

                if FUND_MIN_SIZE <= len(candidates) <= MAX_FUND_SIZE:
                    if not os.path.exists(PENDING_FUND):
                        save_pending_fund(candidates)
                    else:
                        print(f"[{datetime.now()}] ⚠️ Skipping fund save – already exists.")
                else:
                    print(f"[{datetime.now()}] ⏳ Waiting... ({len(candidates)} strong candidates)")
                    send_update_to_php({"event": "waiting", "candidates": len(candidates)})

                time.sleep(5)

        except Exception as e:
            print(f"[{datetime.now()}] ❌ Error: {e}")
            time.sleep(5)

# =====================================================
# ENTRY POINT
# =====================================================
if __name__ == "__main__":
    # Entry point:
    # - background thread runs fund logic
    # - GUI allows manual fund promotion
    threading.Thread(target=run, daemon=True).start()
    launch_interface()
