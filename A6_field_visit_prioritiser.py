"""
A6 · Field Visit Prioritiser — Code-mode agent (QA/demo build, dummy data only).

Decides which premises a field crew should visit today, and what to do there. Each meter's alarms of the last
30 days are grouped into episodes per alarm type (open or cleared, how long, how often). Alarms that need no
visit (empty pipe, low temperature, a temporary error on its own) and episodes that cleared by themselves are
suppressed. Every open episode at a premise is weighted by severity, duration and recurrence into one visit
score, so one visit fixes everything at the premise. Visits are grouped by zone, and SAP notification outcomes
show which work ended "no fault found".

ENHANCEMENTS (MoM 1.3):
  · Directly linked to A4 meter health and replacement urgency via a versioned signal contract (a4_meter_signals).
  · Linked to A5 reverse-flow revenue assurance via a versioned signal contract (a5_reverse_flow_signals).
  · Hardware failures receive P1 priority (meter may be non-functional).
  · Possible tampering (A5) → P1 Revenue Protection; moved-out accounts → suppressed.
  · Business rules + meter condition + replacement urgency combined in one priority tier (P1/P2/P3).
  · Immediate-attention vs schedulable-later split for business teams.
  · Zone from ami_tra-* (DeviceID = MSN), falling back to SupFuncLoc from the alarm.
  · A4 / A5 signals are no-op-safe — A6 keeps running on its own weights if either source is absent.

Attach (MCP servers): "Elastic Search - HES"   (optional: "Elastic Search - Water Alarm")
Indices:              wm_alarm-*, ami_tra-*, sap-qa-crm-viqmel-notifications (optional),
                      a4_meter_signals (optional), a5_reverse_flow_signals (optional)
Schedule:             daily 06:45 Asia/Dubai
"""
AGENT_DIR = "A6_field_visit_prioritiser"
AGENT_TITLE = "Field Visit Prioritiser"
ROLE = "the field visit planner for Field Operations and the AMI team"
LLM_MODEL = "dgx-instruct"

SERVER_KEYWORDS = ("HES",)
ALARM_SERVER_KEYWORDS = ("HES", "Water Alarm")
INDEX_ALARM = "wm_alarm-*"
INDEX_READS = "ami-wat-daily-readings"
INDEX_TRA = "ami_tra-*"
INDEX_NOTIF = "sap-qa-crm-viqmel-notifications"

# ── A4 → A6 signal feed (optional; degrades to no-op when absent) ──
SIGNALS_INDEX = "a4_meter_signals"
SIGNALS_ENABLED = True
SIGNALS_MAX_AGE_DAYS = 14

# ── A5 → A6 reverse-flow signal feed (optional; degrades to no-op when absent) ──
A5_SIGNALS_INDEX = "a5_reverse_flow_signals"
A5_SIGNALS_ENABLED = True
A5_SIGNALS_MAX_AGE_DAYS = 14
SIGNAL_BOOST_REVERSE_TAMPER = 2.0
SIGNAL_BOOST_REVERSE_ACTIVE = 1.3

# ── Priority tiers (MoM 1.3: immediate vs schedulable later) ──
VISIT_PRIORITY_P1 = 20.0
VISIT_PRIORITY_P2 = 10.0
VISIT_PRIORITY_P3 = 6.0

# ── A4 signal multipliers on visit score ──
SIGNAL_BOOST_HIGH_RISK = 1.5
SIGNAL_BOOST_FAILED = 2.0
SIGNAL_BOOST_BATTERY_LOW = 1.2
SIGNAL_TIMELINE_P1 = ("Overdue — replace now", "0–30 days")
SIGNAL_TIMELINE_P2 = ("30–90 days",)

# ── A6 base alarm weights (unchanged from baseline) ──
ALARM_PHRASES = {
    "Burst pipe": ["burst"], "Overflow": ["overflow"], "Leak": ["leak"], "Tampering": ["tamper", "tampering"],
    "Reverse flow": ["reverse flow"], "Hardware failure": ["hardware failure", "permanent error"],
    "Air in pipe": ["air in pipe"], "Battery low": ["battery"], "Temperature error": ["temperature measurement"],
    "Temporary error": ["temporary error"], "Low temperature": ["low temperature"], "Empty pipe": ["empty pipe"],
}
WORK = {"Burst pipe": "Attend burst", "Overflow": "Check overflow", "Leak": "Check leak with customer",
        "Tampering": "Tampering inspection", "Reverse flow": "Install NRV / check installation",
        "Hardware failure": "Replace meter", "Air in pipe": "Correct fitting", "Battery low": "Replace meter (battery)",
        "Temperature error": "Check temperature sensor"}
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
  ["HES", "ami_tra-*", "Zone and district per meter"],
  ["HES", "sap-qa-crm-viqmel-notifications", "Work-order outcomes (optional)"],
  ["HES", "a4_meter_signals", "Meter health & replacement urgency from A4 (optional)"],
  ["HES", "a5_reverse_flow_signals", "Reverse-flow revenue signals from A5 (optional)"]
 ],
 "steps": [
  "Group each meter's alarms into episodes: open or cleared, duration, recurrence",
  "Suppress no-action alarms and episodes that cleared by themselves",
  "Score each premise from its open episodes by severity, duration and recurrence",
  "Read A4's signal table for the meter's health + replacement urgency (optional)",
  "Read A5's signal table for reverse-flow cause / scenario (optional)",
  "Apply A4 + A5 multipliers and timeline bands to the visit score, tag P1/P2/P3",
  "One visit per premise with all its work, grouped by zone",
  "Show work-order outcomes to tune the weights"
 ],
 "outputs": [
  "Daily visit list email (Field Operations, AMI team) — ranked with P1/P2/P3",
  "Dashboard KPIs and charts",
  "Priority breakdown: immediate attention vs schedulable later"
 ]
}

# ==LOGIC==

def _weights() -> dict:
    return {"Burst pipe": WEIGHT_BURST, "Overflow": WEIGHT_OVERFLOW, "Tampering": WEIGHT_TAMPER,
            "Reverse flow": WEIGHT_REVERSE, "Hardware failure": WEIGHT_HARDWARE, "Leak": WEIGHT_LEAK,
            "Air in pipe": WEIGHT_AIR, "Battery low": WEIGHT_BATTERY, "Temperature error": WEIGHT_TEMPERATURE,
            "Temporary error": WEIGHT_TEMPORARY}

def _phrases(field: str, phrases) -> dict:
    return {"bool": {"should": [{"match_phrase": {field: p}} for p in phrases], "minimum_should_match": 1}}

def _meta(bucket) -> dict:
    return (docs({"hits": (bucket.get("meta") or {}).get("hits", {})}) or [{}])[0]

def _dt(node):
    return parse_dt((node or {}).get("value_as_string") or (node or {}).get("value"))

def visit_score(episodes: dict) -> tuple:
    """episodes: class → {open, days, alarms}. Returns (score, work list, reason list)."""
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

def _load_a4_signals(es, msns: list) -> dict:
    """Read A4's signal table by MSN. Returns {msn: {risk, score, timeline, timeline_band, failed,
    battery_low, brand, model, run_at}}. Empty dict when the index is absent or SIGNALS_ENABLED is False."""
    if not SIGNALS_ENABLED or not msns:
        return {}
    f_msn_sig = es.resolve(SIGNALS_INDEX, "msn", "msn.keyword", default="msn")
    out = {}
    for i in range(0, len(msns), 500):
        part = [str(m) for m in msns[i:i + 500]]
        r = es.try_search(SIGNALS_INDEX, {
            "size": 0,
            "query": {"bool": {"filter": [{"terms": {f_msn_sig: part}}]}},
            "aggs": {
                "m": {
                    "terms": {"field": f_msn_sig, "size": len(part)},
                    "aggs": {
                        "top": {
                            "top_hits": {
                                "size": 1,
                                "sort": [{"run_at": "desc"}],
                                "_source": [
                                    "msn", "risk", "score", "timeline",
                                    "timeline_band", "failed", "battery_low",
                                    "brand", "model", "run_at"
                                ]
                            }
                        }
                    }
                }
            }
        })
        if r is None:
            break
        for b in buckets(agg(r, "m")):
            hit = (docs({"hits": (b.get("top") or {}).get("hits", {})}) or [{}])[0]
            if not hit:
                continue
            run_at = parse_dt(hit.get("run_at"))
            if run_at and (NOW - run_at).days > SIGNALS_MAX_AGE_DAYS:
                continue
            out[str(b["key"])] = hit
    return out

def _signal_multiplier(sig: dict) -> tuple:
    if not sig:
        return 1.0, []
    mult, why = 1.0, []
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
    return mult, why

# ── A5 → A6 reverse-flow signal consumption ──

def _load_a5_signals(es, msns):
    """Read A5 reverse-flow signals by MSN. Degrades to {} when the index is absent."""
    if not A5_SIGNALS_ENABLED or not msns:
        return {}
    f_msn_sig = es.resolve(A5_SIGNALS_INDEX, "msn", "msn.keyword", default="msn")
    out = {}
    for i in range(0, len(msns), 500):
        part = [str(m) for m in msns[i:i + 500]]
        body = {
            "size": 0,
            "query": {
                "bool": {
                    "filter": [
                        {"terms": {f_msn_sig: part}}
                    ]
                }
            },
            "aggs": {
                "m": {
                    "terms": {"field": f_msn_sig, "size": len(part)},
                    "aggs": {
                        "top": {
                            "top_hits": {
                                "size": 1,
                                "sort": [{"run_at": "desc"}],
                                "_source": [
                                    "msn", "scenario", "account_status",
                                    "consumption_activity", "likely_cause",
                                    "action", "est_m3_month", "run_at"
                                ]
                            }
                        }
                    }
                }
            }
        }
        r = es.try_search(A5_SIGNALS_INDEX, body)
        if r is None:
            break
        for b in buckets(agg(r, "m")):
            hit = (docs({"hits": (b.get("top") or {}).get("hits", {})}) or [{}])[0]
            if not hit:
                continue
            run_at = parse_dt(hit.get("run_at"))
            if run_at and (NOW - run_at).days > A5_SIGNALS_MAX_AGE_DAYS:
                continue
            out[str(b["key"])] = hit
    return out

def _visit_priority(score: float, sig: dict, sig5=None) -> str:
    """P1 today / P2 this week / P3 scheduled — MoM 1.3."""
    if sig and sig.get("failed") == "Y":
        return "P1"
    tb = (sig or {}).get("timeline_band") or ""
    if tb in SIGNAL_TIMELINE_P1:
        return "P1"
    if sig5 and "tamper" in (sig5.get("likely_cause") or "").lower():
        return "P1"
    if score >= VISIT_PRIORITY_P1:
        return "P1"
    if tb in SIGNAL_TIMELINE_P2:
        return "P2"
    if score >= VISIT_PRIORITY_P2:
        return "P2"
    if score >= VISIT_PRIORITY_P3:
        return "P3"
    return "P3"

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

    # ── A4 signals (optional) ──
    a4_signals = _load_a4_signals(es, [str(b["key"]) for b in mb])
    if a4_signals:
        decision("A4 signals loaded", f"{len(a4_signals)} of {len(mb)} scan meters matched A4's signal table")
    elif SIGNALS_ENABLED:
        rep.issue(f"A4 signal index {SIGNALS_INDEX} is empty or not readable: visits use A6's own weights only.")

    # ── A5 reverse-flow signals (optional) ──
    a5_signals = _load_a5_signals(es, [str(b["key"]) for b in mb])
    if a5_signals:
        decision("A5 signals loaded", f"{len(a5_signals)} of {len(mb)} scan meters matched A5's reverse-flow signal table")
    elif A5_SIGNALS_ENABLED:
        rep.issue(f"A5 reverse-flow signal index {A5_SIGNALS_INDEX} is empty or not readable: visits use A4 signals and A6 weights only.")

    open_after = latest - timedelta(hours=OPEN_HOURS)
    premises, suppressed_n, self_cleared, durations = {}, 0, 0, {}
    for b in mb:
        m = _meta(b)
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

        # A4 signal multipliers
        sig = a4_signals.get(str(b["key"]))
        mult, sig_why = _signal_multiplier(sig)
        score = round(score * mult, 1)
        why = why + sig_why

        # A5 reverse-flow multipliers
        sig5 = a5_signals.get(str(b["key"]))
        if sig5:
            cause5 = (sig5.get("likely_cause") or "").lower()
            scen5 = (sig5.get("scenario") or "").lower()
            if "tamper" in cause5:
                score = round(score * SIGNAL_BOOST_REVERSE_TAMPER, 1)
                why.append(f"A5: possible tampering ×{SIGNAL_BOOST_REVERSE_TAMPER:g}")
            elif scen5.startswith("moved"):
                score = 0
                why.append("A5: moved-out account — no visit")
            elif scen5.startswith("active"):
                score = round(score * SIGNAL_BOOST_REVERSE_ACTIVE, 1)
                why.append(f"A5: active account with reverse flow ×{SIGNAL_BOOST_REVERSE_ACTIVE:g}")

        key = str(m.get("ContractAccount") or b["key"])
        if suppressed(key) or suppressed(b["key"]):
            STATS["suppressed_rows"] += 1
            continue
        if score <= 0:
            suppressed_n += 1
            continue
        p = premises.setdefault(key, {"score": 0.0, "work": [], "why": [], "meters": [], "meta": m,
                                      "a4_signals": [], "a5_signals": []})
        p["score"] = round(p["score"] + score, 1)
        p["meters"].append(str(b["key"]))
        p["work"] += [w_ for w_ in work if w_ not in p["work"]]
        p["why"] += why
        if sig:
            p["a4_signals"].append(sig)
        if sig5:
            p["a5_signals"].append(sig5)

    for key in [k for k, p in premises.items() if p["score"] < VISIT_MIN_SCORE]:
        suppressed_n += len(premises.pop(key)["meters"])
    visits = sorted(premises.values(), key=lambda p: -p["score"])

    # ── Priority tagging (MoM 1.3) ──
    for p in visits:
        first_msn = p["meters"][0] if p["meters"] else None
        p["priority"] = _visit_priority(
            p["score"],
            a4_signals.get(first_msn) if first_msn else None,
            a5_signals.get(first_msn) if first_msn else None,
        )
    visits.sort(key=lambda p: ({"P1": 0, "P2": 1, "P3": 2}.get(p["priority"], 3), -p["score"]))
    decision("visit threshold", f"{len(visits)} premises reach a visit score of {VISIT_MIN_SCORE:g}; "
                                f"{suppressed_n} alarmed meters stay below it")

    # ── Zone per meter — from ami_tra-* (DeviceID = MSN) ──
    zone = {}
    ids = [mm for p in visits[:LIST_LIMIT * 2] for mm in p["meters"]]
    if ids:
        stage("zone per meter")
        f_tra_dev = es.resolve(INDEX_TRA, "DeviceID.keyword", "DeviceID", default="DeviceID")
        f_tra_zone = es.resolve(INDEX_TRA, "Zone.keyword", "Zone", default="Zone")
        z = es.try_search(INDEX_TRA, {
            "size": 0,
            "query": {"bool": {"filter": [{"terms": {f_tra_dev: ids}}]}},
            "aggs": {"m": {"terms": {"field": f_tra_dev, "size": len(ids)},
                           "aggs": {"z": {"terms": {"field": f_tra_zone, "size": 1}}}}}
        })
        if z is None:
            rep.issue(f"{INDEX_TRA} not readable: visits are not grouped by zone.")
        else:
            zone = {str(b["key"]): (buckets(b.get("z")) or [{}])[0].get("key") for b in buckets(agg(z, "m"))}
            matched = len(set(zone) & set(ids))
            decision("zones joined", f"{matched} of {len(ids)} visit meters matched {INDEX_TRA} by meter ID")
            if matched < len(ids) / 2:
                rep.issue(f"Only {matched} of {len(ids)} visit meters have a zone in {INDEX_TRA}; the rest show the "
                          "functional location from the alarm instead.")
    for p in visits:
        p["zone"] = next((zone[mm] for mm in p["meters"] if zone.get(mm)), None) or p["meta"].get("SupFuncLoc") or "—"

    crit = [p for p in visits if any(w_ in p["work"] for w_ in ("Attend burst", "Check overflow"))]
    rows = [[i + 1, p["priority"], ", ".join(p["meters"][:3]), p["meta"].get("ContractAccount"),
             p["meta"].get("PremiseType"), p["zone"], fmt_num(p["score"], 1),
             "; ".join(p["why"][:4]), "; ".join(p["work"])]
            for i, p in enumerate(visits[:LIST_LIMIT])]
    rep.section(f"1. Visits for today — ranked ({fmt_dt(latest, False)})",
                md_table(["#", "Priority", "Meter(s)", "Contract account", "Premise type", "Zone", "Score",
                          "Open alarms", "Work on site"], rows, LIST_LIMIT, len(visits))
                + f"\n\n_Priority: P1 today, P2 this week, P3 scheduled. Score = A6 episode score × A4 signal multiplier "
                  f"(high-risk {SIGNAL_BOOST_HIGH_RISK:g}×, failed {SIGNAL_BOOST_FAILED:g}×, battery-low "
                  f"{SIGNAL_BOOST_BATTERY_LOW:g}×, or timeline {', '.join(SIGNAL_TIMELINE_P1)} → P1) × A5 reverse-flow "
                  f"multiplier (possible tampering {SIGNAL_BOOST_REVERSE_TAMPER:g}× → P1; active account "
                  f"{SIGNAL_BOOST_REVERSE_ACTIVE:g}×; moved-out → suppressed). "
                  f"Base score: weight × (1 + days open/7, max {DURATION_CAP_DAYS} d) × (1 + recurrence/3); "
                  f"visit at {VISIT_MIN_SCORE:g}+._")

    # ── Priority tier breakdown (MoM 1.3) ──
    by_pri = {}
    for p in visits:
        by_pri.setdefault(p["priority"], []).append(p)
    if by_pri:
        pri_rows = [["P1", fmt_num(len(by_pri.get("P1", []))),
                     "today — A4 hardware failure, A4 timeline 0–30 days, A5 possible tampering, or score 20+"],
                    ["P2", fmt_num(len(by_pri.get("P2", []))), "this week — score 10–19 or A4 timeline 30–90 days"],
                    ["P3", fmt_num(len(by_pri.get("P3", []))), "scheduled — score 6–9"]]
        rep.section("2b. Visits by priority tier",
                    md_table(["Tier", "Visits", "Definition"], pri_rows)
                    + "\n\n_Priority combines A6's episode score with A4's meter health signal and A5's reverse-flow "
                      "signal (cause, scenario, account status). A4 and A5 signals come from their latest runs._")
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
                + f"\n\n_{fmt_num(suppressed_n)} alarmed meters stay below the visit score and {fmt_num(self_cleared)} episodes "
                  f"cleared by themselves within {SELF_CLEARED_DAYS} days: no visit for them._")
    rep.chart("Visits vs suppressed", "donut", [("Visit", len(visits)), ("Below visit score", suppressed_n)])

    # ── A5 reverse-flow contribution (optional) ──
    a5_visits = [p for p in visits if p.get("a5_signals")]
    if a5_visits:
        a5rows = []
        for p in a5_visits[:LIST_LIMIT]:
            s5 = p["a5_signals"][0]
            a5rows.append([p["priority"], ", ".join(p["meters"][:3]), p["meta"].get("ContractAccount"),
                           s5.get("likely_cause"), s5.get("scenario"), s5.get("account_status"),
                           s5.get("consumption_activity"),
                           fmt_num(s5.get("est_m3_month"), 1) if s5.get("est_m3_month") is not None else "—",
                           fmt_num(p["score"], 1)])
        rep.section("2c. Visits with an A5 reverse-flow signal",
                    md_table(["Priority", "Meter(s)", "Contract account", "A5 likely cause", "A5 scenario",
                              "Account status", "Consumption activity", "Est. m³/month", "Visit score"], a5rows)
                    + "\n\n_Premises where A5 found reverse flow; the A5 cause and scenario feed into the visit score and tier._")

    out = res.get("work-order outcomes")
    if out:
        codes = [(b["key"], b["doc_count"]) for b in buckets(agg(out, "code"))]
        nff = sum(n for k, n in codes if re.search(r"no fault|\bnff\b|not found|no defect", str(k), re.I))
        tot = sum(n for _, n in codes)
        rep.section("4. Work-order outcomes (SAP notifications)",
                    md_table(["Outcome code", "Notifications"], [[k, fmt_num(n)] for k, n in codes])
                    + (f"\n\n_No fault found: {fmt_pct(nff / tot * 100)} of coded outcomes. Outcomes are not yet linked to the "
                       "alarm that triggered each visit; that join needs the production work-order feed._" if tot else ""))
    else:
        rep.issue(f"{INDEX_NOTIF} not readable: visit outcomes are not shown, so weights are not tuned from results yet.")

    funnel("Alarms in the last 30 days", total_hits(ov), "all wm_alarm-* alarms", "alarms")
    funnel("Meters with any alarm", alarmed, "distinct meters (MSN)", "meters")
    funnel("Meters with actionable alarms", len(mb), f"empty pipe and low temperature left out; latest {METERS_SCANNED} scanned", "meters")
    funnel("Meters at or above the visit score", sum(len(p["meters"]) for p in visits), f"open episodes scoring {VISIT_MIN_SCORE:g}+", "meters")
    funnel("Premises to visit", len(visits), "one visit per contract account", "premises")
    funnel("Urgent: burst or overflow", len(crit), "attend first", "premises")
    rep.kpi("visits", "Visits today", len(visits), better="down")
    rep.kpi("critical", "Burst / overflow visits", len(crit), better="down")
    rep.kpi("suppressed", "Alarmed meters with no visit", suppressed_n)
    rep.kpi("alarmed", f"Meters alarmed ({EPISODE_WINDOW_DAYS} d)", alarmed)
    visit_pct = round(len(visits) / alarmed * 100, 1) if alarmed else None
    rep.kpi("visit_rate", "Alarmed meters needing a visit", visit_pct, unit="%", better="down")
    rep.facts.update({"day": fmt_dt(latest, False), "visits": len(visits), "critical_visits": len(crit),
                      "meters_below_visit_score": suppressed_n, "self_cleared_episodes": self_cleared,
                      "meters_alarmed_30d": alarmed, "zones": len(by_zone),
                      "a4_signals_loaded": len(a4_signals),
                      "a5_signals_loaded": len(a5_signals),
                      "visits_with_a5_signal": len(a5_visits),
                      "visits_p1": len(by_pri.get("P1", [])),
                      "visits_p2": len(by_pri.get("P2", [])),
                      "visits_p3": len(by_pri.get("P3", [])),
                      "visits_share_of_alarmed_pct": visit_pct})
    rep.subject = (f"Field visits – {NOW.strftime('%d %b %Y')}: {fmt_num(len(visits))} visits "
                   f"({fmt_num(len(by_pri.get('P1', [])))} P1, {fmt_num(len(crit))} urgent), "
                   f"{fmt_num(suppressed_n)} alarmed meters need no visit")
    if rep.banner:
        rep.subject = "[DATA STALE] " + rep.subject
    rep.summary = [
        f"{fmt_num(len(visits))} premises are on today's visit list, "
        f"{fmt_num(len(by_pri.get('P1', [])))} of them P1 (today) and {fmt_num(len(crit))} for a burst or overflow.",
        f"{fmt_num(suppressed_n)} alarmed meters stay below the visit score and need no crew today.",
        f"Visits are spread over {fmt_num(len(by_zone))} zones; A4 signals loaded for {fmt_num(len(a4_signals))} scan meters; "
        f"A5 signals loaded for {fmt_num(len(a5_signals))} scan meters; {fmt_pct(visit_pct)} of alarmed meters need a visit today."
    ]
    return rep

if __name__ == "__main__":
    run_agent(build, ROLE)
