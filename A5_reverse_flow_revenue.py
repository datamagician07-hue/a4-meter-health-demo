"""
A5 · Reverse-Flow Revenue Assurance — QA/demo build (dummy data only).

Two-cause classification (Missing NRV / Possible tampering — incorrect installation removed),
account status (Active / Possibly moved-out / Disconnected (SAP) / Unknown),
consumption activity (Zero / Flat / Normal / High / Unknown),
and scenario (Moved-out / Active / Unknown) per MoM 1.2.

Emits a5_reverse_flow_signals (A5 → A6 contract) when WRITE_SIGNALS_INDEX = True.
"""
# ═══════════════════════════════ CONFIGURATION ═══════════════════════════════

import os
import json
import re
import threading

AGENT_DIR = "A5_reverse_flow_revenue"
AGENT_TITLE = "Reverse-Flow Revenue Assurance"
ROLE = "the revenue assurance analyst for Revenue Protection and Meter Services"
LLM_MODEL = "dgx-instruct-strict"

SERVER_KEYWORDS = ("HES",)
ALARM_SERVER_KEYWORDS = ("HES", "Water Alarm")
INDEX_ALARM = "wm_alarm-*"
INDEX_READS = "ami_tra-*"
F_READ_METER = "DeviceID.keyword"
F_READ_AT = "valdt"
F_READ_VALUE = "Amount"
READS_BATCH = 40
MIN_READ_SPAN_DAYS = 7

REVERSE_PHRASES = ["reverse flow"]
TAMPER_PHRASES = ["tamper"]
WINDOW_DAYS = 90
RECENT_DAYS = 30
BASELINE_FROM_DAYS = 90
TAMPER_DROP_PCT = 60
METERS_SCANNED = 500
LIST_LIMIT = 40
STALE_AFTER_HOURS = 48
TARIFF_AED_PER_M3 = {}

# ── Two-cause classification (incorrect installation removed) ──
CLASS_ACTION = {
    "Missing NRV": "Install NRV",
    "Possible tampering": "Revenue Protection inspection",
}

# ── Account status (MoM 1.2) ──
ACCT_ACTIVE = "Active"
ACCT_MOVED_OUT = "Possibly moved-out"
ACCT_DISCONNECTED = "Disconnected (SAP)"
ACCT_UNKNOWN = "Unknown"

# ── Consumption activity (MoM 1.2) ──
ACT_ZERO = "Zero"
ACT_FLAT = "Flat"
ACT_NORMAL = "Normal"
ACT_HIGH = "High"
ACT_UNKNOWN = "Unknown"
CONSUMPTION_ZERO_M3 = 0.02
CONSUMPTION_FLAT_M3 = 0.10
CONSUMPTION_HIGH_MULT = 2.0

# ── Scenario (MoM 1.2) ──
SCEN_MOVED_OUT = "Moved-out"
SCEN_ACTIVE = "Active"
SCEN_UNKNOWN = "Unknown"

# ── SAP disconnection (degrades safely when index absent) ──
SAP_DISCONNECTION_ENABLED = True
SAP_DISCONNECTION_INDEX = "sap-qa-crm-viqmel-notifications"
SAP_DISCONNECTION_FIELDS = {
    "account": "ZZCONACNO.keyword",
    "text": "QMTXT.keyword",
    "completed": "AUSVN",
    "created": "ERDAT",
}
SAP_DISCONNECTION_TEXT = "Disconnection"
SAP_DISCONNECTION_MIN_DATE = "2024-01-01"
SAP_DISCONNECTION_BATCH = 500

# ── Investigator (QA: off — no on-prem LLM; set 15 in production) ──
INVESTIGATE_CASES = 0
INVESTIGATE_STEPS = 4
INVESTIGATE_PARALLEL = 4
INVESTIGATE_RESERVE_S = 40
PATTERN_HOURLY_DAYS = 10
NEIGHBOUR_RADIUS_M = 300
NEIGHBOUR_MIN_METERS = 3
NEIGHBOUR_MIN_SHARE_PCT = 30
VACANT_MAX_M3_DAY = 0.02
CASES_KEPT = 5000

# ── A5 → A6 signal contract ──
SIGNAL_SCHEMA_A5_V1 = [
    "msn", "scenario", "account_status", "consumption_activity",
    "likely_cause", "action", "alarms", "first_alarm", "last_alarm",
    "est_m3_month", "est_aed_month", "contract_account", "premise_type",
    "emirate", "district", "lat", "lon",
]
WRITE_SIGNALS_INDEX = True
SIGNALS_INDEX = "a5_reverse_flow_signals"

FLOW = {
 "sources": [
  ["HES", "wm_alarm-*", "Reverse-flow and tampering alarms"],
  ["HES", "ami_tra-*", "Hourly register reads: consumption and location per meter"],
  ["HES", SAP_DISCONNECTION_INDEX, "SAP disconnection notifications (optional)"]
 ],
 "steps": [
  "Find every meter with reverse-flow alarms in the last 90 days",
  "Class each by pattern: missing NRV or possible tampering (two causes)",
  "Class account status (Active / Possibly moved-out / Disconnected (SAP) / Unknown)",
  "Class consumption activity (Zero / Flat / Normal / High / Unknown)",
  "Class scenario (Moved-out / Active / Unknown)",
  "Estimate volume at risk from the drop in daily consumption against baseline",
  "Rank premises by volume and write a5_reverse_flow_signals for A6"
 ],
 "outputs": [
  "Revenue assurance list email (Revenue Protection, Meter Services)",
  "Dashboard KPIs, charts and drill-downs",
  "A5 → A6 signal feed (Elastic index a5_reverse_flow_signals)"
 ]
}

# ==LOGIC==
# ═══════════════════════════════ LOGIC ═══════════════════════════════

CAUSES = {
    "missing_nrv": ("Missing NRV", "Install NRV", "Meter Services"),
    "possible_tampering": ("Possible tampering", "Revenue Protection inspection", "Revenue Protection"),
    "vacant_or_low_use": ("Vacant or very low use", "No visit: keep watching", "Meter Services"),
    "building_or_network": ("Building or network backflow", "Check the building supply and network pressure",
                            "Water Distribution"),
    "insufficient_evidence": ("Insufficient evidence", "Review by a person", "Revenue Protection"),
}
EVIDENCE_TOOLS = {
    "alarm_pattern": ("E1", "reverse-flow alarm days/hours pattern"),
    "consumption_series": ("E2", "weekly consumption series"),
    "neighbours": ("E3", "building / nearby reverse-flow share"),
    "case_history": ("E4", "earlier verdicts"),
}

def _phrases(field: str, phrases) -> dict:
    return {"bool": {"should": [{"match_phrase": {field: p}} for p in phrases], "minimum_should_match": 1}}

def _s(v):
    return None if v in (None, "") else str(v)

def _slug(v) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", str(v)).strip("_").lower()[:40] or "x"

def _meta(bucket) -> dict:
    return (docs({"hits": (bucket.get("meta") or {}).get("hits", {})}) or [{}])[0]

def _dtv(node):
    return parse_dt((node or {}).get("value_as_string") or (node or {}).get("value"))

def classify(alarms: int, span_days: float, tamper: bool, drop_pct) -> str:
    """Two-cause classification (MoM 1.2 + A5 session msg 76-80)."""
    if tamper or (drop_pct is not None and drop_pct >= TAMPER_DROP_PCT):
        return "Possible tampering"
    return "Missing NRV"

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

# ── MoM 1.2 classification helpers ──

def _load_disconnections(es, accounts) -> dict:
    """SAP disconnection notifications → {contract_account: latest_date}. Degrades to {} when absent."""
    if not SAP_DISCONNECTION_ENABLED or not accounts:
        return {}
    out = {}
    f_acct = SAP_DISCONNECTION_FIELDS["account"]
    f_text = SAP_DISCONNECTION_FIELDS["text"]
    f_done = SAP_DISCONNECTION_FIELDS["completed"]
    for i in range(0, len(accounts), SAP_DISCONNECTION_BATCH):
        part = [str(a) for a in accounts[i:i + SAP_DISCONNECTION_BATCH]]
        r = es.try_search(SAP_DISCONNECTION_INDEX, {
            "size": 0,
            "query": {"bool": {"filter": [
                {"terms": {f_acct: part}},
                {"match_phrase": {f_text: SAP_DISCONNECTION_TEXT}},
                {"exists": {"field": f_done}},
                rng(SAP_DISCONNECTION_FIELDS["created"],
                    gte=f"{SAP_DISCONNECTION_MIN_DATE}T00:00:00Z")
            ]}},
            "aggs": {"m": {"terms": {"field": f_acct, "size": len(part)},
                           "aggs": {"last": {"max": {"field": f_done}}}}}
        })
        if r is None:
            break
        for b in buckets(agg(r, "m")):
            dt = parse_dt((b.get("last") or {}).get("value_as_string"))
            if dt:
                out[str(b["key"])] = dt
    return out

def _account_status(msn, contract_account, meter_status, disconnections) -> str:
    ca = _s(contract_account)
    if ca and ca in disconnections:
        return ACCT_DISCONNECTED
    ms = (_s(meter_status) or "").upper()
    if ms == "AVLB":
        return ACCT_MOVED_OUT
    if ms in ("INST", "ACTIVE"):
        return ACCT_ACTIVE
    return ACCT_UNKNOWN

def _consumption_activity(after_m3, before_m3):
    """Classify consumption activity from per-day m³ (after = last 30d, before = 31-90d ago)."""
    if after_m3 is None:
        return ACT_UNKNOWN
    if after_m3 <= CONSUMPTION_ZERO_M3:
        return ACT_ZERO
    if after_m3 <= CONSUMPTION_FLAT_M3:
        return ACT_FLAT
    if before_m3 and before_m3 > 0 and after_m3 >= before_m3 * CONSUMPTION_HIGH_MULT:
        return ACT_HIGH
    return ACT_NORMAL

def _scenario(account_status, consumption_activity) -> str:
    if account_status == ACCT_MOVED_OUT or account_status == ACCT_DISCONNECTED:
        return SCEN_MOVED_OUT
    if account_status == ACCT_ACTIVE:
        return SCEN_ACTIVE
    if consumption_activity == ACT_ZERO:
        return SCEN_MOVED_OUT
    return SCEN_UNKNOWN

def _write_signals_index(es, sig_rows):
    """Write A5 signal rows to a5_reverse_flow_signals (same pattern as A4)."""
    schema = SIGNAL_SCHEMA_A5_V1
    run_at = NOW.isoformat()
    lines = []
    for doc in sig_rows:
        d = dict(doc)
        d["run_at"] = run_at
        lines.append(json.dumps({"index": {"_index": SIGNALS_INDEX, "_id": str(d.get("msn"))}}))
        lines.append(json.dumps(d, ensure_ascii=False))
    es.put_index(SIGNALS_INDEX, {
        "mappings": {"properties": {
            "msn": {"type": "keyword"}, "scenario": {"type": "keyword"},
            "account_status": {"type": "keyword"}, "consumption_activity": {"type": "keyword"},
            "likely_cause": {"type": "keyword"}, "action": {"type": "keyword"},
            "alarms": {"type": "integer"}, "first_alarm": {"type": "date"},
            "last_alarm": {"type": "date"}, "est_m3_month": {"type": "float"},
            "est_aed_month": {"type": "float"}, "contract_account": {"type": "keyword"},
            "premise_type": {"type": "keyword"}, "emirate": {"type": "keyword"},
            "district": {"type": "keyword"}, "lat": {"type": "float"}, "lon": {"type": "float"},
            "run_at": {"type": "date"},
        }}
    })
    es.bulk("\n".join(lines) + "\n")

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
    meta_src = ["MSN", "USN", "ContractAccount", "PremiseType", "AccountClassDesc", "MaterialCode",
                "ConnectionObject", "geoloc", "MaeterStatus"]

    stage("freshness check")
    s0 = alarm_es.search(INDEX_ALARM, {"size": 0, "aggs": {"latest": {"max": {"field": f_at}}}})
    latest = parse_dt((agg(s0, "latest") or {}).get("value_as_string") or val(agg(s0, "latest")))
    if latest is None:
        raise MCPError(f"{INDEX_ALARM}: no alarms")
    if age_hours(latest) > STALE_AFTER_HOURS:
        rep.banner.append(f"DATA STALE — latest meter alarm {fmt_dt(latest)}")
    end = (latest + timedelta(seconds=1)).isoformat()
    win = rng(f_at, gte=(latest - timedelta(days=WINDOW_DAYS)).isoformat(), lt=end)
    reverse, tamper = _phrases(f_desc, REVERSE_PHRASES), _phrases(f_desc, TAMPER_PHRASES)

    def q_overview():
        return alarm_es.search(INDEX_ALARM, {
            "size": 0, "track_total_hits": True,
            "query": {"bool": {"filter": [win, reverse]}},
            "aggs": {"meters": {"cardinality": {"field": f_msn, "precision_threshold": 40000}},
                     "weekly": {"date_histogram": {"field": f_at, "calendar_interval": "week",
                                                   "time_zone": TZ_OFFSET, "min_doc_count": 0},
                                "aggs": {"m": {"cardinality": {"field": f_msn}}}},
                     "ptype": {"terms": {"field": "PremiseType.keyword", "size": 8},
                               "aggs": {"m": {"cardinality": {"field": f_msn}}}}}})

    def q_meters():
        return alarm_es.search(INDEX_ALARM, {
            "size": 0, "query": {"bool": {"filter": [win, reverse]}},
            "aggs": {"m": {"terms": {"field": f_msn, "size": METERS_SCANNED},
                           "aggs": {"first": {"min": {"field": f_at}},
                                    "last": {"max": {"field": f_at}},
                                    "meta": {"top_hits": {"size": 1, "_source": meta_src,
                                                          "sort": [{f_at: "desc"}]}}}}}})

    def q_tamper():
        return alarm_es.search(INDEX_ALARM, {
            "size": 0, "query": {"bool": {"filter": [win, tamper]}},
            "aggs": {"m": {"terms": {"field": f_msn, "size": 2000}}}})

    res = run_parallel({"reverse-flow overview": q_overview, "reverse-flow meters": q_meters,
                        "tampering alarms": q_tamper}, rep)
    mb = buckets(agg(res.get("reverse-flow meters") or {}, "m"))
    tampered = {str(b["key"]) for b in buckets(agg(res.get("tampering alarms") or {}, "m"))}
    ids = [str(b["key"]) for b in mb]

    # Consumption before/after from ami_tra-*
    drops, locs, matched = {}, {}, 0
    if ids:
        stage("consumption before and after")
        split = (latest - timedelta(days=RECENT_DAYS)).isoformat()
        start = (latest - timedelta(days=BASELINE_FROM_DAYS)).isoformat()
        period = {"hi": {"max": {"field": F_READ_VALUE}}, "lo": {"min": {"field": F_READ_VALUE}},
                  "t0": {"min": {"field": F_READ_AT}}, "t1": {"max": {"field": F_READ_AT}}}

        def q_reads(part):
            return lambda: es.try_search(INDEX_READS, {
                "size": 0,
                "query": {"bool": {"filter": [{"terms": {F_READ_METER: part}},
                                              rng(F_READ_AT, gte=start, lt=end)]}},
                "aggs": {"m": {"terms": {"field": F_READ_METER, "size": len(part)},
                               "aggs": {"loc": {"top_hits": {"size": 1,
                                                             "_source": ["Emirates", "Zone", "District", "Sector"],
                                                             "sort": [{F_READ_AT: "desc"}]}},
                                        "after": {"filter": rng(F_READ_AT, gte=split, lt=end), "aggs": period},
                                        "before": {"filter": rng(F_READ_AT, gte=start, lt=split), "aggs": period}}}}})

        def per_day(node):
            hi, lo = sub(node, "hi"), sub(node, "lo")
            t0, t1 = _dtv(node.get("t0")), _dtv(node.get("t1"))
            if hi is None or lo is None or not t0 or not t1:
                return None
            days = (t1 - t0).total_seconds() / 86400
            return max(0.0, hi - lo) / days if days >= MIN_READ_SPAN_DAYS else None

        batches = {f"consumption {i+1}-{min(i+READS_BATCH, len(ids))}": q_reads(ids[i:i + READS_BATCH])
                   for i in range(0, len(ids), READS_BATCH)}
        got = run_parallel(batches, rep)
        failed = sum(1 for v in got.values() if v is None)
        for c in got.values():
            for b in buckets(agg(c or {}, "m")):
                locs[str(b["key"])] = (docs({"hits": (b.get("loc") or {}).get("hits", {})}) or [{}])[0]
                a_, b_ = per_day(b.get("after") or {}), per_day(b.get("before") or {})
                if a_ is not None and b_:
                    drops[str(b["key"])] = (b_, a_)
        if failed == len(batches):
            rep.issue(f"{INDEX_READS} not readable: no volume at risk is estimated; premises ranked by alarm count.")
        elif failed:
            rep.issue(f"{failed} of {len(batches)} consumption queries on {INDEX_READS} failed.")
        else:
            matched = len(set(drops) & set(ids))
            decision("consumption joined", f"{matched} of {len(ids)} reverse-flow meters matched {INDEX_READS}")

    # SAP disconnection
    accounts = [str(_meta(b).get("ContractAccount") or "") for b in mb]
    accounts = [a for a in accounts if a]
    disconnections = _load_disconnections(es, accounts)
    if SAP_DISCONNECTION_ENABLED and not disconnections:
        rep.issue(f"{SAP_DISCONNECTION_INDEX} not readable or empty: account status falls back to meter status only.")

    rows = []
    for b in mb:
        k, m = str(b["key"]), _meta(b)
        if suppressed(k) or suppressed(m.get("ContractAccount", "")):
            STATS["suppressed_rows"] += 1
            continue
        first = parse_dt((b.get("first") or {}).get("value_as_string"))
        last = parse_dt((b.get("last") or {}).get("value_as_string"))
        span = ((last - first).total_seconds() / 86400 + 1) if first and last else 1
        bef, aft = drops.get(k, (None, None))
        drop_pct = ((bef - aft) / bef * 100) if bef else None
        m3_month = max(0.0, (bef - aft) * 30) if bef is not None and aft is not None else None
        cls = classify(int(b["doc_count"]), span, k in tampered, drop_pct)
        acct = _account_status(k, m.get("ContractAccount"), m.get("MaeterStatus"), disconnections)
        act = _consumption_activity(aft, bef)
        scen = _scenario(acct, act)
        lc = locs.get(k) or {}
        rows.append({"emirate": _s(lc.get("Emirates")) or "Unknown",
                     "district": _s(lc.get("District")) or "Unknown",
                     "zone": _s(lc.get("Zone")) or "Unknown",
                     "msn": k, "meta": m, "alarms": int(b["doc_count"]),
                     "first": first, "last": last, "span": span,
                     "class": cls, "drop_pct": drop_pct, "m3": m3_month,
                     "account_status": acct, "consumption_activity": act, "scenario": scen,
                     "tamper": k in tampered, "before": bef, "after": aft})
    rows.sort(key=lambda r: (-(r["m3"] or 0), -r["alarms"]))

    ov = res.get("reverse-flow overview") or {}
    rf_meters = int(val(agg(ov, "meters"), 0) or 0)
    by_cls = {c: [r for r in rows if r["class"] == c] for c in CLASS_ACTION}
    total_m3 = sum(r["m3"] or 0 for r in rows)

    # Section 1
    crows = [[c, fmt_num(len(v)), fmt_num(sum(r["alarms"] for r in v)),
              fmt_num(sum(r["m3"] or 0 for r in v)), CLASS_ACTION[c]]
             for c, v in by_cls.items()]
    rep.section(f"1. Reverse flow by likely cause — {WINDOW_DAYS} days to {fmt_dt(latest, False)}",
                md_table(["Likely cause", "Meters", "Reverse-flow alarms", "Est. m³/month at risk", "Action"], crows)
                + f"\n\n_{fmt_num(rf_meters)} meters raised reverse-flow alarms; the {fmt_num(len(rows))} with the most alarms are classed. Two causes: Missing NRV (install NRV) and Possible tampering (Revenue Protection). Volume at risk is an estimate from the consumption drop against the meter's baseline._")
    rep.chart("Reverse-flow meters by likely cause", "donut",
              [(c, len(v)) for c, v in by_cls.items()],
              drill={"Missing NRV": "nrv", "Possible tampering": "tamper"})

    # Section 1b — by scenario
    by_scen = {}
    for r in rows:
        by_scen.setdefault(r["scenario"], []).append(r)
    if by_scen:
        scen_rows = [[k, fmt_num(len(v)), fmt_num(sum(r["m3"] or 0 for r in v))]
                     for k, v in sorted(by_scen.items(), key=lambda kv: -len(kv[1]))]
        rep.section("1b. Reverse flow by scenario",
                    md_table(["Scenario", "Meters", "Est. m³/month at risk"], scen_rows)
                    + "\n\n_Moved-out: account is closed/disconnected or consumption is zero. Active: account is active. Unknown: not enough signal._")
        rep.chart("Reverse-flow meters by scenario", "bar",
                  [(k, len(v)) for k, v in by_scen.items()], y="Meters")

    # Ranked list (with new columns)
    hd = ["Meter (MSN)", "Contract account", "Premise type", "District", "Emirate",
          "Likely cause", "Scenario", "Account status", "Consumption activity",
          "Alarms", "First", "Latest", "Consumption change", "Est. m³/month at risk", "Action"]
    lrows = [[r["msn"], r["meta"].get("ContractAccount"), r["meta"].get("PremiseType"),
              r["district"], r["emirate"], r["class"], r["scenario"],
              r["account_status"], r["consumption_activity"], fmt_num(r["alarms"]),
              fmt_dt(r["first"], False), fmt_dt(r["last"], False),
              fmt_pct(-r["drop_pct"], 0, True) if r["drop_pct"] is not None else "—",
              fmt_num(r["m3"], 1) if r["m3"] is not None else "—",
              CLASS_ACTION[r["class"]]]
             for r in rows[:LIST_LIMIT]]
    rep.section("2. Premises ranked by volume at risk", md_table(hd, lrows, LIST_LIMIT, len(rows)))

    # Section 3 — premise type
    pt = [(b["key"], sub(b, "m", 0)) for b in buckets(agg(ov, "ptype"))]
    if pt:
        rep.section("3. Reverse-flow meters by premise type",
                    md_table(["Premise type", "Meters"], [[k, fmt_num(v)] for k, v in pt]))

    # Section 3c — by account status
    by_acct = {}
    for r in rows:
        by_acct.setdefault(r["account_status"], []).append(r)
    if by_acct:
        acct_rows = [[k, fmt_num(len(v)), fmt_num(sum(r["m3"] or 0 for r in v))]
                     for k, v in sorted(by_acct.items(), key=lambda kv: -len(kv[1]))]
        rep.section("3c. Reverse flow by account status",
                    md_table(["Account status", "Meters", "Est. m³/month at risk"], acct_rows))
        rep.chart("Reverse-flow meters by account status", "bar",
                  [(k, len(v)) for k, v in by_acct.items()], y="Meters")

    # Section 3d — by consumption activity
    by_act = {}
    for r in rows:
        by_act.setdefault(r["consumption_activity"], []).append(r)
    if by_act:
        act_rows = [[k, fmt_num(len(v)), fmt_num(sum(r["m3"] or 0 for r in v))]
                    for k, v in sorted(by_act.items(), key=lambda kv: -len(kv[1]))]
        rep.section("3d. Reverse flow by consumption activity",
                    md_table(["Consumption activity", "Meters", "Est. m³/month at risk"], act_rows))
        rep.chart("Reverse-flow meters by consumption activity", "bar",
                  [(k, len(v)) for k, v in by_act.items()], y="Meters")

    # Section 4 — by emirate
    by_em = {}
    for r in rows:
        by_em.setdefault(r["emirate"], []).append(r)
    em_sorted = sorted(by_em.items(), key=lambda kv: -len(kv[1]))
    rep.section("4. Reverse flow by emirate",
                md_table(["Emirate", "Meters", "Est. m³/month at risk"],
                         [[k, fmt_num(len(v)), fmt_num(sum(r["m3"] or 0 for r in v))] for k, v in em_sorted]))
    rep.chart("Reverse-flow meters by emirate", "hbar", [(k, len(v)) for k, v in em_sorted], y="Meters")

    # Drill-downs
    dcols = ["Meter (MSN)", "Contract account", "Premise type", "Emirate", "District",
             "Likely cause", "Scenario", "Account status", "Consumption activity",
             "Alarms", "First alarm", "Latest alarm", "Consumption change %",
             "Est. m³/month at risk", "Action"]

    def drow(r):
        return [r["msn"], _s(r["meta"].get("ContractAccount")), _s(r["meta"].get("PremiseType")),
                r["emirate"], r["district"], r["class"], r["scenario"],
                r["account_status"], r["consumption_activity"], r["alarms"],
                fmt_dt(r["first"], False), fmt_dt(r["last"], False),
                round(-r["drop_pct"], 1) if r["drop_pct"] is not None else None,
                round(r["m3"], 1) if r["m3"] is not None else None,
                CLASS_ACTION[r["class"]]]

    def lst(key, label, subset, note):
        if subset:
            rep.detail(key, label, dcols, [drow(r) for r in subset], note=note)

    lst("rf_meters", "Reverse-flow meters classed", rows, "Classed reverse-flow meters.")
    lst("nrv", "Missing NRV: install a non-return valve", by_cls["Missing NRV"], "Short, recurring reverse-flow alarms.")
    lst("tamper", "Possible tampering: Revenue Protection inspection", by_cls["Possible tampering"],
        f"A tampering alarm, or consumption down {TAMPER_DROP_PCT}% or more against the meter's baseline.")
    lst("moved_out", "Moved-out accounts", by_scen.get(SCEN_MOVED_OUT, []), "Closed/disconnected accounts or zero consumption.")
    lst("active", "Active accounts with reverse flow", by_scen.get(SCEN_ACTIVE, []), "Active accounts needing investigation.")
    for k, v in by_acct.items():
        lst("acct_" + _slug(k), f"Account status: {k}", v, f"Reverse-flow meters with account status {k}.")
    for k, v in by_act.items():
        lst("act_" + _slug(k), f"Consumption activity: {k}", v, f"Reverse-flow meters with consumption activity {k}.")

    # KPIs / subject / summary
    nrv, tam = len(by_cls["Missing NRV"]), len(by_cls["Possible tampering"])
    funnel("Reverse-flow alarms", total_hits(ov), f"{WINDOW_DAYS} days of wm_alarm-*", "alarms")
    funnel("Meters with reverse flow", rf_meters, "distinct meters (MSN)", "meters")
    funnel("Meters classed", len(rows), f"the {METERS_SCANNED} with the most alarms", "meters")
    funnel("Possible tampering: inspect", tam, "tampering alarm or consumption drop", "premises")
    rep.kpi("rf_meters", f"Reverse-flow meters ({WINDOW_DAYS} d)", rf_meters, better="down")
    rep.kpi("at_risk_m3", "Est. m³ per month at risk", total_m3, unit="m³", better="down")
    rep.kpi("nrv", "NRV installs", nrv, better="down")
    rep.kpi("tamper", "Tampering inspections", tam, better="down")
    rep.kpi("moved_out", "Moved-out accounts", len(by_scen.get(SCEN_MOVED_OUT, [])), better="down")
    rep.kpi("active", "Active accounts", len(by_scen.get(SCEN_ACTIVE, [])), better="down")
    rep.facts.update({"window_end": fmt_dt(latest, False), "reverse_flow_meters": rf_meters,
                      "meters_classed": len(rows), "missing_nrv": nrv, "possible_tampering": tam,
                      "est_m3_per_month_at_risk": round(total_m3, 1),
                      "moved_out_accounts": len(by_scen.get(SCEN_MOVED_OUT, [])),
                      "active_accounts": len(by_scen.get(SCEN_ACTIVE, [])),
                      "signals_emitted": len(rows),
                      "signals_index_written": len(rows) if WRITE_SIGNALS_INDEX else 0})
    rep.subject = (f"Reverse flow – {NOW.strftime('%d %b %Y')}: {fmt_num(rf_meters)} meters, "
                   f"{fmt_num(nrv)} NRV, {fmt_num(tam)} tampering, "
                   f"{fmt_num(len(by_scen.get(SCEN_MOVED_OUT, [])))} moved-out")
    if rep.banner:
        rep.subject = "[DATA STALE] " + rep.subject
    rep.summary = [
        f"{fmt_num(rf_meters)} water meters raised reverse-flow alarms in the last {WINDOW_DAYS} days.",
        f"{fmt_num(nrv)} look like a missing NRV and {fmt_num(tam)} possible tampering.",
        f"{fmt_num(len(by_scen.get(SCEN_MOVED_OUT, [])))} moved-out accounts, {fmt_num(len(by_scen.get(SCEN_ACTIVE, [])))} active accounts; "
        f"an estimated {fmt_num(total_m3)} m³ a month is at risk."
    ]

    # ── A5 → A6 signal write ──
    sig_rows = []
    for r in rows:
        ll = _latlon(r["meta"].get("geoloc"))
        sig_rows.append({
            "msn": r["msn"],
            "scenario": r["scenario"],
            "account_status": r["account_status"],
            "consumption_activity": r["consumption_activity"],
            "likely_cause": r["class"],
            "action": CLASS_ACTION[r["class"]],
            "alarms": r["alarms"],
            "first_alarm": r["first"].isoformat() if r["first"] else None,
            "last_alarm": r["last"].isoformat() if r["last"] else None,
            "est_m3_month": round(r["m3"], 2) if r["m3"] is not None else None,
            "est_aed_month": round(r["aed"], 2) if r.get("aed") else None,
            "contract_account": _s(r["meta"].get("ContractAccount")),
            "premise_type": _s(r["meta"].get("PremiseType")),
            "emirate": r["emirate"],
            "district": r["district"],
            "lat": ll[0] if ll else None,
            "lon": ll[1] if ll else None,
        })
    rep.detail("signals", "Reverse-flow signals for Field Visit Prioritiser (A5 → A6 contract v1)",
               SIGNAL_SCHEMA_A5_V1, [[s.get(k) for k in SIGNAL_SCHEMA_A5_V1] for s in sig_rows],
               note="Versioned handoff to Agent 6. A6 applies its own dispatch rules.")
    if WRITE_SIGNALS_INDEX and sig_rows:
        try:
            _write_signals_index(es, sig_rows)
            decision("signals index", f"wrote {len(sig_rows)} signal rows to {SIGNALS_INDEX}")
        except Exception as e:
            rep.issue(f"Could not write signals to {SIGNALS_INDEX}: {type(e).__name__}: {str(e)[:160]}")

    return rep

if __name__ == "__main__":
    run_agent(build, ROLE)
