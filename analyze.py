"""Reproduce the product analysis using Python 3.10+ and local CSV files."""

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "Data" if (ROOT / "Data").is_dir() else ROOT.parent / "Data"
DUMP_ZONE = timezone(timedelta(hours=3))


def rows(filename, header=False):
    with (DATA / filename).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, delimiter=";")
        if header:
            next(reader)
        yield from reader


def dt(value):
    # Timestamps without a zone are compared within the dump's server wall time.
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is None else parsed.astimezone(DUMP_ZONE).replace(tzinfo=None)


def distribution(values):
    ordered = sorted(values)
    if not ordered:
        return {"n": 0}
    return {
        "n": len(ordered),
        **{
            f"p{p}": round(ordered[(len(ordered) - 1) * p // 100], 3)
            for p in (25, 50, 75, 90, 95, 99, 100)
        },
    }


def payment_data():
    completed = {}
    transaction_status = Counter()
    failure_details = Counter()
    for row in rows("transactions.csv"):
        transaction_status[row[4]] += 1
        if row[4] == "completed":
            stamp = dt(row[7] or row[6])
            completed[row[1]] = min(stamp, completed.get(row[1], stamp))
        elif row[4] == "failed":
            try:
                body = json.loads(row[5])
            except json.JSONDecodeError:
                body = {}
            details = body.get("cancellation_details", {}) if isinstance(body, dict) else {}
            reason = details.get("reason", "") if isinstance(details, dict) else ""
            if not isinstance(reason, str) or not re.fullmatch(r"[a-z_]{1,60}", reason):
                reason = "reason unavailable"
            failure_details[reason] += 1
    orders = Counter()
    reconciliation = Counter()
    first_purchase = {}
    first_purchase_flags = {}
    paid_trials = {}
    all_trial_orders = set()
    attempts = defaultdict(list)
    latest = datetime.min
    for row in rows("orders.csv"):
        order, user, product, amount, status, created, updated, pre_payment, trial, _, provider = row
        created_at = dt(created)
        latest = max(latest, created_at)
        orders[f"{status}/{trial}"] += 1
        reconciliation[f"{status}/{'completed' if order in completed else 'other'}"] += 1
        if trial == "t":
            all_trial_orders.add(user)
        if not amount or float(amount) <= 0 or product == "1":
            continue
        if status == "paid":
            stamp = completed.get(order, dt(updated or created))
            if stamp < created_at:
                reconciliation["paid timestamp earlier than order creation"] += 1
                stamp = created_at
            destination = paid_trials if trial == "t" else first_purchase
            if trial == "f" and stamp < first_purchase.get(user, datetime.max):
                first_purchase_flags[user] = (pre_payment, product)
            destination[user] = min(stamp, destination.get(user, stamp))
        attempts[(user, trial)].append((created_at, status, provider or "unknown"))
    return (first_purchase, paid_trials, all_trial_orders, attempts, latest,
            orders, reconciliation, transaction_status, failure_details, first_purchase_flags)


def analyze_payments():
    (purchases, paid_trials, _, attempts, latest, orders,
     reconciliation, transactions, failure_details, first_purchase_flags) = payment_data()
    registration = {}
    marker = {}
    installation = {}
    coverage = Counter()
    for row in rows("users.csv"):
        user, created, trial, app_id = row[0], row[5], row[9], row[21]
        coverage["users"] += 1
        if user in purchases:
            registration[user] = dt(created)
        if trial:
            marker[user] = dt(trial)
            if app_id:
                installation[user] = app_id
    trial_starts = {}
    by_label = defaultdict(list)
    gaps = []
    near_expiry = Counter()
    negative_by_label = Counter()
    split = Counter()
    cohort = Counter()
    for user in marker.keys() | paid_trials.keys():
        sources = [source[user] for source in (marker, paid_trials) if user in source]
        trial_starts[user] = min(sources)
        split["both" if len(sources) == 2 else "marker only" if user in marker else "order only"] += 1
    for user, purchase in purchases.items():
        trial = trial_starts.get(user)
        label = "no trial recorded" if trial is None else "trial before purchase" if trial < purchase else "trial after or simultaneous"
        coverage[label] += 1
        if trial is not None and trial < purchase:
            hours = (purchase - trial).total_seconds() / 3600
            gaps.append(hours)
            if 71.9 <= hours < 72.1:
                prepaid, product = first_purchase_flags[user]
                near_expiry["purchases in 71.9-72.1h"] += 1
                near_expiry["pre_payment=t"] += int(prepaid == "t")
                near_expiry["product Lite"] += int(product == "5")
        if user in registration:
            delay = (purchase - registration[user]).total_seconds() / 3600
            if delay < 0:
                coverage["negative signup to purchase"] += 1
                negative_by_label[label] += 1
                continue
            by_label[label].append(delay)
            if datetime(2026, 4, 1) <= registration[user] < datetime(2026, 8, 1):
                cohort[label] += 1
        else:
            coverage["buyer without user row"] += 1
    recovery = Counter()
    recover_age = []
    for (user, trial), events in attempts.items():
        if trial != "f":
            continue
        events.sort()
        start, status, provider = events[0]
        if start > latest - timedelta(days=7) or status != "failed":
            continue
        recovery["failed first"] += 1
        later = [(stamp, p) for stamp, result, p in events[1:]
                 if result == "paid" and start < stamp <= start + timedelta(days=7)]
        if later:
            stamp, paid_provider = later[0]
            recovery["paid within 7 days"] += 1
            recovery["same provider" if paid_provider == provider else "changed provider"] += 1
            recovery["paid within 24h"] += int(stamp - start <= timedelta(hours=24))
            recover_age.append((stamp - start).total_seconds() / 3600)
    installation_groups = defaultdict(set)
    for user, app_id in installation.items():
        installation_groups[app_id].add(user)
    device_groups = defaultdict(set)
    session_users = set()
    near_trial_users = set()
    session_dates = Counter()
    for row in rows("sessions.csv"):
        user, device, timestamp = row[1:4]
        if not device or user not in trial_starts:
            continue
        session_users.add(user)
        stamp = dt(timestamp)
        zone = timestamp[19:]
        session_dates[re.sub(r"^\.\d+", "", zone) or "unspecified"] += 1
        elapsed = (stamp - trial_starts[user]).total_seconds() / 3600
        if -24 <= elapsed <= 72:
            near_trial_users.add(user)
            device_groups[device].add(user)

    def repeats(groups):
        counts = Counter({"shared IDs": 0, "adjacent pairs <=7d": 0, "adjacent pairs 48-168h": 0})
        flagged = set()
        for users in groups.values():
            if len(users) < 2:
                continue
            counts["shared IDs"] += 1
            ordered = sorted(users, key=trial_starts.__getitem__)
            for first, second in zip(ordered, ordered[1:]):
                hours = (trial_starts[second] - trial_starts[first]).total_seconds() / 3600
                if 0 < hours <= 168:
                    counts["adjacent pairs <=7d"] += 1
                    flagged.update((first, second))
                    if hours >= 48:
                        counts["adjacent pairs 48-168h"] += 1
                if hours == 0:
                    counts["adjacent pairs with identical timestamps"] += 1
        counts["accounts in <=7d pairs"] = len(flagged)
        return counts, flagged

    app_repeats, app_flagged = repeats(installation_groups)
    device_repeats, device_flagged = repeats(device_groups)
    return {
        "orders": orders, "reconciliation": reconciliation, "transactions": transactions,
        "failed_transaction_reasons": failure_details,
        "latest_order_created_at": str(latest), "first_purchasers": len(purchases),
        "coverage": coverage, "trial_source_overlap": split, "trial_accounts": len(trial_starts),
        "registration_to_purchase_hours": {k: distribution(v) for k, v in by_label.items()},
        "negative_signup_to_purchase_by_trial_status": negative_by_label,
        "buyers_registered_April_July": cohort,
        "trial_to_purchase_hours": distribution(gaps), "purchase_in_first_72_trial_hours": sum(h < 72 for h in gaps),
        "first_purchase_near_trial_expiry": near_expiry,
        "first_failed_nontrial_order_recovery": recovery,
        "recovery_hours": distribution(recover_age),
        "trial_marker_with_appmetrica_device_id": len(installation),
        "trial_accounts_with_any_device_session": len(session_users),
        "trial_accounts_with_device_session_near_trial": len(near_trial_users),
        "trial_session_timezone_suffixes": session_dates,
        "appmetrica_repeats": app_repeats, "server_device_repeats": device_repeats,
        "accounts_flagged_by_both_ids": len(app_flagged & device_flagged),
    }


def analyze_usage():
    purchases, paid_trials, trial_attempts, *_ = payment_data()
    exposed = set(purchases) | set(paid_trials) | trial_attempts
    for row in rows("users.csv"):
        if row[9]:
            exposed.add(row[0])

    # Active user-days, August 2026. Blank subscription and no order/trial
    # signals are jointly used as a conservative proxy for free use.
    august = {}
    allocation = Counter()
    monthly = {}
    prior_days = defaultdict(set)
    prior_first = {}
    earlier = {}
    for filename in sorted(DATA.glob("user_connection_logs_*.csv")):
        count = 0
        low, high = "9999", ""
        for _, user, _, subscription, timestamp in rows(filename.name, header=True):
            date = timestamp[:10]
            low, high = min(low, date), max(high, date)
            count += 1
            if date.startswith("2026-08"):
                allocation["August connection rows"] += 1
                if not subscription:
                    allocation["August blank subscription rows"] += 1
                    if user not in exposed:
                        day = int(date[-2:])
                        by_day = august.setdefault(user, {})
                        by_day[day] = by_day.get(day, 0) + 1
            if user in purchases and not subscription:
                purchase = purchases[user]
                if date <= purchase.date().isoformat():
                    stamp = dt(timestamp)
                    if stamp < purchase:
                        if user not in earlier or stamp < earlier[user]:
                            earlier[user] = stamp
                        cutoff = paid_trials.get(user, purchase)
                        if stamp < cutoff:
                            prior_days[user].add(date)
                            if user not in prior_first or stamp < prior_first[user]:
                                prior_first[user] = stamp
        monthly[filename.name] = {"rows": count, "first_date": low, "last_date": high}
    ads = {}
    ad_days = 0
    for _, user, stamp in rows("adv_view_history.csv"):
        if stamp.startswith("2026-08"):
            ad_days += 1
            day = int(stamp[8:10])
            if user in august and day in august[user]:
                by_day = ads.setdefault(user, Counter())
                by_day[day] += 1
    buckets = defaultdict(Counter)
    connections = []
    rewarded = []
    user_month_connections = []
    for user, by_day in august.items():
        user_month_connections.append(sum(by_day.values()))
        ad_counts = ads.get(user, {})
        for day, n in by_day.items():
            ads_today = ad_counts.get(day, 0)
            connections.append(n)
            if ads_today:
                rewarded.append(ads_today)
            name = "1" if n == 1 else "2-4" if n <= 4 else "5-9" if n <= 9 else "10+"
            bucket = buckets[name]
            bucket["user_days"] += 1
            if ads_today:
                bucket["days_with_ad"] += 1
            if day < 31:
                group = "with_ad" if ads_today else "without_ad"
                bucket[f"{group}_eligible"] += 1
                bucket[f"{group}_returned_next_day"] += int(day + 1 in by_day)
    activity_delays = []
    activity_days = []
    restricted_buyers = set()
    # Keep registrations inside the log window and purchases before Sep.
    # In this no-trial cohort the proxy excludes both trial markers and orders.
    for row in rows("users.csv"):
        user, signup, marker = row[0], row[5], row[9]
        purchase = purchases.get(user)
        if purchase and not marker and user not in paid_trials:
            if "2026-04-01" <= signup < "2026-08-01" and dt(signup) <= purchase < datetime(2026, 9, 1):
                restricted_buyers.add(user)
                if user in prior_first and prior_first[user] >= dt(signup):
                    activity_delays.append((purchase - prior_first[user]).total_seconds() / 3600)
                    activity_days.append(len(prior_days[user]))
    return {
        "vpn_logs": monthly, "august_scope": allocation, "august_proxy_users": len(august),
        "all_august_ad_events": ad_days, "matched_august_ad_events": sum(rewarded),
        "connections_per_active_day": distribution(connections),
        "connections_per_active_user_month": distribution(user_month_connections),
        "ads_per_matched_day": distribution(rewarded), "engagement_by_daily_connections": buckets,
        "all_buyers_with_pre_purchase_blank_subscription_connection": len(earlier),
        "no_trial_buyers_signed_up_April_July_and_paid_before_September": len(restricted_buyers),
        "hours_first_proxy_connection_to_purchase": distribution(activity_delays),
        "active_days_before_purchase_for_connected_buyers": distribution(activity_days),
    }


def analyze_operations():
    operations = Counter()
    for _, _, _, error, _ in rows("task_history.csv"):
        if not error:
            operations["no written error"] += 1
        elif "unable to authenticate" in error:
            operations["SSH authentication"] += 1
        elif "connection timed out" in error:
            operations["connection timeout"] += 1
        elif "connection reset" in error:
            operations["connection reset"] += 1
        elif "create node decode response" in error:
            operations["node response decoding"] += 1
        elif re.search(r"len \d+ greater than", error):
            operations["host remark length"] += 1
        else:
            operations["other written error"] += 1
    return operations


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("section", choices=("payments", "usage", "operations"))
    parser.add_argument("--data-dir", type=Path, default=DATA, help="папка Data из задания")
    args = parser.parse_args()
    DATA = args.data_dir
    if not DATA.is_dir():
        parser.error("Укажите извлечённую папку Data из задания через --data-dir.")
    sections = {"payments": analyze_payments, "usage": analyze_usage, "operations": analyze_operations}
    output = sections[args.section]()
    expected = json.loads((ROOT / f"metrics_{args.section}.json").read_text(encoding="utf-8-sig"))
    if json.loads(json.dumps(output)) != expected:
        raise SystemExit(f"Пересчёт {args.section} не совпал с приложенным JSON.")
    print(f"{args.section}: пересчёт совпал с приложенным JSON.")
    if args.section == "payments":
        coverage = output["coverage"]
        bad = output["negative_signup_to_purchase_by_trial_status"]
        before = coverage["no trial recorded"] + coverage["trial after or simultaneous"]
        total = output["first_purchasers"]
        kept_before = before - bad["no trial recorded"] - bad["trial after or simultaneous"]
        kept_total = total - sum(bad.values())
        print(f"Без предшествующей записи о триале: {before}/{total} ({before/total:.1%}).")
        print(f"Без покупок раньше регистрации: {kept_before}/{kept_total} ({kept_before/kept_total:.1%}).")
