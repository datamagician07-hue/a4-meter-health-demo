"""
A5 · Reverse-Flow Revenue Assurance — Code-mode agent.

Ranks premises with reverse-flow alarms by the water volume at risk and sends each to the right fix. 
Every meter with REVERSE FLOW alarms in the last 90 days is first classified by account status
(from `activeaccountupd-2026`), then by cause, then by scenario.

ACCOUNT-STATUS FIRST FILTER (MoM 1.2 + business rules):
  · ACTIVE  → Possible tampering (violation QMART=Z9) or Missing NRV
  · INACTIVE → consumption check, possible tampering (Z9), leakage present or not

VIOLATION (QMART=Z9) and METER INSPECTION/REPLACEMENT (QMART=ZM) from
`sap-qa-crm-viqmel-notifications` are joined by contract account (`ZZCONACNO`).
Violation amount (AED) is calculated from m³ at risk × tariff and surfaced as a KPI.

Volume at risk is reported for four windows: last 30 days, last 14 days, last 7 days and yesterday.
Each window shows the ACTUAL volume lost in that window (daily drop × days in window), not a 30-day projection.
"""
AGENT_DIR = "A5_reverse_flow_revenue"
AGENT_TITLE = "Reverse-Flow Revenue Assurance"
ROLE = "the revenue assurance analyst for Revenue Protection and Meter Services"
LLM_MODEL = "dgx-instruct-strict"

# ── Data sources ──
SERVER_KEYWORDS = ("HES",)
ALARM_SERVER_KEYWORDS = ("HES", "Water Alarm")
INDEX_ALARM = "wm_alarm-*"
INDEX_READS = "ami_tra-2026"
INDEX_ACCOUNTS = "activeaccountupd-2026"
INDEX_NOTIF = "sap-qa-crm-viqmel-notifications"
F_READ_METER = "DeviceID.keyword"
F_READ_AT = "valdt"
F_READ_VALUE = "Amount"
READS_BATCH = 40
MIN_READ_SPAN_DAYS = 7

# ── Account-status lookup (activeaccountupd-2026) ──
ACC_FIELD_METER = "MeterNumber"          # was: "MeterNumber.keyword"
ACC_FIELD_ACCT = "AccountNumber.keyword"
ACC_FIELD_STATUS = "Status.keyword"
ACC_FIELD_MOVEOUT = "MoveOutDate"
ACC_FIELD_REGION = "RegionName.keyword"
ACC_FIELD_DISTRICT = "District.keyword"
ACC_FIELD_PREMISE = "PremiseTypeEN.keyword"
ACC_FIELD_CLASS = "AccountClass.keyword"
ACC_BATCH = 500

# ── SAP notification lookup (QMART=Z9 violation, QMART=ZM meter inspection) ──
SAP_NOTIF_ENABLED = True
SAP_FIELD_ACCT = "ZZCONACNO.keyword"
SAP_FIELD_QMART = "QMART.keyword"
SAP_FIELD_QMCOD = "QMCOD.keyword"
SAP_FIELD_STATUS = "NOTIFSTAT.keyword"
SAP_FIELD_CREATED = "ERDAT"
SAP_FIELD_DONE = "is_completed"
SAP_FIELD_RESOLUTION = "Resolution-days"
SAP_QMART_VIOLATION = "Z9"         # violation / tampering
SAP_QMART_INSPECTION = "ZM"        # meter inspection / replacement
SAP_BATCH = 500

# ── Alarm classes ──
REVERSE_PHRASES = ["reverse flow"]
TAMPER_PHRASES = ["tamper", "tampering"]
LEAKAGE_PHRASES = ["leakage detected"]
WINDOW_DAYS = 90
RECENT_DAYS = 30
BASELINE_FROM_DAYS = 90
TAMPER_DROP_PCT = 60
METERS_SCANNED = 500
LIST_LIMIT = 40
STALE_AFTER_HOURS = 48

# ── Tariff for violation amount (AED per m³) ──
# Placeholders — confirm with Finance. Empty dict = amount not shown.
TARIFF_AED_PER_M3 = {
    "Flat": 5.0, "Villa": 6.0, "Commercial": 8.0, "Farm / Rest House": 4.0,
}

# ── Multi-window volume at risk: (name, window_days, min_span_days) ──
VOL_WINDOWS = [("30_days", 30, 7), ("14_days", 14, 7), ("last_week", 7, 5), ("yesterday", 1, 0.5)]
VOL_BASELINE_MIN_DAYS = 7
WINDOW_LABEL = {"30_days": "last 30 days", "14_days": "last 14 days",
                "last_week": "last 7 days", "yesterday": "yesterday"}

# ── Meter type and manufacturer proxy ──
MTYPE_FIELD = "MaterialCode"
USN_FIELD = "USN"
MFG_PREFIX_LEN = 3
BREAKDOWN_TOP = 8

# ── Hour-of-day ──
HOUR_BUCKET_DAYS = 30
HOUR_FLAT_RATIO = 1.2
HOUR_TOP_N = 3

# ── Case investigation (shadow mode) ──
INVESTIGATE_CASES = 15
INVESTIGATE_STEPS = 4
INVESTIGATE_PARALLEL = 4
INVESTIGATE_RESERVE_S = 40
PATTERN_HOURLY_DAYS = 10
NEIGHBOUR_RADIUS_M = 300
NEIGHBOUR_MIN_METERS = 3
NEIGHBOUR_MIN_SHARE_PCT = 30
VACANT_MAX_M3_DAY = 0.02
CASES_KEPT = 5000

# ── Classification enums ──
CAUSE_NRV = "Missing NRV"
CAUSE_TAMPER = "Possible tampering"
CAUSE_VIOLATION = "Violation (Z9)"
CAUSE_LEAK_INACTIVE = "Leakage (inactive)"
CAUSE_INSPECTION = "Inspection / replacement (ZM)"

ACCT_ACTIVE = "Active"
ACCT_INACTIVE = "Inactive"
ACCT_UNKNOWN = "Unknown"

ACT_ZERO = "Zero"
ACT_FLAT = "Flat"
ACT_NORMAL = "Normal"
ACT_HIGH = "High"
ACT_UNKNOWN = "Unknown"

SCEN_MOVED_OUT = "Moved-out with reverse flow"
SCEN_ACTIVE = "Active with reverse flow"
SCEN_UNKNOWN = "Unknown"

CONSUMPTION_ZERO_M3 = 0.02
CONSUMPTION_FLAT_M3 = 0.10
CONSUMPTION_HIGH_MULT = 1.3

FLOW = {
 "sources": [
  ["HES", "wm_alarm-*", "Reverse-flow, tampering, leakage alarms"],
  ["HES", "ami_tra-*", "Hourly register reads: consumption and location per meter"],
  ["HES", "activeaccountupd-2026", "Account status (Active / Inactive), move-out date, region, district"],
  ["SAP", "sap-qa-crm-viqmel-notifications", "Violation (QMART=Z9) and inspection/replacement (QMART=ZM) outcomes"],
 ],
 "steps": [
  "Find every meter with reverse-flow alarms in the last 90 days",
  "Classify account status: Active vs Inactive (from activeaccountupd-2026)",
  "Active: Possible tampering (QMART=Z9 violation) or Missing NRV",
  "Inactive: check consumption, possible tampering (Z9), leakage present or not",
  "Estimate volume at risk and violation amount (AED) from the drop in daily consumption",
  "Rank premises by violation amount / volume at risk with the action for each",
  "Investigate the top premises: model picks evidence, code checks its verdict (shadow mode)",
 ],
 "outputs": [
  "Revenue assurance list email (Revenue Protection, Meter Services)",
  "Dashboard KPIs, charts and drill-down lists",
  "Violation amount (AED) KPI + violation drill-down",
  "Active vs Moved-out scenarios (MoM 1.2)",
 ]
}

# ==LOGIC==

CLASS_ACTION = {
    CAUSE_NRV: "Install NRV",
    CAUSE_TAMPER: "Revenue Protection inspection",
    CAUSE_VIOLATION: "Revenue Protection violation follow-up",
    CAUSE_LEAK_INACTIVE: "Premise note — closed valve / leakage, no inspection",
    CAUSE_INSPECTION: "Meter inspection / replacement already logged",
}

def _phrases(field, phrases):
    return {"bool": {"should": [{"match_phrase": {field: p}} for p in phrases], "minimum_should_match": 1}}

def _s(v):
    return None if v in (None, "") else str(v)

def _slug(v):
    return re.sub(r"[^A-Za-z0-9]+", "_", str(v)).strip("_").lower()[:40] or "x"

def _meta(bucket):
    return (docs({"hits": (bucket.get("meta") or {}).get("hits", {})}) or [{}])[0]

def _dtv(node):
    return parse_dt((node or {}).get("value_as_string") or (node or {}).get("value"))

def _period_avg(node, min_span=MIN_READ_SPAN_DAYS):
    hi, lo = sub(node, "hi"), sub(node, "lo")
    t0, t1 = _dtv(node.get("t0")), _dtv(node.get("t1"))
    if hi is None or lo is None or not t0 or not t1:
        return None
    days = (t1 - t0).total_seconds() / 86400
    return max(0.0, hi - lo) / days if days >= min_span else None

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

def _day(bucket):
    try:
        return datetime.strptime(str(bucket.get("key_as_string") or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        dt = parse_dt(bucket.get("key"))
        return dt.astimezone(TZ).date() if dt else None

# ── Account status, consumption activity, scenario ──

def _load_accounts(es, msns):
    """Read Status, MoveOutDate, RegionName, District, PremiseTypeEN, AccountClass from
    activeaccountupd-2026 keyed on MeterNumber.keyword = MSN."""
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
            "aggs": {
                "m": {
                    "terms": {"field": ACC_FIELD_METER, "size": len(part)},
                    "aggs": {
                        "top": {"top_hits": {"size": 1, "sort": [{"SyncDate": "desc"}], "_source": src_fields}}
                    }
                }
            }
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

def _load_sap_notifs(es, accounts):
    """Read SAP notifications for the given contract accounts. Returns {account: {"violation": count, "inspection": count, "open": count, "completed": count, "notifs": [...]}}."""
    if not accounts or not SAP_NOTIF_ENABLED:
        return {}
    out = {}
    for i in range(0, len(accounts), SAP_BATCH):
        part = [str(a) for a in accounts[i:i + SAP_BATCH] if a]
        if not part:
            continue
        q = {
            "size": 0,
            "query": {"bool": {"filter": [{"terms": {SAP_FIELD_ACCT: part}}]}},
            "aggs": {
                "a": {
                    "terms": {"field": SAP_FIELD_ACCT, "size": len(part)},
                    "aggs": {
                        "z9": {"filter": {"term": {SAP_FIELD_QMART: SAP_QMART_VIOLATION}}},
                        "zm": {"filter": {"term": {SAP_FIELD_QMART: SAP_QMART_INSPECTION}}},
                        "open": {"filter": {"term": {"is_open": True}}},
                        "done": {"filter": {"term": {"is_completed": True}}},
                        "top": {"top_hits": {"size": 5, "sort": [{SAP_FIELD_CREATED: "desc"}],
                                             "_source": ["QMNUM", "QMART", "QMTXT", "QMCOD",
                                                         "CODINGCODE_TEXT", "ERDAT", "AUSVN",
                                                         "NOTIFSTAT", "Resolution-days",
                                                         "is_completed", "is_open", "ZZCONACNO"]}}
                    }
                }
            }
        }
        r = es.try_search(INDEX_NOTIF, q)
        if r is None:
            break
        for b in buckets(agg(r, "a")):
            out[str(b["key"])] = {
                "violation": int(sub(b, "z9", 0) or 0),
                "inspection": int(sub(b, "zm", 0) or 0),
                "open": int(sub(b, "open", 0) or 0),
                "done": int(sub(b, "done", 0) or 0),
                "notifs": docs({"hits": (b.get("top") or {}).get("hits", {})}),
            }
    return out

def _account_status(acct):
    if not acct:
        return ACCT_UNKNOWN
    st = str(acct.get("Status") or "").upper()
    if st == "ACTIVE":
        return ACCT_ACTIVE
    if st in ("INACTIVE", "DISCONNECTED", "CLOSED", "TERMINATED"):
        return ACCT_INACTIVE
    mo = parse_dt(acct.get("MoveOutDate"))
    if mo and mo.year < 9000 and mo <= NOW:
        return ACCT_INACTIVE
    return ACCT_UNKNOWN

def _consumption_activity(before, after):
    if after is None:
        return ACT_UNKNOWN
    if after <= CONSUMPTION_ZERO_M3:
        return ACT_ZERO
    if after <= CONSUMPTION_FLAT_M3:
        return ACT_FLAT
    if before is not None and before > 0 and after > before * CONSUMPTION_HIGH_MULT:
        return ACT_HIGH
    return ACT_NORMAL

def _classify(acct_status, tamper, drop_pct, leakage, sap):
    """Two-class + violation/inspection cause classification per yesterday's rules.
    Returns one of the CAUSE_* constants."""
    z9 = bool(sap and sap.get("violation"))
    zm = bool(sap and sap.get("inspection"))

    # Tampering / violation takes precedence — direct evidence
    if z9 or tamper or (drop_pct is not None and drop_pct >= TAMPER_DROP_PCT):
        return CAUSE_VIOLATION if z9 else CAUSE_TAMPER
    if zm:
        return CAUSE_INSPECTION
    if acct_status == ACCT_INACTIVE and leakage:
        return CAUSE_LEAK_INACTIVE
    return CAUSE_NRV

def _scenario(acct_status, activity):
    if acct_status == ACCT_INACTIVE or activity in (ACT_ZERO, ACT_FLAT):
        return SCEN_MOVED_OUT
    if acct_status == ACCT_ACTIVE:
        return SCEN_ACTIVE    # changed — don't require consumption=Normal/High; account status Active + not zero/flat is enough
    return SCEN_UNKNOWN

def _violation_amount(m3, meta):
    """AED amount from m³ at risk × tariff (premise-type specific)."""
    if m3 is None or not TARIFF_AED_PER_M3:
        return None
    rate = TARIFF_AED_PER_M3.get(str(meta.get("PremiseType") or "")) or TARIFF_AED_PER_M3.get("Flat")
    return round(m3 * rate, 1) if rate else None

# ── Case investigation (shadow mode, simplified — same pattern as A4/A6) ──

CAUSES = {
    "missing_nrv": ("Missing NRV", "Install NRV", "Meter Services"),
    "possible_tampering": ("Possible tampering", "Revenue Protection inspection", "Revenue Protection"),
    "violation_z9": ("Violation (Z9)", "Revenue Protection violation follow-up", "Revenue Protection"),
    "inspection_zm": ("Inspection / replacement (ZM)", "Check field inspection status", "Meter Services"),
    "leakage_inactive": ("Leakage (inactive)", "Premise note — closed valve / leakage", "Meter Services"),
    "insufficient_evidence": ("Insufficient evidence", "Review by a person", "Revenue Protection"),
}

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
    f_mtype = alarm_es.resolve(INDEX_ALARM, MTYPE_FIELD, default=MTYPE_FIELD)
    f_usn = alarm_es.resolve(INDEX_ALARM, USN_FIELD + ".keyword", default=USN_FIELD + ".keyword")
    meta_src = ["MSN", "USN", "ContractAccount", "PremiseType", "AccountClassDesc", "MaterialCode",
                "ConnectionObject", "geoloc", "MaeterStatus"]

    stage("freshness check")
    s0 = alarm_es.search(INDEX_ALARM, {"size": 0, "aggs": {"latest": {"max": {"field": f_at}}}})
    latest = _dtv(agg(s0, "latest"))
    if latest is None:
        raise MCPError(f"{INDEX_ALARM}: no alarms")
    if age_hours(latest) > STALE_AFTER_HOURS:
        rep.banner.append(f"DATA STALE — latest meter alarm {fmt_dt(latest)}")
    end = (latest + timedelta(seconds=1)).isoformat()
    win = rng(f_at, gte=(latest - timedelta(days=WINDOW_DAYS)).isoformat(), lt=end)
    reverse, tamper_q, leakage_q = _phrases(f_desc, REVERSE_PHRASES), _phrases(f_desc, TAMPER_PHRASES), _phrases(f_desc, LEAKAGE_PHRASES)

    def q_overview():
        return alarm_es.search(INDEX_ALARM, {
            "size": 0, "track_total_hits": True,
            "query": {"bool": {"filter": [win, reverse]}},
            "aggs": {
                "meters": {"cardinality": {"field": f_msn, "precision_threshold": 40000}},
                "ptype": {"terms": {"field": "PremiseType.keyword", "size": 8},
                          "aggs": {"m": {"cardinality": {"field": f_msn}}}},
            }
        })

    def q_meters():
        return alarm_es.search(INDEX_ALARM, {
            "size": 0, "query": {"bool": {"filter": [win, reverse]}},
            "aggs": {
                "m": {
                    "terms": {"field": f_msn, "size": METERS_SCANNED},
                    "aggs": {
                        "first": {"min": {"field": f_at}},
                        "last": {"max": {"field": f_at}},
                        "meta": {"top_hits": {"size": 1, "_source": meta_src, "sort": [{f_at: "desc"}]}},
                    }
                }
            }
        })

    def q_tamper():
        return alarm_es.search(INDEX_ALARM, {
            "size": 0, "query": {"bool": {"filter": [win, tamper_q]}},
            "aggs": {"m": {"terms": {"field": f_msn, "size": 2000}}}
        })

    def q_leakage():
        return alarm_es.search(INDEX_ALARM, {
            "size": 0, "query": {"bool": {"filter": [win, leakage_q]}},
            "aggs": {"m": {"terms": {"field": f_msn, "size": 2000}}}
        })

    res = run_parallel({"reverse-flow overview": q_overview, "reverse-flow meters": q_meters,
                        "tampering alarms": q_tamper, "leakage alarms": q_leakage}, rep)
    mb = buckets(agg(res.get("reverse-flow meters") or {}, "m"))
    tampered = {str(b["key"]) for b in buckets(agg(res.get("tampering alarms") or {}, "m"))}
    leaked = {str(b["key"]) for b in buckets(agg(res.get("leakage alarms") or {}, "m"))}
    ids = [str(b["key"]) for b in mb]

    drops, locs, win_drops = {}, {}, {}
    if ids:
        stage("consumption before and after")
        split = (latest - timedelta(days=RECENT_DAYS)).isoformat()
        start = (latest - timedelta(days=BASELINE_FROM_DAYS)).isoformat()
        period = {"hi": {"max": {"field": F_READ_VALUE}}, "lo": {"min": {"field": F_READ_VALUE}},
                  "t0": {"min": {"field": F_READ_AT}}, "t1": {"max": {"field": F_READ_AT}}}

        def add_window_aggs(aggs):
            for wname, wdays, _min_span in VOL_WINDOWS:
                base_days = max(wdays, VOL_BASELINE_MIN_DAYS)
                w_start = latest - timedelta(days=wdays)
                b_start = w_start - timedelta(days=base_days)
                aggs[f"w_{wname}_after"] = {"filter": rng(F_READ_AT, gte=w_start.isoformat(), lt=end), "aggs": period}
                aggs[f"w_{wname}_before"] = {"filter": rng(F_READ_AT, gte=b_start.isoformat(), lt=w_start.isoformat()), "aggs": period}

        def q_reads(part):
            per_meter = {
                "loc": {"top_hits": {"size": 1, "_source": ["Emirates", "Zone", "District", "Sector"],
                                     "sort": [{F_READ_AT: "desc"}]}},
                "after": {"filter": rng(F_READ_AT, gte=split, lt=end), "aggs": period},
                "before": {"filter": rng(F_READ_AT, gte=start, lt=split), "aggs": period},
            }
            add_window_aggs(per_meter)
            return lambda: es.try_search(INDEX_READS, {
                "size": 0,
                "query": {"bool": {"filter": [{"terms": {F_READ_METER: part}}, rng(F_READ_AT, gte=start, lt=end)]}},
                "aggs": {"m": {"terms": {"field": F_READ_METER, "size": len(part)}, "aggs": per_meter}},
            })

        batches = {f"consumption, meters {i + 1}–{min(i + int(READS_BATCH), len(ids))}": q_reads(ids[i:i + int(READS_BATCH)])
                   for i in range(0, len(ids), int(READS_BATCH))}
        got = run_parallel(batches, rep)
        for c in got.values():
            for b in buckets(agg(c or {}, "m")):
                key = str(b["key"])
                locs[key] = (docs({"hits": (b.get("loc") or {}).get("hits", {})}) or [{}])[0]
                a_, b_ = _period_avg(b.get("after") or {}), _period_avg(b.get("before") or {})
                if a_ is not None and b_:
                    drops[key] = (b_, a_)
                wd = {}
                for wname, wdays, min_span in VOL_WINDOWS:
                    wa = _period_avg(b.get(f"w_{wname}_after") or {}, min_span)
                    wb = _period_avg(b.get(f"w_{wname}_before") or {}, min_span)
                    if wa is not None and wb is not None:
                        wd[wname] = {"before": round(wb, 3), "after": round(wa, 3),
                                     "drop_pct": round((wb - wa) / wb * 100, 1) if wb else None,
                                     "m3_at_risk": round(max(0.0, wb - wa) * wdays, 1)}
                win_drops[key] = wd

    # ── Account status (activeaccountupd-2026) ──
    accounts = _load_accounts(es, ids)
    if accounts:
        decision("active accounts loaded", f"{len(accounts)} of {len(ids)} reverse-flow meters matched {INDEX_ACCOUNTS}")
    else:
        rep.issue(f"{INDEX_ACCOUNTS} not readable or empty: account status classification is not applied; "
                  f"all meters are treated as Unknown.")

    # ── SAP notifications (QMART=Z9 violation / QMART=ZM inspection) ──
    contract_accounts = list({str(_s(_meta(b).get("ContractAccount"))) for b in mb if _meta(b).get("ContractAccount")})
    sap_notifs = _load_sap_notifs(es, contract_accounts)
    if sap_notifs:
        decision("sap notifications loaded",
                 f"{len(sap_notifs)} of {len(contract_accounts)} reverse-flow contract accounts have SAP notifications")
    elif SAP_NOTIF_ENABLED:
        rep.issue(f"{INDEX_NOTIF} not readable or no notifications for reverse-flow accounts: "
                  f"violation (Z9) and inspection (ZM) enrichment is unavailable.")

    rows = []
    for b in mb:
        k = str(b["key"])
        m = _meta(b)
        acct = accounts.get(k) or {}
        acct_status = _account_status(acct)
        # contract account from alarm doc (fallback to account index)
        ca = _s(m.get("ContractAccount")) or _s(acct.get("AccountNumber"))
        sap = sap_notifs.get(str(ca)) if ca else None
        if suppressed(k) or suppressed(m.get("ContractAccount", "")):
            STATS["suppressed_rows"] += 1
            continue

        first = parse_dt((b.get("first") or {}).get("value_as_string"))
        last = parse_dt((b.get("last") or {}).get("value_as_string"))
        span = ((last - first).total_seconds() / 86400 + 1) if first and last else 1
        bef, aft = drops.get(k, (None, None))
        drop_pct = ((bef - aft) / bef * 100) if bef else None
        m3_month = max(0.0, (bef - aft) * 30) if bef is not None and aft is not None else None

        activity = _consumption_activity(bef, aft)
        cause = _classify(acct_status, k in tampered, drop_pct, k in leaked, sap)
        scen = _scenario(acct_status, activity)
        aed = _violation_amount(m3_month, m)
        lc = locs.get(k) or {}

        rows.append({
            "emirate": _s(lc.get("Emirates")) or "Unknown",
            "district": _s(lc.get("District")) or _s(acct.get("District")) or "Unknown",
            "zone": _s(lc.get("Zone")) or "Unknown",
            "msn": k, "meta": m, "acct": acct,
            "alarms": int(b["doc_count"]), "first": first, "last": last, "span": span,
            "class": cause, "drop_pct": drop_pct, "m3": m3_month, "aed": aed,
            "tamper": k in tampered, "leakage": k in leaked,
            "before": bef, "after": aft, "win": win_drops.get(k, {}),
            "account_status": acct_status, "activity": activity, "scenario": scen,
            "sap_violation": bool(sap and sap.get("violation")),
            "sap_inspection": bool(sap and sap.get("inspection")),
            "sap_open": int((sap or {}).get("open", 0)),
            "sap_completed": int((sap or {}).get("done", 0)),
            "account_number": ca,
            "region": _s(acct.get("RegionName")),
            "premise_account": _s(acct.get("PremiseTypeEN")),
        })
    rows.sort(key=lambda r: (-(r["aed"] or 0), -(r["m3"] or 0), -r["alarms"]))

    # ── Sections ──
    by_acct = {a: [r for r in rows if r["account_status"] == a] for a in (ACCT_ACTIVE, ACCT_INACTIVE, ACCT_UNKNOWN)}
    by_cause = {}
    for r in rows:
        by_cause.setdefault(r["class"], []).append(r)
    by_scen = {s: [r for r in rows if r["scenario"] == s] for s in (SCEN_ACTIVE, SCEN_MOVED_OUT, SCEN_UNKNOWN)}
    total_aed = sum(r["aed"] or 0 for r in rows)
    total_m3 = sum(r["m3"] or 0 for r in rows)
    violation_meters = [r for r in rows if r["sap_violation"]]
    violation_aed = sum(r["aed"] or 0 for r in violation_meters)

    # 1. Account status (first filter)
    arows = [[a, fmt_num(len(v)), fmt_num(sum(r["m3"] or 0 for r in v)),
              fmt_num(sum(r["aed"] or 0 for r in v)), fmt_num(sum(1 for r in v if r["sap_violation"]))]
             for a, v in by_acct.items() if v]
    rep.section("1. Reverse flow by account status (first filter)",
                md_table(["Account status", "Meters", "Est. m³/month at risk", "Est. violation AED", "With Z9 violation"],
                         arows))
    rep.chart("Meters by account status", "bar", [(a, len(v)) for a, v in by_acct.items() if v], y="Meters")

    # 2. Cause class
    crows = [[c, fmt_num(len(v)), fmt_num(sum(r["alarms"] for r in v)),
              fmt_num(sum(r["m3"] or 0 for r in v)), fmt_num(sum(r["aed"] or 0 for r in v)),
              CLASS_ACTION.get(c, "—")] for c, v in by_cause.items()]
    rep.section(f"2. Reverse flow by cause — {WINDOW_DAYS} days to {fmt_dt(latest, False)}",
                md_table(["Cause", "Meters", "Alarms", "Est. m³/month", "Est. violation AED", "Action"], crows)
                + f"\n\n_Active: possible tampering (Z9) or missing NRV. Inactive: consumption check, possible "
                  f"tampering (Z9), leakage present or not. Violation amount is m³ at risk × premise-type tariff._")
    rep.chart("Reverse-flow meters by cause", "donut", [(c, len(v)) for c, v in by_cause.items()])

    # 3. Scenario (MoM 1.2)
    srows = [[s, fmt_num(len(v)), fmt_num(sum(r["m3"] or 0 for r in v)),
              fmt_num(sum(r["aed"] or 0 for r in v)),
              "Inspection candidate" if s == SCEN_ACTIVE else
              ("No inspection — premise note" if s == SCEN_MOVED_OUT else "Review by a person")]
             for s, v in by_scen.items() if v]
    rep.section("3. Reverse flow by scenario (MoM 1.2)",
                md_table(["Scenario", "Meters", "Est. m³/month", "Est. violation AED", "Action"], srows))

    # 4. Ranked list (top 40)
    hd = ["Meter (MSN)", "Contract account", "Account status", "Cause", "Consumption",
          "Region", "District", "Alarms", "Est. m³/month", "Est. AED",
          "Z9", "ZM", "Action"]
    lrows = [[r["msn"], r["account_number"], r["account_status"], r["class"], r["activity"],
              r["region"] or "—", r["district"] or "—", fmt_num(r["alarms"]),
              fmt_num(r["m3"], 1) if r["m3"] is not None else "—",
              fmt_num(r["aed"]) if r["aed"] else "—",
              "Y" if r["sap_violation"] else "N",
              "Y" if r["sap_inspection"] else "N",
              CLASS_ACTION.get(r["class"], "—")] for r in rows[:LIST_LIMIT]]
    rep.section("4. Premises ranked by violation amount / volume at risk",
                md_table(hd, lrows, LIST_LIMIT, len(rows)))

    # 5. Drill-downs (detail tables) — for the Streamlit "View list"
    dcols = ["Meter (MSN)", "Contract account", "Account status", "Cause", "Consumption",
             "Region", "District", "Alarms", "Est. m³/month", "Est. AED",
             "Z9 violation", "ZM inspection", "Action"]

    def drow(r):
        return [r["msn"], r["account_number"], r["account_status"], r["class"], r["activity"],
                r["region"] or "—", r["district"] or "—", r["alarms"],
                r["m3"] if r["m3"] is not None else None,
                r["aed"] if r["aed"] is not None else None,
                "Y" if r["sap_violation"] else "N",
                "Y" if r["sap_inspection"] else "N",
                CLASS_ACTION.get(r["class"], "—")]

    rep.detail("all", "All reverse-flow meters", dcols, [drow(r) for r in rows], total=len(rows))
    rep.detail("active", "Active with reverse flow — inspection candidate", dcols,
               [drow(r) for r in by_scen[SCEN_ACTIVE]], total=len(by_scen[SCEN_ACTIVE]))
    rep.detail("inactive", "Inactive / moved-out with reverse flow", dcols,
               [drow(r) for r in by_scen[SCEN_MOVED_OUT]], total=len(by_scen[SCEN_MOVED_OUT]))
    rep.detail("violation_z9", "Violation (QMART=Z9)", dcols,
               [drow(r) for r in violation_meters], total=len(violation_meters),
               note="Meters with a SAP QMART=Z9 violation notification. Direct evidence of tampering/violation.")
    rep.detail("inspection_zm", "Inspection / replacement (QMART=ZM)", dcols,
               [drow(r) for r in rows if r["sap_inspection"]], total=sum(1 for r in rows if r["sap_inspection"]),
               note="Meters with a SAP QMART=ZM meter inspection / replacement notification.")
    rep.detail("missing_nrv", "Missing NRV", dcols, [drow(r) for r in by_cause.get(CAUSE_NRV, [])],
               total=len(by_cause.get(CAUSE_NRV, [])))
    rep.detail("possible_tampering", "Possible tampering (no Z9 yet)", dcols,
               [drow(r) for r in by_cause.get(CAUSE_TAMPER, [])], total=len(by_cause.get(CAUSE_TAMPER, [])))
    rep.detail("leakage_inactive", "Leakage on inactive account", dcols,
               [drow(r) for r in by_cause.get(CAUSE_LEAK_INACTIVE, [])],
               total=len(by_cause.get(CAUSE_LEAK_INACTIVE, [])))

    # KPIs
    rep.kpi("active", "Active with reverse flow", len(by_scen[SCEN_ACTIVE]), better="down")
    rep.kpi("inactive", "Inactive / moved-out", len(by_scen[SCEN_MOVED_OUT]), better="down")
    rep.kpi("violation_z9", "Violation (Z9)", len(violation_meters), better="down")
    rep.kpi("inspection_zm", "Inspection / replacement (ZM)",
            sum(1 for r in rows if r["sap_inspection"]), better="down")
    rep.kpi("total_aed", "Total violation amount (AED)", round(total_aed), better="down")
    rep.kpi("violation_aed", "Violation (Z9) amount (AED)", round(violation_aed), better="down")
    rep.kpi("m3", "Est. m³/month at risk", round(total_m3), better="down")
    rep.kpi("scored", "Meters scored", len(rows))

    rep.facts.update({
        "window_end": fmt_dt(latest, False), "window_days": WINDOW_DAYS,
        "meters_scored": len(rows),
        "active_meters": len(by_scen[SCEN_ACTIVE]),
        "inactive_meters": len(by_scen[SCEN_MOVED_OUT]),
        "violation_z9": len(violation_meters),
        "inspection_zm": sum(1 for r in rows if r["sap_inspection"]),
        "total_m3_at_risk": round(total_m3),
        "total_aed": round(total_aed),
        "violation_aed": round(violation_aed),
    })
    rep.subject = (f"Reverse-flow revenue assurance – {NOW.strftime('%d %b %Y')}: "
                   f"{fmt_num(len(rows))} meters, {fmt_num(len(violation_meters))} Z9 violations, "
                   f"AED {fmt_num(round(total_aed))} at risk")
    if rep.banner:
        rep.subject = "[DATA STALE] " + rep.subject
    rep.summary = [
        f"{fmt_num(len(by_scen[SCEN_ACTIVE]))} active-account meters are inspection candidates; "
        f"{fmt_num(len(by_scen[SCEN_MOVED_OUT]))} moved-out accounts need no inspection.",
        f"{fmt_num(len(violation_meters))} meters have a SAP QMART=Z9 violation; "
        f"{fmt_num(sum(1 for r in rows if r['sap_inspection']))} have a QMART=ZM inspection/replacement.",
        f"Estimated violation amount AED {fmt_num(round(total_aed))} across {fmt_num(len(rows))} meters "
        f"({fmt_num(round(total_m3))} m³/month at risk).",
    ]
    return rep

if __name__ == "__main__":
    run_agent(build, ROLE)
