"""
core_stub.py — Minimal runtime shim for running the real A4 build(servers) outside the Control Tower.

Implements every helper the A4 source calls, so the A4 file can run unchanged on Render against
Elastic Cloud Serverless. Not the production core (that is dev/src/core.py in the tower repo) —
only the subset needed for QA.
"""
import os
import json
import math
import threading
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.request
import urllib.error

# ── Time ──
TZ = timezone(timedelta(hours=4))
TZ_OFFSET = "+04:00"
NOW = datetime.now(timezone.utc)

# ── Stats / suppression ──
STATS = {"suppressed_rows": 0}
_SUPPRESSED: set = set()

def suppressed(v) -> bool:
    return str(v) in _SUPPRESSED

# ── Exceptions ──
class MCPError(RuntimeError):
    pass

# ── Progress (no-op in the stub) ──
def stage(name):            pass
def decision(label, detail): pass
def funnel(label, count, note, unit): pass


# ── Elastic client ──
class Elastic:
    """Wraps an ElasticCloudServer. All search traffic goes through HTTP to Elastic Cloud."""
    def __init__(self, server):
        self.server = server
        self._fields_cache = {}

    def search(self, index: str, body: dict) -> dict:
        return self.server.http_search(index, body)

    def try_search(self, index: str, body: dict):
        try:
            return self.search(index, body)
        except Exception:
            return None

    def count(self, index: str, query: dict) -> int:
        body = {"size": 0, "track_total_hits": True, "query": query}
        r = self.search(index, body)
        return int(((r.get("hits") or {}).get("total") or {}).get("value") or 0)

    def fields(self, index: str) -> dict:
        if index not in self._fields_cache:
            self._fields_cache[index] = self.server.http_mapping(index)
        return self._fields_cache[index]

    def resolve(self, index: str, *candidates, default=None):
        """Return the first candidate field that exists (case-insensitive).
        If a candidate ends in `.keyword` and that exact name is not in the mapping,
        also try the base field name without the `.keyword` suffix (for fields that are
        mapped directly as keyword rather than text+keyword)."""
        mapping = self.fields(index)
        all_fields = {k.lower(): k for k in mapping.keys()}
        for c in candidates:
            if not c:
                continue
            cl = c.lower()
            if cl in all_fields:
                return all_fields[cl]
            # fallback: strip ".keyword" and try again
            if cl.endswith(".keyword") and cl[:-8] in all_fields:
                return all_fields[cl[:-8]]
        return default if default is not None else (candidates[0] if candidates else None)

    def pattern_for(self, prefix: str, default: str) -> str:
        return default

    def datasets(self):
        return []


class ElasticCloudServer:
    """Minimal server object: name + HTTP client to Elastic Cloud."""
    def __init__(self, name: str, url: str, api_key: str):
        self.name = name
        self.url = url.rstrip("/")
        self.api_key = api_key

    def _headers(self):
        return {
            "Authorization": f"ApiKey {self.api_key}",
            "Content-Type": "application/json",
        }

    def http_search(self, index: str, body: dict) -> dict:
        url = f"{self.url}/{index}/_search"
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=self._headers(), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise MCPError(f"Elasticsearch error {e.code} on {index}: {e.read().decode('utf-8')[:300]}")
        except Exception as e:
            raise MCPError(f"Elasticsearch request failed: {e}")

    def http_mapping(self, index: str) -> dict:
        """Return a flat {field_name: type} map for the given index pattern."""
        url = f"{self.url}/{index}/_mapping"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return {}
        out = {}
        for idx_obj in raw.values():
            for fname, meta in ((idx_obj.get("mappings") or {}).get("properties") or {}).items():
                out[fname] = meta.get("type", "keyword")
                for sub_name, sub_meta in (meta.get("fields") or {}).items():
                    out[f"{fname}.{sub_name}"] = sub_meta.get("type", "keyword")
        return out


def pick_server(servers, *keywords, required=False):
    """Return the first server whose name contains one of the keywords."""
    kws = [k.lower() for k in keywords if k]
    for s in servers or []:
        name = (getattr(s, "name", "") or "").lower()
        if any(k in name for k in kws):
            return s
    if required:
        raise MCPError(f"No server matched {keywords}")
    return None


def pick_elastic(servers, *keywords):
    srv = pick_server(servers, *keywords, required=False)
    if srv is None:
        raise MCPError(f"No Elastic server matched {keywords}")
    return Elastic(srv)


# ── Elasticsearch response helpers ──
def agg(resp, *path):
    """Walk the response by key path, checking both top-level and `aggregations`.

    Handles:
      agg(resp, "latest")                       → resp["aggregations"]["latest"]
      agg(resp, "cls")                          → resp["aggregations"]["cls"]
      agg(resp, "cls", "m")                     → resp["aggregations"]["cls"]["buckets"][0]["m"]  ← no, this is not right
      agg(bucket_dict, "failed", "m")           → bucket["failed"]["m"]["value"]  ← no, this is not right either

    Real usage in A4:
      agg(s0, "latest")                         → max agg node (a dict)
      agg(res, "health overview")               → whole response (via run_parallel result)
      agg(res.get("health overview") or {}, "cls")  → the filters agg (a dict with buckets)
      agg(bat_res, "n")                         → cardinality agg node
      agg(bat_res, "m")                         → terms agg node (has buckets)
      agg(d, "model")                           → terms agg node
      agg(fr, "n")                              → cardinality node
      agg(fr, "m")                              → terms node
      agg({"aggregations": b}, "failed", "m")   → the sub-agg "m" inside bucket's "failed"
    """
    node = resp or {}
    for p in path:
        if not isinstance(node, dict):
            return None
        # 1. Direct key (bucket sub-aggs, or explicit {"aggregations": b})
        if p in node:
            node = node[p]
            continue
        # 2. Inside "aggregations" (top-level response shape)
        if "aggregations" in node and isinstance(node["aggregations"], dict) and p in node["aggregations"]:
            node = node["aggregations"][p]
            continue
        return None
    return node


def buckets(node):
    """Return a list of bucket dicts from an aggregation node.

    Handles both shapes Elasticsearch returns:
      · terms agg → buckets is a list of {"key": ..., "doc_count": ..., sub-aggs...}
      · filters agg → buckets is a dict {key: {"doc_count": ..., sub-aggs...}}

    For the dict shape, this returns [{"key": key, **bucket}, ...] so the caller can always
    do bucket["key"], bucket["doc_count"], sub(bucket, "m"), etc. — one shape to code against.
    """
    if not node:
        return []
    if isinstance(node, dict):
        b = node.get("buckets")
        if isinstance(b, list):
            return b
        if isinstance(b, dict):
            # filters agg shape — normalise to list with "key" field
            return [{"key": k, **(v or {})} for k, v in b.items()]
    return []


def val(node, default=0):
    """Extract .value from an aggregation node (handles int/float wrappers, cardinality, etc.)."""
    if node is None:
        return default
    if isinstance(node, (int, float)):
        return node
    if isinstance(node, dict):
        v = node.get("value")
        if v is None:
            v = node.get("doc_count")
        if v is None:
            return default
        if isinstance(v, dict):
            return v.get("value", default)
        return v
    return default


def sub(bucket: dict, name: str, default=0):
    """Extract a sub-aggregation from a bucket by name, returning its value."""
    node = (bucket or {}).get(name)
    if node is None:
        return default
    return val(node, default)


def docs(resp: dict) -> list:
    """Extract the _source documents from a hits list."""
    hits = ((resp or {}).get("hits") or {}).get("hits") or []
    return [h.get("_source") or {} for h in hits]


def total_hits(resp: dict) -> int:
    t = ((resp or {}).get("hits") or {}).get("total")
    if isinstance(t, dict):
        return int(t.get("value") or 0)
    return int(t or 0)


def rng(field: str, gte=None, lt=None, lte=None, gt=None) -> dict:
    """Build a range filter clause."""
    body = {}
    if gte is not None: body["gte"] = gte
    if gt  is not None: body["gt"]  = gt
    if lt  is not None: body["lt"]  = lt
    if lte is not None: body["lte"] = lte
    return {"range": {field: body}}


# ── Date/time helpers ──
def parse_dt(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, (int, float)):
        try:
            return datetime.fromtimestamp(v / 1000.0, tz=timezone.utc)
        except Exception:
            return None
    s = str(v).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ",
                "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:len(fmt) + 4], fmt).replace(tzinfo=timezone.utc)
        except Exception:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def fmt_dt(dt, with_time=True) -> str:
    if not dt:
        return "—"
    d = dt.astimezone(TZ) if dt.tzinfo else dt.replace(tzinfo=timezone.utc).astimezone(TZ)
    return d.strftime("%d %b %Y %H:%M" if with_time else "%d %b %Y")


def age_hours(dt) -> float:
    if not dt:
        return 0.0
    d = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - d).total_seconds() / 3600.0


# ── Number / string formatting ──
def fmt_num(v, dec=None) -> str:
    if v is None:
        return "—"
    try:
        f = float(v)
    except Exception:
        return str(v)
    if dec is None:
        if f == int(f):
            return f"{int(f):,}"
        return f"{f:,.2f}"
    return f"{f:,.{dec}f}"


def fmt_pct(v, dec=1, signed=False) -> str:
    if v is None:
        return "—"
    try:
        f = float(v)
    except Exception:
        return str(v)
    sign = "+" if signed and f > 0 else ""
    return f"{sign}{f:.{dec}f}%"


def num(s, default=0.0):
    try:
        return float(str(s).replace(",", "").replace("%", "").strip())
    except Exception:
        return default


def md_table(headers, rows, limit=None, total=None) -> str:
    if not rows:
        return "_No rows._"
    shown = rows[:limit] if limit else rows
    out = ["| " + " | ".join(str(h) for h in headers) + " |",
           "| " + " | ".join("---" for _ in headers) + " |"]
    for r in shown:
        out.append("| " + " | ".join("" if c is None else str(c) for c in r) + " |")
    if limit and total and total > limit:
        out.append(f"\n_Showing {len(shown)} of {total}._")
    return "\n".join(out)


# ── Parallel execution ──
def run_parallel(tasks: dict, rep=None, max_workers=6) -> dict:
    """Run a dict of {name: fn} concurrently, returning {name: result_or_None}."""
    out = {}
    if not tasks:
        return out
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(fn): name for name, fn in tasks.items()}
        for fut in as_completed(futs):
            name = futs[fut]
            try:
                out[name] = fut.result(timeout=90)
            except Exception as e:
                out[name] = None
                if rep is not None and hasattr(rep, "issue"):
                    rep.issue(f"{name}: query failed — {type(e).__name__}: {str(e)[:160]}")
    return out


# ── Report object ──
class Report:
    """Collects sections, charts, KPIs, details, banner, subject, summary, facts."""
    def __init__(self, title: str):
        self.title = title
        self.sections = []   # list of {"heading", "markdown"}
        self.charts = []     # list of {"title", "kind", "rows", "y", "drill"}
        self.kpis = []       # list of {"key", "label", "value", "unit", "better"}
        self.details = []    # list of {"key", "label", "columns", "rows", "total", "note"}
        self.issues = []
        self.banner = []
        self.facts = {}
        self.subject = ""
        self.summary = []

    def section(self, heading, markdown):
        self.sections.append({"heading": heading, "markdown": markdown})

    def chart(self, title, kind, rows, y=None, drill=None, x=None):
        self.charts.append({"title": title, "kind": kind, "rows": list(rows),
                            "y": y, "drill": drill, "x": x})

    def kpi(self, key, label, value, unit=None, better=None, fmt=None):
        self.kpis.append({"key": key, "label": label, "value": value,
                          "unit": unit, "better": better, "fmt": fmt})

    def detail(self, key, label, columns, rows, total=None, note=None):
        self.details.append({"key": key, "label": label, "columns": list(columns),
                             "rows": list(rows), "total": total or len(rows), "note": note})

    def issue(self, text):
        self.issues.append(str(text))

    def markdown(self) -> str:
        out = [f"# {self.title}"]
        if self.banner:
            out.append("**" + " | ".join(self.banner) + "**")
        if self.subject:
            out.append(f"**Subject:** {self.subject}")
        if self.summary:
            out.append("## Summary")
            for s in self.summary:
                out.append(f"- {s}")
        if self.issues:
            out.append("## Data issues")
            for i in self.issues:
                out.append(f"- {i}")
        for s in self.sections:
            out.append(f"## {s['heading']}")
            out.append(s["markdown"])
        return "\n\n".join(out)


# ── run_agent — no-op (the Streamlit app calls build() directly) ──
def run_agent(build_fn, role):
    """Placeholder for the Control Tower entry point. In the QA harness, streamlit_app.py calls build() directly."""
    pass
