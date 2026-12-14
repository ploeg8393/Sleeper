import os
import json
import time
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from supabase import create_client, Client

SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://tatldntxseqyozogrggi.supabase.co")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "YOUR_SUPABASE_SECRET_KEY")

SLEEPER_BASE = "https://api.sleeper.app/v1"
DIRECTORY_FILE = "sleeper_league_directory.json"
MAX_LEAGUES_PUSH = 10000
SPACE_CHECK_INTERVAL = 250
MAX_WORKERS = 8
BATCH_SIZE = 500
MAX_WEEK = 18

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)

session = requests.Session()
adapter = requests.adapters.HTTPAdapter(pool_connections=MAX_WORKERS, pool_maxsize=MAX_WORKERS)
session.mount("https://", adapter)


def get_json(url):
    for attempt in range(3):
        try:
            resp = session.get(url, timeout=15)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 429:
                time.sleep(2.0 * (attempt + 1))
                continue
            return None
        except requests.RequestException:
            time.sleep(0.5 * (attempt + 1))
    return None


def chunked(items, size):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def check_database_capacity(max_rows_budget=500000):
    """Periodically checks row counts across core tables to warn or halt before storage limits are hit."""
    counts = {}
    total_rows = 0
    for table in ("leagues", "trades", "draft_picks"):
        try:
            res = supabase.table(table).select("*", count="exact").limit(1).execute()
            c = res.count if res.count is not None else 0
        except Exception as exc:
            raise RuntimeError(f"Database capacity check failed on '{table}': {exc}") from exc
        counts[table] = c
        total_rows += c

    usage_ratio = total_rows / max_rows_budget if max_rows_budget > 0 else 0.0
    print(
        f"[Capacity Check] rows: leagues={counts['leagues']}, trades={counts['trades']}, "
        f"draft_picks={counts['draft_picks']} (total={total_rows}/{max_rows_budget}, {usage_ratio:.1%})"
    )
    if usage_ratio >= 0.95:
        raise RuntimeError(
            f"Database capacity threshold reached ({total_rows}/{max_rows_budget} rows). "
            "Halting push to prevent out-of-space crash."
        )
    return counts


def upsert_with_capacity_guard(table_name, rows, conflict_col, max_rows_budget=500000):
    saved = 0
    for idx, batch in enumerate(chunked(rows, BATCH_SIZE), 1):
        if idx == 1 or (idx * BATCH_SIZE) % SPACE_CHECK_INTERVAL == 0:
            check_database_capacity(max_rows_budget=max_rows_budget)
        try:
            supabase.table(table_name).upsert(batch, on_conflict=conflict_col).execute()
            saved += len(batch)
        except Exception as exc:
            err_msg = str(exc).lower()
            if any(k in err_msg for k in ("space", "storage", "quota", "limit", "disk", "full")):
                raise RuntimeError(f"Database storage limit hit while writing '{table_name}': {exc}") from exc
            raise
    return saved


def fetch_league_trades(league_row):
    lid = league_row["league_id"]
    season = league_row.get("season")
    found_trades = []
    for week in range(1, MAX_WEEK + 1):
        txs = get_json(f"{SLEEPER_BASE}/league/{lid}/transactions/{week}") or []
        for tx in txs:
            if tx.get("type") == "trade" and tx.get("status") == "complete":
                created_ms = tx.get("created")
                created_iso = (
                    datetime.fromtimestamp(created_ms / 1000.0, tz=timezone.utc).isoformat()
                    if created_ms
                    else None
                )
                found_trades.append({
                    "transaction_id": tx["transaction_id"],
                    "league_id": lid,
                    "season": season,
                    "week": week,
                    "created_at": created_iso,
                    "creator_user_id": tx.get("creator"),
                    "roster_ids": tx.get("roster_ids") or [],
                    "adds": tx.get("adds") or {},
                    "drops": tx.get("drops") or {},
                    "draft_picks": tx.get("draft_picks") or [],
                    "waiver_budget": tx.get("waiver_budget") or [],
                })
    return lid, found_trades


def fetch_league_draft_picks(league_row):
    lid = league_row["league_id"]
    season = league_row.get("season")
    drafts = get_json(f"{SLEEPER_BASE}/league/{lid}/drafts") or []
    pick_rows = []
    for d in drafts:
        draft_id = d.get("draft_id")
        if not draft_id or d.get("status") != "complete":
            continue
        picks = get_json(f"{SLEEPER_BASE}/draft/{draft_id}/picks") or []
        for p in picks:
            pick_rows.append({
                "draft_id": draft_id,
                "pick_no": p["pick_no"],
                "league_id": lid,
                "season": season,
                "round": p.get("round"),
                "roster_id": p.get("roster_id"),
                "picked_by": p.get("picked_by"),
                "player_id": p.get("player_id"),
                "metadata": p.get("metadata") or {},
            })
    return lid, pick_rows


def main():
    check_database_capacity()
    with open(DIRECTORY_FILE, "r", encoding="utf-8") as f:
        directory = json.load(f)

    raw_leagues = [
        lg for lg in directory.get("leagues", [])
        if lg.get("league_id") and lg.get("status") != "unavailable"
    ]
    capped_leagues = raw_leagues[:MAX_LEAGUES_PUSH]
    print(f"Capping league push to {len(capped_leagues)} of {len(raw_leagues)} discovered leagues.")

    league_rows = [
        {
            "league_id": lg["league_id"],
            "season": lg.get("season"),
            "name": lg.get("name"),
            "total_rosters": lg.get("total_rosters"),
            "status": lg.get("status"),
            "previous_league_id": lg.get("previous_league_id"),
            "discovered_via_user_id": lg.get("discovered_via_user_id"),
        }
        for lg in capped_leagues
    ]

    upsert_with_capacity_guard("leagues", league_rows, "league_id")

    trade_buffer = []
    trades_saved = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(fetch_league_trades, row) for row in league_rows]
        for idx, fut in enumerate(as_completed(futures), 1):
            _, trades = fut.result()
            trade_buffer.extend(trades)
            if len(trade_buffer) >= BATCH_SIZE:
                trades_saved += upsert_with_capacity_guard("trades", trade_buffer, "transaction_id")
                trade_buffer.clear()
            if idx % 500 == 0:
                print(f"Trades progress: {idx}/{len(league_rows)} leagues ({trades_saved} trades saved)")
    if trade_buffer:
        trades_saved += upsert_with_capacity_guard("trades", trade_buffer, "transaction_id")

    pick_buffer = []
    picks_saved = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(fetch_league_draft_picks, row) for row in league_rows]
        for idx, fut in enumerate(as_completed(futures), 1):
            _, picks = fut.result()
            pick_buffer.extend(picks)
            if len(pick_buffer) >= BATCH_SIZE:
                picks_saved += upsert_with_capacity_guard("draft_picks", pick_buffer, "draft_id,pick_no")
                pick_buffer.clear()
            if idx % 500 == 0:
                print(f"Drafts progress: {idx}/{len(league_rows)} leagues ({picks_saved} picks saved)")
    if pick_buffer:
        picks_saved += upsert_with_capacity_guard("draft_picks", pick_buffer, "draft_id,pick_no")

    print(f"Completed push: {len(league_rows)} leagues, {trades_saved} trades, {picks_saved} draft picks.")


if __name__ == "__main__":
    main()
