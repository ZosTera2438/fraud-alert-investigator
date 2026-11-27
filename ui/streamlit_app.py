"""Analyst console: the Alerts page for investigations and approvals, the Quality page for evaluation.

    uv run --extra ui streamlit run ui/streamlit_app.py
Needs the API running (FRAUD_API_URL, default http://localhost:8000).
"""

from __future__ import annotations

import streamlit as st

st.set_page_config(page_title="Fraud alert console", page_icon=":material/shield:", layout="wide")
st.markdown(
    "<style>.block-container{padding-top:2.2rem;padding-bottom:3rem}"
    "[data-testid='stMetricValue']{font-size:1.6rem}</style>",
    unsafe_allow_html=True,
)

st.navigation(
    [
        st.Page("views/alerts.py", title="Alerts", icon=":material/policy:", default=True),
        st.Page("views/quality.py", title="Quality", icon=":material/monitoring:"),
    ]
).run()
