import os
import sys
import importlib.util
import streamlit as st
import pandas as pd

# ── Read connection from Render environment ──
ES_URL = os.environ.get("ES_URL", "")
API_KEY = os.environ.get("API_KEY", "")

st.set_page_config(page_title="A4 · Meter Health & Replacement — Real build() on Render", layout="wide")
st.title("A4 · Meter Health & Replacement — Real build() on Render")
st.caption("Demo mode — India reference dummy data · real A4 logic executed via core_stub")

if not ES_URL or not API_KEY:
    st.error("Missing ES_URL or API_KEY environment variables. Add them in Render → Environment.")
    st.stop()

# ── Import core_stub and expose helpers to the A4 module ──
import core_stub
for name in dir(core_stub):
    if not name.startswith("_"):
        setattr(sys.modules[__name__], name, getattr(core_stub, name))

spec = importlib.util.spec_from_file_location(
    "a4", os.path.join(os.path.dirname(__file__), "A4_meter_health_replacement.py")
)
a4 = importlib.util.module_from_spec(spec)
for name in dir(core_stub):
    if not name.startswith("_"):
        setattr(a4, name, getattr(core_stub, name))
spec.loader.exec_module(a4)

# ── Build the servers list ──
server = core_stub.ElasticCloudServer(name="Elastic Search - HES", url=ES_URL, api_key=API_KEY)
servers = [server]

# ── Call the real build(servers) ──
with st.spinner("Running the real A4 build(servers)…"):
    try:
        report = a4.build(servers)
    except Exception as e:
        st.error(f"build() failed: {type(e).__name__}: {e}")
        st.exception(e)
        st.stop()

st.success("build() completed — rendering the Report below.")

# ═══════════════════════════════════════════════════════════════════════════
# COLOR CODING HIERARCHY
#   Red    = Highest priority (Overdue, Failed)
#   Orange = High priority    (High-risk, Battery-low)
#   Yellow = Medium priority  (Medium-risk)
#   Green  = Low / Safe       (Low-risk, meters scored)
# ═══════════════════════════════════════════════════════════════════════════

def kpi_color(label: str) -> str:
    l = label.lower()
    # Highest priority → Red
    if any(w in l for w in ("overdue", "hardware failure", "hardware failures", "failed")):
        return "#C62828"
    # High priority → Orange
    if "high-risk" in l or "high risk" in l or "battery-low" in l or "battery low" in l:
        return "#E65100"
    # Medium priority → Yellow/Amber
    if "medium-risk" in l or "medium risk" in l:
        return "#F9A825"
    # Informational / coverage → Green
    if "scored" in l:
        return "#2E7D32"
    return "#37474F"


def kpi_card(label: str, value) -> str:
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
# KPI → DRILL-DOWN MAPPING
# Maps each KPI key/label to the report.details key(s) that hold its rows.
# ═══════════════════════════════════════════════════════════════════════════
KPI_DETAIL_MAP = {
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
}


def _find_detail(rep, key: str):
    """Find the report.details entry whose key matches."""
    for d in rep.details:
        if d["key"] == key:
            return d
    return None


def kpi_detail_rows(rep, kpi_key: str, kpi_label: str):
    """Return (columns, rows, source_key) for a KPI's view-list / CSV."""
    lbl = f"{kpi_key} {kpi_label}".lower()
    candidates = []
    for pattern, keys in KPI_DETAIL_MAP.items():
        if pattern in lbl:
            candidates.extend(keys)
            break
    for k in candidates:
        det = _find_detail(rep, k)
        if det and det.get("rows"):
            return det["columns"], det["rows"], k
    return [], [], None


def badge(v: str) -> str:
    t = str(v).lower().strip()
    if t in ("high", "y") or "overdue" in t:
        bg, fg = "#FFEBEE", "#C62828"
    elif t in ("medium", "0–30 days", "30–90 days"):
        bg, fg = "#FFF3E0", "#E65100"
    elif t in ("low",):
        bg, fg = "#E8F5E9", "#2E7D32"
    elif "> 1 year" in t or "180–365" in t or "90–180" in t:
        bg, fg = "#FFFDE7", "#F57F17"
    else:
        bg, fg = "#ECEFF1", "#37474F"
    return f'<span style="background:{bg}; color:{fg}; padding:2px 8px; border-radius:10px; font-size:0.78rem; font-weight:600;">{v}</span>'


# ═══════════════════════════════════════════════════════════════════════════
# RENDER: BANNER / SUBJECT / SUMMARY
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
# KPI CARDS with reorder + view list + CSV download
# Reorder: High-risk → Battery-low → Medium-risk → Hardware failures → Overdue (install) → Overdue (battery) → Meters scored
# ═══════════════════════════════════════════════════════════════════════════
def _reorder_kpis(kpis):
    """Put High-risk and Battery-low first, then the rest."""
    def rank(k):
        key = (k.get("key") or "").lower()
        lbl = (k.get("label") or "").lower()
        if "high" in key or "high-risk" in lbl:
            return 0
        if "battery" in key and "overdue" not in key and "battery" in lbl and "overdue" not in lbl:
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
        return 7
    return sorted(kpis, key=rank)


if report.kpis:
    st.subheader("KPI cards")
    ordered = _reorder_kpis(report.kpis)
    cols = st.columns(min(len(ordered), 7))
    for i, k in enumerate(ordered):
        with cols[i % 7]:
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
                        file_name=f"A4_{src_key or k.get('key','kpi')}.csv",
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

# ── Detail tables with colored risk badges ──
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
                risk_cols = [c for c in df.columns if c.lower() in ("risk", "timeline band", "failed", "battery low")]
                if risk_cols:
                    def color_cell(v):
                        t = str(v).lower().strip()
                        if t == "high" or t == "y" or "overdue" in t:
                            return "background-color: #FFEBEE; color: #C62828; font-weight: 600;"
                        if t == "medium" or "0–30" in t or "30–90" in t:
                            return "background-color: #FFF3E0; color: #E65100;"
                        if t == "low":
                            return "background-color: #E8F5E9; color: #2E7D32;"
                        if "180–365" in t or "90–180" in t or "> 1 year" in t:
                            return "background-color: #FFFDE7; color: #F57F17;"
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
