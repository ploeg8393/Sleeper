import json
import os
import subprocess
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor, as_completed
from tkinter import ttk, filedialog, messagebox
from datetime import datetime, timezone
import requests

try:
    from supabase import create_client
    HAS_SUPABASE = True
except ImportError:
    HAS_SUPABASE = False

SLEEPER_BASE = "https://api.sleeper.app/v1"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_TRADES_FILE = os.path.join(SCRIPT_DIR, "sleeper_live_trades.json")
DEFAULT_LEAGUES_FILE = os.path.join(SCRIPT_DIR, "sleeper_league_directory.json")
DEFAULT_PROGRESS_FILE = os.path.join(SCRIPT_DIR, "sleeper_poll_progress.json")
DEFAULT_SUPABASE_URL = "https://tatldntxseqyozogrggi.supabase.co"


class SleeperTradeMonitorGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("Sleeper Live Trade, League Monitor & Supabase Pusher")
        self.root.geometry("1080x800")

        # Polling state (STOPPED at launch)
        self.running = False
        self.stop_event = threading.Event()
        self.worker_thread = None

        # Supabase push state (STOPPED at launch)
        self.db_running = False
        self.db_stop_event = threading.Event()
        self.db_thread = None

        self.trade_timestamps = []
        self.pass_number = 1
        self.batches_in_current_pass = 0
        self.suggested_interval_sec = None

        # API rate-limit / backoff & dropped-call tracking
        self.consecutive_rate_limit_batches = 0
        self.batch_429_count = 0
        self.batch_drop_count = 0
        self.total_429_count = 0
        self.total_drop_count = 0
        self.stats_lock = threading.Lock()

        self.session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=16)
        self.session.mount("https://", adapter)

        self._build_ui()
        self._auto_detect_local_files()
        self._load_existing_stats()

    def _build_ui(self):
        # 1. Local Polling & Files Frame
        top_frame = ttk.LabelFrame(self.root, text="1. Local Trade Polling & Oldest-First Priority Controls", padding=10)
        top_frame.pack(fill="x", padx=10, pady=(8, 4))

        ttk.Label(top_frame, text="Trades JSON:").grid(row=0, column=0, sticky="w")
        self.trades_file_var = tk.StringVar(value=os.path.abspath(DEFAULT_TRADES_FILE))
        ttk.Entry(top_frame, textvariable=self.trades_file_var, width=42).grid(row=0, column=1, padx=4)
        ttk.Button(top_frame, text="Browse", command=self._browse_trades).grid(row=0, column=2, padx=2)

        ttk.Label(top_frame, text="Interval (sec):").grid(row=0, column=3, sticky="e", padx=(12, 2))
        self.interval_var = tk.StringVar(value="2")
        ttk.Entry(top_frame, textvariable=self.interval_var, width=7).grid(row=0, column=4, sticky="w")

        ttk.Label(top_frame, text="Batch Size:").grid(row=0, column=5, sticky="e", padx=(10, 2))
        self.batch_size_var = tk.StringVar(value="500")
        ttk.Entry(top_frame, textvariable=self.batch_size_var, width=7).grid(row=0, column=6, sticky="w")

        self.start_btn = ttk.Button(top_frame, text="Start Polling", command=self.start_polling)
        self.start_btn.grid(row=0, column=7, padx=(14, 4))

        self.stop_btn = ttk.Button(top_frame, text="Stop Polling", command=self.stop_polling, state="disabled")
        self.stop_btn.grid(row=0, column=8, padx=2)

        # Row 1: Leagues JSON, Week, Threads, Git Push
        ttk.Label(top_frame, text="Leagues JSON:").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.leagues_file_var = tk.StringVar(value=os.path.abspath(DEFAULT_LEAGUES_FILE))
        ttk.Entry(top_frame, textvariable=self.leagues_file_var, width=42).grid(row=1, column=1, padx=4, pady=(6, 0))
        ttk.Button(top_frame, text="Browse", command=self._browse_leagues).grid(row=1, column=2, padx=2, pady=(6, 0))

        ttk.Label(top_frame, text="Week:").grid(row=1, column=3, sticky="e", padx=(12, 2), pady=(6, 0))
        self.week_var = tk.StringVar(value="15")
        ttk.Entry(top_frame, textvariable=self.week_var, width=7).grid(row=1, column=4, sticky="w", pady=(6, 0))

        ttk.Label(top_frame, text="Threads:").grid(row=1, column=5, sticky="e", padx=(10, 2), pady=(6, 0))
        self.workers_var = tk.StringVar(value="8")
        ttk.Entry(top_frame, textvariable=self.workers_var, width=7).grid(row=1, column=6, sticky="w", pady=(6, 0))

        ttk.Button(top_frame, text="Push to Git", command=self.push_to_git).grid(
            row=1, column=7, columnspan=2, padx=(14, 2), pady=(6, 0), sticky="ew"
        )

        # Row 2: Progress log file & Graph expansion toggle
        ttk.Label(top_frame, text="Progress Log:").grid(row=2, column=0, sticky="w", pady=(6, 0))
        self.progress_file_var = tk.StringVar(value=os.path.abspath(DEFAULT_PROGRESS_FILE))
        ttk.Entry(top_frame, textvariable=self.progress_file_var, width=42).grid(row=2, column=1, padx=4, pady=(6, 0))
        ttk.Button(top_frame, text="Clear Timestamps", command=self._reset_pass_progress).grid(row=2, column=2, padx=2, pady=(6, 0))

        self.expand_leagues_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            top_frame,
            text="Expand new league IDs via rosters/managers (slower)",
            variable=self.expand_leagues_var,
        ).grid(row=2, column=3, columnspan=6, sticky="w", padx=(12, 0), pady=(6, 0))

        # Status, Pass Progress & Cadence Bar
        cadence_frame = ttk.LabelFrame(self.root, text="Polling Status, Freshness Progress & Trade Cadence", padding=8)
        cadence_frame.pack(fill="x", padx=10, pady=4)

        self.status_var = tk.StringVar(value="State: STOPPED at launch")
        ttk.Label(cadence_frame, textvariable=self.status_var, font=("Segoe UI", 10, "bold")).pack(side="left", padx=(0, 14))

        self.cursor_var = tk.StringVar(value="Queue: 0 never-polled / 0 total")
        ttk.Label(cadence_frame, textvariable=self.cursor_var).pack(side="left", padx=(0, 14))

        self.cadence_var = tk.StringVar(value="Avg Cadence: Waiting for trade timestamps...")
        ttk.Label(cadence_frame, textvariable=self.cadence_var).pack(side="left", padx=(0, 10))

        ttk.Button(cadence_frame, text="Apply Suggested Interval", command=self._apply_suggested_interval).pack(side="right")

        # 2. Supabase Database Push Frame
        db_frame = ttk.LabelFrame(self.root, text="2. Supabase Database Push (Optional / On-Demand)", padding=10)
        db_frame.pack(fill="x", padx=10, pady=4)

        ttk.Label(db_frame, text="Supabase URL:").grid(row=0, column=0, sticky="w")
        self.sb_url_var = tk.StringVar(value=os.environ.get("SUPABASE_URL", DEFAULT_SUPABASE_URL))
        ttk.Entry(db_frame, textvariable=self.sb_url_var, width=36).grid(row=0, column=1, padx=4)

        ttk.Label(db_frame, text="Secret Key:").grid(row=0, column=2, sticky="e", padx=(8, 2))
        self.sb_key_var = tk.StringVar(value=os.environ.get("SUPABASE_SERVICE_KEY", ""))
        ttk.Entry(db_frame, textvariable=self.sb_key_var, width=28, show="*").grid(row=0, column=3, padx=4)

        ttk.Label(db_frame, text="Leagues to Push:").grid(row=0, column=4, sticky="e", padx=(8, 2))
        self.db_limit_var = tk.StringVar(value="10000")
        ttk.Entry(db_frame, textvariable=self.db_limit_var, width=8).grid(row=0, column=5, padx=4)

        self.db_start_btn = ttk.Button(db_frame, text="Push to Supabase", command=self.start_db_push)
        self.db_start_btn.grid(row=0, column=6, padx=(10, 4))

        self.db_stop_btn = ttk.Button(db_frame, text="Stop DB Push", command=self.stop_db_push, state="disabled")
        self.db_stop_btn.grid(row=0, column=7, padx=2)

        self.db_status_var = tk.StringVar(value="DB Status: Idle (stopped at launch)")
        ttk.Label(db_frame, textvariable=self.db_status_var, font=("Segoe UI", 9, "bold")).grid(
            row=1, column=0, columnspan=8, sticky="w", pady=(6, 0)
        )

        # Compact Split Lists: Trades & League IDs (much smaller footprint)
        lists_pane = ttk.PanedWindow(self.root, orient="horizontal")
        lists_pane.pack(fill="x", expand=False, padx=10, pady=4)

        trades_box = ttk.LabelFrame(lists_pane, text="Trades Found (Recent)", padding=4)
        self.trades_listbox = tk.Listbox(trades_box, height=4)
        self.trades_listbox.pack(fill="x", expand=True)
        lists_pane.add(trades_box, weight=3)

        leagues_box = ttk.LabelFrame(lists_pane, text="League IDs (Oldest Polled First)", padding=4)
        self.leagues_listbox = tk.Listbox(leagues_box, height=4)
        self.leagues_listbox.pack(fill="x", expand=True)
        lists_pane.add(leagues_box, weight=2)

        # Dedicated API Rate-Limit / Backoff / Dropped Calls Box
        api_warn_box = ttk.LabelFrame(
            self.root,
            text="API Messages: Rate Limits (429), Backoffs & Dropped Calls (Auto-Throttle Active)",
            padding=6,
        )
        api_warn_box.pack(fill="both", expand=True, padx=10, pady=4)

        api_hdr = ttk.Frame(api_warn_box)
        api_hdr.pack(fill="x", pady=(0, 4))
        self.api_health_var = tk.StringVar(
            value="API Health: 0 rate-limit (429) backoffs | 0 dropped/error calls | Auto-throttle ready"
        )
        ttk.Label(api_hdr, textvariable=self.api_health_var, font=("Segoe UI", 9, "bold")).pack(side="left")
        ttk.Button(api_hdr, text="Clear API Alerts", command=self._clear_api_alerts).pack(side="right")

        self.api_log_text = tk.Text(api_warn_box, height=6, state="disabled")
        self.api_log_text.pack(fill="both", expand=True)

        # Secondary Output Strings: Split Activity Logs (Local Poller vs. Database Push)
        logs_pane = ttk.PanedWindow(self.root, orient="horizontal")
        logs_pane.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        poll_log_box = ttk.LabelFrame(logs_pane, text="Local Poller Activity Log", padding=6)
        self.log_text = tk.Text(poll_log_box, height=6, state="disabled")
        self.log_text.pack(fill="both", expand=True)
        logs_pane.add(poll_log_box, weight=1)

        db_log_box = ttk.LabelFrame(logs_pane, text="Database Push Output Log", padding=6)
        self.db_log_text = tk.Text(db_log_box, height=6, state="disabled")
        self.db_log_text.pack(fill="both", expand=True)
        logs_pane.add(db_log_box, weight=1)

    def _auto_detect_local_files(self):
        """Auto-loads sleeper_live_trades.json, sleeper_league_directory.json, and sleeper_poll_progress.json
        from SCRIPT_DIR (or current working directory if present there)."""
        cwd = os.getcwd()
        search_dirs = [SCRIPT_DIR]
        if os.path.abspath(cwd) != os.path.abspath(SCRIPT_DIR):
            search_dirs.append(cwd)

        for fname, var in (
            ("sleeper_live_trades.json", self.trades_file_var),
            ("sleeper_league_directory.json", self.leagues_file_var),
            ("sleeper_poll_progress.json", self.progress_file_var),
        ):
            for d in search_dirs:
                candidate = os.path.join(d, fname)
                if os.path.exists(candidate):
                    var.set(os.path.abspath(candidate))
                    break

        self._log(
            f"Auto-loaded paths -> Trades: {os.path.basename(self.trades_file_var.get())} | "
            f"Leagues: {os.path.basename(self.leagues_file_var.get())} | "
            f"Progress: {os.path.basename(self.progress_file_var.get())}"
        )

    def _log(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        def _append():
            self.log_text.configure(state="normal")
            self.log_text.insert("end", f"[{ts}] {msg}\n")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        self.root.after(0, _append)

    def _db_log(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        def _append():
            self.db_log_text.configure(state="normal")
            self.db_log_text.insert("end", f"[{ts}] {msg}\n")
            self.db_log_text.see("end")
            self.db_log_text.configure(state="disabled")
        self.root.after(0, _append)

    def _api_log(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        def _append():
            self.api_log_text.configure(state="normal")
            self.api_log_text.insert("end", f"[{ts}] {msg}\n")
            self.api_log_text.see("end")
            self.api_log_text.configure(state="disabled")
            self.api_health_var.set(
                f"API Health: {self.total_429_count} rate-limit (429) backoffs | "
                f"{self.total_drop_count} dropped/error calls | Consecutive 429 batches: {self.consecutive_rate_limit_batches}"
            )
        self.root.after(0, _append)

    def _clear_api_alerts(self):
        self.api_log_text.configure(state="normal")
        self.api_log_text.delete("1.0", "end")
        self.api_log_text.configure(state="disabled")

    def _browse_trades(self):
        # Use askopenfilename (confirmoverwrite=False fallback) so Windows never prompts "Do you want to replace it?"
        # when selecting an existing trades JSON file to append into!
        initial_dir = os.path.dirname(self.trades_file_var.get()) or SCRIPT_DIR
        path = filedialog.askopenfilename(
            title="Select Existing Trades JSON (Appends New Trades)",
            initialdir=initial_dir,
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if path:
            self.trades_file_var.set(path)
            self._load_existing_stats()
            self._log(f"Selected trades file (append mode): {path}")

    def _browse_leagues(self):
        initial_dir = os.path.dirname(self.leagues_file_var.get()) or SCRIPT_DIR
        path = filedialog.askopenfilename(
            title="Select Leagues JSON (sleeper_league_directory.json)",
            initialdir=initial_dir,
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if path:
            self.leagues_file_var.set(path)
            base_dir = os.path.dirname(os.path.abspath(path))
            if os.path.dirname(self.trades_file_var.get()).lower().endswith("system32"):
                self.trades_file_var.set(os.path.join(base_dir, "sleeper_live_trades.json"))
            if os.path.dirname(self.progress_file_var.get()).lower().endswith("system32"):
                self.progress_file_var.set(os.path.join(base_dir, "sleeper_poll_progress.json"))
            self._load_existing_stats()

    def _load_json_safe(self, path, default):
        if not os.path.exists(path):
            return default
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default

    def _save_json_compact(self, path, payload):
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, separators=(",", ":"))
        os.replace(tmp, path)

    def _save_json_pretty(self, path, payload):
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, path)

    def _normalize_leagues_doc(self, leagues_doc):
        """
        Normalizes any supported leagues JSON into a unified metadata dictionary:
        {
          "updated_at": ...,
          "total_leagues": ...,
          "leagues": [
            {
              "league_id": "...",
              "last_polled_ts": 0.0,        # 0.0 = never polled (always sorted first!)
              "last_polled_at": null,       # ISO-8601 UTC timestamp string or null
              "poll_count": 0,
              "trades_found": 0,
              ... (preserves any existing spider fields like name, season, total_rosters, status)
            }
          ]
        }
        Returns (normalized_doc, league_map_by_id).
        """
        raw_entries = []
        extra_root = {}

        if isinstance(leagues_doc, dict):
            for k, v in leagues_doc.items():
                if k not in ("leagues", "league_ids", "updated_at", "total_leagues", "cursor_index"):
                    extra_root[k] = v

            if isinstance(leagues_doc.get("leagues"), list):
                raw_entries = leagues_doc["leagues"]
            elif isinstance(leagues_doc.get("league_ids"), list):
                raw_entries = [{"league_id": str(x)} for x in leagues_doc["league_ids"] if x]
        elif isinstance(leagues_doc, list):
            raw_entries = [
                x if isinstance(x, dict) else {"league_id": str(x)}
                for x in leagues_doc
                if x
            ]

        league_map = {}
        for idx, item in enumerate(raw_entries):
            if isinstance(item, str):
                lid = item.strip()
                entry = {"league_id": lid}
            elif isinstance(item, dict):
                lid = str(item.get("league_id") or "").strip()
                if not lid or item.get("status") == "unavailable":
                    continue
                entry = dict(item)
                entry["league_id"] = lid
            else:
                continue

            if not lid:
                continue

            # Parse or initialize last_polled_ts (0.0 means never polled -> highest priority)
            lp_ts = entry.get("last_polled_ts")
            if lp_ts is None:
                lp_iso = entry.get("last_polled_at")
                if lp_iso:
                    try:
                        lp_ts = datetime.fromisoformat(lp_iso.replace("Z", "+00:00")).timestamp()
                    except Exception:
                        lp_ts = 0.0
                else:
                    lp_ts = 0.0
            try:
                lp_ts = float(lp_ts)
            except (TypeError, ValueError):
                lp_ts = 0.0

            entry["last_polled_ts"] = lp_ts
            entry.setdefault("last_polled_at", None)
            entry["poll_count"] = int(entry.get("poll_count") or 0)
            entry["trades_found"] = int(entry.get("trades_found") or 0)
            entry.setdefault("discovered_at", None)

            if lid in league_map:
                existing = league_map[lid]
                if entry["last_polled_ts"] > existing["last_polled_ts"]:
                    existing.update(entry)
            else:
                league_map[lid] = entry

        sorted_leagues = sorted(
            league_map.values(),
            key=lambda x: (x["last_polled_ts"], x["league_id"]),
        )

        normalized_doc = {
            **extra_root,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "sort_order": "oldest_polled_first",
            "total_leagues": len(sorted_leagues),
            "leagues": sorted_leagues,
        }
        return normalized_doc, league_map

    def _extract_league_ids(self, leagues_doc):
        norm_doc, _ = self._normalize_leagues_doc(leagues_doc)
        return [lg["league_id"] for lg in norm_doc["leagues"]]

    def _save_progress_checkpoint(self, total_leagues, never_polled_count, oldest_iso):
        progress_path = self.progress_file_var.get()
        payload = {
            "updated_at_utc": datetime.now(timezone.utc).isoformat(),
            "pass_number": self.pass_number,
            "batches_completed_this_pass": self.batches_in_current_pass,
            "total_leagues_in_source": total_leagues,
            "never_polled_remaining": never_polled_count,
            "oldest_last_polled_at": oldest_iso,
        }
        self._save_json_compact(progress_path, payload)

    def _reset_pass_progress(self):
        leagues_path = self.leagues_file_var.get()
        leagues_doc = self._load_json_safe(leagues_path, {"leagues": []})
        norm_doc, _ = self._normalize_leagues_doc(leagues_doc)
        if not norm_doc["leagues"]:
            self._log("No leagues loaded to reset.")
            return
        if not messagebox.askyesno(
            "Reset Poll Timestamps",
            f"Reset last_polled_ts to 0 (never polled) for all {len(norm_doc['leagues'])} leagues?",
        ):
            return
        for lg in norm_doc["leagues"]:
            lg["last_polled_ts"] = 0.0
            lg["last_polled_at"] = None
            lg["poll_count"] = 0
        norm_doc["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._save_json_compact(leagues_path, norm_doc)
        self.pass_number = 1
        self.batches_in_current_pass = 0
        self._save_progress_checkpoint(len(norm_doc["leagues"]), len(norm_doc["leagues"]), None)
        self._load_existing_stats()
        self._log(f"Reset last_polled timestamps on all {len(norm_doc['leagues'])} leagues.")

    def _format_league_preview(self, lg):
        lp = lg.get("last_polled_at")
        status_str = f"last: {lp[:19]}Z" if lp else "NEVER POLLED"
        return f"{lg['league_id']} | {status_str} | polls: {lg.get('poll_count', 0)}"

    def _load_existing_stats(self):
        self.trades_listbox.delete(0, "end")
        self.leagues_listbox.delete(0, "end")
        self.trade_timestamps.clear()

        trades_data = self._load_json_safe(self.trades_file_var.get(), {"trades": []})
        trades_list = trades_data.get("trades", []) if isinstance(trades_data, dict) else trades_data
        for t in reversed(trades_list[-500:]):
            self.trades_listbox.insert("end", f"{t.get('league_id')} | wk {t.get('week')} | tx {t.get('transaction_id')}")
        for t in trades_list:
            if t.get("created_ms"):
                self.trade_timestamps.append(t["created_ms"] / 1000.0)

        leagues_data = self._load_json_safe(self.leagues_file_var.get(), {"leagues": []})
        norm_doc, _ = self._normalize_leagues_doc(leagues_data)
        sorted_leagues = norm_doc["leagues"]

        for lg in sorted_leagues[:500]:
            self.leagues_listbox.insert("end", self._format_league_preview(lg))

        prog_data = self._load_json_safe(self.progress_file_var.get(), {})
        self.pass_number = int(prog_data.get("pass_number", 1))
        self.batches_in_current_pass = int(prog_data.get("batches_completed_this_pass", 0))

        total = len(sorted_leagues)
        never_polled = sum(1 for lg in sorted_leagues if lg["last_polled_ts"] == 0.0)
        oldest_iso = sorted_leagues[0]["last_polled_at"][:19] + "Z" if (total and sorted_leagues[0]["last_polled_at"]) else "Never"
        self.cursor_var.set(
            f"Pass #{self.pass_number} | Never-polled: {never_polled}/{total} | Oldest: {oldest_iso}"
        )
        self._recompute_cadence()

    def _recompute_cadence(self):
        ts_sorted = sorted(set(self.trade_timestamps))
        if len(ts_sorted) < 2:
            self.cadence_var.set("Avg Cadence: Need at least 2 trades to calculate")
            return
        diffs = [ts_sorted[i] - ts_sorted[i - 1] for i in range(1, len(ts_sorted)) if ts_sorted[i] > ts_sorted[i - 1]]
        if not diffs:
            return
        avg_sec = sum(diffs) / len(diffs)
        suggested = max(2, min(300, int(avg_sec / 4)))
        self.suggested_interval_sec = suggested
        self.cadence_var.set(
            f"Avg Cadence: 1 trade every {avg_sec:.1f}s ({avg_sec/60:.2f}m) | Suggested Delay: {suggested}s"
        )

    def _apply_suggested_interval(self):
        if self.suggested_interval_sec:
            self.interval_var.set(str(self.suggested_interval_sec))
            self._log(f"Applied suggested batch delay: {self.suggested_interval_sec}s (live on next tick)")

    # ---------------- LOCAL CONTINUOUS POLLING ----------------
    def start_polling(self):
        if self.running:
            return
        try:
            interval = max(1, int(self.interval_var.get()))
            week = max(1, min(18, int(self.week_var.get())))
            batch_size = max(1, min(2000, int(self.batch_size_var.get())))
            workers = max(1, min(16, int(self.workers_var.get())))
        except ValueError:
            messagebox.showerror("Invalid Input", "Interval, Week, Batch Size, and Threads must be whole numbers.")
            return

        self.running = True
        self.stop_event.clear()
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.status_var.set("State: RUNNING (Oldest-Polled First)")
        self._log(
            f"Started oldest-first polling (Pass #{self.pass_number}): {batch_size} leagues/batch, "
            f"{workers} threads, week {week}, pause {interval}s between batches."
        )

        self.worker_thread = threading.Thread(target=self._poll_loop, daemon=True)
        self.worker_thread.start()

    def stop_polling(self):
        if not self.running:
            return
        self.stop_event.set()
        self.running = False
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.status_var.set("State: STOPPED")
        self._log("Stopped polling (leagues JSON sorted & saved).")

    def _get_json(self, url, stop_evt=None):
        short_url = url.replace(SLEEPER_BASE, "")
        for attempt in range(1, 4):
            if stop_evt and stop_evt.is_set():
                return None
            try:
                resp = self.session.get(url, timeout=12)
                if resp.status_code == 200:
                    return resp.json()
                if resp.status_code == 429:
                    retry_after = resp.headers.get("Retry-After")
                    try:
                        wait_s = max(float(retry_after), 2.0 * attempt) if retry_after else (2.0 * attempt)
                    except ValueError:
                        wait_s = 2.0 * attempt
                    with self.stats_lock:
                        self.batch_429_count += 1
                        self.total_429_count += 1
                    self._api_log(
                        f"HTTP 429 Rate Limit on {short_url} (attempt {attempt}/3) -> backing off {wait_s:.1f}s"
                    )
                    time.sleep(wait_s)
                    continue
                with self.stats_lock:
                    self.batch_drop_count += 1
                    self.total_drop_count += 1
                self._api_log(f"HTTP {resp.status_code} unexpected response on {short_url} (dropped)")
                return None
            except requests.RequestException as exc:
                with self.stats_lock:
                    self.batch_drop_count += 1
                    self.total_drop_count += 1
                self._api_log(
                    f"Dropped/network error on {short_url} (attempt {attempt}/3): {type(exc).__name__}"
                )
                time.sleep(0.5 * attempt)
        with self.stats_lock:
            self.batch_drop_count += 1
            self.total_drop_count += 1
        self._api_log(f"Call abandoned after 3 retries on {short_url}")
        return None

    def _scan_single_league(self, lid, week, expand_leagues):
        found_trades = []
        discovered_lids = set()

        txs = self._get_json(f"{SLEEPER_BASE}/league/{lid}/transactions/{week}", self.stop_event) or []
        for tx in txs:
            if tx.get("type") == "trade" and tx.get("status") == "complete":
                tx_id = str(tx.get("transaction_id") or "")
                if tx_id:
                    created_ms = tx.get("created") or int(time.time() * 1000)
                    found_trades.append({
                        "transaction_id": tx_id,
                        "league_id": str(lid),
                        "week": week,
                        "created_ms": created_ms,
                        "created_at": datetime.fromtimestamp(created_ms / 1000.0, tz=timezone.utc).isoformat(),
                        "adds": tx.get("adds") or {},
                        "drops": tx.get("drops") or {},
                        "draft_picks": tx.get("draft_picks") or [],
                    })

        if expand_leagues and not self.stop_event.is_set():
            rosters = self._get_json(f"{SLEEPER_BASE}/league/{lid}/rosters", self.stop_event) or []
            for r in rosters:
                uid = r.get("owner_id")
                if not uid or self.stop_event.is_set():
                    continue
                u_leagues = self._get_json(f"{SLEEPER_BASE}/user/{uid}/leagues/nfl/2026", self.stop_event) or []
                for lg in u_leagues:
                    disc_lid = str(lg.get("league_id") or "")
                    if disc_lid:
                        discovered_lids.add(disc_lid)

        return lid, found_trades, discovered_lids

    def _get_live_poll_params(self):
        try:
            interval = max(1, int(self.interval_var.get()))
        except ValueError:
            interval = 2
        try:
            week = max(1, min(18, int(self.week_var.get())))
        except ValueError:
            week = 15
        try:
            batch_size = max(1, min(2000, int(self.batch_size_var.get())))
        except ValueError:
            batch_size = 500
        try:
            workers = max(1, min(16, int(self.workers_var.get())))
        except ValueError:
            workers = 8
        return interval, week, batch_size, workers

    def _auto_throttle_if_needed(self):
        with self.stats_lock:
            b429 = self.batch_429_count
            bdrop = self.batch_drop_count
            self.batch_429_count = 0
            self.batch_drop_count = 0

        if b429 > 0:
            self.consecutive_rate_limit_batches += 1
            cur_int, _, _, cur_workers = self._get_live_poll_params()
            if self.consecutive_rate_limit_batches >= 2 or b429 >= 5:
                new_int = min(300, max(cur_int + 10, int(cur_int * 1.5) + 5))
                new_workers = max(2, cur_workers - 1) if self.consecutive_rate_limit_batches >= 3 else cur_workers
                def _apply_throttle():
                    self.interval_var.set(str(new_int))
                    if new_workers != cur_workers:
                        self.workers_var.set(str(new_workers))
                self.root.after(0, _apply_throttle)
                self._api_log(
                    f"AUTO-THROTTLE: Continuous rate limits ({b429} x 429s, streak={self.consecutive_rate_limit_batches}) "
                    f"-> slowed Interval to {new_int}s (Threads={new_workers})."
                )
                return new_int
            else:
                cooldown = max(cur_int, 10)
                self._api_log(
                    f"Rate limit warning ({b429} x 429s) -> cooling down {cooldown}s before next batch."
                )
                return cooldown
        else:
            if self.consecutive_rate_limit_batches > 0:
                self._api_log("Rate limit streak cleared (0 x 429s in last batch).")
            self.consecutive_rate_limit_batches = 0
            if bdrop > 0:
                self._api_log(f"Batch finished with {bdrop} dropped/network error events.")
            interval, _, _, _ = self._get_live_poll_params()
            return interval

    def _poll_loop(self):
        while not self.stop_event.is_set():
            interval, week, batch_size, workers = self._get_live_poll_params()
            try:
                self._poll_batch(week, batch_size, workers)
            except Exception as exc:
                self._log(f"Batch poll error: {exc}")
            wait_sec = self._auto_throttle_if_needed()
            self.stop_event.wait(wait_sec)

    def _poll_batch(self, week, batch_size, workers):
        leagues_path = self.leagues_file_var.get()
        trades_path = self.trades_file_var.get()
        expand_leagues = self.expand_leagues_var.get()

        leagues_doc = self._load_json_safe(leagues_path, {"leagues": []})
        norm_doc, league_map = self._normalize_leagues_doc(leagues_doc)
        sorted_leagues = norm_doc["leagues"]

        if not sorted_leagues:
            self._log("Leagues JSON has no league_ids yet; point to sleeper_league_directory.json or add seed IDs.")
            self.stop_event.wait(5)
            return

        batch_entries = sorted_leagues[:batch_size]
        batch_ids = [lg["league_id"] for lg in batch_entries]
        oldest_before_iso = (
            batch_entries[0]["last_polled_at"][:19] + "Z"
            if batch_entries[0].get("last_polled_at")
            else "Never"
        )

        trades_doc = self._load_json_safe(trades_path, {"trades": []})
        trades_list = list(trades_doc.get("trades", [])) if isinstance(trades_doc, dict) else list(trades_doc)
        seen_tx = {str(t.get("transaction_id")) for t in trades_list if t.get("transaction_id")}

        new_trades = []
        new_leagues = []
        polled_in_batch = 0

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._scan_single_league, lid, week, expand_leagues) for lid in batch_ids]
            for fut in as_completed(futures):
                scanned_lid, f_trades, d_lids = fut.result()
                now_dt = datetime.now(timezone.utc)
                now_ts = now_dt.timestamp()
                now_iso = now_dt.isoformat()

                if not self.stop_event.is_set() and scanned_lid in league_map:
                    entry = league_map[scanned_lid]
                    entry["last_polled_ts"] = now_ts
                    entry["last_polled_at"] = now_iso
                    entry["poll_count"] = int(entry.get("poll_count") or 0) + 1
                    entry["trades_found"] = int(entry.get("trades_found") or 0) + len(f_trades)
                    polled_in_batch += 1

                for rec in f_trades:
                    if rec["transaction_id"] not in seen_tx:
                        seen_tx.add(rec["transaction_id"])
                        trades_list.append(rec)
                        new_trades.append(rec)
                        self.trade_timestamps.append(rec["created_ms"] / 1000.0)

                for disc_lid in d_lids:
                    if disc_lid not in league_map:
                        league_map[disc_lid] = {
                            "league_id": disc_lid,
                            "season": "2026",
                            "status": "discovered_live",
                            "discovered_at": now_iso,
                            "last_polled_ts": 0.0,
                            "last_polled_at": None,
                            "poll_count": 0,
                            "trades_found": 0,
                        }
                        new_leagues.append(disc_lid)

        resorted_leagues = sorted(
            league_map.values(),
            key=lambda x: (x["last_polled_ts"], x["league_id"]),
        )
        norm_doc["updated_at"] = datetime.now(timezone.utc).isoformat()
        norm_doc["sort_order"] = "oldest_polled_first"
        norm_doc["total_leagues"] = len(resorted_leagues)
        norm_doc["leagues"] = resorted_leagues
        self._save_json_compact(leagues_path, norm_doc)

        if new_trades:
            self._save_json_pretty(
                trades_path,
                {"updated_at": datetime.now(timezone.utc).isoformat(), "trades": trades_list},
            )

        total = len(resorted_leagues)
        never_polled = sum(1 for lg in resorted_leagues if lg["last_polled_ts"] == 0.0)
        next_oldest_iso = (
            resorted_leagues[0]["last_polled_at"][:19] + "Z"
            if (total and resorted_leagues[0].get("last_polled_at"))
            else "Never"
        )

        self.batches_in_current_pass += 1
        if never_polled == 0 and (self.batches_in_current_pass * batch_size) >= total:
            completed_pass = self.pass_number
            self.pass_number += 1
            self.batches_in_current_pass = 0
            self._log(
                f"Pass #{completed_pass} full rotation completed across {total} leagues. "
                f"Continuing Pass #{self.pass_number} (oldest polled: {next_oldest_iso})."
            )

        self._save_progress_checkpoint(total, never_polled, next_oldest_iso)

        def _ui_update():
            self.cursor_var.set(
                f"Pass #{self.pass_number} | Never-polled: {never_polled}/{total} | Next oldest: {next_oldest_iso}"
            )
            for t in new_trades:
                self.trades_listbox.insert(0, f"{t['league_id']} | wk {t['week']} | tx {t['transaction_id']}")
            self.leagues_listbox.delete(0, "end")
            for lg in resorted_leagues[:500]:
                self.leagues_listbox.insert("end", self._format_league_preview(lg))
            self._recompute_cadence()

        self.root.after(0, _ui_update)
        self._log(
            f"[Pass #{self.pass_number}] +{polled_in_batch} polled (batch oldest: {oldest_before_iso}, "
            f"never-polled left: {never_polled}/{total}): +{len(new_trades)} trades, +{len(new_leagues)} new leagues."
        )

    # ---------------- SUPABASE DATABASE PUSH ----------------
    def start_db_push(self):
        if self.db_running:
            return
        if not HAS_SUPABASE:
            messagebox.showerror("Missing Module", "supabase package not installed. Run: py -m pip install supabase")
            return

        sb_url = self.sb_url_var.get().strip()
        sb_key = self.sb_key_var.get().strip()
        if not sb_url or not sb_key:
            messagebox.showerror("Missing Credentials", "Enter your Supabase URL and Secret (service_role) key.")
            return

        try:
            limit_count = max(1, int(self.db_limit_var.get()))
        except ValueError:
            messagebox.showerror("Invalid Limit", "Leagues to Push must be a whole number (e.g. 10000).")
            return

        self.db_running = True
        self.db_stop_event.clear()
        self.db_start_btn.configure(state="disabled")
        self.db_stop_btn.configure(state="normal")
        self.db_status_var.set(f"DB Status: Running push (cap = {limit_count} leagues)...")
        self._db_log(f"Starting Supabase push for up to {limit_count} leagues...")

        self.db_thread = threading.Thread(
            target=self._run_db_push, args=(sb_url, sb_key, limit_count), daemon=True
        )
        self.db_thread.start()

    def stop_db_push(self):
        if not self.db_running:
            return
        self.db_stop_event.set()
        self._db_log("Stop requested for database push; finishing current batch...")

    def _check_db_capacity(self, sb_client, max_rows_budget=500000):
        counts = {}
        total_rows = 0
        for table in ("leagues", "trades", "draft_picks"):
            res = sb_client.table(table).select("*", count="exact").limit(1).execute()
            c = res.count if res.count is not None else 0
            counts[table] = c
            total_rows += c
        ratio = total_rows / max_rows_budget if max_rows_budget > 0 else 0.0
        self._db_log(
            f"Capacity check: leagues={counts['leagues']}, trades={counts['trades']}, "
            f"draft_picks={counts['draft_picks']} (total={total_rows}/{max_rows_budget}, {ratio:.1%})"
        )
        if ratio >= 0.95:
            raise RuntimeError(f"Database row budget 95%+ full ({total_rows}/{max_rows_budget}). Halting push.")

    def _run_db_push(self, sb_url, sb_key, limit_count):
        try:
            sb_client = create_client(sb_url, sb_key)
            self._check_db_capacity(sb_client)

            leagues_doc = self._load_json_safe(self.leagues_file_var.get(), {})
            norm_doc, _ = self._normalize_leagues_doc(leagues_doc)
            raw_list = norm_doc["leagues"]

            target_leagues = raw_list[:limit_count]
            self._db_log(f"Loaded {len(target_leagues)} leagues (out of {len(raw_list)} available) for DB push.")

            # 1. Upsert leagues
            league_rows = [
                {
                    "league_id": str(lg["league_id"]),
                    "season": lg.get("season"),
                    "name": lg.get("name"),
                    "total_rosters": lg.get("total_rosters"),
                    "status": lg.get("status"),
                    "previous_league_id": lg.get("previous_league_id"),
                    "discovered_via_user_id": lg.get("discovered_via_user_id"),
                }
                for lg in target_leagues
            ]
            for i in range(0, len(league_rows), 500):
                if self.db_stop_event.is_set():
                    break
                sb_client.table("leagues").upsert(league_rows[i : i + 500], on_conflict="league_id").execute()
            self._db_log(f"Upserted {len(league_rows)} league records.")

            # 2. Fetch & upsert trades + draft picks for those capped leagues
            trade_buf = []
            pick_buf = []
            trades_saved = 0
            picks_saved = 0

            def _fetch_league_assets(row):
                lid = str(row["league_id"])
                season = row.get("season")
                l_trades = []
                l_picks = []
                for wk in range(1, 19):
                    if self.db_stop_event.is_set():
                        break
                    txs = self._get_json(f"{SLEEPER_BASE}/league/{lid}/transactions/{wk}", self.db_stop_event) or []
                    for tx in txs:
                        if tx.get("type") == "trade" and tx.get("status") == "complete":
                            c_ms = tx.get("created")
                            l_trades.append({
                                "transaction_id": tx["transaction_id"],
                                "league_id": lid,
                                "season": season,
                                "week": wk,
                                "created_at": datetime.fromtimestamp(c_ms / 1000.0, tz=timezone.utc).isoformat() if c_ms else None,
                                "creator_user_id": tx.get("creator"),
                                "roster_ids": tx.get("roster_ids") or [],
                                "adds": tx.get("adds") or {},
                                "drops": tx.get("drops") or {},
                                "draft_picks": tx.get("draft_picks") or [],
                                "waiver_budget": tx.get("waiver_budget") or [],
                            })
                if not self.db_stop_event.is_set():
                    drafts = self._get_json(f"{SLEEPER_BASE}/league/{lid}/drafts", self.db_stop_event) or []
                    for d in drafts:
                        did = d.get("draft_id")
                        if not did or d.get("status") != "complete":
                            continue
                        picks = self._get_json(f"{SLEEPER_BASE}/draft/{did}/picks", self.db_stop_event) or []
                        for p in picks:
                            l_picks.append({
                                "draft_id": did,
                                "pick_no": p["pick_no"],
                                "league_id": lid,
                                "season": season,
                                "round": p.get("round"),
                                "roster_id": p.get("roster_id"),
                                "picked_by": p.get("picked_by"),
                                "player_id": p.get("player_id"),
                                "metadata": p.get("metadata") or {},
                            })
                return l_trades, l_picks

            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = [pool.submit(_fetch_league_assets, r) for r in target_leagues]
                for idx, fut in enumerate(as_completed(futures), 1):
                    if self.db_stop_event.is_set():
                        break
                    lt, lp = fut.result()
                    trade_buf.extend(lt)
                    pick_buf.extend(lp)

                    if len(trade_buf) >= 500:
                        self._check_db_capacity(sb_client)
                        sb_client.table("trades").upsert(trade_buf, on_conflict="transaction_id").execute()
                        trades_saved += len(trade_buf)
                        trade_buf.clear()

                    if len(pick_buf) >= 500:
                        self._check_db_capacity(sb_client)
                        sb_client.table("draft_picks").upsert(pick_buf, on_conflict="draft_id,pick_no").execute()
                        picks_saved += len(pick_buf)
                        pick_buf.clear()

                    if idx % 100 == 0 or idx == len(target_leagues):
                        self.root.after(
                            0,
                            lambda i=idx, tot=len(target_leagues), tr=trades_saved, pk=picks_saved: self.db_status_var.set(
                                f"DB Status: Processed {i}/{tot} leagues | Trades: {tr} | Picks: {pk}"
                            ),
                        )
                        self._db_log(f"Progress {idx}/{len(target_leagues)} leagues -> {trades_saved} trades, {picks_saved} picks pushed.")

            if trade_buf and not self.db_stop_event.is_set():
                self._check_db_capacity(sb_client)
                sb_client.table("trades").upsert(trade_buf, on_conflict="transaction_id").execute()
                trades_saved += len(trade_buf)
            if pick_buf and not self.db_stop_event.is_set():
                self._check_db_capacity(sb_client)
                sb_client.table("draft_picks").upsert(pick_buf, on_conflict="draft_id,pick_no").execute()
                picks_saved += len(pick_buf)

            final_msg = f"DB Status: Complete ({trades_saved} trades, {picks_saved} picks pushed)"
            self.root.after(0, lambda: self.db_status_var.set(final_msg))
            self._db_log(final_msg)
        except Exception as exc:
            err_msg = f"DB Status: Halted/Error - {exc}"
            self.root.after(0, lambda: self.db_status_var.set(err_msg))
            self._db_log(f"ERROR: {exc}")
        finally:
            self.db_running = False
            self.root.after(0, lambda: self.db_start_btn.configure(state="normal"))
            self.root.after(0, lambda: self.db_stop_btn.configure(state="disabled"))

    def push_to_git(self):
        try:
            subprocess.run(["git", "add", "."], check=True)
            subprocess.run(["git", "commit", "-m", "Update Sleeper live trades and league IDs"], check=True)
            subprocess.run(["git", "push"], check=True)
            self._log("Pushed updated JSON files to Git.")
            messagebox.showinfo("Git Push", "Changes committed and pushed to Git.")
        except Exception as exc:
            self._log(f"Git push failed: {exc}")
            messagebox.showwarning("Git Push", f"Could not push automatically: {exc}")


def main():
    root = tk.Tk()
    app = SleeperTradeMonitorGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
