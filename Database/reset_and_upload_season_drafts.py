import json
import os
import threading
import time
from datetime import datetime, timezone
import traceback
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor, as_completed
from tkinter import ttk, filedialog, messagebox
import requests

SLEEPER_BASE = "https://api.sleeper.app/v1"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DIRECTORY_FILE = os.path.join(SCRIPT_DIR, "sleeper_league_directory.json")
DEFAULT_SUPABASE_URL = "https://tatldntxseqyozogrggi.supabase.co"

ALLOWED_LEAGUE_COLS = (
    "league_id",
    "season",
    "name",
    "total_rosters",
    "status",
    "previous_league_id",
    "discovered_via_user_id",
)


def coerce_int_or_none(val):
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    s = str(val).strip()
    if not s:
        return None
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return None


def coerce_str_or_none(val):
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


class PostgRESTClient:
    """Lightweight HTTP/1.1 Supabase PostgREST client over requests.

    Avoids supabase-py/httpx HTTP/2 stream reset errors (e.g. bare stream-id
    exceptions like `ERROR: 1`), uses `Prefer: return=minimal` to avoid
    statement timeouts from returning huge payloads, and retries transient
    network/5xx/429 failures with clear HTTP status + body diagnostics.
    """

    def __init__(self, base_url, service_key, stop_event, log_fn):
        self.base_url = base_url.strip().rstrip("/")
        if not self.base_url.startswith(("http://", "https://")):
            raise ValueError("Supabase URL must start with https:// (or http://).")
        self.rest_url = f"{self.base_url}/rest/v1"
        self.service_key = service_key.strip()
        self.stop_event = stop_event
        self.log = log_fn
        self.session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.base_headers = {
            "apikey": self.service_key,
            "Authorization": f"Bearer {self.service_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass

    def _request(self, method, path, params=None, json_body=None, extra_headers=None, timeout=30, max_attempts=4):
        url = f"{self.rest_url}/{path.lstrip('/')}"
        headers = dict(self.base_headers)
        if extra_headers:
            headers.update(extra_headers)

        last_err = None
        for attempt in range(1, max_attempts + 1):
            if self.stop_event.is_set():
                raise RuntimeError("Stopped by user.")
            try:
                resp = self.session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=timeout,
                )
                if 200 <= resp.status_code < 300:
                    if resp.status_code == 204 or not resp.content:
                        return None
                    try:
                        return resp.json()
                    except ValueError:
                        return None

                body_preview = (resp.text or "").strip()[:400]
                # Retry transient rate-limit or gateway/server errors
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts:
                    wait_s = min(15.0, 1.5 * (2 ** (attempt - 1)))
                    self.log(
                        f"Supabase HTTP {resp.status_code} on {method} {path} "
                        f"(attempt {attempt}/{max_attempts}) -> retrying in {wait_s:.1f}s: {body_preview}"
                    )
                    self.stop_event.wait(wait_s)
                    continue

                raise RuntimeError(f"Supabase HTTP {resp.status_code} on {method} {path}: {body_preview}")
            except requests.RequestException as exc:
                last_err = exc
                if attempt < max_attempts:
                    wait_s = min(12.0, 1.5 * attempt)
                    self.log(
                        f"Supabase network error on {method} {path} ({type(exc).__name__}, "
                        f"attempt {attempt}/{max_attempts}) -> retrying in {wait_s:.1f}s"
                    )
                    self.stop_event.wait(wait_s)
                    continue
                raise RuntimeError(
                    f"Supabase network failure on {method} {path} after {max_attempts} attempts: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc

        if last_err:
            raise last_err
        return None

    def select_column(self, table, col, limit=1000):
        data = self._request(
            "GET",
            table,
            params={"select": col, "limit": str(limit)},
            timeout=30,
        )
        return data if isinstance(data, list) else []

    def delete_in(self, table, col, ids):
        # PostgREST `in.(...)` filter; quote values safely to avoid URL issues
        joined = ",".join(f'"{str(v).replace(chr(34), "")}"' for v in ids)
        self._request(
            "DELETE",
            table,
            params={col: f"in.({joined})"},
            extra_headers={"Prefer": "return=minimal"},
            timeout=45,
        )

    def upsert(self, table, rows, on_conflict):
        if not rows:
            return
        self._request(
            "POST",
            table,
            params={"on_conflict": on_conflict},
            json_body=rows,
            extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
            timeout=45,
        )


class DraftSeasonResetGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("Sleeper Supabase Season Draft & Trade Reset / Uploader")
        self.root.geometry("960x660")

        # Stopped at launch
        self.running = False
        self.closing = False
        self.stop_event = threading.Event()
        self.worker_thread = None
        self._thread_local = threading.local()

        self._build_ui()
        self._auto_detect_directory()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _get_sleeper_session(self):
        sess = getattr(self._thread_local, "sleeper_session", None)
        if sess is None:
            sess = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=4)
            sess.mount("https://", adapter)
            self._thread_local.sleeper_session = sess
        return sess

    def _build_ui(self):
        cfg = ttk.LabelFrame(self.root, text="Supabase Connection & Season Draft Filter", padding=10)
        cfg.pack(fill="x", padx=10, pady=(10, 6))

        # Row 0: Supabase URL & Secret Key
        ttk.Label(cfg, text="Supabase URL:").grid(row=0, column=0, sticky="w")
        self.url_var = tk.StringVar(value=os.environ.get("SUPABASE_URL", DEFAULT_SUPABASE_URL))
        ttk.Entry(cfg, textvariable=self.url_var, width=42).grid(row=0, column=1, padx=4, sticky="w")

        ttk.Label(cfg, text="Secret Key:").grid(row=0, column=2, sticky="e", padx=(10, 2))
        self.key_var = tk.StringVar(value=os.environ.get("SUPABASE_SERVICE_KEY", ""))
        ttk.Entry(cfg, textvariable=self.key_var, width=32, show="*").grid(row=0, column=3, padx=4, sticky="w")

        # Row 1: Directory JSON
        ttk.Label(cfg, text="Directory JSON:").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.dir_var = tk.StringVar(value=os.path.abspath(DEFAULT_DIRECTORY_FILE))
        ttk.Entry(cfg, textvariable=self.dir_var, width=42).grid(row=1, column=1, padx=4, pady=(8, 0), sticky="w")
        ttk.Button(cfg, text="Browse", command=self._browse_dir).grid(row=1, column=2, padx=4, pady=(8, 0), sticky="w")

        # Row 2: Target Season, Max Leagues, Threads, Options
        sub = ttk.Frame(cfg)
        sub.grid(row=2, column=0, columnspan=4, sticky="w", pady=(10, 0))

        ttk.Label(sub, text="Target Season:").pack(side="left")
        self.season_var = tk.StringVar(value="2026")
        ttk.Entry(sub, textvariable=self.season_var, width=8).pack(side="left", padx=(4, 14))

        ttk.Label(sub, text="Max Leagues to Scan:").pack(side="left")
        self.max_leagues_var = tk.StringVar(value="2000")
        ttk.Entry(sub, textvariable=self.max_leagues_var, width=8).pack(side="left", padx=(4, 14))

        ttk.Label(sub, text="Threads:").pack(side="left")
        self.workers_var = tk.StringVar(value="8")
        ttk.Entry(sub, textvariable=self.workers_var, width=5).pack(side="left", padx=(4, 16))

        ttk.Label(sub, text="Max Week:").pack(side="left")
        self.max_week_var = tk.StringVar(value="18")
        ttk.Entry(sub, textvariable=self.max_week_var, width=4).pack(side="left", padx=(4, 14))

        self.wipe_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            sub,
            text="Wipe existing rows first",
            variable=self.wipe_var,
        ).pack(side="left")

        sub2 = ttk.Frame(cfg)
        sub2.grid(row=3, column=0, columnspan=4, sticky="w", pady=(8, 0))

        self.include_drafts_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            sub2,
            text="Upload Draft Picks",
            variable=self.include_drafts_var,
        ).pack(side="left", padx=(0, 14))

        self.include_trades_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            sub2,
            text="Upload Trades (Weeks 1..Max Week)",
            variable=self.include_trades_var,
        ).pack(side="left", padx=(0, 14))

        self.completed_only_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            sub2,
            text="Completed drafts only",
            variable=self.completed_only_var,
        ).pack(side="left")

        # Row 3: Action buttons & status
        ctrl = ttk.Frame(self.root)
        ctrl.pack(fill="x", padx=10, pady=4)

        self.start_btn = ttk.Button(ctrl, text="Start Reset & Upload", command=self.start_job)
        self.start_btn.pack(side="left", padx=(0, 6))

        self.stop_btn = ttk.Button(ctrl, text="Stop", command=self.stop_job, state="disabled")
        self.stop_btn.pack(side="left", padx=(0, 14))

        self.status_var = tk.StringVar(value="State: STOPPED at launch (direct HTTP/1.1 PostgREST mode)")
        ttk.Label(ctrl, textvariable=self.status_var, font=("Segoe UI", 10, "bold")).pack(side="left")

        # Output Log Box
        log_box = ttk.LabelFrame(self.root, text="Live Execution & Error Log", padding=6)
        log_box.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        self.log_text = tk.Text(log_box, height=22, state="disabled")
        self.log_text.pack(fill="both", expand=True)

    def _safe_ui(self, fn):
        if self.closing:
            return
        try:
            self.root.after(0, fn)
        except tk.TclError:
            pass

    def _log(self, msg):
        ts = time.strftime("%H:%M:%S")

        def _append():
            if self.closing:
                return
            self.log_text.configure(state="normal")
            self.log_text.insert("end", f"[{ts}] {msg}\n")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")

        self._safe_ui(_append)

    def _on_close(self):
        self.closing = True
        self.stop_event.set()
        self.root.destroy()

    def _auto_detect_directory(self):
        search_dirs = [
            SCRIPT_DIR,
            os.getcwd(),
            os.path.join(os.path.expanduser("~"), "Documents", "Matts_Code", "Sleeper"),
        ]
        for folder in search_dirs:
            cand = os.path.join(folder, "sleeper_league_directory.json")
            if os.path.exists(cand):
                self.dir_var.set(os.path.abspath(cand))
                self._log(f"Auto-loaded directory file: {self.dir_var.get()}")
                return
        self._log("sleeper_league_directory.json not found automatically; click Browse to select it.")

    def _browse_dir(self):
        path = filedialog.askopenfilename(
            title="Select sleeper_league_directory.json",
            initialdir=os.path.dirname(self.dir_var.get()) or SCRIPT_DIR,
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if path:
            self.dir_var.set(path)
            self._log(f"Selected directory file: {path}")

    def start_job(self):
        if self.running:
            return

        sb_url = self.url_var.get().strip().rstrip("/")
        sb_key = self.key_var.get().strip()
        dir_path = self.dir_var.get().strip()
        target_season = self.season_var.get().strip()

        if not sb_url or not sb_key:
            messagebox.showerror("Missing Credentials", "Enter both your Supabase URL and Secret (service_role) key.")
            return
        if not sb_url.startswith(("http://", "https://")):
            messagebox.showerror("Invalid URL", "Supabase URL must start with https://")
            return
        if not os.path.exists(dir_path):
            messagebox.showerror("File Not Found", f"Cannot find directory file:\n{dir_path}")
            return
        if not target_season.isdigit() or len(target_season) != 4:
            messagebox.showerror("Invalid Season", "Enter a 4-digit Target Season year (e.g. 2026).")
            return

        include_drafts = self.include_drafts_var.get()
        include_trades = self.include_trades_var.get()
        if not include_drafts and not include_trades:
            messagebox.showerror("Nothing Selected", "Select at least one of 'Upload Draft Picks' or 'Upload Trades'.")
            return

        try:
            max_leagues = max(1, int(self.max_leagues_var.get()))
            workers = max(1, min(16, int(self.workers_var.get())))
            max_week = max(1, min(18, int(self.max_week_var.get())))
        except ValueError:
            messagebox.showerror("Invalid Number", "Max Leagues, Threads, and Max Week must be whole numbers.")
            return

        if self.wipe_var.get():
            if not messagebox.askyesno(
                "Confirm Database Wipe",
                "This will DELETE all existing rows in 'draft_picks', 'trades', and 'leagues' before uploading.\n\nContinue?",
            ):
                return

        self.running = True
        self.stop_event.clear()
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.status_var.set("State: RUNNING")

        self.worker_thread = threading.Thread(
            target=self._run_worker,
            args=(
                sb_url,
                sb_key,
                dir_path,
                target_season,
                max_leagues,
                workers,
                self.wipe_var.get(),
                self.completed_only_var.get(),
                include_drafts,
                include_trades,
                max_week,
            ),
            daemon=True,
        )
        self.worker_thread.start()

    def stop_job(self):
        if not self.running:
            return
        self.stop_event.set()
        self._log("Stop requested; cancelling pending leagues and finishing active calls...")

    def _get_json(self, url):
        sess = self._get_sleeper_session()
        short_url = url.replace(SLEEPER_BASE, "")
        for attempt in range(1, 4):
            if self.stop_event.is_set():
                return None
            try:
                resp = sess.get(url, timeout=15)
                if resp.status_code == 200:
                    try:
                        return resp.json()
                    except ValueError:
                        return None
                if resp.status_code == 429:
                    retry_after = resp.headers.get("Retry-After")
                    try:
                        wait_s = max(float(retry_after), 2.0 * attempt) if retry_after else (2.0 * attempt)
                    except (TypeError, ValueError):
                        wait_s = 2.0 * attempt
                    self._log(f"Sleeper 429 rate limit on {short_url} (attempt {attempt}/3) -> backing off {wait_s:.1f}s")
                    self.stop_event.wait(wait_s)
                    continue
                if resp.status_code in (500, 502, 503, 504) and attempt < 3:
                    self.stop_event.wait(1.0 * attempt)
                    continue
                return None
            except requests.RequestException:
                self.stop_event.wait(0.5 * attempt)
        return None

    def _chunked(self, items, size):
        for i in range(0, len(items), size):
            yield items[i : i + size]

    def _make_clean_league_row(self, lid, item, target_season):
        if isinstance(item, dict):
            season = coerce_str_or_none(item.get("season")) or target_season
            return {
                "league_id": lid,
                "season": season,
                "name": coerce_str_or_none(item.get("name")),
                "total_rosters": coerce_int_or_none(item.get("total_rosters")),
                "status": coerce_str_or_none(item.get("status")),
                "previous_league_id": coerce_str_or_none(item.get("previous_league_id")),
                "discovered_via_user_id": coerce_str_or_none(item.get("discovered_via_user_id")),
            }
        return {
            "league_id": lid,
            "season": target_season,
            "name": None,
            "total_rosters": None,
            "status": None,
            "previous_league_id": None,
            "discovered_via_user_id": None,
        }

    def _load_candidates(self, path, target_season, max_count):
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)

        entries = []
        if isinstance(doc, dict):
            if isinstance(doc.get("leagues"), list):
                entries = doc["leagues"]
            elif isinstance(doc.get("league_ids"), list):
                entries = doc["league_ids"]
        elif isinstance(doc, list):
            entries = doc

        filtered = []
        seen = set()

        for item in entries:
            if isinstance(item, dict):
                lid = coerce_str_or_none(item.get("league_id"))
                season = coerce_str_or_none(item.get("season"))
                status = coerce_str_or_none(item.get("status"))
                if not lid or lid in seen or status == "unavailable":
                    continue
                if season and season != target_season:
                    continue
                seen.add(lid)
                filtered.append(self._make_clean_league_row(lid, item, target_season))
            elif isinstance(item, (str, int)):
                lid = str(item).strip()
                if lid and lid not in seen:
                    seen.add(lid)
                    filtered.append(self._make_clean_league_row(lid, None, target_season))

            if len(filtered) >= max_count:
                break

        return filtered

    def _fetch_league_season_data(self, league_row, target_season, completed_only, include_drafts, include_trades, max_week):
        lid = league_row["league_id"]
        pick_rows = []
        trade_rows = []
        matched = False

        if include_drafts and not self.stop_event.is_set():
            drafts = self._get_json(f"{SLEEPER_BASE}/league/{lid}/drafts")
            if isinstance(drafts, list):
                for d in drafts:
                    if self.stop_event.is_set():
                        break
                    if not isinstance(d, dict):
                        continue
                    if str(d.get("season") or "").strip() != target_season:
                        continue
                    if completed_only and d.get("status") != "complete":
                        continue
                    draft_id = coerce_str_or_none(d.get("draft_id"))
                    if not draft_id:
                        continue

                    picks = self._get_json(f"{SLEEPER_BASE}/draft/{draft_id}/picks")
                    if not isinstance(picks, list):
                        continue

                    for p in picks:
                        if not isinstance(p, dict):
                            continue
                        pick_no = coerce_int_or_none(p.get("pick_no"))
                        if pick_no is None:
                            continue
                        matched = True
                        meta = p.get("metadata")
                        pick_rows.append({
                            "draft_id": draft_id,
                            "pick_no": pick_no,
                            "league_id": lid,
                            "season": target_season,
                            "round": coerce_int_or_none(p.get("round")),
                            "roster_id": coerce_int_or_none(p.get("roster_id")),
                            "picked_by": coerce_str_or_none(p.get("picked_by")),
                            "player_id": coerce_str_or_none(p.get("player_id")),
                            "metadata": meta if isinstance(meta, dict) else {},
                        })

        if include_trades and not self.stop_event.is_set():
            for wk in range(1, max_week + 1):
                if self.stop_event.is_set():
                    break
                txs = self._get_json(f"{SLEEPER_BASE}/league/{lid}/transactions/{wk}")
                if not isinstance(txs, list):
                    continue
                for tx in txs:
                    if not isinstance(tx, dict):
                        continue
                    if tx.get("type") != "trade" or tx.get("status") != "complete":
                        continue
                    tx_id = coerce_str_or_none(tx.get("transaction_id"))
                    if not tx_id:
                        continue
                    created_ms = coerce_int_or_none(tx.get("created"))
                    created_iso = (
                        datetime.fromtimestamp(created_ms / 1000.0, tz=timezone.utc).isoformat()
                        if created_ms is not None
                        else None
                    )
                    matched = True
                    trade_rows.append({
                        "transaction_id": tx_id,
                        "league_id": lid,
                        "season": target_season,
                        "week": wk,
                        "created_at": created_iso,
                        "creator_user_id": coerce_str_or_none(tx.get("creator")),
                        "roster_ids": tx.get("roster_ids") if isinstance(tx.get("roster_ids"), list) else [],
                        "adds": tx.get("adds") if isinstance(tx.get("adds"), dict) else {},
                        "drops": tx.get("drops") if isinstance(tx.get("drops"), dict) else {},
                        "draft_picks": tx.get("draft_picks") if isinstance(tx.get("draft_picks"), list) else [],
                        "waiver_budget": tx.get("waiver_budget") if isinstance(tx.get("waiver_budget"), list) else [],
                    })

        return (league_row if matched else None), pick_rows, trade_rows

    def _wipe_table_chunked(self, sb, table, pk_col, initial_chunk):
        """Deletes all rows from `table` in deduplicated primary-key chunks
        to avoid both URL length errors (414) and statement timeouts (57014)."""
        chunk_size = initial_chunk
        keys_deleted = 0
        rounds = 0

        while not self.stop_event.is_set():
            batch = sb.select_column(table, pk_col, limit=1000)
            if not batch:
                break
            unique_ids = list(dict.fromkeys(
                str(r[pk_col]) for r in batch if isinstance(r, dict) and r.get(pk_col) is not None
            ))
            if not unique_ids:
                break

            target_ids = unique_ids[:chunk_size]
            try:
                sb.delete_in(table, pk_col, target_ids)
                keys_deleted += len(target_ids)
                rounds += 1
                if rounds % 10 == 0:
                    self._log(f"Wiping '{table}': {keys_deleted} {pk_col} keys cleared so far...")
            except Exception as exc:
                if "57014" in str(exc) and chunk_size > 10:
                    chunk_size = max(10, chunk_size // 2)
                    self._log(f"Statement timeout on '{table}'; stepping delete chunk down to {chunk_size} keys...")
                    continue
                raise

        self._log(f"Cleared table '{table}' ({keys_deleted} unique {pk_col} keys removed).")

    def _flush_data_with_parents(self, sb, pending_leagues, pick_buffer, trade_buffer, uploaded_league_ids):
        if not pick_buffer and not trade_buffer:
            return 0, 0

        # Deduplicate picks on composite PK (draft_id, pick_no) and trades on transaction_id
        dedup_picks = {}
        for row in pick_buffer:
            dedup_picks[(row["draft_id"], row["pick_no"])] = row
        clean_picks = list(dedup_picks.values())

        dedup_trades = {}
        for row in trade_buffer:
            dedup_trades[row["transaction_id"]] = row
        clean_trades = list(dedup_trades.values())

        # Upsert parent league rows FIRST for any league_id referenced in picks or trades
        needed_lids = (
            {row["league_id"] for row in clean_picks}
            | {row["league_id"] for row in clean_trades}
        ) - uploaded_league_ids
        parent_rows = [pending_leagues[lid] for lid in needed_lids if lid in pending_leagues]
        if parent_rows:
            for l_batch in self._chunked(parent_rows, 250):
                sb.upsert("leagues", l_batch, on_conflict="league_id")
                for row in l_batch:
                    uploaded_league_ids.add(row["league_id"])

        picks_saved = 0
        for p_batch in self._chunked(clean_picks, 500):
            sb.upsert("draft_picks", p_batch, on_conflict="draft_id,pick_no")
            picks_saved += len(p_batch)

        trades_saved = 0
        for t_batch in self._chunked(clean_trades, 500):
            sb.upsert("trades", t_batch, on_conflict="transaction_id")
            trades_saved += len(t_batch)

        pick_buffer.clear()
        trade_buffer.clear()
        return picks_saved, trades_saved

    def _run_worker(
        self, sb_url, sb_key, dir_path, target_season, max_leagues, workers,
        do_wipe, completed_only, include_drafts, include_trades, max_week
    ):
        sb = None
        try:
            sb = PostgRESTClient(sb_url, sb_key, self.stop_event, self._log)

            # Quick auth & connectivity pre-flight check before doing heavy work
            self._log("Verifying Supabase connection and credentials...")
            sb.select_column("leagues", "league_id", limit=1)
            self._log("Supabase connection verified.")

            if do_wipe:
                self._log("Wiping existing rows in safe deduplicated chunks...")
                self._wipe_table_chunked(sb, "draft_picks", "draft_id", initial_chunk=50)
                self._wipe_table_chunked(sb, "trades", "transaction_id", initial_chunk=200)
                self._wipe_table_chunked(sb, "leagues", "league_id", initial_chunk=200)

            candidates = self._load_candidates(dir_path, target_season, max_leagues)
            self._log(f"Loaded {len(candidates)} candidate leagues matching season {target_season}.")

            if not candidates:
                self._log(
                    f"No leagues matched season '{target_season}' in {os.path.basename(dir_path)}. "
                    "Check the season values in your directory file."
                )
                self._safe_ui(lambda: self.status_var.set("State: COMPLETE (0 matching leagues)"))
                return

            pending_leagues = {}
            uploaded_league_ids = set()
            pick_buffer = []
            trade_buffer = []
            total_picks_saved = 0
            total_trades_saved = 0
            fetch_errors = 0

            pool = ThreadPoolExecutor(max_workers=workers)
            futures = []
            try:
                futures = [
                    pool.submit(
                        self._fetch_league_season_data,
                        lg,
                        target_season,
                        completed_only,
                        include_drafts,
                        include_trades,
                        max_week,
                    )
                    for lg in candidates
                ]
                for idx, fut in enumerate(as_completed(futures), 1):
                    if self.stop_event.is_set():
                        for f in futures:
                            f.cancel()
                        break
                    try:
                        matched_lg, picks, trades = fut.result()
                    except Exception as fut_exc:
                        fetch_errors += 1
                        if fetch_errors <= 10:
                            self._log(f"Skipped 1 league due to fetch error ({type(fut_exc).__name__}: {fut_exc})")
                        continue

                    if matched_lg:
                        pending_leagues[matched_lg["league_id"]] = matched_lg
                    if picks:
                        pick_buffer.extend(picks)
                    if trades:
                        trade_buffer.extend(trades)

                    if len(pick_buffer) >= 500 or len(trade_buffer) >= 500:
                        ps, ts = self._flush_data_with_parents(
                            sb, pending_leagues, pick_buffer, trade_buffer, uploaded_league_ids
                        )
                        total_picks_saved += ps
                        total_trades_saved += ts

                    if idx % 50 == 0 or idx == len(candidates):
                        status_msg = (
                            f"Scanned {idx}/{len(candidates)} | {len(pending_leagues)} leagues | "
                            f"{total_picks_saved} picks | {total_trades_saved} trades pushed"
                        )
                        self._safe_ui(lambda m=status_msg: self.status_var.set(f"State: {m}"))
                        self._log(status_msg)
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

            if (pick_buffer or trade_buffer) and not self.stop_event.is_set():
                ps, ts = self._flush_data_with_parents(
                    sb, pending_leagues, pick_buffer, trade_buffer, uploaded_league_ids
                )
                total_picks_saved += ps
                total_trades_saved += ts

            if self.stop_event.is_set():
                done_msg = (
                    f"Stopped early: {len(uploaded_league_ids)} leagues, "
                    f"{total_picks_saved} picks, and {total_trades_saved} trades uploaded."
                )
                self._log(done_msg)
                self._safe_ui(lambda: self.status_var.set("State: STOPPED"))
            else:
                done_msg = (
                    f"Finished: {len(uploaded_league_ids)} leagues ({target_season}), "
                    f"{total_picks_saved} draft picks and {total_trades_saved} trades uploaded "
                    f"({fetch_errors} league fetch skips)."
                )
                self._log(done_msg)
                self._safe_ui(lambda: self.status_var.set("State: COMPLETE"))
        except Exception as exc:
            tb_lines = traceback.format_exc().strip().splitlines()
            short_tb = " | ".join(tb_lines[-2:]) if len(tb_lines) >= 2 else str(exc)
            self._log(f"ERROR ({type(exc).__name__}): {exc} [{short_tb}]")
            self._safe_ui(lambda m=f"{type(exc).__name__}: {exc}": self.status_var.set(f"State: ERROR - {m[:90]}"))
        finally:
            if sb is not None:
                sb.close()
            self.running = False
            self._safe_ui(lambda: self.start_btn.configure(state="normal"))
            self._safe_ui(lambda: self.stop_btn.configure(state="disabled"))


def main():
    root = tk.Tk()
    app = DraftSeasonResetGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
