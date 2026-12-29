"""
A4 · Meter Health & Replacement — LOGIC A (With Dates / Asset Life).

Uses meter installation date, manufacturing date, expected life and warranty.
  · Primary replacement deadline = installation_date + expected_life_years
  · Warranty is a SEPARATE informational flag (not a replacement deadline)
  · Real installation date comes from `activeaccountupd-2026.InstallationDate` when present;
    falls back to a deterministic demo hash (hash of USN+model, plus DEMO_DATE_OVERRIDES for QA).
  · Account status (`Status` / `MoveOutDate`) from `activeaccountupd-2026` suppresses moved-out
    accounts from the replacement list (shown in drill-downs, reported separately).
  · Flip DEMO_DATES = False and SAP_INSTALL_DATE_AVAILABLE = True when SAP lands.

Six action bands: Overdue ≤0 · 0–30 · 30–90 · 90–180 · 180–365 · >1 year
A4 → A6 signal contract (SIGNAL_SCHEMA_V1) emitted via rep.detail("signals").
"""
# ═══════════════════════════════ CONFIGURATION ═══════════════════════════════

import hashlib

# ── Identity ──
AGENT_DIR = "A4_meter_health_with_data"
AGENT_TITLE = "Meter Health & Replacement — Asset Life (With Dates)"
ROLE = "the water meter health analyst for Meter Services and the AMI team"
LLM_MODEL = "dgx-instruct"

# ── Data sources ──
SERVER_KEYWORDS = ("HES",)
ALARM_SERVER_KEYWORDS = ("HES", "Water Alarm")
INDEX_ALARM = "wm_alarm-*"
INDEX_READS = "ami-wat-daily-readings"
INDEX_AGG = "wmamiagg*"
INDEX_ACCOUNTS = "activeaccountupd-2026"
ACCOUNTS_FIELD_METER = "MeterNumber.keyword"
ACCOUNTS_FIELD_STATUS = "Status.keyword"
ACCOUNTS_FIELD_MOVEOUT = "MoveOutDate"
ACCOUNTS_FIELD_INSTALL = "InstallationDate"
ACCOUNTS_FIELD_REGION = "RegionName.keyword"
ACCOUNTS_FIELD_DISTRICT = "District.keyword"
ACCOUNTS_FIELD_PREMISE = "PremiseTypeEN.keyword"
ACCOUNTS_FIELD_ACCTCLASS = "AccountClass.keyword"
ACCOUNTS_BATCH = 500

# ── Alarm classes ──
ALARM_PHRASES = {
    "Battery low": ["battery"],
    "Hardware failure": ["hardware failure", "permanent error"],
    "Temporary error": ["temporary error"],
    "Temperature error": ["temperature measurement"],
    "Air in pipe": ["air in pipe"],
}
HEALTH_CLASSES = ["Battery low", "Temporary error", "Temperature error", "Air in pipe"]

# ── Extended alarm classes (informational; 0 points default) ──
EXTRA_ALARM_PHRASES = {
    "Leakage": ["leakage detected"],
    "Tamper": ["tampering alarm"],
    "Empty pipe": ["empty pipe"],
    "Burst pipe": ["burst pipe"],
    "Overflow": ["overflow alarm"],
    "Low temperature": ["low temperature alarm"],
    "Comms": ["gateway has been", "meter communication error", "sim has been",
              "error detected in sim", "gsm signal strength"],
}
EXTRA_ALARM_POINTS = {k: 0 for k in EXTRA_ALARM_PHRASES}
EXTRA_ALARM_CAPS = {k: 0 for k in EXTRA_ALARM_PHRASES}

# ── Health score ──
HEALTH_WINDOW_DAYS = 7
POINTS_BATTERY = 50
POINTS_PER_BATTERY_ALARM = 1
CAP_BATTERY_EXTRA = 20
POINTS_PER_TEMPORARY = 2
CAP_TEMPORARY = 20
POINTS_PER_TEMPERATURE = 3
CAP_TEMPERATURE = 15
POINTS_PER_AIR = 3
CAP_AIR = 15
POINTS_PER_GAP_DAY = 1
CAP_GAP = 10
HIGH_RISK_SCORE = 40
MEDIUM_RISK_SCORE = 25
METERS_SCANNED = 500
BATTERY_SCANNED = 5000
LIST_LIMIT = 40
FAILED_SCANNED = 5000
LOCATION_BATCH = 500
STALE_AFTER_HOURS = 48

# ── Demo mode for dates ──
DEMO_DATES = True

MODEL_EXPECTED_LIFE_YEARS = {
    "MTRWAHY015": 10, "MTRWAHYW25": 10, "MTRWAHY025": 10,
    "MTRWAITWH7": 10, "MTRWAIT016": 8,
    "MTRWAKAWH5": 10, "MTRWAAEWH6": 10,
    "MOD-WTR-IND-A": 10, "MOD-WTR-IND-B": 10, "MOD-WTR-IND-C": 8,
}
DEFAULT_EXPECTED_LIFE_YEARS = 10

MODEL_WARRANTY_YEARS = {
    "MTRWAHY015": 2, "MTRWAHYW25": 2, "MTRWAHY025": 2,
    "MTRWAITWH7": 2, "MTRWAIT016": 1,
    "MTRWAKAWH5": 2, "MTRWAAEWH6": 2,
    "MOD-WTR-IND-A": 2, "MOD-WTR-IND-B": 2, "MOD-WTR-IND-C": 1,
}
DEFAULT_WARRANTY_YEARS = 2

DEMO_INSTALL_AGE_SPAN_YEARS = 10
DEMO_MANUFACTURE_TO_INSTALL_DAYS = 90

# QA scenario overrides — pin specific MSNs to specific ages (years)
DEMO_DATE_OVERRIDES = {
    "MTR-900111": 9.97,   # 0–30 days
    "MTR-900112": 9.85,   # 30–90 days
    "MTR-900113": 9.65,   # 90–180 days
    "MTR-900114": 9.30,   # 180–365 days
    "MTR-900115": 5.00,   # > 1 year
}

# ── Enrichers ──
ENRICHERS = {
    "brand_from_usn": True,
    "battery_life": True,
    "tamper": True,
    "comms": True,
    "stock": False,
    "reset_history": False,
}
USN_BRAND_PREFIX_LEN = 3
BRAND_NAMES = {}

# SAP hook
SAP_INSTALL_DATE_AVAILABLE = False
SAP_SERVER_KEYWORDS = ("SAP",)
SAP_FIELDS = {"msn": "MeterSerial", "install_date": "OriginalInstallDate", "warranty_end": "WarrantyEndDate"}

# Battery-alarm secondary timeline
MODEL_WARNING_TO_REPLACEMENT_DAYS = {
    "MTRWAHY015": 90, "MTRWAHYW25": 90, "MTRWAHY025": 90,
    "MTRWAITWH7": 90, "MTRWAIT016": 60,
    "MTRWAKAWH5": 90, "MTRWAAEWH6": 90,
    "MOD-WTR-IND-A": 90, "MOD-WTR-IND-B": 90, "MOD-WTR-IND-C": 60,
}
DEFAULT_WARNING_TO_REPLACEMENT_DAYS = 90
RUL_OPTIMISTIC_MULT = 0.5
RUL_CONSERVATIVE_MULT = 1.5
PROCUREMENT_SAFETY_BUFFER = 0.20
BATTERY_HISTORY_DAYS = 90

# Timeline bands (days → action)
TIMELINE_DAYS_BANDS = [
    (0,      "Overdue — replace now"),
    (30,     "0–30 days"),
    (90,     "30–90 days"),
    (180,    "90–180 days"),
    (365,    "180–365 days"),
    (999999, "> 1 year"),
]
PROCUREMENT_QUARTERS = 4

TIMELINE_BANDS = [
    (40, "0–2 weeks"),
    (25, "2–4 weeks"),
    (10, "4–12 weeks"),
    (0,  "12+ weeks / monitor"),
]

# Signal contract (now includes Account status)
SIGNAL_SCHEMA_V1 = [
    "Meter (MSN)", "Risk", "Score", "Timeline (weeks)", "Timeline band", "Failed", "Battery low",
    "Brand", "Model", "Contract account", "Premise type", "Connection object",
    "Lat", "Lon", "Age (years)", "Age basis", "Account status", "Why",
]
WRITE_SIGNALS_INDEX = False
SIGNALS_INDEX = "a4_meter_signals"
SIGNALS_RUN_FIELD = "run_at"

FLOW = {
 "sources": [
  ["HES", "wm_alarm-*", "Water-meter alarms"],
  ["HES", "ami-wat-daily-readings", "Daily reads and read gaps per meter"],
  ["HES", "wmamiagg*", "Installed meters per model"],
  ["HES", "activeaccountupd-2026", "Installation date, account status, move-out date, region"],
 ],
 "steps": [
  "Count meters with each health alarm in the last 7 days",
  "Score every alarmed meter: battery, temporary, temperature and air alarms, read gaps",
  "Enrich: brand from USN, tamper/comms flags, installation date (active accounts / SAP / demo hash)",
  "Suppress moved-out accounts from the replacement list (account status from active accounts)",
  "Compute installation-date timeline: install_date + expected life − NOW",
  "Compute battery-alarm timeline (secondary): first battery alarm + warning period",
  "Rank meters to replace before failure; forecast fleet demand",
  "Emit A4 → A6 signal table (incl. Account status)"
 ],
 "outputs": [
  "Weekly replacement list email",
  "Dashboard KPIs, charts and drill-down lists",
  "Fleet replacement forecast",
  "A4 → A6 signal feed"
 ]
}

# ==LOGIC==
# ═══════════════════════════════ LOGIC ═══════════════════════════════

def _phrase_query(cls, field):
    return {"bool": {"should": [{"match_phrase": {field: p}} for p in ALARM_PHRASES[cls]],
                     "minimum_should_match": 1}}

def _extra_phrase_query(cls, field):
    return {"bool": {"should": [{"match_phrase": {field: p}} for p in EXTRA_ALARM_PHRASES[cls]],
                     "minimum_should_match": 1}}

def _meta(bucket):
    return (docs({"hits": (bucket.get("meta") or {}).get("hits", {})}) or [{}])[0]

def _score(counts, gap_days):
    pts, why = 0, []
    if counts.get("Battery low"):
        pts += POINTS_BATTERY + min(CAP_BATTERY_EXTRA, POINTS_PER_BATTERY_ALARM * counts["Battery low"])
        why.append(f"battery low ×{counts['Battery low']}")
    for cls, per, cap, label in (("Temporary error", POINTS_PER_TEMPORARY, CAP_TEMPORARY, "temporary error"),
                                 ("Temperature error", POINTS_PER_TEMPERATURE, CAP_TEMPERATURE, "temperature error"),
                                 ("Air in pipe", POINTS_PER_AIR, CAP_AIR, "air in pipe")):
        n = counts.get(cls) or 0
        if n:
            pts += min(cap, per * n)
            why.append(f"{label} ×{n}")
    if gap_days:
        pts += min(CAP_GAP, POINTS_PER_GAP_DAY * int(gap_days))
        why.append(f"{int(gap_days)} d without a read")
    return pts, why

def _s(v):
    return None if v in (None, "") else str(v)

def _latlon(v):
    try:
        if isinstance(v, dict):
            lat, lon = float(v.get("lat")), float(v.get("lon"))
        elif isinstance(v, (list, tuple)) and len(v) == 2:
            lon, lat = float(v[0]), float(v[1])
        elif isinstance(v, str) and "," in v:
            lat, lon = (float(x) for x in v.split(",", 1))
        else:
            return None
    except (TypeError, ValueError):
        return None
    return (round(lat, 6), round(lon, 6)) if -90 <= lat <= 90 and -180 <= lon <= 180 and (lat or lon) else None

def _brand_from_usn(usn):
    if not usn:
        return None
    p = str(usn)[:USN_BRAND_PREFIX_LEN].upper()
    return BRAND_NAMES.get(p, p) if p else None

def _demo_install_date(msn, usn, model):
    if msn in DEMO_DATE_OVERRIDES:
        return NOW - timedelta(days=DEMO_DATE_OVERRIDES[msn] * 365.25)
    seed = int(hashlib.md5(f"{usn}|{model}".encode()).hexdigest()[:8], 16)
    years_ago = (seed % (DEMO_INSTALL_AGE_SPAN_YEARS * 100)) / 100.0
    return NOW - timedelta(days=years_ago * 365.25)

def _demo_manufacture_date(install_date):
    return install_date - timedelta(days=DEMO_MANUFACTURE_TO_INSTALL_DAYS)

def _demo_warranty_end(install_date, model):
    years = MODEL_WARRANTY_YEARS.get(model, DEFAULT_WARRANTY_YEARS)
    return install_date + timedelta(days=years * 365.25)

def _load_accounts(es, msns):
    """Read InstallationDate, Status, MoveOutDate, RegionName, District, PremiseTypeEN, AccountClass
    from `activeaccountupd-2026` keyed on `MeterNumber.keyword` = MSN. Returns {msn: {...}}."""
    if not msns:
        return {}
    out = {}
    for i in range(0, len(msns), ACCOUNTS_BATCH):
        part = [str(m) for m in msns[i:i + ACCOUNTS_BATCH]]
        r = es.try_search(INDEX_ACCOUNTS, {
            "size": 0,
            "query": {"bool": {"filter": [{"terms": {ACCOUNTS_FIELD_METER: part}}]}},
            "aggs": {"m": {"terms": {"field": ACCOUNTS_FIELD_METER, "size": len(part)},
                           "aggs": {"top": {"top_hits": {"size": 1, "sort": [{"SyncDate": "desc"}],
                                                          "_source": [
                                                              "MeterNumber", "InstallationDate",
                                                              "Status", "MoveOutDate",
                                                              "RegionName", "District",
                                                              "PremiseTypeEN", "AccountClass",
                                                              "AccountNumber"
                                                          ]}}}}}}})
        if r is None:
            break
        for b in buckets(agg(r, "m")):
            src = (docs({"hits": (b.get("top") or {}).get("hits", {})}) or [{}])[0]
            if src:
                out[str(b["key"])] = src
    return out

def _account_suppressed(acct):
    """True when the account is moved-out / inactive — should be suppressed from replacement list."""
    if not acct:
        return False
    st = str(acct.get("Status") or "").upper()
    if st in ("INACTIVE", "DISCONNECTED", "CLOSED", "TERMINATED"):
        return True
    mo = parse_dt(acct.get("MoveOutDate"))
    if mo and mo.year < 9000 and mo <= NOW:
        return True
    return False

def _enrich_dates(msn, meta, sap_es, acct):
    """Resolve install / manufacture / warranty dates.
    Priority: active-account InstallationDate > SAP > deterministic demo hash."""
    model = str(meta.get("MaterialCode") or "")
    life_years = MODEL_EXPECTED_LIFE_YEARS.get(model, DEFAULT_EXPECTED_LIFE_YEARS)
    warranty_years = MODEL_WARRANTY_YEARS.get(model, DEFAULT_WARRANTY_YEARS)

    # 1. Real installation date from active accounts
    if acct:
        real_install = parse_dt(acct.get("InstallationDate"))
        if real_install:
            age_years = (NOW - real_install).days / 365.25
            return {
                "install_date": real_install,
                "manufacture_date": real_install - timedelta(days=DEMO_MANUFACTURE_TO_INSTALL_DAYS),
                "warranty_end": real_install + timedelta(days=warranty_years * 365.25),
                "life_years": life_years,
                "age_years": round(age_years, 2),
                "age_ratio": round(age_years / life_years, 2),
                "basis": "active account InstallationDate",
            }

    # 2. SAP path (inert until SAP connected)
    if not DEMO_DATES and SAP_INSTALL_DATE_AVAILABLE and sap_es is not None:
        sap_install = None
        if sap_install:
            age_years = (NOW - sap_install).days / 365.25
            return {
                "install_date": sap_install,
                "manufacture_date": sap_install - timedelta(days=DEMO_MANUFACTURE_TO_INSTALL_DAYS),
                "warranty_end": sap_install + timedelta(days=warranty_years * 365.25),
                "life_years": life_years,
                "age_years": round(age_years, 2),
                "age_ratio": round(age_years / life_years, 2),
                "basis": "SAP install date",
            }

    # 3. Demo hash fallback
    usn = str(meta.get("USN") or "")
    install = _demo_install_date(msn, usn, model)
    age_years = (NOW - install).days / 365.25
    return {
        "install_date": install,
        "manufacture_date": _demo_manufacture_date(install),
        "warranty_end": _demo_warranty_end(install, model),
        "life_years": life_years,
        "age_years": round(age_years, 2),
        "age_ratio": round(age_years / life_years, 2),
        "basis": "demo — deterministic hash",
    }

def _install_based_rul(dates):
    """Replacement deadline = install_date + expected_life.
    Warranty is a SEPARATE informational flag, NOT the replacement deadline."""
    install = dates["install_date"]
    life_years = dates["life_years"]
    expected_life_end = install + timedelta(days=life_years * 365.25)
    warranty_end = dates["warranty_end"]
    days_to = (expected_life_end - NOW).days
    band = _timeline_band(days_to)
    return {
        "days": int(days_to),
        "date": expected_life_end.date(),
        "band": band,
        "basis": dates["basis"],
        "effective_end_source": "life",
        "warranty_active": warranty_end > NOW,
    }

def _timeline(score, age_ratio=None):
    for min_score, label in TIMELINE_BANDS:
        if score >= min_score:
            return label
    return TIMELINE_BANDS[-1][1]

def _timeline_band(days):
    if days is None:
        return "—"
    for threshold, label in TIMELINE_DAYS_BANDS:
        if days <= threshold:
            return label
    return TIMELINE_DAYS_BANDS[-1][1]

def _battery_rul(msn, meta, first_bat_90d):
    if first_bat_90d is None:
        return {"days": None, "date": None, "basis": "no battery alarm in 90d",
                "model": meta.get("MaterialCode"), "p10_days": None, "p90_days": None}
    model = str(meta.get("MaterialCode") or "")
    life_days = MODEL_WARNING_TO_REPLACEMENT_DAYS.get(model, DEFAULT_WARNING_TO_REPLACEMENT_DAYS)
    days_since = (NOW - first_bat_90d).days
    days_to = life_days - days_since
    return {"days": int(days_to), "date": (NOW + timedelta(days=days_to)).date(),
            "basis": "model default", "model": model,
            "p10_days": int(days_to * RUL_OPTIMISTIC_MULT),
            "p90_days": int(days_to * RUL_CONSERVATIVE_MULT)}

def _procurement_forecast(bat_meters):
    out = {}
    today = NOW.date()
    q_start = today.replace(month=((today.month - 1) // 3) * 3 + 1, day=1)
    for i in range(PROCUREMENT_QUARTERS):
        q = q_start + timedelta(days=91 * i)
        q_end = q + timedelta(days=91)
        label = f"Q{(q.month - 1) // 3 + 1} {q.year}"
        in_band = [s for s in bat_meters if s["rul"].get("date") and q <= s["rul"]["date"] < q_end]
        days_to_q_end = (q_end - today).days
        p10 = sum(1 for s in in_band if s["rul"].get("p10_days") is not None and s["rul"]["p10_days"] <= days_to_q_end)
        p90 = sum(1 for s in in_band if s["rul"].get("p90_days") is not None and s["rul"]["p90_days"] <= days_to_q_end)
        out[label] = {"count": len(in_band), "p10": p10, "p90": p90,
                      "buffer": round(len(in_band) * (1 + PROCUREMENT_SAFETY_BUFFER))}
    return out

def _fleet_demand(installed, models):
    out = []
    for b in models:
        m = str(b["key"])
        base = installed.get(m) or 0
        if not base:
            continue
        life = MODEL_EXPECTED_LIFE_YEARS.get(m, DEFAULT_EXPECTED_LIFE_YEARS)
        annual = base / life
        out.append([m, fmt_num(base), life, fmt_num(round(annual)),
                    fmt_num(round(annual / 12)), fmt_num(round(annual / 52))])
    out.sort(key=lambda r: -(num(str(r[3]).replace(",", "")) or 0))
    return out

def _extra_class_counts(bucket):
    out, cls = {}, bucket.get("xcls") or {}
    for k in EXTRA_ALARM_PHRASES:
        b = cls.get(k)
        if b:
            out[k] = int(b.get("doc_count", 0) or 0)
    return out

def merge_meters(top, extra):
    seen = {str(b["key"]) for b in top}
    return top + [b for b in extra if str(b["key"]) not in seen]

def build(servers):
    rep = Report(AGENT_TITLE)

    es = pick_elastic(servers, *SERVER_KEYWORDS)
    alarm_es = es
    alarm_srv = pick_server(servers, *ALARM_SERVER_KEYWORDS, required=False)
    if alarm_srv is not None and alarm_srv is not es.server:
        try:
            alarm_es = Elastic(alarm_srv)
        except MCPError:
            alarm_es = es

    f_desc = alarm_es.resolve(INDEX_ALARM, "AlarmDescription", default="AlarmDescription")
    f_at = alarm_es.resolve(INDEX_ALARM, "CreatedAt", default="CreatedAt")
    f_msn = alarm_es.resolve(INDEX_ALARM, "MSN.keyword", default="MSN.keyword")
    f_model = alarm_es.resolve(INDEX_ALARM, "MaterialCode.keyword", default="MaterialCode.keyword")
    meta_src = ["MSN", "USN", "ContractAccount", "PremiseType", "MaterialCode", "AccountClassDesc",
                "MaeterStatus", "geoloc", "ConnectionObject"]

    stage("freshness check")
    s0 = alarm_es.search(INDEX_ALARM, {"size": 0, "aggs": {"latest": {"max": {"field": f_at}}}})
    latest = parse_dt((agg(s0, "latest") or {}).get("value_as_string") or val(agg(s0, "latest")))
    if latest is None:
        raise MCPError(f"{INDEX_ALARM}: no alarms")
    if age_hours(latest) > STALE_AFTER_HOURS:
        rep.banner.append(f"DATA STALE — latest meter alarm {fmt_dt(latest)}")
    end = (latest + timedelta(seconds=1)).isoformat()
    win = rng(f_at, gte=(latest - timedelta(days=HEALTH_WINDOW_DAYS)).isoformat(), lt=end)
    bat_hist = rng(f_at, gte=(latest - timedelta(days=BATTERY_HISTORY_DAYS)).isoformat(), lt=end)
    classes = {c: _phrase_query(c, f_desc) for c in ALARM_PHRASES}
    extra_classes = {c: _extra_phrase_query(c, f_desc) for c in EXTRA_ALARM_PHRASES}
    health = {"bool": {"should": [classes[c] for c in HEALTH_CLASSES], "minimum_should_match": 1}}

    def q_overview():
        return alarm_es.search(INDEX_ALARM, {
            "size": 0, "track_total_hits": True, "query": {"bool": {"filter": [win]}},
            "aggs": {"cls": {"filters": {"filters": classes}, "aggs": {
                "m": {"cardinality": {"field": f_msn, "precision_threshold": 40000}}}}}})

    def meter_body(filters, size):
        return {"size": 0, "query": {"bool": {"filter": [win, health] + filters}},
                "aggs": {"m": {"terms": {"field": f_msn, "size": size},
                               "aggs": {"cls": {"filters": {"filters": {c: classes[c] for c in HEALTH_CLASSES}}},
                                        "xcls": {"filters": {"filters": extra_classes}},
                                        "first_battery": {"filter": classes["Battery low"],
                                                          "aggs": {"t": {"min": {"field": f_at}}}},
                                        "meta": {"top_hits": {"size": 1, "_source": meta_src,
                                                              "sort": [{f_at: "desc"}]}}}}}}

    def q_meters():
        return alarm_es.search(INDEX_ALARM, meter_body([], METERS_SCANNED))

    def q_battery():
        return alarm_es.search(INDEX_ALARM, {"size": 0, "track_total_hits": True,
                                             "query": {"bool": {"filter": [win, classes["Battery low"]]}},
                                             "aggs": {"n": {"cardinality": {"field": f_msn, "precision_threshold": 40000}},
                                                      "m": {"terms": {"field": f_msn, "size": BATTERY_SCANNED}}}})

    def q_failed():
        return alarm_es.search(INDEX_ALARM, {"size": 0,
                                             "query": {"bool": {"filter": [win, classes["Hardware failure"]]}},
                                             "aggs": {"n": {"cardinality": {"field": f_msn, "precision_threshold": 40000}},
                                                      "m": {"terms": {"field": f_msn, "size": FAILED_SCANNED,
                                                                      "order": {"last": "desc"}},
                                                            "aggs": {"last": {"max": {"field": f_at}},
                                                                     "first": {"min": {"field": f_at}},
                                                                     "meta": {"top_hits": {"size": 1, "_source": meta_src}}}}}})

    def q_models():
        return alarm_es.search(INDEX_ALARM, {
            "size": 0, "query": {"bool": {"filter": [win]}},
            "aggs": {"model": {"terms": {"field": f_model, "size": 15},
                               "aggs": {"alarmed": {"cardinality": {"field": f_msn}},
                                        "failed": {"filter": classes["Hardware failure"],
                                                   "aggs": {"m": {"cardinality": {"field": f_msn}}}},
                                        "battery": {"filter": classes["Battery low"],
                                                    "aggs": {"m": {"cardinality": {"field": f_msn}}}}}}}})

    res = run_parallel({"health overview": q_overview, "meter scores": q_meters, "battery-low meters": q_battery,
                        "hardware failures": q_failed, "model view": q_models}, rep)

    mb = buckets(agg(res.get("meter scores") or {}, "m"))
    bat_res = res.get("battery-low meters") or {}
    bat_ids = [str(b["key"]) for b in buckets(agg(bat_res, "m"))]
    bat_total = int(val(agg(bat_res, "n"), 0) or 0)
    missing = [k for k in bat_ids if k not in {str(b["key"]) for b in mb}]
    if missing:
        extra = []
        for i in range(0, len(missing), 1000):
            part = missing[i:i + 1000]
            r = alarm_es.try_search(INDEX_ALARM, meter_body([{"terms": {f_msn: part}}], len(part)))
            if r is None:
                break
            extra += buckets(agg(r, "m"))
        mb = merge_meters(mb, extra)

    ids = [str(b["key"]) for b in mb]
    gaps = {}
    if ids:
        g = es.try_search(INDEX_READS, {
            "size": 0, "query": {"bool": {"filter": [{"terms": {"meter_id.keyword": ids}}]}},
            "aggs": {"m": {"terms": {"field": "meter_id.keyword", "size": len(ids)},
                           "aggs": {"gap": {"top_hits": {"size": 1, "_source": ["consecutive_gap_days"],
                                                         "sort": [{"exception_date": "desc"}]}}}}}})
        if g is not None:
            gaps = {str(b["key"]): float(((((b.get("gap") or {}).get("hits") or {}).get("hits") or [{}])[0]
                                         .get("_source") or {}).get("consecutive_gap_days") or 0)
                    for b in buckets(agg(g, "m"))}

    models = buckets(agg(res.get("model view") or {}, "model"))
    installed = {}
    if models:
        idx = es.pattern_for("wmamiagg", default=INDEX_AGG)
        f_mat = es.resolve(idx, "MATERIALCODE.keyword", default="MATERIALCODE.keyword")
        f_mno = es.resolve(idx, "MeterNo.keyword", default="MeterNo.keyword")
        d = es.try_search(idx, {
            "size": 0, "query": {"bool": {"filter": [{"terms": {f_mat: [str(b["key"]) for b in models]}}]}},
            "aggs": {"model": {"terms": {"field": f_mat, "size": len(models)},
                               "aggs": {"m": {"cardinality": {"field": f_mno, "precision_threshold": 40000}}}}}})
        if d is not None:
            installed = {str(b["key"]): int(sub(b, "m", 0) or 0) for b in buckets(agg(d, "model"))}

    first_bat_90d = {}
    if ids:
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            r = alarm_es.try_search(INDEX_ALARM, {
                "size": 0,
                "query": {"bool": {"filter": [{"terms": {f_msn: part}}, bat_hist, classes["Battery low"]]}},
                "aggs": {"m": {"terms": {"field": f_msn, "size": len(part)},
                               "aggs": {"first": {"min": {"field": f_at}}}}}})
            if r is None:
                break
            for b in buckets(agg(r, "m")):
                dt = parse_dt((b.get("first") or {}).get("value_as_string"))
                if dt:
                    first_bat_90d[str(b["key"])] = dt

    # ── Load active-account records (InstallationDate, Status, MoveOutDate, RegionName, etc.) ──
    accounts = _load_accounts(es, ids)
    if accounts:
        decision("active accounts loaded",
                 f"{len(accounts)} of {len(ids)} scored meters matched {INDEX_ACCOUNTS} by MeterNumber")
    else:
        rep.issue(f"{INDEX_ACCOUNTS} not readable or empty: Logic A falls back to demo installation dates; "
                  f"account status filter is not applied.")

    ov = {b["key"]: b for b in buckets(agg(res.get("health overview") or {}, "cls"))}
    orows, chart = [], []
    for cls in ALARM_PHRASES:
        b = ov.get(cls)
        if not b:
            continue
        m = int(sub(b, "m", 0) or 0)
        orows.append([cls, fmt_num(m), fmt_num(b["doc_count"])])
        chart.append((cls, m))
    rep.section(f"1. Fleet health — alarmed meters, last {HEALTH_WINDOW_DAYS} days ending {fmt_dt(latest, False)}",
                md_table(["Alarm class", f"Meters ({HEALTH_WINDOW_DAYS} d)", f"Alarms ({HEALTH_WINDOW_DAYS} d)"], orows))
    rep.chart(f"Meters with each health alarm ({HEALTH_WINDOW_DAYS} d)", "bar", chart, y="Meters",
              drill={"Hardware failure": "failed"})

    scored = []
    suppressed_accounts = 0
    for b in mb:
        counts = {c: int(x["doc_count"]) for c, x in ((x["key"], x) for x in buckets(b.get("cls")))}
        gap = gaps.get(str(b["key"]))
        pts, why = _score(counts, gap)
        m = _meta(b)
        if suppressed(b["key"]) or suppressed(m.get("ContractAccount", "")):
            STATS["suppressed_rows"] += 1
            continue
        acct = accounts.get(str(b["key"]))
        if _account_suppressed(acct):
            suppressed_accounts += 1
            continue
        first_bat = parse_dt(((b.get("first_battery") or {}).get("t") or {}).get("value_as_string"))
        scored.append({"pts": pts, "msn": str(b["key"]), "meta": m, "why": why, "first_bat": first_bat,
                       "counts": counts, "alarms": int(b["doc_count"]), "gap": int(gap) if gap else 0,
                       "acct": acct or {}, "_bucket": b})
    if suppressed_accounts:
        decision("moved-out accounts suppressed",
                 f"{suppressed_accounts} alarmed meters had INACTIVE/DISCONNECTED status or past MoveOutDate and were excluded")
    scored.sort(key=lambda s: -s["pts"])

    sap_es = None
    if SAP_INSTALL_DATE_AVAILABLE:
        srv = pick_server(servers, *SAP_SERVER_KEYWORDS, required=False)
        if srv is not None:
            try:
                sap_es = Elastic(srv)
            except MCPError:
                sap_es = None

    for s in scored:
        s["brand"] = _brand_from_usn(s["meta"].get("USN")) if ENRICHERS.get("brand_from_usn") else None
        s["dates"] = _enrich_dates(s["msn"], s["meta"], sap_es, s.get("acct") or {})
        s["install_rul"] = _install_based_rul(s["dates"])
        s["timeline"] = _timeline(s["pts"], s["dates"].get("age_ratio"))
        first_bat_eff = first_bat_90d.get(s["msn"], s["first_bat"])
        s["first_bat_effective"] = first_bat_eff
        s["rul"] = _battery_rul(s["msn"], s["meta"], first_bat_eff)
        s["timeline_band"] = s["install_rul"]["band"]
        s["xcounts"] = _extra_class_counts(s.get("_bucket") or {})
        if ENRICHERS.get("tamper") and s["xcounts"].get("Tamper"):
            s["why"].append(f"tamper ×{s['xcounts']['Tamper']}")
        if ENRICHERS.get("comms") and s["xcounts"].get("Comms"):
            s["why"].append(f"comms ×{s['xcounts']['Comms']}")
        s["account_status"] = str(s.get("acct", {}).get("Status") or "—")

    if DEMO_DATES and not accounts:
        rep.issue(f"Demo mode is active (DEMO_DATES=True): installation dates are deterministic placeholders "
                  f"(hash of USN + model across 0–{DEMO_INSTALL_AGE_SPAN_YEARS} years). Set DEMO_DATES = False and "
                  f"SAP_INSTALL_DATE_AVAILABLE = True once SAP is connected.")
    elif ENRICHERS.get("battery_life") and not SAP_INSTALL_DATE_AVAILABLE and not accounts:
        rep.issue("Battery age is not estimated: no active-account InstallationDate and no SAP install date.")

    high = [s for s in scored if s["pts"] >= HIGH_RISK_SCORE]
    medium = [s for s in scored if MEDIUM_RISK_SCORE <= s["pts"] < HIGH_RISK_SCORE]

    def band(pts):
        return "High" if pts >= HIGH_RISK_SCORE else ("Medium" if pts >= MEDIUM_RISK_SCORE else "Low")

    rows = [[s["msn"], s["meta"].get("USN"), s["meta"].get("ContractAccount"), s["meta"].get("PremiseType"),
             s["meta"].get("MaterialCode"), s["brand"] or "—", s["pts"], s["timeline_band"],
             "; ".join(s["why"]), fmt_dt(s["first_bat_effective"], False) if s["first_bat_effective"] else "—"]
            for s in scored[:LIST_LIMIT]]
    rep.section("2. Replace before failure — highest health scores",
                md_table(["Meter (MSN)", "Module (USN)", "Contract account", "Premise type", "Model", "Brand",
                          "Score", "Timeline band", "Why", f"First battery alarm ({BATTERY_HISTORY_DAYS} d)"],
                         rows, LIST_LIMIT, len(scored)))
    rep.chart("Scored meters by risk band", "donut",
              [("High", len(high)), ("Medium", len(medium)), ("Low", len(scored) - len(high) - len(medium))],
              drill={"High": "high_risk", "Medium": "medium_risk"})

    def drow(s):
        m = s["meta"]
        acct = s.get("acct") or {}
        return [s["msn"], _s(m.get("USN")), _s(m.get("ContractAccount")), _s(m.get("PremiseType")),
                _s(m.get("MaterialCode")), s["brand"] or "—", s["pts"], band(s["pts"]),
                s["timeline_band"], s["timeline"], s["dates"].get("age_years"),
                s["dates"].get("age_ratio"), s["dates"].get("basis"),
                "Y" if s["install_rul"].get("warranty_active") else "N",
                s.get("account_status") or "—",
                _s(acct.get("RegionName")), _s(acct.get("District")), _s(acct.get("PremiseTypeEN")),
                "; ".join(s["why"]),
                fmt_dt(s["first_bat_effective"], False) if s["first_bat_effective"] else None,
                s["alarms"], s["gap"] or None, _s(m.get("AccountClassDesc")), _s(m.get("MaeterStatus"))]

    dcols = ["Meter (MSN)", "Module (USN)", "Contract account", "Premise type", "Model", "Brand", "Score", "Risk",
             "Timeline band", "Score timeline", "Age (yr)", "Age ratio", "Basis", "Warranty active",
             "Account status", "Region", "District (account)", "Premise (account)", "Why",
             "First battery alarm", f"Alarms ({HEALTH_WINDOW_DAYS} d)", "Days without a read",
             "Account class", "Meter status"]

    rep.detail("high_risk", "High-risk meters", dcols, [drow(s) for s in high],
               note=f"Health score {HIGH_RISK_SCORE} or more: replace before failure.")
    rep.detail("medium_risk", "Medium-risk meters", dcols, [drow(s) for s in medium],
               note=f"Health score {MEDIUM_RISK_SCORE} to {HIGH_RISK_SCORE - 1}: watch.")
    rep.detail("scored", "Meters scored", dcols, [drow(s) for s in scored],
               note="Every meter that received a health score in this run.")

    fr = res.get("hardware failures") or {}
    failed_n = int(val(agg(fr, "n"), 0) or 0)
    frows, fdetail = [], []
    for b in buckets(agg(fr, "m")):
        m = _meta(b)
        first = fmt_dt(parse_dt((b.get("first") or {}).get("value_as_string")), False)
        last = fmt_dt(parse_dt((b.get("last") or {}).get("value_as_string")), False)
        frows.append([b["key"], m.get("USN"), m.get("ContractAccount"), m.get("PremiseType"),
                      m.get("MaterialCode"), first, last])
        fdetail.append([str(b["key"]), _s(m.get("USN")), _s(m.get("ContractAccount")), _s(m.get("PremiseType")),
                        _s(m.get("MaterialCode")), first, last, int(b["doc_count"]), _s(m.get("AccountClassDesc")),
                        _s(m.get("MaeterStatus"))])
    rep.section(f"3. Replace now — permanent hardware failure in the last {HEALTH_WINDOW_DAYS} days",
                md_table(["Meter (MSN)", "Module (USN)", "Contract account", "Premise type", "Model",
                          "First alarm", "Latest alarm"], frows, 20, failed_n))
    rep.detail("failed", f"Hardware failures ({HEALTH_WINDOW_DAYS} d)",
               ["Meter (MSN)", "Module (USN)", "Contract account", "Premise type", "Model", "First alarm",
                "Latest alarm", f"Failure alarms ({HEALTH_WINDOW_DAYS} d)", "Account class", "Meter status"],
               fdetail, total=failed_n)

    mrows, mchart = [], []
    for b in models:
        k = str(b["key"])
        alarmed = int(sub(b, "alarmed", 0) or 0)
        failed = int(val(agg({"aggregations": b}, "failed", "m"), 0) or 0)
        battery = int(val(agg({"aggregations": b}, "battery", "m"), 0) or 0)
        base = installed.get(k) or 0
        rate = (failed / base * 100) if base else None
        mrows.append([k, fmt_num(base) if base else "—", fmt_num(alarmed), fmt_num(failed), fmt_num(battery),
                      fmt_pct(rate, 2) if rate is not None else "—"])
        if rate is not None:
            mchart.append((k, round(rate, 2)))
    mrows.sort(key=lambda r: -(num(str(r[5]).rstrip("%"), 0) or 0))
    rep.section(f"4. Failure by meter model ({HEALTH_WINDOW_DAYS} days)",
                md_table(["Model (material)", "Installed meters", "Alarmed meters", "Hardware failures", "Battery low",
                          "Failure rate"], mrows))

    all_with_dates = [s for s in scored if s["dates"].get("install_date")]
    if all_with_dates:
        band_rows = []
        for _, label in TIMELINE_DAYS_BANDS:
            group = [s for s in all_with_dates if s["timeline_band"] == label]
            if not group:
                continue
            models_in = sorted({s["meta"].get("MaterialCode") or "?" for s in group})
            band_rows.append([label, fmt_num(len(group)),
                              ", ".join(models_in[:5]) + ("…" if len(models_in) > 5 else "")])
        rep.section("5c. Replacement timeline — installation-date based (Logic A)",
                    md_table(["Timeline band", "Meters", "Models"], band_rows)
                    + f"\n\n_Estimated from each meter's installation date + expected life. "
                      + ("DEMO MODE: dates are placeholders (hash of USN+model). " if DEMO_DATES else "Source: SAP install date. ")
                      + "Warranty is a separate informational flag, not the replacement deadline._")
        rep.chart("Meters by installation-date timeline band", "bar",
                  [(label, len([s for s in all_with_dates if s["timeline_band"] == label]))
                   for _, label in TIMELINE_DAYS_BANDS], y="Meters")

    bat_meters = [s for s in scored if s["counts"].get("Battery low") and s["rul"]["days"] is not None]
    if bat_meters:
        fq = _procurement_forecast(bat_meters)
        qrows = [[label, fmt_num(v["count"]), fmt_num(v["p10"]), fmt_num(v["p90"]), fmt_num(v["buffer"])]
                 for label, v in fq.items()]
        rep.section("5d. Quarterly procurement forecast (battery-alarm based)",
                    md_table(["Quarter", "Expected replacements (P50)", "P10 (optimistic)", "P90 (conservative)",
                              f"Recommended (+{int(PROCUREMENT_SAFETY_BUFFER*100)}% buffer)"], qrows))

    demand_rows = _fleet_demand(installed, models)
    if demand_rows:
        rep.section("5e. Fleet replacement forecast — uniform distribution assumption",
                    md_table(["Model", "Installed meters", "Expected life (yr)", "Annual demand", "Monthly", "Weekly"],
                             demand_rows))

    failed_ids = {str(b["key"]) for b in buckets(agg(fr, "m"))}

    def _signal_row(s):
        m, ll = s["meta"], _latlon(s["meta"].get("geoloc"))
        d = s["dates"]
        return [s["msn"], band(s["pts"]), s["pts"], s["timeline"], s["timeline_band"],
                "Y" if s["msn"] in failed_ids else "N",
                "Y" if s["counts"].get("Battery low") else "N",
                _s(s.get("brand")), _s(m.get("MaterialCode")), _s(m.get("ContractAccount")),
                _s(m.get("PremiseType")), _s(m.get("ConnectionObject")),
                ll[0] if ll else None, ll[1] if ll else None,
                d.get("age_years"), d.get("basis"), s.get("account_status") or "—", "; ".join(s["why"])]

    sig_rows = [_signal_row(s) for s in scored]
    rep.detail("signals", "Meter signals for Field Visit Prioritiser (A4 → A6 contract v1)",
               SIGNAL_SCHEMA_V1, sig_rows,
               note="Versioned handoff to Agent 6. A6 applies its own dispatch rules.")

    bat = int(sub(ov.get("Battery low") or {}, "m", 0) or 0) if ov.get("Battery low") else 0
    overdue_battery = sum(1 for s in bat_meters if s["rul"]["days"] is not None and s["rul"]["days"] <= 0)
    overdue_install = sum(1 for s in all_with_dates if s["install_rul"]["days"] is not None and s["install_rul"]["days"] <= 0)
    brows = [drow(s) for s in scored if s["counts"].get("Battery low")]
    rep.detail("battery", f"Battery-low meters ({HEALTH_WINDOW_DAYS} d)", dcols, brows, total=bat)
    rep.detail("overdue_install", "Meters overdue — installation date",
               dcols, [drow(s) for s in all_with_dates if s["install_rul"]["days"] is not None and s["install_rul"]["days"] <= 0],
               note="Installation date + expected life is already in the past (warranty not used as deadline).")

    rep.kpi("high_risk", "High-risk meters", len(high), better="down")
    rep.kpi("battery", f"Battery-low meters ({HEALTH_WINDOW_DAYS} d)", bat, better="down")
    rep.kpi("medium_risk", "Medium-risk meters", len(medium), better="down")
    rep.kpi("failed", f"Hardware failures ({HEALTH_WINDOW_DAYS} d)", failed_n, better="down")
    rep.kpi("overdue_install", "Overdue meters (installation date)", overdue_install, better="down")
    rep.kpi("overdue_battery", "Overdue battery replacements", overdue_battery, better="down")
    rep.kpi("scored", "Meters scored", len(scored))

    rep.facts.update({
        "window_end": fmt_dt(latest, False), "window_days": HEALTH_WINDOW_DAYS,
        "battery_history_days": BATTERY_HISTORY_DAYS, "demo_dates_active": DEMO_DATES,
        "high_risk_meters": len(high), "medium_risk_meters": len(medium),
        "hardware_failures": failed_n, "battery_low_meters": bat,
        "overdue_install_date": overdue_install, "overdue_battery_replacements": overdue_battery,
        "meters_scored": len(scored), "signals_emitted": len(sig_rows),
        "accounts_loaded": len(accounts), "moved_out_suppressed": suppressed_accounts,
    })
    rep.subject = (f"Meter health (asset life) – {NOW.strftime('%d %b %Y')}: {fmt_num(len(high))} to replace soon, "
                   f"{fmt_num(failed_n)} failed, {fmt_num(bat)} battery low"
                   + (f", {fmt_num(overdue_install)} overdue (install date)" if overdue_install else "")
                   + (f", {fmt_num(overdue_battery)} overdue (battery)" if overdue_battery else ""))
    if rep.banner:
        rep.subject = "[DATA STALE] " + rep.subject
    rep.summary = [
        f"{fmt_num(len(high))} meters score {HIGH_RISK_SCORE}+ and should be replaced before they fail.",
        f"{fmt_num(failed_n)} meters reported permanent hardware failure in the last {HEALTH_WINDOW_DAYS} days.",
        f"{fmt_num(bat)} meters raised a battery-low alarm; {fmt_num(overdue_install)} are overdue by installation date, "
        f"{fmt_num(overdue_battery)} by battery alarm."
        + (f" {fmt_num(suppressed_accounts)} moved-out accounts were suppressed." if suppressed_accounts else ""),
    ]
    return rep

if __name__ == "__main__":
    run_agent(build, ROLE)
