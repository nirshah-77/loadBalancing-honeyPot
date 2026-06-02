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

