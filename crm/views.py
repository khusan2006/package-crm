import calendar
import math
import re
import uuid
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import zip_longest
from urllib.parse import quote, urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import (
    BooleanField,
    Case,
    Count,
    Exists,
    F,
    Max,
    Min,
    OuterRef,
    ProtectedError,
    Q,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Replace, TruncMonth
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.safestring import mark_safe
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
import segno

from accounts.decorators import payroll_required, role_required
from accounts.models import User

from . import road, route_share, routing
from .forms import (
    DEFAULT_DEBT_DAYS,
    AdvanceEditForm,
    AdvanceForm,
    AdvanceRemoveForm,
    ClientForm,
    ClientTransferForm,
    DayCardForm,
    EmployeeBalanceForm,
    DebtPaymentForm,
    DebtorAddForm,
    EmployeeForm,
    ExpenseForm,
    HolidayForm,
    OpeningDebtForm,
    PaymentEditForm,
    ProductForm,
    ProductionReceiptForm,
    ProductionReceiptItemFormSet,
    ProductionRefundForm,
    ProductionAdjustForm,
    ProductionRemittanceForm,
    ProfitPayoutForm,
    ReturnBatchForm,
    ReturnForm,
    SaleForm,
    SaleItemFormSet,
    StockAdjustForm,
    StockEntryForm,
    LoadForm,
    TruckForm,
    WarehouseForm,
    parse_return_rows,
    sellers_queryset,
)
from .models import (
    ADVANCE_ADJUST_NOTE,
    ADVANCE_DEPOSIT_KINDS,
    ADVANCE_SPENT_KINDS,
    COST,
    DEBT_CLEAR_NOTE,
    ITEM_WEIGHT_KG,
    PAYING_KINDS,
    PAYMENT_CREDIT,
    PAYMENT_NET,
    PROFIT,
    REFUND_KINDS,
    RETURN_AMOUNT,
    RETURN_COST,
    RETURN_WEIGHT_KG,
    REVENUE,
    SETTLEMENT_KINDS,
    SUNDAY,
    Attendance,
    AuditLog,
    Client,
    ClientPhone,
    DayHours,
    Employee,
    Expense,
    Holiday,
    Leave,
    Payment,
    client_advance_balance,
    recompute_client_debt_deadlines,
    Product,
    ProductionReceipt,
    ProductionAdjustment,
    ProductionRemittance,
    ProfitPayout,
    Return,
    Sale,
    SaleItem,
    SalaryRate,
    StockEntry,
    Load,
    LoadItem,
    LoadLine,
    Truck,
    Warehouse,
    davomad_start,
    left_after_handover,
    month_span,
    NORM_SUNDAYS,
    on_davomad,
    payout_for_month,
    payroll_month_of,
    rest_dates_in_month,
    rest_holidays_in,
    seller_cash_on_hand,
    seller_production_debt,
    sundays_in,
    TILL_SETTLES_FROM,
    till_cash_on,
    till_days,
    wage_days_base,
)
from .context_processors import SESSION_KEY as ACTING_SELLER_KEY
from .context_processors import current_acting_seller
from .geo import LocationError, resolve_location
from .utils import (
    UZ_MONTH_NAMES,
    form_changes,
    form_reload,
    form_response,
    form_success,
    is_ajax,
    render_confirm,
    uz_month,
)


def _visible_clients(user):
    qs = Client.objects.select_related("owner").prefetch_related("phones")
    return qs if user.can_see_all_records else qs.filter(owner=user)


def _on_behalf(user, seller):
    """The audit-line tail naming the seller when an admin/manager wrote the record in
    their name — the log keeps who pressed the button, this says whose till it hit.
    Silent in the ordinary case of a seller writing their own."""
    if seller is None or seller.pk == user.pk:
        return ""
    return f" · sotuvchi: {seller}"


def _acting_initial(request, field="seller"):
    """Form initial that opens a new record in the name of the seller picked in the top
    bar (see context_processors) — {} when none is, or for a seller themselves."""
    seller = current_acting_seller(request)
    return {field: seller.pk} if seller else {}


@role_required(User.Role.ADMIN, User.Role.MANAGER)
def acting_seller_set(request):
    """The top bar's «Sotuvchi» switch: remember which seller an admin/manager is
    working as, so each new sale, qarzdor, chiqim and mijoz opens in that seller's
    name instead of asking every time. An empty pick clears it. Returns to the page
    the switch was used on."""
    if request.method == "POST":
        pk = request.POST.get("seller", "")
        seller = sellers_queryset().filter(pk=pk).first() if pk.isdigit() else None
        if seller is not None:
            request.session[ACTING_SELLER_KEY] = seller.pk
            messages.success(request, f"Endi {seller} nomidan ishlayapsiz.")
        else:
            request.session.pop(ACTING_SELLER_KEY, None)
            messages.success(request, "Sotuvchi tanlovi olib tashlandi.")
    target = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        target = reverse("dashboard")
    return redirect(target)


def _advance_balance_map(client_pks, seller):
    """{client_pk: advance balance} for the given clients, in ONE query. Mirrors
    `client_advance_balance` (deposits minus consumption, gross of bank fees) but
    batched, so a whole list can be sorted/annotated without an N+1. Seller-scoped when
    `seller` is set; otherwise the client's total across every seller's till."""
    rows = Payment.objects.filter(client__in=client_pks)
    if seller is not None:
        rows = rows.filter(created_by=seller)
    agg = rows.values("client").annotate(
        dep=Sum(PAYMENT_CREDIT, filter=Q(kind__in=ADVANCE_DEPOSIT_KINDS)),
        used=Sum(PAYMENT_CREDIT, filter=Q(kind__in=ADVANCE_SPENT_KINDS)),
    )
    return {
        r["client"]: (r["dep"] or Decimal("0")) - (r["used"] or Decimal("0"))
        for r in agg
    }


def _advance_since_map(client_pks, seller):
    """{client_pk: the date the money now sitting in their advance came in} — the
    oldest deposit that has not yet been eaten. Walked in date order with a running
    balance, so a client who spent an old deposit down to nothing and then paid again
    is dated from the new money, not from the deposit that is long gone. Same
    seller-scoping as `_advance_balance_map`, so the date belongs to the balance
    beside it."""
    rows = Payment.objects.filter(
        client__in=client_pks, kind__in=ADVANCE_DEPOSIT_KINDS + ADVANCE_SPENT_KINDS
    )
    if seller is not None:
        rows = rows.filter(created_by=seller)
    moves = (
        rows.annotate(credit=PAYMENT_CREDIT)
        .order_by("client", "date", "pk")
        .values_list("client", "date", "kind", "credit")
    )
    since, balances = {}, {}
    for client_pk, date, kind, credit in moves:
        balance = balances.get(client_pk, Decimal("0"))
        if kind in ADVANCE_DEPOSIT_KINDS:
            if balance <= 0:
                since[client_pk] = date
            balance += credit
        else:
            balance -= credit
            if balance <= 0:
                since.pop(client_pk, None)
        balances[client_pk] = balance
    return since


def _sale_totals(sales):
    """Revenue / cost / profit / sold kg over the given sales, AFTER returns.

    Goods that came back are goods that were not sold, so they leave the figures the
    same way they leave each receipt's own `net_total` — anything else has the page's
    own rows adding up to something its header denies. Only a RESTOCKED return gives
    its tannarx back: goods written off were still consumed, so the cost stands and the
    profit absorbs it as a loss (`Sale.profit` reasons the same way).

    The gross figures and what was returned ride along for any caller that wants to
    show the deduction rather than only its result."""
    items = SaleItem.objects.filter(sale__in=sales.values("pk")).aggregate(
        revenue=Sum(REVENUE), cost=Sum(COST), profit=Sum(PROFIT), kg=Sum(ITEM_WEIGHT_KG)
    )
    # Returns follow their receipt, not their own date: the sale is what the window
    # selected, so its correction belongs to the same window however late it came.
    backs = Return.objects.filter(sale__in=sales.values("pk")).aggregate(
        amount=Sum(RETURN_AMOUNT),
        kg=Sum(RETURN_WEIGHT_KG),
        cost=Sum(RETURN_COST, filter=Q(restock=True)),
    )
    zero = Decimal("0")
    gross_revenue = items["revenue"] or zero
    gross_cost = items["cost"] or zero
    gross_profit = items["profit"] or zero
    gross_kg = items["kg"] or zero
    returned = backs["amount"] or zero
    returned_cost = backs["cost"] or zero
    returned_kg = backs["kg"] or zero
    return {
        "revenue": gross_revenue - returned,
        "cost": gross_cost - returned_cost,
        "profit": gross_profit - returned + returned_cost,
        "kg": gross_kg - returned_kg,
        "gross_revenue": gross_revenue,
        "returned": returned,
        "returned_kg": returned_kg,
    }


def _warn_if_negative_stock(request, product):
    """Sales are allowed even without stock, but flag it so it's visible."""
    stock = product.current_stock
    if stock < 0:
        messages.warning(
            request,
            f"Diqqat: “{product.name}” ombori yetarli emas — qoldiq {stock:.3f} kg.",
        )


def _warn_if_negative_stock_items(request, sale):
    """Flag every distinct product on the sale whose stock went negative."""
    seen = set()
    for item in sale.items.select_related("product"):
        if item.product_id not in seen:
            seen.add(item.product_id)
            _warn_if_negative_stock(request, item.product)


def _ombor_shortfall(seller, formset, existing_sale=None):
    """Products on the sale whose requested kg exceed the seller's own ombor.

    Returns a list of (product, requested_kg, available_kg). On edit, this sale's
    current lines are added back to availability — they're already counted as sold
    against the seller, so editing must not double-count them."""
    requested = {}  # product_pk -> {"product": Product, "kg": Decimal}
    for f in formset.forms:
        cd = getattr(f, "cleaned_data", None)
        if not cd or cd.get("DELETE"):
            continue
        product, weight = cd.get("product"), cd.get("weight")
        if not product or weight is None:
            continue
        kg = weight / Decimal("1000") if cd.get("dimension") == Sale.Dimension.G else weight
        row = requested.setdefault(product.pk, {"product": product, "kg": Decimal("0")})
        row["kg"] += kg
    if not requested:
        return []
    on_hand = {
        p.pk: p.stock
        for p in Product.objects.filter(pk__in=requested).with_stock(seller=seller)
    }
    freed = {}
    if existing_sale is not None:
        for item in existing_sale.items.all():
            freed[item.product_id] = freed.get(item.product_id, Decimal("0")) + item.weight_kg
    shortfalls = []
    for pk, row in requested.items():
        available = (on_hand.get(pk) or Decimal("0")) + freed.get(pk, Decimal("0"))
        if row["kg"] > available:
            shortfalls.append((row["product"], row["kg"], available))
    return shortfalls


def _mark_fulfilment(sale, shortfall, only_unset=False):
    """Set each line's fulfilment after a sale saves. In-stock lines are ready on
    the sale date; a line whose product was short is a pending zakaz (fulfilled_at
    stays NULL until stock is bound to it). On edit (`only_unset`) already-fulfilled
    lines are left untouched."""
    short_pks = {p.pk for p, _req, _avail in shortfall}
    items = sale.items.all()
    if only_unset:
        items = items.filter(fulfilled_at__isnull=True)
    for item in items:
        if item.product_id in short_pks:
            item.fulfilled_kg = Decimal("0")
            item.fulfilled_at = None
        else:
            item.fulfilled_kg = item.weight_kg
            item.fulfilled_at = sale.date
        item.save(update_fields=["fulfilled_kg", "fulfilled_at"])


def _zakaz_confirm_response(request, form, formset, title, shortfall):
    """A modal oversell asks the browser to pop a confirm dialog (the X-Zakaz-Confirm
    signal) rather than rejecting. Without JS, fall back to the inline warning
    re-render so the flow still works."""
    if is_ajax(request):
        msg = "; ".join(
            f"{p.name}: qoldiq {available:.0f} kg, so'raldi {requested:.0f} kg"
            for p, requested, available in shortfall
        )
        resp = JsonResponse({"message": msg}, status=409)
        resp["X-Zakaz-Confirm"] = "1"
        return resp
    return _render_sale_form(request, form, formset, title, zakaz_shortfall=shortfall)


def _parse_date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _parse_amount(value):
    """A so'm figure out of a URL, or None. Used only to PREFILL a form field, never
    to move money — whatever comes back still goes through the form."""
    try:
        return Decimal(str(value))
    except (TypeError, ValueError, ArithmeticError):
        return None


def _money_bound(value):
    """A so'm bound typed into a range filter ("1 000 000"), or None when blank,
    unreadable or negative — a bad bound is ignored rather than emptying the list."""
    cleaned = re.sub(r"[\s ]", "", str(value or "")).replace(",", ".")
    if not cleaned:
        return None
    try:
        amount = Decimal(cleaned)
    except ArithmeticError:
        return None
    return amount.normalize() if amount.is_finite() and amount >= 0 else None


def _som(value):
    """"1 000 000 so'm" for a filter chip, or "" when there is no figure."""
    amount = _money_bound(value)
    if amount is None:
        return ""
    return f"{amount:,.0f}".replace(",", " ") + " so'm"


# --- Dashboard ---------------------------------------------------------------

UZ_MONTHS_SHORT = ["Yan", "Fev", "Mar", "Apr", "May", "Iyn", "Iyl", "Avg", "Sen", "Okt", "Noy", "Dek"]


def _line_chart(rows):
    """Two-series line-chart geometry over `rows` (oldest first), scaled to a fixed
    viewBox.

    Every row carries the two values (`a` drawn with the filled area, `b` as a plain
    line), its label, and the window it stands for (`dan`/`gacha`) so a click drills
    into exactly that slice. Both dashboard charts — the six-month trend and the
    selected period day by day — are drawn from this, so they scale and click alike.

    The scale takes the taller of the two series, not `a`: on the period chart `b` is
    money collected, which on a good day of debt repayment beats the day's own selling
    and would otherwise be drawn clean off the top of the card."""
    vb_w, vb_h = 720.0, 240.0
    pad_l, pad_r, pad_t, pad_b = 16.0, 16.0, 18.0, 30.0
    inner_w = vb_w - pad_l - pad_r
    inner_h = vb_h - pad_t - pad_b
    baseline = pad_t + inner_h
    n = len(rows)
    peak = max(
        (max(r["a"], r["b"]) for r in rows), default=Decimal("0")
    ) or Decimal("1")

    def _y(value):
        return round(baseline - float(Decimal(value) / peak) * inner_h, 2)

    band = inner_w / (n - 1) if n > 1 else inner_w
    # A two-month window is 60 columns wide; printing 60 dates under it turns the axis
    # into a grey smear, so only every Nth column keeps its label. Every column stays
    # clickable either way.
    every = 1 if n <= 12 else math.ceil(n / 12)
    for i, r in enumerate(rows):
        r["x"] = round(pad_l + (inner_w * i / (n - 1) if n > 1 else inner_w / 2), 2)
        r["y_a"] = _y(r["a"])
        r["y_b"] = _y(r["b"])
        r["tick"] = i % every == 0 or i == n - 1
        # Full-height transparent hit band so a click anywhere in the column drills
        # into it — not just on the tiny label/point.
        left = max(r["x"] - band / 2, 0.0)
        right = min(r["x"] + band / 2, vb_w)
        r["hit_x"] = round(left, 2)
        r["hit_w"] = round(right - left, 2)

    a_line = " ".join(f"{r['x']},{r['y_a']}" for r in rows)
    b_line = " ".join(f"{r['x']},{r['y_b']}" for r in rows)
    first_x = rows[0]["x"] if rows else pad_l
    last_x = rows[-1]["x"] if rows else vb_w - pad_r
    return {
        "rows": rows,
        "a_line": a_line,
        "b_line": b_line,
        "a_area": f"{a_line} {last_x},{baseline} {first_x},{baseline}",
        "vb_h": vb_h,
        "viewbox": f"0 0 {vb_w:g} {vb_h:g}",
        "empty": peak <= 1,
    }


def _returns_by(sales, key, start=None):
    """{bucket: (returned so'm, returned tannarx of RESTOCKED goods)} for the given
    sales, keyed by `key` (a values() lookup on Return).

    Returns follow their RECEIPT's date, not their own: the window picked the sale, so
    its correction belongs to the same column however late the goods came back — which
    is also how each receipt's own net_total reads."""
    qs = Return.objects.filter(sale__in=sales)
    if start is not None:
        qs = qs.filter(sale__date__gte=start)
    rows = qs.values(key).annotate(
        amount=Sum(RETURN_AMOUNT), cost=Sum(RETURN_COST, filter=Q(restock=True))
    )
    return {
        r[key]: (r["amount"] or Decimal("0"), r["cost"] or Decimal("0")) for r in rows
    }


def _monthly_series(sales, months=6):
    """Savdo va foyda — oxirgi `months` oy, qaytarilgan tovar ayrilgan holda."""
    today = timezone.localdate()
    buckets = []
    y, m = today.year, today.month
    for _ in range(months):
        buckets.append((y, m))
        m -= 1
        if m == 0:
            m, y = 12, y - 1
    buckets.reverse()
    start = date(buckets[0][0], buckets[0][1], 1)
    rows = (
        SaleItem.objects.filter(sale__in=sales, sale__date__gte=start)
        .annotate(mon=TruncMonth("sale__date"))
        .values("mon")
        .annotate(revenue=Sum(REVENUE), profit=Sum(PROFIT))
    )
    by_month = {(r["mon"].year, r["mon"].month): r for r in rows}
    back_rows = (
        Return.objects.filter(sale__in=sales, sale__date__gte=start)
        .annotate(mon=TruncMonth("sale__date"))
        .values("mon")
        .annotate(amount=Sum(RETURN_AMOUNT), cost=Sum(RETURN_COST, filter=Q(restock=True)))
    )
    back_by = {
        (r["mon"].year, r["mon"].month): (r["amount"] or Decimal("0"), r["cost"] or Decimal("0"))
        for r in back_rows
    }
    data = []
    for yy, mm in buckets:
        row = by_month.get((yy, mm)) or {}
        returned, returned_cost = back_by.get((yy, mm), (Decimal("0"), Decimal("0")))
        last_day = (date(yy + (mm == 12), (mm % 12) + 1, 1) - timedelta(days=1)).day
        data.append({
            "label": UZ_MONTHS_SHORT[mm - 1],
            "a": (row.get("revenue") or Decimal("0")) - returned,
            "b": (row.get("profit") or Decimal("0")) - returned + returned_cost,
            "dan": date(yy, mm, 1).isoformat(),
            "gacha": date(yy, mm, last_day).isoformat(),
        })
    return _line_chart(data)


def _period_series(sales, payments, date_from, date_to, max_points=62):
    """Savdo va tushgan pul — tanlangan davr ichida, kun bo'yicha.

    The six-month trend answers "how is the year going"; this one answers "how did THIS
    week go", which is the question the date picker is actually asking. Selling and
    collecting are drawn together on purpose: on credit terms they are different days,
    and the gap between the two lines is the business's whole problem.

    A long window is bucketed (a year of daily points is a smear, not a chart), so the
    x axis never carries more than `max_points` columns."""
    span = (date_to - date_from).days + 1
    step = 1 if span <= max_points else math.ceil(span / max_points)
    real = sales.real()
    item_rows = (
        SaleItem.objects.filter(
            sale__in=real, sale__date__gte=date_from, sale__date__lte=date_to
        )
        .values("sale__date")
        .annotate(revenue=Sum(REVENUE))
    )
    rev_by = {r["sale__date"]: r["revenue"] or Decimal("0") for r in item_rows}
    back_rows = (
        Return.objects.filter(
            sale__in=real, sale__date__gte=date_from, sale__date__lte=date_to
        )
        .values("sale__date")
        .annotate(amount=Sum(RETURN_AMOUNT))
    )
    back_by = {r["sale__date"]: r["amount"] or Decimal("0") for r in back_rows}
    pay_rows = (
        payments.filter(date__gte=date_from, date__lte=date_to)
        .values("date")
        .annotate(s=Sum(PAYMENT_NET))
    )
    paid_by = {r["date"]: r["s"] or Decimal("0") for r in pay_rows}

    data = []
    cursor = date_from
    while cursor <= date_to:
        end = min(cursor + timedelta(days=step - 1), date_to)
        days = [cursor + timedelta(days=i) for i in range((end - cursor).days + 1)]
        sold = sum((rev_by.get(d, Decimal("0")) for d in days), Decimal("0"))
        back = sum((back_by.get(d, Decimal("0")) for d in days), Decimal("0"))
        data.append({
            "label": f"{cursor.day}.{cursor.month:02d}",
            "a": sold - back,
            "b": sum((paid_by.get(d, Decimal("0")) for d in days), Decimal("0")),
            "dan": cursor.isoformat(),
            "gacha": end.isoformat(),
        })
        cursor = end + timedelta(days=1)
    chart = _line_chart(data)
    chart["step"] = step
    return chart


def _spark_points(values, width=118.0, height=30.0, pad=3.0):
    """Scale a numeric series into an SVG polyline points string for a KPI
    sparkline. A flat or empty series renders as a centred flat line."""
    nums = [float(v or 0) for v in values]
    n = len(nums)
    if n == 0:
        return ""
    lo, hi = min(nums), max(nums)
    span = hi - lo
    inner_w = width - 2 * pad
    inner_h = height - 2 * pad
    pts = []
    for i, v in enumerate(nums):
        x = pad + (inner_w * i / (n - 1) if n > 1 else inner_w / 2)
        frac = (v - lo) / span if span else 0.5   # higher value → higher on screen
        y = pad + (1 - frac) * inner_h
        pts.append(f"{round(x, 1)},{round(y, 1)}")
    return " ".join(pts)


def _kpi_sparklines(flow, scoped, clients_q, months=6):
    """Six-month trend for each dashboard KPI as sparkline point strings. Uses the
    same rep/client/method scoping as the rest of the dashboard (date window aside,
    since a sparkline shows the longer trend, not just the selected period)."""
    today = timezone.localdate()
    buckets = []
    y, m = today.year, today.month
    for _ in range(months):
        buckets.append((y, m))
        m -= 1
        if m == 0:
            m, y = 12, y - 1
    buckets.reverse()
    start = date(buckets[0][0], buckets[0][1], 1)

    item_rows = (
        SaleItem.objects.filter(sale__in=flow, sale__date__gte=start)
        .annotate(mon=TruncMonth("sale__date"))
        .values("mon")
        .annotate(revenue=Sum(REVENUE), profit=Sum(PROFIT))
    )
    rev_by = {(r["mon"].year, r["mon"].month): r["revenue"] or 0 for r in item_rows}
    prof_by = {(r["mon"].year, r["mon"].month): r["profit"] or 0 for r in item_rows}

    cnt_rows = (
        flow.filter(date__gte=start).annotate(mon=TruncMonth("date"))
        .values("mon").annotate(c=Count("pk"))
    )
    cnt_by = {(r["mon"].year, r["mon"].month): r["c"] for r in cnt_rows}

    cli_rows = (
        clients_q.filter(created_at__date__gte=start)
        .annotate(mon=TruncMonth("created_at"))
        .values("mon").annotate(c=Count("pk"))
    )
    cli_by = {(r["mon"].year, r["mon"].month): r["c"] for r in cli_rows}

    # In so'm, like the KPI above it. It used to plot the COUNT of open receipts under
    # a figure written in money, so a month of many small debts towered over a month of
    # one huge one.
    debt_by = {}
    for row in scoped.outstanding().filter(date__gte=start).values("date", "remaining"):
        key = (row["date"].year, row["date"].month)
        debt_by[key] = debt_by.get(key, Decimal("0")) + (row["remaining"] or Decimal("0"))

    revenue, profit, avg, clients, debt = [], [], [], [], []
    for yy, mm in buckets:
        rev = float(rev_by.get((yy, mm), 0))
        cnt = cnt_by.get((yy, mm), 0)
        revenue.append(rev)
        profit.append(float(prof_by.get((yy, mm), 0)))
        avg.append(rev / cnt if cnt else 0)
        clients.append(cli_by.get((yy, mm), 0))
        debt.append(float(debt_by.get((yy, mm), 0)))

    return {
        "revenue": _spark_points(revenue),
        "profit": _spark_points(profit),
        "avg": _spark_points(avg),
        "clients": _spark_points(clients),
        "debt": _spark_points(debt),
        # The same series as plain numbers, for the ApexCharts sparklines that
        # replace the SVG polylines once the page's script has loaded.
        "values": {
            "labels": [UZ_MONTHS_SHORT[mm - 1] for _, mm in buckets],
            "revenue": revenue,
            "profit": profit,
            "avg": avg,
            "clients": clients,
            "debt": debt,
            "count": [cnt_by.get(b, 0) for b in buckets],
        },
    }


def _previous_window(date_from, date_to):
    """The window the dashboard compares against, and how to say so.

    Month-to-date (the default: the 1st to some day of one month) is compared with the
    same days of the month before — 1–20 November against 1–20 October — because the
    days just before it are the tail of last month, a different trading rhythm. Any
    other window is compared with the equally long stretch right before it."""
    if date_from.day == 1 and date_from.year == date_to.year and date_from.month == date_to.month:
        prev_last = date_from - timedelta(days=1)
        prev_from = prev_last.replace(day=1)
        prev_to = prev_last.replace(day=min(date_to.day, prev_last.day))
        return prev_from, prev_to, "o'tgan oyning shu kunlariga nisbatan"
    span = (date_to - date_from).days + 1
    prev_to = date_from - timedelta(days=1)
    prev_from = prev_to - timedelta(days=span - 1)
    return prev_from, prev_to, f"oldingi {span} kunga nisbatan"


def _change(current, previous):
    """Percent change for a KPI badge, or None when there is nothing to compare with
    (a zero base has no meaningful percentage)."""
    current = Decimal(current or 0)
    previous = Decimal(previous or 0)
    if previous == 0:
        return None
    pct = float((current - previous) / abs(previous) * 100)
    return {"pct": round(abs(pct)), "up": pct >= 0, "flat": abs(pct) < 0.5}


def _upcoming_dues(open_sales, today, days=7, limit=6):
    """Debts that fall due in the next `days` days, one row per client: the money to
    chase this week, before it turns into an overdue figure."""
    soon = open_sales.filter(
        debt_deadline__gte=today, debt_deadline__lte=today + timedelta(days=days)
    ).select_related("client")
    by_client = {}
    total = Decimal("0")
    for sale in soon:
        rem = sale.remaining or Decimal("0")
        if rem <= 0:
            continue
        total += rem
        row = by_client.get(sale.client_id)
        if row is None:
            row = by_client[sale.client_id] = {
                "client_id": sale.client_id, "name": sale.client.name,
                "amount": Decimal("0"), "deadline": sale.debt_deadline, "count": 0,
            }
        row["amount"] += rem
        row["count"] += 1
        row["deadline"] = min(row["deadline"], sale.debt_deadline)
    rows = sorted(by_client.values(), key=lambda r: (r["deadline"], -r["amount"]))
    for row in rows:
        row["days_left"] = (row["deadline"] - today).days
    return {"rows": rows[:limit], "total": total, "clients": len(rows), "days": days}


def _dashboard_charts(context):
    """Everything the dashboard's ApexCharts draw, as plain JSON-safe numbers.

    The server still renders every chart as SVG (so the page reads fine before or
    without the script); this is the same data, handed to `json_script` for the
    richer client-side charts. Colours stay CSS expressions — the script resolves
    them against the live theme, so dark mode follows without a reload."""
    def _series(chart):
        return [
            {"label": r["label"], "a": float(r["a"]), "b": float(r["b"]),
             "dan": r["dan"], "gacha": r["gacha"]}
            for r in chart["rows"]
        ]

    def _segments(donut):
        return [
            {"key": s["key"], "label": s["label"], "value": float(s["total"]),
             "color": s["color"]}
            for s in donut["segments"]
        ]

    return {
        "daily": _series(context["daily"]),
        "monthly": _series(context["monthly"]),
        "sparks": context["sparks"]["values"],
        "aging": _segments(context["debt"]["aging_donut"]),
        "methods": _segments(context["donut"]),
    }


def _short_money(value):
    """Compact so'm label (e.g. 44.4 mln) for tight spaces like a donut centre."""
    v = float(value or 0)
    if v >= 1e9:
        return f"{v / 1e9:.1f} mlrd"
    if v >= 1e6:
        return f"{v / 1e6:.1f} mln"
    if v >= 1e3:
        return f"{v / 1e3:.0f} ming"
    return f"{v:.0f}"


def _donut(items):
    """Build donut-ready arc segments from (key, label, amount, color) tuples: each
    segment carries the stroke-dasharray/offset that draws its slice of the ring.
    `key` is an optional cross-filter handle (e.g. a payment method) — may be None."""
    grand = sum((amount for _, _, amount, _ in items), Decimal("0"))
    radius = 56.0
    circumference = 2 * math.pi * radius
    segments = []
    cursor = 0.0
    for key, label, amount, color in items:
        frac = float(amount / grand) if grand else 0.0
        length = frac * circumference
        segments.append({
            "key": key,
            "label": label,
            "total": amount,
            "color": color,
            "pct": round(frac * 100, 1),
            "dash": round(length, 2),
            "gap": round(circumference - length, 2),
            "offset": round(-cursor, 2),
        })
        cursor += length
    return {
        "segments": segments,
        "grand": grand,
        "grand_short": _short_money(grand),
        "radius": radius,
    }


def _payment_donut(till):
    """How the money that came in during the window was taken, from the kassa page's
    own till figures (`_currency_till`), so both pages split the same sum.

    It used to be built from the payments attached to the window's SALES, which is a
    different thing entirely and quietly wrong three ways over: a debt paid this month
    against last month's receipt fell outside it, an advance the client deposited was
    missing (it hangs off no sale), and the same advance was then counted again when it
    was spent. On one August in the live data that read 905 mln against the 1 282 mln
    the till actually took."""
    palette = [
        ("cash", "Naqd", till["cash"], "var(--accent)"),
        ("card", "Karta", till["card"], "var(--success)"),
        ("transfer", "Bank o'tkazmasi", till["bank"], "var(--warning)"),
    ]
    return _donut(palette)


def _debt_overview(sales, aging_filter=None, top=5):
    """Outstanding receivables split into aging buckets (by days overdue) plus the
    biggest debtors — the dashboard's debt-at-a-glance. A company that sells heavily
    on credit needs to see which money is at risk and who to collect from first.

    `aging_filter` (a bucket key) cross-filters the top-debtors list to that bucket
    while the donut keeps showing the full split, so another bucket stays one click away."""
    today = timezone.localdate()
    open_sales = sales.outstanding().select_related("client")

    # Risk gradient: neutral (not yet due) → gold → orange → red (deeply overdue).
    aging_defs = [
        ("current", "Muddati kelmagan", "color-mix(in srgb, var(--accent) 45%, var(--surface))"),
        ("d1_7", "1–7 kun kechikkan", "var(--warning)"),
        ("d8_30", "8–30 kun kechikkan", "color-mix(in srgb, var(--warning) 45%, var(--danger))"),
        ("d30", "30+ kun kechikkan", "var(--danger)"),
    ]
    aging = [{"key": key, "label": lbl, "color": clr, "amount": Decimal("0"), "count": 0}
             for key, lbl, clr in aging_defs]

    clients = {}
    total = Decimal("0")
    overdue_total = Decimal("0")
    for sale in open_sales:
        rem = sale.remaining or Decimal("0")
        if rem <= 0:
            continue
        total += rem
        deadline = sale.debt_deadline
        if deadline is None or deadline >= today:
            idx = 0
        else:
            overdue_days = (today - deadline).days
            overdue_total += rem
            idx = 1 if overdue_days <= 7 else 2 if overdue_days <= 30 else 3
        aging[idx]["amount"] += rem
        aging[idx]["count"] += 1

        # The donut sees every receipt; the debtor list only the selected bucket.
        if aging_filter and aging[idx]["key"] != aging_filter:
            continue
        debtor = clients.get(sale.client_id)
        if debtor is None:
            debtor = clients[sale.client_id] = {
                "client_id": sale.client_id, "name": sale.client.name,
                "amount": Decimal("0"), "overdue": False,
            }
        debtor["amount"] += rem
        if deadline is not None and deadline < today:
            debtor["overdue"] = True

    grand = total or Decimal("1")
    for bucket in aging:
        bucket["pct"] = round(float(bucket["amount"] / grand) * 100, 2)

    # Draw the aging split as a donut (always the full picture), then fold each
    # bucket's receipt count back onto its arc segment for the legend.
    aging_donut = _donut([(b["key"], b["label"], b["amount"], b["color"]) for b in aging])
    for segment, bucket in zip(aging_donut["segments"], aging):
        segment["count"] = bucket["count"]
        segment["active"] = aging_filter == bucket["key"]

    top_debtors = sorted(clients.values(), key=lambda d: d["amount"], reverse=True)[:top]
    peak = max((d["amount"] for d in top_debtors), default=Decimal("1")) or Decimal("1")
    for debtor in top_debtors:
        debtor["pct"] = round(float(debtor["amount"] / peak) * 100, 2)

    return {
        "aging": aging,
        "aging_donut": aging_donut,
        "top_debtors": top_debtors,
        "selected": aging_filter,
        "total": total,
        "overdue_total": overdue_total,
        "overdue_pct": round(float(overdue_total / grand) * 100, 1),
    }



def _top_clients(sales, limit=5):
    """Top clients by revenue within the given (already-scoped) sales, after returns.

    The netting is not cosmetic here: a client who takes a lorry-load and sends half of
    it back is not the biggest buyer of the month, and ranking them as one sends the
    seller chasing the wrong door."""
    rows = list(
        SaleItem.objects.filter(sale__in=sales.values("pk"))
        .values("sale__client_id", "sale__client__name")
        .annotate(total=Sum(REVENUE))
    )
    backs = _returns_by(sales, "sale__client_id")
    for row in rows:
        returned, _ = backs.get(row["sale__client_id"], (Decimal("0"), Decimal("0")))
        row["total"] = (row["total"] or Decimal("0")) - returned
    # Ranked only after the deduction, so a heavily returned sale cannot hold a place
    # it no longer earns.
    rows.sort(key=lambda r: r["total"], reverse=True)
    rows = [r for r in rows[:limit] if r["total"] > 0]
    peak = max((r["total"] for r in rows), default=Decimal("1")) or Decimal("1")
    for row in rows:
        row["name"] = row["sale__client__name"]
        row["client_id"] = row["sale__client_id"]
        row["pct"] = round(float(row["total"] / peak * 100), 2)
    return rows


def _whole_som(value):
    """A so'm figure rounded to the unit the card actually prints it in.

    Percentage bank fees leave hundredths behind, so a drawer that is to all purposes
    empty can hold −0.01 — which the page then renders as “-0”, a minus sign in front
    of nothing. Rounding here shows the number the card would print anyway, with its
    sign telling the truth. The kassa page keeps the unrounded figure: that is where
    the till is reconciled to the tiyin."""
    rounded = Decimal(value or 0).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return rounded + Decimal("0")          # Decimal("-0") → Decimal("0")


def _seller_scoreboard(date_from, date_to):
    """One row per seller for the selected window: what they sold, what they collected,
    what they spent, what they earned, and what is still owed to them.

    The kassa page's table answers "where does each seller stand right now" — every
    column there is a standing total. This one answers "how did they do in THIS window",
    which is the question the date picker asks and the dashboard could not answer at
    all. Debt is the one column that stays a snapshot: a receivable is owed today
    whatever dates are on screen, so pretending otherwise would invent a figure."""
    real = Sale.objects.real().filter(date__gte=date_from, date__lte=date_to)
    window = {"date__gte": date_from, "date__lte": date_to}
    rows = {}

    def row(uid):
        return rows.setdefault(uid, {
            "uid": uid, "revenue": Decimal("0"), "kg": Decimal("0"),
            "received": Decimal("0"), "received_usd": Decimal("0"),
            "expenses": Decimal("0"), "profit": Decimal("0"), "debt": Decimal("0"),
        })

    for r in SaleItem.objects.filter(sale__in=real).values("sale__sales_rep").annotate(
        som=Sum(REVENUE), kg=Sum(ITEM_WEIGHT_KG)
    ):
        entry = row(r["sale__sales_rep"])
        entry["revenue"] += r["som"] or Decimal("0")
        entry["kg"] += r["kg"] or Decimal("0")
    for r in Return.objects.filter(sale__in=real).values("sale__sales_rep").annotate(
        som=Sum(RETURN_AMOUNT), kg=Sum(RETURN_WEIGHT_KG)
    ):
        entry = row(r["sale__sales_rep"])
        entry["revenue"] -= r["som"] or Decimal("0")
        entry["kg"] -= r["kg"] or Decimal("0")
    # So'm drawer only, exactly like the "Tushgan pul" KPI and the kassa page's kirim:
    # a dollar payment is money in another drawer, and adding its so'm value here would
    # make the table's column disagree with the card above it. Dollars get their own
    # sub-line instead.
    received = Payment.objects.till_income().filter(**window)
    for r in received.filter(currency=Payment.Currency.UZS).values("created_by").annotate(
        s=Sum(PAYMENT_NET)
    ):
        row(r["created_by"])["received"] += r["s"] or Decimal("0")
    for r in received.filter(currency=Payment.Currency.USD).values("created_by").annotate(
        s=Sum("amount_original")
    ):
        row(r["created_by"])["received_usd"] = r["s"] or Decimal("0")
    for r in Expense.objects.filter(**window).values("created_by").annotate(s=Sum("amount")):
        row(r["created_by"])["expenses"] += r["s"] or Decimal("0")
    for uid, earned in _realized_profit_by_seller(date_from, date_to).items():
        row(uid)["profit"] += earned
    # Snapshot, deliberately unbounded by the window (see the docstring).
    for r in Sale.objects.outstanding().values("sales_rep", "remaining"):
        row(r["sales_rep"])["debt"] += r["remaining"] or Decimal("0")

    names = User.objects.in_bulk(rows.keys())
    result = []
    for uid, r in rows.items():
        user = names.get(uid)
        if user is None:
            continue
        r["name"] = str(user)
        r["net"] = r["profit"] - r["expenses"]
        result.append(r)
    result.sort(key=lambda r: (r["revenue"], r["received"]), reverse=True)
    return result


def dashboard(request):
    today = timezone.localdate()
    # The period drives every "flow" figure; it defaults to month-to-date.
    date_from = _parse_date(request.GET.get("dan")) or today.replace(day=1)
    date_to = _parse_date(request.GET.get("gacha")) or today
    if date_to < date_from:
        date_from, date_to = date_to, date_from

    # Cross-filters set by clicking a chart element (or the drawer). Rep is
    # admin/manager-only; rep+client scope the whole dashboard, the date window and
    # payment method only the sales "flows" (debt is a method-independent snapshot).
    filters = {key: request.GET.get(key, "") for key in ("rep", "client", "method", "aging")}
    rep_id = filters["rep"] if (filters["rep"].isdigit() and request.user.can_see_all_records) else ""
    client_id = filters["client"] if filters["client"].isdigit() else ""
    method = filters["method"] if filters["method"] in Payment.Method.values else ""
    aging = filters["aging"] if filters["aging"] in ("current", "d1_7", "d8_30", "d30") else ""

    scoped = Sale.objects.visible_to(request.user)
    if rep_id:
        scoped = scoped.filter(sales_rep_id=rep_id)
    if client_id:
        scoped = scoped.filter(client_id=client_id)
    # `flow` narrows the sales set by payment method for the flow figures, but debt
    # keeps using `scoped` — an unpaid receipt has no payment row of any method.
    flow = scoped.filter(payments__method=method).distinct() if method else scoped
    # Opening-balance carry-overs are receivables, not sales — keep them out of the
    # period revenue/count/recent figures (debt below still uses `scoped`, with them in).
    period = flow.filter(date__gte=date_from, date__lte=date_to).real()

    def _margin(t):
        rev = t["revenue"] or 0
        return (t["profit"] or 0) / rev * 100 if rev else 0

    period_totals = _sale_totals(period)
    period_count = period.count()
    period_revenue = period_totals["revenue"] or 0
    avg_check = period_revenue / period_count if period_count else 0

    # Debt is a live snapshot: rep/client scoped, but never date-scoped — an old
    # receipt is still owed today regardless of the selected window.
    open_sales = scoped.outstanding()
    debt_total = _outstanding_balance(open_sales)
    overdue_sales = open_sales.filter(debt_deadline__lt=today)
    overdue_count = overdue_sales.count()
    overdue_total = _outstanding_balance(overdue_sales)
    overdue_clients = overdue_sales.values("client").distinct().count()

    # New clients acquired in the period (owner-scoped when a rep is selected).
    new_clients_q = _visible_clients(request.user)
    if rep_id:
        new_clients_q = new_clients_q.filter(owner_id=rep_id)
    new_clients = new_clients_q.filter(
        created_at__date__gte=date_from, created_at__date__lte=date_to
    ).count()

    recent_sales = (
        period.select_related("client", "sales_rep")
        .prefetch_related("items__product")
        .with_totals()
        .order_by("-date", "-created_at")[:8]
    )

    # Shared toolbar / drawer plumbing (rep + client chips, the date-range picker).
    clients = _visible_clients(request.user).order_by("name")
    reps = (
        User.objects.filter(is_active=True).order_by("first_name", "username")
        if request.user.can_see_all_records
        else None
    )
    client_obj = clients.filter(pk=client_id).first() if client_id else None
    rep_obj = reps.filter(pk=rep_id).first() if reps and rep_id else None

    # Sof foyda — deliberately the KASSA page's figure and not this page's own: profit
    # recognised as the money is collected (a sale's takings cover its tannarx first),
    # less the period's expenses. The "Foyda" KPI beside it is the other reading — what
    # the goods sold in the window earned, paid for or not — and the two are meant to be
    # read together: what was earned, and what is left after the till's outgoings.
    # Same scope rule as the kassa page: a seller sees their own, an admin sees everyone
    # unless they pick a rep. Neither the client nor the payment-method cross-filter
    # reaches it — an expense belongs to nobody's client — so the card says so when one
    # of those is on rather than quietly showing an unfiltered figure.
    net_rep = rep_obj or (None if request.user.can_see_all_records else request.user)
    # One call carries every money figure the page shows outside the sales flow —
    # collected, spent, in the drawer, owed to production — all from the kassa page's
    # own helper, so the two pages cannot drift apart.
    till = _kassa_summary(date_from, date_to, rep=net_rep)
    realized_profit, period_expenses, net_profit = _kassa_net_profit(
        date_from, date_to, net_rep
    )

    # The same four headline figures for the comparison window, worked out by the very
    # same helpers so a change badge never compares two different definitions.
    prev_from, prev_to, compare_label = _previous_window(date_from, date_to)
    prev_totals = _sale_totals(flow.filter(date__gte=prev_from, date__lte=prev_to).real())
    prev_received = _kassa_summary(prev_from, prev_to, rep=net_rep)["som"]["income"]
    prev_net = _kassa_net_profit(prev_from, prev_to, net_rep)[2]
    # Payments as the till counts them: what actually arrived in the window, in the
    # seller's own scope. Feeds both the day-by-day chart and the method donut.
    till_payments = Payment.objects.till_income().filter(currency=Payment.Currency.UZS)
    if net_rep is not None:
        till_payments = till_payments.filter(created_by=net_rep)
    if client_id:
        till_payments = till_payments.filter(
            Q(client_id=client_id) | Q(sale__client_id=client_id)
        )

    method_labels = dict(Payment.Method.choices)
    aging_labels = {
        "current": "Muddati kelmagan", "d1_7": "1–7 kun kechikkan",
        "d8_30": "8–30 kun kechikkan", "d30": "30+ kun kechikkan",
    }
    filters["dan"] = date_from.isoformat()
    filters["gacha"] = date_to.isoformat()
    filters["q"] = ""
    active_filters = _filter_chips(request, [
        {"param": "rep", "label": "Sotuvchi", "value": str(rep_obj) if rep_obj else ""},
        {"param": "client", "label": "Mijoz", "value": client_obj.name if client_obj else ""},
        {"param": "method", "label": "To'lov usuli", "value": method_labels.get(method, "")},
        {"param": "aging", "label": "Qarz muddati", "value": aging_labels.get(aging, "")},
    ])

    context = {
        "monthly": _monthly_series(flow),
        "daily": _period_series(flow, till_payments, date_from, date_to),
        "sparks": _kpi_sparklines(flow, scoped, new_clients_q),
        "donut": _payment_donut(till["som"]),
        "debt": _debt_overview(scoped, aging_filter=aging),
        "top_clients": _top_clients(period),
        # Admins and managers get the per-seller comparison; a seller has only their
        # own row, which the KPIs above already are.
        "scoreboard": (
            _seller_scoreboard(date_from, date_to)
            if request.user.can_see_all_records and not rep_id else None
        ),
        "recent_sales": recent_sales,
        "period_revenue": period_revenue,
        "period_profit": period_totals["profit"] or 0,
        "period_returned": period_totals["returned"],
        "period_kg": period_totals["kg"],
        "received": till["som"]["income"],
        "received_usd": till["usd"]["income"],
        "cash_on_hand": _whole_som(till["cash"]),
        "production_debt": _whole_som(till["production_debt"]),
        "net_profit": net_profit,
        "realized_profit": realized_profit,
        "period_expenses": period_expenses,
        # The client / method cross-filters do not narrow the till-based figures.
        "net_profit_unfiltered": bool(client_id or method),
        "period_count": period_count,
        "period_margin": _margin(period_totals),
        "avg_check": avg_check,
        "new_clients": new_clients,
        "debt_total": debt_total,
        "overdue_count": overdue_count,
        "overdue_total": overdue_total,
        "overdue_clients": overdue_clients,
        "filters": filters,
        "reps": reps,
        "clients": clients,
        "active_filters": active_filters,
        "has_filters": bool(active_filters),
        "filter_count": len(active_filters),
        "filter_url": reverse("dashboard"),
        "date_from": date_from,
        "date_to": date_to,
        "range_days": (date_to - date_from).days + 1,
        "is_single_day": date_from == date_to,
        "is_today": date_from == today and date_to == today,
        "prev_from": (date_from - timedelta(days=1)).isoformat(),
        "prev_to": (date_to - timedelta(days=1)).isoformat(),
        "next_from": (date_from + timedelta(days=1)).isoformat(),
        "next_to": (date_to + timedelta(days=1)).isoformat(),
        "today_iso": today.isoformat(),
    }
    # Money collected against money sold in the window. Old debts paid now count
    # too, so it can pass 100% — the bar is capped, the figure is not.
    received_som = context["received"] or 0
    context["collect_pct"] = (
        float(received_som) / float(period_revenue) * 100 if period_revenue else None
    )
    context["collect_bar"] = min(context["collect_pct"] or 0, 100)
    context["changes"] = {
        "revenue": _change(period_revenue, prev_totals["revenue"]),
        "received": _change(context["received"], prev_received),
        "profit": _change(context["period_profit"], prev_totals["profit"]),
        "net": _change(net_profit, prev_net),
    }
    context["compare_label"] = compare_label
    context["compare_range"] = (prev_from, prev_to)
    context["upcoming"] = _upcoming_dues(open_sales, today)
    context["charts"] = _dashboard_charts(context)
    return render(request, "crm/dashboard.html", context)


# --- Clients ------------------------------------------------------------------

def _client_rows(request):
    """The Mijozlar rows for the current search: every visible client with their
    advance and open debt attached. Shared by the page and its Excel export."""
    clients = (
        _visible_clients(request.user)
        # Real sales only: an opening carry-over is a balance moved into the CRM, not
        # a receipt written here, so it is not one of the client's sales. Its date is
        # a different matter — see `_last_sale_map`.
        .annotate(sale_count=Count("sales", filter=Q(sales__is_opening=False)))
        .order_by("name")
    )
    q = request.GET.get("q", "").strip()
    if q:
        # Broad match: name, company, phone (formatting ignored), location, notes,
        # or responsible employee — so "sergeli" finds every client in that district
        # and "901234567" finds the one whose number is stored as "+998 90 123 45 67".
        clients = _client_search(clients, q, extra=(
            Q(notes__icontains=q)
            | Q(owner__first_name__icontains=q)
            | Q(owner__last_name__icontains=q)
            | Q(owner__username__icontains=q)
        )).distinct()
    # Advance (prepaid) balance per client, batched in one query. A seller sees their own
    # till's balance; an admin/manager sees the client's total across every seller's till.
    scope = None if request.user.can_see_all_records else request.user
    rows = list(clients)
    pks = [c.pk for c in rows]
    adv_map = _advance_balance_map(pks, scope)
    debt_map = _client_debt_map(request.user)
    sale_map = _last_sale_map(request.user, pks)
    pay_map = _last_payment_map(request.user, pks)
    # A deposit fully spent on receipts leaves a zero balance but is still a row that
    # may need fixing, so the Avans cell has to stay clickable for those clients too —
    # a mistyped figure is not unreachable just because sales already ate it.
    with_moves = set(
        _advance_move_qs(request.user)
        .filter(client__in=pks)
        .values_list("client", flat=True)
        .distinct()
    )
    for c in rows:
        c.advance = adv_map.get(c.pk, Decimal("0"))
        c.has_advance_moves = c.pk in with_moves
        c.debt = debt_map.get(c.pk, Decimal("0"))
        c.last_sale = sale_map.get(c.pk)
        c.last_payment = pay_map.get(c.pk)
    # Clients holding an advance float to the top (biggest first), then everyone by name.
    rows.sort(key=lambda c: (0 if c.advance > 0 else 1, -c.advance, c.name.lower()))
    return rows, q


def _client_debt_map(user):
    """{client_pk: open debt} across the sales the user may see, in one query."""
    agg = (
        Sale.objects.visible_to(user).outstanding()
        .values("client").annotate(owed=Sum("remaining"))
    )
    return {r["client"]: r["owed"] or Decimal("0") for r in agg}


def _last_sale_map(user, client_pks):
    """{client_pk: date they last took goods}, in one query.

    Opening carry-overs count here, unlike everywhere else: `redate_opening_debts`
    dates each one on the client's ОЛДИ — the day they last took goods before
    go-live — so for a client whose trading predates the CRM that receipt is the
    answer, and most of today's debtors have no other sale. It costs nothing for the
    rest: an opening balance is always older than their real sales, so Max() still
    lands on the last real shipment."""
    qs = Sale.objects.visible_to(user).filter(client__in=client_pks)
    return {
        r["client"]: r["last"] for r in qs.values("client").annotate(last=Max("date"))
    }


def _last_payment_map(user, client_pks):
    """{client_pk: date they last handed money over}, in two queries.

    Only money coming IN from the client counts: what was paid on a receipt (sale /
    debt) and advance deposits. Spending advance credit (advance_used) is not a new
    payment — that cash arrived on the deposit's own date, which is the one worth
    showing — and return credits / refunds move money the other way. Advances marked
    `is_opening` are dropped too: their cash was taken in earlier and the row carries
    the day it was written up, not the day the client handed anything over, so it says
    nothing about when they last actually paid. The same flag on a receipt's payment
    marks a debt that was cleared, not paid (DEBT_CLEAR_NOTE) — no money there either."""
    on_sales = Payment.objects.filter(
        sale__client__in=client_pks, kind__in=(Payment.Kind.SALE, Payment.Kind.DEBT),
        is_opening=False,
    )
    advances = Payment.objects.filter(
        client__in=client_pks, sale__isnull=True,
        kind=Payment.Kind.ADVANCE_IN, is_opening=False,
    )
    if not user.can_see_all_records:
        # Same scoping as everywhere else: a seller sees their own receipts and the
        # advances they took into their own till.
        on_sales = on_sales.filter(sale__sales_rep=user)
        advances = advances.filter(created_by=user)
    last = {}
    # A payment hangs off either the sale's client or the client directly, so the two
    # sides are aggregated separately and the later date wins.
    for qs, key in ((on_sales, "sale__client"), (advances, "client")):
        for row in qs.values(key).annotate(last=Max("date")):
            pk, when = row[key], row["last"]
            if when and (pk not in last or when > last[pk]):
                last[pk] = when
    return last


def _client_activity(user, client):
    """(last took goods, last paid) for one client — the pair the qarz and tarix
    pages lead with, read through the same maps the list pages use so one client's
    dates never disagree with the row they came from."""
    pks = [client.pk]
    return (
        _last_sale_map(user, pks).get(client.pk),
        _last_payment_map(user, pks).get(client.pk),
    )


def client_list(request):
    rows, q = _client_rows(request)
    # Headline KPIs over the whole (search-filtered) set, not just the current page.
    total_advance = sum((c.advance for c in rows), Decimal("0"))
    advance_clients = sum(1 for c in rows if c.advance > 0)
    page = Paginator(rows, 25).get_page(request.GET.get("page"))
    export_qs = request.GET.urlencode()
    return render(request, "crm/client_list.html", {
        "page": page,
        "q": q,
        "total_clients": len(rows),
        "total_advance": total_advance,
        "advance_clients": advance_clients,
        "export_url": reverse("client_export") + (f"?{export_qs}" if export_qs else ""),
    })


def client_export(request):
    """Excel (.xlsx) of the client list as searched — one row per client."""
    rows, _ = _client_rows(request)
    headers = [
        "Ismi", "Kompaniya", "Telefon", "Manzil", "Mas'ul xodim",
        "Avans (so'm)", "Qarz (so'm)", "Sotuvlar soni",
        "Oxirgi yuk olgan", "Oxirgi to'lov", "Izoh",
    ]
    data = [
        [
            c.name,
            c.company,
            c.phone,
            c.address,
            str(c.owner) if c.owner else "",
            float(c.advance),
            float(c.debt),
            c.sale_count,
            c.last_sale.strftime("%d.%m.%Y") if c.last_sale else "",
            c.last_payment.strftime("%d.%m.%Y") if c.last_payment else "",
            c.notes,
        ]
        for c in rows
    ]
    number_formats = {6: "#,##0.00", 7: "#,##0.00"}
    return _xlsx_response("mijozlar.xlsx", "Mijozlar", headers, data, number_formats)


def client_create(request):
    form = ClientForm(
        request.POST or None, user=request.user,
        initial=_acting_initial(request, "owner"),
    )
    if request.method == "POST":
        if form.is_valid():
            client = form.save(commit=False)
            # Admins/managers pick the seller on the form; sellers' clients are always
            # owned by themselves.
            if not client.owner_id:
                client.owner = request.user
            client.save()
            form.save_phones(client)
            form.save_shops(client)
            AuditLog.record(
                request.user, AuditLog.Action.CREATE, "Mijoz", client.pk,
                f"{client.name} qo'shildi (mas'ul: {client.owner})",
            )
            messages.success(request, f"“{client.name}” mijozi qo'shildi.")
            return form_success(request, reverse("client_list"))
        return form_response(request, form, "Yangi mijoz", invalid=True)
    return form_response(request, form, "Yangi mijoz")


def client_quick_create(request):
    """Create a client inline (from the sale form) and return it as JSON.

    Guards against accidental duplicates: an existing same-name client is
    reported back (409) so the caller can reuse it, unless allow_duplicate is set.

    A seller's new client is their own. An admin/manager adds it for the seller
    picked on the form it was opened from (`seller`) — without one there is nobody
    whose client it would be, so it is refused rather than left owned by the admin.
    """
    if request.method != "POST":
        return JsonResponse({"error": "POST kerak"}, status=405)
    name = request.POST.get("name", "").strip()
    if not name:
        return JsonResponse({"error": "Ism kiritilishi shart"}, status=400)
    owner = request.user
    if request.user.can_see_all_records:
        seller_pk = request.POST.get("seller", "")
        owner = (
            sellers_queryset().filter(pk=seller_pk).first() if seller_pk.isdigit() else None
        )
        if owner is None:
            return JsonResponse({"error": "Avval sotuvchini tanlang"}, status=400)
    if not request.POST.get("allow_duplicate"):
        dup = Client.find_duplicate(request.user, name)
        if dup:
            return JsonResponse(
                {
                    "error": f"“{dup.name}” allaqachon bor",
                    "duplicate": True,
                    "existing": {"id": dup.pk, "text": dup.name},
                },
                status=409,
            )
    client = Client.objects.create(
        name=name, phone=request.POST.get("phone", "").strip(), owner=owner
    )
    AuditLog.record(
        request.user, AuditLog.Action.CREATE, "Mijoz", client.pk,
        f"{client.name} (sotuv oynasidan tez qo'shildi){_on_behalf(request.user, owner)}",
    )
    return JsonResponse({"id": client.pk, "text": client.name, "owner": owner.pk})


def client_location(request, pk):
    """The mijoz's joylashuv on a map, with every way of passing it on.

    Scoped like every other client page: a seller only reaches their own mijozlar.
    The share text is built here once, so the native Ulashish sheet and the
    Telegram / WhatsApp / SMS fallbacks all send the same words."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    if not client.has_location:
        raise Http404("Mijozning joylashuvi kiritilmagan")
    lines = [client.name]
    if client.company:
        lines.append(client.company)
    if client.address:
        lines.append(client.address)
    if client.phone:
        lines.append(client.phone)
    links = [f"Google: {client.google_maps_url}", f"Yandex: {client.yandex_maps_url}"]
    share_text = "\n".join(lines + links)
    template = ("crm/_client_location_modal.html" if is_ajax(request)
                else "crm/client_location.html")
    return render(request, template, {
        "client": client, "title": f"Joylashuv · {client.name}",
        "share_text": share_text,
        # Telegram's share page takes the link apart from the words and shows it
        # first, so the Google link goes in `url` and the rest in `text`.
        "telegram_url": "https://t.me/share/url?" + urlencode({
            "url": client.google_maps_url, "text": "\n".join(lines + links[1:])},
            quote_via=quote),
        "whatsapp_url": "https://wa.me/?" + urlencode({"text": share_text}, quote_via=quote),
        # `?&body=` rather than `?body=`: the one form both iOS and Android read.
        "sms_url": "sms:?&" + urlencode({"body": share_text}, quote_via=quote),
    })


def geo_parse(request):
    """The point in a pasted link or coordinates, as JSON — so the picker can show
    the pin before the form is saved. The form reads the box again on save; this
    is only the preview."""
    try:
        point = resolve_location(request.GET.get("q", ""))
    except LocationError as err:
        return JsonResponse({"error": str(err)}, status=400)
    if point is None:
        return JsonResponse({"error": "Bo'sh"}, status=400)
    lat, lng = point
    return JsonResponse({"lat": float(lat), "lng": float(lng),
                         "text": f"{lat.normalize():f}, {lng.normalize():f}"})


def _unique_product_sku(name):
    """A short, unique SKU derived from the product name (auto-assigned on a quick
    add; the admin can rename it later)."""
    base = "".join(c for c in name.upper() if c.isalnum())[:8] or "MHS"
    sku, i = base, 1
    while Product.objects.filter(sku=sku).exists():
        i += 1
        sku = f"{base}{i}"
    return sku


def product_quick_create(request):
    """Create a product inline (from the receipt form) so a seller can log goods for
    a product the admin hasn't defined yet. Returns it as JSON. A same-name product
    is reported back (409) so the caller can reuse it, unless allow_duplicate is set."""
    if request.method != "POST":
        return JsonResponse({"error": "POST kerak"}, status=405)
    name = (request.POST.get("name") or "").strip()
    if not name:
        return JsonResponse({"error": "Nom kiriting"}, status=400)
    if not request.POST.get("allow_duplicate") and Product.objects.filter(name__iexact=name).exists():
        return JsonResponse({"duplicate": True, "error": "Bu nomli mahsulot bor"}, status=409)

    def _dec(key):
        raw = (request.POST.get(key) or "").replace(" ", "").replace(",", ".")
        try:
            return Decimal(raw) if raw else Decimal("0")
        except (ArithmeticError, ValueError):
            return Decimal("0")

    product = Product.objects.create(
        name=name, sku=_unique_product_sku(name),
        price=_dec("price"), cost_price=_dec("cost_price"),
    )
    AuditLog.record(
        request.user, AuditLog.Action.CREATE, "Mahsulot", product.pk, f"{name} (tez qo'shildi)"
    )
    return JsonResponse({"id": product.pk, "text": str(product)})


def client_edit(request, pk):
    """The client's own details — and their advance, on the same screen.

    The advance rows have nothing to do with this form and are not saved by it. They
    are here because this is the pencil: the button reached for when something about a
    client is wrong. Sending someone who opened it to fix a mistyped deposit off to
    another screen to find the same pencil again is the kind of detour that gets a
    figure left wrong instead."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    form = ClientForm(
        request.POST or None, instance=client, user=request.user, check_duplicates=False
    )
    title = f"Tahrirlash: {client.name}"
    if request.method == "POST":
        if form.is_valid():
            # What actually changed, not just "yangilandi" — a renamed client or a
            # client moved to another seller is the kind of edit a trail is kept for.
            changes = form_changes(form)
            form.save()
            summary = f"{client.name} yangilandi"
            if changes:
                summary += f" — {changes}"
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "Mijoz", client.pk, summary[:255]
            )
            messages.success(request, f"“{client.name}” mijozi yangilandi.")
            return form_reload(request, reverse("client_list"))
        return _render_client_edit(request, client, form, title, invalid=True)
    return _render_client_edit(request, client, form, title)


def _render_client_edit(request, client, form, title, invalid=False):
    context = {
        "form": form,
        "title": title,
        "client": client,
        **_client_advance_context(request, client),
    }
    if is_ajax(request):
        return render(
            request, "crm/_client_edit_modal.html", context,
            status=422 if invalid else 200,
        )
    return render(request, "crm/_client_edit_page.html", context)


def _client_delete_extras(client):
    """What goes with a client when they are deleted, as the phrases the confirm
    dialog and the audit line are built from: (records, balances). Counted across
    every seller — the whole account goes, not only the caller's side of it."""
    sales = Sale.objects.filter(client=client)
    sale_count = sales.real().count()
    opening_count = sales.count() - sale_count
    payment_count = (
        Payment.objects.filter(Q(sale__client=client) | Q(client=client))
        .distinct().count()
    )
    return_count = Return.objects.filter(sale__client=client).count()
    debt = sales.outstanding().aggregate(s=Sum("remaining"))["s"] or Decimal("0")
    advance = client_advance_balance(client)
    records = [
        f"{count} ta {label}"
        for count, label in (
            (sale_count, "sotuv"), (opening_count, "ochilish qarzi"),
            (payment_count, "to'lov"), (return_count, "qaytarish"),
        )
        if count
    ]
    balances = [
        f"{amount:,.0f} so'm {label}"
        for amount, label in ((debt, "qarz"), (advance, "avans"))
        if amount > 0
    ]
    return records, balances


@role_required(User.Role.ADMIN)  # deleting a client deletes its sales, which are admin-only
def client_delete(request, pk):
    """Delete a client outright — debt, advance and all. Their sales (with the items,
    payments and returns on them) and their advance movements go with them, so the
    till, debt and profit re-derive as if the client had never been entered. Like
    `sale_delete`, nothing is blocked: the confirm dialog spells out what will go."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    records, balances = _client_delete_extras(client)
    # Delivery loads they're in: they come out of those too (LoadItem → Client is
    # PROTECT, so a planned delivery is never emptied without being said here).
    loads = sorted(set(client.load_items.values_list("load_id", flat=True)))
    if loads:
        records = records + [f"{len(loads)} ta yukdagi qatori (Yuk " +
                             ", ".join(f"#{n}" for n in loads) + ")"]
    if request.method == "POST":
        summary = f"{client.name} o'chirildi"
        if records or balances:
            summary += f" — {', '.join(records + balances)}"
        with transaction.atomic():
            # Sale → Client is PROTECT, so the sales go first; their items, payments
            # and returns cascade. Advance movements cascade with the client itself.
            Sale.objects.filter(client=client).delete()
            client.load_items.all().delete()
            client.delete()
        AuditLog.record(
            request.user, AuditLog.Action.DELETE, "Mijoz", pk, summary[:255]
        )
        messages.success(request, f"“{client.name}” mijozi o'chirildi.")
        return form_reload(request, reverse("client_list"))
    warn = ""
    if records:
        warn += f" Unga bog'liq {', '.join(records)} ham o'chiriladi."
    if balances:
        warn += f" {' va '.join(balances)} hisobdan chiqadi."
    if warn:
        warn += " Kassa va qarz qayta hisoblanadi."
    return render_confirm(
        request,
        "Mijozni o'chirish",
        f"“{client.name}” mijozi butunlay o'chiriladi.{warn} "
        "Bu amalni qaytarib bo'lmaydi.",
        "Ha, o'chirish",
        confirm_class="btn-danger",
    )


def _render_client_transfer(request, client, form, invalid=False):
    context = {
        "form": form,
        "client": client,
        "sales_count": Sale.objects.filter(client=client).count(),
        "title": f"Mijozni o'tkazish: {client.name}",
    }
    if is_ajax(request):
        return render(
            request, "crm/_client_transfer_modal.html", context,
            status=422 if invalid else 200,
        )
    return render(request, "crm/form.html", context)


def client_transfer(request, pk):
    """Hand a client — and their whole sales history — to another seller.

    Full handover: the client's owner and every one of their sales' sales_rep
    move to the target, atomically. Sellers may transfer only clients they own
    (a non-owned client 404s via the visible-clients scope); admins/managers
    may transfer anyone's."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    if request.method == "POST":
        form = ClientTransferForm(request.POST, client=client)
        if form.is_valid():
            target = form.cleaned_data["new_owner"]
            old_owner = client.owner
            with transaction.atomic():
                moved = Sale.objects.filter(client=client).update(sales_rep=target)
                client.owner = target
                client.save(update_fields=["owner"])
                AuditLog.record(
                    request.user, AuditLog.Action.TRANSFER, "Mijoz", client.pk,
                    f"{client.name}: {old_owner} → {target} ({moved} ta sotuv)",
                )
            messages.success(
                request, f"“{client.name}” {target}ga o'tkazildi ({moved} ta sotuv)."
            )
            return form_reload(request, reverse("client_list"))
        return _render_client_transfer(request, client, form, invalid=True)
    form = ClientTransferForm(client=client)
    return _render_client_transfer(request, client, form)


# Money events on a client's account, in the order they happen. `delta` is how the
# event moved the client's debt: a sale lifts it, a payment or a return brings it
# down, and money handed back on an over-returned sale lifts it again. Advance
# deposits carry no delta — the cash is held as credit and only touches a debt
# later, as an ADVANCE_USED payment.
_PAY_EVENTS = {
    Payment.Kind.SALE: ("Sotuvda to'landi", "badge-ok", "in"),
    Payment.Kind.DEBT: ("Qarz to'lovi", "badge-ok", "in"),
    Payment.Kind.ADVANCE_USED: ("Avansdan yechildi", "badge-info", "in"),
    Payment.Kind.ADVANCE_IN: ("Avans olindi", "badge-ok", "in"),
    Payment.Kind.ADVANCE_OUT: ("Avans qaytarildi", "badge-danger", "out"),
    Payment.Kind.RETURN_CREDIT: ("Qaytarishdan kredit", "badge-shipped", "return"),
    Payment.Kind.REFUND_OUT: ("Naqd qaytarildi", "badge-danger", "out"),
    Payment.Kind.ADJUST_CREDIT: ("Narx tuzatildi — kreditga", "badge-shipped", "return"),
    Payment.Kind.ADJUST_REFUND: ("Narx tuzatildi — naqd berildi", "badge-danger", "out"),
}


def _payment_event(payment):
    """One payment as a history row. Each row counts what it actually credited the
    client with, so the running balance follows their debt: the full sum they sent
    when the seller carried the bank fee, the net when they carried it themselves."""
    label, cls, icon = _PAY_EVENTS[payment.kind]
    if payment.note.startswith(DEBT_CLEAR_NOTE):
        # Shaped like a debt payment so the balance follows it, but no money came in:
        # under its own label it stays out of the history's "to'ladi" total.
        label, cls = DEBT_CLEAR_NOTE, "badge-neutral"
    paying = payment.kind in PAYING_KINDS
    amount = payment.credited_amount
    if paying:
        delta = -amount
    elif payment.kind in (Payment.Kind.ADVANCE_IN, Payment.Kind.ADVANCE_OUT):
        # Credit moving into or out of the client's own pool. Neither touches what
        # they owe — only an advance actually spent on a receipt does that.
        delta = Decimal("0")
    else:  # a settlement kind — money owed back to the client
        delta = amount
    notes = []
    if payment.commission:
        notes.append(f"bank komissiyasi {payment.commission:,.0f}")
    if payment.currency == Payment.Currency.USD:
        notes.append(
            f"${payment.original_amount:,.2f} × {payment.exchange_rate:,.0f}"
        )
    if payment.note:
        notes.append(payment.note)
    return {
        "date": payment.date,
        "sort": (payment.date, payment.created_at),
        "label": label,
        "cls": cls,
        "icon": icon,
        "desc": payment.get_kind_display(),
        "amount": amount,
        "delta": delta,
        "method": payment.method,
        "method_label": payment.get_method_display(),
        "user": payment.created_by,
        "note": " · ".join(notes),
        "url": reverse("sale_detail", args=[payment.sale_id]) if payment.sale_id else "",
    }


def _client_events(request, client):
    """A client's whole money history, oldest first, with a running debt balance.

    Sales, payments and returns are merged into one timeline; `balance` on each row
    is what the client owed right after that event, so the last row's balance is
    today's debt — the same figure the qarzlar page shows. Seller-scoped: a seller
    sees only the sales they made and the advances they took in themselves."""
    sales = (
        Sale.objects.visible_to(request.user)
        .filter(client=client)
        .select_related("sales_rep")
        .prefetch_related(
            "items__product", "returns__product", "payments__created_by"
        )
    )
    today = timezone.localdate()
    events = []
    for sale in sales:
        # Only a receipt that is BOTH past its deadline and still unpaid is late; a
        # settled one stopped counting the day it was paid. Payments and returns are
        # movements, not obligations, so they never carry the figure.
        deadline = sale.debt_deadline
        events.append({
            "date": sale.date,
            "sort": (sale.date, sale.created_at),
            "label": "Ochilish qoldig'i" if sale.is_opening else "Sotuv",
            "cls": "badge-neutral" if sale.is_opening else "badge-info",
            "icon": "sale",
            "desc": sale.item_summary,
            "overdue_days": (
                (today - deadline).days
                if deadline and deadline < today and sale.debt_remaining > 0
                else None
            ),
            # An opening carry-over has no line items: its debt is opening_amount alone.
            "amount": sale.total_price + sale.opening_amount,
            "delta": sale.total_price + sale.opening_amount,
            "method": "",
            "method_label": "",
            "user": sale.sales_rep,
            "note": "",
            "url": reverse("sale_detail", args=[sale.pk]),
        })
        for payment in sale.payments.all():
            events.append(_payment_event(payment))
        for ret in sale.returns.all():
            events.append({
                "date": ret.date,
                "sort": (ret.date, ret.created_at),
                "label": "Qaytarish",
                "cls": "badge-shipped",
                "icon": "return",
                "desc": f"{ret.product.name} · {_kg(ret.weight_kg)} kg",
                "amount": ret.amount,
                "delta": -ret.amount,
                "method": "",
                "method_label": "",
                "user": ret.created_by,
                "note": ret.note,
                "url": reverse("sale_detail", args=[ret.sale_id]),
            })
    # Advance deposits live on the client, not on any sale, so they are fetched
    # separately — scoped to the seller's own till like every other advance figure.
    advances = Payment.objects.filter(
        client=client, sale__isnull=True
    ).select_related("created_by")
    if not request.user.can_see_all_records:
        advances = advances.filter(created_by=request.user)
    events.extend(_payment_event(p) for p in advances)

    events.sort(key=lambda e: e["sort"])
    balance = Decimal("0")
    for event in events:
        balance += event["delta"]
        event["balance"] = balance
    return events


def _client_history_totals(request, client, events):
    def total(*labels):
        return sum(
            (e["amount"] for e in events if e["label"] in labels), Decimal("0")
        )

    scope = None if request.user.can_see_all_records else request.user
    return {
        "sold": total("Sotuv", "Ochilish qoldig'i"),
        "paid": total("Sotuvda to'landi", "Qarz to'lovi", "Avansdan yechildi"),
        "returned": total("Qaytarish"),
        "debt": events[-1]["balance"] if events else Decimal("0"),
        "advance": client_advance_balance(client, scope),
        "sales_count": sum(1 for e in events if e["label"] == "Sotuv"),
    }


def client_history(request, pk):
    """One client's full account history: every sale, payment and return on a
    single timeline, with what they owed after each step."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    events = _client_events(request, client)
    last_sale, last_payment = _client_activity(request.user, client)
    return render(request, "crm/client_history.html", {
        "client": client,
        "events": events,
        "totals": _client_history_totals(request, client, events),
        "last_sale": last_sale,
        "last_payment": last_payment,
    })


def client_history_export(request, pk):
    """Excel (.xlsx) of one client's history — the same rows as the page."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    events = _client_events(request, client)
    headers = [
        "Sana", "Amal", "Tafsilot", "Summa",
        "Qarz o'zgarishi", "Qarz qoldig'i", "Kechikkan kun", "Usul", "Kim", "Izoh",
        "Oxirgi yuk olgan", "Oxirgi to'lov",
    ]
    # The last two are client-level, so they repeat down every row — the same pair the
    # page shows above the timeline, carried into the file the client is sent.
    last_sale, last_payment = _client_activity(request.user, client)
    stamps = [
        last_sale.strftime("%d.%m.%Y") if last_sale else "",
        last_payment.strftime("%d.%m.%Y") if last_payment else "",
    ]
    rows = [
        [
            e["date"].strftime("%d.%m.%Y"),
            e["label"],
            e["desc"],
            float(e["amount"]),
            float(e["delta"]),
            float(e["balance"]),
            e.get("overdue_days") if e.get("overdue_days") is not None else "",
            e["method_label"],
            str(e["user"]),
            e["note"],
            *stamps,
        ]
        for e in events
    ]
    number_formats = {4: "#,##0.00", 5: "#,##0.00", 6: "#,##0.00"}
    # The client's name can be Cyrillic; keep the filename ASCII so the download
    # header needs no encoding games.
    return _xlsx_response(
        f"mijoz-{client.pk}-tarix.xlsx", "Tarix", headers, rows, number_formats
    )


def _opening_sale(client):
    """The receipt carrying a client's pre-CRM debt, if they have one. There is at most
    one per client (the importers create a single row); the oldest wins if an older
    import ever left two behind."""
    return Sale.objects.filter(client=client, is_opening=True).order_by("pk").first()


def _store_opening_debt(user, client, sale, new_total, on_date, term_days=None):
    """Write a client's opening balance and settle everything that hangs off it.

    Shared by the two ways in: correcting one client's figure from their own card, and
    putting a whole new debtor on the list from the Qarzlar page. Each caller words its
    own message, so what is returned is the row itself."""
    was = sale.opening_amount if sale else Decimal("0")
    if sale is None:
        days = DEFAULT_DEBT_DAYS if term_days is None else term_days
        sale = Sale.objects.create(
            client=client,
            sales_rep=client.owner or user,
            entered_by=user,
            date=on_date,
            debt_deadline=on_date + timedelta(days=days),
            # Left unset when nobody named a term, exactly as before: the balance then
            # falls back to the default through `Sale.term_days`.
            debt_term_days=term_days,
            is_opening=True,
            opening_amount=new_total,
        )
        action = AuditLog.Action.CREATE
    else:
        # Keep the balance's own term and let the deadline follow the new date — or the
        # client's last repayment, if they have paid since. Shifting the stored date by
        # hand would throw away a zeroed counter. The term is pinned before the date
        # moves, while it can still be read off the old dates.
        sale.debt_term_days = sale.term_days
        sale.date = on_date
        sale.opening_amount = new_total
        sale.save(update_fields=["opening_amount", "date", "debt_term_days"])
        action = AuditLog.Action.UPDATE
    # The balance's date decides which of the client's payments came after it, so every
    # receipt of theirs is re-derived, this one included.
    recompute_client_debt_deadlines(client.pk)
    # A raised balance is a fresh open receipt any credit the client holds should settle
    # onto; a lowered one may free credit that was already spent.
    _reconcile_client_advance(client, sale.sales_rep)
    AuditLog.record(
        user, action, "Sotuv", sale.pk,
        f"Mijoz {client.name} boshlang'ich qarzi "
        f"{was:,.0f} → {new_total:,.0f} so'm{_on_behalf(user, sale.sales_rep)}",
    )
    return sale


def _render_opening_debt(request, client, sale, form, invalid=False):
    context = {
        "form": form,
        "client": client,
        "opening": sale,
        "title": f"Boshlang'ich qarz: {client.name}",
    }
    if is_ajax(request):
        return render(
            request, "crm/_opening_debt_modal.html", context,
            status=422 if invalid else 200,
        )
    return render(request, "crm/_opening_debt_page.html", context)


@transaction.atomic
def client_opening_debt(request, pk):
    """Set (or first record) a client's opening balance — the debt they carried in from
    before the CRM existed.

    These used to arrive only through the import commands, so a client whose old ledger
    was wrong could not be corrected from the app at all: the figure could be read but
    never touched. The seller enters the sum to add (or subtract) and the form does the
    arithmetic — see `OpeningDebtForm` for why it is a delta and not a total.

    An opening balance has no line items, so it never disturbs revenue, profit or sold
    kg — it moves the receivable and nothing else. Lowering it below what has already
    been paid against it is refused, for the same reason `sale_edit` refuses it: the
    receipt would go negative with nobody owed the difference.

    Deliberately not restricted to admins: the seller who owns the client is the one who
    knows their old ledger, and every change is written to the audit log with the before
    and after figures. Visibility is the existing rule — a seller sees only their own
    clients."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    sale = _opening_sale(client)
    paid = (sale.paid_amount - sale.settled_amount) if sale else Decimal("0")
    was = sale.opening_amount if sale else Decimal("0")
    if request.method == "POST":
        form = OpeningDebtForm(request.POST, current=was, paid=paid)
        if form.is_valid():
            amount, on_date = form.new_total, form.cleaned_data["date"]
            _store_opening_debt(request.user, client, sale, amount, on_date)
            messages.success(
                request,
                f"Boshlang'ich qarz saqlandi: {amount:,.0f} so'm "
                f"(oldin {was:,.0f} so'm).",
            )
            return form_reload(request, reverse("client_history", args=[client.pk]))
        return _render_opening_debt(request, client, sale, form, invalid=True)
    form = OpeningDebtForm(current=was, paid=paid, initial={
        "date": sale.date if sale else timezone.localdate(),
    })
    return _render_opening_debt(request, client, sale, form)


# --- Products -----------------------------------------------------------------

# Paket catalogue facets, mirroring seed_paket_products: a SKU reads
# "{size}-{micron}-{colour}" (e.g. "1,5m-015-oq"), so each facet is a slice of it.
# "-01-" never matches "-015-", so the micron grades stay distinct.
PAKET_COLORS = [("oq", "ОҚ"), ("qora", "ҚОРА"), ("novot", "НОВОТ")]
PAKET_SIZES = [("1,5m", "1,5м"), ("2m", "2м"), ("6m", "6м")]
PAKET_MICRONS = ["015", "01", "08", "06", "05", "04", "03", "02"]


def product_list(request):
    # A plain shared catalog — the reference list sellers pick from when selling.
    # With 56 paket SKUs a text search alone is coarse, so the drawer also filters
    # by the three facets encoded in the SKU.
    products = Product.objects.order_by("name")
    filters = {key: request.GET.get(key, "") for key in ("color", "size", "micron")}
    filters["q"] = request.GET.get("q", "").strip()

    if filters["q"]:
        products = products.filter(
            Q(name__icontains=filters["q"]) | Q(sku__icontains=filters["q"])
        )

    colors, sizes = dict(PAKET_COLORS), dict(PAKET_SIZES)
    # Only known facet values bite; anything else is ignored rather than 0-matching.
    if filters["color"] in colors:
        products = products.filter(sku__endswith=f"-{filters['color']}")
    if filters["size"] in sizes:
        products = products.filter(sku__startswith=f"{filters['size']}-")
    if filters["micron"] in PAKET_MICRONS:
        products = products.filter(sku__contains=f"-{filters['micron']}-")

    active_filters = _filter_chips(request, [
        {"param": "color", "label": "Rang", "value": colors.get(filters["color"], "")},
        {"param": "size", "label": "O'lcham", "value": sizes.get(filters["size"], "")},
        {"param": "micron", "label": "Mikron",
         "value": filters["micron"] if filters["micron"] in PAKET_MICRONS else ""},
    ])

    page = Paginator(products, 25).get_page(request.GET.get("page"))
    return render(request, "crm/product_list.html", {
        "page": page,
        "q": filters["q"],
        "filters": filters,
        "active_filters": active_filters,
        "filter_count": len(active_filters),
        "has_filters": bool(active_filters),
        "filter_url": reverse("product_list"),
        "search_placeholder": "Nomi bo'yicha qidirish…",
        "paket_colors": PAKET_COLORS,
        "paket_sizes": PAKET_SIZES,
        "paket_microns": PAKET_MICRONS,
    })


def product_detail(request, pk):
    product = get_object_or_404(Product, pk=pk)
    recent_items = product.sale_items.select_related("sale", "sale__client").order_by(
        "-sale__date", "-sale__created_at"
    )
    # The warehouse is shared, so everyone sees the stock-movement log. Sellers
    # still see only their OWN recent sales of the product. Filter before slicing.
    entries = product.stock_entries.select_related("created_by")[:50]
    if not request.user.can_see_all_records:
        recent_items = recent_items.filter(sale__sales_rep=request.user)
    recent_items = recent_items[:10]
    context = {
        "product": product,
        "current_stock": product.current_stock,
        "total_received": product.total_received,
        "total_sold": product.total_sold,
        "entries": entries,
        "recent_items": recent_items,
    }
    return render(request, "crm/product_detail.html", context)


def product_create(request):
    form = ProductForm(request.POST or None)
    if request.method == "POST":
        if form.is_valid():
            product = form.save()
            AuditLog.record(
                request.user, AuditLog.Action.CREATE, "Mahsulot", product.pk,
                f"{product.name} qo'shildi — narx {product.price:,.0f} so'm, "
                f"tannarx {product.cost_price:,.0f} so'm",
            )
            messages.success(request, f"“{product.name}” mahsuloti qo'shildi.")
            return form_success(request, reverse("product_detail", args=[product.pk]))
        return form_response(request, form, "Yangi mahsulot", invalid=True)
    return form_response(request, form, "Yangi mahsulot")


def product_edit(request, pk):
    product = get_object_or_404(Product, pk=pk)
    # Read BEFORE the form is validated: a ModelForm writes the posted values onto its
    # instance during `is_valid()`, so by then `product.price` is already the new one.
    was_price, was_cost = product.price, product.cost_price
    form = ProductForm(request.POST or None, instance=product)
    title = f"Tahrirlash: {product.name}"
    if request.method == "POST":
        if form.is_valid():
            # A price is the one field on this form that changes what money the next
            # sale makes, so it is spelled out rather than left as "yangilandi".
            form.save()
            moved = []
            if product.price != was_price:
                moved.append(f"narx {was_price:,.0f} → {product.price:,.0f} so'm")
            if product.cost_price != was_cost:
                moved.append(f"tannarx {was_cost:,.0f} → {product.cost_price:,.0f} so'm")
            summary = f"{product.name} yangilandi"
            if moved:
                summary += " — " + ", ".join(moved)
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "Mahsulot", product.pk, summary[:255]
            )
            messages.success(request, f"“{product.name}” mahsuloti yangilandi.")
            return form_reload(request, reverse("product_detail", args=[product.pk]))
        return form_response(request, form, title, invalid=True)
    return form_response(request, form, title)


def product_delete(request, pk):
    """Remove a product from the shared catalogue. Blocked (ProtectedError) when
    it has any sales or returns — those records must keep pointing at a real
    product. A product with only stock entries deletes cleanly (entries cascade)."""
    product = get_object_or_404(Product, pk=pk)
    if request.method == "POST":
        name = product.name
        try:
            product.delete()
        except ProtectedError:
            messages.error(
                request,
                f"“{name}” mahsulotini o'chirib bo'lmaydi — sotuv yoki "
                f"qaytarishlarda ishlatilgan.",
            )
            return form_reload(request, reverse("product_list"))
        AuditLog.record(request.user, AuditLog.Action.DELETE, "Mahsulot", pk, name)
        messages.success(request, f"“{name}” mahsuloti o'chirildi.")
        return form_reload(request, reverse("product_list"))
    return render_confirm(
        request,
        "Mahsulotni o'chirish",
        f"“{product.name}” mahsuloti o'chiriladi. Bu amalni qaytarib bo'lmaydi.",
        "Ha, o'chirish",
        confirm_class="btn-danger",
    )


def stock_entry_create(request, pk):
    product = get_object_or_404(Product, pk=pk)
    title = f"Kirim qo'shish: {product.name}"
    form = StockEntryForm(request.POST or None)
    if request.method == "POST":
        if form.is_valid():
            entry = form.save(commit=False)
            entry.product = product
            entry.created_by = request.user
            entry.save()
            AuditLog.record(
                request.user, AuditLog.Action.CREATE, "Ombor", entry.pk,
                f"{product.name} — {entry.quantity_kg:.3f} kg kirim"
                + (f" ({entry.note})" if entry.note else ""),
            )
            messages.success(
                request, f"“{product.name}” omboriga {entry.quantity_kg} kg kirim qilindi."
            )
            return form_success(request, reverse("product_detail", args=[product.pk]))
        return form_response(request, form, title, invalid=True)
    return form_response(request, form, title)


def stock_adjust(request, pk):
    product = get_object_or_404(Product, pk=pk)
    title = f"Miqdorni tuzatish: {product.name}"
    if request.method == "POST":
        form = StockAdjustForm(request.POST)
        if form.is_valid():
            current = product.current_stock
            target = form.cleaned_data["quantity"]
            delta = target - current
            if delta != 0:
                note = form.cleaned_data["note"] or (
                    f"Miqdor tuzatildi: {current:.3f} → {target:.3f} kg"
                )
                entry = StockEntry.objects.create(
                    product=product, quantity_kg=delta, note=note, created_by=request.user
                )
                AuditLog.record(
                    request.user, AuditLog.Action.UPDATE, "Ombor", entry.pk,
                    f"{product.name} — miqdor tuzatildi: {current:.3f} → {target:.3f} kg "
                    f"({delta:+.3f})",
                )
                messages.success(
                    request, f"“{product.name}” ombori {target:.3f} kg qilib belgilandi."
                )
            else:
                messages.info(request, "Miqdor o'zgarmadi.")
            return form_success(request, reverse("product_detail", args=[product.pk]))
        return form_response(request, form, title, invalid=True)
    form = StockAdjustForm(initial={"quantity": product.current_stock})
    return form_response(request, form, title)


# --- Sales --------------------------------------------------------------------

# Formatting a phone number picks up along the way — the digits are what people
# actually search by, so both sides are stripped down to them before comparing.
PHONE_NOISE = (" ", "+", "-", "(", ")", ".")


def _phone_digits_expr(field):
    """SQL expression reducing a stored phone to bare digits, so
    '+998 90 123 45 67' compares as '998901234567'."""
    expr = F(field)
    for char in PHONE_NOISE:
        expr = Replace(expr, Value(char), Value(""))
    return expr


def _client_search(qs, term, base="", extra=None):
    """Filter `qs` by its client's name / company / phone / location, case-insensitive
    — the toolbar's search box. `base` is the lookup path to the Client ("client" on
    a Sale, "sale__client" on a Payment); leave it empty when `qs` IS the clients.
    `extra` is an already-built Q of further lookups to OR in.

    A term with digits in it also matches the phone with its formatting removed, so
    "901234567", "90 123 45 67" and "+998901234567" all find the same client. Short
    digit runs are skipped: a "5" in a name shouldn't drag in every phone."""
    at = f"{base}__" if base else ""
    match = (
        Q(**{f"{at}name__icontains": term})
        | Q(**{f"{at}company__icontains": term})
        | Q(**{f"{at}phone__icontains": term})
        | Q(**{f"{at}address__icontains": term})
    )
    if extra is not None:
        match |= extra
    digits = re.sub(r"\D", "", term)
    # The client's extra numbers (worker, accountant…) and whose they are. As a
    # subquery, not a join: a client with two numbers must not list twice.
    extra_phone = Q(phone__icontains=term) | Q(label__icontains=term)
    if len(digits) >= 3:
        # `base` is a plain FK here, so annotating can't multiply rows.
        qs = qs.annotate(_phone_digits=_phone_digits_expr(f"{at}phone"))
        match |= Q(_phone_digits__contains=digits)
        extra_phone |= Q(_digits__contains=digits)
    phones = (ClientPhone.objects.filter(client_id=OuterRef(f"{at}pk"))
              .annotate(_digits=_phone_digits_expr("phone")).filter(extra_phone))
    return qs.filter(match | Q(Exists(phones)))


def _picked_date_window(request):
    """Whether the URL carries a date window the user actually chose — as opposed to
    the "today" a page falls back on when it is given none."""
    return bool(
        _parse_date(request.GET.get("dan")) or _parse_date(request.GET.get("gacha"))
    )


def _filter_sales(request, sales):
    """Filter sales by client/product/rep/status and by a date window (dan..gacha).

    A window the user picked always applies, so a search or a filter narrows the
    chosen days rather than throwing them away. Only the fallback differs: with no
    window in the URL the plain list shows today, while a content filter searches
    across ALL dates — looking a client up by name must not stop at today's sales.
    Returns (queryset, filters, date_from, date_to, has_filters)."""
    today = timezone.localdate()
    filters = {key: request.GET.get(key, "") for key in ("client", "product", "rep", "status")}
    filters["q"] = request.GET.get("q", "").strip()
    has_filters = bool(
        filters["q"]
        or filters["client"].isdigit()
        or filters["product"].isdigit()
        or filters["status"] in ("paid", "debt", "overdue")
        or (filters["rep"].isdigit() and request.user.can_see_all_records)
    )

    date_from = _parse_date(request.GET.get("dan")) or today
    date_to = _parse_date(request.GET.get("gacha")) or date_from
    if date_to < date_from:
        date_from, date_to = date_to, date_from
    windowed = _picked_date_window(request) or not has_filters
    if windowed:
        sales = sales.filter(date__gte=date_from, date__lte=date_to)

    # Empty when no window is in force, which is what the picker reads as "Hammasi".
    filters["dan"] = date_from.isoformat() if windowed else ""
    filters["gacha"] = date_to.isoformat() if windowed else ""
    if filters["q"]:
        sales = _client_search(sales, filters["q"], "client")
    if filters["client"].isdigit():
        sales = sales.filter(client_id=filters["client"])
    if filters["product"].isdigit():
        sales = sales.filter(items__product_id=filters["product"]).distinct()
    if filters["rep"].isdigit() and request.user.can_see_all_records:
        sales = sales.filter(sales_rep_id=filters["rep"])
    # Status is derived from the running balance (annotated by with_balance)
    if filters["status"] == "paid":
        sales = sales.filter(remaining__lte=0)
    elif filters["status"] == "debt":
        sales = sales.filter(remaining__gt=0)
    elif filters["status"] == "overdue":
        sales = sales.filter(remaining__gt=0, debt_deadline__lt=today)
    return sales, filters, date_from, date_to, has_filters


def _filter_chips(request, specs):
    """Build removable filter chips from a list of specs:
    {"param", "label", "value"}. Only specs with a truthy `value` produce a chip.
    The remove-URL drops that param, the page, and any empty filter params."""
    params = [s["param"] for s in specs]

    def without(param):
        qs = request.GET.copy()
        qs.pop(param, None)
        qs.pop("page", None)
        for key in params:
            if not qs.get(key):
                qs.pop(key, None)
        query = qs.urlencode()
        return f"{request.path}?{query}" if query else request.path

    return [
        {"label": s["label"], "value": s["value"], "remove_url": without(s["param"])}
        for s in specs
        if s.get("value")
    ]


def _segment_url(request, **params):
    """The current query with `params` set — an empty value drops its param, and the
    page number always goes, since a narrower view has different pages."""
    qs = request.GET.copy()
    for key, value in params.items():
        if value in ("", None):
            qs.pop(key, None)
        else:
            qs[key] = value
    qs.pop("page", None)
    query = qs.urlencode()
    return f"{request.path}?{query}" if query else request.path


def _segment(request, param, value, label, count, current):
    """One button of a toolbar switch: the current query with `param` set to `value`
    (or dropped, for the "everything" button). Unlike a chip it is always visible —
    the choice is part of the page, not a filter you applied and can remove."""
    return {
        "label": label,
        "count": count,
        "url": _segment_url(request, **{param: value}),
        "active": current == value,
    }


def _sibling_url(request, name, **params):
    """The current query pointed at a different view — the export link, which has to
    show exactly the sheet being read rather than the unfiltered payroll.

    Built from the route name rather than by rewriting the path, so renaming a URL
    cannot silently produce a link to nowhere."""
    query = request.GET.copy()
    for key, value in params.items():
        if value in ("", None):
            query.pop(key, None)
        else:
            query[key] = value
    query.pop("page", None)
    encoded = query.urlencode()
    url = reverse(name)
    return f"{url}?{encoded}" if encoded else url


def _active_filter_chips(request, filters, clients, products, reps):
    """Sotuvlar filter chips (client/product/rep/status)."""
    status_labels = {"paid": "To'langan", "debt": "Qarz", "overdue": "Muddati o'tgan"}
    client = clients.filter(pk=filters["client"]).first() if filters["client"].isdigit() else None
    product = products.filter(pk=filters["product"]).first() if filters["product"].isdigit() else None
    rep = reps.filter(pk=filters["rep"]).first() if reps and filters["rep"].isdigit() else None
    specs = [
        {"param": "client", "label": "Mijoz", "value": client.name if client else ""},
        {"param": "product", "label": "Mahsulot", "value": product.name if product else ""},
        {"param": "rep", "label": "Sotuvchi", "value": str(rep) if rep else ""},
        {"param": "status", "label": "To'lov", "value": status_labels.get(filters["status"], "")},
    ]
    return _filter_chips(request, specs)


def _month_end(day):
    """The last date of the calendar month `day` falls in."""
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def _date_range_context(request, default_window="today"):
    """Parse ?dan/?gacha into a today-default window plus the navigation vars
    the shared toolbar's date-range picker needs.

    `default_window` picks what a page opens on when NEITHER date is given:
    "today", "month" for the whole current calendar month (what the ombor report
    wants — it reads as a monthly sverka, and a single day's slice of one is usually
    empty), or "all" for no window at all — what a full history like the audit trail
    opens on, where cutting to one day by default would hide almost everything.
    Once either date is in the URL the old parsing stands unchanged, so every
    existing link, filter and day-step arrow still means exactly what it did.

    `is_month` tells the toolbar the window is one whole calendar month, so it can
    label it by name ("Avgust") instead of spelling out both end dates."""
    today = timezone.localdate()
    dan = _parse_date(request.GET.get("dan"))
    gacha = _parse_date(request.GET.get("gacha"))
    if dan is None and gacha is None and default_window == "all":
        # No window: the picker says "Hammasi" and its arrows step days from today,
        # so the first click lands somewhere meaningful rather than in 1970.
        return {
            "date_from": None,
            "date_to": None,
            "range_days": 0,
            "is_single_day": False,
            "is_month": False,
            "is_today": False,
            "is_all": True,
            "prev_from": (today - timedelta(days=1)).isoformat(),
            "prev_to": (today - timedelta(days=1)).isoformat(),
            "next_from": today.isoformat(),
            "next_to": today.isoformat(),
            "today_iso": today.isoformat(),
        }
    if dan is None and gacha is None and default_window == "month":
        date_from = today.replace(day=1)
        date_to = _month_end(today)
    elif dan is None and gacha is None:
        date_from = date_to = today
    else:
        date_from = dan or today
        date_to = gacha or date_from
    if date_to < date_from:
        date_from, date_to = date_to, date_from
    return {
        "date_from": date_from,
        "date_to": date_to,
        "range_days": (date_to - date_from).days + 1,
        "is_single_day": date_from == date_to,
        "is_month": date_from.day == 1 and date_to == _month_end(date_from),
        "is_today": date_from == today and date_to == today,
        "is_all": False,
        "prev_from": (date_from - timedelta(days=1)).isoformat(),
        "prev_to": (date_to - timedelta(days=1)).isoformat(),
        "next_from": (date_from + timedelta(days=1)).isoformat(),
        "next_to": (date_to + timedelta(days=1)).isoformat(),
        "today_iso": today.isoformat(),
    }


def _windowed_filter_context(
    request, url_name, filters, has_filters, keep, default_window="today"
):
    """Toolbar context for a list whose date window and content filters work together
    (sotuvlar, mijozlar to'lovlari): the picker's vars plus what each control must
    carry so that using one never drops another.

    A window the user picked rides along with every search and filter. The implicit
    "today" does not: carried along, it would stop a name search at today's rows.
    `keep` names the drawer's filters — the search box is its own form, so it has to
    take them with it. `default_window` is what an unfiltered page opens on (see
    `_date_range_context`); it must match the window the page's own filter applies."""
    picked = _picked_date_window(request)
    window_keep = [
        {"name": key, "value": filters[key] if picked else ""}
        for key in ("dan", "gacha")
    ]
    window_qs = urlencode([(k["name"], k["value"]) for k in window_keep if k["value"]])
    return {
        # Filtered with no window picked, the list spans every date — the picker then
        # reads "Hammasi" instead of a "Bugun" that isn't being applied.
        **_date_range_context(
            request, default_window="all" if has_filters else default_window
        ),
        "allow_all_window": has_filters,
        "window_keep": window_keep,
        "search_keep": window_keep + [
            {"name": key, "value": filters[key]} for key in keep
        ],
        "search_clear_url": _url_without(request, url_name, "q", "page"),
        "filter_clear_url": reverse(url_name) + (f"?{window_qs}" if window_qs else ""),
    }


def _outstanding_balance(sales):
    """Total still owed across the given sales: item revenue − returns − payments,
    plus any carried-over opening balance.

    Payments count gross (a bank fee is the seller's cost, not the client's) and
    returned goods are subtracted, matching how each sale's remaining balance is
    computed. `opening_amount`
    (0 on a normal sale) is the pre-CRM debt that has no line items — it must be added
    here or an imported opening debt would total to zero. Mirrors the `remaining`
    annotation in `SaleQuerySet.with_balance`."""
    pks = sales.values("pk")
    revenue = SaleItem.objects.filter(sale__in=pks).aggregate(v=Sum(REVENUE))["v"] or 0
    returned = Return.objects.filter(sale__in=pks).aggregate(v=Sum(RETURN_AMOUNT))["v"] or 0
    paid = Payment.objects.filter(sale__in=pks).aggregate(v=Sum(PAYMENT_CREDIT))["v"] or 0
    opening = Sale.objects.filter(pk__in=pks).aggregate(v=Sum("opening_amount"))["v"] or 0
    return revenue - returned - paid + opening


def sale_list(request):
    base = (
        Sale.objects.visible_to(request.user)
        .real()  # opening-balance carry-overs live on the Qarzlar page, not here
        .select_related("client", "sales_rep", "entered_by", "load_item__load")
        .prefetch_related("load_lines__item__load")
        .prefetch_related("items__product")
        .with_balance()
    )
    sales, filters, date_from, date_to, has_filters = _filter_sales(request, base)
    sales = sales.order_by("-date", "-created_at")

    totals = _sale_totals(sales)
    outstanding = sales.filter(remaining__gt=0)
    totals["debt"] = _outstanding_balance(outstanding)
    totals["debtors"] = outstanding.values("client").distinct().count()

    # Real ratios for the KPI card meta-lines (no fabricated trends)
    revenue = totals["revenue"] or 0
    total_clients = _visible_clients(request.user).count()
    totals["count"] = sales.count()
    totals["margin"] = (totals["profit"] or 0) / revenue * 100 if revenue else 0
    totals["debt_share"] = (totals["debt"] or 0) / revenue * 100 if revenue else 0
    totals["debtor_pct"] = totals["debtors"] / total_clients * 100 if total_clients else 0

    clients = _visible_clients(request.user).order_by("name")
    products = Product.objects.order_by("name")
    reps = (
        User.objects.filter(is_active=True).order_by("first_name", "username")
        if request.user.can_see_all_records
        else None
    )
    active_filters = _active_filter_chips(request, filters, clients, products, reps)
    page = Paginator(sales, 25).get_page(request.GET.get("page"))
    export_qs = request.GET.urlencode()
    return render(
        request,
        "crm/sale_list.html",
        {
            "page": page,
            "totals": totals,
            "filters": filters,
            "has_filters": has_filters,
            "active_filters": active_filters,
            "filter_count": len(active_filters),
            **_windowed_filter_context(
                request, "sale_list", filters, has_filters,
                keep=("client", "product", "rep", "status"),
            ),
            "clients": clients,
            "products": products,
            "reps": reps,
            "export_qs": export_qs,
            "filter_url": reverse("sale_list"),
            "sale_export_url": reverse("sale_export") + (f"?{export_qs}" if export_qs else ""),
        },
    )


def _zero_activity():
    """An empty sverka entry. A client who did nothing in the window still gets a full
    set of zeros rather than a gap, so every figure on the page and in the file is a
    figure that can be added up."""
    return {
        "taken": Decimal("0"), "taken_kg": Decimal("0"),
        "returned": Decimal("0"), "returned_kg": Decimal("0"),
        "paid": Decimal("0"), "pay_count": 0,
        "net_taken": Decimal("0"), "net_taken_kg": Decimal("0"),
        "net_change": Decimal("0"),
    }


def _period_activity(scope, date_from, date_to, clients=None):
    """{client_pk: what they took and what they paid} inside a date window — the
    "14-dan 14-gacha" sverka the Qarzlar page shows beside the balance.

    `clients` narrows the aggregate to the given pks; one client's own page passes
    its own, so it never pays for every client who traded that month.

    `scope` is a single seller to read it for, or None for every seller's combined
    figures; it is the same scope the page's advance pool uses, so one row never mixes
    one seller's goods with another's money.

    Goods come off the sale LINES, and opening carry-overs are skipped outright: such
    a receipt has no lines at all and its date is the client's last pre-CRM shipment,
    not a sale made in this window. Returned goods are counted on the day they came
    back (every movement on its own date, as the kassa reads them) and netted off what
    was taken, with the returned figure kept alongside so the netting is never silent.

    The money side is exactly what the Mijozlar to'lovlari page calls "the client paid
    us" — cash actually handed over (sotuvda to'langan / qarz to'lovi / avans), gross
    of the bank's cut, with advance credit being SPENT left out because those so'm
    already arrived on the deposit's own date. The two pages must never report
    different figures for the same month, so the kind list is shared, not rewritten.
    """
    # The window, for the two models that carry their own date. A sale LINE reaches
    # the date through its receipt, so it spells the lookup out itself.
    window = {"date__gte": date_from, "date__lte": date_to}
    activity = {}

    def row(pk):
        return activity.setdefault(pk, _zero_activity())

    items = SaleItem.objects.filter(
        sale__is_opening=False,
        sale__date__gte=date_from,
        sale__date__lte=date_to,
    )
    if scope is not None:
        items = items.filter(sale__sales_rep=scope)
    if clients is not None:
        items = items.filter(sale__client__in=clients)
    for r in items.values("sale__client").annotate(
        som=Sum(REVENUE), kg=Sum(ITEM_WEIGHT_KG)
    ):
        entry = row(r["sale__client"])
        entry["taken"] = r["som"] or Decimal("0")
        entry["taken_kg"] = r["kg"] or Decimal("0")

    returns = Return.objects.filter(**window)
    if scope is not None:
        returns = returns.filter(sale__sales_rep=scope)
    if clients is not None:
        returns = returns.filter(sale__client__in=clients)
    for r in returns.values("sale__client").annotate(
        som=Sum(RETURN_AMOUNT), kg=Sum(RETURN_WEIGHT_KG)
    ):
        entry = row(r["sale__client"])
        entry["returned"] = r["som"] or Decimal("0")
        entry["returned_kg"] = r["kg"] or Decimal("0")

    payments = Payment.objects.filter(
        kind__in=RECEIVED_PAYMENT_KINDS, is_opening=False, **window
    ).annotate(client_pk=Coalesce("sale__client", "client"))
    if scope is not None:
        payments = payments.filter(
            Q(sale__sales_rep=scope) | Q(sale__isnull=True, created_by=scope)
        )
    if clients is not None:
        payments = payments.filter(client_pk__in=clients)
    for r in payments.order_by().values("client_pk").annotate(
        som=Sum("amount"), n=Count("pk")
    ):
        entry = row(r["client_pk"])
        entry["paid"] = r["som"] or Decimal("0")
        entry["pay_count"] = r["n"]

    # Net is what the row shows and what the totals add up: goods that came back are
    # goods the client did not keep. Both sides stay on the entry so the returned
    # figure can be named beside the net one instead of vanishing into it.
    for entry in activity.values():
        entry["net_taken"] = entry["taken"] - entry["returned"]
        entry["net_taken_kg"] = entry["taken_kg"] - entry["returned_kg"]
        # Took minus paid: how much the client's debt GREW over the window (negative
        # means they paid off more than they took). The one line of a sverka the two
        # sides argue about, so it is computed once here rather than in a template.
        entry["net_change"] = entry["net_taken"] - entry["paid"]
    return activity


def _debtor_rows(request):
    """One row per debtor client for the current filters: total owed, open receipts,
    earliest deadline. Shared by the Qarzlar page and its Excel export.

    With a date window in the URL (?dan/?gacha) each row also carries what that client
    took and paid INSIDE the window — the monthly sverka: "from the 14th to the 14th,
    this is the goods they took, this is the money they handed over, and this is what
    is still open". Without one the page is the plain debtors list it has always been.

    Returns (debtors, filters, totals, dates)."""
    today = timezone.localdate()
    open_sales = (
        Sale.objects.visible_to(request.user).outstanding().select_related("client")
    )

    filters = {
        key: request.GET.get(key, "")
        for key in ("client", "rep", "overdue", "tur", "dan", "gacha", "summa_dan", "summa_gacha")
    }
    filters["q"] = request.GET.get("q", "").strip()
    # No window by default: a debtors list is about balances, which have no period —
    # the dates are picked when somebody wants the sverka.
    dates = _date_range_context(request, default_window="all")
    if filters["q"]:
        open_sales = _client_search(open_sales, filters["q"], "client")
    if filters["client"].isdigit():
        open_sales = open_sales.filter(client_id=filters["client"])
    if filters["rep"].isdigit() and request.user.can_see_all_records:
        open_sales = open_sales.filter(sales_rep_id=filters["rep"])
    if filters["overdue"] == "1":
        open_sales = open_sales.filter(debt_deadline__lt=today)

    groups = {}
    for sale in open_sales:
        remaining = sale.remaining
        group = groups.get(sale.client_id)
        if group is None:
            group = groups[sale.client_id] = {
                "client": sale.client,
                "remaining": Decimal("0"),
                "count": 0,
                "earliest": sale.debt_deadline,
                "overdue_count": 0,
                "overdue_amount": Decimal("0"),
                "advance": Decimal("0"),
                "advance_since": None,
            }
        group["remaining"] += remaining
        group["count"] += 1
        if sale.debt_deadline and (
            group["earliest"] is None or sale.debt_deadline < group["earliest"]
        ):
            group["earliest"] = sale.debt_deadline
        if sale.debt_deadline and sale.debt_deadline < today:
            group["overdue_count"] += 1
            group["overdue_amount"] += remaining

    # The advance pool belongs on this page too — an advance is the same account read
    # the other way round: money already taken for goods not yet handed over. Most
    # clients holding one owe nothing, so they get a row of their own instead of only a
    # column on the debtors; otherwise their money would sit in the headline figure with
    # no line on the page to explain it. Seller-scoped like everywhere else, and an
    # admin filtering by a seller sees that seller's till.
    clients = _visible_clients(request.user)
    if filters["q"]:
        clients = _client_search(clients, filters["q"])
    if filters["client"].isdigit():
        clients = clients.filter(pk=filters["client"])
    scope = None if request.user.can_see_all_records else request.user
    if request.user.can_see_all_records and filters["rep"].isdigit():
        scope = User.objects.filter(pk=filters["rep"]).first()
    client_map = {c.pk: c for c in clients}
    for pk, advance in _advance_balance_map(list(client_map), scope).items():
        if advance <= 0:
            continue
        group = groups.get(pk)
        if group is not None:
            group["advance"] = advance
        elif filters["overdue"] != "1":
            # Nothing outstanding: no receipts, no deadline — just the balance held.
            groups[pk] = {
                "client": client_map[pk],
                "remaining": Decimal("0"),
                "count": 0,
                "earliest": None,
                "overdue_count": 0,
                "overdue_amount": Decimal("0"),
                "advance": advance,
            }

    # How long that money has been lying there — the advance's own "deadline": nobody
    # is chasing it, so its age is the only thing that says it needs attention.
    advance_pks = [pk for pk, g in groups.items() if g["advance"]]
    for pk, when in _advance_since_map(advance_pks, scope).items():
        groups[pk]["advance_since"] = when

    # The sverka columns. A client who traded in the window and settled up owes
    # nothing and holds no advance, so no line above put them on the page — yet they
    # are exactly the client a period report must not lose. They join here, with the
    # zeroed balance they really have. Counted before the switch below, so "Hammasi"
    # says how many rows it leads to; "Qarzdorlar"/"Avans" filter them straight back
    # out, which is right — they are neither.
    period = {}
    if not dates["is_all"]:
        period = _period_activity(scope, dates["date_from"], dates["date_to"])
    for pk, activity in period.items():
        group = groups.get(pk)
        if group is None:
            if pk not in client_map or filters["overdue"] == "1":
                continue
            group = groups[pk] = {
                "client": client_map[pk],
                "remaining": Decimal("0"),
                "count": 0,
                "earliest": None,
                "overdue_count": 0,
                "overdue_amount": Decimal("0"),
                "advance": Decimal("0"),
                "advance_since": None,
            }
        group["period"] = activity
    for group in groups.values():
        group.setdefault("period", None)

    # Qarz summasi oralig'i ("shunchadan shunchagacha"), over the debt balance. With a
    # bound set the question is "who owes this much", so rows that owe nothing (advance
    # or sverka only) drop out even when only the upper bound is given. Applied before
    # the counts so the Hammasi / Qarzdorlar / Avans buttons agree with the table.
    amount_from = _money_bound(filters["summa_dan"])
    amount_to = _money_bound(filters["summa_gacha"])
    filters["summa_dan"] = "" if amount_from is None else f"{amount_from:f}"
    filters["summa_gacha"] = "" if amount_to is None else f"{amount_to:f}"
    if amount_from is not None or amount_to is not None:
        groups = {
            pk: g for pk, g in groups.items()
            if g["remaining"] > 0
            and (amount_from is None or g["remaining"] >= amount_from)
            and (amount_to is None or g["remaining"] <= amount_to)
        }

    # The Qarzdorlar / Avans switch. Counted before the switch is applied, so each
    # button can carry how many rows it leads to — including the one you are not on.
    counts = {
        "": len(groups),
        "qarz": sum(1 for g in groups.values() if g["remaining"]),
        "avans": sum(1 for g in groups.values() if g["advance"]),
    }
    if filters["tur"] == "qarz":
        groups = {pk: g for pk, g in groups.items() if g["remaining"]}
    elif filters["tur"] == "avans":
        groups = {pk: g for pk, g in groups.items() if g["advance"]}
    else:
        filters["tur"] = ""

    # When each debtor last took goods and last paid — the two dates you want in front
    # of you before ringing them up.
    pks = list(groups)
    sale_map = _last_sale_map(request.user, pks)
    pay_map = _last_payment_map(request.user, pks)
    for pk, group in groups.items():
        group["last_sale"] = sale_map.get(pk)
        group["last_payment"] = pay_map.get(pk)

    # Most urgent first: overdue (earliest deadlines) at the top, and the advance-only
    # rows — nobody chasing them — after everyone who owes.
    debtors = sorted(
        groups.values(), key=lambda g: (0 if g["remaining"] else 1, g["earliest"] or today)
    )
    # Headline figures over the rows actually on the page, so the KPI cards and the
    # table can never tell two different stories.
    totals = {
        "debt": sum((g["remaining"] for g in debtors), Decimal("0")),
        "overdue": sum((g["overdue_amount"] for g in debtors), Decimal("0")),
        "advance": sum((g["advance"] for g in debtors), Decimal("0")),
        "debtors": sum(1 for g in debtors if g["remaining"]),
        "overdue_debtors": sum(1 for g in debtors if g["overdue_count"]),
        "advance_clients": sum(1 for g in debtors if g["advance"]),
        "counts": counts,
        # The window's own figures, over the rows actually on the page — the bottom
        # line of the sverka.
        "taken": sum((g["period"]["net_taken"] for g in debtors if g["period"]), Decimal("0")),
        "taken_kg": sum((g["period"]["net_taken_kg"] for g in debtors if g["period"]), Decimal("0")),
        "returned": sum((g["period"]["returned"] for g in debtors if g["period"]), Decimal("0")),
        "paid": sum((g["period"]["paid"] for g in debtors if g["period"]), Decimal("0")),
    }
    return debtors, filters, totals, dates


def debt_list(request):
    """One row per debtor client: total owed, open receipts, earliest deadline."""
    debtors, filters, totals, dates = _debtor_rows(request)
    clients = _visible_clients(request.user).order_by("name")
    reps = (
        User.objects.filter(is_active=True).order_by("first_name", "username")
        if request.user.can_see_all_records
        else None
    )
    client_obj = clients.filter(pk=filters["client"]).first() if filters["client"].isdigit() else None
    rep_obj = reps.filter(pk=filters["rep"]).first() if reps and filters["rep"].isdigit() else None
    active_filters = _filter_chips(request, [
        {"param": "client", "label": "Mijoz", "value": client_obj.name if client_obj else ""},
        {"param": "rep", "label": "Sotuvchi", "value": str(rep_obj) if rep_obj else ""},
        {"param": "overdue", "label": "Holat", "value": "Muddati o'tgan" if filters["overdue"] == "1" else ""},
        {"param": "summa_dan", "label": "Qarz dan", "value": _som(filters["summa_dan"])},
        {"param": "summa_gacha", "label": "Qarz gacha", "value": _som(filters["summa_gacha"])},
    ])
    # Qarzdorlar / Avans — a switch, not a chip: it sits in the toolbar as its own
    # buttons, each carrying the number of rows behind it.
    counts = totals["counts"]
    segments = [
        _segment(request, "tur", code, label, counts[code], filters["tur"])
        for code, label in (("", "Hammasi"), ("qarz", "Qarzdorlar"), ("avans", "Avans"))
    ]

    return render(
        request,
        "crm/debt_list.html",
        {
            "debtors": debtors,
            "total_debt": totals["debt"],
            "overdue_total": totals["overdue"],
            "total_debtors": totals["debtors"],
            "overdue_debtors": totals["overdue_debtors"],
            "total_advance": totals["advance"],
            "advance_clients": totals["advance_clients"],
            "segments": segments,
            "filters": filters,
            "clients": clients,
            "reps": reps,
            "active_filters": active_filters,
            "filter_count": len(active_filters),
            "has_filters": bool(active_filters),
            "filter_url": reverse("debt_list"),
            "export_url": reverse("debt_export") + (
                f"?{request.GET.urlencode()}" if request.GET.urlencode() else ""
            ),
            # The date window sits beside the Excel button: pick "14-dan 14-gacha" and
            # the two sverka columns appear, both on the page and in the download.
            "show_daterange_picker": True,
            "keep_daterange": True,
            # A debtors list has no natural period, so it must be possible to put the
            # window away again and be back on the plain balance list.
            "allow_all_window": True,
            "period_window": not dates["is_all"],
            # Searching must narrow the chosen window rather than throw it away.
            "search_keep": [
                {"name": "dan", "value": filters["dan"]},
                {"name": "gacha", "value": filters["gacha"]},
                {"name": "summa_dan", "value": filters["summa_dan"]},
                {"name": "summa_gacha", "value": filters["summa_gacha"]},
            ],
            "show_amount_range": True,
            "totals": totals,
            **dates,
        },
    )


def _render_debtor_add(request, form, invalid=False):
    context = {"form": form, "title": "Qarzdor qo'shish"}
    if is_ajax(request):
        return render(
            request, "crm/_debtor_add_modal.html", context,
            status=422 if invalid else 200,
        )
    return render(request, "crm/_debtor_add_page.html", context)


@transaction.atomic
def debtor_add(request):
    """Put a client straight onto the debtors list from the Qarzlar page.

    The case this exists for: an old client who owes money from before the CRM (or took
    goods without a receipt), where WHAT they took is no longer known. There is nothing
    to write a sale from — no products, no kilograms, no prices — so the sum is stored
    as an opening balance, which carries no line items and therefore leaves revenue,
    profit and sold kg alone while lifting the receivable.

    Such a client used to take two trips: open their card and then "correct" an opening
    balance that was not there yet. Here it is one form, and a client who is not in the
    CRM at all can be added inside it through the same quick-add the sale form uses.

    A client who already carries an opening balance is topped up rather than
    overwritten — the picker warns as soon as they are chosen and the message names the
    old figure, so the same debt entered twice shows up instead of hiding. There is one
    balance row per client, so it also takes the date typed here: both old debts then
    run from the same day, which is the day the seller says the total is owed from.

    Deliberately not admin-only, like `client_opening_debt`: the seller who owns the
    client is the one who knows their old ledger. Visibility is the existing rule (a
    seller can only pick their own clients) and every entry lands in the audit log."""
    clients = _visible_clients(request.user)
    if request.method == "POST":
        form = DebtorAddForm(request.POST, clients=clients, user=request.user)
        if form.is_valid():
            cd = form.cleaned_data
            client, amount = cd["client"], cd["amount"]
            sale = _opening_sale(client)
            existing = sale.opening_amount if sale else Decimal("0")
            # The balance is written in the client's own seller's name — the form has
            # already made sure that is the seller an admin picked.
            _store_opening_debt(
                request.user, client, sale, existing + amount, cd["date"],
                term_days=cd["debt_days"],
            )
            if existing:
                messages.success(
                    request,
                    f"{client.name} qarziga {amount:,.0f} so'm qo'shildi — "
                    f"boshlang'ich qarz {existing:,.0f} → {existing + amount:,.0f} so'm.",
                )
            else:
                messages.success(
                    request,
                    f"{client.name} qarzdorlar ro'yxatiga qo'shildi: "
                    f"{amount:,.0f} so'm boshlang'ich qarz.",
                )
            return form_reload(request, reverse("debt_list"))
        return _render_debtor_add(request, form, invalid=True)
    form = DebtorAddForm(
        clients=clients, user=request.user,
        initial={"date": timezone.localdate(), **_acting_initial(request)},
    )
    return _render_debtor_add(request, form)


def debt_export(request):
    """Excel (.xlsx) of the debtor list for the current filters — one row per client.

    With a date window chosen the sverka columns come too, and each one carries the
    period in its own header: the file is handed around on its own, so a column of
    figures that does not say which month it belongs to is worse than no column."""
    debtors, _, _, dates = _debtor_rows(request)
    today = timezone.localdate()
    money, qty = "#,##0.00", "#,##0.000"
    headers = [
        "Mijoz", "Telefon", "Mas'ul xodim", "Ochiq cheklar",
        "Muddati o'tgan cheklar", "Eng yaqin muddat", "Kechikkan kun", "Holat",
        "Oxirgi yuk olgan", "Oxirgi to'lov", "Qarz qoldig'i", "Avans (so'm)",
        "Avans qachondan",
    ]
    number_cols = {"Qarz qoldig'i": money, "Avans (so'm)": money}
    period_on = not dates["is_all"]
    if period_on:
        span = (
            f" ({dates['date_from'].strftime('%d.%m.%Y')}"
            f"–{dates['date_to'].strftime('%d.%m.%Y')})"
        )
        period_headers = [
            (f"Olgan yuk, so'm{span}", money),
            (f"Olgan yuk, kg{span}", qty),
            (f"Qaytargan, so'm{span}", money),
            (f"To'lagan pul{span}", money),
        ]
        # Between the two "last seen" dates and the balance: took, paid, still owes —
        # the order the sverka is read in.
        headers[10:10] = [h for h, _ in period_headers]
        number_cols.update(period_headers)
    rows = []
    for g in debtors:
        earliest = g["earliest"]
        # Counted off the SOONEST deadline, so the figure is how long the oldest
        # unpaid receipt has been sitting — the number people ask for. Left blank
        # rather than zeroed when nothing is late, so sorting by it puts the worst
        # debtors on top and everyone else out of the way.
        overdue_days = (today - earliest).days if earliest and earliest < today else None
        row = [
            g["client"].name,
            g["client"].phone,
            str(g["client"].owner) if g["client"].owner else "",
            g["count"],
            g["overdue_count"],
            earliest.strftime("%d.%m.%Y") if earliest else "",
            overdue_days if overdue_days is not None else "",
            # A row that is here only for its advance owes nothing, so it is neither
            # on time nor late.
            "Avans" if not g["remaining"]
            else "Muddati o'tgan" if earliest and earliest < today
            else "Muddatida",
            g["last_sale"].strftime("%d.%m.%Y") if g["last_sale"] else "",
            g["last_payment"].strftime("%d.%m.%Y") if g["last_payment"] else "",
        ]
        if period_on:
            # Zeroed, not blanked, when the client did nothing in the window: a sverka
            # column is added up, and "took nothing" is a figure, not a gap.
            act = g["period"]
            row += [
                float(act["net_taken"]) if act else 0,
                float(act["net_taken_kg"]) if act else 0,
                float(act["returned"]) if act else 0,
                float(act["paid"]) if act else 0,
            ]
        row += [
            float(g["remaining"]),
            float(g["advance"]),
            g["advance_since"].strftime("%d.%m.%Y") if g["advance_since"] else "",
        ]
        rows.append(row)
    formats = {headers.index(h) + 1: fmt for h, fmt in number_cols.items()}
    return _xlsx_response("qarzlar.xlsx", "Qarzlar", headers, rows, formats)


def _open_receipts(request, client):
    """One debtor's open receipts, soonest deadline first."""
    return (
        Sale.objects.visible_to(request.user)
        .filter(client=client)
        .outstanding()
        .select_related("client", "sales_rep")
        .prefetch_related("items__product")
        .order_by("debt_deadline")
    )


def _client_period(request, client):
    """One client's sverka for the ?dan/?gacha window: (dates, figures, movements).

    The figures come from the same `_period_activity` the Qarzlar list is built on, so
    a client's own page and their row in the list can never disagree. The movements are
    their history timeline cut to the window — every sale, payment and return that
    happened inside it, with the running debt balance the tarix page shows — because a
    total nobody can check line by line is a total nobody trusts.

    `figures` is None and `movements` empty when no window is picked: the page is then
    the open-receipts card it has always been, and the heavy history query is skipped.

    Shared by the page and its Excel so the file can never disagree with the screen."""
    dates = _date_range_context(request, default_window="all")
    if dates["is_all"]:
        return dates, None, []
    scope = None if request.user.can_see_all_records else request.user
    figures = _period_activity(
        scope, dates["date_from"], dates["date_to"], [client.pk]
    ).get(client.pk) or _zero_activity()
    movements = [
        event for event in _client_events(request, client)
        if dates["date_from"] <= event["date"] <= dates["date_to"]
    ]
    return dates, figures, movements


def debt_client(request, pk):
    """A single debtor's open receipts, with per-receipt balance and deadline.

    With a date window (?dan/?gacha) the page also carries that client's sverka for
    the period — what they took, what they paid, and the movements behind both."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    sales = _open_receipts(request, client)
    total = sum((s.remaining for s in sales), Decimal("0"))
    dates, period, movements = _client_period(request, client)
    # Every movement on this client's advance pool — deposits and money handed back —
    # each editable/voidable right here. The kassa ledger is not enough on its own: a
    # deposit taken in outside the till, or a return that never touched it, appears
    # nowhere on that page, and an entry with no screen to reach it cannot be undone.
    last_sale, last_payment = _client_activity(request.user, client)
    return render(
        request,
        "crm/debt_client.html",
        {
            "client": client,
            "sales": sales,
            "total": total,
            "last_sale": last_sale,
            "last_payment": last_payment,
            # The window rides in the page's own card head rather than a filter
            # toolbar: this page has no filters, only a period to read it over.
            "period": period,
            "period_window": not dates["is_all"],
            "movements": movements,
            # The picker reads the window it is showing off these two, exactly as the
            # list pages' toolbar does.
            "filters": {
                "dan": request.GET.get("dan", ""),
                "gacha": request.GET.get("gacha", ""),
            },
            "allow_all_window": True,
            # The download follows the screen: with a window picked the file gains the
            # sverka sheet, so the link has to carry the dates.
            "export_url": reverse("debt_client_export", args=[client.pk]) + (
                f"?{request.GET.urlencode()}" if request.GET.urlencode() else ""
            ),
            **dates,
            **_client_advance_context(request, client),
        },
    )


def debt_client_export(request, pk):
    """Excel (.xlsx) of one debtor's open receipts — the rows of their qarz page.

    With a date window picked the file gains a second sheet: that period's sverka —
    the figures and the movements behind them. Two sheets rather than two files,
    because they are one conversation with the client: "this is what is still open,
    and this is how the month got there"."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    today = timezone.localdate()
    headers = [
        "Sana", "Mahsulotlar", "Sotuvchi", "Umumiy", "To'langan",
        "Qoldiq", "Muddat", "Kechikkan kun", "Holat",
        "Oxirgi yuk olgan", "Oxirgi to'lov",
    ]
    # Client-level dates, so they repeat down every row: whoever opens the file reads
    # them off the first line instead of hunting for a summary block.
    last_sale, last_payment = _client_activity(request.user, client)
    rows = []
    for sale in _open_receipts(request, client):
        deadline = sale.debt_deadline
        overdue = deadline and deadline < today
        rows.append([
            sale.date.strftime("%d.%m.%Y"),
            sale.item_summary,
            str(sale.sales_rep),
            float(sale.total),
            float(sale.paid),
            float(sale.remaining),
            deadline.strftime("%d.%m.%Y") if deadline else "",
            # A number of its own rather than "12 kun o'tgan" buried in the status
            # text: the debtor list exports it the same way, and a figure can be
            # sorted and totalled where a sentence cannot.
            (today - deadline).days if overdue else "",
            "Muddati o'tgan" if overdue else "Muddatida",
            last_sale.strftime("%d.%m.%Y") if last_sale else "",
            last_payment.strftime("%d.%m.%Y") if last_payment else "",
        ])
    number_formats = {4: "#,##0.00", 5: "#,##0.00", 6: "#,##0.00"}
    filename = f"qarz-mijoz-{client.pk}.xlsx"
    dates, period, movements = _client_period(request, client)
    if period is None:
        return _xlsx_response(filename, "Ochiq cheklar", headers, rows, number_formats)
    return _xlsx_book_response(filename, [
        ("Ochiq cheklar", headers, rows, number_formats),
        _client_period_sheet(dates, period, movements),
    ])


def _client_period_sheet(dates, period, movements):
    """The sverka sheet: the window's four figures, then every movement behind them.

    Both live on one sheet, summary first, because that is the order the two sides read
    it in — the totals get argued about, then checked line by line. The period is
    written into the sheet itself, not just the title, so a printed page still says
    which days it covers."""
    span = (
        f"{dates['date_from'].strftime('%d.%m.%Y')}"
        f"–{dates['date_to'].strftime('%d.%m.%Y')}"
    )
    money = "#,##0.00"
    headers = ["Sana", "Amal", "Tafsilot", "Summa", "Qarz o'zgarishi", "Qarz qoldig'i"]
    rows = [
        [span, "Olgan yuk", f"{period['net_taken_kg']:,.3f} kg".replace(",", " "),
         float(period["net_taken"]), "", ""],
        [span, "Shundan qaytargan", "", float(period["returned"]), "", ""],
        [span, "To'lagan pul", f"{period['pay_count']} ta to'lov",
         float(period["paid"]), "", ""],
        [span, "Qarz o'zgarishi", "olgan yuk − to'lagan pul",
         float(period["net_change"]), "", ""],
        # A full-width blank, not an empty list: the sheet writer measures every
        # column of every row to size them.
        ["", "", "", "", "", ""],
        ["Harakatlar", "", "", "", "", ""],
    ]
    rows += [
        [
            event["date"].strftime("%d.%m.%Y"),
            event["label"],
            " · ".join(p for p in (event["desc"], event["method_label"], event["note"]) if p),
            float(event["amount"]),
            float(event["delta"]),
            float(event["balance"]),
        ]
        for event in movements
    ]
    return (f"Oraliq {span}", headers, rows, {4: money, 5: money, 6: money})


def _client_outstanding_fifo(request, client):
    """A client's open receipts ordered oldest debt first (FIFO)."""
    return list(
        Sale.objects.visible_to(request.user)
        .filter(client=client)
        .outstanding()
        .order_by("date", "created_at")
    )


def _slice_figures(credit, percent, payer, currency, exchange_rate):
    """One slice of a lump payment, as (so'm gross, bank fee, figure in its currency).

    `credit` is what this receipt's debt must fall by. Which sum the client actually
    transferred for that depends on who carries the fee:

      seller: the client sent exactly `credit`; the bank's cut is charged on top of
              it, against the seller, so gross == credit.
      client: the client had to send MORE so that `credit` survived the bank — the
              slice is grossed back up, and the difference is the recorded fee.

    The dollar figure (what the dollar till counts) is the gross at the payment's
    rate; a so'm payment's original is simply the so'm."""
    if payer == Payment.Payer.CLIENT and percent < Decimal("100"):
        gross = (credit / (Decimal("1") - percent / Decimal("100"))).quantize(
            Decimal("0.01"), ROUND_HALF_UP
        )
        commission = gross - credit
    else:
        gross = credit
        commission = (gross * percent / Decimal("100")).quantize(
            Decimal("0.01"), ROUND_HALF_UP
        )
    if currency == Payment.Currency.USD and exchange_rate:
        original = (gross / exchange_rate).quantize(Decimal("0.01"), ROUND_HALF_UP)
    else:
        original = gross
    return gross, commission, original


def _distribute_debt_payment(
    sales, amount, method, percent, note, user, currency=None, exchange_rate=Decimal("0"),
    on_date=None, client=None, payer=Payment.Payer.SELLER,
):
    """Spread a lump payment across FIFO-ordered debts, oldest first.

    `amount` is the gross the client handed over. How much of it pays down debt turns
    on `payer`: with the fee on the seller the whole sum counts, with it on the client
    only the net does and they still owe the bank's cut. Each receipt is credited its
    share up to its outstanding balance; the last one reached may receive a partial
    payment.

    A client may hand over MORE than they owe. Whatever is left once every receipt
    is settled becomes their advance (kredit) — an ADVANCE_IN deposit against
    `client`, which is real cash in the till that covers their next purchase.
    Without a `client` there is nobody to hold the credit, so the surplus is
    refused rather than silently dropped.

    Returns (receipts touched, surplus turned into advance).
    """
    is_transfer = method == Payment.Method.TRANSFER
    percent = percent if is_transfer else Decimal("0")
    payer = payer if (is_transfer and percent) else Payment.Payer.SELLER
    currency = currency or Payment.Currency.UZS
    on_date = on_date or timezone.localdate()  # backdated when an old debt is settled
    # What the client's debts can absorb in total — the fee is off the top when they
    # are the ones carrying it.
    if payer == Payment.Payer.CLIENT:
        fee_total = (amount * percent / Decimal("100")).quantize(
            Decimal("0.01"), ROUND_HALF_UP
        )
        left = amount - fee_total
    else:
        left = amount
    touched = 0
    batch = uuid.uuid4()

    def _create(credit, **extra):
        gross, commission, original = _slice_figures(
            credit, percent, payer, currency, exchange_rate
        )
        Payment.objects.create(
            amount=gross,
            amount_original=original,
            currency=currency,
            exchange_rate=exchange_rate,
            method=method,
            commission=commission,
            commission_percent=percent,
            commission_payer=payer,
            note=note,
            date=on_date,
            created_by=user,
            batch=batch,
            **extra,
        )

    with transaction.atomic():
        for sale in sales:
            if left <= 0:
                break
            due = sale.remaining or Decimal("0")
            chunk = min(left, due)
            if chunk <= 0:
                continue
            _create(chunk, sale=sale, kind=Payment.Kind.DEBT)
            left -= chunk
            touched += 1
        surplus = Decimal("0")
        if left > 0 and client is not None:
            surplus = left
            _create(left, sale=None, client=client, kind=Payment.Kind.ADVANCE_IN)
        # The client paid, so the counter goes back to zero on everything they still
        # owe — the receipts this money never reached included (see
        # `recompute_client_debt_deadlines`): what is left is due as of the day they
        # paid, not a debt that has been late since the day it was written.
        for client_id in {sale.client_id for sale in sales}:
            recompute_client_debt_deadlines(client_id)
    return touched, surplus


def _apply_advance_to_open_sales(client, seller, on_date=None):
    """Spend a client's prepaid advance (seller-bound) on their open receipts, oldest
    first. Each slice becomes an ADVANCE_USED payment that settles part of a sale
    WITHOUT adding new till income — the cash already entered the till as the
    ADVANCE_IN deposit. Idempotent: a sale already covered contributes nothing, so it
    is safe to call after every sale AND after every fresh deposit. Only this seller's
    own sales to the client are touched (their till holds the money). Returns the
    total so'm applied."""
    balance = client_advance_balance(client, seller)
    if balance <= 0:
        return Decimal("0")
    on_date = on_date or timezone.localdate()
    sales = (
        Sale.objects.filter(client=client, sales_rep=seller)
        .with_balance()
        .filter(remaining__gt=0)
        .order_by("date", "created_at")
    )
    applied = Decimal("0")
    batch = uuid.uuid4()
    with transaction.atomic():
        for sale in sales:
            if balance <= 0:
                break
            due = sale.remaining or Decimal("0")
            use = min(balance, due)
            if use <= 0:
                continue
            Payment.objects.create(
                sale=sale,
                client=client,
                amount=use,
                amount_original=use,
                currency=Payment.Currency.UZS,
                method=Payment.Method.CASH,
                commission=Decimal("0"),
                commission_percent=Decimal("0"),
                note="Avansdan yechildi",
                kind=Payment.Kind.ADVANCE_USED,
                # never before the receipt it settles — a backdated advance still
                # can't have paid a sale that hadn't happened yet
                date=max(on_date, sale.date),
                created_by=seller,
                batch=batch,
            )
            balance -= use
            applied += use
        if applied:
            recompute_client_debt_deadlines(client.pk)
    return applied


def _clean_amount(value):
    """Trim meaningless trailing zeros so a pre-filled amount reads '579300',
    not '579300,00000'. Quantity (3dp) × price (2dp) leaves up to 5 decimal
    places; real so'm never needs more than 2, and whole amounts need none."""
    value = value.quantize(Decimal("0.01"), ROUND_HALF_UP)
    if value == value.to_integral_value():
        return value.to_integral_value()
    return value.normalize()


def _usd_note(cleaned):
    """A ' · $100.00 × 12 700' suffix for audit/success lines on a dollar payment."""
    if cleaned.get("currency") == Payment.Currency.USD and cleaned.get("exchange_rate"):
        usd = cleaned["amount"] / cleaned["exchange_rate"]
        return f" · ${usd:,.2f} × {cleaned['exchange_rate']:,.0f}"
    return ""


def _date_note(on_date, was=None):
    """The audit-line tail carrying the payment's OWN date. The trail's Sana column is
    the day the line was written, which is not the day the money counts for whenever a
    payment is entered — or fixed — after the fact. An edit that moved it shows both."""
    on_date = on_date or timezone.localdate()
    if was and was != on_date:
        return f" · sanasi: {was:%d.%m.%Y} → {on_date:%d.%m.%Y}"
    return f" · sanasi: {on_date:%d.%m.%Y}"


def _method_label(code):
    """The Uzbek display name for a payment-method code (naqd/karta/o'tkazma)."""
    return dict(Payment.Method.choices).get(code, code)


def _kg(value):
    """A kg amount without trailing decimal zeros — '23.000' → '23', '23.5' → '23.5'."""
    return ("{:,.3f}".format(value)).rstrip("0").rstrip(".")


def _render_client_pay(request, client, total, form, invalid=False, debts=None):
    context = {
        "form": form,
        "client": client,
        "remaining": total,
        # The open receipts in FIFO order, so the seller sees WHEN each debt was
        # taken before choosing the payment date.
        "debts": debts or [],
        "title": f"Umumiy to'lov: {client.name}",
        "acting_seller": client.owner,
    }
    if is_ajax(request):
        return render(
            request, "crm/_client_pay_modal.html", context, status=422 if invalid else 200
        )
    return render(request, "crm/_client_pay_page.html", context)


def client_debt_pay(request, pk):
    """Take one amount and pay down the client's debts oldest-first (FIFO).

    The money goes into the client's own seller's till, whoever types it in: when an
    admin/manager records it for them it must still land where the debt lives."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    seller = client.owner
    sales = _client_outstanding_fifo(request, client)
    total = sum((s.remaining for s in sales), Decimal("0")).quantize(
        Decimal("0.01"), ROUND_HALF_UP
    )
    if total <= 0:
        return form_reload(request, reverse("debt_client", args=[client.pk]))
    if request.method == "POST":
        form = DebtPaymentForm(request.POST)
        if form.is_valid():
            touched, surplus = _distribute_debt_payment(
                sales,
                form.cleaned_data["amount"],
                form.cleaned_data["method"],
                form.cleaned_data["commission_percent"],
                form.cleaned_data["note"],
                seller,
                currency=form.cleaned_data["currency"],
                exchange_rate=form.cleaned_data["exchange_rate"],
                on_date=form.cleaned_data["date"],
                client=client,
                payer=form.cleaned_data["commission_payer"],
            )
            AuditLog.record(
                request.user, AuditLog.Action.PAYMENT, "To'lov", client.pk,
                f"Mijoz {client.name} qarz to'lovi "
                f"({_method_label(form.cleaned_data['method'])}){_usd_note(form.cleaned_data)} "
                f"— {form.cleaned_data['amount']:,.0f} so'm"
                f"{_date_note(form.cleaned_data['date'])}{_on_behalf(request.user, seller)}",
            )
            msg = f"{form.cleaned_data['amount']:,.0f} so'm {touched} ta chekka taqsimlandi."
            if touched:
                msg += " To'langan cheklarning muddati noldan sanaladi."
            if surplus > 0:
                msg += f" Ortiqcha {surplus:,.0f} so'm avans balansiga qo'shildi."
            messages.success(request, msg)
            return form_reload(request, reverse("debt_client", args=[client.pk]))
        return _render_client_pay(request, client, total, form, invalid=True, debts=sales)
    form = DebtPaymentForm(
        initial={
            "amount": _clean_amount(total),
            "method": Payment.Method.CASH,
            "date": timezone.localdate(),
        },
    )
    return _render_client_pay(request, client, total, form, debts=sales)


def _render_client_advance(request, client, balance, form, invalid=False):
    # The earlier deposits ride along under the form: the moment someone is about to
    # write a new one is exactly when a wrong old one is spotted ("it's already in,
    # just wrong"), and without them on screen the fix is a new deposit on top.
    context = {
        "form": form,
        "client": client,
        "advance_balance": balance,
        "title": f"Avans qabul qilish: {client.name}",
        "acting_seller": client.owner,
        **_client_advance_context(request, client),
    }
    if is_ajax(request):
        return render(
            request, "crm/_client_advance_modal.html", context,
            status=422 if invalid else 200,
        )
    return render(request, "crm/_client_advance_page.html", context)


def client_advance_pay(request, pk):
    """Take an advance (oldindan to'lov) from a client into the seller's till.

    The cash normally enters the kassa now (ADVANCE_IN) — it is real income the moment
    it's received. It is then spent oldest-debt-first on the client's open receipts;
    any surplus stays as their advance balance to cover future sales (it is NOT
    refunded). Advance is seller-bound: it sits in the till of whoever took it.

    The form's one extra question is whether the cash is arriving now. Answer no —
    money taken in long ago and only being written up today, which is most of what the
    old sverkas turn out to hold — and the deposit is recorded exactly the same but
    kept out of the till, so today's kirim isn't inflated by cash nobody handed over
    (see `AdvanceForm`).

    "Whoever took it" is the client's own seller even when an admin/manager types it
    in for them: the advance has to sit where the client's debts do, or it could never
    be spent on them."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    seller = client.owner
    balance = client_advance_balance(client, seller)
    if request.method == "POST":
        form = AdvanceForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            Payment.objects.create(
                client=client,
                sale=None,
                amount=cd["amount"],
                amount_original=cd["amount_original"],
                currency=cd["currency"],
                exchange_rate=cd["exchange_rate"],
                method=cd["method"],
                commission=cd["commission"],
                commission_percent=cd["commission_percent"],
                commission_payer=cd["commission_payer"],
                note=cd["note"],
                kind=Payment.Kind.ADVANCE_IN,
                is_opening=cd["is_opening"],
                date=cd["date"],
                created_by=seller,
            )
            applied = _apply_advance_to_open_sales(client, seller, on_date=cd["date"])
            AuditLog.record(
                request.user, AuditLog.Action.PAYMENT, "To'lov", client.pk,
                f"Mijoz {client.name} avans to'lovi "
                f"({_method_label(cd['method'])}){_usd_note(cd)} "
                f"— {cd['amount']:,.0f} so'm{_kassa_note(cd['is_opening'])}"
                f"{_date_note(cd['date'])}{_on_behalf(request.user, seller)}",
            )
            left = client_advance_balance(client, seller)
            msg = f"Avans qabul qilindi: {cd['amount']:,.0f} so'm."
            if cd["is_opening"]:
                msg += " Kassaga kirim qilinmadi."
            if applied > 0:
                msg += f" {applied:,.0f} so'm ochiq qarzga taqsimlandi."
            if left > 0:
                msg += f" Balansda: {left:,.0f} so'm."
            messages.success(request, msg)
            return form_reload(request, reverse("client_list"))
        return _render_client_advance(request, client, balance, form, invalid=True)
    form = AdvanceForm(initial={
        "method": Payment.Method.CASH, "date": timezone.localdate(),
    })
    return _render_client_advance(request, client, balance, form)


def _kassa_note(is_opening):
    """The audit-log tail that says whether an advance touched the till. Silent when
    it did — that is the ordinary case and needs no remark."""
    return " (kassaga kirim qilinmadi)" if is_opening else ""


def _advance_in_qs(user):
    """Advance deposits this user is allowed to touch — their own, or all for an
    admin/manager."""
    qs = Payment.objects.filter(kind=Payment.Kind.ADVANCE_IN).select_related("client")
    if not user.can_see_all_records:
        qs = qs.filter(created_by=user)
    return qs


def _advance_move_qs(user):
    """Both sides of the advance pool — deposits and money handed back — under the
    same visibility rule."""
    qs = Payment.objects.filter(
        kind__in=(Payment.Kind.ADVANCE_IN, Payment.Kind.ADVANCE_OUT)
    ).select_related("client")
    if not user.can_see_all_records:
        qs = qs.filter(created_by=user)
    return qs


def _client_advance_context(request, client):
    """The advance block shown on any screen that offers to fix one: the balance and
    every movement behind it, under the caller's own visibility."""
    scope = None if request.user.can_see_all_records else request.user
    return {
        "advance": client_advance_balance(client, scope),
        "advance_moves": (
            _advance_move_qs(request.user)
            .filter(client=client)
            # A correction's difference is written as an ordinary deposit or advance
            # return, so the row alone can't say it apart — and money leaving on a
            # correction must not be read as the client taking their cash back.
            .annotate(is_adjust=Case(
                When(note__startswith=ADVANCE_ADJUST_NOTE, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ))
            .order_by("-date", "-created_at")
        ),
    }


def client_advance_moves(request, pk):
    """One client's advance movements, opened straight from the Mijozlar list.

    The rows and their buttons already existed on the client's qarz card, but getting
    there to fix a mistyped figure meant leaving the list, and for a client with no
    open receipts that card is mostly empty — a long walk to reach two icons. A wrong
    advance is noticed while scanning the list, so the fix belongs where it is noticed.

    Nothing is decided here: the same `advance_edit` / `advance_delete` views do the
    work, loaded into the same dialog. This screen only makes them reachable, which is
    why it takes no POST."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    context = {
        "client": client,
        "title": f"Avans harakatlari: {client.name}",
        **_client_advance_context(request, client),
    }
    if is_ajax(request):
        return render(request, "crm/_advance_moves_modal.html", context)
    return render(request, "crm/_advance_moves_page.html", context)


def _advance_held_by_seller(client, user):
    """{seller_pk: advance balance} for every till that still holds credit for this
    client — the caller's own only, for a seller. Advance is seller-bound, so a
    balance can only be taken off the till it sits in."""
    rows = Payment.objects.filter(client=client)
    if not user.can_see_all_records:
        rows = rows.filter(created_by=user)
    agg = rows.values("created_by").annotate(
        dep=Sum(PAYMENT_CREDIT, filter=Q(kind__in=ADVANCE_DEPOSIT_KINDS)),
        used=Sum(PAYMENT_CREDIT, filter=Q(kind__in=ADVANCE_SPENT_KINDS)),
    )
    held = {
        r["created_by"]: (r["dep"] or Decimal("0")) - (r["used"] or Decimal("0"))
        for r in agg
    }
    return {seller: balance for seller, balance in held.items() if balance > 0}


def _render_balance_clear(request, client, context):
    """The shared "o'chirish" dialog for a client's debt or advance: what the balance
    is made of, what to fix first if it is simply wrong, and what happens if it is
    taken off regardless."""
    context = {"client": client, **context}
    if is_ajax(request):
        return render(request, "crm/_balance_clear_modal.html", context)
    return render(request, "crm/_balance_clear_page.html", context)


def _advance_sources(client, held):
    """The deposits a client's remaining advance is made of, as dialog rows.

    The pool is spent oldest-first, so what is left sits on the newest deposits: each
    till's rows are walked back from the latest until they cover its balance. Every
    row names the thing that can be fixed instead of clearing — a deposit has its own
    edit and delete, credit that came off a sale leads back to that receipt."""
    labels = {
        Payment.Kind.ADVANCE_IN: "Avans olingan",
        Payment.Kind.RETURN_CREDIT: "Qaytarishdan ortgan pul",
        Payment.Kind.ADJUST_CREDIT: "Narx tuzatilganda ortgan pul",
    }
    rows = []
    for seller_pk, balance in held.items():
        deposits = (
            Payment.objects.filter(
                client=client, created_by_id=seller_pk, kind__in=ADVANCE_DEPOSIT_KINDS
            )
            .select_related("sale")
            .order_by("-date", "-created_at")
        )
        for dep in deposits:
            if balance <= 0:
                break
            balance -= dep.credited_amount
            if dep.kind == Payment.Kind.ADVANCE_IN:
                links = [
                    {"label": "Tahrirlash", "modal": True,
                     "url": reverse("advance_edit", args=[dep.pk])},
                    {"label": "O'chirish", "modal": True,
                     "url": reverse("advance_delete", args=[dep.pk])},
                ]
                hint = dep.note
            else:
                links = [{"label": "Chekni ochish",
                          "url": reverse("sale_detail", args=[dep.sale_id])}]
                hint = f"{dep.sale.date:%d.%m.%Y} sotuvi"
            rows.append({
                "date": dep.date,
                "kind": dep.kind,
                "label": labels[dep.kind],
                "hint": hint,
                "amount": dep.credited_amount,
                "links": links,
            })
    return rows


def _advance_clear_steps(rows):
    """What to try before clearing an advance, by what the balance is made of."""
    kinds = {row["kind"] for row in rows}
    steps = []
    if Payment.Kind.ADVANCE_IN in kinds:
        steps += [
            "Avans summasi xato yozilgan bo'lsa — qatordagi «Tahrirlash»ni bosing.",
            "Avans umuman xato yozilgan yoki pul mijozga qaytarib berilgan bo'lsa — "
            "qatordagi «O'chirish»ni bosing: u pul kassadan chiqqan-chiqmaganini "
            "so'raydi.",
        ]
    if Payment.Kind.RETURN_CREDIT in kinds:
        steps.append(
            "Tovar qaytarilgani xato yozilgan bo'lsa — chekni ochib qaytarishni bekor "
            "qiling: avans ham u bilan birga yo'qoladi."
        )
    if Payment.Kind.ADJUST_CREDIT in kinds:
        steps.append(
            "Sotuv narxi tuzatilganda ortib qolgan pulning tuzatadigan alohida "
            "yozuvi yo'q — kerak bo'lmasa shu yerda o'chiriladi."
        )
    steps.append(
        "Mijoz yana savdo qiladigan bo'lsa, hech narsa qilish shart emas — avans "
        "keyingi sotuvdan o'zi yechiladi."
    )
    return [{"text": text} for text in steps]


def client_advance_clear(request, pk):
    """Take whatever advance a client still holds off their account, in one step.

    The way out for credit that has no deposit behind it to edit or delete — the few
    so'm left over when a sale's price was corrected or goods came back — and for a
    balance nobody is going to spend. No cash moves: the money stays in the till it is
    already in, only the "biz mijozga qarzmiz" figure goes.

    Clearing is never refused, but the dialog first lays out what the balance is made
    of and what to fix if it is simply wrong — a mistyped deposit is better edited
    than cleared, because only the edit puts the kassa right too.

    Written as an advance return kept out of the kassa, tagged as a correction so no
    screen reads it as the client taking their money back. Being an ordinary
    ADVANCE_OUT row it shows under Avans harakatlari, where `advance_out_delete`
    undoes it."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    held = _advance_held_by_seller(client, request.user)
    total = sum(held.values(), Decimal("0"))
    back = reverse("debt_client", args=[client.pk])
    if not held:
        messages.error(request, f"“{client.name}” mijozida o'chiriladigan avans yo'q.")
        return form_reload(request, back)
    if request.method != "POST":
        rows = _advance_sources(client, held)
        return _render_balance_clear(request, client, {
            "title": f"Avansni o'chirish: {client.name}",
            "total_label": "Mijozda turgan avans",
            "total": total,
            "check_intro": (
                "Avans noto'g'ri chiqib qolgan bo'lsa, avval sababini tuzating — "
                "shunda kassa ham to'g'ri qoladi:"
            ),
            "steps": _advance_clear_steps(rows),
            "rows_title": "Avans nimadan yig'ilgan",
            "rows": rows,
            "effect": (
                f"{total:,.0f} so'm avans hisobdan chiqadi — mijozga qarzimiz "
                f"qolmaydi. Pul kassadan chiqmaydi, kassa o'zgarmaydi. Qaytarish "
                f"uchun «Avans harakatlari»dagi «tuzatish» qatorini o'chiring."
            ),
            "confirm_label": "Baribir o'chirish",
        })
    with transaction.atomic():
        for seller_pk, amount in held.items():
            Payment.objects.create(
                client=client,
                sale=None,
                amount=amount,
                amount_original=amount,
                method=Payment.Method.CASH,
                note=f"{ADVANCE_ADJUST_NOTE}: avans o'chirildi",
                kind=Payment.Kind.ADVANCE_OUT,
                is_opening=True,
                date=timezone.localdate(),
                created_by_id=seller_pk,
            )
    AuditLog.record(
        request.user, AuditLog.Action.VOID, "To'lov", client.pk,
        f"Mijoz {client.name} avansi o'chirildi — {total:,.0f} so'm "
        f"(kassaga tegmadi)",
    )
    messages.success(
        request, f"Avans o'chirildi: {total:,.0f} so'm — kassaga tegilmadi."
    )
    return form_reload(request, back)


def _debt_clear_rows(client, sales):
    """A client's open receipts as dialog rows, each leading to where it is fixed."""
    rows = []
    for sale in sales:
        if sale.is_opening:
            label, hint = "Boshlang'ich qarz", "CRM'gacha bo'lgan eski qarz"
            links = [{"label": "Tahrirlash", "modal": True,
                      "url": reverse("client_opening_debt", args=[client.pk])}]
        else:
            label, hint = sale.item_summary, ""
            links = [{"label": "Chekni ochish",
                      "url": reverse("sale_detail", args=[sale.pk])}]
        rows.append({
            "date": sale.date, "label": label, "hint": hint,
            "amount": sale.remaining, "links": links,
        })
    return rows


def _debt_clear_steps(client, sales):
    """What to try before clearing a debt: each way a debt comes to be wrong, and the
    screen that puts it right."""
    steps = [
        {"text": "Mijoz pul bergan, lekin to'lov yozilmagan bo'lsa —",
         "action": "to'lovni kiriting", "modal": True,
         "url": reverse("client_debt_pay", args=[client.pk])},
        {"text": "Narx yoki og'irlik xato yozilgan bo'lsa — chekni ochib "
                 "«Tahrirlash»ni bosing."},
        {"text": "Tovar qaytib kelgan bo'lsa — chekni ochib «Qaytarish» yozing."},
        {"text": "Chek xato yoki ikki marta yozilgan bo'lsa — uni Sotuvlar "
                 "ro'yxatidan o'chiring."},
    ]
    if any(sale.is_opening for sale in sales):
        steps.append({
            "text": "CRM'gacha bo'lgan eski qarz xato kiritilgan bo'lsa —",
            "action": "boshlang'ich qarzni tuzating", "modal": True,
            "url": reverse("client_opening_debt", args=[client.pk]),
        })
    return steps


def client_debt_clear(request, pk):
    """Take a client's whole open debt off their account with no money changing hands
    — the counterpart of `client_advance_clear`.

    Never refused, but the dialog first lists the open receipts and the proper fix for
    each way a debt goes wrong (an unrecorded payment, a mistyped price, goods that
    came back): those put the kassa and the reports right, a clearing only hides the
    figure. It is for what is left when none of them applies — a few so'm nobody will
    collect, a debt that is being forgiven.

    Each receipt gets a debt payment for its balance, kept out of every till and
    carrying DEBT_CLEAR_NOTE. The sale, its revenue and the seller's cash are
    untouched; deleting that payment on the receipt brings the debt back."""
    client = get_object_or_404(_visible_clients(request.user), pk=pk)
    sales = list(_open_receipts(request, client))
    total = sum((s.remaining for s in sales), Decimal("0"))
    back = reverse("debt_client", args=[client.pk])
    if not sales:
        messages.error(request, f"“{client.name}” mijozida o'chiriladigan qarz yo'q.")
        return form_reload(request, back)
    if request.method != "POST":
        return _render_balance_clear(request, client, {
            "title": f"Qarzni o'chirish: {client.name}",
            "total_label": f"Umumiy qarz · {len(sales)} ta ochiq chek",
            "total": total,
            "check_intro": (
                "Qarz noto'g'ri chiqib qolgan bo'lsa, avval sababini tuzating — "
                "shunda qarz o'zi to'g'rilanadi, kassa va hisobotlar ham to'g'ri "
                "qoladi:"
            ),
            "steps": _debt_clear_steps(client, sales),
            "rows_title": "Ochiq cheklar",
            "rows": _debt_clear_rows(client, sales),
            "effect": (
                f"{total:,.0f} so'm qarz hisobdan chiqadi: har bir chekka "
                f"«{DEBT_CLEAR_NOTE}» degan kassasiz to'lov yoziladi. Kassaga pul "
                f"kirmaydi, sotuv va foyda o'zgarmaydi. Qaytarish uchun chek ichida "
                f"shu to'lovni o'chiring."
            ),
            "confirm_label": "Baribir o'chirish",
        })
    with transaction.atomic():
        for sale in sales:
            Payment.objects.create(
                sale=sale,
                amount=sale.remaining,
                amount_original=sale.remaining,
                method=Payment.Method.CASH,
                note=DEBT_CLEAR_NOTE,
                kind=Payment.Kind.DEBT,
                is_opening=True,
                date=timezone.localdate(),
                # The receivable is the sale's own seller's, whoever clears it.
                created_by=sale.sales_rep,
            )
        recompute_client_debt_deadlines(client.pk)
    AuditLog.record(
        request.user, AuditLog.Action.VOID, "To'lov", client.pk,
        f"Mijoz {client.name} qarzi o'chirildi — {total:,.0f} so'm, "
        f"{len(sales)} ta chek (kassaga tegmadi)",
    )
    messages.success(
        request, f"Qarz o'chirildi: {total:,.0f} so'm — kassaga tegilmadi."
    )
    return form_reload(request, back)


def _reconcile_client_advance(client, seller):
    """Bring a client's advance (for one seller) back into balance after a deposit
    was changed or removed. If deposits have shrunk below what sales already drew
    (balance < 0), the newest ADVANCE_USED allocations are peeled back — reverting
    those sales to debt — until the pool is non-negative. Then any advance still left
    is re-applied to open receipts, oldest first. Idempotent."""
    with transaction.atomic():
        balance = client_advance_balance(client, seller)
        if balance < 0:
            used = Payment.objects.filter(
                client=client, created_by=seller, kind=Payment.Kind.ADVANCE_USED
            ).order_by("-date", "-created_at")
            for u in used:
                if balance >= 0:
                    break
                balance += u.credited_amount  # freeing this returns it to the pool
                u.delete()               # ...and the sale it covered owes again
            # A peeled-back allocation may have been the repayment a deadline ran from.
            recompute_client_debt_deadlines(client.pk)
        _apply_advance_to_open_sales(client, seller)


def advance_edit(request, pk):
    """Fix a mistaken advance deposit (amount / method / note / whether it hit the
    till). If the new amount is smaller than what sales already drew, the excess is
    clawed back automatically (those sales revert to debt) — see
    `_reconcile_client_advance`.

    The till question is editable after the fact on purpose: a deposit booked as a
    kirim which turns out to be money collected weeks ago can be taken back out of the
    day's income here, instead of the seller ringing someone to fix the kassa by hand.
    The client's credit is untouched either way — only where the cash is said to be
    changes.

    A changed amount asks one more question, because rewriting the figure in place also
    rewrites the kirim of the day it was taken. That is right for a typo from an hour
    ago and wrong for a deposit from three weeks back, so `AdvanceEditForm.diff_mode`
    decides: correct the old day, or leave it alone and write the difference as its own
    row dated today (a deposit if the figure went up, an advance return if it went
    down), with or without touching the till. The client's credit ends up the same
    either way; only the day the money is said to have moved differs.

    The difference row is a plain so'm figure and carries no bank fee: a fee that also
    needs correcting belongs to the original deposit, so that case goes the RETRO
    route."""
    payment = get_object_or_404(_advance_in_qs(request.user), pk=pk)
    client, seller = payment.client, payment.created_by
    if request.method == "POST":
        form = AdvanceEditForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            mode = cd["diff_mode"]
            was, was_date = payment.amount, payment.date
            delta = cd["amount"] - was
            retro = mode == AdvanceEditForm.RETRO or not delta
            payment.is_opening = cd["is_opening"]
            payment.method = cd["method"]
            payment.note = cd["note"]
            payment.date = cd["date"]
            # Off the RETRO route the deposit keeps the figure it was written with —
            # its day stays exactly as it was counted — and only the difference moves.
            if retro:
                payment.amount = cd["amount"]
                payment.amount_original = cd["amount_original"]
                payment.currency = cd["currency"]
                payment.exchange_rate = cd["exchange_rate"]
                payment.commission = cd["commission"]
                payment.commission_percent = cd["commission_percent"]
                payment.commission_payer = cd["commission_payer"]
            payment.save()
            if not retro:
                _write_advance_difference(payment, delta, mode, was, cd["amount"])
            # Re-apply a bigger deposit, or claw back a smaller one, then settle debts.
            _reconcile_client_advance(client, seller)
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "To'lov", client.pk,
                f"Mijoz {client.name} avansi o'zgartirildi — "
                f"{was:,.0f} → {cd['amount']:,.0f} so'm"
                f"{'' if retro else _diff_note(mode)}"
                f"{_kassa_note(payment.is_opening)}{_date_note(payment.date, was_date)}",
            )
            messages.success(request, _advance_edit_message(retro, delta, mode))
            # A deposit kept out of the till isn't on the kassa page at all, so the
            # client's own card is where it goes back to being visible.
            fallback = (
                reverse("debt_client", args=[client.pk]) if payment.is_opening
                else reverse("kassa")
            )
            return form_reload(request, fallback)
        return _render_advance_edit(request, payment, form, invalid=True)
    form = AdvanceEditForm(initial={
        "date": payment.date,
        "amount": _clean_amount(payment.original_amount),
        "method": payment.method,
        "currency": payment.currency,
        "exchange_rate": payment.exchange_rate or "",
        "commission_percent": payment.commission_percent or "",
        "commission_payer": payment.commission_payer,
        "note": payment.note,
        "to_kassa": (
            AdvanceForm.OUT_OF_KASSA if payment.is_opening else AdvanceForm.IN_KASSA
        ),
    })
    return _render_advance_edit(request, payment, form)


def _write_advance_difference(payment, delta, mode, was, now):
    """Book the change in a deposit's figure as its own dated row, leaving the deposit
    (and the day it was counted on) untouched.

    Money-wise this is nothing new: more money is a deposit, less money is an advance
    return, and every till and balance figure already knows how to read both. What the
    row carries that they don't need is why it exists — the note says so, so a
    correction is never read off the client's card as "they took their money back"."""
    Payment.objects.create(
        client=payment.client,
        sale=None,
        amount=abs(delta),
        amount_original=abs(delta),
        method=payment.method,
        note=f"{ADVANCE_ADJUST_NOTE}: {was:,.0f} → {now:,.0f}",
        kind=(
            Payment.Kind.ADVANCE_IN if delta > 0 else Payment.Kind.ADVANCE_OUT
        ),
        is_opening=mode == AdvanceEditForm.NO_KASSA,
        date=timezone.localdate(),
        created_by=payment.created_by,
    )


def _diff_note(mode):
    """The audit-log tail naming where a correction's difference was put."""
    if mode == AdvanceEditForm.NO_KASSA:
        return " (farq alohida yozildi, kassaga tegmadi)"
    return " (farq bugungi kassaga yozildi)"


def _advance_edit_message(retro, delta, mode):
    if retro:
        return "Avans yangilandi."
    where = "kassaga tegilmadi" if mode == AdvanceEditForm.NO_KASSA else (
        "kassaga kirim qilindi" if delta > 0 else "kassadan chiqim qilindi"
    )
    direction = "qo'shildi" if delta > 0 else "ayirildi"
    return (
        f"Avans tuzatildi: {abs(delta):,.0f} so'm {direction} — bugungi sanada "
        f"alohida qator yozildi, {where}. Eski kun o'zgarmadi."
    )


def _render_advance_edit(request, payment, form, invalid=False):
    balance = client_advance_balance(payment.client, payment.created_by)
    context = {
        "form": form,
        "client": payment.client,
        "advance_balance": balance,
        "title": f"Avansni tahrirlash: {payment.client.name}",
    }
    if is_ajax(request):
        return render(
            request, "crm/_advance_edit_modal.html", context,
            status=422 if invalid else 200,
        )
    return render(request, "crm/_client_advance_page.html", context)


def advance_delete(request, pk):
    """Take an advance deposit off a client — and ask which of the two things that
    actually means, because they are not the same event.

    "Xato yozilgan" removes the record outright. If sales had already drawn on it those
    allocations are peeled back and the sales revert to debt (see
    `_reconcile_client_advance`), so the money trail stays consistent. The till is left
    as though the deposit had never been written.

    "Pul qaytarildi" is the opposite: the deposit stands, because the cash really did
    come in on its own date, and the money going back out is written as its own
    ADVANCE_OUT row on the day it left. That way a day already counted and reconciled
    doesn't silently change its kirim weeks later because a client asked for their
    credit back. Only credit the client still holds can be handed over — the form caps
    it at their balance, so settled sales are never dragged back into debt to fund a
    refund (see `AdvanceRemoveForm`)."""
    payment = get_object_or_404(_advance_in_qs(request.user), pk=pk)
    client, seller = payment.client, payment.created_by
    balance = client_advance_balance(client, seller)
    if request.method == "POST":
        form = AdvanceRemoveForm(
            request.POST, deposit_amount=payment.credited_amount, balance=balance
        )
        if form.is_valid():
            cd = form.cleaned_data
            if cd["mode"] == AdvanceRemoveForm.CASH_OUT:
                Payment.objects.create(
                    client=client,
                    sale=None,
                    amount=cd["amount"],
                    amount_original=cd["amount"],
                    method=payment.method,
                    note=cd["note"] or "Avans mijozga qaytarildi",
                    kind=Payment.Kind.ADVANCE_OUT,
                    is_opening=cd["is_opening"],
                    date=cd["date"],
                    created_by=seller,
                )
                where = (
                    "kassaga tegmadi" if cd["is_opening"] else "kassadan chiqim"
                )
                AuditLog.record(
                    request.user, AuditLog.Action.PAYMENT, "To'lov", client.pk,
                    f"Mijoz {client.name} avansi qaytarildi — "
                    f"{cd['amount']:,.0f} so'm ({where}){_date_note(cd['date'])}",
                )
                messages.success(
                    request,
                    f"Avans qaytarildi: {cd['amount']:,.0f} so'm — "
                    f"{'kassaga tegilmadi' if cd['is_opening'] else 'kassadan chiqim qilindi'}.",
                )
            else:
                AuditLog.record(
                    request.user, AuditLog.Action.VOID, "To'lov", client.pk,
                    f"{client.name} — avans {payment.amount:,.0f} so'm o'chirildi "
                    f"(xato yozuv){_date_note(payment.date)}",
                )
                payment.delete()
                messages.success(request, "Avans o'chirildi.")
            # Either route can leave the pool out of step — a deletion may have taken
            # away credit sales were already living on, a cash return shrinks it — so
            # both settle through the same reconcile.
            _reconcile_client_advance(client, seller)
            return form_reload(request, reverse("debt_client", args=[client.pk]))
        return _render_advance_remove(request, payment, balance, form, invalid=True)
    # Offer back what this deposit put in, but never more than the client still holds:
    # the rest is already sitting on their receipts. Nothing left means nothing to
    # pre-fill, and the form says so if that route is picked anyway.
    returnable = min(payment.credited_amount, balance)
    form = AdvanceRemoveForm(
        deposit_amount=payment.credited_amount,
        balance=balance,
        initial={
            "amount": _clean_amount(returnable) if returnable > 0 else "",
            "date": timezone.localdate(),
        },
    )
    return _render_advance_remove(request, payment, balance, form)


def _render_advance_remove(request, payment, balance, form, invalid=False):
    context = {
        "form": form,
        "payment": payment,
        "client": payment.client,
        "advance_balance": balance,
        # What sales have already eaten. Named on the page because it is the number
        # that explains why a cash return may be capped below the deposit.
        "spent": max(payment.credited_amount - balance, Decimal("0")),
        "title": f"Avansni o'chirish: {payment.client.name}",
    }
    if is_ajax(request):
        return render(
            request, "crm/_advance_remove_modal.html", context,
            status=422 if invalid else 200,
        )
    return render(request, "crm/_advance_remove_page.html", context)


def advance_out_delete(request, pk):
    """Undo an advance return — the client's credit comes back and the till stops
    showing the money as gone. The way out of a mis-clicked refund, and the reason the
    cash-out route is safe to offer at all."""
    qs = Payment.objects.filter(kind=Payment.Kind.ADVANCE_OUT).select_related("client")
    if not request.user.can_see_all_records:
        qs = qs.filter(created_by=request.user)
    payment = get_object_or_404(qs, pk=pk)
    client, seller = payment.client, payment.created_by
    if request.method == "POST":
        summary = (
            f"{client.name} — qaytarilgan avans {payment.amount:,.0f} so'm bekor qilindi"
            f"{_date_note(payment.date)}"
        )
        payment.delete()
        # The freed credit lands back on whatever the client still owes.
        _reconcile_client_advance(client, seller)
        AuditLog.record(request.user, AuditLog.Action.VOID, "To'lov", client.pk, summary)
        messages.success(request, "Avans qaytarilishi bekor qilindi.")
        return form_reload(request, reverse("kassa"))
    return render_confirm(
        request,
        "Avans qaytarilishini bekor qilish",
        f"“{client.name}” — {payment.amount:,.0f} so'm avans qaytarilishi bekor "
        f"qilinadi: pul kassadan chiqmagan hisoblanadi va mijozning avansi tiklanadi. "
        f"Davom etasizmi?",
        "Ha, bekor qilish",
        confirm_class="btn-danger",
    )


# Advance movements are money on the client's credit pool, not on a receipt, so the
# ordinary payment edit/void refuses them: each has its own view, which also puts the
# pool back in balance afterwards.
ADVANCE_KINDS = (
    Payment.Kind.ADVANCE_IN, Payment.Kind.ADVANCE_USED, Payment.Kind.ADVANCE_OUT,
)


def payment_delete(request, pk):
    """Void a mistaken payment by removing it. The debt it covered is restored
    automatically (remaining is derived). Admins/managers may void any payment;
    a seller may void only payments they took in themselves."""
    qs = Payment.objects.select_related("sale", "sale__client")
    if not request.user.can_see_all_records:
        qs = qs.filter(created_by=request.user)
    payment = get_object_or_404(qs, pk=pk)
    if payment.kind in ADVANCE_KINDS:
        messages.error(request, "Avans to'lovi bu yerdan o'chirilmaydi.")
        return form_reload(request, reverse("kassa"))
    if request.method == "POST":
        sale_pk = payment.sale_id
        sale = payment.sale
        summary = (
            f"{payment.sale.client.name} — {payment.amount:,.0f} so'm "
            f"({payment.get_method_display()}){_date_note(payment.date)}"
        )
        payment.delete()
        # The client's deadlines may have been counted from this payment; with it gone
        # the clock falls back to their previous repayment — restoring the old days.
        recompute_client_debt_deadlines(sale.client_id)
        AuditLog.record(request.user, AuditLog.Action.VOID, "To'lov", sale_pk, summary)
        messages.success(request, "To'lov o'chirildi — qarz qayta tiklandi.")
        return form_reload(request, reverse("sale_detail", args=[sale_pk]))
    return render_confirm(
        request,
        "To'lovni bekor qilish",
        f"“{payment.sale.client.name}” — {payment.amount:,.0f} so'm to'lov "
        f"({payment.get_method_display()}) o'chiriladi va qarz qayta tiklanadi. "
        f"Davom etasizmi?",
        "Ha, o'chirish",
        confirm_class="btn-danger",
    )


def payment_edit(request, pk):
    """Fix a mistaken payment (Kirim) — amount, currency, method, commission, note.
    The sale's remaining debt re-derives from the new amount automatically. Admins/
    managers may edit any payment; a seller may edit only payments they took in
    themselves. The amount is capped so the sale can't become over-paid."""
    qs = Payment.objects.select_related("sale", "sale__client")
    if not request.user.can_see_all_records:
        qs = qs.filter(created_by=request.user)
    payment = get_object_or_404(qs, pk=pk)
    if payment.kind in ADVANCE_KINDS:
        messages.error(request, "Avans to'lovi bu yerdan tahrirlanmaydi.")
        return form_reload(request, reverse("kassa"))
    # This receipt's ceiling: the sale's remaining already excludes what this payment
    # credited, so add that back to get how much this one may cover.
    max_amount = payment.sale.debt_remaining + payment.credited_amount
    title = "To'lovni tahrirlash"
    # Read before the form validates: a ModelForm writes the posted values onto its
    # instance while cleaning, so afterwards the date it used to carry is gone.
    was_date = payment.date
    form = PaymentEditForm(request.POST or None, instance=payment, max_amount=max_amount)
    if request.method == "POST":
        if form.is_valid():
            form.save()
            recompute_client_debt_deadlines(payment.sale.client_id)
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "To'lov", payment.sale_id,
                f"Mijoz {payment.sale.client.name} to'lovi "
                f"({payment.get_method_display()}){_usd_note(form.cleaned_data)} "
                f"— {payment.amount:,.0f} so'm{_date_note(payment.date, was_date)}",
            )
            messages.success(request, "To'lov yangilandi.")
            return form_success(request, reverse("kassa"))
        return form_response(
            request, form, title, invalid=True,
            modal_template="crm/_payment_edit_modal.html",
        )
    return form_response(
        request, form, title, modal_template="crm/_payment_edit_modal.html"
    )


# --- Mijozlar to'lovlari (client payments) ------------------------------------

# What this page counts as "the client paid us": money that actually changed hands.
# `is_opening` advances are dropped — they carry a balance from before the CRM (or
# cash taken into the drawer earlier), not money handed over on their date.
RECEIVED_PAYMENT_KINDS = (
    Payment.Kind.SALE,
    Payment.Kind.DEBT,
    Payment.Kind.ADVANCE_IN,
)

# Listed, but never counted. Spending held credit on a receipt moves no new money:
# those so'm already arrived — and were already shown — as the ADVANCE_IN deposit,
# so adding them to a total would report money the client never handed over. The row
# still earns its place, because without it a receipt looks unpaid on the page that
# is supposed to say how it got paid.
CLIENT_PAYMENT_KINDS = RECEIVED_PAYMENT_KINDS + (Payment.Kind.ADVANCE_USED,)

# Every money figure on this page carries this filter, so an advance being spent can
# never leak into a sum.
RECEIVED = ~Q(kind=Payment.Kind.ADVANCE_USED)

# How each kind reads in the list: (label, badge class).
_CLIENT_PAYMENT_LABELS = {
    Payment.Kind.SALE: ("Sotuvda to'landi", "badge-neutral"),
    Payment.Kind.DEBT: ("Qarz to'lovi", "badge-ok"),
    Payment.Kind.ADVANCE_IN: ("Avans (oldindan)", "badge-info"),
    Payment.Kind.ADVANCE_USED: ("Avansdan yechildi", "badge-shipped"),
}


def _payment_scope(user):
    """The client payments a user may see: everything for an admin/manager, and for
    a seller the payments on their own sales plus the advances they took in
    themselves — the same rule the client history timeline uses.

    `client_pk` is annotated because the client hangs off two different places: a
    per-sale payment reaches it through the sale, an advance deposit carries it
    directly. Grouping and filtering by client need the one column."""
    qs = (
        Payment.objects.filter(kind__in=CLIENT_PAYMENT_KINDS, is_opening=False)
        .select_related("sale", "sale__client", "client", "created_by")
        .annotate(client_pk=Coalesce("sale__client", "client"))
    )
    if user.can_see_all_records:
        return qs
    return qs.filter(Q(sale__sales_rep=user) | Q(sale__isnull=True, created_by=user))


def _filter_payments(request):
    """Client payments for the current filters, newest first.

    Dates work exactly as they do on the sales list: a dan..gacha window the user
    picked always applies, filters or not. With none picked the unfiltered page shows
    today, but a content filter — a client, a method, a search term — runs over every
    date. Picking a client from the drawer is how you ask "what has this person ever
    paid us", and answering for today alone would make it useless.

    Returns (queryset, filters, has_filters)."""
    qs = _payment_scope(request.user)
    keys = ("client", "rep", "method", "currency", "kind")
    filters = {key: request.GET.get(key, "") for key in keys}
    filters["q"] = request.GET.get("q", "").strip()

    kinds = {str(k) for k in CLIENT_PAYMENT_KINDS}
    if filters["kind"] not in kinds:
        filters["kind"] = ""
    if filters["method"] not in dict(Payment.Method.choices):
        filters["method"] = ""
    if filters["currency"] not in dict(Payment.Currency.choices):
        filters["currency"] = ""

    has_filters = bool(
        filters["q"]
        or filters["client"].isdigit()
        or filters["kind"]
        or filters["method"]
        or filters["currency"]
        or (filters["rep"].isdigit() and request.user.can_see_all_records)
    )

    dates = _date_range_context(request)
    windowed = _picked_date_window(request) or not has_filters
    # Empty when no window is in force, which is what the picker reads as "Hammasi".
    filters["dan"] = dates["date_from"].isoformat() if windowed else ""
    filters["gacha"] = dates["date_to"].isoformat() if windowed else ""
    if windowed:
        qs = qs.filter(date__gte=dates["date_from"], date__lte=dates["date_to"])

    if filters["q"]:
        # The client sits behind two different paths, so match the clients first and
        # then filter the payments by the pks that came back.
        pks = _client_search(_visible_clients(request.user), filters["q"]).values("pk")
        qs = qs.filter(client_pk__in=pks)
    if filters["client"].isdigit():
        qs = qs.filter(client_pk=filters["client"])
    if filters["kind"]:
        qs = qs.filter(kind=filters["kind"])
    if filters["method"]:
        qs = qs.filter(method=filters["method"])
    if filters["currency"]:
        qs = qs.filter(currency=filters["currency"])
    if filters["rep"].isdigit() and request.user.can_see_all_records:
        qs = qs.filter(created_by_id=filters["rep"])
    return qs.order_by("-date", "-created_at"), filters, has_filters


# Sums the KPI cards and the per-client rows are built from. `amount` is the so'm
# value the client handed over — gross, like the kassa kirim ledger: the bank's cut is
# shown beside it rather than quietly netted off. Everything here is scoped to
# RECEIVED; `from_advance` is the one figure that counts the other side, and it is
# reported apart from the totals precisely so it can't be mistaken for income.
_PAYMENT_AGGREGATES = {
    "total": Sum("amount", filter=RECEIVED),
    "cash": Sum("amount", filter=RECEIVED & Q(method=Payment.Method.CASH)),
    "card": Sum("amount", filter=RECEIVED & Q(method=Payment.Method.CARD)),
    "transfer": Sum("amount", filter=RECEIVED & Q(method=Payment.Method.TRANSFER)),
    "commission": Sum("commission", filter=RECEIVED),
    # A sum split across receipts is one payment, however many rows it took.
    "count": (
        Count("pk", filter=RECEIVED & Q(batch__isnull=True))
        + Count("batch", filter=RECEIVED, distinct=True)
    ),
    "from_advance": Sum("amount", filter=Q(kind=Payment.Kind.ADVANCE_USED)),
}


def _payment_totals(payments):
    """Period totals for the payments shown, with the method split. Empty sums come
    back as None from the database; they are zeroed here so the template can do
    arithmetic on them."""
    totals = payments.aggregate(**_PAYMENT_AGGREGATES)
    for key, value in totals.items():
        if value is None:
            totals[key] = Decimal("0")
    # Clients who actually paid — a client whose only row is an advance being spent
    # handed nothing over in this window. `client_pk` is an annotation, so the default
    # -date ordering has to go: Django would otherwise carry the ordering columns into
    # the SELECT and make every row distinct on its own.
    totals["clients"] = (
        payments.filter(RECEIVED).order_by().values("client_pk").distinct().count()
    )
    total = totals["total"] or Decimal("0")
    for key in ("cash", "card", "transfer"):
        totals[f"{key}_pct"] = (totals[key] / total * 100) if total else 0
    return totals


def _payment_row(p):
    """One stored payment as a display row. The client is resolved here (a sale payment
    reaches it through the sale, an advance carries it directly) so the template
    doesn't have to ask twice on every line."""
    client = p.sale.client if p.sale else p.client
    label, badge = _CLIENT_PAYMENT_LABELS[p.kind]
    return {
        "pk": p.pk,
        "date": p.date,
        "client": client,
        "label": label,
        "badge": badge,
        "is_advance": p.kind == Payment.Kind.ADVANCE_IN,
        # False on an advance being spent: the row is shown, but no total counts
        # it, and the page says so on the line itself.
        "counted": p.kind != Payment.Kind.ADVANCE_USED,
        "sale_pk": p.sale_id,
        "sale_pks": [p.sale_id] if p.sale_id else [],
        "parts": [],
        "to_advance": Decimal("0"),
        "method": p.get_method_display(),
        "method_code": p.method,
        "currency": p.currency,
        "amount": p.amount,
        "amount_original": p.original_amount,
        "exchange_rate": p.exchange_rate,
        "commission": p.commission,
        # The reconciliation stamps its rows with a note that repeats the label
        # word for word ("Avansdan yechildi"); printing both just says it twice.
        "note": "" if p.note == label else p.note,
        "created_by": p.created_by,
    }


def _merged_payment_row(parts):
    """The row for a sum that reached several receipts: the whole sum on one line, with
    its slices carried along under `parts` — each receipt's own figure, and the place
    to fix a slice, since a correction is still made on the row that holds the money."""
    parts = parts[::-1]  # listed newest first; the slices read in the order they were paid
    head = next((part for part in parts if not part["is_advance"]), parts[0])

    def total(key):
        return sum((part[key] for part in parts), Decimal("0"))

    return {
        **head,
        "sale_pk": None,
        "sale_pks": [part["sale_pk"] for part in parts if part["sale_pk"]],
        "parts": parts,
        # What was left over once every receipt was settled and went on to their credit.
        "to_advance": sum(
            (part["amount"] for part in parts if part["is_advance"]), Decimal("0")
        ),
        "amount": total("amount"),
        "amount_original": total("amount_original"),
        "commission": total("commission"),
    }


def _payment_rows(payments):
    """One display row per sum the client handed over (`Payment.batch`): 10 mln entered
    is 10 mln here, whichever receipts it was spread across. Slices that have since been
    edited onto another day or method no longer describe the same money, so they stand
    on their own line rather than be folded into a row that would misreport them."""
    groups = {}
    for p in payments:
        key = p.pk
        if p.batch:
            key = (
                p.batch, p.kind == Payment.Kind.ADVANCE_USED, p.date, p.method, p.currency,
                p.created_by_id,
            )
        groups.setdefault(key, []).append(_payment_row(p))
    return [
        _merged_payment_row(parts) if len(parts) > 1 else parts[0]
        for parts in groups.values()
    ]


def _payment_client_rows(payments):
    """One row per client for the same payments: what they paid in the period, split
    by method, with how many payments and when the last one landed. Biggest payer
    first — the question this view answers is who has been paying.

    `from_advance` sits outside the total, as everywhere else on this page. `last` is
    the last payment they MADE, so an advance being spent does not pass for one."""
    agg = (
        payments.order_by()
        .values("client_pk")
        .annotate(**_PAYMENT_AGGREGATES, last=Max("date", filter=RECEIVED))
        .order_by("-total")
    )
    agg = list(agg)
    clients = Client.objects.in_bulk([r["client_pk"] for r in agg if r["client_pk"]])
    rows = []
    for r in agg:
        client = clients.get(r["client_pk"])
        if client is None:  # a payment whose client was deleted — nothing to show
            continue
        rows.append({
            "client": client,
            "total": r["total"] or Decimal("0"),
            "cash": r["cash"] or Decimal("0"),
            "card": r["card"] or Decimal("0"),
            "transfer": r["transfer"] or Decimal("0"),
            "from_advance": r["from_advance"] or Decimal("0"),
            "count": r["count"],
            "last": r["last"],
        })
    return rows


def _payment_filter_chips(request, filters, clients, reps):
    kind_labels = dict(Payment.Kind.choices)
    method_labels = dict(Payment.Method.choices)
    currency_labels = dict(Payment.Currency.choices)
    client = (
        clients.filter(pk=filters["client"]).first() if filters["client"].isdigit() else None
    )
    rep = reps.filter(pk=filters["rep"]).first() if reps and filters["rep"].isdigit() else None
    return _filter_chips(request, [
        {"param": "client", "label": "Mijoz", "value": client.name if client else ""},
        {"param": "rep", "label": "Qabul qildi", "value": str(rep) if rep else ""},
        {"param": "kind", "label": "Turi", "value": kind_labels.get(filters["kind"], "")},
        {"param": "method", "label": "Usul", "value": method_labels.get(filters["method"], "")},
        {"param": "currency", "label": "Valyuta",
         "value": currency_labels.get(filters["currency"], "")},
    ])


def payment_list(request):
    """Mijozlar to'lovlari — the money clients have handed over: every payment on a
    sale, every debt repayment and every advance deposit.

    Two ways to read the same set: `?korinish=mijoz` groups it by client (who paid
    how much), anything else lists the payments themselves. Both share one filter
    set, so a chosen client, method or period carries between them."""
    payments, filters, has_filters = _filter_payments(request)
    by_client = request.GET.get("korinish") == "mijoz"
    # Carried in `filters` so the search box and the filter drawer (plain GET forms)
    # keep the chosen view when they submit.
    filters["korinish"] = "mijoz" if by_client else ""
    totals = _payment_totals(payments)

    clients = _visible_clients(request.user).order_by("name")
    reps = (
        User.objects.filter(is_active=True).order_by("first_name", "username")
        if request.user.can_see_all_records
        else None
    )
    active_filters = _payment_filter_chips(request, filters, clients, reps)
    if by_client:
        page = Paginator(_payment_client_rows(payments), 25).get_page(
            request.GET.get("page")
        )
    else:
        page = Paginator(_payment_rows(payments), 25).get_page(request.GET.get("page"))
    export_qs = request.GET.urlencode()
    return render(request, "crm/payment_list.html", {
        "page": page,
        "by_client": by_client,
        "totals": totals,
        "filters": filters,
        "clients": clients,
        "reps": reps,
        "rep_label": "Kim qabul qildi",
        "payment_kinds": [
            (str(k), _CLIENT_PAYMENT_LABELS[k][0]) for k in CLIENT_PAYMENT_KINDS
        ],
        # Which of the two readings to show. It lives in the filter drawer with
        # everything else that shapes the page, rather than as its own control.
        "view_options": [("", "To'lovlar"), ("mijoz", "Mijozlar bo'yicha")],
        "active_filters": active_filters,
        "filter_count": len(active_filters),
        "has_filters": has_filters,
        "filter_url": reverse("payment_list"),
        "search_placeholder": "Mijoz ismi yoki telefoni bo'yicha qidirish…",
        "export_url": reverse("payment_export") + (f"?{export_qs}" if export_qs else ""),
        **_windowed_filter_context(
            request, "payment_list", filters, has_filters,
            keep=("client", "rep", "method", "currency", "kind"),
        ),
    })


def payment_export(request):
    """Excel (.xlsx) of the client payments for the current filters — two tabs: every
    payment, and the same money totalled per client.

    Money received and money drawn from an advance go in SEPARATE columns, so that
    selecting the Summa column in Excel gives the same figure the page shows. Putting
    both in one column would hand whoever opens the file a total the CRM never claims."""
    payments, _, _ = _filter_payments(request)
    detail_headers = [
        "Sana", "Mijoz", "Turi", "Chek", "Usul", "Valyuta", "Asl summa", "Kurs",
        "Summa (so'm)", "Avansdan (jamiga kirmaydi)", "Bank komissiyasi",
        "Kim qabul qildi", "Izoh",
    ]
    detail_rows = [
        [
            r["date"].strftime("%d.%m.%Y"),
            r["client"].name if r["client"] else "",
            r["label"],
            ", ".join(f"#{pk}" for pk in r["sale_pks"]),
            r["method"],
            dict(Payment.Currency.choices).get(r["currency"], ""),
            float(r["amount_original"]),
            float(r["exchange_rate"]) if r["currency"] == Payment.Currency.USD else "",
            float(r["amount"]) if r["counted"] else "",
            "" if r["counted"] else float(r["amount"]),
            float(r["commission"]),
            str(r["created_by"]),
            r["note"],
        ]
        for r in _payment_rows(payments)
    ]
    client_headers = [
        "Mijoz", "Telefon", "To'lovlar soni", "Oxirgi to'lov",
        "Naqd", "Karta", "O'tkazma", "Jami to'langan",
        "Avansdan yopilgan (jamiga kirmaydi)",
    ]
    client_rows = [
        [
            r["client"].name,
            r["client"].phone,
            r["count"],
            r["last"].strftime("%d.%m.%Y") if r["last"] else "",
            float(r["cash"]),
            float(r["card"]),
            float(r["transfer"]),
            float(r["total"]),
            float(r["from_advance"]),
        ]
        for r in _payment_client_rows(payments)
    ]
    money = "#,##0.00"
    return _xlsx_book_response("mijozlar-tolovlari.xlsx", [
        ("To'lovlar", detail_headers, detail_rows,
         {7: money, 9: money, 10: money, 11: money}),
        ("Mijozlar bo'yicha", client_headers, client_rows,
         {5: money, 6: money, 7: money, 8: money, 9: money}),
    ])


# Where the part of a return's value that the open debt did not soak up went — the
# drawer's "Pul qayerga ketdi" choice. "debt" is a return with no settlement at all:
# the whole value cancelled debt and no money moved.
_RETURN_SETTLE_LABELS = {
    "debt": "Hammasi qarzdan ayirildi",
    "advance": "Ortig'i avansga o'tdi",
    "refund": "Ortig'i naqd qaytarildi",
}


def _return_scope(user):
    """Every return the user may see. A seller sees the returns on their own sales —
    the same receipts their Sotuvlar page reaches; admins/managers see all."""
    qs = Return.objects.select_related(
        "sale", "sale__client", "sale__sales_rep", "sale_item", "product",
        "settlement", "created_by",
    )
    if user.can_see_all_records:
        return qs
    return qs.filter(sale__sales_rep=user)


def _filter_returns(request):
    """Returns for the current filters, newest first.

    Dates work as on the sales and payments lists — a picked window always applies, a
    content filter with none picked searches every date — except for what the bare
    page opens on: the whole current month rather than today. Goods come back a few
    times a month, not a few times a day, so a today-default would greet the page
    empty. Returns (queryset, filters, has_filters)."""
    qs = _return_scope(request.user)
    keys = ("client", "product", "rep", "settle")
    filters = {key: request.GET.get(key, "") for key in keys}
    filters["q"] = request.GET.get("q", "").strip()
    if filters["settle"] not in _RETURN_SETTLE_LABELS:
        filters["settle"] = ""

    has_filters = bool(
        filters["q"]
        or filters["client"].isdigit()
        or filters["product"].isdigit()
        or filters["settle"]
        or (filters["rep"].isdigit() and request.user.can_see_all_records)
    )

    dates = _date_range_context(request, default_window="month")
    windowed = _picked_date_window(request) or not has_filters
    # Empty when no window is in force, which is what the picker reads as "Hammasi".
    filters["dan"] = dates["date_from"].isoformat() if windowed else ""
    filters["gacha"] = dates["date_to"].isoformat() if windowed else ""
    if windowed:
        qs = qs.filter(date__gte=dates["date_from"], date__lte=dates["date_to"])

    if filters["q"]:
        # A return is looked up by who brought it back or by what came back.
        qs = _client_search(
            qs, filters["q"], "sale__client",
            extra=Q(product__name__icontains=filters["q"])
            | Q(note__icontains=filters["q"]),
        )
    if filters["client"].isdigit():
        qs = qs.filter(sale__client_id=filters["client"])
    if filters["product"].isdigit():
        qs = qs.filter(product_id=filters["product"])
    if filters["rep"].isdigit() and request.user.can_see_all_records:
        qs = qs.filter(sale__sales_rep_id=filters["rep"])
    if filters["settle"] == "debt":
        qs = qs.filter(settlement__isnull=True)
    elif filters["settle"] == "advance":
        qs = qs.filter(settlement__kind=Payment.Kind.RETURN_CREDIT)
    elif filters["settle"] == "refund":
        qs = qs.filter(settlement__kind=Payment.Kind.REFUND_OUT)
    return qs.order_by("-date", "-created_at"), filters, has_filters


def _return_totals(returns):
    """Period totals for the returns shown, split three ways by where the value went.

    A return cancels the receipt's open debt first; only the excess — money the client
    had already paid — becomes a settlement payment, parked as advance or handed back
    in cash. So the debt share is what is left of the value once both are taken off,
    and the three always add back up to the total."""
    totals = returns.aggregate(
        total=Sum(RETURN_AMOUNT),
        weight_kg=Sum(RETURN_WEIGHT_KG),
        advance=Sum(
            "settlement__amount", filter=Q(settlement__kind=Payment.Kind.RETURN_CREDIT)
        ),
        refund=Sum(
            "settlement__amount", filter=Q(settlement__kind=Payment.Kind.REFUND_OUT)
        ),
        count=Count("pk"),
        clients=Count("sale__client", distinct=True),
    )
    for key in ("total", "weight_kg", "advance", "refund"):
        if totals[key] is None:
            totals[key] = Decimal("0")
    totals["to_debt"] = totals["total"] - totals["advance"] - totals["refund"]
    return totals


def _return_rows(returns):
    """One display row per return, with its value split the same way as the totals:
    what cancelled debt, and what went back to the client (and how)."""
    rows = []
    for r in returns:
        settlement = r.settlement
        back = settlement.amount if settlement else Decimal("0")
        rows.append({
            "ret": r,
            "to_debt": r.amount - back,
            "back": back,
            "back_is_refund": (
                settlement is not None and settlement.kind == Payment.Kind.REFUND_OUT
            ),
        })
    return rows


def _return_filter_chips(request, filters, clients, products, reps):
    client = (
        clients.filter(pk=filters["client"]).first() if filters["client"].isdigit() else None
    )
    product = (
        products.filter(pk=filters["product"]).first()
        if filters["product"].isdigit() else None
    )
    rep = reps.filter(pk=filters["rep"]).first() if reps and filters["rep"].isdigit() else None
    return _filter_chips(request, [
        {"param": "client", "label": "Mijoz", "value": client.name if client else ""},
        {"param": "product", "label": "Mahsulot", "value": product.name if product else ""},
        {"param": "rep", "label": "Sotuvchi", "value": str(rep) if rep else ""},
        {"param": "settle", "label": "Pul",
         "value": _RETURN_SETTLE_LABELS.get(filters["settle"], "")},
    ])


def return_list(request):
    """Vazvratlar — every return on one page, instead of one sale page at a time.

    Each row says where the returned value went: the part that cancelled the
    receipt's open debt, and the part handed back to the client as advance or cash.
    Returns are still entered from the sale itself (the "Qaytarish" button); this
    page lists, filters and exports them, and its edit/delete icons are the same
    ones the sale page shows."""
    returns, filters, has_filters = _filter_returns(request)
    totals = _return_totals(returns)

    clients = _visible_clients(request.user).order_by("name")
    # Only products that have ever come back — the drawer is a filter, not a catalogue.
    products = Product.objects.filter(
        pk__in=_return_scope(request.user).values("product")
    ).order_by("name")
    reps = (
        User.objects.filter(is_active=True).order_by("first_name", "username")
        if request.user.can_see_all_records
        else None
    )
    active_filters = _return_filter_chips(request, filters, clients, products, reps)
    page = Paginator(returns, 25).get_page(request.GET.get("page"))
    page.object_list = _return_rows(page.object_list)
    export_qs = request.GET.urlencode()
    return render(request, "crm/return_list.html", {
        "page": page,
        "totals": totals,
        "filters": filters,
        "clients": clients,
        "products": products,
        "reps": reps,
        "settle_options": list(_RETURN_SETTLE_LABELS.items()),
        "active_filters": active_filters,
        "filter_count": len(active_filters),
        "has_filters": has_filters,
        "filter_url": reverse("return_list"),
        "search_placeholder": "Mijoz, telefon yoki mahsulot bo'yicha qidirish…",
        "export_url": reverse("return_export") + (f"?{export_qs}" if export_qs else ""),
        **_windowed_filter_context(
            request, "return_list", filters, has_filters,
            keep=("client", "product", "rep", "settle"),
            default_window="month",
        ),
    })


def return_export(request):
    """Excel (.xlsx) of the returns for the current filters — exactly the rows the
    page shows. The two ways money went back to the client get a column each, so
    summing any money column in Excel gives the matching figure on the page."""
    returns, _, _ = _filter_returns(request)
    headers = [
        "Sana", "Mijoz", "Chek", "Mahsulot", "Miqdor", "Birlik", "Narxi", "Qiymati",
        "Qarzdan ayirildi", "Avansga o'tdi", "Naqd qaytarildi",
        "Sotuvchi", "Izoh",
    ]
    rows = []
    for row in _return_rows(returns):
        r = row["ret"]
        product = r.product.name
        if r.sale_item.variant_label:
            product += f" ({r.sale_item.variant_label})"
        rows.append([
            r.date.strftime("%d.%m.%Y"),
            r.sale.client.name,
            f"#{r.sale_id}",
            product,
            float(r.weight),
            r.dimension,
            float(r.price),
            float(r.amount),
            float(row["to_debt"]),
            "" if row["back_is_refund"] or not row["back"] else float(row["back"]),
            float(row["back"]) if row["back_is_refund"] else "",
            str(r.sale.sales_rep),
            r.note,
        ])
    money = "#,##0.00"
    return _xlsx_response(
        "vazvratlar.xlsx", "Vazvratlar", headers, rows,
        {5: "#,##0.###", 7: money, 8: money, 9: money, 10: money, 11: money},
    )


def _returnable_lines(user, client):
    """The client's sale lines that still have something left to return — the rows of
    the vazvrat table, newest receipt first. Only receipts the user may see are read,
    so a seller never lists a line off someone else's sale.

    Each line carries `left` (still returnable, in its own unit) and its receipt's
    `open_debt`, the figure the table's running summary splits the typed value
    against. Returns (lines, can_overpay): the second is True when some return off
    these lines could exceed its receipt's debt — only then does the form ask whether
    the excess goes to advance or back in cash (see `ReturnForm.can_overpay`)."""
    if client is None:
        return [], False
    sales = (
        Sale.objects.visible_to(user).filter(client=client)
        .select_related("sales_rep")
        .prefetch_related("items__product", "items__returns", "returns")
        .order_by("-date", "-created_at")
    )
    lines, can_overpay = [], False
    for sale in sales:
        items = [item for item in sale.items.all() if ReturnForm.returnable(item) > 0]
        if not items:
            continue
        open_debt = max(Decimal("0"), sale.debt_remaining)
        value = Decimal("0")
        for item in items:
            item.left = ReturnForm.returnable(item)
            item.open_debt = open_debt
            value += item.left * item.price
            lines.append(item)
        can_overpay = can_overpay or value > open_debt
    return lines, can_overpay


def _return_batch_summary(lines, typed):
    """What the typed rows come to, split the way saving will split them: each
    receipt's share cancels that receipt's own open debt first, and only the rest goes
    back to the client. Drawn under the table; the page script keeps it live."""
    by_pk = {line.pk: line for line in lines}
    per_sale = {}
    count = 0
    for pk, quantity in typed:
        line = by_pk.get(pk)
        if line is None:
            continue
        count += 1
        debt_and_value = per_sale.setdefault(line.sale_id, [line.open_debt, Decimal("0")])
        debt_and_value[1] += quantity * line.price
    total = sum((value for _, value in per_sale.values()), Decimal("0"))
    to_debt = sum((min(value, debt) for debt, value in per_sale.values()), Decimal("0"))
    return {"count": count, "total": total, "to_debt": to_debt, "back": total - to_debt}


def _save_return_rows(form, by_pk):
    """Write each typed row of a vazvrat as its own Return.

    Every row is judged by `ReturnForm` against a freshly read receipt, so a second
    line off the same receipt sees the debt the first one already cancelled, and the
    till check sees the cash an earlier row already handed back. The return is booked
    to its receipt's own seller, like a single return. Returns (saved, errors) — saved
    is [(return, to_debt, excess, refunded)]; any error means the caller rolls the
    whole vazvrat back."""
    cd = form.cleaned_data
    saved, errors = [], []
    for pk, quantity in form.rows:
        line = by_pk[pk]
        sale = Sale.objects.prefetch_related("items__product", "returns").get(pk=line.sale_id)
        seller = sale.sales_rep
        data = {
            "sale_item": pk,
            "weight": str(quantity),
            "note": cd["note"],
            "settlement": cd["settlement"],
        }
        row = ReturnForm(data, sale=sale, user=seller)
        if not row.is_valid():
            reasons = row.non_field_errors() or [
                error for field_errors in row.errors.values() for error in field_errors
            ]
            errors.append(f"#{sale.pk} · {line.product.name}: {reasons[0]}")
            continue
        ret = row.save(commit=False)
        ret.created_by = seller
        ret.date = cd["date"]
        ret.save()
        saved.append((ret, *_settle_return(ret, row, seller, apply_advance=False)))
    return saved, errors


def return_create(request):
    """Yangi vazvrat: goods a client brought back, across as many of their receipts as
    the visit covered, entered in one go.

    Opened bare it asks for the client; picking one reloads it with that client's
    returnable lines (`?client=`). On save every typed row becomes its own `Return`,
    judged and settled exactly as a single return from the sale page is — the same
    quantity cap, the same debt-first split, the same till check. All rows or none:
    one refused row rolls the whole vazvrat back and the table comes back filled in,
    with the reason.

    Fresh advance credit is spent on the client's open receipts once, after every row
    is in (see `_settle_return`)."""
    clients = _visible_clients(request.user).order_by("name")
    raw = request.POST.get("client") if request.method == "POST" else request.GET.get("client")
    client = clients.filter(pk=raw).first() if raw and raw.isdigit() else None
    form = ReturnBatchForm(
        request.POST or None, clients=clients,
        initial={"client": client.pk} if client else None,
    )
    # Picking another client reloads the dialog for them (see base.html).
    form.fields["client"].widget.attrs.update(
        {"data-return-client": "", "data-url": reverse("return_create")}
    )
    lines, can_overpay = _returnable_lines(request.user, client)
    if not can_overpay:
        # Nothing returnable here can exceed its debt — the question has no answer.
        del form.fields["settlement"]

    if request.method == "POST" and form.is_valid():
        by_pk = {line.pk: line for line in lines}
        if any(pk not in by_pk for pk, _ in form.rows):
            form.add_error(
                None,
                "Qatorlardan biri bu mijozga tegishli emas yoki undan qaytariladigan "
                "tovar qolmagan. Oynani qayta oching.",
            )
        else:
            with transaction.atomic():
                saved, errors = _save_return_rows(form, by_pk)
                if errors:
                    transaction.set_rollback(True)
                else:
                    # Spend the credit once, now that every receipt's debt is final.
                    for seller in {
                        ret.created_by for ret, _, excess, refunded in saved
                        if excess > 0 and not refunded
                    }:
                        _apply_advance_to_open_sales(client, seller)
                    for ret, to_debt, excess, refunded in saved:
                        AuditLog.record(
                            request.user, AuditLog.Action.RETURN, "Qaytarish", ret.sale_id,
                            f"Mijoz {client.name} qaytardi ({ret.product.name}) — "
                            f"{ret.amount:,.0f} so'm; qarzdan {to_debt:,.0f}, "
                            f"ortiqcha {excess:,.0f} "
                            f"({'naqd berildi' if refunded else 'avansga'})"
                            f"{_on_behalf(request.user, ret.created_by)}",
                        )
            if errors:
                for error in errors:
                    form.add_error(None, error)
            else:
                refunded = form.cleaned_data["settlement"] == ReturnForm.SETTLE_REFUND
                messages.success(
                    request,
                    f"Vazvrat saqlandi — {len(saved)} ta qator. " + _return_message(
                        sum((ret.amount for ret, *_ in saved), Decimal("0")),
                        sum((to_debt for _, to_debt, _, _ in saved), Decimal("0")),
                        sum((excess for _, _, excess, _ in saved), Decimal("0")),
                        refunded,
                    ),
                )
                return form_success(request, reverse("return_list"))

    typed = dict(parse_return_rows(request.POST)) if request.method == "POST" else {}
    for line in lines:
        quantity = typed.get(line.pk)
        line.typed = format(quantity.normalize(), "f") if quantity else ""
    sellers = {line.sale.sales_rep for line in lines}
    seller = next(iter(sellers)) if len(sellers) == 1 else None
    context = {
        "form": form,
        "title": "Yangi vazvrat",
        "client": client,
        "lines": lines,
        "can_overpay": can_overpay,
        "summary": _return_batch_summary(lines, list(typed.items())),
        # Whose till a cash refund leaves — shown only when there is one seller to name.
        "acting_seller": seller,
        "cash_on_hand": seller_cash_on_hand(seller) if seller and can_overpay else None,
    }
    if is_ajax(request):
        return render(
            request, "crm/_return_batch_modal.html", context,
            status=422 if request.method == "POST" else 200,
        )
    return render(request, "crm/_return_batch_page.html", context)


def _audit_rows(request):
    """The audit trail for the current filters. Admins/managers see every action; a
    seller sees only their own. The trail only grows, so it is filterable by who
    acted, which action, a date window and free text — otherwise a single entry
    becomes unfindable past the first few pages. Shared by the page and its export."""
    logs = AuditLog.objects.select_related("user")
    if not request.user.can_see_all_records:
        logs = logs.filter(user=request.user)

    filters = {key: request.GET.get(key, "") for key in ("rep", "action", "dan", "gacha")}
    filters["q"] = request.GET.get("q", "").strip()

    if filters["q"]:
        logs = logs.filter(
            Q(summary__icontains=filters["q"]) | Q(target_type__icontains=filters["q"])
        )

    reps = rep_obj = None
    if request.user.can_see_all_records:
        reps = User.objects.filter(is_active=True).order_by(
            "first_name", "last_name", "username"
        )
        if filters["rep"].isdigit():
            rep_obj = reps.filter(pk=filters["rep"]).first()
            if rep_obj:
                logs = logs.filter(user=rep_obj)

    actions = AuditLog.Action.choices
    action_label = dict(actions).get(filters["action"], "")
    if action_label:
        logs = logs.filter(action=filters["action"])

    # A full history, so dates only bite once the user actually sets them.
    date_from = _parse_date(filters["dan"])
    date_to = _parse_date(filters["gacha"])
    if date_from and date_to and date_to < date_from:
        date_from, date_to = date_to, date_from
        filters["dan"], filters["gacha"] = date_from.isoformat(), date_to.isoformat()
    if date_from:
        logs = logs.filter(created_at__date__gte=date_from)
    if date_to:
        logs = logs.filter(created_at__date__lte=date_to)

    active_filters = _filter_chips(request, [
        {"param": "rep", "label": "Kim", "value": str(rep_obj) if rep_obj else ""},
        {"param": "action", "label": "Amal", "value": action_label},
        {"param": "dan", "label": "Sanadan",
         "value": date_from.strftime("%d.%m.%Y") if date_from else ""},
        {"param": "gacha", "label": "Sanagacha",
         "value": date_to.strftime("%d.%m.%Y") if date_to else ""},
    ])
    return logs, filters, reps, actions, active_filters


def _audit_links(logs, user):
    """{log.pk: url} — where each trail line leads, for the lines that still have
    somewhere to go.

    Deleted and voided records are left out on purpose: the line survives, the thing it
    happened to does not. Everything else is resolved in batches, one query per kind of
    target on the page rather than one per row.

    "To'lov" and "Qaytarish" are filed under what the money was ABOUT rather than the
    payment row itself — and not always under the same thing: a debt payment carries its
    client, a voided receipt payment carries its sale. Both are tried, and the one whose
    client's name appears in the line's own text wins. A link that opens some unrelated
    client's page would be worse than no link at all."""
    dead = {AuditLog.Action.DELETE, AuditLog.Action.VOID}
    live = [log for log in logs if log.action not in dead and log.target_id]

    def pks(*types):
        return {log.target_id for log in live if log.target_type in types}

    sales = Sale.objects.select_related("client").in_bulk(pks("Sotuv", "To'lov", "Qaytarish"))
    clients = Client.objects.in_bulk(pks("Mijoz", "To'lov"))
    products = Product.objects.in_bulk(pks("Mahsulot"))
    entries = StockEntry.objects.in_bulk(pks("Ombor"))
    employees = Employee.objects.in_bulk(pks("Xodim"))

    def existing(model, *types):
        return set(model.objects.filter(pk__in=pks(*types)).values_list("pk", flat=True))

    expenses = existing(Expense, "Chiqim")
    remittances = existing(ProductionRemittance, "Topshiruv")
    payouts = existing(ProfitPayout, "Foyda")
    receipts = existing(ProductionReceipt, "Qabul", "Zakaz")
    users = existing(User, "Foydalanuvchi")

    links = {}
    for log in live:
        kind, pk, url = log.target_type, log.target_id, None
        if kind == "Sotuv" and pk in sales:
            url = reverse("sale_detail", args=[pk])
        elif kind in ("To'lov", "Qaytarish"):
            # The client is tried first: that is what almost every payment line is
            # filed under, and where a debt payment spread over several receipts
            # actually shows up. A sale id only wins when no client of that id is
            # named in the line.
            sale, client = sales.get(pk), clients.get(pk)
            if client and client.name in log.summary:
                url = reverse("client_history", args=[pk])
            elif sale and sale.client.name in log.summary:
                url = reverse("sale_detail", args=[pk])
        elif kind == "Mijoz" and pk in clients:
            url = reverse("client_history", args=[pk])
        elif kind == "Mahsulot" and pk in products:
            url = reverse("product_detail", args=[pk])
        elif kind == "Ombor" and pk in entries:
            # The entry itself has no screen; the product's page is where it shows up.
            url = reverse("product_detail", args=[entries[pk].product_id])
        elif kind == "Xodim" and pk in employees and user.can_see_payroll:
            url = reverse("employee_detail", args=[pk])
        elif kind == "Chiqim" and pk in expenses:
            url = reverse("kassa_entry_detail", args=["expense", pk])
        elif kind == "Topshiruv" and pk in remittances:
            url = reverse("kassa_entry_detail", args=["remittance", pk])
        elif kind == "Foyda" and pk in payouts:
            url = reverse("kassa_entry_detail", args=["profit", pk])
        elif kind in ("Qabul", "Zakaz") and pk in receipts:
            url = reverse("receipt_edit", args=[pk])
        elif kind == "Foydalanuvchi" and pk in users:
            url = reverse("user_edit", args=[pk])
        if url:
            links[log.pk] = url
    return links


def audit_list(request):
    """Amallar tarixi: who did what, and when — every recorded action, newest first."""
    logs, filters, reps, actions, active_filters = _audit_rows(request)
    export_qs = request.GET.urlencode()
    page = Paginator(logs, 50).get_page(request.GET.get("page"))
    # Each line's own destination, hung on the row it belongs to. The queryset caches
    # its rows, so these are the very objects the template will iterate.
    links = _audit_links(list(page.object_list), request.user)
    for log in page.object_list:
        log.link = links.get(log.pk)
    return render(request, "crm/audit_list.html", {
        "page": page,
        # The same date control the kassa carries, opening on the whole history:
        # one calendar, one pair of arrows, in the place the eye already looks for it.
        **_date_range_context(request, default_window="all"),
        "show_daterange_picker": True,
        "keep_daterange": True,
        "allow_all_window": True,
        "filters": filters,
        "reps": reps,
        "rep_label": "Kim",
        "actions": actions,
        "active_filters": active_filters,
        "filter_count": len(active_filters),
        "has_filters": bool(active_filters),
        "filter_url": reverse("audit_list"),
        "export_url": reverse("audit_export") + (f"?{export_qs}" if export_qs else ""),
        "search_placeholder": "Tafsilot bo'yicha qidirish…",
    })


def audit_export(request):
    """Excel (.xlsx) of the trail as filtered — the rows on screen, all pages of them."""
    logs, *_ = _audit_rows(request)
    headers = ["Sana", "Soat", "Kim", "Amal", "Obyekt", "ID", "Tafsilot"]
    rows = [
        [
            timezone.localtime(log.created_at).strftime("%d.%m.%Y"),
            timezone.localtime(log.created_at).strftime("%H:%M"),
            str(log.user) if log.user else "",
            log.event["label"],
            log.target_type,
            log.target_id,
            log.summary,
        ]
        # Capped: the trail grows without limit and an export is read, not archived.
        for log in logs[:20000]
    ]
    return _xlsx_response("amallar-tarixi.xlsx", "Amallar tarixi", headers, rows)


# --- Kassa (cash register) ----------------------------------------------------

def _currency_till(payments, expenses, refunds, date_from, date_to, *, som):
    """Income (by method), expense, refunds and the running balance for ONE currency
    drawer.

    The so'm drawer counts net so'm (amount − bank fee); the dollar drawer counts the
    physical dollars handed over (`amount_original`). The balance is cumulative:
    opening = everything strictly before date_from, closing = opening + in − out.

    Refunds are a third flow, kept apart from expenses: money handed back on an
    over-returned sale leaves the drawer just the same, but it is the client's money
    coming back, not a cost the business bore."""
    field = PAYMENT_NET if som else F("amount_original")
    exp_field = "amount" if som else "amount_original"

    def income(**flt):
        return payments.filter(**flt).aggregate(s=Sum(field))["s"] or Decimal("0")

    def outflow(**flt):
        return expenses.filter(**flt).aggregate(s=Sum(exp_field))["s"] or Decimal("0")

    def refund(**flt):
        return refunds.filter(**flt).aggregate(s=Sum(exp_field))["s"] or Decimal("0")

    window = {"date__gte": date_from, "date__lte": date_to}
    cash = income(method=Payment.Method.CASH, **window)
    card = income(method=Payment.Method.CARD, **window)
    bank = income(method=Payment.Method.TRANSFER, **window)
    total_in = cash + card + bank
    total_out = outflow(**window)
    total_refund = refund(**window)
    opening = (
        income(date__lt=date_from)
        - outflow(date__lt=date_from)
        - refund(date__lt=date_from)
    )
    return {
        "cash": cash, "card": card, "bank": bank, "income": total_in,
        "expense": total_out, "refund": total_refund, "opening": opening,
        "closing": opening + total_in - total_out - total_refund,
    }


def _kassa_supplier_cost(date_from, date_to, rep=None):
    """Total supplier cost (Tannarx / asl narx) of goods sold in the window — what
    the business owes suppliers for the goods it moved this period. Scoped to one
    employee when `rep` is given. Always so'm (cost prices are stored in so'm).
    `date_from=None` drops the lower bound, giving the cumulative (as-of date_to)
    figure a standing balance needs."""
    items = SaleItem.objects.filter(sale__date__lte=date_to)
    returns = Return.objects.filter(sale__date__lte=date_to, restock=True)
    if date_from is not None:
        items = items.filter(sale__date__gte=date_from)
        returns = returns.filter(sale__date__gte=date_from)
    if rep is not None:
        items = items.filter(sale__sales_rep=rep)
        returns = returns.filter(sale__sales_rep=rep)
    sold = items.aggregate(s=Sum(COST))["s"] or Decimal("0")
    # Restocked goods are back in the warehouse, so their tannarx is no longer owed.
    # Written-off returns stay in the figure — see `seller_production_debt`.
    given_back = returns.aggregate(s=Sum(RETURN_COST))["s"] or Decimal("0")
    return sold - given_back


def _kassa_remitted(date_from, date_to, rep=None):
    """Total cash handed back to production (Ishlab chiqarishga topshirilgan) in the
    window. Scoped to one seller when `rep` is given. Always so'm. `date_from=None`
    drops the lower bound for the cumulative (as-of date_to) total."""
    qs = ProductionRemittance.objects.filter(date__lte=date_to)
    if date_from is not None:
        qs = qs.filter(date__gte=date_from)
    if rep is not None:
        qs = qs.filter(seller=rep)
    return qs.aggregate(s=Sum("amount"))["s"] or Decimal("0")


def _kassa_paid_profit(date_from, date_to, rep=None):
    """Total profit handed up to the boss (Foyda topshirilgan) in the window. Scoped
    to one seller when `rep` is given. Always so'm. `date_from=None` drops the lower
    bound for the cumulative (as-of date_to) total."""
    qs = ProfitPayout.objects.filter(date__lte=date_to)
    if date_from is not None:
        qs = qs.filter(date__gte=date_from)
    if rep is not None:
        qs = qs.filter(seller=rep)
    return qs.aggregate(s=Sum("amount"))["s"] or Decimal("0")


def _realized_profit_by_seller(date_from, date_to, rep=None):
    """Cost-first realized profit per seller, for sales dated in the window.

    Profit is recognised only as money is collected, and a sale's collections cover
    its tannarx FIRST — only the surplus above cost counts as profit. So an unpaid
    debt sale earns nothing yet, and a part-paid one earns only what's collected
    beyond its cost:  realized = max(0, min(paid, revenue) − cost).

    Returns {seller_pk: realized_profit}. Everything is measured AFTER returns:
    net_revenue/net_cost_total drop the goods that came back, and net_paid drops money
    already handed back to the client, so an over-returned sale can't keep earning
    profit on cash it no longer holds.

    Bank fees the SELLER agreed to carry are then subtracted per seller: the client's
    debt was cleared by the full amount they transferred, so the bank's cut comes
    straight out of the seller's earnings (as it already does out of their till). A
    fee charged to the client is left alone — it stays on their balance and is still
    owed, so it costs the seller nothing. Fees follow the PAYMENT's date, the day the
    money and the fee actually moved.
    `date_from=None` drops the lower bound for the cumulative (as-of date_to) total."""
    sales = Sale.objects.filter(date__lte=date_to)
    fees = Payment.objects.filter(
        date__lte=date_to, commission__gt=0, commission_payer=Payment.Payer.SELLER
    )
    if date_from is not None:
        sales = sales.filter(date__gte=date_from)
        fees = fees.filter(date__gte=date_from)
    if rep is not None:
        sales = sales.filter(sales_rep=rep)
        fees = fees.filter(created_by=rep)
    by_seller = {}
    for s in sales.with_balance().values(
        "sales_rep", "net_revenue", "net_cost_total", "net_paid"
    ):
        realized = max(
            Decimal("0"), min(s["net_paid"], s["net_revenue"]) - s["net_cost_total"]
        )
        by_seller[s["sales_rep"]] = by_seller.get(s["sales_rep"], Decimal("0")) + realized
    for f in fees.values("created_by").annotate(s=Sum("commission")):
        uid = f["created_by"]
        by_seller[uid] = by_seller.get(uid, Decimal("0")) - (f["s"] or Decimal("0"))
    return by_seller


def _kassa_profit(date_from, date_to, rep=None):
    """Total realized (cost-first) profit in the window. Scoped to one seller when
    `rep` is given. See `_realized_profit_by_seller` for how it's recognised."""
    return sum(
        _realized_profit_by_seller(date_from, date_to, rep).values(), Decimal("0")
    )


def _kassa_net_profit(date_from, date_to, rep=None):
    """Sof foyda for the window: realized profit less every expense booked in it.

    The two halves are returned with it because both pages show them beside the net
    figure. Expenses are taken in both currencies at their so'm value — the same
    figure the per-seller rows sum, so the Jami row equals the sum of its columns.

    One formula, two callers: the kassa page and the dashboard KPI. They are read
    side by side, so the day they disagree is the day both stop being believed."""
    profit = _kassa_profit(date_from, date_to, rep)
    expenses = Expense.objects.filter(date__gte=date_from, date__lte=date_to)
    if rep is not None:
        expenses = expenses.filter(created_by=rep)
    spent = expenses.aggregate(s=Sum("amount"))["s"] or Decimal("0")
    return profit, spent, profit - spent


def _kassa_summary(date_from, date_to, rep=None):
    """Two side-by-side till drawers — so'm and dollar — each with its income by
    method, expense and running balance, plus the period's supplier cost. Also the
    production-debt view: cash on hand, tannarx sold, remitted, and remaining debt.
    Scoped to one employee when `rep` is given."""
    # till_income() drops ADVANCE_USED: an advance's cash already counted as income
    # when it was deposited (ADVANCE_IN), so its consumption must not count again.
    payments = Payment.objects.till_income()
    expenses = Expense.objects.all()
    # Cash handed back to clients — on over-returned or price-corrected sales, and
    # advances returned to them. till_income() already drops these, so they have to be
    # brought in separately as an outflow.
    refunds = Payment.objects.till_outflow()
    if rep is not None:
        payments = payments.filter(created_by=rep)
        expenses = expenses.filter(created_by=rep)
        refunds = refunds.filter(created_by=rep)
    uzs, usd = Payment.Currency.UZS, Payment.Currency.USD
    som = _currency_till(
        payments.filter(currency=uzs), expenses.filter(currency=uzs),
        refunds.filter(currency=uzs), date_from, date_to, som=True,
    )
    cost = _kassa_supplier_cost(date_from, date_to, rep)          # period flow
    remitted = _kassa_remitted(date_from, date_to, rep)           # period flow
    paid_profit = _kassa_paid_profit(date_from, date_to, rep)     # period flow
    profit, expense_total, net_profit = _kassa_net_profit(date_from, date_to, rep)
    # Standing balances (as of date_to). Cash on hand and production debt don't reset
    # with the day filter — they carry every movement up to the window's end, the way
    # the till's closing balance already does. Only date_to bounds them.
    cost_cum = _kassa_supplier_cost(None, date_to, rep)
    remitted_cum = _kassa_remitted(None, date_to, rep)
    paid_profit_cum = _kassa_paid_profit(None, date_to, rep)
    # Carried-over pre-CRM production debt: one seller's when scoped, else everyone's.
    # It lifts the debt without ever touching income/cash — just like a client opening debt.
    if rep is not None:
        opening_debt = rep.opening_production_debt or Decimal("0")
    else:
        opening_debt = User.objects.aggregate(s=Sum("opening_production_debt"))["s"] or Decimal("0")
    # Admin corrections to the debt. Signed, and cumulative like every other standing
    # balance here. They never reach `cash_on_hand` — no money moved.
    adjust_qs = ProductionAdjustment.objects.filter(date__lte=date_to)
    if rep is not None:
        adjust_qs = adjust_qs.filter(seller=rep)
    adjusted_cum = adjust_qs.aggregate(s=Sum("amount"))["s"] or Decimal("0")
    # Cash on hand combines every method AND currency: Payment.amount is always the
    # so'm value (a dollar payment is converted at entry), so PAYMENT_NET nets a
    # dollar payment to its so'm too — no currency filter here.
    income_all_cum = (
        payments.filter(date__lte=date_to)
        .aggregate(s=Sum(PAYMENT_NET))["s"] or Decimal("0")
    )
    expense_cum = (
        expenses.filter(date__lte=date_to).aggregate(s=Sum("amount"))["s"] or Decimal("0")
    )
    refund_cum = (
        refunds.filter(date__lte=date_to).aggregate(s=Sum("amount"))["s"] or Decimal("0")
    )
    refunded = (
        refunds.filter(date__gte=date_from, date__lte=date_to)
        .aggregate(s=Sum("amount"))["s"] or Decimal("0")
    )
    # Bank o'tkazmasida ushlab qolingan foiz. U kassaga hech qachon yetib
    # kelmaydi — bank yo'lda ushlab qoladi — shuning uchun kirim raqamining ichida
    # ko'rinmaydi va alohida ko'rsatilmasa umuman ko'zga tashlanmaydi.
    # `commission_payer` bo'yicha ajratiladi: sotuvchi ko'targani foydadan tushadi,
    # mijoz ko'targani esa uning qarzini shu foiz qadar yopilmay qoldiradi.
    fees = payments.filter(
        date__gte=date_from, date__lte=date_to, commission__gt=0
    )
    fee_total = fees.aggregate(s=Sum("commission"))["s"] or Decimal("0")
    fee_seller = (
        fees.filter(commission_payer=Payment.Payer.SELLER)
        .aggregate(s=Sum("commission"))["s"] or Decimal("0")
    )
    cash_on_hand = income_all_cum - refund_cum - expense_cum - remitted_cum - paid_profit_cum
    # What of that is in the drawer to this day. For a window that ends in the past
    # the dated rows alone would show money that has long since been handed over —
    # see `till_days`. Till by till, so one seller's shortfall is never hidden behind
    # another's. With nothing dated after `date_to` the two figures are the same, and
    # so they are before `TILL_SETTLES_FROM`, where the dated figure is kept on purpose.
    cash_still_held = sum(
        (till_cash_on(days, date_to) for days in till_days(rep).values()),
        Decimal("0"),
    )
    return {
        "som": som,
        "usd": _currency_till(
            payments.filter(currency=usd), expenses.filter(currency=usd),
            refunds.filter(currency=usd), date_from, date_to, som=False,
        ),
        "cost": cost,
        # Production-debt block (so'm). Cash on hand = so'm income net of fees, less
        # every expense, less what's already been handed to production, less profit
        # already handed to the boss — all cumulative.
        "remitted": remitted,
        "paid_profit": paid_profit,
        "production_debt": opening_debt + cost_cum - remitted_cum + adjusted_cum,
        "cash": cash_still_held,
        # The dated-rows figure beside it, and how much of that has gone since, so the
        # page can say "the day closed on X, later handed over" instead of a bare zero.
        "cash_at_close": cash_on_hand,
        "cash_settled_later": _whole_som(cash_on_hand - cash_still_held),
        "cash_as_of": date_to,
        "cash_settles_from": TILL_SETTLES_FROM,
        # Profit still sitting in the till, free to hand up: cash beyond the debt.
        "withdrawable_profit": cash_on_hand
        - (opening_debt + cost_cum - remitted_cum + adjusted_cum),
        "profit": profit,
        "expense_total": expense_total,
        "refunded": refunded,
        "commission": fee_total,
        "commission_seller": fee_seller,
        "commission_client": fee_total - fee_seller,
        "net_profit": net_profit,
    }


def _per_employee_kassa(date_from, date_to, rep=None):
    """Per-seller kassa control for the window. Each row carries: money taken in
    (so'm gross / dollars), the bank fees withheld from them, money paid out, the
    profit their sales earned, the tannarx of what they sold (= their production debt
    before handovers), how much they've handed back to production, and two derived
    figures —

      cash            = so'm income − bank fees − expenses − remitted  (naqd qo'lida)
      production_debt = sold tannarx − remitted             (ishlab chiqarishga qarz)
      net             = realized profit − expenses          (samaradorlik)

    `profit` is realized cost-first (see `_realized_profit_by_seller`): an unpaid
    debt sale earns nothing until its tannarx is collected. Scoped to one seller
    when `rep` is given (a seller sees only their own row).

    This is a standing control snapshot: every column is cumulative as of date_to
    (the day filter's lower bound is dropped), so cash on hand and production debt
    read as the true outstanding totals and each row reconciles
    (debt = sold − remitted, cash = income − fees − expenses − remitted)."""
    window = {"date__lte": date_to}
    sale_window = {"sale__date__lte": date_to}
    # Exclude ADVANCE_USED — already counted as income at deposit time (ADVANCE_IN).
    payments = Payment.objects.till_income().filter(**window)
    expenses = Expense.objects.filter(**window)
    sale_items = SaleItem.objects.filter(**sale_window)
    restocked = Return.objects.filter(restock=True, **sale_window)
    refunds = Payment.objects.till_outflow().filter(**window)
    remittances = ProductionRemittance.objects.filter(**window)
    payouts = ProfitPayout.objects.filter(**window)
    adjustments = ProductionAdjustment.objects.filter(**window)
    if rep is not None:
        payments = payments.filter(created_by=rep)
        expenses = expenses.filter(created_by=rep)
        sale_items = sale_items.filter(sale__sales_rep=rep)
        restocked = restocked.filter(sale__sales_rep=rep)
        refunds = refunds.filter(created_by=rep)
        remittances = remittances.filter(seller=rep)
        payouts = payouts.filter(seller=rep)
        adjustments = adjustments.filter(seller=rep)

    users = {u.pk: u for u in User.objects.all()}
    usd = Payment.Currency.USD

    def blank(uid):
        u = users.get(uid)
        return {
            "uid": uid,
            "employee": str(u) if u else "—",
            "in_som": Decimal("0"), "in_usd": Decimal("0"),
            "out_som": Decimal("0"), "out_usd": Decimal("0"),
            "expense_total": Decimal("0"), "profit": Decimal("0"),
            "commission": Decimal("0"),
            "sold_cost": Decimal("0"), "remitted": Decimal("0"),
            "paid_profit": Decimal("0"), "refunded": Decimal("0"),
            # Signed admin corrections to the production debt — no money behind them.
            "adjusted": Decimal("0"),
            # Carried-over pre-CRM production debt, part of this seller's debt from day one.
            "opening_debt": (u.opening_production_debt if u else Decimal("0")) or Decimal("0"),
        }

    rows = {}

    def row(uid):
        return rows.setdefault(uid, blank(uid))

    # Seed a row for every seller carrying an opening production debt, so their debt shows
    # (and feeds the Jami total) even when they've had no other movement in the window.
    for u in users.values():
        if u.opening_production_debt:
            if rep is None or (rep is not None and u.pk == rep.pk):
                row(u.pk)
    # Same for a seller whose only movement is an admin correction.
    for uid in adjustments.values_list("seller", flat=True).distinct():
        row(uid)

    for r in (
        payments.values("created_by", "currency")
        .annotate(som=Sum("amount"), fee=Sum("commission"), usd_amt=Sum("amount_original"))
    ):
        rr = row(r["created_by"])
        # Cash combines currencies: `amount` is the so'm value of every payment, so a
        # dollar payment counts toward in_som at its so'm value too. Income is the
        # gross taken in; the bank's cut is subtracted separately below, which keeps
        # the fee visible as its own figure instead of hiding inside the income.
        rr["in_som"] += r["som"] or Decimal("0")
        rr["commission"] += r["fee"] or Decimal("0")
        if r["currency"] == usd:
            rr["in_usd"] += r["usd_amt"] or Decimal("0")

    for r in (
        expenses.values("created_by", "currency")
        .annotate(som=Sum("amount"), usd_amt=Sum("amount_original"))
    ):
        rr = row(r["created_by"])
        rr["expense_total"] += r["som"] or Decimal("0")  # so'm value of every expense
        if r["currency"] == usd:
            rr["out_usd"] += r["usd_amt"] or Decimal("0")
        else:
            rr["out_som"] += r["som"] or Decimal("0")

    for r in sale_items.values("sale__sales_rep").annotate(cost=Sum(COST)):
        row(r["sale__sales_rep"])["sold_cost"] += r["cost"] or Decimal("0")  # tannarx = debt

    # Restocked goods went back to the warehouse, so their tannarx stops being owed.
    for r in restocked.values("sale__sales_rep").annotate(cost=Sum(RETURN_COST)):
        row(r["sale__sales_rep"])["sold_cost"] -= r["cost"] or Decimal("0")

    # Profit is realized cost-first (only collections above a sale's tannarx count),
    # so it can't be a flat SaleItem sum — pull the per-seller figure instead.
    for uid, realized in _realized_profit_by_seller(None, date_to, rep).items():
        row(uid)["profit"] += realized

    for r in remittances.values("seller").annotate(s=Sum("amount")):
        row(r["seller"])["remitted"] += r["s"] or Decimal("0")

    for r in payouts.values("seller").annotate(s=Sum("amount")):
        row(r["seller"])["paid_profit"] += r["s"] or Decimal("0")

    for r in adjustments.values("seller").annotate(s=Sum("amount")):
        row(r["seller"])["adjusted"] += r["s"] or Decimal("0")

    for r in refunds.values("created_by").annotate(s=Sum("amount")):
        row(r["created_by"])["refunded"] += r["s"] or Decimal("0")

    tills = till_days(rep)
    result = []
    for rr in rows.values():
        # Where the dated rows leave the till on date_to: gross income, less the bank
        # fees that never reached it, less money refunded to clients, less expenses,
        # less handed to production, less profit handed to the boss.
        rr["cash_at_close"] = (
            rr["in_som"] - rr["commission"] - rr["refunded"] - rr["expense_total"]
            - rr["remitted"] - rr["paid_profit"]
        )
        # What the column shows: how much of that is in the drawer to this day. The
        # same figure unless date_to is in the past and money has left since — see
        # `till_days`.
        rr["cash"] = till_cash_on(tills.get(rr["uid"], []), date_to)
        rr["production_debt"] = (
            rr["opening_debt"] + rr["sold_cost"] - rr["remitted"] + rr["adjusted"]
        )
        rr["net"] = rr["profit"] - rr["expense_total"]  # samaradorlik: foyda − rasxot
        result.append(rr)
    result.sort(key=lambda r: (r["in_som"] + r["profit"]), reverse=True)
    return result


def _kassa_expenses(request):
    """The kassa expense queryset for the window, narrowed by the drawer filters
    (employee, turkum, usul, valyuta). Shared by the page and its CSV export.
    Returns (expenses, dates, filters, rep, reps)."""
    dates = _date_range_context(request)
    filters = {
        key: request.GET.get(key, "")
        for key in ("method", "currency", "rep", "q")
    }
    # Turkum is the one filter that takes more than one answer: the drawer offers a
    # tick box per category, so it arrives as repeated `category=` params and is kept
    # as a list. Blanks are dropped so an empty tick submits as "no filter".
    filters["category"] = [c for c in request.GET.getlist("category") if c.strip()]
    filters["dan"] = dates["date_from"].isoformat()
    filters["gacha"] = dates["date_to"].isoformat()
    # Admins/managers may filter by any employee; a seller is locked to their own
    # till, so the employee filter is never offered to them.
    if request.user.can_see_all_records:
        reps = User.objects.filter(is_active=True).order_by("first_name", "username")
        rep = reps.filter(pk=filters["rep"]).first() if filters["rep"].isdigit() else None
    else:
        reps = None
        rep = request.user
    expenses = Expense.objects.select_related("created_by", "employee").filter(
        date__gte=dates["date_from"], date__lte=dates["date_to"]
    )
    if rep is not None:
        expenses = expenses.filter(created_by=rep)
    if filters["method"] in dict(Payment.Method.choices):
        expenses = expenses.filter(method=filters["method"])
    if filters["category"]:
        expenses = expenses.filter(category__in=filters["category"])
    if filters["currency"] in dict(Payment.Currency.choices):
        expenses = expenses.filter(currency=filters["currency"])
    return expenses.order_by("-date", "-created_at"), dates, filters, rep, reps


def _kassa_transactions(expenses, dates, filters, rep):
    """A unified chronological ledger for the window: every incoming payment (kirim)
    and every expense (chiqim), newest first. Shares the drawer filters (xodim, usul,
    valyuta). A `category` filter is expense-only, so when one is active the incoming
    payments are omitted — the list then reads as a pure expense view."""
    rows = []
    # A category filter is expense-only; when one is active the incoming payments and
    # production handovers are omitted, so the list reads as a pure expense view.
    if not filters["category"]:
        # till_income() drops ADVANCE_USED: it's an internal transfer of already-
        # counted advance money, not a new kirim, so it must not show as income here.
        payments = Payment.objects.till_income().select_related(
            "sale", "sale__client", "client", "created_by"
        ).filter(date__gte=dates["date_from"], date__lte=dates["date_to"])
        if rep is not None:
            payments = payments.filter(created_by=rep)
        if filters["method"] in dict(Payment.Method.choices):
            payments = payments.filter(method=filters["method"])
        if filters["currency"] in dict(Payment.Currency.choices):
            payments = payments.filter(currency=filters["currency"])
        for p in payments:
            # An advance deposit has no sale — its client lives on `client` instead.
            client = p.sale.client if p.sale else p.client
            rows.append({
                "date": p.date, "created_at": p.created_at, "direction": "in",
                "title": client.name if client else "—", "subtitle": p.get_kind_display(),
                "method": p.get_method_display(), "method_code": p.method,
                "currency": p.currency,
                # Gross: the whole sum the client handed over came in. The bank's cut
                # goes out again as its own `commission` row below, so the ledger shows
                # both sides instead of quietly netting them off.
                "amount_som": p.amount, "amount_original": p.original_amount,
                "exchange_rate": p.exchange_rate, "commission_percent": p.commission_percent,
                "created_by": p.created_by,
                "sale_pk": p.sale_id, "client_pk": client.pk if client else None,
                "pk": p.pk, "kind": "payment",
                "is_advance": p.kind == Payment.Kind.ADVANCE_IN,
            })
            # The bank fee on a transfer: money that never reached the till, charged to
            # the seller (the client's debt fell by the full amount). Always so'm — the
            # `commission` field is stored in so'm even on a dollar payment.
            if p.commission:
                rows.append({
                    "date": p.date, "created_at": p.created_at, "direction": "commission",
                    "title": client.name if client else "—",
                    # No subtitle: the "Komissiya" badge on the row already says it.
                    "subtitle": "",
                    "method": p.get_method_display(), "method_code": p.method,
                    "currency": Payment.Currency.UZS,
                    "amount_som": p.commission, "amount_original": p.commission,
                    "exchange_rate": Decimal("0"),
                    "commission_percent": p.commission_percent,
                    "created_by": p.created_by,
                    "sale_pk": p.sale_id, "client_pk": client.pk if client else None,
                    "pk": p.pk, "kind": "commission",
                })
        # Production handovers — so'm only, so a dollar-currency filter hides them.
        if filters["currency"] != Payment.Currency.USD:
            remittances = ProductionRemittance.objects.select_related(
                "seller", "created_by"
            ).filter(date__gte=dates["date_from"], date__lte=dates["date_to"])
            if rep is not None:
                remittances = remittances.filter(seller=rep)
            if filters["method"] in dict(Payment.Method.choices):
                remittances = remittances.filter(method=filters["method"])
            for m in remittances:
                # A negative handover is production giving the cash back. It stays in
                # the chiqim ledger (same stream, same row actions) but carries its own
                # kind so the page can print it as an inflow — and `amount_som` keeps
                # the sign, so the ledger total nets it off on its own.
                rows.append({
                    "date": m.date, "created_at": m.created_at, "direction": "remit",
                    "title": str(m.seller),
                    "subtitle": (
                        "Ishlab chiqarishdan qaytarildi" if m.is_refund
                        else "Ishlab chiqarishga topshiruv"
                    ),
                    "method": m.get_method_display(), "method_code": m.method,
                    "currency": Payment.Currency.UZS,
                    "amount_som": m.amount, "amount_original": m.amount,
                    "amount_abs": m.abs_amount,
                    "exchange_rate": Decimal("0"), "created_by": m.created_by,
                    "pk": m.pk,
                    "kind": "remittance_back" if m.is_refund else "remittance",
                })
        # Profit handovers to the boss — so'm only, so a dollar-currency filter hides them.
        if filters["currency"] != Payment.Currency.USD:
            payouts = ProfitPayout.objects.select_related(
                "seller", "created_by"
            ).filter(date__gte=dates["date_from"], date__lte=dates["date_to"])
            if rep is not None:
                payouts = payouts.filter(seller=rep)
            if filters["method"] in dict(Payment.Method.choices):
                payouts = payouts.filter(method=filters["method"])
            for pp in payouts:
                rows.append({
                    "date": pp.date, "created_at": pp.created_at, "direction": "profit",
                    "title": str(pp.seller), "subtitle": "Foyda topshiruvi",
                    "method": pp.get_method_display(), "method_code": pp.method,
                    "currency": Payment.Currency.UZS,
                    "amount_som": pp.amount, "amount_original": pp.amount,
                    "exchange_rate": Decimal("0"), "created_by": pp.created_by,
                    "pk": pp.pk, "kind": "profit",
                })
    # Cash handed back to clients: settling an over-returned or price-corrected sale,
    # or giving a client the advance they were holding. Not an expense (the business
    # bore no cost — it is the client's own money going back), but it leaves the till
    # all the same, so it belongs in the outflow ledger or the drawer won't reconcile.
    refunds = Payment.objects.till_outflow().filter(
        date__gte=dates["date_from"], date__lte=dates["date_to"],
    ).select_related("client", "created_by").prefetch_related("settled_return")
    if rep is not None:
        refunds = refunds.filter(created_by=rep)
    if filters["method"] in dict(Payment.Method.choices):
        refunds = refunds.filter(method=filters["method"])
    if filters["currency"] in dict(Payment.Currency.choices):
        refunds = refunds.filter(currency=filters["currency"])
    for rf in refunds:
        # A return's refund is only ever corrected by undoing that return, so carry its
        # pk onto the row — the kassa action links straight to it. A price correction
        # has no return behind it; there the action links to the sale (see sale_pk).
        linked = list(rf.settled_return.all())
        is_adjust = rf.kind == Payment.Kind.ADJUST_REFUND
        # An advance return hangs off no sale and no return, so it gets its own row
        # kind: the panel behind it is the one that can undo it.
        is_advance_out = rf.kind == Payment.Kind.ADVANCE_OUT
        rows.append({
            "date": rf.date, "created_at": rf.created_at, "direction": "refund",
            "title": str(rf.client) if rf.client else "—",
            "subtitle": rf.note or (
                "Avans mijozga qaytarildi" if is_advance_out
                else "Narx tuzatildi — naqd qaytarildi" if is_adjust
                else "Qaytarish uchun naqd berildi"
            ),
            "method": rf.get_method_display(), "method_code": rf.method,
            "currency": rf.currency,
            "amount_som": rf.amount, "amount_original": rf.original_amount,
            "exchange_rate": rf.exchange_rate, "created_by": rf.created_by,
            "pk": rf.pk, "kind": "advance_out" if is_advance_out else "refund",
            "sale_pk": rf.sale_id,
            "return_pk": linked[0].pk if linked else None,
            "is_adjust": is_adjust,
            "client_pk": rf.client_id,
        })
    for e in expenses:
        rows.append({
            "date": e.date, "created_at": e.created_at, "direction": "out",
            "title": e.category, "subtitle": e.note,
            "method": e.get_method_display(), "method_code": e.method,
            "currency": e.currency,
            "amount_som": e.amount, "amount_original": e.original_amount,
            "exchange_rate": e.exchange_rate, "created_by": e.created_by,
            "pk": e.pk, "kind": "expense", "employee_pk": e.employee_id,
            # Whose money it was: "Oylik / xodim" on its own leaves the one question
            # the row is asked — who got it — unanswered.
            "employee": e.employee.name if e.employee_id else "",
        })
    rows.sort(key=lambda r: (r["date"], r["created_at"]), reverse=True)
    return _kassa_search(rows, filters.get("q", ""))


def _url_without(request, url_name, *drop):
    """The current URL with some query parameters removed — for a "clear this one"
    link that leaves every other filter standing."""
    params = request.GET.copy()
    for key in drop:
        params.pop(key, None)
    base = reverse(url_name)
    return f"{base}?{params.urlencode()}" if params else base


# Every apostrophe an Uzbek keyboard or a paste from Word can produce, mapped to the
# plain one the database happens to hold.
_APOSTROPHES = str.maketrans({c: "'" for c in "`´‘’ʻʼ‛"})


def _flatten_apostrophes(text):
    return text.translate(_APOSTROPHES)


def _kassa_search(rows, query):
    """Free-text filter over the built ledger rows — one box for both drawers.

    Deliberately NOT five database queries. The ledger is already one merged list of
    payments, bank fees, handovers, profit payouts, refunds and expenses, and each
    built row carries the words a person would actually type: the client or seller,
    the category, the note, the method, who entered it. Matching the rows means the
    same box searches every stream; matching per model would need five near-identical
    clauses and would still miss the rows that have no text column at all.

    Digits are matched separately so "39200", "39 200" and "39,200" all find the same
    row — people read the amount off the screen and type it back with the spaces. An
    amount matches from the START, never mid-number: typing 39200 must not drag in
    10 639 200, because on a money page a wrong row that merely contains the digits
    is worse than no row at all.

    Apostrophes are flattened on both sides. "O'tkazma" is written with ' on one
    keyboard, ’ or ` on the next, and a seller who types the wrong one would otherwise
    get an empty page for a word that is plainly on screen."""
    needle = _flatten_apostrophes((query or "").strip().lower())
    if not needle:
        return rows
    digits = needle.replace(" ", "").replace(",", "").replace("'", "")
    hits = []
    for row in rows:
        haystack = _flatten_apostrophes(" ".join(str(row.get(key) or "") for key in (
            "title", "subtitle", "method", "employee", "created_by",
        )).lower())
        if needle in haystack:
            hits.append(row)
            continue
        if digits.isdigit():
            amount = f"{abs(row.get('amount_som') or 0):.0f}"
            if amount.startswith(digits):
                hits.append(row)
    return hits


def _last_kassa_activity(rep):
    """The most recent day that has anything on the kassa page, for the empty-day
    notice. Rows are placed by the date written ON them, not the day they were typed,
    and a seller normally enters yesterday's takings this morning — so a kassa that
    opens on today reads as empty and the whole day gets keyed in a second time. The
    notice points at the day the money is actually on."""
    days = [
        Payment.objects.till_income().filter(created_by=rep) if rep else
        Payment.objects.till_income(),
        Expense.objects.filter(created_by=rep) if rep else Expense.objects.all(),
        ProductionRemittance.objects.filter(seller=rep) if rep else
        ProductionRemittance.objects.all(),
        ProfitPayout.objects.filter(seller=rep) if rep else ProfitPayout.objects.all(),
    ]
    found = [qs.aggregate(d=Max("date"))["d"] for qs in days]
    return max([d for d in found if d], default=None)


def _left_behind_notices(sellers, named):
    """The kassa's "the last handover left money behind" notices, one per seller that
    has any — see `left_after_handover` for what counts.

    Each opens the handover form with the sum already filled in. The date is left to
    the seller: whichever day the money goes out under, it comes off the oldest
    takings first, so no old day is left showing it.

    `named` adds whose till it is, for the company view where several are on screen."""
    tills = till_days(sellers[0] if len(sellers) == 1 else None)
    notices = []
    for seller in sellers:
        left = left_after_handover(seller, tills.get(seller.pk, []))
        if not left:
            continue
        day, amount = left
        params = {"amount": f"{amount:.0f}"}
        if named:
            params["seller"] = seller.pk
        notices.append({
            "day": day,
            "amount": amount,
            "seller": str(seller) if named else "",
            "url": f"{reverse('remittance_create')}?{urlencode(params)}",
        })
    return notices


def kassa_view(request):
    """The cash register (Kassa): two till drawers (so'm + dollar) with income by
    method and running balance, per-employee kassa & performance, and the expense
    list. Visible to everyone — the shared company till. Any filter (employee, turkum,
    usul, valyuta) scopes the figures so a supervisor can drill into one employee."""
    expenses, dates, filters, rep, reps = _kassa_expenses(request)
    date_from, date_to = dates["date_from"], dates["date_to"]
    summary = _kassa_summary(date_from, date_to, rep=rep)
    transactions = _kassa_transactions(expenses, dates, filters, rep)
    # Two side-by-side ledgers: kirim (client payments) on the left, chiqim
    # (expenses, production handovers and bank fees) on the right. Totals use
    # amount_som so a USD payment counts at its so'm value. Newest-first order is
    # inherited.
    income_rows = [t for t in transactions if t["direction"] == "in"]
    outflow_rows = [
        t for t in transactions
        if t["direction"] in ("out", "remit", "profit", "refund", "commission")
    ]
    income_total = sum((t["amount_som"] for t in income_rows), Decimal("0"))
    outflow_total = sum((t["amount_som"] for t in outflow_rows), Decimal("0"))

    # Nothing on the chosen day? Say where the money actually is, and offer one click
    # to go there — see `_last_kassa_activity` for why this happens every morning.
    empty_hint = None
    if not income_rows and not outflow_rows:
        last_day = _last_kassa_activity(rep)
        in_window = last_day and date_from and date_from <= last_day <= date_to
        if last_day and not in_window:
            params = request.GET.copy()
            params["dan"] = params["gacha"] = last_day.isoformat()
            empty_hint = {"date": last_day, "url": f"?{params.urlencode()}"}

    method_labels = dict(Payment.Method.choices)
    currency_labels = dict(Payment.Currency.choices)
    # Only the company view exposes a rep chip; a seller's own scope isn't a filter.
    rep_chip = str(rep) if (reps is not None and rep) else ""
    active_filters = _filter_chips(request, [
        {"param": "rep", "label": "Xodim", "value": rep_chip},
        {"param": "category", "label": "Turkum", "value": ", ".join(filters["category"])},
        {"param": "method", "label": "Usul", "value": method_labels.get(filters["method"], "")},
        {"param": "currency", "label": "Valyuta", "value": currency_labels.get(filters["currency"], "")},
    ])
    # Per-seller control rows. Admins/managers see everyone (or one, if they filtered
    # by a rep); a seller sees only their own row.
    seller_rows = _per_employee_kassa(date_from, date_to, rep=rep)
    # Column-wise totals for the Jami row — sums the cumulative rows so the footer
    # always equals the sum of what's shown, whatever the filter.
    seller_totals = {
        key: sum((r[key] for r in seller_rows), Decimal("0"))
        for key in ("cash", "production_debt", "sold_cost", "remitted", "paid_profit",
                    "expense_total", "commission", "net")
    }
    my_row = None
    if not request.user.can_see_all_records:
        my_row = seller_rows[0] if seller_rows else None

    # Money the last handover left behind. A standing fact about the till, not about
    # the window on screen, so the date filter does not narrow it.
    if rep is not None:
        notice_sellers = [rep]
    else:
        notice_sellers = list(User.objects.filter(
            pk__in=[r["uid"] for r in seller_rows]
        ).order_by("first_name", "username"))
    left_behind_notices = _left_behind_notices(
        notice_sellers, named=request.user.can_see_all_records
    )

    # Debt corrections for the window. Listed on their own — they move no cash, so
    # putting them in the outflow ledger would stop the drawer reconciling. A seller
    # sees only the ones filed against them.
    adjustments = ProductionAdjustment.objects.filter(
        date__gte=date_from, date__lte=date_to
    ).select_related("seller", "created_by")
    if rep is not None:
        adjustments = adjustments.filter(seller=rep)
    elif not request.user.can_see_all_records:
        adjustments = adjustments.filter(seller=request.user)
    export_qs = request.GET.urlencode()
    return render(request, "crm/kassa.html", {
        "summary": summary,
        "empty_hint": empty_hint,
        "left_behind_notices": left_behind_notices,
        "debt_adjustments": adjustments,
        "income_rows": income_rows,
        "outflow_rows": outflow_rows,
        "income_total": income_total,
        "outflow_total": outflow_total,
        "expenses": expenses,
        "per_employee": seller_rows if request.user.can_see_all_records else None,
        "seller_totals": seller_totals,
        "my_row": my_row,
        "filters": filters,
        "reps": reps,
        "active_filters": active_filters,
        "filter_count": len(active_filters),
        "has_filters": bool(active_filters),
        "filter_url": reverse("kassa"),
        # One box over both drawers. The window and the drawer filters ride along as
        # hidden inputs, so searching narrows what is already on screen instead of
        # throwing the page back to today.
        "show_search": True,
        "search_placeholder": "Mijoz, turkum, izoh, summa…",
        # Turkum can hold several answers, so it contributes one hidden field per
        # ticked category rather than a single value like the others.
        "search_keep": [
            {"name": name, "value": value} for name, value in (
                ("dan", filters["dan"]), ("gacha", filters["gacha"]),
                ("method", filters["method"]),
                ("currency", filters["currency"]), ("rep", filters["rep"]),
            )
        ] + [{"name": "category", "value": c} for c in filters["category"]],
        "search_clear_url": _url_without(request, "kassa", "q"),
        "rep_label": "Xodim",
        "show_daterange_picker": True,
        "keep_daterange": True,
        "show_method": True,
        "show_category": True,
        "category_options": Expense.used_categories(),
        "show_currency": True,
        # One Excel button in the toolbar; it opens a chooser (hammasi / kirim /
        # chiqim) because the kassa page holds two ledgers, not one list.
        "export_url": reverse("kassa_export") + (f"?{export_qs}" if export_qs else ""),
        "export_modal": True,
        **dates,
    })


XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _fill_sheet(ws, headers, rows, number_formats=None):
    """Write one worksheet: bold frozen header, one row per record, columns sized
    to their widest value. `number_formats` maps a 1-based column index to an Excel
    format string, applied to that column's data cells."""
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"
    for row in rows:
        ws.append(row)
    number_formats = number_formats or {}
    for i, header in enumerate(headers, start=1):
        letter = get_column_letter(i)
        longest = max([len(str(header))] + [len(str(r[i - 1])) for r in rows])
        ws.column_dimensions[letter].width = min(longest + 2, 40)
        fmt = number_formats.get(i)
        if fmt:
            for cell in ws[letter][1:]:  # data cells only, skip the header
                cell.number_format = fmt


def _xlsx_download(workbook, filename):
    response = HttpResponse(content_type=XLSX_CONTENT_TYPE)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    workbook.save(response)
    return response


def _xlsx_response(filename, sheet_title, headers, rows, number_formats=None):
    """Build a one-sheet .xlsx download."""
    wb = Workbook()
    wb.active.title = sheet_title
    _fill_sheet(wb.active, headers, rows, number_formats)
    return _xlsx_download(wb, filename)


def _xlsx_book_response(filename, sheets):
    """Build a multi-sheet .xlsx download. `sheets` is a list of
    (title, headers, rows, number_formats) — one tab each."""
    wb = Workbook()
    for i, (title, headers, rows, formats) in enumerate(sheets):
        ws = wb.active if i == 0 else wb.create_sheet()
        ws.title = title
        _fill_sheet(ws, headers, rows, formats)
    return _xlsx_download(wb, filename)


# How an outflow row reads in the Chiqim export — the same four kinds the Chiqim
# panel shows side by side.
_OUTFLOW_LABELS = {
    "expense": "Rasxot",
    "remittance": "Ishlab chiqarishga topshiruv",
    "remittance_back": "Ishlab chiqarishdan qaytarildi",
    "profit": "Foyda topshiruvi",
    "refund": "Qaytarish (naqd berildi)",
    "advance_out": "Avans qaytarildi",
    "commission": "Bank komissiyasi",
}


def _kassa_ledger(request):
    """The kassa ledger for the current window and drawer filters, split exactly as
    the page splits it: (kirim rows, chiqim rows)."""
    expenses, dates, filters, rep, _ = _kassa_expenses(request)
    rows = _kassa_transactions(expenses, dates, filters, rep)
    income = [r for r in rows if r["direction"] == "in"]
    outflow = [
        r for r in rows
        if r["direction"] in ("out", "remit", "profit", "refund", "commission")
    ]
    return income, outflow


def _currency_label(row):
    return dict(Payment.Currency.choices).get(row["currency"], "")


def _rate_cell(row):
    """The exchange rate, but only where there is one — a so'm row leaves it blank."""
    return float(row["exchange_rate"]) if row["currency"] == Payment.Currency.USD else ""


def _entered_cell(row):
    """When the row was typed in, as opposed to the date written on it. Last column on
    both tabs: a backdated row is found by reading the two side by side."""
    return timezone.localtime(row["created_at"]).strftime("%d.%m.%Y %H:%M")


def _income_sheet(income):
    """The Kirim tab: money taken in over the window."""
    headers = [
        "Sana", "Kimdan", "Kirim turi", "Usul", "Valyuta",
        "Kirim summa (so'm)", "Asl summa", "Kurs", "Qarzga ta'sir", "Kim qabul qildi",
        "Kiritilgan",
    ]
    rows = [
        [
            r["date"].strftime("%d.%m.%Y"),
            r["title"],
            r["subtitle"],
            r["method"],
            _currency_label(r),
            float(r["amount_som"]),
            float(r["amount_original"]),
            _rate_cell(r),
            # An advance deposit is credit held for the client, not a debt payment,
            # so it moves no debt — the page shows a dash in this column.
            0 if r.get("is_advance") else float(r["amount_som"]),
            str(r["created_by"]),
            _entered_cell(r),
        ]
        for r in income
    ]
    number_formats = {6: "#,##0.00", 7: "#,##0.00", 8: "#,##0.00", 9: "#,##0.00"}
    return ("Kirimlar", headers, rows, number_formats)


def _outflow_sheet(outflow):
    """The Chiqim tab: rasxot, ishlab chiqarishga topshiruv, foyda topshiruvi, bank
    fees and cash refunded to clients — everything that left the till."""
    headers = [
        "Sana", "Turi", "Tavsif", "Xodim", "Izoh", "Usul", "Valyuta",
        "Chiqim summa (so'm)", "Asl summa", "Kurs", "Kim kiritdi", "Kiritilgan",
    ]
    rows = [
        [
            r["date"].strftime("%d.%m.%Y"),
            _OUTFLOW_LABELS.get(r["kind"], r["kind"]),
            r["title"],
            r.get("employee", ""),
            r["subtitle"],
            r["method"],
            _currency_label(r),
            float(r["amount_som"]),
            float(r["amount_original"]),
            _rate_cell(r),
            str(r["created_by"]),
            _entered_cell(r),
        ]
        for r in outflow
    ]
    number_formats = {8: "#,##0.00", 9: "#,##0.00", 10: "#,##0.00"}
    return ("Chiqimlar", headers, rows, number_formats)


def _kassa_export_presets(today):
    """Quick windows offered in the Excel dialog. "Hammasi" starts at the oldest
    money movement on record, so it really does mean everything."""
    firsts = [
        Payment.objects.order_by("date").values_list("date", flat=True).first(),
        Expense.objects.order_by("date").values_list("date", flat=True).first(),
    ]
    earliest = min([d for d in firsts if d] or [today])
    yesterday = today - timedelta(days=1)
    return [
        ("Bugun", today, today),
        ("Kecha", yesterday, yesterday),
        ("7 kun", today - timedelta(days=6), today),
        ("Shu oy", today.replace(day=1), today),
        ("Hammasi", earliest, today),
    ]


def kassa_export(request):
    """The Excel chooser: the kassa holds two ledgers, so the button asks which one
    (or both) before downloading. The period is picked here too — the dialog carries
    its own window, so a report can be pulled without disturbing the page's view."""
    dates = _date_range_context(request)
    # Everything except the window rides along untouched (xodim, turkum, usul,
    # valyuta); the window itself is whatever the dialog currently shows.
    rest = request.GET.copy()
    for key in ("dan", "gacha", "page"):
        rest.pop(key, None)

    def url(name, date_from=None, date_to=None):
        params = rest.copy()
        params["dan"] = (date_from or dates["date_from"]).isoformat()
        params["gacha"] = (date_to or date_from or dates["date_to"]).isoformat()
        return f"{reverse(name)}?{params.urlencode()}"

    presets = []
    for label, start, end in _kassa_export_presets(timezone.localdate()):
        # Two presets can describe the same window (a business one day old has
        # "Bugun" == "Hammasi"); only the first is highlighted, so exactly one
        # chip ever reads as the current choice.
        matches = start == dates["date_from"] and end == dates["date_to"]
        already = any(p["active"] for p in presets)
        presets.append({
            "label": label,
            "url": url("kassa_export", start, end),
            "active": matches and not already,
        })
    rest_qs = rest.urlencode()
    return render(request, "crm/_kassa_export_modal.html", {
        "title": "Excelga yuklash",
        "all_url": url("kassa_export_all"),
        "income_url": url("kassa_income_export"),
        "outflow_url": url("kassa_outflow_export"),
        # Base for the date inputs: the dialog re-opens on this URL with the dates
        # the user typed (see the [data-export-range] handler in base.html).
        "range_url": reverse("kassa_export") + (f"?{rest_qs}" if rest_qs else ""),
        "presets": presets,
        "other_filters": bool(rest_qs),
        **dates,
    })


def kassa_export_all(request):
    """Both ledgers in one workbook — Kirimlar and Chiqimlar as separate tabs."""
    income, outflow = _kassa_ledger(request)
    return _xlsx_book_response(
        "kassa.xlsx", [_income_sheet(income), _outflow_sheet(outflow)]
    )


def kassa_income_export(request):
    income, _ = _kassa_ledger(request)
    title, headers, rows, formats = _income_sheet(income)
    return _xlsx_response("kirimlar.xlsx", title, headers, rows, formats)


def kassa_outflow_export(request):
    _, outflow = _kassa_ledger(request)
    title, headers, rows, formats = _outflow_sheet(outflow)
    return _xlsx_response("chiqimlar.xlsx", title, headers, rows, formats)


def _expense_wage_note(expense):
    """What a worker-tagged chiqim did to their wage, in the audit log's words."""
    if not expense.counts_against_salary:
        return "oyligidan emas"
    if expense.wage_month:
        return f"{expense.wage_month_label}dan qolgani"
    return "oyligidan"


def _expense_wage_data(form):
    """Each worker the chiqim form offers, with where their wage stands for the
    month of the form's date — for the panel that shows it before money is handed
    over. The same figures the form's warnings are worked out from."""
    day = form.payroll_day()
    first = day.replace(day=1)
    before = first - timedelta(days=1)
    workers = {}
    for e in form.fields["employee"].queryset:
        position = e.wage_position(day.year, day.month, exclude=form.original)
        if position is None:
            continue
        # Whole so'm — what the panel prints and what saving compares in.
        workers[str(e.pk)] = {
            key: int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            for key, value in position.items()
        }
    return {
        "month": f"{day.year:04d}-{day.month:02d}",
        "this": UZ_MONTH_NAMES[day.month - 1],
        "prev": UZ_MONTH_NAMES[before.month - 1],
        "workers": workers,
    }


def _expense_response(request, form, title, invalid=False):
    """The expense modal, with the categories already in use as datalist
    suggestions — Turkum is free text, the list is only a shortcut — and each
    worker's wage standing for the month, so paying one shows what they are owed."""
    return form_response(
        request, form, title, invalid=invalid,
        modal_template="crm/_expense_modal.html",
        category_suggestions=Expense.used_categories(),
        wage_data=_expense_wage_data(form),
    )


def _expense_back(request):
    """Where an expense form returns to. The kassa by default; the payroll pages when
    they are the ones that sent you here — a wage fixed from a worker's own page should
    land back on that page, not somewhere else entirely. `next` arrives in the URL, so
    only these known routes are honoured, never a raw address."""
    target = request.GET.get("next", "")
    if target == "xodimlar":
        return reverse("employee_list")
    if target.startswith("xodim-"):
        pk = target[len("xodim-"):]
        if pk.isdigit() and Employee.objects.filter(pk=pk).exists():
            return reverse("employee_detail", args=[pk])
    return reverse("kassa")


def expense_create(request):
    """Record a payout from the till. Any logged-in user may add one — staff come to
    the cashier and the expense is written against the kassa (logged for audit).

    The Xodimlar page links in with ?employee=<pk>, which preselects the worker and
    the wage category so paying someone is one click from their row; it may add
    ?summa= to fill in what is still owed, for the common case of settling in full."""
    initial = _acting_initial(request)
    employee_pk = request.GET.get("employee", "")
    if request.method == "GET" and employee_pk.isdigit():
        if Employee.objects.filter(pk=employee_pk, is_active=True).exists():
            initial["employee"] = employee_pk
            initial["category"] = SALARY_CATEGORY
            # Arriving from a worker's row means a wage or an advance, so the answer
            # is preselected here and nowhere else: picking someone by hand on a
            # plain chiqim leaves it blank on purpose, and the form insists on one.
            initial["purpose"] = ExpenseForm.PURPOSE_WAGE
            # Only ever a suggestion in the amount box — it is still typed over and
            # still validated like any other; nothing is paid until the form is saved.
            owed = _parse_amount(request.GET.get("summa"))
            if owed and owed > 0:
                initial["amount"] = owed
    form = ExpenseForm(request.POST or None, initial=initial, user=request.user)
    title = "Chiqim qo'shish"
    if request.method == "POST":
        if form.is_valid():
            expense = form.save(commit=False)
            # The seller picked on the form when an admin/manager writes it for them.
            expense.created_by = form.acting_seller()
            expense.save()
            usd = (
                f" · ${expense.original_amount:,.2f} × {expense.exchange_rate:,.0f}"
                if expense.currency == Payment.Currency.USD else ""
            )
            # Whether it came off the wage is the part an audit actually needs — the
            # same worker and sum mean two different things depending on the flag.
            who = (
                f" · {expense.employee} ({_expense_wage_note(expense)})"
                if expense.employee_id else ""
            )
            AuditLog.record(
                request.user, AuditLog.Action.CREATE, "Chiqim", expense.pk,
                f"{expense.category} chiqimi "
                f"({expense.get_method_display()}){usd}{who} "
                f"— {expense.amount:,.0f} so'm"
                f"{_on_behalf(request.user, expense.created_by)}",
            )
            messages.success(request, f"Chiqim qo'shildi: {expense.amount:,.0f} so'm.")
            return form_success(request, _expense_back(request))
        return _expense_response(request, form, title, invalid=True)
    return _expense_response(request, form, title)


def expense_edit(request, pk):
    """Fix a mistaken expense. Admins/managers may edit any; a seller may edit
    only expenses they entered themselves."""
    qs = Expense.objects.all() if request.user.can_see_all_records \
        else Expense.objects.filter(created_by=request.user)
    expense = get_object_or_404(qs, pk=pk)
    title = "Chiqimni tahrirlash"
    form = ExpenseForm(request.POST or None, instance=expense, user=request.user)
    if request.method == "POST":
        if form.is_valid():
            # An admin/manager may move a mistaken chiqim to the right seller's till.
            expense = form.save(commit=False)
            expense.created_by = form.acting_seller()
            expense.save()
            who = (
                f" · {expense.employee} ({_expense_wage_note(expense)})"
                if expense.employee_id else ""
            )
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "Chiqim", expense.pk,
                f"{expense.category} chiqimi{who} — {expense.amount:,.0f} so'm"
                f"{_on_behalf(request.user, expense.created_by)}",
            )
            messages.success(request, "Chiqim yangilandi.")
            return form_success(request, _expense_back(request))
        return _expense_response(request, form, title, invalid=True)
    return _expense_response(request, form, title)


def expense_delete(request, pk):
    """Remove a mistaken expense. Admins/managers may erase any; a seller may
    erase only expenses they entered themselves."""
    qs = Expense.objects.select_related("created_by")
    if not request.user.can_see_all_records:
        qs = qs.filter(created_by=request.user)
    expense = get_object_or_404(qs, pk=pk)
    if request.method == "POST":
        summary = f"{expense.category} — {expense.amount:,.0f} so'm"
        expense.delete()
        AuditLog.record(request.user, AuditLog.Action.DELETE, "Chiqim", pk, summary)
        messages.success(request, "Chiqim o'chirildi.")
        return form_reload(request, _expense_back(request))
    return render_confirm(
        request,
        "Chiqimni o'chirish",
        f"{expense.category} — {expense.amount:,.0f} so'm chiqim "
        f"o'chiriladi. Davom etasizmi?",
        "Ha, o'chirish",
        confirm_class="btn-danger",
    )


# --- Kassa amalining ichi ----------------------------------------------------

def _money(value):
    """Space-grouped so'm — the way every template prints money. Non-breaking spaces,
    so a figure never splits across two lines however narrow the panel gets."""
    return f"{value:,.0f}".replace(",", " ") + " so'm"


def _percent(value):
    """A rate without its trailing zeros: 4.00 reads as 4, 1.50 as 1.5."""
    return f"{float(value):g}"


def _entry_payment(request, pk, fee_only=False):
    """A client payment (or the bank fee taken out of one — same row, read two ways)."""
    qs = Payment.objects.select_related("sale", "sale__client", "client", "created_by")
    if not request.user.can_see_all_records:
        qs = qs.filter(created_by=request.user)
    p = get_object_or_404(qs, pk=pk)
    advance = p.kind == Payment.Kind.ADVANCE_IN
    client = p.sale.client if p.sale else p.client
    rows = [
        ("Sana", p.date.strftime("%d.%m.%Y")),
        ("Mijoz", client.name if client else "—"),
        ("Turi", p.get_kind_display()),
        ("To'lov usuli", p.get_method_display()),
        ("Mijoz yubordi", _money(p.amount)),
    ]
    if p.currency == Payment.Currency.USD:
        rows.append((
            "Valyuta",
            f"${p.original_amount:,.2f} × {p.exchange_rate:,.0f}".replace(",", " "),
        ))
    if p.commission:
        rows += [
            (f"Bank komissiyasi ({_percent(p.commission_percent)}%)",
             f"−{_money(p.commission)}"),
            ("Kassaga tushdi", _money(p.net_amount)),
            ("Komissiyani kim ko'tardi", p.get_commission_payer_display()),
        ]
    if not advance:
        rows.append(("Mijoz qarzidan yechildi", _money(p.credited_amount)))
        if p.fee_on_client:
            rows.append(("Mijozda qolgan komissiya", _money(p.commission)))
    else:
        rows.append(("Qarzga ta'siri", "Yo'q — avans sifatida saqlanadi"))
        rows.append((
            "Kassaga kirim",
            "Yo'q — pul avvalroq olingan" if p.is_opening else "Ha",
        ))
    if p.note:
        rows.append(("Izoh", p.note))
    rows.append(("Kim qabul qildi", str(p.created_by)))

    if advance:
        edit, delete = "advance_edit", "advance_delete"
    else:
        edit, delete = "payment_edit", "payment_delete"
    context = {
        "title": "Bank komissiyasi" if fee_only else p.get_kind_display(),
        "rows": rows,
        "edit_url": reverse(edit, args=[p.pk]),
        "edit_label": "To'lovni tahrirlash",
        "delete_url": reverse(delete, args=[p.pk]),
        "delete_label": "To'lovni o'chirish",
    }
    if fee_only:
        # The fee has no life of its own: both buttons act on the payment it came out
        # of, so the labels say so plainly rather than pretending the fee is a record.
        context["note"] = (
            "Komissiya alohida yozuv emas — u shu to'lovning bir qismi. Foizni "
            "o'zgartirish uchun to'lovni tahrirlang; to'lov o'chirilsa komissiya ham "
            "yo'qoladi."
        )
    if p.sale_id:
        context["open_url"] = reverse("sale_detail", args=[p.sale_id])
        context["open_label"] = "Sotuvni ochish"
    elif client:
        context["open_url"] = reverse("client_history", args=[client.pk])
        context["open_label"] = "Mijoz tarixi"
    return context


def _entry_advance_used(request, pk):
    """An open receipt closed from credit the client was already holding.

    Read-only on purpose, unlike every other kassa row. Nobody types this record: the
    advance reconciliation writes it (`_apply_advance_to_open_sales`) and rewrites or
    deletes it whenever the pool moves, so a figure edited by hand here would be
    recalculated away behind the user's back. The two records that DO decide it — the
    deposit and the receipt — are each one click from this panel."""
    qs = Payment.objects.select_related("sale", "sale__client", "client", "created_by")
    if not request.user.can_see_all_records:
        qs = qs.filter(created_by=request.user)
    p = get_object_or_404(qs, pk=pk, kind=Payment.Kind.ADVANCE_USED)
    client = p.sale.client if p.sale else p.client
    rows = [
        ("Sana", p.date.strftime("%d.%m.%Y")),
        ("Mijoz", client.name if client else "—"),
        ("Turi", "Avansdan yechildi"),
        ("Chekka o'tkazilgan summa", _money(p.amount)),
        ("Mijoz qarzidan yechildi", _money(p.credited_amount)),
        ("Kassaga kirim", "Yo'q — pul avans olingan kuni kirim bo'lgan"),
        ("Kim qabul qilgan", str(p.created_by)),
    ]
    context = {
        "title": "Avansdan yechildi",
        "rows": rows,
        "note": (
            "Bu yozuv qo'lda kiritilmaydi va shu yerdan tahrirlanmaydi — mijozning "
            "avansi ochiq chekka o'tganda tizim o'zi yozadi. Summa noto'g'ri bo'lsa "
            "avansning o'zini yoki chekni tuzating: avans qaytadan taqsimlanadi."
        ),
    }
    if client:
        context["open_url"] = reverse("client_advance_moves", args=[client.pk])
        context["open_label"] = "Mijoz avanslari"
    return context


def _entry_advance_out(request, pk):
    """A client's prepaid credit handed back to them in cash. The deposit it came out
    of is untouched — undoing this row is what puts the credit back, so that is the
    only action offered here."""
    qs = Payment.objects.select_related("client", "created_by")
    if not request.user.can_see_all_records:
        qs = qs.filter(created_by=request.user)
    p = get_object_or_404(qs, pk=pk, kind=Payment.Kind.ADVANCE_OUT)
    rows = [
        ("Sana", p.date.strftime("%d.%m.%Y")),
        ("Mijoz", str(p.client) if p.client else "—"),
        ("Sababi", "Avans mijozga qaytarildi"),
        ("Berilgan summa", _money(p.amount)),
        ("To'lov usuli", p.get_method_display()),
        ("Kassadan chiqim", "Yo'q — pul kassadan chiqmagan" if p.is_opening else "Ha"),
        ("Kim berdi", str(p.created_by)),
    ]
    if p.note:
        rows.append(("Izoh", p.note))
    context = {
        "title": "Avans qaytarildi",
        "rows": rows,
        "note": (
            "Avans depoziti o'z o'rnida qoldi — pul o'sha kuni haqiqatan kirim "
            "bo'lgan. Bu yozuv esa pulning qaytib chiqqanini ko'rsatadi."
        ),
        "delete_url": reverse("advance_out_delete", args=[p.pk]),
        "delete_label": "Qaytarishni bekor qilish",
    }
    if p.client_id:
        context["open_url"] = reverse("client_history", args=[p.client_id])
        context["open_label"] = "Mijoz tarixi"
    return context


def _entry_refund(request, pk):
    """Cash handed back to a client — either settling a return or correcting a price
    that was too high. Neither is edited here: the return is undone through the return
    itself, the correction by re-editing the sale."""
    qs = Payment.objects.select_related("client", "created_by").prefetch_related(
        "settled_return"
    )
    if not request.user.can_see_all_records:
        qs = qs.filter(created_by=request.user)
    p = get_object_or_404(qs, pk=pk, kind__in=REFUND_KINDS)
    is_adjust = p.kind == Payment.Kind.ADJUST_REFUND
    linked = list(p.settled_return.all())
    rows = [
        ("Sana", p.date.strftime("%d.%m.%Y")),
        ("Mijoz", str(p.client) if p.client else "—"),
        ("Sababi", "Narx tuzatildi" if is_adjust else "Tovar qaytdi"),
        ("Berilgan summa", _money(p.amount)),
        ("To'lov usuli", p.get_method_display()),
        ("Kim berdi", str(p.created_by)),
    ]
    if p.note:
        rows.append(("Izoh", p.note))
    context = {
        "title": (
            "Narx tuzatildi (naqd berildi)" if is_adjust
            else "Qaytarish (naqd berildi)"
        ),
        "rows": rows,
        "note": (
            "Bu yozuv sotuv narxi tuzatilganda paydo bo'lgan — o'zgartirish uchun "
            "sotuvni qayta tahrirlang."
            if is_adjust else
            "Bu yozuv qaytarishdan kelib chiqadi — bekor qilish uchun qaytarishning "
            "o'zini tahrirlang."
        ),
    }
    if is_adjust and p.sale_id:
        context["edit_url"] = reverse("sale_edit", args=[p.sale_id])
        context["edit_label"] = "Sotuvni tahrirlash"
    elif linked:
        context["edit_url"] = reverse("return_edit", args=[linked[0].pk])
        context["edit_label"] = "Qaytarishni tahrirlash"
    if p.sale_id:
        context["open_url"] = reverse("sale_detail", args=[p.sale_id])
        context["open_label"] = "Sotuvni ochish"
    return context


def _entry_expense(request, pk):
    qs = Expense.objects.select_related("created_by", "employee")
    if not request.user.can_see_all_records:
        qs = qs.filter(created_by=request.user)
    e = get_object_or_404(qs, pk=pk)
    rows = [
        ("Sana", e.date.strftime("%d.%m.%Y")),
        ("Turkum", e.category),
        ("Summa", _money(e.amount)),
        ("To'lov usuli", e.get_method_display()),
    ]
    if e.currency == Payment.Currency.USD:
        rows.append((
            "Valyuta",
            f"${e.original_amount:,.2f} × {e.exchange_rate:,.0f}".replace(",", " "),
        ))
    if e.employee_id:
        if not e.counts_against_salary:
            held = "oyligiga tegmadi — faqat kassadan chiqim"
        elif e.wage_month:
            held = f"{e.wage_month_label}dan qolgani berildi"
        else:
            held = "oyligidan ayrildi"
        rows.append(("Xodim", f"{e.employee.name} — {held}"))
    if e.note:
        rows.append(("Izoh", e.note))
    rows.append(("Kim kiritdi", str(e.created_by)))
    context = {
        "title": "Chiqim (rasxot)",
        "rows": rows,
        "edit_url": reverse("expense_edit", args=[e.pk]),
        "edit_label": "Chiqimni tahrirlash",
        "delete_url": reverse("expense_delete", args=[e.pk]),
        "delete_label": "Chiqimni o'chirish",
    }
    if e.employee_id and request.user.can_see_all_records:
        context["open_url"] = reverse("employee_list")
        context["open_label"] = "Xodimlar bo'limi"
    return context


def _entry_remittance(request, pk):
    qs = ProductionRemittance.objects.select_related("seller", "created_by")
    if not request.user.can_see_all_records:
        qs = qs.filter(seller=request.user)
    r = get_object_or_404(qs, pk=pk)
    rows = [
        ("Sana", r.date.strftime("%d.%m.%Y")),
        ("Sotuvchi", str(r.seller)),
        ("Summa", _money(r.abs_amount)),
        ("Yo'nalishi",
         "Ishlab chiqarish sotuvchiga qaytardi" if r.is_refund
         else "Sotuvchi ishlab chiqarishga topshirdi"),
        ("Kassaga ta'siri",
         f"+{_money(r.abs_amount)}" if r.is_refund else f"−{_money(r.abs_amount)}"),
        ("I.ch. qarziga ta'siri",
         f"+{_money(r.abs_amount)}" if r.is_refund else f"−{_money(r.abs_amount)}"),
        ("To'lov usuli", r.get_method_display()),
    ]
    if r.note:
        rows.append(("Izoh", r.note))
    rows.append(("Kim kiritdi", str(r.created_by)))
    return {
        "title": "Ishlab chiqarishdan qaytarish" if r.is_refund
                 else "Ishlab chiqarishga topshiruv",
        "rows": rows,
        "edit_url": reverse("remittance_edit", args=[r.pk]),
        "edit_label": "Tahrirlash",
        "delete_url": reverse("remittance_delete", args=[r.pk]),
        "delete_label": "O'chirish",
    }


def _entry_profit(request, pk):
    qs = ProfitPayout.objects.select_related("seller", "created_by")
    if not request.user.can_see_all_records:
        qs = qs.filter(seller=request.user)
    x = get_object_or_404(qs, pk=pk)
    rows = [
        ("Sana", x.date.strftime("%d.%m.%Y")),
        ("Sotuvchi", str(x.seller)),
        ("Summa", _money(x.amount)),
        ("To'lov usuli", x.get_method_display()),
        ("Kassaga ta'siri", f"−{_money(x.amount)}"),
        ("I.ch. qarziga ta'siri", "Yo'q — qarz allaqachon yopilgan"),
    ]
    if x.note:
        rows.append(("Izoh", x.note))
    rows.append(("Kim kiritdi", str(x.created_by)))
    return {
        "title": "Foyda topshiruvi",
        "rows": rows,
        "edit_url": reverse("profit_payout_edit", args=[x.pk]),
        "edit_label": "Tahrirlash",
        "delete_url": reverse("profit_payout_delete", args=[x.pk]),
        "delete_label": "O'chirish",
    }


def kassa_entry_detail(request, kind, pk):
    """The inside of one kassa row: what it is, what it moved, and the buttons that
    change or remove it.

    The ledger rows themselves carry only [tahrirlash] and [ko'rish] — deleting lives
    one step in, behind this panel, so a mis-click in a dense table can't erase money.
    Every builder scopes its queryset the same way the edit/delete views do, so a
    seller can only open their own rows."""
    builders = {
        "payment": lambda: _entry_payment(request, pk),
        "advance": lambda: _entry_payment(request, pk),
        # Read-only: the row is derived, so it gets its own panel with no buttons.
        "advance_used": lambda: _entry_advance_used(request, pk),
        "commission": lambda: _entry_payment(request, pk, fee_only=True),
        "refund": lambda: _entry_refund(request, pk),
        "advance_out": lambda: _entry_advance_out(request, pk),
        "expense": lambda: _entry_expense(request, pk),
        "remittance": lambda: _entry_remittance(request, pk),
        "remittance_back": lambda: _entry_remittance(request, pk),
        "profit": lambda: _entry_profit(request, pk),
    }
    build = builders.get(kind)
    if build is None:
        raise Http404("Noma'lum amal turi")
    context = build()
    template = (
        "crm/_entry_detail_modal.html" if is_ajax(request) else "crm/entry_detail.html"
    )
    return render(request, template, context)


# --- Xodimlar (payroll) ------------------------------------------------------

# The category a wage payout is filed under by default. It is only a suggestion —
# `Expense.category` stays free text; what actually ties money to a worker is the
# `employee` field, so an advance filed as "Boshqa" still counts against their pay.
SALARY_CATEGORY = "Oylik / xodim"


def _month_shift(year, month, step):
    """The month `step` places away, rolling the year over in either direction."""
    index = year * 12 + (month - 1) + step
    return index // 12, index % 12 + 1


def _month_options(year, month, today, back=12, first=None):
    """Months offered in the picker: a rolling year back from today, newest first.
    A month reached by hand-editing ?oy= is folded in so the select never renders
    blank on a URL that the view itself accepts.

    `first` drops every month before it — the davomad sheet does not reach back past
    the month it was switched on, so its picker must not offer one."""
    months = [_month_shift(today.year, today.month, -step) for step in range(back)]
    if (year, month) not in months:
        months.append((year, month))
        months.sort(reverse=True)
    if first is not None:
        months = [m for m in months if m >= (first.year, first.month)]
    return [{"value": f"{y:04d}-{m:02d}", "label": uz_month(y, m)} for y, m in months]


def _payroll_month(request):
    """The month the Xodimlar page is showing, from ?oy=YYYY-MM (this month by
    default). A wage is a monthly figure, so every total on the page is scoped to one
    calendar month rather than the shared day-range filter."""
    today = timezone.localdate()
    raw = request.GET.get("oy", "")
    try:
        year, month = (int(part) for part in raw.split("-", 1))
        date(year, month, 1)  # rejects month 0/13 and any junk
    except (ValueError, TypeError):
        year, month = today.year, today.month
    return year, month


def _rate_at(rates, first_day, fallback):
    """The wage in force on `first_day`, from a worker's (effective_from, amount) list
    given oldest first. Falls back to their current wage for months before the first
    rate row — which is exactly what a start month moved backwards leaves behind."""
    amount = fallback
    for effective_from, value in rates:
        if effective_from > first_day:
            break
        amount = value
    return amount


def _marked_months(employee_ids):
    """{(employee id, year, month)} holding anything that moves a wage off the salary:
    a davomad row, or a day booked off in advance.

    Present is the default and rows are exceptions, so a finished four-Sunday month
    missing from this set earned exactly its salary — which lets the carry-forward
    skip the day-by-day arithmetic for every such month nobody wrote anything
    against (see `_month_wage` for the fifth-Sunday case)."""
    marked = set()
    for model in (Attendance, Leave):
        rows = model.objects.filter(employee_id__in=employee_ids)
        for employee_id, day in rows.values_list("employee_id", "date"):
            marked.add((employee_id, day.year, day.month))
    return marked


def _month_wage(employee, year, month, salary, marked, today, closed):
    """What that month added to a worker's balance, given the wage in force in it.

    The same figure as `Employee.accrued_in` — off the davomad sheet — reached without
    touching the database for a finished month with nothing written against it, where
    the answer is the salary itself. A month from before the sheet was switched on is
    the salary too, whatever is written against it. `closed` caches each month's
    closed holidays, so a payroll of twenty asks for them once rather than twenty
    times."""
    if not employee.accrues_in(year, month):
        return Decimal("0")
    if not on_davomad(year, month):
        return salary
    finished = (year, month) < (today.year, today.month)
    # Only a four-Sunday month comes out as the salary untouched: with a fifth Sunday
    # the calendar holds one working day fewer than the divisor (`wage_days_base`),
    # so an unmarked month is a day short and has to go through the arithmetic.
    if (
        finished
        and (employee.pk, year, month) not in marked
        and sundays_in(year, month) == NORM_SUNDAYS
    ):
        return salary
    if (year, month) not in closed:
        closed[(year, month)] = rest_holidays_in(year, month)
    return employee.earned_in(year, month, closed[(year, month)], salary)


def _payroll_rows(employees, year, month):
    """One row per worker for the chosen month: what rode in unpaid from earlier
    months, what this month adds, what the till has paid against it, and what rides on.

    A month does not close itself. An unpaid remainder is still owed in September, and
    an advance drawn beyond the wage is still drawn — so the figure that matters is
    cumulative: the opening balance, plus every month's wage, minus everything paid,
    from `start_month` through the month on screen.

    What a month adds is what its WORK was worth — the days on the davomad sheet times
    the day's pay — not the salary: a week missed is a smaller wage.

    A handful of queries carry the carry-forward however deep the history runs: wage
    rates, payouts and the months with davomad marks are each fetched once and folded
    together in Python. Payouts dated BEFORE a worker's start month are deliberately
    left out — that stretch is what the opening balance already summarises, and
    counting it again would credit the firm twice for money it settled before the CRM
    was watching."""
    ids = [e.pk for e in employees]
    target = date(year, month, 1)
    today = timezone.localdate()
    marked = _marked_months(ids)
    closed = {}
    next_year, next_month = _month_shift(year, month, 1)
    # Grouped by the month each payout settles, not the day it left the till: a
    # remainder paid on 08.10 for September is September's (`Expense.wage_month`).
    drawn_rows = (
        Expense.objects.filter(employee_id__in=ids, counts_against_salary=True)
        .annotate(m=payroll_month_of())
        .filter(m__lt=date(next_year, next_month, 1))
        .values("employee_id", "m")
        .annotate(total=Sum("amount"))
    )
    drawn = {
        (r["employee_id"], r["m"].year, r["m"].month): r["total"] for r in drawn_rows
    }
    rates = {}
    for rate in SalaryRate.objects.filter(employee_id__in=ids).order_by("effective_from"):
        rates.setdefault(rate.employee_id, []).append((rate.effective_from, rate.amount))

    rows = []
    for e in employees:
        own_rates = rates.get(e.pk, [])
        # What the till paid against the month on screen — read straight from the
        # payouts, never from the accumulation. A month before the account opened still shows
        # what was handed over in it, or the figure here would contradict the payout
        # list printed directly underneath.
        paid = drawn.get((e.pk, year, month), Decimal("0"))
        tracked = target >= e.start_month.replace(day=1)
        if not tracked:
            rows.append({
                "employee": e, "carried": None, "salary": None, "earned": None,
                "due": None, "paid": paid, "remaining": None, "accrues": False,
                "tracked": False, "by_day": False,
            })
            continue
        carried = e.opening_balance
        for y, m in month_span(e.start_month, target):
            if (y, m) == (year, month):
                continue                      # the month on screen is not "carried in"
            wage = _month_wage(
                e, y, m, _rate_at(own_rates, date(y, m, 1), e.salary),
                marked, today, closed,
            )
            carried += wage - drawn.get((e.pk, y, m), Decimal("0"))
        accrues = e.accrues_in(year, month)
        salary = _rate_at(own_rates, target, e.salary) if accrues else Decimal("0")
        earned = _month_wage(e, year, month, salary, marked, today, closed)
        row = {
            "employee": e,
            "carried": carried,                     # o'tgan oylardan qolgan
            "salary": salary,                       # shu oyning kelishilgan oyligi
            "earned": earned,                       # davomaddan chiqqani
            "due": carried + earned,                # jami olishi kerak
            "paid": paid,                           # shu oy berilgan
            "remaining": carried + earned - paid,   # kelasi oyga o'tadi
            "accrues": accrues,
            "tracked": True,
            # Whether `earned` came off the davomad sheet. A month from before the
            # sheet is the flat salary, and has no days to show for it.
            "by_day": accrues and on_davomad(year, month),
        }
        if row["by_day"]:
            # How `earned` came about, for the page to show next to it: the days
            # counted, the ones missed, and what one day is worth this month.
            if (year, month) not in closed:
                closed[(year, month)] = rest_holidays_in(year, month)
            holidays = closed[(year, month)]
            worked, rest_worked = e.days_in(year, month, holidays)
            row.update({
                "days": worked + rest_worked,
                "sunday_days": rest_worked,
                "missed_days": len(e.countable_days(year, month, holidays)) - worked,
                "daily_rate": e.daily_rate_in(year, month, holidays, salary),
                "working_days": e.working_days_in(year, month, holidays),
            })
        rows.append(row)
    return rows


def _davomad_url(year, month):
    """The davomad sheet for that month — or for its first month, when the one asked
    for is from before the sheet was switched on."""
    first = max(date(year, month, 1), davomad_start())
    return f"{reverse('attendance_grid')}?oy={first:%Y-%m}"


def _payroll_employees(request):
    """The workers the HR pages are showing: the name search and the
    Hammasi / Faol / Faol emas switch.

    Shared by Xodimlar, its Excel export, Davomad and the davomad export, so all of
    them always hold exactly the same people — a davomad sheet listing somebody the
    payroll page filtered out would be two answers to one question.

    Returns the filter values alongside the rows because every page has to hand them
    back — to the toolbar, to the hidden fields that keep them across a search, and to
    the redirect after a save."""
    employees = Employee.objects.all()
    q = request.GET.get("q", "").strip()
    if q:
        employees = employees.filter(Q(name__icontains=q) | Q(note__icontains=q))
    status = request.GET.get("holat", "")
    if status == "faol":
        employees = employees.filter(is_active=True)
    elif status == "nofaol":
        employees = employees.filter(is_active=False)
    else:
        status = ""
    return list(employees), {"q": q, "holat": status}


@payroll_required
def employee_list(request):
    """Payroll (Xodimlar oyligi): everyone on the books, the wage in force this month,
    what rode in unpaid from earlier months, what the till has paid out, and what
    carries on to the next month.

    Admins and managers, plus the sellers it was switched on for (`payroll_access`).
    A seller who hands the cash over is the one asked "how much of mine is left?", so
    the page can be opened to them — but it is everybody's wage in one table, so it is
    opened account by account rather than to the whole role."""
    year, month = _payroll_month(request)
    employees, filters = _payroll_employees(request)
    q, status = filters["q"], filters["holat"]
    rows = _payroll_rows(employees, year, month)
    # A worker whose account opens later has no figures for this month — only what the
    # till happened to pay them. They are left out of every total but the paid one.
    counted = [r for r in rows if r["tracked"]]
    active = [r for r in counted if r["employee"].is_active]
    totals = {
        "salary": sum((r["salary"] for r in active), Decimal("0")),
        # What the davomad sheet makes of that fund: the days actually worked.
        "earned": sum((r["earned"] for r in active), Decimal("0")),
        # The same over everyone on the table, for its Jami row: that row is read as
        # a sum (earned + carried − paid = owed), and it only adds up if a worker who
        # left mid-month is in the first figure as well as the last.
        "earned_all": sum((r["earned"] for r in counted), Decimal("0")),
        "carried": sum((r["carried"] for r in counted), Decimal("0")),
        "paid": sum((r["paid"] for r in rows), Decimal("0")),
        "remaining": sum((r["remaining"] for r in counted), Decimal("0")),
        # `remaining` nets the workers still owed against the ones who have drawn
        # more than they earned, so on its own it hides both figures. The cards show
        # them apart: what is to be handed out, and what the workers owe the firm.
        "to_pay": sum(
            (r["remaining"] for r in counted if r["remaining"] > 0), Decimal("0")
        ),
        "debt": sum(
            (-r["remaining"] for r in counted if r["remaining"] < 0), Decimal("0")
        ),
        "debtors": sum(1 for r in counted if r["remaining"] < 0),
    }
    # The two ledgers below follow the search and the switch as well: a filtered page
    # whose ledgers still listed everybody would not add up to its own KPI cards.
    tagged = (
        Expense.objects.filter(employee__in=employees)
        .select_related("employee", "created_by")
        .order_by("-date", "-created_at")
    )
    # Two different things wear the same tag, so they get two tables: money paid TO a
    # worker (wage or advance), and money a worker spent FOR the business. Mixed into
    # one list, "kim qancha oldi" could not be read off the page at a glance. Payouts
    # are the month's wage's — a remainder paid in October for September is listed
    # under September, as the rows above count it; errands are the month's days.
    payouts = list(
        tagged.filter(payout_for_month(year, month), counts_against_salary=True)
    )
    errands = list(
        tagged.filter(date__year=year, date__month=month, counts_against_salary=False)
    )
    today = timezone.localdate()
    prev_year, prev_month = _month_shift(year, month, -1)
    next_year, next_month = _month_shift(year, month, 1)
    # Counted over the whole payroll, not the filtered rows, so the switch always says
    # how many people each side holds — including the side you are not looking at.
    everyone = Employee.objects.all()
    active_count = sum(1 for e in everyone if e.is_active)
    segments = [
        _segment(request, "holat", code, label, count, status)
        for code, label, count in (
            ("", "Hammasi", len(everyone)),
            ("faol", "Faol", active_count),
            ("nofaol", "Faol emas", len(everyone) - active_count),
        )
    ]
    export_qs = request.GET.urlencode()
    return render(request, "crm/employee_list.html", {
        "rows": rows,
        "q": q,
        "holat": status,
        "segments": segments,
        # The sheet these wages are computed from. Marking it up is the supervisor's
        # job, so the door to it is only shown to the roles that can walk through.
        "davomad_url": (
            _davomad_url(year, month) if request.user.can_see_all_records else ""
        ),
        # Whether this month's wages are counted by the day at all — before the
        # sheet was switched on they are the flat salary, with no days to total.
        "by_day": on_davomad(year, month),
        # The month's divisor before anybody's own leave — named in the note above the
        # table, so a fifth-Sunday month explains why 25 days fall one short.
        "wage_days": wage_days_base(year, month) - sum(
            1 for day in rest_holidays_in(year, month) if day.weekday() != SUNDAY
        ),
        "davomad_from": davomad_start(),
        "export_url": reverse("employee_export") + (f"?{export_qs}" if export_qs else ""),
        "totals": totals,
        "payouts": payouts,
        "errands": errands,
        "payout_total": sum((e.amount for e in payouts), Decimal("0")),
        "errand_total": sum((e.amount for e in errands), Decimal("0")),
        "month_value": f"{year:04d}-{month:02d}",
        "month_label": uz_month(year, month),
        "prev_label": uz_month(prev_year, prev_month),
        "month_options": _month_options(year, month, today),
        "prev_month": f"{prev_year:04d}-{prev_month:02d}",
        "next_month": f"{next_year:04d}-{next_month:02d}",
        "is_current_month": (year, month) == (today.year, today.month),
    })


@payroll_required
def employee_export(request):
    """Excel (.xlsx) of the payroll month as filtered — one row per worker, the same
    figures the page shows."""
    year, month = _payroll_month(request)
    employees, _ = _payroll_employees(request)
    rows = _payroll_rows(employees, year, month)
    headers = [
        "Xodim", "Holat", "Hisob boshlangan", "Oyligi (so'm)",
        "Hisoblangan kun", "Kelmagan kun", "Hisoblangan (so'm)", "O'tgan oydan (so'm)",
        "Jami olishi kerak (so'm)", "Shu oy berilgan (so'm)", "Qolgan (so'm)", "Izoh",
    ]
    data = [
        [
            r["employee"].name,
            "Faol" if r["employee"].is_active else "Faol emas",
            r["employee"].start_month.strftime("%m.%Y"),
            float(r["salary"] or 0),
            r.get("days", ""),
            r.get("missed_days", ""),
            float(r["earned"] or 0),
            float(r["carried"] or 0),
            float(r["due"] or 0),
            float(r["paid"]),
            float(r["remaining"] or 0),
            r["employee"].note,
        ]
        for r in rows
    ]
    number_formats = {4: "#,##0.00", **{i: "#,##0.00" for i in range(7, 12)}}
    return _xlsx_response(
        f"xodimlar-{year:04d}-{month:02d}.xlsx",
        uz_month(year, month), headers, data, number_formats,
    )


def _employee_history(employee, today):
    """Month by month for one worker: the wage that month, what the till handed over,
    and the balance rolling forward. The same accumulation `_payroll_rows` does across
    the whole payroll, told for one person from their opening balance on — so the
    bottom line here and the row on the payroll page can never disagree."""
    drawn_rows = (
        Expense.objects.filter(employee=employee, counts_against_salary=True)
        .annotate(m=payroll_month_of())
        .values("m")
        .annotate(total=Sum("amount"))
    )
    drawn = {(r["m"].year, r["m"].month): r["total"] for r in drawn_rows}
    rates = [
        (rate.effective_from, rate.amount)
        for rate in employee.rates.order_by("effective_from")
    ]
    # Runs to today, or further if money was handed over in a later month.
    last = max([today.replace(day=1)] + [date(y, m, 1) for y, m in drawn])
    marked = _marked_months([employee.pk])
    closed = {}
    months = []
    balance = employee.opening_balance
    for y, m in month_span(employee.start_month, last):
        accrues = employee.accrues_in(y, m)
        # What the month's work was worth, off the davomad sheet — the same figure
        # the payroll page carries forward.
        wage = _month_wage(
            employee, y, m, _rate_at(rates, date(y, m, 1), employee.salary),
            marked, today, closed,
        )
        paid = drawn.get((y, m), Decimal("0"))
        balance += wage - paid
        months.append({
            "value": f"{y:04d}-{m:02d}",
            "label": uz_month(y, m),
            "salary": wage,
            "accrues": accrues,
            "paid": paid,
            "balance": balance,
        })
    months.reverse()                      # newest first, like every other ledger
    return months, balance


@payroll_required
def employee_detail(request, pk):
    """One worker's whole file: what they are owed now, the month-by-month history
    behind that figure, every payout, and everything they spent for the business.

    The payroll page answers "who gets what this month"; this one answers the question
    that follows it — "and what has happened with this person all along" — which no
    amount of stepping through months one at a time could show."""
    employee = get_object_or_404(Employee, pk=pk)
    today = timezone.localdate()
    months, balance = _employee_history(employee, today)
    payouts = (
        employee.expenses.filter(counts_against_salary=True)
        .select_related("created_by")
        .order_by("-date", "-created_at")
    )
    errands = (
        employee.expenses.filter(counts_against_salary=False)
        .select_related("created_by")
        .order_by("-date", "-created_at")
    )
    this_month = next(
        (m for m in months if m["value"] == f"{today.year:04d}-{today.month:02d}"), None
    )

    # The schedule: one month of this worker's days, whichever month ?oy= asks for.
    # A month rather than a week — a week repeats, and so cannot show the days that
    # actually differ: a holiday the firm shut for, a Sunday somebody came in on, a
    # day missed.
    year, month = _payroll_month(request)
    holidays = rest_holidays_in(year, month)
    named = {
        row.date: row
        for row in Holiday.objects.filter(date__year=year, date__month=month)
    }
    rest, unpaid = employee.rest_state_in(year, month, holidays)
    marks = {
        row.date: row
        for row in employee.attendance.filter(date__year=year, date__month=month)
    }
    leaves = {
        row.date: row
        for row in employee.leaves.filter(date__year=year, date__month=month)
    }
    worked, rest_worked = employee.days_in(year, month, holidays)
    exceptions = [
        {
            "date": day,
            "state": _cell_state(
                marks[day], day in rest, employee.assumed_present(day, rest, unpaid)
            ),
            "note": marks[day].note,
            "holiday": named.get(day),
        }
        for day in sorted(marks)
    ]
    prev_year, prev_month = _month_shift(year, month, -1)
    next_year, next_month = _month_shift(year, month, 1)
    can_manage = request.user.can_see_all_records
    return render(request, "crm/employee_detail.html", {
        "employee": employee,
        "months": months,
        "balance": balance,
        # A minus balance is the worker's debt to the firm; the card states it as a
        # sum owed rather than as a negative "to be paid".
        "debt": -balance if balance < 0 else Decimal("0"),
        "this_month": this_month,
        "payouts": payouts,
        "errands": errands,
        "payout_total": sum((e.amount for e in payouts), Decimal("0")),
        "errand_total": sum((e.amount for e in errands), Decimal("0")),
        "weeks": _schedule_calendar(
            year, month, rest, named, marks, leaves, today,
            usual_hours=employee.work_hours,
            day_hours={
                row.date: row
                for row in employee.day_hours.filter(date__year=year, date__month=month)
            },
        ),
        "leaves": [leaves[d] for d in sorted(leaves)],
        "weekday_names": UZ_WEEKDAY_SHORT,
        "holidays": [named[d] for d in sorted(named)],
        "total_days": worked + rest_worked,
        "rest_worked": rest_worked,
        "missed_days": len(employee.countable_days(year, month, holidays)) - worked,
        "working_days": employee.working_days_in(year, month, holidays),
        "daily_rate": employee.daily_rate_in(year, month, holidays),
        "earned": employee.accrued_in(year, month, holidays),
        "exceptions": exceptions,
        # Marking a day moves a wage, so the day card is the supervisor's — a seller
        # reads the calendar but gets no pencil on it.
        "can_manage": can_manage,
        "davomad_url": _davomad_url(year, month) if can_manage else "",
        # A month from before the sheet was switched on has no calendar to draw:
        # its wage is the flat salary and no day of it can be marked.
        "by_day": on_davomad(year, month),
        "davomad_from": davomad_start(),
        "month_value": f"{year:04d}-{month:02d}",
        "month_label": uz_month(year, month),
        "month_options": _month_options(year, month, today),
        "prev_month": f"{prev_year:04d}-{prev_month:02d}",
        "next_month": f"{next_year:04d}-{next_month:02d}",
        "is_current_month": (year, month) == (today.year, today.month),
    })


def _set_salary_rate(employee, amount, effective_from, user):
    """Record what the wage is from `effective_from` on. Re-setting the wage for a
    month that already has a rate overwrites it rather than adding a second one — the
    month can only have had one wage, and a correction made minutes later is a fix, not
    a raise."""
    SalaryRate.objects.update_or_create(
        employee=employee,
        effective_from=effective_from.replace(day=1),
        defaults={"amount": amount, "created_by": user},
    )


@payroll_required
@transaction.atomic
def employee_create(request):
    """Add someone to the payroll. Open to whoever may open the page itself."""
    form = EmployeeForm(request.POST or None)
    title = "Yangi xodim"
    if request.method == "POST":
        if form.is_valid():
            employee = form.save()
            # The opening wage runs from the month the account opens, so the very
            # first month already has a dated rate to read.
            _set_salary_rate(
                employee, employee.salary, employee.start_month, request.user
            )
            AuditLog.record(
                request.user, AuditLog.Action.CREATE, "Xodim", employee.pk,
                f"{employee.name} qo'shildi — oyligi {employee.salary:,.0f} so'm "
                f"({uz_month(employee.start_month.year, employee.start_month.month)}dan)",
            )
            messages.success(request, f"“{employee.name}” qo'shildi.")
            return form_success(request, reverse("employee_list"))
        return form_response(request, form, title, invalid=True)
    return form_response(request, form, title)


# The rows of a worker's own page that carry a pencil: the address each opens at, the
# title of its card, and the fields of the full form it is cut down to.
EMPLOYEE_ROW_EDITS = {
    "oylik": ("Oylikni o'zgartirish", ("salary", "salary_from")),
    "ish-vaqti": ("Ish vaqtini o'zgartirish", ("work_start", "work_end")),
}


@payroll_required
@transaction.atomic
def employee_edit(request, pk, maydon=None):
    """Edit a payroll worker. A changed wage is dated rather than swapped in: it takes
    effect from the month the form asks for (this month by default), leaving every
    month already settled priced as it was agreed.

    `maydon` narrows the form to one row of the worker's page — their wage, or their
    hours — for the pencil beside it. It is the same form and the same save, so a wage
    changed from that row is dated and logged exactly like one changed here."""
    employee = get_object_or_404(Employee, pk=pk)
    was, opened_at = employee.salary, employee.opening_balance
    title, only = "Xodimni tahrirlash", None
    if maydon is not None:
        if maydon not in EMPLOYEE_ROW_EDITS:
            raise Http404
        title, only = EMPLOYEE_ROW_EDITS[maydon]
    form = EmployeeForm(request.POST or None, instance=employee, only=only)
    if request.method == "POST":
        if form.is_valid():
            form.save()
            # Back on the payroll: the leaving month goes, so the wage accrues again.
            if employee.is_active and employee.end_month:
                employee.end_month = None
                employee.save(update_fields=["end_month"])
            since = form.cleaned_data.get("salary_from") or employee.start_month
            changed = employee.salary != was
            if changed:
                _set_salary_rate(employee, employee.salary, since, request.user)
            elif not employee.rates.exists():
                # Nothing changed, but an older record may carry no rate at all —
                # give it one so its months stop falling back to today's figure.
                _set_salary_rate(
                    employee, employee.salary, employee.start_month, request.user
                )
            summary = f"{employee.name} yangilandi — oyligi {employee.salary:,.0f} so'm"
            if changed:
                summary += (
                    f" (oldin {was:,.0f}; {uz_month(since.year, since.month)}dan)"
                )
            if {"work_start", "work_end"} & set(form.changed_data):
                summary += f"; ish vaqti {employee.work_hours or 'belgilanmagan'}"
            if employee.opening_balance != opened_at:
                # It moves every month's balance at once, so the trail names it.
                summary += (
                    f"; boshlang'ich qoldiq {opened_at:,.0f} → "
                    f"{employee.opening_balance:,.0f}"
                )
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "Xodim", employee.pk, summary
            )
            messages.success(request, "Xodim yangilandi.")
            if only is not None:
                # Opened from the worker's own page, so that is the page to return to.
                return form_reload(
                    request, reverse("employee_detail", args=[employee.pk])
                )
            return form_success(request, reverse("employee_list"))
        return form_response(request, form, title, invalid=True)
    return form_response(request, form, title)


@role_required(User.Role.ADMIN, User.Role.MANAGER)
@transaction.atomic
def employee_balance_edit(request, pk, oy):
    """Correct a month's closing balance, from that month's row on the worker's page.

    A balance is stored nowhere: it is the opening figure, plus every month's wage,
    minus everything the till paid. Wages and payouts have their own screens and are
    left alone here, so the one thing a correction can move is the opening figure —
    by exactly the difference. That shifts every other month by the same sum, which
    is what a wrong starting figure calls for: the months themselves were right.

    The boss knows the figure as "what they owed at the end of August", not as "what
    they owed on the 1st", so that is the number asked for; the arithmetic back to
    the opening figure is done here. Supervisors only: it moves a debt without a
    till entry behind it."""
    employee = get_object_or_404(Employee, pk=pk)
    months, _ = _employee_history(employee, timezone.localdate())
    row = next((m for m in months if m["value"] == oy), None)
    if row is None:
        raise Http404
    # Whole so'm, as the table prints it: typing the figure on screen back in must
    # be a correction of nothing, not of the fraction a by-the-day wage leaves.
    current = row["balance"].quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    form = EmployeeBalanceForm(request.POST or None, initial={"balance": current})
    title = f"{row['label']} oxiridagi qoldiq — {employee.name}"
    if request.method == "POST":
        if form.is_valid():
            new = form.cleaned_data["balance"]
            if new != current:
                was = employee.opening_balance
                employee.opening_balance = was + (new - current)
                employee.save(update_fields=["opening_balance"])
                AuditLog.record(
                    request.user, AuditLog.Action.UPDATE, "Xodim", employee.pk,
                    f"{employee.name} — {row['label']} oxiridagi qoldiq "
                    f"{current:,.0f} → {new:,.0f} (boshlang'ich qoldiq "
                    f"{was:,.0f} → {employee.opening_balance:,.0f})",
                )
                messages.success(request, f"{row['label']} oxiridagi qoldiq tuzatildi.")
            return form_reload(
                request, reverse("employee_detail", args=[employee.pk])
            )
        return form_response(request, form, title, invalid=True)
    return form_response(request, form, title)


@payroll_required
def employee_delete(request, pk):
    """Remove someone from the payroll. Refused once money has been paid to them —
    erasing the worker would orphan a real till outflow, so they are deactivated
    instead (they keep their history and stop appearing in the pickers)."""
    employee = get_object_or_404(Employee, pk=pk)
    paid_ever = employee.expenses.exists()
    if request.method == "POST":
        if paid_ever:
            employee.is_active = False
            # Stop the wage accruing from next month on: someone who left in March
            # must not keep earning through December. This month still counts — they
            # worked it, and what is still owed for it stays owed.
            employee.end_month = timezone.localdate().replace(day=1)
            employee.save(update_fields=["is_active", "end_month"])
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "Xodim", employee.pk,
                f"{employee.name} faol emas deb belgilandi",
            )
            messages.success(request, f"“{employee.name}” faol emas deb belgilandi.")
        else:
            name = employee.name
            employee.delete()
            AuditLog.record(
                request.user, AuditLog.Action.DELETE, "Xodim", pk, f"{name} o'chirildi"
            )
            messages.success(request, f"“{name}” o'chirildi.")
        return form_reload(request, reverse("employee_list"))
    if paid_ever:
        body = (
            f"“{employee.name}”ga kassadan pul berilgan, shuning uchun butunlay "
            f"o'chirib bo'lmaydi — chiqim yozuvlari egasiz qolardi. Uning o'rniga "
            f"faol emas deb belgilanadi: tarixi saqlanadi, ro'yxatlarda chiqmaydi. "
            f"Davom etasizmi?"
        )
        button = "Ha, faol emas qilish"
    else:
        body = f"“{employee.name}” ro'yxatdan o'chiriladi. Davom etasizmi?"
        button = "Ha, o'chirish"
    return render_confirm(
        request, "Xodimni o'chirish", body, button, confirm_class="btn-danger"
    )


def _cell_tone(mark, is_rest, holiday):
    """Which of the calendar's colours a day wears.

    What HAPPENED outranks what the day was meant to be: a holiday somebody came in
    on is a day worked, and reads as one. Only a day with nothing recorded against it
    falls back to its kind — a closed holiday, any other day off, or a working day
    that simply has not arrived yet."""
    if mark == CELL_PRESENT:
        return "present"
    if mark == CELL_ABSENT:
        return "absent"
    if is_rest:
        return "holiday" if holiday is not None and holiday.rest else "rest"
    return "future"


def _schedule_calendar(year, month, rest, named, marks, leaves, today,
                       usual_hours="", day_hours=None):
    """A worker's month as a calendar: which days are theirs to work, which are off,
    and what actually happened on each.

    A month rather than a week. A week repeats and could be drawn once, but it cannot
    show the days that actually differ: a holiday the firm shut for, a Sunday somebody
    came in on, a day missed. The month can.

    `usual_hours` is the worker's ordinary working day as a label, `day_hours` the
    dates on which it runs differently; a day that is worked prints one of the two."""
    day_hours = day_hours or {}
    days = _month_days(year, month)
    # The first day lands under its own weekday column. The cells before it are not
    # left blank: they carry the neighbouring month's day numbers, because an empty
    # cell reads as "these days do not exist" — they do, in another month. They carry
    # nothing else, since the schedule belongs to this month's wage.
    cells = [
        {"day": (days[0] - timedelta(days=back)).day, "outside": True}
        for back in range(days[0].weekday(), 0, -1)
    ]
    for day in days:
        row = marks.get(day)
        booked = leaves.get(day)
        # Paid leave is already in `rest` — it leaves the divisor like a holiday.
        # Unpaid leave does not, but the day is still not worked, so the calendar
        # draws it as a day off either way and the label says which kind.
        is_rest = day in rest or booked is not None
        # What actually happened, where it differs from the plan. Future days have
        # no answer yet, so they carry none rather than a hopeful "keldi".
        mark = "" if day > today else _cell_state(row, is_rest)
        custom = day_hours.get(day)
        # Hours are printed on a day that is worked — an ordinary working day, past
        # or ahead, or a day off somebody came in on — and never on one missed.
        works = mark == CELL_PRESENT or (not is_rest and mark != CELL_ABSENT)
        cells.append({
            "day": day.day,
            "date": day,
            "outside": False,
            "is_rest": is_rest,
            "leave": booked,
            "holiday": named.get(day),
            "is_future": day > today,
            "is_today": day == today,
            "mark": mark,
            "tone": _cell_tone(mark, is_rest, named.get(day)),
            "hours": (custom.label if custom else usual_hours) if works else "",
            "hours_custom": works and custom is not None,
            "note": (row.note if row else "") or (custom.note if custom else ""),
        })
    ahead = 1
    while len(cells) % 7:
        cells.append({"day": (days[-1] + timedelta(days=ahead)).day, "outside": True})
        ahead += 1
    return [cells[i:i + 7] for i in range(0, len(cells), 7)]


@role_required(User.Role.ADMIN, User.Role.MANAGER)
def employee_day(request, pk, sana):
    """One day of one worker's calendar, opened from that day's own card (Kun kartasi).

    ANY day, not only the ones still ahead. A day that is over is recorded rather than
    planned — but it still has to be correctable, because a supervisor remembers on
    Thursday that somebody left early on Monday, and the alternative is a wage that is
    wrong for a month. What the card writes for a past day is the very same
    `Attendance` row the davomad sheet writes, through the very same function
    (`_apply_attendance`), so the two screens are two doors into one answer and never
    two answers.

    That is also why the sheet's closed-day lock is not repeated here. The lock exists
    because the sheet is thirty-one columns read sideways and a mouse dragging past
    can change a wage nobody is looking at. Opening a card, choosing an option and
    pressing save is not something a mouse does on its way past."""
    employee = get_object_or_404(Employee, pk=pk)
    day = _parse_date(sana)
    # A day from before the sheet was switched on has no card: that month was paid
    # as the flat salary, and a mark or a day of leave written against it now would
    # move nothing.
    if day is None or not on_davomad(day.year, day.month):
        raise Http404
    today = timezone.localdate()

    holidays = rest_holidays_in(day.year, day.month)
    rest, unpaid = employee.rest_state_in(day.year, day.month, holidays)
    is_rest = day in rest
    booked = Leave.objects.filter(employee=employee, date=day).first()
    row = employee.attendance.filter(date=day).first()
    custom = DayHours.objects.filter(employee=employee, date=day).first()
    # Hours belong to a day that is worked: an ordinary working day, or a day off
    # somebody came in on. A day of leave, or a Sunday rested, has none to change.
    can_set_hours = booked is None and (
        not is_rest or (row is not None and row.present)
    )

    # The card opens showing what the day IS. Without it a supervisor checking on a
    # day has to read the calendar behind the modal to see what they are changing.
    initial = {
        "note": row.note if row else "",
        "work_start": custom.start if custom else employee.work_start,
        "work_end": custom.end if custom else employee.work_end,
    }
    if day <= today:
        initial["action"] = _cell_state(
            row, is_rest, employee.assumed_present(day, rest, unpaid)
        )
    form = DayCardForm(
        request.POST or None,
        has_leave=booked is not None,
        is_rest=is_rest,
        recordable=day <= today,
        plannable=day >= today,
        can_set_hours=can_set_hours,
        initial=initial,
    )
    title = f"{employee.name} · {day:%d.%m.%Y}"
    back = f"{reverse('employee_detail', args=[employee.pk])}?oy={day:%Y-%m}"
    # What the card shows beside the form: whether the two time boxes are there at
    # all, and the hours they are being changed FROM.
    card = {"can_set_hours": can_set_hours, "usual_hours": employee.work_hours}

    if request.method == "POST":
        if form.is_valid():
            action = form.cleaned_data["action"]
            note = form.cleaned_data["note"]

            if action == DayCardForm.HOURS:
                opens = form.cleaned_data["work_start"]
                closes = form.cleaned_data["work_end"]
                if (opens, closes) == (employee.work_start, employee.work_end):
                    # Back to the usual hours: the day stops being an exception, so
                    # its row goes rather than repeating what the worker's own says.
                    DayHours.objects.filter(employee=employee, date=day).delete()
                else:
                    DayHours.objects.update_or_create(
                        employee=employee, date=day,
                        defaults={
                            "start": opens, "end": closes, "note": note,
                            "created_by": request.user,
                        },
                    )
                label = f"{opens:%H:%M}–{closes:%H:%M}"
                AuditLog.record(
                    request.user, AuditLog.Action.UPDATE, "Ish vaqti", employee.pk,
                    f"{employee.name}: {day} — ish vaqti {label}",
                )
                messages.success(
                    request, f"{employee.name} — {day:%d.%m.%Y}: ish vaqti {label}."
                )
            elif action in DayCardForm.ATTENDANCE:
                _apply_attendance(
                    employee, day, action, note, request.user, rest, unpaid, row
                )
                label = CELL_LABELS[action]
                AuditLog.record(
                    request.user, AuditLog.Action.UPDATE, "Davomad", employee.pk,
                    f"{employee.name}: {day} — {label.lower()}",
                )
                messages.success(
                    request, f"{employee.name} — {day:%d.%m.%Y}: {label.lower()}."
                )
            elif action == DayCardForm.CLEAR:
                if booked is not None:
                    booked.delete()
                AuditLog.record(
                    request.user, AuditLog.Action.DELETE, "Dam", employee.pk,
                    f"{employee.name}: {day} dagi dam olib tashlandi",
                )
                messages.success(request, "Belgilangan dam olib tashlandi.")
            else:
                paid = action == DayCardForm.LEAVE_PAID
                Leave.objects.update_or_create(
                    employee=employee, date=day,
                    defaults={"paid": paid, "note": note, "created_by": request.user},
                )
                kind = "haqli dam" if paid else "o'z hisobidan dam"
                AuditLog.record(
                    request.user, AuditLog.Action.UPDATE, "Dam", employee.pk,
                    f"{employee.name}: {day} — {kind}",
                )
                messages.success(request, f"{employee.name} — {day:%d.%m.%Y}: {kind}.")
            return form_success(request, back)
        return form_response(
            request, form, title, invalid=True,
            modal_template="crm/_day_card_modal.html", **card,
        )
    return form_response(
        request, form, title, modal_template="crm/_day_card_modal.html", **card,
    )


def _holiday_year(request):
    """The year the Bayramlar page is showing, from ?yil=YYYY (this year by default)."""
    today = timezone.localdate()
    try:
        year = int(request.GET.get("yil", ""))
    except (TypeError, ValueError):
        return today.year
    return year if 2000 <= year <= 2100 else today.year


@role_required(User.Role.ADMIN, User.Role.MANAGER)
def holiday_list(request):
    """Bayramlar: the firm's holidays for a year, and whether it closes for each.

    `rest` is the decision the whole feature exists for. Closed, the day leaves the
    divisor, so somebody who takes it off is still paid their full
    salary and somebody who comes in has it added on top. Open, it is a label."""
    year = _holiday_year(request)
    rows = list(
        Holiday.objects.filter(date__year=year).select_related("created_by")
    )
    today = timezone.localdate()
    return render(request, "crm/holiday_list.html", {
        "rows": rows,
        "year": year,
        "prev_year": year - 1,
        "next_year": year + 1,
        "is_current_year": year == today.year,
        "rest_count": sum(1 for r in rows if r.rest),
        "davomad_url": reverse("attendance_grid"),
    })


@role_required(User.Role.ADMIN, User.Role.MANAGER)
def holiday_seed(request):
    """Put the fixed-date national holidays into a year in one go.

    The two hayits are not here: they move against the calendar every year, and a
    list that looked complete while quietly going stale would be worse than one the
    supervisor knows to finish by hand."""
    if request.method != "POST":
        raise Http404
    year = _holiday_year(request)
    made = Holiday.seed_year(year, request.user)
    if made:
        AuditLog.record(
            request.user, AuditLog.Action.CREATE, "Bayram", None,
            f"{year} yil uchun {made} ta bayram qo'shildi",
        )
        messages.success(request, f"{year} yil uchun {made} ta bayram qo'shildi.")
    else:
        messages.info(request, f"{year} yilning bayramlari allaqachon kiritilgan.")
    return redirect(f"{reverse('holiday_list')}?yil={year}")


@role_required(User.Role.ADMIN, User.Role.MANAGER)
def holiday_create(request):
    form = HolidayForm(request.POST or None)
    title = "Yangi bayram"
    if request.method == "POST":
        if form.is_valid():
            holiday = form.save(commit=False)
            holiday.created_by = request.user
            holiday.save()
            AuditLog.record(
                request.user, AuditLog.Action.CREATE, "Bayram", holiday.pk,
                f"{holiday.date} — {holiday.name}"
                + (" (dam)" if holiday.rest else " (ish kuni)"),
            )
            messages.success(request, f"“{holiday.name}” qo'shildi.")
            return form_success(
                request, f"{reverse('holiday_list')}?yil={holiday.date.year}"
            )
        return form_response(request, form, title, invalid=True)
    return form_response(request, form, title)


@role_required(User.Role.ADMIN, User.Role.MANAGER)
def holiday_edit(request, pk):
    holiday = get_object_or_404(Holiday, pk=pk)
    form = HolidayForm(request.POST or None, instance=holiday)
    title = "Bayramni tahrirlash"
    if request.method == "POST":
        if form.is_valid():
            form.save()
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "Bayram", holiday.pk,
                f"{holiday.date} — {holiday.name}"
                + (" (dam)" if holiday.rest else " (ish kuni)"),
            )
            messages.success(request, "Bayram yangilandi.")
            return form_success(
                request, f"{reverse('holiday_list')}?yil={holiday.date.year}"
            )
        return form_response(request, form, title, invalid=True)
    return form_response(request, form, title)


@role_required(User.Role.ADMIN, User.Role.MANAGER)
def holiday_delete(request, pk):
    holiday = get_object_or_404(Holiday, pk=pk)
    if request.method == "POST":
        year, name = holiday.date.year, holiday.name
        holiday.delete()
        AuditLog.record(
            request.user, AuditLog.Action.DELETE, "Bayram", pk, f"{name} o'chirildi"
        )
        messages.success(request, f"“{name}” o'chirildi.")
        return form_success(request, f"{reverse('holiday_list')}?yil={year}")
    return render_confirm(
        request,
        "Bayramni o'chirish",
        f"{holiday.date:%d.%m.%Y} — {holiday.name}. O'chirilsa, o'sha kun "
        "oddiy kunga aylanadi va oylik qayta hisoblanadi.",
        "Ha, o'chirish",
        confirm_class="btn-danger",
    )


# --- Davomad (attendance) -------------------------------------------------------
#
# The sheet the whole payroll is computed from. Everybody is on a monthly salary
# counted by the day, so a cell is a mark rather than a measurement: was this person
# here or not.
#
# Present is the DEFAULT. What gets written down is the exception — a day somebody was
# away, or a Sunday somebody came in on — so a normal month is an empty sheet and the
# rows that exist are exactly the ones that move a wage.

# Column headings, Monday first — `date.weekday()` counts from Monday.
UZ_WEEKDAY_SHORT = ["Du", "Se", "Ch", "Pa", "Ju", "Sh", "Ya"]

# What one cell of the sheet can say: the worker was here, or was not. A day off has
# its own word for "was not" — there was nothing to miss.
CELL_PRESENT = "keldi"      # worked — the normal case on a working day
CELL_ABSENT = "kelmadi"     # working day, not worked — comes off the wage
CELL_OFF = "dam"            # a day off, rested — costs nothing

# What a click turns a cell into, per kind of day. A working day is either worked or
# missed; a day off is either rested or worked, and then it goes on top of the wage.
# A rest day cannot be "absent": there was nothing to miss.
WORKING_CYCLE = [CELL_PRESENT, CELL_ABSENT]
REST_CYCLE = [CELL_OFF, CELL_PRESENT]


# How many days back the sheet stays open. A day closes itself once it is over —
# "kun oxirida saqlanadi" — because the sheet is 31 columns wide and is read by
# dragging sideways, and a mouse that brushes a cell on the way past would rewrite a
# wage nobody was looking at. Older days are read-only until a cell is deliberately
# opened.
#
# Yesterday stays open with today, and that is not slack: the sheet is usually marked
# up the next morning, once it is known who actually came in. Closing at midnight
# would mean unlocking a cell for every one of yesterday's marks, every morning.
OPEN_DAYS = 1


def _open_from(today=None):
    """The oldest day the sheet will accept an ordinary edit for."""
    return (today or timezone.localdate()) - timedelta(days=OPEN_DAYS)


def _apply_attendance(employee, day, state, note, user, rest, unpaid, row):
    """Write ONE day of the sheet, and decide whether that day needs a row at all.

    The only place that decision is made. Both doors into a day use it — the davomad
    sheet posting thirty-one columns at once, and the day card on a worker's calendar
    posting a single one — so the two cannot disagree about what happened. Two
    screens each with their own rule would be two answers to the same day.

    A row exists only where the day DIFFERS from what the sheet would otherwise
    assume: a working day not worked, a day off worked, or leave somebody cancelled
    and came in for. A day that goes back to normal loses its row rather than keeping
    one that says "as expected" — and the note goes with it, because there is no
    longer an exception to explain.

    `note` of None leaves any existing note alone; an empty string clears it.
    Returns "marked", "cleared" or "" — what the caller should count."""
    present = state == CELL_PRESENT
    if present == employee.assumed_present(day, rest, unpaid):
        if row is not None:
            row.delete()
            return "cleared"
        return ""
    if row is None:
        Attendance.objects.create(
            employee=employee, date=day, present=present,
            note=note or "", created_by=user,
        )
        return "marked"
    renoted = note is not None and row.note != note
    if row.present == present and not renoted:
        return ""
    row.present = present
    fields = ["present", "updated_at"]
    if renoted:
        row.note = note
        fields.append("note")
    row.save(update_fields=fields)
    return "marked"


def _cell_state(row, is_rest_day, assumed=True):
    """What the sheet draws in a cell, given its attendance row (or none).

    No row means the day behaved as assumed — and what is assumed depends on the
    calendar and on any leave booked in advance: a rest day was rested, a day of
    unpaid leave was not worked, everything else was worked."""
    present = row.present if row is not None else (assumed and not is_rest_day)
    if present:
        return CELL_PRESENT
    return CELL_OFF if is_rest_day else CELL_ABSENT


def _month_days(year, month):
    total = calendar.monthrange(year, month)[1]
    return [date(year, month, day) for day in range(1, total + 1)]


def _sheet_holidays(days):
    """(closed dates, date -> Holiday) for the days the sheet is showing."""
    rows = list(Holiday.objects.filter(date__gte=days[0], date__lte=days[-1]))
    return {row.date for row in rows if row.rest}, {row.date: row for row in rows}


def _rest_for(employee, year, month, closed):
    """(rest dates, unpaid leave dates, booked leave dates) for the sheet's month.

    The third set is every day booked off in advance, paid or not: the sheet draws an
    agreed day off differently from a day somebody simply failed to turn up for."""
    rest, unpaid = employee.rest_state_in(year, month, closed)
    booked = set().union(*employee.leave_in(year, month))
    return rest, unpaid, booked


def _save_attendance(request, employees, days):
    """Write the posted grid back.

    Only exceptions are stored, so most of the work here is DELETING: a working day
    that has gone back to normal, or a day off nobody came in on, loses its row rather
    than keeping one that says "as expected". Storing the normal case would double the
    table for no reader.

    Which days are rest days is the calendar plus the worker's own paid leave: Sunday
    and a closed holiday rest everybody, a day of paid leave rests one person. So the
    same column can be a day off in one row of the sheet and a working day in the
    next.

    A day that is over is CLOSED: an ordinary post cannot move it, no matter what the
    cell says. Only a cell the user deliberately opened (`o-<worker>-<day>`) is
    accepted, so a stray click while dragging the sheet sideways changes nothing —
    which is the whole reason the lock exists.

    A note is exempt. Typing into a text box is not something a mouse does on its way
    past, and a note moves no money, so an explanation can still be written against a
    closed day.

    Cells are keyed by the FULL DATE, not the day number, so a form posted against one
    month can never land its marks on the same day numbers of another.

    Future days are ignored outright. A wage is earned by turning up, and marking
    somebody absent next Thursday is not a fact about anything yet."""
    today = timezone.localdate()
    open_from = _open_from(today)
    closed, _ = _sheet_holidays(days)
    window = {"date__gte": days[0], "date__lte": days[-1]}
    existing = {
        (row.employee_id, row.date): row
        for row in Attendance.objects.filter(employee__in=employees, **window)
    }
    marked = cleared = 0
    for employee in employees:
        rest, unpaid, _booked = _rest_for(
            employee, days[0].year, days[0].month, closed
        )
        for day in days:
            if day > today:
                continue
            key = day.isoformat()
            is_rest_day = day in rest
            cycle = REST_CYCLE if is_rest_day else WORKING_CYCLE
            state = request.POST.get(f"d-{employee.pk}-{key}", "")
            row = existing.get((employee.pk, day))
            # The note travels with the day rather than with a row id, because the row
            # may not exist yet when the note is typed — and when the day goes back to
            # normal the row is deleted and the note goes with it, which is right: a
            # note explains an exception, and there is no longer one.
            #
            # A field that did not arrive is None and leaves the note alone; an empty
            # one that DID arrive is somebody clearing it.
            posted = request.POST.get(f"n-{employee.pk}-{key}")
            note = None if posted is None else posted.strip()[:255]

            if day < open_from and request.POST.get(f"o-{employee.pk}-{key}") != "1":
                # Closed day: the mark is untouchable, the explanation is not.
                if row is not None and note is not None and row.note != note:
                    row.note = note
                    row.save(update_fields=["note", "updated_at"])
                    marked += 1
                continue

            # A cell this day could not have produced — missing, or junk — LEAVES THE
            # DAY EXACTLY AS IT WAS. Falling back to "normal" instead would let a form
            # that arrived half-written quietly erase every absence already recorded,
            # and the sheet would look like a month nobody missed a day of.
            if state not in cycle:
                continue
            done = _apply_attendance(
                employee, day, state, note, request.user, rest, unpaid, row
            )
            marked += done == "marked"
            cleared += done == "cleared"
    return marked, cleared


# What a day is worth in the export, per cell state. Numbers rather than ticks: the
# sheet is opened in Excel to be checked, and a row of numbers adds up to the days the
# wage was actually built from. A rest day is left blank — it contributed nothing and
# a 0 there would read as "did not turn up".
CELL_UNITS = {
    CELL_PRESENT: 1,
    CELL_ABSENT: 0,
    CELL_OFF: "",
}

CELL_LABELS = {
    CELL_PRESENT: "keldi",
    CELL_ABSENT: "kelmadi",
    CELL_OFF: "dam",
}


def _to_first_sheet(request):
    """Send a request for a month before the sheet was switched on to its first month.

    Those months were paid as the flat salary, so there is no sheet to show for them
    and nothing a mark there could move — which is also why a POST is turned away
    here without being read."""
    return redirect(_segment_url(request, oy=f"{davomad_start():%Y-%m}"))


@role_required(User.Role.ADMIN, User.Role.MANAGER)
def attendance_excel(request):
    """The davomad sheet as .xlsx — the same month, search and switch as the page.

    Four tabs, because the sheet answers four different questions and mixing them
    makes each one harder to read: the grid it was marked up on, the wages that came
    out of it, the notes explaining the exceptions, and the holidays the month was
    measured against.

    Cells carry the DAYS a wage was built from rather than ticks, so a row adds up to
    the figure on the Oylik tab and can be checked with a calculator."""
    year, month = _payroll_month(request)
    if not on_davomad(year, month):
        return _to_first_sheet(request)
    days = _month_days(year, month)
    employees = _sheet_employees(request, year, month)[0]
    today = timezone.localdate()
    holidays, named = _sheet_holidays(days)
    marks = {
        (row.employee_id, row.date): row
        for row in Attendance.objects.filter(
            employee__in=employees, date__gte=days[0], date__lte=days[-1]
        )
    }

    def heading(day):
        mark = UZ_WEEKDAY_SHORT[day.weekday()]
        if day in named:
            mark = "Bayram" if day in holidays else f"{mark}*"
        return f"{day.day} {mark}"

    grid_headers = (
        ["Xodim"]
        + [heading(day) for day in days]
        + ["Jami kun", "Kelmagan", "Dam kunida ishlagan"]
    )
    grid_rows, wage_rows, note_rows = [], [], []
    for employee in employees:
        rest = employee.rest_dates_in(year, month, holidays)
        cells = []
        for day in days:
            if day > today:
                cells.append("")
                continue
            row = marks.get((employee.pk, day))
            state = _cell_state(row, day in rest)
            cells.append(CELL_UNITS[state])
            if row is not None:
                note_rows.append([
                    day.isoformat(), employee.name, CELL_LABELS[state],
                    named[day].name if day in named else "",
                    row.note,
                ])
        worked, rest_worked = employee.days_in(year, month, holidays)
        grid_rows.append(
            [employee.name]
            + cells
            + [
                worked + rest_worked,
                len(employee.countable_days(year, month, holidays)) - worked,
                rest_worked,
            ]
        )
        wage_rows.append([
            employee.name,
            float(employee.salary_for(year, month)),
            employee.working_days_in(year, month, holidays),
            float(employee.daily_rate_in(year, month, holidays)),
            worked + rest_worked,
            float(employee.accrued_in(year, month, holidays)),
            float(employee.paid_in(year, month)),
        ])

    money = "#,##0"
    return _xlsx_book_response(
        f"davomad-{year:04d}-{month:02d}.xlsx",
        [
            ("Davomad", grid_headers, grid_rows, None),
            (
                "Oylik",
                [
                    "Xodim", "Oyligi", "Bo'luvchi (kun)", "Kuniga", "Hisoblangan kun",
                    "Hisoblangan", "Shu oy berilgan",
                ],
                wage_rows,
                {2: money, 4: money, 6: money, 7: money},
            ),
            (
                "Izohlar",
                ["Sana", "Xodim", "Holat", "Bayram", "Izoh"],
                sorted(note_rows),
                None,
            ),
            (
                "Bayramlar",
                ["Sana", "Nomi", "Dam beriladi", "Izoh"],
                [
                    [
                        row.date.isoformat(), row.name,
                        "ha" if row.rest else "yo'q", row.note,
                    ]
                    for row in sorted(named.values(), key=lambda r: r.date)
                ],
                None,
            ),
        ],
    )


def _sheet_employees(request, year, month):
    """Who the davomad sheet lists for that month: the same search and switch as
    Xodimlar, minus anybody whose account is not open in it.

    The sheet exists to move a wage. Somebody who left in March, or whose account
    opens next month, has no wage in this one — a row for them would be thirty cells
    that change nothing."""
    employees, filters = _payroll_employees(request)
    return [e for e in employees if e.accrues_in(year, month)], filters


@role_required(User.Role.ADMIN, User.Role.MANAGER)
def attendance_grid(request):
    """Davomad: one row per worker, one column per day, a mark for each day worked.

    A mark rather than a number of hours: wages are counted by the day, so a day is a
    day whether somebody left early or stayed late, and a figure here would be one
    nothing reads. A cell says one thing: came, or did not.

    The whole month posts as one form. There is no per-cell save: the sheet is filled
    in from a paper list in one sitting, and 300 separate requests would be 300 chances
    to lose half of it."""
    year, month = _payroll_month(request)
    if not on_davomad(year, month):
        return _to_first_sheet(request)
    days = _month_days(year, month)
    # The same people the Xodimlar page is showing, narrowed by the same search and
    # the same switch — two HR screens listing different staff would be two answers
    # to one question. A POST only ever writes the rows on screen, which is why the
    # filter is applied before saving as well as before drawing.
    employees, filters = _sheet_employees(request, year, month)

    if request.method == "POST":
        if not employees:
            raise Http404
        marked, cleared = _save_attendance(request, employees, days)
        if marked or cleared:
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "Davomad", None,
                f"{uz_month(year, month)}: {marked} ta belgi qo'yildi, "
                f"{cleared} ta olib tashlandi",
            )
            messages.success(
                request,
                f"Davomad saqlandi — {marked} ta o'zgarish yozildi"
                + (f", {cleared} ta odatdagiga qaytdi." if cleared else "."),
            )
        else:
            messages.info(request, "O'zgarish yo'q.")
        # Back to the sheet exactly as it was being read — the search and the switch
        # ride along, or saving would silently widen the page back out.
        return redirect(
            _segment_url(request, oy=f"{year:04d}-{month:02d}", **filters)
        )

    today = timezone.localdate()
    open_from = _open_from(today)
    # One lookup for the whole sheet: the closed days every row is measured against.
    closed, named = _sheet_holidays(days)
    marks = {
        (row.employee_id, row.date): row
        for row in Attendance.objects.filter(
            employee__in=employees, date__gte=days[0], date__lte=days[-1]
        )
    }
    columns = [{
        "day": day.day,
        "key": day.isoformat(),
        "label": UZ_WEEKDAY_SHORT[day.weekday()],
        "is_sunday": day.weekday() == SUNDAY,
        "is_future": day > today,
        "is_today": day == today,
        "month_label": uz_month(day.year, day.month),
        # A holiday is called out whether or not the firm closed for it: an open one
        # explains why the sheet looks unusual without pretending it moved a wage.
        "holiday": named.get(day),
        "is_closed": day in closed,
    } for day in days]

    rows = []
    exceptions = []
    for employee in employees:
        rest, unpaid, booked = _rest_for(employee, year, month, closed)
        cells = []
        for day in days:
            is_rest_day = day in rest
            assumed = employee.assumed_present(day, rest, unpaid)
            row = marks.get((employee.pk, day))
            state = _cell_state(row, is_rest_day, assumed)
            default = _cell_state(None, is_rest_day, assumed)
            cells.append({
                "day": day.day,
                # The cell's name in the form: the full date, never the day number.
                "key": day.isoformat(),
                "is_sunday": day.weekday() == SUNDAY,
                "is_rest_day": is_rest_day,
                # Booked off in advance. Drawn differently from a day somebody simply
                # failed to turn up for: one was agreed, the other was not.
                "is_leave": day in booked,
                "is_holiday": day in named,
                "is_future": day > today,
                # A day that is over. Drawn, but not clickable until it is opened on
                # purpose — the sheet is dragged sideways to be read, and a mouse that
                # brushes a cell must not rewrite a wage.
                "is_locked": day < open_from,
                "state": state,
                "note": row.note if row else "",
                # The order this particular cell cycles in, handed to the page so the
                # click behaviour is decided here rather than guessed at in JS.
                "cycle": ",".join(REST_CYCLE if is_rest_day else WORKING_CYCLE),
                # Worth pointing out on the sheet: a day missed, or a day off worked.
                # Everything else is the month behaving normally.
                "is_exception": state != default,
            })
            if row is not None:
                # The rows that already exist are exactly the ones worth explaining,
                # so the note list is built from them rather than from every cell.
                exceptions.append({
                    "employee": employee,
                    "day": day,
                    "state": state,
                    "note": row.note,
                    "field": f"n-{employee.pk}-{day.isoformat()}",
                    "holiday": named.get(day),
                })
        worked, rest_worked = employee.days_in(year, month, closed)
        rows.append({
            "employee": employee,
            "cells": cells,
            "sunday_days": rest_worked,
            "total_days": worked + rest_worked,
            "missed_days": len(employee.countable_days(year, month, closed)) - worked,
            # The wage in force THAT month — a raise agreed since must not re-price
            # the days of a month it was not in force for.
            "salary": employee.salary_for(year, month),
            "daily_rate": employee.daily_rate_in(year, month, closed),
            "working_days": employee.working_days_in(year, month, closed),
            "earned": employee.accrued_in(year, month, closed),
        })

    prev_year, prev_month = _month_shift(year, month, -1)
    next_year, next_month = _month_shift(year, month, 1)
    # The month's own working days, before anybody's leave: what the footer says the
    # salary is spread over, and how many of those days are already behind us.
    month_rest = rest_dates_in_month(year, month, closed)
    return render(request, "crm/attendance.html", {
        "columns": columns,
        "rows": rows,
        # What the sheet tells the user is still open, in their own words.
        "open_from": open_from,
        "open_days": OPEN_DAYS,
        "exceptions": sorted(exceptions, key=lambda r: (r["day"], r["employee"].name)),
        "holidays": [named[d] for d in sorted(named)],
        "q": filters["q"],
        "holat": filters["holat"],
        # The toolbar row. The sister page carries this month across so the two stay
        # in step, and it sits last — right beside the month control it hands over.
        "toolbar_links": [
            {
                "url": _sibling_url(
                    request, "attendance_excel", oy=f"{year:04d}-{month:02d}"
                ),
                "label": "Excel'ga chiqarish",
            },
            {
                "url": f"{reverse('holiday_list')}?yil={year:04d}",
                "label": "Bayramlar",
            },
            {
                "url": f"{reverse('employee_list')}?oy={year:04d}-{month:02d}",
                "label": "Oylik hisobi →",
            },
        ],
        "workdays": len(days) - len(month_rest),
        "elapsed_workdays": sum(
            1 for day in days if day <= today and day not in month_rest
        ),
        "total_earned": sum((r["earned"] for r in rows), Decimal("0")),
        "month_value": f"{year:04d}-{month:02d}",
        "month_label": uz_month(year, month),
        "month_options": _month_options(year, month, today, first=davomad_start()),
        # No way back from the sheet's first month — there is no sheet before it.
        "prev_month": (
            f"{prev_year:04d}-{prev_month:02d}"
            if on_davomad(prev_year, prev_month) else ""
        ),
        "next_month": f"{next_year:04d}-{next_month:02d}",
        "is_current_month": (year, month) == (today.year, today.month),
    })


def _remit_summary(remit):
    verb = "ishlab chiqarishdan qaytarib oldi" if remit.is_refund else "topshirdi"
    return (
        f"Sotuvchi {remit.seller} {verb} "
        f"({remit.get_method_display()}) — {remit.abs_amount:,.0f} so'm"
    )


# The three questions shown above the Saqlash button on a handover — in its own file
# so the modal and the full page carry the same warning.
CHECKS = "crm/_remittance_checks.html"


def remittance_create(request):
    """Record cash a seller hands back to production. A seller may only file their
    own; admins/managers may file on behalf of any seller (and can preselect one via
    ?seller= from the per-seller control table)."""
    initial = {}
    seller_pk = request.GET.get("seller", "")
    if request.method == "GET" and request.user.can_see_all_records and seller_pk.isdigit():
        initial["seller"] = seller_pk
    if request.method == "GET":
        # The kassa's left-behind notice opens the form with the sum already filled in
        # — see `_left_behind_notices`. Only a prefill: the form still checks whatever
        # is finally submitted.
        amount = _parse_amount(request.GET.get("amount"))
        if amount and amount > 0:
            initial["amount"] = amount
    form = ProductionRemittanceForm(request.POST or None, user=request.user, initial=initial)
    title = "Ishlab chiqarishga topshirish"
    if request.method == "POST":
        if form.is_valid():
            remit = form.save(commit=False)
            # A seller cannot spoof the seller field (it's disabled, so absent from
            # POST) — pin it to themselves.
            if not request.user.can_see_all_records:
                remit.seller = request.user
            remit.created_by = request.user
            remit.save()
            AuditLog.record(
                request.user, AuditLog.Action.CREATE, "Topshiruv", remit.pk,
                _remit_summary(remit),
            )
            messages.success(request, f"Topshirildi: {remit.amount:,.0f} so'm.")
            return form_success(request, reverse("kassa"))
        return form_response(
            request, form, title, invalid=True,
            modal_template="crm/_remittance_modal.html", checks_template=CHECKS,
        )
    return form_response(
        request, form, title,
        modal_template="crm/_remittance_modal.html", checks_template=CHECKS,
    )


def remittance_refund_create(request):
    """Record cash production hands BACK to a seller — a handover in reverse. Same
    permissions as filing one: a seller may only file their own, admins/managers may
    file for anyone (?seller= preselects from the per-seller control table).

    Stored as a negative handover, so the seller's till and their production debt both
    climb back by the amount returned."""
    initial = {}
    seller_pk = request.GET.get("seller", "")
    if request.method == "GET" and request.user.can_see_all_records and seller_pk.isdigit():
        initial["seller"] = seller_pk
    form = ProductionRefundForm(request.POST or None, user=request.user, initial=initial)
    title = "Ishlab chiqarishdan qaytarish"
    if request.method == "POST":
        if form.is_valid():
            remit = form.save(commit=False)
            # A seller cannot spoof the seller field (it's disabled, so absent from
            # POST) — pin it to themselves.
            if not request.user.can_see_all_records:
                remit.seller = request.user
            remit.created_by = request.user
            remit.save()
            AuditLog.record(
                request.user, AuditLog.Action.CREATE, "Topshiruv", remit.pk,
                _remit_summary(remit),
            )
            messages.success(request, f"Qaytarildi: {remit.abs_amount:,.0f} so'm.")
            return form_success(request, reverse("kassa"))
        return form_response(request, form, title, invalid=True, modal_template="crm/_refund_modal.html")
    return form_response(request, form, title, modal_template="crm/_refund_modal.html")


def remittance_edit(request, pk):
    """Fix a mistaken handover — or a mistaken return, which is the same row with a
    negative amount and so gets the return form. Admins/managers may edit any; a
    seller may edit only their own."""
    qs = ProductionRemittance.objects.all() if request.user.can_see_all_records \
        else ProductionRemittance.objects.filter(seller=request.user)
    remit = get_object_or_404(qs, pk=pk)
    refund = remit.is_refund
    title = "Qaytarishni tahrirlash" if refund else "Topshiruvni tahrirlash"
    modal = "crm/_refund_modal.html" if refund else "crm/_remittance_modal.html"
    form_class = ProductionRefundForm if refund else ProductionRemittanceForm
    form = form_class(request.POST or None, instance=remit, user=request.user)
    if request.method == "POST":
        if form.is_valid():
            remit = form.save(commit=False)
            if not request.user.can_see_all_records:
                remit.seller = request.user
            remit.save()
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "Topshiruv", remit.pk,
                _remit_summary(remit),
            )
            messages.success(
                request, "Qaytarish yangilandi." if refund else "Topshiruv yangilandi."
            )
            return form_success(request, reverse("kassa"))
        return form_response(
            request, form, title, invalid=True, modal_template=modal,
            checks_template=None if refund else CHECKS,
        )
    return form_response(
        request, form, title, modal_template=modal,
        checks_template=None if refund else CHECKS,
    )


def remittance_delete(request, pk):
    """Remove a mistaken handover (or return). Admins/managers may erase any; a seller
    may erase only their own."""
    qs = ProductionRemittance.objects.select_related("seller", "created_by")
    if not request.user.can_see_all_records:
        qs = qs.filter(seller=request.user)
    remit = get_object_or_404(qs, pk=pk)
    noun = "qaytarish" if remit.is_refund else "topshiruv"
    if request.method == "POST":
        summary = _remit_summary(remit)
        remit.delete()
        AuditLog.record(request.user, AuditLog.Action.DELETE, "Topshiruv", pk, summary)
        messages.success(request, f"{noun.capitalize()} o'chirildi.")
        return form_reload(request, reverse("kassa"))
    return render_confirm(
        request,
        f"{noun.capitalize()}ni o'chirish",
        f"{remit.abs_amount:,.0f} so'm {noun} o'chiriladi. Davom etasizmi?",
        "Ha, o'chirish",
        confirm_class="btn-danger",
    )


def _profit_summary(payout):
    return (
        f"Sotuvchi {payout.seller} foyda topshirdi "
        f"({payout.get_method_display()}) — {payout.amount:,.0f} so'm"
    )


def profit_payout_create(request):
    """Record realized profit a seller hands up to the boss. A seller may file only
    their own; admins/managers may file for any seller (and can preselect one via
    ?seller= from the per-seller control table)."""
    initial = {}
    seller_pk = request.GET.get("seller", "")
    if request.method == "GET" and request.user.can_see_all_records and seller_pk.isdigit():
        initial["seller"] = seller_pk
    form = ProfitPayoutForm(request.POST or None, user=request.user, initial=initial)
    title = "Foyda topshirish"
    if request.method == "POST":
        if form.is_valid():
            payout = form.save(commit=False)
            if not request.user.can_see_all_records:
                payout.seller = request.user
            payout.created_by = request.user
            payout.save()
            AuditLog.record(
                request.user, AuditLog.Action.CREATE, "Foyda", payout.pk,
                _profit_summary(payout),
            )
            messages.success(request, f"Foyda topshirildi: {payout.amount:,.0f} so'm.")
            return form_success(request, reverse("kassa"))
        return form_response(request, form, title, invalid=True, modal_template="crm/_profit_payout_modal.html")
    return form_response(request, form, title, modal_template="crm/_profit_payout_modal.html")


def profit_payout_edit(request, pk):
    """Fix a mistaken profit handover. Admins/managers may edit any; a seller may edit
    only their own."""
    qs = ProfitPayout.objects.all() if request.user.can_see_all_records \
        else ProfitPayout.objects.filter(seller=request.user)
    payout = get_object_or_404(qs, pk=pk)
    title = "Foyda topshiruvini tahrirlash"
    form = ProfitPayoutForm(request.POST or None, instance=payout, user=request.user)
    if request.method == "POST":
        if form.is_valid():
            payout = form.save(commit=False)
            if not request.user.can_see_all_records:
                payout.seller = request.user
            payout.save()
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "Foyda", payout.pk,
                _profit_summary(payout),
            )
            messages.success(request, "Foyda topshiruvi yangilandi.")
            return form_success(request, reverse("kassa"))
        return form_response(request, form, title, invalid=True, modal_template="crm/_profit_payout_modal.html")
    return form_response(request, form, title, modal_template="crm/_profit_payout_modal.html")


def profit_payout_delete(request, pk):
    """Remove a mistaken profit handover. Admins/managers may erase any; a seller may
    erase only their own."""
    qs = ProfitPayout.objects.select_related("seller", "created_by")
    if not request.user.can_see_all_records:
        qs = qs.filter(seller=request.user)
    payout = get_object_or_404(qs, pk=pk)
    if request.method == "POST":
        summary = _profit_summary(payout)
        payout.delete()
        AuditLog.record(request.user, AuditLog.Action.DELETE, "Foyda", pk, summary)
        messages.success(request, "Foyda topshiruvi o'chirildi.")
        return form_reload(request, reverse("kassa"))
    return render_confirm(
        request,
        "Foyda topshiruvini o'chirish",
        f"{payout.amount:,.0f} so'm foyda topshiruvi o'chiriladi. Davom etasizmi?",
        "Ha, o'chirish",
        confirm_class="btn-danger",
    )


def _receipt_summary(receipt):
    lines = list(receipt.items.select_related("product"))
    total = sum((it.quantity_kg for it in lines), Decimal("0"))
    return f"Sotuvchi {receipt.seller}: {len(lines)} ta mahsulot, {_kg(total)} kg"


def _pending_zakaz_for_receipt(receipt):
    """Pending zakaz lines the receipt's stock could fulfil: the seller's own
    unfulfilled sale lines for any product on the receipt."""
    product_ids = list(receipt.items.values_list("product_id", flat=True))
    return (
        SaleItem.objects.filter(
            sale__sales_rep=receipt.seller,
            product_id__in=product_ids,
            fulfilled_at__isnull=True,
        )
        .select_related("sale", "sale__client", "product")
        .order_by("sale__date")
    )


def _auto_bind_receipt(receipt):
    """Automatically fulfil the seller's oldest pending zakaz for each received
    product, up to the quantity received. Strict FIFO and whole-order: the oldest
    unfilled order that the remaining stock can't cover stops that product's binding
    (it waits for more stock). Returns the number of orders bound."""
    bound = 0
    for ri in receipt.items.select_related("product"):
        remaining = ri.quantity_kg
        pending = (
            SaleItem.objects.filter(
                sale__sales_rep=receipt.seller,
                product=ri.product,
                fulfilled_at__isnull=True,
            )
            .select_related("sale")
            .order_by("sale__date", "pk")
        )
        for item in pending:
            need = item.weight_kg - item.fulfilled_kg
            if need <= 0:
                continue
            fill = min(need, remaining)
            item.fulfilled_kg += fill
            fields = ["fulfilled_kg"]
            if item.fulfilled_kg >= item.weight_kg:  # this order is now complete
                item.fulfilled_at = receipt.date
                item.fulfilled_by_receipt = receipt
                fields += ["fulfilled_at", "fulfilled_by_receipt"]
            item.save(update_fields=fields)
            remaining -= fill
            bound += 1
            if remaining <= 0:
                break
    return bound


def _render_receipt_form(request, form, formset, title, invalid=False):
    context = {"form": form, "formset": formset, "title": title}
    if is_ajax(request):
        return render(request, "crm/_receipt_modal.html", context, status=422 if invalid else 200)
    return render(request, "crm/receipt_form.html", context)


def receipt_create(request):
    """Log goods a seller received from production into their ombor. A seller files
    only their own; admins/managers may file for any seller (preselect via ?seller=)."""
    initial = {}
    seller_pk = request.GET.get("seller", "")
    if request.method == "GET" and request.user.can_see_all_records and seller_pk.isdigit():
        initial["seller"] = seller_pk
    form = ProductionReceiptForm(request.POST or None, user=request.user, initial=initial)
    formset = ProductionReceiptItemFormSet(
        request.POST or None, instance=ProductionReceipt(), prefix="items"
    )
    title = "Ishlab chiqarishdan qabul"
    if request.method == "POST":
        if form.is_valid() and formset.is_valid():
            receipt = form.save(commit=False)
            if not request.user.can_see_all_records:
                receipt.seller = request.user
            receipt.created_by = request.user
            receipt.save()
            formset.instance = receipt
            formset.save()
            AuditLog.record(
                request.user, AuditLog.Action.CREATE, "Qabul", receipt.pk,
                _receipt_summary(receipt),
            )
            messages.success(request, "Qabul qilingan tovarlar qo'shildi.")
            # Automatically assign the arriving stock to waiting zakaz orders.
            bound = _auto_bind_receipt(receipt)
            if bound:
                AuditLog.record(
                    request.user, AuditLog.Action.UPDATE, "Zakaz", receipt.pk,
                    f"{bound} ta zakaz avtomatik biriktirildi",
                )
                messages.success(request, f"{bound} ta zakaz mijozga avtomatik biriktirildi.")
            return form_success(request, reverse("ombor"))
        return _render_receipt_form(request, form, formset, title, invalid=True)
    return _render_receipt_form(request, form, formset, title)


def receipt_bind(request, pk):
    """Bind a receipt's arriving stock to pending zakaz orders for the same
    products, marking those orders fulfilled (ready to hand over)."""
    qs = ProductionReceipt.objects.all() if request.user.can_see_all_records \
        else ProductionReceipt.objects.filter(seller=request.user)
    receipt = get_object_or_404(qs, pk=pk)
    pending = _pending_zakaz_for_receipt(receipt)
    if request.method == "POST":
        ids = request.POST.getlist("bind")
        n = pending.filter(pk__in=ids).update(
            fulfilled_at=receipt.date, fulfilled_by_receipt=receipt
        )
        if n:
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "Zakaz", receipt.pk,
                f"{n} ta zakaz mijozga biriktirildi",
            )
            messages.success(request, f"{n} ta zakaz biriktirildi.")
        return redirect(reverse("ombor"))
    return render(request, "crm/receipt_bind.html", {"receipt": receipt, "pending": pending})


def receipt_edit(request, pk):
    """Fix a receipt. Admins/managers may edit any; a seller only their own."""
    qs = ProductionReceipt.objects.all() if request.user.can_see_all_records \
        else ProductionReceipt.objects.filter(seller=request.user)
    receipt = get_object_or_404(qs, pk=pk)
    form = ProductionReceiptForm(request.POST or None, instance=receipt, user=request.user)
    formset = ProductionReceiptItemFormSet(request.POST or None, instance=receipt, prefix="items")
    title = "Qabulni tahrirlash"
    if request.method == "POST":
        if form.is_valid() and formset.is_valid():
            receipt = form.save(commit=False)
            if not request.user.can_see_all_records:
                receipt.seller = request.user
            receipt.save()
            formset.save()
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "Qabul", receipt.pk,
                _receipt_summary(receipt),
            )
            messages.success(request, "Qabul yangilandi.")
            return form_reload(request, reverse("ombor"))
        return _render_receipt_form(request, form, formset, title, invalid=True)
    return _render_receipt_form(request, form, formset, title)


def receipt_delete(request, pk):
    """Remove a receipt. Admins/managers may erase any; a seller only their own."""
    qs = ProductionReceipt.objects.select_related("seller")
    if not request.user.can_see_all_records:
        qs = qs.filter(seller=request.user)
    receipt = get_object_or_404(qs, pk=pk)
    if request.method == "POST":
        summary = _receipt_summary(receipt)
        receipt.delete()
        AuditLog.record(request.user, AuditLog.Action.DELETE, "Qabul", pk, summary)
        messages.success(request, "Qabul o'chirildi.")
        return form_reload(request, reverse("ombor"))
    return render_confirm(
        request,
        "Qabulni o'chirish",
        "Bu qabul o'chiriladi va sotuvchi ombori shunga mos kamayadi. Davom etasizmi?",
        "Ha, o'chirish",
        confirm_class="btn-danger",
    )


# The ombor report opens on the whole current month, not on today like the other
# dated pages: it is read as a monthly sverka, and a single day's slice is usually
# empty. A whole month also lets the toolbar name the window ("Avgust").
OMBOR_DEFAULT_WINDOW = "month"


def _ombor_items(request, date_from, date_to):
    """Sale lines inside the window, scoped to the viewer and narrowed by the ombor
    filters (product search + seller). Shared by the page and its Excel export so
    the download always matches what is on screen.
    Returns (items, filters, reps, rep_obj)."""
    user = request.user
    filters = {"q": request.GET.get("q", "").strip(), "rep": request.GET.get("rep", "")}
    filters["dan"] = date_from.isoformat()
    filters["gacha"] = date_to.isoformat()

    items = SaleItem.objects.filter(sale__date__gte=date_from, sale__date__lte=date_to)
    if not user.can_see_all_records:
        items = items.filter(sale__sales_rep=user)

    reps = rep_obj = None
    if user.can_see_all_records:
        reps = User.objects.filter(is_active=True).order_by(
            "first_name", "last_name", "username"
        )
        if filters["rep"].isdigit():
            rep_obj = reps.filter(pk=filters["rep"]).first()
            if rep_obj:
                items = items.filter(sale__sales_rep=rep_obj)

    if filters["q"]:
        items = items.filter(
            Q(product__name__icontains=filters["q"]) | Q(product__sku__icontains=filters["q"])
        )
    return items, filters, reps, rep_obj


def _ombor_rows(items):
    """One row per product: kg sold, how many receipts it appeared on, and how much of
    it came back.

    Returns follow their sale line, not their own date — the rule `_sale_totals` uses —
    so the page's net total is the very figure the dashboard calls «Sotilgan». Without
    it the two pages disagreed by exactly the returned kg and neither said why."""
    rows = list(
        items.values("product", "product__name", "product__sku")
        .annotate(total_kg=Sum(ITEM_WEIGHT_KG), sales_count=Count("sale", distinct=True))
        .order_by("-total_kg")
    )
    returned = {
        r["product"]: r
        for r in Return.objects.filter(sale_item__in=items.values("pk"))
        .values("product")
        .annotate(kg=Sum(RETURN_WEIGHT_KG), amount=Sum(RETURN_AMOUNT), count=Count("pk"))
        .order_by()
    }
    zero = Decimal("0")
    for r in rows:
        back = returned.get(r["product"], {})
        r["returned_kg"] = back.get("kg") or zero
        r["returned_amount"] = back.get("amount") or zero
        r["returned_count"] = back.get("count", 0)
        r["net_kg"] = (r["total_kg"] or zero) - r["returned_kg"]
    return rows


def ombor_view(request):
    """Ombor = sold-goods report, one row per product with the total kg sold in the
    selected date window. A seller sees only their own sales; admins/managers see
    every seller's combined total (and can filter to one seller). Click a product to
    drill into who bought it. Mirrors the debts page's group-then-detail shape."""
    dates = _date_range_context(request, OMBOR_DEFAULT_WINDOW)
    date_from, date_to = dates["date_from"], dates["date_to"]

    items, filters, reps, rep_obj = _ombor_items(request, date_from, date_to)
    rows = _ombor_rows(items)
    total_kg = sum((r["total_kg"] or Decimal("0") for r in rows), Decimal("0"))
    returned_kg = sum((r["returned_kg"] for r in rows), Decimal("0"))

    active_filters = _filter_chips(request, [
        {"param": "rep", "label": "Sotuvchi", "value": str(rep_obj) if rep_obj else ""},
    ])
    # Carry the current window and filters into the download link, so the .xlsx is
    # exactly the table on screen (the month a sverka is being done for).
    query = request.GET.urlencode()

    return render(request, "crm/ombor.html", {
        "rows": rows,
        "total_kg": total_kg,
        "returned_kg": returned_kg,
        "returned_amount": sum((r["returned_amount"] for r in rows), Decimal("0")),
        "returned_count": sum(r["returned_count"] for r in rows),
        "net_kg": total_kg - returned_kg,
        "product_count": len(rows),
        "q": filters["q"],
        "filters": filters,
        "reps": reps,
        "rep_label": "Sotuvchi",
        "is_admin_view": request.user.can_see_all_records,
        "active_filters": active_filters,
        "filter_count": len(active_filters),
        "has_filters": bool(active_filters),
        "filter_url": reverse("ombor"),
        "catalog_url": reverse("product_list"),
        "export_url": reverse("ombor_export") + (f"?{query}" if query else ""),
        "search_placeholder": "Mahsulot nomi…",
        "show_daterange_picker": True,
        "keep_daterange": True,
        **dates,
    })


def ombor_export(request):
    """The sold-goods report as .xlsx — same window, search and seller filter as the
    page. This is the sheet a monthly production-vs-sold sverka is built from."""
    dates = _date_range_context(request, OMBOR_DEFAULT_WINDOW)
    items, _, _, _ = _ombor_items(request, dates["date_from"], dates["date_to"])
    rows = _ombor_rows(items)

    headers = [
        "Mahsulot", "SKU", "Sotuvlar soni", "Sotilgan (kg)", "Qaytgan (kg)", "Sof sotilgan (kg)",
    ]
    data = [
        [
            r["product__name"],
            r["product__sku"],
            r["sales_count"],
            float(r["total_kg"] or 0),
            float(r["returned_kg"]),
            float(r["net_kg"]),
        ]
        for r in rows
    ]
    return _xlsx_response(
        "ombor.xlsx", "Ombor", headers, data, {4: "0.000", 5: "0.000", 6: "0.000"}
    )


def _filter_ombor_items(request, items):
    """Narrow one product's sale lines by client / seller / date, so a particular chek
    can be found in a long history.

    Unlike the sales list there is NO default date window: this page IS the product's
    full history, so dates only bite once the user actually sets them. Returns
    (queryset, filters, has_filters)."""
    filters = {key: request.GET.get(key, "") for key in ("client", "rep", "dan", "gacha")}
    filters["q"] = request.GET.get("q", "").strip()
    can_scope_rep = request.user.can_see_all_records

    if filters["q"]:
        items = _client_search(items, filters["q"], "sale__client")
    if filters["client"].isdigit():
        items = items.filter(sale__client_id=filters["client"])
    if filters["rep"].isdigit() and can_scope_rep:
        items = items.filter(sale__sales_rep_id=filters["rep"])

    date_from = _parse_date(filters["dan"])
    date_to = _parse_date(filters["gacha"])
    if date_from and date_to and date_to < date_from:
        date_from, date_to = date_to, date_from
        filters["dan"], filters["gacha"] = date_from.isoformat(), date_to.isoformat()
    if date_from:
        items = items.filter(sale__date__gte=date_from)
    if date_to:
        items = items.filter(sale__date__lte=date_to)

    has_filters = bool(
        filters["q"]
        or filters["client"].isdigit()
        or (filters["rep"].isdigit() and can_scope_rep)
        or date_from
        or date_to
    )
    return items, filters, has_filters


def _ombor_product_items(request, product):
    """One product's sale lines for the current filters, newest first. Shared by the
    drill-down page and its Excel export, so the download matches the screen."""
    qs = SaleItem.objects.filter(product=product).select_related(
        "sale", "sale__client", "sale__sales_rep"
    )
    if not request.user.can_see_all_records:
        qs = qs.filter(sale__sales_rep=request.user)
    scoped = qs
    qs, filters, has_filters = _filter_ombor_items(request, qs)
    items = list(qs)
    items.sort(key=lambda it: (it.sale.date, it.sale.created_at), reverse=True)
    return items, scoped, filters, has_filters


def ombor_product(request, pk):
    """Drill-down for one product: every sale of it, newest first, filterable by
    client / seller / date so one chek can be tracked down. A seller sees only their
    own sales; an admin also gets a per-seller summary (which seller sold how much)
    above the transaction list."""
    product = get_object_or_404(Product, pk=pk)
    user = request.user
    items, scoped, filters, has_filters = _ombor_product_items(request, product)
    # Dropdown options come from this product's own history — offering clients who
    # never bought it would just be noise.
    clients = Client.objects.filter(sales__items__in=scoped).distinct().order_by("name")
    reps = (
        User.objects.filter(sales__items__in=scoped).distinct().order_by("first_name", "username")
        if user.can_see_all_records
        else None
    )
    # The KPI and the per-seller summary count every filtered line, not just the
    # page on screen — paging must not change what "jami sotilgan" means.
    total_kg = sum((it.weight_kg for it in items), Decimal("0"))

    by_seller = None
    if user.can_see_all_records:
        acc = {}
        for it in items:
            rep = it.sale.sales_rep
            row = acc.setdefault(rep.pk, {"seller": rep, "kg": Decimal("0"), "count": 0})
            row["kg"] += it.weight_kg
            row["count"] += 1
        by_seller = sorted(acc.values(), key=lambda r: r["kg"], reverse=True)

    chip_client = clients.filter(pk=filters["client"]).first() if filters["client"].isdigit() else None
    chip_rep = reps.filter(pk=filters["rep"]).first() if reps and filters["rep"].isdigit() else None
    active_filters = _filter_chips(request, [
        {"param": "client", "label": "Mijoz", "value": chip_client.name if chip_client else ""},
        {"param": "rep", "label": "Sotuvchi", "value": str(chip_rep) if chip_rep else ""},
        {"param": "dan", "label": "Sanadan", "value": filters["dan"]},
        {"param": "gacha", "label": "Sanagacha", "value": filters["gacha"]},
    ])
    export_qs = request.GET.urlencode()
    return render(request, "crm/ombor_product.html", {
        "product": product,
        "page": Paginator(items, 25).get_page(request.GET.get("page")),
        "total_count": len(items),
        "total_kg": total_kg,
        "by_seller": by_seller,
        "is_admin_view": user.can_see_all_records,
        "filters": filters,
        "has_filters": has_filters,
        "active_filters": active_filters,
        "filter_count": len(active_filters),
        "clients": clients,
        "reps": reps,
        "filter_url": reverse("ombor_product", args=[product.pk]),
        "export_url": reverse("ombor_product_export", args=[product.pk]) + (
            f"?{export_qs}" if export_qs else ""
        ),
    })


def ombor_product_export(request, pk):
    """Excel (.xlsx) of one product's sales — every filtered line, not just the page."""
    product = get_object_or_404(Product, pk=pk)
    items, _, _, _ = _ombor_product_items(request, product)
    headers = [
        "Sana", "Mijoz", "Sotuvchi", "Razmer / Mikron", "O'lchov",
        "Miqdori", "Miqdori (kg)", "Narxi (1 birlik)", "Umumiy narx",
    ]
    rows = [
        [
            it.sale.date.strftime("%d.%m.%Y"),
            it.sale.client.name,
            str(it.sale.sales_rep),
            it.variant_label,
            it.get_dimension_display(),
            float(it.weight),
            float(it.weight_kg),
            float(it.price),
            float(it.total_price),
        ]
        for it in items
    ]
    number_formats = {
        6: "0.000", 7: "0.000", 8: "#,##0.00", 9: "#,##0.00",
    }
    return _xlsx_response(
        f"mahsulot-{product.pk}-sotuvlar.xlsx", "Sotuvlar", headers, rows, number_formats
    )


def _client_debt_on(day, rep=None):
    """What clients owed at the close of `day`, before their advances come off it (see
    `_client_advance_on`). With `rep`, only that seller's receipts — the Qarzlar page's
    Sotuvchi filter.

    The Qarzlar page only knows today's balance; a month's report needs the one its
    last day closed on. So every receipt dated up to then is re-read with only the
    movements dated up to then: its goods, less what had come back, less what had been
    paid in, plus money already handed back. The same arithmetic as
    `SaleQuerySet.with_balance` — for today it is the same total — and overpaid
    receipts are left out, as `outstanding()` leaves them out."""
    zero = Decimal("0")
    sales = Sale.objects.filter(date__lte=day)
    if rep is not None:
        sales = sales.filter(sales_rep=rep)
    owed = {pk: opening or zero for pk, opening in sales.values_list("pk", "opening_amount")}

    def move(rows, expr, sign):
        rows = rows.filter(sale__date__lte=day)
        if rep is not None:
            rows = rows.filter(sale__sales_rep=rep)
        sums = (
            rows
            .order_by()
            .values_list("sale")
            .annotate(s=Sum(expr))
        )
        for pk, amount in sums:
            owed[pk] += sign * (amount or zero)

    move(SaleItem.objects.all(), REVENUE, 1)
    move(Return.objects.filter(date__lte=day), RETURN_AMOUNT, -1)
    move(Payment.objects.filter(date__lte=day, kind__in=PAYING_KINDS), PAYMENT_CREDIT, -1)
    move(Payment.objects.filter(date__lte=day, kind__in=SETTLEMENT_KINDS), "amount", 1)
    return sum((v for v in owed.values() if v > 0), zero)


def _client_advance_on(day, rep=None):
    """The credit clients held at the close of `day` — `client_advance_balance` read as
    of that day, across every client. The paper's «Кўчадаги остатка» is the debt less
    this (client's request, 31.10.2026): 1 800 owed with 200 prepaid is 1 600 on the
    street, whoever of the clients the 200 belongs to. Advance is seller-bound, so `rep`
    narrows it by who took the money, as `_advance_balance_map` does."""
    rows = Payment.objects.filter(date__lte=day)
    if rep is not None:
        rows = rows.filter(created_by=rep)
    agg = rows.aggregate(
        dep=Sum(PAYMENT_CREDIT, filter=Q(kind__in=ADVANCE_DEPOSIT_KINDS)),
        used=Sum(PAYMENT_CREDIT, filter=Q(kind__in=ADVANCE_SPENT_KINDS)),
    )
    return (agg["dep"] or Decimal("0")) - (agg["used"] or Decimal("0"))


# The paper's Расход lines, in its order (17.10.2026). A chiqim's free-text category is
# added into the line whose word it names first — «Ovqat (obed), СУВ» is Обед — and a
# category none of them names is Прочие, so a newly typed one needs no setting up.
# «Boshqa» is not a word of any line: ticked beside a real one («Boshqa, СУВ») it gives
# way to it, and alone it is Прочие anyway. Matched lower-cased, as parts of the name.
# Бензин is fuel alone — car and road costs (wash, parking, fare) are Прочие; water
# rides with lunch. The bank's cut is not a chiqim and keeps its own line («Перечис
# процент»).
REPORT_EXPENSE_GROUPS = (
    ("Бензин", ("benzin", "бензин")),
    ("Обед", ("obed", "ovqat", "обед", "овқат", "сув", "suv")),
    ("Прочие", (
        "мошина", "машина", "мойка", "стаянка", "стоянка", "с/т", "су/ст",
        "йулкира", "йўлкира", "yo'lkira",
    )),
    ("Клиент фойда", ("фойда", "foyda")),
)
REPORT_EXPENSE_OTHER = "Прочие"


def _report_expense_group(category):
    """The paper's Расход line a chiqim category is added into."""
    text = category.casefold()
    group, at = REPORT_EXPENSE_OTHER, len(text)
    for label, words in REPORT_EXPENSE_GROUPS:
        for word in words:
            i = text.find(word)
            if i != -1 and i < at:
                group, at = label, i
    return group


# The seller's name as the firm's paper form spells it, where that is not just the
# CRM name in Cyrillic letters (`_uz_cyrillic`). Keyed by username, case-insensitive.
REPORT_PRINT_NAMES = {"kamola": "КАМОЛА ТОШХУЖАЙЕВА"}

_UZ_DIGRAPHS = (
    ("o'", "ў"), ("g'", "ғ"), ("sh", "ш"), ("ch", "ч"),
    ("yo", "ё"), ("yu", "ю"), ("ya", "я"), ("ye", "е"),
)
_UZ_LETTERS = str.maketrans(
    "abcdefghijklmnopqrstuvwxyz'", "абсдефгҳижклмнопқрстуввхйзъ"
)


def _uz_cyrillic(text):
    """Uzbek Latin → Cyrillic capitals, for a name on the Cyrillic paper form:
    "Umida Ismaylova" → "УМИДА ИСМАЙЛОВА"."""
    words = []
    for word in re.sub("[\u02bb\u02bc\u2019\u2018`]", "'", text.lower()).split():
        if word.startswith("e"):
            word = "э" + word[1:]
        for latin, cyrillic in _UZ_DIGRAPHS:
            word = word.replace(latin, cyrillic)
        words.append(word.translate(_UZ_LETTERS))
    return " ".join(words).upper()


def _monthly_report(year, month, rep=None, employees=None):
    """One calendar month the way the firm closes it on paper: goods sold by product,
    what the month cost, what is left of the profit, and where the money stands with
    production, the clients and the workers.

    `rep` narrows it to one seller — their sales, their till's chiqims and bank fees,
    their production debt and their clients, the way Kassa's Sotuvchi filter does.
    `employees` is whose wages the month carries; None is every worker.

    Two figures are deliberately NOT the kassa's. Profit is the full markup of what
    was sold (`_sale_totals`), not the cost-first «qo'lga tushgan foyda»: the paper
    counts a sale's profit the day the goods leave. And a wage is what the month's
    work was worth — the payroll's «hisoblangan» — not what the till happened to hand
    out: money drawn beyond the wage is the worker's debt, not the month's cost. So
    this page and Kassa → «Sof foyda» answer different questions and do not agree."""
    zero = Decimal("0")
    first = date(year, month, 1)
    last = date(year, month, calendar.monthrange(year, month)[1])
    client_debt_opening = _client_debt_on(first - timedelta(days=1), rep)
    client_debt_closing = _client_debt_on(last, rep)
    client_advance_opening = _client_advance_on(first - timedelta(days=1), rep)
    client_advance_closing = _client_advance_on(last, rep)
    sales = Sale.objects.filter(date__gte=first, date__lte=last)
    if rep is not None:
        sales = sales.filter(sales_rep=rep)

    # 1. Sotilgan yuk. Returns follow their receipt (as in `_sale_totals`), and only a
    # restocked one gives its tannarx back.
    backs = {
        r["product"]: r
        for r in Return.objects.filter(sale__in=sales.values("pk"))
        .order_by()
        .values("product")
        .annotate(
            kg=Sum(RETURN_WEIGHT_KG),
            amount=Sum(RETURN_AMOUNT),
            cost=Sum(RETURN_COST, filter=Q(restock=True)),
        )
    }
    products = []
    for r in (
        SaleItem.objects.filter(sale__in=sales.values("pk"))
        .values("product", "product__name", "product__report_group")
        .annotate(kg=Sum(ITEM_WEIGHT_KG), revenue=Sum(REVENUE), cost=Sum(COST))
    ):
        back = backs.get(r["product"], {})
        revenue = (r["revenue"] or zero) - (back.get("amount") or zero)
        cost = (r["cost"] or zero) - (back.get("cost") or zero)
        products.append({
            "product": r["product"],
            "name": r["product__name"],
            # The paper's line for it; a product nobody grouped is a line of its own.
            "group": " ".join(r["product__report_group"].split()) or r["product__name"],
            "kg": (r["kg"] or zero) - (back.get("kg") or zero),
            "revenue": revenue,
            "cost": cost,
            "profit": revenue - cost,
        })
    products.sort(key=lambda p: p["kg"], reverse=True)
    figures = ("kg", "revenue", "cost", "profit")
    totals = {key: sum((p[key] for p in products), zero) for key in figures}
    # The report's own lines: products added into their `Product.report_group`, the
    # way the firm closes the month on paper (ОҚ, ҚОРА, НОВВОТ, КОП).
    by_group = {}
    for p in products:
        group = by_group.setdefault(
            p["group"].casefold(),
            {"label": p["group"], "members": [], **{key: zero for key in figures}},
        )
        group["members"].append(p)
        for key in figures:
            group[key] += p[key]
    groups = sorted(by_group.values(), key=lambda g: g["kg"], reverse=True)
    for group in groups:
        # Nothing to spell out when the line is one product under its own name.
        group["is_single"] = (
            len(group["members"]) == 1 and group["members"][0]["name"] == group["label"]
        )

    # 2. Rasxod. A wage or an advance is not this month's cost — the wage further
    # down is; counting the payout too would charge the month twice for one job.
    by_category = {}
    costs = Expense.objects.filter(date__gte=first, date__lte=last).exclude(
        employee__isnull=False, counts_against_salary=True
    )
    if rep is not None:
        costs = costs.filter(created_by=rep)
    for category, amount in costs.values_list("category", "amount"):
        label = " ".join(category.split()) or "Turkumsiz"
        row = by_category.setdefault(label.casefold(), {
            "label": label, "group": _report_expense_group(label), "amount": zero, "count": 0,
        })
        row["amount"] += amount
        row["count"] += 1
    expenses = sorted(by_category.values(), key=lambda r: r["amount"], reverse=True)
    expense_total = sum((r["amount"] for r in expenses), zero)
    # The paper's Расход: every line it has, in its order, even an empty one — each the
    # sum of the categories that fall in it (`REPORT_EXPENSE_GROUPS`).
    expense_groups = [
        {"label": label, "members": [], "amount": zero, "count": 0}
        for label, _ in REPORT_EXPENSE_GROUPS
    ]
    by_group = {g["label"]: g for g in expense_groups}
    for r in expenses:
        group = by_group[r["group"]]
        group["members"].append(r)
        group["amount"] += r["amount"]
        group["count"] += r["count"]
    for group in expense_groups:
        # Nothing to spell out when the line is one category under its own name.
        group["is_single"] = (
            len(group["members"]) == 1
            and group["members"][0]["label"].casefold() == group["label"].casefold()
        )

    # The bank's cut on transfers the firm agreed to carry. It never reaches the till,
    # so no chiqim row holds it — the paper writes it out as «перечис процент».
    fees = Payment.objects.filter(
        date__gte=first, date__lte=last,
        commission__gt=0, commission_payer=Payment.Payer.SELLER,
    )
    if rep is not None:
        fees = fees.filter(created_by=rep)
    bank_fee = fees.aggregate(s=Sum("commission"))["s"] or zero

    if employees is None:
        employees = list(Employee.objects.order_by("name"))
    # This month's wage handed over after the month was out — September's remainder
    # paid on 08.10 (`Expense.wage_month`). It closes this month, but the screen's
    # «Berilgan» is only what the month itself handed over, so it gets a column of its own.
    later = {
        row["employee"]: row["s"]
        for row in Expense.objects.filter(
            employee__in=employees, counts_against_salary=True,
            wage_month=first, date__gt=last,
        )
        .values("employee")
        .annotate(s=Sum("amount"))
    }
    wages = []
    for r in _payroll_rows(employees, year, month):
        # A worker whose account opens later accrues nothing yet: what the till paid
        # them is then the only cost the month has for them.
        wage = r["earned"] if r["tracked"] else r["paid"]
        if wage or r["paid"] or r["remaining"]:
            # The paper's «Ойлик» shows the wage alone — the month's own, however
            # and whenever it was paid. The screen spells the rest out as one sum:
            # what rode in from earlier months (minus — the worker's debt), plus this
            # month's wage, less what was paid against it — in the month, then
            # later — is what is left (minus — still in debt).
            paid_later = later.get(r["employee"].pk, zero)
            wages.append({
                "employee": r["employee"],
                "wage": wage,
                "carried": r["carried"],
                "paid": r["paid"],
                "paid_now": r["paid"] - paid_later,
                "paid_later": paid_later,
                "remaining": r["remaining"],
                "tracked": r["tracked"],
            })
    has_paid_later = any(r["paid_later"] for r in wages)
    # The month's cost is the wage earned, however much of it was paid out yet.
    wage_total = sum((r["wage"] for r in wages), zero)
    spent = expense_total + bank_fee + wage_total

    # 4. Ishlab chiqarish — the kassa's own figures, so the debt here is the debt there.
    till = _kassa_summary(first, last, rep)
    adjustments = ProductionAdjustment.objects.filter(date__gte=first, date__lte=last)
    if rep is not None:
        adjustments = adjustments.filter(seller=rep)
    adjusted = adjustments.aggregate(s=Sum("amount"))["s"] or zero
    production = {
        "opening": till["production_debt"] - till["cost"] + till["remitted"] - adjusted,
        "taken": till["cost"],
        "paid": till["remitted"],
        "adjusted": adjusted,
        "closing": till["production_debt"],
    }

    # The paper writes a worker's debt out as a sum: what they owed coming into the
    # month, what this month put on top (or took off), and where that leaves it. Both
    # in whole so'm, so the printed line adds up.
    whole = Decimal("1")
    debtors = []
    for r in wages:
        if not r["tracked"] or r["remaining"] >= 0:
            continue
        debt = -r["remaining"]
        before = max(-r["carried"], zero).quantize(whole, ROUND_HALF_UP)
        debtors.append({
            "employee": r["employee"],
            "debt": debt,
            "before": before,
            "change": debt.quantize(whole, ROUND_HALF_UP) - before,
        })
    return {
        "date_from": first,
        "date_to": last,
        "products": products,
        "groups": groups,
        "totals": totals,
        "margin": totals["profit"] / totals["revenue"] * 100 if totals["revenue"] else zero,
        "expenses": expenses,
        "expense_groups": expense_groups,
        "expense_total": expense_total,
        "bank_fee": bank_fee,
        "wages": wages,
        "has_paid_later": has_paid_later,
        "wage_total": wage_total,
        "spent": spent,
        "net_profit": totals["profit"] - spent,
        "production": production,
        "client_debt_opening": client_debt_opening,
        "client_debt_closing": client_debt_closing,
        "client_advance_opening": client_advance_opening,
        "client_advance_closing": client_advance_closing,
        "street_balance_opening": client_debt_opening - client_advance_opening,
        "street_balance_closing": client_debt_closing - client_advance_closing,
        "employee_debtors": debtors,
        "employee_debt_total": sum((d["debt"] for d in debtors), zero),
    }


def _monthly_report_scope(request):
    """Whose month the report is: one seller (?rep=) and the workers whose wages it
    carries (?xodim=, repeated). Neither picked — the whole firm, every worker.

    Workers are not tied to a seller in the CRM, but each is paid out of one seller's
    till. So with a seller picked and no worker ticked, the report takes the workers
    that seller's kassa has paid a wage to — Kamola's report does not carry Umida's
    wage. Ticking workers overrides that. Returns (rep, employees, context)."""
    reps = (
        User.objects.filter(
            Q(role=User.Role.SALES, is_active=True)
            | Q(pk__in=Sale.objects.values("sales_rep"))
        )
        .distinct()
        .order_by("first_name", "username")
    )
    raw_rep = request.GET.get("rep", "")
    rep = reps.filter(pk=raw_rep).first() if raw_rep.isdigit() else None
    everyone = list(Employee.objects.order_by("name"))
    picked_pks = [pk for pk in request.GET.getlist("xodim") if pk.isdigit()]
    picked = [e for e in everyone if str(e.pk) in picked_pks]
    note = ""
    if picked:
        employees = picked
    elif rep is not None:
        paid = set(
            Expense.objects.filter(
                created_by=rep, employee__isnull=False, counts_against_salary=True
            ).values_list("employee", flat=True)
        )
        employees = [e for e in everyone if e.pk in paid]
        note = f"{rep} kassasidan oylik olganlar"
    else:
        employees = everyone
    if not picked:
        picked_label = ""
    elif len(picked) <= 2:
        picked_label = ", ".join(e.name for e in picked)
    else:
        picked_label = f"{len(picked)} ta"
    active_filters = _filter_chips(request, [
        {"param": "rep", "label": "Sotuvchi", "value": str(rep) if rep else ""},
        {"param": "xodim", "label": "Xodimlar", "value": picked_label},
    ])
    return rep, employees, {
        "reps": reps,
        "rep": rep,
        "employee_options": everyone,
        "filters": {"rep": str(rep.pk) if rep else "", "xodim": [str(e.pk) for e in picked]},
        "active_filters": active_filters,
        "has_filters": bool(active_filters),
        "filter_count": len(active_filters),
        "employee_note": note,
    }


@role_required(User.Role.ADMIN, User.Role.MANAGER)
def monthly_report(request):
    """Oylik hisobot: the month's closing sheet the firm used to keep by hand — see
    `_monthly_report`. Live: reopening a past month re-reads today's records, so a late
    return or a corrected chiqim moves its figures."""
    year, month = _payroll_month(request)
    today = timezone.localdate()
    prev_year, prev_month = _month_shift(year, month, -1)
    next_year, next_month = _month_shift(year, month, 1)
    value = f"{year:04d}-{month:02d}"
    rep, employees, scope = _monthly_report_scope(request)
    report = _monthly_report(year, month, rep, employees)
    # Excel downloads what the page shows: the same month, seller and workers.
    export_qs = request.GET.copy()
    export_qs["oy"] = value
    window = {"dan": report["date_from"].isoformat(), "gacha": report["date_to"].isoformat()}
    if rep is not None:
        window["rep"] = rep.pk
    return render(request, "crm/monthly_report.html", {
        **report,
        **scope,
        # The paper form's heading: the seller's firm and name. The whole firm's
        # report is no one seller's, so it goes out under neither.
        "print_firm": rep.firm_name.upper() if rep is not None else "",
        "print_name": (
            REPORT_PRINT_NAMES.get(rep.username.casefold()) or _uz_cyrillic(str(rep))
            if rep is not None else ""
        ),
        "filter_url": request.path,
        "filter_clear_url": f"{request.path}?oy={value}",
        "drawer_keep": [{"name": "oy", "value": value}],
        "month_value": value,
        "month_label": uz_month(year, month),
        "month_options": _month_options(year, month, today),
        "prev_month": f"{prev_year:04d}-{prev_month:02d}",
        "next_month": f"{next_year:04d}-{next_month:02d}",
        "is_current_month": (year, month) == (today.year, today.month),
        # The month is still running (or has not started): its closing figures are
        # today's, and the page says so rather than dating them to a day yet to come.
        "is_open_month": report["date_to"] >= today,
        "today": today,
        "window_qs": urlencode(window),
        "export_url": f"{reverse('monthly_report_export')}?{export_qs.urlencode()}",
    })


@role_required(User.Role.ADMIN, User.Role.MANAGER)
def monthly_report_export(request):
    """The month's report as .xlsx — the summary first, then the tables behind it."""
    year, month = _payroll_month(request)
    rep, employees, _ = _monthly_report_scope(request)
    r = _monthly_report(year, month, rep, employees)
    money = "#,##0"
    p = r["production"]
    summary = [
        ["Sotilgan yuk (kg)", float(r["totals"]["kg"])],
        ["Savdo", float(r["totals"]["revenue"])],
        ["Tannarx", float(r["totals"]["cost"])],
        ["Foyda", float(r["totals"]["profit"])],
        ["Rasxod: chiqimlar", float(r["expense_total"])],
        ["Rasxod: bank foizi", float(r["bank_fee"])],
        ["Rasxod: oylik (hisoblangan)", float(r["wage_total"])],
        ["Jami rasxod", float(r["spent"])],
        ["Sof foyda", float(r["net_profit"])],
        ["Ishlab chiqarish: oy boshidagi qarz", float(p["opening"])],
        ["Ishlab chiqarish: olingan yuk (tannarx)", float(p["taken"])],
        ["Ishlab chiqarish: berilgan pul", float(p["paid"])],
        ["Ishlab chiqarish: qarz tuzatishlari", float(p["adjusted"])],
        ["Ishlab chiqarish: oy oxiridagi qarz", float(p["closing"])],
        ["Mijozlar qarzi: oy boshida", float(r["client_debt_opening"])],
        ["Mijozlar qarzi: oy oxirida", float(r["client_debt_closing"])],
        ["Oldindan to'langan: oy boshida", float(r["client_advance_opening"])],
        ["Oldindan to'langan: oy oxirida", float(r["client_advance_closing"])],
        ["Ko'chadagi ostatka: oy boshida", float(r["street_balance_opening"])],
        ["Ko'chadagi ostatka: oy oxirida", float(r["street_balance_closing"])],
        ["Xodimlar qarzi", float(r["employee_debt_total"])],
    ]
    figures = ("kg", "revenue", "cost", "profit")
    jami = [float(r["totals"][k]) for k in figures]
    sold = [[x["label"]] + [float(x[k]) for k in figures] for x in r["groups"]]
    sold.append(["Jami"] + jami)
    # The same goods product by product — the lines above are sums of these.
    by_product = [
        [x["name"], x["group"]] + [float(x[k]) for k in figures] for x in r["products"]
    ]
    by_product.append(["Jami", ""] + jami)
    # Each chiqim under the paper's Расход line it is added into, line by line.
    spent = [
        [g["label"], x["label"], float(x["amount"])]
        for g in r["expense_groups"] for x in g["members"]
    ]
    spent.append(["Bank foizi", "Perechisleniye foizi", float(r["bank_fee"])])
    spent += [["Oylik", x["employee"].name, float(x["wage"])] for x in r["wages"] if x["wage"]]
    spent.append(["Jami", "", float(r["spent"])])
    workers = [
        [
            x["employee"].name,
            float(x["carried"]) if x["tracked"] else "",
            float(x["wage"]),
            float(x["paid_now"]),
            float(x["paid_later"]),
            float(x["remaining"]) if x["tracked"] else "",
        ]
        for x in r["wages"]
    ]
    suffix = f"-{rep.username.lower()}" if rep is not None else ""
    heading = f"{uz_month(year, month)} · {rep}" if rep is not None else uz_month(year, month)
    return _xlsx_book_response(f"oylik-hisobot-{year:04d}-{month:02d}{suffix}.xlsx", [
        ("Xulosa", ["Ko'rsatkich", heading], summary, {2: "#,##0.##"}),
        (
            "Sotilgan yuk",
            ["Guruh", "Sotilgan (kg)", "Savdo", "Tannarx", "Foyda"],
            sold, {2: "0.000", 3: money, 4: money, 5: money},
        ),
        (
            "Mahsulotlar",
            ["Mahsulot", "Guruh", "Sotilgan (kg)", "Savdo", "Tannarx", "Foyda"],
            by_product, {3: "0.000", 4: money, 5: money, 6: money},
        ),
        ("Rasxod", ["Turi", "Nomi", "Summa (so'm)"], spent, {3: money}),
        (
            "Xodimlar",
            [
                "Xodim", "O'tgan oydan (minus — xodim qarzi)", "Hisoblangan",
                "Berilgan (shu oyda)", "Keyin berilgan (keyingi oylarda)",
                "Qoldiq (minus — xodim qarzi)",
            ],
            workers, {2: money, 3: money, 4: money, 5: money, 6: money},
        ),
    ])


def sale_export(request):
    base = (
        Sale.objects.visible_to(request.user)
        .real()  # matches the sales list — opening carry-overs are not sales
        .select_related("client", "sales_rep", "entered_by")
        .with_balance()
    )
    sales, _, _, _, _ = _filter_sales(request, base)
    sales = sales.order_by("-date", "-created_at").prefetch_related("items__product")

    headers = [
        "Sana", "Mijoz", "Mahsulot", "Sotuvchi", "O'lchov", "Og'irligi",
        "Narxi", "Umumiy narx", "Tannarx", "Foyda", "To'lov", "Qarz muddati", "Kiritgan",
    ]
    # One row per line item, so a multi-product receipt still exports cleanly.
    rows = []
    for s in sales:
        deadline = s.debt_deadline.strftime("%d.%m.%Y") if s.debt_deadline else ""
        status = "Qarz" if s.remaining > 0 else "To'langan"
        for item in s.items.all():
            rows.append([
                s.date.strftime("%d.%m.%Y"),
                s.client.name,
                item.product.name,
                str(s.sales_rep),
                item.get_dimension_display(),
                float(item.weight),
                float(item.price),
                float(item.total_price),
                float(item.total_cost),
                float(item.profit),
                status,
                deadline,
                str(s.entered_by or ""),
            ])
    number_formats = {6: "0.000", 7: "#,##0.00", 8: "#,##0.00", 9: "#,##0.00", 10: "#,##0.00"}
    return _xlsx_response("sotuvlar.xlsx", "Sotuvlar", headers, rows, number_formats)


def sale_detail(request, pk):
    sale = get_object_or_404(
        Sale.objects.visible_to(request.user)
        .select_related("client", "sales_rep", "entered_by")
        .prefetch_related("items__product"),
        pk=pk,
    )
    rows = sale.payments.select_related("created_by").order_by("-date", "-created_at")
    # Money the client put IN and money handed back to them are two different stories,
    # and mixing them would make the payments table stop adding up to `paid`.
    payments = [p for p in rows if p.kind in PAYING_KINDS]
    settlements = [p for p in rows if p.kind not in PAYING_KINDS]
    returns = sale.returns.select_related("product", "created_by")
    return render(
        request,
        "crm/sale_detail.html",
        {
            "sale": sale,
            "items": sale.items.all(),
            "payments": payments,
            "settlements": settlements,
            "returns": returns,
            "returned": sale.returned_amount,
            "settled": sale.settled_amount,
            "paid": sale.paid_amount,
            "remaining": sale.debt_remaining,
        },
    )


# Ruled lines on the printed yuk xati, as on the pre-printed pad it replaces.
FORM_ROWS = 21


def sale_print(request, pk):
    """The sale as the paper "YUK XATI / НАКЛАДНАЯ" the drivers hand over.

    Landscape A4 with the same form printed twice side by side, exactly like the
    pre-printed pad it replaces: one half stays with the seller, the other is cut
    off and goes with the goods. The table keeps its 21 ruled lines whatever the
    receipt holds, so a short sale still looks like the form people know; a receipt
    with more lines than that simply grows.
    """
    sale = get_object_or_404(
        Sale.objects.visible_to(request.user)
        .select_related("client", "sales_rep")
        .prefetch_related("items__product"),
        pk=pk,
    )
    # An opening-balance carry-over is a debt figure, not goods — there is nothing
    # to hand over and so nothing to print.
    if sale.is_opening:
        raise Http404("Ochilish qoldig'i uchun yuk xati chiqarilmaydi.")
    items = list(sale.items.all())
    money_rows = _print_money_rows(request, sale)
    # The money lines are written onto the form's own ruled lines, so the sheet keeps
    # the 21 rows of the pad however much is written on it.
    first_money_no = max(len(items) + 1, FORM_ROWS - len(money_rows) + 1)
    for offset, row in enumerate(money_rows):
        row["no"] = first_money_no + offset
    return render(
        request,
        "crm/sale_print.html",
        {
            "sale": sale,
            "items": items,
            "blank_rows": range(len(items) + 1, first_money_no),
            "money_rows": money_rows,
            "route_qr": _route_qr(sale.client),
        },
    )


def _route_qr(client):
    """The QR on the yuk xati: the driver scans it and Yandex leads him to the
    client. Drawn here as inline SVG, so it prints sharp and needs no internet.
    None when the client has no location yet — there is nowhere to lead to."""
    if not client.has_location:
        return None
    svg = segno.make(client.yandex_route_url, error="m").svg_inline(
        omitsize=True, border=0, svgclass="nak-qr-code", lineclass=None)
    return mark_safe(svg)  # segno's own markup; the URL is built from two numbers


def _print_money_rows(request, sale):
    """The money written under the goods on the yuk xati, as lines that add up.

    A figure the driver cannot check against the line above it is a figure he argues
    about at the gate, so the goods total is walked down to the debt step by step —
    what came back, what the client's prepaid credit covered, what they have already
    paid — and only then joined to what they owe on their other receipts. Steps worth
    nothing are left off: a plain credit sale still reads as three lines.

    Returns [{label, amount, strong}]; the caller numbers them."""
    advance_used = (
        sale.payments.filter(kind=Payment.Kind.ADVANCE_USED)
        .aggregate(s=Sum(PAYMENT_CREDIT))["s"]
        or Decimal("0")
    )
    # settled (money handed back on this receipt) belongs with the payments it undoes,
    # or the lines would not reach `debt_remaining`.
    paid = sale.paid_amount - advance_used - sale.settled_amount
    sale_debt = max(sale.debt_remaining, Decimal("0"))
    prior_debt = _client_prior_debt(request, sale)
    scope = None if request.user.can_see_all_records else request.user
    advance_left = client_advance_balance(sale.client, scope)

    rows = [
        ("Qaytarildi / Возврат", -sale.returned_amount, False),
        ("Avansdan / Из аванса", -advance_used, False),
        ("To'landi / Оплачено", -paid, False),
        ("Ushbu yuk xati qarzi / Долг по накладной", sale_debt, False),
        ("Oldingi qarz / Старый долг", prior_debt, False),
    ]
    # The total is only worth a line when there are two debts to add: with one of them
    # zero it would just repeat the figure on the line above it.
    if prior_debt and sale_debt:
        rows.append(("Jami qarz / Общий долг", prior_debt + sale_debt, True))
    rows.append(("Avans qoldig'i / Остаток аванса", advance_left, False))
    return [
        {"label": label, "amount": amount, "strong": strong}
        for label, amount, strong in rows
        if amount
    ]


def _client_prior_debt(request, sale):
    """What the client still owed on their OTHER receipts — the ostatka the driver is
    asked about at the gate.

    Every open receipt of theirs except this one counts, whatever its date: a debt is a
    balance, not a period. Scoped the same way the Qarzlar list is, so a seller reads
    the part of the balance they can see and admin reads the whole of it — the printed
    figure can then never disagree with the screen the seller checked it on."""
    return (
        Sale.objects.visible_to(request.user)
        .filter(client_id=sale.client_id)
        .exclude(pk=sale.pk)
        .outstanding()
        .aggregate(s=Sum("remaining"))["s"]
        or Decimal("0")
    )


def _render_sale_form(
    request, form, formset, title, invalid=False, zakaz_shortfall=None, overpay=None
):
    context = {
        "form": form,
        "formset": formset,
        "title": title,
        "products_json": _product_price_map(),
        "client_last_price_json": _client_last_price_map(
            request.user, exclude_sale=form.instance.pk
        ),
        "client_advance_json": _client_advance_map(request.user),
        "zakaz_shortfall": zakaz_shortfall,
        "overpay": overpay,
    }
    keep_open = invalid or bool(zakaz_shortfall) or bool(overpay)
    if is_ajax(request):
        return render(request, "crm/_sale_modal.html", context, status=422 if keep_open else 200)
    return render(request, "crm/sale_form.html", context)


def _client_advance_map(user):
    """{client_pk: balance} for clients this user (as seller) is holding an advance
    for — so the sale form can flag "this client has X prepaid" the moment they're
    picked. Scoped to `user` because that's the seller whose advance a new sale would
    actually consume. Only positive balances are included.

    An admin/manager writes the sale in the client's own seller's name, so for them
    it is each client's advance with that seller — the one the sale will draw on.

    Counts the same kinds as `client_advance_balance`, credit owed back from returns
    and price corrections included — otherwise the hint would contradict the balance
    the sale then actually draws on."""
    scope = (
        Q(created_by=F("client__owner")) if user.can_see_all_records
        else Q(created_by=user)
    )
    rows = (
        Payment.objects.filter(
            scope,
            kind__in=ADVANCE_DEPOSIT_KINDS + ADVANCE_SPENT_KINDS,
        )
        .values("client")
        .annotate(
            deposited=Sum(PAYMENT_CREDIT, filter=Q(kind__in=ADVANCE_DEPOSIT_KINDS)),
            used=Sum(PAYMENT_CREDIT, filter=Q(kind__in=ADVANCE_SPENT_KINDS)),
        )
    )
    result = {}
    for r in rows:
        balance = (r["deposited"] or Decimal("0")) - (r["used"] or Decimal("0"))
        if r["client"] and balance > 0:
            result[str(r["client"])] = float(balance)
    return result


def _product_price_map():
    """Per-kg price/cost for each active product, so the form can auto-fill a row."""
    return {
        str(p.pk): {"price": str(p.price), "cost": str(p.cost_price)}
        for p in Product.objects.filter(is_active=True)
    }


def _client_last_price_map(user, exclude_sale=None):
    """{client_pk: {product_pk: {"price": per-kg so'm, "date": "dd.mm.yyyy"}}} — what
    each mijoz last paid for each mahsulot, so the sale form opens a line's Narx box
    at that figure instead of the catalogue price, and shows it under the box.

    The seller used to look last month's receipt up and type the figure back in; now
    picking the product does it. It is only a starting point: the box stays editable,
    and a figure typed there is never overwritten (base.html). A mijoz who has never
    bought a product has no entry for it and gets the catalogue price, as before.

    Latest wins, by sale date and then by entry order, so of two receipts on the same
    day the one typed in second is "last time". Nothing is stored — the table is read
    fresh at every render, so a price changed on one sale is what the next one opens
    with. Per kg, like `_product_price_map`: a line sold by the gram is scaled up, and
    the form scales it back to whichever unit the new line is in.

    Scoped like the sales lists: a seller only sees prices from their own receipts.
    On an edit the receipt being edited is left out — its own price is not "last time"."""
    sales = Sale.objects.visible_to(user).real()
    if exclude_sale is not None:
        sales = sales.exclude(pk=exclude_sale)
    rows = (
        SaleItem.objects.filter(sale__in=sales)
        .order_by("sale__date", "sale__created_at", "pk")
        .values_list("sale__client_id", "product_id", "dimension", "price", "sale__date")
    )
    result = {}
    # Oldest first, so a later sale of the same product simply writes over it.
    for client_id, product_id, dimension, price, sold_on in rows:
        if price is None or price <= 0:
            continue
        per_kg = price * 1000 if dimension == Sale.Dimension.G else price
        result.setdefault(str(client_id), {})[str(product_id)] = {
            "price": f"{per_kg.normalize():f}",
            "date": sold_on.strftime("%d.%m.%Y"),
        }
    return result


def _finish_new_sale(user, sale, seller, summary_extra=""):
    """Everything a freshly saved sale (header and items written) goes through,
    wherever it was entered — the sale form, or ✓ on a Yetkazish load stop — so the
    two can never drift apart. Returns the advance spent on it (so'm)."""
    # No warehouse stock to check against — every line is fulfilled on sale.
    _mark_fulfilment(sale, [])
    # If the client has prepaid this seller, spend that advance on the new
    # receipt (oldest first) — the sale opens already part/fully paid.
    applied = _apply_advance_to_open_sales(sale.client, seller)
    # A backdated receipt may predate a repayment the client has already made.
    recompute_client_debt_deadlines(sale.client_id)
    AuditLog.record(
        user, AuditLog.Action.CREATE, "Sotuv", sale.pk,
        (f"Mijoz {sale.client.name}, {sale.items.count()} ta mahsulot "
         f"— {sale.total_price:,.0f} so'm{_on_behalf(user, seller)}{summary_extra}")[:255],
    )
    return applied


def _copy_sale_lines(stop, sale, replace_unsold=False):
    """The stop's products for this sale become the sale's lines — what was actually
    sold. Only this sale's products are replaced (and, when a sale first lands on a
    planned stop, the still-unsold planned ones): a product another sale sold is never
    touched. A sale line without a rulon count keeps 0 (shown as no count)."""
    gone = Q(sale=sale) | Q(sale__isnull=True) if replace_unsold else Q(sale=sale)
    stop.lines.filter(gone).delete()
    for line in sale.items.select_related("product"):
        kg = line.weight / 1000 if line.dimension == Sale.Dimension.G else line.weight
        LoadLine.objects.create(item=stop, product=line.product, rolls=line.rolls or 0,
                                price=line.price, kg=kg, size=line.size, micron=line.micron,
                                sale=sale)


def _free_stop(stop):
    """A stop with an unsold product again is not «sold as a whole» any more."""
    if stop.sale_id and stop.lines.filter(sale__isnull=True).exists():
        stop.sale = None
        stop.save(update_fields=["sale"])


def _sale_changed_for_delivery(sale, user, was_date):
    """A sale edited in Sotuvlar: the products it sold on the board follow.

    Same client — they become the sale's lines again (other sales' products on that
    stop are left alone), on whatever day the stop is now. A stop carried to a later
    day («Kechagidan») is still this sale's, and a date put right in Sotuvlar doesn't
    make goods already sold sellable again — either would let ✓ sell them twice. Only
    a stop made just for this sale moves with a new date, to that day's board.
    Another client — a stop made just for this sale goes with it; on a planned stop
    the products are let go (unsold again)."""
    line = LoadLine.objects.filter(sale=sale).select_related("item__load").first()
    stop = line.item if line else LoadItem.objects.filter(sale=sale).select_related("load").first()
    if stop is None:
        return
    only_this = not stop.lines.exclude(sale=sale).exists()
    if stop.client_id == sale.client_id:
        moved_day = sale.date != was_date and stop.load.date != sale.date
        if not (moved_day and stop.via_sotuvlar and only_this):
            _copy_sale_lines(stop, sale)
            return
    if stop.via_sotuvlar and only_this:
        stop.delete()
        _track_sale_delivery(sale, user)
    else:
        LoadLine.objects.filter(item=stop, sale=sale).update(sale=None)
        if stop.sale_id == sale.pk:
            stop.sale = None
            stop.save(update_fields=["sale"])


@transaction.atomic
def _track_sale_delivery(sale, user):
    """A sale typed in Sotuvlar goes onto its day's Yetkazish board, so how it leaves
    and whether it arrived can be followed there — an earlier day's too: a sale
    typed in late for last week shows on last week's board, as it does in Sotuvlar.

    - The client already has an open stop that day (planned in a Yuk): the sale
      becomes that stop's sale, and the stop's lines are replaced by the sale's —
      the sale is what was actually sold. It keeps its method, so a planned
      delivery stays on the route.
    - Otherwise a new stop in the day's first load without this client (a new
      load «Sotuvlardan» when there is none), with no method picked — it stays
      off the route until someone sets it on the board.

    An earlier day's stop with no method stays on that day (it isn't carried to
    today). Not for opening balances. Returns the stop, or None."""
    if sale.is_opening:
        return None
    if sale.date == timezone.localdate():
        _carry_over(sale.date, user)
        # The client's order an earlier day passed without: a sale today says it went
        # today — it comes over first, so the sale lands on it.
        pending = list(_waiting_q(sale.date).filter(client=sale.client, sale__isnull=True)
                       .exclude(Exists(LoadLine.objects.filter(item=OuterRef("pk"),
                                                               sale__isnull=False)))
                       .select_related("load", "client"))
        if pending:
            _bring_to(pending, sale.date, user, restart=True)
    # An open stop of the client that day — not one already partly sold (that one's
    # products belong to other sales) nor a cancelled one.
    stop = (LoadItem.objects.select_for_update(of=("self",))
            .filter(load__date=sale.date, client=sale.client, sale__isnull=True)
            .exclude(status=LoadItem.Status.CANCEL)
            .exclude(Exists(LoadLine.objects.filter(item=OuterRef("pk"), sale__isnull=False)))
            .order_by("load__created_at", "created_at").first())
    if stop is not None:
        stop.sale = sale
        if stop.purpose == LoadItem.Purpose.COLLECT:
            stop.purpose = LoadItem.Purpose.BOTH
        stop.save(update_fields=["sale", "purpose"])
    else:
        load = (Load.objects.filter(date=sale.date).exclude(items__client=sale.client)
                .order_by("created_at").first())
        if load is None:
            load = Load.objects.create(date=sale.date, created_by=user, note="Sotuvlardan")
        stop = LoadItem.objects.create(load=load, client=sale.client, sale=sale,
                                       method="", purpose=LoadItem.Purpose.DELIVER,
                                       via_sotuvlar=True)
    _copy_sale_lines(stop, sale, replace_unsold=True)
    AuditLog.record(user, AuditLog.Action.UPDATE, "Yuk", stop.load_id,
                    f"Yuk #{stop.load_id}: Sotuv #{sale.pk} ({sale.client.name}) qo'shildi"[:255])
    return stop


def sale_create(request):
    form = SaleForm(
        request.POST or None, user=request.user, initial=_acting_initial(request)
    )
    formset = SaleItemFormSet(request.POST or None, instance=Sale(), prefix="items")
    if request.method == "POST":
        if form.is_valid() and formset.is_valid():
            sale = form.save(commit=False)
            # The seller picked on the form when an admin/manager writes it for them.
            seller = form.acting_seller()
            sale.sales_rep = seller
            sale.entered_by = request.user
            sale.save()
            formset.instance = sale
            formset.save()
            applied = _finish_new_sale(request.user, sale, seller)
            already = (LoadLine.objects.filter(item__load__date=sale.date, item__client=sale.client,
                                               sale__isnull=False)
                       .values_list("sale_id", flat=True).first())
            stop = _track_sale_delivery(sale, request.user)
            tracked = f" Yetkazishga qo'shildi (Yuk #{stop.load_id})." if stop else ""
            if already:
                messages.warning(request, f"Diqqat: bu mijozga shu kun yana bir sotuv bor "
                                          f"(Sotuv #{already}) — ikki marta yozilmadimi?")
            if applied > 0:
                messages.success(
                    request,
                    f"Sotuv qo'shildi. Avansdan {applied:,.0f} so'm yechildi.{tracked}",
                )
            else:
                messages.success(request, f"Sotuv qo'shildi (qarz sifatida).{tracked}")
            return form_success(request, reverse("sale_list"))
        return _render_sale_form(request, form, formset, "Yangi sotuv", invalid=True)
    return _render_sale_form(request, form, formset, "Yangi sotuv")


def _formset_total(formset):
    """Revenue (weight × price) of the formset's surviving (non-deleted) items."""
    total = Decimal("0")
    for f in formset.forms:
        cleaned = getattr(f, "cleaned_data", None)
        if not cleaned or cleaned.get("DELETE"):
            continue
        weight = cleaned.get("weight")
        price = cleaned.get("price")
        if weight is not None and price is not None:
            total += weight * price
    return total


def _return_conflict(formset):
    """Reject edits that would strand a return.

    `Return.sale_item` cascades, so deleting a line that has returns would silently
    take the returns with it while the settlement payment stayed behind — the client's
    credit would survive with nothing backing it. Shrinking a line below what has
    already come back is the same problem in miniature. Returns the error message, or
    None when the edit is safe."""
    for f in formset.forms:
        cleaned = getattr(f, "cleaned_data", None)
        item = cleaned.get("id") if cleaned else None
        if not cleaned or item is None or item.pk is None:
            continue
        returned = sum((r.weight for r in item.returns.all()), Decimal("0"))
        if not returned:
            continue
        name = item.product.name
        if cleaned.get("DELETE"):
            return (
                f"«{name}» qatorini o'chirib bo'lmaydi — undan {returned:g} "
                f"{item.dimension} qaytarilgan. Avval qaytarishni bekor qiling."
            )
        weight = cleaned.get("weight")
        if weight is not None and weight < returned:
            return (
                f"«{name}» miqdorini {weight:g} ga tushirib bo'lmaydi — undan allaqachon "
                f"{returned:g} {item.dimension} qaytarilgan."
            )
    return None


def _weight_dropped(sale, formset):
    """True when the edit takes goods OFF the receipt instead of only re-pricing it.

    Both end in the same over-payment, but they are different events: if the goods
    physically came back this should have been a Return, which restocks them and
    relieves the seller of the tannarx. A price correction deliberately does neither,
    so the form warns rather than guessing which one the seller meant.

    Weights are read fresh from the database: `cleaned_data["id"]` hands back the very
    instance the formset has already overwritten with the new values, so comparing
    against `item.weight` would compare a number with itself."""
    original = dict(sale.items.values_list("pk", "weight"))
    for f in formset.forms:
        cleaned = getattr(f, "cleaned_data", None)
        item = cleaned.get("id") if cleaned else None
        if not cleaned or item is None or item.pk is None:
            continue
        was = original.get(item.pk)
        if was is None:
            continue
        if cleaned.get("DELETE"):
            return True
        weight = cleaned.get("weight")
        if weight is not None and weight < was:
            return True
    return False


def _settle_overpay(sale, excess, refunded, user):
    """Post the money side of a downward price correction — the mirror of
    `_settle_return`, without any goods moving.

    The client paid against a total that has now shrunk, so the difference is theirs:
    parked as advance credit (default — the cash never leaves the drawer, it is only
    re-labelled) or handed back as cash. Must run AFTER the new lines are saved, so the
    credit settles onto a receipt that already carries the corrected total.

    Deliberately always so'm / cash / no fee: this is not a payment the client made but
    a bookkeeping correction of one, and the till only ever knows it in so'm."""
    settlement = Payment.objects.create(
        sale=sale,
        client=sale.client,
        # Today, not the sale's date: the money moves now. A refund backdated into a
        # closed period would silently restate a till that has already been handed over.
        date=timezone.localdate(),
        amount=excess,
        amount_original=excess,
        currency=Payment.Currency.UZS,
        method=Payment.Method.CASH,
        commission=Decimal("0"),
        commission_percent=Decimal("0"),
        kind=Payment.Kind.ADJUST_REFUND if refunded else Payment.Kind.ADJUST_CREDIT,
        note="Narx tuzatildi",
        created_by=user,
    )
    if not refunded:
        # Spend the fresh credit on whatever else the client still owes.
        _apply_advance_to_open_sales(sale.client, user)
    return settlement


def _sale_edit_message(overpay, refunded):
    if overpay <= 0:
        return "Sotuv yangilandi."
    if refunded:
        return (
            f"Sotuv yangilandi. Ortiqcha {overpay:,.0f} so'm mijozga naqd qaytarildi "
            f"— kassadan chiqdi."
        )
    return (
        f"Sotuv yangilandi. Ortiqcha {overpay:,.0f} so'm mijoz avansiga o'tdi — "
        f"uning boshqa qarzlariga ishlatiladi."
    )


@role_required(User.Role.ADMIN)  # client rule: sellers can't change a sale once entered
@transaction.atomic
def sale_edit(request, pk):
    """Edit a sale — including correcting a price that turns out to have been wrong
    after the client already paid.

    Dropping the total below what has been paid used to be refused outright, which left
    a genuine mistake with no way out. A Return is the wrong instrument here: the goods
    are still with the client, so it would shrink the sold kg, offer to restock stock
    that never came back, and still leave the tannarx wrong. "The goods came back" and
    "the price was wrong" are two different events.

    So the edit asks instead of refusing, and writes nothing until answered: park the
    over-payment as client credit (nothing leaves the till) or hand it back in cash.
    The old hard block survives as the thing that makes the question unskippable — a
    receipt must never be left sitting at a negative balance."""
    sale = get_object_or_404(Sale.objects.visible_to(request.user), pk=pk)
    # Read before the form binds: validation writes the new client onto the instance.
    was_client_id, was_date = sale.client_id, sale.date
    form = SaleForm(request.POST or None, instance=sale, user=request.user)
    formset = SaleItemFormSet(request.POST or None, instance=sale, prefix="items")
    title = "Sotuvni tahrirlash"
    if request.method != "POST":
        return _render_sale_form(request, form, formset, title)
    if not (form.is_valid() and formset.is_valid()):
        return _render_sale_form(request, form, formset, title, invalid=True)
    conflict = _return_conflict(formset)
    if conflict:
        form.add_error(None, conflict)
        return _render_sale_form(request, form, formset, title, invalid=True)

    # How much the client would be over-paid by once the new total applies. Returned
    # goods, and money already handed back for them, are both out of the comparison.
    net_paid = sale.paid_amount - sale.settled_amount
    returned = sale.returned_amount
    overpay = net_paid - (_formset_total(formset) - returned)
    choice = request.POST.get("overpay_settlement") or ""
    refunded = choice == ReturnForm.SETTLE_REFUND
    # Any money handed back comes out of the sale's own seller's till — the one the
    # client paid into — even when an admin/manager is making the correction.
    seller = sale.sales_rep
    if overpay > 0:
        overpay_ctx = {
            "amount": overpay,
            "cash_on_hand": seller_cash_on_hand(seller),
            "weight_dropped": _weight_dropped(sale, formset),
        }
        if choice not in (ReturnForm.SETTLE_ADVANCE, ReturnForm.SETTLE_REFUND):
            return _render_sale_form(
                request, form, formset, title, overpay=overpay_ctx
            )
        if refunded and overpay > overpay_ctx["cash_on_hand"]:
            form.add_error(
                None,
                f"Naqd qaytarish uchun kassada pul yetarli emas: kerak "
                f"{overpay:,.0f} so'm, kassada "
                f"{overpay_ctx['cash_on_hand']:,.0f} so'm. Avans variantini tanlang "
                f"yoki avval kassaga pul kiriting.",
            )
            return _render_sale_form(
                request, form, formset, title, invalid=True, overpay=overpay_ctx
            )

    sale = form.save()
    formset.save()
    _sale_changed_for_delivery(sale, request.user, was_date)
    _mark_fulfilment(sale, [], only_unset=True)
    if overpay > 0:
        _settle_overpay(sale, overpay, refunded, seller)
    # A new date or client changes whose repayments this receipt's money counts as,
    # and which repayments count for it — so both clients' deadlines are re-derived.
    for client_id in {was_client_id, sale.client_id}:
        recompute_client_debt_deadlines(client_id)
    summary = (
        f"Mijoz {sale.client.name}, {sale.items.count()} ta mahsulot "
        f"— {sale.total_price:,.0f} so'm"
    )
    if overpay > 0:
        summary += (
            f"; ortiqcha {overpay:,.0f} so'm "
            f"({'naqd qaytarildi' if refunded else 'avansga'})"
        )
    summary += _on_behalf(request.user, seller)
    AuditLog.record(request.user, AuditLog.Action.UPDATE, "Sotuv", sale.pk, summary)
    messages.success(request, _sale_edit_message(overpay, refunded))
    return form_reload(request, reverse("sale_list"))


def sale_mark_paid(request, pk):
    """One-click: record a full cash payment so the sale is settled."""
    sale = get_object_or_404(Sale.objects.visible_to(request.user), pk=pk)
    if request.method == "POST":
        remaining = sale.debt_remaining
        if remaining > 0:
            # Into the sale's own seller's till, whoever clicks it.
            Payment.objects.create(
                sale=sale, amount=remaining, amount_original=remaining,
                method=Payment.Method.CASH,
                kind=Payment.Kind.SALE, date=timezone.localdate(),
                created_by=sale.sales_rep,
            )
            recompute_client_debt_deadlines(sale.client_id)
            AuditLog.record(
                request.user, AuditLog.Action.PAYMENT, "To'lov", sale.pk,
                f"Mijoz {sale.client.name} to'liq to'ladi (Naqd) — {remaining:,.0f} so'm"
                f"{_date_note(timezone.localdate())}"
                f"{_on_behalf(request.user, sale.sales_rep)}",
            )
            messages.success(request, "Sotuv to'langan deb belgilandi.")
        return form_reload(request, reverse("sale_list"))
    return render_confirm(
        request,
        "To'langan deb belgilash",
        f"“{sale.client.name}” sotuvining qoldig'i "
        f"({sale.debt_remaining:,.0f} so'm) naqd to'langan deb belgilanadimi?",
        "Ha, to'landi",
    )


def _render_debt_pay(request, sale, form, invalid=False):
    context = {
        "form": form,
        "sale": sale,
        "remaining": sale.debt_remaining,
        "title": f"To'lov: {sale.client.name}",
        "acting_seller": sale.sales_rep,
    }
    if is_ajax(request):
        return render(request, "crm/_debt_pay_modal.html", context, status=422 if invalid else 200)
    return render(request, "crm/_debt_pay_page.html", context)


def sale_pay(request, pk):
    """Pay one receipt. Paying MORE than it owes is allowed: the receipt is settled
    and the surplus becomes the client's advance, which then covers their other open
    receipts oldest-first — anything still left stays on their balance.

    The money is the sale's own seller's, even when an admin/manager records it."""
    # .with_balance() annotates `remaining`, which _distribute_debt_payment reads.
    sale = get_object_or_404(Sale.objects.visible_to(request.user).with_balance(), pk=pk)
    if sale.is_paid:
        return form_reload(request, reverse("debt_list"))
    remaining = sale.debt_remaining
    seller = sale.sales_rep
    if request.method == "POST":
        form = DebtPaymentForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            _, surplus = _distribute_debt_payment(
                [sale], cd["amount"], cd["method"], cd["commission_percent"], cd["note"],
                seller,
                currency=cd["currency"],
                exchange_rate=cd["exchange_rate"],
                on_date=cd["date"],
                client=sale.client,
                payer=cd["commission_payer"],
            )
            applied = Decimal("0")
            if surplus > 0:
                # The overpayment is the client's credit now — spend it on whatever
                # else they still owe before letting it sit on their balance.
                applied = _apply_advance_to_open_sales(
                    sale.client, seller, on_date=cd["date"]
                )
            AuditLog.record(
                request.user, AuditLog.Action.PAYMENT, "To'lov", sale.pk,
                f"Mijoz {sale.client.name} to'lovi "
                f"({_method_label(cd['method'])}){_usd_note(cd)} "
                f"— {cd['amount']:,.0f} so'm{_date_note(cd['date'])}"
                f"{_on_behalf(request.user, seller)}",
            )
            if sale.debt_remaining <= 0:
                msg = "Qarz to'liq to'landi."
            else:
                # Re-derived on fresh rows of the client's receipts, not on this one.
                sale.refresh_from_db(fields=["debt_deadline"])
                # The counter has just gone back to zero; say so, otherwise the seller
                # hangs up still thinking the client is 89 days late.
                msg = (
                    f"To'lov qabul qilindi. Qoldiq: {sale.debt_remaining:,.0f} so'm. "
                    f"Muddat noldan sanaladi — {sale.debt_deadline.strftime('%d.%m.%Y')}."
                )
            if surplus > 0:
                msg += f" Ortiqcha {surplus:,.0f} so'm avansga o'tdi."
                if applied > 0:
                    msg += f" Shundan {applied:,.0f} so'm boshqa ochiq cheklarga taqsimlandi."
            messages.success(request, msg)
            return form_reload(request, reverse("debt_list"))
        return _render_debt_pay(request, sale, form, invalid=True)
    form = DebtPaymentForm(
        initial={
            "amount": _clean_amount(remaining),
            "method": Payment.Method.CASH,
            "date": timezone.localdate(),
        }
    )
    return _render_debt_pay(request, sale, form)


def _render_return_form(request, sale, form, invalid=False, title=None):
    open_debt = max(Decimal("0"), sale.debt_remaining)
    net_paid = sale.paid_amount - sale.settled_amount
    context = {
        "form": form,
        "sale": sale,
        "title": title or f"Qaytarish: {sale.client.name}",
        # The seller's first question is "has this client paid yet?", because that is
        # what decides whether goods coming back cost the till anything.
        "open_debt": open_debt,
        "net_paid": net_paid,
        "is_unpaid": open_debt > 0 and net_paid <= 0,
        "is_partly_paid": open_debt > 0 and net_paid > 0,
        "is_settled": open_debt <= 0,
        # False when no return, however large, could exceed the debt — the settlement
        # choice is then dropped from the form (see ReturnForm.can_overpay).
        "can_overpay": ReturnForm.can_overpay(sale),
        # A cash refund leaves the sale's own seller's till, not the admin's.
        "cash_on_hand": seller_cash_on_hand(sale.sales_rep),
        "acting_seller": sale.sales_rep,
    }
    if is_ajax(request):
        return render(request, "crm/_return_modal.html", context, status=422 if invalid else 200)
    return render(request, "crm/_return_page.html", context)


@transaction.atomic
def sale_return(request, pk):
    """Take goods back on a sale and settle the money in one step.

    A return cancels the sale's open debt first. Anything beyond that is value the
    client had already paid for, so it is handed back — either parked as advance
    credit (which then flows onto their other open receipts) or paid out in cash.
    Without that settlement the receipt would sit at a permanent negative balance and
    the money owed to the client would be invisible.

    The return is the sale's own seller's — their till pays any refund and holds any
    credit — even when an admin/manager records it for them."""
    sale = get_object_or_404(
        Sale.objects.visible_to(request.user).prefetch_related("items__product", "returns"),
        pk=pk,
    )
    seller = sale.sales_rep
    if request.method == "POST":
        form = ReturnForm(request.POST, sale=sale, user=seller)
        if form.is_valid():
            ret = form.save(commit=False)
            ret.created_by = seller
            ret.save()
            to_debt, excess, refunded = _settle_return(ret, form, seller)
            AuditLog.record(
                request.user, AuditLog.Action.RETURN, "Qaytarish", sale.pk,
                f"Mijoz {sale.client.name} qaytardi ({ret.product.name}) — "
                f"{ret.amount:,.0f} so'm; qarzdan {to_debt:,.0f}, "
                f"ortiqcha {excess:,.0f} "
                f"({'naqd berildi' if refunded else 'avansga'})"
                f"{_on_behalf(request.user, seller)}",
            )
            messages.success(request, _return_message(ret.amount, to_debt, excess, refunded))
            return form_reload(request, reverse("sale_detail", args=[sale.pk]))
        return _render_return_form(request, sale, form, invalid=True)
    form = ReturnForm(sale=sale, user=seller)
    return _render_return_form(request, sale, form)


def _settle_return(ret, form, user, apply_advance=True):
    """Post the money side of a just-saved return and link it back to the return.

    The return's value cancels open debt first; any excess is money the client had
    already paid and is owed back — parked as advance credit (default) or handed out
    as cash. Kept in one place so `sale_return`, `return_edit` and `return_create`
    settle identically. `apply_advance=False` leaves fresh credit unspent, for a caller
    that settles several returns and spends it once at the end — spent after each one,
    it would pay down a receipt whose own return comes next and dress that return's
    debt cancellation up as more credit. Returns (to_debt, excess, refunded)."""
    excess = form.excess
    to_debt = form.credited_to_debt
    refunded = form.cleaned_data.get("settlement") == ReturnForm.SETTLE_REFUND
    if excess > 0:
        settlement = Payment.objects.create(
            sale=ret.sale,
            client=ret.sale.client,
            date=ret.date,
            amount=excess,
            method=Payment.Method.CASH,
            kind=(
                Payment.Kind.REFUND_OUT if refunded
                else Payment.Kind.RETURN_CREDIT
            ),
            note=f"Qaytarish: {ret.product.name}",
            created_by=user,
        )
        # Link the payment back to the return so it can be voided/edited as one unit.
        ret.settlement = settlement
        ret.save(update_fields=["settlement"])
        if not refunded and apply_advance:
            # Spend the fresh credit on whatever else the client still owes.
            _apply_advance_to_open_sales(ret.sale.client, user)
    return to_debt, excess, refunded


def _reverse_return(ret):
    """Roll back a return's money side and delete the return itself. The sale's debt,
    the warehouse figures and every till total re-derive to their pre-return state; a
    spent advance credit is peeled back so the pool can't go negative. Shared by
    `return_delete` (final) and `return_edit` (before re-applying the new values)."""
    settlement = ret.settlement
    is_credit = settlement is not None and settlement.kind == Payment.Kind.RETURN_CREDIT
    client = ret.sale.client
    seller = settlement.created_by if settlement else None
    if settlement is not None:
        settlement.delete()
    ret.delete()
    if is_credit and seller is not None:
        _reconcile_client_advance(client, seller)


def return_edit(request, pk):
    """Correct a mistaken return — change the line, quantity or how the excess was
    settled. The old return is rolled back in full and the new values are
    applied as a fresh return, so debt, till and advance stay perfectly in sync (a
    return can't be safely edited in place — its settlement is derived from it). A
    seller may edit only their own returns; admins/managers any."""
    qs = Return.objects.select_related(
        "sale", "sale__client", "product", "sale_item", "settlement"
    )
    if not request.user.can_see_all_records:
        qs = qs.filter(created_by=request.user)
    ret = get_object_or_404(qs, pk=pk)
    sale = ret.sale
    acceptor, orig_date = ret.created_by, ret.date
    title = "Qaytarishni tahrirlash"
    if request.method == "POST":
        with transaction.atomic():
            _reverse_return(ret)
            # Validate against the restored state, so the quantity cap and the debt
            # split both see the sale as if this return had never happened.
            sale.refresh_from_db()
            form = ReturnForm(request.POST, sale=sale, user=sale.sales_rep)
            if form.is_valid():
                new = form.save(commit=False)
                new.created_by = acceptor
                new.date = orig_date
                new.save()
                # Settled in the sale's own seller's till, like the original return.
                to_debt, excess, refunded = _settle_return(new, form, sale.sales_rep)
                AuditLog.record(
                    request.user, AuditLog.Action.UPDATE, "Qaytarish", sale.pk,
                    f"Mijoz {sale.client.name} qaytarishi o'zgartirildi "
                    f"({new.product.name}) — {new.amount:,.0f} so'm",
                )
                messages.success(request, "Qaytarish yangilandi.")
                return form_reload(request, reverse("sale_detail", args=[sale.pk]))
            # Invalid: undo the tentative reversal, leaving the return untouched.
            transaction.set_rollback(True)
        return _render_return_form(request, sale, form, invalid=True, title=title)
    settlement_initial = (
        ReturnForm.SETTLE_REFUND
        if ret.settlement and ret.settlement.kind == Payment.Kind.REFUND_OUT
        else ReturnForm.SETTLE_ADVANCE
    )
    form = ReturnForm(
        sale=sale, user=sale.sales_rep,
        initial={
            "sale_item": ret.sale_item_id,
            "weight": ret.weight,
            "note": ret.note,
            "settlement": settlement_initial,
        },
    )
    return _render_return_form(request, sale, form, title=title)


def return_delete(request, pk):
    """Undo a return in full. Voids the settlement it generated (the cash refund or
    the advance credit) and removes the return itself, so the sale's open debt, the
    warehouse figures and every till total re-derive to exactly their pre-return state.
    A seller may undo only their own returns; admins/managers any."""
    qs = Return.objects.select_related("sale", "sale__client", "product", "settlement")
    if not request.user.can_see_all_records:
        qs = qs.filter(created_by=request.user)
    ret = get_object_or_404(qs, pk=pk)
    settlement = ret.settlement
    is_refund = settlement is not None and settlement.kind == Payment.Kind.REFUND_OUT
    is_credit = settlement is not None and settlement.kind == Payment.Kind.RETURN_CREDIT
    if request.method == "POST":
        sale_pk = ret.sale_id
        client = ret.sale.client
        summary = (
            f"Mijoz {client.name} qaytarishi bekor qilindi "
            f"({ret.product.name}) — {ret.amount:,.0f} so'm"
        )
        with transaction.atomic():
            _reverse_return(ret)
        AuditLog.record(request.user, AuditLog.Action.VOID, "Qaytarish", sale_pk, summary)
        messages.success(request, "Qaytarish bekor qilindi — qarz va kassa qayta hisoblandi.")
        return form_reload(request, reverse("sale_detail", args=[sale_pk]))
    if is_refund:
        extra = " Naqd qaytarilgan pul kassaga qaytadi."
    elif is_credit:
        extra = (
            " Mijoz avansiga o'tgan summa bekor qilinadi — agar u boshqa "
            "sotuvlarga ishlatilgan bo'lsa, o'sha sotuvlar qayta qarzga aylanadi."
        )
    else:
        extra = ""
    return render_confirm(
        request,
        "Qaytarishni bekor qilish",
        f"“{ret.product.name}” — {ret.amount:,.0f} so'm qaytarish bekor qilinadi "
        f"va sotuv qarzi qayta tiklanadi.{extra} Davom etasizmi?",
        "Ha, bekor qilish",
        confirm_class="btn-danger",
    )


def _return_message(total, to_debt, excess, refunded):
    """Spell out where the returned value went — sellers need to see that the money
    side was handled, not just that goods came back."""
    parts = [f"Qaytarish qabul qilindi: {total:,.0f} so'm."]
    if to_debt > 0:
        parts.append(f"Qarzdan {to_debt:,.0f} so'm yopildi.")
    if excess > 0:
        parts.append(
            f"Ortiqcha {excess:,.0f} so'm "
            + ("kassadan naqd qaytarildi." if refunded else "mijoz avansiga o'tdi.")
        )
    return " ".join(parts)


@role_required(User.Role.ADMIN)
def sale_delete(request, pk):
    """Delete a sale outright. Any payments and returns booked against it are reversed
    with it — they cascade — and the client's advance is reconciled so freed credit
    settles onto other open receipts (or an orphaned credit is peeled back). The till,
    debt and profit all re-derive. Because this removes money records, the confirm
    dialog spells out exactly what will go, mirroring how payment/advance voids work."""
    sale = get_object_or_404(
        Sale.objects.visible_to(request.user).select_related("client"), pk=pk
    )
    client, seller = sale.client, sale.sales_rep
    paid = sale.paid_amount
    return_count = sale.returns.count()
    if request.method == "POST":
        summary = f"Mijoz {sale.client.name} sotuvi — {sale.total_price:,.0f} so'm"
        sale_pk = sale.pk
        with transaction.atomic():
            # A Yetkazish stop made just for this sale goes too; a planned one (or a ✓)
            # is unlocked instead — its delivery may still be on.
            LoadItem.objects.filter(sale=sale, via_sotuvlar=True).delete()
            touched = list(LoadItem.objects.filter(Q(sale=sale) | Q(lines__sale=sale)).distinct())
            sale.delete()  # items, payments and returns cascade with it
            # Its products are unsold again: a stop still marked sold by another of its
            # sales opens up, so they can be sold from the board.
            for stop in touched:
                stop.refresh_from_db()
                _free_stop(stop)
            # Freed or now-orphaned advance allocations settle back into balance.
            _reconcile_client_advance(client, seller)
            # Its payments went with it, and the client's other deadlines may have
            # been counted from one of them.
            recompute_client_debt_deadlines(client.pk)
        AuditLog.record(request.user, AuditLog.Action.DELETE, "Sotuv", sale_pk, summary)
        messages.success(request, "Sotuv o'chirildi.")
        return form_reload(request, reverse("sale_list"))
    extra = []
    if paid > 0:
        extra.append(f"{paid:,.0f} so'm to'lov")
    if return_count:
        extra.append(f"{return_count} ta qaytarish")
    warn = (
        f" Unga bog'liq {' va '.join(extra)} ham o'chiriladi, kassa va qarz qayta hisoblanadi."
        if extra else ""
    )
    return render_confirm(
        request,
        "Sotuvni o'chirish",
        f"Bu sotuv butunlay o'chiriladi.{warn} Davom etasizmi?",
        "Ha, o'chirish",
        confirm_class="btn-danger",
    )


def _render_production_adjust(request, form, invalid=False):
    """The correction form, as a modal or a full page. Not `form_response`: its
    full-page branch renders the generic form template, which would drop the steering
    warnings — the part that keeps this form from being misused."""
    context = {
        "form": form,
        "title": "Ishlab chiqarish qarzini tuzatish",
        # {reason: message} for the warnings wired up in base.html.
        "steered_json": {str(k): v for k, v in ProductionAdjustForm.STEERED.items()},
    }
    if is_ajax(request):
        return render(
            request, "crm/_production_adjust_modal.html", context,
            status=422 if invalid else 200,
        )
    return render(request, "crm/_production_adjust_page.html", context)


def _adjust_summary(adj):
    sign = "kamaytirildi" if adj.lowers_debt else "oshirildi"
    note = f" — {adj.note}" if adj.note else ""
    return (
        f"Sotuvchi {adj.seller} ishlab chiqarish qarzi {sign}: "
        f"{adj.abs_amount:,.0f} so'm ({adj.get_reason_display()}){note}"
    )


@role_required(User.Role.ADMIN)
def production_adjust_create(request):
    """Correct what a seller owes production, without any money moving.

    Admin only, and deliberately so: this is the one figure in the system with no
    document behind it, and the seller it belongs to must never be able to shrink
    their own liability. Reachable from the per-seller control table on the kassa
    page, which preselects the seller via ?seller=.

    The form warns when the chosen reason names a case whose real fix lives elsewhere
    (a forgotten handover, an unrecorded sale) but does not refuse it — see
    `ProductionAdjustForm`."""
    initial = {}
    seller_pk = request.GET.get("seller", "")
    if request.method == "GET" and seller_pk.isdigit():
        initial["seller"] = seller_pk
    form = ProductionAdjustForm(request.POST or None, user=request.user, initial=initial)
    if request.method == "POST":
        if form.is_valid():
            adj = form.save(commit=False)
            adj.created_by = request.user
            adj.save()
            AuditLog.record(
                request.user, AuditLog.Action.UPDATE, "Tuzatish", adj.pk,
                _adjust_summary(adj),
            )
            messages.success(
                request,
                f"Qarz tuzatildi. {adj.seller} ishlab chiqarishga qarzi endi "
                f"{seller_production_debt(adj.seller):,.0f} so'm.",
            )
            # Reachable from both the kassa control table and the user list, so the
            # modal reloads wherever it was opened from rather than jumping to one.
            return form_reload(request, reverse("kassa"))
        return _render_production_adjust(request, form, invalid=True)
    return _render_production_adjust(request, form)


@role_required(User.Role.ADMIN)
def production_adjust_delete(request, pk):
    """Undo a correction. There is no edit: a wrong figure is voided and re-entered,
    so the audit trail keeps both the mistake and its withdrawal instead of quietly
    rewriting one row."""
    adj = get_object_or_404(ProductionAdjustment.objects.select_related("seller"), pk=pk)
    if request.method == "POST":
        summary = _adjust_summary(adj)
        seller, adj_pk = adj.seller, adj.pk
        adj.delete()
        AuditLog.record(
            request.user, AuditLog.Action.VOID, "Tuzatish", adj_pk,
            f"Bekor qilindi: {summary}",
        )
        messages.success(
            request,
            f"Tuzatish bekor qilindi. {seller} ishlab chiqarishga qarzi endi "
            f"{seller_production_debt(seller):,.0f} so'm.",
        )
        return form_reload(request, reverse("kassa"))
    sign = "kamaytirgan" if adj.lowers_debt else "oshirgan"
    return render_confirm(
        request,
        "Tuzatishni bekor qilish",
        f"{adj.seller} qarzini {adj.abs_amount:,.0f} so'mga {sign} tuzatish "
        f"o'chiriladi va qarz avvalgi holiga qaytadi. Davom etasizmi?",
        "Ha, bekor qilish",
        confirm_class="btn-danger",
    )


# --- Delivery: trucks and the shared warehouse --------------------------------------
# Admin-only setup for delivery route planning (docs/specs/2026-11-07-delivery-route-design.md).


@role_required(User.Role.ADMIN)
def truck_list(request):
    """The Mashinalar page: every truck with its capacity, and the one shared ombor
    every route starts from."""
    return render(request, "crm/truck_list.html", {
        "trucks": Truck.objects.all(),
        "warehouse": Warehouse.load(),
    })


@role_required(User.Role.ADMIN)
def truck_create(request):
    form = TruckForm(request.POST or None)
    title = "Yangi mashina"
    if request.method == "POST":
        if form.is_valid():
            truck = form.save()
            AuditLog.record(
                request.user, AuditLog.Action.CREATE, "Mashina", truck.pk,
                f"{truck.name} qo'shildi — sig'imi {truck.capacity_kg} kg",
            )
            messages.success(request, f"“{truck.name}” qo'shildi.")
            return form_success(request, reverse("truck_list"))
        return form_response(request, form, title, invalid=True)
    return form_response(request, form, title)


@role_required(User.Role.ADMIN)
def truck_edit(request, pk):
    truck = get_object_or_404(Truck, pk=pk)
    form = TruckForm(request.POST or None, instance=truck)
    title = "Mashinani tahrirlash"
    if request.method == "POST":
        if form.is_valid():
            changes = form_changes(form)
            form.save()
            if changes:
                AuditLog.record(
                    request.user, AuditLog.Action.UPDATE, "Mashina", truck.pk,
                    f"{truck.name}: {changes}"[:255],
                )
            messages.success(request, "Mashina yangilandi.")
            return form_success(request, reverse("truck_list"))
        return form_response(request, form, title, invalid=True)
    return form_response(request, form, title)


@role_required(User.Role.ADMIN)
def truck_delete(request, pk):
    """Remove a truck. Nothing stores a truck (loads get theirs worked out from kg each
    time), so it simply goes."""
    truck = get_object_or_404(Truck, pk=pk)
    if request.method == "POST":
        name = truck.name
        truck.delete()
        AuditLog.record(request.user, AuditLog.Action.DELETE, "Mashina", pk, f"{name} o'chirildi")
        messages.success(request, f"“{name}” o'chirildi.")
        return form_reload(request, reverse("truck_list"))
    return render_confirm(
        request, "Mashinani o'chirish",
        f"“{truck.name}” ro'yxatdan o'chiriladi. Davom etasizmi?",
        "Ha, o'chirish", confirm_class="btn-danger",
    )


@role_required(User.Role.ADMIN)
def warehouse_edit(request):
    warehouse = Warehouse.load()
    form = WarehouseForm(request.POST or None, instance=warehouse)
    title = "Ombor joylashuvi"
    if request.method == "POST":
        if form.is_valid():
            changes = form_changes(form)
            form.save()
            if changes:
                AuditLog.record(
                    request.user, AuditLog.Action.UPDATE, "Ombor", warehouse.pk,
                    f"Ombor: {changes}"[:255],
                )
            messages.success(request, "Ombor joylashuvi saqlandi.")
            return form_success(request, reverse("truck_list"))
        return form_response(request, form, title, invalid=True)
    return form_response(request, form, title)


# --- Delivery: loads (yuk) and their route ----------------------------------------
# Sellers put a load together the day before: stops (a client, why the truck goes —
# deliver, collect money, or both) with the products agreed on the call. On delivery
# day kg is entered once weighed, and ✓ turns a stop into a real sale. The route is
# suggested by crm/routing.py, by road when OpenRouteService is set up (crm/road.py);
# trucks are chosen by the system from kg — estimated from past sales until weighed —
# following the load's strategy. Design: docs/specs/2026-11-08-loads-to-sales.md.

#: Truck 1 / truck 2 colours on the map and the route cards — CSS custom properties,
#: so the pins follow the light/dark theme like everything else.
ROUTE_COLORS = ("--accent", "--violet")


#: Days the load pages accept — anything outside is a typo or a crafted URL, and
#: the far ends would overflow the ±1 day arrows.
LOAD_FIRST_DAY, LOAD_LAST_DAY = date(2000, 1, 1), date(2099, 12, 31)


def _load_day(value):
    """The day asked for (`sana`), or today when it is missing or out of range."""
    day = _parse_date(value)
    return day if day and LOAD_FIRST_DAY <= day <= LOAD_LAST_DAY else timezone.localdate()


def _load_url(load):
    return reverse("load_detail", args=[load.pk])


def _route_tab_qs(params):
    """"?tur=truck" when the route was opened on «Mashinada», else "" — the route shows
    on «Hammasi» and «Mashinada» only, and its buttons come back to that same tab."""
    tab, _ = _day_tabs(params)
    return "?tur=truck" if tab == "truck" else ""


def _route_back(request, load):
    """Where a route button comes back to: the day with its route open, on the tab it
    was pressed on (the route's forms post to `_load_url` + `_route_tab_qs`)."""
    tab_qs = _route_tab_qs(request.GET)
    return _load_url(load) + (f"{tab_qs}&marshrut=1" if tab_qs else "?marshrut=1")


def _load_list_url(day):
    return f"{reverse('load_list')}?sana={day.isoformat()}"


def _may_edit_stop(user, item):
    """Sellers add, edit, remove and confirm only their own clients' stops; admins
    and managers any. A stop already turned into a sale is locked for everyone."""
    return item.sale_id is None and (user.can_see_all_records or item.client.owner_id == user.pk)


def _may_change_load(user, load):
    """The day's Yuk itself (its date, deleting it, «Jo'natish» for its trucks):
    admins/managers only. The Yuk is made by whoever adds the day's first client and
    holds every seller's clients, so its "creator" is no owner of it."""
    return user.can_see_all_records


def load_list(request):
    """Yetkazish: the day's page (`_render_day`)."""
    return _render_day(request, _load_day(request.GET.get("sana")))


def _may_set_status(user, item):
    """Who moves a stop along (method, status): admins/managers, or the client's own
    seller. Unlike the stop's contents, this stays open after ✓ — the sale is made
    before the goods have left."""
    return user.can_see_all_records or item.client.owner_id == user.pk


UZ_WEEKDAYS = ["Dushanba", "Seshanba", "Chorshanba", "Payshanba", "Juma", "Shanba", "Yakshanba"]


def _day_label(day):
    """"Ertaga · Seshanba, 10.11" — how the move dialog names a day."""
    today = timezone.localdate()
    near = {today - timedelta(days=1): "Kecha", today: "Bugun", today + timedelta(days=1): "Ertaga",
            today + timedelta(days=2): "Indinga"}.get(day)
    plain = f"{UZ_WEEKDAYS[day.weekday()]}, {day:%d.%m}"
    return f"{near} · {plain}" if near else f"{plain}.{day:%Y}"


def load_move(request, pk):
    """«Boshqa kunga»: a dialog to move clients off this load, for the unexpected
    day (a truck broke down, a client wasn't there). Who — the clients this user may
    edit, the one it was opened from already ticked; where — a new load tomorrow, a
    load already planned, or a new load on another date. A client goes with its
    products, prices and any kg — or only some of its products (the unticked ones
    stay: the order is divided between the days). It joins the end of a saved order
    there and loses its truck choice here. A client already in the target load gets
    the products added to its stop there; when that stop is already a sale, it goes
    in as a row of its own (in the day's next Yuk — a client is once per Yuk)."""
    load = get_object_or_404(Load, pk=pk)
    items = [i for i in _load_items(load, request.user) if i.editable]
    # Opened from a client's own row: that client's order only, not the whole day.
    only = request.GET.get("mijoz", "") if request.method != "POST" else request.POST.get("faqat", "")
    if _DIGITS.fullmatch(only):
        items = [i for i in items if str(i.pk) == only]
    if not items:
        raise PermissionDenied
    tomorrow = max(load.date, timezone.localdate()) + timedelta(days=1)
    # One card per day — the day is the Yuk (a day with two Yuk shows as one, joining
    # its first); not the day it is on already.
    by_day = {}
    for t in (Load.objects.filter(date__gte=min(load.date, timezone.localdate()))
              .exclude(date=load.date).annotate(n=Count("items")).order_by("date", "created_at")):
        if t.date in by_day:
            by_day[t.date].n += t.n
        else:
            by_day[t.date] = t
    targets = list(by_day.values())[:12]
    for t in targets:
        t.label = _day_label(t.date)
    single = items[0] if _DIGITS.fullmatch(only) else None
    context = {"load": load, "items": items, "targets": targets, "single": single,
               "tomorrow_planned": any(t.date == tomorrow for t in targets),
               "tomorrow": tomorrow, "tomorrow_label": _day_label(tomorrow),
               "title": f"{single.client.name} — boshqa kunga" if single else "Boshqa kunga o'tkazish"}

    for item in items:
        # Products already sold stay where they are; only the rest can move.
        item.has_sold = any(l.sale_id for l in item.line_list)
        item.line_list = [l for l in item.line_list if not l.sale_id]
        item.roll_sum = sum(l.rolls for l in item.line_list)

    def again(error, picked, target, day, lines=()):
        # A ticked client has all its products ticked; otherwise the ones ticked.
        for item in items:
            item.picked = str(item.pk) in picked
            for line in item.line_list:
                line.picked = item.picked or str(line.pk) in lines
        context.update(error=error, picked=picked, target=target, other_day=day)
        template = "crm/_load_move_modal.html" if is_ajax(request) else "crm/load_move.html"
        return render(request, template, context, status=422 if error and is_ajax(request) else 200)

    if request.method != "POST":
        first = request.GET.get("mijoz", "")
        # A load already planned for tomorrow is the likely place; else a new one.
        planned = next((t for t in targets if t.date == tomorrow), None)
        return again("", {first} if first else set(),
                     str(planned.pk) if planned else "tomorrow", "")

    picked = set(request.POST.getlist("move"))
    picked_lines = set(request.POST.getlist("line"))
    target_raw = request.POST.get("target", "")
    # «Qolganini ertaga» on the day page: this client's unsold products, to tomorrow.
    if _DIGITS.fullmatch(request.POST.get("ertaga", "")):
        picked, target_raw = {request.POST["ertaga"]}, "tomorrow"
    other_raw = request.POST.get("sana", "")
    # What goes: whole stops, and parts of stops (some of their products).
    whole, parts = [], []
    for item in items:
        if str(item.pk) in picked:
            if item.has_sold:
                # Part of it is sold: the unsold products go, the stop stays.
                if item.line_list:
                    parts.append((item, list(item.line_list)))
            else:
                whole.append(item)
            continue
        lines = [l for l in item.line_list if str(l.pk) in picked_lines]
        if not lines:
            continue
        if len(lines) == len(item.line_list) and not item.collects and not item.has_sold:
            whole.append(item)  # every product of a delivery: the stop itself goes
        else:
            parts.append((item, lines))

    def refuse(error, target=target_raw):
        return again(error, picked, target, other_raw, picked_lines)

    if not whole and not parts:
        return refuse("Nimani o'tkazish kerak — mijozni yoki uning mahsulotini belgilang.")
    target, day = None, None
    if target_raw == "tomorrow":
        day = tomorrow
    elif target_raw == "other":
        day = _parse_date(other_raw)
        if not day or not LOAD_FIRST_DAY <= day <= LOAD_LAST_DAY:
            return refuse("Sanani tanlang.")
    elif _DIGITS.fullmatch(target_raw):
        target = Load.objects.filter(pk=int(target_raw)).exclude(pk=load.pk).first()
        if target is None:
            return refuse("Bu yuk endi yo'q — boshqasini tanlang.", "tomorrow")
    else:
        return refuse("Qayerga o'tkazishni tanlang.", "tomorrow")

    moved = []
    with transaction.atomic():
        if target is None:
            # The day is the Yuk: a day that already has one is joined, not split.
            target = Load.objects.filter(date=day).exclude(pk=load.pk).order_by("created_at").first()
        if target is None:
            target = Load.objects.create(date=day, created_by=request.user, strategy=load.strategy,
                                         note=f"Yuk #{load.pk} ({load.date:%d.%m.%Y}) dan o'tkazilgan")
            AuditLog.record(request.user, AuditLog.Action.CREATE, "Yuk", target.pk,
                            f"Yuk #{target.pk} ({target.date:%d.%m.%Y}) yaratildi — "
                            f"Yuk #{load.pk} dan o'tkazish uchun")
        there = {i.client_id: i for i in target.items.select_for_update()}
        position = [(target.items.aggregate(m=Max("position"))["m"] or 0) if target.ordered_at else None]

        def next_position():
            if position[0] is None:
                return None
            position[0] += 1
            return position[0]

        for item, lines in [(i, list(i.line_list)) for i in whole] + parts:
            is_whole = item in whole
            existing = there.get(item.client_id)
            dest = target
            if existing is not None and existing.sale_id:
                # Already sold there: this is another order of that day — a row of
                # its own, in the day's next Yuk.
                dest, made = _free_load(target.date, item.client, request.user,
                                        note=f"Yuk #{load.pk} ({load.date:%d.%m.%Y}) dan o'tkazilgan")
                if made:
                    AuditLog.record(request.user, AuditLog.Action.CREATE, "Yuk", dest.pk,
                                    f"Yuk #{dest.pk} ({dest.date:%d.%m.%Y}) yaratildi — "
                                    f"Yuk #{load.pk} dan o'tkazish uchun")
                existing = None
            line_pks = [l.pk for l in lines]
            if existing is not None:
                # Already going that day: the products join its stop there.
                LoadLine.objects.filter(pk__in=line_pks).update(item=existing)
                carried = item.purpose if is_whole else LoadItem.Purpose.DELIVER
                existing.purpose = _joined_purpose(existing.purpose, carried)
                existing.save(update_fields=["purpose"])
                if is_whole:
                    item.delete()
            elif is_whole:
                # «Zarur» was for that day's trip: on another day it starts unmarked.
                LoadItem.objects.filter(pk=item.pk, load=load, sale__isnull=True).update(
                    load=dest, position=next_position(), route_group=None, money_car=False,
                    urgent_at=None)
                # Loaded or on the way today, it isn't on another day: it starts over
                # there (an order waiting for stock stays one).
                LoadItem.objects.filter(pk=item.pk, status__in=[
                    LoadItem.Status.LOADING, LoadItem.Status.SENT]).update(status=LoadItem.Status.NEW)
            else:
                new_stop = LoadItem.objects.create(
                    load=dest, client=item.client, purpose=LoadItem.Purpose.DELIVER,
                    method=item.method, position=next_position(), location=item.location)
                if dest == target:
                    there[item.client_id] = new_stop
                LoadLine.objects.filter(pk__in=line_pks).update(item=new_stop)
            if not is_whole and len(lines) == len(item.line_list) and not item.has_sold:
                # «Yetkazish + pul olish» with every product gone: only the money is left.
                item.purpose = LoadItem.Purpose.COLLECT
                item.save(update_fields=["purpose"])
            if item.has_sold:
                _close_if_all_sold(item)  # only the sold ones stayed: sold as a whole
            moved.append(item.client.name if is_whole else
                         f"{item.client.name} ({', '.join(l.product.name for l in lines)})")
        if moved:
            AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", load.pk,
                            f"Yuk #{load.pk}: Yuk #{target.pk} ({target.date:%d.%m.%Y}) ga "
                            f"o'tkazildi — {'; '.join(moved)}"[:255])
            AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", target.pk,
                            f"Yuk #{target.pk}: Yuk #{load.pk} ({load.date:%d.%m.%Y}) dan "
                            f"o'tkazildi — {'; '.join(moved)}"[:255])
    if moved:
        split = len(parts)
        messages.success(request, f"{len(moved)} ta mijoz Yuk #{target.pk} ({target.date:%d.%m.%Y}) "
                                  f"ga o'tkazildi" + (f", {split} tasi qisman." if split else "."))
    if request.POST.get("ertaga"):
        return redirect(_day_url(request, load.date) + f"#stop-{request.POST['ertaga']}")
    return form_success(request, _load_url(load))


def _close_if_all_sold(item):
    """A stop whose every product is sold (the rest moved away) is sold as a whole and
    finished: locked, «Sotildi», «Yetkazildi» — so it isn't carried to the next day as
    well (its unsold products already went)."""
    sales = list(item.lines.values_list("sale_id", flat=True))
    if sales and all(sales) and not item.sale_id:
        item.sale_id = max(sales)
        item.status = LoadItem.Status.DONE
        item.save(update_fields=["sale", "status"])


def _joined_purpose(a, b):
    """One stop doing what two did: it delivers if either did, collects if either did."""
    delivers = any(p != LoadItem.Purpose.COLLECT for p in (a, b))
    collects = any(p != LoadItem.Purpose.DELIVER for p in (a, b))
    if delivers and collects:
        return LoadItem.Purpose.BOTH
    return LoadItem.Purpose.DELIVER if delivers else LoadItem.Purpose.COLLECT


def load_create(request):
    """«Yangi yuk» (an old link or button): the day is the Yuk now, so this is the
    day's page — clients are added there with «Mijoz qo'shish», and the day's Yuk is
    made only when the first one is (nothing is written here, so leaving the page
    leaves no empty Yuk behind)."""
    if request.method == "POST" and request.POST.get("action") == "items":
        return load_day_save(request)  # an old draft page's «Saqlash»
    day = _load_day(request.POST.get("sana") if request.method == "POST" else request.GET.get("sana"))
    return redirect(_load_list_url(day))


def load_edit(request, pk):
    load = get_object_or_404(Load, pk=pk)
    if not _may_change_load(request.user, load):
        raise PermissionDenied
    form = LoadForm(request.POST or None, instance=load)
    title = f"Yuk #{load.pk}"
    if request.method == "POST":
        if form.is_valid():
            changes = form_changes(form)
            form.save()
            if changes:
                AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", load.pk,
                                f"Yuk #{load.pk}: {changes}"[:255])
            messages.success(request, "Yuk yangilandi.")
            return form_success(request, _load_url(load))
        return form_response(request, form, title, invalid=True)
    return form_response(request, form, title)


def load_delete(request, pk):
    """Delete a load — not once any stop has become a sale: those sales belong to
    this delivery, and the record of it should stay."""
    load = get_object_or_404(Load, pk=pk)
    if not _may_change_load(request.user, load):
        raise PermissionDenied
    if load.items.filter(Q(sale__isnull=False) | Q(lines__sale__isnull=False)).exists():
        messages.error(request, "Bu yukda sotuvga aylangan mijozlar bor — yukni o'chirib bo'lmaydi.")
        return form_reload(request, _load_url(load))
    if request.method == "POST":
        day = load.date
        load.delete()
        AuditLog.record(request.user, AuditLog.Action.DELETE, "Yuk", pk,
                        f"Yuk #{pk} ({day:%d.%m.%Y}) o'chirildi")
        messages.success(request, f"Yuk #{pk} o'chirildi.")
        return form_success(request, _load_list_url(day))
    return render_confirm(
        request, "Yukni o'chirish",
        f"Yuk #{load.pk} va undagi {load.items.count()} ta mijoz o'chiriladi. Davom etasizmi?",
        "Ha, o'chirish", confirm_class="btn-danger",
    )


#: Limits on what a load accepts — inside the database columns (a 32-bit rulon
#: count, kg as numeric(12, 3), price as numeric(14, 2)) and well past anything real.
ROLLS_MAX = 100_000
KG_MAX = Decimal("999999999.999")
PRICE_MAX = Decimal("999999999999.99")
#: Stops in one load: the road service takes 59 points per request (the warehouse
#: plus 58 stops), and it keeps the truck split quick.
LOAD_MAX_ITEMS = 58
#: A product row's boxes as posted (new_…, addline_<stop>_…, newline_<key>_…).
ROW_FIELDS = ("product", "rolls", "price", "size", "micron")
#: What a saved line's boxes change.
LINE_FIELDS = ("rolls", "price", "kg", "size", "micron")
#: Product lines on one stop.
STOP_MAX_LINES = 30
_DIGITS = re.compile(r"[0-9]+")
_KG = re.compile(r"[0-9]+(?:\.[0-9]{1,3})?")
_PRICE = re.compile(r"[0-9]+(?:\.[0-9]{1,2})?")


def _squeeze(raw):
    """Typed text without the spaces people use to group digits ("1 000")."""
    return re.sub(r"[\s  ]", "", raw or "")


def _whole_rolls(raw):
    """A rulon count typed into a box: None for an empty box, an int from 1 to
    ROLLS_MAX, or ValueError for anything else — "3.5", "+5", "1_000", "1e3" and
    non-Latin digits included."""
    raw = _squeeze(raw)
    if not raw:
        return None
    if not _DIGITS.fullmatch(raw):
        raise ValueError(raw)
    rolls = int(raw)
    if not 1 <= rolls <= ROLLS_MAX:
        raise ValueError(raw)
    return rolls


def _kg_value(raw):
    """Kg typed into a box: None for an empty box, a Decimal above 0 with at most
    three decimals (comma or point) up to KG_MAX, or ValueError — "1e3", "0" and
    "12.3456" included. The box is a calculator too: "50+48,5+51" is their sum
    (weighed roll by roll); every part must be a number like the above."""
    raw = _squeeze(raw).replace(",", ".")
    if not raw:
        return None
    parts = [p for p in raw.split("+") if p]
    if not parts or not all(_KG.fullmatch(p) for p in parts):
        raise ValueError(raw)
    kg = sum((Decimal(p) for p in parts), Decimal("0"))
    if not Decimal("0") < kg <= KG_MAX:
        raise ValueError(raw)
    return kg


def _price_value(raw):
    """A price per kg typed into a box ("15 000", "15000,50"): a Decimal from 0 to
    PRICE_MAX with at most two decimals, or ValueError. Empty is an error too — every
    line has a price (it starts from the product's)."""
    raw = _squeeze(raw).replace(",", ".")
    if not raw or not _PRICE.fullmatch(raw):
        raise ValueError(raw)
    price = Decimal(raw)
    if price > PRICE_MAX:
        raise ValueError(raw)
    return price


def _new_line_price(raw, product, row):
    """The price on a new product row: as typed, or the product's catalogue price
    when the box is left empty. A wrong price marks the row's box (`price_bad`)."""
    if not (raw or "").strip():
        return product.price if product else None
    try:
        return _price_value(raw)
    except (ValueError, ArithmeticError):
        row["price_bad"] = True
        return None


#: Suggestions under the Metr / Mikron boxes — the values on most receipts. Anything
#: else may still be typed ("240СМ", "05-08" are real).
SIZE_SUGGESTIONS = ["1,5м", "2м", "6м"]
MICRON_SUGGESTIONS = ["015", "01", "08", "06", "05", "04", "03", "02"]
#: The products picked most, at the top of the day page's product lists in this
#: order; every other product follows by name.
PRODUCT_PICK_FIRST = ("ОҚ", "ҚОРА", "КЎК")
VARIANT_MAX = 20


def _pick_ordered_products():
    """Active products for the day page's pickers: ОҚ, ҚОРА, КЎК first, then the rest
    by name."""
    rank = {name: i for i, name in enumerate(PRODUCT_PICK_FIRST)}
    return sorted(Product.objects.filter(is_active=True),
                  key=lambda p: (rank.get(p.name.strip().upper(), len(rank)), p.name))
_BARE_METRES = re.compile(r"[0-9]+(?:[.,][0-9]+)?")


def _variant_value(raw, has_it, metres=False):
    """Metr or mikron as typed, on one line. Empty for a product that doesn't come
    in it — a value left in a greyed box is not kept. A bare number of metres gets
    its unit the way receipts write it: "1.5" → "1,5м". Too long → ValueError."""
    value = " ".join((raw or "").split())
    if not has_it:
        return ""
    if len(value) > VARIANT_MAX:
        raise ValueError("too long")
    if metres and _BARE_METRES.fullmatch(value):
        value = value.replace(".", ",") + "м"
    return value


def _read_product_row(raw, product_of, label, problems):
    """One product row typed under a stop (`raw` = product, rolls, price, size,
    micron as posted). Returns (row, line): `row` keeps the boxes as typed with the
    wrong ones marked, `line` is (product, rolls, price, size, micron) — or None for
    an untouched row or a wrong one (then `problems` says why)."""
    raw_product, raw_rolls, raw_price, raw_size, raw_micron = raw
    row = {"product": raw_product, "rolls": raw_rolls, "price": raw_price,
           "size": raw_size, "micron": raw_micron,
           "product_bad": False, "rolls_bad": False, "price_bad": False,
           "size_bad": False, "micron_bad": False}
    if not raw_product and not raw_rolls:
        return row, None  # untouched (a price alone is only ever the auto-filled one)
    product = product_of(raw_product)
    try:
        rolls = _whole_rolls(raw_rolls)
    except ValueError:
        rolls = None
    price = _new_line_price(raw_price, product, row)
    variants = {}
    for key, has_it, word in (("size", product is not None and product.has_size, "metr"),
                              ("micron", product is not None and product.has_micron, "mikron")):
        try:
            variants[key] = _variant_value(row[key], has_it, metres=key == "size")
        except ValueError:
            row[f"{key}_bad"] = True
            problems.append(f"{label} — {word} {VARIANT_MAX} belgidan uzun")
    if product is None:
        row["product_bad"] = True
        problems.append(f"{label} — mahsulot tanlanmagan")
    if not rolls:
        row["rolls_bad"] = True
        problems.append(f"{label} — rulon soni")
    if row["price_bad"]:
        problems.append(f"{label} — narx")
    if any(row[k] for k in ("product_bad", "rolls_bad", "price_bad", "size_bad", "micron_bad")):
        return row, None
    return row, (product, rolls, price, variants["size"], variants["micron"])


#: A new row's key names its extra product rows (newline_<key>_…); no page has more.
NEW_KEY = re.compile(r"[0-9]{1,4}")


def _plain(value):
    """A Decimal as the box shows it: "160", "340.5" — never "160.000000" or "160,000"."""
    return f"{value.normalize():f}" if value is not None else ""


def _post_rows(request, *names):
    """Parallel lists posted under `names`, as rows of stripped strings. Uneven lists
    are padded with "" rather than cut short: a part missing from a row (an older
    page without a box, a crafted post) reads as empty and is judged like any empty
    box, instead of the whole row silently vanishing."""
    lists = [request.POST.getlist(n) for n in names]
    return [tuple(v.strip() for v in row) for row in zip_longest(*lists, fillvalue="")]


def _shop_of(client, raw):
    """The do'kon a posted `place` names: None for the main joylashuv (empty), the
    ClientLocation when it is this client's, False when it isn't."""
    if not raw:
        return None
    return next((s for s in client.shops if str(s.pk) == raw), False)


def _shop_choices(client):
    """[(value, label)] of a client's places for a «Do'kon» box — the main joylashuv
    ("") first, then each other do'kon — or [] when the client has only the one."""
    shops = client.shops
    if not shops:
        return []
    main = "Asosiy" + (f" — {client.location_note}" if client.location_note else "")
    return [("", main)] + [(str(s.pk), s.note or f"{n}-do'kon")
                           for n, s in enumerate(shops, start=2)]


def _shop_label(client, shop):
    """A do'kon in words: its note, or «asosiy» for the main joylashuv."""
    if shop is None:
        return "asosiy" + (f" ({client.location_note})" if client.location_note else "")
    return shop.note or shop.coordinates


def _read_load_items(request, load, items, products, target_items=None):
    """Read Yuk tarkibi as posted, without saving anything.

    Stops the user may edit: their purpose, each line's rulon / price / kg (or the
    line removed), and lines added to the stop. Then the new stops below (client,
    purpose, first product and rulon). Every box keeps exactly what was typed and is
    marked if wrong, so a failed save can show the page again as it was left.
    `items` are every stop the page shows (the later days' orders included);
    `target_items` the stops of the day the new clients go to — a client already
    there may be added again (a second order that day): it gets a row of its own,
    and `plan["again"]` names it (defaults to `items`).
    Returns (plan, problems) — `plan` lists the writes for `_save_load_items`."""
    user = request.user
    plan = {"stops": [], "lines": [], "drop": [], "add": [], "new": [], "again": [],
            "places": []}
    problems = []
    if target_items is None:
        target_items = items

    def product_of(raw):
        return products.get(int(raw)) if _DIGITS.fullmatch(raw or "") else None

    posted = set(request.POST.keys())
    for item in items:
        if not item.editable:
            continue
        name = item.client.name
        # Which do'kon («Do'kon», only for a client with more than one): read on its
        # own — a stop whose shop alone was changed sends nothing else.
        raw_place = request.POST.get(f"place_{item.pk}")
        if raw_place is not None:
            item.place_input = raw_place
            shop = _shop_of(item.client, raw_place)
            if shop is False:
                item.place_bad = True
                problems.append(f"{name} — do'kon")
            elif shop != item.location:
                plan["places"].append((item, shop))
        # Only the clients the page sent anything for are read, and of those only the
        # boxes it sent: a box not sent keeps what is saved. So a page opened a while
        # ago can't put its old values over what someone else typed since, and one
        # client's wrong box can't stop another client's save.
        line_keys = {f"{f}_{line.pk}" for line in item.line_list
                     for f in ("rolls", "price", "kg", "size", "micron", "product", "drop")}
        sent = posted & line_keys
        adding = any(k.startswith(f"addline_{item.pk}_") for k in posted)
        raw_purpose = request.POST.get(f"purpose_{item.pk}")
        if raw_purpose is None:
            if not sent and not adding:
                continue  # nothing sent for this client (or it was added since)
            raw_purpose = item.purpose
        if raw_purpose not in LoadItem.Purpose.values:
            item.purpose_bad = True
            problems.append(f"{name} — maqsad")
            continue
        item.purpose_input = raw_purpose
        delivers = raw_purpose != LoadItem.Purpose.COLLECT
        kept = 0
        for line in item.line_list:
            if line.sale_id:
                kept += 1  # sold on its own: locked, but still on the stop
                continue
            line.rolls_input = request.POST.get(f"rolls_{line.pk}", line.rolls_input)
            line.price_input = request.POST.get(f"price_{line.pk}", line.price_input)
            line.kg_input = request.POST.get(f"kg_{line.pk}", line.kg_input)
            line.size_input = request.POST.get(f"size_{line.pk}", line.size_input)
            line.micron_input = request.POST.get(f"micron_{line.pk}", line.micron_input)
            line.product_input = request.POST.get(f"product_{line.pk}", line.product_input)
            if request.POST.get(f"drop_{line.pk}"):
                line.dropped = True
                plan["drop"].append(line)
                continue
            kept += 1
            values = {}
            # The product may be changed too; its metr/mikron then follow the new one.
            product = product_of(line.product_input) if f"product_{line.pk}" in sent else line.product
            if product is None:
                line.product_bad = True
                problems.append(f"{name}, {line.product.name} — mahsulot tanlanmagan")
                product = line.product
            for field, parse in (("rolls", _whole_rolls), ("price", _price_value), ("kg", _kg_value)):
                if f"{field}_{line.pk}" not in sent:
                    values[field] = getattr(line, field)  # not sent: stays as saved
                    continue
                try:
                    values[field] = parse(getattr(line, f"{field}_input"))
                    if field == "rolls" and values[field] is None:
                        raise ValueError("empty")
                except (ValueError, ArithmeticError):
                    setattr(line, f"{field}_bad", True)
                    problems.append(f"{name}, {line.product.name} — {dict(rolls='rulon', price='narx', kg='kg')[field]}")
            for field, has_it, word in (("size", product.has_size, "metr"),
                                        ("micron", product.has_micron, "mikron")):
                if f"{field}_{line.pk}" not in sent and product == line.product:
                    values[field] = getattr(line, field)
                    continue
                try:
                    values[field] = _variant_value(getattr(line, f"{field}_input"), has_it,
                                                   metres=field == "size")
                except ValueError:
                    setattr(line, f"{field}_bad", True)
                    problems.append(f"{name}, {line.product.name} — {word} {VARIANT_MAX} belgidan uzun")
            if len(values) == 5 and (tuple(values[f] for f in LINE_FIELDS) != tuple(
                    getattr(line, f) for f in LINE_FIELDS) or product != line.product):
                values["product"] = product
                plan["lines"].append((line, values))
        added = []
        for raw in _post_rows(request, *(f"addline_{item.pk}_{f}" for f in ROW_FIELDS)):
            row, line = _read_product_row(raw, product_of, f"{name} (yangi mahsulot)", problems)
            added.append(row)
            if line:
                plan["add"].append((item, *line))
                kept += 1
        item.added_input = added
        if delivers and not kept:
            item.purpose_bad = True
            problems.append(f"{name} — yetkazish uchun kamida bitta mahsulot kerak "
                            f"(yoki maqsadni «Pul olish» qiling)")
        if not delivers and kept:
            item.purpose_bad = True
            problems.append(f"{name} — «Pul olish»da mahsulot bo'lmaydi: mahsulotlarni olib tashlang")
        if raw_purpose != item.purpose:
            plan["stops"].append((item, raw_purpose))

    # Already on that day (not cancelled): added again, as a row of its own — only
    # said in the message, so a second order isn't typed in by mistake unnoticed.
    in_load = {i.client_id for i in target_items if i.status != LoadItem.Status.CANCEL}
    picked = set()
    posted_new = []
    rows = _post_rows(request, "new_client", "new_purpose", "new_key", "new_method", "new_place",
                      *(f"new_{f}" for f in ROW_FIELDS))
    for n, (raw_client, raw_purpose, raw_key, raw_method, raw_place, *first) in enumerate(rows,
                                                                                       start=1):
        # How it leaves, picked as the client is added; our truck when not said.
        method = raw_method if raw_method in LoadItem.Method.values else LoadItem.Method.TRUCK
        row = {"client": raw_client, "purpose": raw_purpose or LoadItem.Purpose.DELIVER,
               "method": method, "place": raw_place,
               "key": raw_key if NEW_KEY.fullmatch(raw_key) else str(n), "client_bad": False}
        posted_new.append(row)
        # The first product sits on the row itself; «+ Mahsulot» adds more under it,
        # posted as newline_<key>_… so they stay with their client.
        raws = [tuple(first)]
        if NEW_KEY.fullmatch(raw_key):
            raws += _post_rows(request, *(f"newline_{raw_key}_{f}" for f in ROW_FIELDS))
        typed = [r for r in raws if r[0] or r[1]]
        if not raw_client and not typed:
            row.update(_read_product_row(raws[0], product_of, "", [])[0])
            row["extra"] = []
            continue  # an untouched empty row
        clients = Client.objects.all() if user.can_see_all_records else Client.objects.filter(owner=user)
        client = clients.filter(pk=raw_client).first() if _DIGITS.fullmatch(raw_client) else None
        label = client.name if client else f"{n}-yangi qator"
        # The do'kon picked in the row; one that isn't this client's (the client was
        # changed after picking it) is the main joylashuv rather than an error. One
        # client may be in two rows for two of their do'konlar — not twice for one.
        shop = (_shop_of(client, raw_place) or None) if client else None
        if client is None:
            row["client_bad"] = True
            problems.append(f"{n}-yangi qator — mijoz tanlanmagan")
        elif (client.pk, shop) in picked:
            row["client_bad"] = True
            if client.shops:
                problems.append(f"{client.name} bir do'kon bilan ikki qatorda tanlangan — "
                                f"boshqa do'konni tanlang yoki bitta qatorga «+ Mahsulot» "
                                f"bilan qo'shing")
            else:
                problems.append(f"{client.name} ikki qatorda tanlangan — bitta qatorga "
                                f"«+ Mahsulot» bilan qo'shing")
        purpose = row["purpose"] if row["purpose"] in LoadItem.Purpose.values else LoadItem.Purpose.DELIVER
        before = len(problems)
        lines, product_rows = [], []
        for raw in raws:
            prow, line = _read_product_row(raw, product_of, label, problems)
            product_rows.append(prow)
            if line:
                lines.append(line)
        if purpose == LoadItem.Purpose.COLLECT:
            del problems[before:]  # no product is wanted here at all
            lines = []
            for prow in product_rows:
                for key in ("product", "rolls", "price"):
                    prow[f"{key}_bad"] = bool(prow[key])
            if any(any(r[:3]) for r in raws):
                problems.append(f"{label} — «Pul olish»da mahsulot bo'lmaydi")
        elif not typed:
            # A delivery needs a product: the empty first row is what's wrong.
            product_rows[0]["product_bad"] = product_rows[0]["rolls_bad"] = True
            problems.append(f"{label} — mahsulot tanlanmagan")
        if len(lines) > STOP_MAX_LINES:
            problems.append(f"{label} — bitta mijozga ko'pi bilan {STOP_MAX_LINES} ta mahsulot")
        row.update(product_rows[0])
        # Empty extra rows are dropped from the echo; a typed one comes back as typed.
        row["extra"] = [r for raw, r in zip(raws[1:], product_rows[1:]) if any(raw)]
        if client and not row["client_bad"] and len(problems) == before:
            picked.add((client.pk, shop))
            plan["new"].append((client, purpose, lines, method, shop))
            if client.pk in in_load:
                plan["again"].append(client.name)
    if len(target_items) + len(plan["new"]) > LOAD_MAX_ITEMS:
        problems.append(f"bitta yukda ko'pi bilan {LOAD_MAX_ITEMS} ta mijoz bo'ladi — "
                        f"qolganini boshqa yukka qo'shing")
    for item in items:
        if item.editable and len([l for l in item.line_list if not getattr(l, "dropped", False)]) \
                + sum(1 for added in plan["add"] if added[0] is item) > STOP_MAX_LINES:
            problems.append(f"{item.client.name} — bitta mijozga ko'pi bilan {STOP_MAX_LINES} ta mahsulot")
    return plan, posted_new, problems


def _write_load_plan(load, plan, user):
    """Apply what `_read_load_items` read, in one transaction (the caller's).

    A new client already on `load` (a second or third order of the day) gets a row
    of its own in the day's next Yuk — a client is once per Yuk, and the day page
    shows every Yuk of the date as one. `plan["homes"]` gets the Yuk each new client
    went into, `plan["made"]` the Yuk made for that."""
    for item, purpose in plan["stops"]:
        item.purpose = purpose
        item.save(update_fields=["purpose"])
    for item, shop in plan["places"]:
        item.location = shop
        item.save(update_fields=["location"])
    for line in plan["drop"]:
        line.delete()
    for line, values in plan["lines"]:
        for field in LINE_FIELDS:
            setattr(line, field, values[field])
        line.product = values["product"]
        line.save(update_fields=[*LINE_FIELDS, "product"])
    for item, *line in plan["add"]:
        _create_load_line(item, line)
    position = ((LoadItem.objects.filter(load__date=load.date).aggregate(m=Max("position"))["m"] or 0)
                if load.ordered_at else None)
    plan["homes"], plan["made"] = [], set()
    # (Only read when someone is added: the day's Yuk may not be saved otherwise.)
    taken = set(load.items.values_list("client_id", flat=True)) if plan["new"] else set()
    for client, purpose, lines, method, shop in plan["new"]:
        if position is not None:
            position += 1
        home = load
        if client.pk in taken:
            home, made = _free_load(load.date, client, user)
            if made:
                plan["made"].add(home.pk)
        # A second row for the same client in this one save (another do'kon) goes into
        # the day's next Yuk: a client is once per Yuk.
        taken.add(client.pk)
        item = LoadItem.objects.create(load=home, client=client, purpose=purpose, position=position,
                                       method=method, location=shop)
        plan["homes"].append(home.pk)
        for line in lines:
            _create_load_line(item, line)


def _create_load_line(item, line):
    product, rolls, price, size, micron = line
    LoadLine.objects.create(item=item, product=product, rolls=rolls, price=price,
                            size=size, micron=micron)


def _plan_summary(load, plan):
    """What a save changed, per Yuk — {load_pk: [parts]}: a client's changes under
    its own Yuk (the later days' orders are edited from today's page too), the new
    clients under the Yuk they went into (`load`, or the day's next one for a client
    already on it)."""
    by_load = {}

    def put(load_id, text):
        by_load.setdefault(load_id, []).append(text)

    for i, _ in plan["stops"]:
        put(i.load_id, f"{i.client.name}: {i.get_purpose_display()}")
    for i, shop in plan["places"]:
        put(i.load_id, f"{i.client.name}: do'kon — {_shop_label(i.client, shop)}")
    for l, v in plan["lines"]:
        put(l.item.load_id, f"{l.item.client.name}, {v['product'].name}: {v['rolls']} rulon"
            + (f" {v['kg']:f} kg" if v["kg"] is not None else ""))
    for l in plan["drop"]:
        put(l.item.load_id, f"{l.item.client.name}, {l.product.name} olib tashlandi")
    for i, p, r, *_ in plan["add"]:
        put(i.load_id, f"{i.client.name} + {p.name} {r} rulon")
    for (c, _, lines, *_), home in zip(plan["new"], plan["homes"]):
        put(home, f"+ {c.name} (" + (", ".join(f"{p.name} {r} rulon" for p, r, *_ in lines)
                                     or "pul olish") + ")")
    return by_load


def _save_load_items(request, load, items, ahead=(), new_load=None, target_items=None):
    """The day form's one save. Nothing is saved if any box is wrong — the page comes
    back with everything as typed and the wrong boxes marked. With `confirm` (the ✓ on
    a stop), that stop then becomes a sale — after the save, so kg typed just before
    pressing ✓ counts.

    `load` is the page's day (its first Yuk — unsaved while the day has none);
    `items` its stops and `ahead` the later days' orders shown under «Buyurtmalar»,
    which are edited from here too. New clients go into `new_load` — the day picked
    in «Mijoz qo'shish», `load` unless another — whose stops are `target_items`. A
    day's Yuk is made only when a client is added to it, so nothing else leaves an
    empty Yuk behind."""
    new_load = new_load or load
    everything = list(items) + list(ahead)
    if len(request.POST.getlist("new_client")) > LOAD_MAX_ITEMS:
        # No real page sends this many rows; don't echo them all back either.
        messages.error(request, f"Bir yo'la ko'pi bilan {LOAD_MAX_ITEMS} ta yangi qator saqlanadi.")
        return redirect(_day_url(request, load.date))
    products = {p.pk: p for p in Product.objects.filter(is_active=True)}
    # Kept products that were since switched off in the catalogue stay pickable on
    # the lines that already have them.
    products.update({l.product_id: l.product for i in everything for l in i.line_list})
    background = request.headers.get("x-requested-with") == "XMLHttpRequest"
    plan, posted_new, problems = _read_load_items(
        request, new_load, everything, products,
        target_items=items if target_items is None else target_items)
    if problems:
        if background:
            return JsonResponse({"ok": False, "problems": problems, "bad": _bad_boxes(everything)},
                                status=400)
        messages.error(request, "Saqlanmadi — qizil kataklarni to'g'rilang: " + "; ".join(problems))
        return _render_day(request, load.date, items, posted_new=posted_new, ahead=ahead)
    created = False
    try:
        with transaction.atomic():
            if new_load.pk is None and plan["new"]:
                new_load.save()  # the day's Yuk, made with its first clients
                created = True
            _write_load_plan(new_load, plan, request.user)
    except (IntegrityError, DatabaseError):
        # Someone else changed this load at the same moment. Nothing was kept.
        if background:
            return JsonResponse({"ok": False, "problems": ["Shu payt boshqa joyda o'zgardi — "
                                                           "sahifani yangilang."], "bad": []},
                                status=409)
        messages.error(request, "Yuk shu payt boshqa joyda o'zgardi — sahifa yangilandi, "
                                "qaytadan kiriting.")
        return redirect(_day_url(request, load.date))
    summary = _plan_summary(new_load, plan)
    for load_pk, parts in summary.items():
        if (created and load_pk == new_load.pk) or load_pk in plan["made"]:
            AuditLog.record(request.user, AuditLog.Action.CREATE, "Yuk", load_pk,
                            f"Yuk #{load_pk} ({new_load.date:%d.%m.%Y}) yaratildi: "
                            f"{', '.join(parts)}"[:255])
        else:
            AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", load_pk,
                            f"Yuk #{load_pk}: {', '.join(parts)}"[:255])
    parts = [p for group in summary.values() for p in group]
    if background:
        # A box saved by itself as it was left — no page, no message.
        return JsonResponse({"ok": True, "saved": bool(parts)})
    confirm = request.POST.get("confirm", "")
    if _DIGITS.fullmatch(confirm):
        return _confirm_stop(request, load, int(confirm))
    confirm_line = request.POST.get("confirm_line", "")
    if _DIGITS.fullmatch(confirm_line):
        line = LoadLine.objects.filter(pk=int(confirm_line), item__load__date=load.date).first()
        if line is None:
            messages.error(request, "Bu mahsulot topilmadi — sahifa yangilandi.")
            return redirect(_day_url(request, load.date))
        return _confirm_stop(request, load, line.item_id, line_pk=line.pk)
    # A step: a button (`quick`, "<stop>:<method>:<status>") or a row's dropdown, whose
    # pick the page puts in `quick_pick` before sending.
    quick = request.POST.get("quick", "") or request.POST.get("quick_pick", "")
    if quick:
        return _quick_status(request, load, everything, quick, saved=bool(parts))
    if plan["new"]:
        other_day = f" — {_day_label(new_load.date)}" if new_load.date != load.date else ""
        # A client with several do'konlar is named with the one each row goes to.
        added = [c.name + (f" ({_shop_label(c, shop)})" if c.shops else "")
                 for c, _, _, _, shop in plan["new"]]
        messages.success(request, f"Qo'shildi{other_day}: {', '.join(added)}.")
        if plan["again"]:
            messages.info(request, f"{', '.join(plan['again'])} — bu kunda oldin ham bor edi: "
                                   f"yana bitta alohida qator bo'lib qo'shildi.")
    elif parts:
        messages.success(request, "Saqlandi.")
    elif request.POST.get("add"):
        messages.info(request, "Mijoz tanlanmagan — hech narsa qo'shilmadi.")
    else:
        messages.info(request, "O'zgarish yo'q.")
    # A product added or removed reloads the page: the row stays open.
    opened = request.POST.get("ochiq", "")
    return redirect(_day_url(request, load.date, opened if _DIGITS.fullmatch(opened) else None))


def _bad_boxes(items):
    """The names of the boxes a refused save marked wrong, for the page to colour."""
    bad = []
    for item in items:
        if getattr(item, "purpose_bad", False):
            bad.append(f"purpose_{item.pk}")
        if getattr(item, "place_bad", False):
            bad.append(f"place_{item.pk}")
        for line in item.line_list:
            bad += [f"{f}_{line.pk}" for f in ("product", "rolls", "price", "kg", "size", "micron")
                    if getattr(line, f"{f}_bad", False)]
    return bad


#: The day page's tabs: its lanes (`tur`) — «Buyurtmalar» (not decided how it leaves,
#: waiting for stock, and the later days), «O'zi olib ketadi» (pickup and Yandex),
#: «Mashinada» — and, under «Hammasi», where they stand (`holat`).
DAY_TABS = [("", "Hammasi", None), ("order", "Buyurtmalar", None),
            ("pickup", "O'zi olib ketadi", None), ("truck", "Mashinada", None)]
#: Tabs that were split before, so their old links still land on the right lane.
DAY_TAB_ALIASES = {"undecided": "order", "yandex": "pickup"}
DAY_STATUS_TABS = [("new", "Kutilmoqda"), ("loading", "Ortilmoqda"), ("sent", "Yo'lda"),
                   ("done", "Yetkazildi"), ("cancel", "Bekor qilindi")]


def _day_tabs(params):
    """The tab and status picked (`tur`, `holat`), checked — unknown values mean none."""
    tab = params.get("tur", "")
    tab = DAY_TAB_ALIASES.get(tab, tab)
    status = params.get("holat", "")
    tab = tab if tab in {t for t, *_ in DAY_TABS} else ""
    status = status if not tab and status in dict(DAY_STATUS_TABS) else ""
    return tab, status


#: The day page's filter — the shared «Filtrlash» drawer: a client, a product (on any
#: of the stop's lines), a seller (the client's; admins/managers only).
DAY_FILTERS = ("client", "product", "rep")


def _day_filters(params, user):
    """The day page's filter, checked: each a pk, or "" for none."""
    filters = {key: params.get(key, "") for key in DAY_FILTERS}
    filters = {key: value if _DIGITS.fullmatch(value or "") else "" for key, value in filters.items()}
    if not user.can_see_all_records:
        filters["rep"] = ""  # a seller sees only their own clients anyway
    return filters


def _day_filter_qs(filters):
    """The filter as "&client=5&rep=2" — to keep it on every link of the day page."""
    return "".join(f"&{key}={value}" for key, value in filters.items() if value)


def _in_day_filter(stop, filters):
    """Whether a stop shows under the filter: its client, its client's seller, and a
    product on one of its lines."""
    if filters["client"] and str(stop.client_id) != filters["client"]:
        return False
    if filters["rep"] and str(stop.client.owner_id) != filters["rep"]:
        return False
    if filters["product"]:
        lines = getattr(stop, "line_list", None)
        if lines is None:
            lines = stop.lines.all()
        return any(str(l.product_id) == filters["product"] for l in lines)
    return True


def _day_url(request, day, opened=None, kg_missing=False, line=None):
    """The day page — on the tab it was sent from, with its filter — optionally with
    one client's row open (and scrolled to), and its empty kg boxes marked when ✓ was
    refused for them."""
    url = _load_list_url(day)
    params = request.POST or request.GET
    tab, status = _day_tabs(params)
    url += (f"&tur={tab}" if tab else "") + (f"&holat={status}" if status else "")
    url += _day_filter_qs(_day_filters(params, request.user))
    # The route was open: it comes back open (drawn afresh), not folded away.
    if params.get("marshrut"):
        url += "&marshrut=1"
    if not opened:
        return url
    url += f"&kgsiz={opened}" if kg_missing else f"&ochiq={opened}"
    if kg_missing and line:
        url += f"&kgline={line}"  # ✓ on one product: only its box is marked
    return url + f"#stop-{opened}"


def _quick_status(request, load, items, raw, saved):
    """A row's step button (Ortilmoqda, Yo'lda, Olib ketdi…) or how-it-leaves button
    (Mashinada, O'zi oladi, Yandex): "<stop>:<method>:<status>". Pressed inside the
    day form, so whatever was typed is saved first and nothing is lost."""
    pk, _, rest = raw.partition(":")
    method, _, status = rest.partition(":")
    item = next((i for i in items if str(i.pk) == pk), None)
    if item is None:
        messages.error(request, "Bu mijoz kunda topilmadi — sahifa yangilandi.")
        return redirect(_day_url(request, load.date))
    if not _may_set_status(request.user, item):
        raise PermissionDenied
    if (method not in LoadItem.Method.values and method != "") or status not in LoadItem.Status.values:
        messages.error(request, f"{item.client.name} — holat noto'g'ri.")
        return redirect(_day_url(request, load.date))
    if (method, status) != (item.method, item.status):
        item.method, item.status = method, status
        item.save(update_fields=["method", "status"])
        label = item.get_method_display() or "usul tanlanmagan"
        AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", item.load_id,
                        f"Yuk #{item.load_id}, {item.client.name}: {label} — {item.status_label}"[:255])
        messages.success(request, f"{item.client.name}: {item.status_label}."
                         + (" Boshqa o'zgarishlar ham saqlandi." if saved else ""))
    elif saved:
        messages.success(request, "Saqlandi.")
    return redirect(_day_url(request, load.date) + f"#stop-{item.pk}")


def _sell_stop_lines(user, item, lines, all_lines, day):
    """A sale of `lines` of the stop, dated `day` — exactly as the sale form would
    make it (`_finish_new_sale`), in the client's seller's name. The lines sold are
    locked; once none of `all_lines` is left unsold the stop is sold as a whole.
    Returns (sale, advance spent, the lines still unsold). The caller holds the row
    lock and has checked the kg and the seller."""
    seller = item.client.owner
    sale = Sale(date=day, client=item.client, sales_rep=seller, entered_by=user,
                debt_term_days=DEFAULT_DEBT_DAYS, note=f"Yuk #{item.load_id}")
    sale.recompute_debt_deadline(commit=False)
    sale.save()
    for line in lines:
        SaleItem.objects.create(
            sale=sale, product=line.product, dimension=Sale.Dimension.KG, weight=line.kg,
            rolls=line.rolls, price=line.price, cost_price=line.product.cost_price,
            size=line.size, micron=line.micron,
        )
    LoadLine.objects.filter(pk__in=[l.pk for l in lines]).update(sale=sale)
    left = [l for l in all_lines if not l.sale_id and l not in lines]
    if not left:
        # Nothing left unsold: the stop is sold (and locked) as a whole.
        item.sale = sale
        item.save(update_fields=["sale"])
    applied = _finish_new_sale(user, sale, seller, summary_extra=f" (Yuk #{item.load_id})")
    return sale, applied, left


def _confirm_stop(request, load, item_pk, line_pk=None):
    """✓: turn a delivery stop — or one product of it (`line_pk`) — into a real sale,
    exactly as the sale form would make it (`_finish_new_sale`). The products sold are
    locked; once none is left unsold the stop is too. The products going need their
    kg first. Run under a row lock, so a double click or a second tab can't make two
    sales.

    The firm's rule: orders are written the day before; on the day they go the kg is
    typed and ✓ makes it THAT day's sale. So ✓ is only for today's clients and the
    sale is dated today — an earlier day's comes to today first (the bell's
    «Bugunga»), a later day's is sold on its day."""
    today = timezone.localdate()
    with transaction.atomic():
        # Any client of the day — the day page holds every Yuk of that date.
        item = (LoadItem.objects.select_for_update().select_related("client", "client__owner", "load")
                .filter(pk=item_pk, load__date=load.date).first())
        if item is None:
            messages.error(request, "Bu mijoz yukda topilmadi — sahifa yangilandi.")
            return redirect(_day_url(request, load.date))
        name = item.client.name
        if item.sale_id:
            messages.info(request, f"“{name}” allaqachon sotuvga aylangan.")
            return redirect(_day_url(request, load.date))
        if not _may_edit_stop(request.user, item):
            raise PermissionDenied
        if item.load.date != today:
            messages.error(request, f"“{name}”: ✓ Sotuvga faqat bugungi ro'yxatda — sotuv ✓ "
                                    f"bosilgan kunning sotuvi bo'ladi. "
                                    + ("Avval «Bugunga» o'tkazing." if item.load.date < today
                                       else f"{item.load.date:%d.%m} kuni sotiladi."))
            return redirect(_day_url(request, load.date, item.pk))
        if item.status == LoadItem.Status.ORDER:
            messages.error(request, f"“{name}”: mahsulot omborda yo'q — kelgach holatini "
                                    f"«Rejada» / «Kutilmoqda» qiling, keyin sotuvga.")
            return redirect(_day_url(request, load.date, item.pk))
        if item.status == LoadItem.Status.CANCEL:
            # Not going after all: selling it would book goods that never left.
            messages.error(request, f"“{name}” bekor qilingan — sotuvga aylantirish uchun "
                                    f"avval holatini qaytaring.")
            return redirect(_day_url(request, load.date, item.pk))
        all_lines = list(item.lines.select_for_update(of=("self",)).select_related("product"))
        lines = [l for l in all_lines if not l.sale_id and (line_pk is None or l.pk == line_pk)]
        if not item.delivers or not lines:
            messages.error(request, f"“{name}”: sotuv uchun mahsulot yo'q"
                                    + (" (allaqachon sotilgan)." if all_lines else "."))
            return redirect(_day_url(request, load.date))
        unweighed = [l.product.name for l in lines if l.kg is None]
        if unweighed:
            messages.error(request, f"“{name}”: avval kg kiriting — {', '.join(unweighed)}.")
            return redirect(_day_url(request, load.date, item.pk, kg_missing=True, line=line_pk))
        seller = item.client.owner
        if seller.role != User.Role.SALES:
            messages.error(request, f"“{name}” sotuvchiga biriktirilmagan — sotuv kimning "
                                    f"nomiga yozilishi noma'lum. Mijozni sotuvchiga o'tkazing.")
            return redirect(_day_url(request, load.date))
        sale, applied, left = _sell_stop_lines(request.user, item, lines, all_lines, today)
    what = name if line_pk is None or not left else f"{name}, {lines[0].product.name}"
    text = f"“{what}” sotuvga aylandi — {sale.total_price:,.0f} so'm."
    if applied > 0:
        text += f" Avansdan {applied:,.0f} so'm yechildi."
    messages.success(request, text)
    return redirect(_day_url(request, load.date, item.pk))


def load_item_delete(request, pk, item_pk):
    item = get_object_or_404(LoadItem.objects.select_related("client", "load"), pk=item_pk, load_id=pk)
    if item.sale_id or item.lines.filter(sale__isnull=False).exists():
        messages.error(request, f"“{item.client.name}” sotuvga aylangan — yukdan olib bo'lmaydi.")
        return form_reload(request, _load_url(item.load))
    if not _may_edit_stop(request.user, item):
        raise PermissionDenied
    if request.method == "POST":
        name = item.client.name
        item.delete()
        AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", pk,
                        f"Yuk #{pk}: {name} olib tashlandi")
        messages.success(request, f"“{name}” olib tashlandi.")
        return form_reload(request, _load_url(item.load))
    return render_confirm(
        request, "Mijozni yukdan olib tashlash",
        f"“{item.client.name}” va uning mahsulotlari bu yukdan olib tashlanadi. Davom etasizmi?",
        "Ha, olib tashlash", confirm_class="btn-danger",
    )


def _road_distance(points):
    """The distance the route is planned with: by road when OpenRouteService answers,
    straight lines otherwise. Returns (dist, by_road, note) — `note` says why it fell
    back, when a key is set but the roads couldn't be had."""
    if not road.enabled():
        return routing.distance_km, False, ""
    try:
        return road.distance_for(points), True, ""
    except road.RoadError:
        return (routing.distance_km, False,
                "Yo'l masofalarini olib bo'lmadi — marshrut to'g'ri chiziq bo'yicha tuzildi.")


def _point(client):
    return (float(client.latitude), float(client.longitude))


def _kg_per_roll(product_ids):
    """Estimated kg per rulon for each product, from its past sales: all the kg
    over all the rolls of sale lines that recorded rolls. Products with no such
    history are left out — there is nothing to estimate from."""
    rows = (SaleItem.objects.filter(product_id__in=product_ids, rolls__gt=0)
            .values("product_id").annotate(kg=Sum(ITEM_WEIGHT_KG), rolls=Sum("rolls")))
    return {r["product_id"]: r["kg"] / r["rolls"] for r in rows if r["rolls"] and r["kg"]}


def _stop_weight(item, per_roll):
    """(kg, estimated, unknown) for a stop: weighed kg where entered, else rolls ×
    the product's estimate. `unknown` when a line has neither — the trucks can't be
    planned then. A money-only stop weighs nothing."""
    if not item.delivers:
        return Decimal("0"), False, False
    kg, estimated, unknown = Decimal("0"), False, False
    for line in item.line_list:
        if line.kg is not None:
            kg += line.kg
        elif line.product_id in per_roll:
            kg += per_roll[line.product_id] * line.rolls
            estimated = True
        else:
            unknown = True
    return kg, estimated, unknown


def _amount(item, debt):
    """What the driver reads for a stop: "12 rulon · 340 kg", "+ pul: 1 200 000 so'm"."""
    parts = []
    if item.delivers and item.line_list:
        rolls = sum(l.rolls for l in item.line_list)
        weighed = [l.kg for l in item.line_list if l.kg is not None]
        text = f"{rolls} rulon"
        if weighed and len(weighed) == len(item.line_list):
            text += f" · {route_share._kg(sum(weighed))} kg"
        parts.append(text)
    if item.collects:
        parts.append(f"pul olish: {debt:,.0f} so'm".replace(",", " ") if debt else "pul olish")
    return " + ".join(parts) or "—"


@transaction.atomic
def _save_load_order(request, load, items):
    if not request.user.can_see_all_records:
        raise PermissionDenied
    return _save_load_order_checked(request, load, items)


def _save_load_order_checked(request, load, items):
    """Save the order exactly as the page posted it: `stop` = item pk, in visiting
    order. Anything the page could not have shown is refused rather than guessed at
    — a stale tab is reloaded, not half-saved."""
    located = {i.pk: i for i in items if i.on_route and i.place.has_location}
    order = []
    for raw in request.POST.getlist("stop"):
        try:
            pk = int(raw)
        except ValueError:
            pk = None
        if pk not in located or pk in order:
            messages.error(request, "Tartib eskirgan — sahifa yangilandi, qaytadan saqlang.")
            return redirect(_route_back(request, load))
        order.append(pk)
    # The money car's stops, in its order (`car` = item pk): money-only stops only.
    car = []
    for raw in request.POST.getlist("car"):
        try:
            pk = int(raw)
        except ValueError:
            pk = None
        if (pk not in located or pk in order or pk in car
                or located[pk].purpose != LoadItem.Purpose.COLLECT):
            messages.error(request, "Tartib eskirgan — sahifa yangilandi, qaytadan saqlang.")
            return redirect(_route_back(request, load))
        car.append(pk)
    if not order and not car:
        messages.error(request, "Saqlash uchun marshrutda mijoz yo'q.")
        return redirect(_route_back(request, load))
    if set(order) | set(car) != set(located):
        # The page was drawn before a client was added or removed — don't save half.
        messages.error(request, "Tartib eskirgan — sahifa yangilandi, qaytadan saqlang.")
        return redirect(_route_back(request, load))
    # With two trucks (or trips), each stop also says which route it rides with
    # (⇄ moves it to the next one).
    raw_routes = request.POST.get("routes", "")
    routes = int(raw_routes) if raw_routes.isdigit() else 0
    groups = request.POST.getlist("group")
    split = None
    if routes >= 2 and groups:
        allowed = {str(n) for n in range(routes)}
        if len(groups) != len(order) or any(g not in allowed for g in groups):
            messages.error(request, "Tartib eskirgan — sahifa yangilandi, qaytadan saqlang.")
            return redirect(_route_back(request, load))
        split = [int(g) for g in groups]
    # The buttons that save the order with one change made to it: «⚡ Zarur» on a stop,
    # «+ Marshrutga» on a debtor the route passes by, «⇅ Teskari» (done on the page).
    why, said = "", "Tartib saqlandi."
    if request.POST.get("urgent"):
        changed = _press_urgent(request, located, order, split, request.POST["urgent"])
        if changed is None:
            return redirect(_route_back(request, load))
        order, why, said = changed
    elif request.POST.get("onway"):
        changed = _press_on_way(request, load, located, order, car, split, request.POST["onway"])
        if changed is None:
            return redirect(_route_back(request, load))
        order, car, split, why, said = changed
    elif request.POST.get("why") == "reverse":
        why, said = "teskari qilindi", "Tartib teskari qilindi va saqlandi."
    LoadItem.objects.filter(load__date=load.date).update(position=None, route_group=None,
                                                         money_car=False)
    for n, pk in enumerate(order, start=1):
        LoadItem.objects.filter(pk=pk).update(position=n,
                                              route_group=split[n - 1] if split else None)
    # The car's stops after the trucks', so the day board numbers its P1, P2… in order.
    for n, pk in enumerate(car, start=len(order) + 1):
        LoadItem.objects.filter(pk=pk).update(position=n, money_car=True)
    load.ordered_at = timezone.now()
    load.split_routes = routes if split else None
    load.save(update_fields=["ordered_at", "split_routes"])
    AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", load.pk,
                    (f"Yuk #{load.pk} tartibi saqlandi — {len(order) + len(car)} ta manzil"
                     + (f", pul olish mashinasi {len(car)} ta" if car else "")
                     + (f"; {why}" if why else ""))[:255])
    messages.success(request, said)
    return redirect(_route_back(request, load))


def _route_depot():
    """The warehouse as a (lat, lng) point, or None while it has no location."""
    warehouse = Warehouse.load()
    if not warehouse.has_location:
        return None
    return (float(warehouse.latitude), float(warehouse.longitude))


def _urgent_keys(stops):
    """The keys of the urgent ones among `stops` (each a LoadItem), most urgent —
    pressed last — first."""
    return [i.pk for i in sorted((i for i in stops if i.urgent_at),
                                 key=lambda i: i.urgent_at, reverse=True)]


def _press_urgent(request, located, order, split, raw):
    """«⚡ Zarur» on a truck's stop: it goes first on its truck — before the ones marked
    earlier — and the rest of that truck is ordered on from it. Pressed again on a
    stop already marked, the mark comes off and the order stays as it is. Returns
    (order, audit note, message), or None after saying why it can't."""
    pk = int(raw) if _DIGITS.fullmatch(raw) else None
    if pk not in order:
        messages.error(request, "Bu mijoz yuk mashinasi marshrutida emas — sahifa yangilandi.")
        return None
    item = located[pk]
    name = item.client.name
    if item.urgent_at:
        LoadItem.objects.filter(pk=pk).update(urgent_at=None)
        return order, f"{name} — zarur belgisi olib tashlandi", f"{name} — «Zarur» olib tashlandi."
    depot = _route_depot()
    if depot is None:
        messages.error(request, "Ombor joylashuvi belgilanmagan.")
        return None
    item.urgent_at = timezone.now()
    LoadItem.objects.filter(pk=pk).update(urgent_at=item.urgent_at)
    group_of = {p: (split[n] if split else 0) for n, p in enumerate(order)}
    members = [p for p in order if group_of[p] == group_of[pk]]
    stops = [routing.Stop(p, *_point(located[p].place), Decimal("0")) for p in members]
    dist, *_ = _road_distance([depot] + [s.point for s in stops])
    ordered = iter(st.key for st in routing.urgent_first(
        depot, stops, _urgent_keys(located[p] for p in members), dist))
    # Each slot of that truck takes the next of its new order; the other truck's stay.
    order = [next(ordered) if group_of[p] == group_of[pk] else p for p in order]
    return (order, f"{name} — zarur, birinchi",
            f"{name} — zarur: birinchi bo'lib boriladi, qolganlari undan keyin.")


def _press_on_way(request, load, located, order, car, split, raw):
    """«+ Marshrutga» on a debtor the route passes by: a money-only stop for them is
    added to the day, at the place on a vehicle's route where it costs least.
    `raw` is "<client>:<do'kon>" (an empty do'kon is the main joylashuv). Returns
    (order, car, split, audit note, message), or None after saying why it can't."""
    client_raw, _, shop_raw = raw.partition(":")
    client = (Client.objects.prefetch_related("locations").filter(pk=client_raw).first()
              if _DIGITS.fullmatch(client_raw) else None)
    shop = _shop_of(client, shop_raw) if client else False
    depot = _route_depot()
    if client is None or shop is False or depot is None:
        messages.error(request, "Bu mijoz topilmadi — sahifa yangilandi.")
        return None
    place = shop or client
    if not place.has_location:
        messages.error(request, f"{client.name} — joylashuvi yo'q.")
        return None
    if LoadItem.objects.filter(load__date=load.date, client=client).exclude(
            status=LoadItem.Status.CANCEL).exists():
        messages.info(request, f"{client.name} bu kunda allaqachon bor.")
        return None
    point = _point(place)
    # The vehicle it costs least on: each truck, and the money car when it goes.
    group_of = {p: (split[n] if split else 0) for n, p in enumerate(order)}
    trucks = sorted(set(group_of.values()))
    routes = [[p for p in order if group_of[p] == g] for g in trucks]
    if car:
        routes.append(list(car))
    best = None
    for r, members in enumerate(routes):
        stops = [routing.Stop(p, *_point(located[p].place), Decimal("0")) for p in members]
        at, km = routing.cheapest_insert(depot, stops, point)
        if best is None or km < best[2]:
            best = (r, at, km)
    r, at, km = best
    home, made = _free_load(load.date, client, request.user)
    item = LoadItem.objects.create(load=home, client=client, purpose=LoadItem.Purpose.COLLECT,
                                   method=LoadItem.Method.TRUCK, location=shop or None)
    AuditLog.record(request.user, AuditLog.Action.CREATE if made else AuditLog.Action.UPDATE,
                    "Yuk", home.pk,
                    f"Yuk #{home.pk}: + {client.name} (pul olish, yo'l-yo'lakay)"[:255])
    members = routes[r]
    if car and r == len(routes) - 1:
        car = car[:at] + [item.pk] + car[at:]
    else:
        # Into the flat order beside its truck's stops: before the stop it goes ahead
        # of, or after that truck's last one.
        slot = (order.index(members[at]) if at < len(members)
                else (order.index(members[-1]) + 1 if members else len(order)))
        order = order[:slot] + [item.pk] + order[slot:]
        if split:
            split = split[:slot] + [trucks[r]] + split[slot:]
    km_text = f"{km:.1f}".replace(".", ",")
    return (order, car, split, f"{client.name} yo'l-yo'lakay qo'shildi",
            f"{client.name} marshrutga qo'shildi — yo'l-yo'lakay pul olish (+{km_text} km).")


def _reset_load_order(request, load):
    """«Tavsiya etilgan tartib» on a saved order: forget it, back to the suggestion."""
    if not request.user.can_see_all_records:
        raise PermissionDenied
    if load.ordered_at:
        # The money car too: the suggestion decides it afresh.
        LoadItem.objects.filter(load__date=load.date).update(position=None, route_group=None,
                                                             money_car=False)
        load.ordered_at = None
        load.split_routes = None
        load.save(update_fields=["ordered_at", "split_routes"])
        AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", load.pk,
                        f"Yuk #{load.pk} tartibi o'chirildi — tavsiya etilgan tartibga qaytdi")
        messages.success(request, "Tavsiya etilgan tartibga qaytildi. Ma'qul bo'lsa, saqlang.")
    return redirect(_route_back(request, load))


def _set_strategy(request, load):
    if not request.user.can_see_all_records:
        raise PermissionDenied
    raw = request.POST.get("strategy")
    if raw in Load.Strategy.values and raw != load.strategy:
        load.strategy = raw
        load.save(update_fields=["strategy"])
        AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", load.pk,
                        f"Yuk #{load.pk}: mashinalar — {load.get_strategy_display()}")
    return redirect(_route_back(request, load))


def money_car_saving(plan):
    """What the money car changes, in the operator's words: "≈ 50 daq. erta tugaydi ·
    8 km ko'p yuriladi". Honest both ways — the car often adds km while it saves time."""
    parts = []
    minutes = round(plan.minutes_saved)
    if minutes > 0:
        parts.append(f"kun ≈ {minutes} daq. erta tugaydi")
    elif minutes < 0:
        parts.append(f"kun ≈ {-minutes} daq. kech tugaydi")
    km = round(plan.km_saved)
    if km > 0:
        parts.append(f"{km} km kam yuriladi")
    elif km < 0:
        parts.append(f"{-km} km ko'p yuriladi")
    return " · ".join(parts)


@transaction.atomic
def _use_money_car(request, load):
    """«Qo'llash»: apply the money car to a day whose order was saved without it (an
    unsaved suggestion already has it). The money car takes
    its stops, and the trucks' new order is saved as the day's order (it may differ
    from the old one: stops left the trucks). Worked out afresh, so a page drawn
    before the day changed can't apply a stale plan."""
    if not request.user.can_see_all_records:
        raise PermissionDenied
    ctx = _route_inputs(load, request.user)
    plan = None
    if ctx["ready"] and ctx["truck_items"]:
        groups, _ = _load_groups(load, ctx["truck_items"], ctx["depot"], ctx["dist"],
                                 ctx["weights"])
        plan = _money_car_plan(load, ctx, groups)
    if plan is None:
        messages.error(request, "Pul olish mashinasi hozir foyda bermaydi — kun o'zgargan "
                                "bo'lishi mumkin. Marshrutni qayta ko'ring.")
        return redirect(_route_back(request, load))
    LoadItem.objects.filter(load__date=load.date).update(position=None, route_group=None,
                                                         money_car=False)
    LoadItem.objects.filter(pk__in=[st.key for st in plan.car_route]).update(money_car=True)
    two = len(plan.truck_routes) > 1
    n = 0
    by_pk = ctx["by_pk"]
    truck_routes = [route for _, route in _urgent_groups(
        [(None, list(r)) for r in plan.truck_routes], by_pk, ctx["depot"], ctx["dist"])]
    for group, route in enumerate(truck_routes):
        for st in route:
            n += 1
            LoadItem.objects.filter(pk=st.key).update(position=n,
                                                      route_group=group if two else None)
    # The car's order too — after the trucks', so the day board numbers its P1, P2…
    # as its card does. Saving or resetting the trucks' order leaves it alone.
    car = routing.order_money_car(ctx["depot"], plan.car_route, dist=ctx["dist"])
    for st in car:
        n += 1
        LoadItem.objects.filter(pk=st.key).update(position=n)
    load.ordered_at = timezone.now()
    load.split_routes = len(plan.truck_routes) if two else None
    load.money_car_off = False
    load.save(update_fields=["ordered_at", "split_routes", "money_car_off"])
    saving = money_car_saving(plan)
    AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", load.pk,
                    f"Yuk #{load.pk}: pul olish mashinasi — {len(plan.car_route)} ta manzil"
                    + (f" ({saving})" if saving else ""))
    messages.success(request, f"Pul olish mashinasi {len(plan.car_route)} ta manzilga boradi"
                              + (f": {saving}." if saving else "."))
    return redirect(_route_back(request, load))


@transaction.atomic
def _drop_money_car(request, load):
    """«Pul mashinasisiz»: the day goes without the money car, even where the system
    finds it better. Stops it had go back to the trucks, and a saved order goes back
    to the suggestion (it was made with the car)."""
    if not request.user.can_see_all_records:
        raise PermissionDenied
    moved = LoadItem.objects.filter(load__date=load.date, money_car=True).update(money_car=False)
    if moved:
        LoadItem.objects.filter(load__date=load.date).update(position=None, route_group=None)
        load.ordered_at = None
        load.split_routes = None
    load.money_car_off = True
    load.save(update_fields=["ordered_at", "split_routes", "money_car_off"])
    AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", load.pk,
                    f"Yuk #{load.pk}: pul olish mashinasisiz")
    messages.success(request, "Bu kun pul olish mashinasisiz — hammasi yuk mashinasida.")
    return redirect(_route_back(request, load))


def _allow_money_car(request, load):
    """«Pul mashinasini yoqish»: undo «Pul mashinasisiz» — the system may use the car
    again where it is better."""
    if not request.user.can_see_all_records:
        raise PermissionDenied
    if load.money_car_off:
        load.money_car_off = False
        load.save(update_fields=["money_car_off"])
        AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", load.pk,
                        f"Yuk #{load.pk}: pul olish mashinasi yana ruxsat etildi")
    return redirect(_route_back(request, load))


def start_limit(load):
    """The latest departure «Jo'nash vaqti» takes: the end of the load's day, or of
    today when the load's day has passed — the box's `max` says the same."""
    day = max(load.date, timezone.localdate())
    return timezone.make_aware(datetime.combine(day, datetime.max.time()).replace(second=0,
                                                                               microsecond=0))


#: How far ahead of the server's clock a «Jo'natish» time still counts as now — a
#: phone's clock can run a little fast.
START_SLACK = timedelta(minutes=5)


def _set_start(request, load):
    """«Jo'nash vaqti» and its button. A time up to now is the departure («Jo'natish»):
    the trucks left then, their stops become «Yo'lda»; it can be corrected later or
    undone («Bekor qilish»). A later time is the plan («Vaqtni belgilash», e.g. the
    evening before): the arrival times count from it and the stops stay «Rejada»
    until the trucks really leave. An untouched box posts nothing — now, by the
    server's clock, not the phone's. Every answer goes back to the route."""
    if not _may_change_load(request.user, load):
        raise PermissionDenied
    back = redirect(_route_back(request, load))
    truck_stops = LoadItem.objects.filter(load__date=load.date, method=LoadItem.Method.TRUCK)
    if request.POST.get("clear"):
        if load.started_at:
            load.started_at = None
            load.save(update_fields=["started_at"])
            # Back on the truck, not yet gone.
            truck_stops.filter(status=LoadItem.Status.SENT).update(status=LoadItem.Status.LOADING)
            AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", load.pk,
                            f"Yuk #{load.pk}: jo'natish bekor qilindi")
        elif load.planned_start:
            load.planned_start = None
            load.save(update_fields=["planned_start"])
            AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", load.pk,
                            f"Yuk #{load.pk}: jo'nash rejasi bekor qilindi")
        return back
    # «Hozir jo'natish» (a plan was set, the truck leaves now): the box is ignored.
    raw = "" if request.POST.get("now") else (request.POST.get("started_at") or "").strip()
    now = timezone.now()
    try:
        started = (timezone.make_aware(datetime.strptime(raw, "%Y-%m-%dT%H:%M")) if raw
                   else now.replace(second=0, microsecond=0))
    except ValueError:
        messages.error(request, "Jo'nash vaqti noto'g'ri — sana va soatni tanlang.")
        return back
    if started > now + START_SLACK:
        if load.started_at:
            messages.error(request, "Mashina jo'nab bo'lgan — jo'nagan vaqt kelajakda bo'lishi "
                                    "mumkin emas.")
            return back
        if started > start_limit(load):
            messages.error(request, f"Jo'nash vaqti {timezone.localtime(start_limit(load)):%d.%m} "
                                    f"dan kechiktirilmasin.")
            return back
        load.planned_start = started
        load.save(update_fields=["planned_start"])
        AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", load.pk,
                        f"Yuk #{load.pk}: jo'nash rejasi — {timezone.localtime(started):%d.%m.%Y %H:%M}")
        messages.success(request, f"Jo'nash vaqti belgilandi: {timezone.localtime(started):%d.%m %H:%M}. "
                                  f"Mashina jo'naganda «Jo'natish»ni bosing.")
        return back
    later = _later_trip_stops(load, request.user)
    load.started_at = started
    load.planned_start = None
    load.save(update_fields=["started_at", "planned_start"])
    # The truck's stops are on their way — one source with the load's «Yo'lda». Not a
    # 2-reys: its goods are still in the warehouse until the truck comes back.
    truck_stops.filter(status__in=[LoadItem.Status.NEW, LoadItem.Status.LOADING]) \
        .exclude(pk__in=later).update(status=LoadItem.Status.SENT)
    AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", load.pk,
                    f"Yuk #{load.pk}: jo'nadi — {timezone.localtime(started):%d.%m.%Y %H:%M}")
    messages.success(request, f"Yuk jo'natildi: {timezone.localtime(started):%H:%M}.")
    return back


def _later_trip_stops(load, user):
    """The stops on a truck's 2-reys (or later) in the day's route: still in the
    warehouse when the trucks first leave. Empty when the route can't be worked out
    (a location missing) — then every stop leaves together, as before trips."""
    ctx = _route_inputs(load, user)
    if not ctx["ready"] or not ctx["truck_items"]:
        return set()
    groups, _ = _load_groups(load, ctx["truck_items"], ctx["depot"], ctx["dist"],
                             ctx["weights"])
    trips = routing.trip_numbers([truck for truck, _ in groups])
    return {st.key for (_, group), trip in zip(groups, trips) if trip > 1 for st in group}


def _load_groups(load, items, depot, dist, weights):
    """Split the load's stops into routes: [(truck or None, [Stop, …])] and an error.

    The trucks are chosen by the system from the stops' kg (weighed, or estimated
    from past sales — `weights`), following the load's strategy: fill one truck
    first, or two in parallel to finish sooner. When a product has neither kg nor an
    estimate — or the trucks can't take the load — it is one route with no truck. A
    saved order is kept inside each route. A split saved by hand (stops moved between
    the trucks with ⇄) is kept while the system still sends that many trucks; a stop
    added since rides where the system put it."""
    by_pk = {i.pk: i for i in items}
    stops = [routing.Stop(i.pk, *_point(i.place), weights[i.pk][0]) for i in items]
    groups, error = None, ""
    if not any(weights[i.pk][2] for i in items):
        try:
            plan = routing.plan_routes(depot, stops, list(Truck.objects.filter(is_active=True)),
                                       dist=dist, prefer_two=load.strategy == Load.Strategy.FAST)
            groups = [(r.truck, list(r.stops)) for r in plan.routes]
        except routing.RoutingError as err:
            error = str(err)
    if groups is None:
        groups = [(None, routing.order_stops(depot, stops, dist=dist)[0])]
    if load.ordered_at and load.split_routes and len(groups) == load.split_routes:
        auto = {st.key: n for n, (_, group) in enumerate(groups) for st in group}
        hand = [[] for _ in groups]
        for _, group in groups:
            for st in group:
                chosen = by_pk[st.key].route_group
                hand[chosen if chosen is not None and chosen < len(hand) else auto[st.key]].append(st)
        # A truck may be left with nobody (both clients sent with one driver): it
        # stays on the page as empty — it doesn't go — so a stop can be moved back.
        groups = [(truck, group) for (truck, _), group in zip(groups, hand)]
    if load.ordered_at:
        # The saved order within each route; anyone without a place (added after
        # saving) keeps the suggested place after the saved ones.
        groups = [(truck, sorted(group, key=lambda st: (by_pk[st.key].position is None,
                                                        by_pk[st.key].position or 0)))
                  for truck, group in groups]
    else:
        groups = _urgent_groups(groups, by_pk, depot, dist)
    return groups, error


def _urgent_groups(groups, by_pk, depot, dist):
    """The suggestion with «⚡ Zarur» kept: in each truck the urgent stops go first
    (the one marked last first) and the rest on from them. A saved order is the
    operator's and is left alone — pressing Zarur saves one already arranged."""
    return [(truck, routing.urgent_first(depot, group,
                                         _urgent_keys(by_pk[st.key] for st in group), dist))
            for truck, group in groups]


def _load_items(load, user):
    """The load's stops with their lines, each marked `editable` for this user."""
    return _prep_items(load.items.all(), user)


def _day_stops(day, user):
    """Every stop of the day, across its loads (old days may have several)."""
    return _prep_items(LoadItem.objects.filter(load__date=day), user)


def _moved_on(day, user):
    """The clients this day had that weren't finished and went on to a later day
    («Kechagidan») — gone from the day's lanes, so shown at its foot with where they
    are now: a day's record keeps every client it had (its sale in Sotuvlar is still
    dated this day)."""
    stops = list(_visible_stops(LoadItem.objects.filter(carried_from__lte=day, load__date__gt=day), user)
                 .select_related("load", "client", "client__owner")
                 .prefetch_related("lines__product").order_by("load__date", "created_at"))
    for stop in stops:
        stop.summary = ", ".join(
            f"{l.product.name} {l.rolls} rulon" + (f" · {_plain(l.kg).replace('.', ',')} kg" if l.kg else "")
            for l in stop.lines.all())
    return stops


#: How far ahead «Buyurtmalar» shows the later days' orders.
AHEAD_DAYS = 60


def _ahead_stops(day, user):
    """The orders of the days after this one (and after today), not cancelled — shown
    under «Buyurtmalar» so an order taken for another day is seen without going to
    that day. None on a past day's page: what is coming is today's page's business."""
    today = timezone.localdate()
    if day < today:
        return []
    stops = _prep_items(LoadItem.objects.filter(load__date__gt=day,
                                                load__date__lte=day + timedelta(days=AHEAD_DAYS))
                        .exclude(status=LoadItem.Status.CANCEL), user)
    stops.sort(key=lambda i: (i.load.date, i.load.created_at, i.created_at))
    return stops


def _visible_stops(stops, user):
    """Yetkazish shows a seller their own clients only; admins/managers see everyone's."""
    return stops if user.can_see_all_records else stops.filter(client__owner=user)


def _prep_items(stops, user):
    stops = _visible_stops(stops, user)
    items = list(stops.select_related("load", "client", "client__owner", "sale", "location")
                 .prefetch_related("lines__product", "lines__sale", "client__phones",
                                   "client__locations")
                 .order_by("load__created_at", "created_at"))
    for item in items:
        item.line_list = list(item.lines.all())
        item.editable = _may_edit_stop(user, item)
        # Whether this user may open the client's own pages (location, sale): a seller
        # sees other sellers' stops in a shared load, but not their clients' records.
        item.mine = user.can_see_all_records or item.client.owner_id == user.pk
        item.purpose_input = item.purpose
        item.place_input = str(item.location_id or "")
        item.shop_choices = _shop_choices(item.client)
        item.added_input = []
        for line in item.line_list:
            line.rolls_input = str(line.rolls)
            line.price_input = _plain(line.price)
            line.kg_input = _plain(line.kg)
            line.size_input = line.size
            line.micron_input = line.micron
            line.product_input = str(line.product_id)
            line.sold = bool(line.sale_id)
            line.kg_text = _plain(line.kg).replace(".", ",") if line.kg is not None else ""  # "52,5"
            # The catalogue price, not one agreed by hand: picking another product
            # brings that product's price instead.
            line.price_is_catalogue = line.price == line.product.price
    return items


def _mark_mine(client, mine):
    client.mine = mine
    return client


def _roll_breakdown(lines):
    """Rulon per product and variant across the load — what the warehouse has to
    load onto the truck: [{"rolls": 2, "product": "Oq", "size": "2м", "micron": "1",
    "share": 40}, ...], largest first. Lines of the same product, metr and mikron are
    added up; `share` is the row's percent of all rulon, for the bar behind it."""
    totals = {}
    for line in lines:
        key = (line.product.name, line.size, line.micron)
        totals[key] = totals.get(key, 0) + line.rolls
    whole = sum(totals.values()) or 1
    rows = [{"rolls": rolls, "product": name, "size": size, "micron": micron,
             "share": round(rolls * 100 / whole)}
            for (name, size, micron), rolls in totals.items()]
    rows.sort(key=lambda r: (-r["rolls"], r["product"], r["size"], r["micron"]))
    return rows


#: The steps a stop goes through, by how it leaves — the buttons on its row.
STOP_STEPS = {
    LoadItem.Method.TRUCK: [("new", "Rejada"), ("loading", "Ortilmoqda"), ("sent", "Yo'lda"),
                            ("done", "Yetkazildi")],
    LoadItem.Method.YANDEX: [("new", "Kutilmoqda"), ("sent", "Jo'natildi"), ("done", "Yetkazildi")],
    LoadItem.Method.PICKUP: [("new", "Kutilmoqda"), ("done", "Olib ketdi")],
}


def _lanes(items, user, ahead=()):
    """Sort the day's stops into the page's lanes:

    - «Buyurtmalar» (`order`): not decided how it leaves yet, or waiting for stock —
      what still needs someone to act. The later days' clients (`ahead`) are shown
      under it too, so an order taken for another day is seen without going there.
    - «O'zi olib ketadi» (`pickup`): picked up by the client or sent by Yandex.
    - «Mashinada» (`truck`): our truck, in route order; only the stops it still goes
      to are numbered (the route leaves out the delivered ones).
    - «Bekor qilindi» (`cancel`): not going after all — out of every other lane and
      out of the truck's kg and rulon."""
    lanes = {"order": [], "pickup": [], "truck": [], "cancel": []}
    for item in items:
        _decorate_stop(item, user)
        if item.status == LoadItem.Status.CANCEL:
            lanes["cancel"].append(item)
        elif item.status == LoadItem.Status.ORDER or not item.method:
            lanes["order"].append(item)
        elif item.method == LoadItem.Method.TRUCK:
            lanes["truck"].append(item)
        else:
            lanes["pickup"].append(item)
    # Not decided yet first: those need a choice before anything else can happen.
    lanes["order"].sort(key=lambda i: bool(i.method))
    for item in ahead:
        _decorate_stop(item, user)
        item.ahead = True
    # The saved route order is day-wide (every Yuk of the date), so is the numbering.
    # The money car's stops after the trucks', each in its own saved order.
    lanes["truck"].sort(key=lambda i: (i.rides_money_car, i.position is None, i.position or 0,
                                       i.created_at))
    # The money car's stops are numbered apart (P1, P2…): the truck's 1, 2, 3 stay
    # the truck's order.
    n = money = 0
    for item in lanes["truck"]:
        if item.on_route and item.rides_money_car:
            money += 1
            item.n = f"P{money}"
        elif item.on_route:
            n += 1
            item.n = n
    return lanes


def _decorate_stop(item, user):
    """What a row on the day page shows: its steps, its status dropdown, product and
    rulon totals, and how much of it is sold."""
    item.may_set = _may_set_status(user, item)
    item.n = None
    item.ahead = False
    # ✓ Sotuvga is for today's clients only: the sale is the day it is pressed.
    item.sells_today = item.load.date == timezone.localdate()
    steps = STOP_STEPS.get(item.method, [])
    at = [value for value, _ in steps].index(item.status) if item.status in dict(steps) else -1
    item.steps = [{"value": value, "label": label,
                   "state": "done" if n < at or (n == at and value == "done")
                   else "now" if n == at else ""}
                  for n, (value, label) in enumerate(steps)]
    # The row's status dropdown: "<method>:<status>" — its steps, and «omborda
    # yo'q» to park it. Not decided yet: how it leaves, picked from the same box.
    if item.method:
        item.choices = [(f"{item.method}:{value}", label) for value, label in steps]
        item.choices.append((f"{item.method}:order", "Omborda yo'q"))
        item.choices.append((f"{item.method}:cancel", "Bekor qilindi"))
    else:
        item.choices = [(f"{value}:new", label) for value, label in LoadItem.Method.choices]
    item.choice = f"{item.method}:{item.status}" if item.method else ""
    lines = item.line_list
    names = [l.product.name for l in lines]
    item.products = (names[0] + (f" +{len(names) - 1}" if len(names) > 1 else "")) if names else ""
    item.rolls = sum(l.rolls for l in lines)
    item.kg = sum((l.kg for l in lines if l.kg is not None), Decimal("0"))
    item.kg_text = _plain(item.kg).replace(".", ",") if item.kg else ""  # "52,5", not "52,500"
    item.unweighed = any(l.kg is None for l in lines)
    # Delivered (or picked up) but ✓ Sotuvga never pressed: money not booked.
    item.sold_count = sum(1 for l in lines if l.sale_id)
    item.unsold_count = len(lines) - item.sold_count
    item.unsold = (item.status == LoadItem.Status.DONE and item.delivers and bool(lines)
                   and item.sold_count < len(lines))


#: How far back a delivered-but-unsold stop is still brought to today. Older ones stay
#: on their own day — a safety net, not a rule anyone should meet.
CARRY_DAYS = 14


def _free_load(day, client, user, note=""):
    """The day's first Yuk without this client, and whether it was made just now.

    A client is once per Yuk, but may be on a day more than once (a second order, a
    second sale): the next row goes into the day's next Yuk — a new one when every
    Yuk of the day has the client, or the day has none yet. The day page shows every
    Yuk of the date as one, so it reads as one more row of that day."""
    load = (Load.objects.filter(date=day).exclude(items__client=client)
            .order_by("created_at").first())
    if load is not None:
        return load, False
    return Load.objects.create(date=day, created_by=user, note=note), True


def _bring_to(stops, day, user, restart=False):
    """Move `stops` of earlier days to `day`, marked as carried («Kechagidan», «08.11
    dan»). Each keeps its sale and products; the route order is worked out again. A
    client already on that day (not cancelled) takes the old stop's products, unless
    either is sold — then the old one gets its own row, in another of the day's Yuk.
    A partly sold stop leaves its sold products on their day (sold as a whole now)
    and only the unsold ones go. `restart`: one loaded or on its way back then is
    planned afresh («Rejada»); an order waiting for stock stays one. Returns the
    clients' names."""
    first = Load.objects.filter(date=day).order_by("created_at").first()
    here = {}
    for i in (LoadItem.objects.filter(load__date=day).exclude(status=LoadItem.Status.CANCEL)
              .order_by("load__created_at", "created_at")):
        if i.client_id not in here or (here[i.client_id].sale_id and not i.sale_id):
            here[i.client_id] = i

    def free_load(client):
        nonlocal first
        load, made = _free_load(day, client, user, note="Kechagidan" if first else "")
        if made:
            first = first or load
        return load

    def fresh(status):
        on_way = (LoadItem.Status.LOADING, LoadItem.Status.SENT)
        return LoadItem.Status.NEW if restart and status in on_way else status

    moved = []
    for item in stops:
        lines = list(item.lines.all())
        carried = item.carried_from or item.load.date
        moved.append(item.client.name)
        if item.sale_id is None and any(l.sale_id for l in lines) \
                and not all(l.sale_id for l in lines):
            # Partly sold: the sold products stay on their day with the stop (now
            # sold as a whole); only the unsold ones go.
            mate = here.get(item.client_id)
            if mate is None or mate.sale_id:
                mate = LoadItem.objects.create(
                    load=free_load(item.client), client=item.client,
                    purpose=LoadItem.Purpose.DELIVER, method=item.method,
                    location=item.location,
                    # A delivered one stays delivered (and «Sotuv yozilmagan»): the
                    # truck doesn't go again.
                    status=fresh(item.status), carried_from=carried)
                here.setdefault(item.client_id, mate)
            LoadLine.objects.filter(pk__in=[l.pk for l in lines if not l.sale_id]).update(item=mate)
            _close_if_all_sold(item)
            continue
        mate = here.get(item.client_id)
        if mate is not None and item.sale_id is None and mate.sale_id is None:
            # One client, one row: the old products join that day's, and so does the
            # reason to go — products and money to collect make «both».
            item.lines.update(item=mate)
            if item.collects != mate.collects or item.delivers != mate.delivers:
                mate.purpose = LoadItem.Purpose.BOTH
                mate.save(update_fields=["purpose"])
            item.delete()
            continue
        item.carried_from = carried
        item.load = free_load(item.client)
        item.position = item.route_group = None
        item.money_car = False
        item.urgent_at = None
        item.status = fresh(item.status)
        item.save(update_fields=["carried_from", "load", "position", "route_group", "money_car",
                                 "urgent_at", "status"])
        if mate is None:
            here[item.client_id] = item
    if moved and first:
        AuditLog.record(user, AuditLog.Action.UPDATE, "Yuk", first.pk,
                        f"Yuk #{first.pk}: oldingi kunlardan o'tdi — {', '.join(moved)}"[:255])
    return moved


def _carry_over(today, user):
    """Delivered but never sold (✓ forgotten) on an earlier day: brought to today,
    marked «Sotuv yozilmagan», or the money would never be booked. Run when today's
    page is opened; does nothing once they are here. Everything else not finished on
    its day stays there and waits for a decision (`_waiting`)."""
    with transaction.atomic():
        # (An EXISTS, not a join: a join would need DISTINCT, which Postgres refuses
        # together with FOR UPDATE.)
        old = list(LoadItem.objects.select_for_update(of=("self",))
                   .annotate(has_lines=Exists(LoadLine.objects.filter(item=OuterRef("pk"))))
                   .filter(load__date__lt=today, load__date__gte=today - timedelta(days=CARRY_DAYS),
                           status=LoadItem.Status.DONE, sale__isnull=True, has_lines=True,
                           purpose__in=[LoadItem.Purpose.DELIVER, LoadItem.Purpose.BOTH])
                   .select_related("load", "client").order_by("load__date", "created_at"))
        if old:
            _bring_to(old, today, user)


def _waiting_q(today):
    """Stops whose day passed without them going: not delivered, not cancelled. A
    Sotuvlar sale nobody said how it leaves is not one — it was handled outside the
    list."""
    return (LoadItem.objects.filter(load__date__lt=today)
            .exclude(status__in=[LoadItem.Status.DONE, LoadItem.Status.CANCEL])
            .exclude(via_sotuvlar=True, method=""))


def _waiting(today, user):
    """«O'z kunida jo'natilmagan buyurtmalar» on today's page: each order its day
    passed without, for someone to say what happened — today, another day, it did
    go, or cancelled. Only the ones this user may decide (their own clients'; all
    for admins/managers)."""
    stops = (_waiting_q(today).select_related("load", "client", "client__owner")
             .prefetch_related("lines__product").order_by("load__date", "created_at"))
    rows = []
    for stop in stops:
        if not _may_set_status(user, stop):
            continue
        lines = list(stop.lines.all())
        stop.sold = bool(stop.sale_id) or any(l.sale_id for l in lines)
        # «Sotilgan»: it went and was sold, only ✓ was forgotten (`load_item_sold`).
        stop.may_sell = (_may_edit_stop(user, stop) and stop.delivers
                         and any(not l.sale_id for l in lines))
        stop.day_label = _day_label(stop.load.date)
        stop.summary = ", ".join(
            f"{l.product.name} {l.rolls} rulon" + (f" · {_plain(l.kg).replace('.', ',')} kg" if l.kg else "")
            for l in lines)
        rows.append(stop)
    return rows


#: The answers «O'z kunida jo'natilmagan» takes.
DECISIONS = {"bugun", "kun", "yetkazildi", "bekor"}


def load_item_decide(request, item_pk):
    """An order its day passed without, decided: «Bugunga» or «Boshqa kunga» (a day
    from today on) moves it there, planned afresh; «Yetkazilgan» — it did go, only
    nobody marked it (unsold, it then comes to today as «Sotuv yozilmagan» to be
    sold); «Bekor qilindi» — the client cancelled (not for one already sold: that
    sale is undone in Sotuvlar). Admins/managers or the client's own seller."""
    if request.method != "POST":
        return redirect(reverse("load_list"))
    today = timezone.localdate()
    # Back to today's page with the bell's window open while some are still waiting.
    back = redirect(_load_list_url(today) + "#kutilayotgan")
    choice = request.POST.get("qaror", "")
    with transaction.atomic():
        item = get_object_or_404(LoadItem.objects.select_for_update(of=("self",))
                                 .select_related("load", "client"), pk=item_pk)
        name = item.client.name
        if not _may_set_status(request.user, item):
            raise PermissionDenied
        if not _waiting_q(today).filter(pk=item.pk).exists():
            messages.info(request, f"“{name}” bo'yicha qaror allaqachon qilingan.")
            return back
        if choice not in DECISIONS or (choice == "yetkazildi" and not item.method):
            messages.error(request, f"“{name}” — nima qilishni tanlang.")
            return back
        was = item.load_id
        sold = bool(item.sale_id) or item.lines.filter(sale__isnull=False).exists()
        if choice in ("bugun", "kun"):
            day = today if choice == "bugun" else _parse_date(request.POST.get("sana"))
            if not day or not today <= day <= LOAD_LAST_DAY:
                messages.error(request, f"“{name}” — qaysi kunga: bugun yoki keyingi kunni tanlang.")
                return back
            _bring_to([item], day, request.user, restart=True)
            text = f"{_day_label(day)} kuniga o'tkazildi"
        elif choice == "bekor":
            if sold:
                messages.error(request, f"“{name}”ga sotuv yozilgan — bekor qilish uchun avval "
                                        f"sotuvni Sotuvlardan o'chiring.")
                return back
            item.status = LoadItem.Status.CANCEL
            item.save(update_fields=["status"])
            text = "zakaz bekor qilindi"
        else:
            item.status = LoadItem.Status.DONE
            item.save(update_fields=["status"])
            text = "yetkazilgan"
            if not item.sale_id:
                text += " — sotuvi yozilmagan: bugungi ro'yxatda ✓ Sotuvga bosing"
        AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", was,
                        f"Yuk #{was}: {name} — {text}"[:255])
    messages.success(request, f"“{name}”: {text}.")
    return back


#: How many days before an order's day a sale typed for that client in Sotuvlar is
#: still offered as that order's own («Sotildimi?»): the sale is often typed the
#: day the order is written, and the goods go the next day.
LINK_BACK_DAYS = 3


def _linkable_sales(item, today):
    """The client's sales that may be this order's own: typed from LINK_BACK_DAYS
    before its day up to today, and held by no planned stop — on no stop at all, or
    alone on a stop made just for it in Sotuvlar (`holders`, given up when the sale
    is tied to the order). Newest first."""
    first = min(item.carried_from or item.load.date, item.load.date)
    sales = (Sale.objects.filter(client_id=item.client_id, is_opening=False,
                                 date__gte=first - timedelta(days=LINK_BACK_DAYS), date__lte=today)
             .prefetch_related("items__product").order_by("-date", "-pk"))
    free = []
    for sale in sales:
        holders = list(LoadItem.objects.filter(Q(sale=sale) | Q(lines__sale=sale)).distinct())
        if all(h.via_sotuvlar and not h.lines.exclude(sale=sale).exists() for h in holders):
            sale.holders = holders
            sale.summary = ", ".join(
                f"{i.product.name} {_plain(i.weight / 1000 if i.dimension == Sale.Dimension.G else i.weight).replace('.', ',')} kg"
                for i in sale.items.all())
            free.append(sale)
    return free


def load_item_sold(request, item_pk):
    """«Sotildimi?»: an order whose day has passed, sold after all — ✓ was not
    pressed on its day. Asked on that day's row and in today's bell. Either its sale
    is already in Sotuvlar (often typed the day the order was written) and the order
    is tied to it — nothing is sold twice — or a new sale is made from its unsold
    products on the date given (its day, or any day up to today), with any kg typed
    here. Either way the order went: it is done. Who may: as ✓ — admins/managers or
    the client's own seller."""
    today = timezone.localdate()
    params = request.POST if request.method == "POST" else request.GET
    from_bell = params.get("qayer") == "qongiroq"
    item = get_object_or_404(LoadItem.objects.select_related("load", "client", "client__owner"),
                             pk=item_pk)
    name = item.client.name
    back = (_load_list_url(today) + "#kutilayotgan" if from_bell
            else _day_url(request, item.load.date, item.pk))
    if item.sale_id:
        messages.info(request, f"“{name}” allaqachon sotuvga aylangan.")
        return form_success(request, back)
    if not _may_edit_stop(request.user, item):
        raise PermissionDenied
    if item.load.date >= today:
        messages.error(request, f"“{name}”: o'z kunida ✓ Sotuvga bosiladi.")
        return form_success(request, back)

    def unsold(stop):
        return [l for l in stop.lines.select_related("product").order_by("pk") if not l.sale_id]

    def again(error, lines, candidates, picked, day, typed=None):
        typed = typed or {}
        for line in lines:
            line.kg_input = typed.get(line.pk, _plain(line.kg))
        context = {"item": item, "lines": lines, "candidates": candidates, "picked": picked,
                   "sana": day, "today": today, "from_bell": from_bell, "error": error,
                   "title": f"{name} — sotildimi?"}
        template = "crm/_stop_sold_modal.html" if is_ajax(request) else "crm/stop_sold.html"
        return render(request, template, context,
                      status=422 if error and is_ajax(request) else 200)

    lines = unsold(item)
    if not item.delivers or not lines or item.status == LoadItem.Status.CANCEL:
        messages.error(request, f"“{name}”: sotiladigan mahsulot yo'q"
                                + (" — zakaz bekor qilingan." if item.status == LoadItem.Status.CANCEL else "."))
        return form_success(request, back)
    if request.method != "POST":
        candidates = _linkable_sales(item, today)
        # A sale already typed is the likely answer: it is picked first.
        return again("", lines, candidates, str(candidates[0].pk) if candidates else "yangi",
                     item.load.date.isoformat())

    picked = request.POST.get("sotuv", "")
    raw_day = request.POST.get("sana", "")
    typed = {l.pk: request.POST.get(f"kg_{l.pk}", "").strip() for l in lines}
    with transaction.atomic():
        item = (LoadItem.objects.select_for_update(of=("self",))
                .select_related("load", "client", "client__owner").get(pk=item.pk))
        if item.sale_id:
            # Sold in the meantime (a double click, another tab).
            messages.info(request, f"“{name}” allaqachon sotuvga aylangan.")
            return form_success(request, back)
        all_lines = list(item.lines.select_for_update(of=("self",)).select_related("product")
                         .order_by("pk"))
        lines = [l for l in all_lines if not l.sale_id]
        candidates = _linkable_sales(item, today)
        if not lines:
            messages.info(request, f"“{name}”ning mahsulotlari allaqachon sotilgan.")
            return form_success(request, back)
        if picked == "yangi":
            day = _parse_date(raw_day)
            if not day or not date(2000, 1, 1) <= day <= today:
                return again("Qaysi kuni sotilganini tanlang — bugundan keyingi kun bo'lmaydi.",
                             lines, candidates, picked, raw_day, typed)
            bad, missing = [], []
            for line in lines:
                try:
                    kg = _kg_value(typed.get(line.pk, ""))
                except ValueError:
                    bad.append(line.product.name)
                    continue
                if kg is None:
                    missing.append(line.product.name)
                line.kg = kg
            if bad or missing:
                return again((f"Kg noto'g'ri: {', '.join(bad)}. " if bad else "")
                             + (f"Kg kiriting: {', '.join(missing)}." if missing else ""),
                             lines, candidates, picked, raw_day, typed)
            if item.client.owner.role != User.Role.SALES:
                return again("Mijoz sotuvchiga biriktirilmagan — sotuv kimning nomiga yozilishi "
                             "noma'lum. Mijozni sotuvchiga o'tkazing.",
                             lines, candidates, picked, raw_day, typed)
            for line in lines:
                LoadLine.objects.filter(pk=line.pk).update(kg=line.kg)
            sale, applied, _ = _sell_stop_lines(request.user, item, lines, all_lines, day)
            text = f"{day:%d.%m.%Y} sanasi bilan Sotuv #{sale.pk} yozildi — {sale.total_price:,.0f} so'm"
            if applied > 0:
                text += f" (avansdan {applied:,.0f} so'm yechildi)"
        else:
            sale = next((s for s in candidates if str(s.pk) == picked), None)
            if sale is None:
                return again("Sotuvni tanlang yoki «Yangi sotuv»ni belgilab sanasini kiriting.",
                             lines, candidates, picked, raw_day or item.load.date.isoformat(), typed)
            # The stop Sotuvlar made just for this sale gives it up: the order it was
            # typed for is where it belongs.
            for holder in sale.holders:
                holder.delete()
            _copy_sale_lines(item, sale, replace_unsold=True)
            if not item.lines.filter(sale__isnull=True).exists():
                item.sale = sale
            text = f"Sotuv #{sale.pk} ({sale.date:%d.%m.%Y}) ga bog'landi — yangi sotuv yozilmadi"
        item.status = LoadItem.Status.DONE
        item.save(update_fields=["sale", "status"])
        AuditLog.record(request.user, AuditLog.Action.UPDATE, "Yuk", item.load_id,
                        f"Yuk #{item.load_id}: {name} — sotilgan: {text}"[:255])
    messages.success(request, f"“{name}”: {text}.")
    return form_success(request, back)


def _day_filter_context(request, day, filters, tab, status, clients):
    """What the shared «Filtrlash» drawer and its chips need on the day page. The
    drawer lists the clients «Mijoz qo'shish» does (`clients`) and the products; the
    seller only for admins/managers. The day and its tabs ride along."""
    user = request.user
    reps = (User.objects.filter(is_active=True, role=User.Role.SALES).order_by("first_name", "username")
            if user.can_see_all_records else None)
    client = clients.filter(pk=filters["client"]).first() if filters["client"] else None
    product = Product.objects.filter(pk=filters["product"]).first() if filters["product"] else None
    rep = reps.filter(pk=filters["rep"]).first() if reps is not None and filters["rep"] else None
    chips = _filter_chips(request, [
        {"param": "client", "label": "Mijoz", "value": client.name if client else ""},
        {"param": "product", "label": "Mahsulot", "value": product.name if product else ""},
        {"param": "rep", "label": "Sotuvchi", "value": str(rep) if rep else ""},
    ])
    plain = (f"{reverse('load_list')}?sana={day.isoformat()}" + (f"&tur={tab}" if tab else "")
             + (f"&holat={status}" if status else ""))
    return {
        "filters": {**filters, "tur": tab},
        "has_filters": any(filters.values()),
        "active_filters": chips,
        "filter_count": len(chips),
        "reps": reps,
        "filter_url": reverse("load_list"),
        "filter_clear_url": plain,
        "drawer_keep": [{"name": "sana", "value": day.isoformat()}, {"name": "holat", "value": status}],
    }


def _render_day(request, day, items=None, posted_new=None, ahead=None):
    """The Yetkazish page for one day: every client of the day in lanes —
    «Buyurtmalar» (not decided how it leaves, or waiting for stock, and under it the
    later days' orders), «O'zi olib ketadi» (pickup and Yandex), «Mashinada» (with its
    route) and the cancelled ones. Each row opens in place to its products, kg and
    ✓ Sotuvga; one form saves all. After a failed save, `items` / `ahead` carry what
    was typed and `posted_new` the new rows as posted, so nothing entered is lost."""
    user = request.user
    if items is None:
        if day == timezone.localdate():
            _carry_over(day, user)
        items = _day_stops(day, user)
    if ahead is None:
        ahead = _ahead_stops(day, user)
    # «Filtrlash» (beside the day): only the clients it picks show — lanes, counts,
    # the later days' orders, the bell. Saving is unaffected: a row not on the page
    # sends nothing, and what isn't sent stays as saved.
    filters = _day_filters(request.POST if request.method == "POST" else request.GET, user)
    has_filters = any(filters.values())
    if has_filters:
        items = [i for i in items if _in_day_filter(i, filters)]
        ahead = [i for i in ahead if _in_day_filter(i, filters)]
    filter_qs = _day_filter_qs(filters)
    load = Load.objects.filter(date=day).order_by("created_at").first()
    clients = Client.objects.prefetch_related("phones", "locations").order_by("name")
    if not user.can_see_all_records:
        clients = clients.filter(owner=user)
    client_list = list(clients)
    new_rows = [r for r in (posted_new or [])
                if r["client"] or r["product"] or r["rolls"] or r["extra"]] or [{"key": "1"}]
    everything = list(items) + list(ahead)
    debts = dict(
        Sale.objects.filter(client_id__in=[i.client_id for i in everything if i.collects])
        .outstanding().values("client_id").annotate(s=Sum("remaining")).values_list("client_id", "s")
    )
    for item in everything:
        item.debt = debts.get(item.client_id) or Decimal("0")
    lanes = _lanes(items, user, ahead)
    truck = lanes["truck"]  # the truck lane: the route and Jo'natish go by it
    # What the truck still carries: not the delivered ones (nor, being out of the
    # lane, cancelled or waiting for stock) — its kg, rulon and missing locations.
    going = [i for i in truck if i.on_route]
    # Tabs: counts over the whole day (and the later days' orders under
    # «Buyurtmalar»), then only the open tab's lane (or, on «Hammasi», only the
    # clients in the picked status — of this day).
    tab, status = _day_tabs(request.POST if request.method == "POST" else request.GET)
    counts = {"": len(items) + len(ahead), "order": len(lanes["order"]) + len(ahead),
              "pickup": len(lanes["pickup"]), "truck": len(truck)}
    by_status = {value: sum(1 for i in items if i.status == value) for value, _ in DAY_STATUS_TABS}
    base = f"{reverse('load_list')}?sana={day.isoformat()}{filter_qs}"
    tabs = [{"label": label, "count": counts[value], "active": value == tab,
             "url": base + (f"&tur={value}" if value else "")} for value, label, _ in DAY_TABS]
    status_tabs = [{"label": label, "count": by_status[value], "active": value == status,
                    "url": base + (f"&holat={value}" if value != status else "")}
                   for value, label in DAY_STATUS_TABS]
    shown_ahead = ahead
    if tab:
        lanes = {name: (rows if name == tab else []) for name, rows in lanes.items()}
        shown_ahead = ahead if tab == "order" else []
    elif status:
        lanes = {name: [i for i in rows if i.status == status] for name, rows in lanes.items()}
        shown_ahead = []
    ahead_groups = []
    for item in shown_ahead:
        if not ahead_groups or ahead_groups[-1]["day"] != item.load.date:
            ahead_groups.append({"day": item.load.date, "label": _day_label(item.load.date),
                                 "rows": []})
        ahead_groups[-1]["rows"].append(item)
    shown = sum(len(rows) for rows in lanes.values()) + len(shown_ahead)
    # The day's progress leaves the cancelled out: they are not to be finished.
    active = [i for i in items if i.status != LoadItem.Status.CANCEL]
    add_day = (day + timedelta(days=1) if day == timezone.localdate() else day).isoformat()
    done = sum(1 for i in active if i.status == LoadItem.Status.DONE)
    # Which stop to open: the one just changed (?ochiq=), or any a failed save marked.
    opened = request.POST.get("ochiq") or request.GET.get("ochiq", "")
    kg_missing = request.GET.get("kgsiz", "")
    kg_line = request.GET.get("kgline", "")
    for item in everything:
        item.kg_missing = str(item.pk) == kg_missing
        for line in item.line_list:
            line.kg_missing = item.kg_missing and line.kg is None and kg_line in ("", str(line.pk))
        item.open = (str(item.pk) in (opened, kg_missing) or posted_new is not None and (
            getattr(item, "purpose_bad", False)
            or any(getattr(l, f"{f}_bad", False) for l in item.line_list
                   for f in ("rolls", "price", "kg", "size", "micron", "product"))
            or any(r.get(f"{f}_bad") for r in getattr(item, "added_input", [])
                   for f in ("product", "rolls", "price", "size", "micron"))))
    return render(request, "crm/load_day.html", {
        "tabs": tabs,
        "status_tabs": status_tabs,
        "tab": tab,
        "status": status,
        "shown": shown,
        # The route is the whole day's truck — a seller sees only their own clients,
        # so it is for admins/managers.
        # Not under a filter either: the route is the whole day's, the lane only part.
        "show_route": (user.can_see_all_records and bool(truck) and (tab in ("", "truck"))
                       and not status and not has_filters),
        "day": day,
        "day_label": _day_label(day),
        # The arrows and «Bugun» keep the open tab and the filter.
        "tab_qs": (f"&tur={tab}" if tab else "") + (f"&holat={status}" if status else "") + filter_qs,
        **_day_filter_context(request, day, filters, tab, status, clients),
        "prev_day": (day - timedelta(days=1)).isoformat(),
        "next_day": (day + timedelta(days=1)).isoformat(),
        "is_today": day == timezone.localdate(),
        "today": timezone.localdate(),
        "load": load,
        "items": items,
        "lanes": lanes,
        "ahead_groups": ahead_groups,
        "moved_on": ([s for s in _moved_on(day, user) if _in_day_filter(s, filters)]
                     if not tab and not status else []),
        # Today's page asks about the orders an earlier day passed without.
        "waiting": ([s for s in _waiting(day, user) if _in_day_filter(s, filters)]
                    if day == timezone.localdate() else []),
        "tomorrow": (day + timedelta(days=1)).isoformat(),
        "order_count": len(lanes["order"]) + len(shown_ahead),
        # Everything ordered in «Buyurtmalar» (this day and the later ones), added up:
        # what has to be ready — rulon by product and variant.
        "order_breakdown": _roll_breakdown([l for i in lanes["order"] + list(shown_ahead)
                                            if i.delivers for l in i.line_list]),
        "total": len(active),
        "done": done,
        "done_pct": round(done * 100 / len(active)) if active else 0,
        "may_change_load": bool(load) and _may_change_load(user, load),
        "start_max": timezone.localtime(start_limit(load)) if load else None,
        "truck_kg": sum((i.kg for i in going), Decimal("0")),
        # What the warehouse loads onto the truck: rulon by product and variant.
        "roll_breakdown": _roll_breakdown([l for i in going if i.delivers for l in i.line_list]),
        "truck_unweighed": sum(1 for i in going if i.unweighed),
        "missing": [_mark_mine(i.client, i.mine) for i in going if not i.place.has_location],
        # Every client, those already on the day too: a second order the same day
        # goes in as a row of its own (`_write_load_plan`).
        "clients": client_list,
        # «Mijoz qo'shish»: a client with more than one do'kon gets a «Do'kon» box once
        # picked (load.js) — its choices, by client pk.
        "client_shops": {c.pk: choices for c in client_list if (choices := _shop_choices(c))},
        "products": _pick_ordered_products(),
        # A product picked for a client opens its Narx at what they paid last time
        # (load.js), the same as on the sale form.
        "client_last_price_json": _client_last_price_map(user),
        "purposes": LoadItem.Purpose.choices,
        "methods": LoadItem.Method.choices,
        "size_suggestions": SIZE_SUGGESTIONS,
        "micron_suggestions": MICRON_SUGGESTIONS,
        "new_rows": new_rows,
        # «Mijoz qo'shish»: orders are written the day before they go, so on today's
        # page it adds to tomorrow (the delivery day); on another day's page, to that
        # day. Either can be changed there.
        "new_day": (request.POST.get("new_sana") if posted_new is not None else "") or add_day,
        "add_day": add_day,
        "failed": posted_new is not None,
        "adding": posted_new is not None and any(r.get("client") for r in posted_new),
        "auto_route": bool(load) and bool(truck) and posted_new is None
                      and (bool(load.ordered_at) or bool(request.GET.get("marshrut"))),
    })


def _save_day(request, day, load=None):
    """The day form's send: every box of this day's clients and of the later days'
    orders shown under «Buyurtmalar», and the new clients — into this day, or the day
    picked in «Mijoz qo'shish» («Qaysi kunga»). `load` is the Yuk the page was opened
    as (an old Yuk link); else the day's first one, unsaved while the day has none."""
    user = request.user
    load = (load or Load.objects.filter(date=day).order_by("created_at").first()
            or Load(date=day, created_by=user))
    items = _day_stops(day, user)
    ahead = _ahead_stops(day, user)
    new_load, target_items = load, None
    raw = (request.POST.get("new_sana") or "").strip()
    if raw and raw != day.isoformat():
        other = _parse_date(raw)
        if not other or not LOAD_FIRST_DAY <= other <= LOAD_LAST_DAY:
            messages.error(request, "«Qaysi kunga» — sanani to'g'ri tanlang.")
            return redirect(_day_url(request, day))
        new_load = (Load.objects.filter(date=other).order_by("created_at").first()
                    or Load(date=other, created_by=user))
        target_items = _day_stops(other, user)
    return _save_load_items(request, load, items, ahead, new_load, target_items)


def load_day_save(request):
    """The day page's one form: saves every client's boxes and adds the new ones,
    into the day's Yuk — made here the first time anything is added to the day."""
    if request.method != "POST":
        return redirect(reverse("load_list"))
    return _save_day(request, _load_day(request.POST.get("sana")))


def load_detail(request, pk):
    """A Yuk's old address: shows its day's page (the day is the Yuk now). Still
    takes the Yuk's own posts — the route order, the trucks' strategy, «Jo'natish»
    — and the day form's save."""
    load = get_object_or_404(Load.objects.select_related("created_by"), pk=pk)

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "reset":
            return _reset_load_order(request, load)
        if action == "strategy":
            return _set_strategy(request, load)
        if action == "start":
            return _set_start(request, load)
        if action == "money_car":
            return _use_money_car(request, load)
        if action == "money_car_off":
            return _drop_money_car(request, load)
        if action == "money_car_on":
            return _allow_money_car(request, load)
        if action == "items":
            return _save_day(request, load.date, load)
        return _save_load_order(request, load, _day_stops(load.date, request.user))

    return _render_day(request, load.date)


def _route_inputs(load, user):
    """What the day's route is worked out from: the stops the trucks (or the money
    car) still go to, the warehouse, distances, weights and debts. Shared by the
    route fragment and «Pul uchun mashina», so the button applies exactly the plan
    the page showed. `ready` is False while something is missing (no warehouse
    location, a client without one, nobody to visit)."""
    items = [i for i in _day_stops(load.date, user) if i.on_route]
    warehouse = Warehouse.load()
    ctx = {"items": items, "warehouse": warehouse, "ready": False, "by_road": False,
           # One clock for the whole answer — the page's live arrival times start from it.
           "now": timezone.now(),
           "road_note": "", "estimated": False, "unknown": False,
           "missing": [i.client for i in items if not i.place.has_location]}
    if not warehouse.has_location or not items or ctx["missing"]:
        return ctx
    depot = (float(warehouse.latitude), float(warehouse.longitude))
    dist, by_road, road_note = _road_distance([depot] + [_point(i.place) for i in items])
    per_roll = _kg_per_roll({l.product_id for i in items for l in i.line_list})
    weights = {i.pk: _stop_weight(i, per_roll) for i in items}
    ctx.update(
        ready=True, depot=depot, dist=dist, by_road=by_road, road_note=road_note,
        weights=weights, by_pk={i.pk: i for i in items},
        estimated=any(w[1] for w in weights.values()),
        unknown=any(w[2] for w in weights.values()),
        detour=1.0 if by_road else routing.ETA_DETOUR,
        # While the order isn't saved the system decides the money car afresh each
        # time (load_route records its choice); a saved order keeps the one it had.
        truck_items=[i for i in items if not (load.ordered_at and i.rides_money_car)],
        car_items=[i for i in items if load.ordered_at and i.rides_money_car],
    )
    return ctx


def _record_money_car(load, items, car_keys):
    """Write the system's money car choice onto the stops — no button: the day board
    numbers the car's stops P1, P2… in its order, and the truck's 1, 2… go on. Only
    stops whose choice changed are written."""
    order = {key: n for n, key in enumerate(car_keys, start=1)}
    for item in items:
        rides = item.pk in order
        position = order.get(item.pk) if rides else (None if item.money_car else item.position)
        if item.money_car != rides or (rides and item.position != position):
            LoadItem.objects.filter(pk=item.pk).update(money_car=rides, position=position)
            item.money_car, item.position = rides, position


def _money_car_plan(load, ctx, groups):
    """What the money car would save today, or None: only while it isn't in use, the
    trucks are chosen, and there are money-only stops on them. The suggested route
    takes it automatically; a saved order or «Pul mashinasisiz» only shows it."""
    if ctx["car_items"] or not groups or not all(truck for truck, _ in groups):
        return None
    # Its search takes every route as a vehicle out at the same time; a truck's 2-reys
    # is the same truck later, so the saving it would show is wrong. Not with trips.
    if max(routing.trip_numbers([truck for truck, _ in groups])) > 1:
        return None
    money = {i.pk for i in ctx["truck_items"] if i.purpose == LoadItem.Purpose.COLLECT}
    if not money:
        return None
    return routing.plan_money_car(ctx["depot"], [list(g) for _, g in groups], money,
                                  dist=ctx["dist"], detour=ctx["detour"])


def _route_card(load, ctx, truck, group, color, debts, eta_from, money=False, trip=1,
                trips=1, trip_start=None):
    """One vehicle's route as the page shows it: its stops with arrival times and
    what to collect, its km and load, the map line and the driver's message.

    `trip` is which reys this is of the truck's `trips`; a later reys leaves at
    `trip_start` (the truck back and loaded again). Its times still count in
    minutes from the day's departure `eta_from`, as the page moves them all on
    together."""
    depot, dist, weights, by_pk = ctx["depot"], ctx["dist"], ctx["weights"], ctx["by_pk"]
    measured = routing.build_route(truck, group, depot, dist=dist)
    stops = []
    for k, st in enumerate(group, start=1):
        item = by_pk[st.key]
        stops.append({
            "n": f"P{k}" if money else k, "item": item, "client": item.client,
            "place": item.place,
            # Which do'kon, for a client with more than one.
            "shop": (item.place_note or "asosiy do'kon") if item.shop_choices else "",
            "urgent": bool(item.urgent_at),
            "rolls": sum(l.rolls for l in item.line_list) if item.delivers else 0,
            "kg": weights[item.pk][0], "estimated": weights[item.pk][1],
            "unknown": weights[item.pk][2],
            "amount": _amount(item, debts.get(item.client_id)),
        })
    points = [_point(st["place"]) for st in stops]
    leaves = trip_start or eta_from
    arrivals, back = routing.arrival_times(depot, points, leaves, dist, ctx["detour"])
    for st, at in zip(stops, arrivals):
        st["eta"] = at
        # Minutes after departure: the page moves the times along with the clock (not
        # gone yet) or with the time typed in «Jo'nash vaqti», without a reload.
        st["eta_min"] = round((at - eta_from).total_seconds() / 60)
    google = route_share.google_route_links(depot, points)
    yandex = route_share.yandex_route_link(depot, points)
    name = "Pul olish mashinasi" if money else (truck.name if truck else "")
    trip_label = f"{trip}-reys" if trips > 1 else ""
    title = (f"Yuk #{load.pk} — {load.date:%d.%m.%Y}" + (f" — {name}" if name else "")
             + (f" — {trip_label}" if trip_label else ""))

    def driver_stops(map_url):
        # «⚡ ZARUR» in front of a client who asked to be first; the do'kon after the
        # name when the client has more than one — its address is the main one's.
        return [{"n": st["n"],
                 "name": ("⚡ ZARUR — " if st["urgent"] else "") + st["client"].name
                 + (f" ({st['shop']})" if st["shop"] else ""),
                 "amount": st["amount"],
                 "address": "" if st["item"].location_id else st["client"].address,
                 "phone": st["client"].phone,
                 "map_url": map_url(st["place"])} for st in stops]

    text = route_share.driver_message(title, driver_stops(lambda c: c.google_maps_url),
                                      google, yandex)
    # Telegram goes to drivers who open it in Yandex: Yandex links only — each stop
    # and the whole route (one link, no Google legs) — trimmed to Telegram's length.
    telegram_text = route_share.fit_for_telegram(
        title, driver_stops(lambda c: c.yandex_maps_url), yandex)
    capacity = truck.capacity_kg if truck else None
    return {
        "truck": truck, "money": money, "stops": stops, "km": measured.km, "kg": measured.kg,
        "trip": trip, "trip_label": trip_label,
        # When a later reys leaves: shown on its card, as it isn't the day's departure.
        "leaves": leaves if trip > 1 else None,
        "leaves_min": round((leaves - eta_from).total_seconds() / 60) if trip > 1 else None,
        "back": back if stops else None,
        "back_min": round((back - eta_from).total_seconds() / 60) if stops else None,
        "load_pct": min(100, round(measured.kg / capacity * 100)) if capacity else None,
        "over": bool(capacity) and measured.kg > capacity,
        "color": color,
        "path": road.path([depot] + points + [depot]) if ctx["by_road"] and points else None,
        "share": {"text": text, "title": title, "google_links": google,
                  "yandex_link": yandex,
                  **route_share.share_urls(text, google[0] if google else yandex,
                                           telegram_text=telegram_text,
                                           telegram_link=yandex)},
    }


def _trucks_text(going):
    """The trucks that go, for the route summary: "A + B", or with trips
    "A (2 reys) + B"."""
    trips = {}
    for r in going:
        trips[r["truck"]] = trips.get(r["truck"], 0) + 1
    return " + ".join(truck.name + (f" ({n} reys)" if n > 1 else "")
                      for truck, n in trips.items() if truck)


#: The money car's colour on the map and its card.
MONEY_CAR_COLOR = "--warning"


def _on_way(load, ctx, cards):
    """«$ Yo'l-yo'lakay»: debtors not on the day whose place — the main joylashuv or
    another do'kon — a vehicle passes close by (routing.on_way, straight lines). Each
    goes on the card of the vehicle it costs least on (`card["onway"]`), nearest
    first, to be added with «+ Marshrutga». The route is admins'/managers' only, so
    every seller's debtors are offered.

    Only money that is due by the route's day is asked for: receipts past their
    deadline, or whose deadline is that very day. A debt still inside its agreed
    term (bought yesterday on 14 days) isn't, and a client with only such debts isn't
    offered. The card shows the due amount, with the whole debt beside it when more
    is owed."""
    on_day = (LoadItem.objects.filter(load__date=load.date)
              .exclude(status=LoadItem.Status.CANCEL).values("client_id"))
    owed = Sale.objects.outstanding().exclude(client_id__in=on_day)
    due = {r["client_id"]: r for r in owed.filter(debt_deadline__lte=load.date)
           .values("client_id").annotate(s=Sum("remaining"), first=Min("debt_deadline"))
           .filter(s__gt=0)}
    if not due:
        return []
    totals = dict(owed.filter(client_id__in=list(due)).values("client_id")
                  .annotate(s=Sum("remaining")).values_list("client_id", "s"))
    clients = {c.pk: c for c in Client.objects.filter(pk__in=list(due))
               .select_related("owner").prefetch_related("locations", "phones")}
    places = []
    for c in clients.values():
        if c.has_location:
            places.append(((c.pk, None), _point(c)))
        places += [((c.pk, shop.pk), _point(shop)) for shop in c.shops]
    if not places:
        return []
    routes = [[routing.Stop(st["item"].pk, *_point(st["place"]), Decimal("0"))
               for st in card["stops"]] for card in cards]
    shops = {s.pk: s for c in clients.values() for s in c.shops}
    result = []
    for w in routing.on_way(ctx["depot"], routes, places):
        client, shop = clients[w.key[0]], shops.get(w.key[1])
        card = cards[w.route]
        stops = card["stops"]
        if w.after == 0:
            at = "ombordan chiqqach"
        elif w.after >= len(stops):
            at = "omborga qaytishda"
        else:
            at = f"{stops[w.after - 1]['n']}-manzildan keyin"
        debt, first = due[client.pk]["s"], due[client.pk]["first"]
        total = totals.get(client.pk, debt)
        late = (load.date - first).days
        entry = {"client": client, "shop": shop, "point": _point(shop or client),
                 "debt": debt, "debt_text": f"{debt:,.0f}".replace(",", " "),
                 # More owed than is due yet: the whole debt, for the driver to know.
                 "total_text": f"{total:,.0f}".replace(",", " ") if total > debt else "",
                 "due_text": f"muddati {late} kun o'tgan" if late > 0 else "muddati shu kuni",
                 "km": w.km, "at": at,
                 "minutes": round(routing.route_minutes(w.km, 1, routing.ETA_DETOUR))}
        card.setdefault("onway", []).append(entry)
        result.append(entry)
    return result


def load_route(request, pk):
    """«Marshrut tuzish»: the load's route as a page fragment — the truck(s), the
    order, the map and the driver's message. Until the order is saved it's the one
    crm/routing.py suggests, worked out afresh each time; trucks are chosen by
    `_load_groups`. Every stop needs a joylashuv first.

    Money-only stops given to the money car ride its own card, in the order the
    system finds; while the car isn't in use, «Pul uchun mashina» is offered when it
    would make the day cheaper (routing.plan_money_car)."""
    if not request.user.can_see_all_records:
        raise PermissionDenied  # the whole day's truck: not a seller's partial list
    load = get_object_or_404(Load, pk=pk)
    # Only the stops the truck still goes to — not pickups, Yandex, buyurtma or ones
    # already delivered — across the whole day (a second Yuk of the date included).
    ctx = _route_inputs(load, request.user)
    items, warehouse = ctx["items"], ctx["warehouse"]
    routes, error, money_route, money_offer, money_auto = [], "", None, None, False
    if not warehouse.has_location:
        error = ("Ombor joylashuvi belgilanmagan. Uni Mashinalar sahifasida belgilang."
                 if request.user.is_admin_role else
                 "Ombor joylashuvi belgilanmagan — uni administrator Mashinalar sahifasida "
                 "belgilashi kerak.")
    elif ctx["ready"]:
        debts = dict(
            Sale.objects.filter(client_id__in=[i.client_id for i in items if i.collects])
            .outstanding().values("client_id").annotate(s=Sum("remaining")).values_list("client_id", "s")
        )
        groups, error = ([], "")
        if ctx["truck_items"]:
            groups, error = _load_groups(load, ctx["truck_items"], ctx["depot"], ctx["dist"],
                                         ctx["weights"])
        money_offer = _money_car_plan(load, ctx, groups)
        car = None
        if money_offer and not load.ordered_at and not load.money_car_off:
            # The system's suggestion: the car goes, as the trucks are chosen — by
            # what is best. Saving the order saves it; «Pul mashinasisiz» turns it off.
            money_auto = True
            groups = _urgent_groups(
                [(truck, list(r)) for (truck, _), r in zip(groups, money_offer.truck_routes)],
                ctx["by_pk"], ctx["depot"], ctx["dist"])
            car = list(money_offer.car_route)
        if not load.ordered_at:
            _record_money_car(load, items, [st.key for st in car or []])
        # Arrival times (approximate until GPS): from when the trucks left, or —
        # not gone yet — from now, as if they left this minute.
        eta_from = load.started_at or load.planned_start or ctx["now"]
        # More than the trucks take in one go: a truck's 2-reys leaves once it is back
        # from the 1-reys and loaded again. Each truck keeps its colour on every reys.
        trips = routing.trip_numbers([truck for truck, _ in groups])
        count = Counter(truck for truck, _ in groups)
        free, colors = {}, {}
        for (truck, group), trip in zip(groups, trips):
            color = colors.setdefault(truck, ROUTE_COLORS[len(colors) % len(ROUTE_COLORS)])
            card = _route_card(load, ctx, truck, group, color, debts, eta_from, trip=trip,
                               trips=count[truck] if truck else 1, trip_start=free.get(truck))
            if truck is not None:
                # An emptied reys doesn't go: the next one leaves when this one would have.
                free[truck] = (card["back"] + timedelta(minutes=routing.ETA_RELOAD_MINUTES)
                               if card["back"] else free.get(truck))
            routes.append(card)
        if car is None and ctx["car_items"]:
            car_stops = [routing.Stop(i.pk, *_point(i.place), Decimal("0"))
                         for i in ctx["car_items"]]
            if all(i.position is not None for i in ctx["car_items"]):
                # The order written with «Pul uchun mashina» — the day board's P1, P2….
                car = sorted(car_stops, key=lambda st: ctx["by_pk"][st.key].position)
            else:
                car = routing.order_money_car(ctx["depot"], car_stops, dist=ctx["dist"])
        if car:
            money_route = _route_card(load, ctx, None, car, MONEY_CAR_COLOR, debts, eta_from,
                                      money=True)

    cards = routes + ([money_route] if money_route else [])
    map_data = None
    on_way = _on_way(load, ctx, cards) if cards else []
    if cards:
        map_data = {
            "depot": [float(warehouse.latitude), float(warehouse.longitude)],
            # A later reys numbers its pins "2.1, 2.2…": same truck, same colour, so
            # the label tells it from the 1-reys.
            "routes": [{"color": r["color"], "path": r["path"], "stops": [
                {"n": st["n"] if r["trip"] == 1 else f"{r['trip']}.{st['n']}",
                 "name": st["client"].name, "collect": st["item"].collects,
                 "urgent": st["urgent"],
                 "lat": _point(st["place"])[0], "lng": _point(st["place"])[1]}
                for st in r["stops"]]} for r in cards if r["stops"]],
            # «$»: debtors the route passes close by (not on the day yet).
            "onway": [{"name": w["client"].name, "debt": w["debt_text"],
                       "lat": w["point"][0], "lng": w["point"][1]} for w in on_way],
        }

    return render(request, "crm/_load_route.html", {
        "load": load,
        # Its forms post here, so a button comes back to the tab it was pressed on.
        "route_action": _load_url(load) + _route_tab_qs(request.GET),
        "warehouse": warehouse,
        "missing": ctx["missing"],
        "routes": routes,
        "money_route": money_route,
        "money_offer": money_offer,
        "money_auto": money_auto,
        "money_saving": money_car_saving(money_offer) if money_offer else "",
        "on_way": on_way,
        "going": [r for r in routes if r["stops"]],
        "trucks_text": _trucks_text([r for r in routes if r["stops"]]),
        "trip_count": max((r["trip"] for r in routes if r["stops"]), default=1),
        "km": sum(r["km"] for r in cards),
        "by_road": ctx["by_road"],
        "road_note": ctx["road_note"],
        "error": error,
        "map_data": map_data,
        "estimated": ctx["estimated"],
        "unknown": ctx["unknown"],
        "strategies": Load.Strategy.choices,
        "eta_now": ctx["now"],
        "eta_stop_minutes": routing.ETA_STOP_MINUTES,
        "eta_speed": routing.ETA_SPEED_KMH,
        "reload_minutes": routing.ETA_RELOAD_MINUTES,
        "unweighed": sum(1 for i in items if i.delivers for l in i.line_list if l.kg is None),
    })
