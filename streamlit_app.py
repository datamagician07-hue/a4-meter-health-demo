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

# ── Import the stub and expose its helpers as globals for the A4 module ──
import core_stub
for name in dir(core_stub):
    if not name.startswith("_"):
        setattr(sys.modules[__name__], name, getattr(core_stub, name))

# ── Load the A4 file and make the stub helpers visible inside it ──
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
st.info("Running the real A4 build(servers)…")
try:
    report = a4.build(servers)
except Exception as e:
    st.error(f"build() failed: {type(e).__name__}: {e}")
    st.exception(e)
    st.stop()

st.success("build() completed — rendering the Report below.")

# ═══════════════════════════════════════════════════════════════════════════
# COLOR CODING HELPERS
# ═══════════════════════════════════════════════════════════════════════════

# Map a KPI label (lowercase) → color hex. Red = urgent, orange = watch, green = healthy.
def kpi_color(label: str) -> str:
    l = label.lower()
    if any(w in l for w in ("overdue", "failed", "hardware failure")):
        return "#D32F2F"     # red
    if "high-risk" in l or "high risk" in l:
        return "#D32F2F"     # red
    if "medium-risk" in l or "medium risk" in l:
        return "#F57C00"     # orange
    if "battery-low" in l or "battery low" in l:
        return "#F57C00"     # orange
    if "scored" in l:
        return "#1976D2"     # blue (informational)
    return "#2E7D32"         # green (healthy / default)


def kpi_card(label: str, value) -> str:
    """Render a colored KPI card as HTML — avoids Streamlit metric's lack of color API."""
    color = kpi_color(label)
    try:
        val = f"{int(value):,}" if isinstance(value, (int, float)) else str(value)
    except (ValueError, TypeError):
        val = str(value)
    return f"""
    <div style="border-left: 6px solid {color}; background: {color}10;
                padding: 14px 18px; border-radius: 6px; margin-bottom: 6px;">
        <div style="font-size: 0.82rem; color: #555; text-transform: uppercase; letter-spacing: 0.05em;">{label}</div>
        <div style="font-size: 1.7rem; font-weight: 700; color: {color};">{val}</div>
    </div>
    """


def badge(text: str) -> str:
    """Render a colored pill badge for risk / status values."""
    t = str(text).lower()
    if t in ("high",) or "overdue" in t:
        bg, fg = "#FFEBEE", "#C62828"
    elif t in ("medium",) or "0–30" in t or "30–90" in t:
        bg, fg = "#FFF3E0", "#E65100"
    elif t in ("low",):
        bg, fg = "#E8F5E9", "#2E7D32"
    elif "> 1 year" in t or "180–365" in t:
        bg, fg = "#E3F2FD", "#1565C0"
    else:
        bg, fg = "#ECEFF1", "#37474F"
    return f'<span style="background:{bg}; color:{fg}; padding:2px 8px; border-radius:12px; font-size:0.78rem; font-weight:600;">{text}</span>'


# ═══════════════════════════════════════════════════════════════════════════
# RENDER: BANNER / SUBJECT / SUMMARY / KPI CARDS
# ═══════════════════════════════════════════════════════════════════════════

for b in report.banner:
    st.warning(b)

if report.subject:
    st.code(report.subject, language="text")

if report.summary:
    st.subheader("Summary")
    for s in report.summary:
        st.markdown(f"- {s}")

# ── KPI cards (color coded) ──
if report.kpis:
    st.subheader("KPI cards")
    # Render 6 per row
    for row_start in range(0, len(report.kpis), 6):
        cols = st.columns(6)
        for i, k in enumerate(report.kpis[row_start:row_start + 6]):
            with cols[i]:
                st.markdown(kpi_card(k["label"], k["value"]), unsafe_allow_html=True)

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
                if ch["kind"] in ("hbar", "bar", "stacked"):
                    st.bar_chart(df)
                elif ch["kind"] == "line":
                    st.line_chart(df)
                elif ch["kind"] == "donut":
                    st.bar_chart(df)
                else:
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
                # Color the Risk / Timeline band / Failed / Battery low columns when present
                styled = df.style
                risk_cols = [c for c in df.columns if c.lower() in ("risk", "timeline band", "failed", "battery low")]
                if risk_cols:
                    styled = styled.map(
                        lambda v: (
                            "background-color: #FFEBEE; color: #C62828; font-weight: 600;" if str(v).lower() == "high"
                            else "background-color: #FFF3E0; color: #E65100;" if str(v).lower() == "medium"
                            else "background-color: #E8F5E9; color: #2E7D32;" if str(v).lower() == "low"
                            else "background-color: #FFEBEE; color: #C62828; font-weight: 600;" if str(v).lower() == "y"
                            else "background-color: #E3F2FD; color: #1565C0;"
                            if any(x in str(v).lower() for x in ("overdue", "0–30", "30–90"))
                            else ""
                        ),
                        subset=risk_cols
                    )
                st.dataframe(styled, width="stretch")
            except Exception as e:
                st.warning(f"Could not render table: {e}")

# ── Facts ──
if report.facts:
    st.divider()
    st.subheader("Facts (LLM grounding reference)")
    st.json(report.facts)
