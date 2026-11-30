import calendar
import re
from bisect import bisect_right
from collections import namedtuple
from datetime import date, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import (
    Case,
    Count,
    DecimalField,
    ExpressionWrapper,
    F,
    Max,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce, TruncMonth
from django.utils import timezone

from .utils import UZ_MONTH_NAMES

MONEY = DecimalField(max_digits=18, decimal_places=2)
QTY = DecimalField(max_digits=18, decimal_places=3)
ZERO_QTY = Value(Decimal("0"), output_field=QTY)

# `date.weekday()` counts from Monday, so Sunday is 6. Named because the payroll asks
# "is this a Sunday" in several places and a bare 6 reads as nothing.
SUNDAY = 6

# How long a receipt is given to be paid when nobody says otherwise. It lives here
# rather than in forms.py because the Sale model itself needs it: a receipt written
# by an import or a fixture still has to carry a term.
DEFAULT_DEBT_DAYS = 14

# Reusable money aggregates for SaleItem querysets
REVENUE = ExpressionWrapper(F("weight") * F("price"), output_field=MONEY)
COST = ExpressionWrapper(F("weight") * F("cost_price"), output_field=MONEY)
PROFIT = ExpressionWrapper(F("weight") * (F("price") - F("cost_price")), output_field=MONEY)

# A gram figure in kilograms. Written as ×0.001 rather than ÷1000 on purpose:
# SQLite gives a stored 500.000 and a bare 1000 both INTEGER affinity, so the
# division truncates — 500 g came out as 0 kg instead of 0.5. A decimal factor
# can never be integer-affine, so the multiplication is right on every backend.
# (PostgreSQL, which production runs, divided correctly either way.)
GRAM_TO_KG = Value(Decimal("0.001"))

# A sale item's weight expressed in kilograms (gram sales are scaled down)
ITEM_WEIGHT_KG = Case(
    When(dimension="g", then=F("weight") * GRAM_TO_KG),
    default=F("weight"),
    output_field=QTY,
)

# Same conversions, reused for returned goods
RETURN_AMOUNT = ExpressionWrapper(F("weight") * F("price"), output_field=MONEY)
RETURN_COST = ExpressionWrapper(F("weight") * F("cost_price"), output_field=MONEY)
RETURN_WEIGHT_KG = Case(
    When(dimension="g", then=F("weight") * GRAM_TO_KG),
    default=F("weight"),
    output_field=QTY,
)


class MapPoint:
    """A place on the map with `latitude` / `longitude` (both or neither): the
    mijoz's main joylashuv and each of their other do'konlar read the same way."""

    @property
    def has_location(self):
        return self.latitude is not None and self.longitude is not None

    @property
    def _lat(self):
        return f"{self.latitude.normalize():f}"  # 41.300000 → "41.3"

    @property
    def _lng(self):
        return f"{self.longitude.normalize():f}"

    @property
    def coordinates(self):
        """"41.311081, 69.240562" — the form every map app accepts pasted back."""
        return f"{self._lat}, {self._lng}" if self.has_location else ""

    @property
    def google_maps_url(self):
        return f"https://www.google.com/maps?q={self._lat},{self._lng}"

    @property
    def yandex_maps_url(self):
        # Yandex writes the point longitude first.
        return f"https://yandex.uz/maps/?pt={self._lng},{self._lat}&z=17&l=map"

    @property
    def yandex_route_url(self):
        """Yandex navigation from wherever the phone is to the place — what the QR
        on the yuk xati opens. rtext is "from~to"; an empty "from" is "here"."""
        return f"https://yandex.uz/maps/?rtext=~{self._lat},{self._lng}&rtt=auto"


class Client(MapPoint, models.Model):
    name = models.CharField("Ismi", max_length=200)
    company = models.CharField("Kompaniya", max_length=200, blank=True)
    phone = models.CharField("Telefon", max_length=30, blank=True)
    address = models.CharField("Manzil", max_length=300, blank=True)
    # Where the mijoz actually is, beside the Manzil they describe it as. Both or
    # neither — ClientForm only ever writes the pair together.
    latitude = models.DecimalField("Kenglik", max_digits=9, decimal_places=6,
                                   null=True, blank=True)
    longitude = models.DecimalField("Uzunlik", max_digits=9, decimal_places=6,
                                    null=True, blank=True)
    # What the main joylashuv is («Chorsu, asosiy do'kon») — shown beside it, and to
    # tell it from the other do'konlar (`locations`) a delivery may go to instead.
    location_note = models.CharField("Joylashuv izohi", max_length=200, blank=True)
    notes = models.TextField("Izoh", blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="clients",
        verbose_name="Mas'ul sotuvchi",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Mijoz"
        verbose_name_plural = "Mijozlar"

    @classmethod
    def find_duplicate(cls, user, name, exclude_pk=None):
        """An existing client with the same name (case-insensitive), within the
        user's visible scope. Sales users only clash with their own clients;
        admins/managers clash with anyone's. Returns the match or None."""
        qs = cls.objects.filter(name__iexact=(name or "").strip())
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)
        if user is not None and not user.can_see_all_records:
            qs = qs.filter(owner=user)
        return qs.first()

    @property
    def search_text(self):
        """What a client picker matches typed words against: name, company, phone,
        the extra phones and whose they are, and address, lowercased, plus a
        digits-only copy of each phone so "998901234567" finds a stored
        "+998 90 123 45 67". Prefetch `phones` wherever many are listed."""
        phones = [self.phone or ""] + [p.phone for p in self.phones.all()]
        labels = [p.label for p in self.phones.all()]
        parts = [p for p in (self.name, self.company, *phones, self.address, *labels) if p]
        parts += [d for d in (re.sub(r"\D", "", p) for p in phones) if d]
        return " ".join(parts).lower()

    @property
    def search_subtitle(self):
        """"phone · address" — the muted second line of a picker result."""
        return " · ".join(p for p in (self.phone, self.address) if p)

    @property
    def shops(self):
        """The other do'konlar, in order — prefetch `locations` where many are listed."""
        return list(self.locations.all())

    def __str__(self):
        return self.name


class ClientLocation(MapPoint, models.Model):
    """One more do'kon of a mijoz, beside the main joylashuv on `Client` itself: a
    client with two or three shops gets the goods (or is asked for money) at the one
    a stop names (`LoadItem.location`). Always a point — a row with no place isn't
    kept. The note says which shop it is («Chorsu bozori, 2-do'kon»)."""

    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name="locations",
                               verbose_name="Mijoz")
    note = models.CharField("Izoh", max_length=200, blank=True)
    latitude = models.DecimalField("Kenglik", max_digits=9, decimal_places=6)
    longitude = models.DecimalField("Uzunlik", max_digits=9, decimal_places=6)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pk"]
        verbose_name = "Mijoz do'koni"
        verbose_name_plural = "Mijoz do'konlari"

    def __str__(self):
        return f"{self.client} — {self.note or self.coordinates}"


class ClientPhone(models.Model):
    """Another number the mijoz is reached on — their worker's, their accountant's —
    beside the main Telefon. Searching by it finds the client like the main one."""

    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name="phones")
    phone = models.CharField("Telefon", max_length=30)
    label = models.CharField("Kimning raqami", max_length=100, blank=True)

    class Meta:
        ordering = ["pk"]
        verbose_name = "Qo'shimcha telefon"
        verbose_name_plural = "Qo'shimcha telefonlar"

    def __str__(self):
        return f"{self.phone} ({self.label})" if self.label else self.phone


class ProductQuerySet(models.QuerySet):
    def with_stock(self, seller=None):
        """Annotate each product with stock_in, stock_out, and current stock (kg).

        With `seller`, the numbers are that seller's own ombor: goods received from
        production (`ProductionReceiptItem`) minus what they've sold, plus their
        restocked returns — and only movements dated on/after `OMBOR_START_DATE`
        count. Without a seller it's the legacy shared-warehouse view (StockEntry)."""
        if seller is not None:
            start = settings.OMBOR_START_DATE
            received = Subquery(
                ProductionReceiptItem.objects.filter(
                    product=OuterRef("pk"),
                    receipt__seller=seller,
                    receipt__date__gte=start,
                )
                .values("product")
                .annotate(s=Sum("quantity_kg"))
                .values("s"),
                output_field=QTY,
            )
            sold = Subquery(
                SaleItem.objects.filter(
                    product=OuterRef("pk"),
                    sale__sales_rep=seller,
                    sale__date__gte=start,
                )
                .values("product")
                .annotate(s=Sum(ITEM_WEIGHT_KG))
                .values("s"),
                output_field=QTY,
            )
            returned = Subquery(
                Return.objects.filter(
                    product=OuterRef("pk"),
                    sale__sales_rep=seller,
                    restock=True,
                    date__gte=start,
                )
                .values("product")
                .annotate(s=Sum(RETURN_WEIGHT_KG))
                .values("s"),
                output_field=QTY,
            )
        else:
            received = Subquery(
                StockEntry.objects.filter(product=OuterRef("pk"))
                .values("product")
                .annotate(s=Sum("quantity_kg"))
                .values("s"),
                output_field=QTY,
            )
            sold = Subquery(
                SaleItem.objects.filter(product=OuterRef("pk"))
                .values("product")
                .annotate(s=Sum(ITEM_WEIGHT_KG))
                .values("s"),
                output_field=QTY,
            )
            returned = Subquery(
                Return.objects.filter(product=OuterRef("pk"), restock=True)
                .values("product")
                .annotate(s=Sum(RETURN_WEIGHT_KG))
                .values("s"),
                output_field=QTY,
            )
        return self.annotate(
            stock_in=Coalesce(received, ZERO_QTY),
            stock_out=Coalesce(sold, ZERO_QTY),
            stock_returned=Coalesce(returned, ZERO_QTY),
        ).annotate(stock=F("stock_in") - F("stock_out") + F("stock_returned"))


class Product(models.Model):
    name = models.CharField("Nomi", max_length=200)
    sku = models.CharField("Artikul (SKU)", max_length=50, unique=True)
    description = models.TextField("Tavsif", blank=True)
    cost_price = models.DecimalField(
        "Tannarx (1 kg, so'm)", max_digits=14, decimal_places=2, default=0
    )
    price = models.DecimalField("Sotish narxi (1 kg, so'm)", max_digits=14, decimal_places=2)
    low_stock_threshold = models.DecimalField(
        "Kam qoldi chegarasi (kg)", max_digits=12, decimal_places=3, default=0
    )
    # Whether a sale line for this product offers the Razmer / Mikron dropdowns.
    # The 5 film products have both; the ҚОП (bag) products have neither.
    has_size = models.BooleanField("Razmer bor", default=False)
    has_micron = models.BooleanField("Mikron bor", default=False)
    # The line this product is added into on the monthly report. The firm closes a
    # month in four lines — ОҚ, ҚОРА, НОВВОТ, КОП — though it sells eight products:
    # ОҚ ЯЛТИРОҚ is counted with ОҚ, КЎК with НОВВОТ, every bag with КОП. Free text so
    # a new line needs no code; empty means the product is a line of its own.
    report_group = models.CharField(
        "Hisobot guruhi", max_length=60, blank=True,
        help_text="Oylik hisobotda shu nom ostida qo'shib ko'rsatiladi (masalan: ОҚ, "
                  "НОВВОТ, КОП). Bo'sh qolsa — mahsulot o'z nomi bilan chiqadi.",
    )
    is_active = models.BooleanField("Faol", default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = ProductQuerySet.as_manager()

    class Meta:
        ordering = ["name"]
        verbose_name = "Mahsulot"
        verbose_name_plural = "Mahsulotlar"

    def cost_price_for(self, dimension):
        """Cost price per one unit of the given dimension (product prices are per kg)."""
        if dimension == Sale.Dimension.G:
            return self.cost_price / Decimal(1000)
        return self.cost_price

    @property
    def total_received(self):
        return self.stock_entries.aggregate(s=Sum("quantity_kg"))["s"] or Decimal("0")

    @property
    def total_sold(self):
        return self.sale_items.aggregate(s=Sum(ITEM_WEIGHT_KG))["s"] or Decimal("0")

    @property
    def total_returned(self):
        """Restocked returns (in kg) that flow back into the warehouse."""
        return (
            self.returns.filter(restock=True).aggregate(s=Sum(RETURN_WEIGHT_KG))["s"]
            or Decimal("0")
        )

    @property
    def current_stock(self):
        return self.total_received - self.total_sold + self.total_returned

    @property
    def is_low_stock(self):
        return self.current_stock <= self.low_stock_threshold

    def __str__(self):
        return self.name


def _sale_item_sum(expr):
    """A subquery summing an item money-expression for one sale (avoids join fan-out)."""
    return Coalesce(
        Subquery(
            SaleItem.objects.filter(sale=OuterRef("pk"))
            .values("sale")
            .annotate(s=Sum(expr))
            .values("s"),
            output_field=MONEY,
        ),
        Value(Decimal("0"), output_field=MONEY),
    )


# What a payment actually leaves in the SELLER's till: the gross paid minus the bank
# fee. Cash/card carry no commission, so net == amount there. The till loses the fee
# whichever way `commission_payer` points — the bank takes its cut before the money
# lands. Who ends up bearing it is a debt-side question; see PAYMENT_CREDIT.
PAYMENT_NET = ExpressionWrapper(F("amount") - F("commission"), output_field=MONEY)


# What a payment takes off the CLIENT's debt. Per-payment choice: with the fee on the
# seller the client is credited everything they sent; with the fee on the client only
# the net clears, so they still owe the bank's cut.
PAYMENT_CREDIT = Case(
    When(commission_payer="client", then=F("amount") - F("commission")),
    default=F("amount"),
    output_field=MONEY,
)


# Payment kinds that represent the client paying money INTO a sale. The
# settlement kinds also carry a `sale`, but they move money the other way,
# so they must never be counted here — see `_sale_settlement_sum`.
PAYING_KINDS = ("sale", "debt", "advance_used")


# Money handed BACK to the client on a sale, grouped by what it does to the till.
# Two situations produce it and they must stay tellable apart — goods came back
# (return_*), or the goods are still with the client and only the price was wrong
# (adjust_*) — but the money behaves identically, so every balance reads the group,
# never the individual kind. Written as raw strings, like PAYING_KINDS above,
# because they are needed before `Payment.Kind` exists.
#
# CREDIT_BACK: nothing leaves the drawer — the cash is already in it from the
# original payment and is merely re-labelled as the client's advance credit.
# REFUND: cash physically handed over, so it leaves the till.
CREDIT_BACK_KINDS = ("return_credit", "adjust_credit")
REFUND_KINDS = ("refund_out", "adjust_refund")
SETTLEMENT_KINDS = CREDIT_BACK_KINDS + REFUND_KINDS


# Everything that takes cash back OUT of the till and hands it to a client. The
# settlement refunds above are one route; giving a client their prepaid advance back
# (`advance_out`) is the other, and it hangs off no sale at all. They are grouped
# because every till figure — cash on hand, the chiqim ledger, the drawer summary —
# cares only that the money left, not why. What tells them apart is the debt side:
# a refund settles a receipt, an advance return only shrinks the credit the client
# was holding (see `client_advance_balance`).
CASH_OUT_KINDS = REFUND_KINDS + ("advance_out",)


# The two sides of a client's advance pool. Credit goes in as a deposit or as money
# owed back on a sale; it leaves either onto a receipt (`advance_used`) or into the
# client's hand (`advance_out`). `client_advance_balance` is deposits minus spent, and
# the batched maps in the views must count exactly these — a list that disagrees with
# the balance on the client's own page is worse than no figure at all.
ADVANCE_DEPOSIT_KINDS = ("advance_in",) + CREDIT_BACK_KINDS
ADVANCE_SPENT_KINDS = ("advance_used", "advance_out")


# A deposit whose figure was wrong can be corrected without rewriting the day it was
# taken: the difference is written as its own dated row instead. Money-wise such a row
# is an ordinary deposit or an ordinary advance return — no till or balance figure
# needs to know it apart, which is exactly why it gets no new `Payment.Kind`. Only the
# screens care, so that a correction is not read as "the client took their money back",
# and they tell it by this note prefix.
ADVANCE_ADJUST_NOTE = "Avans tuzatildi"


# A debt taken off a client's account with no money behind it is written as an
# ordinary debt payment kept out of every till (`is_opening`), for the same reason as
# above: the receipt's balance already knows how to read a payment, and no till figure
# counts one flagged that way. This note is how the screens tell it from money the
# client actually handed over.
DEBT_CLEAR_NOTE = "Qarz o'chirildi"


def _sale_paid_sum():
    """A subquery summing the payments credited against one sale.

    How much a transfer clears depends on who was made to carry the bank's fee — see
    `PAYMENT_CREDIT`. With the fee on the seller a 100k transfer clears the full 100k;
    with it on the client only 95k of the debt goes away and they still owe 5k."""
    return Coalesce(
        Subquery(
            Payment.objects.filter(sale=OuterRef("pk"), kind__in=PAYING_KINDS)
            .values("sale")
            .annotate(s=Sum(PAYMENT_CREDIT))
            .values("s"),
            output_field=MONEY,
        ),
        Value(Decimal("0"), output_field=MONEY),
    )


def _sale_settlement_sum():
    """A subquery summing what has been given back to the client on one sale —
    settled either as advance credit (CREDIT_BACK_KINDS) or as cash handed over
    (REFUND_KINDS). Two things put money here: the excess of a return over the debt
    it cancelled, and a downward price correction on an already-paid sale.

    This is what stops such a sale from sitting at a permanent negative balance: the
    value leaves via `returned` (or via the lower total), the money the client had
    already paid comes back via `settled`, and the receipt lands back on zero."""
    return Coalesce(
        Subquery(
            Payment.objects.filter(
                sale=OuterRef("pk"),
                kind__in=SETTLEMENT_KINDS,
            )
            .values("sale")
            .annotate(s=Sum("amount"))
            .values("s"),
            output_field=MONEY,
        ),
        Value(Decimal("0"), output_field=MONEY),
    )


def _sale_return_sum(expr, restocked_only=False):
    """A subquery summing a money-expression over the returns on one sale.

    `restocked_only` limits it to goods that physically came back into the warehouse —
    the distinction that decides whether a return also relieves the seller of the
    tannarx they owe production."""
    qs = Return.objects.filter(sale=OuterRef("pk"))
    if restocked_only:
        qs = qs.filter(restock=True)
    return Coalesce(
        Subquery(
            qs.values("sale").annotate(s=Sum(expr)).values("s"),
            output_field=MONEY,
        ),
        Value(Decimal("0"), output_field=MONEY),
    )


class SaleQuerySet(models.QuerySet):
    def with_totals(self):
        """Annotate each sale (header) with revenue/cost/profit over its items.

        `total` and `cost_total` stay GROSS — they are what was sold, and reports read
        them that way. Returns are exposed alongside as `returned` /
        `returned_cost_total`, with `net_revenue` / `net_cost_total` giving the
        after-returns figures.

        Only restocked returns give their tannarx back: if the goods did not come back
        into the warehouse they were still consumed, so the cost stands and
        `profit_total` absorbs it as a loss.

        Annotation names deliberately differ from the same-meaning properties on Sale
        (`net_total`, `net_cost`, `returned_cost`) — Django assigns annotations onto the
        instance, and a name shared with a read-only property blows up on assignment."""
        return self.annotate(
            total=_sale_item_sum(REVENUE),
            cost_total=_sale_item_sum(COST),
            returned=_sale_return_sum(RETURN_AMOUNT),
            returned_cost_total=_sale_return_sum(RETURN_COST, restocked_only=True),
        ).annotate(
            net_revenue=F("total") - F("returned"),
            net_cost_total=F("cost_total") - F("returned_cost_total"),
        ).annotate(profit_total=F("net_revenue") - F("net_cost_total"))

    def with_balance(self):
        """with_totals plus paid / settled / remaining, so debt status can be filtered
        in SQL.

        Returned goods shrink what the client owes (`net_revenue`); money already handed
        back to them for those goods shrinks what they are credited with having paid
        (`net_paid`). A sale that is fully returned and fully settled lands on exactly
        zero either way round."""
        return self.with_totals().annotate(
            paid=_sale_paid_sum(),
            settled=_sale_settlement_sum(),
        ).annotate(
            net_paid=F("paid") - F("settled"),
        ).annotate(
            # opening_amount (0 on a normal sale) is the carried-over pre-CRM debt; it
            # lifts the receivable without ever touching the revenue/profit annotations.
            remaining=F("net_revenue") - F("net_paid") + F("opening_amount")
        )

    def outstanding(self):
        """Sales that still owe money (a receivable / qarz)."""
        return self.with_balance().filter(remaining__gt=0)

    def visible_to(self, user):
        return self if user.can_see_all_records else self.filter(sales_rep=user)

    def real(self):
        """Only genuine sales — drops the opening-balance carry-overs. The sales lists
        and sales figures use this; the debt/receivable views deliberately do not, so a
        client's old balance still shows as money owed."""
        return self.filter(is_opening=False)


class Sale(models.Model):
    """A sale receipt (chek): one client, one date/deadline, one or more line items."""

    class Dimension(models.TextChoices):
        KG = "kg", "kg"
        G = "g", "g"

    date = models.DateField("Sana", default=timezone.localdate)
    client = models.ForeignKey(
        Client, on_delete=models.PROTECT, related_name="sales", verbose_name="Mijoz"
    )
    sales_rep = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="sales",
        verbose_name="Sotuvchi",
    )
    # Who actually typed the sale in — the seller themselves, or an admin/manager
    # writing it in a seller's name. Empty on sales made before it existed and on
    # imported ones. Named apart from the `created_by` of Payment/Expense/Return,
    # which there means whose till.
    entered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="entered_sales",
        verbose_name="Kiritgan",
    )
    # Every sale is a receivable with a deadline; "paid" is derived from payments.
    # The deadline is not a fixed date: it is the agreed term from the sale date until
    # the client repays something, and the day of that repayment from then on — see
    # `recompute_client_debt_deadlines`. The term is stored separately because once
    # the deadline has been reset it no longer says what was agreed.
    debt_deadline = models.DateField("To'lov muddati", null=True, blank=True)
    debt_term_days = models.PositiveIntegerField(
        "Qarz muddati (kun)", null=True, blank=True
    )
    note = models.CharField("Izoh", max_length=255, blank=True)
    # An opening balance carried over from before go-live: a client's old debt that
    # was never a CRM sale. Such a "sale" has NO line items — the debt is this amount
    # alone, and it flows into `debt_remaining`/`remaining` only. Because it has no
    # items, every revenue/cost/profit/sold-kg report (which sums SaleItems) ignores
    # it automatically; it shows up purely as a receivable. Paid down by ordinary debt
    # payments. `is_opening` marks these so the sales lists can hide them.
    is_opening = models.BooleanField("Ochilish qoldig'i", default=False)
    opening_amount = models.DecimalField(
        "Ochilish qarzi (so'm)", max_digits=18, decimal_places=2, default=0
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = SaleQuerySet.as_manager()

    class Meta:
        ordering = ["-date", "-created_at"]
        verbose_name = "Sotuv"
        verbose_name_plural = "Sotuvlar"

    @property
    def delivery_stop(self):
        """The Yetkazish stop this sale belongs to: the one it sold whole, or the one
        whose products it sold one by one. None for a sale with no delivery."""
        stop = getattr(self, "load_item", None)
        if stop is not None:
            return stop
        line = next(iter(self.load_lines.all()), None)
        return line.item if line else None

    @property
    def total_price(self):
        return sum((item.total_price for item in self.items.all()), Decimal("0"))

    @property
    def total_cost(self):
        return sum((item.total_cost for item in self.items.all()), Decimal("0"))

    @property
    def profit(self):
        """After-returns profit. A non-restocked return drops the revenue but keeps
        the cost, so writing goods off shows up here as a loss."""
        return self.net_total - self.net_cost

    @property
    def item_summary(self):
        """Short label for list rows: the first product's name (with its razmer/mikron
        when the line has one) plus a "+N" for any further lines."""
        if self.is_opening:
            return "Ochilish qoldig'i (eski qarz)"
        items = list(self.items.all())
        if not items:
            return "—"
        item = items[0]
        first = item.product.name
        if item.variant_label:
            first = f"{first} · {item.variant_label}"
        extra = len(items) - 1
        return f"{first}  +{extra}" if extra > 0 else first

    @property
    def paid_amount(self):
        # Credited, not gross: a transfer whose fee was put on the client clears only
        # its net. Limited to the kinds that move money IN — a settlement row also
        # carries this sale.
        return (
            self.payments.filter(kind__in=PAYING_KINDS)
            .aggregate(s=Sum(PAYMENT_CREDIT))["s"]
            or Decimal("0")
        )

    @property
    def settled_amount(self):
        """Money handed back to the client on this sale — the over-returned excess or a
        downward price correction, parked as advance credit or paid out in cash."""
        return (
            self.payments.filter(kind__in=SETTLEMENT_KINDS)
            .aggregate(s=Sum("amount"))["s"]
            or Decimal("0")
        )

    @property
    def returned_amount(self):
        return sum((r.amount for r in self.returns.all()), Decimal("0"))

    @property
    def returned_cost(self):
        """Tannarx of returns that went back into the warehouse — the only ones that
        relieve the seller of what they owe production."""
        return sum(
            (r.cost_amount for r in self.returns.all() if r.restock), Decimal("0")
        )

    @property
    def net_total(self):
        """What the client owes before payments: sold value minus returns."""
        return self.total_price - self.returned_amount

    @property
    def net_cost(self):
        return self.total_cost - self.returned_cost

    @property
    def debt_remaining(self):
        # opening_amount is the pre-CRM carried-over debt (0 on a normal sale); it adds
        # straight onto what the client owes and is whittled down by debt payments.
        return (
            self.net_total + self.opening_amount - (self.paid_amount - self.settled_amount)
        )

    @property
    def term_days(self):
        """The agreed credit window in days. Receipts written before the term was
        stored fall back to the gap their own dates were created with."""
        if self.debt_term_days is not None:
            return self.debt_term_days
        if self.debt_deadline and self.date:
            return max((self.debt_deadline - self.date).days, 0)
        return DEFAULT_DEBT_DAYS

    @property
    def repaid_on(self):
        """The day the client last paid money in against their debt after this receipt
        was written, or None if they have not.

        It is the CLIENT's repayment, not this receipt's: payments go to the oldest
        receipt first, so a client who owes on five receipts and hands over 20 000 000
        usually leaves the rest on receipts the money never touched. What they still
        owe is due from the day they paid all the same — see `client_repayment_dates`
        for which payments count."""
        if not self.client_id or not self.date:
            return None
        return last_repayment_after(client_repayment_dates(self.client_id), self.date)

    def recompute_debt_deadline(self, commit=True, repayments=None):
        """Restart the counter at zero on every repayment.

        A client who owed 20 500 000 for 80 days and has just handed over 20 000 000 is
        not 80 days late on the 500 000 that is left. That remainder is due now: the
        badge reads "Bugun" on the day they paid and starts counting up again the next
        morning, so what the page shows is how long it has been since they last paid.

        Until the first repayment the deadline is the agreed term from the sale date,
        exactly as it always was. A repayment made while that term is still running
        does not pull the deadline in: paying part early must never make the client
        late sooner than agreed. Nothing is nudged — the date is derived every time —
        so voiding or re-dating a payment puts the old overdue days back by itself.

        One repayment moves every receipt of the client, so after money changes call
        `recompute_client_debt_deadlines`; this method alone is for a receipt whose own
        date or term changed. `repayments` is the client's `client_repayment_dates`,
        passed in by that loop so it is read once rather than once per receipt.

        Returns the deadline. `commit=False` leaves the row unsaved for a caller that
        is about to save it anyway."""
        fields = []
        if self.debt_term_days is None:
            # Pin the term down before the clock first moves, or a later edit would
            # read it back out of dates that no longer describe the agreement.
            self.debt_term_days = self.term_days
            fields.append("debt_term_days")
        agreed = self.date + timedelta(days=self.debt_term_days)
        if repayments is None:
            repaid_on = self.repaid_on
        else:
            repaid_on = last_repayment_after(repayments, self.date)
        deadline = max(agreed, repaid_on) if repaid_on else agreed
        if deadline != self.debt_deadline:
            self.debt_deadline = deadline
            fields.append("debt_deadline")
        if fields and commit and self.pk:
            self.save(update_fields=fields)
        return self.debt_deadline

    @property
    def is_paid(self):
        return self.debt_remaining <= 0

    @property
    def is_outstanding(self):
        """Still owes money — a live debt/receivable."""
        return self.debt_remaining > 0

    @property
    def is_overdue(self):
        return (
            self.is_outstanding
            and self.debt_deadline is not None
            and self.debt_deadline < timezone.localdate()
        )

    def __str__(self):
        return f"{self.date} · {self.client}"


def client_repayment_dates(client_id):
    """Every day the client paid money in against a debt, oldest first.

    A payment counts when it was made after the day of the receipt it went to. Money
    handed over on the day of a sale — at the counter, or drawn from their advance —
    is part of that sale, not a repayment of anything older, so it restarts nobody's
    counter."""
    return list(
        Payment.objects.filter(
            sale__client_id=client_id, kind__in=PAYING_KINDS, date__gt=F("sale__date")
        )
        .order_by("date")
        .values_list("date", flat=True)
        .distinct()
    )


def last_repayment_after(repayments, day):
    """The latest of `repayments` (sorted, as `client_repayment_dates` returns them)
    that falls after `day`, or None."""
    return repayments[-1] if bisect_right(repayments, day) < len(repayments) else None


def recompute_client_debt_deadlines(client_id):
    """Re-derive the deadline on every receipt of one client.

    Call it after anything that adds, removes or re-dates a client's payment, or moves
    one of their receipts' dates: one repayment restarts the counter on all of their
    older receipts, not only the one the money was booked to. Paid receipts are
    included so a receipt that opens up again (a voided payment, a deleted return)
    already carries the right date."""
    if not client_id:
        return
    repayments = client_repayment_dates(client_id)
    for sale in Sale.objects.filter(client_id=client_id).only(
        "pk", "client_id", "date", "debt_deadline", "debt_term_days"
    ):
        sale.recompute_debt_deadline(repayments=repayments)


class SaleItem(models.Model):
    """One product line on a sale receipt."""

    sale = models.ForeignKey(
        Sale, on_delete=models.CASCADE, related_name="items", verbose_name="Sotuv"
    )
    product = models.ForeignKey(
        Product, on_delete=models.PROTECT, related_name="sale_items", verbose_name="Mahsulot"
    )
    dimension = models.CharField(
        "O'lchov birligi", max_length=2, choices=Sale.Dimension.choices, default=Sale.Dimension.KG
    )
    weight = models.DecimalField("Og'irligi", max_digits=12, decimal_places=3)
    # How many rolls the weight came in — what the driver counts at the gate. Only a
    # count: price and tannarx stay per kg for the whole line, and every weight/money
    # figure reads `weight` alone. Blank on lines written before it was asked.
    rolls = models.PositiveIntegerField("Rulon soni", null=True, blank=True)
    price = models.DecimalField("Narxi (1 birlik, so'm)", max_digits=14, decimal_places=2)
    cost_price = models.DecimalField(
        "Tannarxi (1 birlik, so'm)", max_digits=14, decimal_places=2
    )
    # Razmer (roll width) and mikron (thickness) as they were written on the older
    # receipts, back when the sale form asked for them line by line. It no longer
    # does — the catalogue carries the thickness in the product itself, so picking
    # the product already says which one it is, and two boxes per line were slowing
    # the seller down for nothing. Kept because the receipts that have them are real
    # and the ombor report still shows their labels; new lines leave them empty.
    size = models.CharField("Razmer", max_length=20, blank=True)
    micron = models.CharField("Mikron", max_length=20, blank=True)
    # Order fulfilment. `fulfilled_kg` is how much of the line has been backed by
    # stock (partial fills allowed); `fulfilled_at` is set only once it's FULLY
    # filled. A line sold short (zakaz) starts at 0 and gets topped up as stock
    # arrives. Orthogonal to the ombor stock math — a pending line still counts as
    # sold.
    fulfilled_kg = models.DecimalField(
        "Bajarilgan miqdor (kg)", max_digits=12, decimal_places=3, default=0
    )
    fulfilled_at = models.DateField("To'liq bajarilgan sana", null=True, blank=True)
    fulfilled_by_receipt = models.ForeignKey(
        "ProductionReceipt",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="fulfilled_items",
        verbose_name="Qabul (biriktirilgan)",
    )

    class Meta:
        verbose_name = "Sotuv qatori"
        verbose_name_plural = "Sotuv qatorlari"

    @property
    def is_pending(self):
        """A zakaz line not yet fully backed by stock."""
        return self.fulfilled_at is None

    @property
    def pending_kg(self):
        """The still-unfilled quantity of this line, in kg."""
        return max(Decimal("0"), self.weight_kg - self.fulfilled_kg)

    @property
    def weight_kg(self):
        if self.dimension == Sale.Dimension.G:
            return self.weight / Decimal("1000")
        return self.weight

    @property
    def variant_label(self):
        """Razmer + mikron as a short label ("1,5м · 015"), or "" if the line has
        neither — used wherever the sold item is shown."""
        return " · ".join(p for p in (self.size, self.micron) if p)

    @property
    def total_price(self):
        return self.weight * self.price

    @property
    def total_cost(self):
        return self.weight * self.cost_price

    @property
    def profit(self):
        return self.total_price - self.total_cost

    def __str__(self):
        return f"{self.product.name}: {self.weight} {self.dimension}"


class Return(models.Model):
    """Goods returned from a sale. Credits the client's debt by the returned
    value and, when restocked, flows the quantity back into the warehouse.

    A return always points at the exact sale line it reverses. Product, dimension,
    price and cost_price are copied from that line by `save()` and are never typed
    in by hand — a free-typed price would let a seller shrink a debt by more than
    the goods were sold for, and a line-level link keeps things unambiguous when the
    same product appears twice on one receipt at different prices."""

    sale = models.ForeignKey(
        Sale, on_delete=models.CASCADE, related_name="returns", verbose_name="Sotuv"
    )
    sale_item = models.ForeignKey(
        SaleItem, on_delete=models.CASCADE, related_name="returns", verbose_name="Sotuv qatori"
    )
    product = models.ForeignKey(
        Product, on_delete=models.PROTECT, related_name="returns", verbose_name="Mahsulot"
    )
    dimension = models.CharField(
        "O'lchov birligi", max_length=2, choices=Sale.Dimension.choices, default=Sale.Dimension.KG
    )
    weight = models.DecimalField("Og'irligi", max_digits=12, decimal_places=3)
    price = models.DecimalField("Narxi (1 birlik, so'm)", max_digits=14, decimal_places=2)
    # Tannarx of the returned goods, snapshotted from the sale line. Drives both the
    # profit adjustment and — only when restocked — the seller's production debt.
    cost_price = models.DecimalField(
        "Tannarxi (1 birlik, so'm)", max_digits=14, decimal_places=2, default=0
    )
    date = models.DateField("Sana", default=timezone.localdate)
    restock = models.BooleanField("Omborga qaytarilsin", default=True)
    note = models.CharField("Izoh", max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="returns",
        verbose_name="Kim qabul qildi",
    )
    # The settlement this return generated for its excess value — money the client had
    # already paid and is owed back: a REFUND_OUT cash payout or a RETURN_CREDIT advance.
    # Null when the return only cancelled open debt (no money moved). Kept as an explicit
    # link so undoing the return voids exactly the right till entry instead of guessing.
    settlement = models.ForeignKey(
        "Payment",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="settled_return",
        verbose_name="Hisob-kitob to'lovi",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]
        verbose_name = "Qaytarish"
        verbose_name_plural = "Qaytarishlar"

    def save(self, *args, **kwargs):
        """Mirror the sale line's identity and pricing onto the return, so the two can
        never drift apart. The seller only ever chooses a line and a quantity."""
        item = self.sale_item
        self.sale_id = item.sale_id
        self.product_id = item.product_id
        self.dimension = item.dimension
        self.price = item.price
        self.cost_price = item.cost_price
        super().save(*args, **kwargs)

    @property
    def weight_kg(self):
        if self.dimension == Sale.Dimension.G:
            return self.weight / Decimal("1000")
        return self.weight

    @property
    def amount(self):
        """Revenue reversed by this return — what the client is credited."""
        return self.weight * self.price

    @property
    def cost_amount(self):
        """Tannarx of the returned goods."""
        return self.weight * self.cost_price

    def __str__(self):
        return f"Qaytarish · {self.product.name}: {self.weight} {self.dimension}"


class StockEntry(models.Model):
    """A warehouse stock movement (kirim / adjustment), in kg. Positive adds stock,
    negative removes it (write-off or correction)."""

    product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name="stock_entries", verbose_name="Mahsulot"
    )
    date = models.DateField("Sana", default=timezone.localdate)
    quantity_kg = models.DecimalField("Miqdori (kg)", max_digits=12, decimal_places=3)
    note = models.CharField("Izoh", max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="stock_entries",
        verbose_name="Kim qo'shdi",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]
        verbose_name = "Ombor harakati"
        verbose_name_plural = "Ombor harakatlari"

    def __str__(self):
        sign = "+" if self.quantity_kg >= 0 else ""
        return f"{self.product.name}: {sign}{self.quantity_kg} kg ({self.date})"


class PaymentQuerySet(models.QuerySet):
    def till_income(self):
        """Only payments that represent real cash arriving in a till.

        ADVANCE_USED is excluded: that money already entered the till as an ADVANCE_IN
        deposit, so counting the consumption again would double it. So is CREDIT_BACK —
        likewise already in the till from the original payment, merely re-labelled as
        the client's credit — and so is every CASH_OUT kind, which is money leaving
        rather than arriving; those are subtracted separately in `seller_cash_on_hand`.

        Per-sale debt math is separate and DOES count ADVANCE_USED (it settles the
        receipt) — see `_sale_paid_sum`.

        Advances marked `is_opening` are also excluded: that cash is not sitting in any
        till today — either it arrived pre-CRM, or the seller booked the advance
        precisely because the money had already been taken in earlier — so it only
        carries the client's prepaid credit and must never inflate cash on hand."""
        return self.exclude(is_opening=True).exclude(
            kind__in=(self.model.Kind.ADVANCE_USED,) + CREDIT_BACK_KINDS + CASH_OUT_KINDS
        )

    def till_outflow(self):
        """The mirror of `till_income`: money physically handed back to a client, so
        it has to come off the drawer.

        `is_opening` reads the same on both sides — the row moves the client's balance
        but its cash is not in today's till. An advance returned outside the kassa is
        the case: the client's credit goes, yet no note left the drawer, so charging
        the till for it would leave the drawer short by money it never held."""
        return self.filter(kind__in=CASH_OUT_KINDS).exclude(is_opening=True)


class Payment(models.Model):
    """A money movement (To'lov): either paid at the time of sale, or a debt repayment."""

    class Method(models.TextChoices):
        CASH = "cash", "Naqd"
        CARD = "card", "Karta"
        TRANSFER = "transfer", "Bank o'tkazmasi"

    class Kind(models.TextChoices):
        SALE = "sale", "Sotuvda to'langan"
        DEBT = "debt", "Qarz to'lovi"
        # A client's prepayment: cash taken in BEFORE (or beyond) any specific sale.
        # ADVANCE_IN is real money entering the till; ADVANCE_USED spends that held
        # credit on a sale WITHOUT adding new till income (see PaymentQuerySet).
        ADVANCE_IN = "advance_in", "Oldindan to'lov (avans)"
        ADVANCE_USED = "advance_used", "Avansdan yechildi"
        # Held credit given back to the client in cash instead of being spent on a
        # sale. It shrinks their advance balance exactly like ADVANCE_USED does, but
        # the money leaves the drawer, so the till counts it as an outflow. The
        # deposit it undoes is left standing: the cash really did come in on its own
        # date, and rubbing that day's kirim out to account for money returned weeks
        # later is how a closed day silently changes underneath the person who
        # counted it.
        ADVANCE_OUT = "advance_out", "Avans qaytarildi"
        # Settlement of a return whose value exceeds the sale's open debt — the client
        # had already paid for those goods, so the money is owed back to them.
        # RETURN_CREDIT parks it as advance credit: no cash moves (it is already in the
        # till from the original payment), so it must stay out of till income while
        # still counting toward the client's advance balance. REFUND_OUT is the other
        # route — cash physically handed back, so it leaves the till.
        RETURN_CREDIT = "return_credit", "Qaytarishdan kredit"
        REFUND_OUT = "refund_out", "Qaytarish (naqd berildi)"
        # The same two routes, for the other reason money can be owed back: the goods
        # are still with the client and only the PRICE was wrong. A return would be the
        # wrong tool — it would shrink the sold kg, offer to restock goods that never
        # came back, and still leave the tannarx untouched. See `_settle_overpay`.
        ADJUST_CREDIT = "adjust_credit", "Narx tuzatildi (kreditga)"
        ADJUST_REFUND = "adjust_refund", "Narx tuzatildi (naqd berildi)"

    class Currency(models.TextChoices):
        UZS = "uzs", "So'm"
        USD = "usd", "Dollar"

    class Payer(models.TextChoices):
        """Who is out of pocket for a bank transfer's fee.

        SELLER: the client's debt falls by the whole sum they transferred and the fee
        comes out of the seller's till and earnings — the firm absorbs the bank's cut.
        CLIENT: only the net reaches the client's debt, so they still owe the fee and
        will have to send it separately — the older arrangement, kept because some
        clients are billed that way."""

        SELLER = "seller", "Sotuvchidan ushlansin"
        CLIENT = "client", "Mijozdan ushlansin"

    date = models.DateField("Sana", default=timezone.localdate)
    # `amount` is always the so'm value — the canonical figure every debt, till and
    # report total is built on. A dollar payment is converted here at entry time.
    amount = models.DecimalField("Miqdor (so'm)", max_digits=18, decimal_places=2)
    currency = models.CharField(
        "Valyuta", max_length=3, choices=Currency.choices, default=Currency.UZS
    )
    # So'm per 1 USD, typed in by hand on each dollar payment; 0 for so'm payments.
    exchange_rate = models.DecimalField(
        "Dollar kursi (1$ = so'm)", max_digits=12, decimal_places=2, default=0
    )
    # The physical amount handed over, in its own currency (dollars for a USD
    # payment). `amount` is its so'm value; this is what the dollar till counts.
    amount_original = models.DecimalField(
        "Asl summa (valyutada)", max_digits=18, decimal_places=2, default=0
    )
    method = models.CharField(
        "To'lov usuli", max_length=8, choices=Method.choices, default=Method.CASH
    )
    # Bank fee withheld on a transfer. It always leaves the till (the bank takes it
    # in transit); `commission_payer` decides who ends up bearing it — the seller,
    # whose earnings shrink, or the client, whose debt only falls by the net.
    commission = models.DecimalField(
        "Bank komissiyasi (so'm)", max_digits=18, decimal_places=2, default=0
    )
    # Percentage the bank withholds on a transfer; `commission` is derived from it.
    commission_percent = models.DecimalField(
        "Bank ushlagan foiz (%)", max_digits=5, decimal_places=2, default=0
    )
    # Chosen per payment on the form. Defaults to SELLER, which is also what every
    # pre-existing row gets: the fee was already coming out of the till, so treating
    # history as seller-borne keeps those tills and debts exactly as audited.
    commission_payer = models.CharField(
        "Komissiyani kim ko'taradi", max_length=6,
        choices=Payer.choices, default=Payer.SELLER,
    )
    note = models.CharField("Izoh", max_length=255, blank=True)
    kind = models.CharField("Turi", max_length=16, choices=Kind.choices)
    # An advance whose cash is NOT in any till today, so till_income() drops it. It
    # still counts toward the client's advance balance like any ADVANCE_IN. Two things
    # set it: the pre-CRM balances the import commands carry in, and an advance the
    # seller books for money that was already taken into the drawer earlier — the old
    # sverkas are full of those, and counting the kirim a second time now would inflate
    # the day's income by cash nobody handed over today.
    is_opening = models.BooleanField("Ochilish avansi", default=False)
    # A per-sale payment (sale/debt/advance_used) carries `sale`; a client-level
    # advance deposit (advance_in) carries only `client` and leaves `sale` null.
    sale = models.ForeignKey(
        Sale, on_delete=models.CASCADE, related_name="payments", verbose_name="Sotuv",
        null=True, blank=True,
    )
    client = models.ForeignKey(
        Client, on_delete=models.CASCADE, related_name="advance_payments",
        verbose_name="Mijoz", null=True, blank=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="payments",
        verbose_name="Kim qabul qildi",
    )
    # One sum the client handed over is stored as one row per receipt it reached, since
    # each receipt's debt is read from its own rows. Those rows share this id, so the
    # payments page can still show the 10 mln as the 10 mln it was. Empty on a payment
    # that was never split.
    batch = models.UUIDField("To'lov guruhi", null=True, blank=True, editable=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = PaymentQuerySet.as_manager()

    class Meta:
        ordering = ["-date", "-created_at"]
        verbose_name = "To'lov"
        verbose_name_plural = "To'lovlar"

    @property
    def net_amount(self):
        """What actually reaches the seller's till after the bank fee — always the
        gross less the fee, since the bank takes its cut before the money lands."""
        return self.amount - (self.commission or Decimal("0"))

    @property
    def credited_amount(self):
        """What this payment takes off the client's debt: everything they sent, unless
        the fee was put on them, in which case only the net clears and the fee stays
        on their balance."""
        if self.commission_payer == self.Payer.CLIENT:
            return self.net_amount
        return self.amount

    @property
    def fee_on_client(self):
        return bool(self.commission) and self.commission_payer == self.Payer.CLIENT

    @property
    def original_amount(self):
        """The amount in the currency the client actually handed over — the dollars
        for a USD payment, otherwise the so'm figure. Stored on entry; older rows
        (recorded before this field existed) fall back to the so'm `amount`."""
        return self.amount_original or self.amount

    def __str__(self):
        return f"{self.get_kind_display()}: {self.amount} so'm ({self.date})"


def first_of_month():
    """This month's first day — the default month a payroll account opens on."""
    return timezone.localdate().replace(day=1)


def month_span(start, end):
    """Every (year, month) from `start` through `end`, inclusive. Both are dates; only
    their year/month matter. Empty when `end` falls before `start`."""
    months = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append((year, month))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def payroll_month_of():
    """An expression for the month's 1st a payout counts against on the payroll — its
    `wage_month` when it settles an earlier month, else the month it was paid in. The
    database twin of `Expense.payroll_month`, for annotating and grouping payouts."""
    return Coalesce(
        "wage_month", TruncMonth("date", output_field=models.DateField()),
        output_field=models.DateField(),
    )


def payout_for_month(year, month):
    """Payouts against that month's wage: settled for it from a later month, or paid
    in it and not marked as settling an earlier one."""
    return Q(wage_month=date(year, month, 1)) | Q(
        wage_month__isnull=True, date__year=year, date__month=month
    )


def davomad_start():
    """The first day of the first month wages are counted off the davomad sheet."""
    return settings.DAVOMAD_START_DATE.replace(day=1)


def on_davomad(year, month):
    """Whether that month's wage comes off the davomad sheet.

    The sheet was switched on partway through the books. Every month before it was
    agreed and paid as the flat salary, so nothing written since — a mark, a day of
    leave, a holiday — may reach back and re-price it."""
    start = davomad_start()
    return (year, month) >= (start.year, start.month)


def rest_holidays_in(year, month):
    """The dates of that month the firm is closed for — holidays the supervisor
    marked as days off, as a set of dates.

    Only the ones with `rest` on. A holiday left as a working day is a label on the
    sheet and nothing more, so it has no business in any wage arithmetic."""
    return set(
        Holiday.objects.filter(
            date__year=year, date__month=month, rest=True
        ).values_list("date", flat=True)
    )


def rest_dates_in_month(year, month, holidays=None):
    """Every date of that month a worker owes the firm nothing: its Sundays, and the
    holidays the firm closes for.

    ONE function decides what a rest day is, and everything about a wage is derived
    from it: the divisor is `wage_days_base` less the ones that are not Sundays, the
    days that can be missed
    are the month minus these days, and a day worked that IS one of these is the extra
    that goes on top. Written in two places, the divisor and the bonus would disagree
    the first time a rule changed, and a worker would be paid for a day twice or not
    at all.

    A holiday landing on a Sunday is one date in a set, so it can never be counted, or
    subtracted, twice."""
    if holidays is None:
        holidays = rest_holidays_in(year, month)
    total = calendar.monthrange(year, month)[1]
    days = (date(year, month, day) for day in range(1, total + 1))
    return {day for day in days if day in holidays or day.weekday() == SUNDAY}


# The Sundays the wage divisor assumes every month has, whatever the calendar says.
NORM_SUNDAYS = 4


def wage_days_base(year, month):
    """What a month's salary is divided by before holidays and leave: its length less
    four Sundays — 26 for a 30-day month, 27 for a 31-day one, 24 for February.

    Fixed by the month's LENGTH rather than counted off the calendar, because that is
    how the firm prices a day (30.11.2026). A month with a fifth Sunday therefore has
    one working day fewer than the divisor, and the worker makes it up by working one
    of the Sundays; skip all five and the month comes out one day short."""
    return calendar.monthrange(year, month)[1] - NORM_SUNDAYS


def sundays_in(year, month):
    total = calendar.monthrange(year, month)[1]
    return sum(
        1 for day in range(1, total + 1) if date(year, month, day).weekday() == SUNDAY
    )


class Employee(models.Model):
    """A salaried worker (Xodim), the monthly wage they are owed, and what is left of
    it once the till has paid out.

    Deliberately NOT a CRM login: these are the people on the payroll, most of whom
    never touch the system. Money reaches them as an ordinary till outflow tagged with
    `Expense.employee`, so a wage payment is a kassa chiqim like any other — what this
    model adds is the monthly figure those payouts are measured against.

    A month does not settle itself. Whatever is left unpaid rides into the next month
    (and an advance drawn beyond the wage rides in the other direction), so the balance
    is cumulative from `start_month` — see `balance_through`. That accumulation is why
    the account needs an explicit opening: without one, adding a worker who has been on
    the job for a year would invent a year of unpaid wages on the spot.

    What a month ADDS to that balance comes off the davomad sheet, not off the salary:
    everybody is counted by the day, so a week missed is a smaller wage and a day off
    worked a bigger one (`earned_in`). The week is six days — Sunday is everybody's
    day off — and the wage is spread over exactly the working days of the month, so a
    worker who turns up for every one of them is paid exactly their salary, to the
    so'm."""

    name = models.CharField("Ismi", max_length=120)
    # The CURRENT wage. Every month's own figure lives in `rates` (SalaryRate); this
    # field is the latest of those, kept for the forms, the pickers and every existing
    # caller that just wants "what do they earn now".
    salary = models.DecimalField("Oylik (so'm)", max_digits=18, decimal_places=2)
    # When their working day runs — what the Grafik calendar prints in a working day.
    # Display only: the wage is counted by the day, not the hour, so these never enter
    # the arithmetic. Both empty means "no fixed hours" and the calendar prints none.
    # The end may be earlier than the start: a night shift runs past midnight.
    work_start = models.TimeField(
        "Ish boshlanishi", null=True, blank=True, default=time(9, 0)
    )
    work_end = models.TimeField(
        "Ish tugashi", null=True, blank=True, default=time(19, 0)
    )
    # The first month this account is accountable for. Nothing accrues before it, so a
    # worker who has been here for years can still be entered today without the CRM
    # claiming to know what happened before it was told.
    start_month = models.DateField("Hisob boshlangan oy", default=first_of_month)
    # What was already owed on the first day of `start_month`. Positive: the firm owes
    # them. Negative: they had drawn ahead. Typed in by hand, exactly like a client's
    # opening debt, because only the boss knows the figure the CRM never saw.
    opening_balance = models.DecimalField(
        "Boshlang'ich qoldiq (so'm)", max_digits=18, decimal_places=2, default=0
    )
    # The last month a wage accrues. Set when someone is taken off the payroll, so a
    # worker who left in March does not keep earning through December.
    end_month = models.DateField("Oxirgi oy", null=True, blank=True)
    is_active = models.BooleanField("Faol", default=True)
    note = models.CharField("Izoh", max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Xodim"
        verbose_name_plural = "Xodimlar"

    @property
    def work_hours(self):
        """The working day as the page prints it — "09:00–19:00" — or "" when no
        hours are set."""
        if self.work_start is None or self.work_end is None:
            return ""
        return f"{self.work_start:%H:%M}–{self.work_end:%H:%M}"

    def paid_in(self, year, month):
        """What they have already drawn against that month's pay — the wage itself and
        any advance alike, since both are money against the same month.

        Expenses merely *tagged* with them are excluded: a worker who buys petrol or
        lunch for the business is spending the firm's money, not their own wage, so
        those rows are `counts_against_salary=False` and only move the till.

        A month's leftover paid out in a later month counts here, against the month
        it settles (`Expense.wage_month`), not against the month it was handed over."""
        return (
            self.expenses.filter(payout_for_month(year, month), counts_against_salary=True)
            .aggregate(s=Sum("amount"))["s"]
            or Decimal("0")
        )

    def salary_for(self, year, month):
        """The wage in force in that month — the latest rate starting no later than it.

        Falls back to `salary` for a worker with no rate rows at all, which is what
        every record looked like before wages were dated."""
        rate = (
            self.rates.filter(effective_from__lte=date(year, month, 1))
            .order_by("-effective_from")
            .first()
        )
        return rate.amount if rate else self.salary

    def accrues_in(self, year, month):
        """Whether a wage is earned in that month: on or after the account opened, and
        not after the month they left."""
        first = date(year, month, 1)
        if first < self.start_month.replace(day=1):
            return False
        if self.end_month and first > self.end_month.replace(day=1):
            return False
        return True

    def accrued_in(self, year, month, holidays=None, salary=None):
        """The wage earned in that month — zero outside the months they are on.

        Earned, not agreed: the figure comes off the davomad sheet (`earned_in`), so a
        week missed is a smaller wage and a Sunday worked a bigger one. A finished
        four-Sunday month nobody wrote anything against is the salary itself, to the
        so'm; with a fifth Sunday it is one day short of it."""
        if not self.accrues_in(year, month):
            return Decimal("0")
        return self.earned_in(year, month, holidays, salary)

    def leave_in(self, year, month):
        """(paid leave dates, unpaid leave dates) for that month.

        Leave is a PLAN — written before the day, unlike attendance, which is written
        after it. The two never fight: leave says what the day was meant to be, and an
        attendance row on the same day says what actually happened and wins."""
        paid, unpaid = set(), set()
        for row in self.leaves.filter(date__year=year, date__month=month):
            (paid if row.paid else unpaid).add(row.date)
        return paid, unpaid

    def rest_state_in(self, year, month, holidays=None):
        """(rest dates, unpaid leave dates) — the two things that change what a day
        is assumed to be, read in one go because every caller needs both."""
        paid, unpaid = self.leave_in(year, month)
        rest = rest_dates_in_month(year, month, holidays)
        # Paid leave behaves exactly like a holiday, for one person: the day leaves
        # the divisor, so taking it costs nothing and working it is added on top.
        return rest | paid, unpaid

    def rest_dates_in(self, year, month, holidays=None):
        """The days of that month this worker owes the firm nothing — Sundays, every
        holiday the firm closes for, and their own paid leave."""
        return self.rest_state_in(year, month, holidays)[0]

    def assumed_present(self, day, rest, unpaid):
        """What the sheet takes a day to be when nothing was written down.

        ONE rule, because the divisor, the missable days and the bonus all read it:
        a rest day was rested, a day of unpaid leave was not worked, and every other
        day was worked. Split across three places these would disagree the first time
        a fourth kind of day appeared."""
        if day in rest:
            return False
        return day not in unpaid

    def working_days_in(self, year, month, holidays=None):
        """The divisor the monthly salary is spread over: `wage_days_base` (the month's
        length less four Sundays), less every weekday this worker rests on with pay.

        A closed holiday leaves the divisor, which is what "dam olsa ham oylik
        beriladi" means arithmetically: the month is worth the salary over fewer days,
        so somebody who takes the holiday off loses nothing by it. Paid leave does the
        same for one person. Either one landing on a Sunday changes nothing — the
        Sundays are already out of the base."""
        off_weekdays = sum(
            1 for day in self.rest_dates_in(year, month, holidays)
            if day.weekday() != SUNDAY
        )
        return max(wage_days_base(year, month) - off_weekdays, 0)

    def _raw_daily_rate_in(self, year, month, holidays=None, salary=None):
        """A day's pay at full precision, for computing with.

        Kept unrounded on purpose: a salary over a month's working days rarely lands
        on whole so'm — 3 000 000 over 26 days is 115 384.615… — and rounding before
        multiplying by a month's days drifts the wage off the salary it is meant to
        reproduce. Rounding once, at the end, makes a full month come out exact.

        `salary` is that month's wage when the caller already holds it (the payroll
        reads every rate in one query); otherwise it is looked up, because a raise
        must not re-price the days of a month it was not in force for.

        Zero rather than a division error in the impossible case of a month with no
        working days; 0 reads as "nothing to pay" rather than a 500."""
        days = self.working_days_in(year, month, holidays)
        if not days:
            return Decimal("0")
        if salary is None:
            salary = self.salary_for(year, month)
        return salary / days

    def daily_rate_in(self, year, month, holidays=None, salary=None):
        """The same figure rounded to so'm — what the PAGE shows.

        Display only: every wage total goes through `_raw_daily_rate_in`, so what is
        printed here can never pull the arithmetic off by a few so'm."""
        return self._raw_daily_rate_in(year, month, holidays, salary).quantize(
            Decimal("0.01"), ROUND_HALF_UP
        )

    def countable_days(self, year, month, holidays=None):
        """The working days of that month that have actually happened.

        The current month stops at today. A wage is earned by turning up, and nobody
        has yet turned up on the 29th when it is the 25th — counting the rest of the
        month would show a worker as owed a full salary in the first week of it."""
        rest = self.rest_dates_in(year, month, holidays)
        total = calendar.monthrange(year, month)[1]
        today = timezone.localdate()
        days = []
        for number in range(1, total + 1):
            day = date(year, month, number)
            if day > today:
                break
            if day not in rest:
                days.append(day)
        return days

    def days_in(self, year, month, holidays=None):
        """(working days credited, rest days worked) for that month.

        Present is the DEFAULT, which is what makes the sheet quick: a working day is
        counted unless somebody wrote down that the worker was away. Only the
        exceptions are recorded — an absence, or a day off somebody came in on — so a
        normal month is an empty sheet rather than thirty ticks.

        The second figure is a day off that was worked anyway — a Sunday, or a holiday
        the firm closed for. Such a day never enters the divisor, so resting on one
        costs nothing and turning up on one is extra work, added on top.

        Unpaid leave booked in advance counts as a day not worked — it stays in the
        divisor, so it comes off the wage exactly like an absence, which is what
        "o'z hisobidan" means. An attendance row on the same day overrides it: if
        somebody cancelled their leave and came in, they are paid for coming in."""
        rest, unpaid = self.rest_state_in(year, month, holidays)
        rows = {
            row.date: row
            for row in self.attendance.filter(date__year=year, date__month=month)
        }
        countable = set(self.countable_days(year, month, holidays))
        worked = rest_worked = 0
        for day in set(rows) | countable:
            row = rows.get(day)
            if day in rest:
                rest_worked += int(bool(row and row.present))
                continue
            present = row.present if row else self.assumed_present(day, rest, unpaid)
            worked += int(day in countable and present)
        return worked, rest_worked

    def earned_in(self, year, month, holidays=None, salary=None):
        """What this month's work is worth — before anything already drawn against it.

        Days times a day's pay, with the day's pay derived from the salary so that a
        month of exactly `working_days_in` days reproduces the salary to the so'm. A
        missed working day comes off; a day off worked goes on top. In a month with a
        fifth Sunday the calendar holds one working day fewer than the divisor, so the
        salary needs one Sunday worked.

        A month before the sheet was switched on (`on_davomad`) is the flat salary,
        whatever has been written against it since.

        Says nothing about whether the account was open that month — `accrued_in` is
        the figure the balance is built from."""
        if not on_davomad(year, month):
            return self.salary_for(year, month) if salary is None else salary
        worked, rest_worked = self.days_in(year, month, holidays)
        rate = self._raw_daily_rate_in(year, month, holidays, salary)
        return ((worked + rest_worked) * rate).quantize(Decimal("0.01"), ROUND_HALF_UP)

    def remaining_in(self, year, month):
        """What that month ALONE left over: its wage less what was drawn against it.
        Deliberately ignores earlier months — `balance_through` is the running figure."""
        return self.accrued_in(year, month) - self.paid_in(year, month)

    def balance_through(self, year, month):
        """Everything owed minus everything drawn, from the opening balance through the
        end of the given month. Positive: still owed to the worker — this is the sum
        that rides into next month. Negative: they have drawn ahead of their wage.

        Single-employee use (a detail page, a test). The payroll list computes the same
        figure for everyone in a couple of queries — see `_payroll_rows`."""
        total = self.opening_balance
        for y, m in month_span(self.start_month, date(year, month, 1)):
            total += self.accrued_in(y, m) - self.paid_in(y, m)
        return total

    def wage_position(self, year, month, exclude=None):
        """Where the worker's wage stands for that month, as the chiqim form needs it
        before money is handed over: what the months before it left unpaid
        (`carried`; minus — a debt), the wage agreed for it (`salary`, the full rate:
        mid-month the davomad has not earned it yet, but that is what the month is
        expected to pay), and what has already been paid against it (`paid`).

        `exclude` is a payout being edited, as stored: it must not stand in its own
        way. None for a month before the worker's account opened — nothing to say."""
        first = date(year, month, 1)
        start = self.start_month.replace(day=1)
        if first < start:
            return None
        before = first - timedelta(days=1)
        carried = self.balance_through(before.year, before.month)
        salary = self.salary_for(year, month) if self.accrues_in(year, month) else Decimal("0")
        paid = self.paid_in(year, month)
        if (
            exclude is not None and exclude.pk and exclude.employee_id == self.pk
            and exclude.counts_against_salary
        ):
            settles = exclude.payroll_month
            if settles == first:
                paid -= exclude.amount
            elif start <= settles < first:
                carried += exclude.amount
        return {"carried": carried, "salary": salary, "paid": paid}

    def __str__(self):
        return self.name


class SalaryRate(models.Model):
    """What a worker's monthly wage is, from one month onward.

    A wage is not a fact about today — it is a fact about each month it was in force.
    With only the current figure on `Employee`, a raise silently re-priced every month
    behind it: last month's agreed balance would change because this month's pay went
    up. Each row here says "from this month on, the wage is X"; any month reads the
    latest row not after it (`Employee.salary_for`)."""

    employee = models.ForeignKey(
        Employee, on_delete=models.CASCADE, related_name="rates", verbose_name="Xodim"
    )
    # Always the 1st: a wage changes by the month, never mid-month.
    effective_from = models.DateField("Qaysi oydan")
    amount = models.DecimalField("Oylik (so'm)", max_digits=18, decimal_places=2)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="salary_rates",
        verbose_name="Kim belgiladi",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-effective_from", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["employee", "effective_from"], name="one_rate_per_month"
            )
        ]
        verbose_name = "Oylik stavkasi"
        verbose_name_plural = "Oylik stavkalari"

    def __str__(self):
        return f"{self.employee.name}: {self.amount} so'm ({self.effective_from:%m.%Y})"


class Attendance(models.Model):
    """One worker, one day, whether they turned up (Davomad).

    A mark, not a measurement. Wages are counted by the day here — a day is a day
    whether somebody left an hour early or stayed late — so recording hours would be
    collecting a number nothing reads, and inviting two different answers to "was he
    here on Tuesday".

    Rows are EXCEPTIONS. A working day with no row is a day worked, because that is
    what almost every day is; what gets written down is an absence, or a day off
    somebody came in on. A normal month is therefore an empty sheet, and the rows that
    exist are exactly the ones that change the wage.

    One row per worker per day: the sheet has a single box per cell, and two rows for
    one day would silently move somebody's pay twice."""

    employee = models.ForeignKey(
        Employee, on_delete=models.CASCADE, related_name="attendance",
        verbose_name="Xodim",
    )
    date = models.DateField("Sana")
    present = models.BooleanField("Keldi", default=True)
    note = models.CharField("Izoh", max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="attendance_entries",
        verbose_name="Kim kiritdi",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date", "employee__name"]
        verbose_name = "Davomad"
        verbose_name_plural = "Davomad"
        constraints = [
            models.UniqueConstraint(
                fields=["employee", "date"], name="one_attendance_row_per_day"
            ),
        ]

    def __str__(self):
        mark = "keldi" if self.present else "kelmadi"
        return f"{self.employee.name} — {self.date}: {mark}"


class Leave(models.Model):
    """A day off booked for one worker, before it happens (Rejalashtirilgan dam).

    A PLAN, which is what separates it from everything else on the payroll: an
    attendance row is written after the day and says what happened, a leave row is
    written before it and says what is meant to happen. When the day arrives the two
    meet, and attendance wins — somebody who cancelled their leave and turned up is
    paid for turning up.

    `paid` is the whole decision, and it is the difference between two things people
    call the same word:

      paid   — the day leaves the divisor, exactly as a holiday does for everyone.
               The month is worth the same salary over fewer days, so the worker is
               paid in full. This is leave the firm grants.
      unpaid — the day stays in the divisor and counts as not worked, so it comes
               off the wage like any absence. This is "o'z hisobidan".

    One row per worker per day: two would leave "is this day paid" with two answers,
    and the payroll would read whichever it happened to find first."""

    employee = models.ForeignKey(
        Employee, on_delete=models.CASCADE, related_name="leaves",
        verbose_name="Xodim",
    )
    date = models.DateField("Sana")
    paid = models.BooleanField("Oyligi saqlanadi", default=False)
    note = models.CharField("Izoh", max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="granted_leaves",
        verbose_name="Kim belgiladi",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "employee__name"]
        verbose_name = "Rejalashtirilgan dam"
        verbose_name_plural = "Rejalashtirilgan damlar"
        constraints = [
            models.UniqueConstraint(
                fields=["employee", "date"], name="one_leave_per_day"
            )
        ]

    def __str__(self):
        kind = "haqli dam" if self.paid else "o'z hisobidan"
        return f"{self.employee.name} — {self.date}: {kind}"


class DayHours(models.Model):
    """One day on which a worker's hours are not their usual ones (Kunlik ish vaqti).

    The worker's own `work_start`/`work_end` say when their day normally runs; a row
    here says that on this one date it runs differently — came in late by agreement,
    left at noon, covered an evening. Like the usual hours it is display only: the
    wage is counted by the day, so a shorter day is still a day.

    Only the days that differ have a row. One matching the usual hours would say
    nothing, so the day card removes it rather than writing it."""

    employee = models.ForeignKey(
        Employee, on_delete=models.CASCADE, related_name="day_hours",
        verbose_name="Xodim",
    )
    date = models.DateField("Sana")
    start = models.TimeField("Ish boshlanishi")
    end = models.TimeField("Ish tugashi")
    note = models.CharField("Izoh", max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="day_hours_set",
        verbose_name="Kim belgiladi",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "employee__name"]
        verbose_name = "Kunlik ish vaqti"
        verbose_name_plural = "Kunlik ish vaqtlari"
        constraints = [
            models.UniqueConstraint(
                fields=["employee", "date"], name="one_hours_row_per_day"
            )
        ]

    @property
    def label(self):
        """"09:00–15:00" — the same shape as `Employee.work_hours`."""
        return f"{self.start:%H:%M}–{self.end:%H:%M}"

    def __str__(self):
        return f"{self.employee.name} — {self.date}: {self.label}"


class Holiday(models.Model):
    """A day the firm treats as a holiday (Bayram).

    `rest` is the supervisor's decision, taken once for the whole firm: is the gate
    shut. Shut, the day leaves the divisor exactly the way a Sunday does — the month
    is worth the same salary over fewer days, so a worker who takes the holiday off is
    paid in full, and one who does come in has the day added on top like any other
    rest day worked. Open, the holiday is a label on the sheet and touches no wage.

    Kept as concrete dates rather than a repeating rule, because half of the year's
    holidays do not repeat: the two hayits move against the calendar, and a public
    holiday landing on a Sunday is sometimes shifted by decree. A rule would have to
    be corrected by hand every year anyway, and would look authoritative while being
    wrong."""

    # The fixed-date national holidays. The two hayits move every year and are added
    # by hand — a list that quietly went stale would be worse than an empty one.
    FIXED = [
        (1, 1, "Yangi yil"),
        (3, 8, "Xotin-qizlar kuni"),
        (3, 21, "Navro'z"),
        (5, 9, "Xotira va qadrlash kuni"),
        (9, 1, "Mustaqillik kuni"),
        (10, 1, "O'qituvchi va murabbiylar kuni"),
        (12, 8, "Konstitutsiya kuni"),
    ]

    date = models.DateField("Sana", unique=True)
    name = models.CharField("Nomi", max_length=80)
    rest = models.BooleanField("Dam beriladi", default=True)
    note = models.CharField("Izoh", max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="holidays",
        verbose_name="Kim kiritdi",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["date"]
        verbose_name = "Bayram"
        verbose_name_plural = "Bayramlar"

    @classmethod
    def seed_year(cls, year, user=None):
        """Put the fixed-date national holidays into a year, and say how many were new.

        Never touches a date that already exists: the supervisor may have turned one
        into a working day, or renamed it, and re-running this must not quietly undo
        that decision."""
        made = 0
        for month, day, name in cls.FIXED:
            _, created = cls.objects.get_or_create(
                date=date(year, month, day),
                defaults={"name": name, "created_by": user},
            )
            made += int(created)
        return made

    def __str__(self):
        state = "dam" if self.rest else "ish kuni"
        return f"{self.date}: {self.name} ({state})"


class Expense(models.Model):
    """A cash-register outflow (Chiqim): money paid out of the till — fuel,
    salaries, meals, purchases, and the like. Reduces the kassa balance. Unlike a
    bank commission (which the client bears), an expense is the business's own cost,
    tagged with the wallet it left (naqd/karta/bank) so each method's balance is right."""

    # The categories the business started with. They are datalist *suggestions*
    # only — `category` is free text, so a new kind of outflow can simply be typed
    # and it joins the suggestions for next time (see `Expense.used_categories`).
    CATEGORY_SUGGESTIONS = [
        "Benzin / transport",
        "Oylik / xodim",
        "Ijara",
        "Ovqat (obed)",
        "Mahsulot xaridi",
        "Boshqa",
    ]

    date = models.DateField("Sana", default=timezone.localdate)
    # `amount` is always the so'm value — the base every kassa and profit figure
    # uses. A dollar expense is converted here; `amount_original` keeps the dollars.
    amount = models.DecimalField("Summa (so'm)", max_digits=18, decimal_places=2)
    currency = models.CharField(
        "Valyuta", max_length=3, choices=Payment.Currency.choices,
        default=Payment.Currency.UZS,
    )
    exchange_rate = models.DecimalField(
        "Dollar kursi (1$ = so'm)", max_digits=12, decimal_places=2, default=0
    )
    amount_original = models.DecimalField(
        "Asl summa (valyutada)", max_digits=18, decimal_places=2, default=0
    )
    # Free text: whatever the bookkeeper actually calls this outflow. The form
    # offers what's been used before as suggestions, but never restricts. More than
    # one may be ticked ("Ovqat (obed), СУВ") — they are joined with ", " into this
    # one field, which is why it is wider than a single label needs.
    category = models.CharField("Turkum", max_length=120)
    method = models.CharField(
        "To'lov usuli", max_length=8, choices=Payment.Method.choices,
        default=Payment.Method.CASH,
    )
    note = models.CharField("Izoh", max_length=255, blank=True)
    # Set when a payroll worker is involved in this outflow — either as the person
    # being paid, or as the person who spent the money. Left empty for every other
    # kind of expense.
    employee = models.ForeignKey(
        "Employee",
        on_delete=models.PROTECT,
        related_name="expenses",
        verbose_name="Xodim",
        null=True,
        blank=True,
    )
    # Only meaningful alongside `employee`, and the reason tagging someone does not
    # by itself touch their pay: a wage or an advance is money against this month's
    # salary, but petrol or lunch the worker bought for the business is not — that
    # leaves the till and stops there. `Employee.paid_in` counts only the former,
    # so the worker can still be named on the receipt without losing wage over it.
    counts_against_salary = models.BooleanField("Oyligidan ushlansin", default=True)
    # Which month's wage a payout settles, when that is NOT the month it was handed
    # over in: September's unpaid remainder paid on 08.10 leaves the till on 08.10
    # (`date`), but closes September on the payroll. Always the 1st. Empty — the
    # date's own month, which is every advance and every wage paid in its month.
    wage_month = models.DateField("Qaysi oy oyligi", null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="expenses",
        verbose_name="Kim kiritdi",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]
        verbose_name = "Chiqim"
        verbose_name_plural = "Chiqimlar"

    @property
    def original_amount(self):
        """The dollars for a USD expense, otherwise the so'm figure."""
        return self.amount_original or self.amount

    @property
    def payroll_month(self):
        """The month's 1st whose wage this payout counts against (see `wage_month`)."""
        return self.wage_month or self.date.replace(day=1)

    @property
    def wage_month_label(self):
        """«Sentabr oyligi» on a payout that settles an earlier month, else ""."""
        if not self.wage_month:
            return ""
        name = UZ_MONTH_NAMES[self.wage_month.month - 1]
        if self.wage_month.year != self.date.year:
            name = f"{name} {self.wage_month.year}"
        return f"{name} oyligi"

    @classmethod
    def used_categories(cls):
        """Every category anyone has actually written, most-used first, with the
        starter list appended so a fresh database still offers something. This is
        what the form's datalist and the filter dropdown are built from."""
        counts = (
            cls.objects.exclude(category="")
            .values("category")
            .annotate(n=Count("pk"))
            .order_by("-n", "category")
        )
        seen = [row["category"] for row in counts]
        return seen + [c for c in cls.CATEGORY_SUGGESTIONS if c not in seen]

    def __str__(self):
        return f"{self.category}: {self.amount} so'm ({self.date})"


class ProductionRemittance(models.Model):
    """Money a seller hands back to production (Ishlab chiqarishga topshirish).

    The firm's flow: a seller takes goods from the shared warehouse and sells them
    on to clients at a markup; the *cost price* (tannarx) of what they've sold is
    the seller's debt to production. When the seller hands their collected cash to
    production, that debt shrinks and the cash leaves the seller's till. So a
    remittance is both a till outflow AND a repayment of the seller→production debt —
    it is NOT an ordinary expense (an expense is the business's own cost).

    Always so'm: the production debt is denominated in so'm (tannarx is stored in
    so'm), so a handover is recorded in so'm too.

    A NEGATIVE `amount` is the same movement running backwards: production handing
    cash back to the seller (Ishlab chiqarishdan qaytarish). Storing it as a signed
    amount on this one model is deliberate — every figure that touches handovers is a
    plain `Sum("amount")`, so a return raises the seller's till and their production
    debt automatically, with no aggregate left to update separately."""

    date = models.DateField("Sana", default=timezone.localdate)
    seller = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="remittances",
        verbose_name="Sotuvchi",
    )
    amount = models.DecimalField("Summa (so'm)", max_digits=18, decimal_places=2)
    method = models.CharField(
        "To'lov usuli", max_length=8, choices=Payment.Method.choices,
        default=Payment.Method.CASH,
    )
    note = models.CharField("Izoh", max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="recorded_remittances",
        verbose_name="Kim kiritdi",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]
        verbose_name = "Ishlab chiqarishga topshiruv"
        verbose_name_plural = "Ishlab chiqarishga topshiruvlar"

    @property
    def is_refund(self):
        """True when production handed the cash back instead of receiving it."""
        return self.amount < 0

    @property
    def abs_amount(self):
        """The figure people say out loud — a return of 50 000 is "50 000", not
        "−50 000". The sign only ever lives in the stored `amount`."""
        return abs(self.amount)

    def __str__(self):
        label = "Qaytarish" if self.is_refund else "Topshiruv"
        return f"{label} · {self.seller}: {self.abs_amount:,.0f} so'm ({self.date})"


class ProductionAdjustment(models.Model):
    """An admin correction to what a seller owes production, with NO money moving.

    The debt is otherwise fully derived — opening balance, plus the tannarx of what
    the seller sold, less restocked returns, less what they handed over — and each of
    those terms has a document behind it. Reality sometimes disagrees with the sum
    anyway: an old ledger was wrong, or a figure was carried over badly. This is the
    one place that difference can be written down and named.

    The line NOT to cross: a remittance moves cash (it leaves the till AND pays down
    the debt); an adjustment only restates the debt. Recording a forgotten handover
    here would fix the debt and leave the till permanently overstated — which is why
    `reason` is mandatory and the form steers those cases to the right tool instead.

    A NEGATIVE `amount` lowers the debt, positive raises it, so every figure that
    reads adjustments is a plain `Sum("amount")` — the same trick
    `ProductionRemittance` uses for returns."""

    class Reason(models.TextChoices):
        LEDGER = "ledger", "Eski daftar/sverka xato edi"
        REMITTANCE = "remittance", "Topshirilgan pul kiritilmagan"
        SALE = "sale", "Sotuv kiritilmagan"
        OTHER = "other", "Boshqa"

    date = models.DateField("Sana", default=timezone.localdate)
    seller = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="production_adjustments",
        verbose_name="Sotuvchi",
    )
    amount = models.DecimalField("Summa (so'm)", max_digits=18, decimal_places=2)
    reason = models.CharField("Sababi", max_length=12, choices=Reason.choices)
    note = models.CharField("Izoh", max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="recorded_production_adjustments",
        verbose_name="Kim kiritdi",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]
        verbose_name = "Ishlab chiqarish qarzi tuzatishi"
        verbose_name_plural = "Ishlab chiqarish qarzi tuzatishlari"

    @property
    def lowers_debt(self):
        return self.amount < 0

    @property
    def abs_amount(self):
        """The figure people say out loud — the sign only lives in `amount`."""
        return abs(self.amount)

    def __str__(self):
        sign = "−" if self.lowers_debt else "+"
        return f"Tuzatish · {self.seller}: {sign}{self.abs_amount:,.0f} so'm ({self.date})"


class ProfitPayout(models.Model):
    """Profit a seller hands up to the owner/boss (Foyda topshirish).

    Once a seller has remitted the tannarx of what they've sold to production
    (ProductionRemittance), the cash left in their till is the markup — their
    realized profit. Handing it to the boss empties the till: like a remittance it
    is a cash outflow, but unlike one it does NOT touch the production debt (that's
    already settled) and it is NOT a business expense (profit earned isn't reduced —
    this only distributes it). So'm only, mirroring ProductionRemittance."""

    date = models.DateField("Sana", default=timezone.localdate)
    seller = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="profit_payouts",
        verbose_name="Sotuvchi",
    )
    amount = models.DecimalField("Summa (so'm)", max_digits=18, decimal_places=2)
    method = models.CharField(
        "To'lov usuli", max_length=8, choices=Payment.Method.choices,
        default=Payment.Method.CASH,
    )
    note = models.CharField("Izoh", max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="recorded_profit_payouts",
        verbose_name="Kim kiritdi",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]
        verbose_name = "Foyda topshiruvi"
        verbose_name_plural = "Foyda topshiruvlari"

    def __str__(self):
        return f"Foyda topshiruvi · {self.seller}: {self.amount:,.0f} so'm ({self.date})"


def _through(queryset, day):
    """Everything up to and including `day` — or the lot when no day is given."""
    return queryset.filter(date__lte=day) if day else queryset


def _excluding(queryset, pk):
    return queryset.exclude(pk=pk) if pk else queryset


def seller_cash_on_hand(
    seller, exclude_remittance_pk=None, exclude_payout_pk=None,
    through=None, exclude_expense_pk=None,
):
    """Cash physically in a seller's till right now — the same figure the kassa page
    shows as "Kassadagi pul": net client payments they collected, minus cash refunded
    to clients, minus expenses they paid out, minus what they've handed to production,
    minus profit already handed to the boss. A new handover can't exceed this
    (otherwise the till would go negative). The `exclude_*_pk` args drop one existing
    row from the tally so editing it checks against the delta, not itself.

    `through` cuts the tally at a date — what the till held at the END of that day.
    Without it the figure is date-blind, and a payout backdated into a day the seller
    had nothing on sails through: the total is fat with money collected since, while
    the day itself quietly goes negative and drags every later day down with it. That
    is exactly how a wage handed over on 17.08 but dated 31.07 put six days in the
    red without a single warning."""
    income = (
        _through(Payment.objects.filter(created_by=seller).till_income(), through)
        .aggregate(s=Sum(PAYMENT_NET))["s"]
        or Decimal("0")
    )
    # Cash handed back to a client — on an over-returned or over-priced sale, or as
    # their advance returned to them. These are recorded without a bank fee, so the
    # full amount is what leaves the drawer.
    refunded = (
        _through(Payment.objects.filter(created_by=seller).till_outflow(), through)
        .aggregate(s=Sum("amount"))["s"]
        or Decimal("0")
    )
    expense = (
        _through(_excluding(Expense.objects.filter(created_by=seller), exclude_expense_pk), through)
        .aggregate(s=Sum("amount"))["s"]
        or Decimal("0")
    )
    remitted_qs = ProductionRemittance.objects.filter(seller=seller)
    if exclude_remittance_pk:
        remitted_qs = remitted_qs.exclude(pk=exclude_remittance_pk)
    remitted = _through(remitted_qs, through).aggregate(s=Sum("amount"))["s"] or Decimal("0")
    payout_qs = ProfitPayout.objects.filter(seller=seller)
    if exclude_payout_pk:
        payout_qs = payout_qs.exclude(pk=exclude_payout_pk)
    paid_profit = _through(payout_qs, through).aggregate(s=Sum("amount"))["s"] or Decimal("0")
    return income - refunded - expense - remitted - paid_profit


# One day of one till: what its dated rows add up to at the end of the day, and how
# much of that is in the drawer to this day. See `till_days`.
TillDay = namedtuple("TillDay", "day at_close still_held")


def till_days(seller=None):
    """Every till day by day, oldest first: {user pk: [TillDay, ...]} — one seller's
    when `seller` is given.

    `at_close` is what the dated rows add up to at the end of the day: the same five
    streams `seller_cash_on_hand` nets, so a till's last `at_close` is that figure.

    `still_held` is how much of it has not left since. Rows are filed under the date
    written on them, not the day they were keyed in, and sellers key days late. A
    payment entered for a day that was already handed over leaves that day holding
    money; the cash then goes out with a later handover. The sum is right, but the old
    day reads as if the money were still there for good — which is how 30.09 showed
    8 211 700 on a till that had long been emptied. A seller who keeps a day's takings
    overnight and hands them over next morning leaves the same trail.

    So money is counted out oldest first, the way a payment settles the oldest debt:
    whatever left the till under a LATER date comes off the day's balance before any
    of it is called held. A day whose money has since been handed over reads zero,
    whichever date the handover carries, and what was never handed over sits on the
    latest days. The mirror holds for a day the rows leave overdrawn: money that came
    in later covers it first, and only what is still short today shows.

    One grouped query per stream, however many tills and however long the history."""
    def owned(rows, owner):
        return rows.filter(**{owner: seller}) if seller is not None else rows

    streams = (
        # rows, whose till, figure, +1 into the till / −1 out of it
        (owned(Payment.objects.till_income(), "created_by"), "created_by", PAYMENT_NET, 1),
        (owned(Payment.objects.till_outflow(), "created_by"), "created_by", F("amount"), -1),
        (owned(Expense.objects.all(), "created_by"), "created_by", F("amount"), -1),
        (owned(ProductionRemittance.objects.all(), "seller"), "seller", F("amount"), -1),
        (owned(ProfitPayout.objects.all(), "seller"), "seller", F("amount"), -1),
    )
    # {user: {day: [came in, went out]}}. A row's own sign picks the side as much as
    # its stream does: production handing cash back is a handover with a minus, and
    # that is money coming IN.
    moved = {}
    for rows, owner, figure, sign in streams:
        grouped = rows.values(owner, "date").annotate(
            plus=Sum(figure, filter=Q(amount__gt=0)),
            minus=Sum(figure, filter=Q(amount__lt=0)),
        )
        for row in grouped:
            flows = moved.setdefault(row[owner], {}).setdefault(
                row["date"], [Decimal("0"), Decimal("0")]
            )
            plus, minus = row["plus"] or Decimal("0"), -(row["minus"] or Decimal("0"))
            flows[0] += plus if sign > 0 else minus
            flows[1] += minus if sign > 0 else plus
    tills = {}
    for user, by_day in moved.items():
        came_total = sum((flows[0] for flows in by_day.values()), Decimal("0"))
        went_total = sum((flows[1] for flows in by_day.values()), Decimal("0"))
        came = went = Decimal("0")
        days = tills[user] = []
        for day in sorted(by_day):
            came += by_day[day][0]
            went += by_day[day][1]
            at_close = came - went
            if at_close > 0:
                still_held = max(at_close - (went_total - went), Decimal("0"))
            else:
                still_held = min(at_close + (came_total - came), Decimal("0"))
            days.append(TillDay(day, at_close, still_held))
    return tills


def till_on(days, day):
    """Where one till (a `till_days` list) stood at the end of `day` — the last day it
    moved on or before it. A till that had not moved yet stood at nothing."""
    at = bisect_right([d.day for d in days], day)
    return days[at - 1] if at else TillDay(None, Decimal("0"), Decimal("0"))


# A switch for clearing old days by hand. Give it a date and every day BEFORE it keeps
# the plain dated figure, balances and all, so the screen does not tidy those days up
# while somebody corrects them row by row (it stood at 01.10.2026 for an afternoon,
# for July–September). None — the normal state — puts every day under the one rule.
TILL_SETTLES_FROM = None


def till_cash_on(days, day):
    """The "Kassadagi pul" figure for one till (a `till_days` list) at the end of
    `day`: what of the day's balance is still held — see `till_days` — or, before
    `TILL_SETTLES_FROM`, the balance exactly as the dated rows leave it."""
    standing = till_on(days, day)
    if TILL_SETTLES_FROM and day < TILL_SETTLES_FROM:
        return standing.at_close
    return standing.still_held


def left_after_handover(seller, days=None):
    """Money a seller's latest handover left behind: (handover day, whole so'm), or
    None when it left nothing.

    The one case worth a nudge on the kassa page. Takings the seller has not got round
    to handing over are ordinary — yesterday's money often goes in the morning — and
    the till's own figure already shows them. But a handover that did not empty what
    had been taken up to its day is either a short count or a payment keyed in after
    the day was closed, and both are easy to walk past. Today's handovers are left out:
    the day is still being worked. `days` is the seller's `till_days` list when the
    caller already has it."""
    today = timezone.localdate()
    handed_over = [
        rows.aggregate(d=Max("date"))["d"]
        for rows in (
            ProductionRemittance.objects.filter(seller=seller, amount__gt=0, date__lt=today),
            ProfitPayout.objects.filter(seller=seller, amount__gt=0, date__lt=today),
        )
    ]
    last = max((d for d in handed_over if d), default=None)
    if last is None:
        return None
    if days is None:
        days = till_days(seller).get(seller.pk, [])
    left = till_on(days, last).still_held.quantize(Decimal("1"), ROUND_HALF_UP)
    return (last, left) if left >= 1 else None


def client_advance_balance(client, seller=None):
    """The credit a client holds: money put in (ADVANCE_IN deposits, plus the
    CREDIT_BACK_KINDS owed back from over-returned or price-corrected sales) minus what
    has since left the pool — spent on a sale (ADVANCE_USED) or handed back to the
    client in cash (ADVANCE_OUT).
    Positive = money held that the client hasn't taken goods for yet; zero = nothing
    prepaid. Each deposit counts for whatever it credited the client with, so a bank
    fee only shrinks their credit when the fee was put on them. Advance is
    seller-bound, so pass `seller` to get the balance in that one seller's till; omit
    it for the client's total across all sellers (the admin overview figure)."""
    rows = Payment.objects.filter(client=client)
    if seller is not None:
        rows = rows.filter(created_by=seller)
    deposited = (
        rows.filter(kind__in=ADVANCE_DEPOSIT_KINDS)
        .aggregate(s=Sum(PAYMENT_CREDIT))["s"]
        or Decimal("0")
    )
    used = (
        rows.filter(kind__in=ADVANCE_SPENT_KINDS)
        .aggregate(s=Sum(PAYMENT_CREDIT))["s"]
        or Decimal("0")
    )
    return deposited - used


def seller_production_debt(seller):
    """What a seller still owes production: the tannarx (cost) of everything they've
    sold, minus the tannarx of goods that came back into the warehouse, minus what
    they've already remitted.

    Only RESTOCKED returns count against the debt. If the goods did not come back
    (spoiled, written off) the seller consumed them, so they still owe production the
    cost — otherwise a write-off would silently erase a real liability.

    `opening_production_debt` is the carried-over pre-CRM liability (0 for a normal
    seller); it lifts the debt from day one and is paid down by the same remittances.

    Admin corrections (`ProductionAdjustment`) are added on top, signed. They restate
    the debt without any money moving, so they deliberately touch nothing else — the
    till, the profit and every sales figure are left exactly as they were."""
    opening = seller.opening_production_debt or Decimal("0")
    sold_cost = (
        SaleItem.objects.filter(sale__sales_rep=seller).aggregate(s=Sum(COST))["s"]
        or Decimal("0")
    )
    returned_cost = (
        Return.objects.filter(sale__sales_rep=seller, restock=True)
        .aggregate(s=Sum(RETURN_COST))["s"]
        or Decimal("0")
    )
    sold_cost -= returned_cost
    remitted = (
        ProductionRemittance.objects.filter(seller=seller).aggregate(s=Sum("amount"))["s"]
        or Decimal("0")
    )
    adjusted = (
        ProductionAdjustment.objects.filter(seller=seller).aggregate(s=Sum("amount"))["s"]
        or Decimal("0")
    )
    return opening + sold_cost - remitted + adjusted


def seller_remitted_total(seller, exclude_remittance_pk=None):
    """Net cash a seller has handed to production: handovers minus anything production
    has already handed back. This is the ceiling on a new return — production can't
    give back more than it ever received. `exclude_remittance_pk` drops one existing
    row so editing it checks against the delta, not itself."""
    qs = ProductionRemittance.objects.filter(seller=seller)
    if exclude_remittance_pk:
        qs = qs.exclude(pk=exclude_remittance_pk)
    return qs.aggregate(s=Sum("amount"))["s"] or Decimal("0")


def seller_withdrawable_profit(seller, exclude_payout_pk=None):
    """The profit sitting in a seller's till that may be handed to the boss: cash on
    hand minus what's still owed to production. Handing this over drops the till toward
    zero without disturbing the production debt. A profit payout can't exceed it."""
    return seller_cash_on_hand(
        seller, exclude_payout_pk=exclude_payout_pk
    ) - seller_production_debt(seller)


class ProductionReceipt(models.Model):
    """Goods a seller receives from production into their own ombor (warehouse).

    The mirror of `ProductionRemittance` (the cash a seller hands back): this is
    the goods handed forward, production → seller. Every seller keeps their own
    stock; on-hand per product = received − sold + restocked returns (see
    `ProductQuerySet.with_stock(seller=…)`). Purely an inventory record — it does
    NOT touch the kassa / production-debt figures."""

    date = models.DateField("Sana", default=timezone.localdate)
    seller = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="production_receipts",
        verbose_name="Sotuvchi",
    )
    note = models.CharField("Izoh", max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="recorded_receipts",
        verbose_name="Kim kiritdi",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]
        verbose_name = "Ishlab chiqarishdan qabul"
        verbose_name_plural = "Ishlab chiqarishdan qabullar"

    @property
    def total_kg(self):
        return sum((it.quantity_kg for it in self.items.all()), Decimal("0"))

    def __str__(self):
        return f"Qabul · {self.seller} ({self.date})"


class ProductionReceiptItem(models.Model):
    """One product line on a production receipt, in kg. May be negative for an
    admin write-off / correction (a line can subtract from the seller's ombor)."""

    receipt = models.ForeignKey(
        ProductionReceipt, on_delete=models.CASCADE, related_name="items",
        verbose_name="Qabul",
    )
    product = models.ForeignKey(
        Product, on_delete=models.PROTECT, related_name="receipt_items",
        verbose_name="Mahsulot",
    )
    quantity_kg = models.DecimalField("Miqdori (kg)", max_digits=12, decimal_places=3)

    class Meta:
        verbose_name = "Qabul qatori"
        verbose_name_plural = "Qabul qatorlari"

    def __str__(self):
        return f"{self.product.name}: {self.quantity_kg} kg"


class AuditLog(models.Model):
    """An append-only trail of money-relevant actions: who did what, and when.
    Written explicitly from the views so the acting user is always known."""

    class Action(models.TextChoices):
        CREATE = "create", "Qo'shildi"
        UPDATE = "update", "O'zgartirildi"
        DELETE = "delete", "O'chirildi"
        VOID = "void", "Bekor qilindi"
        PAYMENT = "payment", "To'lov"
        RETURN = "return", "Qaytarish"
        TRANSFER = "transfer", "Sotuvchi o'zgartirildi"

    created_at = models.DateTimeField(auto_now_add=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="audit_logs",
        verbose_name="Kim",
    )
    action = models.CharField("Amal", max_length=10, choices=Action.choices)
    target_type = models.CharField("Obyekt", max_length=40)
    target_id = models.IntegerField("ID", null=True, blank=True)
    summary = models.CharField("Tafsilot", max_length=255)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Audit yozuvi"
        verbose_name_plural = "Audit jurnali"

    @classmethod
    def record(cls, user, action, target_type, target_id, summary):
        return cls.objects.create(
            user=user,
            action=action,
            target_type=target_type,
            target_id=target_id,
            summary=summary,
        )

    @property
    def event(self):
        """A domain-level view of the log line for the reports feed, derived from
        the action and what it acted on (e.g. a created sale reads "Sotuv bo'ldi").
        Returns a dict: label, cls (badge colour), icon (key), flow ('in'/'out'/'').
        `flow` drives the signed, coloured amount in the Summa column."""
        a, t = self.action, self.target_type
        GREEN, RED, AMBER, GREY = "badge-ok", "badge-danger", "badge-shipped", "badge-neutral"

        def e(label, cls, icon, flow=""):
            return {"label": label, "cls": cls, "icon": icon, "flow": flow}

        if t == "Sotuv":
            if a == self.Action.CREATE:
                return e("Sotuv bo'ldi", "badge-info", "sale", "sale")
            if a == self.Action.DELETE:
                return e("Sotuv o'chirildi", RED, "trash")
            return e("Sotuv o'zgartirildi", AMBER, "edit")
        if t == "Chiqim":
            if a == self.Action.DELETE:
                return e("Chiqim o'chirildi", RED, "trash")
            if a == self.Action.UPDATE:
                return e("Chiqim o'zgartirildi", AMBER, "edit")
            return e("Chiqim bo'ldi", RED, "out", "out")
        if t == "To'lov":
            if a == self.Action.VOID:
                return e("To'lov bekor qilindi", RED, "trash")
            if a == self.Action.UPDATE:
                return e("To'lov o'zgartirildi", AMBER, "edit")
            return e("Qarz to'landi", GREEN, "in", "in")
        if t == "Topshiruv":
            if a == self.Action.DELETE:
                return e("Topshiruv o'chirildi", RED, "trash")
            if a == self.Action.UPDATE:
                return e("Topshiruv o'zgartirildi", AMBER, "edit")
            return e("Ishlab chiqarishga topshirildi", "badge-info", "out", "out")
        if t == "Foyda":
            if a == self.Action.DELETE:
                return e("Foyda topshiruvi o'chirildi", RED, "trash")
            if a == self.Action.UPDATE:
                return e("Foyda topshiruvi o'zgartirildi", AMBER, "edit")
            return e("Foyda boshliqqa topshirildi", "badge-info", "out", "out")
        if t == "Qaytarish":
            if a == self.Action.VOID:
                return e("Qaytarish bekor qilindi", RED, "trash")
            return e("Mahsulot qaytdi", AMBER, "return")
        if t == "Qabul":
            if a == self.Action.DELETE:
                return e("Qabul o'chirildi", RED, "trash")
            if a == self.Action.UPDATE:
                return e("Qabul o'zgartirildi", AMBER, "edit")
            return e("Ombordan qabul qilindi", GREEN, "in")
        if t == "Zakaz":
            return e("Zakaz biriktirildi", "badge-info", "in")
        # Records that move no money but decide what the money later does — who the
        # client is, what a product costs, how much stock there is, who may log in.
        if t == "Mijoz":
            if a == self.Action.DELETE:
                return e("Mijoz o'chirildi", RED, "trash")
            if a == self.Action.UPDATE:
                return e("Mijoz o'zgartirildi", AMBER, "edit")
            return e("Mijoz qo'shildi", GREEN, "dot")
        if t == "Mahsulot":
            if a == self.Action.DELETE:
                return e("Mahsulot o'chirildi", RED, "trash")
            if a == self.Action.UPDATE:
                return e("Mahsulot o'zgartirildi", AMBER, "edit")
            return e("Mahsulot qo'shildi", GREEN, "dot")
        if t == "Ombor":
            if a == self.Action.UPDATE:
                return e("Ombor miqdori tuzatildi", AMBER, "edit")
            return e("Omborga kirim", GREEN, "in")
        if t == "Xodim":
            if a == self.Action.DELETE:
                return e("Xodim o'chirildi", RED, "trash")
            if a == self.Action.UPDATE:
                return e("Xodim o'zgartirildi", AMBER, "edit")
            return e("Xodim qo'shildi", GREEN, "dot")
        if t == "Foydalanuvchi":
            if a == self.Action.UPDATE:
                return e("Foydalanuvchi o'zgartirildi", AMBER, "edit")
            return e("Foydalanuvchi yaratildi", "badge-info", "dot")
        if a == self.Action.TRANSFER:
            return e("Sotuvchi o'zgardi", GREY, "transfer")
        return e(self.get_action_display(), GREY, "dot")

    def __str__(self):
        return f"{self.get_action_display()} · {self.target_type} · {self.summary}"


class Truck(models.Model):
    """A delivery truck (Mashina) and how many kg it can carry. Trucks belong to the
    company, not to a seller: one truck can carry several sellers' goods on a trip.
    The capacity decides whether a day's load goes in one truck or is split across
    two (see docs/specs/2026-11-07-delivery-route-design.md)."""

    name = models.CharField("Nomi", max_length=100)
    capacity_kg = models.PositiveIntegerField(
        "Sig'imi (kg)", validators=[MinValueValidator(1)],
        help_text="Bir qatnovda ko'tara oladigan eng ko'p yuk, kg",
    )
    is_active = models.BooleanField(
        "Faol", default=True,
        help_text="Faol bo'lmagan mashina marshrutga qo'shilmaydi",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Mashina"
        verbose_name_plural = "Mashinalar"

    def __str__(self):
        return f"{self.name} ({self.capacity_kg} kg)"


class Warehouse(models.Model):
    """The one shared ombor every delivery route starts from (and returns to).

    A single row, edited from the Mashinalar page. Kept in the database rather than
    in settings so an admin can move it without a deploy. Per-seller ombor stock is
    bookkeeping only — physically there is one warehouse."""

    name = models.CharField("Nomi", max_length=100, default="Ombor")
    # Both or neither, like Client — WarehouseForm writes the pair together.
    latitude = models.DecimalField("Kenglik", max_digits=9, decimal_places=6,
                                   null=True, blank=True)
    longitude = models.DecimalField("Uzunlik", max_digits=9, decimal_places=6,
                                    null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Ombor joylashuvi"
        verbose_name_plural = "Ombor joylashuvi"

    @classmethod
    def load(cls):
        """The single warehouse row, created empty on first use."""
        return cls.objects.order_by("pk").first() or cls.objects.create()

    @property
    def has_location(self):
        return self.latitude is not None and self.longitude is not None

    @property
    def coordinates(self):
        """"41.311081, 69.240562", or "" when no point is set yet."""
        if not self.has_location:
            return ""
        return f"{self.latitude.normalize():f}, {self.longitude.normalize():f}"

    def __str__(self):
        return self.name


class Load(models.Model):
    """A yuk: one trip's worth of stops, put together by sellers (and admins/managers)
    the day before. Each stop is a client with the products agreed on the call; kg is
    entered on delivery day once the goods are weighed, and ✓ turns the stop into a
    real sale (`LoadItem.sale`). A day can have several loads. The trucks aren't
    picked by hand: the system chooses them from the kg — estimated from past sales
    until everything is weighed — following the load's `strategy`.

    The route through its stops is suggested by crm/routing.py (by road when
    OpenRouteService is set up); saving the order writes `LoadItem.position`.
    Design: docs/specs/2026-11-08-loads-to-sales.md."""

    class Strategy(models.TextChoices):
        FILL = "fill", "Bitta mashinani to'ldirish"
        FAST = "fast", "Tezroq tugatish (ikki mashina)"

    date = models.DateField("Sana", default=timezone.localdate)
    note = models.CharField("Izoh", max_length=255, blank=True)
    # How trucks are used: one first and a second only when it doesn't fit (fill),
    # or two in parallel, each taking one side of the city, to finish sooner (fast).
    strategy = models.CharField("Mashinalar", max_length=8, choices=Strategy.choices,
                                default=Strategy.FILL)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name="loads", verbose_name="Kim yaratdi",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # When the stop order was last saved; empty while the page only suggests one.
    ordered_at = models.DateTimeField("Tartib saqlangan", null=True, blank=True)
    # How many trucks the route had when stops were moved between them by hand and
    # saved. The hand split holds while the system still sends that many trucks;
    # if it sends another number (other kg, other strategy) it decides afresh.
    split_routes = models.PositiveSmallIntegerField("Qo'lda bo'lingan mashinalar", null=True,
                                                    blank=True)
    # When the trucks left the warehouse — set with «Jo'natish», now by default or an
    # earlier time when the button is pressed late. The route's arrival times count
    # from it; until it is set they count from the moment the page is opened.
    started_at = models.DateTimeField("Jo'nagan vaqti", null=True, blank=True)
    # The planned departure, set ahead («Jo'nash vaqti» in the future, e.g. the evening
    # before): the arrival times count from it until the trucks actually leave
    # (`started_at`); the stops stay «Rejada» meanwhile.
    planned_start = models.DateTimeField("Rejadagi jo'nash vaqti", null=True, blank=True)
    # «Pul mashinasisiz»: the day goes without the money car even when the system
    # finds it better. By default the suggested route uses the car whenever it makes
    # the day cheaper (docs/specs/2026-11-13-money-car.md).
    money_car_off = models.BooleanField("Pul olish mashinasisiz", default=False)

    class Meta:
        ordering = ["-date", "created_at"]
        verbose_name = "Yuk"
        verbose_name_plural = "Yuklar"

    def __str__(self):
        return f"Yuk #{self.pk} · {self.date:%d.%m.%Y}"


class LoadItem(models.Model):
    """One stop in a load: a client, why the truck goes there (deliver goods, collect
    money, or both), and — for goods — its product lines (`lines`).

    ✓ turns a delivery stop into a real sale; `sale` is set then and the stop is
    locked. Deleting that sale in Sotuvlar (SET_NULL) unlocks it again. `position`
    is the stop's place in the saved route; empty until the order is saved."""

    class Purpose(models.TextChoices):
        DELIVER = "deliver", "Yetkazish"
        COLLECT = "collect", "Pul olish"
        BOTH = "both", "Yetkazish + pul olish"

    class Method(models.TextChoices):
        """How the goods leave. Only TRUCK stops go on the route and count in the
        trucks' kg; the others are tracked here for their status alone."""
        TRUCK = "truck", "Yetkazib beriladi"
        PICKUP = "pickup", "O'zi olib ketadi"
        YANDEX = "yandex", "Yandex"

    class Status(models.TextChoices):
        """Where the stop stands. ORDER is a stop agreed with the client while the
        goods aren't in the warehouse yet: it stays on the board but off the route."""
        NEW = "new", "Kutilmoqda"
        ORDER = "order", "Buyurtma (omborda yo'q)"
        LOADING = "loading", "Ortilmoqda"
        SENT = "sent", "Jo'natildi"
        DONE = "done", "Yetkazildi"
        # Not going after all (the client cancelled, or an old plan closed when
        # statuses came in). Never carried to the next day, never on the route.
        CANCEL = "cancel", "Bekor qilindi"

    load = models.ForeignKey(Load, on_delete=models.CASCADE, related_name="items")
    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="load_items",
                               verbose_name="Mijoz")
    purpose = models.CharField("Maqsad", max_length=8, choices=Purpose.choices,
                               default=Purpose.DELIVER)
    sale = models.OneToOneField(
        "Sale", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="load_item", verbose_name="Sotuv",
    )
    position = models.PositiveIntegerField("Tartib", null=True, blank=True)
    # Which of the load's trucks this stop rides with (0, 1), when the split was set
    # by hand (⇄ on the route) and saved; empty means the system decides.
    route_group = models.PositiveSmallIntegerField("Mashina", null=True, blank=True)
    # A money-only stop given to the money car (pul olish mashinasi) with «Pul uchun
    # mashina» on the route: it leaves the trucks' route for the car's. Set and cleared
    # only by that button (docs/specs/2026-11-13-money-car.md).
    money_car = models.BooleanField("Pul olish mashinasida", default=False)
    # Which of the client's do'konlar the truck goes to; empty is the main joylashuv
    # (`Client.latitude`). Removing that do'kon from the client sends it there again.
    location = models.ForeignKey(ClientLocation, on_delete=models.SET_NULL, null=True,
                                 blank=True, related_name="load_items", verbose_name="Do'kon")
    # «⚡ Zarur»: the client asked to be first. The route goes there before anyone else
    # of its truck and on from there (newest first when several are); set and cleared
    # with the button on the route (docs/specs/2026-11-18-route-locations.md).
    urgent_at = models.DateTimeField("Zarur deb belgilangan", null=True, blank=True)
    # Set on the Yetkazish day board. Empty method = not decided yet (a sale typed in
    # Sotuvlar lands here without one); stops added on a Yuk page start as TRUCK.
    method = models.CharField("Qanday", max_length=8, choices=Method.choices, blank=True,
                              default=Method.TRUCK)
    status = models.CharField("Holati", max_length=8, choices=Status.choices,
                              default=Status.NEW)
    # The day this stop was first planned for, when it wasn't finished then and was
    # carried to a later day («Kechagidan»). Empty for a stop still on its own day.
    carried_from = models.DateField("Qaysi kundan o'tgan", null=True, blank=True)
    # Made for a sale typed in Sotuvlar (not planned here): deleting that sale takes
    # this stop with it, as there was never anything to deliver without it.
    via_sotuvlar = models.BooleanField("Sotuvlardan", default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(fields=["load", "client"], name="unique_load_client"),
        ]
        verbose_name = "Yuk qatori"
        verbose_name_plural = "Yuk qatorlari"

    @property
    def delivers(self):
        return self.purpose in (self.Purpose.DELIVER, self.Purpose.BOTH)

    @property
    def collects(self):
        return self.purpose in (self.Purpose.COLLECT, self.Purpose.BOTH)

    @property
    def place(self):
        """Where the truck goes: the do'kon the stop names, else the client's main
        joylashuv. Both read as a MapPoint (has_location, coordinates, map links).
        select_related `location` wherever many are listed."""
        return self.location or self.client

    @property
    def place_note(self):
        """Which do'kon, in words — the shop's note, or the main one's; "" when the
        client has a single place and said nothing about it."""
        if self.location_id:
            return self.location.note or "Boshqa do'kon"
        return self.client.location_note

    @property
    def rides_money_car(self):
        """On the money car's route rather than a truck's. Only while the stop is
        money-only: one that has goods to deliver again rides a truck."""
        return self.money_car and self.purpose == self.Purpose.COLLECT

    @property
    def on_route(self):
        """Whether the truck still goes here: our own delivery, goods in hand, not yet
        delivered."""
        return (self.method == self.Method.TRUCK
                and self.status not in (self.Status.ORDER, self.Status.DONE, self.Status.CANCEL))

    @property
    def status_label(self):
        """The status in the client's words: a pickup that is done reads «Olib ketdi»,
        a Yandex one that has left reads «Yandexdan jo'natildi»."""
        if self.status == self.Status.DONE and self.method == self.Method.PICKUP:
            return "Olib ketdi"
        if self.status == self.Status.SENT and self.method == self.Method.YANDEX:
            return "Yandexdan jo'natildi"
        return self.get_status_display()

    @property
    def carried_label(self):
        """«Kechagidan» for a stop carried from yesterday, «08.11 dan» from earlier.
        Nothing once it is back on that day (or earlier): moved on and back again, it
        is on its own day."""
        if not self.carried_from or self.carried_from >= self.load.date:
            return ""
        if self.carried_from == self.load.date - timedelta(days=1):
            return "Kechagidan"
        return f"{self.carried_from:%d.%m} dan"

    def __str__(self):
        return f"{self.client} — {self.get_purpose_display()}"


class LoadLine(models.Model):
    """A product going to a stop: agreed on the call (product, rulon, price), then
    weighed on delivery day (kg). On ✓ each line becomes a line of the sale."""

    item = models.ForeignKey(LoadItem, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="load_lines",
                                verbose_name="Mahsulot")
    rolls = models.PositiveIntegerField("Rulon soni", validators=[MinValueValidator(1)])
    price = models.DecimalField("Narxi (1 kg, so'm)", max_digits=14, decimal_places=2)
    # Razmer (roll width, "1,5м") and mikron ("05") — only for the products that come
    # in them (Product.has_size / has_micron). Free text, as on the receipts: "240СМ"
    # and "05-08" are real. Carried to the sale line on ✓.
    size = models.CharField("Metr (razmer)", max_length=20, blank=True)
    micron = models.CharField("Mikron", max_length=20, blank=True)
    kg = models.DecimalField("Og'irligi (kg)", max_digits=12, decimal_places=3,
                             null=True, blank=True,
                             help_text="Tortilgandan keyin kiritiladi")
    # The sale this product went into — set by ✓ on the product alone, or by ✓ on the
    # whole client. A sold product is locked; deleting the sale frees it again. Once
    # every product of a stop is sold the stop itself is (`LoadItem.sale`).
    sale = models.ForeignKey("Sale", on_delete=models.SET_NULL, null=True, blank=True,
                             related_name="load_lines", verbose_name="Sotuv")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]
        verbose_name = "Yuk mahsuloti"
        verbose_name_plural = "Yuk mahsulotlari"

    @property
    def variant_label(self):
        """"1,5м · 05", or "" — the same label a sale line shows."""
        return " · ".join(p for p in (self.size, self.micron) if p)

    def __str__(self):
        return f"{self.product} — {self.rolls} rulon"
