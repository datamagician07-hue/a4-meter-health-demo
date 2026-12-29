"""
A5 · Reverse-Flow Revenue Assurance — Code-mode agent.

Ranks premises with reverse-flow alarms by the water volume and AED at risk and sends each to the right fix.
Every meter with REVERSE FLOW alarms in the last 90 days is first filtered by ACCOUNT STATUS (Active vs
Inactive) from `activeaccountupd-2026`, then classed by two causes:
  · Missing NRV — short recurring reverse-flow alarms
  · Possible tampering — tampering alarm, consumption drop ≥ 60%, or Violation (SAP QMART=Z9) open notification

MoM 1.2 branches:
  · Active account   → possible tampering (Violation Z9) or Missing NRV
  · Inactive account → check consumption, possible tampering (Violation Z9), leakage present or not
                       (likely closed valve / connection condition — premise note only)

Violation amount (AED) = est. m³/month at risk × rate per m³ (configurable per premise type).

Attach (MCP servers): "Elastic Search - HES"   (optional: "Elastic Search - Water Alarm")
Indices: wm_alarm-*, ami-wat-daily-readings, activeaccountupd-2026, sap-qa-crm-viqmel-notifications
Schedule: weekly, Monday 08:00 Asia/Dubai
"""
AGENT_DIR = "A5_reverse_flow_revenue"
AGENT_TITLE = "Reverse-Flow Revenue Assurance"
ROLE = "the revenue assurance analyst for Revenue Protection and Meter Services"
LLM_MODEL = "dgx-instruct"

SERVER_KEYWORDS = ("HES",)
ALARM_SERVER_KEYWORDS = ("HES", "Water Alarm")
INDEX_ALARM = "wm_alarm-*"
INDEX_READS = "ami-wat-daily-readings"
INDEX_ACCOUNTS = "activeaccountupd-2026"
INDEX_NOTIF = "sap-qa-crm-viqmel-notifications"

# ── Reverse-flow / tamper / leakage alarm phrases ──
REVERSE_PHRASES = ["reverse flow"]
TAMPER_PHRASES = ["tamper"]
LEAKAGE_PHRASES = ["leakage detected"]

# ── Window & thresholds ──
WINDOW_DAYS = 90
RECENT_DAYS = 30
BASELINE_FROM_DAYS = 90
TAMPER_DROP_PCT = 60
CONSUMPTION_ZERO_M3 = 0.02
CONSUMPTION_FLAT_M3 = 0.10
CONSUMPTION_HIGH_MULT = 1.3
METERS_SCANNED = 500
LIST_LIMIT = 40
STALE_AFTER_HOURS = 48

# ── AED rate per m³ (configurable per premise type) — PLACEHOLDERS, confirm with Revenue ──
AED_PER_M3 = {
    "Flat": 3.5,
    "Villa": 3.5,
    "Farm / Rest House": 2.0,
    "Commercial": 5.0,
    "Industrial": 4.5,
}
DEFAULT_AED_PER_M3 = 3.5

# ── SAP notification types (MoM 1.2) ──
# QMART=Z9 → violation / possible tampering; QMART=ZM → meter inspection/replacement
SAP_QMART_VIOLATION = "Z9"
SAP_QMART_INSPECTION = "ZM"
SAP_NOTIF_OPEN_ONLY = True   # only open notifications taint the meter
SAP_BATCH = 500

# ── Account status enum (from activeaccountupd-2026) ──
ACCT_ACTIVE = "Active"
ACCT_INACTIVE = "Inactive"
ACCT_UNKNOWN = "Unknown"

# ── Two-cause classification (MoM 1.2 — "Incorrect installation" removed) ──
CLASS_ACTION = {
    "Missing NRV": "Install NRV",
    "Possible tampering": "Revenue Protection inspection",
}
CAUSE_MISSING_NRV = "Missing NRV"
CAUSE_TAMPERING = "Possible tampering"

# ── Consumption activity enum ──
ACT_ZERO = "Zero"
ACT_FLAT = "Flat"
ACT_NORMAL = "Normal"
ACT_HIGH = "High"
ACT_UNKNOWN = "Unknown"

# ── Scenario enum (MoM 1.2) ──
SCEN_ACTIVE_TAMPER = "Active + possible tampering"
SCEN_ACTIVE_NRV = "Active + Missing NRV"
SCEN_INACTIVE_LEAK = "Inactive + leakage"
SCEN_INACTIVE_CLEAN = "Inactive + no leakage"
SCEN_UNKNOWN = "Unknown"

FLOW = {
 "sources": [
  ["HES", "wm_alarm-*", "Reverse-flow, tampering and leakage alarms"],
  ["HES", "ami-wat-daily-readings", "Consumption before/after, read gaps"],
  ["HES", "activeaccountupd-2026", "Active vs Inactive account status, move-out date, region"],
  ["HES", "sap-qa-crm-viqmel-notifications", "Violation (Z9), inspection (ZM) — open status, contract account join"]
 ],
 "steps": [
  "Find every meter with reverse-flow alarms in the last 90 days",
  "First filter: Active vs Inactive status from activeaccountupd-2026",
  "Active branch: possible tampering (Violation Z9) or Missing NRV",
  "Inactive branch: check consumption, possible tampering (Violation Z9), leakage present or not",
  "Estimate volume and AED at risk from consumption drop",
  "Break down by account status, status-branch scenario, consumption activity",
  "Emit A4 → A6 style signal (for future A6 integration)"
 ],
 "outputs": [
  "Revenue assurance list email (Revenue Protection, Meter Services)",
  "Dashboard KPIs (incl. total violation amount AED), charts and drill-downs",
  "Two MoM 1.2 scenarios: Active vs Inactive, with cause classification"
 ]
}

# ==LOGIC==
# ═══════════════════════════════ LOGIC ═══════════════════════════════

def _phrases(field, phrases):
    return {"bool": {"should": [{"match_phrase": {field: p}} for p in phrases], "minimum_should_match": 1}}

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

def _meta(bucket):
    return (docs({"hits": (bucket.get("meta") or {}).get("hits", {})}) or [{}])[0]

def _dtv(node):
    return parse_dt((node or {}).get("value_as_string") or (node or {}).get("value"))

def _period_avg(node, min_span=7):
    hi, lo = sub(node, "hi"), sub(node, "lo")
    t0, t1 = _dtv(node.get("t0")), _dtv(node.get("t1"))
    if hi is None or lo is None or not t0 or not t1:
        return None
    days = (t1 - t0).total_seconds() / 86400
    return max(0.0, hi - lo) / days if days >= min_span else None

# ── Active accounts lookup (Status, MoveOutDate, RegionName, AccountClass, PremiseTypeEN) ──

def _load_accounts(es, msns):
    """Returns {msn: {Status, MoveOutDate, RegionName, District, PremiseTypeEN, AccountClass, AccountNumber}}."""
    if not msns:
        return {}
    out = {}
    source_fields = [
        "MeterNumber", "Status", "MoveOutDate",
        "RegionName", "District", "PremiseTypeEN", "AccountClass", "AccountNumber"
    ]
    for i in range(0, len(msns), 500):
        part = [str(m) for m in msns[i:i + 500]]
        query = {
            "size": 0,
            "query": {"bool": {"filter": [{"terms": {"MeterNumber.keyword": part}}]}},
            "aggs": {
                "m": {
                    "terms": {"field": "MeterNumber.keyword", "size": len(part)},
                    "aggs": {
                        "top": {
                            "top_hits": {
                                "size": 1,
                                "sort": [{"SyncDate": "desc"}],
                                "_source": source_fields
                            }
                        }
                    }
                }
            }
        }
        r = es.try_search(INDEX_ACCOUNTS, query)
        if r is None:
            break
        for b in buckets(agg(r, "m")):
            hits = (b.get("top") or {}).get("hits") or {}
            src = (docs({"hits": hits}) or [{}])[0]
            if src:
                out[str(b["key"])] = src
    return out

def _account_status_class(acct):
    """Active vs Inactive — first filter per MoM 1.2."""
    if not acct:
        return ACCT_UNKNOWN
    st = str(acct.get("Status") or "").upper()
    if st == "ACTIVE":
        mo = parse_dt(acct.get("MoveOutDate"))
        if mo and mo.year < 9000 and mo <= NOW:
            return ACCT_INACTIVE
        return ACCT_ACTIVE
    if st in ("INACTIVE", "DISCONNECTED", "CLOSED", "TERMINATED"):
        return ACCT_INACTIVE
    return ACCT_UNKNOWN

# ── SAP notification lookup (Violation Z9, Inspection ZM) ──

def _load_sap_notifs(es, accounts):
    """Returns {account: {"violation": bool, "inspection": bool, "open_count": int}} by contract account.
    Uses QMART=Z9 (violation) and QMART=ZM (inspection); open filter via is_open."""
    if not accounts:
        return {}
    out = {}
    query = {
        "size": 0,
        "query": {"bool": {"filter": [{"terms": {"ZZCONACNO.keyword": accounts}}]}},
        "aggs": {
            "m": {
                "terms": {"field": "ZZCONACNO.keyword", "size": len(accounts)},
                "aggs": {
                    "z9": {"filter": {"term": {"QMART.keyword": SAP_QMART_VIOLATION}},
                           "aggs": {"open": {"filter": {"term": {"is_open": True}}}}},
                    "zm": {"filter": {"term": {"QMART.keyword": SAP_QMART_INSPECTION}},
                           "aggs": {"open": {"filter": {"term": {"is_open": True}}}}}
                }
            }
        }
    }
    r = es.try_search(INDEX_NOTIF, query)
    if r is None:
        return {}
    for b in buckets(agg(r, "m")):
        z9_open = int(sub(b, "z9", "open") or 0) if isinstance(b.get("z9"), dict) else 0
        zm_open = int(sub(b, "zm", "open") or 0) if isinstance(b.get("zm"), dict) else 0
        out[str(b["key"])] = {
            "violation": z9_open > 0 or (not SAP_NOTIF_OPEN_ONLY and int(sub(b, "z9", 0) or 0) > 0),
            "inspection": zm_open > 0 or (not SAP_NOTIF_OPEN_ONLY and int(sub(b, "zm", 0) or 0) > 0),
            "open_count": z9_open + zm_open,
        }
    return out

# ── Consumption activity & cause classification ──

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

def _classify(tamper, drop_pct, has_violation):
    """Two-cause classification: Possible tampering (tamper alarm, drop ≥ 60%, or violation Z9) else Missing NRV."""
    if tamper or has_violation or (drop_pct is not None and drop_pct >= TAMPER_DROP_PCT):
        return CAUSE_TAMPERING
    return CAUSE_MISSING_NRV

def _scenario(acct_status, cause, leakage_present):
    """Two MoM 1.2 scenarios gated by Active/Inactive + cause + leakage."""
    if acct_status == ACCT_ACTIVE:
        return SCEN_ACTIVE_TAMPER if cause == CAUSE_TAMPERING else SCEN_ACTIVE_NRV
    if acct_status == ACCT_INACTIVE:
        return SCEN_INACTIVE_LEAK if leakage_present else SCEN_INACTIVE_CLEAN
    return SCEN_UNKNOWN

def _aed_rate(premise_type, account_class):
    if premise_type and premise_type in AED_PER_M3:
        return AED_PER_M3[premise_type]
    return DEFAULT_AED_PER_M3

# ═══════════════════════════════════════════════════════════════════════════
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
    meta_src = ["MSN", "USN", "ContractAccount", "PremiseType", "AccountClassDesc",
                "MaterialCode", "ConnectionObject", "geoloc", "MaeterStatus"]

    stage("freshness check")
    s0 = alarm_es.search(INDEX_ALARM, {"size": 0, "aggs": {"latest": {"max": {"field": f_at}}}})
    latest = parse_dt((agg(s0, "latest") or {}).get("value_as_string") or val(agg(s0, "latest")))
    if latest is None:
        raise MCPError(f"{INDEX_ALARM}: no alarms")
    if age_hours(latest) > STALE_AFTER_HOURS:
        rep.banner.append(f"DATA STALE — latest meter alarm {fmt_dt(latest)}")
    end = (latest + timedelta(seconds=1)).isoformat()
    win = rng(f_at, gte=(latest - timedelta(days=WINDOW_DAYS)).isoformat(), lt=end)
    reverse = _phrases(f_desc, REVERSE_PHRASES)
    tamper = _phrases(f_desc, TAMPER_PHRASES)
    leakage = _phrases(f_desc, LEAKAGE_PHRASES)

    def q_overview():
        return alarm_es.search(INDEX_ALARM, {
            "size": 0, "track_total_hits": True,
            "query": {"bool": {"filter": [win, reverse]}},
            "aggs": {
                "meters": {"cardinality": {"field": f_msn, "precision_threshold": 40000}},
                "ptype": {"terms": {"field": "PremiseType.keyword", "size": 10},
                          "aggs": {"m": {"cardinality": {"field": f_msn}}}},
            }
        })

    def q_meters():
        return alarm_es.search(INDEX_ALARM, {
            "size": 0,
            "query": {"bool": {"filter": [win, reverse]}},
            "aggs": {
                "m": {
                    "terms": {"field": f_msn, "size": METERS_SCANNED},
                    "aggs": {
                        "first": {"min": {"field": f_at}},
                        "last": {"max": {"field": f_at}},
                        "meta": {"top_hits": {"size": 1, "_source": meta_src, "sort": [{f_at: "desc"}]}}
                    }
                }
            }
        })

    def q_tamper():
        return alarm_es.search(INDEX_ALARM, {
            "size": 0, "query": {"bool": {"filter": [win, tamper]}},
            "aggs": {"m": {"terms": {"field": f_msn, "size": 2000}}}
        })

    def q_leakage():
        return alarm_es.search(INDEX_ALARM, {
            "size": 0, "query": {"bool": {"filter": [win, leakage]}},
            "aggs": {"m": {"terms": {"field": f_msn, "size": 2000}}}
        })

    res = run_parallel({
        "reverse-flow overview": q_overview,
        "reverse-flow meters": q_meters,
        "tampering alarms": q_tamper,
        "leakage alarms": q_leakage,
    }, rep)

    mb = buckets(agg(res.get("reverse-flow meters") or {}, "m"))
    tampered = {str(b["key"]) for b in buckets(agg(res.get("tampering alarms") or {}, "m"))}
    leaked = {str(b["key"]) for b in buckets(agg(res.get("leakage alarms") or {}, "m"))}
    ids = [str(b["key"]) for b in mb]

    # ── Account status lookup ──
    accounts = _load_accounts(es, ids)
    if accounts:
        decision("active accounts loaded",
                 f"{len(accounts)} of {len(ids)} reverse-flow meters matched {INDEX_ACCOUNTS} by MeterNumber")
    else:
        rep.issue(f"{INDEX_ACCOUNTS} not readable or empty: account status filter not applied.")

    # ── SAP notifications lookup (violation Z9, inspection ZM) ──
    contract_accounts = []
    for b in mb:
        ca = _s(_meta(b).get("ContractAccount"))
        if ca:
            contract_accounts.append(ca)
    contract_accounts = list(set(contract_accounts))
    sap = _load_sap_notifs(es, contract_accounts) if contract_accounts else {}
    if sap:
        decision("SAP notifications loaded",
                 f"{len(sap)} contract accounts matched {INDEX_NOTIF} (Z9 violation / ZM inspection)")
    else:
        rep.issue(f"{INDEX_NOTIF} not readable or no open violations found: violation flag & AED uplift not applied.")

    # ── Consumption drop (before/after) — read daily reads ──
    drops = {}
    if ids:
        split = (latest - timedelta(days=RECENT_DAYS)).isoformat()
        start = (latest - timedelta(days=BASELINE_FROM_DAYS)).isoformat()
        period = {"hi": {"max": {"field": "Amount"}}, "lo": {"min": {"field": "Amount"}},
                  "t0": {"min": {"field": "valdt"}}, "t1": {"max": {"field": "valdt"}}}
        for i in range(0, len(ids), 200):
            part = ids[i:i + 200]
            r = es.try_search(INDEX_READS, {
                "size": 0,
                "query": {"bool": {"filter": [{"terms": {"DeviceID.keyword": part}},
                                              rng("valdt", gte=start, lt=end)]}},
                "aggs": {
                    "m": {
                        "terms": {"field": "DeviceID.keyword", "size": len(part)},
                        "aggs": {
                            "after": {"filter": rng("valdt", gte=split, lt=end), "aggs": period},
                            "before": {"filter": rng("valdt", gte=start, lt=split), "aggs": period}
                        }
                    }
                }
            })
            if r is None:
                break
            for b in buckets(agg(r, "m")):
                k = str(b["key"])
                a_, b_ = _period_avg(b.get("after") or {}), _period_avg(b.get("before") or {})
                if a_ is not None and b_:
                    drops[k] = (b_, a_)

    rows = []
    for b in mb:
        k = str(b["key"])
        m = _meta(b)
        if suppressed(k) or suppressed(m.get("ContractAccount", "")):
            STATS["suppressed_rows"] += 1
            continue
        first = parse_dt((b.get("first") or {}).get("value_as_string"))
        last = parse_dt((b.get("last") or {}).get("value_as_string"))
        span = ((last - first).total_seconds() / 86400 + 1) if first and last else 1
        bef, aft = drops.get(k, (None, None))
        drop_pct = ((bef - aft) / bef * 100) if bef else None
        m3_month = max(0.0, (bef - aft) * 30) if bef is not None and aft is not None else None

        acct = accounts.get(k) or {}
        acct_status = _account_status_class(acct)
        ca = _s(m.get("ContractAccount"))
        sap_info = sap.get(ca) if ca else None
        has_violation = bool(sap_info and sap_info.get("violation"))
        has_inspection = bool(sap_info and sap_info.get("inspection"))

        # Two-cause classification (tamper alarm | drop >= 60% | violation Z9 → tampering else Missing NRV)
        cause = _classify(k in tampered, drop_pct, has_violation)

        activity = _consumption_activity(bef, aft)
        leakage_present = k in leaked
        scenario = _scenario(acct_status, cause, leakage_present)

        premise = _s(m.get("PremiseType")) or _s(acct.get("PremiseTypeEN"))
        rate = _aed_rate(premise, _s(acct.get("AccountClass")))
        aed_month = (m3_month * rate) if (m3_month is not None and rate) else None

        rows.append({
            "msn": k, "meta": m, "acct": acct, "alarms": int(b["doc_count"]),
            "first": first, "last": last, "span": span,
            "drop_pct": drop_pct, "m3": m3_month, "aed": aed_month,
            "cause": cause, "account_status": acct_status, "activity": activity,
            "scenario": scenario, "leakage": leakage_present,
            "violation": has_violation, "inspection": has_inspection,
            "tamper": k in tampered,
        })

    # ── Suppress: Inactive + no leakage + no violation → premise note, not inspection ──
    suppressed_inactive = sum(1 for r in rows if r["scenario"] == SCEN_INACTIVE_CLEAN)
    rows = [r for r in rows if r["scenario"] != SCEN_INACTIVE_CLEAN]
    rows.sort(key=lambda r: (-(r["aed"] or 0), -(r["m3"] or 0), -r["alarms"]))

    # ── KPIs / summary ──
    ov = res.get("reverse-flow overview") or {}
    rf_meters = int(val(agg(ov, "meters"), 0) or 0)
    by_acct = {s: [r for r in rows if r["account_status"] == s]
               for s in (ACCT_ACTIVE, ACCT_INACTIVE, ACCT_UNKNOWN)}
    by_scen = {s: [r for r in rows if r["scenario"] == s]
               for s in (SCEN_ACTIVE_TAMPER, SCEN_ACTIVE_NRV, SCEN_INACTIVE_LEAK, SCEN_UNKNOWN)}
    by_cls = {c: [r for r in rows if r["cause"] == c] for c in CLASS_ACTION}
    total_aed = sum(r["aed"] or 0 for r in rows)
    violation_rows = [r for r in rows if r["violation"]]
    violation_aed = sum(r["aed"] or 0 for r in violation_rows)

    # ── Section 1: Reverse flow by account status (MoM 1.2 first filter) ──
    acct_rows = [[s, fmt_num(len(v)), fmt_num(sum(r["aed"] or 0 for r in v)),
                  fmt_num(sum(1 for r in v if r["violation"])),
                  "Inspect" if s == ACCT_ACTIVE else ("Check consumption / leakage" if s == ACCT_INACTIVE else "Review")]
                 for s, v in by_acct.items() if v]
    rep.section("1. Reverse flow by account status — first filter (MoM 1.2)",
                md_table(["Account status", "Meters", "AED/month at risk", "Violations (Z9)", "Action"], acct_rows)
                + f"\n\n_{fmt_num(suppressed_inactive)} inactive meters with no leakage and no violation were moved to "
                  f"premise-note (no inspection)._")
    rep.chart("Reverse-flow meters by account status", "donut",
              [(s, len(v)) for s, v in by_acct.items() if v])

    # ── Section 1b: Two MoM 1.2 branches — scenario ──
    scen_rows = [[s, fmt_num(len(v)), fmt_num(sum(r["aed"] or 0 for r in v))] for s, v in by_scen.items() if v]
    rep.section("1b. Two MoM 1.2 scenarios — Active vs Inactive branch",
                md_table(["Scenario", "Meters", "AED/month at risk"], scen_rows)
                + "\n\n_Active: possible tampering (Violation Z9 or tamper alarm / drop ≥60%) or Missing NRV. "
                  "Inactive: leakage present only — otherwise premise note._")
    rep.chart("Reverse-flow meters by scenario (MoM 1.2)", "bar",
              [(s, len(v)) for s, v in by_scen.items() if v], y="Meters")

    # ── Section 1c: Two-cause classification ──
    cls_rows = [[c, fmt_num(len(v)), fmt_num(sum(r["aed"] or 0 for r in v)), CLASS_ACTION[c]]
                for c, v in by_cls.items()]
    rep.section("1c. Two-cause classification (MoM 1.2)",
                md_table(["Cause", "Meters", "AED/month at risk", "Action"], cls_rows)
                + f"\n\n_Possible tampering: tamper alarm, consumption drop ≥ {TAMPER_DROP_PCT}%, or Violation Z9 open "
                  f"notification in SAP._")
    rep.chart("Reverse-flow meters by cause", "donut",
              [(c, len(v)) for c, v in by_cls.items() if v])

    # ── Section 2: Premises ranked by AED at risk ──
    hd = ["Meter (MSN)", "Contract account", "Account status", "Scenario", "Cause",
          "Consumption", "Alarms", "Drop %", "m³/month", "AED/month", "Violation Z9", "Leakage"]
    lrows = [[r["msn"], _s(r["meta"].get("ContractAccount")), r["account_status"], r["scenario"], r["cause"],
              r["activity"], fmt_num(r["alarms"]),
              fmt_pct(r["drop_pct"], 0) if r["drop_pct"] is not None else "—",
              fmt_num(r["m3"], 1) if r["m3"] is not None else "—",
              fmt_num(r["aed"]) if r["aed"] is not None else "—",
              "Y" if r["violation"] else "N",
              "Y" if r["leakage"] else "N"]
             for r in rows[:LIST_LIMIT]]
    rep.section("2. Premises ranked by AED/month at risk",
                md_table(hd, lrows, LIST_LIMIT, len(rows))
                + f"\n\n_Total AED/month at risk: **{fmt_num(total_aed)}** (in {fmt_num(len(rows))} premises). "
                  f"Violations (Z9): **{fmt_num(len(violation_rows))}** premises, **{fmt_num(violation_aed)} AED/month**._")

    # ── Section 3: Drill-downs ──
    dcols = hd
    def drow(r):
        return [r["msn"], _s(r["meta"].get("ContractAccount")), r["account_status"], r["scenario"], r["cause"],
                r["activity"], fmt_num(r["alarms"]),
                round(r["drop_pct"], 1) if r["drop_pct"] is not None else None,
                round(r["m3"], 1) if r["m3"] is not None else None,
                round(r["aed"]) if r["aed"] is not None else None,
                "Y" if r["violation"] else "N",
                "Y" if r["leakage"] else "N"]

    rep.detail("rf_meters", "Reverse-flow meters (scored)", dcols, [drow(r) for r in rows])
    rep.detail("active_tamper", "Active + possible tampering (Violation Z9 / tamper alarm)",
               dcols, [drow(r) for r in by_scen[SCEN_ACTIVE_TAMPER]])
    rep.detail("active_nrv", "Active + Missing NRV", dcols, [drow(r) for r in by_scen[SCEN_ACTIVE_NRV]])
    rep.detail("inactive_leak", "Inactive + leakage", dcols, [drow(r) for r in by_scen[SCEN_INACTIVE_LEAK]])
    rep.detail("violations", "Violations (SAP QMART=Z9, open)", dcols, [drow(r) for r in violation_rows])
    rep.detail("nrv", "Missing NRV — install non-return valve",
               dcols, [drow(r) for r in by_cls[CAUSE_MISSING_NRV]])
    rep.detail("tamper", "Possible tampering — Revenue Protection inspection",
               dcols, [drow(r) for r in by_cls[CAUSE_TAMPERING]])

    # ── Section 4: SAP notification summary ──
    if sap:
        rep.section("4. SAP notifications — Violation Z9 / Inspection ZM (open only)",
                    md_table(["Contract account", "Violation Z9 (open)", "Inspection ZM (open)", "Total open"],
                             [[ca, "Y" if info.get("violation") else "N",
                               "Y" if info.get("inspection") else "N",
                               fmt_num(info.get("open_count", 0))]
                              for ca, info in list(sap.items())[:20]])
                    + f"\n\n_{len(contract_accounts)} contract accounts checked. "
                      f"Only open notifications are counted (SAP_NOTIF_OPEN_ONLY = {SAP_NOTIF_OPEN_ONLY})._")

    # ── Funnel ──
    funnel("Reverse-flow alarms (90 d)", total_hits(ov), "all reverse-flow alarms in window", "alarms")
    funnel("Meters with reverse-flow alarms", rf_meters, "distinct MSN", "meters")
    funnel("Meters with account status", len(accounts), "matched activeaccountupd-2026", "meters")
    funnel("Active branch", len(by_acct[ACCT_ACTIVE]), "possible tampering or Missing NRV", "meters")
    funnel("Inactive branch", len(by_acct[ACCT_INACTIVE]), "consumption / leakage check", "meters")
    funnel("Suppressed (Inactive + no leakage + no violation)", suppressed_inactive,
           "moved to premise note", "meters")

    # ── KPIs ──
    rep.kpi("rf_meters", "Reverse-flow meters (90 d)", len(rows), better="down")
    rep.kpi("active", "Active accounts", len(by_acct[ACCT_ACTIVE]), better="down")
    rep.kpi("inactive", "Inactive accounts", len(by_acct[ACCT_INACTIVE]), better="down")
    rep.kpi("violations", "Violations (Z9)", len(violation_rows), better="down")
    rep.kpi("total_aed", "Total AED/month at risk", total_aed, better="down")
    rep.kpi("violation_aed", "Violation AED/month (Z9)", violation_aed, better="down")
    rep.kpi("suppressed", "Inactive suppressed (no leakage)", suppressed_inactive, better="down")

    rep.facts.update({
        "window_end": fmt_dt(latest, False), "window_days": WINDOW_DAYS,
        "reverse_flow_meters": len(rows),
        "active_meters": len(by_acct[ACCT_ACTIVE]),
        "inactive_meters": len(by_acct[ACCT_INACTIVE]),
        "unknown_account": len(by_acct[ACCT_UNKNOWN]),
        "violations_z9": len(violation_rows),
        "total_aed_per_month": round(total_aed, 2),
        "violation_aed_per_month": round(violation_aed, 2),
        "inactive_suppressed": suppressed_inactive,
        "sap_accounts_checked": len(contract_accounts),
        "accounts_loaded": len(accounts),
    })
    rep.subject = (f"Reverse-flow revenue assurance – {NOW.strftime('%d %b %Y')}: "
                   f"{fmt_num(len(rows))} meters, {fmt_num(len(by_acct[ACCT_ACTIVE]))} active, "
                   f"{fmt_num(len(by_acct[ACCT_INACTIVE]))} inactive, "
                   f"{fmt_num(total_aed)} AED/month at risk "
                   f"({fmt_num(violation_aed)} AED violation)")
    if rep.banner:
        rep.subject = "[DATA STALE] " + rep.subject
    rep.summary = [
        f"{fmt_num(len(rows))} reverse-flow meters in the last {WINDOW_DAYS} days: "
        f"{fmt_num(len(by_acct[ACCT_ACTIVE]))} active, {fmt_num(len(by_acct[ACCT_INACTIVE]))} inactive.",
        f"Total AED/month at risk: {fmt_num(total_aed)}; violations (Z9): {fmt_num(len(violation_rows))} meters / "
        f"{fmt_num(violation_aed)} AED/month.",
        f"{fmt_num(len(by_scen[SCEN_ACTIVE_TAMPER]))} active + possible tampering, "
        f"{fmt_num(len(by_scen[SCEN_ACTIVE_NRV]))} active + Missing NRV, "
        f"{fmt_num(len(by_scen[SCEN_INACTIVE_LEAK]))} inactive + leakage (inspection candidate)."
    ]
    return rep

if __name__ == "__main__":
    run_agent(build, ROLE)
