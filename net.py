"""
NET - one HTTP session for every registry call (DataCite, Crossref, doi.org, OpenAlex, Swepub, EBI, NCBI).

Registries ask automated clients to say who they are, so every request carries the same User-Agent with
a contact address (DV_CONTACT_EMAIL, from .env). One place to change it. Read at import time, so the
orchestrators load .env (config.load_env) before importing the pipeline modules.

For large corpora (thousands of papers) lookups run a few at a time (`pmap`, DV_WORKERS, default 3).
Every request still goes through one throttle per host, so a registry never sees more than its stated
limit however many run at once: Crossref states 10 requests/second for single records and 3/second for
searches and lists (response headers x-rate-limit-*; doi.org redirects to Crossref, so it shares that
limit), NCBI allows 3/second without a key. A 429 is retried after a pause. Caches are written as the run goes
(`save_json`, atomic), so a crash or Ctrl-C keeps what was already looked up.
"""
import json, os, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlsplit
import requests

UA = {"User-Agent": f"dfp-verify/0.1 (mailto:{os.environ.get('DV_CONTACT_EMAIL', 'your-contact@example.org')})"}

# minimum seconds between two requests to the same host (all threads together); others: DEFAULT_GAP
GAPS = {"eutils.ncbi.nlm.nih.gov": 0.34, "libris.kb.se": 0.2, "api.libris.kb.se": 0.2}
DEFAULT_GAP = 0.1
# doi.org answers a Crossref DOI by redirecting to api.crossref.org, so both count against Crossref's
# limits: 10/second for single records, 3/second for searches and lists (x-rate-limit-* headers).
SHARED = {"doi.org": "crossref", "dx.doi.org": "crossref", "api.crossref.org": "crossref"}
CROSSREF_SINGLE, CROSSREF_LIST = 0.12, 0.34
RETRIES = 2                                                # after a 429 ("slow down"): pause, then try again


class _ThrottledSession(requests.Session):
    """A requests.Session that spaces out requests per host (doi.org and Crossref together), and answers a
    429 with a pause and a retry. Redirects follow inside the same call."""
    def __init__(self):
        super().__init__()
        self._lock, self._next = threading.Lock(), {}

    def _wait(self, bucket, gap, extra=0.0):
        with self._lock:                                   # reserve this bucket's next free slot
            now = time.monotonic()
            at = max(now, self._next.get(bucket, 0.0) + extra)
            self._next[bucket] = at + gap
        if at > now:
            time.sleep(at - now)

    def request(self, method, url, *a, **kw):
        u = urlsplit(url)
        host = u.netloc.lower()
        bucket = SHARED.get(host, host)
        if bucket == "crossref":
            gap = CROSSREF_LIST if host == "api.crossref.org" and u.path.rstrip("/").endswith("/works") else CROSSREF_SINGLE
        else:
            gap = GAPS.get(host, DEFAULT_GAP)
        self._wait(bucket, gap)
        r = super().request(method, url, *a, **kw)
        for attempt in range(1, RETRIES + 1):
            if r.status_code != 429:
                break
            try:
                pause = min(float(r.headers.get("Retry-After", "")), 30.0)
            except ValueError:
                pause = 2.0 * attempt
            self._wait(bucket, gap, extra=pause)           # every thread on this bucket backs off
            r = super().request(method, url, *a, **kw)
        return r


S = _ThrottledSession()
S.headers.update(UA)

# Lookups that got no answer this run (rate limit, server error, network). Such an answer is never
# cached, and run_pipeline.py reports the count (screen + run_info.json -> report) instead of letting
# "no answer" pass for "nothing there".
FAILED = []

def transient(status):
    """True for answers that mean "ask again later", not "there is nothing": 429 and 5xx."""
    return status == 429 or status >= 500

def failed(what):
    FAILED.append(what)


def workers():
    """How many lookups run at once (DV_WORKERS, default 3 = Crossref's stated concurrency limit)."""
    try:
        return max(1, int(os.environ.get("DV_WORKERS", "3")))
    except ValueError:
        return 3


def pmap(fn, items, label="", checkpoint=None, every=200):
    """[fn(x) for x in items], a few at a time, results in the input order. Prints progress for long
    lists and calls checkpoint() (e.g. a cache save) every `every` items, so a crash keeps the work."""
    items = list(items)
    if not items:
        return []
    out = [None] * len(items)
    with ThreadPoolExecutor(max_workers=workers()) as ex:
        futs = {ex.submit(fn, x): i for i, x in enumerate(items)}
        for n, f in enumerate(as_completed(futs), 1):
            out[futs[f]] = f.result()
            if n % every == 0:
                if label and len(items) > every:
                    print(f"    {label}: {n}/{len(items)}", flush=True)
                if checkpoint:
                    checkpoint()
    return out


def save_json(path, d, **kw):
    """Write a cache atomically: to a temporary file, then swap it in. A crash mid-write leaves the old
    file whole (a half-written cache would read as empty next run and lose every lookup)."""
    data = dict(d)                                         # snapshot: other threads may still add keys
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, **kw)
    os.replace(tmp, path)
