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
spec = importlib.util.spec_from_file_location("a4", os.path.join(os.path.dirname(__file__), "A4_meter_health_replacement.py"))
a4 = importlib.util.module_from_spec(spec)
for name in dir(core_stub):
    if not name.startswith("_"):
        setattr(a4, name, getattr(core_stub, name))
spec.loader.exec_module(a4)

# ── Build the servers list (one ElasticCloudServer pointing at Render env) ──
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

# ── Banner ──
for b in report.banner:
    st.warning(b)

# ── Subject + summary ──
if report.subject:
    st.code(report.subject, language="text")
if report.summary:
    st.subheader("Summary")
    for s in report.summary:
        st.markdown(f"- {s}")

# ── KPI cards ──
if report.kpis:
    cols = st.columns(min(len(report.kpis), 6))
    for i, k in enumerate(report.kpis):
        with cols[i % 6]:
            st.metric(k["label"], k["value"], help=f"unit: {k.get('unit') or '—'}")

# ── Issues ──
if report.issues:
    st.subheader("Data issues")
    for i in report.issues:
        st.info(i)

# ── Sections ──
for sec in report.sections:
    st.divider()
    st.subheader(sec["heading"])
    st.markdown(sec["markdown"])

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
                st.dataframe(df)
        except Exception as e:
            st.warning(f"Chart could not render: {e}")

# ── Detail tables (drill-downs) ──
if report.details:
    st.divider()
    st.subheader("Drill-downs")
    for det in report.details:
        with st.expander(f"{det['label']} — {det['total']} rows", expanded=False):
            if det.get("note"):
                st.caption(det["note"])
            try:
                df = pd.DataFrame(det["rows"], columns=det["columns"])
                st.dataframe(df, use_container_width=True)
            except Exception as e:
                st.warning(f"Could not render table: {e}")

# ── Facts ──
if report.facts:
    st.divider()
    st.subheader("Facts (LLM grounding reference)")
    st.json(report.facts)
