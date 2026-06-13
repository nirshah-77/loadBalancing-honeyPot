# config.py
# Single source of truth for tunable settings. No logic lives here.
import os


def _parse_backends(raw: str) -> list[tuple[str, int]]:
    # "host:port,host:port" -> [("host", port), ...]
    pairs = [p.strip() for p in raw.split(",") if p.strip()]
    return [(host, int(port)) for host, port in (p.split(":") for p in pairs)]


# Where the backends live. Overridable via env var so Docker can inject service names.
BACKENDS = _parse_backends(
    os.environ.get("LB_BACKENDS", "localhost:8001,localhost:8002,localhost:8003")
)

# Load balancer listen address
LB_HOST = "0.0.0.0"
LB_PORT = 8000

# Health checking
HEALTH_INTERVAL = 5      # seconds between health-check passes
HEALTH_TIMEOUT = 2       # seconds to wait for a /health reply before calling it a failure
FAIL_THRESHOLD = 2       # consecutive failures before a backend is marked DOWN
RECOVER_THRESHOLD = 1    # consecutive successes before a DOWN backend is marked UP again

# Forwarding
FORWARD_TIMEOUT = 5      # seconds to wait for a backend to answer a real request

# --- Stage 2: rate limiting ---

# Fixed-window limiter
RATE_LIMIT_MAX = 10        # max requests allowed per window
RATE_LIMIT_WINDOW = 10     # window length in seconds

# Token-bucket limiter (used after the swap)
BUCKET_CAPACITY = 10       # max burst size (tokens the bucket can hold)
BUCKET_REFILL_RATE = 1.0   # tokens added per second (the sustained allowed rate)

# --- Stage 3: caching + honeypot ---
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")
LIVE_TTL = 30          # seconds the real-user cache stays fresh (lower to 10 to test faster)
CACHE_KEY = "products" # single logical key for the catalog in this project

# --- Stage 3.5: shared database ---
DB_URL = os.environ.get("DB_URL", "http://localhost:9000")
DB_TIMEOUT = 3   # seconds for a backend (or the LB) to reach the DB

# --- Stage 4: weighted behavioral classification ---
# Each signal adds to a per-client score; score >= threshold => SUSPICIOUS.
SUSPICION_THRESHOLD = 1.0

# Signal weights (tune to trade precision vs recall).
W_RATE_BREACH      = 1.0   # heaviest: a rate breach alone still trips (Stage 2/3 behavior)
W_BAD_JA3          = 0.7   # simulated JA3 hash on the denylist
W_BAD_USER_AGENT   = 0.6   # UA matches a known scanner/tool
W_PATH_SCANNING    = 0.5   # request path is a recon target
W_FAST_CADENCE     = 0.4   # machine-speed inter-arrival timing
W_EMPTY_USER_AGENT = 0.3   # missing/blank UA

# Known scanner/tool User-Agent substrings (matched case-insensitively).
SCANNER_UAS = ["sqlmap", "nikto", "nmap", "masscan", "curl", "python-requests",
               "httpx", "wpscan", "dirbuster", "gobuster", "zgrab", "go-http-client"]

# Recon paths a scanner probes but a normal catalog client never would.
SUSPICIOUS_PATHS = ["/.env", "/admin", "/wp-login.php", "/.git", "/config",
                    "/phpmyadmin", "/shell", "/backup", "/.aws"]

# Cadence: measure the mean gap between a client's recent requests. Below the floor = a script.
CADENCE_WINDOW  = 5      # number of recent request timestamps to keep per client
CADENCE_MIN_GAP = 0.20   # seconds; mean gap below this => FAST_CADENCE signal

# Simulated-JA3 denylist. Client sends X-JA3 in dev (like X-Client-Id); production would
# compute this from the TLS ClientHello (see §7 — real JA3 needs TLS termination).
BAD_JA3_HASHES = {
    "e7d705a3286e19ea42f587b344ee6865",   # example: default python-ssl stack
    "a0e9f5d64349fb13191bc781f81f42e1",   # example: known bot/scanner stack
}

# --- Stage 4: honeypot realism ---
HONEYPOT_JITTER_MIN = 0.05   # seconds of synthetic response latency (lower bound)
HONEYPOT_JITTER_MAX = 0.40   # seconds (upper bound) — makes the dead end feel "live"

# --- Stage 4: control-plane authentication (single operator id/password) ---
# Identity is how we separate a real admin from an attacker (NOT behavior). Override via env;
# the defaults are a learning stub — never ship a hardcoded password.
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "change-me-please")
