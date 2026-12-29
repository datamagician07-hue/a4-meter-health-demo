"""
A6 · Field Visit Prioritiser — Code-mode agent.

Decides which premises a field crew should visit today, and what to do there. Each meter's alarms of the last
30 days are grouped into episodes per alarm type (open or cleared, how long, how often). Alarms that need no
visit (empty pipe, low temperature, a temporary error on its own) and episodes that cleared by themselves are
suppressed. Every open episode at a premise is weighted by severity, duration and recurrence into one visit
score, so one visit fixes everything at the premise. Visits are grouped by zone, and SAP notification outcomes
show which work ended "no fault found".

ENHANCEMENTS (MoM 1.3 + BRD):
  · Linked to A4 meter health & replacement urgency via signal table (`a4_meter_signals`)
  · Linked to A5 reverse-flow revenue assurance via signal table (`a5_reverse_flow_signals`)
  · Hardware failures → P1 priority (meter may be non-functional)
  · Business rules + meter condition + replacement urgency → P1/P2/P3 tiers
  · Communication failures (Gateway/SIM/GSM/Meter Communication) added as alarm class
  · Per-meter previous maintenance history from SAP notifications (join by contract account)
  · Active-account status filter from `activeaccountupd-2026` (skip moved-out premises)
  · Region name from `activeaccountupd-2026` for better zone grouping
  · A4/A5 signals are no-op-safe — A6 keeps running on its own weights if either is absent

Attach (MCP servers): "Elastic Search - HES"   (optional: "Elastic Search - Water Alarm")
Indices:              wm_alarm-*, ami-wat-daily-readings, sap-qa-crm-viqmel-notifications,
                      activeaccountupd-2026, a4_meter_signals (optional), a5_reverse_flow_signals (optional)
Schedule:             daily 06:45 Asia/Dubai
"""
AGENT_DIR = "A6_field_visit_prioritiser"
AGENT_TITLE = "Field Visit Prioritiser"
ROLE = "the field visit planner for Field Operations and the AMI team"
LLM_MODEL = "dgx-instruct"

# ── Data sources ──
SERVER_KEYWORDS = ("HES",)
ALARM_SERVER_KEYWORDS = ("HES", "Water Alarm")
INDEX_ALARM = "wm_alarm-*"
INDEX_READS = "ami-wat-daily-readings"
INDEX_NOTIF = "sap-qa-crm-viqmel-notifications"
INDEX_ACCOUNTS = "activeaccountupd-2026"

# ── A4 + A5 signal feeds (optional; degrade to no-op when absent) ──
SIGNALS_INDEX_A4 = "a4_meter_signals"
SIGNALS_INDEX_A5 = "a5_reverse_flow_signals"
SIGNALS_ENABLED = True
SIGNALS_MAX_AGE_DAYS = 14

# ── Priority tiers (MoM 1.3: immediate vs schedulable later) ──
VISIT_PRIORITY_P1 = 20.0
VISIT_PRIORITY_P2 = 10.0
VISIT_PRIORITY_P3 = 6.0

# ── A4 signal multipliers ──
SIGNAL_BOOST_HIGH_RISK = 1.5
SIGNAL_BOOST_FAILED = 2.0
SIGNAL_BOOST_BATTERY_LOW = 1.2
SIGNAL_TIMELINE_P1 = ("Overdue — replace now", "0–30 days")
SIGNAL_TIMELINE_P2 = ("30–90 days",)

# ── A5 signal multipliers (reverse-flow revenue assurance) ──
A5_BOOST_VIOLATION_Z9 = 2.0          # direct violation evidence
A5_BOOST_POSSIBLE_TAMPER = 1.5       # tampering / reverse-flow tamper
A5_BOOST_MISSING_NRV = 1.2           # reverse-flow but no tamper signal
A5_BOOST_AED_PER_100 = 0.05          # +5% per 100 AED of violation amount (capped)

# ── Account status (from activeaccountupd-2026) ──
ACC_FIELD_METER = "MeterNumber"
ACC_FIELD_ACCT = "AccountNumber"
ACC_FIELD_STATUS = "Status"
ACC_FIELD_MOVEOUT = "MoveOutDate"
ACC_FIELD_REGION = "RegionName"
ACC_FIELD_DISTRICT = "District"
ACC_FIELD_PREMISE = "PremiseTypeEN"
ACC_BATCH = 500

# ── Alarm classes (phrases on AlarmDescription), the work each needs on site, and severity weight ──
ALARM_PHRASES = {
    "Burst pipe": ["burst"], "Overflow": ["overflow"], "Leak": ["leak"], "Tampering": ["tamper", "tampering"],
    "Reverse flow": ["reverse flow"], "Hardware failure": ["hardware failure", "permanent error"],
    "Air in pipe": ["air in pipe"], "Battery low": ["battery"], "Temperature error": ["temperature measurement"],
    "Temporary error": ["temporary error"], "Low temperature": ["low temperature"], "Empty pipe": ["empty pipe"],
    "Communication": ["gateway has been", "meter communication error", "sim has been",
                      "error detected in sim", "gsm signal strength"],
}
WORK = {"Burst pipe": "Attend burst", "Overflow": "Check overflow", "Leak": "Check leak with customer",
        "Tampering": "Tampering inspection", "Reverse flow": "Install NRV / check installation",
        "Hardware failure": "Replace meter", "Air in pipe": "Correct fitting", "Battery low": "Replace meter (battery)",
        "Temperature error": "Check temperature sensor",
        "Communication": "Check communication / gateway"}
WEIGHT_BURST = 10.0
WEIGHT_OVERFLOW = 8.0
WEIGHT_TAMPER = 7.0
WEIGHT_REVERSE = 6.0
WEIGHT_HARDWARE = 6.0
WEIGHT_LEAK = 4.0
WEIGHT_AIR = 4.0
WEIGHT_BATTERY = 3.0
WEIGHT_TEMPERATURE = 3.0
WEIGHT_TEMPORARY = 0.5
WEIGHT_COMMUNICATION = 2.0
NO_ACTION = ["Low temperature", "Empty pipe"]
EPISODE_WINDOW_DAYS = 30
OPEN_HOURS = 48
SELF_CLEARED_DAYS = 2
DURATION_CAP_DAYS = 14
VISIT_MIN_SCORE = 6.0
METERS_SCANNED = 600
LIST_LIMIT = 50
STALE_AFTER_HOURS = 48

FLOW = {
 "sources": [
  ["HES", "wm_alarm-*", "Water-meter alarms"],
  ["HES", "ami-wat-daily-readings", "Zone and district per meter"],
  ["SAP", "sap-qa-crm-viqmel-notifications", "Work-order outcomes + per-meter maintenance history"],
  ["HES", "activeaccountupd-2026", "Account status, region, move-out date"],
  ["HES", "a4_meter_signals", "Meter health & replacement urgency (optional)"],
  ["HES", "a5_reverse_flow_signals", "Reverse-flow revenue assurance signals (optional)"],
 ],
 "steps": [
  "Group each meter's alarms into episodes: open or cleared, duration, recurrence",
  "Suppress no-action alarms and episodes that cleared by themselves",
  "Score each premise from its open episodes by severity, duration and recurrence",
  "Read A4's signal table (health + replacement urgency) and A5's reverse-flow signals (optional)",
  "Read active account status — suppress moved-out premises",
  "Read SAP notifications for previous inspection history per meter",
  "Apply A4/A5 multipliers and timeline bands to the visit score, tag P1/P2/P3",
  "One visit per premise with all its work, grouped by zone/region",
  "Show work-order outcomes to tune the weights",
 ],
 "outputs": [
  "Daily visit list email — ranked with P1/P2/P3 + priority column",
  "Dashboard KPIs and charts",
  "Priority breakdown: immediate attention vs schedulable later",
  "Previous inspection history per meter",
 ]
}

# ==LOGIC==
def _s(v):
    """Return value as string, or None if empty/None."""
    return None if v in (None, "") else str(v)

def _weights() -> dict:
    return {"Burst pipe": WEIGHT_BURST, "Overflow": WEIGHT_OVERFLOW, "Tampering": WEIGHT_TAMPER,
            "Reverse flow": WEIGHT_REVERSE, "Hardware failure": WEIGHT_HARDWARE, "Leak": WEIGHT_LEAK,
            "Air in pipe": WEIGHT_AIR, "Battery low": WEIGHT_BATTERY, "Temperature error": WEIGHT_TEMPERATURE,
            "Temporary error": WEIGHT_TEMPORARY, "Communication": WEIGHT_COMMUNICATION}

def _phrases(field: str, phrases) -> dict:
    return {"bool": {"should": [{"match_phrase": {field: p}} for p in phrases], "minimum_should_match": 1}}

def _meta(bucket) -> dict:
    return (docs({"hits": (bucket.get("meta") or {}).get("hits", {})}) or [{}])[0]

def _dt(node):
    return parse_dt((node or {}).get("value_as_string") or (node or {}).get("value"))

def visit_score(episodes: dict) -> tuple:
    w = _weights()
    score, work, why = 0.0, [], []
    open_eps = {c: e for c, e in episodes.items() if e["open"] and c in w}
    for c, e in sorted(open_eps.items(), key=lambda t: -w[t[0]]):
        recurrence = min(3.0, e["alarms"] / max(e["days"], 1))
        score += w[c] * (1 + min(e["days"], DURATION_CAP_DAYS) / 7) * (1 + recurrence / 3)
        why.append(f"{c.lower()} {e['days']:.0f} d")
        if c in WORK and WORK[c] not in work:
            work.append(WORK[c])
    if set(open_eps) <= {"Temporary error"}:
        score = min(score, VISIT_MIN_SCORE - 0.1)
    return round(score, 1), work, why

# ── A4 → A6 signal consumption ──

def _load_a4_signals(es, msns):
    """Read A4's signal table by MSN. Returns {msn: {...}}. Empty dict if index is absent."""
    if not SIGNALS_ENABLED or not msns:
        return {}
    out = {}
    source_fields = [
        "msn", "risk", "score", "timeline", "timeline_band",
        "failed", "battery_low", "brand", "model", "run_at"
    ]
    for i in range(0, len(msns), 500):
        part = [str(m) for m in msns[i:i + 500]]
        query = {
            "size": 0,
            "query": {"bool": {"filter": [{"terms": {"msn.keyword": part}}]}},
            "aggs": {
                "m": {
                    "terms": {"field": "msn.keyword", "size": len(part)},
                    "aggs": {
                        "top": {
                            "top_hits": {
                                "size": 1,
                                "sort": [{"run_at": "desc"}],
                                "_source": source_fields
                            }
                        }
                    }
                }
            }
        }
        r = es.try_search(SIGNALS_INDEX_A4, query)
        if r is None:
            break
        for b in buckets(agg(r, "m")):
            hits = (b.get("top") or {}).get("hits") or {}
            hit = (docs({"hits": hits}) or [{}])[0]
            if not hit:
                continue
            run_at = parse_dt(hit.get("run_at"))
            if run_at and (NOW - run_at).days > SIGNALS_MAX_AGE_DAYS:
                continue
            out[str(b["key"])] = hit
    return out

def _load_a5_signals(es, msns):
    """Read A5's reverse-flow signal table by MSN. Returns {msn: {...}}. Empty dict if index is absent."""
    if not SIGNALS_ENABLED or not msns:
        return {}
    out = {}
    source_fields = [
        "msn", "cause", "account_status", "scenario", "m3_at_risk",
        "aed_at_risk", "sap_violation", "sap_inspection", "run_at"
    ]
    for i in range(0, len(msns), 500):
        part = [str(m) for m in msns[i:i + 500]]
        query = {
            "size": 0,
            "query": {"bool": {"filter": [{"terms": {"msn.keyword": part}}]}},
            "aggs": {
                "m": {
                    "terms": {"field": "msn.keyword", "size": len(part)},
                    "aggs": {
                        "top": {
                            "top_hits": {
                                "size": 1,
                                "sort": [{"run_at": "desc"}],
                                "_source": source_fields
                            }
                        }
                    }
                }
            }
        }
        r = es.try_search(SIGNALS_INDEX_A5, query)
        if r is None:
            break
        for b in buckets(agg(r, "m")):
            hits = (b.get("top") or {}).get("hits") or {}
            hit = (docs({"hits": hits}) or [{}])[0]
            if not hit:
                continue
            run_at = parse_dt(hit.get("run_at"))
            if run_at and (NOW - run_at).days > SIGNALS_MAX_AGE_DAYS:
                continue
            out[str(b["key"])] = hit
    return out

def _signal_multiplier(sig, a5sig=None):
    """(multiplier, reasons) from A4 + A5 signals. 1.0 when no signal or no rule applies."""
    mult, why = 1.0, []
    if sig:
        if sig.get("failed") == "Y":
            mult *= SIGNAL_BOOST_FAILED
            why.append("A4: hardware failure")
        elif sig.get("risk") == "High":
            mult *= SIGNAL_BOOST_HIGH_RISK
            why.append("A4: high-risk meter")
        if sig.get("battery_low") == "Y":
            mult *= SIGNAL_BOOST_BATTERY_LOW
            why.append("A4: battery low")
        tb = sig.get("timeline_band") or ""
        if tb in SIGNAL_TIMELINE_P1:
            why.append(f"A4: timeline {tb}")
    if a5sig:
        cause = (a5sig.get("cause") or "").lower()
        if a5sig.get("sap_violation") or "violation" in cause:
            mult *= A5_BOOST_VIOLATION_Z9
            why.append("A5: Z9 violation")
        elif "tamper" in cause:
            mult *= A5_BOOST_POSSIBLE_TAMPER
            why.append("A5: possible tampering")
        elif "nrv" in cause:
            mult *= A5_BOOST_MISSING_NRV
            why.append("A5: missing NRV")
        aed = a5sig.get("aed_at_risk") or 0
        if aed > 0:
            mult *= 1 + min(0.5, aed / 100 * A5_BOOST_AED_PER_100)
            why.append(f"A5: AED {aed:.0f} at risk")
    return round(mult, 2), why

def _visit_priority(score, sig=None, a5sig=None):
    """P1 today / P2 this week / P3 scheduled — MoM 1.3."""
    if sig and sig.get("failed") == "Y":
        return "P1"
    tb = (sig or {}).get("timeline_band") or ""
    if tb in SIGNAL_TIMELINE_P1:
        return "P1"
    if a5sig and a5sig.get("sap_violation"):
        return "P1"
    if score >= VISIT_PRIORITY_P1:
        return "P1"
    if tb in SIGNAL_TIMELINE_P2:
        return "P2"
    if a5sig and ("tamper" in (a5sig.get("cause") or "").lower()):
        return "P2"
    if score >= VISIT_PRIORITY_P2:
        return "P2"
    if score >= VISIT_PRIORITY_P3:
        return "P3"
    return "P3"

# ── Account status from activeaccountupd-2026 ──

def _load_accounts(es, msns):
    """Read Status, MoveOutDate, RegionName, District, PremiseTypeEN, AccountNumber from
    activeaccountupd-2026 keyed on MeterNumber = MSN."""
    if not msns:
        return {}
    out = {}
    src_fields = ["MeterNumber", "AccountNumber", "Status", "MoveOutDate",
                  "RegionName", "District", "PremiseTypeEN"]
    for i in range(0, len(msns), ACC_BATCH):
        part = [str(m) for m in msns[i:i + ACC_BATCH]]
        query = {
            "size": 0,
            "query": {"bool": {"filter": [{"terms": {ACC_FIELD_METER: part}}]}},
            "aggs": {
                "m": {
                    "terms": {"field": ACC_FIELD_METER, "size": len(part)},
                    "aggs": {
                        "top": {
                            "top_hits": {
                                "size": 1,
                                "sort": [{"SyncDate": "desc"}],
                                "_source": src_fields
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

# ── Per-meter maintenance history from SAP notifications ──

def _load_maintenance_history(es, accounts):
    """Read SAP notifications keyed on ZZCONACNO → count of past notifications + last date."""
    if not accounts:
        return {}
    out = {}
    for i in range(0, len(accounts), 500):
        part = [str(a) for a in accounts[i:i + 500] if a]
        if not part:
            continue
        query = {
            "size": 0,
            "query": {"bool": {"filter": [{"terms": {"ZZCONACNO.keyword": part}}]}},
            "aggs": {
                "a": {
                    "terms": {"field": "ZZCONACNO.keyword", "size": len(part)},
                    "aggs": {
                        "last": {"max": {"field": "ERDAT"}},
                        "n": {"value_count": {"field": "ERDAT"}},
                        "z9": {"filter": {"bool": {"should": [
                            {"term": {"QMART.keyword": "Z9"}},
                            {"term": {"QMART.keyword": "z9"}},
                            {"match_phrase": {"QMART": "Z9"}}
                        ]}}},
                        "zm": {"filter": {"bool": {"should": [
                            {"term": {"QMART.keyword": "ZM"}},
                            {"term": {"QMART.keyword": "zm"}},
                            {"match_phrase": {"QMART": "ZM"}}
                        ]}}}
                    }
                }
            }
        }
        r = es.try_search(INDEX_NOTIF, query)
        if r is None:
            break
        for b in buckets(agg(r, "a")):
            out[str(b["key"])] = {
                "count": int(sub(b, "n", 0) or 0),
                "last": parse_dt(((b.get("last") or {}).get("value_as_string") or
                                  (b.get("last") or {}).get("value"))),
                "z9": int(sub(b, "z9", 0) or 0),
                "zm": int(sub(b, "zm", 0) or 0),
            }
    return out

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
    meta_src = ["MSN", "USN", "ContractAccount", "PremiseType", "AccountClassDesc", "SupFuncLoc"]

    stage("freshness check")
    s0 = alarm_es.search(INDEX_ALARM, {"size": 0, "aggs": {"latest": {"max": {"field": f_at}}}})
    latest = _dt(agg(s0, "latest"))
    if latest is None:
        raise MCPError(f"{INDEX_ALARM}: no alarms")
    if age_hours(latest) > STALE_AFTER_HOURS:
        rep.banner.append(f"DATA STALE — latest meter alarm {fmt_dt(latest)}")
    end = (latest + timedelta(seconds=1)).isoformat()
    win = rng(f_at, gte=(latest - timedelta(days=EPISODE_WINDOW_DAYS)).isoformat(), lt=end)
    classes = {c: _phrases(f_desc, p) for c, p in ALARM_PHRASES.items()}
    actionable = {c: q for c, q in classes.items() if c not in NO_ACTION}
    any_actionable = {"bool": {"should": list(actionable.values()), "minimum_should_match": 1}}

    def q_overview():
        return alarm_es.search(INDEX_ALARM, {"size": 0, "track_total_hits": True, "query": {"bool": {"filter": [win]}},
                                             "aggs": {"meters": {"cardinality": {"field": f_msn, "precision_threshold": 40000}},
                                                      "act": {"filter": any_actionable,
                                                              "aggs": {"n": {"cardinality": {"field": f_msn, "precision_threshold": 40000}}}},
                                                      "cls": {"filters": {"filters": classes},
                                                              "aggs": {"m": {"cardinality": {"field": f_msn}}}}}})

    def q_meters():
        return alarm_es.search(INDEX_ALARM, {"size": 0, "query": {"bool": {"filter": [win, any_actionable]}},
                                             "aggs": {"m": {"terms": {"field": f_msn, "size": METERS_SCANNED,
                                                                      "order": {"last": "desc"}},
                                                            "aggs": {"last": {"max": {"field": f_at}},
                                                                     "cls": {"filters": {"filters": actionable},
                                                                             "aggs": {"first": {"min": {"field": f_at}},
                                                                                      "last": {"max": {"field": f_at}}}},
                                                                     "meta": {"top_hits": {"size": 1, "_source": meta_src,
                                                                                           "sort": [{f_at: "desc"}]}}}}}})

    def q_outcomes():
        return es.try_search(INDEX_NOTIF, {"size": 0, "aggs": {
            "code": {"terms": {"field": "CODINGCODE_TEXT.keyword", "size": 12}},
            "status": {"terms": {"field": "NOTIFSTAT.keyword", "size": 8}}}})

    res = run_parallel({"alarm overview": q_overview, "meter episodes": q_meters,
                        "work-order outcomes": q_outcomes}, rep)
    mb = buckets(agg(res.get("meter episodes") or {}, "m"))
    n_actionable = int(val(agg(res.get("alarm overview") or {}, "act", "n"), 0) or 0)
    if n_actionable > METERS_SCANNED:
        rep.issue(f"{fmt_num(n_actionable)} meters raised an actionable alarm in {EPISODE_WINDOW_DAYS} days; only the "
                  f"{fmt_num(METERS_SCANNED)} with the latest alarms were scored. Raise METERS_SCANNED to score them all.")

    ids = [str(b["key"]) for b in mb]

    # ── A4 + A5 signal feeds (optional) ──
    a4_signals = _load_a4_signals(es, ids)
    a5_signals = _load_a5_signals(es, ids)
    if a4_signals:
        decision("A4 signals loaded", f"{len(a4_signals)} of {len(ids)} scan meters matched {SIGNALS_INDEX_A4}")
    elif SIGNALS_ENABLED:
        rep.issue(f"A4 signal index {SIGNALS_INDEX_A4} is empty or not readable: visits use A6's own weights only.")
    if a5_signals:
        decision("A5 signals loaded", f"{len(a5_signals)} of {len(ids)} scan meters matched {SIGNALS_INDEX_A5}")
    else:
        decision("A5 signals", f"{SIGNALS_INDEX_A5} not available — no reverse-flow multipliers applied")

    # ── Active account status ──
    accounts = _load_accounts(es, ids)
    if accounts:
        decision("active accounts loaded", f"{len(accounts)} of {len(ids)} scan meters matched {INDEX_ACCOUNTS}")
    else:
        rep.issue(f"{INDEX_ACCOUNTS} not readable or empty: moved-out filter not applied.")

    # ── Per-meter maintenance history ──
    contract_accounts = list({str(_s(_meta(b).get("ContractAccount"))) for b in mb if _meta(b).get("ContractAccount")})
    maint_history = _load_maintenance_history(es, contract_accounts)
    if maint_history:
        decision("maintenance history loaded",
                 f"{len(maint_history)} of {len(contract_accounts)} contract accounts have SAP notifications")

    open_after = latest - timedelta(hours=OPEN_HOURS)
    premises, suppressed_n, self_cleared, durations, suppressed_accounts = {}, 0, 0, {}, 0
    for b in mb:
        m = _meta(b)
        k = str(b["key"])
        acct = accounts.get(k) or {}
        if _account_suppressed(acct):
            suppressed_accounts += 1
            continue

        eps = {}
        for x in buckets(b.get("cls")):
            if not x.get("doc_count"):
                continue
            first, last = _dt(x.get("first")), _dt(x.get("last"))
            days = ((last - first).total_seconds() / 86400 + 1) if first and last else 1
            is_open = bool(last and last >= open_after)
            if not is_open and days <= SELF_CLEARED_DAYS:
                self_cleared += 1
            eps[x["key"]] = {"open": is_open, "days": days, "alarms": int(x["doc_count"])}
            durations.setdefault(x["key"], []).append(days)
        score, work, why = visit_score(eps)

        sig = a4_signals.get(k)
        a5sig = a5_signals.get(k)
        mult, sig_why = _signal_multiplier(sig, a5sig)
        score = round(score * mult, 1)
        why = why + sig_why

        key = str(m.get("ContractAccount") or k)
        if suppressed(key) or suppressed(k):
            STATS["suppressed_rows"] += 1
            continue
        if score <= 0:
            suppressed_n += 1
            continue
        p = premises.setdefault(key, {"score": 0.0, "work": [], "why": [], "meters": [], "meta": m,
                                      "a4_signals": [], "a5_signals": [], "acct": acct})
        p["score"] = round(p["score"] + score, 1)
        p["meters"].append(k)
        p["work"] += [w_ for w_ in work if w_ not in p["work"]]
        p["why"] += why
        if sig:
            p["a4_signals"].append(sig)
        if a5sig:
            p["a5_signals"].append(a5sig)

    if suppressed_accounts:
        decision("moved-out accounts suppressed",
                 f"{suppressed_accounts} alarmed meters were INACTIVE/DISCONNECTED or past MoveOutDate and were excluded")

    for key in [k for k, p in premises.items() if p["score"] < VISIT_MIN_SCORE]:
        suppressed_n += len(premises.pop(key)["meters"])
    visits = sorted(premises.values(), key=lambda p: -p["score"])

    # ── Priority tagging ──
    for p in visits:
        first_msn = p["meters"][0] if p["meters"] else None
        p["priority"] = _visit_priority(p["score"],
                                        a4_signals.get(first_msn) if first_msn else None,
                                        a5_signals.get(first_msn) if first_msn else None)
    visits.sort(key=lambda p: ({"P1": 0, "P2": 1, "P3": 2}.get(p["priority"], 3), -p["score"]))
    decision("visit threshold", f"{len(visits)} premises reach a visit score of {VISIT_MIN_SCORE:g}; "
                                f"{suppressed_n} alarmed meters stay below it")

    # ── Zone per meter from reads (fallback to account RegionName, then SupFuncLoc) ──
    zone = {}
    ids_visit = [mm for p in visits[:LIST_LIMIT * 2] for mm in p["meters"]]
    if ids_visit:
        stage("zone per meter")
        z = es.try_search(INDEX_READS, {"size": 0,
                                        "query": {"bool": {"filter": [{"terms": {"meter_id.keyword": ids_visit}}]}},
                                        "aggs": {"m": {"terms": {"field": "meter_id.keyword", "size": len(ids_visit)},
                                                       "aggs": {"z": {"terms": {"field": "zone.keyword", "size": 1}}}}}})
        if z is not None:
            zone = {str(b["key"]): (buckets(b.get("z")) or [{}])[0].get("key") for b in buckets(agg(z, "m"))}
    for p in visits:
        acct = p.get("acct") or {}
        p["zone"] = (next((zone[mm] for mm in p["meters"] if zone.get(mm)), None)
                     or _s(acct.get("RegionName"))
                     or p["meta"].get("SupFuncLoc") or "—")

    crit = [p for p in visits if any(w_ in p["work"] for w_ in ("Attend burst", "Check overflow"))]

    rows = []
    for i, p in enumerate(visits[:LIST_LIMIT]):
        acct = p.get("acct") or {}
        ca = str(p["meta"].get("ContractAccount") or acct.get("AccountNumber") or "—")
        maint = maint_history.get(ca) or {}
        rows.append([
            i + 1, p["priority"], ", ".join(p["meters"][:3]), ca,
            p["meta"].get("PremiseType") or acct.get("PremiseTypeEN"),
            p["zone"], fmt_num(p["score"], 1),
            "; ".join(p["why"][:4]), "; ".join(p["work"]),
            f"{maint.get('count', 0)}" if maint else "0",
            fmt_dt(maint.get("last"), False) if maint and maint.get("last") else "—",
        ])
    rep.section(f"1. Visits for today — ranked ({fmt_dt(latest, False)})",
                md_table(["#", "Priority", "Meter(s)", "Contract account", "Premise type", "Zone/Region",
                          "Score", "Open alarms", "Work on site", "Past notif", "Last notif"],
                         rows, LIST_LIMIT, len(visits))
                + f"\n\n_Priority: P1 today, P2 this week, P3 scheduled. Score = A6 episode score × "
                  f"A4 multiplier (high-risk {SIGNAL_BOOST_HIGH_RISK:g}×, failed {SIGNAL_BOOST_FAILED:g}×, "
                  f"battery-low {SIGNAL_BOOST_BATTERY_LOW:g}×) × A5 multiplier (Z9 {A5_BOOST_VIOLATION_Z9:g}×, "
                  f"tamper {A5_BOOST_POSSIBLE_TAMPER:g}×, NRV {A5_BOOST_MISSING_NRV:g}×, +AED). "
                  f"A4 signal: {len(a4_signals)} meters; A5 signal: {len(a5_signals)} meters._")

    # Priority tier breakdown
    by_pri = {}
    for p in visits:
        by_pri.setdefault(p["priority"], []).append(p)
    if by_pri:
        pri_rows = [["P1", fmt_num(len(by_pri.get("P1", []))),
                     "today — hardware failure, A4 timeline 0–30d, A5 Z9, or score 20+"],
                    ["P2", fmt_num(len(by_pri.get("P2", []))), "this week — score 10–19, A4 timeline 30–90d, or A5 tamper"],
                    ["P3", fmt_num(len(by_pri.get("P3", []))), "scheduled — score 6–9"]]
        rep.section("2b. Visits by priority tier",
                    md_table(["Tier", "Visits", "Definition"], pri_rows)
                    + "\n\n_Priority combines A6's episode score with A4's health signal and A5's reverse-flow signal._")
        rep.chart("Visits by priority tier", "bar",
                  [(t, len(by_pri.get(t, []))) for t in ("P1", "P2", "P3")], y="Visits")

    by_zone = {}
    for p in visits:
        by_zone[p["zone"]] = by_zone.get(p["zone"], 0) + 1
    zrows = sorted(by_zone.items(), key=lambda t: -t[1])
    rep.section("2. Visits by zone", md_table(["Zone", "Visits"], [[k, fmt_num(v)] for k, v in zrows]))
    rep.chart("Visits by zone", "hbar", zrows, y="Visits")

    ov = res.get("alarm overview") or {}
    alarmed = int(val(agg(ov, "meters"), 0) or 0)
    erows = []
    for c in ALARM_PHRASES:
        ds = sorted(durations.get(c) or [])
        mid = ds[len(ds) // 2] if ds else None
        b = next((x for x in buckets(agg(ov, "cls")) if x["key"] == c), {})
        erows.append([c, fmt_num(sub(b, "m", 0) if b else 0), fmt_num(len(ds)),
                      fmt_num(mid, 1) if mid is not None else "—", "no visit" if c in NO_ACTION else WORK.get(c, "signal only")])
    rep.section(f"3. Alarm episodes ({EPISODE_WINDOW_DAYS} days)",
                md_table(["Alarm class", "Meters alarmed", "Episodes on scored meters", "Median episode (days)", "On site"], erows)
                + f"\n\n_{fmt_num(suppressed_n)} alarmed meters stay below the visit score and {fmt_num(self_cleared)} "
                  f"episodes cleared by themselves within {SELF_CLEARED_DAYS} days: no visit for them._")
    rep.chart("Visits vs suppressed", "donut", [("Visit", len(visits)), ("Below visit score", suppressed_n)])

    out = res.get("work-order outcomes")
    if out:
        codes = [(b["key"], b["doc_count"]) for b in buckets(agg(out, "code"))]
        nff = sum(n for k, n in codes if re.search(r"no fault|\bnff\b|not found|no defect", str(k), re.I))
        tot = sum(n for _, n in codes)
        rep.section("4. Work-order outcomes (SAP notifications)",
                    md_table(["Outcome code", "Notifications"], [[k, fmt_num(n)] for k, n in codes])
                    + (f"\n\n_No fault found: {fmt_pct(nff / tot * 100)} of coded outcomes._" if tot else ""))
    else:
        rep.issue(f"{INDEX_NOTIF} not readable: visit outcomes not shown.")

    funnel("Alarms in the last 30 days", total_hits(ov), "all wm_alarm-* alarms", "alarms")
    funnel("Meters with any alarm", alarmed, "distinct meters (MSN)", "meters")
    funnel("Meters with actionable alarms", len(mb), f"empty pipe and low temp left out; latest {METERS_SCANNED} scanned", "meters")
    funnel("Meters at or above the visit score", sum(len(p["meters"]) for p in visits), f"open episodes scoring {VISIT_MIN_SCORE:g}+", "meters")
    funnel("Premises to visit", len(visits), "one visit per contract account", "premises")
    funnel("Urgent: burst or overflow", len(crit), "attend first", "premises")

    rep.kpi("visits", "Visits today", len(visits), better="down")
    rep.kpi("critical", "Burst / overflow visits", len(crit), better="down")
    rep.kpi("suppressed", "Alarmed meters with no visit", suppressed_n)
    rep.kpi("alarmed", f"Meters alarmed ({EPISODE_WINDOW_DAYS} d)", alarmed)
    rep.kpi("visit_rate", "Visits per 1,000 alarmed meters",
            (len(visits) / alarmed * 1000) if alarmed else None, fmt="dec", better="down")

    rep.facts.update({
        "day": fmt_dt(latest, False), "visits": len(visits), "critical_visits": len(crit),
        "meters_below_visit_score": suppressed_n, "self_cleared_episodes": self_cleared,
        "meters_alarmed_30d": alarmed, "zones": len(by_zone),
        "a4_signals_loaded": len(a4_signals), "a5_signals_loaded": len(a5_signals),
        "visits_p1": len(by_pri.get("P1", [])),
        "visits_p2": len(by_pri.get("P2", [])),
        "visits_p3": len(by_pri.get("P3", [])),
        "moved_out_suppressed": suppressed_accounts,
        "maintenance_history_loaded": len(maint_history),
    })
    rep.subject = (f"Field visits – {NOW.strftime('%d %b %Y')}: {fmt_num(len(visits))} visits "
                   f"({fmt_num(len(by_pri.get('P1', [])))} P1, {fmt_num(len(crit))} urgent), "
                   f"{fmt_num(suppressed_n)} alarmed meters need no visit")
    if rep.banner:
        rep.subject = "[DATA STALE] " + rep.subject
    rep.summary = [
        f"{fmt_num(len(visits))} premises are on today's visit list, "
        f"{fmt_num(len(by_pri.get('P1', [])))} of them P1 (today) and {fmt_num(len(crit))} for a burst or overflow.",
        f"{fmt_num(suppressed_n)} alarmed meters stay below the visit score and need no crew today; "
        f"{fmt_num(suppressed_accounts)} moved-out accounts suppressed.",
        f"Visits are spread over {fmt_num(len(by_zone))} zones; A4 signals loaded for {fmt_num(len(a4_signals))} meters, "
        f"A5 signals for {fmt_num(len(a5_signals))} meters."
    ]
    return rep

if __name__ == "__main__":
    run_agent(build, ROLE)
