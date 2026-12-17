import concurrent.futures
import hashlib
import hmac
import json
import os
import random
import re
import string
import sys
import threading
import time
from datetime import datetime
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ─── CONFIG ────────────────────────────────────────────────────────────────
CURRENT_DIR     = os.path.dirname(os.path.abspath(__file__))
GUEST_JSON_FILE = os.path.join(CURRENT_DIR, "tzr_accounts.json")
GUEST_TXT_FILE  = os.path.join(CURRENT_DIR, "tzr_accounts.txt")

APP_ID            = 100067
CLIENT_SECRET     = "2ee44819e9b4598845141067b281621874d0d5d7af9d8f7e00c1e54715b7d1e3"
REGISTER_ENDPOINT = "https://100067.connect.garena.com/api/v2/oauth/guest:register"
TOKEN_ENDPOINT    = "https://100067.connect.garena.com/oauth/guest/token/grant"

CLIENT_AGENTS = [
    "GarenaMSDK/4.0.42(KB2003 ;Android 13;en;HK;app 2.130.1 2019118332;)",
    "GarenaMSDK/4.0.42(SM-G998B ;Android 14;en;IN;app 2.131.0 2019118527;)",
    "GarenaMSDK/4.0.42(CPH2095 ;Android 12;en;ID;app 2.129.1 2019118142;)",
    "GarenaMSDK/4.0.42(Redmi 2404ARN45A ;Android 13;en;IN;app 2.132.0 2019118721;)",
]

MAX_WORKERS     = 50
MAX_TIMEOUT_SEC = 300.0
DIRECT_TIMEOUT  = (8.0, 15.0)
START_JITTER    = 0.25

RETRY_BACKOFF   = 0.5

# ─── ANSI / UI ─────────────────────────────────────────────────────────────
RESET = "\033[0m"; BOLD = "\033[1m"; DIM = "\033[90m"
RED = "\033[91m"; GREEN = "\033[92m"; YELLOW = "\033[93m"
BLUE = "\033[94m"; MAGENTA = "\033[95m"; CYAN = "\033[96m"; WHITE = "\033[97m"

BOX_W = 44
INNER_W = BOX_W + 2

_ANSI_RE = re.compile(r"\033\[[0-9;]*m")
def _vlen(s: str) -> int: return len(_ANSI_RE.sub("", s))

# ─── BANNER ────────────────────────────────────────────────────────────────
BANNER_LINES = [
    '  █████ █████ ████  ████  █   █  ███  █████',
    '    █       █ █   █ █   █ █   █ █   █   █  ',
    '    █      █  █   █ █   █ █   █ █   █   █  ',
    '    █     █   ████  ████  █████ █████   █  ',
    '    █    █    █ █   █   █ █   █ █   █   █  ',
    '    █   █     █  █  █   █ █   █ █   █   █  ',
    '    █   █████ █   █ ████  █   █ █   █ █████'
]
BANNER_LINES = [l.ljust(76) for l in BANNER_LINES]
_BANNER_PAIRS = [
    ((0,255,255),(0,200,255)), ((0,200,255),(0,150,255)),
    ((0,150,255),(100,100,255)), ((100,100,255),(180,50,255)),
    ((180,50,255),(255,0,255)), ((255,0,255),(255,50,200)),
]

def _grad(line, c1, c2):
    if not line: return line
    n = max(1, len(line) - 1); out = []
    for i, ch in enumerate(line):
        t = i / n
        r = int(c1[0]+(c2[0]-c1[0])*t); g = int(c1[1]+(c2[1]-c1[1])*t); b = int(c1[2]+(c2[2]-c1[2])*t)
        out.append(f"\033[38;2;{r};{g};{b}m{ch}")
    out.append(RESET); return "".join(out)

def _clear(): os.system("cls" if os.name == "nt" else "clear")

def print_banner():
    print()
    for line, pair in zip(BANNER_LINES, _BANNER_PAIRS):
        print(_grad(line, pair[0], pair[1]))
    print()

def print_header():
    _clear(); print_banner()
    print(f"  {CYAN}◆{RESET} {BOLD}{WHITE}GUEST ACCOUNT GENERATOR{RESET}   "
          f"{DIM}·{RESET}   {MAGENTA}v3.1 · direct{CYAN} · {MAX_WORKERS}w{RESET}   "
          f"{DIM}·{RESET}   {YELLOW}TZRBHAI{RESET}\n")

def render_panel(section, rows, accent=CYAN, inner_w=INNER_W):
    print(f"  {accent}╭{'─' * inner_w}╮{RESET}")
    title_plain = f" ◆ {section}"
    print(f"  {accent}│{RESET} {BOLD}{accent}◆{RESET} {BOLD}{WHITE}{section}{RESET}"
          f"{' ' * (inner_w - len(title_plain))}{accent}│{RESET}")
    print(f"  {accent}├{'─' * inner_w}┤{RESET}")
    for label, val, vc in rows:
        if label:
            lbl = f"{label:<10}"
            pad = inner_w - len(f" {lbl}: {val}")
            print(f"  {accent}│{RESET} {DIM}{lbl}{RESET}{accent}:{RESET} {vc}{val}{RESET}"
                  f"{' ' * max(0,pad)}{accent}│{RESET}")
        else:
            pad = inner_w - len(f" {val}")
            print(f"  {accent}│{RESET} {vc}{val}{RESET}{' ' * max(0,pad)}{accent}│{RESET}")
    print(f"  {accent}╰{'─' * inner_w}╯{RESET}")

# ─── GLOBAL STATE ──────────────────────────────────────────────────────────
_TLS        = threading.local()
_SAVE_LOCK  = threading.Lock()
_PRINT_LOCK = threading.Lock()
_SERIAL_LOCK = threading.Lock()
_SERIAL_NO  = [0]
_STOP       = threading.Event()

def _next_serial() -> int:
    with _SERIAL_LOCK:
        _SERIAL_NO[0] += 1; return _SERIAL_NO[0]

def _get_session():
    s = getattr(_TLS, "sess", None)
    if s is None:
        s = requests.Session(); s.verify = False
        ad = requests.adapters.HTTPAdapter(pool_connections=100, pool_maxsize=100, max_retries=0)
        s.mount("https://", ad); s.mount("http://", ad)
        s.headers.update({"Accept-Encoding": "gzip", "Connection": "Keep-Alive"})
        _TLS.sess = s
    return s

# ─ CORE LOGIC ─────────────────────────────────────────────
def build_password(region: str) -> str:
    pool = string.ascii_uppercase + string.digits
    return f"tzr_{region}_{''.join(random.choices(pool, k=5))}_{''.join(random.choices(pool, k=5))}"

def create_signature(body: str) -> str:
    return hmac.new(CLIENT_SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()

def request_guest_uid(password, agent) -> str:
    sess = _get_session()
    payload = {"app_id": APP_ID, "client_type": 2, "password": password, "source": 2}
    body = json.dumps(payload, separators=(",", ":"))
    headers = {
        "User-Agent": agent, "Accept": "application/json",
        "Content-Type": "application/json; charset=utf-8",
        "Connection": "Keep-Alive", "Accept-Encoding": "gzip",
        "Authorization": f"Signature {create_signature(body)}",
    }
    r = sess.post(REGISTER_ENDPOINT, data=body, headers=headers, timeout=DIRECT_TIMEOUT)
    r.raise_for_status()
    d = r.json()
    if d.get("code") != 0 or not isinstance(d.get("data"), dict) or "uid" not in d["data"]:
        raise RuntimeError(f"Register failed: {d}")
    return str(d["data"]["uid"])

def request_guest_auth(uid, password, agent) -> dict:
    sess = _get_session()
    form = {
        "uid": str(uid), "password": password,
        "response_type": "token", "client_type": "2",
        "client_secret": CLIENT_SECRET, "client_id": str(APP_ID),
    }
    headers = {"User-Agent": agent, "Accept": "application/json",
               "Accept-Encoding": "gzip", "Connection": "Keep-Alive"}
    r = sess.post(TOKEN_ENDPOINT, data=form, headers=headers, timeout=DIRECT_TIMEOUT)
    r.raise_for_status()
    d = r.json()
    return {"open_id": str(d.get("open_id") or ""),
            "access_token": str(d.get("access_token") or "")}

def persist_account(entry):
    with _SAVE_LOCK:
        records = []
        if os.path.exists(GUEST_JSON_FILE):
            try:
                with open(GUEST_JSON_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, list): records = loaded
            except Exception:
                records = []
        if not any(str(i.get("uid")) == str(entry["uid"]) for i in records):
            records.append(entry)
            with open(GUEST_JSON_FILE, "w", encoding="utf-8") as f:
                json.dump(records, f, indent=2, ensure_ascii=False)
        with open(GUEST_TXT_FILE, "a", encoding="utf-8") as tf:
            tf.write(f"{entry['uid']}:{entry['password']}\n")

# ─── STATS ─────────────────────────────────────────────────────────────────
class Stats:
    def __init__(self, total, region):
        self.total = total; self.region = region
        self.ok = 0; self.err = 0; self.start = time.monotonic()
        self.lock = threading.Lock(); self._last = [0.0]
    def hit(self, ok):
        with self.lock:
            if ok: self.ok += 1
            else:  self.err += 1
    def maybe_print(self, force=False):
        now = time.monotonic()
        if not force and now - self._last[0] < 15: return
        self._last[0] = now
        el = now - self.start
        done = self.ok + self.err
        rate = self.ok / el if el > 0 else 0.0
        eta = (self.total - done) / rate if (rate > 0 and self.total) else 0
        with _PRINT_LOCK:
            print(f"\n  {DIM}┆{RESET} {CYAN}[{self.region}]{RESET} "
                  f"{GREEN}✓ {self.ok}{RESET}  {RED}✗ {self.err}{RESET}  "
                  f"{DIM}│{RESET}  {WHITE}{done}/{self.total}{RESET}  "
                  f"{DIM}│{RESET}  {MAGENTA}{rate:>4.1f} acc/s{RESET}  "
                  f"{DIM}│{RESET}  {DIM}ETA {int(eta//60):02d}:{int(eta%60):02d}{RESET}",
                  flush=True)

# ─── PER-ACCOUNT WORKER ────────────────────────────────────────────────────
def create_one(idx, total, region, stats: Stats):
    t0 = time.monotonic()
    deadline = t0 + MAX_TIMEOUT_SEC
    retry = 0

    
    time.sleep(random.uniform(0, START_JITTER))

    while time.monotonic() < deadline and not _STOP.is_set():
        retry += 1
        agent = random.choice(CLIENT_AGENTS)
        password = build_password(region)
        try:
            uid = request_guest_uid(password, agent)
            auth = request_guest_auth(uid, password, agent)
            entry = {
                "uid": uid, "password": password, "region": region,
                "open_id": auth["open_id"], "access_token": auth["access_token"],
                "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            persist_account(entry)
            stats.hit(True); stats.maybe_print()
            serial = _next_serial()
            with _PRINT_LOCK:
                print(f"  {DIM}{datetime.now().strftime('%H:%M:%S')}{RESET} "
                      f"{GREEN}✓ {serial:>3}/{total if isinstance(total,int) else '∞'}{RESET} "
                      f"{DIM}│{RESET} {WHITE}{uid}{RESET} "
                      f"{DIM}│{RESET} {DIM}PASS{RESET} {WHITE}{password}{RESET} "
                      f"{DIM}│{RESET} {YELLOW}{time.monotonic()-t0:.1f}s{RESET}"
                      f"{f'  {DIM}·retry {retry}{RESET}' if retry > 1 else ''}",
                      flush=True)
            return entry
        except Exception:
            stats.hit(False); stats.maybe_print()
            time.sleep(RETRY_BACKOFF)

    return None

# ─── ORCHESTRATOR ──────────────────────────────────────────────────────────
def run_generator(region, count):
    infinity = (count == 0)
    workers = MAX_WORKERS

    print()
    render_panel("REQUEST ENGINE", [
        ("", f"Direct requests  ·  {workers} worker pool", WHITE),
        ("", f"timeout: {int(DIRECT_TIMEOUT[1])}s  ·  retry deadline: {int(MAX_TIMEOUT_SEC)}s", DIM),
    ], accent=YELLOW)

    render_panel("SYSTEM READY", [
        ("Target", f"{'∞ INFINITY' if infinity else count} account(s)", CYAN),
        ("Region", region, CYAN),
        ("Workers", str(workers), MAGENTA),
        ("Mode", "direct (no proxy)", GREEN),
    ], accent=GREEN)

    stats = Stats(count if count > 0 else 10**9, region)
    created = []

    try:
        if infinity:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                pending = {}
                idx = 1
                while not _STOP.is_set():
                    while len(pending) < workers and not _STOP.is_set():
                        fut = ex.submit(create_one, idx, "∞", region, stats)
                        pending[fut] = idx; idx += 1
                    done, _ = concurrent.futures.wait(pending, return_when=concurrent.futures.FIRST_COMPLETED)
                    for fut in done:
                        pending.pop(fut, None)
                        try:
                            r = fut.result()
                            if r: created.append(r)
                        except Exception: pass
        else:
            actual_workers = min(workers, count)
            with concurrent.futures.ThreadPoolExecutor(max_workers=actual_workers) as ex:
                futures = [ex.submit(create_one, i, count, region, stats)
                           for i in range(1, count + 1)]
                for fut in concurrent.futures.as_completed(futures):
                    try:
                        r = fut.result()
                        if r: created.append(r)
                    except Exception: pass
    except KeyboardInterrupt:
        _STOP.set()
        print(f"\n  {YELLOW}▸ Stopped by user.{RESET}")

    stats.maybe_print(force=True)
    return created, stats

# ─── MAIN ──────────────────────────────────────────────────────────────────
def main():
    print_header()

    render_panel("REGION", [
        ("", "[1]  Bangladesh  ·  BD", GREEN),
        ("", "[2]  India       ·  IND", MAGENTA),
    ], accent=CYAN)
    while True:
        opt = input(f"\n  {BOLD}{CYAN}▸{RESET} {WHITE}Select region (1/2):{RESET} ").strip()
        if opt == "1": region = "BD"; break
        if opt == "2": region = "IND"; break
        print(f"  {RED}▸ Invalid option. Choose 1 or 2.{RESET}")

    print()
    render_panel(f"SETUP · {region}", [
        ("", "How many accounts (0 = infinite loop)", WHITE),
    ], accent=BLUE)
    while True:
        raw = input(f"\n  {BOLD}{YELLOW}▸{RESET} {WHITE}Account count [0 = ∞]:{RESET} ").strip()
        if raw.isdigit():
            count = int(raw); break
        print(f"  {RED}▸ Enter a number (0 for infinite).{RESET}")

    print()
    print(f"  {DIM}▸{RESET} {WHITE}Running with {MAX_WORKERS} parallel workers, direct requests "
          f"(no proxy)...{RESET}")
    print(f"  {DIM}{'─' * (INNER_W + 2)}{RESET}")

    t0 = time.monotonic()
    created, stats = run_generator(region=region, count=count)
    elapsed = time.monotonic() - t0

    print()
    render_panel("SUMMARY", [
        ("Region", region, CYAN),
        ("Workers", str(MAX_WORKERS), MAGENTA),
        ("Created", f"{len(created)} / {'∞' if count == 0 else count}", GREEN),
        ("Failed", str(stats.err), RED),
        ("Elapsed", f"{elapsed:.1f}s", YELLOW),
        ("Rate", f"{(len(created)/elapsed*60 if elapsed>0 else 0):.2f} acc/min", BLUE),
        ("Saved", "tzr_accounts.json & .txt", WHITE),
    ], accent=GREEN)
    print(f"\n  {DIM}◇ TZRBHAI · done.{RESET}\n")

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(f"\n  {YELLOW}▸ Stopped.{RESET}")
        sys.exit(0)