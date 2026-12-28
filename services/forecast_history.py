"""Read-only operating forecast history and confirmed month-end comparisons.

No prior forecast is regenerated from the current roster or shared assumptions.
Missing months/metrics remain unknown; comparable quarter variance is based only
on months with both a saved forecast and a confirmed closeout.
"""
import calendar
import math
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation

from models import FinancialForecast
from services.month_closeout import last_closeout, metrics_match, metrics_snapshot
from services.store_setup import month_bounds, parse_month

CENT = Decimal("0.01")


def amount(value):
    if value is None:
        return None
    try:
        value = Decimal(str(value))
        return value.quantize(CENT, rounding=ROUND_HALF_UP) if value.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def add_known(*values):
    return sum(values, Decimal(0)) if all(value is not None for value in values) else None


def subtract(left, right):
    return left - right if left is not None and right is not None else None


def following_month(period):
    return date(period.year + (period.month == 12), period.month % 12 + 1, 1)


def preceding_month(period):
    return date(period.year - (period.month == 1), (period.month - 2) % 12 + 1, 1)


def period_key(period):
    return period.strftime("%Y-%m")


def quarter_number(period):
    return (period.month - 1) // 3 + 1


def quarter_key(period):
    return f"{period.year}-Q{quarter_number(period)}"


def parse_quarter(value):
    try:
        if len(value) != 7 or value[4:6] != "-Q" or value[6] not in "1234":
            raise ValueError
        return parse_month(f"{value[:4]}-{(int(value[6])-1)*3+1:02d}")
    except (ValueError, TypeError):
        raise ValueError("Choose a valid calendar quarter.") from None


def saved_forecasts(store_id):
    return FinancialForecast.query.filter_by(store_id=store_id).order_by(
        FinancialForecast.year.desc(), FinancialForecast.month.desc()).all()


def record_period(row):
    return date(row.year, row.month, 1)


def options(rows):
    return [{"key": period_key(record_period(row)), "label": record_period(row).strftime("%B %Y")}
            for row in rows]


def saved_values(row):
    if row is None:
        return None
    labor, other, parts, total, frh = (amount(getattr(row, key)) for key in
        ("labor_gross", "other_gross", "parts_gross", "total_gross", "expected_frh"))
    service = add_known(labor, other)
    return dict(labor_gross=labor, other_gross=other, service_gross=service, parts_gross=parts,
                total_gross=total, frh=frh, saved_on=row.date_updated, work_days=row.work_days,
                gross_per_frh=amount(total / frh) if total is not None and frh is not None and frh > 0 else None)


def confirmed_actual(store_id, period, today):
    """Read the attested final month only when it still matches the saved source."""
    _, end = month_bounds(period)
    if today < end:
        return None
    receipt = last_closeout(store_id, following_month(period), "metrics")
    if not receipt or not receipt.get("leader_confirmed"):
        return None
    source = receipt.get("data") or {}
    if not source or not metrics_match(source, metrics_snapshot(store_id, end)):
        return None
    total = amount(source.get("total_gross"))
    if total is None:
        return None
    return dict(total_gross=total, labor_gross=amount(source.get("labor_gross")),
                parts_gross=amount(source.get("parts_gross")), sublet_gross=amount(source.get("sublet_gross")),
                cp_ros=source.get("cp_ros_mtd"), received_on=receipt.get("received_on"),
                reference=receipt.get("name"))


def month_detail(store_id, period, rows_by_period, today):
    forecast = saved_values(rows_by_period.get(period))
    actual = confirmed_actual(store_id, period, today)
    prior = saved_values(rows_by_period.get(preceding_month(period)))
    current_value = forecast["total_gross"] if forecast else None
    actual_value = actual["total_gross"] if actual else None
    prior_value = prior["total_gross"] if prior else None
    delta = subtract(current_value, prior_value)
    return dict(period=period, key=period_key(period), label=period.strftime("%B %Y"),
                short_label=period.strftime("%b"), forecast=forecast, actual=actual,
                forecast_gross=current_value, actual_gross=actual_value,
                variance=subtract(actual_value, current_value), month_change=delta,
                month_change_pct=amount(delta / prior_value * 100) if delta is not None and prior_value > 0 else None,
                previous_month=preceding_month(period).strftime("%B %Y"))


def quarter_rollup(months):
    first = months[0]["period"]
    saved = [m for m in months if m["forecast_gross"] is not None]
    closed = [m for m in months if m["actual_gross"] is not None]
    matched = [m for m in months if m["variance"] is not None]
    def total(key, group):
        return add_known(*(m[key] for m in group)) if group else None
    def forecast_total(key):
        return add_known(*(m["forecast"][key] for m in saved)) if saved else None
    matched_forecast = total("forecast_gross", matched)
    matched_actual = total("actual_gross", matched)
    return dict(key=quarter_key(first), label=f"Q{quarter_number(first)} {first.year}",
                span=f"{months[0]['short_label']} – {months[-1]['short_label']}",
                months=months, forecast_count=len(saved), actual_count=len(closed),
                matched_count=len(matched), forecast_gross=total("forecast_gross", saved),
                service_gross=forecast_total("service_gross"), parts_gross=forecast_total("parts_gross"),
                forecast_frh=forecast_total("frh"), actual_gross=total("actual_gross", closed),
                matched_forecast=matched_forecast, matched_actual=matched_actual,
                variance=subtract(matched_actual, matched_forecast))


def axis_label(value):
    sign = "-" if value < 0 else ""
    absolute = abs(value)
    if absolute >= 1_000_000:
        return sign + "$" + f"{absolute / 1_000_000:.2f}".rstrip("0").rstrip(".") + "m"
    if absolute >= 1000:
        return sign + "$" + f"{absolute / 1000:.2f}".rstrip("0").rstrip(".") + "k"
    return sign + "$" + f"{absolute:.2f}".rstrip("0").rstrip(".")


def trend_chart(months):
    """Plot twelve consecutive periods; never join across a missing month."""
    values = [float(m[key]) for m in months for key in ("forecast_gross", "actual_gross") if m[key] is not None]
    if not values:
        return None
    low, high = min(values), max(values)
    pad = max((high - low) * .12, max(abs(high), abs(low), 1) * .025, .01)
    low, high = low - pad, high + pad
    if min(values) >= 0:
        low = max(0, low)
    rough = (high - low) / 4
    magnitude = 10 ** math.floor(math.log10(rough))
    step = next(mult * magnitude for mult in (1, 2, 2.5, 5, 10) if mult * magnitude >= rough)
    minimum = math.floor(low / step) * step
    maximum = math.ceil(high / step) * step
    if maximum <= minimum:
        maximum = minimum + step
    left, right, top, bottom = 92, 826, 20, 242
    def x(index):
        return round(left + (right - left) * index / 11, 2)
    def y(value):
        return round(bottom - (float(value) - minimum) / (maximum - minimum) * (bottom - top), 2)
    ticks = [dict(y=y(minimum + i*step), label=axis_label(minimum + i*step))
             for i in range(round((maximum - minimum) / step)+1)]
    labels = [dict(x=x(i), label=(m["period"].strftime("%b '%y") if i == 0 or m["period"].month == 1 else m["short_label"]), key=m["key"]) for i,m in enumerate(months)]
    series = []
    for key, label in (("forecast_gross", "Latest Saved Forecast"), ("actual_gross", "Confirmed Actual")):
        points, segments, run = [], [], []
        for index, month in enumerate(months):
            value = month[key]
            if value is None:
                if len(run) > 1:
                    segments.append(" ".join(run))
                run = []
                continue
            px, py = x(index), y(value)
            points.append(dict(x=px, y=py, value=value, key=month["key"], label=month["label"]))
            run.append(f"{px},{py}")
        if len(run) > 1:
            segments.append(" ".join(run))
        series.append(dict(key=key, label=label, points=points, segments=segments))
    return dict(ticks=ticks, labels=labels, series=series)


def history_view(store_id, today, *, period=None, quarter=None):
    rows = saved_forecasts(store_id)
    by_period = {record_period(row): row for row in rows}
    if period is not None:
        selected = period
    elif quarter is not None:
        selected = next((p for p in by_period if quarter_key(p) == quarter_key(quarter)), quarter)
    else:
        selected = next(iter(by_period), today.replace(day=1))
    months = [month_detail(store_id, date(selected.year, i, 1), by_period, today) for i in range(1,13)]
    quarters = [quarter_rollup(months[i:i+3]) for i in range(0,12,3)]
    # A rolling window preserves the December -> January relationship even
    # when the selected calendar year has only one saved operating forecast.
    trend_periods = [selected]
    for _ in range(11):
        trend_periods.append(preceding_month(trend_periods[-1]))
    calendar_details = {m["period"]: m for m in months}
    trend_months = [calendar_details[p] if p in calendar_details else month_detail(store_id, p, by_period, today)
                    for p in reversed(trend_periods)]
    selected_quarter = quarters[quarter_number(selected)-1]
    first_of_quarter = selected_quarter["months"][0]["period"]
    previous_end = preceding_month(first_of_quarter)
    previous_periods = [preceding_month(preceding_month(previous_end)), preceding_month(previous_end), previous_end]
    prior_values = [saved_values(by_period.get(p)) for p in previous_periods]
    previous_gross = add_known(*(v["total_gross"] if v else None for v in prior_values))
    quarter_change = subtract(selected_quarter["forecast_gross"], previous_gross) if selected_quarter["forecast_count"] == 3 else None
    selected_quarter.update(previous_quarter_label=f"Q{quarter_number(previous_end)} {previous_end.year}",
                            quarter_change=quarter_change,
                            quarter_change_pct=amount(quarter_change / previous_gross * 100)
                            if quarter_change is not None and previous_gross > 0 else None)
    years = sorted({today.year, selected.year, *(p.year for p in by_period)}, reverse=True)
    quarter_options = [dict(key=f"{year}-Q{q}", label=f"Q{q} {year}") for year in years for q in range(1,5)]
    return dict(selected=months[selected.month-1], months=months, quarters=quarters,
                selected_quarter=selected_quarter, year=selected.year,
                chart=trend_chart(trend_months), trend_span=f"{trend_months[0]['period']:%b %Y} – {selected:%b %Y}",
                options=options(rows), quarter_options=quarter_options,
                all_forecasts=rows)


def saved_detail(store_id, period, today):
    rows = saved_forecasts(store_id)
    by_period = {record_period(row): row for row in rows}
    return month_detail(store_id, period, by_period, today), options(rows)
