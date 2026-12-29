"""
A4 · Meter Health & Replacement — LOGIC A (With Dates / Asset Life).

Uses SAP water meter master (`sap-water-meter-data`) for real installation date,
manufacturing year, manufacturer, meter stat. Handles multiple slices per serial.

SAP STAT handling:
  · INST  → installed & working → include
  · AVLB  → available, not connected to premise → suppress (unless INST also present)
  · ESTO  → in warehouse → suppress (unless INST also present)
  · DLFL  → deletion flag → ALWAYS suppress (highest priority)
  · INST wins over AVLB / ESTO duplicates
  · DLFL wins over INST

Two lifecycle clocks:
  · Battery clock: manufacturing year (CM) + expected battery life (10 yr)
  · Meter clock:   installation date (InstDate) + expected meter life (15 yr)
  · Effective replacement = min(battery, meter)

Warranty opportunity (cost-optimization):
  If warranty still active AND meter needs replacement (battery ≤ 30% or effective_days ≤ 180)
  → "Warranty Opportunity — Replace Now" — above High risk priority tier.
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
INDEX_SAP_METER = "sap-water-meter-data"
SAP_METER_FIELD_SERIAL = "Serial Number.keyword"
SAP_METER_BATCH = 500

# ── SAP meter master fields ──
SAP_FIELDS_SRC = [
    "Serial Number", "InstDate", "CM", "Manufacturer of Asset",
    "Stat", "Valid to", "Valid Fr.", "Created On"
]

# ── Stat values (from SAP business rules) ──
STAT_INST = "INST"   # installed & working → include
STAT_AVLB = "AVLB"   # available, not connected → suppress unless INST present
STAT_ESTO = "ESTO"   # in warehouse → suppress unless INST present
STAT_DLFL = "DLFL"   # deletion flag → ALWAYS suppress

# ── Account-status lookup ──
ACC_FIELD_METER = "MeterNumber"
ACC_FIELD_STATUS = "Status"
ACC_FIELD_MOVEOUT = "MoveOutDate"
ACC_FIELD_REGION = "RegionName"
ACC_FIELD_DISTRICT = "District"
ACC_FIELD_PREMISE = "PremiseTypeEN"
ACC_BATCH = 500

# ── Alarm classes ──
ALARM_PHRASES = {
    "Battery low": ["battery"],
    "Hardware failure": ["hardware failure", "permanent error"],
    "Temporary error": ["temporary error"],
    "Temperature error": ["temperature measurement"],
    "Air in pipe": ["air in pipe"],
}
HEALTH_CLASSES = ["Battery low", "Temporary error", "Temperature error", "Air in pipe"]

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
BATTERY_HISTORY_DAYS = 90

# ── Demo mode fallback ──
DEMO_DATES = True

# ── Expected life — international standards ──
MODEL_EXPECTED_LIFE_YEARS = {
    "MTRWAHY015": 15, "MTRWAHYW25": 15, "MTRWAHY025": 15,
    "MTRWAITWH7": 15, "MTRWAIT016": 15,
    "MTRWAKAWH5": 15, "MTRWAAEWH6": 15,
    "MOD-WTR-IND-A": 15, "MOD-WTR-IND-B": 15, "MOD-WTR-IND-C": 15,
}
DEFAULT_EXPECTED_LIFE_YEARS = 15

MODEL_BATTERY_LIFE_YEARS = {
    "MTRWAHY015": 10, "MTRWAHYW25": 10, "MTRWAHY025": 10,
    "MTRWAITWH7": 10, "MTRWAIT016": 8,
    "MTRWAKAWH5": 10, "MTRWAAEWH6": 10,
    "MOD-WTR-IND-A": 10, "MOD-WTR-IND-B": 10, "MOD-WTR-IND-C": 8,
}
DEFAULT_BATTERY_LIFE_YEARS = 10

# ── Warranty — proposed, pending supplier confirmation ──
WARRANTY_YEARS_PROPOSED = 5
WARRANTY_BASIS = "proposed — InstDate + 5 yr — confirm with supplier"

# ── Warranty opportunity thresholds (proposed) ──
WARRANTY_OPP_BATTERY_PCT = 30.0    # battery remaining ≤ 30% → eligible
WARRANTY_OPP_EFFECTIVE_DAYS = 180  # effective replacement ≤ 6 months
WARRANTY_OPP_EXPIRY_DAYS = 180     # warranty expiring within 6 months (context)

DEMO_INSTALL_AGE_SPAN_YEARS = 10
DEMO_MANUFACTURE_TO_INSTALL_DAYS = 90

DEMO_DATE_OVERRIDES = {
    "MTR-900111": 9.97, "MTR-900112": 9.85, "MTR-900113": 9.65,
    "MTR-900114": 9.30, "MTR-900115": 5.00,
}

# ── Composite health % — proposed weights ──
COMPOSITE_WEIGHTS = {"age": 0.30, "battery": 0.25, "comms": 0.20, "faults": 0.15, "reading": 0.10}
COMPOSITE_BASIS = "proposed weights — pending business validation"

# ── Enrichers ──
ENRICHERS = {
    "brand_from_usn": True, "tamper": True, "comms": True, "stock": False,
}
USN_BRAND_PREFIX_LEN = 3
BRAND_NAMES = {}

# ── Battery-alarm secondary timeline ──
MODEL_WARNING_TO_REPLACEMENT_DAYS = {
    "MTRWAHY015": 90, "MTRWAHYW25": 90, "MTRWAHY025": 90,
    "MTRWAITWH7": 90, "MTRWAIT016": 60,
    "MTRWAKAWH5": 90, "MTRWAAEWH6": 90,
    "MOD-WTR-IND-A": 90, "MOD-WTR-IND-B": 90, "MOD-WTR-IND-C": 60,
}
DEFAULT_WARNING_TO_REPLACEMENT_DAYS = 90

# ── Timeline bands ──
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

# ── Signal contract ──
SIGNAL_SCHEMA_V1 = [
    "Meter (MSN)", "Risk", "Score", "Timeline (weeks)", "Timeline band", "Failed", "Battery low",
    "Brand", "Model", "Contract account", "Premise type", "Connection object",
    "Lat", "Lon", "Age (years)", "Age basis", "Account status",
    "Warranty opportunity", "Why",
]
WRITE_SIGNALS_INDEX = False
SIGNALS_INDEX = "a4_meter_signals"
SIGNALS_RUN_FIELD = "run_at"

FLOW = {
 "sources": [
  ["HES", "wm_alarm-*", "Water-meter alarms"],
  ["HES", "ami-wat-daily-readings", "Daily reads and read gaps"],
  ["HES", "wmamiagg*", "Installed meters per model"],
  ["HES", "activeaccountupd-2026", "Account status, move-out date, region"],
  ["SAP", "sap-water-meter-data", "Install date, manufacturing year, manufacturer, stat"],
 ],
 "steps": [
  "Count meters with each health alarm in the last 7 days",
  "Score every alarmed meter",
  "Enrich from SAP: InstDate, CM, Manufacturer, Stat (INST wins over AVLB/ESTO; DLFL always suppressed)",
  "Two clocks — Battery (CM + 10 yr) & Meter (InstDate + 15 yr); effective = min",
  "Compute Battery Remaining %, Meter Age Health %, Composite Health %",
  "Warranty opportunity: warranty active + (battery ≤ 30% or effective ≤ 180d) → Priority 'Warranty Opportunity'",
  "Suppress moved-out accounts (activeaccountupd-2026.Status)",
  "Emit A4 → A6 signal table",
 ],
 "outputs": [
  "Weekly replacement list email",
  "Dashboard KPIs, charts and drill-down lists",
  "Warranty Opportunity — Replace Now",
  "A4 → A6 signal feed",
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

def _pick_sap_slice(docs_list):
    """Choose the SAP row to use for this serial — handles multiple slices.
    Rules (per business):
      - DLFL (deletion flag) → always suppressed
      - INST present → INST wins over AVLB / ESTO duplicates
      - No INST → AVLB / ESTO → suppress (not installed)
    Returns chosen dict with _has_inst, _has_dlfl, _all_stats."""
    if not docs_list:
        return None
    stats = [str(d.get("Stat") or "").upper() for d in docs_list]
    has_dlfl = "DLFL" in stats
    has_inst = "INST" in stats
    inst_rows = [d for d in docs_list if str(d.get("Stat") or "").upper() == "INST"]
    chosen = inst_rows[0] if inst_rows else docs_list[0]
    chosen["_has_inst"] = has_inst
    chosen["_has_dlfl"] = has_dlfl
    chosen["_all_stats"] = stats
    chosen["_slice_count"] = len(docs_list)
    return chosen

def _load_sap_meter_master(es, msns):
    """Fetch all current slices per serial (Valid to >= 9000) — up to 5 per serial."""
    if not msns:
        return {}
    out = {}
    for i in range(0, len(msns), SAP_METER_BATCH):
        part = [str(m) for m in msns[i:i + SAP_METER_BATCH]]
        query = {
            "size": 0,
            "query": {"bool": {"filter": [
                {"terms": {SAP_METER_FIELD_SERIAL: part}},
                {"range": {"Valid to": {"gte": "9000-01-01"}}}
            ]}},
            "aggs": {
                "m": {
                    "terms": {"field": SAP_METER_FIELD_SERIAL, "size": len(part)},
                    "aggs": {
                        "top": {"top_hits": {"size": 5, "_source": SAP_FIELDS_SRC}}
                    }
                }
            }
        }
        r = es.try_search(INDEX_SAP_METER, query)
        if r is None:
            break
        for b in buckets(agg(r, "m")):
            hits = (b.get("top") or {}).get("hits") or {}
            docs_list = docs({"hits": hits})
            chosen = _pick_sap_slice(docs_list)
            if chosen:
                out[str(b["key"])] = chosen
    return out

def _load_accounts(es, msns):
    if not msns:
        return {}
    out = {}
    src_fields = ["MeterNumber", "AccountNumber", "Status", "MoveOutDate",
                  "RegionName", "District", "PremiseTypeEN", "AccountClass"]
    for i in range(0, len(msns), ACC_BATCH):
        part = [str(m) for m in msns[i:i + ACC_BATCH]]
        q = {
            "size": 0,
            "query": {"bool": {"filter": [{"terms": {ACC_FIELD_METER: part}}]}},
            "aggs": {"m": {"terms": {"field": ACC_FIELD_METER, "size": len(part)},
                           "aggs": {"top": {"top_hits": {"size": 1, "sort": [{"SyncDate": "desc"}],
                                                         "_source": src_fields}}}}}
        }
        r = es.try_search(INDEX_ACCOUNTS, q)
        if r is None:
            break
        for b in buckets(agg(r, "m")):
            hits = (b.get("top") or {}).get("hits") or {}
            src = (docs({"hits": hits}) or [{}])[0]
            if src:
                out[str(b["key"])] = src
    return out

def _account_suppressed(acct):
    if not acct:
        return False
    st = str(acct.get("Status") or "").upper()
    if st in ("INACTIVE", "DISCONNECTED", "CLOSED", "TERMINATED"):
        return True
    mo = parse_dt(acct.get("MoveOutDate"))
    if mo and mo.year < 9000 and mo <= NOW:
        return True
    return False

def _stat_suppressed(sap_meter):
    """Per business rules:
      - DLFL (deletion flag) → always suppress (highest priority)
      - INST present → include (INST wins over AVLB / ESTO duplicates)
      - Only AVLB / ESTO (no INST) → suppress (not installed)
    """
    if not sap_meter:
        return False
    if sap_meter.get("_has_dlfl"):
        return True     # DLFL always wins
    if sap_meter.get("_has_inst"):
        return False    # INST wins over AVLB / ESTO
    return True         # no INST → AVLB / ESTO only → suppress

def _parse_manufacture_year(cm):
    try:
        y = int(str(cm).strip())
        if 1900 < y < 2100:
            return datetime(y, 1, 1, tzinfo=timezone.utc)
    except (TypeError, ValueError):
        pass
    return None

def _enrich_dates(msn, meta, sap_meter, acct):
    """Resolve dates. Priority: SAP InstDate > account InstDate > demo hash.
    CM empty → use InstDate as manufacture date (battery age = meter age)."""
    model = str(meta.get("MaterialCode") or "")
    life_years = MODEL_EXPECTED_LIFE_YEARS.get(model, DEFAULT_EXPECTED_LIFE_YEARS)
    battery_years = MODEL_BATTERY_LIFE_YEARS.get(model, DEFAULT_BATTERY_LIFE_YEARS)

    install = None
    manufacture = None
    basis = "unknown"

    if sap_meter:
        install = parse_dt(sap_meter.get("InstDate"))
        manufacture = _parse_manufacture_year(sap_meter.get("CM"))
        if install:
            basis = "SAP water-meter-data InstDate"

    if not install and acct:
        real_install = parse_dt(acct.get("InstallationDate"))
        if real_install:
            install = real_install
            basis = "active account InstallationDate"

    if not install:
        usn = str(meta.get("USN") or "")
        install = _demo_install_date(msn, usn, model)
        basis = "demo — deterministic hash"

    # CM empty → use InstDate as manufacture date (conservative — battery starts at install)
    if not manufacture:
        manufacture = install
        basis = basis + " (CM empty — using InstDate as manufacture)"

    age_years = (NOW - install).days / 365.25
    battery_age_years = (NOW - manufacture).days / 365.25

    return {
        "install_date": install,
        "manufacture_date": manufacture,
        "life_years": life_years,
        "battery_life_years": battery_years,
        "age_years": round(age_years, 2),
        "battery_age_years": round(battery_age_years, 2),
        "warranty_end": install + timedelta(days=WARRANTY_YEARS_PROPOSED * 365.25),
        "basis": basis,
        "manufacture_year": manufacture.year if manufacture else None,
        "manufacturer": _s(sap_meter.get("Manufacturer of Asset")) if sap_meter else None,
        "meter_stat": _s(sap_meter.get("Stat")) if sap_meter else None,
        "stat_all": ",".join(sap_meter.get("_all_stats", [])) if sap_meter else None,
        "slice_count": sap_meter.get("_slice_count") if sap_meter else None,
    }

def _lifecycle_metrics(dates):
    install = dates["install_date"]
    manufacture = dates["manufacture_date"]
    meter_end = install + timedelta(days=dates["life_years"] * 365.25)
    battery_end = manufacture + timedelta(days=dates["battery_life_years"] * 365.25)
    effective_end = min(meter_end, battery_end)
    meter_days = (meter_end - NOW).days
    battery_days = (battery_end - NOW).days
    effective_days = (effective_end - NOW).days

    age_pct = max(0.0, 100.0 * (1 - dates["age_years"] / dates["life_years"])) if dates["life_years"] else None
    battery_pct = max(0.0, 100.0 * (1 - dates["battery_age_years"] / dates["battery_life_years"])) if dates["battery_life_years"] else None

    return {
        "meter_end": meter_end, "battery_end": battery_end, "effective_end": effective_end,
        "meter_days": int(meter_days), "battery_days": int(battery_days),
        "days": int(effective_days), "date": effective_end.date(),
        "band": _timeline_band(effective_days),
        "basis": dates["basis"],
        "age_pct": round(age_pct, 1) if age_pct is not None else None,
        "battery_pct": round(battery_pct, 1) if battery_pct is not None else None,
        "effective_source": "battery" if battery_end <= meter_end else "meter",
        "warranty_active": dates["warranty_end"] > NOW,
        "warranty_remaining_days": (dates["warranty_end"] - NOW).days,
    }

def _warranty_opportunity(lifecycle, dates):
    """Cost-optimization: warranty active + meter needs replacement soon →
    replace NOW within warranty."""
    if not lifecycle.get("warranty_active"):
        return False
    if lifecycle.get("battery_pct") is not None and lifecycle["battery_pct"] <= WARRANTY_OPP_BATTERY_PCT:
        return True
    if lifecycle.get("days") is not None and lifecycle["days"] <= WARRANTY_OPP_EFFECTIVE_DAYS:
        return True
    return False

def _composite_health(dates, lifecycle, counts, gap_days):
    W = COMPOSITE_WEIGHTS
    A = lifecycle.get("age_pct") or 0
    B = lifecycle.get("battery_pct") or 0
    comms_n = counts.get("Comms", 0) or 0
    faults_n = (counts.get("Hardware failure", 0) or 0
                + counts.get("Temporary error", 0) or 0
                + counts.get("Temperature error", 0) or 0
                + counts.get("Air in pipe", 0) or 0)
    C = max(0, 100 - comms_n * 20)
    F = max(0, 100 - faults_n * 25)
    R = max(0, 100 - int(gap_days or 0) * 20)
    h = (W["age"] * A + W["battery"] * B + W["comms"] * C + W["faults"] * F + W["reading"] * R)
    return round(h, 1)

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
        return {"days": None, "date": None, "basis": "no battery alarm in 90d"}
    model = str(meta.get("MaterialCode") or "")
    life_days = MODEL_WARNING_TO_REPLACEMENT_DAYS.get(model, DEFAULT_WARNING_TO_REPLACEMENT_DAYS)
    days_since = (NOW - first_bat_90d).days
    days_to = life_days - days_since
    return {"days": int(days_to), "date": (NOW + timedelta(days=days_to)).date(), "basis": "model default"}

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

    # ── SAP meter master lookup — multiple slices per serial, INST wins ──
    sap_meters = _load_sap_meter_master(es, ids)
    if sap_meters:
        n_inst = sum(1 for m in sap_meters.values() if m.get("_has_inst"))
        n_dlfl = sum(1 for m in sap_meters.values() if m.get("_has_dlfl"))
        n_est = sum(1 for m in sap_meters.values() if any("ESTO" in (s or "") for s in m.get("_all_stats", [])))
        n_avlb = sum(1 for m in sap_meters.values() if any("AVLB" in (s or "") for s in m.get("_all_stats", [])))
        decision("SAP meter master loaded",
                 f"{len(sap_meters)} of {len(ids)} matched {INDEX_SAP_METER} (INST: {n_inst}, DLFL: {n_dlfl}, "
                 f"ESTO: {n_est}, AVLB: {n_avlb})")
    else:
        rep.issue(f"{INDEX_SAP_METER} not readable or empty: falling back to active account dates / demo hash")

    accounts = _load_accounts(es, ids)
    if accounts:
        decision("active accounts loaded", f"{len(accounts)} of {len(ids)} matched {INDEX_ACCOUNTS}")
    else:
        rep.issue(f"{INDEX_ACCOUNTS} not readable or empty: account status filter not applied.")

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
    suppressed_stat = 0
    for b in mb:
        counts = {c: int(x["doc_count"]) for c, x in ((x["key"], x) for x in buckets(b.get("cls")))}
        gap = gaps.get(str(b["key"]))
        pts, why = _score(counts, gap)
        m = _meta(b)
        k = str(b["key"])
        if suppressed(k) or suppressed(m.get("ContractAccount", "")):
            STATS["suppressed_rows"] += 1
            continue
        acct = accounts.get(k)
        if _account_suppressed(acct):
            suppressed_accounts += 1
            continue
        sap_meter = sap_meters.get(k)
        if _stat_suppressed(sap_meter):
            suppressed_stat += 1
            continue
        first_bat = parse_dt(((b.get("first_battery") or {}).get("t") or {}).get("value_as_string"))
        scored.append({"pts": pts, "msn": k, "meta": m, "why": why, "first_bat": first_bat,
                       "counts": counts, "alarms": int(b["doc_count"]), "gap": int(gap) if gap else 0,
                       "acct": acct or {}, "sap_meter": sap_meter or {}, "_bucket": b})
    if suppressed_accounts:
        decision("moved-out accounts suppressed", f"{suppressed_accounts} INACTIVE/DISCONNECTED suppressed")
    if suppressed_stat:
        decision("non-INST meters suppressed",
                 f"{suppressed_stat} AVLB / ESTO / DLFL meters suppressed per SAP Stat rule")

    scored.sort(key=lambda s: -s["pts"])

    for s in scored:
        s["brand"] = _brand_from_usn(s["meta"].get("USN")) if ENRICHERS.get("brand_from_usn") else None
        s["dates"] = _enrich_dates(s["msn"], s["meta"], s.get("sap_meter") or {}, s.get("acct") or {})
        s["lifecycle"] = _lifecycle_metrics(s["dates"])
        s["timeline"] = _timeline(s["pts"], s["dates"].get("age_years"))
        first_bat_eff = first_bat_90d.get(s["msn"], s["first_bat"])
        s["first_bat_effective"] = first_bat_eff
        s["rul"] = _battery_rul(s["msn"], s["meta"], first_bat_eff)
        s["timeline_band"] = s["lifecycle"]["band"]
        s["xcounts"] = _extra_class_counts(s.get("_bucket") or {})
        if ENRICHERS.get("tamper") and s["xcounts"].get("Tamper"):
            s["why"].append(f"tamper ×{s['xcounts']['Tamper']}")
        if ENRICHERS.get("comms") and s["xcounts"].get("Comms"):
            s["why"].append(f"comms ×{s['xcounts']['Comms']}")
        s["account_status"] = str(s.get("acct", {}).get("Status") or "—")
        s["composite_health"] = _composite_health(s["dates"], s["lifecycle"], s["xcounts"], s["gap"])
        s["manufacturer"] = s["dates"].get("manufacturer")
        s["manufacture_year"] = s["dates"].get("manufacture_year")
        s["meter_stat"] = s["dates"].get("meter_stat") or "—"
        s["stat_all"] = s["dates"].get("stat_all") or ""
        s["warranty_opportunity"] = _warranty_opportunity(s["lifecycle"], s["dates"])

    if DEMO_DATES and not sap_meters and not accounts:
        rep.issue(f"Demo mode is active (DEMO_DATES=True): installation dates are deterministic placeholders. "
                  f"Set DEMO_DATES = False and wire {INDEX_SAP_METER} for real dates.")

    high = [s for s in scored if s["pts"] >= HIGH_RISK_SCORE]
    medium = [s for s in scored if MEDIUM_RISK_SCORE <= s["pts"] < HIGH_RISK_SCORE]
    warranty_opps = [s for s in scored if s.get("warranty_opportunity")]

    def band(pts):
        return "High" if pts >= HIGH_RISK_SCORE else ("Medium" if pts >= MEDIUM_RISK_SCORE else "Low")

    # ── Section 2 — highest health scores ──
    rows = [[s["msn"], s["meta"].get("USN"), s["meta"].get("ContractAccount"), s["meta"].get("PremiseType"),
             s["meta"].get("MaterialCode"), s["brand"] or "—",
             s["manufacturer"] or "—", s["manufacture_year"] or "—",
             s["pts"], s["timeline_band"],
             s["lifecycle"].get("battery_pct"), s["composite_health"],
             s["meter_stat"],
             "Y" if s.get("warranty_opportunity") else "N",
             "; ".join(s["why"]), fmt_dt(s["first_bat_effective"], False) if s["first_bat_effective"] else "—"]
            for s in scored[:LIST_LIMIT]]
    rep.section("2. Replace before failure — highest health scores",
                md_table(["Meter (MSN)", "Module (USN)", "Contract account", "Premise type", "Model", "Brand",
                          "Manufacturer", "MFG Year", "Score", "Timeline band",
                          "Battery %", "Health %", "Meter Stat", "Warranty opp.",
                          "Why", f"First battery alarm ({BATTERY_HISTORY_DAYS} d)"],
                         rows, LIST_LIMIT, len(scored)))
    rep.chart("Scored meters by risk band", "donut",
              [("High", len(high)), ("Medium", len(medium)), ("Low", len(scored) - len(high) - len(medium))],
              drill={"High": "high_risk", "Medium": "medium_risk"})

    def drow(s):
        m = s["meta"]
        d = s["dates"]
        lc = s["lifecycle"]
        acct = s.get("acct") or {}
        return [s["msn"], _s(m.get("USN")), _s(m.get("ContractAccount")), _s(m.get("PremiseType")),
                _s(m.get("MaterialCode")), s["brand"] or "—",
                s["manufacturer"] or "—", s["manufacture_year"] or "—",
                d.get("install_date").date().isoformat() if d.get("install_date") else None,
                d.get("age_years"), lc.get("age_pct"),
                d.get("battery_age_years"), lc.get("battery_pct"),
                d.get("battery_life_years"),
                lc.get("battery_end").date().isoformat() if lc.get("battery_end") else None,
                lc.get("meter_end").date().isoformat() if lc.get("meter_end") else None,
                lc.get("date").isoformat() if lc.get("date") else None,
                lc.get("days"), lc.get("band"),
                "Y" if lc.get("warranty_active") else "N",
                "Y" if s.get("warranty_opportunity") else "N",
                s["composite_health"],
                s["pts"], band(s["pts"]), s["timeline"],
                s.get("account_status") or "—",
                s.get("meter_stat") or "—",
                s.get("stat_all") or "—",
                d.get("slice_count"),
                d.get("basis") or "—",
                "; ".join(s["why"]),
                s["alarms"], s["gap"] or None]

    dcols = ["Meter (MSN)", "Module (USN)", "Contract account", "Premise type", "Model", "Brand",
             "Manufacturer", "MFG Year", "Install Date", "Operational Age (yr)", "Meter Age Health %",
             "Battery Age (yr)", "Battery Remaining %", "Battery Life (yr)",
             "Battery Replacement Date", "Meter Replacement Date", "Effective Replacement Date",
             "Days to Effective", "Timeline band", "Warranty active (proposed)",
             "Warranty opportunity", "Composite Health %", "Score", "Risk", "Score timeline",
             "Account status", "Meter Stat", "All SAP stats", "SAP slices", "Basis",
             "Why", f"Alarms ({HEALTH_WINDOW_DAYS} d)", "Days without a read"]

    rep.detail("high_risk", "High-risk meters", dcols, [drow(s) for s in high],
               note=f"Health score {HIGH_RISK_SCORE} or more — replace before failure.")
    rep.detail("medium_risk", "Medium-risk meters", dcols, [drow(s) for s in medium],
               note=f"Health score {MEDIUM_RISK_SCORE} to {HIGH_RISK_SCORE - 1} — watch.")
    rep.detail("scored", "Meters scored", dcols, [drow(s) for s in scored],
               note="Every meter that received a health score in this run.")
    rep.detail("warranty_opportunity", "Warranty Opportunity — Replace Now", dcols,
               [drow(s) for s in warranty_opps],
               note=f"Warranty active + (battery ≤ {WARRANTY_OPP_BATTERY_PCT}% or effective ≤ "
                    f"{WARRANTY_OPP_EFFECTIVE_DAYS}d) → replace now within warranty to save cost.")

    # ── Battery lifecycle section 5c ──
    all_with_lifecycle = [s for s in scored if s["lifecycle"].get("battery_pct") is not None]
    if all_with_lifecycle:
        def battery_band(pct):
            if pct is None:
                return "Unknown"
            if pct > 40:
                return "> 40% — Healthy"
            if pct > 20:
                return "20–40% — Aging"
            if pct > 10:
                return "10–20% — Replacement planning"
            return "≤ 10% — Critical"

        band_rows = {}
        for s in all_with_lifecycle:
            band_rows.setdefault(battery_band(s["lifecycle"]["battery_pct"]), []).append(s)
        order = ["≤ 10% — Critical", "10–20% — Replacement planning", "20–40% — Aging", "> 40% — Healthy", "Unknown"]
        brows = [[b, fmt_num(len(band_rows.get(b, []))),
                  fmt_num(sum(1 for s in band_rows.get(b, []) if s["pts"] >= HIGH_RISK_SCORE))]
                 for b in order if band_rows.get(b)]
        rep.section("5c. Battery remaining life forecast (manufacturing year + 10 yr)",
                    md_table(["Battery remaining band", "Meters", "Of which high risk"], brows)
                    + "\n\n_Battery age = NOW − manufacturing year (CM). Expected battery life = 10 yr. "
                      "Battery remaining % = 100 × (1 − battery_age / 10). "
                      "If CM is empty (older meters) → InstDate is used as manufacture date._")
        rep.chart("Battery remaining life bands", "bar",
                  [(b, len(band_rows.get(b, []))) for b in order if band_rows.get(b)], y="Meters")

    # ── Meter lifecycle section 5d ──
    all_with_meter_life = [s for s in scored if s["lifecycle"].get("age_pct") is not None]
    if all_with_meter_life:
        def age_band(pct):
            if pct is None:
                return "Unknown"
            if pct > 70:
                return "> 70% — Healthy"
            if pct > 50:
                return "50–70% — Aging"
            if pct > 30:
                return "30–50% — Replacement planning"
            return "≤ 30% — Critical"

        band_rows2 = {}
        for s in all_with_meter_life:
            band_rows2.setdefault(age_band(s["lifecycle"]["age_pct"]), []).append(s)
        order2 = ["≤ 30% — Critical", "30–50% — Replacement planning", "50–70% — Aging", "> 70% — Healthy", "Unknown"]
        brows2 = [[b, fmt_num(len(band_rows2.get(b, []))),
                   fmt_num(sum(1 for s in band_rows2.get(b, []) if s["pts"] >= HIGH_RISK_SCORE))]
                  for b in order2 if band_rows2.get(b)]
        rep.section("5d. Meter age-based health forecast (installation date + 15 yr)",
                    md_table(["Meter age health band", "Meters", "Of which high risk"], brows2)
                    + "\n\n_Meter age = NOW − installation date. Expected meter life = 15 yr. "
                      "Age-based health % = 100 × (1 − meter_age / 15)._")

    # ── Warranty opportunity section 5g ──
    if warranty_opps:
        wrows = [[s["msn"], s["meta"].get("ContractAccount"), s["meta"].get("PremiseType"),
                  s["meta"].get("MaterialCode"), s["lifecycle"].get("battery_pct"),
                  s["lifecycle"].get("days"), s["lifecycle"].get("warranty_remaining_days")]
                 for s in warranty_opps[:LIST_LIMIT]]
        rep.section("5g. Warranty Opportunity — Replace Now to save cost",
                    md_table(["Meter (MSN)", "Contract account", "Premise type", "Model",
                              "Battery %", "Days to effective replacement", "Warranty remaining (days)"],
                             wrows, LIST_LIMIT, len(warranty_opps))
                    + f"\n\n_Meters where warranty is active AND either battery ≤ {WARRANTY_OPP_BATTERY_PCT}% "
                      f"or effective replacement ≤ {WARRANTY_OPP_EFFECTIVE_DAYS} days. "
                      f"Replace within warranty to avoid out-of-pocket cost. "
                      f"Warranty basis: {WARRANTY_BASIS}._")

    # ── Summary counts for KPIs ──
    bat_low_10 = sum(1 for s in all_with_lifecycle if (s["lifecycle"].get("battery_pct") or 0) <= 10)
    bat_10_20 = sum(1 for s in all_with_lifecycle if 10 < (s["lifecycle"].get("battery_pct") or 0) <= 20)
    bat_20_40 = sum(1 for s in all_with_lifecycle if 20 < (s["lifecycle"].get("battery_pct") or 0) <= 40)
    bat_gt_40 = sum(1 for s in all_with_lifecycle if (s["lifecycle"].get("battery_pct") or 0) > 40)
    composite_low = sum(1 for s in scored if (s.get("composite_health") or 100) < 50)
    warranty_expired = sum(1 for s in scored if not s["lifecycle"].get("warranty_active"))
    overdue_install = sum(1 for s in scored if s["lifecycle"].get("days") is not None and s["lifecycle"]["days"] <= 0)
    overdue_battery = sum(1 for s in scored if s["lifecycle"].get("battery_days") is not None and s["lifecycle"]["battery_days"] <= 0)

    # ── Hardware failures ──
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
                        _s(m.get("MaterialCode")), first, last, int(b["doc_count"]),
                        _s(m.get("AccountClassDesc")), _s(m.get("MaeterStatus"))])
    rep.section(f"3. Replace now — permanent hardware failure in the last {HEALTH_WINDOW_DAYS} days",
                md_table(["Meter (MSN)", "Module (USN)", "Contract account", "Premise type", "Model",
                          "First alarm", "Latest alarm"], frows, 20, failed_n))
    rep.detail("failed", f"Hardware failures ({HEALTH_WINDOW_DAYS} d)",
               ["Meter (MSN)", "Module (USN)", "Contract account", "Premise type", "Model", "First alarm",
                "Latest alarm", f"Failure alarms ({HEALTH_WINDOW_DAYS} d)", "Account class", "Meter status"],
               fdetail, total=failed_n)

    # ── Models ──
    mrows = []
    for b in models:
        k = str(b["key"])
        alarmed = int(sub(b, "alarmed", 0) or 0)
        failed = int(val(agg({"aggregations": b}, "failed", "m"), 0) or 0)
        battery = int(val(agg({"aggregations": b}, "battery", "m"), 0) or 0)
        base = installed.get(k) or 0
        rate = (failed / base * 100) if base else None
        mrows.append([k, fmt_num(base) if base else "—", fmt_num(alarmed), fmt_num(failed), fmt_num(battery),
                      fmt_pct(rate, 2) if rate is not None else "—"])
    mrows.sort(key=lambda r: -(num(str(r[5]).rstrip("%"), 0) or 0))
    rep.section(f"4. Failure by meter model ({HEALTH_WINDOW_DAYS} days)",
                md_table(["Model (material)", "Installed meters", "Alarmed meters", "Hardware failures",
                          "Battery low", "Failure rate"], mrows))

    # ── Fleet demand ──
    demand_rows = []
    for b in models:
        m = str(b["key"])
        base = installed.get(m) or 0
        if not base:
            continue
        life = MODEL_EXPECTED_LIFE_YEARS.get(m, DEFAULT_EXPECTED_LIFE_YEARS)
        battery = MODEL_BATTERY_LIFE_YEARS.get(m, DEFAULT_BATTERY_LIFE_YEARS)
        demand_rows.append([m, fmt_num(base), life, battery,
                            fmt_num(round(base / battery)) if battery else "—",
                            fmt_num(round(base / battery / 12)) if battery else "—"])
    demand_rows.sort(key=lambda r: -(num(str(r[4]).replace(",", "")) or 0))
    if demand_rows:
        rep.section("5e. Fleet replacement forecast — uniform distribution assumption",
                    md_table(["Model", "Installed meters", "Meter life (yr)", "Battery life (yr)",
                              "Annual battery demand", "Monthly"], demand_rows))

    # ── Signals ──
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
                d.get("age_years"), d.get("basis"), s.get("account_status") or "—",
                "Y" if s.get("warranty_opportunity") else "N",
                "; ".join(s["why"])]

    sig_rows = [_signal_row(s) for s in scored]
    rep.detail("signals", "Meter signals for Field Visit Prioritiser (A4 → A6 contract v1)",
               SIGNAL_SCHEMA_V1, sig_rows,
               note="Versioned handoff to Agent 6. A6 applies its own dispatch rules.")

    # ── KPIs ──
    bat = int(sub(ov.get("Battery low") or {}, "m", 0) or 0) if ov.get("Battery low") else 0
    brows = [drow(s) for s in scored if s["counts"].get("Battery low")]
    rep.detail("battery", f"Battery-low meters ({HEALTH_WINDOW_DAYS} d)", dcols, brows, total=bat)
    rep.detail("overdue_install", "Effective replacement overdue",
               dcols, [drow(s) for s in scored if s["lifecycle"].get("days") is not None and s["lifecycle"]["days"] <= 0])

    rep.kpi("high_risk", "High-risk meters", len(high), better="down")
    rep.kpi("battery", f"Battery-low meters ({HEALTH_WINDOW_DAYS} d)", bat, better="down")
    rep.kpi("medium_risk", "Medium-risk meters", len(medium), better="down")
    rep.kpi("failed", f"Hardware failures ({HEALTH_WINDOW_DAYS} d)", failed_n, better="down")
    rep.kpi("warranty_opportunity", "Warranty Opportunity — Replace Now", len(warranty_opps), better="down")
    rep.kpi("bat_low_10", "Battery ≤ 10% (Critical)", bat_low_10, better="down")
    rep.kpi("bat_10_20", "Battery 10–20% (Replacement planning)", bat_10_20, better="down")
    rep.kpi("bat_20_40", "Battery 20–40% (Aging)", bat_20_40, better="down")
    rep.kpi("bat_gt_40", "Battery > 40% (Healthy)", bat_gt_40, better="down")
    rep.kpi("composite_low", "Composite health < 50%", composite_low, better="down")
    rep.kpi("overdue_install", "Overdue replacement (effective)", overdue_install, better="down")
    rep.kpi("overdue_battery", "Overdue battery (RUL)", overdue_battery, better="down")
    rep.kpi("warranty_expired", "Warranty expired (proposed)", warranty_expired, better="down")
    rep.kpi("scored", "Meters scored", len(scored))

    rep.facts.update({
        "window_end": fmt_dt(latest, False), "window_days": HEALTH_WINDOW_DAYS,
        "battery_history_days": BATTERY_HISTORY_DAYS, "demo_dates_active": DEMO_DATES,
        "high_risk_meters": len(high), "medium_risk_meters": len(medium),
        "hardware_failures": failed_n, "battery_low_meters": bat,
        "warranty_opportunity_meters": len(warranty_opps),
        "battery_le_10pct": bat_low_10, "battery_10_20pct": bat_10_20,
        "battery_20_40pct": bat_20_40, "battery_gt_40pct": bat_gt_40,
        "composite_health_lt_50pct": composite_low,
        "overdue_install_date": overdue_install, "overdue_battery_replacements": overdue_battery,
        "warranty_expired": warranty_expired,
        "meters_scored": len(scored), "signals_emitted": len(sig_rows),
        "sap_meter_master_loaded": len(sap_meters),
        "accounts_loaded": len(accounts),
        "moved_out_suppressed": suppressed_accounts,
        "non_inst_suppressed": suppressed_stat,
        "composite_weights_basis": COMPOSITE_BASIS,
        "warranty_basis": WARRANTY_BASIS,
    })
    rep.subject = (f"Meter health (asset life) – {NOW.strftime('%d %b %Y')}: "
                   f"{fmt_num(len(high))} to replace soon, {fmt_num(failed_n)} failed, {fmt_num(bat)} battery low"
                   + (f", {fmt_num(len(warranty_opps))} warranty opportunity" if warranty_opps else "")
                   + (f", {fmt_num(overdue_install)} overdue (effective)" if overdue_install else ""))
    if rep.banner:
        rep.subject = "[DATA STALE] " + rep.subject
    rep.summary = [
        f"{fmt_num(len(high))} meters score {HIGH_RISK_SCORE}+ and should be replaced before they fail.",
        f"{fmt_num(failed_n)} meters reported permanent hardware failure in the last {HEALTH_WINDOW_DAYS} days.",
        f"{fmt_num(bat)} meters raised a battery-low alarm; "
        f"{fmt_num(bat_low_10)} critical (≤10% battery), {fmt_num(bat_10_20)} in replacement planning (10–20%).",
        f"{fmt_num(len(warranty_opps))} meters qualify for Warranty Opportunity — replace now within warranty "
        f"(warranty active + battery ≤ {WARRANTY_OPP_BATTERY_PCT}% or effective ≤ {WARRANTY_OPP_EFFECTIVE_DAYS}d).",
        f"{fmt_num(overdue_install)} overdue for effective replacement; "
        f"{fmt_num(warranty_expired)} warranty expired (proposed InstDate + {WARRANTY_YEARS_PROPOSED} yr)."
        + (f" {fmt_num(suppressed_accounts)} moved-out suppressed; {fmt_num(suppressed_stat)} non-INST suppressed."
           if (suppressed_accounts or suppressed_stat) else ""),
    ]
    return rep

if __name__ == "__main__":
    run_agent(build, ROLE)
