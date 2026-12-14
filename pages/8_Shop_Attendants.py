"""Shop Attendants — who served and who ran the till, for every POS session."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from dotenv import load_dotenv

load_dotenv()

from lib import (attendant_report, auth, charts, db, feedback, filters, footfall, grid, queries, runway,
                 scorecards, staff_numbers, targets, theme, training, weighted_scores)

st.set_page_config(page_title=auth.page_title("Shop Attendants"),
                   page_icon="🧑‍💼", layout="wide")

auth.require_login()

st.title("🧑‍💼 Shop Attendants")
st.caption("Every POS session with its shop attendants, brand ambassadors and cashier — "
           "live from Postgres")

connected, detail = db.check_connection()
if not connected:
    st.error(f"Could not connect to Postgres: {detail}", icon="🚫")
    st.stop()

col_picker, col_refresh = st.columns([3, 1])
with col_picker:
    start_date, end_date = filters.date_range_control("attendants", default="Yesterday")
with col_refresh:
    if db.refresh_button(key="attendants_refresh"):
        training.load.clear()

# The headers asked for, in the order asked, with the brand ambassador beside the
# attendant; Session and Orders follow so a row can be traced back in Odoo.
COLUMNS = ["Date", "Location", "Sales Made", "Shop Attendant", "Brand Ambassador (BA)",
           "Cashier", "Session", "Orders"]
NOT_RECORDED = "Not recorded"
BA_SUFFIX = " (BA)"
ALL_PEOPLE = "All Shop Attendants & BAs"


def _served_by(df: pd.DataFrame) -> pd.Series:
    """Who made each row's sales: the attendant, or the BA labelled as one.

    An order carries one or the other, never both.
    """
    ba = df["Brand Ambassador (BA)"].fillna("")
    return df["Shop Attendant"].where(ba == "", ba + BA_SUFFIX)


@st.fragment()
def render_attendants(start_date: date, end_date: date) -> None:
    df = db.run_query(queries.SHOP_ATTENDANT_SESSIONS,
                      {"start_date": start_date, "end_date": end_date})
    if df.empty:
        st.info("No POS sessions with sales in this date range.")
        return
    df = df.assign(**{"Served By": _served_by(df)})

    col_loc, col_person = st.columns(2)
    with col_loc:
        location = st.selectbox("Location", ["All Locations"] + sorted(df["Location"].unique()),
                                key="attendants_location")
    shown = df if location == "All Locations" else df[df["Location"] == location]
    with col_person:
        people = sorted(p for p in shown["Served By"].unique() if p != NOT_RECORDED)
        person = st.selectbox("Shop Attendant / BA", [ALL_PEOPLE] + people,
                              key="attendants_person")
    shown = shown if person == ALL_PEOPLE else shown[shown["Served By"] == person]

    unrecorded = shown[shown["Served By"] == NOT_RECORDED]
    bas = shown[shown["Brand Ambassador (BA)"] != ""]
    # One attendant who made a sale on a day = one attendant-day. BAs left out.
    staffed = shown[(shown["Served By"] != NOT_RECORDED) & (shown["Brand Ambassador (BA)"] == "")]
    person_days = len(staffed.assign(Day=pd.to_datetime(staffed["Date"]).dt.date)
                      [["Served By", "Day"]].drop_duplicates())
    items = [
        ("Sales Made", f"KES {shown['Sales Made'].sum():,.0f}", None),
        ("POS Sessions", f"{shown['Session'].nunique():,}", f"{shown['Location'].nunique()} locations"),
        ("Attendants & BAs", f"{len(set(shown['Served By']) - {NOT_RECORDED}):,}",
         f"{bas['Brand Ambassador (BA)'].nunique()} BAs, KES {bas['Sales Made'].sum():,.0f}"),
        ("Avg Revenue per Attendant per Day",
         f"KES {staffed['Sales Made'].sum() / person_days:,.0f}" if person_days else "—",
         f"{person_days:,} attendant-days"),
        ("Nobody Recorded", f"KES {unrecorded['Sales Made'].sum():,.0f}",
         f"{int(unrecorded['Orders'].sum()):,} orders"),
    ]
    for col, (label, value, note) in zip(st.columns(len(items)), items):
        with col.container(border=True):
            st.metric(label, value, note, delta_color="off")

    # Achievement against individual targets, worked out over every shop (a
    # shop's team is everyone who served there) and then narrowed to the
    # location and person picked.
    day_targets = _day_targets(start_date, end_date)
    ach = attendant_report.achievement(df, df["Served By"], day_targets)
    if not ach.empty:
        here = set(shown["Served By"])
        ach = ach[ach["Shop Attendant / BA"].isin(here)]
    _export(start_date, end_date, location, shown, ach)

    st.caption(
        f"Last updated {datetime.now().strftime('%H:%M:%S')} · one row per session for each "
        "shop attendant or brand ambassador who served in it — an order carries one or the "
        "other. Cashier is the person who opened the session in Odoo; Sales Made is counted "
        "like the Sales page (delivery fees out, refunds netted, in KES)."
    )

    # One section at a time: the feedback section reads the CRM feedback and
    # every converted customer, which is slow, so it only runs when opened.
    sections = ["Sessions", "Score Cards", "Sales Training", "Customer Feedback", "Attendance"]
    if person != ALL_PEOPLE:
        sections.insert(1, "Sales Breakdown")
    elif not unrecorded.empty:
        sections.insert(1, "Nobody Recorded")
    section = st.segmented_control("Section", sections, default=sections[0],
                                   key="attendants_section", label_visibility="collapsed")
    section = section if section in sections else sections[0]

    if section == "Sessions":
        if person == ALL_PEOPLE:
            _achievement_chart(ach)
        with st.container(border=True):
            st.caption(f"{len(shown):,} rows · click a column header's filter icon to search or "
                       "narrow it. The last row is the total for the range.")
            sessions = shown[COLUMNS].copy()
            total = {c: "" for c in COLUMNS}
            total.update({"Date": "TOTAL", "Sales Made": round(sessions["Sales Made"].sum(), 2),
                          "Session": f"{shown['Session'].nunique():,} sessions",
                          "Orders": int(sessions["Orders"].sum())})
            grid.filterable_table(pd.concat([sessions, pd.DataFrame([total])], ignore_index=True),
                                  currency_columns=("Sales Made",), height=440)

        st.subheader("By Shop Attendant / BA")
        with st.container(border=True):
            st.caption("Each attendant's and BA's sales for the whole range against their "
                       "individual target, ranked by achievement, with the total at the bottom.")
            per = ach.copy()
            per["Share %"] = (per["Sales Made"] / per["Sales Made"].sum() * 100).round(1)
            per["Avg Sale"] = (per["Sales Made"] / per["Orders"].where(per["Orders"] > 0)).round(0)
            grid.filterable_table(per, currency_columns=("Sales Made", "Individual Target",
                                                         "Avg Sale", "Avg Revenue per Day"),
                                  pinned_columns=("Shop Attendant / BA",), height=440)
    elif section == "Sales Training":
        _training(start_date, end_date, location)
    elif section == "Score Cards":
        _score_cards(start_date, end_date, location, person)
    elif section == "Sales Breakdown":
        _person_sales(person, start_date, end_date, location)
    elif section == "Nobody Recorded":
        _unrecorded_orders(start_date, end_date, location)
    elif section == "Attendance":
        _attendance(start_date, end_date, location)
    else:
        _feedback_table(start_date, end_date, location, person)


ATTENDANCE_LIVE_SECONDS = 120
EAT = timezone(timedelta(hours=3))   # Kenya, Uganda and Tanzania: no daylight saving
OFF_STATUSES = {"leave", "off", "ooo"}


def _attendance_rows(start_date: date, end_date: date, location: str, live: bool = False) -> pd.DataFrame:
    """The Attendance app's days at the shops, named as the tills name people
    (a brand ambassador with " (BA)") and the shop as the dashboard names it."""
    a = (db.run_live_query if live else db.run_query)(queries.SHOP_ATTENDANCE, {"start_date": start_date, "end_date": end_date})
    if a.empty:
        return a
    a = a[a["Place Type"] == "shop"].copy()
    a["Location"] = a["Shop"].map(staff_numbers.shop_name)
    if location != "All Locations":
        a = a[a["Location"] == location]
    a["Status"] = a["Status"].fillna("").str.lower()
    a["Name"] = np.where(a["Is BA"], a["Employee"] + weighted_scores.BA_SUFFIX, a["Person"])
    a["Role"] = np.where(a["Is BA"], "Brand Ambassador", "Attendant")
    start = pd.to_numeric(a["Shift Start"], errors="coerce") * 60          # minutes after midnight
    grace = pd.to_numeric(a["Grace"], errors="coerce").fillna(0)
    a["Shift Starts"] = [_hhmm(m) for m in start]
    a["Late After"] = [_hhmm(m) for m in start + grace]
    first_in = a["First In"].str.slice(0, 2).astype(float) * 60 + a["First In"].str.slice(3, 5).astype(float)
    a["Minutes After Start"] = (first_in - start).round(0)
    return a


def _hhmm(minutes) -> str:
    return f"{int(minutes // 60):02d}:{int(round(minutes % 60)):02d}" if pd.notna(minutes) else "—"


def _attendance_today(location: str) -> None:
    """Who is in today and who is yet to clock in, redrawn on its own."""
    now = datetime.now(EAT)
    a = _attendance_rows(now.date(), now.date(), location, live=True)
    with st.container(border=True):
        st.markdown(f"**🟢 Live — today's attendance ({now:%a %d %b}, {now:%H:%M})**")
        if a.empty:
            st.info("Nobody is on today's roster in the Attendance app"
                    + ("" if location == "All Locations" else f" at {location}") + ".")
            return
        team = a[~a["Is BA"]]
        due = team[team["Rostered"] & ~team["Status"].isin(OFF_STATUSES)]
        clocked = a[a["First In"].notna()]
        waiting = due[due["First In"].isna()].copy()
        late = clocked[clocked["Status"] == "late"]
        bas_in = clocked[clocked["Is BA"]]
        away = team[team["Status"].isin(OFF_STATUSES)]
        in_team = due["First In"].notna().sum()
        _kpis_row([
            ("Clocked In", f"{in_team:,} of {len(due):,}",
             f"{in_team / len(due) * 100:.0f}% of the attendants rostered" if len(due) else "none rostered"),
            ("Yet to Clock In", f"{len(waiting):,}", "rostered today, no clock-in yet"),
            ("Late", f"{len(late):,}",
             f"average {late['Late Minutes'].mean():.0f} min" if not late.empty else "nobody late"),
            ("BAs In Today", f"{len(bas_in):,}", "brand ambassadors clocked in"),
            ("Leave / Off", f"{len(away):,}", "not due in today"),
        ])
        minutes_now = now.hour * 60 + now.minute
        start = pd.to_numeric(waiting["Shift Start"], errors="coerce") * 60
        waiting["Minutes Past Start"] = (minutes_now - start).clip(lower=0).round(0)
        c1, c2 = st.columns(2)
        with c1:
            st.caption("**Yet to clock in** — rostered today, longest overdue first.")
            if waiting.empty:
                st.success("Everyone rostered today has clocked in.")
            else:
                grid.filterable_table(
                    waiting.sort_values("Minutes Past Start", ascending=False)[
                        ["Location", "Name", "Shift", "Shift Starts", "Minutes Past Start"]],
                    height=320, total=False)
        with c2:
            st.caption("**Clocked in** — latest first; BAs included. Late after = shift start + 15-minute grace.")
            if clocked.empty:
                st.info("Nobody has clocked in yet today.")
            else:
                grid.filterable_table(
                    clocked.sort_values("First In", ascending=False).assign(
                        Status=clocked["Status"].str.title())[
                        ["Location", "Name", "Role", "Shift Starts", "Late After", "First In", "Status", "Late Minutes", "Last Out"]],
                    height=320, total=False)
        by_shop = pd.DataFrame({
            "Rostered": due.groupby("Location").size(),
            "Clocked In": due[due["First In"].notna()].groupby("Location").size(),
            "Late": late[~late["Is BA"]].groupby("Location").size(),
            "Yet to Clock In": waiting.groupby("Location").size(),
            "BAs In": bas_in.groupby("Location").size(),
        }).fillna(0).astype(int).sort_values("Yet to Clock In", ascending=False).reset_index()
        st.caption("By shop.")
        grid.filterable_table(by_shop.rename(columns={"index": "Location"}), height=260)
        st.caption(f"From the Attendance app, where the shop manager clocks the team in and out and "
                   f"enters the brand ambassadors. Updates every {ATTENDANCE_LIVE_SECONDS // 60} minutes while Auto-refresh is on "
                   f"· last read {now:%H:%M:%S}. BAs aren't expected every day, so they "
                   "are only counted once clocked in.")


# Each live panel in two forms: redrawing itself on a timer, or only when
# the page reruns. A tab left open on the timed one keeps the server busy
# for as long as it stays open, so it can be switched off.
_attendance_today_live = st.fragment(run_every=ATTENDANCE_LIVE_SECONDS)(_attendance_today)
_attendance_today_static = st.fragment()(_attendance_today)


def _live_panel(key: str, live, static, *args, default: bool = True) -> None:
    """Draw a live panel, timed or not as its Auto-refresh switch says."""
    auto = st.toggle("Auto-refresh", value=default, key=key,
                     help="Updates the panel on its own. Switch off when leaving the tab open.")
    (live if auto else static)(*args)


def _attendance(start_date: date, end_date: date, location: str) -> None:
    """Attendance: live for today, then each person over the range."""
    _live_panel("attendance_auto", _attendance_today_live, _attendance_today_static, location)
    since = max(start_date, weighted_scores.ATTENDANCE_SINCE)
    today = datetime.now(EAT).date()
    if end_date < since:
        st.info(f"The Attendance app's shop records start on {weighted_scores.ATTENDANCE_SINCE:%d %b %Y}.")
        return
    a = _attendance_rows(since, min(end_date, today), location)
    # Today only once clocked in; a BA only on the days they came in.
    a = a[(a["Date"] < today) | a["First In"].notna()] if not a.empty else a
    a = a[~(a["Is BA"] & (a["Status"] == "absent"))] if not a.empty else a
    a = a[a["Status"].isin(weighted_scores.ATTENDANCE_POINTS)] if not a.empty else a
    if a.empty:
        return
    a = a.assign(Point=a["Status"].map(weighted_scores.ATTENDANCE_POINTS),
                 On_Time=a["Status"].eq("present"), Late=a["Status"].eq("late"),
                 Absent=a["Status"].eq("absent"))
    end = min(end_date, today)
    team, bas = a[~a["Is BA"]], a[a["Is BA"]]
    late = a[a["Late"]]
    in_team = int((team["On_Time"] | team["Late"]).sum())
    _kpis_row([
        ("Attendance", f"{team['Point'].mean() * 100:.1f}%" if not team.empty else "—",
         f"{len(team):,} rostered attendant-days"),
        ("On Time", f"{team['On_Time'].sum() / in_team * 100:.1f}%" if in_team else "—",
         f"{int(team['On_Time'].sum()):,} of {in_team:,} days in"),
        ("Late Arrivals", f"{len(late):,}",
         f"average {late['Late Minutes'].mean():.0f} min after the grace" if not late.empty else "nobody late"),
        ("Absences", f"{int(team['Absent'].sum()):,}", "rostered, never clocked in"),
        ("BA Days Worked", f"{len(bas):,}", f"{bas['Name'].nunique():,} brand ambassadors"),
    ])
    st.caption(f"{since:%d %b} – {end:%d %b %Y}, from the Attendance app. A clock-in counts as **late** "
               "only after the shift start **plus a 15-minute grace** (07:20 start: late from 07:36); "
               "**late minutes** are counted after the grace. Attendance scores on time 1, late ½, absent 0, "
               "as on the score cards. Brand ambassadors don't work every day, so they count only on the "
               "days they clocked in; today counts once someone has clocked in.")

    view = st.segmented_control("Attendance view", ["📈 Summary & Trends", "⏰ Late Arrivals",
                                                    "🌟 Brand Ambassadors", "🧑‍💼 Each Person"],
                                default="📈 Summary & Trends", key="attendance_view",
                                label_visibility="collapsed") or "📈 Summary & Trends"

    if view == "📈 Summary & Trends":
        grain = st.radio("Summary by", ["Daily", "Weekly (Sun–Sat)", "Monthly"], horizontal=True,
                         key="attendance_grain")
        day = pd.to_datetime(a["Date"])
        if grain == "Daily":
            a = a.assign(Period=day, Label=day.dt.strftime("%a %d %b"))
        elif grain == "Monthly":
            a = a.assign(Period=day.dt.to_period("M").dt.start_time, Label=day.dt.strftime("%B %Y"))
        else:
            sunday = day.dt.to_period("W-SAT").dt.start_time
            a = a.assign(Period=sunday, Label="Week of " + sunday.dt.strftime("%d %b"))

        def summary(frame: pd.DataFrame, by: list[str]) -> pd.DataFrame:
            t_ = frame[~frame["Is BA"]].groupby(by)
            b_ = frame[frame["Is BA"]].groupby(by)
            out = pd.DataFrame({
                "Rostered": t_.size(),
                "On Time": t_["On_Time"].sum(),
                "Late": t_["Late"].sum(),
                "Absent": t_["Absent"].sum(),
                "Attendance %": (t_["Point"].mean() * 100).round(1),
                "Avg Late (min)": frame[frame["Late"] & ~frame["Is BA"]].groupby(by)["Late Minutes"].mean().round(0),
                "BA Days": b_.size(),
                "BAs Late": b_["Late"].sum(),
            })
            for c in ("Rostered", "On Time", "Late", "Absent", "BA Days", "BAs Late"):
                out[c] = out[c].fillna(0).astype(int)
            out.insert(4, "On Time %", (out["On Time"] / (out["On Time"] + out["Late"]).where(
                lambda s: s > 0) * 100).round(1))
            return out

        per = summary(a, ["Period", "Label"]).reset_index().sort_values("Period")
        with st.container(border=True):
            fig = go.Figure()
            for col, color in (("On Time", theme.STATUS["good"]), ("Late", theme.STATUS["warning"]),
                               ("Absent", theme.STATUS["critical"])):
                fig.add_bar(x=per["Label"], y=per[col], name=col, marker=dict(color=color),
                            hovertemplate=f"%{{x}}<br>{col}: <b>%{{y:,.0f}}</b><extra></extra>")
            fig.add_scatter(x=per["Label"], y=per["Attendance %"], name="Attendance %", yaxis="y2",
                            mode="lines+markers", line=dict(color=theme.TEXT_PRIMARY, width=2),
                            hovertemplate="Attendance: <b>%{y:.1f}%</b><extra></extra>")
            theme.apply_layout(fig, show_legend=True)
            fig.update_layout(title=f"Attendants — {grain.split(' ')[0].lower()} attendance", barmode="stack",
                              height=400, legend_traceorder="normal",
                              yaxis2=dict(overlaying="y", side="right", ticksuffix="%", range=[0, 105],
                                          showgrid=False, tickfont=dict(color=theme.TEXT_MUTED)))
            theme.show(fig)
        with st.container(border=True):
            st.caption(f"**{grain} summary** — attendants' rostered days, with the brand ambassadors' "
                       "days worked beside them.")
            grid.filterable_table(per.drop(columns="Period").rename(columns={"Label": grain.split(' ')[0]}),
                                  height=340)
        with st.container(border=True):
            shops = summary(a, ["Location"]).reset_index().sort_values("Attendance %")
            st.caption("**By shop** over the whole range, lowest attendance first.")
            grid.filterable_table(shops, pinned_columns=("Location",), height=360)

    elif view == "⏰ Late Arrivals":
        if late.empty:
            st.success("Nobody clocked in late in this range.", icon="✅")
            return
        c1, c2 = st.columns(2)
        with c1, st.container(border=True):
            often = (late.groupby(["Name", "Location"])
                     .agg(Times=("Date", "size"), Minutes=("Late Minutes", "mean"))
                     .reset_index().sort_values("Times").tail(20))
            fig = go.Figure(go.Bar(
                y=often["Name"] + " — " + often["Location"], x=often["Times"], orientation="h",
                marker=dict(color=theme.STATUS["warning"], cornerradius=4),
                text=[f"{t} · avg {m:.0f} min" for t, m in zip(often["Times"], often["Minutes"])],
                textposition="outside", cliponaxis=False,
                hovertemplate="<b>%{y}</b><br>Late <b>%{x}</b> times<extra></extra>"))
            theme.apply_layout(fig, show_legend=False)
            fig.update_layout(title="Late most often", hovermode="closest",
                              height=max(360, 28 * len(often) + 90))
            theme.show(fig)
        with c2, st.container(border=True):
            band = pd.cut(late["Late Minutes"], [0, 15, 30, 60, 120, 10_000],
                          labels=["Up to 15 min", "16–30 min", "31–60 min", "1–2 hours", "Over 2 hours"],
                          include_lowest=True)
            counts = band.value_counts().sort_index()
            fig = go.Figure(go.Bar(x=counts.index.astype(str), y=counts.values,
                                   marker=dict(color=theme.STATUS["serious"], cornerradius=4),
                                   text=[f"{v:,}" for v in counts.values], textposition="outside",
                                   cliponaxis=False,
                                   hovertemplate="%{x} late: <b>%{y:,}</b><extra></extra>"))
            theme.apply_layout(fig, show_legend=False)
            fig.update_layout(title="How late (after the 15-minute grace)", height=360)
            theme.show(fig)
        with st.container(border=True):
            st.caption(f"**Every late arrival**, latest first — {len(late):,} in the range. *Late after* is the "
                       "shift start plus the 15-minute grace.")
            rows = late.sort_values(["Date", "Late Minutes"], ascending=[False, False])
            grid.filterable_table(rows[["Date", "Location", "Name", "Role", "Shift", "Shift Starts", "Late After",
                                        "First In", "Minutes After Start", "Late Minutes"]],
                                  pinned_columns=("Name",), height=440)

    elif view == "🌟 Brand Ambassadors":
        if bas.empty:
            st.info("No brand ambassador clocked in in this range.")
            return
        g = bas.groupby("Name")
        ba = pd.DataFrame({
            "Days Worked": g.size(),
            "Shops": g["Location"].agg(lambda v: ", ".join(f"{s} {n}d" for s, n in v.value_counts().items())),
            "On Time": g["On_Time"].sum().astype(int),
            "Late": g["Late"].sum().astype(int),
            "Punctuality %": (g["Point"].mean() * 100).round(1),
            "Avg Late (min)": bas[bas["Late"]].groupby("Name")["Late Minutes"].mean().round(0),
            "First Day": g["Date"].min(), "Last Day": g["Date"].max(),
        }).reset_index().sort_values("Days Worked", ascending=False)
        with st.container(border=True):
            daily = bas.groupby(["Date", "Location"]).size().unstack(fill_value=0).sort_index()
            fig = go.Figure()
            for shop, color in zip(daily.columns, charts.colors_for(daily.columns)):
                fig.add_bar(x=pd.to_datetime(daily.index), y=daily[shop], name=shop, marker=dict(color=color),
                            hovertemplate=f"%{{x|%a %d %b}}<br>{shop}: <b>%{{y}}</b> BAs<extra></extra>")
            theme.apply_layout(fig, show_legend=True)
            fig.update_layout(title="Brand ambassadors in each day, by shop", barmode="stack", height=360,
                              legend_traceorder="normal")
            fig.update_xaxes(tickformat="%d %b")
            theme.show(fig)
        with st.container(border=True):
            st.caption("**Each brand ambassador** — the days they clocked in and where. They are sent "
                       "where the demand is (the Nairobi CBD shops and the website swap them often), so "
                       "a day without a clock-in is a day they weren't working, not an absence. "
                       "Punctuality: on time 1, late ½.")
            grid.filterable_table(ba, pinned_columns=("Name",), height=380)

    else:
        g = a.groupby(["Name", "Role", "Location"])
        people = pd.DataFrame({
            "Days Due": g.size(),
            "Days In": g["Status"].apply(lambda s: int(s.isin(["present", "late"]).sum())),
            "On Time": g["On_Time"].sum().astype(int),
            "Late": g["Late"].sum().astype(int),
            "Absent": g["Absent"].sum().astype(int),
            "Attendance %": (g["Point"].mean() * 100).round(1),
            "Avg Late (min)": late.groupby(["Name", "Role", "Location"])["Late Minutes"].mean().round(0),
        }).reset_index().sort_values(["Attendance %", "Absent"], ascending=[True, False])
        with st.container(border=True):
            st.caption("**Each person** — lowest attendance first. On time 1, late ½, absent 0 "
                       "(the score cards' Attendance); a BA counts only the days they clocked in.")
            grid.filterable_table(people, pinned_columns=("Name",), height=440)


def _unrecorded_orders(start_date: date, end_date: date, location: str) -> None:
    """Every order behind the Nobody Recorded tile: no attendant and no BA."""
    orders = db.run_query(queries.UNRECORDED_ORDERS,
                          {"start_date": start_date, "end_date": end_date})
    if location != "All Locations":
        orders = orders[orders["Location"] == location]
    if orders.empty:
        st.info("Every order in this range has a shop attendant or BA.")
        return
    with st.container(border=True):
        by_shop = (orders.groupby("Location")
                   .agg(Orders=("Order", "size"), **{"Sales Made": ("Sales Made", "sum")})
                   .sort_values("Sales Made", ascending=False).reset_index())
        st.caption("By location — where to ask who served.")
        grid.filterable_table(by_shop, currency_columns=("Sales Made",), height=220)
    with st.container(border=True):
        st.caption(f"{len(orders):,} orders with no shop attendant or BA on them, latest first · "
                   "the cashier is who opened the session, so the first person to ask. The last "
                   "row is the total.")
        total = {c: "" for c in orders.columns}
        total.update({"Date": "TOTAL", "Order": f"{len(orders):,} orders",
                      "Sales Made": round(orders["Sales Made"].sum(), 2)})
        grid.filterable_table(pd.concat([orders, pd.DataFrame([total])], ignore_index=True),
                              currency_columns=("Sales Made",), pinned_columns=("Order",),
                              height=440)


PACE_COLORS = [(1.00, theme.STATUS["good"]), (0.90, theme.STATUS["warning"]),
               (0.75, theme.STATUS["serious"]), (0.00, theme.STATUS["critical"])]


def _pace_color(achieved: float, expected: float) -> str:
    if pd.isna(achieved) or not expected:
        return theme.OTHER
    ratio = achieved / (expected * 100)
    return next(color for floor, color in PACE_COLORS if ratio >= floor)


def _achievement_chart(ach: pd.DataFrame, expected: float = 1.0) -> None:
    """Attendants and BAs ranked by achievement against their individual target."""
    ranked = ach.dropna(subset=["Achievement %"]).sort_values("Achievement %").tail(30)
    if ranked.empty:
        return
    with st.container(border=True):
        fig = go.Figure()
        fig.add_bar(
            y=ranked["Shop Attendant / BA"], x=ranked["Achievement %"], orientation="h",
            marker=dict(color=[_pace_color(a, expected) for a in ranked["Achievement %"]],
                        cornerradius=4),
            text=[f"{a:.0f}%" for a in ranked["Achievement %"]], textposition="outside",
            cliponaxis=False, textfont=dict(color=theme.TEXT_SECONDARY, size=11),
            customdata=ranked[["Sales Made", "Individual Target", "Locations", "Rank"]],
            hovertemplate=("<b>%{y}</b> — rank %{customdata[3]}<br>%{x:.1f}% of target<br>"
                           "Sales KES %{customdata[0]:,.0f} of KES %{customdata[1]:,.0f}"
                           "<br>%{customdata[2]}<extra></extra>"),
        )
        fig.add_vline(x=expected * 100, line=dict(color=theme.TEXT_SECONDARY, dash="dash"),
                      annotation_text="100% of target",
                      annotation_font_color=theme.TEXT_SECONDARY)
        theme.apply_layout(fig, show_legend=False)
        fig.update_layout(title="Achievement Against Individual Target — Shop Attendants / BAs",
                          hovermode="closest", height=max(360, 28 * len(ranked) + 90))
        fig.update_xaxes(ticksuffix="%", showgrid=True, gridcolor=theme.GRIDLINE)
        fig.update_yaxes(showgrid=False)
        theme.show(fig)
        st.caption("Ranked by each person's own sales against their individual target: for "
                   "every day they were on the floor, their shop's daily target split equally "
                   "between everyone who served there that day, added up. Green is on or above "
                   "target (dashed line); yellow, orange and red are slightly, moderately and "
                   "well below.")


def _report_tables(start_date: date, end_date: date, location: str, shown: pd.DataFrame,
                   ach: pd.DataFrame) -> tuple[list, dict, dict]:
    """The report's summary lines, tables and table notes."""
    in_loc = (lambda f: f) if location == "All Locations" else \
        (lambda f: f[f["Location"] == location] if "Location" in f else f)
    summary = [
        ("Period", f"{start_date:%d %b %Y} – {end_date:%d %b %Y}"),
        ("Location", location),
        ("Sales Made", f"KES {shown['Sales Made'].sum():,.0f}"),
        ("POS Sessions", f"{shown['Session'].nunique():,}"),
        ("Attendants & BAs", f"{len(set(shown['Served By']) - {NOT_RECORDED}):,}"),
        ("Nobody Recorded", f"KES {shown.loc[shown['Served By'] == NOT_RECORDED, 'Sales Made'].sum():,.0f}"),
    ]
    tables, notes = {}, {}
    tables["Achievement vs Target"] = ach
    notes["Achievement vs Target"] = ("Own sales against the individual target: for every day on the "
                                      "floor, the shop's daily target split equally between everyone "
                                      "who served there that day.")

    inputs = _scorecard_inputs(start_date, end_date)
    if inputs is not None:
        shops = scorecards.shop_cards(inputs["df"], inputs["previous"], inputs["day_targets"],
                                      inputs["shop_training"], _response_times(start_date, end_date),
                                      inputs["responses"])
        people = scorecards.attendant_cards(inputs["df"], inputs["previous"], inputs["day_targets"],
                                            inputs["person_training"])
        shop_cols = (["Location", "Score"] + scorecards.SCORE_COLUMNS
                     + ["Revenue", "Target", "Target %", "Corporate Revenue", "Orders",
                        "Basket Value", "Basket Size", "Attendants", "Revenue per Attendant",
                        "Customers", "Repeat %", "Retention %", "Feedback %", "Training %",
                        "Response Time (min)"])
        person_cols = (["Attendant / BA", "Location", "Score"] + scorecards.ATTENDANT_SCORE_COLUMNS
                       + ["Target", "Revenue", "Target %", "Days Worked", "Revenue per Day",
                          "Shop Share", "Orders", "Corporate Revenue", "Basket Value",
                          "Basket Size", "Customers", "Feedback %", "Training %"])
        tables["Shop Score Cards"] = in_loc(shops)[[c for c in shop_cols if c in shops]]
        tables["Attendant Score Cards"] = in_loc(people)[[c for c in person_cols if c in people]]
        notes["Shop Score Cards"] = ("Scores out of 100; the cumulative score is their average. "
                                     "Revenue target: the shop's daily target for every day it traded.")
        summary.append(("Revenue target basis", "daily targets, day by day"))

    try:
        data = training.load()
        days = [d for d in data["days"] if start_date <= d <= end_date and d < date.today()]
        if days:
            due = in_loc(training.due(data, days))

            def train(by):
                g = due.groupby(by)
                out = pd.DataFrame({"Answers Due": g.size(), "Answered": g["Answered"].sum()})
                out["Response Rate %"] = (out["Answered"] / out["Answers Due"] * 100).round(1)
                answered = due[due["Answered"]].groupby(by)
                out["Same Day %"] = (answered["On Time"].mean() * 100).round(1)
                out["Completion %"] = answered["Completion %"].mean().round(1)
                out["Average Score %"] = answered["Score %"].mean().round(1)
                return out.reset_index().sort_values("Response Rate %", ascending=False)

            tables["Sales Training by Shop"] = train(["Location"])
            tables["Sales Training by Person"] = train(["Name", "Location"])
            notes["Sales Training by Shop"] = f"{len(days)} daily questionnaire(s) in the period."
    except training.TrainingUnavailable:
        pass

    tables["Sessions"] = shown[COLUMNS]
    return summary, tables, notes


def _for_word(tables: dict) -> dict:
    """The Word report's tables: narrow enough for a page. Score cards keep
    each measure's score; the full figures are in the Excel report."""
    out = {}
    for name, frame in tables.items():
        if name == "Sessions" or frame is None or frame.empty:
            continue
        if name.endswith("Score Cards"):
            keys = [c for c in ("Attendant / BA", "Location") if c in frame]
            cols = keys + ["Score"] + [c for c in scorecards.SCORE_COLUMNS
                                       if c in frame and frame[c].notna().any()]
            frame = frame[cols].rename(columns=lambda c: c.replace(" Score", "") if c != "Score"
                                       else "Cumulative Score")
        elif name == "Achievement vs Target":
            frame = frame[["Rank", "Shop Attendant / BA", "Locations", "Sales Made",
                           "Individual Target", "Achievement %"]]
        out[name] = frame
    return out


def _export(start_date: date, end_date: date, location: str, shown: pd.DataFrame,
            ach: pd.DataFrame) -> None:
    """Prepare the page's figures as a report, then offer it as Excel and Word."""
    key = f"attendant_report::{start_date}::{end_date}::{location}"
    c1, c2, c3, _ = st.columns([1.2, 1, 1, 3])
    if c1.button("📄 Prepare report", key="prepare_attendant_report",
                 help="Builds the report for the period and location chosen above: "
                      "achievement, score cards, sales training and sessions."):
        with st.spinner("Preparing the report…"):
            summary, tables, notes = _report_tables(start_date, end_date, location, shown, ach)
            title = "Shop Attendants Report"
            period = f"{start_date:%d %b %Y} – {end_date:%d %b %Y} · {location}"
            st.session_state[key] = {
                "xlsx": attendant_report.to_xlsx(f"{title} — {period}", summary, tables),
                "docx": attendant_report.to_docx(title, period, summary, _for_word(tables),
                                                 notes),
            }
    report = st.session_state.get(key)
    if report:
        stem = f"shop_attendants_{start_date:%Y%m%d}_{end_date:%Y%m%d}"
        c2.download_button("⬇️ Excel (.xlsx)", report["xlsx"], file_name=f"{stem}.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                           key="download_attendant_xlsx")
        c3.download_button("⬇️ Word (.docx)", report["docx"], file_name=f"{stem}.docx",
                           mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                           key="download_attendant_docx")


def _feedback_table(start_date: date, end_date: date, location: str, person: str) -> None:
    """How many of each person's converted customers then left feedback."""
    st.subheader("Customer Feedback by Shop Attendant / BA")
    try:
        responses = feedback.load()
    except feedback.FeedbackUnavailable as exc:
        st.warning(f"{exc} The feedback comes from the CRM module's Feedback.", icon="🔒")
        return

    customers = db.run_query(queries.SHOP_ATTENDANT_CUSTOMERS,
                             {"start_date": start_date, "end_date": end_date})
    if location != "All Locations":
        customers = customers[customers["Location"] == location]
    if person != ALL_PEOPLE:
        customers = customers[customers["Served By"] == person]
    customers = customers[customers["Served By"] != NOT_RECORDED]
    if customers.empty:
        st.info("No converted customers in this range.")
        return

    # Feedback counts if it came in during the range, on or after the day the
    # customer bought — feedback given before the purchase is about an earlier
    # visit, not this attendant's sale.
    window = responses[(responses["Submitted"].dt.date >= start_date)
                       & (responses["Submitted"].dt.date <= end_date)
                       & responses["Phone Key"].notna()]
    first_feedback = window.groupby("Phone Key")["Submitted"].min()

    # One customer per person, however many shops or orders they bought across.
    per_customer = (customers.assign(Key=customers["Phone Key"].fillna(
                        "name:" + customers["Customer"]))
                    .groupby(["Served By", "Key"], as_index=False)
                    .agg(Customer=("Customer", "first"), Phone=("Phone", "first"),
                         Locations=("Location", lambda v: ", ".join(sorted(set(v)))),
                         Bought=("First Purchase", "min"), Orders=("Orders", "sum")))
    fed = per_customer["Key"].map(first_feedback)
    per_customer["Feedback On"] = fed.dt.date
    per_customer["Gave Feedback"] = fed.notna() & (fed.dt.date >= pd.to_datetime(per_customer["Bought"]).dt.date)

    table = (per_customer.groupby("Served By")
             .agg(Location=("Locations", lambda v: ", ".join(sorted({x for s in v for x in s.split(", ")}))),
                  **{"Customers Converted": ("Key", "size"),
                     "Gave Feedback": ("Gave Feedback", "sum")})
             .reset_index().rename(columns={"Served By": "Shop Attendant / BA"}))
    table["Feedback Rate"] = (table["Gave Feedback"] / table["Customers Converted"] * 100).round(1)
    table = table.sort_values(["Feedback Rate", "Customers Converted"], ascending=[False, False])

    converted, gave = int(table["Customers Converted"].sum()), int(table["Gave Feedback"].sum())
    items = [
        ("Customers Converted", f"{converted:,}", None),
        ("Gave Feedback", f"{gave:,}", f"{gave / converted * 100:.1f}% of converted" if converted else None),
        ("Feedback Received", f"{len(window) if location == 'All Locations' else int((window['Branch'].map(staff_numbers.shop_name) == location).sum()):,}",
         "all responses in this range" + ("" if location == "All Locations" else f" at {location}")),
    ]
    for col, (label, value, note) in zip(st.columns(len(items)), items):
        with col.container(border=True):
            st.metric(label, value, note, delta_color="off")
    st.caption(
        "A converted customer counts as giving feedback when a response with their phone "
        "number (matched on the last nine digits) came in during this range, on or after the "
        "day they bought. Each customer counts once per attendant or BA, however many orders "
        "they placed."
    )
    with st.container(border=True):
        grid.filterable_table(table, pinned_columns=("Shop Attendant / BA",), height=420)

    _crm_feedback(start_date, end_date, location, person)

    if person != ALL_PEOPLE:
        # A section, not an expander: the grid draws inside an iframe, and in a
        # collapsed expander it sizes itself to nothing and stays blank when
        # the expander is opened.
        st.markdown(f"**{person}'s customers and their feedback**")
        detail = per_customer[["Customer", "Phone", "Locations", "Bought", "Orders",
                               "Gave Feedback", "Feedback On"]].copy()
        detail["Gave Feedback"] = detail["Gave Feedback"].map({True: "Yes", False: "No"})
        with st.container(border=True):
            grid.filterable_table(detail.sort_values(["Gave Feedback", "Bought"],
                                                     ascending=[False, False]),
                                  pinned_columns=("Customer",), height=420)


def _crm_feedback(start_date: date, end_date: date, location: str, person: str) -> None:
    """The CRM's Feedback in the range: the forms that name an attendant, their
    ratings, and the complaints still open."""
    crm = db.run_query(queries.CRM_FEEDBACK, {"start_date": start_date, "end_date": end_date})
    crm = crm.assign(Location=crm["Location"].map(staff_numbers.shop_name),
                     Attendant=crm["Attendant"].str.strip())
    if location != "All Locations":
        crm = crm[crm["Location"] == location]
    if person != ALL_PEOPLE:
        crm = crm[crm["Attendant"] == person]
    st.markdown("**Feedback in the CRM** — the forms customers sent, as the CRM's Feedback page holds them")
    if crm.empty:
        st.info("No feedback forms in the CRM for this choice.")
        return
    complaints = crm[crm["Type"] == "Complaint"]
    _kpis_row([
        ("Forms Received", f"{len(crm):,}", f"{crm['Attendant'].notna().sum():,} name an attendant"),
        ("Overall Rating", f"{crm['Rating'].mean():.2f} / 5" if crm["Rating"].notna().any() else "—",
         "how the customer rated the visit"),
        ("Staff Rating", f"{crm['Staff Rating'].mean():.2f} / 5" if crm["Staff Rating"].notna().any() else "—",
         "the help they got from staff"),
        ("Complaints", f"{len(complaints):,}",
         f"{(complaints['Status'] == 'Open').sum():,} still open"),
    ])
    named = crm.dropna(subset=["Attendant"])
    if not named.empty:
        g = named.groupby(["Attendant", "Location"])
        per = pd.DataFrame({
            "Forms Naming Them": g.size(),
            "Overall Rating": g["Rating"].mean().round(2),
            "Staff Rating": g["Staff Rating"].mean().round(2),
            "Appraisals": g["Type"].apply(lambda t: int((t == "Appraisal").sum())),
            "Complaints": g["Type"].apply(lambda t: int((t == "Complaint").sum())),
            "Open": g["Status"].apply(lambda s: int((s == "Open").sum())),
        }).reset_index().rename(columns={"Attendant": "Shop Attendant / BA"})
        with st.container(border=True):
            st.caption("Forms where the customer named who served them (the CRM's attendant on "
                       "the form), with that attendant's ratings and complaints.")
            grid.filterable_table(per.sort_values(["Forms Naming Them"], ascending=False),
                                  pinned_columns=("Shop Attendant / BA",), height=380)
    still_open = complaints[complaints["Status"] == "Open"]
    if not still_open.empty:
        with st.container(border=True):
            st.caption(f"{len(still_open):,} complaint(s) still open in the CRM, latest first — "
                       "close them there once resolved.")
            grid.filterable_table(
                still_open.assign(Submitted=pd.to_datetime(still_open["Submitted"]).dt.strftime("%d %b %H:%M"))[
                    ["Submitted", "Location", "Customer", "Phone", "Attendant", "Rating", "Staff Rating",
                     "Feedback"]],
                pinned_columns=("Submitted",), total=False, height=320)


def _person_sales(person: str, start_date: date, end_date: date, location: str) -> None:
    """Everything one attendant or BA sold: customer, number and products."""
    name = person[: -len(BA_SUFFIX)] if person.endswith(BA_SUFFIX) else person
    st.subheader(f"Sales by {person}")
    sales = db.run_query(queries.SHOP_ATTENDANT_SALES,
                         {"start_date": start_date, "end_date": end_date, "person": name})
    if location != "All Locations":
        sales = sales[sales["Location"] == location]
    if sales.empty:
        st.info("No product sales recorded for this person in this range.")
        return

    orders = {o.strip() for refs in sales["Orders"] for o in str(refs).split(",")}
    named = sales[sales["Customer"] != "Walk-in (no name)"]
    items = [
        ("Sales Converted", f"{len(orders):,}", "orders"),
        ("Customers", f"{named['Customer'].nunique():,}",
         f"{len(sales) - len(named):,} lines with no customer name"),
        ("Units Sold", f"{sales['Quantity'].sum():,.0f}", None),
        ("Value", f"KES {sales['Total'].sum():,.0f}", None),
    ]
    for col, (label, value, note) in zip(st.columns(len(items)), items):
        with col.container(border=True):
            st.metric(label, value, note, delta_color="off")

    st.caption(
        "One line per customer and product each day — several units of the same bag read as "
        "one line with its quantity. A combo shows as its own line with the price, beside the "
        "bags inside it at no charge. Refunded items are netted out; delivery fees and order "
        "discounts are not products, so they are left out."
    )
    with st.container(border=True):
        grid.filterable_table(
            sales[["Date", "Customer", "Phone", "Product", "Quantity", "Total", "Location",
                   "Orders"]],
            currency_columns=("Total",), pinned_columns=("Customer",), height=480)


def _training_ranking(rows: pd.DataFrame) -> None:
    """Shops and attendants ranked by Training Score: every questionnaire due
    at the score it got and a missed one at 0, so answering and scoring well
    count together; ties go to the higher response rate."""
    if rows.empty:
        return

    def rank(by: list[str]) -> pd.DataFrame:
        g = rows.groupby(by)
        out = pd.DataFrame({
            "Training Score %": g["Score %"].apply(lambda v: v.fillna(0).mean()).round(1),
            "Team Size": g["Email"].nunique(),
            "Answers Due": g.size(),
            "Answered": g["Answered"].sum().astype(int),
        })
        out["Missed"] = out["Answers Due"] - out["Answered"]
        out["Response Rate %"] = (out["Answered"] / out["Answers Due"] * 100).round(1)
        ans = rows[rows["Answered"]].groupby(by)
        out["Same Day %"] = (ans["On Time"].mean() * 100).round(1)
        out["Completion %"] = ans["Completion %"].mean().round(1)
        out["Average Score %"] = ans["Score %"].mean().round(1)
        out = out.sort_values(["Training Score %", "Response Rate %", "Average Score %"],
                              ascending=False)
        out.insert(0, "Rank", range(1, len(out) + 1))
        return out.reset_index()

    st.subheader("🏆 Training Ranking")
    who = st.segmented_control("Rank", ["🏪 Shops", "🧑‍💼 Attendants"], default="🏪 Shops",
                               key="training_rank_view", label_visibility="collapsed") or "🏪 Shops"
    if who == "🏪 Shops":
        table = rank(["Location"])
        names = table["Location"]
        cols = ["Location", "Rank", "Training Score %", "Team Size", "Answers Due", "Answered",
                "Missed", "Response Rate %", "Same Day %", "Completion %", "Average Score %"]
    else:
        table = rank(["Name", "Location"])
        names = table["Name"] + " — " + table["Location"]
        cols = ["Name", "Rank", "Location", "Training Score %", "Answers Due", "Answered", "Missed",
                "Response Rate %", "Same Day %", "Completion %", "Average Score %"]
    for col, medal, (label, (_, r)) in zip(st.columns(3), ("🥇", "🥈", "🥉"),
                                           zip(names, table.head(3).iterrows())):
        with col.container(border=True):
            avg = "—" if pd.isna(r["Average Score %"]) else f"{r['Average Score %']:.0f}%"
            st.metric(f"{medal} {label}", f"{r['Training Score %']:.1f}%",
                      f"{int(r['Answered'])} of {int(r['Answers Due'])} answered · avg score {avg}",
                      delta_color="off")
    with st.container(border=True):
        st.caption("Best first. **Training Score** counts every questionnaire due at the score it "
                   "got and a missed one at 0, so it rewards answering and scoring well together; "
                   "ties go to the higher response rate.")
        grid.filterable_table(table[cols], pinned_columns=(cols[0],), height=420)


def _training_today(location: str) -> None:
    """Today's questionnaire as it is answered: redrawn on its own every
    LIVE_SECONDS, so the rest of the section (and its table filters) stays put."""
    try:
        data = training.load()
    except training.TrainingUnavailable:
        return
    today = date.today()
    if today not in data["days"]:
        return
    responses = data["responses"]
    roster = training.due(data, [today])   # who is due today (the module's team, not the old sheets')
    team = roster if location == "All Locations" else roster[roster["Location"] == location]
    got = responses[responses["Day"] == today] if not responses.empty else responses
    if location != "All Locations" and not got.empty:
        got = got[got["Location"] == location]
    got = got.sort_values("Submitted", ascending=False) if not got.empty else got
    on_team = got[got["Email"].isin(team["Email"])] if not got.empty else got
    waiting = team[~team["Email"].isin(on_team["Email"] if not got.empty else [])]

    with st.container(border=True):
        st.markdown(f"**🟢 Live — today's questionnaire ({today:%a %d %b})**")
        latest = got.iloc[0] if not got.empty else None
        _kpis_row([
            ("Answered So Far", f"{len(on_team):,} of {len(team):,}",
             f"{len(on_team) / len(team) * 100:.0f}% of the team list" if len(team) else None),
            ("Average Score So Far", f"{got['Score %'].mean():.1f}%" if not got.empty else "—",
             f"{len(got):,} answer{'s' if len(got) != 1 else ''}"),
            ("Latest Answer", f"{latest['Submitted']:%H:%M}" if latest is not None
             and pd.notna(latest["Submitted"]) else "—",
             f"{latest['Name']}, {latest['Location']}" if latest is not None else "none yet"),
            ("Still to Answer", f"{len(waiting):,}", "open until the end of the day"),
        ])
        c1, c2 = st.columns([3, 2])
        with c1:
            st.caption("Answers as they come in, latest first.")
            if got.empty:
                st.info("No answers yet today.")
            else:
                grid.filterable_table(got.assign(Time=got["Submitted"].dt.strftime("%H:%M"))[
                    ["Time", "Name", "Location", "Score %", "Completion %"]],
                    height=300, total=False)
        with c2:
            st.caption("Still to answer, by shop.")
            if waiting.empty:
                st.success("Everyone on the team list has answered.")
            else:
                grid.filterable_table(waiting.sort_values(["Location", "Name"])[["Location", "Name"]],
                                      height=300, total=False)
        st.caption(f"Reads the Training module every {training.LIVE_SECONDS} seconds while Auto-refresh is on · "
                   f"last read {datetime.now():%H:%M:%S}. Today's answers join the figures below "
                   "once the day closes.")


_training_today_live = st.fragment(run_every=training.LIVE_SECONDS)(_training_today)
_training_today_static = st.fragment()(_training_today)


def _training(start_date: date, end_date: date, location: str) -> None:
    """Daily sales training: who answered the questionnaire, how fully and how well."""
    try:
        data = training.load()
    except training.TrainingUnavailable as exc:
        st.warning(str(exc), icon="🔒")
        return
    _live_panel("training_auto", _training_today_live, _training_today_static, location,
                default=end_date >= date.today())
    roster, responses = data["roster"], data["responses"]
    today = date.today()
    days = [d for d in data["days"] if start_date <= d <= end_date]
    closed = [d for d in days if d < today]
    if not days:
        st.info("No questionnaire was given in this date range. Questionnaires on record: "
                + (", ".join(f"{d:%d %b}" for d in data["days"]) or "none") + ".")
        return

    team = roster if location == "All Locations" else roster[roster["Location"] == location]
    answers = responses[responses["Day"].isin(days)] if not responses.empty else responses
    if location != "All Locations" and not answers.empty:
        answers = answers[answers["Location"] == location]
    grid_rows = training.due(data, closed)
    if location != "All Locations":
        grid_rows = grid_rows[grid_rows["Location"] == location]

    expected = len(grid_rows)
    answered = int(grid_rows["Answered"].sum()) if expected else 0
    done = grid_rows[grid_rows["Answered"]] if expected else grid_rows
    latest = max(closed) if closed else None
    missed_latest = (grid_rows[(grid_rows["Day"] == latest) & ~grid_rows["Answered"]]
                     if latest else grid_rows.iloc[0:0])
    _kpis_row([
        ("Response Rate", f"{answered / expected * 100:.1f}%" if expected else "—",
         f"{answered:,} of {expected:,} answers due"),
        ("Answered Same Day", f"{done['On Time'].mean() * 100:.1f}%"
         if not done.empty else "—", "of the answers given"),
        ("Completion Rate", f"{done['Completion %'].mean():.1f}%"
         if not done.empty else "—", "questions answered"),
        ("Average Score", f"{done['Score %'].mean():.1f}%"
         if not done.empty else "—", f"{len(closed)} questionnaires"),
        (f"Missed {latest:%d %b}" if latest else "Missed Latest",
         f"{len(missed_latest):,}", f"of {len(team):,} on the team list"),
    ])
    # What only the Training module records (the sheets before 21 Nov had no video or pass mark).
    tracked = done[done["Passed"].notna()] if "Passed" in done else done.iloc[0:0]
    if not tracked.empty:
        _kpis_row([
            ("Passed", f"{tracked['Passed'].mean() * 100:.1f}%",
             f"{int(tracked['Passed'].sum()):,} of {len(tracked):,} at the module's pass mark"),
            ("Retook the Test", f"{int((tracked['Retakes'] > 0).sum()):,}",
             f"{int(tracked['Retakes'].sum()):,} retakes · see 🔁 Retakes"),
            ("Late", f"{int((~tracked['On Time'].astype(bool)).sum()):,}", "answered after the day"),
        ])
    notes = [f"{len(days)} questionnaire(s) in this range"]
    if today in days:
        notes.append(f"today's ({today:%d %b}) is still open and not counted yet")
    if data["skipped"]:
        notes.append("left out: " + "; ".join(data["skipped"]))
    st.caption(
        " · ".join(notes) + ". Everyone on the team list is expected to answer every "
        "questionnaire. An answer counts for the day of its questionnaire whenever it was "
        "sent; **Answered Same Day** is the share sent that day. **Completion** is the share "
        "of questions answered; **Score** is the first attempt's mark. From "
        f"{training.MODULE_SINCE:%d %b %Y} everything comes from the Training module (its team "
        "list, on-time / late status and pass mark); the days before, from the monthly "
        "Google Sheets.")
    if not expected:
        return

    view = st.segmented_control("Training view", ["🏪 By Shop", "✅ Tracker", "📅 Participation",
                                                  "🧑‍💼 Respondents", "🎬 Sessions", "🔁 Retakes"],
                                default="🏪 By Shop", key="training_view",
                                label_visibility="collapsed") or "🏪 By Shop"
    if view == "✅ Tracker":
        _training_ranking(grid_rows)
    grain = st.radio("Group by", ["Day", "Week (Sun–Sat)", "Month"], horizontal=True,
                     key="training_grain")
    period = pd.to_datetime(grid_rows["Day"])
    if grain == "Day":
        grid_rows["Period"] = period.dt.strftime("%a %d %b")
        order = sorted(set(zip(period, grid_rows["Period"])))
    elif grain == "Month":
        grid_rows["Period"] = period.dt.strftime("%B %Y")
        order = sorted(set(zip(period.dt.to_period("M").dt.start_time, grid_rows["Period"])))
    else:
        sunday = period - pd.to_timedelta((period.dt.weekday + 1) % 7, unit="D")
        grid_rows["Period"] = ("Week " + sunday.dt.strftime("%d %b") + " – "
                               + (sunday + pd.Timedelta(days=6)).dt.strftime("%d %b"))
        order = sorted(set(zip(sunday, grid_rows["Period"])))
    periods = list(dict.fromkeys(label for _, label in order))

    def summary(frame: pd.DataFrame, by: list[str]) -> pd.DataFrame:
        g = frame.groupby(by)
        out = pd.DataFrame({
            "Team": g["Email"].nunique(),
            "Answers Due": g.size(),
            "Answered": g["Answered"].sum().astype(int),
        })
        out["Missed"] = out["Answers Due"] - out["Answered"]
        out["Response Rate %"] = (out["Answered"] / out["Answers Due"] * 100).round(1)
        ans = frame[frame["Answered"]].groupby(by)
        out["Same Day %"] = (ans["On Time"].mean() * 100).round(1)
        out["Completion %"] = ans["Completion %"].mean().round(1)
        out["Average Score %"] = ans["Score %"].mean().round(1)
        return out

    if view == "🏪 By Shop":
        shops = summary(grid_rows, ["Location"]).reset_index().sort_values("Response Rate %",
                                                                           ascending=False)
        with st.container(border=True):
            ranked = shops.sort_values("Response Rate %")
            fig = go.Figure()
            fig.add_bar(y=ranked["Location"], x=ranked["Response Rate %"], orientation="h",
                        name="Response rate", marker=dict(color=theme.CATEGORICAL[0], cornerradius=4),
                        customdata=ranked[["Answered", "Answers Due"]],
                        hovertemplate="<b>%{y}</b><br>%{x:.1f}% · %{customdata[0]} of "
                                      "%{customdata[1]}<extra></extra>")
            fig.add_bar(y=ranked["Location"], x=ranked["Average Score %"], orientation="h",
                        name="Average score", marker=dict(color=theme.CATEGORICAL[1], cornerradius=4),
                        hovertemplate="<b>%{y}</b><br>Average score %{x:.1f}%<extra></extra>")
            theme.apply_layout(fig, show_legend=True)
            fig.update_layout(title="Response Rate and Average Score by Shop", barmode="group",
                              hovermode="closest", height=max(420, 40 * len(ranked) + 100))
            fig.update_xaxes(range=[0, 105], ticksuffix="%")
            theme.show(fig)
        with st.container(border=True):
            st.caption("Each shop over the range, with the total at the bottom.")
            grid.filterable_table(shops, pinned_columns=("Location",), height=420)

        trend = summary(grid_rows, ["Period"]).reindex(periods).reset_index()
        with st.container(border=True):
            fig = go.Figure()
            for col, color in (("Response Rate %", theme.CATEGORICAL[0]),
                               ("Completion %", theme.CATEGORICAL[3]),
                               ("Average Score %", theme.CATEGORICAL[1])):
                fig.add_scatter(x=trend["Period"], y=trend[col], name=col.replace(" %", ""),
                                mode="lines+markers", line=dict(color=color, width=2),
                                hovertemplate=f"%{{x}}<br>{col}: <b>%{{y:.1f}}%</b><extra></extra>")
            theme.apply_layout(fig, show_legend=True)
            fig.update_layout(title=f"Training by {grain.split(' ')[0]}", height=380)
            fig.update_yaxes(range=[0, 105], ticksuffix="%")
            theme.show(fig)
        with st.container(border=True):
            st.caption(f"Response rate by shop and {grain.split(' ')[0].lower()}.")
            pivot = (summary(grid_rows, ["Location", "Period"])["Response Rate %"]
                     .unstack("Period").reindex(columns=periods))
            pivot["Overall"] = shops.set_index("Location")["Response Rate %"]
            grid.filterable_table(pivot.reset_index(), pinned_columns=("Location",),
                                  total=False, height=420)

    elif view == "✅ Tracker":
        c1, _ = st.columns(2)
        show = c1.selectbox("Show", ["Everyone", "Missed at least one", "Missed the latest"],
                            key="training_show")
        cell = grid_rows.assign(Mark=[
            (f"{s:.0f}" + ("" if t else " (late)")) if a else "✗ missed"
            for a, s, t in zip(grid_rows["Answered"], grid_rows["Score %"].fillna(0),
                               grid_rows["On Time"].fillna(1).astype(bool))])
        matrix = cell.pivot_table(index=["Name", "Location"], columns="Period", values="Mark",
                                  aggfunc=lambda v: " / ".join(v)).reindex(columns=periods)
        per = summary(grid_rows, ["Name", "Location"])[["Answered", "Missed", "Response Rate %",
                                                         "Average Score %"]]
        # Ranked as the Training Ranking ranks: every questionnaire due at the
        # score it got and a missed one at 0, so answering and scoring well
        # count together; ties go to the higher response rate.
        per["Training Score %"] = (grid_rows.groupby(["Name", "Location"])["Score %"]
                                   .apply(lambda v: v.fillna(0).mean()).round(1))
        per = per.sort_values(["Training Score %", "Response Rate %", "Average Score %"],
                              ascending=False)
        per.insert(0, "Rank", range(1, len(per) + 1))
        matrix = per.join(matrix).reset_index()
        matrix = matrix[["Rank", "Name", "Location", "Training Score %", "Average Score %"]
                        + [c for c in matrix if c not in ("Rank", "Name", "Location",
                                                          "Training Score %", "Average Score %")]]
        if show == "Missed at least one":
            matrix = matrix[matrix["Missed"] > 0]
        elif show == "Missed the latest":
            gone = set(zip(missed_latest["Name"], missed_latest["Location"]))
            matrix = matrix[[(n, l) in gone for n, l in zip(matrix["Name"], matrix["Location"])]]
        st.caption("Every person on the team list against every questionnaire, best first: the "
                   "score they got, \"(late)\" when sent after the day, or ✗ when not answered. "
                   "**Rank** follows the **Training Score** — every questionnaire due at the score "
                   "it got and a missed one at 0, so answering and scoring well count together; "
                   "ties go to the higher response rate. **Average Score** is over the ones answered.")
        with st.container(border=True):
            grid.filterable_table(matrix.sort_values("Rank"), pinned_columns=("Name",), height=520)
        if not missed_latest.empty:
            st.subheader(f"Not Yet Answered — {latest:%A %d %b}")
            with st.container(border=True):
                grid.filterable_table(
                    missed_latest[["Name", "Location", "Email"]].sort_values(["Location", "Name"]),
                    pinned_columns=("Name",), total=False, height=320)

    elif view == "📅 Participation":
        # Per day (or week / month): of everyone on the team list, how many
        # answered, and who missed which questionnaires.
        unit = {"Day": "day", "Week (Sun–Sat)": "week", "Month": "month"}[grain]
        g = grid_rows.groupby("Period")
        per = pd.DataFrame({
            "Questionnaires": g["Day"].nunique(),
            "On the Team List": g["Email"].nunique(),
            "Answers Due": g.size(),
            "Answers Given": g["Answered"].sum().astype(int),
        })
        took_part = grid_rows[grid_rows["Answered"]].groupby("Period")["Email"].nunique()
        per["Took Part"] = took_part.reindex(per.index).fillna(0).astype(int)
        all_done = grid_rows.groupby(["Period", "Email"])["Answered"].all().groupby("Period").sum()
        per["Answered Every One"] = all_done.reindex(per.index).fillna(0).astype(int)
        per["Missed at Least One"] = per["On the Team List"] - per["Answered Every One"]
        per["Participation %"] = (per["Took Part"] / per["On the Team List"] * 100).round(1)
        per["Response Rate %"] = (per["Answers Given"] / per["Answers Due"] * 100).round(1)
        per["Average Score %"] = (grid_rows[grid_rows["Answered"]].groupby("Period")["Score %"].mean()
                                  .reindex(per.index).round(1))
        per = per.reindex(periods).reset_index().rename(columns={"index": "Period"})
        last = per.iloc[-1]
        _kpis_row([
            (f"Latest {unit}", str(last["Period"]),
             f"{int(last['Took Part'])} of {int(last['On the Team List'])} took part"),
            ("Participation", f"{last['Participation %']:.1f}%", f"answered at least one that {unit}"),
            ("Answered Every One", f"{int(last['Answered Every One'])}",
             f"{int(last['Missed at Least One'])} missed at least one"),
            ("Average Score", f"{last['Average Score %']:.1f}%" if pd.notna(last["Average Score %"]) else "—",
             f"on the answers given that {unit}"),
            (f"Average participation", f"{per['Participation %'].mean():.1f}%", f"over {len(per)} {unit}s"),
        ])
        with st.container(border=True):
            fig = go.Figure()
            fig.add_bar(x=per["Period"], y=per["Participation %"], name="Took part",
                        marker=dict(color=theme.CATEGORICAL[0], cornerradius=4),
                        customdata=per[["Took Part", "On the Team List"]],
                        hovertemplate="%{x}<br>%{customdata[0]} of %{customdata[1]} took part (%{y:.1f}%)<extra></extra>")
            fig.add_scatter(x=per["Period"], y=per["Response Rate %"], name="Response rate",
                            mode="lines+markers", line=dict(color=theme.CATEGORICAL[5], width=2),
                            hovertemplate="%{x}<br>%{y:.1f}% of answers due given<extra></extra>")
            theme.apply_layout(fig, show_legend=True)
            fig.update_layout(title=f"Participation by {unit}", height=380)
            fig.update_yaxes(range=[0, 105], ticksuffix="%")
            theme.show(fig)
            st.caption(f"**Took part**: on the team list and answered at least one questionnaire that {unit} "
                       "(on a daily view, answered that day's). **Response rate**: answers given ÷ answers "
                       "due (everyone on the list × every questionnaire). Late answers count for the day "
                       "of their questionnaire.")
            grid.filterable_table(per, pinned_columns=("Period",), total=False, height=360)

        st.subheader("Who Missed — and Which Days")
        missed = grid_rows[~grid_rows["Answered"]]
        if missed.empty:
            st.success("Nobody missed a questionnaire in this range.")
        else:
            days_of = lambda d: ", ".join(pd.to_datetime(sorted(d)).strftime("%a %d %b"))
            who = (missed.groupby(["Name", "Location"])
                   .agg(Missed=("Day", "nunique"), **{"Days Missed": ("Day", days_of)})
                   .reset_index())
            due = grid_rows.groupby(["Name", "Location"])["Day"].nunique()
            who.insert(3, "Due", [due.get((n, l)) for n, l in zip(who["Name"], who["Location"])])
            who["Response Rate %"] = ((who["Due"] - who["Missed"]) / who["Due"] * 100).round(1)
            with st.container(border=True):
                st.caption(f"{len(who)} of {grid_rows['Email'].nunique()} people on the team list missed at "
                           "least one questionnaire in the range — most missed first.")
                grid.filterable_table(who.sort_values(["Missed", "Location"], ascending=[False, True]),
                                      pinned_columns=("Name",), height=460)
            with st.expander(f"Missed by {unit}"):
                by = (missed.groupby(["Period", "Name", "Location"])
                      .agg(Missed=("Day", "nunique"), **{"Days Missed": ("Day", days_of)}).reset_index())
                by["Period"] = pd.Categorical(by["Period"], periods, ordered=True)
                grid.filterable_table(by.sort_values(["Period", "Location", "Name"]),
                                      pinned_columns=("Period",), height=420)

    elif view == "🎬 Sessions":
        # One row per day's session: its topic and how the team did on it.
        g = grid_rows.groupby("Day")
        sessions = pd.DataFrame({"Answers Due": g.size(), "Answered": g["Answered"].sum().astype(int)})
        sessions["Response Rate %"] = (sessions["Answered"] / sessions["Answers Due"] * 100).round(1)
        ans = grid_rows[grid_rows["Answered"]].groupby("Day")
        sessions["Average Score %"] = ans["Score %"].mean().round(1)
        sessions["Same Day %"] = (ans["On Time"].mean() * 100).round(1)
        if "Passed" in grid_rows:
            sessions["Passed %"] = (ans["Passed"].mean() * 100).round(1)
            sessions["Retook the Test"] = ans["Retakes"].apply(lambda a: int((a > 0).sum()))
            sessions["Best Score %"] = ans["Best Score %"].mean().round(1)
        topic = answers.groupby("Day")["Tab"].first() if not answers.empty else pd.Series(dtype=str)
        sessions.insert(0, "Topic", topic.reindex(sessions.index))
        sessions = sessions.reset_index().sort_values("Day", ascending=False)
        sessions["Day"] = pd.to_datetime(sessions["Day"]).dt.strftime("%a %d %b")
        with st.container(border=True):
            st.caption("Each day's session, latest first. The topic is the Training module's "
                       "session name (the sheet's tab name before "
                       f"{training.MODULE_SINCE:%d %b}); **Passed**, **Retook the Test** and "
                       "**Best Score** (after any retake; Average Score is the first try) are "
                       "recorded by the module only.")
            grid.filterable_table(sessions, pinned_columns=("Day",), total=False, height=520)

    elif view == "🔁 Retakes":
        # The module lets an attendant retake a test; the score that counts
        # everywhere else is the first try, so this shows what the retakes did.
        done_rows = (grid_rows[grid_rows["Answered"] & grid_rows["Retakes"].notna()]
                     if "Retakes" in grid_rows else grid_rows.iloc[0:0])
        if done_rows.empty:
            st.info(f"Retakes are recorded by the Training module, from {training.MODULE_SINCE:%d %b %Y}.")
            return
        retook = done_rows[done_rows["Retakes"] > 0]
        first_fail = retook["Score %"] < retook["Pass Mark"]
        mark = int(done_rows["Pass Mark"].dropna().iloc[0]) if done_rows["Pass Mark"].notna().any() else None
        _kpis_row([
            ("Retook the Test", f"{len(retook):,}",
             f"{len(retook) / len(done_rows) * 100:.1f}% of {len(done_rows):,} tests taken"),
            ("Retakes", f"{int(retook['Retakes'].sum()):,}", f"by {retook['Email'].nunique():,} people"),
            ("Passed on a Retake", f"{int((first_fail & retook['Passed'].astype(bool)).sum()):,}",
             f"of {int(first_fail.sum()):,} who failed the first try" + (f" (pass mark {mark}%)" if mark else "")),
            ("Still Failed", f"{int((~retook['Passed'].astype(bool)).sum()):,}", "after retaking"),
            ("Average Gain", f"{(retook['Best Score %'] - retook['Score %']).mean():+.1f} pts"
             if not retook.empty else "—", "best score − first try"),
        ])
        if retook.empty:
            st.success("Nobody retook a test in this range.")
            return
        g = retook.groupby(["Name", "Location"])
        per = pd.DataFrame({
            "Tests Retaken": g.size(),
            "Retakes": g["Retakes"].sum().astype(int),
            "First Try %": g["Score %"].mean().round(1),
            "Best Score %": g["Best Score %"].mean().round(1),
            "Passed on Retake": (first_fail & retook["Passed"].astype(bool)).groupby(
                [retook["Name"], retook["Location"]]).sum().astype(int),
            "Still Failed": (~retook["Passed"].astype(bool)).groupby(
                [retook["Name"], retook["Location"]]).sum().astype(int),
        })
        per["Tests Taken"] = done_rows.groupby(["Name", "Location"]).size().reindex(per.index)
        per = per.reset_index().sort_values(["Tests Retaken", "Retakes"], ascending=False)
        with st.container(border=True):
            st.caption("Each person who retook a test in the range. **First Try** is the score that "
                       "counts on the score cards and rankings; **Best Score** is their best after "
                       "retaking.")
            grid.filterable_table(per, pinned_columns=("Name",), height=380)
        topic = answers.groupby("Day")["Tab"].first() if not answers.empty else pd.Series(dtype=str)
        detail = retook.assign(Topic=retook["Day"].map(topic),
                               Result=retook["Passed"].astype(bool).map({True: "Passed", False: "Failed"}))
        detail = detail.sort_values("Day", ascending=False)
        detail["Day"] = pd.to_datetime(detail["Day"]).dt.strftime("%a %d %b")
        with st.container(border=True):
            st.caption("Every retaken test, latest first.")
            grid.filterable_table(
                detail[["Day", "Topic", "Name", "Location", "Score %", "Best Score %", "Retakes", "Result"]]
                .rename(columns={"Score %": "First Try %"}),
                pinned_columns=("Day",), total=False, height=420)

    else:
        people = summary(grid_rows, ["Name", "Location"])
        lowest = grid_rows[grid_rows["Answered"]].groupby(["Name", "Location"])["Score %"].min()
        last = grid_rows[grid_rows["Answered"]].groupby(["Name", "Location"])["Day"].max()
        people["Lowest Score %"] = lowest
        people["Last Answered"] = last
        people = people.drop(columns=["Team"]).reset_index()
        with st.container(border=True):
            top = people.sort_values(["Response Rate %", "Average Score %"]).tail(30)
            fig = go.Figure()
            fig.add_bar(y=top["Name"] + " — " + top["Location"], x=top["Response Rate %"],
                        orientation="h", name="Response rate",
                        marker=dict(color=theme.CATEGORICAL[0], cornerradius=4))
            fig.add_bar(y=top["Name"] + " — " + top["Location"], x=top["Average Score %"],
                        orientation="h", name="Average score",
                        marker=dict(color=theme.CATEGORICAL[1], cornerradius=4))
            theme.apply_layout(fig, show_legend=True)
            fig.update_layout(title="Respondents — Response Rate and Average Score",
                              barmode="group", hovermode="closest",
                              height=max(420, 34 * len(top) + 100))
            fig.update_xaxes(range=[0, 105], ticksuffix="%")
            theme.show(fig)
        with st.container(border=True):
            st.caption("Each person on the team list over the range: how many questionnaires "
                       "they answered, how fully, how well, and when they last answered.")
            grid.filterable_table(people.sort_values(["Response Rate %", "Average Score %"],
                                                     ascending=False),
                                  pinned_columns=("Name",), height=480)
        strangers = answers[~answers["On List"]] if not answers.empty else answers
        if not strangers.empty:
            st.caption(f"{strangers['Email'].nunique()} people answered but are not on the "
                       "team list: " + ", ".join(sorted(strangers["Email"].unique()))
                       + ". Add them in the Training module to track them.")


def _kpis_row(items: list[tuple[str, str, str | None]]) -> None:
    for col, (label, value, note) in zip(st.columns(len(items)), items):
        with col.container(border=True):
            st.metric(label, value, note, delta_color="off")


def _card(title: str, row: pd.Series, items: list[tuple[str, str, str | None]]) -> None:
    """One score card: the cumulative score, the measures, then each
    measure's own score."""
    with st.container(border=True):
        badge = "—" if pd.isna(row["Score"]) else f"{row['Score']:.0f}/100"
        st.markdown(f"**{title}** &nbsp; · &nbsp; Cumulative score **{badge}**")
        for start in range(0, len(items), 4):
            for col, (label, value, note) in zip(st.columns(4), items[start:start + 4]):
                col.metric(label, value, note, delta_color="off")
        parts = [f"{name.replace(' Score', '')} **{row[name]:.0f}**"
                 for name in scorecards.SCORE_COLUMNS if name in row and pd.notna(row[name])]
        st.caption("Scores out of 100 — " + " · ".join(parts))


def _money(v) -> str:
    return "—" if pd.isna(v) else f"KES {v:,.0f}"


def _pct(v) -> str:
    return "—" if pd.isna(v) else f"{v:.1f}%"


SCORE_COLORS = dict(zip(scorecards.SCORE_COLUMNS,
                        [theme.CATEGORICAL[i] for i in (0, 2, 1, 3, 4, 6, 5, 7)]
                        + [theme.OTHER]))


def _cumulative_chart(table: pd.DataFrame, name: str, title: str) -> None:
    """The cumulative score card: each bar is the cumulative score, split
    into what each measure adds to it."""
    ranked = table.dropna(subset=["Score"]).sort_values("Score").tail(30)
    if ranked.empty:
        return
    columns = [c for c in scorecards.SCORE_COLUMNS if c in ranked]
    n = len(columns)
    fig = go.Figure()
    for column in columns:
        part = ranked[column].fillna(0) / ranked[columns].notna().sum(axis=1)
        fig.add_bar(y=ranked[name], x=part, orientation="h",
                    name=column.replace(" Score", ""),
                    marker=dict(color=SCORE_COLORS[column],
                                line=dict(color=theme.CHART_SURFACE, width=1)),
                    customdata=ranked[[column]],
                    hovertemplate=(f"<b>%{{y}}</b><br>{column}: <b>%{{customdata[0]:.0f}}</b>/100"
                                   "<extra></extra>"))
    for label, score in zip(ranked[name], ranked["Score"]):
        fig.add_annotation(x=score, y=label, text=f"<b>{score:.0f}</b>", showarrow=False,
                           xanchor="left", xshift=6, font=dict(color=theme.TEXT_PRIMARY, size=11))
    theme.apply_layout(fig, show_legend=True)
    fig.update_layout(title=title, barmode="stack", hovermode="closest",
                      legend_traceorder="normal", height=max(400, 28 * len(ranked) + 110))
    fig.update_xaxes(range=[0, 108], showgrid=True, gridcolor=theme.GRIDLINE)
    with st.container(border=True):
        theme.show(fig)
        st.caption(f"Each bar is the cumulative score (the average of the {n} measure scores); "
                   "the coloured parts show how much each measure adds to it.")


def _response_times(start_date: date, end_date: date) -> pd.DataFrame | None:
    """Average first response to WhatsApp chats per shop (WhatsApp Monitor)."""
    try:
        chats = db.run_query(queries.WA_INTERACTIONS,
                             {"start_date": start_date, "end_date": end_date})
    except Exception:  # the dashboard user cannot read the monitor's tables
        return None
    if chats.empty:
        return None
    chats = chats.assign(Minutes=pd.to_numeric(chats["First Response (min)"], errors="coerce"))
    g = chats.dropna(subset=["Minutes"]).groupby("Branch")["Minutes"]
    return pd.DataFrame({"Response Time (min)": g.mean().round(1), "Chats": g.size()})


def _training_scores(df: pd.DataFrame, start_date: date, end_date: date):
    """Sales training per shop and per attendant (matched to the team list
    by name at their shop) over the closed questionnaires in the range."""
    try:
        data = training.load()
    except training.TrainingUnavailable as exc:
        return None, None, f"Sales training is left out: {exc}", {}
    days = [d for d in data["days"] if start_date <= d <= end_date and d < date.today()]
    if not days:
        return None, None, ("No daily training questionnaire closed in this range, so Sales "                            "Training is not scored."), {}
    rows = training.due(data, days)
    score = lambda v: v.fillna(0).mean() * 1.0
    shop = rows.groupby("Location")["Score %"].apply(score)
    by_email = rows.groupby("Email")["Score %"].apply(score)
    pairs = df.loc[df["Served By"] != scorecards.NOT_RECORDED, ["Served By", "Location"]].drop_duplicates()
    emails = [training.match_person(p, loc, data["roster"])
              for p, loc in zip(pairs["Served By"], pairs["Location"])]
    person = pd.Series([by_email.get(e) if e else None for e in emails],
                       index=pd.MultiIndex.from_frame(pairs), dtype=float)
    # The average score on the questionnaires answered (missed ones left out),
    # shown beside the training score on the score cards.
    answered = rows[rows["Answered"]]
    avg_email = answered.groupby("Email")["Score %"].mean()
    averages = {"person": pd.Series([avg_email.get(e) if e else None for e in emails],
                                    index=person.index, dtype=float),
                "shop": answered.groupby("Location")["Score %"].mean()}
    unmatched = int(pd.isna(person).sum())
    note = (f"Sales Training covers {len(days)} questionnaire(s). {unmatched} attendant(s)/BA(s) "
            "could not be matched to the training team list by name and are scored without it."
            if unmatched else None)
    return shop, person, note, averages


def _day_targets(start_date: date, end_date: date) -> pd.DataFrame:
    """Each shop's daily target for every day of the range."""
    rows = db.run_query(queries.SALES_TARGET_ROWS, {"start_date": start_date, "end_date": end_date})
    return targets.daily_targets(start_date, end_date, rows)


def _scorecard_inputs(start_date: date, end_date: date) -> dict | None:
    """Everything the score cards are built from, for the section and the
    report export alike. None when there were no sales."""
    from concurrent.futures import ThreadPoolExecutor

    # The same number of days just before, for retention: 8-14 Oct is set
    # against 1-7 Oct, October 1-11 against 20-30 September.
    days = (end_date - start_date).days + 1
    prev_end = start_date - timedelta(days=1)
    prev_start = prev_end - timedelta(days=days - 1)

    def quietly(load):
        try:
            load()
        except Exception:   # the section reports the sheet's own error below
            pass

    # Both periods' orders, the two Google Sheets and the targets at once:
    # each is cached, so the calls below pick up what these fetched.
    with ThreadPoolExecutor(max_workers=5) as pool:
        orders_f = pool.submit(db.run_query, queries.SCORECARD_ORDERS,
                               {"start_date": start_date, "end_date": end_date})
        prev_f = pool.submit(db.run_query, queries.SCORECARD_ORDERS,
                             {"start_date": prev_start, "end_date": prev_end})
        pool.submit(quietly, feedback.load)
        pool.submit(quietly, training.load)
        pool.submit(quietly, lambda: _day_targets(start_date, end_date))
        orders, prev_orders = orders_f.result(), prev_f.result()
    if orders.empty:
        return None
    not_customers = scorecards.placeholders(orders, prev_orders)
    df = scorecards.prepare(orders, not_customers)
    previous = scorecards.prepare(prev_orders, not_customers)
    try:
        responses = feedback.load()
        feedback_note = None
    except feedback.FeedbackUnavailable as exc:
        responses, feedback_note = None, str(exc)
    df = df.join(scorecards.match_feedback(df, responses))
    day_targets = _day_targets(start_date, end_date)
    shop_training, person_training, training_note, training_avg = _training_scores(df, start_date, end_date)
    return {"df": df, "previous": previous, "day_targets": day_targets, "prev_start": prev_start,
            "prev_end": prev_end, "feedback_note": feedback_note,
            "shop_training": shop_training, "person_training": person_training,
            "training_note": training_note, "responses": responses, "training_avg": training_avg}


def _weighted_inputs(start_date: date, end_date: date) -> dict:
    """What the weighted score cards add to the score cards' own inputs —
    fetched together; anything that can't be read is left out (its measure
    then doesn't count)."""
    from concurrent.futures import ThreadPoolExecutor

    params = {"start_date": start_date, "end_date": end_date}

    def safe(fn):
        try:
            return fn()
        except Exception:
            return None

    def training_rows():
        data = training.load()
        days = [d for d in data["days"] if start_date <= d <= end_date and d < date.today()]
        return training.due(data, days) if days else None

    jobs = {
        "heads": lambda: db.run_query(queries.SHOP_HEADS),
        "roles": lambda: db.run_query(queries.STAFF_ROLES),
        "attendance": lambda: db.run_query(queries.SHOP_ATTENDANCE, params),
        "stock": lambda: db.run_query(queries.STOCK_COUNT_VARIANCE, params),
        "bag_lines": lambda: db.run_query(queries.SCORECARD_BAG_LINES, params),
        "chats": lambda: db.run_query(queries.WA_INTERACTIONS, params),
        "footfall": lambda: footfall.daily(start_date, end_date)[0],
        "training_rows": training_rows,
        "responses": feedback.load,
        "new_families": lambda: set(runway.runway_families()["Product"]),
    }
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {k: pool.submit(safe, f) for k, f in jobs.items()}
        return {k: f.result() for k, f in futures.items()}


def _n(v, digits: int = 0) -> str:
    """A count or number for the hover notes, '—' when unknown."""
    return "—" if v is None or pd.isna(v) else f"{v:,.{digits}f}"


def _gap(have, want, money: bool = True) -> str:
    if pd.isna(have) or pd.isna(want):
        return "—"
    d = have - want
    text = _money(abs(d)) if money else _n(abs(d))
    return f"{text} {'ahead of' if d >= 0 else 'short of'} target"


def _manager_help(r: pd.Series) -> dict[str, list[str]]:
    """Hover notes for a shop manager's card: the figures behind each KPI."""
    days = _n(r.get("Days Traded"))
    return {
        "Shop Target": [f"Target: {_money(r['Target'])} — the shop's daily targets for the {days} days it traded",
                        f"Achieved: {_money(r['Revenue'])} ({_pct(r['Target %'])})",
                        f"Gap: {_gap(r['Revenue'], r['Target'])}"],
        "Basket Value": [f"Average sale: {_money(r['Basket Value'])} over {_n(r['Orders'])} sales",
                         f"Benchmark: KES {scorecards.BASKET_TARGET:,} ({_pct(r['Basket Value %'])} of it)"],
        "Walk-in Conversion": [f"Walk-ins counted: {_n(r.get('Walk-ins Counted'))} over {_n(r.get('Days Counted'))} counted days",
                               f"Walk-ins who bought: {_n(r.get('Walk-ins Bought'))}",
                               f"Conversion: {_pct(r['Walk-in Conversion %'])} (bought ÷ counted)"],
        "WhatsApp Conversion": [f"Chats logged: {_n(r.get('WhatsApp Chats'))}",
                                f"Converted to a sale: {_n(r.get('WhatsApp Converted'))} ({_pct(r['WhatsApp Conversion %'])})",
                                "Scored against the best shop's rate (best = 100)"],
        "Response Time": [f"Average first reply: {_n(r.get('Response Time (min)'), 1)} min over {_n(r.get('Chats'))} chats",
                          f"Target: {scorecards.RESPONSE_TARGET_MIN} min or quicker scores 100; twice as slow scores 50"],
        "Customer Feedback": [f"Forms received: {_n(r['Feedback'])} for {_n(r['Orders'])} sales ({_pct(r['Feedback %'])})",
                              f"Target: {scorecards.FEEDBACK_TARGET}% of sales"],
        "Training Plan": [f"Team on the list: {_n(r.get('Training Team'))}",
                          f"Answers due: {_n(r.get('Training Due'))} · answered: {_n(r.get('Training Answered'))}",
                          f"Completion: {_pct(r['Training Completion %'])}",
                          f"Team's average score: {_pct(r.get('Training Avg Score %'))} on the questionnaires answered"],
        "Stock Accuracy": [f"Stock counts submitted: {_n(r.get('Stock Counts'))}",
                           f"Items counted: {_n(r.get('Stock Counted Qty'))} · off by: {_n(r.get('Stock Difference'))}",
                           f"Variance: {_pct(r.get('Stock Variance %'))} · accuracy "
                           f"{_pct(100 - r['Stock Variance %'] if pd.notna(r.get('Stock Variance %')) else None)}"],
    }


def _attendant_help(r: pd.Series) -> dict[str, list[str]]:
    """Hover notes for an attendant's card: the figures behind each KPI."""
    days = _n(r.get("Days Worked"))
    return {
        "Personal Target": [f"Target: {_money(r['Target'])} — their share of the shop's daily target on the {days} days they were on the floor",
                            f"Shops worked: {r.get('Shops Worked') or '—'}",
                            f"Achieved: {_money(r['Revenue'])} ({_pct(r['Target %'])}) from {_n(r['Orders'])} sales",
                            f"Gap: {_gap(r['Revenue'], r['Target'])}",
                            f"Shop's sales split equally among the floor team: {_money(r.get('Shop Share'))}"],
        "Bulk Orders": [f"Bulk sales: {_money(r['Bulk Sales'])} from {_n(r.get('Bulk Orders'))} orders "
                        f"(5+ bags, or a corporate customer)",
                        f"Expected: {_money(r['Target'] * weighted_scores.BULK_SHARE / 100 if pd.notna(r['Target']) else None)} "
                        f"— {weighted_scores.BULK_SHARE:.0f}% of their target",
                        f"Achieved: {_pct(r['Bulk % of Target'])} of their target"],
        "Basket Value": [f"Average sale: {_money(r['Basket Value'])} over {_n(r['Orders'])} sales",
                         f"Benchmark: KES {scorecards.BASKET_TARGET:,} ({_pct(r['Basket Value %'])} of it)"],
        "New Products": [f"Bags sold: {_n(r.get('Bags Sold'))} · new styles (added after Lafemme): {_n(r.get('New Bags Sold'))}",
                         f"Share: {_pct(r['New Products %'])} — scored against the best attendant's share"],
        "Customer Target": [f"Expected customers: {_n(r['Expected Customers'])} = target {_money(r['Target'])} ÷ "
                            f"shop's average spend {_money(r['Shop Avg Spend'])}",
                            f"Served: {_n(r['Customers Served'])} ({_pct(r['Customer Target %'])})",
                            f"Gap: {_gap(r['Customers Served'], r['Expected Customers'], money=False).replace('target', 'expected')}"],
        "Respond Fast": [("Designated WhatsApp responder — every chat at the shop on the days they "
                          f"were at work: {_n(r.get('Online Days'))} days")
                         if r.get("Designated Responder") else
                         f"Online days on record: {_n(r.get('Online Days'))}",
                         f"Chats on those days: {_n(r.get('Online Chats'))} · answered within 3 min: {_n(r.get('Fast Replies'))}",
                         f"Share: {_pct(r['Answered in 3 min %'])}"],
        "WhatsApp Conversion": [f"Shop's chats on the days they were at work: {_n(r.get('WhatsApp Chats'))}",
                                f"Converted to a sale: {_n(r.get('WhatsApp Converted'))} ({_pct(r.get('WhatsApp Conversion %'))})",
                                "Scored against the best shop's rate (best = 100), the website left out"],
        "Customer Service": [f"Forms with a staff rating: {_n(r.get('Rated Forms'))}",
                             f"Average rating: {_n(r['Service Rating'], 2)} out of 5"],
        "Customer Feedback": [f"Forms credited to their sales: {_n(r['Feedback'])} of {_n(r['Orders'])} sales ({_pct(r['Feedback %'])})",
                              "Matched by phone, else first name at the shop within 3 days, else a form sent within 30 min of a sale",
                              f"Target: {scorecards.FEEDBACK_TARGET}% of sales"],
        "Customer Capture": [f"Sales with the customer's own details: {_n(r.get('Captured Sales'))} of {_n(r['Orders'])} ({_pct(r['Captured %'])})",
                             "Shop, attendant and shared numbers don't count"],
        "Training": [f"Training score: {_pct(r['Training %'])} — every questionnaire due at its score, a missed one at 0",
                     f"Average score: {_pct(r.get('Training Avg Score %'))} — on the questionnaires they answered"],
        "Punctuality": [f"Days clocked in: {_n(r.get('Days Marked'))} · late: {_n(r.get('Days Late'))}",
                        "A day without a clock-in is a day they weren't working, so it doesn't count",
                        f"Score: {_pct(r['Attendance %'])} (on time 1, late ½)"],
        "Attendance": [(f"Rostered days in the Attendance app: {_n(r.get('Days Marked'))} · in: "
                        f"{_n(r.get('Days Present'))} (late {_n(r.get('Days Late'))}) · absent: "
                        f"{_n(r.get('Days Absent'))}"),
                       (f"Score: {_pct(r['Attendance %'])} (on time 1, late ½, absent 0) · counted from "
                        f"{weighted_scores.ATTENDANCE_SINCE:%d %b %Y}; today once clocked in")],
    }


def _weighted_card(title: str, row: pd.Series, measures: list[tuple],
                   values: dict[str, tuple[str, str | None]],
                   notes: dict[str, list[str]] | None = None) -> None:
    """A weighted score card: the score, then each measure's value, its
    score and the points it adds. A measure that didn't apply shows so, and
    its weight is shared across the others (the label shows each one's
    weight before → after)."""
    with st.container(border=True):
        badge = "—" if pd.isna(row["Weighted Score"]) else f"{row['Weighted Score']:.0f}/100"
        out = [f"{name} ({weight}%)" for name, weight, _ in measures
               if pd.isna(row.get(f"{name} Score"))]
        shared = (f"{', '.join(out)} didn't apply — {'its' if len(out) == 1 else 'their'} weight "
                  "is shared across the others" if out else "every measure applied")
        st.markdown(f"**{title}** &nbsp; · &nbsp; Weighted score **{badge}** &nbsp; "
                    f"<span style='opacity:.65'>({shared})</span>", unsafe_allow_html=True)
        for start in range(0, len(measures), 4):
            for col, (name, weight, _) in zip(st.columns(4), measures[start:start + 4]):
                value, note = values.get(name, ("—", None))
                score = row.get(f"{name} Score")
                now = row.get(f"{name} Weight")
                if pd.isna(score):
                    label, tail = f"{name} · {weight}% → 0%", "not applicable · weight shared out"
                else:
                    label = (f"{name} · {weight}%" if abs(now - weight) < 0.05
                             else f"{name} · {weight}% → {now:.1f}%")
                    tail = f"score {score:.0f} · {row[f'{name} Points']:.1f} of {now:.1f} pts"
                how = next(h for m, _, h in measures if m == name)
                lines = (notes or {}).get(name, []) + [
                    f"Scored as: {how}",
                    "Not applicable this period — its weight is shared across the others"
                    if pd.isna(score) else
                    f"Score {score:.0f} × weight {now:.1f}% = {row[f'{name} Points']:.1f} points",
                ]
                col.metric(label, value, f"{note} · {tail}" if note else tail, delta_color="off",
                           help="\n\n".join(lines))


def _overall_card(table: pd.DataFrame, name: str, measures: list[tuple], who: str) -> None:
    """One card for everyone shown: their average weighted score and each
    KPI's average score, with the best and lowest beside it."""
    scored = table.dropna(subset=["Weighted Score"])
    if scored.empty:
        return
    top = scored.loc[scored["Weighted Score"].idxmax()]
    low = scored.loc[scored["Weighted Score"].idxmin()]
    with st.container(border=True):
        st.markdown(
            f"**📊 Overall — {len(scored)} {who}** &nbsp; · &nbsp; Average weighted score "
            f"**{scored['Weighted Score'].mean():.0f}/100** &nbsp; <span style='opacity:.65'>"
            f"(best {top[name]} {top['Weighted Score']:.0f} · lowest {low[name]} "
            f"{low['Weighted Score']:.0f})</span>", unsafe_allow_html=True)
        for start in range(0, len(measures), 4):
            for col, (measure, weight, how) in zip(st.columns(4), measures[start:start + 4]):
                s = scored[f"{measure} Score"].dropna()
                if s.empty:
                    col.metric(f"{measure} · {weight}%", "—", f"didn't apply to any of the {who}",
                               delta_color="off")
                    continue
                best = scored.loc[s.idxmax(), name]
                worst = scored.loc[s.idxmin(), name]
                col.metric(f"{measure} · {weight}%", f"{s.mean():.0f} / 100",
                           f"average of {len(s)} · range {s.min():.0f}–{s.max():.0f}", delta_color="off",
                           help="\n\n".join([
                               f"Average score: {s.mean():.1f} across the {len(s)} {who} it applied to",
                               f"Best: {best} ({s.max():.0f}) · lowest: {worst} ({s.min():.0f})",
                               f"Scored as: {how}"]))


def _weighted_chart(table: pd.DataFrame, name: str, measures: list[tuple], title: str) -> None:
    """Each bar is the weighted score, split into what each measure adds."""
    ranked = table.dropna(subset=["Weighted Score"]).sort_values("Weighted Score").tail(30)
    if ranked.empty:
        return
    fig = go.Figure()
    colours = theme.CATEGORICAL + [theme.OTHER, theme.STATUS["warning"], theme.STATUS["serious"]]
    for i, (measure, weight, _) in enumerate(measures):
        # Points are already out of each person's adjusted weights, so they
        # stack up to the weighted score.
        part = ranked[f"{measure} Points"].fillna(0)
        fig.add_bar(y=ranked[name], x=part, orientation="h", name=f"{measure} ({weight}%)",
                    marker=dict(color=colours[i % len(colours)], line=dict(color=theme.CHART_SURFACE, width=1)),
                    customdata=ranked[[f"{measure} Score", f"{measure} Weight"]],
                    hovertemplate=(f"<b>%{{y}}</b><br>{measure}: score <b>%{{customdata[0]:.0f}}</b>"
                                   " × %{customdata[1]:.1f}%<extra></extra>"))
    for label, score in zip(ranked[name], ranked["Weighted Score"]):
        fig.add_annotation(x=score, y=label, text=f"<b>{score:.0f}</b>", showarrow=False,
                           xanchor="left", xshift=6, font=dict(color=theme.TEXT_PRIMARY, size=11))
    theme.apply_layout(fig, show_legend=True)
    fig.update_layout(title=title, barmode="stack", hovermode="closest", legend_traceorder="normal",
                      height=max(400, 28 * len(ranked) + 130))
    fig.update_xaxes(range=[0, 108], showgrid=True, gridcolor=theme.GRIDLINE)
    with st.container(border=True):
        theme.show(fig)


def _weights_note(measures: list[tuple]) -> None:
    with st.expander("How the weighted score is worked out"):
        st.markdown(
            "Each measure is scored out of 100 and carries its weight. A measure that doesn't "
            "apply to someone in the period — Respond Fast for the Hilton and Ktda attendants "
            "who aren't the one on WhatsApp, no stock count, no training due, no attendance "
            "marked — gives its weight to the others **in proportion to their weights**: with "
            "Respond Fast's 10% out, Personal Target's 30% becomes 30 ÷ 90 = 33.3%. Each card "
            "shows the weights before → after, the points are out of the adjusted weights, and "
            "they add up to the weighted score — so nobody is marked down for work that wasn't "
            "theirs. On days one person prints at the desk "
            "and the rest are on the floor, only those who served customers share the day's "
            "target. **Respond Fast** counts only on the days the person held the *online* "
            "role; the role tags keep the current day's role, so past days are known only from "
            "the day each tag was set. A shop's designated WhatsApp responder ("
            + ", ".join(f"{p} at {s}" for s, p in weighted_scores.DESIGNATED_RESPONDERS.items())
            + ") holds it every day they are at work. **Attendance** comes from the Attendance "
            "app, where the shop manager clocks the team in and out: each rostered day on time "
            "scores 1, late ½, absent 0; leave and days off don't count. Brand ambassadors "
            "don't work every day, so only the days they were clocked in count for them.")
        grid.filterable_table(weighted_scores.measure_table(measures), total=False, height=330)


def _manager_view(inputs: dict, w: dict, location: str, start_date: date, end_date: date) -> None:
    shops = scorecards.shop_cards(inputs["df"], inputs["previous"], inputs["day_targets"],
                                  inputs["shop_training"], _response_times(start_date, end_date),
                                  inputs["responses"])
    heads = w["heads"] if w["heads"] is not None else pd.DataFrame(columns=["Shop", "Head"])
    cards = weighted_scores.manager_cards(shops, heads, w["footfall"], w["chats"],
                                          w["training_rows"], w["stock"])
    shop_avg = inputs.get("training_avg", {}).get("shop")
    cards["Training Avg Score %"] = (cards["Location"].map(shop_avg).round(1)
                                     if shop_avg is not None else float("nan"))
    shown = cards if location == "All Locations" else cards[cards["Location"] == location]
    measures = weighted_scores.MANAGER_MEASURES
    _weights_note(measures)
    shown = shown.assign(Name=shown["Location"] + " — " + shown["Head"])
    _overall_card(shown, "Name", measures, "shops")
    _weighted_chart(shown, "Name", measures, "Weighted Score Card — Shop Managers")
    basket = f"KES {scorecards.BASKET_TARGET:,}"
    for _, r in shown.iterrows():
        _weighted_card(f"{r['Location']} — {r['Head']} (head)", r, measures, notes=_manager_help(r), values={
            "Shop Target": (_money(r["Revenue"]), f"{_pct(r['Target %'])} of {_money(r['Target'])}"),
            "Basket Value": (_money(r["Basket Value"]), f"target {basket}"),
            "Walk-in Conversion": (_pct(r["Walk-in Conversion %"]), "walk-ins who bought"),
            "WhatsApp Conversion": (_pct(r["WhatsApp Conversion %"]),
                                    f"{r['WhatsApp Chats']:,.0f} chats" if pd.notna(r["WhatsApp Chats"]) else None),
            "Response Time": ("—" if pd.isna(r.get("Response Time (min)")) else f"{r['Response Time (min)']:.1f} min",
                              f"target {scorecards.RESPONSE_TARGET_MIN} min"),
            "Customer Feedback": (_pct(r["Feedback %"]), f"target {scorecards.FEEDBACK_TARGET}%"),
            "Training Plan": (_pct(r["Training Completion %"]),
                              f"answers due, answered · avg score {_pct(r.get('Training Avg Score %'))}"),
            "Stock Accuracy": ("—" if pd.isna(r["Stock Variance %"]) else f"{r['Stock Variance %']:.2f}% variance",
                               f"{r['Stock Counts']:,.0f} counts" if pd.notna(r["Stock Counts"]) else None),
        })
    with st.container(border=True):
        st.caption("All shops: each measure's score and points, the weighted score first.")
        cols = (["Location", "Head", "Weighted Score", "Weight Counted %"]
                + [f"{m} Score" for m, _, _ in measures] + [f"{m} Points" for m, _, _ in measures]
                + ["Revenue", "Target", "Target %", "Basket Value", "Walk-in Conversion %",
                   "WhatsApp Chats", "WhatsApp Conversion %", "Response Time (min)", "Feedback %",
                   "Training Completion %", "Training Avg Score %", "Stock Counts", "Stock Variance %"])
        grid.filterable_table(cards[[c for c in cols if c in cards]], pinned_columns=("Location",),
                              currency_columns=("Revenue", "Target", "Basket Value"), height=460)


def _attendant_view(inputs: dict, w: dict, location: str, person: str, role: str) -> None:
    df = inputs["df"]
    people = scorecards.attendant_cards(df, inputs["previous"], inputs["day_targets"],
                                        inputs["person_training"])
    if people.empty:
        st.info("No attendants or BAs recorded in this range.")
        return
    cards = weighted_scores.attendant_cards(
        df, people, bag_lines=w["bag_lines"], new_families=w["new_families"] or set(),
        chats=w["chats"], roles=w["roles"], responses=w["responses"],
        attendance=w["attendance"])
    avg = inputs.get("training_avg", {}).get("person")
    cards["Training Avg Score %"] = ([avg.get((p, l)) for p, l in zip(cards["Attendant / BA"], cards["Location"])]
                                     if avg is not None else None)
    cards["Training Avg Score %"] = pd.to_numeric(cards["Training Avg Score %"], errors="coerce").round(1)
    cards = cards[cards["Role"] == role]
    if location != "All Locations":
        cards = cards[cards["Location"] == location]
    is_ba = role == weighted_scores.BA
    who = "brand ambassadors" if is_ba else "attendants"
    if cards.empty:
        st.info(f"No {who} served in this range"
                + ("" if location == "All Locations" else f" at {location}") + ".")
        return
    measures = weighted_scores.BA_MEASURES if is_ba else weighted_scores.ATTENDANT_MEASURES
    _weights_note(measures)
    if is_ba:
        st.caption("Brand ambassadors have their own card and are ranked among themselves. They "
                   "come in on some days only, have no login, aren't on WhatsApp duty or the "
                   "training list — so their card is built from what a BA does, with selling "
                   "weighted up (Personal Target 35%, Customer Target 20%), and Punctuality counts "
                   "only the days they clocked in. On the attendants' card the measures that never "
                   "apply to a BA would hand their weight to easy-to-max ones and lift BAs above "
                   "attendants measured on more. A BA is sent where the demand is — the Nairobi "
                   "CBD shops (Hilton, KTDA, Hazina, Starmall) and the website swap them often — so "
                   "each BA has **one card for every shop they worked**, under the shop where they "
                   "served most: each day's target share is worked out at the shop they were at that "
                   "day, then added up, and **Shops Worked** lists where they were.")
    cards = cards.assign(Name=cards["Attendant / BA"] + " — " + cards["Location"])
    chosen = cards if person == ALL_PEOPLE else cards[cards["Attendant / BA"] == person]
    if chosen.empty:
        st.info(f"{person} isn't one of the {who}; their card is in the other view.")
        return
    # The designated WhatsApp responder's card adds WhatsApp Conversion; chart and table show it too.
    responder = weighted_scores.RESPONDER_MEASURES
    shown_measures = measures + ([] if is_ba else
                                 [m for m in responder if m[0] not in {n for n, _, _ in measures}])
    if not is_ba and chosen["Designated Responder"].any():
        st.caption("**" + ", ".join(f"{p} at {s}" for s, p in weighted_scores.DESIGNATED_RESPONDERS.items())
                   + "** works the shop's WhatsApp, not the floor, so stays with the shop's attendants "
                   "and in their ranking but is scored on the WhatsApp card: Respond Fast 25%, WhatsApp "
                   "Conversion 35%, Basket Value 10%, Customer Capture 10%, Training 10%, Customer "
                   "Service 5%, Attendance 5%. Floor targets, bulk and new products aren't on it.")
    _overall_card(chosen, "Name", measures, who)
    _weighted_chart(chosen, "Name", shown_measures,
                    f"Weighted Score Card — {'Brand Ambassadors' if is_ba else 'Shop Attendants'}")
    basket = f"KES {scorecards.BASKET_TARGET:,}"
    for _, r in chosen.head(12).iterrows():
        card_measures = responder if bool(r.get("Designated Responder", False)) else measures
        _weighted_card(r["Name"] + (" · WhatsApp responder" if card_measures is responder else ""),
                       r, card_measures, notes=_attendant_help(r), values={
            "WhatsApp Conversion": (_pct(r.get("WhatsApp Conversion %")),
                                    f"{_n(r.get('WhatsApp Chats'))} chats on their days"),
            "Personal Target": (_money(r["Revenue"]),
                                f"{_pct(r['Target %'])} of {_money(r['Target'])} · {int(r['Days Worked'])} days on the floor"),
            "Bulk Orders": (_money(r["Bulk Sales"]), f"{_pct(r['Bulk % of Target'])} of own target"),
            "Basket Value": (_money(r["Basket Value"]), f"target {basket}"),
            "New Products": (_pct(r["New Products %"]), "of their bags"),
            "Customer Target": (
                f"{r['Customers Served']:,.0f} of {r['Expected Customers']:,.0f}"
                if pd.notna(r["Expected Customers"]) else f"{r['Customers Served']:,.0f}",
                f"{_pct(r['Customer Target %'])} · shop avg spend {_money(r['Shop Avg Spend'])}"),
            "Respond Fast": (_pct(r["Answered in 3 min %"]), "on online days"),
            "Customer Service": ("—" if pd.isna(r["Service Rating"]) else f"{r['Service Rating']:.2f} / 5", None),
            "Customer Feedback": (_pct(r["Feedback %"]), f"target {scorecards.FEEDBACK_TARGET}%"),
            "Customer Capture": (_pct(r["Captured %"]), "sales with customer details"),
            "Training": (_pct(r["Training %"]), f"avg score {_pct(r.get('Training Avg Score %'))}"),
            "Attendance": (_pct(r["Attendance %"]), "on the days marked"),
            "Punctuality": (_pct(r["Attendance %"]),
                            f"{_n(r.get('Days Marked'))} days clocked in · late {_n(r.get('Days Late'))}"),
        })
    if person == ALL_PEOPLE and len(cards) > 12:
        st.caption(f"The 12 best weighted scores are shown as cards; all {len(cards)} are in the "
                   "table. Pick a person at the top to see their card.")
    with st.container(border=True):
        cols = (["Role Rank", "Attendant / BA", "Location", "Shops Worked", "Weighted Score", "Weight Counted %"]
                + [f"{m} Score" for m, _, _ in shown_measures] + [f"{m} Points" for m, _, _ in shown_measures]
                + ["Target", "Revenue", "Target %", "Days Worked", "Shop Share", "Orders",
                   "Bulk Sales", "Bulk % of Target", "Basket Value", "New Products %",
                   "Shop Avg Spend", "Expected Customers", "Customers Served", "Customer Target %",
                   "Answered in 3 min %", "WhatsApp Chats", "WhatsApp Conversion %",
                   "Service Rating", "Feedback %", "Captured %", "Training %", "Training Avg Score %",
                   "Attendance %"])
        grid.filterable_table(cards[[c for c in cols if c in cards]], pinned_columns=("Attendant / BA",),
                              currency_columns=("Target", "Revenue", "Shop Share", "Bulk Sales",
                                                "Basket Value"), height=460)


def _score_cards(start_date: date, end_date: date, location: str, person: str) -> None:
    inputs = _scorecard_inputs(start_date, end_date)
    if inputs is None:
        st.info("No sales in this date range.")
        return
    df, previous, day_targets = inputs["df"], inputs["previous"], inputs["day_targets"]
    prev_start, prev_end = inputs["prev_start"], inputs["prev_end"]
    feedback_note, training_note = inputs["feedback_note"], inputs["training_note"]
    shop_training, person_training = inputs["shop_training"], inputs["person_training"]
    basket = f"KES {scorecards.BASKET_TARGET:,}"
    on_today = end_date >= date.today()

    views = ["🏪 Shop Score Cards", "👔 Shop Manager Score Cards", "🧑‍💼 Attendant Score Cards",
             "🌟 BA Score Cards"]
    view = st.segmented_control("Score cards", views, default=views[0], key="score_view",
                                label_visibility="collapsed") or views[0]
    st.caption(
        "Every measure is scored out of 100 and the **cumulative score** is their average. "
        "**Revenue** is measured day by day: a shop's target is its daily target for every "
        "day it traded, added up, and an attendant's is the shop's daily target split equally "
        "between everyone on the floor that day (100,000 with two on the floor: 50,000 each), "
        "added up over the days they worked — their score is the sales they generated against "
        f"it. **Corporate revenue** is scored against {scorecards.CORPORATE_SHARE:.0%} of the "
        f"revenue target and **basket value** against {basket} for every shop and attendant — 100 "
        f"means on target. **Feedback** is scored against {scorecards.FEEDBACK_TARGET}% of the "
        f"customers served sending a form ({scorecards.FEEDBACK_TARGET}% or more scores 100). Basket size, repeat "
        "purchase and retention have no target, so they are scored by rank: 100 is the best "
        "shop (or attendant). Customers are unique people, known by phone "
        "number. **Repeat Purchase** (shops only) is the share of the period's customers who "
        "bought on two or more different days in it. **Retention** (shops only) is the share of "
        "the previous period's "
        f"customers ({prev_start:%d %b} – {prev_end:%d %b}, the same number of days) who bought "
        "again in this one, at the same shop. **Feedback** is feedback forms ÷ sales: for a "
        "shop, every form naming it in the period; for an attendant, the forms credited to "
        "their sales — matched by the customer's phone (up to 30 days after the sale, so a "
        "late form still counts), else by first name at the same shop within 3 days, else by "
        "a form sent at the shop within 30 minutes of a sale. **Sales Training** counts every daily "
        "questionnaire due in the period at the score it got and a missed one at 0, against "
        "a target of 100%. **WhatsApp Response** (shops only) is the average first reply "
        "to WhatsApp chats logged in the WhatsApp Monitor, against "
        f"{scorecards.RESPONSE_TARGET_MIN} minutes: {scorecards.RESPONSE_TARGET_MIN} or "
        "quicker scores 100, twice as slow scores 50. Shop and attendant phone numbers typed "
        "in for customers who gave none are not counted as customers."
        + (" Today is still trading, so its target counts in full against a part-day's sales."
           if on_today else ""))
    if feedback_note:
        st.warning(f"Feedback is left out: {feedback_note}", icon="🔒")
    if training_note:
        st.caption(training_note)

    if view == "🏪 Shop Score Cards":
        shops = scorecards.shop_cards(df, previous, day_targets, shop_training,
                                      _response_times(start_date, end_date), inputs["responses"])
        shown = shops if location == "All Locations" else shops[shops["Location"] == location]
        _cumulative_chart(shown, "Location", "Cumulative Score Card — Shops")
        for _, r in shown.iterrows():
            _card(r["Location"], r, [
                ("Revenue", _money(r["Revenue"]),
                 f"{_pct(r['Target %'])} of {_money(r['Target'])} "
                 f"({int(r['Days Traded'])} days' targets)"
                 if pd.notna(r["Target %"]) else "no target"),
                ("Corporate Revenue", _money(r["Corporate Revenue"]),
                 f"{_pct(r['Corporate %'])} of {_money(r['Corporate Target'])}"
                 if pd.notna(r["Corporate Target"]) else "no target"),
                ("Basket Value", _money(r["Basket Value"]),
                 f"{_pct(r['Basket Value %'])} of {basket}"),
                ("Basket Size", f"{r['Basket Size']:.2f} bags", f"{int(r['Orders']):,} orders"),
                ("Revenue per Attendant", _money(r["Revenue per Attendant"]),
                 f"{int(r['Attendants'])} attendants/BAs"),
                ("Repeat Purchase", _pct(r["Repeat %"]),
                 f"of {r['Customers']:,.0f} customers" if pd.notna(r["Customers"]) else None),
                ("Retention", _pct(r["Retention %"]),
                 f"{r['Retained']:,.0f} of {r['Previous Customers']:,.0f} came back"
                 if pd.notna(r["Previous Customers"]) else None),
                ("Feedback", _pct(r["Feedback %"]),
                 f"{r['Feedback']:,.0f} forms · target {scorecards.FEEDBACK_TARGET}%"
                 if pd.notna(r["Feedback"]) else None),
                ("Sales Training", _pct(r["Training %"]), "target 100%"),
                ("WhatsApp Response", "—" if pd.isna(r["Response Time (min)"])
                 else f"{r['Response Time (min)']:.1f} min",
                 f"average first reply · target {scorecards.RESPONSE_TARGET_MIN} min · "
                 f"{r['Chats']:,.0f} chats" if pd.notna(r["Chats"]) else "no chats logged"),
            ])
        with st.container(border=True):
            st.caption("All shops side by side, best cumulative score first, with each measure's "
                       "score and the total at the bottom.")
            cols = (["Location", "Score"] + scorecards.SCORE_COLUMNS
                    + ["Revenue", "Target", "Target %", "Days Traded", "Corporate Revenue",
                       "Corporate Target", "Corporate %", "Orders",
                       "Basket Value", "Basket Value %", "Bags", "Basket Size", "Attendants",
                       "Revenue per Attendant", "Customers", "Repeat %", "Previous Customers",
                       "Retained", "Retention %", "Feedback", "Feedback %", "Training %",
                       "Chats", "Response Time (min)"])
            grid.filterable_table(shops[cols], pinned_columns=("Location",),
                                  currency_columns=("Revenue", "Target", "Corporate Revenue", "Corporate Target",
                                                    "Basket Value", "Revenue per Attendant"),
                                  height=460)
        return

    w = _weighted_inputs(start_date, end_date)
    if view == "👔 Shop Manager Score Cards":
        _manager_view(inputs, w, location, start_date, end_date)
    elif view == "🌟 BA Score Cards":
        _attendant_view(inputs, w, location, person, role=weighted_scores.BA)
    else:
        _attendant_view(inputs, w, location, person, role=weighted_scores.ATTENDANT)



def _headline(start: date, end: date) -> dict:
    """The page's headline tiles for any period, every location and person."""
    df = db.run_query(queries.SHOP_ATTENDANT_SESSIONS, {"start_date": start, "end_date": end})
    if df.empty:
        return {"Sales Made": 0, "POS Sessions": 0, "Attendants & BAs": 0,
                "Avg Revenue per Attendant per Day": None}
    df = df.assign(**{"Served By": _served_by(df)})
    staffed = df[(df["Served By"] != NOT_RECORDED) & (df["Brand Ambassador (BA)"] == "")]
    days = len(staffed.assign(Day=pd.to_datetime(staffed["Date"]).dt.date)
               [["Served By", "Day"]].drop_duplicates())
    return {"Sales Made": df["Sales Made"].sum(), "POS Sessions": df["Session"].nunique(),
            "Attendants & BAs": len(set(df["Served By"]) - {NOT_RECORDED}),
            "Avg Revenue per Attendant per Day": staffed["Sales Made"].sum() / days if days else None}


filters.comparison("attendants", start_date, end_date, _headline,
                   {"Sales Made": "KES", "Avg Revenue per Attendant per Day": "KES"},
                   note="All locations and people, whatever is picked below")
render_attendants(start_date, end_date)
