"""
15-minute candle alert bot for Solana coins.
It ONLY sends phone alerts through ntfy. It never trades and never touches a wallet.
Rules come from your Meme Coin Trading Playbook.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta

# ---------------- settings you can change ----------------
MIN_LIQUIDITY_USD = 15000      # ignore coins with less liquidity than this
MIN_CANDLES = 26               # need this many 15m candles of history
LOOKBACK = 24                  # candles used to find the recent support low
SL_PCT = 25                    # suggested stop loss, % below entry
TP_PCT = 100                   # take profit 1 (sell 50%), % above entry
SAST = timezone(timedelta(hours=2))
ACTIVE_HOURS = range(10, 24)   # 10:00 to 23:59 SAST
ROUND_MC_LEVELS = [100_000, 250_000, 500_000, 1_000_000, 5_000_000]
AUTO_SCAN = True               # also look at Solana's trending and brand-new coins
AUTO_MAX = 60                  # how many auto-found coins to check per run
MAX_BUY_ALERTS = 2             # at most this many buy alerts per run, the rest wait for the next run
FRESH_MINUTES = 45             # still alert on a signal candle that closed up to this long ago
MAX_CHASE_PCT = 10             # skip if price already ran up more than this since the signal
SHOW_SKIPPED = True            # send quiet "SKIPPED" messages that say why a pattern was not alerted
MAX_SKIPPED = 4                # at most this many SKIPPED messages per run
MIN_VOLUME_24H = 30000          # auto-scan skips coins that traded less than this in 24 hours
MIN_VOLUME_1H = 2000           # ...or less than this in the last hour (dead coins)
RUN_BUDGET_SECONDS = 600       # stop scanning after 10 minutes so runs never pile up
BUY_UNTIL_HOUR = 22            # no new BUY alerts from 22:00 SAST, so a 2-hour trade ends by midnight
MAX_HOLD_HOURS = 2             # "time's up" alert once you have held a coin this long
MIN_AVG_RANGE_PCT = 0.5        # only drops coins that are basically flat: average 15m candle range, % of price
VOLUME_MULT = 1.0              # confirming candle volume vs the average of the previous 10 (1.0 = above average)
# ----------------------------------------------------------

GT = "https://api.geckoterminal.com/api/v2"
HEADERS = {"Accept": "application/json;version=20230302", "User-Agent": "alerts-bot"}


def get_json(url, tries=3):
    for n in range(tries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 and n < tries - 1:
                time.sleep(15)
                continue
            raise
        except urllib.error.URLError:
            if n < tries - 1:
                time.sleep(5)
                continue
            raise


def read_lines(path):
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.split("#")[0].strip()
            if line:
                rows.append(line.split())
    return rows


# ---------------- data ----------------
def find_pool(addr):
    data = get_json(f"{GT}/networks/solana/tokens/{addr}/pools?page=1")
    best = None
    for p in data.get("data", []):
        base = p.get("relationships", {}).get("base_token", {}).get("data", {}).get("id", "")
        if not base.endswith(addr):
            continue
        liq = float(p["attributes"].get("reserve_in_usd") or 0)
        if best is None or liq > best[0]:
            best = (liq, p)
    return best[1] if best else None


def get_candles(pool_addr):
    url = f"{GT}/networks/solana/pools/{pool_addr}/ohlcv/minute?aggregate=15&limit=100&currency=usd"
    rows = get_json(url)["data"]["attributes"]["ohlcv_list"]
    rows = sorted(rows, key=lambda r: r[0])
    now = time.time()
    out = []
    for r in rows:
        if r[0] + 900 <= now:  # only candles that have fully closed
            out.append({"t": r[0], "o": float(r[1]), "h": float(r[2]),
                        "l": float(r[3]), "c": float(r[4]), "v": float(r[5])})
    return out


def authority_check(addr):
    """Returns (mint_revoked, freeze_revoked) or None if it could not be checked."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
                       "params": [addr, {"encoding": "jsonParsed"}]}).encode()
    try:
        req = urllib.request.Request("https://api.mainnet-beta.solana.com", data=body,
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": "alerts-bot"})
        with urllib.request.urlopen(req, timeout=20) as r:
            res = json.load(r)
        info = res["result"]["value"]["data"]["parsed"]["info"]
        return info.get("mintAuthority") is None, info.get("freezeAuthority") is None
    except Exception:
        return None


# ---------------- candle helpers ----------------
def body(c): return abs(c["c"] - c["o"])
def rng(c): return c["h"] - c["l"]
def upper(c): return c["h"] - max(c["o"], c["c"])
def lower(c): return min(c["o"], c["c"]) - c["l"]
def bull(c): return c["c"] > c["o"]
def bear(c): return c["c"] < c["o"]
def mid(c): return (c["o"] + c["c"]) / 2
def big(c): return rng(c) > 0 and body(c) >= 0.5 * rng(c)
def tiny_inside(inner, outer): return body(inner) <= 0.5 * body(outer)


def is_indecision(k):
    r = rng(k)
    return r > 0 and body(k) <= 0.3 * r and upper(k) >= 0.25 * r and lower(k) >= 0.25 * r


def bullish_patterns(cs):
    k, p, a = cs[-1], cs[-2], cs[-3]
    r, b = rng(k), body(k)
    found = []
    if r <= 0:
        return found
    down = cs[-4]["c"] > cs[-2]["c"]
    if b > 0.1 * r and lower(k) >= 2 * b and upper(k) <= b:
        found.append("Hammer")
    if b > 0.1 * r and upper(k) >= 2 * b and lower(k) <= b and down:
        found.append("Inverted Hammer")
    if b <= 0.1 * r and lower(k) >= 0.6 * r and upper(k) <= 0.1 * r:
        found.append("Dragonfly Doji")
    if b >= 0.9 * r and bull(k):
        found.append("Bullish Marubozu")
    if bear(p) and bull(k) and k["o"] <= p["c"] and k["c"] >= p["o"] and body(k) > body(p):
        found.append("Bullish Engulfing")
    if bear(p) and bull(k) and abs(p["l"] - k["l"]) <= 0.1 * max(rng(p), r):
        found.append("Tweezer Bottom")
    if bear(p) and big(p) and bull(k) and k["o"] < p["c"] and mid(p) < k["c"] < p["o"]:
        found.append("Piercing Line")
    if bear(p) and big(p) and bull(k) and k["o"] >= p["c"] and k["c"] <= p["o"] and tiny_inside(k, p):
        found.append("Bullish Harami")
    if bear(a) and big(a) and body(p) <= 0.3 * body(a) and bull(k) and big(k) and k["c"] > mid(a):
        found.append("Morning Star")
    if (bull(a) and bull(p) and bull(k) and a["c"] < p["c"] < k["c"]
            and a["o"] <= p["o"] <= a["c"] and p["o"] <= k["o"] <= p["c"]
            and all(upper(x) <= 0.3 * body(x) for x in (a, p, k))):
        found.append("Three White Soldiers")
    if (bear(a) and big(a) and bull(p) and p["o"] >= a["c"] and p["c"] <= a["o"]
            and tiny_inside(p, a) and bull(k) and k["c"] > a["o"]):
        found.append("Three Inside Up")
    return found


def bearish_patterns(cs):
    k, p, a = cs[-1], cs[-2], cs[-3]
    r, b = rng(k), body(k)
    found = []
    if r <= 0:
        return found
    up = cs[-4]["c"] < cs[-2]["c"]
    if b > 0.1 * r and upper(k) >= 2 * b and lower(k) <= b and up:
        found.append("Shooting Star")
    if b > 0.1 * r and lower(k) >= 2 * b and upper(k) <= b and up:
        found.append("Hanging Man")
    if b <= 0.1 * r and upper(k) >= 0.6 * r and lower(k) <= 0.1 * r:
        found.append("Gravestone Doji")
    if b >= 0.9 * r and bear(k):
        found.append("Bearish Marubozu")
    if bull(p) and bear(k) and k["o"] >= p["c"] and k["c"] <= p["o"] and body(k) > body(p):
        found.append("Bearish Engulfing")
    if bull(p) and bear(k) and abs(p["h"] - k["h"]) <= 0.1 * max(rng(p), r):
        found.append("Tweezer Top")
    if bull(p) and big(p) and bear(k) and k["o"] > p["c"] and p["o"] < k["c"] < mid(p):
        found.append("Dark Cloud Cover")
    if bull(p) and big(p) and bear(k) and k["o"] <= p["c"] and k["c"] >= p["o"] and tiny_inside(k, p):
        found.append("Bearish Harami")
    if bull(a) and big(a) and body(p) <= 0.3 * body(a) and bear(k) and big(k) and k["c"] < mid(a):
        found.append("Evening Star")
    if (bear(a) and bear(p) and bear(k) and a["c"] > p["c"] > k["c"]
            and a["c"] <= p["o"] <= a["o"] and p["c"] <= k["o"] <= p["o"]
            and all(lower(x) <= 0.3 * body(x) for x in (a, p, k))):
        found.append("Three Black Crows")
    if (bull(a) and big(a) and bear(p) and p["o"] <= a["c"] and p["c"] >= a["o"]
            and tiny_inside(p, a) and bear(k) and k["c"] < a["o"]):
        found.append("Three Inside Down")
    if bull(a) and bear(p) and p["o"] >= a["c"] and p["c"] <= a["o"] and bear(k) and k["c"] < p["c"]:
        found.append("Three Outside Down")
    return found


def location_ok(cs, mc_scale):
    """Is price bouncing off a real support floor or a round market-cap level?"""
    k = cs[-1]
    swing_low = min(c["l"] for c in cs[-1 - LOOKBACK:-1])
    recent_low = min(c["l"] for c in cs[-3:])
    if mc_scale > 0:
        mc_low, mc_close = recent_low * mc_scale, k["c"] * mc_scale
        for lvl in ROUND_MC_LEVELS:
            if mc_low <= lvl * 1.05 and lvl * 0.95 <= mc_close <= lvl * 1.15:
                return f"round market-cap level near ${fm(lvl)}"
    if recent_low <= swing_low * 1.03:
        return "bouncing off the recent low (support)"
    return None


# ---------------- formatting and alerts ----------------
def fp(x):
    return f"{x:,.4f}" if x >= 1 else f"{x:.10f}".rstrip("0")


def fm(x):
    if x >= 1_000_000:
        return f"{x / 1_000_000:.2f}M".replace(".00M", "M")
    return f"{x / 1000:.0f}K"


RECENT = ""  # text of alerts sent in the last few hours, so the same signal is never sent twice


def load_sent():
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return ""
    try:
        req = urllib.request.Request(f"https://ntfy.sh/{topic}/json?poll=1&since=3h",
                                     headers={"User-Agent": "alerts-bot"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read().decode("utf-8", "ignore")
    except Exception as e:
        print("could not read recent alerts:", type(e).__name__)
        return ""


def notify(title, text, priority=5, tags="", click=None, key=None):
    global RECENT
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("NTFY_TOPIC secret is missing, so no alert can be sent.")
        return False
    if key:
        text = f"{text}\nid:{key}"
    headers = {"Title": title.encode("ascii", "ignore").decode(), "Priority": str(priority)}
    if tags:
        headers["Tags"] = tags
    if click:
        headers["Click"] = click
    try:
        req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=text.encode("utf-8"),
                                     headers=headers, method="POST")
        urllib.request.urlopen(req, timeout=20)
        if key:
            RECENT += " " + key
        return True
    except Exception as e:
        print("ntfy send failed:", type(e).__name__)
        return False


# ---------------- finding coins by itself ----------------
SKIP_BASES = {"So11111111111111111111111111111111111111112",   # wrapped SOL
              "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",   # USDC
              "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}   # USDT


def discover(skip_addrs):
    """Many Solana pools from several lists, with dead (no volume) coins dropped."""
    found = {}
    sources = ([f"pools?sort=h24_volume_usd_desc&page={p}" for p in (1, 2, 3, 4)]
               + [f"pools?sort=h24_tx_count_desc&page={p}" for p in (1, 2)]
               + [f"trending_pools?page={p}" for p in (1, 2)]
               + [f"new_pools?page={p}" for p in (1, 2)])
    for path in sources:
        try:
            data = get_json(f"{GT}/networks/solana/{path}")
        except Exception as e:
            print(f"auto-scan {path.split('?')[0]} failed ({type(e).__name__})")
            continue
        time.sleep(2.2)
        for p in data.get("data", []):
            try:
                a = p["attributes"]
                base = p["relationships"]["base_token"]["data"]["id"].replace("solana_", "", 1)
                if base in SKIP_BASES or base in skip_addrs or base in found:
                    continue
                if float(a.get("reserve_in_usd") or 0) < MIN_LIQUIDITY_USD:
                    continue
                vols = a.get("volume_usd") or {}
                v24 = float(vols.get("h24") or 0)
                if "h24" in vols and v24 < MIN_VOLUME_24H:
                    continue
                if "h1" in vols and float(vols.get("h1") or 0) < MIN_VOLUME_1H:
                    continue
                name = a["name"].split(" / ")[0].strip().upper()
                found[base] = {"name": name, "addr": base, "pool": p, "vol": v24}
            except Exception:
                continue
    best = sorted(found.values(), key=lambda x: x["vol"], reverse=True)
    print(f"auto-scan found {len(found)} active coins, checking the top {min(len(best), AUTO_MAX)}")
    return best[:AUTO_MAX]


# ---------------- main ----------------
def main():
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    if not manual and datetime.now(SAST).hour not in ACTIVE_HOURS:
        print("Outside trading hours (10:00 to 00:00 SAST). Nothing to do.")
        return

    global RECENT
    RECENT = load_sent()
    coins = [(r[0].upper(), r[1]) for r in read_lines("coins.txt") if len(r) >= 2]
    holding = {}  # NAME -> (entry price or None, entry time or None)
    now_sast = datetime.now(SAST)
    for r in read_lines("holding.txt"):
        price, when = None, None
        try:
            price = float(r[1]) if len(r) > 1 else None
        except ValueError:
            pass
        try:
            if len(r) > 2:  # entry time as HH:MM, South African time
                hh, mm = r[2].split(":")
                when = now_sast.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
                if when > now_sast + timedelta(minutes=5):
                    when -= timedelta(days=1)
        except ValueError:
            pass
        holding[r[0].upper()] = (price, when)

    targets = [(n, a, None, False) for n, a in coins]
    if AUTO_SCAN:
        for d in discover({a for _, a in coins}):
            targets.append((d["name"], d["addr"], d["pool"], True))
    if not targets:
        print("Nothing to check. Add lines to coins.txt like: NAME CONTRACT_ADDRESS")
        return

    failures, buys_sent, skipped_sent, summary = 0, 0, 0, []
    t0 = time.time()
    for name, addr, pool, auto in targets:
        if time.time() - t0 > RUN_BUDGET_SECONDS:
            summary.append("stopped early: ran out of the 10 minute budget")
            break
        try:
            if pool is None:
                pool = find_pool(addr)
                time.sleep(2.2)
            if not pool:
                raise ValueError("no trading pool found")
            pa = pool["attributes"]
            pool_addr = pa["address"]
            cs = get_candles(pool_addr)
            time.sleep(2.2)
            tag = " (auto)" if auto else ""
            if len(cs) < MIN_CANDLES:
                summary.append(f"{name}{tag}: only {len(cs)} closed candles, too new to judge")
                continue
            k = cs[-1]
            fresh = 0 <= time.time() - (k["t"] + 900) < FRESH_MINUTES * 60
            bulls, bears = bullish_patterns(cs), bearish_patterns(cs)
            if auto:
                summary.append(f"{name}{tag}: up: {', '.join(bulls) or 'none'}")
            else:
                summary.append(f"{name}: last closed candle O {fp(k['o'])} H {fp(k['h'])} "
                               f"L {fp(k['l'])} C {fp(k['c'])} | up: {', '.join(bulls) or 'none'} "
                               f"| down: {', '.join(bears) or 'none'}")
            link = f"https://dexscreener.com/solana/{pool_addr}"
            live = float(pa.get("base_token_price_usd") or k["c"])
            mc_now = float(pa.get("market_cap_usd") or pa.get("fdv_usd") or 0)
            scale = mc_now / live if live > 0 else 0

            if name in holding:
                if auto:
                    continue  # sell alerts only for coins in coins.txt
                entry, entry_dt = holding[name]
                if entry_dt and datetime.now(SAST) - entry_dt >= timedelta(hours=MAX_HOLD_HOURS):
                    pnl = f" ({(live / entry - 1) * 100:+.0f}% vs your entry)" if entry else ""
                    notify(f"TIME'S UP: {name}",
                           f"You have held {name} for {MAX_HOLD_HOURS}+ hours{pnl}. "
                           f"Your rule: the push should be done by now. Sell or review it, "
                           f"then delete it from holding.txt.\nCA: {addr}", 5, "alarm_clock", link)
                if fresh and bears and f"{name}-{k['t']}-sell" not in RECENT:
                    notify(f"SELL? {name} 15m {bears[0]}",
                           f"Bearish pattern closed: {', '.join(bears)}\nPrice: ${fp(live)}\nCA: {addr}",
                           5, "red_circle", link, key=f"{name}-{k['t']}-sell")
                if entry:
                    if live <= entry * (1 - SL_PCT / 100):
                        notify(f"STOP LOSS level hit: {name}",
                               f"Price ${fp(live)} is {SL_PCT}% or more below your entry ${fp(entry)}.\nCA: {addr}",
                               5, "rotating_light", link)
                    elif live >= entry * (1 + TP_PCT / 100):
                        notify(f"TAKE PROFIT 1: {name}",
                               f"Price ${fp(live)} is {TP_PCT}% or more above your entry ${fp(entry)}.\n"
                               f"Playbook: sell 50% to pull your initial out.\nCA: {addr}",
                               5, "moneybag", link)
                continue

            # ---- BUY side: every playbook check, in order
            if not (fresh and bulls) or buys_sent >= MAX_BUY_ALERTS:
                continue
            if not manual and datetime.now(SAST).hour >= BUY_UNTIL_HOUR:
                continue  # too late for a 2-hour trade to finish by midnight
            bkey = f"{name}-{k['t']}-buy"
            if bkey in RECENT:
                continue  # already alerted on this exact candle
            avg_vol = sum(c["v"] for c in cs[-11:-1]) / 10
            avg_range = sum((c["h"] - c["l"]) / c["c"] for c in cs[-8:] if c["c"] > 0) / 8 * 100
            checks = [
                (bull(k), "last candle is not green"),
                (not is_indecision(k), "indecision candle"),
                (k["v"] >= avg_vol * VOLUME_MULT, "volume not surging"),
                (avg_range >= MIN_AVG_RANGE_PCT, "coin not moving enough"),
                (live <= k["c"] * (1 + MAX_CHASE_PCT / 100), "price already ran up since the signal"),
                (float(pa.get("reserve_in_usd") or 0) >= MIN_LIQUIDITY_USD, "liquidity too low"),
            ]
            bad = [why for ok, why in checks if not ok]
            where = location_ok(cs, scale)
            if not where:
                bad.append("not at support")
            auth = None
            if not bad:
                auth = authority_check(addr)
                if auth and not (auth[0] and auth[1]):
                    bad.append("mint or freeze authority still active")
            if bad:
                print(f"{name}: pattern {bulls} rejected ({', '.join(bad)})")
                skey = f"{name}-{k['t']}-skip"
                if SHOW_SKIPPED and skipped_sent < MAX_SKIPPED and skey not in RECENT:
                    if notify(f"SKIPPED {name} 15m {bulls[0]}",
                              f"Pattern closed, but no buy alert: {', '.join(bad)}\nCA: {addr}",
                              2, "no_entry_sign", link, key=skey):
                        skipped_sent += 1
                continue
            safety = ("Mint and freeze authority: revoked" if auth
                      else "Mint/freeze authority: COULD NOT VERIFY, check in Axiom")
            extra = ("\nFound by auto-scan, not in your list. If you buy it, add it to coins.txt "
                     "and holding.txt so sell alerts work.") if auto else ""
            if notify(f"BUY? {name} 15m {bulls[0]}",
                      f"Pattern closed: {', '.join(bulls)} (candle closed "
                      f"{datetime.fromtimestamp(k['t'] + 900, SAST).strftime('%H:%M')} SAST)\nWhere: {where}\n"
                      f"Price: ${fp(k['c'])}  (market cap about ${fm(mc_now) if mc_now else '?'})\n"
                      f"Stop loss (-{SL_PCT}%): ${fp(k['c'] * (1 - SL_PCT / 100))}\n"
                      f"Take profit 1 (+{TP_PCT}%, sell 50%): ${fp(k['c'] * (1 + TP_PCT / 100))}\n"
                      f"Plan: be out by {(datetime.now(SAST) + timedelta(hours=MAX_HOLD_HOURS)).strftime('%H:%M')} "
                      f"SAST if the push is not done.\n"
                      f"Liquidity: ${float(pa.get('reserve_in_usd') or 0):,.0f}\n{safety}\n"
                      f"If you buy, add to holding.txt: {name} YOUR_PRICE HH:MM (time you bought, SAST)\n"
                      f"CHECK YOURSELF in Axiom: top 10 holders under 25%, liquidity locked or burned.\n"
                      f"CA: {addr}{extra}", 5, "green_circle", link, key=bkey):
                buys_sent += 1
        except Exception as e:
            failures += 1
            summary.append(f"{name}: ERROR {type(e).__name__} {str(e)[:80]}")
            print(f"{name}: failed ({type(e).__name__})")

    print("\n".join(summary))
    if manual:
        notify("Bot test run OK" if failures < len(targets) else "Bot test run: PROBLEM",
               "\n".join(summary)[:3500], 3, "white_check_mark")
    if failures == len(targets):
        sys.exit(1)


if __name__ == "__main__":
    main()
