import os
import sys
import importlib.util
import streamlit as st
import pandas as pd

# ── Connection from Render environment ──
ES_URL = os.environ.get("ES_URL", "")
API_KEY = os.environ.get("API_KEY", "")

st.set_page_config(page_title="A4/A5/A6 · Meter Health, Reverse-Flow & Field Visits — Demo", layout="wide")

if not ES_URL or not API_KEY:
    st.error("Missing ES_URL or API_KEY environment variables. Add them in Render → Environment.")
    st.stop()

# ── Sidebar: which agent/logic to run ──
AGENT_FILES = {
    "A4 — Logic A (With Dates / Asset Life)": "A4_meter_health_with_data.py",
    "A4 — Logic B (Alarm-Event RUL / No Dates)": "A4_meter_health_without_data.py",
    "A5 — Reverse-Flow Revenue Assurance": "A5_reverse_flow_revenue.py",
    "A6 — Field Visit Prioritiser": "A6_field_visit_prioritiser.py",
}
choice = st.sidebar.radio("Agent logic", list(AGENT_FILES.keys()))
AGENT_FILE = AGENT_FILES[choice]

st.title(f"A4/A6 · {choice}")
st.caption("Demo mode — India reference dummy data · real logic executed via core_stub")

# ── Import core_stub and expose helpers as globals ──
import core_stub
for name in dir(core_stub):
    if not name.startswith("_"):
        setattr(sys.modules[__name__], name, getattr(core_stub, name))

# ── Load the chosen module ──
spec = importlib.util.spec_from_file_location("agent", os.path.join(os.path.dirname(__file__), AGENT_FILE))
agent_mod = importlib.util.module_from_spec(spec)
for name in dir(core_stub):
    if not name.startswith("_"):
        setattr(agent_mod, name, getattr(core_stub, name))
spec.loader.exec_module(agent_mod)

# ── Build servers list ──
server = core_stub.ElasticCloudServer(name="Elastic Search - HES", url=ES_URL, api_key=API_KEY)
servers = [server]

# ── Call build(servers) ──
with st.spinner(f"Running {AGENT_FILE} build(servers)…"):
    try:
        report = agent_mod.build(servers)
    except Exception as e:
        st.error(f"build() failed: {type(e).__name__}: {e}")
        st.exception(e)
        st.stop()

st.success(f"build() completed — rendering the Report for {choice}.")

# ═══════════════════════════════════════════════════════════════════════════
# COLOR HIERARCHY
#   Red    = Highest priority (Overdue, Failed, Violation Z9, AED)
#   Orange = High priority    (High-risk, Battery-low, Active with reverse flow)
#   Yellow = Medium priority  (Medium-risk, Inspection ZM)
#   Green  = Low / Safe       (Inactive / moved-out, Meters scored)
# ═══════════════════════════════════════════════════════════════════════════

def kpi_color(label: str) -> str:
    l = label.lower()
    if any(w in l for w in ("overdue", "hardware failure", "hardware failures", "failed",
                            "violation", "total violation", "violation (z9)", "violation (z9) amount")):
        return "#C62828"     # Red — highest priority
    if any(w in l for w in ("high-risk", "high risk", "battery-low", "battery low",
                            "active with reverse flow", "active")):
        return "#E65100"     # Orange — high priority
    if any(w in l for w in ("medium-risk", "medium risk",
                            "inspection / replacement", "inspection", "zm")):
        return "#F9A825"     # Yellow — medium priority
    if any(w in l for w in ("inactive", "moved-out", "scored", "meters scored",
                            "est. m³/month", "est. m3/month", "m³/month at risk")):
        return "#2E7D32"     # Green — informational / safe
    return "#37474F"

def kpi_card(label, value):
    color = kpi_color(label)
    try:
        val = f"{int(value):,}" if isinstance(value, (int, float)) else str(value)
    except (ValueError, TypeError):
        val = str(value)
    return f"""
    <div style="border-left: 6px solid {color}; background: {color}12;
                padding: 12px 16px; border-radius: 6px; margin-bottom: 2px;
                box-shadow: 0 1px 3px rgba(0,0,0,0.06);">
        <div style="font-size: 0.78rem; color: #555; text-transform: uppercase; letter-spacing: 0.04em;">{label}</div>
        <div style="font-size: 1.65rem; font-weight: 700; color: {color};">{val}</div>
    </div>
    """

# ═══════════════════════════════════════════════════════════════════════════
# KPI → drill-down mapping (for "View list" + CSV)
# ═══════════════════════════════════════════════════════════════════════════

KPI_DETAIL_MAP = {
    # ── A4 keys ──
    "high_risk": ["high_risk", "scored"],
    "high-risk": ["high_risk", "scored"],
    "medium_risk": ["medium_risk"],
    "medium-risk": ["medium_risk"],
    "failed": ["failed"],
    "hardware failure": ["failed"],
    "battery": ["battery", "scored"],
    "battery-low": ["battery", "scored"],
    "overdue_install": ["overdue_install", "scored"],
    "overdue (install": ["overdue_install", "scored"],
    "overdue_battery": ["battery", "scored"],
    "overdue battery": ["battery", "scored"],
    "scored": ["scored"],
    "meters scored": ["scored"],
    # ── A5 keys — new business-friendly labels ──
    "confirmed violation": ["violation", "all"],
    "violation": ["violation", "all"],
    "inspection / replacement logged": ["inspection_logged", "all"],
    "inspection logged": ["inspection_logged", "all"],
    "total violation amount": ["all"],
    "violation amount": ["violation", "all"],
    "active with reverse flow": ["active", "all"],
    "inactive / moved-out": ["inactive", "all"],
    "est. m³/month at risk": ["all"],
    "m³/month at risk": ["all"],
    "meters scored": ["all", "scored"],   # A5 uses `all` — A4 uses `scored`
    # ── A6 keys ──
    "visits": ["visits"],
    "visits today": ["visits"],
    "critical": ["critical_visits", "visits"],
    "burst / overflow visits": ["critical_visits", "visits"],
    "suppressed": ["suppressed"],
    "alarmed meters with no visit": ["suppressed"],
    "alarmed": ["alarmed"],
    "meters alarmed": ["alarmed"],
}

def _find_detail(rep, key):
    for d in rep.details:
        if d["key"] == key:
            return d
    return None

def kpi_detail_rows(rep, kpi_key, kpi_label):
    lbl = f"{kpi_key} {kpi_label}".lower()
    # Try every pattern — return the first that finds a real drill-down
    for pattern, keys in KPI_DETAIL_MAP.items():
        if pattern not in lbl:
            continue
        for k in keys:
            det = _find_detail(rep, k)
            if det and det.get("rows"):
                return det["columns"], det["rows"], k
    return [], [], None

# ═══════════════════════════════════════════════════════════════════════════
# RENDER: banner, subject, summary
# ═══════════════════════════════════════════════════════════════════════════

for b in report.banner:
    st.warning(b)

if report.subject:
    st.code(report.subject, language="text")

if report.summary:
    st.subheader("Summary")
    for s in report.summary:
        st.markdown(f"- {s}")

# ═══════════════════════════════════════════════════════════════════════════
# KPI cards — reorder + view list + CSV
# ═══════════════════════════════════════════════════════════════════════════

def _reorder_kpis(kpis):
    def rank(k):
        key = (k.get("key") or "").lower()
        lbl = (k.get("label") or "").lower()
        if "high" in key or "high-risk" in lbl:
            return 0
        if "battery" in key and "overdue" not in key:
            return 1
        if "medium" in key or "medium" in lbl:
            return 2
        if "failed" in key or "hardware" in lbl:
            return 3
        if "overdue_install" in key or "install" in lbl:
            return 4
        if "overdue_battery" in key:
            return 5
        if "scored" in key or "scored" in lbl:
            return 6
        # A5 ordering — put violation first, then active/inactive
        if "violation_z9" in key or "violation" in lbl:
            return 0.5
        if "inspection" in key or "zm" in lbl:
            return 2.5
        if "total_aed" in key or "amount" in lbl:
            return 3.5
        if "m3" in key or "m³" in lbl:
            return 4.5
        if "active" in key:
            return 1.5
        if "inactive" in key:
            return 2.0
        return 7
    return sorted(kpis, key=rank)

if report.kpis:
    st.subheader("KPI cards")
    ordered = _reorder_kpis(report.kpis)
    n = min(len(ordered), 7)
    cols = st.columns(n)
    for i, k in enumerate(ordered):
        with cols[i % n]:
            st.markdown(kpi_card(k["label"], k["value"]), unsafe_allow_html=True)
            cols_data, rows_data, src_key = kpi_detail_rows(report, k.get("key", ""), k.get("label", ""))
            if rows_data:
                with st.expander(f"View list ({len(rows_data)})", expanded=False):
                    df = pd.DataFrame(rows_data, columns=cols_data)
                    st.dataframe(df, width="stretch", height=300)
                    csv = df.to_csv(index=False).encode("utf-8")
                    st.download_button(
                        label="Download CSV",
                        data=csv,
                        file_name=f"export_{src_key or k.get('key','kpi')}.csv",
                        mime="text/csv",
                        key=f"dl_{k.get('key','kpi')}",
                    )

# ── Issues ──
if report.issues:
    st.subheader("Data issues")
    for i in report.issues:
        st.info(i)

# ── Sections ──
for sec in report.sections:
    st.divider()
    st.subheader(sec["heading"])
    st.markdown(sec["markdown"], unsafe_allow_html=True)

# ── Charts ──
if report.charts:
    st.divider()
    st.subheader("Charts")
    for ch in report.charts:
        st.markdown(f"**{ch['title']}**")
        rows = ch["rows"] or []
        if not rows:
            st.write("_(no data)_")
            continue
        try:
            df = pd.DataFrame(rows)
            if df.shape[1] >= 2:
                df = df.iloc[:, :2]
                df.columns = ["label", "value"]
                df = df.set_index("label")
                st.bar_chart(df)
            else:
                st.dataframe(df, width="stretch")
        except Exception as e:
            st.warning(f"Chart could not render: {e}")

# ── Detail tables with colored risk/timeline cells ──
if report.details:
    st.divider()
    st.subheader("Drill-downs")
    for det in report.details:
        with st.expander(f"{det['label']} — {det['total']} rows", expanded=False):
            if det.get("note"):
                st.caption(det["note"])
            if not det["rows"]:
                st.write("_(no rows)_")
                continue
            try:
                df = pd.DataFrame(det["rows"], columns=det["columns"])
                styled = df.style
                risk_cols = [c for c in df.columns if c.lower() in (
                    "risk", "timeline band", "failed", "battery low",
                    "account status", "cause", "z9 violation", "zm inspection",
                )]
                if risk_cols:
                    def color_cell(v):
                        t = str(v).lower().strip()
                        if t == "high" or t == "y" or "overdue" in t or "violation" in t or "possible tampering" in t:
                            return "background-color: #FFEBEE; color: #C62828; font-weight: 600;"
                        if t == "medium" or "0–30" in t or "30–90" in t or "inspection" in t:
                            return "background-color: #FFF3E0; color: #E65100;"
                        if t == "low" or "missing nrv" in t:
                            return "background-color: #FFFDE7; color: #F57F17;"
                        if t == "inactive" or "moved" in t:
                            return "background-color: #E8F5E9; color: #2E7D32;"
                        return ""
                    styled = styled.map(color_cell, subset=risk_cols)
                st.dataframe(styled, width="stretch")
            except Exception as e:
                st.warning(f"Could not render table: {e}")

# ── Facts ──
if report.facts:
    st.divider()
    st.subheader("Facts (LLM grounding reference)")
    st.json(report.facts)
