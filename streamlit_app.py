import streamlit as st
import pandas as pd
from datetime import datetime, timedelta, timezone
import hashlib

# ── Streamlit page config ──
st.set_page_config(
    page_title="A4 · Meter Health & Replacement — Demo",
    layout="wide",
)

st.title("A4 · Meter Health & Replacement — Demo Dashboard")
st.caption("Demo mode — India reference dummy data · no production values used")

# ── Connection via Streamlit Secrets (no credentials in code) ──
ES_URL = st.secrets.get("ES_URL", "https://your-project.es.eu-central-1.aws.elastic.cloud")
API_KEY = st.secrets.get("API_KEY", "REPLACE_WITH_STREAMLIT_SECRET")

if "REPLACE_WITH" in API_KEY:
    st.warning(
        "Add your Elastic Cloud endpoint and API key in Streamlit Secrets "
        "(Settings → Secrets → `ES_URL` and `API_KEY`). "
        "The app will not connect until then."
    )
    st.stop()

from elasticsearch import Elasticsearch

es = Elasticsearch(ES_URL, api_key=API_KEY)

# ── Demo config (all dummy, India reference) ──
ALARM_INDEX = "wm_alarm-2026.12"
READS_INDEX = "ami-wat-daily-readings"
MASTER_INDEX = "wmamiagg-2026.12"

HIGH_RISK_SCORE = 40
MEDIUM_RISK_SCORE = 25

MODEL_LIFE_YEARS = {
    "MOD-WTR-IND-A": 10,
    "MOD-WTR-IND-B": 10,
    "MOD-WTR-IND-C": 8,
}
DEFAULT_LIFE = 10

MODEL_WARNING_DAYS = {
    "MOD-WTR-IND-A": 90,
    "MOD-WTR-IND-B": 90,
    "MOD-WTR-IND-C": 60,
}
DEFAULT_WARNING = 90

NOW = datetime.now(timezone.utc)

# ── Helpers ──
def demo_install_date(usn: str, model: str) -> datetime:
    seed = int(hashlib.md5(f"{usn}|{model}".encode()).hexdigest()[:8], 16)
    years_ago = (seed % 1000) / 100.0
    return NOW - timedelta(days=years_ago * 365.25)

def timeline_band(days: int) -> str:
    if days <= 0:      return "Overdue — replace now"
    if days <= 30:     return "0–30 days"
    if days <= 90:     return "30–90 days"
    if days <= 180:    return "90–180 days"
    if days <= 365:    return "180–365 days"
    return "> 1 year"

# ── Query the alarm index ──
resp = es.search(
    index=ALARM_INDEX,
    size=0,
    track_total_hits=True,
    aggs={
        "by_class": {"terms": {"field": "AlarmDescription.keyword", "size": 20}},
        "by_model": {"terms": {"field": "MaterialCode.keyword", "size": 20}},
        "by_account_class": {"terms": {"field": "AccountClassDesc.keyword", "size": 10}},
        "battery_low": {"filter": {"match_phrase": {"AlarmDescription": "battery"}}},
        "hardware_fail": {"filter": {"match_phrase": {"AlarmDescription": "hardware"}}},
        "temporary": {"filter": {"match_phrase": {"AlarmDescription": "temporary"}}},
    },
)

total_alarms = resp["hits"]["total"]["value"]
battery_low = resp["aggregations"]["battery_low"]["doc_count"]
hardware_fail = resp["aggregations"]["hardware_fail"]["doc_count"]
temporary_err = resp["aggregations"]["temporary"]["doc_count"]

# ── Fetch all alarm docs (dummy dataset is small) ──
docs_resp = es.search(index=ALARM_INDEX, size=100, query={"match_all": {}})
docs = [d["_source"] for d in docs_resp["hits"]["hits"]]

# Group alarms by MSN for the health score
from collections import defaultdict
by_msn = defaultdict(list)
for d in docs:
    by_msn[d["MSN"]].append(d)

# ── Score each meter (simplified A4 logic) ──
scored = []
for msn, alarms in by_msn.items():
    meta = alarms[0]
    battery = sum(1 for a in alarms if "BATTERY" in a["AlarmDescription"].upper())
    hardware = sum(1 for a in alarms if "HARDWARE" in a["AlarmDescription"].upper())
    temp = sum(1 for a in alarms if "TEMPORARY" in a["AlarmDescription"].upper())
    temperature_err = sum(1 for a in alarms if "TEMPERATURE" in a["AlarmDescription"].upper())
    air = sum(1 for a in alarms if "AIR IN PIPE" in a["AlarmDescription"].upper())

    score = 0
    if battery:
        score += 50 + min(20, battery)
    score += min(20, temp * 2)
    score += min(15, temperature_err * 3)
    score += min(15, air * 3)

    install = demo_install_date(meta.get("USN", ""), meta.get("MaterialCode", ""))
    life_years = MODEL_LIFE_YEARS.get(meta.get("MaterialCode", ""), DEFAULT_LIFE)
    expected_end = install + timedelta(days=life_years * 365.25)
    days_to_end = (expected_end - NOW).days

    scored.append({
        "MSN": msn,
        "USN": meta.get("USN", "—"),
        "ContractAccount": meta.get("ContractAccount", "—"),
        "PremiseType": meta.get("PremiseType", "—"),
        "MaterialCode": meta.get("MaterialCode", "—"),
        "AlarmCount": len(alarms),
        "Score": score,
        "Risk": "High" if score >= HIGH_RISK_SCORE else ("Medium" if score >= MEDIUM_RISK_SCORE else "Low"),
        "InstallDate": install.date().isoformat(),
        "AgeYears": round((NOW - install).days / 365.25, 1),
        "DaysToReplacement": days_to_end,
        "TimelineBand": timeline_band(days_to_end),
        "Lat": meta.get("geoloc", {}).get("lat"),
        "Lon": meta.get("geoloc", {}).get("lon"),
    })

df = pd.DataFrame(scored).sort_values("Score", ascending=False)

high_risk = int((df["Risk"] == "High").sum())
medium_risk = int((df["Risk"] == "Medium").sum())
overdue = int((df["DaysToReplacement"] <= 0).sum())

# ── KPI Cards ──
col1, col2, col3, col4, col5, col6 = st.columns(6)
col1.metric("Total alarms (demo)", total_alarms)
col2.metric("Battery-low alarms", battery_low)
col3.metric("Hardware failures", hardware_fail)
col4.metric("High-risk meters", high_risk)
col5.metric("Medium-risk meters", medium_risk)
col6.metric("Overdue (install date)", overdue)

st.divider()

# ── Section 1: Fleet health by alarm class ──
st.subheader("1 · Fleet health — alarms by class")
class_df = pd.DataFrame(
    [(b["key"], b["doc_count"]) for b in resp["aggregations"]["by_class"]["buckets"]],
    columns=["Alarm class", "Alarms"],
)
st.bar_chart(class_df.set_index("Alarm class"))

# ── Section 2: Ranked meters ──
st.subheader("2 · Meters ranked by health score")
st.dataframe(
    df[["MSN", "USN", "ContractAccount", "PremiseType", "MaterialCode",
        "Score", "Risk", "AgeYears", "DaysToReplacement", "TimelineBand"]],
    use_container_width=True,
)

# ── Section 3: Timeline bands ──
st.subheader("3 · Replacement timeline (installation-date based — demo dates)")
bands = [
    "Overdue — replace now", "0–30 days", "30–90 days",
    "90–180 days", "180–365 days", "> 1 year",
]
band_counts = df["TimelineBand"].value_counts().reindex(bands).fillna(0).astype(int)
band_df = pd.DataFrame({"Band": band_counts.index, "Meters": band_counts.values})
st.bar_chart(band_df.set_index("Band"))

# ── Section 4: Fleet replacement forecast ──
st.subheader("4 · Fleet replacement forecast (uniform distribution)")
master_resp = es.search(
    index=MASTER_INDEX,
    size=0,
    aggs={"by_model": {"terms": {"field": "MATERIALCODE.keyword", "size": 20}}},
)
fleet_rows = []
for b in master_resp["aggregations"]["by_model"]["buckets"]:
    model = b["key"]
    installed = b["doc_count"]
    life = MODEL_LIFE_YEARS.get(model, DEFAULT_LIFE)
    annual = round(installed / life)
    fleet_rows.append({
        "Model": model,
        "Installed (docs)": installed,
        "Expected life (yr)": life,
        "Annual demand": annual,
        "Monthly": round(annual / 12, 1),
        "Weekly": round(annual / 52, 1),
    })
st.dataframe(pd.DataFrame(fleet_rows), use_container_width=True)

# ── Section 5: Map ──
st.subheader("5 · Meter locations — India reference coordinates (demo)")
map_df = df.dropna(subset=["Lat", "Lon"])[["Lat", "Lon"]].rename(
    columns={"Lat": "lat", "Lon": "lon"}
)
st.map(map_df)

st.divider()
st.caption(
    "Demo mode — installation dates are deterministic placeholders (hash of USN + model) "
    "across 0–10 years. Replace with real SAP dates when available. "
    "All values are India-reference dummy data; no production data used."
)
