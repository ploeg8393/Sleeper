import json
import csv
import os
import time
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

BASE_URL = "https://api.sleeper.app/v1"

# Seed with known League IDs (and/or known Sleeper usernames)
SEED_LEAGUE_IDS = [
    "1389754082821947392",
    "1048341695713574912",
]
SEED_USERNAMES = []  # Optional: add Sleeper usernames here to expand your starting graph

SEASON = "2026"
MAX_HOPS = 3          # 2-3 hops quickly explodes into thousands of leagues
MAX_WORKERS = 8       # Concurrent threads (stays comfortably under Sleeper's ~1,000 req/min limit)
TRACE_HISTORY = True  # Set False if you only want 2026 root league IDs even faster
CHECKPOINT_FILE = "sleeper_spider_checkpoint.json"
JSON_OUTPUT_FILE = "sleeper_league_directory.json"
CSV_OUTPUT_FILE = "sleeper_league_directory.csv"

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
                # Rate-limited: pause briefly before retrying
                time.sleep(2.0 * (attempt + 1))
                continue
            return None
        except requests.RequestException:
            time.sleep(0.5 * (attempt + 1))
    return None


def fetch_league_rosters(league_id):
    rosters = get_json(f"{BASE_URL}/league/{league_id}/rosters") or []
    owners = {r["owner_id"] for r in rosters if r.get("owner_id")}
    return league_id, owners


def fetch_user_leagues(user_id):
    leagues = get_json(f"{BASE_URL}/user/{user_id}/leagues/nfl/{SEASON}") or []
    return user_id, leagues


def fetch_single_league(league_id):
    return league_id, get_json(f"{BASE_URL}/league/{league_id}")


def save_checkpoint(state):
    tmp_file = CHECKPOINT_FILE + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp_file, CHECKPOINT_FILE)


def load_checkpoint():
    if os.path.exists(CHECKPOINT_FILE):
        with open(CHECKPOINT_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return None


def export_outputs(state):
    leagues = state["leagues"]
    sorted_leagues = sorted(
        leagues.values(),
        key=lambda x: (x.get("hop_discovered", 99), x.get("season") or "", x.get("league_id") or ""),
    )

    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "seed_season": SEASON,
        "max_hops": MAX_HOPS,
        "summary": {
            "total_unique_leagues": len(sorted_leagues),
            "total_unique_managers": len(state["visited_users"]),
            "completed_hops": state["completed_hops"],
        },
        "manager_ids": sorted(state["visited_users"]),
        "leagues": sorted_leagues,
    }

    with open(JSON_OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)

    with open(CSV_OUTPUT_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "league_id",
                "season",
                "name",
                "total_rosters",
                "status",
                "previous_league_id",
                "hop_discovered",
                "is_historical_link",
                "discovered_via_user_id",
            ],
        )
        writer.writeheader()
        for lg in sorted_leagues:
            writer.writerow({
                "league_id": lg.get("league_id"),
                "season": lg.get("season"),
                "name": lg.get("name"),
                "total_rosters": lg.get("total_rosters"),
                "status": lg.get("status"),
                "previous_league_id": lg.get("previous_league_id"),
                "hop_discovered": lg.get("hop_discovered"),
                "is_historical_link": lg.get("is_historical_link", False),
                "discovered_via_user_id": lg.get("discovered_via_user_id"),
            })


def main():
    saved = load_checkpoint()
    if saved:
        print(
            f"Resuming from checkpoint: {len(saved['leagues'])} leagues, "
            f"{len(saved['visited_users'])} managers, completed hops: {saved['completed_hops']}"
        )
        state = {
            "completed_hops": saved["completed_hops"],
            "visited_leagues": set(saved["visited_leagues"]),
            "visited_users": set(saved["visited_users"]),
            "frontier_leagues": list(saved["frontier_leagues"]),
            "leagues": saved["leagues"],
        }
    else:
        state = {
            "completed_hops": 0,
            "visited_leagues": set(),
            "visited_users": set(),
            "frontier_leagues": list(SEED_LEAGUE_IDS),
            "leagues": {},
        }

        # Resolve any optional seed usernames into starting user_ids
        for uname in SEED_USERNAMES:
            u = get_json(f"{BASE_URL}/user/{uname}")
            if u and u.get("user_id"):
                uid = u["user_id"]
                if uid not in state["visited_users"]:
                    state["visited_users"].add(uid)
                    _, u_leagues = fetch_user_leagues(uid)
                    for lg in u_leagues:
                        lid = lg.get("league_id")
                        if lid and lid not in state["leagues"]:
                            state["leagues"][lid] = {
                                "league_id": lid,
                                "season": lg.get("season"),
                                "name": lg.get("name"),
                                "total_rosters": lg.get("total_rosters"),
                                "status": lg.get("status"),
                                "previous_league_id": lg.get("previous_league_id") if lg.get("previous_league_id") != "0" else None,
                                "hop_discovered": 0,
                                "is_historical_link": False,
                                "discovered_via_user_id": uid,
                            }
                            state["frontier_leagues"].append(lid)

        # Fetch metadata for seed leagues if not already populated
        missing_seeds = [lid for lid in state["frontier_leagues"] if lid not in state["leagues"]]
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            for lid, lg in pool.map(fetch_single_league, missing_seeds):
                if lg:
                    prev_id = lg.get("previous_league_id")
                    state["leagues"][lid] = {
                        "league_id": lg.get("league_id") or lid,
                        "season": lg.get("season"),
                        "name": lg.get("name"),
                        "total_rosters": lg.get("total_rosters"),
                        "status": lg.get("status"),
                        "previous_league_id": prev_id if prev_id != "0" else None,
                        "hop_discovered": 0,
                        "is_historical_link": False,
                        "discovered_via_user_id": "seed",
                    }

    # Multi-hop breadth-first graph expansion: Leagues -> Rosters (Managers) -> Manager Leagues
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for hop in range(state["completed_hops"] + 1, MAX_HOPS + 1):
            leagues_to_scan = [
                lid for lid in state["frontier_leagues"] if lid not in state["visited_leagues"]
            ]
            if not leagues_to_scan:
                print("No unvisited leagues remaining in frontier.")
                break

            print(f"Hop {hop}/{MAX_HOPS}: scanning rosters across {len(leagues_to_scan)} leagues...")
            new_users = set()

            futures = [pool.submit(fetch_league_rosters, lid) for lid in leagues_to_scan]
            for fut in as_completed(futures):
                lid, owners = fut.result()
                state["visited_leagues"].add(lid)
                for uid in owners:
                    if uid not in state["visited_users"]:
                        state["visited_users"].add(uid)
                        new_users.add(uid)

            print(f"  -> Found {len(new_users)} new managers. Fetching their {SEASON} leagues...")
            next_frontier = []

            user_futures = [pool.submit(fetch_user_leagues, uid) for uid in new_users]
            for fut in as_completed(user_futures):
                uid, u_leagues = fut.result()
                for lg in u_leagues:
                    lid = lg.get("league_id")
                    if lid and lid not in state["leagues"]:
                        prev_id = lg.get("previous_league_id")
                        state["leagues"][lid] = {
                            "league_id": lid,
                            "season": lg.get("season"),
                            "name": lg.get("name"),
                            "total_rosters": lg.get("total_rosters"),
                            "status": lg.get("status"),
                            "previous_league_id": prev_id if prev_id != "0" else None,
                            "hop_discovered": hop,
                            "is_historical_link": False,
                            "discovered_via_user_id": uid,
                        }
                        next_frontier.append(lid)

            state["frontier_leagues"] = next_frontier
            state["completed_hops"] = hop

            save_checkpoint({
                "completed_hops": state["completed_hops"],
                "visited_leagues": list(state["visited_leagues"]),
                "visited_users": list(state["visited_users"]),
                "frontier_leagues": state["frontier_leagues"],
                "leagues": state["leagues"],
            })
            export_outputs(state)
            print(
                f"  -> Checkpoint saved after Hop {hop}: "
                f"{len(state['leagues'])} total leagues, {len(state['visited_users'])} managers."
            )

        # Optional: Walk previous_league_id chains in parallel waves to grab all prior seasons
        if TRACE_HISTORY:
            wave = 1
            while True:
                prev_ids_to_fetch = list({
                    lg["previous_league_id"]
                    for lg in state["leagues"].values()
                    if lg.get("previous_league_id")
                    and lg["previous_league_id"] != "0"
                    and lg["previous_league_id"] not in state["leagues"]
                })
                if not prev_ids_to_fetch:
                    break

                print(f"History wave {wave}: fetching {len(prev_ids_to_fetch)} prior-season league IDs...")
                hist_futures = [pool.submit(fetch_single_league, pid) for pid in prev_ids_to_fetch]
                for fut in as_completed(hist_futures):
                    pid, lg = fut.result()
                    if lg:
                        next_prev = lg.get("previous_league_id")
                        state["leagues"][pid] = {
                            "league_id": lg.get("league_id") or pid,
                            "season": lg.get("season"),
                            "name": lg.get("name"),
                            "total_rosters": lg.get("total_rosters"),
                            "status": lg.get("status"),
                            "previous_league_id": next_prev if next_prev != "0" else None,
                            "hop_discovered": -1,
                            "is_historical_link": True,
                            "discovered_via_user_id": "previous_league_id",
                        }
                    else:
                        # Mark missing/deleted prior league so we don't retry it infinitely
                        state["leagues"][pid] = {
                            "league_id": pid,
                            "season": None,
                            "name": "UNAVAILABLE",
                            "total_rosters": None,
                            "status": "unavailable",
                            "previous_league_id": None,
                            "hop_discovered": -1,
                            "is_historical_link": True,
                            "discovered_via_user_id": "previous_league_id",
                        }
                wave += 1

            save_checkpoint({
                "completed_hops": state["completed_hops"],
                "visited_leagues": list(state["visited_leagues"]),
                "visited_users": list(state["visited_users"]),
                "frontier_leagues": state["frontier_leagues"],
                "leagues": state["leagues"],
            })
            export_outputs(state)

    print(
        f"Finished! Collected {len(state['leagues'])} unique league IDs "
        f"across {len(state['visited_users'])} managers."
    )


if __name__ == "__main__":
    main()
