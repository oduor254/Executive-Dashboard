"""Weighted score cards for shop managers (heads) and shop attendants.

Each measure is scored out of 100 and carries a weight; a person's score is

    Σ (weight × score) ÷ Σ (weights of the measures that apply to them)

so a measure that doesn't apply in the period — someone never on WhatsApp
duty, a shop with no stock count, no training questionnaire closed — is left
out and the rest are re-weighted, rather than scoring zero. That is how the
varying roles are handled: at Hilton and KTDA one person prints at the desk
while the rest are on the floor, Starmall sometimes does the same, and the
shop manager plans who does what each morning. So:

  * Personal Target — the shop's daily target is split among the people who
    were on the floor that day (served at least one order); the person at
    the desk serving nobody takes no share that day.
  * Respond Fast — counted only on the days a person held the online role.
    The role tags (floor / online / admin) hold the current day's role, so
    past days are only known from the day each tag was set. A shop's
    designated responder (DESIGNATED_RESPONDERS — Liz Charo at KTDA) holds
    it every day they are at work, and is scored on RESPONDER_MEASURES
    (WhatsApp first) while ranked with the attendants.
  * Attendance — from the Attendance app (the shop manager clocks the team in
    and out), on the days each person was rostered, from ATTENDANCE_SINCE.
    Brand ambassadors count only on the days they were clocked in: a day
    without one is a day they weren't working.

Scoring: a measure with a target is scored against it (capped at 100); a
natural rate (the customer target, customers captured, chats answered within three
minutes) is scored as the rate itself; WhatsApp-lead conversion and the share
of new products — where rates differ by nature between shops and people —
are scored against the best (best = 100).
"""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from lib import scorecards, staff_numbers, taxonomy

# (measure, weight %, how it is scored)
MANAGER_MEASURES = [
    ("Shop Target", 30, "revenue against the shop's daily targets"),
    ("Basket Value", 10, f"average transaction value against KES {scorecards.BASKET_TARGET:,}"),
    ("Walk-in Conversion", 10, "walk-ins who bought ÷ walk-ins counted"),
    ("WhatsApp Conversion", 10, "WhatsApp leads converted, against the best shop"),
    ("Response Time", 7, f"average first WhatsApp reply against {scorecards.RESPONSE_TARGET_MIN} min"),
    ("Customer Feedback", 8, f"customers giving feedback against {scorecards.FEEDBACK_TARGET}%"),
    ("Training Plan", 10, "the team's answers to every training questionnaire due"),
    ("Stock Accuracy", 10, "100 − stock-count variance %"),
]
ATTENDANT_MEASURES = [
    ("Personal Target", 30, "own sales against their share of the daily targets"),
    ("Bulk Orders", 5, "bulk sales against 10% of their own target"),
    ("Basket Value", 10, f"average transaction value against KES {scorecards.BASKET_TARGET:,}"),
    ("New Products", 4, "share of their bags that are new styles, against the best attendant"),
    ("Customer Target", 15, "customers served ÷ expected (their target ÷ the shop's average spend per customer)"),
    ("Respond Fast", 10, "WhatsApp chats answered within 3 min, on their online days "
                         "(every working day for a shop's designated responder)"),
    ("Customer Service", 7, "average staff-assistance rating from their customers (of 5)"),
    ("Customer Feedback", 4, f"feedback received ÷ customers served, against {scorecards.FEEDBACK_TARGET}%"),
    ("Customer Capture", 5, "sales with the customer's own details captured in Odoo"),
    ("Training", 5, "sales training scores"),
    ("Attendance", 5, "on time on their rostered days in the Attendance app (late counts half, absent 0)"),
]
# Brand ambassadors have their own card. They sell on the floor on the days
# they come in, with no login: never on WhatsApp duty, not on the training
# list, not due in every day. On the attendants' card those measures would
# drop out and their 15% go to the rest — mostly Customer Service and
# Capture, where nearly everyone scores 100 — lifting BAs above attendants
# who are measured on more. So a BA is scored only on what a BA does, with
# selling weighted up, and ranked among BAs.
BA_MEASURES = [
    ("Personal Target", 35, "own sales against their share of the daily targets, on the days they worked"),
    ("Customer Target", 20, "customers served ÷ expected (their target ÷ the shop's average spend per customer)"),
    ("Basket Value", 10, f"average transaction value against KES {scorecards.BASKET_TARGET:,}"),
    ("Bulk Orders", 5, "bulk sales against 10% of their own target"),
    ("New Products", 5, "share of their bags that are new styles, against the best BA"),
    ("Customer Capture", 10, "sales with the customer's own details captured in Odoo"),
    ("Customer Service", 5, "average staff-assistance rating from their customers (of 5)"),
    ("Customer Feedback", 5, f"feedback received ÷ customers served, against {scorecards.FEEDBACK_TARGET}%"),
    ("Punctuality", 5, "on time on the days they clocked in (late counts half)"),
]
# A shop's designated WhatsApp responder (DESIGNATED_RESPONDERS) stays an
# attendant of the shop, ranked with the attendants, but sells only what the
# chats bring in: on the floor measures a full target share buried her. So
# her card is the WhatsApp work, plus what every attendant is measured on.
RESPONDER_MEASURES = [
    ("Respond Fast", 25, "WhatsApp chats answered within 3 min, on every day they were at work"),
    ("WhatsApp Conversion", 35, "the shop's chats on their working days turned into sales, "
                                "against the best shop (the website left out)"),
    ("Basket Value", 10, f"average transaction value against KES {scorecards.BASKET_TARGET:,}"),
    ("Customer Capture", 10, "sales with the customer's own details captured in Odoo"),
    ("Training", 10, "sales training scores"),
    ("Customer Service", 5, "average staff-assistance rating from their customers (of 5)"),
    ("Attendance", 5, "on time on their rostered days in the Attendance app (late counts half, absent 0)"),
]
ATTENDANT, BA = "Attendant", "Brand Ambassador"
NOT_A_SHOP = {"Website"}   # online store team's chats: not a shop to benchmark against

BULK_MIN_BAGS = 5        # an order of this many bags or more, or a corporate one, is bulk
BULK_SHARE = 10.0        # bulk sales are expected to be this % of a person's own target
FEEDBACK_WINDOW_DAYS = 14
FAST_REPLY_MIN = scorecards.RESPONSE_TARGET_MIN

# The person stationed on WhatsApp at a shop: every chat the shop handles is
# theirs on each day they are at work, whether or not the day's online tag
# was set. Shop as the dashboard names it → their name as the tills know it.
DESIGNATED_RESPONDERS = {"Ktda": "Elizabeth Charo"}

# Attendance comes from the Attendance app, which the shops started clocking
# in on from this day; its earlier rows mark everyone absent.
ATTENDANCE_SINCE = date(2026, 11, 2)
# The app's day statuses and what each is worth; the others (leave, off, out
# of office, unrostered) are days nobody was due in, so they don't count.
ATTENDANCE_POINTS = {"present": 1.0, "late": 0.5, "absent": 0.0}
NOT_AT_WORK = {"absent", "leave", "off", "ooo"}
BA_SUFFIX = " (BA)"   # how the tills name a brand ambassador's sales


def weighted(table: pd.DataFrame, measures: list[tuple]) -> pd.DataFrame:
    """Add each measure's weight for this person, points and the weighted score.

    A measure that doesn't apply to someone — Respond Fast for an attendant
    at Hilton or Ktda who isn't the one on WhatsApp, Attendance before it is
    marked — gives its weight to the others in proportion to theirs: with
    Respond Fast's 10% out, Personal Target's 30% becomes 30 ÷ 90 = 33.3%.
    "{measure} Weight" is that adjusted weight, the points are out of it, and
    they add up to the weighted score (out of 100)."""
    out = table.copy()
    scores = {name: out[f"{name} Score"].clip(lower=0, upper=100) for name, _, _ in measures}
    used = sum(pd.Series(np.where(scores[n].notna(), w, 0), index=out.index) for n, w, _ in measures)
    total = pd.Series(0.0, index=out.index)
    for name, weight, _ in measures:
        s = scores[name]
        share = (weight / used.where(used > 0) * 100).where(s.notna())
        points = s * share / 100
        total += points.fillna(0)
        out[f"{name} Score"] = s.round(0)
        out[f"{name} Weight"] = share.round(1)
        out[f"{name} Points"] = points.round(1)
    out["Weight Counted %"] = used
    out["Weighted Score"] = total.where(used > 0).round(0)
    return out


def _best(values: pd.Series) -> pd.Series:
    """A rate against the best of the group: best = 100."""
    top = values.max()
    return values / top * 100 if pd.notna(top) and top > 0 else values * np.nan


# ------------------------------------------------------------- managers ---

def manager_cards(shops: pd.DataFrame, heads: pd.DataFrame, footfall: pd.DataFrame | None,
                  chats: pd.DataFrame | None, training_rows: pd.DataFrame | None,
                  stock: pd.DataFrame | None) -> pd.DataFrame:
    """One row per shop and its head: the shop's measures, weighted."""
    t = shops.set_index("Location").copy()
    head_of = {staff_numbers.shop_name(s): h for s, h in zip(heads["Shop"], heads["Head"])}
    t.insert(0, "Head", [head_of.get(loc, "—") for loc in t.index])

    t["Shop Target Score"] = t["Target %"]
    t["Basket Value Score"] = t["Basket Value %"]

    if footfall is not None and not footfall.empty:
        counted = footfall[footfall["Visitors"].fillna(0) > 0]
        g = counted.groupby("Location")
        conv = g["Walk-in Orders"].sum() / g["Visitors"].sum() * 100
        t["Walk-ins Counted"] = g["Visitors"].sum().reindex(t.index)
        t["Walk-ins Bought"] = g["Walk-in Orders"].sum().reindex(t.index)
        t["Days Counted"] = g["Date"].nunique().reindex(t.index)
        t["Walk-in Conversion %"] = conv.reindex(t.index).round(1)
    else:
        t["Walk-ins Counted"] = t["Walk-ins Bought"] = t["Days Counted"] = np.nan
        t["Walk-in Conversion %"] = np.nan
    t["Walk-in Conversion Score"] = t["Walk-in Conversion %"]

    if chats is not None and not chats.empty:
        g = chats.groupby("Branch")
        rate = g["Converted"].mean() * 100
        t["WhatsApp Chats"] = g.size().reindex(t.index)
        t["WhatsApp Converted"] = g["Converted"].sum().reindex(t.index)
        t["WhatsApp Conversion %"] = rate.reindex(t.index).round(1)
    else:
        t["WhatsApp Chats"] = t["WhatsApp Converted"] = np.nan
        t["WhatsApp Conversion %"] = np.nan
    t["WhatsApp Conversion Score"] = _best(t["WhatsApp Conversion %"])

    t["Response Time Score"] = t.get("Response vs Target %", np.nan)
    t["Customer Feedback Score"] = t["Feedback of Target %"]

    if training_rows is not None and not training_rows.empty:
        tg = training_rows.groupby("Location")
        t["Training Due"] = tg.size().reindex(t.index)
        t["Training Answered"] = tg["Answered"].sum().reindex(t.index)
        t["Training Team"] = tg["Email"].nunique().reindex(t.index)
        t["Training Completion %"] = (tg["Answered"].mean() * 100).reindex(t.index).round(1)
    else:
        t["Training Due"] = t["Training Answered"] = t["Training Team"] = np.nan
        t["Training Completion %"] = np.nan
    t["Training Plan Score"] = t["Training Completion %"]

    if stock is not None and not stock.empty:
        s = stock.assign(Location=stock["Shop"].map(staff_numbers.shop_name)).groupby("Location").sum(numeric_only=True)
        variance = s["Abs Difference"] / s["System Qty"].where(s["System Qty"] > 0) * 100
        t["Stock Counts"] = s["Counts"].reindex(t.index)
        t["Stock Counted Qty"] = s["System Qty"].reindex(t.index)
        t["Stock Difference"] = s["Abs Difference"].reindex(t.index)
        t["Stock Variance %"] = variance.reindex(t.index).round(2)
    else:
        t["Stock Counts"] = t["Stock Counted Qty"] = t["Stock Difference"] = np.nan
        t["Stock Variance %"] = np.nan
    t["Stock Accuracy Score"] = 100 - t["Stock Variance %"]

    t = weighted(t, MANAGER_MEASURES)
    return t.reset_index().rename(columns={"index": "Location"}).sort_values("Weighted Score", ascending=False)


# ----------------------------------------------------------- attendants ---

def _roles_by_day(roles: pd.DataFrame | None) -> pd.DataFrame:
    if roles is None or roles.empty:
        return pd.DataFrame(columns=["Person", "Role", "Date"])
    r = roles.copy()
    r["Date"] = pd.to_datetime(r["Date"]).dt.date
    return r


def _key(name) -> str:
    return " ".join(str(name).lower().split())


def attendance_days(attendance: pd.DataFrame | None, cards: pd.Index,
                    today: date | None = None) -> pd.DataFrame:
    """The Attendance app's days for the people on the cards, keyed to the
    card each belongs to: columns Attendant / BA, Location, Date, Status.

    Matched on the name and shop: the login's name, or for someone without
    a login (a BA) their name with " (BA)" as the tills show it. A name with
    one card is matched whatever shop they clocked in at. Today counts only
    once they have clocked in — until then the app shows them absent."""
    cols = ["Attendant / BA", "Location", "Date", "Status"]
    if attendance is None or attendance.empty:
        return pd.DataFrame(columns=cols)
    today = today or date.today()
    a = attendance.copy()
    a["Date"] = pd.to_datetime(a["Date"]).dt.date
    a["Status"] = a["Status"].fillna("").str.lower()
    a = a[(a["Date"] >= ATTENDANCE_SINCE) & (a["Date"] <= today)]
    a = a[(a["Date"] < today) | a["First In"].notna()]
    a["Location"] = a["Shop"].map(staff_numbers.shop_name)

    by_place = {(_key(p), loc): (p, loc) for p, loc in cards}
    names: dict[str, list] = {}
    for p, loc in cards:
        names.setdefault(_key(p), []).append((p, loc))

    def card(row):
        tries = [row["Person"]]
        if row["Is BA"] or not row["Has Login"]:
            tries = [f"{row['Employee']}{BA_SUFFIX}", row["Employee"]]
        for name in tries:
            hit = by_place.get((_key(name), row["Location"]))
            if hit:
                return hit
        for name in tries:
            if len(names.get(_key(name), [])) == 1:
                return names[_key(name)][0]
        return None

    a["Card"] = [card(r) for _, r in a.iterrows()]
    a = a.dropna(subset=["Card"])
    if a.empty:
        return pd.DataFrame(columns=cols)
    a["Attendant / BA"] = a["Card"].str[0]
    a["Location"] = a["Card"].str[1]
    return a[cols].drop_duplicates(["Attendant / BA", "Location", "Date"])


def attendant_cards(df: pd.DataFrame, people: pd.DataFrame, *, bag_lines: pd.DataFrame | None,
                    new_families: set[str], chats: pd.DataFrame | None,
                    roles: pd.DataFrame | None, responses: pd.DataFrame | None,
                    attendance: pd.DataFrame | None) -> pd.DataFrame:
    """One row per attendant/BA per shop: the attendant measures, weighted.

    `df` is the score cards' orders (scorecards.prepare) and `people` the
    rows from scorecards.attendant_cards (target, basket, feedback, training).
    """
    keys = ["Attendant / BA", "Location"]
    t = people.set_index(keys).copy()
    # Everyone has one card: a BA's or a transferred attendant's sales at every shop go on it.
    served = scorecards.on_card_shop(df, scorecards.card_shops(df))
    served = served[served["Served By"] != scorecards.NOT_RECORDED].rename(columns={"Served By": "Attendant / BA"})
    g = served.groupby(keys)

    t["Personal Target Score"] = t["Target %"]

    bulk = served[(served["Bags"] >= BULK_MIN_BAGS) | served["Corporate"]]
    t["Bulk Sales"] = bulk.groupby(keys)["Revenue"].sum().reindex(t.index).fillna(0).round(0)
    t["Bulk Orders"] = bulk.groupby(keys)["Order ID"].nunique().reindex(t.index).fillna(0).astype(int)
    t["Bulk % of Target"] = (t["Bulk Sales"] / t["Target"].where(t["Target"] > 0) * 100).round(1)
    t["Bulk Orders Score"] = t["Bulk % of Target"] / BULK_SHARE * 100

    t["Basket Value Score"] = t["Basket Value %"]

    if bag_lines is not None and not bag_lines.empty:
        lines = bag_lines.merge(served[["Order ID"] + keys], on="Order ID")
        lines["New"] = lines["Product"].map(taxonomy.group_of).isin(new_families)
        lg = lines.groupby(keys)
        share = (lines[lines["New"]].groupby(keys)["Qty"].sum() / lg["Qty"].sum() * 100)
        t["Bags Sold"] = lg["Qty"].sum().reindex(t.index).fillna(0)
        t["New Bags Sold"] = lines[lines["New"]].groupby(keys)["Qty"].sum().reindex(t.index).fillna(0)
        t["New Products %"] = share.reindex(t.index).fillna(0).where(t["Bags Sold"] > 0).round(1)
    else:
        t["Bags Sold"] = t["New Bags Sold"] = np.nan
        t["New Products %"] = np.nan
    t["New Products Score"] = _best(t["New Products %"])

    # Customer target: the customers their share of the target needs at the
    # shop's average spend per customer (100,000 a day at 4,000 is 25
    # customers; two on the floor, 12.5 each). Their target is already the
    # sum of their daily shares, so expected = target ÷ the shop's average
    # spend over the period. Customers are counted as sales, in both.
    shop = df.groupby("Location").agg(Revenue=("Revenue", "sum"), Sales=("Order ID", "nunique"))
    avg_spend = shop["Revenue"] / shop["Sales"].where(shop["Sales"] > 0)
    t["Shop Avg Spend"] = [avg_spend.get(loc) for _, loc in t.index]
    t["Shop Avg Spend"] = t["Shop Avg Spend"].round(0)
    t["Expected Customers"] = (t["Target"] / t["Shop Avg Spend"].where(t["Shop Avg Spend"] > 0)).round(0)
    t["Customers Served"] = g["Order ID"].nunique().reindex(t.index).fillna(0).astype(int)
    t["Customer Target %"] = (t["Customers Served"] / t["Expected Customers"].where(t["Expected Customers"] > 0)
                              * 100).round(1)
    t["Customer Target Score"] = t["Customer Target %"]

    days_marked = attendance_days(attendance, t.index)

    # Respond fast: the shop's chats on the days the person held the online
    # role — every day at work, for the shop's designated responder.
    online = _roles_by_day(roles)
    online = online[online["Role"] == "online"]
    fast = pd.Series(np.nan, index=t.index)
    t["Online Days"] = 0
    t["Online Chats"] = np.nan
    t["Fast Replies"] = np.nan
    t["WhatsApp Chats"] = np.nan
    t["WhatsApp Converted"] = np.nan
    t["WhatsApp Conversion %"] = np.nan
    t["WhatsApp Conversion Score"] = np.nan
    t["Designated Responder"] = [DESIGNATED_RESPONDERS.get(loc) == person for person, loc in t.index]
    if chats is not None and not chats.empty and (not online.empty or t["Designated Responder"].any()):
        all_chats = chats.assign(Date=pd.to_datetime(chats["Date"]).dt.date)
        conv_day = all_chats.groupby(["Branch", "Date"])["Converted"].agg(["size", "sum"])
        shop_rate = all_chats[~all_chats["Branch"].isin(NOT_A_SHOP)].groupby("Branch")["Converted"].mean() * 100
        best_rate = shop_rate.max()
        c = all_chats.assign(Minutes=pd.to_numeric(chats["First Response (min)"], errors="coerce"))
        c = c.dropna(subset=["Minutes"])
        per_day = c.groupby(["Branch", "Date"]).agg(Chats=("Minutes", "size"),
                                                    Fast=("Minutes", lambda m: (m <= FAST_REPLY_MIN).sum()))
        for (person, loc) in t.index:
            days = set(online.loc[online["Person"] == person, "Date"])
            if t.loc[(person, loc), "Designated Responder"]:
                mine = days_marked[(days_marked["Attendant / BA"] == person)
                                   & (days_marked["Location"] == loc)]
                away = set(mine.loc[mine["Status"].isin(NOT_AT_WORK), "Date"])
                days |= {d for b, d in per_day.index if b == loc and d not in away}
                conv = conv_day[conv_day.index.isin([(loc, d) for d in days])]
                if conv["size"].sum() and best_rate > 0:
                    rate = conv["sum"].sum() / conv["size"].sum() * 100
                    t.loc[(person, loc), ["WhatsApp Chats", "WhatsApp Converted", "WhatsApp Conversion %",
                                          "WhatsApp Conversion Score"]] = [
                        conv["size"].sum(), conv["sum"].sum(), round(rate, 1), rate / best_rate * 100]
            rows = per_day[per_day.index.isin([(loc, d) for d in days])]
            t.loc[(person, loc), "Online Days"] = len(days)
            if rows["Chats"].sum():
                fast[(person, loc)] = rows["Fast"].sum() / rows["Chats"].sum() * 100
                t.loc[(person, loc), "Online Chats"] = rows["Chats"].sum()
                t.loc[(person, loc), "Fast Replies"] = rows["Fast"].sum()
    t["Answered in 3 min %"] = fast.round(1)
    t["Respond Fast Score"] = t["Answered in 3 min %"]

    # Service: the staff-assistance rating on the feedback forms credited to
    # their sales (scorecards.match_feedback — by phone, name or till time).
    if "Feedback Rating" in served:
        service = served.groupby(keys)["Feedback Rating"].mean().reindex(t.index)
        t["Rated Forms"] = served.groupby(keys)["Feedback Rating"].count().reindex(t.index).fillna(0)
    else:
        service = pd.Series(np.nan, index=t.index)
        t["Rated Forms"] = np.nan
    t["Service Rating"] = service.round(2)
    t["Customer Service Score"] = t["Service Rating"] / 5 * 100

    t["Customer Feedback Score"] = t["Feedback of Target %"]

    captured = served["Customer"].notna() & ~served["Customer"].astype(str).str.startswith("partner:")
    t["Captured %"] = (served.assign(Captured=captured).groupby(keys)["Captured"].mean() * 100
                       ).reindex(t.index).round(1)
    t["Captured Sales"] = served.assign(Captured=captured).groupby(keys)["Captured"].sum().reindex(t.index)
    t["Customer Capture Score"] = t["Captured %"]

    t["Training Score"] = t["Training %"]

    # Attendance: the Attendance app's days they were due in — on time 1,
    # late ½, absent 0. Brand ambassadors don't work every day: a day they
    # weren't clocked in is a day off, not an absence, so only the days they
    # came in count (on time or late).
    ba_absent = (days_marked["Attendant / BA"].str.endswith(BA_SUFFIX)
                 & (days_marked["Status"] == "absent"))
    due = days_marked[days_marked["Status"].isin(ATTENDANCE_POINTS) & ~ba_absent]
    due = due.assign(Point=due["Status"].map(ATTENDANCE_POINTS))
    ag = due.groupby(keys)
    t["Days Marked"] = ag.size().reindex(t.index)
    t["Days Present"] = ag["Status"].apply(lambda s: int(s.isin(["present", "late"]).sum())).reindex(t.index)
    t["Days Late"] = ag["Status"].apply(lambda s: int((s == "late").sum())).reindex(t.index)
    t["Days Absent"] = ag["Status"].apply(lambda s: int((s == "absent").sum())).reindex(t.index)
    att = (ag["Point"].mean() * 100).reindex(t.index)
    t["Attendance %"] = att.round(1)
    t["Attendance Score"] = t["Attendance %"]
    t["Punctuality Score"] = t["Attendance %"]

    # Each role on its own card, and ranked within it.
    is_ba = pd.Series([p.endswith(BA_SUFFIX) for p, _ in t.index], index=t.index)
    t["Role"] = np.where(is_ba, BA, ATTENDANT)
    parts = []
    for role, measures in ((ATTENDANT, ATTENDANT_MEASURES), (BA, BA_MEASURES)):
        part = t[t["Role"] == role]
        if part.empty:
            continue
        # New Products against the best in the same role.
        part = part.assign(**{"New Products Score": _best(part["New Products %"])})
        if role == ATTENDANT:
            # The designated responder: WhatsApp measures, still ranked with the attendants.
            resp = part["Designated Responder"]
            mine = {m for m, _, _ in RESPONDER_MEASURES}
            off_card = [f"{m} Score" for m, _, _ in ATTENDANT_MEASURES if m not in mine]
            part.loc[resp, off_card] = np.nan
            part = pd.concat([weighted(part[~resp], measures), weighted(part[resp], RESPONDER_MEASURES)])
        else:
            part = weighted(part, measures)
        part["Role Rank"] = part["Weighted Score"].rank(ascending=False, method="min").astype("Int64")
        parts.append(part)
    t = pd.concat(parts)
    return t.reset_index().sort_values("Weighted Score", ascending=False)


def measure_table(measures: list[tuple]) -> pd.DataFrame:
    return pd.DataFrame([(m, w, how) for m, w, how in measures], columns=["Measure", "Weight %", "Scored as"])
