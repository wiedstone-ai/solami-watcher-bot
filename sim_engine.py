#!/usr/bin/env python3
"""
Shared Simulation Engine & Historical Data Manager for:
- Forward Test Replay (/forwardtest_simulation) using recorded collector snapshots
- Backtest Simulation (/backtest_simulation) using GeckoTerminal 5m OHLCV + RugCheck
Uses engine.py directly in an isolated temp directory with simulated timestamps.
"""

import contextlib
import importlib
import io
import json
import os
import shutil
import tempfile
import time
import urllib.request
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
FT_SNAP_F = os.path.join(BASE, "forwardtest_snapshots.jsonl")
BT_CACHE_F = os.path.join(BASE, "backtest_cache.json")
STRATEGIES_DIR = os.path.join(BASE, "strategies")

UA = "solami-watcher-bot/1.0"
SOL_USDC_POOL = "Czfq3xZZDmsdGdUyrNLtRhGc47cXcZtLG4crryfu44zE"


def _fetch_json(url: str, timeout: int = 10):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": UA, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def append_forwardtest_snapshot(candidates: list, prices: dict) -> None:
    ts = time.time()
    rec = {
        "ts": ts,
        "ts_iso": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "sol_h1_pct": prices.get("sol_h1_pct") if isinstance(prices, dict) else None,
        "candidates": candidates,
        "prices": prices,
    }
    try:
        with open(FT_SNAP_F, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def load_forwardtest_snapshots():
    if not os.path.exists(FT_SNAP_F):
        return []
    rows = []
    with open(FT_SNAP_F, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
    return rows


def fetch_rugcheck_flags(mint: str):
    try:
        data = _fetch_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary", timeout=3)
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


def build_backtest_dataset(hours: int = 24, max_pools: int = 16):
    """
    Fetch real 5-minute historical OHLCV candles from GeckoTerminal for SOL/USDC
    and top trending Solana pools, returning timeline snapshots compatible with engine.py.
    """
    limit = max(24, min(300, hours * 12))  # 12 bars per hour (5m candles)

    # 1. SOL/USDC 5m OHLCV for historical sol_h1_pct
    sol_ohlcv = _fetch_json(
        f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{SOL_USDC_POOL}/ohlcv/minute?aggregate=5&limit={limit + 12}",
        timeout=12,
    )
    sol_candles = (sol_ohlcv.get("data") or {}).get("attributes", {}).get("ohlcv_list") or []
    sol_by_ts = {int(c[0]): float(c[4]) for c in sol_candles if len(c) >= 5}

    # 2. Trending Solana pools
    tp = _fetch_json(
        "https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?page=1&include=base_token",
        timeout=12,
    )
    pools = (tp.get("data") or [])[:max_pools]

    pool_series = []
    all_timestamps = set()

    for p in pools:
        attr = p.get("attributes") or {}
        pool_addr = attr.get("address")
        if not pool_addr:
            continue
        rels = p.get("relationships") or {}
        base_id = ((rels.get("base_token") or {}).get("data") or {}).get("id", "")
        mint = base_id.replace("solana_", "") if base_id.startswith("solana_") else pool_addr
        name_raw = attr.get("name") or mint[:6]
        symbol = name_raw.split("/")[0].strip()

        liq = float(attr.get("reserve_in_usd") or 0)
        mcap = float(attr.get("fdv_usd") or attr.get("market_cap_usd") or 0)
        created_iso = attr.get("pool_created_at")
        created_ts = None
        if created_iso:
            try:
                created_ts = datetime.fromisoformat(created_iso.replace("Z", "+00:00")).timestamp()
            except Exception:
                created_ts = None

        tx_h1 = ((attr.get("transactions") or {}).get("h1")) or {}
        live_buys = int(tx_h1.get("buys") or 250)
        live_sells = int(tx_h1.get("sells") or 200)
        buy_share = live_buys / max(1, live_buys + live_sells)

        try:
            ohlcv = _fetch_json(
                f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool_addr}/ohlcv/minute?aggregate=5&limit={limit + 12}",
                timeout=10,
            )
            candles = (ohlcv.get("data") or {}).get("attributes", {}).get("ohlcv_list") or []
        except Exception:
            candles = []

        if len(candles) < 15:
            continue

        rc = fetch_rugcheck_flags(mint)
        by_ts = {}
        for c in candles:
            if len(c) >= 6:
                ts_bar = int(c[0])
                by_ts[ts_bar] = {
                    "open": float(c[1]),
                    "high": float(c[2]),
                    "low": float(c[3]),
                    "close": float(c[4]),
                    "vol": float(c[5]),
                }
                all_timestamps.add(ts_bar)

        pool_series.append({
            "mint": mint,
            "symbol": symbol,
            "name": name_raw,
            "liq": liq,
            "mcap": mcap,
            "created_ts": created_ts,
            "buy_share": buy_share,
            "rc": rc,
            "by_ts": by_ts,
        })
        time.sleep(0.15)  # polite rate limit

    sorted_ts = sorted(all_timestamps)
    if len(sorted_ts) > limit:
        sorted_ts = sorted_ts[-limit:]

    snapshots = []
    for ts_bar in sorted_ts:
        sol_now = sol_by_ts.get(ts_bar)
        sol_1h = sol_by_ts.get(ts_bar - 3600)
        sol_h1_pct = round(((sol_now - sol_1h) / sol_1h) * 100.0, 2) if (sol_now and sol_1h) else None

        cands = []
        prices = {"sol_h1_pct": sol_h1_pct}

        for ps in pool_series:
            bar = ps["by_ts"].get(ts_bar)
            if not bar or bar["close"] <= 0:
                continue
            prev_5m = ps["by_ts"].get(ts_bar - 300)
            prev_1h = ps["by_ts"].get(ts_bar - 3600)
            chg_m5 = round(((bar["close"] - prev_5m["close"]) / prev_5m["close"]) * 100.0, 2) if (prev_5m and prev_5m["close"] > 0) else 0.0
            chg_h1 = round(((bar["close"] - prev_1h["close"]) / prev_1h["close"]) * 100.0, 2) if (prev_1h and prev_1h["close"] > 0) else 0.0

            # Sum last 12 x 5m bars for 1h volume
            vol_1h = sum(
                (ps["by_ts"].get(ts_bar - k * 300) or {}).get("vol", 0.0)
                for k in range(12)
            )
            est_txns = max(40, int(vol_1h / 45.0)) if vol_1h > 0 else 0
            buys = int(est_txns * ps["buy_share"])
            sells = max(1, est_txns - buys)
            age_min = round((ts_bar - ps["created_ts"]) / 60.0, 2) if ps["created_ts"] else 180.0
            if age_min < 0:
                continue  # pool didn't exist yet at this historical bar

            rc = ps["rc"]
            cands.append({
                "mint": ps["mint"],
                "symbol": ps["symbol"],
                "name": ps["name"],
                "price_usd": bar["close"],
                "liquidity_usd": ps["liq"],
                "mcap_usd": ps["mcap"],
                "age_min": age_min,
                "price_change_m5_pct": chg_m5,
                "price_change_h1_pct": chg_h1,
                "holders": None,
                "top10_pct": rc.get("top10_pct"),
                "dev_pct": None,
                "bundler_pct": None,
                "insider_pct": None,
                "tax_pct": None,
                "is_honeypot": rc.get("is_honeypot"),
                "mint_revoked": rc.get("mint_revoked"),
                "freeze_revoked": rc.get("freeze_revoked"),
                "txns_h1_buys": buys,
                "txns_h1_sells": sells,
                "volume_1h_usd": round(vol_1h, 2),
                "source": "geckoterminal_5m",
            })
            prices[ps["mint"]] = {
                "price": bar["close"],
                "volume_1h_usd": round(vol_1h, 2),
                "txns_h1": buys + sells,
                "liquidity_usd": ps["liq"],
            }

        if cands:
            snapshots.append({
                "ts": ts_bar,
                "ts_iso": datetime.fromtimestamp(ts_bar, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                "sol_h1_pct": sol_h1_pct,
                "candidates": cands,
                "prices": prices,
            })

    payload = {
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "hours": hours,
        "pool_count": len(pool_series),
        "snapshots": snapshots,
    }
    with open(BT_CACHE_F, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    return payload


def load_backtest_cache():
    if not os.path.exists(BT_CACHE_F):
        return None
    try:
        with open(BT_CACHE_F, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def simulate_snapshots(snapshots: list, preset: str = "balanced", max_down_h1=None, start_ts=None, end_ts=None):
    """
    Replay a list of snapshots through engine.py in an isolated temporary directory.
    Returns step-by-step frames for visual playback.
    """
    filtered = []
    for s in snapshots:
        ts = float(s.get("ts") or 0)
        if start_ts is not None and ts < float(start_ts):
            continue
        if end_ts is not None and ts > float(end_ts):
            continue
        filtered.append(s)

    if not filtered:
        return {"ok": False, "error": "Tidak ada snapshot dalam rentang waktu yang dipilih.", "frames": []}

    import engine as eng

    orig_time_fn = time.time
    frames = []

    with tempfile.TemporaryDirectory() as tmp:
        # Prepare strategy.json in temp dir
        strat = {}
        preset_path = os.path.join(STRATEGIES_DIR, f"{preset}.json")
        if os.path.exists(preset_path):
            with open(preset_path, "r", encoding="utf-8") as pf:
                strat = json.load(pf)
        strat["name"] = preset
        if max_down_h1 is not None:
            strat["MAX_DOWN_H1"] = float(max_down_h1)

        strat_f = os.path.join(tmp, "strategy.json")
        state_f = os.path.join(tmp, "state.json")
        cand_f = os.path.join(tmp, "candidates.json")
        price_f = os.path.join(tmp, "prices.json")
        trades_f = os.path.join(tmp, "trades.jsonl")

        with open(strat_f, "w", encoding="utf-8") as sf:
            json.dump(strat, sf)

        try:
            for idx, snap in enumerate(filtered):
                sim_ts = float(snap["ts"])
                with open(cand_f, "w", encoding="utf-8") as cf:
                    json.dump(snap.get("candidates") or [], cf)
                with open(price_f, "w", encoding="utf-8") as pf:
                    json.dump(snap.get("prices") or {}, pf)

                # Patch time.time & engine paths, reload engine constants from temp strategy.json
                time.time = lambda t=sim_ts: t
                importlib.reload(eng)
                eng.BASE = tmp
                eng.STRATEGY_F = strat_f
                eng.STATE_F = state_f
                eng.CAND_F = cand_f
                eng.PRICE_F = price_f
                eng.TRADES_F = trades_f

                # Re-apply strategy overrides since BASE changed after reload
                eng.ACTIVE_STRATEGY = preset
                for k, v in strat.items():
                    if k != "name" and hasattr(eng, k):
                        setattr(eng, k, v)

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    eng.main()

                out_line = buf.getvalue().strip().splitlines()[-1]
                res = json.loads(out_line)

                state_now = {}
                if os.path.exists(state_f):
                    with open(state_f, "r", encoding="utf-8") as stf:
                        state_now = json.load(stf)

                pos_raw = state_now.get("positions") or {}
                positions = [{"mint": k, **v} for k, v in pos_raw.items()] if isinstance(pos_raw, dict) else []
                watch_mints = set((state_now.get("watch") or {}).keys())
                pos_mints = {p.get("mint") for p in positions}

                cands_vis = []
                for c in snap.get("candidates") or []:
                    m = c.get("mint")
                    cands_vis.append({
                        "mint": m,
                        "symbol": c.get("symbol"),
                        "liquidity_usd": c.get("liquidity_usd"),
                        "price_change_h1_pct": c.get("price_change_h1_pct"),
                        "volume_1h_usd": c.get("volume_1h_usd"),
                        "in_watch": m in watch_mints,
                        "in_pos": m in pos_mints,
                    })

                frames.append({
                    "idx": idx,
                    "ts": sim_ts,
                    "ts_iso": snap.get("ts_iso"),
                    "sol_h1_pct": snap.get("sol_h1_pct"),
                    "equity": res.get("equity", 100.0),
                    "cash": res.get("cash", 100.0),
                    "candidates_count": res.get("candidates", 0),
                    "passed": res.get("passed", 0),
                    "watch_count": len(watch_mints),
                    "positions": positions,
                    "fills": res.get("fills", []),
                    "candidates": cands_vis,
                })
        finally:
            time.time = orig_time_fn
            importlib.reload(eng)

    return {
        "ok": True,
        "preset": preset,
        "total_frames": len(frames),
        "start_iso": frames[0]["ts_iso"],
        "end_iso": frames[-1]["ts_iso"],
        "final_equity": frames[-1]["equity"],
        "frames": frames,
    }
