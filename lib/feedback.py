"""Customer feedback, from the CRM module's Feedback (denri.crm.feedback).

The feedback forms post into the CRM; until mid-November 2026 they went to a
Google Sheet the POS Request Hub read, and the CRM holds that history too
(from May 2025). People are matched on the last nine digits of their phone
number — the form takes the number however the customer types it.

Besides the main shop form (Kenya), there are inquiry forms and forms for
Uganda and Sinza (Tanzania). They are read too, so an attendant at those
shops is credited for their customers' feedback.
"""
from __future__ import annotations

import pandas as pd
import streamlit as st

from lib import db, queries

WORKSHEET = "Customer Feedback"
# The form each CRM form kind stands for, named as the sheet's tabs were.
FORMS = {"shop": WORKSHEET, "inquiry": "Inquiries", "uganda": "Uganda", "tanzania": "Sinza"}
# Overall Experience and Professionalism are rated from the main form only;
# the response counts take every form.
RATED_FORM = WORKSHEET


class FeedbackUnavailable(Exception):
    """The CRM feedback could not be read; the message says why."""


def service_account_email() -> str:
    from lib import config
    info = config.get_gcp_service_account() or {}
    return info.get("client_email", "the dashboard's Google service account")


def phone_key(value) -> str | None:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return digits[-9:] if len(digits) >= 9 else None


@st.cache_data(ttl=600, show_spinner="Reading customer feedback…")
def load() -> pd.DataFrame:
    """Every feedback response: Submitted, Name, Phone, Branch, Experience,
    Assistance, Source, Form, Phone Key."""
    try:
        out = db.run_query(queries.FEEDBACK_FORMS)
    except Exception as exc:
        raise FeedbackUnavailable(f"Could not read the CRM feedback: {exc}") from exc
    out["Submitted"] = pd.to_datetime(out["Submitted"])
    out["Form"] = out.pop("Form Kind").map(FORMS).fillna("Other forms")
    out["Phone Key"] = out["Phone"].map(phone_key)
    return out.reset_index(drop=True)
