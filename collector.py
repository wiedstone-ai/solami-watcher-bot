#!/usr/bin/env python3
"""
Market Data Collector for Solana Watcher Bot (Paper Mode).
Fetches live Solana token candidates & prices from DexScreener (+ optional RugCheck summary)
and writes candidates.json & prices.json per RULES.md.
"""

import json
import os
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_F = os.path.join(BASE, "state.json")
CAND_F = os.path.join(BASE, "candidates.json")
PRICE_F = os.path.join(BASE, "prices.json")

WSOL_MINT = "So11111111111111111111111111111111111111112"
SKIP_MINTS = {
    WSOL_MINT,
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
}
UA = "solami-watcher-bot/1.0"


def fetch_json(url: str, timeout: int = 8):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def read_state():
    if not os.path.exists(STATE_F):
        return {}
    try:
        with open(STATE_F, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def get_sol_h1_pct():
    try:
        data = fetch_json(f"https://api.dexscreener.com/latest/dex/tokens/{WSOL_MINT}", timeout=8)
        pairs = [p for p in (data.get("pairs") or []) if p.get("chainId") == "solana"]
        if not pairs:
            return None
        best = max(pairs, key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0))
        h1 = (best.get("priceChange") or {}).get("h1")
        return float(h1) if h1 is not None else None
    except Exception:
        return None


def collect_mints(state):
    mints = []
    seen = set()

    def add(m):
        if m and isinstance(m, str) and m not in SKIP_MINTS and m not in seen:
            seen.add(m)
            mints.append(m)

    # 1. Always refresh watchlisted & open position mints first
    for m in (state.get("watch") or {}).keys():
        add(m)
    pos = state.get("positions") or {}
    if isinstance(pos, dict):
        for m in pos.keys():
            add(m)

    # 2. Latest Solana token profiles & boosts on DexScreener
    for endpoint in (
        "https://api.dexscreener.com/token-boosts/latest/v1",
        "https://api.dexscreener.com/token-profiles/latest/v1",
    ):
        try:
            items = fetch_json(endpoint, timeout=8)
            if isinstance(items, list):
                for it in items:
                    if it.get("chainId") == "solana":
                        add(it.get("tokenAddress"))
        except Exception:
            pass

    return mints[:60]


def fetch_pairs_for_mints(mints):
    best_by_mint = {}
    for i in range(0, len(mints), 30):
        chunk = mints[i : i + 30]
        if not chunk:
            continue
        url = "https://api.dexscreener.com/latest/dex/tokens/" + ",".join(chunk)
        try:
            data = fetch_json(url, timeout=10)
            for p in data.get("pairs") or []:
                if p.get("chainId") != "solana":
                    continue
                base = p.get("baseToken") or {}
                m = base.get("address")
                if not m or m in SKIP_MINTS:
                    continue
                liq = float((p.get("liquidity") or {}).get("usd") or 0)
                prev = best_by_mint.get(m)
                if prev is None or liq > float((prev.get("liquidity") or {}).get("usd") or 0):
                    best_by_mint[m] = p
        except Exception:
            pass
    return best_by_mint


def fetch_rugcheck_summary(mint: str):
    try:
        data = fetch_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary", timeout=3)
        if not isinstance(data, dict):
            return {}
        risks = data.get("risks") or []
        risk_names = " ".join(str(r.get("name", "")).lower() for r in risks if isinstance(r, dict))
        top_holders = data.get("topHolders") or []
        top10 = None
        if isinstance(top_holders, list) and top_holders:
            top10 = round(sum(float(h.get("pct") or 0) for h in top_holders[:10]), 2)
        return {
            "top10_pct": top10,
            "is_honeypot": True if "honeypot" in risk_names else False,
            "mint_revoked": False if "mint authority" in risk_names else True,
            "freeze_revoked": False if "freeze authority" in risk_names else True,
        }
    except Exception:
        return {}


def pair_to_candidate(mint: str, p: dict, rc: dict, now_ms: float):
    base = p.get("baseToken") or {}
    liq = (p.get("liquidity") or {}).get("usd")
    mcap = p.get("marketCap") if p.get("marketCap") is not None else p.get("fdv")
    pc = p.get("priceChange") or {}
    tx1 = (p.get("txns") or {}).get("h1") or {}
    vol1 = (p.get("volume") or {}).get("h1")
    created = p.get("pairCreatedAt")
    age_min = round((now_ms - float(created)) / 60000.0, 2) if created else None

    return {
        "mint": mint,
        "symbol": base.get("symbol") or mint[:6],
        "name": base.get("name") or base.get("symbol") or mint[:6],
        "price_usd": float(p["priceUsd"]) if p.get("priceUsd") else None,
        "liquidity_usd": float(liq) if liq is not None else None,
        "mcap_usd": float(mcap) if mcap is not None else None,
        "age_min": age_min,
        "price_change_m5_pct": float(pc["m5"]) if pc.get("m5") is not None else None,
        "price_change_h1_pct": float(pc["h1"]) if pc.get("h1") is not None else None,
        "holders": None,
        "top10_pct": rc.get("top10_pct"),
        "dev_pct": None,
        "bundler_pct": None,
        "insider_pct": None,
        "tax_pct": None,
        "is_honeypot": rc.get("is_honeypot"),
        "mint_revoked": rc.get("mint_revoked"),
        "freeze_revoked": rc.get("freeze_revoked"),
        "txns_h1_buys": int(tx1["buys"]) if tx1.get("buys") is not None else None,
        "txns_h1_sells": int(tx1["sells"]) if tx1.get("sells") is not None else None,
        "volume_1h_usd": float(vol1) if vol1 is not None else None,
        "source": "dexscreener",
    }


def main():
    state = read_state()
    now_ms = time.time() * 1000.0
    sol_h1 = get_sol_h1_pct()
    mints = collect_mints(state)
    pairs = fetch_pairs_for_mints(mints)

    candidates = []
    # Sort by 1h volume descending, enrich top 20 with RugCheck summary
    sorted_mints = sorted(
        pairs.keys(),
        key=lambda m: float(((pairs[m].get("volume") or {}).get("h1")) or 0),
        reverse=True,
    )
    for idx, m in enumerate(sorted_mints):
        p = pairs[m]
        if not p.get("priceUsd"):
            continue
        rc = fetch_rugcheck_summary(m) if idx < 20 else {}
        candidates.append(pair_to_candidate(m, p, rc, now_ms))

    # Build prices.json for SOL + all open positions
    prices = {"sol_h1_pct": sol_h1}
    pos = state.get("positions") or {}
    if isinstance(pos, dict):
        missing = [m for m in pos.keys() if m not in pairs]
        if missing:
            pairs.update(fetch_pairs_for_mints(missing))
        for m in pos.keys():
            p = pairs.get(m)
            if p and p.get("priceUsd"):
                tx1 = (p.get("txns") or {}).get("h1") or {}
                buys = tx1.get("buys")
                sells = tx1.get("sells")
                txns_h1 = (int(buys) + int(sells)) if (buys is not None and sells is not None) else None
                entry = {"price": float(p["priceUsd"])}
                vol1 = (p.get("volume") or {}).get("h1")
                liq = (p.get("liquidity") or {}).get("usd")
                if vol1 is not None:
                    entry["volume_1h_usd"] = float(vol1)
                if txns_h1 is not None:
                    entry["txns_h1"] = txns_h1
                if liq is not None:
                    entry["liquidity_usd"] = float(liq)
                prices[m] = entry

    with open(CAND_F, "w", encoding="utf-8") as f:
        json.dump(candidates, f, indent=2)
    with open(PRICE_F, "w", encoding="utf-8") as f:
        json.dump(prices, f, indent=2)

    try:
        from sim_engine import append_forwardtest_snapshot
        append_forwardtest_snapshot(candidates, prices)
    except Exception:
        pass

    print(json.dumps({"ok": True, "collected": len(candidates), "sol_h1_pct": sol_h1}))


if __name__ == "__main__":
    main()
