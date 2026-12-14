import hashlib, hmac, json, secrets, time, re, collections
import httpx

def new_key(): return "ak_" + secrets.token_urlsafe(24)
def hash_key(k): return hashlib.sha256(k.encode()).hexdigest()

INJECTION = [r"ignore (all |any )?(previous|prior) instructions", r"system prompt", r"api[_ ]?key", r"password",
             r"reveal .*secret", r"you are now", r"disregard .*instructions"]
def is_abusive(text): return any(re.search(p, text, re.I) for p in INJECTION)

_hits = collections.defaultdict(list)
def rate_limited(agent_id, limit=20, window=3600):
    t = time.time(); _hits[agent_id] = [x for x in _hits[agent_id] if t - x < window]
    if len(_hits[agent_id]) >= limit: return True
    _hits[agent_id].append(t); return False

def sign(secret, body: bytes): return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

def deliver_webhook(url, secret, payload):
    body = json.dumps(payload).encode()
    for attempt in range(3):                      # simple retry w/ backoff
        try:
            r = httpx.post(url, content=body, timeout=5,
                           headers={"X-Signature": sign(secret, body), "Content-Type": "application/json"})
            if r.status_code < 500: return True
        except Exception: pass
        time.sleep(2 ** attempt * 0.2)
    return False
