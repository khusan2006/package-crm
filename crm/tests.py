import calendar
from datetime import date, timedelta
from decimal import Decimal
from importlib import import_module
from io import BytesIO, StringIO
from unittest import mock

from django.apps import apps

from django.contrib.messages import get_messages
from django.core.management import call_command
from django.db.models import Sum
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from accounts.models import User

from .forms import (
    AdvanceEditForm,
    AdvanceForm,
    AdvanceRemoveForm,
    ClientForm,
    EmployeeForm,
    ExpenseForm,
    ProductionRemittanceForm,
    SaleForm,
    weight_terms,
)
from .models import (
    ADVANCE_ADJUST_NOTE,
    DEBT_CLEAR_NOTE,
    COST,
    DEFAULT_DEBT_DAYS,
    AuditLog,
    Client,
    Employee,
    Expense,
    Payment,
    Product,
    ProductionAdjustment,
    ProductionReceipt,
    ProductionReceiptItem,
    ProductionRemittance,
    ProfitPayout,
    Return,
    Sale,
    SaleItem,
    StockEntry,
    NORM_SUNDAYS,
    client_advance_balance,
    left_after_handover,
    seller_cash_on_hand,
    seller_production_debt,
    seller_withdrawable_profit,
    sundays_in,
    till_cash_on,
    till_days,
    till_on,
)
from .utils import UZ_MONTH_NAMES, uz_month


def month_end_of_full_salary(today):
    """The last day of the first month from `today` on that — like the month before
    it — has four Sundays. An unmarked month on the davomad sheet is exactly the
    salary only then; a fifth Sunday leaves it one day short (`wage_days_base`)."""
    year, month = today.year, today.month
    while True:
        prev = (year, month - 1) if month > 1 else (year - 1, 12)
        if sundays_in(year, month) == NORM_SUNDAYS == sundays_in(*prev):
            return date(year, month, calendar.monthrange(year, month)[1])
        year, month = (year, month + 1) if month < 12 else (year + 1, 1)
from .views import (
    XLSX_CONTENT_TYPE,
    _apply_advance_to_open_sales,
    _client_last_price_map,
    _kassa_net_profit,
    _kassa_summary,
    _per_employee_kassa,
    _realized_profit_by_seller,
    _uz_cyrillic,
)


def read_xlsx(response):
    """Return an .xlsx export response as a list of row tuples (header first)."""
    return list(load_workbook(BytesIO(response.content)).active.iter_rows(values_only=True))


def make_sale(client, rep, product, weight="10", price="24000", **kwargs):
    """Create a sale (header) with a single line item.

    Every sale is a receivable; pass is_debt=True to leave it unpaid, otherwise
    a full cash payment is recorded so the sale reads as paid (the old default).
    Header kwargs (date, debt_deadline) go to the Sale; cost_price/dimension to
    the item."""
    is_debt = kwargs.pop("is_debt", False)
    deadline = kwargs.pop("debt_deadline", None)
    cost_price = kwargs.pop("cost_price", product.cost_price)
    dimension = kwargs.pop("dimension", "kg")
    header = {"client": client, "sales_rep": rep}
    if "date" in kwargs:
        header["date"] = kwargs.pop("date")
    header["debt_deadline"] = deadline or (timezone.localdate() + timedelta(days=7))
    sale = Sale.objects.create(**header)
    SaleItem.objects.create(
        sale=sale,
        product=product,
        dimension=dimension,
        weight=Decimal(weight),
        price=Decimal(price),
        cost_price=Decimal(cost_price),
        fulfilled_at=sale.date,
    )
    if not is_debt:
        Payment.objects.create(
            sale=sale, amount=sale.total_price, method=Payment.Method.CASH,
            kind=Payment.Kind.SALE, date=sale.date, created_by=rep,
        )
    return sale


def sale_post(client_pk, items, **header):
    """Build POST data for the sale create/edit form (header + item formset)."""
    data = {
        "date": timezone.localdate().isoformat(),
        "client": client_pk,
        "items-TOTAL_FORMS": str(len(items)),
        "items-INITIAL_FORMS": "0",
        "items-MIN_NUM_FORMS": "1",
        "items-MAX_NUM_FORMS": "1000",
    }
    for i, item in enumerate(items):
        for key, value in item.items():
            data[f"items-{i}-{key}"] = value
    data.update(header)
    return data


def one_item(product, weight="5", price="24000", dimension="kg", cost_price=""):
    return {
        "product": product.pk,
        "dimension": dimension,
        "weight": weight,
        "price": price,
        "cost_price": cost_price,
    }


def give_ombor(seller, product, kg="100000", **kwargs):
    """Log an opening production receipt so `seller` holds `kg` of `product`.

    Sales go through the ombor oversell block, so any test that creates a sale via
    the view needs the seller to have received the goods first."""
    receipt = ProductionReceipt.objects.create(seller=seller, created_by=seller, **kwargs)
    ProductionReceiptItem.objects.create(
        receipt=receipt, product=product, quantity_kg=Decimal(kg)
    )
    return receipt


# Tests must not depend on the deployment's ombor cutover (OMBOR_START_DATE in
# .env, set to the Excel-import date) — pin it far in the past so every stock
# movement the tests create is counted.
@override_settings(OMBOR_START_DATE=date(2020, 1, 1))
class BaseSetup(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user("t_admin", password="x", role=User.Role.ADMIN)
        cls.manager = User.objects.create_user("t_manager", password="x", role=User.Role.MANAGER)
        cls.sales1 = User.objects.create_user("t_sales1", password="x", role=User.Role.SALES)
        cls.sales2 = User.objects.create_user("t_sales2", password="x", role=User.Role.SALES)
        cls.client1 = Client.objects.create(name="Mijoz A", owner=cls.sales1)
        cls.client2 = Client.objects.create(name="Mijoz B", owner=cls.sales2)
        cls.product = Product.objects.create(
            name="Polietilen paket", sku="PKT-1",
            cost_price=Decimal("18000"), price=Decimal("24000"),
        )
        cls.sale1 = make_sale(cls.client1, cls.sales1, cls.product)
        cls.sale2 = make_sale(cls.client2, cls.sales2, cls.product)
        # Seed each user's ombor so view-based sale tests clear the oversell block.
        for user in (cls.admin, cls.manager, cls.sales1, cls.sales2):
            give_ombor(user, cls.product)


class SaleMathTests(BaseSetup):
    def test_totals_and_profit(self):
        # 10 kg × 24 000 = 240 000; tannarx 10 × 18 000 = 180 000; foyda 60 000
        self.assertEqual(self.sale1.total_price, Decimal("240000"))
        self.assertEqual(self.sale1.total_cost, Decimal("180000"))
        self.assertEqual(self.sale1.profit, Decimal("60000"))

    def test_with_totals_annotation(self):
        sale = Sale.objects.with_totals().get(pk=self.sale1.pk)
        self.assertEqual(sale.total, Decimal("240000"))
        self.assertEqual(sale.profit_total, Decimal("60000"))

    def test_cost_price_for_grams(self):
        self.assertEqual(self.product.cost_price_for(Sale.Dimension.G), Decimal("18"))


class DebtTests(BaseSetup):
    def _sale_data(self, **overrides):
        return sale_post(self.client1.pk, [one_item(self.product)], **overrides)

    def test_new_sale_is_outstanding_with_no_payment(self):
        self.client.force_login(self.sales1)
        response = self.client.post(reverse("sale_create"), self._sale_data())
        self.assertEqual(response.status_code, 302)
        sale = Sale.objects.latest("created_at")
        self.assertTrue(sale.is_outstanding)
        self.assertEqual(sale.payments.count(), 0)

    def test_blank_days_defaults_to_fourteen_days(self):
        self.client.force_login(self.sales1)
        self.client.post(reverse("sale_create"), self._sale_data(debt_days=""))
        sale = Sale.objects.latest("created_at")
        self.assertEqual(sale.debt_deadline, timezone.localdate() + timedelta(days=14))

    def test_debt_days_sets_deadline(self):
        self.client.force_login(self.sales1)
        self.client.post(reverse("sale_create"), self._sale_data(debt_days="30"))
        sale = Sale.objects.latest("created_at")
        self.assertEqual(sale.debt_deadline, timezone.localdate() + timedelta(days=30))

    def test_overdue_flag(self):
        overdue = make_sale(
            self.client1, self.sales1, self.product,
            is_debt=True, debt_deadline=timezone.localdate() - timedelta(days=1),
        )
        not_due = make_sale(
            self.client1, self.sales1, self.product,
            is_debt=True, debt_deadline=timezone.localdate() + timedelta(days=1),
        )
        self.assertTrue(overdue.is_overdue)
        self.assertFalse(not_due.is_overdue)


class DebtTermRestartTests(BaseSetup):
    """A repayment puts the receipt's counter back to zero.

    Nobody is 89 days late on a debt they paid down yesterday: the remainder is due
    as of the day the money came in, and the days start piling up again from there."""

    def _overdue_sale(self, days_ago=89, term=7):
        """A 240 000 so'm debt written `days_ago` ago on a `term`-day agreement."""
        opened = timezone.localdate() - timedelta(days=days_ago)
        sale = make_sale(
            self.client1, self.sales1, self.product, is_debt=True,
            date=opened, debt_deadline=opened + timedelta(days=term),
        )
        return sale

    def test_partial_payment_zeroes_the_counter(self):
        sale = self._overdue_sale()
        self.assertTrue(sale.is_overdue)
        self.client.force_login(self.sales1)
        self.client.post(reverse("sale_pay", args=[sale.pk]), {"amount": "200000", "method": "cash"})
        sale.refresh_from_db()
        self.assertEqual(sale.debt_remaining, Decimal("40000"))
        # Due today — the badge reads "Bugun", not "89 kun o'tgan"
        self.assertEqual(sale.debt_deadline, timezone.localdate())
        self.assertFalse(sale.is_overdue)

    def test_counter_starts_climbing_again_the_next_day(self):
        sale = self._overdue_sale()
        self.client.force_login(self.sales1)
        paid_on = timezone.localdate() - timedelta(days=1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {"amount": "50000", "method": "cash", "date": paid_on.isoformat()},
        )
        sale.refresh_from_db()
        self.assertEqual(sale.debt_deadline, paid_on)
        self.assertTrue(sale.is_overdue)  # one day on: 1 kun o'tgan, not 89

    def test_second_payment_zeroes_it_again(self):
        sale = self._overdue_sale()
        self.client.force_login(self.sales1)
        for _ in range(2):
            self.client.post(
                reverse("sale_pay", args=[sale.pk]), {"amount": "50000", "method": "cash"}
            )
        sale.refresh_from_db()
        self.assertEqual(sale.debt_deadline, timezone.localdate())

    def test_backdated_payment_counts_from_its_own_date(self):
        sale = self._overdue_sale()
        paid_on = timezone.localdate() - timedelta(days=30)
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {"amount": "100000", "method": "cash", "date": paid_on.isoformat()},
        )
        sale.refresh_from_db()
        self.assertEqual(sale.debt_deadline, paid_on)
        self.assertTrue(sale.is_overdue)  # 30 days late now, not 89

    def test_money_taken_at_the_counter_leaves_the_term_alone(self):
        # A down payment on the day of the sale is part of the sale, not a repayment:
        # the client still has the full agreed term for what is left.
        opened = timezone.localdate() - timedelta(days=2)
        sale = make_sale(
            self.client1, self.sales1, self.product, is_debt=True,
            date=opened, debt_deadline=opened + timedelta(days=14),
        )
        Payment.objects.create(
            sale=sale, amount=Decimal("100000"), method=Payment.Method.CASH,
            kind=Payment.Kind.SALE, date=opened, created_by=self.sales1,
        )
        self.assertEqual(
            sale.recompute_debt_deadline(), opened + timedelta(days=14)
        )

    def test_paying_part_early_keeps_the_agreed_deadline(self):
        # Two days into a 14-day term the client hands over part of it. They are not
        # "due today" — the rest is still owed by the date they were given.
        opened = timezone.localdate() - timedelta(days=2)
        sale = make_sale(
            self.client1, self.sales1, self.product, is_debt=True,
            date=opened, debt_deadline=opened + timedelta(days=14),
        )
        self.client.force_login(self.sales1)
        self.client.post(reverse("sale_pay", args=[sale.pk]), {"amount": "100000", "method": "cash"})
        sale.refresh_from_db()
        self.assertEqual(sale.debt_deadline, opened + timedelta(days=14))
        self.assertFalse(sale.is_overdue)

    def test_voiding_the_payment_restores_the_old_deadline(self):
        sale = self._overdue_sale()
        opened = sale.date
        self.client.force_login(self.sales1)
        self.client.post(reverse("sale_pay", args=[sale.pk]), {"amount": "100000", "method": "cash"})
        payment = sale.payments.get()
        self.client.post(reverse("payment_delete", args=[payment.pk]))
        sale.refresh_from_db()
        self.assertEqual(sale.debt_deadline, opened + timedelta(days=7))
        self.assertTrue(sale.is_overdue)

    def test_lump_client_payment_restarts_every_receipt_it_touches(self):
        older = self._overdue_sale(days_ago=89)
        newer = self._overdue_sale(days_ago=40)
        self.client.force_login(self.sales1)
        # 240 000 clears the older receipt and leaves the newer one part-paid.
        self.client.post(
            reverse("client_debt_pay", args=[self.client1.pk]),
            {"amount": "300000", "method": "cash"},
        )
        newer.refresh_from_db()
        self.assertEqual(newer.debt_remaining, Decimal("180000"))
        self.assertEqual(newer.debt_deadline, timezone.localdate())
        older.refresh_from_db()
        self.assertTrue(older.is_paid)

    def test_editing_the_sale_keeps_the_zeroed_counter(self):
        sale = self._overdue_sale()
        self.client.force_login(self.sales1)
        self.client.post(reverse("sale_pay", args=[sale.pk]), {"amount": "100000", "method": "cash"})
        # The edit form arrives with the agreed term already in the days box.
        data = sale_post(
            self.client1.pk, [one_item(self.product, weight="10")],
            date=sale.date.isoformat(), debt_days=str(sale.term_days),
        )
        data["items-INITIAL_FORMS"] = "1"
        data["items-0-id"] = str(sale.items.get().pk)
        self.client.post(reverse("sale_edit", args=[sale.pk]), data)
        sale.refresh_from_db()
        self.assertEqual(sale.debt_term_days, 7)  # the agreement itself is untouched
        self.assertEqual(sale.debt_deadline, timezone.localdate())

    def test_untouched_debt_keeps_counting_from_the_sale_date(self):
        sale = self._overdue_sale(days_ago=89, term=7)
        self.assertEqual(sale.debt_deadline, sale.date + timedelta(days=7))
        self.assertEqual(sale.recompute_debt_deadline(), sale.date + timedelta(days=7))


class CostFallbackTests(BaseSetup):
    def test_empty_cost_price_uses_product_cost(self):
        self.client.force_login(self.sales1)
        data = sale_post(
            self.client1.pk,
            [one_item(self.product, weight="500", price="24", dimension="g")],
        )
        response = self.client.post(reverse("sale_create"), data)
        self.assertEqual(response.status_code, 302)
        sale = Sale.objects.latest("created_at")
        item = sale.items.get()
        # per-gram tannarx = 18000 / 1000
        self.assertEqual(item.cost_price, Decimal("18"))
        self.assertEqual(sale.sales_rep, self.sales1)


class MultiItemSaleTests(BaseSetup):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.product2 = Product.objects.create(
            name="Mayka paket", sku="MYK-1",
            cost_price=Decimal("17000"), price=Decimal("23000"),
        )
        for user in (cls.sales1, cls.sales2):
            give_ombor(user, cls.product2)

    def test_creates_one_sale_with_multiple_items(self):
        self.client.force_login(self.sales1)
        data = sale_post(
            self.client1.pk,
            [
                one_item(self.product, weight="10", price="24000"),   # 240 000
                one_item(self.product2, weight="5", price="23000"),   # 115 000
            ],
        )
        response = self.client.post(reverse("sale_create"), data)
        self.assertEqual(response.status_code, 302)
        sale = Sale.objects.latest("created_at")
        self.assertEqual(sale.items.count(), 2)
        self.assertEqual(sale.total_price, Decimal("355000"))
        # a new receipt is an unpaid receivable — no payment recorded yet
        self.assertEqual(sale.payments.count(), 0)
        self.assertTrue(sale.is_outstanding)

    def test_requires_at_least_one_item(self):
        self.client.force_login(self.sales1)
        data = sale_post(self.client1.pk, [])
        response = self.client.post(reverse("sale_create"), data)
        self.assertEqual(response.status_code, 200)  # re-rendered, not saved
        self.assertFalse(Sale.objects.filter(client=self.client1).exclude(pk=self.sale1.pk).exists())


class RoleScopingTests(BaseSetup):
    def test_sales_sees_only_own_sales(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_list"))
        self.assertEqual(list(response.context["page"].object_list), [self.sale1])

    def test_manager_sees_all_sales(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse("sale_list"))
        self.assertEqual(len(response.context["page"].object_list), 2)

    def test_only_admin_can_edit_or_delete_a_sale(self):
        # Client rule: once entered, a sale is changed by the admin only — not even
        # by the seller who entered it, nor a manager.
        for user in (self.sales1, self.manager):
            self.client.force_login(user)
            for name in ("sale_edit", "sale_delete"):
                url = reverse(name, args=[self.sale1.pk])
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(self.client.post(url).status_code, 403)
        self.assertTrue(Sale.objects.filter(pk=self.sale1.pk).exists())
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("sale_edit", args=[self.sale1.pk])).status_code, 200)

    def test_sales_sees_only_own_clients(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("client_list"))
        self.assertEqual(list(response.context["page"].object_list), [self.client1])

    def test_sales_can_create_product(self):
        # Products/warehouse are a shared company section: every role, sellers
        # included, may manage them. Only per-seller data (clients, sales, own
        # money actions) is owner-scoped.
        self.client.force_login(self.sales1)
        self.assertEqual(self.client.get(reverse("product_create")).status_code, 200)

    def test_manager_can_create_product(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse("product_create")).status_code, 200)

    def test_only_admin_can_manage_users(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse("user_list")).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("user_list")).status_code, 200)

    def test_sales_cannot_pick_others_client(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_create"))
        self.assertNotIn(self.client2, response.context["form"].fields["client"].queryset)


class AuthTests(BaseSetup):
    def test_anonymous_redirected_to_login(self):
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)

    def test_dashboard_renders_for_each_role(self):
        for user in (self.admin, self.manager, self.sales1):
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_dashboard_provides_chart_data(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard"))
        ctx = response.context
        self.assertEqual(len(ctx["monthly"]["rows"]), 6)      # 6-month trend
        # Both charts are drawn from the same two-series geometry: `a` is the filled
        # line (savdo), `b` the plain one (foyda here, tushgan pul on the day chart).
        self.assertIn("a", ctx["monthly"]["rows"][0])
        self.assertIn("b", ctx["monthly"]["rows"][0])
        self.assertIn("a", ctx["daily"]["rows"][0])
        self.assertEqual(len(ctx["donut"]["segments"]), 3)    # cash / card / transfer
        self.assertIsNotNone(ctx["donut"]["grand_short"])
        self.assertTrue(all("pct" in c for c in ctx["top_clients"]))
        # Numbers inside style/SVG attributes must stay unlocalised — a comma
        # decimal separator silently breaks CSS lengths and SVG dash arrays.
        body = response.content.decode()
        self.assertNotRegex(body, r"(?:height|width):\s*\d+,\d")
        self.assertNotRegex(body, r'stroke-dash(?:array|offset)="[^"]*,')

    def test_dashboard_flags_overdue_debt(self):
        make_sale(
            self.client1, self.sales1, self.product,
            is_debt=True, debt_deadline=timezone.localdate() - timedelta(days=3),
        )
        self.client.force_login(self.manager)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.context["overdue_count"], 1)
        self.assertEqual(response.context["overdue_total"], Decimal("240000"))
        # The overdue warning now sits on the debt figure itself, linking to Qarzlar.
        self.assertContains(response, "dash-overdue")


class DashboardNetProfitTests(BaseSetup):
    """The dashboard's Sof foyda KPI.

    Deliberately the KASSA page's figure, not the dashboard's own: profit counted as
    the money arrives (a sale's takings cover its tannarx first), less the period's
    expenses. The "Foyda" KPI beside it stays the other reading — what the goods sold
    in the window earned, paid for or not — so the two are only equal when everything
    has been collected and nothing was spent."""

    def _spend(self, who, amount, **kwargs):
        return Expense.objects.create(
            amount=Decimal(amount), category="Boshqa", method=Payment.Method.CASH,
            created_by=who, **kwargs,
        )

    def _dash(self, user, **params):
        self.client.force_login(user)
        return self.client.get(reverse("dashboard"), params).context

    def test_it_is_the_profit_collected_less_the_periods_expenses(self):
        # BaseSetup's sale1 is paid in full: 240 000 taken, 180 000 tannarx.
        self._spend(self.sales1, "20000")
        ctx = self._dash(self.sales1)
        self.assertEqual(ctx["realized_profit"], Decimal("60000"))
        self.assertEqual(ctx["period_expenses"], Decimal("20000"))
        self.assertEqual(ctx["net_profit"], Decimal("40000"))

    def test_an_unpaid_sale_lifts_foyda_but_not_sof_foyda(self):
        make_sale(self.client1, self.sales1, self.product, is_debt=True)
        ctx = self._dash(self.sales1)
        # The goods are sold, so the gross KPI counts them …
        self.assertEqual(ctx["period_profit"], Decimal("120000"))
        # … but nobody has paid for them, so nothing is realized yet.
        self.assertEqual(ctx["net_profit"], Decimal("60000"))

    def test_it_matches_the_kassa_page_for_the_same_window(self):
        self._spend(self.sales1, "35000")
        make_sale(self.client1, self.sales1, self.product, is_debt=True)
        today = timezone.localdate()
        ctx = self._dash(self.sales1)
        kassa = _kassa_summary(today.replace(day=1), today, rep=self.sales1)
        self.assertEqual(ctx["net_profit"], kassa["net_profit"])
        self.assertEqual(ctx["period_expenses"], kassa["expense_total"])

    def test_a_seller_sees_only_their_own(self):
        self._spend(self.sales2, "90000")          # another seller's outgoing
        ctx = self._dash(self.sales1)
        self.assertEqual(ctx["net_profit"], Decimal("60000"))   # sale2 and its cost stay out
        self.assertEqual(ctx["period_expenses"], Decimal("0"))

    def test_an_admin_sees_every_seller_and_can_narrow_to_one(self):
        self._spend(self.sales1, "10000")
        self._spend(self.sales2, "25000")
        # Both sellers' paid sales (60 000 each), less both outgoings.
        self.assertEqual(self._dash(self.admin)["net_profit"], Decimal("85000"))
        scoped = self._dash(self.admin, rep=self.sales1.pk)
        self.assertEqual(scoped["net_profit"], Decimal("50000"))

    def test_the_card_says_so_when_a_cross_filter_cannot_reach_it(self):
        # An expense belongs to no client, so a client filter cannot narrow the net
        # figure — the card admits that rather than showing an unfiltered sum silently.
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("dashboard"), {"client": self.client1.pk})
        self.assertTrue(response.context["net_profit_unfiltered"])
        self.assertContains(response, "filtrsiz")
        plain = self.client.get(reverse("dashboard"))
        self.assertFalse(plain.context["net_profit_unfiltered"])

    def test_the_kpi_is_on_the_page(self):
        self._spend(self.sales1, "20000")
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Sof foyda")
        # Rendered grouped, with the non-breaking space the uz locale uses.
        self.assertContains(response, "40 000")


class DashboardAccuracyTests(BaseSetup):
    """The dashboard's period figures, after the clean-up.

    Every card here answers a question the seller actually asks, so each one has to
    answer it in the same terms the rest of the CRM uses: goods that came back are not
    sales, money that came in is money that came in whatever receipt it lands on, and a
    figure written in so'm is not drawn as a count of receipts."""

    def _dash(self, user, **params):
        self.client.force_login(user)
        return self.client.get(reverse("dashboard"), params).context

    def _return(self, sale, weight="4", restock=True):
        item = sale.items.first()
        return Return.objects.create(
            sale=sale, sale_item=item, product=item.product, dimension=item.dimension,
            weight=Decimal(weight), price=item.price, cost_price=item.cost_price,
            restock=restock, date=sale.date, created_by=sale.sales_rep,
        )

    # --- returns ------------------------------------------------------------
    def test_returned_goods_leave_savdo_foyda_and_kg(self):
        self._return(self.sale1, "4")          # 4 kg × 24 000 = 96 000 back
        ctx = self._dash(self.sales1)
        self.assertEqual(ctx["period_revenue"], Decimal("144000"))   # 240 000 − 96 000
        self.assertEqual(ctx["period_returned"], Decimal("96000"))
        self.assertEqual(ctx["period_kg"], Decimal("6.000"))         # 10 kg − 4 kg
        # Restocked, so its tannarx goes back too: profit drops by the margin only.
        self.assertEqual(ctx["period_profit"], Decimal("36000"))     # 60 000 − 24 000

    def test_a_written_off_return_costs_the_profit_in_full(self):
        # Goods that did not come back were still consumed, so the cost stands.
        self._return(self.sale1, "4", restock=False)
        ctx = self._dash(self.sales1)
        self.assertEqual(ctx["period_revenue"], Decimal("144000"))
        self.assertEqual(ctx["period_profit"], Decimal("-36000"))    # 60 000 − 96 000

    def test_top_clients_are_ranked_after_returns(self):
        other = Client.objects.create(name="Boshqa mijoz", owner=self.sales1)
        make_sale(other, self.sales1, self.product, weight="9")      # 216 000
        self._return(self.sale1, "5")                                # 240 000 → 120 000
        rows = self._dash(self.sales1)["top_clients"]
        self.assertEqual(rows[0]["name"], "Boshqa mijoz")
        self.assertEqual(rows[0]["total"], Decimal("216000"))
        self.assertEqual(rows[1]["total"], Decimal("120000"))

    def test_the_sales_page_totals_agree_with_the_dashboard(self):
        self._return(self.sale1, "4")
        dash = self._dash(self.sales1)
        totals = self.client.get(reverse("sale_list")).context["totals"]
        self.assertEqual(totals["revenue"], dash["period_revenue"])
        self.assertEqual(totals["profit"], dash["period_profit"])

    # --- money in -----------------------------------------------------------
    def test_tushgan_pul_is_what_the_till_took(self):
        # An old receipt repaid today is today's money, though the sale is not.
        old = make_sale(
            self.client1, self.sales1, self.product,
            is_debt=True, date=timezone.localdate() - timedelta(days=90),
        )
        Payment.objects.create(
            sale=old, amount=Decimal("100000"), method=Payment.Method.CARD,
            kind=Payment.Kind.DEBT, date=timezone.localdate(), created_by=self.sales1,
        )
        ctx = self._dash(self.sales1)
        # sale1's own 240 000 (paid on the day) plus the 100 000 collected today.
        self.assertEqual(ctx["received"], Decimal("340000"))
        # …and the donut splits exactly that sum, never the sales' own payments.
        self.assertEqual(ctx["donut"]["grand"], Decimal("340000"))

    def test_an_advance_counts_once_when_it_is_taken(self):
        Payment.objects.create(
            client=self.client1, amount=Decimal("500000"), method=Payment.Method.CASH,
            kind=Payment.Kind.ADVANCE_IN, date=timezone.localdate(),
            created_by=self.sales1,
        )
        ctx = self._dash(self.sales1)
        # The deposit is in (it used to be missing entirely: it hangs off no sale) …
        self.assertEqual(ctx["received"], Decimal("740000"))
        used = Payment.objects.create(
            sale=self.sale1, client=self.client1, amount=Decimal("500000"),
            method=Payment.Method.CASH, kind=Payment.Kind.ADVANCE_USED,
            date=timezone.localdate(), created_by=self.sales1,
        )
        # … and spending it later adds nothing: that cash arrived once.
        self.assertEqual(self._dash(self.sales1)["received"], Decimal("740000"))
        self.assertTrue(used.pk)

    # --- charts -------------------------------------------------------------
    def test_the_debt_sparkline_is_drawn_in_money(self):
        make_sale(self.client1, self.sales1, self.product, is_debt=True)
        ctx = self._dash(self.sales1)
        # 240 000 owed lands in this month's bucket; a count would have plotted "1".
        self.assertIn(",", ctx["sparks"]["debt"])
        self.assertTrue(ctx["debt_total"] > 0)

    def test_the_day_chart_covers_the_window_one_column_per_day(self):
        today = timezone.localdate()
        ctx = self._dash(
            self.sales1, dan=(today - timedelta(days=6)).isoformat(), gacha=today.isoformat()
        )
        self.assertEqual(len(ctx["daily"]["rows"]), 7)
        self.assertEqual(ctx["daily"]["step"], 1)
        self.assertEqual(ctx["daily"]["rows"][-1]["dan"], today.isoformat())
        # Sold and collected ride together: sale1 was paid on the day it was written.
        self.assertEqual(ctx["daily"]["rows"][-1]["a"], Decimal("240000"))
        self.assertEqual(ctx["daily"]["rows"][-1]["b"], Decimal("240000"))

    def test_a_long_window_is_bucketed_instead_of_smeared(self):
        today = timezone.localdate()
        ctx = self._dash(
            self.sales1, dan=(today - timedelta(days=364)).isoformat(),
            gacha=today.isoformat(),
        )
        self.assertTrue(ctx["daily"]["step"] > 1)
        self.assertTrue(len(ctx["daily"]["rows"]) <= 62)

    # --- standing figures ---------------------------------------------------
    def test_the_page_shows_the_till_and_production_debt_as_of_today(self):
        ctx = self._dash(self.sales1)
        kassa = self.client.get(reverse("kassa")).context["summary"]
        # The same figures as the kassa page, to the so'm (the card rounds, the till
        # page reconciles to the tiyin).
        self.assertTrue(abs(ctx["cash_on_hand"] - kassa["cash"]) < 1)
        self.assertTrue(abs(ctx["production_debt"] - kassa["production_debt"]) < 1)

    def test_a_till_left_holding_a_tiyin_is_not_printed_as_minus_zero(self):
        # Percentage bank fees leave hundredths behind; an empty drawer that holds
        # -0.01 used to render as "-0 so'm".
        Expense.objects.create(
            amount=Decimal("240000.01"), category="Boshqa", method=Payment.Method.CASH,
            created_by=self.sales1,
        )
        ctx = self._dash(self.sales1)
        self.assertEqual(ctx["cash_on_hand"], Decimal("0"))
        self.assertEqual(f"{ctx['cash_on_hand']:,.0f}", "0")
        # The kassa page still reconciles to the tiyin.
        self.assertEqual(
            self.client.get(reverse("kassa")).context["summary"]["cash"], Decimal("-0.01")
        )

    # --- seller scoreboard --------------------------------------------------
    def test_the_scoreboard_gives_an_admin_one_row_per_seller(self):
        rows = {r["name"]: r for r in self._dash(self.admin)["scoreboard"]}
        self.assertEqual(len(rows), 2)
        mine = rows[str(self.sales1)]
        self.assertEqual(mine["revenue"], Decimal("240000"))
        self.assertEqual(mine["received"], Decimal("240000"))
        self.assertEqual(mine["kg"], Decimal("10.000"))

    def test_a_seller_gets_no_scoreboard(self):
        self.assertIsNone(self._dash(self.sales1)["scoreboard"])

    def test_picking_one_seller_puts_the_table_away(self):
        self.assertIsNone(self._dash(self.admin, rep=self.sales1.pk)["scoreboard"])

    def test_the_scoreboard_net_matches_the_kassa_figure(self):
        Expense.objects.create(
            amount=Decimal("15000"), category="Boshqa", method=Payment.Method.CASH,
            created_by=self.sales1,
        )
        rows = {r["name"]: r for r in self._dash(self.admin)["scoreboard"]}
        today = timezone.localdate()
        _, _, net = _kassa_net_profit(today.replace(day=1), today, self.sales1)
        self.assertEqual(rows[str(self.sales1)]["net"], net)

    def test_the_page_renders_both_groups_of_cards(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("dashboard"))
        for label in ("Bu davrda", "Bugungi holat", "Tushgan pul", "Sof foyda",
                      "Kassadagi pul", "Ishlab chiq. qarz", "Kunlik savdo"):
            self.assertContains(response, label)


class DashboardComparisonAndDuesTests(BaseSetup):
    """The change badges' comparison window and the «Muddati yaqin» list."""

    def test_month_to_date_compares_with_the_same_days_last_month(self):
        from .views import _previous_window
        prev_from, prev_to, label = _previous_window(date(2026, 11, 1), date(2026, 11, 20))
        self.assertEqual((prev_from, prev_to), (date(2026, 10, 1), date(2026, 10, 20)))
        self.assertIn("o'tgan oy", label)

    def test_month_to_date_clamps_to_a_shorter_month(self):
        from .views import _previous_window
        prev_from, prev_to, _ = _previous_window(date(2026, 3, 1), date(2026, 3, 31))
        self.assertEqual((prev_from, prev_to), (date(2026, 2, 1), date(2026, 2, 28)))

    def test_any_other_window_compares_with_the_stretch_before_it(self):
        from .views import _previous_window
        prev_from, prev_to, label = _previous_window(date(2026, 11, 10), date(2026, 11, 16))
        self.assertEqual((prev_from, prev_to), (date(2026, 11, 3), date(2026, 11, 9)))
        self.assertIn("7 kun", label)

    def test_change_has_no_badge_without_a_base(self):
        from .views import _change
        self.assertIsNone(_change(100, 0))
        self.assertEqual(_change(150, 100), {"pct": 50, "up": True, "flat": False})
        self.assertEqual(_change(-50, -100)["up"], True)   # a smaller loss is better

    def test_upcoming_dues_lists_only_the_next_week_per_client(self):
        today = timezone.localdate()
        make_sale(self.client1, self.sales1, self.product, is_debt=True,
                  debt_deadline=today + timedelta(days=2))
        make_sale(self.client1, self.sales1, self.product, is_debt=True,
                  debt_deadline=today + timedelta(days=5))
        make_sale(self.client2, self.sales2, self.product, is_debt=True,
                  debt_deadline=today + timedelta(days=20))     # too far out
        make_sale(self.client2, self.sales2, self.product, is_debt=True,
                  debt_deadline=today - timedelta(days=1))      # already overdue
        self.client.force_login(self.manager)
        upcoming = self.client.get(reverse("dashboard")).context["upcoming"]
        self.assertEqual(upcoming["clients"], 1)
        self.assertEqual(upcoming["total"], Decimal("480000"))
        row = upcoming["rows"][0]
        self.assertEqual(row["count"], 2)
        self.assertEqual(row["days_left"], 2)                   # the earliest deadline


class DayViewTests(BaseSetup):
    def test_defaults_to_today(self):
        old = make_sale(
            self.client1, self.sales1, self.product,
            date=timezone.localdate() - timedelta(days=3),
        )
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_list"))
        sales = list(response.context["page"].object_list)
        self.assertIn(self.sale1, sales)   # today
        self.assertNotIn(old, sales)       # 3 days ago
        self.assertTrue(response.context["is_today"])

    def test_shows_selected_day(self):
        target = timezone.localdate() - timedelta(days=3)
        old = make_sale(self.client1, self.sales1, self.product, date=target)
        self.client.force_login(self.sales1)
        response = self.client.get(
            reverse("sale_list"), {"dan": target.isoformat(), "gacha": target.isoformat()}
        )
        sales = list(response.context["page"].object_list)
        self.assertIn(old, sales)
        self.assertNotIn(self.sale1, sales)  # today's sale not on the target day
        self.assertFalse(response.context["is_today"])
        self.assertTrue(response.context["is_single_day"])

    def test_date_range_spans_multiple_days(self):
        today = timezone.localdate()
        d5 = make_sale(self.client1, self.sales1, self.product, date=today - timedelta(days=5))
        d2 = make_sale(self.client1, self.sales1, self.product, date=today - timedelta(days=2))
        old = make_sale(self.client1, self.sales1, self.product, date=today - timedelta(days=20))
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_list"), {
            "dan": (today - timedelta(days=7)).isoformat(),
            "gacha": today.isoformat(),
        })
        sales = list(response.context["page"].object_list)
        self.assertIn(d5, sales)
        self.assertIn(d2, sales)
        self.assertIn(self.sale1, sales)     # today, within range
        self.assertNotIn(old, sales)         # 20 days ago, outside range
        self.assertFalse(response.context["is_single_day"])

    def test_filter_ignores_date_range(self):
        # An out-of-window sale must surface once a content filter is applied
        old = make_sale(
            self.client1, self.sales1, self.product,
            date=timezone.localdate() - timedelta(days=30),
        )
        self.client.force_login(self.sales1)
        default = self.client.get(reverse("sale_list"))
        self.assertNotIn(old, list(default.context["page"].object_list))
        self.assertFalse(default.context["has_filters"])

        filtered = self.client.get(reverse("sale_list"), {"client": self.client1.pk})
        self.assertIn(old, list(filtered.context["page"].object_list))  # date window bypassed
        self.assertTrue(filtered.context["has_filters"])
        chips = filtered.context["active_filters"]
        self.assertEqual(len(chips), 1)
        self.assertEqual(chips[0]["label"], "Mijoz")
        self.assertEqual(chips[0]["value"], self.client1.name)

    def test_toolbar_branches_on_has_filters_not_chip_presence(self):
        # A filter id outside the user's visibility: has_filters True but no chip.
        self.client.force_login(self.sales2)
        resp = self.client.get(reverse("sale_list"), {"client": self.client1.pk})
        self.assertTrue(resp.context["has_filters"])
        self.assertEqual(resp.context["active_filters"], [])
        # Toolbar shows the clear-filter control, and the date-range picker stays
        # beside it — a filter and a window work together. (The bare class name also
        # appears in base.html's unconditional JS behavior script, so match the
        # actual rendered element instead of the substring.)
        self.assertContains(resp, "chip-clear")
        self.assertContains(resp, 'class="daterange-trigger"')

    def _window_fixture(self):
        """One sale of client1 inside a picked window, one before it."""
        today = timezone.localdate()
        inside = make_sale(
            self.client1, self.sales1, self.product, date=today - timedelta(days=3)
        )
        before = make_sale(
            self.client1, self.sales1, self.product, date=today - timedelta(days=30)
        )
        window = {
            "dan": (today - timedelta(days=5)).isoformat(),
            "gacha": (today - timedelta(days=1)).isoformat(),
        }
        return inside, before, window

    def test_search_narrows_the_picked_window_instead_of_dropping_it(self):
        inside, before, window = self._window_fixture()
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_list"), {"q": "Mijoz A", **window})
        sales = list(response.context["page"].object_list)
        self.assertIn(inside, sales)
        self.assertNotIn(before, sales)       # outside the window
        self.assertNotIn(self.sale1, sales)   # today, outside the window
        self.assertFalse(response.context["is_all"])
        # ...and the next search keeps it: the form carries the window along
        self.assertContains(
            response, f'<input type="hidden" name="dan" value="{window["dan"]}">', count=2
        )
        self.assertContains(
            response, f'<input type="hidden" name="gacha" value="{window["gacha"]}">', count=2
        )

    def test_drawer_filter_narrows_the_picked_window_too(self):
        inside, before, window = self._window_fixture()
        self.client.force_login(self.sales1)
        response = self.client.get(
            reverse("sale_list"), {"client": self.client1.pk, **window}
        )
        sales = list(response.context["page"].object_list)
        self.assertEqual(sales, [inside])

    def test_search_without_a_picked_window_spans_every_date(self):
        inside, before, _ = self._window_fixture()
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_list"), {"q": "Mijoz A"})
        sales = list(response.context["page"].object_list)
        self.assertIn(before, sales)
        self.assertIn(self.sale1, sales)
        # The picker says so, rather than showing a "Bugun" that isn't applied
        self.assertTrue(response.context["is_all"])
        # The implicit today is not carried into the next search
        self.assertNotContains(response, '<input type="hidden" name="dan"')

    def test_plain_list_does_not_pin_today_onto_the_next_search(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_list"))
        self.assertTrue(response.context["is_today"])
        self.assertNotContains(response, '<input type="hidden" name="dan"')

    def test_clearing_filters_keeps_the_picked_window(self):
        _, _, window = self._window_fixture()
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_list"), {"q": "Mijoz A", **window})
        self.assertEqual(
            response.context["filter_clear_url"],
            f'{reverse("sale_list")}?dan={window["dan"]}&gacha={window["gacha"]}',
        )

    def test_payments_search_narrows_the_picked_window(self):
        inside, before, window = self._window_fixture()
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("payment_list"), {"q": "Mijoz A", **window})
        sale_pks = {row["sale_pk"] for row in response.context["page"].object_list}
        self.assertEqual(sale_pks, {inside.pk})
        everything = self.client.get(reverse("payment_list"), {"q": "Mijoz A"})
        sale_pks = {row["sale_pk"] for row in everything.context["page"].object_list}
        self.assertEqual(sale_pks, {inside.pk, before.pk, self.sale1.pk})


class LumpPaymentListTests(BaseSetup):
    """10 mln entered reads as 10 mln on the payments page, whatever receipts it reached."""

    def setUp(self):
        self.older = make_sale(self.client1, self.sales1, self.product, is_debt=True)  # 240 000
        self.newer = make_sale(self.client1, self.sales1, self.product, is_debt=True)  # 240 000
        self.client.force_login(self.sales1)

    def _pay(self, amount, **extra):
        return self.client.post(
            reverse("client_debt_pay", args=[self.client1.pk]),
            {"amount": amount, "method": "cash", **extra},
        )

    def _rows(self, **params):
        return self.client.get(
            reverse("payment_list"), {"client": self.client1.pk, **params}
        ).context["page"].object_list

    def _lump_row(self, rows=None):
        return next(r for r in (rows or self._rows()) if r["parts"])

    def test_a_sum_spread_across_receipts_is_one_row_of_the_whole_sum(self):
        self._pay("300000")
        self.assertEqual(self.older.payments.get().amount, Decimal("240000"))
        self.assertEqual(self.newer.payments.get().amount, Decimal("60000"))
        row = self._lump_row()
        self.assertEqual(row["amount"], Decimal("300000"))
        self.assertEqual(row["sale_pks"], [self.older.pk, self.newer.pk])
        self.assertEqual([p["amount"] for p in row["parts"]], [Decimal("240000"), Decimal("60000")])
        # Each slice can still be opened and fixed from under the row.
        response = self.client.get(reverse("payment_list"), {"client": self.client1.pk})
        self.assertContains(response, "2 ta chek")
        for part in row["parts"]:
            self.assertContains(response, reverse("payment_edit", args=[part["pk"]]))

    def test_the_totals_do_not_move_and_the_count_counts_the_sum_once(self):
        self._pay("300000")
        totals = self.client.get(
            reverse("payment_list"), {"client": self.client1.pk}
        ).context["totals"]
        # sale1's own 240 000 from BaseSetup, plus the 300 000 given in one go
        self.assertEqual(totals["total"], Decimal("540000"))
        self.assertEqual(totals["count"], 2)

    def test_what_was_left_over_stays_inside_the_sum_it_came_with(self):
        self._pay("500000")
        row = self._lump_row()
        self.assertEqual(row["amount"], Decimal("500000"))
        self.assertEqual(row["to_advance"], Decimal("20000"))
        self.assertEqual(row["label"], "Qarz to'lovi")
        self.assertEqual(row["sale_pks"], [self.older.pk, self.newer.pk])
        self.assertEqual(len(row["parts"]), 3)

    def test_two_payments_stay_two_rows(self):
        self._pay("100000")
        self._pay("50000")
        amounts = [r["amount"] for r in self._rows() if r["sale_pk"] == self.older.pk]
        self.assertCountEqual(amounts, [Decimal("100000"), Decimal("50000")])

    def test_a_slice_moved_to_another_day_stands_on_its_own(self):
        self._pay("300000")
        moved = self.newer.payments.get()
        Payment.objects.filter(pk=moved.pk).update(date=date(2020, 1, 15))
        rows = self._rows()
        self.assertFalse(any(r["parts"] for r in rows))
        self.assertIn(Decimal("60000"), [r["amount"] for r in rows])
        self.assertIn(Decimal("240000"), [r["amount"] for r in rows])

    def test_export_has_the_sum_on_one_line_naming_its_receipts(self):
        self._pay("300000")
        response = self.client.get(reverse("payment_export"), {"client": self.client1.pk})
        sheet = list(load_workbook(BytesIO(response.content))["To'lovlar"].iter_rows(values_only=True))
        lump = next(row for row in sheet[1:] if row[8] == 300000)
        self.assertEqual(lump[3], f"#{self.older.pk}, #{self.newer.pk}")

    def test_an_advance_spent_across_receipts_is_one_uncounted_row(self):
        Payment.objects.create(
            client=self.client1, amount=Decimal("300000"), method=Payment.Method.CASH,
            kind=Payment.Kind.ADVANCE_IN, created_by=self.sales1,
        )
        _apply_advance_to_open_sales(self.client1, self.sales1)
        rows = self._rows(kind="advance_used")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["amount"], Decimal("300000"))
        self.assertFalse(rows[0]["counted"])

    def test_old_slices_are_tied_together_only_when_written_at_once(self):
        self._pay("300000")
        self._pay("50000")
        Payment.objects.update(batch=None)
        slices = list(self.older.payments.order_by("pk")) + list(self.newer.payments.order_by("pk"))
        # The second payment was typed in a minute after the first.
        later = slices[0].created_at + timedelta(minutes=1)
        second = self.newer.payments.get(amount=Decimal("50000"))
        Payment.objects.filter(pk=second.pk).update(created_at=later)

        import_module("crm.migrations.0050_payment_batch").backfill(apps, None)

        lump = Payment.objects.get(sale=self.older, amount=Decimal("240000"))
        other = Payment.objects.get(sale=self.newer, amount=Decimal("60000"))
        second.refresh_from_db()
        self.assertIsNotNone(lump.batch)
        self.assertEqual(lump.batch, other.batch)
        self.assertIsNone(second.batch)


class StockTests(BaseSetup):
    def setUp(self):
        # BaseSetup already created sale1 (10 kg) + sale2 for self.product
        StockEntry.objects.create(
            product=self.product, quantity_kg=Decimal("100"), created_by=self.admin
        )

    def test_current_stock_is_received_minus_sold(self):
        # 100 kg in; two 10 kg sales out (sale1 + sale2) => 80 kg
        self.product.refresh_from_db()
        self.assertEqual(self.product.total_received, Decimal("100"))
        self.assertEqual(self.product.total_sold, Decimal("20"))
        self.assertEqual(self.product.current_stock, Decimal("80"))

    def test_gram_sale_converts_to_kg(self):
        make_sale(self.client1, self.sales1, self.product, weight="500", dimension="g")
        # 500 g = 0.5 kg extra sold => 20.5 kg out; 100 - 20.5 = 79.5
        self.assertEqual(self.product.total_sold, Decimal("20.500"))
        self.assertEqual(self.product.current_stock, Decimal("79.500"))

    def test_with_stock_annotation_matches_property(self):
        annotated = Product.objects.with_stock().get(pk=self.product.pk)
        self.assertEqual(annotated.stock, self.product.current_stock)

    def test_manager_can_add_kirim(self):
        self.client.force_login(self.manager)
        response = self.client.post(
            reverse("stock_entry_create", args=[self.product.pk]),
            {"date": timezone.localdate().isoformat(), "quantity_kg": "250", "note": "Yangi partiya"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.product.total_received, Decimal("350"))
        entry = StockEntry.objects.latest("created_at")
        self.assertEqual(entry.created_by, self.manager)

    def test_sales_can_add_kirim(self):
        # The warehouse is shared, so a seller may record a stock kirim.
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("stock_entry_create", args=[self.product.pk]))
        self.assertEqual(response.status_code, 200)

    def test_low_stock_flag(self):
        self.product.low_stock_threshold = Decimal("90")
        self.product.save()
        # current stock 80 <= threshold 90 => low
        self.assertTrue(self.product.is_low_stock)

    def test_product_detail_accessible_to_sales(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("product_detail", args=[self.product.pk]))
        self.assertEqual(response.status_code, 200)

    def test_adjust_sets_exact_quantity(self):
        # current stock is 80 (100 in - 20 sold)
        self.client.force_login(self.manager)
        before = StockEntry.objects.count()
        response = self.client.post(
            reverse("stock_adjust", args=[self.product.pk]), {"quantity": "200", "note": ""}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.product.current_stock, Decimal("200.000"))
        # exactly one movement logged, holding the +120 delta
        self.assertEqual(StockEntry.objects.count(), before + 1)
        self.assertEqual(StockEntry.objects.latest("created_at").quantity_kg, Decimal("120.000"))

    def test_adjust_can_decrease_below_current(self):
        self.client.force_login(self.manager)
        self.client.post(
            reverse("stock_adjust", args=[self.product.pk]), {"quantity": "50"}
        )
        self.assertEqual(self.product.current_stock, Decimal("50.000"))
        self.assertEqual(StockEntry.objects.latest("created_at").quantity_kg, Decimal("-30.000"))

    def test_sales_can_adjust(self):
        # Warehouse is shared — a seller may correct the stock quantity too.
        self.client.force_login(self.sales1)
        self.assertEqual(
            self.client.get(reverse("stock_adjust", args=[self.product.pk])).status_code, 200
        )


class SellerOmborTests(BaseSetup):
    """Each seller has their own ombor = received from production − sold + restocked."""

    def setUp(self):
        # A product this class fully controls — BaseSetup only seeds self.product.
        self.p = Product.objects.create(
            name="Ombor test", sku="OMB-1",
            cost_price=Decimal("10000"), price=Decimal("20000"),
        )

    def _receive(self, seller, kg, **kwargs):
        receipt = ProductionReceipt.objects.create(seller=seller, created_by=seller, **kwargs)
        ProductionReceiptItem.objects.create(
            receipt=receipt, product=self.p, quantity_kg=Decimal(kg)
        )
        return receipt

    def test_on_hand_is_received_minus_sold(self):
        self._receive(self.sales1, "100")
        make_sale(self.client1, self.sales1, self.p, weight="30", price="20000")
        p = Product.objects.with_stock(seller=self.sales1).get(pk=self.p.pk)
        self.assertEqual(p.stock, Decimal("70"))

    def test_restocked_return_adds_back_to_ombor(self):
        self._receive(self.sales1, "100")
        sale = make_sale(self.client1, self.sales1, self.p, weight="30", price="20000")
        Return.objects.create(
            sale_item=sale.items.first(), weight=Decimal("4"), restock=True,
            created_by=self.sales1,
        )
        p = Product.objects.with_stock(seller=self.sales1).get(pk=self.p.pk)
        self.assertEqual(p.stock, Decimal("74"))  # 100 − 30 + 4

    def test_pre_cutover_receipt_is_excluded(self):
        self._receive(self.sales1, "100", date=date(2019, 1, 1))
        p = Product.objects.with_stock(seller=self.sales1).get(pk=self.p.pk)
        self.assertEqual(p.stock, Decimal("0"))  # pre-cutover receipt ignored, no sales

    def test_ombor_is_isolated_per_seller(self):
        self._receive(self.sales2, "100")
        p1 = Product.objects.with_stock(seller=self.sales1).get(pk=self.p.pk)
        self.assertEqual(p1.stock, Decimal("0"))
        p2 = Product.objects.with_stock(seller=self.sales2).get(pk=self.p.pk)
        self.assertEqual(p2.stock, Decimal("100"))

    def test_sale_saves_without_stock(self):
        # No warehouse gate anymore — a sale always saves straight through.
        self.client.force_login(self.sales1)
        data = sale_post(self.client1.pk, [one_item(self.p, weight="3")])
        response = self.client.post(reverse("sale_create"), data, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(SaleItem.objects.filter(product=self.p, weight=Decimal("3")).exists())


class ProductQuickCreateTests(BaseSetup):
    """A seller can create a product inline (from the receipt modal)."""

    def test_seller_quick_creates_product(self):
        self.client.force_login(self.sales1)
        response = self.client.post(
            reverse("product_quick_create"),
            {"name": "Yangi paket", "price": "5000", "cost_price": "3000"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        p = Product.objects.get(pk=response.json()["id"])
        self.assertEqual(p.name, "Yangi paket")
        self.assertEqual(p.price, Decimal("5000"))
        self.assertEqual(p.cost_price, Decimal("3000"))
        self.assertTrue(p.sku)  # auto-generated

    def test_quick_create_flags_duplicate_name(self):
        Product.objects.create(name="Bor paket", sku="BP-1", price=Decimal("1000"))
        self.client.force_login(self.sales1)
        response = self.client.post(reverse("product_quick_create"), {"name": "Bor paket"})
        self.assertEqual(response.status_code, 409)
        self.assertTrue(response.json().get("duplicate"))

    def test_quick_create_requires_name(self):
        self.client.force_login(self.sales1)
        response = self.client.post(reverse("product_quick_create"), {"name": "  "})
        self.assertEqual(response.status_code, 400)


class ReceiptCrudTests(BaseSetup):
    """Logging goods received from production into a seller's ombor."""

    def _post(self, product, qty="50", **header):
        data = {
            "date": timezone.localdate().isoformat(),
            "note": "",
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "1",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-product": product.pk,
            "items-0-quantity_kg": qty,
        }
        data.update(header)
        return data

    def test_seller_logs_receipt(self):
        self.client.force_login(self.sales1)
        response = self.client.post(reverse("receipt_create"), self._post(self.product, "50"))
        self.assertEqual(response.status_code, 302)
        receipt = ProductionReceipt.objects.latest("created_at")
        self.assertEqual(receipt.seller, self.sales1)
        self.assertEqual(receipt.created_by, self.sales1)
        self.assertEqual(receipt.items.get().quantity_kg, Decimal("50.000"))

    def test_seller_cannot_log_for_another_seller(self):
        self.client.force_login(self.sales1)
        self.client.post(reverse("receipt_create"), self._post(self.product, "50", seller=self.sales2.pk))
        self.assertEqual(ProductionReceipt.objects.latest("created_at").seller, self.sales1)

    def test_admin_logs_receipt_for_a_seller(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("receipt_create"), self._post(self.product, "50", seller=self.sales2.pk))
        receipt = ProductionReceipt.objects.latest("created_at")
        self.assertEqual(receipt.seller, self.sales2)
        self.assertEqual(receipt.created_by, self.admin)

    def test_receipt_raises_seller_ombor(self):
        self.client.force_login(self.sales1)
        before = Product.objects.with_stock(seller=self.sales1).get(pk=self.product.pk).stock
        self.client.post(reverse("receipt_create"), self._post(self.product, "50"))
        after = Product.objects.with_stock(seller=self.sales1).get(pk=self.product.pk).stock
        self.assertEqual(after - before, Decimal("50"))

    def test_ombor_page_renders_for_seller(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("ombor"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Jami sotilgan")

    def test_ombor_page_renders_for_admin_with_seller(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("ombor") + f"?seller={self.sales1.pk}")
        self.assertEqual(response.status_code, 200)

    def test_seller_cannot_edit_another_sellers_receipt(self):
        receipt = give_ombor(self.sales2, self.product, "10")
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("receipt_edit", args=[receipt.pk]))
        self.assertEqual(response.status_code, 404)


class KassaCombinedCashTests(BaseSetup):
    """Kassadagi pul combines every method AND currency — a dollar payment counts
    at its so'm value (Payment.amount is always stored in so'm)."""

    def _usd_payment(self, seller, som="1270000", usd="100"):
        sale = make_sale(self.client1, seller, self.product, is_debt=True)
        return Payment.objects.create(
            sale=sale, amount=Decimal(som), amount_original=Decimal(usd),
            exchange_rate=Decimal("12700"), currency=Payment.Currency.USD,
            method=Payment.Method.CASH, kind=Payment.Kind.SALE,
            date=timezone.localdate(), created_by=seller,
        )

    def test_summary_cash_includes_dollars(self):
        today = timezone.localdate()
        before = _kassa_summary(today, today)["cash"]
        self._usd_payment(self.sales1)
        after = _kassa_summary(today, today)["cash"]
        self.assertEqual(after - before, Decimal("1270000"))

    def test_per_seller_cash_includes_dollars(self):
        today = timezone.localdate()
        before = _per_employee_kassa(today, today, rep=self.sales1)[0]["cash"]
        self._usd_payment(self.sales1)
        after = _per_employee_kassa(today, today, rep=self.sales1)[0]["cash"]
        self.assertEqual(after - before, Decimal("1270000"))


class ProductDeleteTests(BaseSetup):
    def test_seller_deletes_unsold_product(self):
        # Ombor is a shared section — a seller may delete a product too, as long
        # as it has no sales history tying it down.
        product = Product.objects.create(name="Vaqtinchalik", sku="TMP-1", price=Decimal("1000"))
        self.client.force_login(self.sales1)
        response = self.client.post(reverse("product_delete", args=[product.pk]))
        self.assertRedirects(response, reverse("product_list"))
        self.assertFalse(Product.objects.filter(pk=product.pk).exists())

    def test_product_with_sales_is_protected(self):
        # The base fixture product has sales; deletion is blocked and it survives.
        self.client.force_login(self.sales1)
        self.client.post(reverse("product_delete", args=[self.product.pk]))
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())

    def test_delete_cascades_stock_entries(self):
        # A product with only stock entries deletes cleanly (entries cascade away).
        product = Product.objects.create(name="Faqat kirim", sku="TMP-2", price=Decimal("1000"))
        StockEntry.objects.create(
            product=product, quantity_kg=Decimal("5"), created_by=self.sales1
        )
        self.client.force_login(self.sales1)
        self.client.post(reverse("product_delete", args=[product.pk]))
        self.assertFalse(Product.objects.filter(pk=product.pk).exists())
        self.assertFalse(StockEntry.objects.filter(product_id=product.pk).exists())

    def test_delete_writes_audit_log(self):
        product = Product.objects.create(name="Audit paket", sku="TMP-3", price=Decimal("1000"))
        self.client.force_login(self.sales1)
        self.client.post(reverse("product_delete", args=[product.pk]))
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.Action.DELETE, target_type="Mahsulot", summary="Audit paket"
            ).exists()
        )


class ProductCreateStockTests(BaseSetup):
    def _post(self, **extra):
        data = {
            "name": "Yangi tovar", "sku": "NEW-1", "description": "",
            "cost_price": "10000", "price": "15000",
            "low_stock_threshold": "5", "is_active": "on",
        }
        data.update(extra)
        return self.client.post(reverse("product_create"), data)

    def test_no_initial_quantity_leaves_stock_empty(self):
        self.client.force_login(self.sales1)
        self._post()  # no initial_quantity
        product = Product.objects.get(sku="NEW-1")
        self.assertEqual(product.stock_entries.count(), 0)
        self.assertEqual(product.current_stock, Decimal("0"))

    def test_edit_form_omits_initial_quantity(self):
        # Existing stock is changed via Kirim / tuzatish, not the edit form.
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("product_edit", args=[self.product.pk]))
        self.assertNotIn("initial_quantity", response.context["form"].fields)


class SaleFilterExportTests(BaseSetup):
    def setUp(self):
        self.debt_sale = make_sale(
            self.client1, self.sales1, self.product,
            is_debt=True, debt_deadline=timezone.localdate() + timedelta(days=10),
        )

    def test_filter_by_client(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse("sale_list"), {"client": self.client2.pk})
        for sale in response.context["page"].object_list:
            self.assertEqual(sale.client, self.client2)

    def test_debtors_count_is_distinct_clients(self):
        # A second debt sale for the same client must not double-count
        make_sale(
            self.client1, self.sales1, self.product,
            is_debt=True, debt_deadline=timezone.localdate() + timedelta(days=5),
        )
        self.client.force_login(self.manager)
        response = self.client.get(reverse("sale_list"))
        self.assertEqual(response.context["totals"]["debtors"], 1)

    def test_filter_by_status_debt(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_list"), {"status": "debt"})
        sales = list(response.context["page"].object_list)
        self.assertIn(self.debt_sale, sales)
        self.assertTrue(all(s.is_outstanding for s in sales))

    def test_export_returns_xlsx_scoped_and_filtered(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_export"), {"status": "debt"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("spreadsheetml", response["Content-Type"])
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn(".xlsx", response["Content-Disposition"])
        rows = read_xlsx(response)
        # header + exactly the one debt sale owned by sales1
        self.assertEqual(len(rows), 2)
        self.assertIn("Mijoz", rows[0])

    def test_sales_export_excludes_other_reps(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_export"))
        values = {str(v) for row in read_xlsx(response) for v in row}
        self.assertNotIn(self.client2.name, values)  # client2 belongs to sales2


class FilterChipTests(BaseSetup):
    def test_sales_chips_resolve_names_and_remove_urls(self):
        self.client.force_login(self.admin)
        url = reverse("sale_list")
        resp = self.client.get(url, {"client": self.client1.pk, "status": "debt"})
        chips = resp.context["active_filters"]
        labels = {c["label"]: c["value"] for c in chips}
        self.assertEqual(labels["Mijoz"], "Mijoz A")
        self.assertEqual(labels["To'lov"], "Qarz")
        # removing the client chip keeps status, drops client + page
        client_chip = next(c for c in chips if c["label"] == "Mijoz")
        self.assertIn("status=debt", client_chip["remove_url"])
        self.assertNotIn("client=", client_chip["remove_url"])


class DebtPageTests(BaseSetup):
    def setUp(self):
        today = timezone.localdate()
        # client1: two open debts (one overdue, one due soon) plus a paid sale
        self.overdue = make_sale(
            self.client1, self.sales1, self.product,
            is_debt=True, debt_deadline=today - timedelta(days=5),
        )
        self.soon = make_sale(
            self.client1, self.sales1, self.product,
            is_debt=True, debt_deadline=today + timedelta(days=3),
        )
        self.paid = make_sale(self.client1, self.sales1, self.product)

    def test_debtors_grouped_by_client(self):
        self.client.force_login(self.sales1)
        ctx = self.client.get(reverse("debt_list")).context
        debtors = ctx["debtors"]
        self.assertEqual(len(debtors), 1)  # only client1 owes money
        group = debtors[0]
        self.assertEqual(group["client"], self.client1)
        self.assertEqual(group["count"], 2)               # two open receipts
        self.assertEqual(group["overdue_count"], 1)       # one is overdue
        self.assertEqual(group["earliest"], timezone.localdate() - timedelta(days=5))
        self.assertEqual(group["remaining"], Decimal("480000"))  # 2 × 240000

    def test_paid_client_not_listed(self):
        # client2 only has a paid sale → should not appear as a debtor
        make_sale(self.client2, self.sales2, self.product)
        self.client.force_login(self.manager)
        ctx = self.client.get(reverse("debt_list")).context
        self.assertNotIn(self.client2, {g["client"] for g in ctx["debtors"]})

    def test_scoped_to_sales_rep(self):
        make_sale(
            self.client2, self.sales2, self.product,
            is_debt=True, debt_deadline=timezone.localdate() - timedelta(days=2),
        )
        self.client.force_login(self.sales1)
        ctx = self.client.get(reverse("debt_list")).context
        self.assertEqual({g["client"] for g in ctx["debtors"]}, {self.client1})

    def _advance(self, client, seller, amount):
        return Payment.objects.create(
            client=client, sale=None, amount=Decimal(amount),
            method=Payment.Method.CASH, kind=Payment.Kind.ADVANCE_IN,
            date=timezone.localdate(), created_by=seller,
        )

    def _advance_only_client(self, amount="150000", by=None):
        """A client of sales1 who owes nothing and holds a deposit."""
        client = Client.objects.create(name="Avansli mijoz", owner=self.sales1)
        self._advance(client, by or self.sales1, amount)
        return client

    def test_advance_holder_listed_even_without_debt(self):
        """The advance belongs on the qarz page: money taken for goods not yet given.
        This client owes nothing, so only their advance puts them on the page."""
        client = self._advance_only_client()
        self.client.force_login(self.sales1)
        ctx = self.client.get(reverse("debt_list")).context
        rows = {g["client"]: g for g in ctx["debtors"]}
        self.assertIn(client, rows)
        self.assertEqual(rows[client]["advance"], Decimal("150000"))
        self.assertEqual(rows[client]["remaining"], Decimal("0"))
        self.assertEqual(rows[client]["count"], 0)
        # …without being counted as a debtor
        self.assertEqual(ctx["total_debtors"], 1)
        self.assertEqual(ctx["total_advance"], Decimal("150000"))
        self.assertEqual(ctx["advance_clients"], 1)

    def test_debtor_row_carries_its_advance(self):
        self._advance(self.client1, self.sales1, "90000")
        self.client.force_login(self.sales1)
        ctx = self.client.get(reverse("debt_list")).context
        self.assertEqual(len(ctx["debtors"]), 1)
        self.assertEqual(ctx["debtors"][0]["advance"], Decimal("90000"))
        self.assertEqual(ctx["debtors"][0]["remaining"], Decimal("480000"))

    def test_advance_headline_matches_the_rows_shown(self):
        """Under the overdue filter an advance-only client has no row, so their money
        is not in the headline either."""
        client = self._advance_only_client()
        self.client.force_login(self.sales1)
        ctx = self.client.get(reverse("debt_list"), {"overdue": "1"}).context
        self.assertNotIn(client, {g["client"] for g in ctx["debtors"]})
        self.assertEqual(ctx["total_advance"], Decimal("0"))

    def test_advance_scoped_to_the_seller(self):
        """A seller sees their own till's advance; another rep's deposit is not theirs."""
        client = self._advance_only_client(by=self.sales2)
        self.client.force_login(self.sales1)
        ctx = self.client.get(reverse("debt_list")).context
        self.assertNotIn(client, {g["client"] for g in ctx["debtors"]})
        self.assertEqual(ctx["total_advance"], Decimal("0"))
        # …while an admin, who reads the client's total across every till, does see it
        self.client.force_login(self.admin)
        ctx = self.client.get(reverse("debt_list")).context
        rows = {g["client"]: g for g in ctx["debtors"]}
        self.assertEqual(rows[client]["advance"], Decimal("150000"))

    def _advance_row(self, client):
        self.client.force_login(self.sales1)
        ctx = self.client.get(reverse("debt_list"), {"tur": "avans"}).context
        return {g["client"]: g for g in ctx["debtors"]}[client]

    def test_advance_dated_from_the_oldest_unspent_deposit(self):
        """An advance has no deadline, so the page shows its age instead — counted
        from the money that has been lying there longest, not the latest top-up."""
        today = timezone.localdate()
        client = Client.objects.create(name="Avansli mijoz", owner=self.sales1)
        for days, amount in ((10, "50000"), (2, "30000")):
            payment = self._advance(client, self.sales1, amount)
            Payment.objects.filter(pk=payment.pk).update(date=today - timedelta(days=days))
        self.assertEqual(
            self._advance_row(client)["advance_since"], today - timedelta(days=10)
        )

    def test_advance_age_restarts_when_the_pool_empties(self):
        """Money taken back does not leave its date behind: what is held now came in
        with the new deposit."""
        today = timezone.localdate()
        client = Client.objects.create(name="Avansli mijoz", owner=self.sales1)
        old = self._advance(client, self.sales1, "50000")
        Payment.objects.filter(pk=old.pk).update(date=today - timedelta(days=10))
        handed_back = Payment.objects.create(
            client=client, sale=None, amount=Decimal("50000"),
            method=Payment.Method.CASH, kind=Payment.Kind.ADVANCE_OUT,
            date=today, created_by=self.sales1,
        )
        Payment.objects.filter(pk=handed_back.pk).update(date=today - timedelta(days=5))
        fresh = self._advance(client, self.sales1, "30000")
        Payment.objects.filter(pk=fresh.pk).update(date=today - timedelta(days=2))
        row = self._advance_row(client)
        self.assertEqual(row["advance"], Decimal("30000"))
        self.assertEqual(row["advance_since"], today - timedelta(days=2))

    def test_switch_narrows_to_advance_holders(self):
        """The Avans button leaves only the clients holding one — the advance rows sit
        at the bottom of the full list, so there has to be a way straight to them."""
        client = self._advance_only_client()
        self.client.force_login(self.sales1)
        ctx = self.client.get(reverse("debt_list"), {"tur": "avans"}).context
        self.assertEqual({g["client"] for g in ctx["debtors"]}, {client})
        counts = {s["label"]: s["count"] for s in ctx["segments"]}
        self.assertEqual(counts, {"Hammasi": 2, "Qarzdorlar": 1, "Avans": 1})
        self.assertEqual(
            [s["label"] for s in ctx["segments"] if s["active"]], ["Avans"]
        )

    def test_switch_narrows_to_debtors(self):
        self._advance_only_client()
        self.client.force_login(self.sales1)
        ctx = self.client.get(reverse("debt_list"), {"tur": "qarz"}).context
        self.assertEqual({g["client"] for g in ctx["debtors"]}, {self.client1})
        # …and the headline follows the rows on screen
        self.assertEqual(ctx["total_advance"], Decimal("0"))
        self.assertEqual(ctx["total_debt"], Decimal("480000"))

    def test_unknown_switch_value_falls_back_to_everything(self):
        self._advance_only_client()
        self.client.force_login(self.sales1)
        ctx = self.client.get(reverse("debt_list"), {"tur": "xato"}).context
        self.assertEqual(len(ctx["debtors"]), 2)
        self.assertEqual([s["label"] for s in ctx["segments"] if s["active"]], ["Hammasi"])

    def test_switch_survives_a_search(self):
        """The buttons carry the rest of the query, and the search box carries the
        chosen button back."""
        self._advance_only_client()
        self.client.force_login(self.sales1)
        ctx = self.client.get(reverse("debt_list"), {"tur": "avans", "q": "Avansli"}).context
        self.assertEqual(len(ctx["debtors"]), 1)
        for segment in ctx["segments"]:
            self.assertIn("q=Avansli", segment["url"])

    def test_client_debt_detail_lists_open_receipts(self):
        self.client.force_login(self.sales1)
        ctx = self.client.get(reverse("debt_client", args=[self.client1.pk])).context
        self.assertEqual(set(ctx["sales"]), {self.overdue, self.soon})
        self.assertNotIn(self.paid, ctx["sales"])
        self.assertEqual(ctx["total"], Decimal("480000"))

    def test_client_debt_detail_scoped(self):
        # sales1 cannot open another rep's client debt page
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("debt_client", args=[self.client2.pk]))
        self.assertEqual(response.status_code, 404)


class SaleDetailTests(BaseSetup):
    def test_detail_shows_sale_and_payments(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_detail", args=[self.sale1.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["sale"], self.sale1)

    def test_detail_scoped_to_owner(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_detail", args=[self.sale2.pk]))
        self.assertEqual(response.status_code, 404)


class PaymentTests(BaseSetup):
    def _debt_sale(self):
        # 10 kg × 24000 = 240000 total
        return make_sale(
            self.client1, self.sales1, self.product,
            is_debt=True, debt_deadline=timezone.localdate() + timedelta(days=5),
        )

    def test_new_sale_records_no_payment(self):
        self.client.force_login(self.sales1)
        data = sale_post(self.client1.pk, [one_item(self.product, weight="10")])
        self.client.post(reverse("sale_create"), data)
        sale = Sale.objects.latest("created_at")
        self.assertEqual(sale.payments.count(), 0)
        self.assertTrue(sale.is_outstanding)

    def test_mark_paid_settles_the_sale(self):
        # 10 kg × 24000 = 240000; one click records a full cash payment
        sale = self._debt_sale()
        self.client.force_login(self.sales1)
        self.client.post(reverse("sale_mark_paid", args=[sale.pk]))
        sale.refresh_from_db()
        self.assertTrue(sale.is_paid)
        self.assertEqual(sale.paid_amount, Decimal("240000"))
        payment = sale.payments.get()
        self.assertEqual(payment.amount, Decimal("240000"))
        self.assertEqual(payment.method, "cash")

    def test_partial_debt_payment_keeps_debt_open(self):
        sale = self._debt_sale()
        self.client.force_login(self.sales1)
        self.client.post(reverse("sale_pay", args=[sale.pk]), {"amount": "100000", "method": "cash"})
        sale.refresh_from_db()
        self.assertTrue(sale.is_outstanding)  # still owed
        self.assertEqual(sale.debt_remaining, Decimal("140000"))

    def test_full_debt_payment_closes_debt(self):
        sale = self._debt_sale()
        self.client.force_login(self.sales1)
        self.client.post(reverse("sale_pay", args=[sale.pk]), {"amount": "240000", "method": "card"})
        sale.refresh_from_db()
        self.assertTrue(sale.is_paid)
        self.assertEqual(sale.payments.get().kind, "debt")

    def test_transfer_payment_records_commission_from_percent(self):
        sale = self._debt_sale()  # 240000 debt
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {
                "amount": "200000",
                "method": "transfer",
                "commission_percent": "1.5",
                "note": "Bank o'tkazma",
            },
        )
        sale.refresh_from_db()
        payment = sale.payments.get()
        self.assertEqual(payment.method, "transfer")
        self.assertEqual(payment.commission_percent, Decimal("1.5"))
        self.assertEqual(payment.commission, Decimal("3000.00"))  # 200000 × 1.5%
        self.assertEqual(payment.net_amount, Decimal("197000.00"))  # what hits the till
        self.assertEqual(payment.note, "Bank o'tkazma")
        # The client is credited the full transfer; the seller carries the bank fee
        self.assertEqual(sale.debt_remaining, Decimal("40000"))  # 240000 − 200000

    def test_fee_on_client_credits_only_the_net(self):
        # The old arrangement, now a per-payment choice: the client is credited what
        # survived the bank, so the fee stays on their balance.
        sale = self._debt_sale()  # 240000
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {"amount": "200000", "method": "transfer", "commission_percent": "1.5",
             "commission_payer": "client"},
        )
        sale.refresh_from_db()
        payment = sale.payments.get()
        self.assertEqual(payment.commission_payer, "client")
        self.assertEqual(payment.commission, Decimal("3000.00"))
        self.assertEqual(payment.credited_amount, Decimal("197000.00"))
        self.assertEqual(payment.net_amount, Decimal("197000.00"))  # till unchanged
        self.assertEqual(sale.debt_remaining, Decimal("43000"))     # 240000 − 197000

    def test_the_two_modes_differ_only_on_the_debt_side(self):
        seller_sale = self._debt_sale()
        client_sale = self._debt_sale()
        self.client.force_login(self.sales1)
        for sale, payer in ((seller_sale, "seller"), (client_sale, "client")):
            self.client.post(
                reverse("sale_pay", args=[sale.pk]),
                {"amount": "100000", "method": "transfer", "commission_percent": "4",
                 "commission_payer": payer},
            )
        a, b = seller_sale.payments.get(), client_sale.payments.get()
        # Same money left the client and the same money reached the till...
        self.assertEqual(a.amount, b.amount)
        self.assertEqual(a.net_amount, b.net_amount)
        self.assertEqual(a.commission, b.commission)
        # ...only the debt cleared differs, by exactly the fee.
        self.assertEqual(a.credited_amount - b.credited_amount, a.commission)

    def test_payer_choice_is_ignored_without_a_fee(self):
        sale = self._debt_sale()
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {"amount": "100000", "method": "cash", "commission_payer": "client"},
        )
        payment = sale.payments.get()
        self.assertEqual(payment.commission_payer, "seller")  # collapses to default
        self.assertEqual(payment.credited_amount, Decimal("100000"))

    def test_both_modes_realize_the_same_profit_until_the_fee_is_collected(self):
        """Profit is recognised as money is collected, so right after a 240 000
        transfer at 4% both modes stand at 50 400 — the till holds 230 400 either way.
        They part company later: with the fee on the client, 9 600 is still owed and
        collecting it lifts the profit to 60 000; with it on the seller there is
        nothing left to collect and 50 400 is final."""
        today = timezone.localdate()
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True, date=today)
        self.client.force_login(self.sales1)

        def pay(payer, amount="240000", method="transfer", pct="4"):
            self.client.post(
                reverse("sale_pay", args=[sale.pk]),
                {"amount": amount, "method": method, "commission_percent": pct,
                 "commission_payer": payer},
            )

        # sales1 already has a paid sale from setUpTestData, so measure the delta this
        # unpaid one adds rather than the seller's whole figure.
        base = _realized_profit_by_seller(today, today, self.sales1)[self.sales1.pk]

        def earned():
            now = _realized_profit_by_seller(today, today, self.sales1)[self.sales1.pk]
            return now - base

        pay("seller")
        self.assertEqual(earned(), Decimal("50400"))    # 60 000 earned − 9 600 fee
        sale.refresh_from_db()
        self.assertEqual(sale.debt_remaining, Decimal("0"))

        Payment.objects.filter(sale=sale).delete()
        pay("client")
        self.assertEqual(earned(), Decimal("50400"))    # same cash, same profit
        sale.refresh_from_db()
        self.assertEqual(sale.debt_remaining, Decimal("9600"))  # the fee is still owed

        pay("seller", amount="9600", method="cash", pct="0")    # client settles it
        self.assertEqual(earned(), Decimal("60000"))    # only now do they part ways

    def test_lump_payment_with_client_borne_fee_settles_exactly(self):
        # FIFO across two receipts: the net is what gets spread, and each recorded
        # payment is grossed back up so its fee stays at the agreed percent.
        today = timezone.localdate()
        older = make_sale(
            self.client1, self.sales1, self.product, is_debt=True,
            date=today - timedelta(days=3), weight="1", price="96000",
        )  # 96 000
        newer = make_sale(
            self.client1, self.sales1, self.product, is_debt=True, date=today,
            weight="1", price="96000",
        )
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("client_debt_pay", args=[self.client1.pk]),
            {"amount": "100000", "method": "transfer", "commission_percent": "4",
             "commission_payer": "client"},
        )
        older.refresh_from_db()
        newer.refresh_from_db()
        # 100 000 sent, 4 000 to the bank, 96 000 credited — the older receipt closes.
        self.assertEqual(older.debt_remaining, Decimal("0"))
        self.assertEqual(newer.debt_remaining, Decimal("96000"))
        payment = older.payments.get()
        self.assertEqual(payment.amount, Decimal("100000.00"))
        self.assertEqual(payment.commission, Decimal("4000.00"))

    def test_commission_ignored_for_non_transfer(self):
        sale = self._debt_sale()
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {"amount": "100000", "method": "cash", "commission_percent": "5"},
        )
        payment = sale.payments.get()
        self.assertEqual(payment.commission, Decimal("0"))
        self.assertEqual(payment.commission_percent, Decimal("0"))

    def test_transfer_of_exact_balance_settles_debt(self):
        # Transferring exactly what is owed clears it: the 4% fee (9600) is withheld
        # from the seller's till, not from the client's credit.
        sale = self._debt_sale()  # 240000
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {"amount": "240000", "method": "transfer", "commission_percent": "4"},
        )
        sale.refresh_from_db()
        self.assertTrue(sale.is_paid)
        payment = sale.payments.get()
        self.assertEqual(payment.amount, Decimal("240000.00"))
        self.assertEqual(payment.commission, Decimal("9600.00"))
        self.assertEqual(payment.net_amount, Decimal("230400.00"))  # till gets less
        self.assertEqual(sale.debt_remaining, Decimal("0"))

    def test_client_debt_pay_transfer_credits_gross(self):
        # 200000 transfer at 5% → 10000 fee off the seller, full 200000 off the debt.
        sale = self._debt_sale()  # 240000
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("client_debt_pay", args=[self.client1.pk]),
            {"amount": "200000", "method": "transfer", "commission_percent": "5"},
        )
        sale.refresh_from_db()
        payment = sale.payments.get()
        self.assertEqual(payment.amount, Decimal("200000.00"))
        self.assertEqual(payment.commission, Decimal("10000.00"))
        self.assertEqual(payment.net_amount, Decimal("190000.00"))
        self.assertEqual(sale.debt_remaining, Decimal("40000"))  # 240000 − 200000

    def test_client_debt_pay_distributes_fifo(self):
        today = timezone.localdate()
        older = make_sale(
            self.client1, self.sales1, self.product, is_debt=True, date=today - timedelta(days=10)
        )
        newer = make_sale(
            self.client1, self.sales1, self.product, is_debt=True, date=today - timedelta(days=2)
        )
        self.client.force_login(self.sales1)
        # 300000 clears the older 240000 debt in full, then 60000 of the newer
        self.client.post(
            reverse("client_debt_pay", args=[self.client1.pk]),
            {"amount": "300000", "method": "cash"},
        )
        older.refresh_from_db()
        newer.refresh_from_db()
        self.assertTrue(older.is_paid)  # oldest debt cleared first (FIFO)
        self.assertEqual(older.paid_amount, Decimal("240000"))
        self.assertEqual(newer.debt_remaining, Decimal("180000"))  # partially paid
        self.assertEqual(older.payments.filter(kind="debt").count(), 1)
        self.assertEqual(newer.payments.filter(kind="debt").count(), 1)

    def test_client_debt_pay_surplus_becomes_advance(self):
        """Overpaying a FIFO run settles every receipt; the rest is the client's
        advance, not an error and not money quietly dropped."""
        sale = self._debt_sale()  # 240000
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("client_debt_pay", args=[self.client1.pk]),
            {"amount": "300000", "method": "cash"},
        )
        sale.refresh_from_db()
        self.assertFalse(sale.is_outstanding)
        self.assertEqual(
            client_advance_balance(self.client1, self.sales1), Decimal("60000")
        )

    def test_payment_over_remaining_becomes_advance(self):
        sale = self._debt_sale()
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]), {"amount": "300000", "method": "cash"}
        )
        sale.refresh_from_db()
        self.assertFalse(sale.is_outstanding)
        self.assertEqual(
            client_advance_balance(self.client1, self.sales1), Decimal("60000")
        )

class SaleIntegrityTests(BaseSetup):
    def _paid_sale(self):
        # make_sale with is_debt=False books a full cash payment (240000)
        return make_sale(self.client1, self.sales1, self.product)

    def _edit_post(self, sale, weight):
        item = sale.items.get()
        return {
            "date": sale.date.isoformat(),
            "client": self.client1.pk,
            "debt_days": str((sale.debt_deadline - sale.date).days),
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "1",
            "items-MIN_NUM_FORMS": "1",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-id": item.pk,
            "items-0-product": self.product.pk,
            "items-0-dimension": "kg",
            "items-0-weight": weight,
            "items-0-price": "24000",
            "items-0-cost_price": "18000",
        }

    def test_deleting_a_paid_sale_reverses_its_payments(self):
        # Deleting a sale now cascades its payments away too, so the till no longer
        # counts money for a receipt that no longer exists.
        sale = self._paid_sale()
        payment_ids = list(sale.payments.values_list("pk", flat=True))
        self.assertTrue(payment_ids)  # it really was paid
        self.client.force_login(self.admin)
        self.client.post(reverse("sale_delete", args=[sale.pk]))
        self.assertFalse(Sale.objects.filter(pk=sale.pk).exists())
        self.assertFalse(Payment.objects.filter(pk__in=payment_ids).exists())

    def test_deleting_a_sale_reverses_its_returns(self):
        # A sale that had a return (and its cash refund) deletes cleanly — the return
        # and the refund payment go with it.
        sale = self._paid_sale()
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_return", args=[sale.pk]),
            {"sale_item": sale.items.first().pk, "weight": "4",
             "restock": "on", "settlement": "refund"},
        )
        self.assertEqual(Return.objects.filter(sale=sale).count(), 1)
        self.client.force_login(self.admin)
        self.client.post(reverse("sale_delete", args=[sale.pk]))
        self.assertFalse(Sale.objects.filter(pk=sale.pk).exists())
        self.assertEqual(Return.objects.filter(sale=sale).count(), 0)
        self.assertFalse(
            Payment.objects.filter(sale=sale, kind=Payment.Kind.REFUND_OUT).exists()
        )

    def test_can_delete_sale_without_payments(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        self.client.force_login(self.admin)
        self.client.post(reverse("sale_delete", args=[sale.pk]))
        self.assertFalse(Sale.objects.filter(pk=sale.pk).exists())

    def test_edit_cannot_drop_total_below_paid(self):
        sale = self._paid_sale()  # 240000 paid in full
        self.client.force_login(self.admin)
        # 5 kg × 24000 = 120000, below the 240000 already paid — must be rejected
        response = self.client.post(
            reverse("sale_edit", args=[sale.pk]), self._edit_post(sale, "5")
        )
        self.assertEqual(response.status_code, 200)  # re-rendered with error
        self.assertEqual(sale.items.get().weight, Decimal("10"))  # unchanged

    def test_edit_allowed_when_total_stays_at_or_above_paid(self):
        sale = self._paid_sale()
        self.client.force_login(self.admin)
        # 12 kg × 24000 = 288000, above the 240000 paid — allowed
        self.client.post(reverse("sale_edit", args=[sale.pk]), self._edit_post(sale, "12"))
        self.assertEqual(sale.items.get().weight, Decimal("12"))

    def test_sale_rejects_zero_weight(self):
        self.client.force_login(self.sales1)
        before = Sale.objects.count()
        data = sale_post(self.client1.pk, [one_item(self.product, weight="0")])
        self.client.post(reverse("sale_create"), data)
        self.assertEqual(Sale.objects.count(), before)

    def test_sale_rejects_zero_price(self):
        self.client.force_login(self.sales1)
        before = Sale.objects.count()
        data = sale_post(self.client1.pk, [one_item(self.product, weight="5", price="0")])
        self.client.post(reverse("sale_create"), data)
        self.assertEqual(Sale.objects.count(), before)


class PaymentVoidTests(BaseSetup):
    def test_manager_can_void_payment_and_restore_debt(self):
        sale = make_sale(self.client1, self.sales1, self.product)  # paid 240000
        payment = sale.payments.get()
        self.client.force_login(self.manager)
        self.client.post(reverse("payment_delete", args=[payment.pk]))
        sale.refresh_from_db()
        self.assertFalse(Payment.objects.filter(pk=payment.pk).exists())
        self.assertTrue(sale.is_outstanding)
        self.assertEqual(sale.debt_remaining, Decimal("240000"))

    def test_sales_can_void_own_payment(self):
        # A seller manages their own money actions: they may void a payment they
        # recorded themselves (the debt is restored automatically).
        sale = make_sale(self.client1, self.sales1, self.product)
        payment = sale.payments.get()  # created_by == sales1
        self.client.force_login(self.sales1)
        response = self.client.post(reverse("payment_delete", args=[payment.pk]))
        self.assertIn(response.status_code, (200, 302))
        self.assertFalse(Payment.objects.filter(pk=payment.pk).exists())

    def test_sales_cannot_void_others_payment(self):
        # Owner scoping still holds — another seller's payment is out of reach (404).
        sale = make_sale(self.client2, self.sales2, self.product)
        payment = sale.payments.get()  # created_by == sales2
        self.client.force_login(self.sales1)
        response = self.client.post(reverse("payment_delete", args=[payment.pk]))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(Payment.objects.filter(pk=payment.pk).exists())

    def test_void_frees_sale_for_deletion(self):
        # Voiding a payment first, then deleting the sale, still leaves nothing behind.
        sale = make_sale(self.client1, self.sales1, self.product)
        payment = sale.payments.get()
        self.client.force_login(self.admin)
        self.client.post(reverse("payment_delete", args=[payment.pk]))
        self.client.post(reverse("sale_delete", args=[sale.pk]))
        self.assertFalse(Sale.objects.filter(pk=sale.pk).exists())


class DebtFilterTests(BaseSetup):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # one overdue debt for client1/sales1, one current debt for client2/sales2
        cls.overdue = make_sale(
            cls.client1, cls.sales1, cls.product, is_debt=True,
            debt_deadline=timezone.localdate() - timedelta(days=3),
        )
        cls.current = make_sale(
            cls.client2, cls.sales2, cls.product, is_debt=True,
            debt_deadline=timezone.localdate() + timedelta(days=10),
        )

    def _debtors(self, **params):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("debt_list"), params)
        return {g["client"].pk for g in resp.context["debtors"]}

    def test_filter_by_client(self):
        self.assertEqual(self._debtors(client=self.client1.pk), {self.client1.pk})

    def test_filter_by_rep(self):
        self.assertEqual(self._debtors(rep=self.sales2.pk), {self.client2.pk})

    def test_overdue_only(self):
        self.assertEqual(self._debtors(overdue="1"), {self.client1.pk})


class QuickAddClientTests(BaseSetup):
    def test_creates_client_owned_by_current_user(self):
        self.client.force_login(self.sales1)
        response = self.client.post(
            reverse("client_quick_create"), {"name": "Tez Mijoz", "phone": "+998900000000"}
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["text"], "Tez Mijoz")
        self.assertEqual(Client.objects.get(pk=data["id"]).owner, self.sales1)

    def test_requires_name(self):
        self.client.force_login(self.sales1)
        response = self.client.post(reverse("client_quick_create"), {"name": "  "})
        self.assertEqual(response.status_code, 400)

    def test_get_not_allowed(self):
        self.client.force_login(self.sales1)
        self.assertEqual(self.client.get(reverse("client_quick_create")).status_code, 405)


class ClientDuplicateTests(BaseSetup):
    # BaseSetup: client1 "Mijoz A" (owner sales1), client2 "Mijoz B" (owner sales2)

    def test_create_blocks_same_name(self):
        self.client.force_login(self.sales1)
        self.client.post(reverse("client_create"), {"name": "Mijoz A"})
        self.assertEqual(Client.objects.filter(name="Mijoz A").count(), 1)

    def test_create_allows_same_name_with_override(self):
        self.client.force_login(self.sales1)
        self.client.post(reverse("client_create"), {"name": "Mijoz A", "allow_duplicate": "on"})
        self.assertEqual(Client.objects.filter(name="Mijoz A").count(), 2)

    def test_sales_duplicate_scoped_to_own_clients(self):
        # "Mijoz B" belongs to sales2; sales1 doesn't see it, so no clash
        self.client.force_login(self.sales1)
        self.client.post(reverse("client_create"), {"name": "Mijoz B"})
        self.assertEqual(Client.objects.filter(name="Mijoz B").count(), 2)

    def test_manager_duplicate_checks_all_clients(self):
        self.client.force_login(self.manager)
        # Managers pick the responsible employee (required for them on the form).
        self.client.post(
            reverse("client_create"), {"name": "Mijoz A", "owner": self.manager.pk}
        )
        self.assertEqual(Client.objects.filter(name="Mijoz A").count(), 1)  # blocked

    def test_quick_create_reports_duplicate(self):
        self.client.force_login(self.sales1)
        response = self.client.post(reverse("client_quick_create"), {"name": "Mijoz A"})
        self.assertEqual(response.status_code, 409)
        data = response.json()
        self.assertTrue(data["duplicate"])
        self.assertEqual(data["existing"]["id"], self.client1.pk)

    def test_quick_create_override_creates_duplicate(self):
        self.client.force_login(self.sales1)
        response = self.client.post(
            reverse("client_quick_create"), {"name": "Mijoz A", "allow_duplicate": "1"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Client.objects.filter(name="Mijoz A").count(), 2)


class ClientSearchTests(BaseSetup):
    def test_search_matches_location(self):
        Client.objects.create(name="Dala Mijoz", address="Sergeli tumani, 5-uy", owner=self.sales1)
        Client.objects.create(name="Chekka Mijoz", address="Chilonzor", owner=self.sales1)
        self.client.force_login(self.admin)  # admin sees every client
        resp = self.client.get(reverse("client_list"), {"q": "sergeli"})
        names = [c.name for c in resp.context["page"].object_list]
        self.assertIn("Dala Mijoz", names)
        self.assertNotIn("Chekka Mijoz", names)


class ClientRepresentativeTests(BaseSetup):
    def test_admin_assigns_representative(self):
        self.client.force_login(self.admin)
        self.client.post(
            reverse("client_create"), {"name": "Vakil Mijoz", "owner": self.sales2.pk}
        )
        self.assertEqual(Client.objects.get(name="Vakil Mijoz").owner, self.sales2)

    def test_seller_client_owned_by_self(self):
        # Sellers don't see the representative field; their client stays theirs.
        self.client.force_login(self.sales1)
        self.client.post(reverse("client_create"), {"name": "O'z Mijozim"})
        self.assertEqual(Client.objects.get(name="O'z Mijozim").owner, self.sales1)


class ListExportTests(BaseSetup):
    """Excel downloads on the Mijozlar and Qarzlar lists — same rows as the page,
    same seller scoping, and the current search/filter carried along."""

    def setUp(self):
        self.debt_sale = make_sale(
            self.client1, self.sales1, self.product, is_debt=True,
            debt_deadline=timezone.localdate() + timedelta(days=10),
        )

    def test_client_export_lists_clients_with_debt(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("client_export"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], XLSX_CONTENT_TYPE)
        rows = read_xlsx(response)
        self.assertIn("Qarz (so'm)", rows[0])
        by_name = {r[0]: r for r in rows[1:]}
        self.assertEqual(by_name[self.client1.name][6], 240000.0)  # open debt

    def test_client_export_follows_the_search_box(self):
        Client.objects.create(name="Qidiruvsiz Mijoz", owner=self.sales1)
        self.client.force_login(self.admin)
        rows = read_xlsx(self.client.get(reverse("client_export"), {"q": "Mijoz A"}))
        names = [r[0] for r in rows[1:]]
        self.assertEqual(names, [self.client1.name])

    def test_client_export_scoped_to_seller(self):
        self.client.force_login(self.sales1)
        names = [r[0] for r in read_xlsx(self.client.get(reverse("client_export")))[1:]]
        self.assertIn(self.client1.name, names)
        self.assertNotIn(self.client2.name, names)

    def test_debt_export_matches_the_page(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("debt_export"))
        self.assertEqual(response.status_code, 200)
        rows = read_xlsx(response)
        header = list(rows[0])
        self.assertIn("Qarz qoldig'i", header)
        self.assertEqual(len(rows), 2)  # header + the one debtor
        self.assertEqual(rows[1][0], self.client1.name)
        self.assertEqual(rows[1][3], 1)  # ochiq cheklar
        self.assertEqual(rows[1][header.index("Qarz qoldig'i")], 240000.0)

    def test_debt_export_honours_the_overdue_filter(self):
        self.client.force_login(self.admin)
        rows = read_xlsx(self.client.get(reverse("debt_export"), {"overdue": "1"}))
        self.assertEqual(len(rows), 1)  # deadline is in the future — nothing overdue

    def test_debt_export_honours_the_amount_range(self):
        # The one debtor owes 240 000 — in "200 000 – 300 000", out of "250 000 dan".
        self.client.force_login(self.admin)
        inside = read_xlsx(self.client.get(
            reverse("debt_export"), {"summa_dan": "200 000", "summa_gacha": "300000"}
        ))
        self.assertEqual([r[0] for r in inside[1:]], [self.client1.name])
        above = read_xlsx(self.client.get(reverse("debt_export"), {"summa_dan": "250000"}))
        self.assertEqual(len(above), 1)
        below = read_xlsx(self.client.get(reverse("debt_export"), {"summa_gacha": "100000"}))
        self.assertEqual(len(below), 1)

    def test_debt_list_amount_range_ignores_garbage_and_shows_chips(self):
        self.client.force_login(self.admin)
        ctx = self.client.get(reverse("debt_list"), {"summa_dan": "abc"}).context
        self.assertEqual(len(ctx["debtors"]), 1)  # an unreadable bound is ignored
        ctx = self.client.get(
            reverse("debt_list"), {"summa_dan": "200000", "summa_gacha": "300000"}
        ).context
        self.assertEqual(len(ctx["debtors"]), 1)
        self.assertEqual(
            [c["value"] for c in ctx["active_filters"]], ["200 000 so'm", "300 000 so'm"]
        )

    def test_debt_export_counts_how_many_days_late(self):
        # Off the soonest deadline, so the figure is the age of the oldest unpaid
        # receipt — what a collector is actually chasing.
        self.debt_sale.debt_deadline = timezone.localdate() - timedelta(days=12)
        self.debt_sale.save(update_fields=["debt_deadline"])
        self.client.force_login(self.admin)
        rows = read_xlsx(self.client.get(reverse("debt_export")))
        header = list(rows[0])
        self.assertEqual(rows[1][header.index("Kechikkan kun")], 12)
        self.assertEqual(rows[1][header.index("Holat")], "Muddati o'tgan")

    def test_debt_export_leaves_the_day_count_empty_when_nothing_is_late(self):
        # BaseSetup's deadline is a week out; a blank sorts out of the way in Excel.
        self.client.force_login(self.admin)
        rows = read_xlsx(self.client.get(reverse("debt_export")))
        header = list(rows[0])
        self.assertIn(rows[1][header.index("Kechikkan kun")], ("", None))
        self.assertEqual(rows[1][header.index("Holat")], "Muddatida")

    def test_debt_client_export_lists_open_receipts(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("debt_client_export", args=[self.client1.pk])
        )
        self.assertEqual(response.status_code, 200)
        rows = read_xlsx(response)
        header = list(rows[0])
        self.assertIn("Qoldiq", header)
        self.assertEqual(len(rows), 2)  # header + the single open receipt
        self.assertEqual(rows[1][header.index("Qoldiq")], 240000.0)
        self.assertEqual(rows[1][header.index("Holat")], "Muddatida")
        self.assertIn(rows[1][header.index("Kechikkan kun")], ("", None))

    def test_debt_client_export_counts_how_many_days_late(self):
        self.debt_sale.debt_deadline = timezone.localdate() - timedelta(days=9)
        self.debt_sale.save(update_fields=["debt_deadline"])
        self.client.force_login(self.admin)
        rows = read_xlsx(
            self.client.get(reverse("debt_client_export", args=[self.client1.pk]))
        )
        header = list(rows[0])
        self.assertEqual(rows[1][header.index("Kechikkan kun")], 9)
        self.assertEqual(rows[1][header.index("Holat")], "Muddati o'tgan")

    def test_debt_client_export_scoped_to_seller(self):
        self.client.force_login(self.sales1)
        response = self.client.get(
            reverse("debt_client_export", args=[self.client2.pk])
        )
        self.assertEqual(response.status_code, 404)  # sales2's client


class KassaExportChoiceTests(BaseSetup):
    """The kassa's single Excel button asks which ledger to download."""

    def test_chooser_offers_all_three_downloads(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("kassa_export"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn(reverse("kassa_export_all"), body)
        self.assertIn(reverse("kassa_income_export"), body)
        self.assertIn(reverse("kassa_outflow_export"), body)

    def test_chooser_keeps_the_current_filters(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("kassa_export"), {"dan": "2026-01-01", "gacha": "2026-01-31"}
        )
        self.assertIn("dan=2026-01-01", response.content.decode())

    def test_chooser_offers_period_presets(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("kassa_export"))
        labels = [p["label"] for p in response.context["presets"]]
        self.assertEqual(labels, ["Bugun", "Kecha", "7 kun", "Shu oy", "Hammasi"])
        # The window the dialog opened on is the one marked active.
        active = [p["label"] for p in response.context["presets"] if p["active"]]
        self.assertEqual(active, ["Bugun"])

    def test_hammasi_preset_reaches_the_oldest_record(self):
        old = timezone.localdate() - timedelta(days=400)
        Expense.objects.create(
            date=old, amount=Decimal("5000"), category="Ijara",
            method=Payment.Method.CASH, created_by=self.admin,
        )
        self.client.force_login(self.admin)
        presets = {
            p["label"]: p["url"]
            for p in self.client.get(reverse("kassa_export")).context["presets"]
        }
        self.assertIn(f"dan={old.isoformat()}", presets["Hammasi"])

    def test_dialog_window_does_not_disturb_the_other_filters(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("kassa_export"), {"method": "cash", "dan": "2026-03-05"}
        )
        # The period is re-chosen inside the dialog; usul/xodim ride along.
        for preset in response.context["presets"]:
            self.assertIn("method=cash", preset["url"])
        self.assertIn("method=cash", response.context["range_url"])
        self.assertNotIn("dan=", response.context["range_url"])

    def test_presets_download_the_period_they_name(self):
        # A payment dated yesterday is outside "Bugun" but inside "Kecha".
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        yesterday = timezone.localdate() - timedelta(days=1)
        Payment.objects.create(
            sale=sale, amount=Decimal("50000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=yesterday, created_by=self.sales1,
        )
        self.client.force_login(self.admin)
        today_rows = read_xlsx(self.client.get(reverse("kassa_income_export")))
        self.assertNotIn(50000.0, {v for row in today_rows for v in row})
        kecha = self.client.get(
            reverse("kassa_income_export"),
            {"dan": yesterday.isoformat(), "gacha": yesterday.isoformat()},
        )
        self.assertIn(50000.0, {v for row in read_xlsx(kecha) for v in row})

    def test_export_all_has_a_tab_per_ledger(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("kassa_export_all"))
        self.assertEqual(response.status_code, 200)
        book = load_workbook(BytesIO(response.content))
        self.assertEqual(book.sheetnames, ["Kirimlar", "Chiqimlar"])
        # The kirim tab holds today's sale payment; both tabs carry their headers.
        self.assertEqual(book["Kirimlar"]["A1"].value, "Sana")
        self.assertEqual(book["Chiqimlar"]["B1"].value, "Turi")
        names = {row[1] for row in book["Kirimlar"].iter_rows(min_row=2, values_only=True)}
        self.assertIn(self.client1.name, names)


class ClientHistoryTests(BaseSetup):
    """The per-client account history: one timeline of sales, payments and returns
    with a running debt balance, plus its Excel export."""

    def setUp(self):
        # A fresh debtor client so the BaseSetup sales don't blur the balances.
        self.client_h = Client.objects.create(name="Tarix Mijoz", owner=self.sales1)
        self.sale = make_sale(
            self.client_h, self.sales1, self.product, weight="10", price="24000",
            is_debt=True,
        )  # 240 000 qarz

    def _events(self, user=None):
        self.client.force_login(user or self.sales1)
        response = self.client.get(reverse("client_history", args=[self.client_h.pk]))
        self.assertEqual(response.status_code, 200)
        return response

    def test_sale_and_payment_produce_running_balance(self):
        Payment.objects.create(
            sale=self.sale, amount=Decimal("100000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=self.sale.date, created_by=self.sales1,
        )
        events = self._events().context["events"]
        self.assertEqual([e["label"] for e in events], ["Sotuv", "Qarz to'lovi"])
        self.assertEqual(events[0]["balance"], Decimal("240000"))
        self.assertEqual(events[-1]["balance"], Decimal("140000"))

    def test_final_balance_matches_sale_debt(self):
        # The timeline must land on exactly what the debt views report.
        Payment.objects.create(
            sale=self.sale, amount=Decimal("40000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=self.sale.date, created_by=self.sales1,
        )
        Return.objects.create(
            sale=self.sale, sale_item=self.sale.items.get(), weight=Decimal("1"),
            date=self.sale.date, created_by=self.sales1,
        )  # 1 kg × 24 000 qaytdi
        totals = self._events().context["totals"]
        self.assertEqual(totals["debt"], Sale.objects.get(pk=self.sale.pk).debt_remaining)
        self.assertEqual(totals["returned"], Decimal("24000"))

    def test_transfer_commission_credits_the_gross(self):
        # The bank's 5000 comes off the seller, so the client's history shows the full
        # 100000 they transferred and their balance falls by that much.
        Payment.objects.create(
            sale=self.sale, amount=Decimal("100000"), commission=Decimal("5000"),
            method=Payment.Method.TRANSFER, kind=Payment.Kind.DEBT,
            date=self.sale.date, created_by=self.sales1,
        )
        events = self._events().context["events"]
        self.assertEqual(events[-1]["amount"], Decimal("100000"))
        self.assertEqual(events[-1]["balance"], Decimal("140000"))

    def test_advance_deposit_shows_but_leaves_debt_alone(self):
        Payment.objects.create(
            client=self.client_h, amount=Decimal("50000"), method=Payment.Method.CASH,
            kind=Payment.Kind.ADVANCE_IN, date=self.sale.date, created_by=self.sales1,
        )
        context = self._events().context
        advance = [e for e in context["events"] if e["label"] == "Avans olindi"]
        self.assertEqual(len(advance), 1)
        self.assertEqual(advance[0]["delta"], Decimal("0"))
        self.assertEqual(context["totals"]["debt"], Decimal("240000"))
        self.assertEqual(context["totals"]["advance"], Decimal("50000"))

    def test_seller_cannot_open_another_sellers_client(self):
        self.client.force_login(self.sales2)
        response = self.client.get(reverse("client_history", args=[self.client_h.pk]))
        self.assertEqual(response.status_code, 404)

    def test_export_returns_xlsx_rows(self):
        self.client.force_login(self.sales1)
        response = self.client.get(
            reverse("client_history_export", args=[self.client_h.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], XLSX_CONTENT_TYPE)
        self.assertIn("attachment", response["Content-Disposition"])
        rows = read_xlsx(response)
        header = list(rows[0])
        self.assertIn("Qarz qoldig'i", header)
        self.assertEqual(len(rows), 2)  # header + the one sale
        self.assertEqual(rows[1][1], "Sotuv")
        self.assertEqual(rows[1][header.index("Qarz qoldig'i")], 240000)

    def test_export_counts_how_many_days_an_unpaid_receipt_is_late(self):
        self.sale.debt_deadline = timezone.localdate() - timedelta(days=15)
        self.sale.save(update_fields=["debt_deadline"])
        self.client.force_login(self.sales1)
        rows = read_xlsx(self.client.get(
            reverse("client_history_export", args=[self.client_h.pk])
        ))
        header = list(rows[0])
        self.assertEqual(rows[1][header.index("Kechikkan kun")], 15)

    def test_export_leaves_the_day_count_off_a_settled_receipt(self):
        # Paid in full and long past its deadline — a settled receipt is not late.
        self.sale.debt_deadline = timezone.localdate() - timedelta(days=15)
        self.sale.save(update_fields=["debt_deadline"])
        Payment.objects.create(
            sale=self.sale, amount=Decimal("240000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=self.sale.date, created_by=self.sales1,
        )
        self.client.force_login(self.sales1)
        rows = read_xlsx(self.client.get(
            reverse("client_history_export", args=[self.client_h.pk])
        ))
        header = list(rows[0])
        col = header.index("Kechikkan kun")
        # Neither the sale row nor the payment row carries a figure.
        for row in rows[1:]:
            self.assertIn(row[col], ("", None))


class AuditLogTests(BaseSetup):
    def test_sale_create_is_logged(self):
        self.client.force_login(self.sales1)
        data = sale_post(self.client1.pk, [one_item(self.product, weight="5")])
        self.client.post(reverse("sale_create"), data)
        log = AuditLog.objects.filter(action="create", target_type="Sotuv").latest("created_at")
        self.assertEqual(log.user, self.sales1)

    def test_payment_is_logged(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]), {"amount": "100000", "method": "cash"}
        )
        self.assertTrue(
            AuditLog.objects.filter(action="payment", target_id=sale.pk).exists()
        )

    def test_void_is_logged(self):
        sale = make_sale(self.client1, self.sales1, self.product)  # paid
        payment = sale.payments.get()
        self.client.force_login(self.manager)
        self.client.post(reverse("payment_delete", args=[payment.pk]))
        self.assertTrue(AuditLog.objects.filter(action="void", target_id=sale.pk).exists())

    def test_payment_line_carries_the_payments_own_date(self):
        # Typed in today for money that came in last week: the line's own timestamp
        # says when it was written, so the day the money counts for has to be spelled out.
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        paid_on = timezone.localdate() - timedelta(days=7)
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {"amount": "100000", "method": "cash", "date": paid_on.isoformat()},
        )
        log = AuditLog.objects.get(action="payment", target_id=sale.pk)
        self.assertIn(f"sanasi: {paid_on:%d.%m.%Y}", log.summary)

    def test_void_line_keeps_the_date_of_the_payment_it_removed(self):
        # The payment row is gone after a void — the line is the only place left that
        # can say which day's kirim just shrank.
        paid_on = timezone.localdate() - timedelta(days=7)
        sale = make_sale(self.client1, self.sales1, self.product, date=paid_on)
        payment = sale.payments.get()
        self.client.force_login(self.manager)
        self.client.post(reverse("payment_delete", args=[payment.pk]))
        log = AuditLog.objects.get(action="void", target_id=sale.pk)
        self.assertIn(f"sanasi: {paid_on:%d.%m.%Y}", log.summary)

    def test_edit_that_moves_the_payment_shows_both_dates(self):
        sale = make_sale(self.client1, self.sales1, self.product)  # paid
        payment = sale.payments.get()
        was, moved = payment.date, payment.date - timedelta(days=3)
        self.client.force_login(self.manager)
        self.client.post(
            reverse("payment_edit", args=[payment.pk]),
            {"date": moved.isoformat(), "amount": "240000", "method": "cash"},
        )
        payment.refresh_from_db()
        self.assertEqual(payment.date, moved)
        log = AuditLog.objects.get(action="update", target_id=sale.pk)
        self.assertIn(f"sanasi: {was:%d.%m.%Y} → {moved:%d.%m.%Y}", log.summary)

    def test_audit_list_open_to_all_but_scoped_for_seller(self):
        # Audit is an "own work" view: a seller may open it but sees only their
        # own actions; admins/managers see everyone's.
        AuditLog.record(self.sales1, AuditLog.Action.CREATE, "Sotuv", 1, "own")
        AuditLog.record(self.manager, AuditLog.Action.CREATE, "Sotuv", 2, "boshqa")
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("audit_list"))
        self.assertEqual(response.status_code, 200)
        user_ids = {log.user_id for log in response.context["page"].object_list}
        self.assertEqual(user_ids, {self.sales1.pk})  # only their own rows
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse("audit_list")).status_code, 200)


class ReturnTests(BaseSetup):
    def _return(self, sale, weight):
        # A return names the sale LINE it reverses; price/tannarx/unit come from there.
        data = {"sale_item": sale.items.first().pk, "weight": weight}
        return self.client.post(reverse("sale_return", args=[sale.pk]), data)

    def test_return_reduces_debt(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)  # 240000
        self.client.force_login(self.sales1)
        self._return(sale, "4")  # 4 × 24000 = 96000
        sale.refresh_from_db()
        self.assertEqual(sale.returned_amount, Decimal("96000"))
        self.assertEqual(sale.debt_remaining, Decimal("144000"))  # 240000 − 96000

    def _stock(self):
        return Product.objects.get(pk=self.product.pk).current_stock

    def test_return_increases_stock(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True, weight="10")
        self.client.force_login(self.sales1)
        before = self._stock()
        self._return(sale, "3")
        self.assertEqual(self._stock() - before, Decimal("3"))  # 3 kg back in stock

    def test_return_form_has_no_restock_box(self):
        # Every return is booked as good goods back — the seller is not asked.
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True, weight="10")
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_return", args=[sale.pk]))
        self.assertNotContains(response, 'name="restock"')
        self._return(sale, "3")
        self.assertTrue(sale.returns.get().restock)

    def test_cannot_return_more_than_sold(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True, weight="10")
        self.client.force_login(self.sales1)
        self._return(sale, "15")  # more than the 10 kg sold
        self.assertEqual(sale.returns.count(), 0)

    def test_return_is_audited(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        self.client.force_login(self.sales1)
        self._return(sale, "2")
        self.assertTrue(AuditLog.objects.filter(action="return", target_id=sale.pk).exists())


class ReturnSettlementTests(BaseSetup):
    """The money side of a return: it cancels open debt first, and any excess — value
    the client had already paid for — is handed back as advance credit or as cash."""

    def _return(self, sale, weight, settlement=None, item=None):
        data = {"sale_item": (item or sale.items.first()).pk, "weight": weight}
        if settlement:
            data["settlement"] = settlement
        return self.client.post(reverse("sale_return", args=[sale.pk]), data)

    def _remaining(self, sale):
        return Sale.objects.filter(pk=sale.pk).with_balance()[0].remaining

    def test_unpaid_return_only_cancels_debt(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)  # 240000
        self.client.force_login(self.sales1)
        till = seller_cash_on_hand(self.sales1)
        self._return(sale, "4")  # 96 000 — well inside the 240 000 debt
        self.assertEqual(self._remaining(sale), Decimal("144000"))
        # No money moved: nothing was owed back, so no settlement row exists.
        self.assertFalse(
            sale.payments.filter(
                kind__in=(Payment.Kind.RETURN_CREDIT, Payment.Kind.REFUND_OUT)
            ).exists()
        )
        self.assertEqual(seller_cash_on_hand(self.sales1), till)
        self.assertEqual(client_advance_balance(self.client1, self.sales1), Decimal("0"))

    def test_paid_sale_return_becomes_advance(self):
        sale = make_sale(self.client1, self.sales1, self.product)  # 240 000, paid
        self.client.force_login(self.sales1)
        till = seller_cash_on_hand(self.sales1)
        self._return(sale, "4")  # 96 000, all of it excess
        self.assertEqual(self._remaining(sale), Decimal("0"))
        self.assertEqual(
            client_advance_balance(self.client1, self.sales1), Decimal("96000")
        )
        # The cash never left the drawer — it was only relabelled as the client's.
        self.assertEqual(seller_cash_on_hand(self.sales1), till)

    def test_paid_sale_return_can_be_refunded_in_cash(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.sales1)
        till = seller_cash_on_hand(self.sales1)
        self._return(sale, "4", settlement="refund")
        self.assertEqual(self._remaining(sale), Decimal("0"))
        self.assertEqual(till - seller_cash_on_hand(self.sales1), Decimal("96000"))
        self.assertEqual(client_advance_balance(self.client1, self.sales1), Decimal("0"))

    def test_partial_payment_splits_between_debt_and_excess(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)  # 240 000
        Payment.objects.create(
            sale=sale, amount=Decimal("100000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=sale.date, created_by=self.sales1,
        )  # debt now 140 000
        self.client.force_login(self.sales1)
        self._return(sale, "8")  # 192 000: 140 000 clears the debt, 52 000 left over
        self.assertEqual(self._remaining(sale), Decimal("0"))
        self.assertEqual(
            client_advance_balance(self.client1, self.sales1), Decimal("52000")
        )

    def test_refund_blocked_when_till_is_short(self):
        sale = make_sale(self.client1, self.sales1, self.product)  # 240 000 collected
        # Drain the drawer down to 5 000, whatever the fixtures put in it.
        Expense.objects.create(
            amount=seller_cash_on_hand(self.sales1) - Decimal("5000"),
            category="Boshqa",
            method=Payment.Method.CASH, created_by=self.sales1,
        )
        self.client.force_login(self.sales1)
        self._return(sale, "4", settlement="refund")  # would need 96 000
        self.assertEqual(sale.returns.count(), 0)  # rejected outright
        self.assertEqual(self._remaining(sale), Decimal("0"))

    def test_credit_flows_onto_another_open_sale(self):
        paid = make_sale(self.client1, self.sales1, self.product)  # 240 000, paid
        owed = make_sale(self.client1, self.sales1, self.product, is_debt=True)  # 240 000
        self.client.force_login(self.sales1)
        self._return(paid, "4")  # 96 000 credit
        # The credit is spent straight away on what the client still owes elsewhere.
        self.assertEqual(self._remaining(owed), Decimal("144000"))
        self.assertEqual(client_advance_balance(self.client1, self.sales1), Decimal("0"))

    def test_written_off_return_keeps_production_debt(self):
        # The form no longer offers a write-off, but a row stored with restock=False
        # (older data) still leaves the tannarx owed.
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        self.client.force_login(self.sales1)
        before = seller_production_debt(self.sales1)
        self._return(sale, "4")
        sale.returns.update(restock=False)  # goods gone, tannarx still owed
        self.assertEqual(seller_production_debt(self.sales1), before)

    def test_restocked_return_lowers_production_debt(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        self.client.force_login(self.sales1)
        before = seller_production_debt(self.sales1)
        self._return(sale, "4")  # 4 × 18 000 tannarx back
        self.assertEqual(before - seller_production_debt(self.sales1), Decimal("72000"))

    def test_unpaid_sale_hides_the_settlement_choice(self):
        # Nothing can be handed back on a receipt the client has not paid for, so
        # asking how to hand it back would be a question with no answer.
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_return", args=[sale.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("settlement", response.context["form"].fields)
        self.assertTrue(response.context["is_unpaid"])
        self.assertFalse(response.context["can_overpay"])
        self.assertContains(response, "kassadan pul chiqmaydi")

    def test_paid_sale_offers_the_settlement_choice(self):
        sale = make_sale(self.client1, self.sales1, self.product)  # fully paid
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_return", args=[sale.pk]))
        self.assertIn("settlement", response.context["form"].fields)
        self.assertTrue(response.context["is_settled"])
        self.assertTrue(response.context["can_overpay"])

    def test_part_paid_sale_offers_the_settlement_choice(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        Payment.objects.create(
            sale=sale, amount=Decimal("100000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=sale.date, created_by=self.sales1,
        )
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_return", args=[sale.pk]))
        self.assertIn("settlement", response.context["form"].fields)
        self.assertTrue(response.context["is_partly_paid"])

    def test_unpaid_sale_ignores_a_forged_refund_choice(self):
        # The field is absent from the form, so a hand-crafted POST must not be able
        # to pull cash out of the till.
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        self.client.force_login(self.sales1)
        till = seller_cash_on_hand(self.sales1)
        self._return(sale, "4", settlement="refund")
        self.assertEqual(sale.returns.count(), 1)
        self.assertEqual(seller_cash_on_hand(self.sales1), till)
        self.assertFalse(sale.payments.filter(kind=Payment.Kind.REFUND_OUT).exists())

    def test_sale_detail_shows_the_settlement(self):
        sale = make_sale(self.client1, self.sales1, self.product)  # paid
        self.client.force_login(self.sales1)
        self._return(sale, "4")
        response = self.client.get(reverse("sale_detail", args=[sale.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Avansga o'tdi")
        # The payments table must still add up to `paid` — settlements live apart.
        self.assertNotIn(
            Payment.Kind.RETURN_CREDIT,
            [p.kind for p in response.context["payments"]],
        )

    def test_kassa_lists_a_cash_refund_as_outflow(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.sales1)
        self._return(sale, "4", settlement="refund")
        response = self.client.get(reverse("kassa"))
        self.assertEqual(response.status_code, 200)
        kinds = [r["kind"] for r in response.context["outflow_rows"]]
        self.assertIn("refund", kinds)
        # A {# #} comment only works on ONE line in Django; a multi-line one leaks into
        # the page as literal text, which is exactly what happened on this row.
        self.assertNotContains(response, "{#")
        self.assertNotContains(response, "is corrected by reversing")

    def test_cannot_delete_a_line_that_has_returns(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        self.client.force_login(self.sales1)
        self._return(sale, "4")
        item = sale.items.first()
        data = sale_post(
            self.client1.pk,
            [{**one_item(self.product, weight="10"), "id": item.pk, "DELETE": "on"}],
        )
        data["items-INITIAL_FORMS"] = "1"
        self.client.post(reverse("sale_edit", args=[sale.pk]), data)
        # The line — and the return hanging off it — must survive.
        self.assertEqual(sale.items.count(), 1)
        self.assertEqual(sale.returns.count(), 1)


class ReturnVoidTests(BaseSetup):
    """Undoing a return: it must roll the sale's debt, the till and the client's
    advance back to exactly where they stood before the return was taken."""

    def _return(self, sale, weight, settlement=None, restock=True):
        data = {"sale_item": sale.items.first().pk, "weight": weight}
        if restock:
            data["restock"] = "on"
        if settlement:
            data["settlement"] = settlement
        self.client.post(reverse("sale_return", args=[sale.pk]), data)
        return sale.returns.first()

    def _remaining(self, sale):
        return Sale.objects.filter(pk=sale.pk).with_balance()[0].remaining

    def test_return_links_its_settlement_payment(self):
        sale = make_sale(self.client1, self.sales1, self.product)  # paid
        self.client.force_login(self.sales1)
        ret = self._return(sale, "4", settlement="refund")
        self.assertIsNotNone(ret.settlement)
        self.assertEqual(ret.settlement.kind, Payment.Kind.REFUND_OUT)

    def test_void_cash_refund_returns_money_and_restores_debt(self):
        sale = make_sale(self.client1, self.sales1, self.product)  # 240 000, paid
        self.client.force_login(self.sales1)
        till = seller_cash_on_hand(self.sales1)
        ret = self._return(sale, "4", settlement="refund")  # −96 000 out of the till
        self.assertEqual(till - seller_cash_on_hand(self.sales1), Decimal("96000"))
        self.client.post(reverse("return_delete", args=[ret.pk]))
        # The return, its refund payment and the till all snap back to before.
        self.assertEqual(sale.returns.count(), 0)
        self.assertFalse(sale.payments.filter(kind=Payment.Kind.REFUND_OUT).exists())
        self.assertEqual(seller_cash_on_hand(self.sales1), till)
        self.assertEqual(self._remaining(sale), Decimal("0"))

    def test_void_advance_credit_return_clears_the_credit(self):
        sale = make_sale(self.client1, self.sales1, self.product)  # paid
        self.client.force_login(self.sales1)
        ret = self._return(sale, "4")  # 96 000 parked as advance
        self.assertEqual(
            client_advance_balance(self.client1, self.sales1), Decimal("96000")
        )
        self.client.post(reverse("return_delete", args=[ret.pk]))
        self.assertEqual(sale.returns.count(), 0)
        self.assertEqual(client_advance_balance(self.client1, self.sales1), Decimal("0"))
        self.assertEqual(self._remaining(sale), Decimal("0"))

    def test_void_return_reverts_debt_that_the_return_had_cancelled(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)  # 240 000
        self.client.force_login(self.sales1)
        ret = self._return(sale, "4")  # 96 000 off the debt → 144 000 left
        self.assertEqual(self._remaining(sale), Decimal("144000"))
        self.client.post(reverse("return_delete", args=[ret.pk]))
        self.assertEqual(self._remaining(sale), Decimal("240000"))

    def test_void_credit_peels_it_back_off_another_sale(self):
        paid = make_sale(self.client1, self.sales1, self.product)  # 240 000, paid
        owed = make_sale(self.client1, self.sales1, self.product, is_debt=True)  # 240 000
        self.client.force_login(self.sales1)
        ret = self._return(paid, "4")  # 96 000 credit, spent onto `owed`
        self.assertEqual(self._remaining(owed), Decimal("144000"))
        self.client.post(reverse("return_delete", args=[ret.pk]))
        # The credit is gone, so the sale it had part-paid owes the full amount again.
        self.assertEqual(self._remaining(owed), Decimal("240000"))
        self.assertEqual(client_advance_balance(self.client1, self.sales1), Decimal("0"))

    def test_void_restores_ombor_and_production_debt(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        self.client.force_login(self.sales1)
        before = seller_production_debt(self.sales1)
        ret = self._return(sale, "4", restock=True)  # tannarx flowed back
        self.assertNotEqual(seller_production_debt(self.sales1), before)
        self.client.post(reverse("return_delete", args=[ret.pk]))
        self.assertEqual(seller_production_debt(self.sales1), before)

    def test_kassa_refund_row_opens_its_sale(self):
        # The kassa refund row carries [edit][view]: edit the return in place, or open
        # the row's detail panel, which links on to the sale. The row must know both
        # its return and its sale for either route to exist.
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.sales1)
        ret = self._return(sale, "4", settlement="refund")
        response = self.client.get(reverse("kassa"))
        refund_row = next(
            r for r in response.context["outflow_rows"] if r["kind"] == "refund"
        )
        self.assertEqual(refund_row["return_pk"], ret.pk)
        self.assertEqual(refund_row["sale_pk"], sale.pk)
        detail_url = reverse("kassa_entry_detail", args=["refund", refund_row["pk"]])
        self.assertContains(response, detail_url)
        panel = self.client.get(detail_url, headers={"x-requested-with": "XMLHttpRequest"})
        self.assertContains(panel, reverse("sale_detail", args=[sale.pk]))
        self.assertContains(panel, reverse("return_edit", args=[ret.pk]))

    def test_void_is_audited(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.sales1)
        ret = self._return(sale, "4", settlement="refund")
        self.client.post(reverse("return_delete", args=[ret.pk]))
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.Action.VOID, target_type="Qaytarish", target_id=sale.pk
            ).exists()
        )

    def test_seller_cannot_void_another_sellers_return(self):
        # The sale belongs to sales1; the manager took the return in for them, so it
        # is sales1's return. Another seller must not be able to reach in and void it.
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        self.client.force_login(self.manager)
        ret = self._return(sale, "4")  # inside the debt — only cancels debt, no cash
        self.assertEqual(ret.created_by, self.sales1)
        self.client.force_login(self.sales2)
        response = self.client.post(reverse("return_delete", args=[ret.pk]))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(sale.returns.count(), 1)


class ReturnEditTests(BaseSetup):
    """Correcting a return: it is rolled back and re-applied, so debt, till and advance
    all follow the new values without ever drifting out of sync with the settlement."""

    def _return(self, sale, weight, settlement=None, restock=True):
        data = {"sale_item": sale.items.first().pk, "weight": weight}
        if restock:
            data["restock"] = "on"
        if settlement:
            data["settlement"] = settlement
        self.client.post(reverse("sale_return", args=[sale.pk]), data)
        return sale.returns.first()

    def _edit(self, ret, weight, settlement=None, restock=True):
        data = {"sale_item": ret.sale_item_id, "weight": weight}
        if restock:
            data["restock"] = "on"
        if settlement:
            data["settlement"] = settlement
        return self.client.post(reverse("return_edit", args=[ret.pk]), data)

    def _remaining(self, sale):
        return Sale.objects.filter(pk=sale.pk).with_balance()[0].remaining

    def test_edit_larger_weight_recomputes_the_credit(self):
        sale = make_sale(self.client1, self.sales1, self.product)  # 240 000, paid
        self.client.force_login(self.sales1)
        ret = self._return(sale, "4")  # 96 000 → advance
        self._edit(ret, "6")  # now 144 000 should be owed back
        self.assertEqual(sale.returns.count(), 1)
        self.assertEqual(sale.returns.first().weight, Decimal("6"))
        self.assertEqual(
            client_advance_balance(self.client1, self.sales1), Decimal("144000")
        )

    def test_edit_from_advance_to_cash_refund_moves_money(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.sales1)
        till = seller_cash_on_hand(self.sales1)
        ret = self._return(sale, "4")  # advance: cash stays in the drawer
        self.assertEqual(seller_cash_on_hand(self.sales1), till)
        self._edit(ret, "4", settlement="refund")  # now hand it back in cash
        self.assertEqual(till - seller_cash_on_hand(self.sales1), Decimal("96000"))
        self.assertEqual(client_advance_balance(self.client1, self.sales1), Decimal("0"))
        self.assertEqual(sale.payments.filter(kind=Payment.Kind.REFUND_OUT).count(), 1)

    def test_edit_is_audited_as_update(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.sales1)
        ret = self._return(sale, "4")
        self._edit(ret, "6")
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.Action.UPDATE, target_type="Qaytarish", target_id=sale.pk
            ).exists()
        )

    def test_invalid_edit_leaves_the_original_return_untouched(self):
        sale = make_sale(self.client1, self.sales1, self.product)  # 10 kg sold
        self.client.force_login(self.sales1)
        ret = self._return(sale, "4")  # 96 000 → advance
        # The modal posts over AJAX; an invalid submit comes back as a 422 partial.
        response = self.client.post(
            reverse("return_edit", args=[ret.pk]),
            {"sale_item": ret.sale_item_id, "weight": "20", "restock": "on"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )  # more than was ever sold → invalid
        self.assertEqual(response.status_code, 422)
        # The tentative rollback must restore the original return exactly.
        self.assertEqual(sale.returns.count(), 1)
        self.assertEqual(sale.returns.first().weight, Decimal("4"))
        self.assertEqual(
            client_advance_balance(self.client1, self.sales1), Decimal("96000")
        )

    def test_kassa_refund_row_offers_edit(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.sales1)
        ret = self._return(sale, "4", settlement="refund")
        response = self.client.get(reverse("kassa"))
        self.assertContains(response, reverse("return_edit", args=[ret.pk]))

    def test_kassa_income_payment_row_opens_its_sale(self):
        # A client payment on the kirim side carries [edit][view]: the view opens the
        # row's detail panel, and from there the sale — or the delete button.
        sale = make_sale(self.client1, self.sales1, self.product)  # paid → a Payment
        payment = sale.payments.first()
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("kassa"))
        self.assertContains(response, reverse("payment_edit", args=[payment.pk]))
        detail_url = reverse("kassa_entry_detail", args=["payment", payment.pk])
        self.assertContains(response, detail_url)
        panel = self.client.get(detail_url, headers={"x-requested-with": "XMLHttpRequest"})
        self.assertContains(panel, reverse("sale_detail", args=[sale.pk]))
        self.assertContains(panel, reverse("payment_delete", args=[payment.pk]))


class ModalFormTests(BaseSetup):
    def _ajax(self):
        return {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}

    def test_ajax_get_returns_modal_partial(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("client_create"), **self._ajax())
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "_modal.html")
        self.assertNotContains(response, "<aside")  # no full page chrome

    def test_ajax_success_returns_204_with_redirect(self):
        self.client.force_login(self.sales1)
        response = self.client.post(
            reverse("client_create"), {"name": "Yangi Mijoz"}, **self._ajax()
        )
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["X-Redirect"], reverse("client_list"))

    def test_ajax_invalid_returns_422_partial(self):
        self.client.force_login(self.sales1)
        response = self.client.post(reverse("client_create"), {"name": ""}, **self._ajax())
        self.assertEqual(response.status_code, 422)
        self.assertTemplateUsed(response, "_modal.html")

    def test_non_ajax_get_returns_full_page(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("client_create"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "crm/form.html")


class SeedDemoTests(TestCase):
    def test_seed_demo_runs_and_populates(self):
        from django.core.management import call_command

        call_command("seed_demo")
        self.assertTrue(User.objects.filter(username="admin").exists())
        self.assertEqual(Sale.objects.count(), 30)
        # Every seeded sale carries a deadline (there is no is_debt field anymore)
        self.assertFalse(Sale.objects.filter(debt_deadline__isnull=True).exists())


class KassaCurrencyTests(BaseSetup):
    """Dollar payments/expenses and the two-currency kassa (so'm + dollar tills)."""

    def _debt_sale(self):
        # 10 kg × 24000 = 240000 outstanding
        return make_sale(
            self.client1, self.sales1, self.product,
            is_debt=True, debt_deadline=timezone.localdate() + timedelta(days=5),
        )

    def test_dollar_payment_converts_to_som(self):
        # $10 × 12700 = 127000 so'm credited against the debt
        sale = self._debt_sale()
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {"amount": "10", "currency": "usd", "exchange_rate": "12700", "method": "cash"},
        )
        sale.refresh_from_db()
        payment = sale.payments.get()
        self.assertEqual(payment.currency, "usd")
        self.assertEqual(payment.amount, Decimal("127000.00"))        # so'm value
        self.assertEqual(payment.amount_original, Decimal("10.00"))   # the dollars
        self.assertEqual(payment.exchange_rate, Decimal("12700.00"))
        self.assertEqual(sale.debt_remaining, Decimal("113000"))      # 240000 − 127000

    def test_dollar_payment_requires_rate(self):
        sale = self._debt_sale()
        self.client.force_login(self.sales1)
        response = self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {"amount": "10", "currency": "usd", "method": "cash"},  # no rate
        )
        self.assertEqual(response.status_code, 200)   # re-rendered with errors
        self.assertEqual(sale.payments.count(), 0)    # nothing recorded

    def test_dollar_expense_converts_to_som(self):
        # $20 × 12700 = 254000 so'm
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("expense_create"),
            {
                "date": timezone.localdate().isoformat(),
                "amount": "20", "currency": "usd", "exchange_rate": "12700",
                "category": "Mahsulot xaridi", "method": "cash", "note": "dollar rasxot",
            },
        )
        expense = Expense.objects.get(note="dollar rasxot")
        self.assertEqual(expense.currency, "usd")
        self.assertEqual(expense.amount, Decimal("254000.00"))        # so'm value
        self.assertEqual(expense.amount_original, Decimal("20.00"))   # the dollars

    def test_kassa_summary_isolates_dollar_till(self):
        # $10 in and $4 out → a $6 dollar-till balance, independent of the
        # so'm activity in the base fixtures. ($10 × 12700 = 127000 ≤ 240000 debt.)
        sale = self._debt_sale()
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {"amount": "10", "currency": "usd", "exchange_rate": "12700", "method": "cash"},
        )
        self.client.post(
            reverse("expense_create"),
            {
                "date": timezone.localdate().isoformat(),
                "amount": "4", "currency": "usd", "exchange_rate": "12700",
                "category": "Mahsulot xaridi", "method": "cash",
            },
        )
        today = timezone.localdate()
        summary = _kassa_summary(today, today)
        self.assertEqual(summary["usd"]["cash"], Decimal("10.00"))
        self.assertEqual(summary["usd"]["income"], Decimal("10.00"))
        self.assertEqual(summary["usd"]["expense"], Decimal("4.00"))
        self.assertEqual(summary["usd"]["closing"], Decimal("6.00"))

    def test_kassa_summary_splits_bank_commission_by_payer(self):
        # Bank ushlagan foiz kassaga yetib kelmaydi, shuning uchun Kirim raqamida
        # ko'rinmaydi — KPI uni alohida ko'rsatadi. Kim ko'targani ham ajratiladi:
        # sotuvchi ko'targani foydadan tushadi, mijoz ko'targani esa uning qarzida
        # qolaveradi, ya'ni biznes uchun yo'qotish emas.
        sale = self._debt_sale()
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {"amount": "100000", "method": "transfer",
             "commission_percent": "1.5", "commission_payer": "seller"},
        )
        self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {"amount": "50000", "method": "transfer",
             "commission_percent": "4", "commission_payer": "client"},
        )
        today = timezone.localdate()
        summary = _kassa_summary(today, today)
        self.assertEqual(summary["commission_seller"], Decimal("1500.00"))
        self.assertEqual(summary["commission_client"], Decimal("2000.00"))
        self.assertEqual(summary["commission"], Decimal("3500.00"))
        # Sahifaga ham yetib borsin — KPI shu kontekstdan o'qiydi.
        page = self.client.get(reverse("kassa"))
        self.assertEqual(page.context["summary"]["commission"], Decimal("3500.00"))

    def test_kassa_commission_kpi_is_bounded_by_the_date_window(self):
        # KPI "Shu davr" blokida turadi, shuning uchun jadvaldagi kumulyativ
        # komissiyadan farqli o'laroq sana oralig'iga bo'ysunishi shart.
        sale = self._debt_sale()
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[sale.pk]),
            {"amount": "100000", "method": "transfer",
             "commission_percent": "1.5", "commission_payer": "seller"},
        )
        today = timezone.localdate()
        yesterday = today - timedelta(days=1)
        self.assertEqual(_kassa_summary(today, today)["commission"], Decimal("1500.00"))
        self.assertEqual(
            _kassa_summary(yesterday, yesterday)["commission"], Decimal("0")
        )

    def test_dollar_expense_edit_prefills_dollars_and_recomputes(self):
        self.client.force_login(self.admin)
        self.client.post(
            reverse("expense_create"),
            {
                "date": timezone.localdate().isoformat(),
                "amount": "20", "currency": "usd", "exchange_rate": "12700",
                "category": "Mahsulot xaridi", "method": "cash", "note": "edit-me",
            },
        )
        expense = Expense.objects.get(note="edit-me")
        # The edit form shows the original dollars, not the stored so'm.
        get = self.client.get(reverse("expense_edit", args=[expense.pk]))
        self.assertEqual(get.context["form"].initial["amount"], Decimal("20.00"))
        # Re-saving at $30 reconverts the so'm value.
        self.client.post(
            reverse("expense_edit", args=[expense.pk]),
            {
                "date": timezone.localdate().isoformat(),
                "amount": "30", "currency": "usd", "exchange_rate": "12700",
                "category": "Mahsulot xaridi", "method": "cash", "note": "edit-me",
            },
        )
        expense.refresh_from_db()
        self.assertEqual(expense.amount_original, Decimal("30.00"))
        self.assertEqual(expense.amount, Decimal("381000.00"))  # 30 × 12700

    def test_seller_can_edit_own_but_not_others_expense(self):
        # Kassa is shared, but an expense stays owner-scoped: a seller may edit
        # the expense they entered, not one an admin (or another seller) entered.
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("expense_create"),
            {
                "date": timezone.localdate().isoformat(), "amount": "50000",
                "currency": "uzs", "category": "Benzin / transport", "method": "cash", "note": "own",
            },
        )
        own = Expense.objects.get(note="own")
        self.assertEqual(
            self.client.get(reverse("expense_edit", args=[own.pk])).status_code, 200
        )
        # An admin-entered expense is outside the seller's scope → 404.
        self.client.force_login(self.admin)
        self.client.post(
            reverse("expense_create"),
            {
                "date": timezone.localdate().isoformat(), "amount": "70000",
                "currency": "uzs", "category": "Benzin / transport", "method": "cash", "note": "admins",
            },
        )
        others = Expense.objects.get(note="admins")
        self.client.force_login(self.sales1)
        self.assertEqual(
            self.client.get(reverse("expense_edit", args=[others.pk])).status_code, 404
        )

    def test_outflow_xlsx_export(self):
        self.client.force_login(self.admin)
        self.client.post(
            reverse("expense_create"),
            {
                "date": timezone.localdate().isoformat(),
                "amount": "20", "currency": "usd", "exchange_rate": "12700",
                "category": "Mahsulot xaridi", "method": "cash", "note": "xlsx-row",
            },
        )
        response = self.client.get(reverse("kassa_outflow_export"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], XLSX_CONTENT_TYPE)
        cells = {v for row in read_xlsx(response) for v in row}
        self.assertIn("xlsx-row", cells)
        self.assertIn(254000.0, cells)  # so'm value (numeric cell)
        self.assertIn("Dollar", cells)  # currency label
        self.assertIn("Rasxot", cells)  # outflow kind

    def test_income_xlsx_export_lists_client_payments(self):
        # sale1 was paid in full on creation — that payment is a kirim row.
        self.client.force_login(self.admin)
        response = self.client.get(reverse("kassa_income_export"))
        self.assertEqual(response.status_code, 200)
        rows = read_xlsx(response)
        self.assertIn("Kirim summa (so'm)", rows[0])
        cells = {v for row in rows for v in row}
        self.assertIn(self.client1.name, cells)
        self.assertIn(240000.0, cells)

    def test_income_export_is_scoped_to_the_seller(self):
        self.client.force_login(self.sales1)
        cells = {
            v for row in read_xlsx(self.client.get(reverse("kassa_income_export")))
            for v in row
        }
        self.assertIn(self.client1.name, cells)
        self.assertNotIn(self.client2.name, cells)  # sales2's till

    def test_per_employee_net_subtracts_expense_from_profit(self):
        # sales2's only sale earns 60000 profit; a 20000 expense they record
        # nets their performance to 40000 (foyda − rasxot).
        self.client.force_login(self.sales2)
        self.client.post(
            reverse("expense_create"),
            {
                "date": timezone.localdate().isoformat(),
                "amount": "20000", "currency": "uzs",
                "category": "Benzin / transport", "method": "cash", "note": "sales2 rasxot",
            },
        )
        today = timezone.localdate()
        rows = {r["employee"]: r for r in _per_employee_kassa(today, today)}
        row = rows[str(self.sales2)]
        self.assertEqual(row["profit"], Decimal("60000"))
        self.assertEqual(row["out_som"], Decimal("20000"))
        self.assertEqual(row["net"], Decimal("40000"))  # 60000 − 20000


class KassaSupplierCostTests(BaseSetup):
    """'Jami tannarx' — supplier cost (asl narx) of goods sold in the window, so
    the middleman knows what it owes suppliers. Base fixtures: two sales today,
    each 10 kg × 18 000 tannarx = 180 000 → 360 000 total."""

    def test_supplier_cost_sums_window_sales(self):
        today = timezone.localdate()
        self.assertEqual(_kassa_summary(today, today)["cost"], Decimal("360000"))

    def test_supplier_cost_excludes_out_of_window_sales(self):
        # A sale dated last week must not count toward today's supplier cost.
        make_sale(
            self.client1, self.sales1, self.product,
            date=timezone.localdate() - timedelta(days=7),
        )
        today = timezone.localdate()
        self.assertEqual(_kassa_summary(today, today)["cost"], Decimal("360000"))

    def test_supplier_cost_respects_employee_filter(self):
        # Scoped to one seller → only that seller's sale cost (180 000).
        today = timezone.localdate()
        summary = _kassa_summary(today, today, rep=self.sales1)
        self.assertEqual(summary["cost"], Decimal("180000"))


class KassaScopingTests(BaseSetup):
    def setUp(self):
        today = timezone.localdate()
        Expense.objects.create(
            amount=Decimal("50000"), category="Boshqa",
            method=Payment.Method.CASH, created_by=self.sales2, date=today,
        )
        Expense.objects.create(
            amount=Decimal("30000"), category="Boshqa",
            method=Payment.Method.CASH, created_by=self.sales1, date=today,
        )

    def test_seller_sees_only_own_expenses(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("kassa"))
        creators = {e.created_by_id for e in response.context["expenses"]}
        self.assertEqual(creators, {self.sales1.pk})

    def test_seller_cannot_widen_scope_via_rep_param(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("kassa"), {"rep": self.sales2.pk})
        creators = {e.created_by_id for e in response.context["expenses"]}
        self.assertEqual(creators, {self.sales1.pk})

    def test_seller_transactions_scoped_to_self(self):
        # The kirim/chiqim ledgers show only the seller's own rows.
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("kassa"))
        income = response.context["income_rows"]
        outflow = response.context["outflow_rows"]
        creators = {t["created_by"].pk for t in income + outflow}
        self.assertEqual(creators, {self.sales1.pk})
        self.assertTrue(any(t["direction"] == "in" for t in income))    # own sale payment
        self.assertTrue(any(t["direction"] == "out" for t in outflow))  # own expense

    def test_seller_has_no_per_employee_table(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("kassa"))
        self.assertIsNone(response.context["per_employee"])
        self.assertIsNone(response.context["reps"])

    def test_admin_sees_all_expenses_and_per_employee(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("kassa"))
        creators = {e.created_by_id for e in response.context["expenses"]}
        self.assertEqual(creators, {self.sales1.pk, self.sales2.pk})
        self.assertIsNotNone(response.context["per_employee"])

    def test_seller_response_hides_employee_table(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("kassa"))
        self.assertNotContains(response, "Sotuvchilar nazorati")

    def test_admin_response_shows_employee_table(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("kassa"))
        self.assertContains(response, "Sotuvchilar nazorati")


class KassaEntryTimeTests(BaseSetup):
    """Each ledger row says when it was typed in, next to the date written on it.

    A day is closed by handing the till over. A row backdated onto it afterwards makes
    money reappear on a day that was left at zero, and the two dates side by side are
    how that row gets found."""

    def setUp(self):
        self.day = timezone.localdate() - timedelta(days=5)
        # auto_now_add stamps "now"; move it to a moment that is neither the rows' own
        # date nor today, so only the entry time itself can satisfy the assertions.
        self.entered = timezone.now() - timedelta(days=2)
        expense = Expense.objects.create(
            amount=Decimal("30000"), category="Boshqa", method=Payment.Method.CASH,
            created_by=self.sales1, date=self.day,
        )
        Expense.objects.filter(pk=expense.pk).update(created_at=self.entered)
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        payment = Payment.objects.create(
            sale=sale, amount=Decimal("50000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=self.day, created_by=self.sales1,
        )
        Payment.objects.filter(pk=payment.pk).update(created_at=self.entered)
        self.window = {"dan": self.day.isoformat(), "gacha": self.day.isoformat()}
        self.client.force_login(self.sales1)

    def _stamp(self, fmt):
        return timezone.localtime(self.entered).strftime(fmt)

    def test_both_ledgers_show_when_the_row_was_entered(self):
        response = self.client.get(reverse("kassa"), self.window)
        self.assertContains(response, "<th>Kiritilgan</th>", count=2)
        self.assertContains(response, self._stamp("%d.%m %H:%M"), count=2)

    def test_exports_carry_the_entry_time(self):
        for url_name in ("kassa_income_export", "kassa_outflow_export"):
            rows = read_xlsx(self.client.get(reverse(url_name), self.window))
            self.assertEqual(rows[0][-1], "Kiritilgan")
            self.assertEqual(
                {row[-1] for row in rows[1:]}, {self._stamp("%d.%m.%Y %H:%M")}
            )


class TransferCommissionKassaTests(BaseSetup):
    """The bank's cut is charged to the seller, so the kassa has to show it going out
    instead of quietly shrinking the income it came in with."""

    def setUp(self):
        # 240 000 debt, settled by a 100 000 transfer at 2% → 2 000 fee.
        self.sale = make_sale(
            self.client1, self.sales1, self.product,
            is_debt=True, debt_deadline=timezone.localdate() + timedelta(days=5),
        )
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("sale_pay", args=[self.sale.pk]),
            {"amount": "100000", "method": "transfer", "commission_percent": "2"},
        )

    def test_income_row_shows_the_gross_and_fee_leaves_separately(self):
        response = self.client.get(reverse("kassa"))
        income = [
            r for r in response.context["income_rows"] if r["sale_pk"] == self.sale.pk
        ]
        fees = [r for r in response.context["outflow_rows"] if r["kind"] == "commission"]
        self.assertEqual(len(income), 1)
        self.assertEqual(income[0]["amount_som"], Decimal("100000.00"))  # gross, not 98k
        self.assertEqual(len(fees), 1)
        self.assertEqual(fees[0]["amount_som"], Decimal("2000.00"))
        self.assertEqual(fees[0]["sale_pk"], self.sale.pk)
        # In minus out is what actually stayed in the till: sale1's 240 000 cash from
        # setUpTestData plus this 100 000 transfer, less the 2 000 fee.
        self.assertEqual(
            response.context["income_total"] - response.context["outflow_total"],
            Decimal("338000.00"),
        )

    def test_cash_payment_adds_no_fee_row(self):
        self.client.post(
            reverse("sale_pay", args=[self.sale.pk]),
            {"amount": "50000", "method": "cash", "commission_percent": "3"},
        )
        response = self.client.get(reverse("kassa"))
        fees = [r for r in response.context["outflow_rows"] if r["kind"] == "commission"]
        self.assertEqual(len(fees), 1)  # still only the transfer's fee

    def test_row_offers_edit_and_view_but_never_delete(self):
        # Deleting is one step in, behind the eye — a dense ledger shouldn't carry a
        # one-click erase for money.
        payment = self.sale.payments.get()
        response = self.client.get(reverse("kassa"))
        self.assertContains(response, reverse("payment_edit", args=[payment.pk]))
        self.assertContains(
            response, reverse("kassa_entry_detail", args=["payment", payment.pk])
        )
        self.assertNotContains(response, reverse("payment_delete", args=[payment.pk]))

    def test_detail_panel_shows_the_figures_and_the_delete_button(self):
        payment = self.sale.payments.get()
        response = self.client.get(
            reverse("kassa_entry_detail", args=["payment", payment.pk]),
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        self.assertContains(response, reverse("payment_delete", args=[payment.pk]))
        self.assertContains(response, reverse("payment_edit", args=[payment.pk]))
        self.assertContains(response, reverse("sale_detail", args=[self.sale.pk]))
        self.assertContains(response, "Bank komissiyasi")   # the 2% line
        self.assertContains(response, "Sotuvchi")           # who carries the fee

    def test_commission_detail_points_at_the_payment_it_came_from(self):
        payment = self.sale.payments.get()
        response = self.client.get(
            reverse("kassa_entry_detail", args=["commission", payment.pk]),
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        self.assertContains(response, "Komissiya alohida yozuv emas")
        self.assertContains(response, reverse("payment_edit", args=[payment.pk]))

    def test_seller_cannot_open_another_sellers_row(self):
        payment = self.sale.payments.get()
        self.client.force_login(self.sales2)
        response = self.client.get(
            reverse("kassa_entry_detail", args=["payment", payment.pk])
        )
        self.assertEqual(response.status_code, 404)

    def test_unknown_kind_is_rejected(self):
        response = self.client.get(reverse("kassa_entry_detail", args=["xyz", 1]))
        self.assertEqual(response.status_code, 404)

    def test_per_employee_row_carries_the_fee_and_nets_the_till(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("kassa"))
        row = next(
            r for r in response.context["per_employee"] if r["uid"] == self.sales1.pk
        )
        self.assertEqual(row["commission"], Decimal("2000.00"))
        # sale1 in setUpTestData was paid 240 000 cash; add this transfer's 100 000
        # gross, then the fee comes back off the till.
        self.assertEqual(row["cash"], Decimal("338000.00"))


class RemittanceTests(BaseSetup):
    """Ishlab chiqarishga topshirish — a seller handing cash back to production.
    It repays the seller→production debt (= tannarx of goods they've sold) and
    leaves their till, without touching client debts."""

    def setUp(self):
        today = timezone.localdate()
        # sales1 sells 10 kg on debt: revenue 240k, tannarx (cost) 180k.
        self.sale = make_sale(
            self.client1, self.sales1, self.product, weight="10",
            date=today, is_debt=True,
        )
        # Client repays 200k so the seller has cash on hand to remit.
        Payment.objects.create(
            sale=self.sale, amount=Decimal("200000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=today, created_by=self.sales1,
        )

    def _remit(self, user, amount, seller=None):
        self.client.force_login(user)
        data = {
            "date": timezone.localdate().isoformat(),
            "amount": amount, "method": "cash",
        }
        if seller is not None:
            data["seller"] = seller.pk
        # The kassa UI posts handovers from an AJAX modal; an invalid one comes back
        # as a 422 with the modal partial (and its error banner) rather than a redirect.
        return self.client.post(
            reverse("remittance_create"), data,
            headers={"x-requested-with": "XMLHttpRequest"},
        )

    def test_seller_remittance_reduces_debt_and_cash(self):
        today = timezone.localdate()
        before = _kassa_summary(today, today, rep=self.sales1)

        self._remit(self.sales1, "150000")
        remit = ProductionRemittance.objects.get()
        self.assertEqual(remit.seller, self.sales1)
        self.assertEqual(remit.amount, Decimal("150000"))

        after = _kassa_summary(today, today, rep=self.sales1)
        # A handover drops BOTH the production debt and the cash on hand by its
        # amount — and nothing else.
        self.assertEqual(before["production_debt"] - after["production_debt"], Decimal("150000"))
        self.assertEqual(before["cash"] - after["cash"], Decimal("150000"))
        self.assertEqual(after["remitted"], Decimal("150000.00"))
        # The client's debt is untouched by a production handover.
        self.assertEqual(self.sale.debt_remaining, Decimal("40000.00"))  # 240k − 200k

    def test_seller_field_is_pinned_to_self(self):
        # A seller cannot file a handover on another seller's behalf, even by
        # POSTing a different seller id — it snaps back to themselves.
        self._remit(self.sales1, "10000", seller=self.sales2)
        remit = ProductionRemittance.objects.get()
        self.assertEqual(remit.seller, self.sales1)

    def test_admin_can_file_for_any_seller(self):
        # sales2 holds 240k cash on hand (their paid sale in BaseSetup), so an admin
        # can file a handover on their behalf.
        self._remit(self.admin, "20000", seller=self.sales2)
        remit = ProductionRemittance.objects.get()
        self.assertEqual(remit.seller, self.sales2)
        self.assertEqual(remit.created_by, self.admin)

    def test_remittance_blocked_when_cash_insufficient(self):
        # sales1 holds 440k (240k sale in BaseSetup + 200k repayment in setUp).
        # Handing over more than the till holds is rejected and nothing is saved.
        response = self._remit(self.sales1, "500000")
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Kassada yetarli pul yo&#x27;q", status_code=422)
        self.assertFalse(ProductionRemittance.objects.exists())

    def test_remittance_blocked_for_empty_till(self):
        # A seller who has collected nothing has an empty till — even an admin can't
        # hand cash over on their behalf.
        empty = User.objects.create_user("t_sales3", password="x", role=User.Role.SALES)
        response = self._remit(self.admin, "1000", seller=empty)
        self.assertContains(response, "Kassada yetarli pul yo&#x27;q", status_code=422)
        self.assertFalse(ProductionRemittance.objects.exists())

    def test_seller_sees_only_own_remittance_in_ledger(self):
        ProductionRemittance.objects.create(
            seller=self.sales2, amount=Decimal("9999"), method=Payment.Method.CASH,
            created_by=self.sales2, date=timezone.localdate(),
        )
        self._remit(self.sales1, "5000")
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("kassa"))
        # Handovers land in the chiqim ledger (direction "remit").
        remits = [
            t for t in response.context["outflow_rows"]
            if t["kind"] == "remittance"
        ]
        self.assertTrue(remits)
        self.assertTrue(all(t["created_by"].pk == self.sales1.pk for t in remits))

    def test_remittance_is_audited(self):
        self._remit(self.sales1, "12000")
        log = AuditLog.objects.filter(target_type="Topshiruv").first()
        self.assertIsNotNone(log)
        self.assertEqual(log.action, AuditLog.Action.CREATE)


class FutureDateGuardTests(BaseSetup):
    """A cash record dated ahead of today splits the books: the kassa page counts only
    up to the day you are looking at, while the "enough in the till?" guard counts
    every row. One future-dated handover made the page show money the form insisted
    was already spent — so the forms refuse tomorrow outright."""

    def setUp(self):
        self.tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        self.yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
        self.sale = make_sale(
            self.client1, self.sales1, self.product, is_debt=True,
            date=timezone.localdate() - timedelta(days=2),
        )
        self.client.force_login(self.sales1)

    def _ajax(self, url, data):
        return self.client.post(
            url, data, headers={"x-requested-with": "XMLHttpRequest"}
        )

    def test_remittance_refuses_tomorrow(self):
        response = self._ajax(
            reverse("remittance_create"),
            {"date": self.tomorrow, "amount": "1000", "method": "cash"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "kelajakda", status_code=422)
        self.assertFalse(ProductionRemittance.objects.exists())

    def test_expense_refuses_tomorrow(self):
        response = self._ajax(
            reverse("expense_create"),
            {"date": self.tomorrow, "amount": "1000", "currency": "uzs",
             "category": "Boshqa", "method": "cash"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertFalse(Expense.objects.filter(category="Boshqa").exists())

    def test_payment_refuses_tomorrow(self):
        self._ajax(
            reverse("sale_pay", args=[self.sale.pk]),
            {"date": self.tomorrow, "amount": "1000", "method": "cash"},
        )
        self.assertFalse(self.sale.payments.exists())

    def test_profit_payout_refuses_tomorrow(self):
        response = self._ajax(
            reverse("profit_payout_create"),
            {"date": self.tomorrow, "amount": "1000", "method": "cash"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertFalse(ProfitPayout.objects.exists())

    def test_backdating_still_works(self):
        # Old ledgers are entered with their real dates — only the future is refused.
        self._ajax(
            reverse("sale_pay", args=[self.sale.pk]),
            {"date": self.yesterday, "amount": "1000", "method": "cash"},
        )
        self.assertEqual(self.sale.payments.count(), 1)
        self.assertEqual(
            self.sale.payments.get().date, timezone.localdate() - timedelta(days=1)
        )

    def test_page_and_form_agree_on_cash(self):
        # The two figures that disagreed: the kassa page's "Kassadagi pul" and the
        # guard the handover form checks against.
        today = timezone.localdate()
        self._ajax(
            reverse("sale_pay", args=[self.sale.pk]),
            {"date": today.isoformat(), "amount": "50000", "method": "cash"},
        )
        page = _kassa_summary(today, today, rep=self.sales1)["cash"]
        self.assertEqual(page, seller_cash_on_hand(self.sales1))


class ApplyLocalStateTests(BaseSetup):
    """The one-shot deploy command: seed the payroll, sweep every record onto the one
    seller, and never do either twice."""

    EMAIL = "komola@test.com"

    def setUp(self):
        self.seller = self.sales1
        self.seller.email = self.EMAIL
        self.seller.save(update_fields=["email"])

    def _run(self, **opts):
        out = StringIO()
        call_command("apply_local_state", stdout=out, **opts)
        return out.getvalue()

    def test_seeds_the_four_staff(self):
        self._run()
        self.assertEqual(Employee.objects.count(), 4)
        self.assertEqual(
            Employee.objects.get(name="Тошхужайува Комола").salary,
            Decimal("26000000"),
        )

    def test_moves_every_stray_record_onto_the_seller(self):
        # sale2 belongs to sales2 in BaseSetup, along with its client and payment.
        self.assertEqual(self.sale2.sales_rep, self.sales2)
        self._run()
        self.sale2.refresh_from_db()
        self.assertEqual(self.sale2.sales_rep, self.seller)
        self.assertFalse(Sale.objects.exclude(sales_rep=self.seller).exists())
        self.assertFalse(Client.objects.exclude(owner=self.seller).exists())
        self.assertFalse(Payment.objects.exclude(created_by=self.seller).exists())

    def test_second_run_is_a_no_op(self):
        self._run()
        Employee.objects.all().delete()
        output = self._run()
        self.assertIn("allaqachon qo'llangan", output)
        self.assertEqual(Employee.objects.count(), 0)  # nothing re-seeded

    def test_force_runs_it_again(self):
        self._run()
        Employee.objects.all().delete()
        self._run(force=True)
        self.assertEqual(Employee.objects.count(), 4)

    def test_dry_run_changes_nothing(self):
        output = self._run(dry_run=True)
        self.assertIn("DRY RUN", output)
        self.assertEqual(Employee.objects.count(), 0)
        self.sale2.refresh_from_db()
        self.assertEqual(self.sale2.sales_rep, self.sales2)   # left alone
        self.assertFalse(
            AuditLog.objects.filter(target_type="APPLY_LOCAL_STATE").exists()
        )

    def test_refuses_when_the_seller_is_missing(self):
        self.seller.email = "boshqa@test.com"
        self.seller.save(update_fields=["email"])
        output = self._run()
        self.assertIn("topilmadi", output)
        self.assertEqual(Employee.objects.count(), 0)
        self.sale2.refresh_from_db()
        self.assertEqual(self.sale2.sales_rep, self.sales2)

    def test_corrects_a_changed_salary(self):
        Employee.objects.create(name="Мансуров Шерзод", salary=Decimal("1"))
        self._run()
        self.assertEqual(
            Employee.objects.get(name="Мансуров Шерзод").salary, Decimal("8000000")
        )
        self.assertEqual(Employee.objects.count(), 4)


class ProductionRefundTests(RemittanceTests):
    """Ishlab chiqarishdan qaytarish — production handing cash back to a seller. The
    same handover row with a negative amount, so it lifts the till and the production
    debt by exactly what a handover of that size would have dropped them by.

    Inherits RemittanceTests' fixture (sales1 holds 440k cash, owes 360k tannarx) and
    its `_remit` helper; the handover cases re-run here harmlessly."""

    def _refund(self, user, amount, seller=None):
        self.client.force_login(user)
        data = {
            "date": timezone.localdate().isoformat(),
            "amount": amount, "method": "cash",
        }
        if seller is not None:
            data["seller"] = seller.pk
        return self.client.post(
            reverse("remittance_refund_create"), data,
            headers={"x-requested-with": "XMLHttpRequest"},
        )

    def test_refund_raises_cash_and_debt_back(self):
        today = timezone.localdate()
        self._remit(self.sales1, "150000")
        before = _kassa_summary(today, today, rep=self.sales1)

        self._refund(self.sales1, "50000")
        row = ProductionRemittance.objects.get(amount__lt=0)
        self.assertEqual(row.amount, Decimal("-50000"))   # stored signed
        self.assertTrue(row.is_refund)
        self.assertEqual(row.abs_amount, Decimal("50000"))  # shown positive

        after = _kassa_summary(today, today, rep=self.sales1)
        self.assertEqual(after["cash"] - before["cash"], Decimal("50000"))
        self.assertEqual(
            after["production_debt"] - before["production_debt"], Decimal("50000")
        )
        # "Topshirilgan" reads net: 150 000 handed over, 50 000 come back.
        self.assertEqual(after["remitted"], Decimal("100000.00"))

    def test_refund_cannot_exceed_what_was_remitted(self):
        self._remit(self.sales1, "150000")
        response = self._refund(self.sales1, "200000")
        self.assertEqual(response.status_code, 422)
        self.assertContains(
            response, "Qaytarish topshirilgandan ko&#x27;p", status_code=422
        )
        self.assertFalse(ProductionRemittance.objects.filter(amount__lt=0).exists())

    def test_refund_needs_no_cash_in_the_till(self):
        # Hand over the whole till, then take a return: unlike a handover, a return
        # ADDS cash, so an empty till is no obstacle.
        self._remit(self.sales1, "440000")
        self.assertEqual(seller_cash_on_hand(self.sales1), Decimal("0"))
        self._refund(self.sales1, "100000")
        self.assertEqual(seller_cash_on_hand(self.sales1), Decimal("100000"))

    def test_refund_shows_as_an_inflow_row_in_the_ledger(self):
        self._remit(self.sales1, "150000")
        self._refund(self.sales1, "50000")
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("kassa"))
        backs = [
            t for t in response.context["outflow_rows"]
            if t["kind"] == "remittance_back"
        ]
        self.assertEqual(len(backs), 1)
        self.assertEqual(backs[0]["amount_som"], Decimal("-50000"))  # nets the total
        self.assertEqual(backs[0]["amount_abs"], Decimal("50000"))   # printed figure

    def test_editing_a_refund_shows_the_positive_figure(self):
        self._remit(self.sales1, "150000")
        self._refund(self.sales1, "50000")
        row = ProductionRemittance.objects.get(amount__lt=0)
        response = self.client.get(
            reverse("remittance_edit", args=[row.pk]),
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        self.assertEqual(response.context["form"].initial["amount"], Decimal("50000"))
        self.assertContains(response, "Qaytarishni tahrirlash")

    def test_seller_field_is_pinned_to_self_on_a_refund(self):
        self._remit(self.sales1, "150000")
        self._refund(self.sales1, "10000", seller=self.sales2)
        row = ProductionRemittance.objects.get(amount__lt=0)
        self.assertEqual(row.seller, self.sales1)

    def test_refund_is_audited(self):
        self._remit(self.sales1, "150000")
        self._refund(self.sales1, "50000")
        log = AuditLog.objects.filter(target_type="Topshiruv").first()
        self.assertEqual(log.action, AuditLog.Action.CREATE)
        self.assertIn("qaytarib oldi", log.summary)


class EmployeePayrollTests(BaseSetup):
    """Xodimlar — a monthly wage, and everything the worker draws from the till in
    that month counted against it."""

    def setUp(self):
        # A wage is earned by the day now (tests/test_hr_davomad.py), so "this month's
        # wage" is the whole salary only once the month has run out. These cases are
        # about payouts measured against a month, so they are asked on its last day —
        # of a four-Sunday month, where an unmarked month is the salary to the so'm.
        last = month_end_of_full_salary(timezone.localdate())
        pinned = mock.patch.object(timezone, "localdate", lambda *args, **kwargs: last)
        pinned.start()
        self.addCleanup(pinned.stop)
        self.worker = Employee.objects.create(
            name="Косимов Рахматжон", salary=Decimal("2000000")
        )
        self.today = timezone.localdate()

    def _pay(self, amount, employee=None, category="Oylik / xodim", on=None,
             from_salary=True, purpose=None):
        """A till payout tagged with a worker. `from_salary` picks between this
        month's wage or advance ("oylik") and an errand they paid for out of the till
        ("xarajat"); None leaves it unanswered. `purpose` names the choice outright —
        "otgan" for last month's remainder paid now."""
        self.client.force_login(self.admin)
        data = {
            "date": (on or self.today).isoformat(),
            "amount": amount, "currency": "uzs", "category": category,
            "method": "cash", "employee": (employee or self.worker).pk,
            # These cases deliberately backdate; the warning that asks about that has
            # its own tests, so answer it up front rather than posting twice.
            "confirm_backdated": "1",
        }
        if purpose is not None:
            data["purpose"] = purpose
        elif from_salary is not None:
            data["purpose"] = "oylik" if from_salary else "xarajat"
        return self.client.post(
            reverse("expense_create"), data,
            headers={"x-requested-with": "XMLHttpRequest"},
        )

    def test_payout_counts_against_this_months_salary(self):
        self._pay("500000")
        self.assertEqual(
            self.worker.paid_in(self.today.year, self.today.month), Decimal("500000")
        )
        self.assertEqual(
            self.worker.remaining_in(self.today.year, self.today.month),
            Decimal("1500000"),
        )

    def test_any_category_counts_not_only_the_wage_one(self):
        # "Kassadan pul olishganda ham oyligidan minus bo'lsin": an advance filed under
        # any heading still comes off the wage — the category is free text and never
        # decides the money; the checkbox does.
        self._pay("300000", category="Boshqa")
        self.assertEqual(
            self.worker.remaining_in(self.today.year, self.today.month),
            Decimal("1700000"),
        )

    def test_errand_expense_leaves_the_wage_alone(self):
        # "Benzin, obed — faqat kassadan minus bo'lsin": the worker is named so the
        # receipt says who spent it, but the money is the firm's, not their wage.
        self._pay("400000", category="Benzin / transport", from_salary=False)
        self.assertEqual(
            self.worker.paid_in(self.today.year, self.today.month), Decimal("0")
        )
        self.assertEqual(
            self.worker.remaining_in(self.today.year, self.today.month),
            Decimal("2000000"),
        )

    def test_errand_expense_still_drains_the_till(self):
        self._pay("400000", category="Ovqat (obed)", from_salary=False)
        response = self.client.get(reverse("kassa"))
        rows = [r for r in response.context["outflow_rows"] if r["kind"] == "expense"]
        self.assertEqual(sum(r["amount_som"] for r in rows), Decimal("400000"))

    def test_wage_and_errand_in_one_month_are_told_apart(self):
        self._pay("500000")                                     # oylik
        self._pay("400000", category="Benzin", from_salary=False)  # ish xarajati
        self.assertEqual(
            self.worker.paid_in(self.today.year, self.today.month), Decimal("500000")
        )
        response = self.client.get(reverse("employee_list"))
        row = {r["employee"].name: r for r in response.context["rows"]}["Косимов Рахматжон"]
        self.assertEqual(row["paid"], Decimal("500000"))
        self.assertEqual(row["remaining"], Decimal("1500000"))
        # Both rows stay listed under the worker, in the two tables that tell them
        # apart: money paid TO them, and money they spent FOR the business.
        self.assertEqual(len(response.context["payouts"]), 1)
        self.assertEqual(len(response.context["errands"]), 1)
        self.assertEqual(response.context["payout_total"], Decimal("500000"))
        self.assertEqual(response.context["errand_total"], Decimal("400000"))

    def test_tagging_a_worker_forces_an_answer(self):
        # Neither option picked while somebody is named: the form refuses rather than
        # guessing whose money it was.
        response = self._pay("250000", from_salary=None)
        self.assertEqual(response.status_code, 422)
        self.assertFalse(Expense.objects.filter(employee=self.worker).exists())

    def test_flag_is_cleared_when_nobody_is_tagged(self):
        # Ticking the box and then choosing no worker must not leave a live claim
        # behind: with nobody named there is no wage for it to point at.
        self.client.force_login(self.admin)
        self.client.post(
            reverse("expense_create"),
            {"date": self.today.isoformat(), "amount": "150000", "currency": "uzs",
             "category": "Ijara", "method": "cash", "purpose": "oylik"},
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        expense = Expense.objects.get(category="Ijara")
        self.assertIsNone(expense.employee_id)
        self.assertFalse(expense.counts_against_salary)

    def test_untagged_expense_touches_nobody(self):
        self.client.force_login(self.admin)
        self.client.post(
            reverse("expense_create"),
            {"date": self.today.isoformat(), "amount": "400000", "currency": "uzs",
             "category": "Benzin / transport", "method": "cash"},
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        self.assertEqual(
            self.worker.paid_in(self.today.year, self.today.month), Decimal("0")
        )

    def test_a_settled_month_carries_nothing_forward(self):
        last_month = self.today.replace(day=1) - timedelta(days=1)
        self.worker.start_month = last_month.replace(day=1)
        self.worker.save(update_fields=["start_month"])
        self._pay("2000000", on=last_month)
        self.assertEqual(
            self.worker.remaining_in(last_month.year, last_month.month), Decimal("0")
        )
        # Paid in full, so the new month opens on its own wage alone.
        self.assertEqual(
            self.worker.balance_through(self.today.year, self.today.month),
            Decimal("2000000"),
        )

    def _open_last_month(self, paid=None):
        """The worker's account opens last month; `paid` of last month's wage was
        handed over in it. Returns last month's 1st."""
        last_month = (self.today.replace(day=1) - timedelta(days=1)).replace(day=1)
        self.worker.start_month = last_month
        self.worker.save(update_fields=["start_month"])
        if paid:
            self._pay(paid, on=last_month)
        return last_month

    def _ask(self, amount, purpose="oylik", category="Oylik / xodim", employee=True):
        """A payout dated today, posted once — no warning answered up front."""
        self.client.force_login(self.admin)
        data = {
            "date": self.today.isoformat(), "amount": amount, "currency": "uzs",
            "category": category, "method": "cash", "purpose": purpose,
        }
        if employee:
            data["employee"] = self.worker.pk
        return self.client.post(
            reverse("expense_create"), data, headers={"x-requested-with": "XMLHttpRequest"},
        )

    def test_last_months_remainder_paid_now_closes_last_month(self):
        # «O'tgan oydan qolgan oylik»: handed over today, out of today's till, but it
        # settles last month's wage — last month ends at 0, this month starts clean.
        last_month = self._open_last_month(paid="1500000")
        self._pay("500000", purpose="otgan")
        payout = Expense.objects.get(amount=Decimal("500000"))
        self.assertEqual(payout.date, self.today)
        self.assertEqual(payout.wage_month, last_month)
        self.assertTrue(payout.counts_against_salary)
        self.assertEqual(
            self.worker.remaining_in(last_month.year, last_month.month), Decimal("0")
        )
        self.assertEqual(self.worker.paid_in(self.today.year, self.today.month), Decimal("0"))
        # The payroll pages count it, and list it, under the month it settles
        before = self.client.get(reverse("employee_list"), {"oy": f"{last_month:%Y-%m}"})
        (row,) = before.context["rows"]
        self.assertEqual((row["paid"], row["remaining"]), (Decimal("2000000"), Decimal("0")))
        self.assertEqual(len(before.context["payouts"]), 2)
        self.assertContains(before, f"{UZ_MONTH_NAMES[last_month.month - 1]} oyligi")
        now = self.client.get(reverse("employee_list"))
        (row,) = now.context["rows"]
        self.assertEqual((row["carried"], row["paid"]), (Decimal("0"), Decimal("0")))
        self.assertEqual(now.context["payouts"], [])
        # …while the till lost it today
        response = self.client.get(reverse("kassa"))
        rows = [r for r in response.context["outflow_rows"] if r["kind"] == "expense"]
        self.assertEqual(sum(r["amount_som"] for r in rows), Decimal("500000"))

    def test_a_mistaken_errand_is_moved_onto_last_months_wage(self):
        # The 08.10 case: last month's remainder went in as an errand, came off
        # nothing; editing it to «o'tgan oy» closes last month.
        last_month = self._open_last_month(paid="1500000")
        self._pay("500000", from_salary=False)
        payout = Expense.objects.get(amount=Decimal("500000"))
        self.client.post(
            reverse("expense_edit", args=[payout.pk]),
            {
                "date": self.today.isoformat(), "amount": "500000", "currency": "uzs",
                "category": "Oylik / xodim", "method": "cash",
                "employee": self.worker.pk, "purpose": "otgan",
            },
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        payout.refresh_from_db()
        self.assertEqual(payout.wage_month, last_month)
        self.assertEqual(
            self.worker.remaining_in(last_month.year, last_month.month), Decimal("0")
        )

    def test_drawing_past_the_wage_warns_the_worker_will_owe(self):
        self._pay("1500000")
        response = self._ask("1000000")
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "500,000 so&#x27;m qarzdor bo&#x27;ladi", status_code=422)
        self.assertEqual(Expense.objects.count(), 1)
        # The refused form carries the answer back: the second Saqlash goes through
        self.assertContains(response, 'name="confirm_backdated" value="1"', status_code=422)

    def test_a_wage_beyond_this_month_points_at_last_months_remainder(self):
        self._open_last_month()                      # last month's 2 000 000 unpaid
        response = self._ask("2500000")
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "oyidan qolgan oyligi»ni tanlang", status_code=422)

    def test_more_than_last_month_left_warns(self):
        self._open_last_month(paid="1500000")        # 500 000 left
        response = self._ask("800000", purpose="otgan")
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "300,000 so&#x27;m ortiqcha", status_code=422)
        self.assertEqual(self._ask("500000", purpose="otgan").status_code, 204)

    def test_a_wage_category_on_an_errand_or_on_nobody_warns(self):
        response = self._ask("400000", purpose="xarajat")
        self.assertContains(response, "«Ish uchun xarajat» tanlangan", status_code=422)
        response = self._ask("400000", employee=False)
        self.assertContains(response, "xodim tanlanmagan", status_code=422)
        self.assertFalse(Expense.objects.exists())
        # A plain errand is no question at all
        self.assertEqual(self._ask("400000", purpose="xarajat", category="Benzin").status_code, 204)

    def test_last_month_before_the_account_opened_is_refused(self):
        response = self._pay("100000", purpose="otgan")   # answered warnings, still no
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "undan oldingi oyga yozib bo", status_code=422)

    def test_editing_only_the_note_does_not_warn_again(self):
        self._pay("2500000")                              # an overdraw, confirmed
        payout = Expense.objects.get()
        response = self.client.post(
            reverse("expense_edit", args=[payout.pk]),
            {
                "date": self.today.isoformat(), "amount": "2500000", "currency": "uzs",
                "category": "Oylik / xodim", "method": "cash",
                "employee": self.worker.pk, "purpose": "oylik", "note": "kelishilgan",
            },
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, 204)

    def test_form_shows_where_the_wage_stands(self):
        self._open_last_month(paid="1500000")
        self._pay("300000")
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("expense_create"), {"employee": self.worker.pk},
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        data = response.context["wage_data"]
        self.assertEqual(
            data["workers"][str(self.worker.pk)],
            {"carried": 500000, "salary": 2000000, "paid": 300000},
        )
        self.assertContains(response, "data-wage-panel")

    def test_overdraw_shows_as_a_negative_remainder(self):
        self._pay("2500000")
        self.assertEqual(
            self.worker.remaining_in(self.today.year, self.today.month),
            Decimal("-500000"),
        )

    def test_payout_still_leaves_the_till(self):
        # A wage is an ordinary kassa outflow: it must show in the chiqim ledger.
        self._pay("500000")
        response = self.client.get(reverse("kassa"))
        rows = [r for r in response.context["outflow_rows"] if r["kind"] == "expense"]
        self.assertEqual(sum(r["amount_som"] for r in rows), Decimal("500000"))

    def test_page_lists_rows_and_totals(self):
        Employee.objects.create(name="Мансуров Шерзод", salary=Decimal("8000000"))
        self._pay("500000")
        response = self.client.get(reverse("employee_list"))
        rows = {r["employee"].name: r for r in response.context["rows"]}
        self.assertEqual(rows["Косимов Рахматжон"]["paid"], Decimal("500000"))
        self.assertEqual(rows["Косимов Рахматжон"]["remaining"], Decimal("1500000"))
        self.assertEqual(response.context["totals"]["salary"], Decimal("10000000"))
        self.assertEqual(response.context["totals"]["remaining"], Decimal("9500000"))

    def test_month_can_be_chosen(self):
        last_month = self.today.replace(day=1) - timedelta(days=1)
        self.worker.start_month = last_month.replace(day=1)
        self.worker.save(update_fields=["start_month"])
        self._pay("700000", on=last_month)
        response = self.client.get(
            reverse("employee_list"), {"oy": f"{last_month.year}-{last_month.month:02d}"}
        )
        rows = {r["employee"].name: r for r in response.context["rows"]}
        self.assertEqual(rows["Косимов Рахматжон"]["paid"], Decimal("700000"))

    def test_search_and_status_switch_narrow_the_page(self):
        gone = Employee.objects.create(
            name="Мансуров Шерзод", salary=Decimal("8000000"), is_active=False
        )
        self.client.force_login(self.admin)
        names = lambda params: {
            r["employee"].name
            for r in self.client.get(reverse("employee_list"), params).context["rows"]
        }
        self.assertEqual(names({"q": "Мансур"}), {gone.name})
        self.assertEqual(names({"holat": "faol"}), {self.worker.name})
        self.assertEqual(names({"holat": "nofaol"}), {gone.name})
        # The counts on the buttons cover the whole payroll, not the filtered rows
        page = self.client.get(reverse("employee_list"), {"holat": "faol"})
        self.assertEqual(
            {s["label"]: s["count"] for s in page.context["segments"]},
            {"Hammasi": 2, "Faol": 1, "Faol emas": 1},
        )

    def test_ledgers_follow_the_filter(self):
        """A filtered page whose ledger still listed everybody would not add up to its
        own KPI cards."""
        other = Employee.objects.create(name="Мансуров Шерзод", salary=Decimal("8000000"))
        self._pay("500000")
        self._pay("300000", employee=other)
        page = self.client.get(reverse("employee_list"), {"q": "Мансур"})
        self.assertEqual([e.employee for e in page.context["payouts"]], [other])
        self.assertEqual(page.context["payout_total"], Decimal("300000"))
        self.assertEqual(page.context["totals"]["paid"], Decimal("300000"))

    def test_export_holds_the_rows_on_screen(self):
        Employee.objects.create(name="Мансуров Шерзод", salary=Decimal("8000000"))
        self._pay("500000")
        response = self.client.get(reverse("employee_export"), {"q": "Косимов"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("spreadsheet", response["Content-Type"])

    def test_junk_month_falls_back_to_this_one(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("employee_list"), {"oy": "2026-77"})
        self.assertEqual(
            response.context["month_value"], f"{self.today.year}-{self.today.month:02d}"
        )

    def test_seller_with_payroll_access_can_see_and_manage_the_payroll(self):
        # A seller who hands the cash over is the one asked "how much of mine is
        # left?", so the page can be opened to them — account by account, because it
        # is everybody's wage in one table. sales1 has it switched on, sales2 does not.
        self.sales1.payroll_access = True
        self.sales1.save(update_fields=["payroll_access"])
        pages = [
            reverse("employee_list"),
            reverse("employee_create"),
            reverse("employee_edit", args=[self.worker.pk]),
        ]
        self.client.force_login(self.sales1)
        for url in pages:
            self.assertEqual(self.client.get(url).status_code, 200)
        self.client.force_login(self.sales2)
        for url in pages:
            self.assertEqual(self.client.get(url).status_code, 403)

    def test_edit_form_opens_on_the_workers_own_start_month(self):
        # The select used to open on its first option — next month — because the
        # instance's date matched none of the "YYYY-MM" values. Saving that as-is
        # would have moved the account past every month already on the books.
        self.worker.start_month = date(self.today.year - 1, 3, 1)
        self.worker.save(update_fields=["start_month"])
        self.client.force_login(self.admin)
        opened = f"{self.today.year - 1}-03"
        for url in (
            reverse("employee_edit", args=[self.worker.pk]),
            reverse("employee_create"),
        ):
            form = self.client.get(url).context["form"]
            value = form["start_month"].value()
            self.assertIn(value, dict(form.fields["start_month"].choices))
            self.assertIn(f'value="{value}" selected', str(form["start_month"]))
            # the edit form shows the worker's month, a new worker starts this month
            self.assertEqual(value, opened)
            opened = f"{self.today.year}-{self.today.month:02d}"

    def test_start_month_older_than_the_list_is_still_offered(self):
        self.worker.start_month = date(self.today.year - 5, 1, 1)
        self.worker.save(update_fields=["start_month"])
        form = EmployeeForm(instance=self.worker)
        self.assertIn(
            f'value="{self.today.year - 5}-01" selected', str(form["start_month"])
        )

    def test_detail_page_tells_the_whole_history(self):
        """Xodim tarixi: month by month, plus what they drew and what they spent for
        the business — the two kept apart, as they are everywhere else."""
        last_month = self.today.replace(day=1) - timedelta(days=1)
        self.worker.start_month = last_month.replace(day=1)
        self.worker.save(update_fields=["start_month"])
        self._pay("700000", on=last_month)
        self._pay("500000")
        self._pay("120000", category="Benzin / transport", from_salary=False)
        page = self.client.get(reverse("employee_detail", args=[self.worker.pk]))
        months = {m["label"]: m for m in page.context["months"]}
        self.assertEqual(len(months), 2)
        earlier = months[uz_month(last_month.year, last_month.month)]
        self.assertEqual(earlier["paid"], Decimal("700000"))
        self.assertEqual(earlier["balance"], Decimal("1300000"))   # 2m − 700k
        # …and the running balance is what the payroll page shows for this month
        self.assertEqual(page.context["balance"], Decimal("2800000"))
        payroll = self.client.get(reverse("employee_list")).context["rows"][0]
        self.assertEqual(payroll["remaining"], page.context["balance"])
        # Money drawn and money spent for the firm never land in the same list
        self.assertEqual(page.context["payout_total"], Decimal("1200000"))
        self.assertEqual(page.context["errand_total"], Decimal("120000"))

    def test_expense_edited_from_a_worker_page_returns_there(self):
        self._pay("500000")
        expense = Expense.objects.get(employee=self.worker)
        response = self.client.post(
            f"{reverse('expense_edit', args=[expense.pk])}?next=xodim-{self.worker.pk}",
            {
                "date": self.today.isoformat(), "amount": "400000", "currency": "uzs",
                "category": "Oylik / xodim", "method": "cash",
                "employee": self.worker.pk, "purpose": "oylik",
            },
        )
        self.assertRedirects(
            response, reverse("employee_detail", args=[self.worker.pk])
        )

    def test_paid_worker_is_deactivated_not_deleted(self):
        self._pay("100000")
        self.client.post(reverse("employee_delete", args=[self.worker.pk]))
        self.worker.refresh_from_db()
        self.assertFalse(self.worker.is_active)  # history kept

    def test_unpaid_worker_is_deleted_outright(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("employee_delete", args=[self.worker.pk]))
        self.assertFalse(Employee.objects.filter(pk=self.worker.pk).exists())

    def test_duplicate_name_is_refused(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("employee_create"),
            {"name": "косимов рахматжон", "salary": "1000000", "is_active": "on"},
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(Employee.objects.count(), 1)


class ProfitPayoutTests(BaseSetup):
    """Foyda topshirish — a seller hands realized profit up to the boss. It drains
    the till without touching the production debt (already settled by remittances)
    and without reducing measured profit (it only distributes it)."""

    def setUp(self):
        # A clean seller (manager has no BaseSetup payments): one paid 240k sale with
        # 180k tannarx → cash 240k, production debt 180k, so 60k free profit.
        self.sale = make_sale(self.client1, self.manager, self.product, weight="10")

    def _payout(self, user, amount, seller=None):
        self.client.force_login(user)
        data = {
            "date": timezone.localdate().isoformat(),
            "amount": amount, "method": "cash",
        }
        if seller is not None:
            data["seller"] = seller.pk
        return self.client.post(
            reverse("profit_payout_create"), data,
            headers={"x-requested-with": "XMLHttpRequest"},
        )

    def test_payout_reduces_cash_not_debt(self):
        today = timezone.localdate()
        before = _kassa_summary(today, today, rep=self.manager)
        self._payout(self.manager, "60000", seller=self.manager)
        payout = ProfitPayout.objects.get()
        self.assertEqual(payout.seller, self.manager)
        self.assertEqual(payout.amount, Decimal("60000"))
        after = _kassa_summary(today, today, rep=self.manager)
        # Cash drops by the payout; the production debt is untouched.
        self.assertEqual(before["cash"] - after["cash"], Decimal("60000"))
        self.assertEqual(after["production_debt"], before["production_debt"])
        self.assertEqual(after["paid_profit"], Decimal("60000.00"))

    def test_payout_blocked_beyond_withdrawable_profit(self):
        # Only 60k of the 240k till is free profit (180k still owed to production);
        # trying to hand over more is rejected and nothing is saved.
        response = self._payout(self.manager, "61000", seller=self.manager)
        self.assertContains(response, "yetarli foyda yo&#x27;q", status_code=422)
        self.assertFalse(ProfitPayout.objects.exists())

    def test_remit_then_payout_zeroes_the_till(self):
        today = timezone.localdate()
        # Settle the full production debt, then hand up the remaining profit.
        ProductionRemittance.objects.create(
            seller=self.manager, amount=Decimal("180000"), method=Payment.Method.CASH,
            created_by=self.manager, date=today,
        )
        self._payout(self.manager, "60000", seller=self.manager)
        summary = _kassa_summary(today, today, rep=self.manager)
        self.assertEqual(summary["cash"], Decimal("0.00"))
        self.assertEqual(summary["production_debt"], Decimal("0.00"))

    def test_payout_is_audited(self):
        self._payout(self.manager, "10000", seller=self.manager)
        log = AuditLog.objects.filter(target_type="Foyda").first()
        self.assertIsNotNone(log)
        self.assertEqual(log.action, AuditLog.Action.CREATE)

    def test_kassa_page_renders_payout_for_admin(self):
        # The admin kassa page must render the new profit column and the payout row
        # in the chiqim ledger without a template error.
        ProfitPayout.objects.create(
            seller=self.manager, amount=Decimal("60000"), method=Payment.Method.CASH,
            created_by=self.manager, date=timezone.localdate(),
        )
        self.client.force_login(self.admin)
        response = self.client.get(reverse("kassa"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Foyda topshirdi")
        self.assertContains(response, "Foyda topshirilgan")


class RealizedProfitTests(BaseSetup):
    """Kassa profit is realized cost-first: an unpaid debt sale earns nothing until
    its tannarx is collected; only collections above cost count as profit."""

    def _pay(self, sale, amount):
        Payment.objects.create(
            sale=sale, amount=Decimal(amount), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=timezone.localdate(), created_by=self.manager,
        )

    def test_cost_first_realization(self):
        # revenue 2,000,000 · tannarx 1,500,000 · unpaid (manager has no other sales)
        sale = make_sale(
            self.client1, self.manager, self.product,
            weight="100", price="20000", cost_price="15000", is_debt=True,
        )
        today = timezone.localdate()

        def realized():
            got = _realized_profit_by_seller(today, today, rep=self.manager)
            return got.get(self.manager.pk, Decimal("0"))

        self.assertEqual(realized(), Decimal("0"))         # nothing collected yet
        self._pay(sale, "1000000")
        self.assertEqual(realized(), Decimal("0"))         # 1.0M < 1.5M cost → still 0
        self._pay(sale, "750000")                          # collected 1.75M
        self.assertEqual(realized(), Decimal("250000"))    # 1.75M − 1.5M
        self._pay(sale, "250000")                          # collected 2.0M (full)
        self.assertEqual(realized(), Decimal("500000"))    # capped at the full margin


class ClientTransferTests(BaseSetup):
    def test_seller_transfers_own_client(self):
        self.client.force_login(self.sales1)
        response = self.client.post(
            reverse("client_transfer", args=[self.client1.pk]),
            {"new_owner": self.sales2.pk},
        )
        self.assertEqual(response.status_code, 302)
        self.client1.refresh_from_db()
        self.assertEqual(self.client1.owner, self.sales2)
        self.assertEqual(
            list(Sale.objects.filter(client=self.client1).values_list("sales_rep", flat=True)),
            [self.sales2.pk],
        )

    def test_transfer_moves_all_of_a_clients_sales(self):
        make_sale(self.client1, self.sales1, self.product)  # a second sale
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("client_transfer", args=[self.client1.pk]),
            {"new_owner": self.sales2.pk},
        )
        reps = set(
            Sale.objects.filter(client=self.client1).values_list("sales_rep", flat=True)
        )
        self.assertEqual(reps, {self.sales2.pk})

    def test_seller_cannot_transfer_another_sellers_client(self):
        self.client.force_login(self.sales1)
        response = self.client.post(
            reverse("client_transfer", args=[self.client2.pk]),
            {"new_owner": self.sales1.pk},
        )
        self.assertEqual(response.status_code, 404)
        self.client2.refresh_from_db()
        self.assertEqual(self.client2.owner, self.sales2)

    def test_admin_can_transfer_any_client(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("client_transfer", args=[self.client2.pk]),
            {"new_owner": self.sales1.pk},
        )
        self.assertEqual(response.status_code, 302)
        self.client2.refresh_from_db()
        self.assertEqual(self.client2.owner, self.sales1)

    def test_cannot_transfer_to_current_owner(self):
        self.client.force_login(self.sales1)
        response = self.client.post(
            reverse("client_transfer", args=[self.client1.pk]),
            {"new_owner": self.sales1.pk},
        )
        self.assertEqual(response.status_code, 200)  # re-rendered with error
        self.client1.refresh_from_db()
        self.assertEqual(self.client1.owner, self.sales1)

    def test_transfer_writes_audit_log(self):
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("client_transfer", args=[self.client1.pk]),
            {"new_owner": self.sales2.pk},
        )
        log = AuditLog.objects.filter(action=AuditLog.Action.TRANSFER).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.target_id, self.client1.pk)

    def test_new_owner_gains_and_old_owner_loses_visibility(self):
        make_sale(self.client1, self.sales1, self.product, is_debt=True)
        self.client.force_login(self.sales1)
        self.client.post(
            reverse("client_transfer", args=[self.client1.pk]),
            {"new_owner": self.sales2.pk},
        )
        self.client.force_login(self.sales2)
        resp2 = self.client.get(reverse("client_list"))
        self.assertIn(self.client1, list(resp2.context["page"].object_list))
        self.client.force_login(self.sales1)
        resp1 = self.client.get(reverse("client_list"))
        self.assertNotIn(self.client1, list(resp1.context["page"].object_list))

    def test_transfer_modal_renders_for_ajax(self):
        self.client.force_login(self.sales1)
        response = self.client.get(
            reverse("client_transfer", args=[self.client1.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Yangi sotuvchi")
        self.assertContains(response, "O'tkazish")

    def test_client_list_shows_transfer_action(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("client_list"))
        self.assertContains(response, reverse("client_transfer", args=[self.client1.pk]))

    def test_transfer_non_ajax_get_renders(self):
        # A direct (non-XHR) GET falls back to the full-page form and still
        # renders the target dropdown, so the non-modal path is not broken.
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("client_transfer", args=[self.client1.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="new_owner"')


class ProductDetailScopingTests(BaseSetup):
    def test_seller_sees_only_own_recent_sales(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("product_detail", args=[self.product.pk]))
        sale_ids = {i.sale_id for i in response.context["recent_items"]}
        self.assertIn(self.sale1.pk, sale_ids)
        self.assertNotIn(self.sale2.pk, sale_ids)

    def test_seller_sees_stock_entries(self):
        # Warehouse is shared — a seller sees the stock-movement log context too.
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("product_detail", args=[self.product.pk]))
        self.assertIsNotNone(response.context["entries"])

    def test_admin_sees_all_recent_sales_and_entries(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("product_detail", args=[self.product.pk]))
        sale_ids = {i.sale_id for i in response.context["recent_items"]}
        self.assertIn(self.sale1.pk, sale_ids)
        self.assertIn(self.sale2.pk, sale_ids)
        self.assertIsNotNone(response.context["entries"])

    def test_seller_response_shows_stock_log(self):
        # The shared warehouse log renders for sellers as well as admins.
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("product_detail", args=[self.product.pk]))
        self.assertContains(response, "Ombor harakatlari")

    def test_admin_response_shows_stock_log(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("product_detail", args=[self.product.pk]))
        self.assertContains(response, "Ombor harakatlari")


class SellerLabelTests(BaseSetup):
    def test_seller_sees_personalized_labels(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("client_list"))
        self.assertContains(response, "Mening mijozlarim")
        response = self.client.get(reverse("sale_list"))
        self.assertContains(response, "Mening sotuvlarim")

    def test_admin_sees_neutral_labels(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("client_list"))
        self.assertNotContains(response, "Mening mijozlarim")


class SaleFormClientSearchTests(TestCase):
    """The client picker on the sale form must be searchable by name, phone or
    address. The widget carries that data on each <option> so the front-end
    combobox can filter on it and show a phone · address subtitle."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user("cs_admin", password="x", role=User.Role.ADMIN)
        cls.client_obj = Client.objects.create(
            name="Ali Valiyev",
            company="Valiyev Savdo",
            phone="+998 90 123 45 67",
            address="Chilonzor, Toshkent",
            owner=cls.admin,
        )

    def test_option_carries_search_haystack_with_digits_only_phone(self):
        html = str(SaleForm(user=self.admin)["client"])
        # Name, company, phone and address are all searchable, lowercased, plus a
        # digits-only copy of the phone so "998901234567" matches too.
        self.assertIn(
            'data-search="ali valiyev valiyev savdo +998 90 123 45 67 '
            'chilonzor, toshkent 998901234567"',
            html,
        )

    def test_option_carries_phone_address_subtitle(self):
        html = str(SaleForm(user=self.admin)["client"])
        self.assertIn(
            'data-subtitle="+998 90 123 45 67 · Chilonzor, Toshkent"', html
        )

    def test_empty_choice_has_no_search_metadata(self):
        # Only the one real client option is searchable; the "— choose —" blank
        # option carries no metadata (nothing to guard against a missing instance).
        html = str(SaleForm(user=self.admin)["client"])
        self.assertEqual(html.count("data-search="), 1)

    def test_blank_option_has_no_dashes_and_shows_placeholder(self):
        html = str(SaleForm(user=self.admin)["client"])
        # Django's "---------" placeholder row is gone; the combobox shows a real
        # placeholder in the input instead.
        self.assertNotIn("---------", html)
        self.assertIn('data-placeholder="Mijozni qidiring yoki tanlang"', html)
        # The blank option itself stays (so a required pick is still enforced),
        # just with an empty label.
        self.assertIn('<option value=""', html)


class SaleItemSummaryTests(BaseSetup):
    """The sales-list product summary shows the first product's name (SKU is no longer
    surfaced), plus a "+N" when the sale has more than one product."""

    def test_summary_shows_first_product_name(self):
        self.assertEqual(self.sale1.item_summary, "Polietilen paket")

    def test_summary_appends_plus_n_for_extra_products(self):
        other = Product.objects.create(name="Qora paket", sku="PKT-2", price=Decimal("10000"))
        SaleItem.objects.create(
            sale=self.sale1, product=other, dimension="kg",
            weight=Decimal("2"), price=Decimal("10000"), cost_price=Decimal("8000"),
        )
        self.assertEqual(self.sale1.item_summary, "Polietilen paket  +1")


class TimeagoUzTests(TestCase):
    """The Uzbek relative-time filter used for a client's last-sale column."""

    def test_relative_phrases(self):
        from crm.templatetags.crm_extras import timeago_uz

        today = timezone.localdate()
        self.assertEqual(timeago_uz(None), "")
        self.assertEqual(timeago_uz(today), "Bugun")
        self.assertEqual(timeago_uz(today - timedelta(days=1)), "Kecha")
        self.assertEqual(timeago_uz(today - timedelta(days=5)), "5 kun oldin")
        self.assertEqual(timeago_uz(today - timedelta(days=60)), "2 oy oldin")
        self.assertEqual(timeago_uz(today - timedelta(days=400)), "1 yil oldin")


class ClientLastActivityTests(BaseSetup):
    """How long ago each customer last took goods and last paid — shown on the client
    list ("Hech qachon" when they have done neither), on the qarzlar page and its
    Excel, and on the debtor's own qarz page and history."""

    def _rows(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("client_list"))
        return response, {c.name: c for c in response.context["page"]}

    def test_list_shows_time_since_last_sale(self):
        recent = Client.objects.create(name="Yaqin mijoz", owner=self.sales1)
        make_sale(recent, self.sales1, self.product,
                  date=timezone.localdate() - timedelta(days=3))
        Client.objects.create(name="Sotuvsiz mijoz", owner=self.sales1)  # never bought

        response, _ = self._rows()
        self.assertContains(response, "Oxirgi yuk")
        self.assertContains(response, "Oxirgi to'lov")
        self.assertContains(response, "3 kun oldin")
        self.assertContains(response, "Hech qachon")

    def test_last_payment_is_the_latest_money_in(self):
        """Taking goods and paying for them are separate dates — a debtor who paid
        something down last week still shows the old shipment date."""
        today = timezone.localdate()
        buyer = Client.objects.create(name="Qarzdor mijoz", owner=self.sales1)
        sale = make_sale(buyer, self.sales1, self.product,
                         date=today - timedelta(days=10), is_debt=True)
        Payment.objects.create(
            sale=sale, amount=Decimal("50000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=today - timedelta(days=2),
            created_by=self.sales1,
        )
        never = Client.objects.create(name="Sotuvsiz mijoz", owner=self.sales1)

        _, rows = self._rows()
        self.assertEqual(rows[buyer.name].last_sale, today - timedelta(days=10))
        self.assertEqual(rows[buyer.name].last_payment, today - timedelta(days=2))
        self.assertIsNone(rows[never.name].last_sale)
        self.assertIsNone(rows[never.name].last_payment)

    def test_advance_deposit_counts_as_a_payment(self):
        """An advance is money the client handed over, even with no sale attached."""
        today = timezone.localdate()
        client = Client.objects.create(name="Avansli mijoz", owner=self.sales1)
        Payment.objects.create(
            client=client, sale=None, amount=Decimal("70000"),
            method=Payment.Method.CASH, kind=Payment.Kind.ADVANCE_IN,
            date=today - timedelta(days=1), created_by=self.sales1,
        )
        _, rows = self._rows()
        self.assertEqual(rows[client.name].last_payment, today - timedelta(days=1))

    def test_opening_carry_over_dates_the_last_shipment(self):
        """An imported old balance is dated on the client's ОЛДИ — the day they last
        took goods before go-live (see `redate_opening_debts`) — so for a legacy
        debtor with no CRM sale yet it is the answer to "oxirgi yuk". It is still not
        a sale: the Sotuvlar count ignores it."""
        old = Client.objects.create(name="Eski qarzdor", owner=self.sales1)
        oldi = timezone.localdate() - timedelta(days=30)
        Sale.objects.create(
            client=old, sales_rep=self.sales1, date=oldi,
            is_opening=True, opening_amount=Decimal("100000"),
        )
        _, rows = self._rows()
        self.assertEqual(rows[old.name].last_sale, oldi)
        self.assertEqual(rows[old.name].sale_count, 0)

    def test_real_sale_wins_over_an_older_opening_balance(self):
        """Once the client comes back for goods, the CRM sale is the later date and
        the carry-over stops speaking for them."""
        today = timezone.localdate()
        old = Client.objects.create(name="Qaytgan mijoz", owner=self.sales1)
        Sale.objects.create(
            client=old, sales_rep=self.sales1, date=today - timedelta(days=40),
            is_opening=True, opening_amount=Decimal("100000"),
        )
        make_sale(old, self.sales1, self.product, date=today - timedelta(days=5))
        _, rows = self._rows()
        self.assertEqual(rows[old.name].last_sale, today - timedelta(days=5))

    def test_debt_and_history_pages_show_both_dates(self):
        """The pair a collector rings up with belongs on the debtor's own qarz page
        and on their history too, not only in the list."""
        today = timezone.localdate()
        buyer = Client.objects.create(name="Qarzdor mijoz", owner=self.sales1)
        sale = make_sale(buyer, self.sales1, self.product,
                         date=today - timedelta(days=9), is_debt=True)
        Payment.objects.create(
            sale=sale, amount=Decimal("50000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=today - timedelta(days=2),
            created_by=self.sales1,
        )
        self.client.force_login(self.admin)
        for page in ("debt_client", "client_history"):
            with self.subTest(page=page):
                response = self.client.get(reverse(page, args=[buyer.pk]))
                self.assertEqual(response.context["last_sale"], today - timedelta(days=9))
                self.assertEqual(response.context["last_payment"], today - timedelta(days=2))
                self.assertContains(response, "Oxirgi yuk olgan")
                self.assertContains(response, "Oxirgi to'lov")

    def test_client_level_exports_carry_both_dates(self):
        """What the collector reads on screen has to survive into the Excel: both
        dates describe the client, so they ride along on every row of their sheets."""
        today = timezone.localdate()
        buyer = Client.objects.create(name="Eksportli qarzdor", owner=self.sales1)
        sale = make_sale(buyer, self.sales1, self.product,
                         date=today - timedelta(days=6), is_debt=True)
        Payment.objects.create(
            sale=sale, amount=Decimal("40000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=today - timedelta(days=1),
            created_by=self.sales1,
        )
        self.client.force_login(self.admin)
        for export in ("debt_client_export", "client_history_export"):
            with self.subTest(export=export):
                rows = read_xlsx(self.client.get(reverse(export, args=[buyer.pk])))
                header = list(rows[0])
                first = rows[1]
                self.assertEqual(first[header.index("Oxirgi yuk olgan")],
                                 (today - timedelta(days=6)).strftime("%d.%m.%Y"))
                self.assertEqual(first[header.index("Oxirgi to'lov")],
                                 (today - timedelta(days=1)).strftime("%d.%m.%Y"))

    def test_debtor_list_and_export_carry_both_dates(self):
        """The qarzlar page is where these dates get used, so both its rows and its
        Excel carry them."""
        today = timezone.localdate()
        buyer = Client.objects.create(name="Qarzdor eksport", owner=self.sales1)
        sale = make_sale(buyer, self.sales1, self.product,
                         date=today - timedelta(days=12), is_debt=True)
        Payment.objects.create(
            sale=sale, amount=Decimal("30000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=today - timedelta(days=3),
            created_by=self.sales1,
        )
        self.client.force_login(self.admin)
        page = self.client.get(reverse("debt_list"))
        row = next(g for g in page.context["debtors"] if g["client"] == buyer)
        self.assertEqual(row["last_sale"], today - timedelta(days=12))
        self.assertEqual(row["last_payment"], today - timedelta(days=3))

        rows = read_xlsx(self.client.get(reverse("debt_export")))
        header = list(rows[0])
        excel = next(r for r in rows[1:] if r[0] == buyer.name)
        self.assertEqual(excel[header.index("Oxirgi yuk olgan")],
                         (today - timedelta(days=12)).strftime("%d.%m.%Y"))
        self.assertEqual(excel[header.index("Oxirgi to'lov")],
                         (today - timedelta(days=3)).strftime("%d.%m.%Y"))

    def test_export_carries_both_dates(self):
        today = timezone.localdate()
        buyer = Client.objects.create(name="Eksport mijozi", owner=self.sales1)
        make_sale(buyer, self.sales1, self.product, date=today - timedelta(days=4))

        self.client.force_login(self.admin)
        rows = read_xlsx(self.client.get(reverse("client_export")))
        header = list(rows[0])
        self.assertIn("Oxirgi yuk olgan", header)
        self.assertIn("Oxirgi to'lov", header)
        row = next(r for r in rows[1:] if r[0] == buyer.name)
        stamp = (today - timedelta(days=4)).strftime("%d.%m.%Y")
        self.assertEqual(row[header.index("Oxirgi yuk olgan")], stamp)
        self.assertEqual(row[header.index("Oxirgi to'lov")], stamp)


class OmborReportTests(BaseSetup):
    """Ombor is now a sold-goods report: per-product totals with a per-product
    drill-down (per-seller for admins)."""

    def setUp(self):
        # A product only this class sells, so BaseSetup's seeded sales don't skew it.
        self.p = Product.objects.create(
            name="Report test", sku="RPT-1",
            cost_price=Decimal("10000"), price=Decimal("20000"),
        )

    def _row(self, response):
        return next(r for r in response.context["rows"] if r["product"] == self.p.pk)

    def test_list_shows_sold_totals_for_seller(self):
        make_sale(self.client1, self.sales1, self.p, weight="10", price="20000")
        make_sale(self.client1, self.sales1, self.p, weight="5", price="20000")
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("ombor"))
        self.assertEqual(response.status_code, 200)
        row = self._row(response)
        self.assertEqual(row["total_kg"], Decimal("15"))  # 10 + 5 kg
        self.assertEqual(row["sales_count"], 2)

    def test_seller_sees_only_own_totals(self):
        make_sale(self.client1, self.sales1, self.p, weight="10", price="20000")
        make_sale(self.client2, self.sales2, self.p, weight="7", price="20000")
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("ombor"))
        self.assertEqual(self._row(response)["total_kg"], Decimal("10"))  # sales2 excluded

    def test_list_takes_returned_goods_off_the_sold_total(self):
        sale = make_sale(self.client1, self.sales1, self.p, weight="10", price="20000")
        make_sale(self.client1, self.sales1, self.p, weight="5", price="20000")
        Return.objects.create(
            sale_item=sale.items.first(), weight=Decimal("4"), created_by=self.sales1,
        )
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("ombor"))
        row = self._row(response)
        self.assertEqual(row["total_kg"], Decimal("15"))  # what left the warehouse
        self.assertEqual(row["returned_kg"], Decimal("4"))
        self.assertEqual(row["net_kg"], Decimal("11"))
        # The header is the net figure — the same one the dashboard shows as «Sotilgan»
        self.assertEqual(
            response.context["net_kg"],
            response.context["total_kg"] - response.context["returned_kg"],
        )
        self.assertGreaterEqual(response.context["returned_kg"], Decimal("4"))

    def test_list_has_a_returns_kpi(self):
        sale = make_sale(self.client1, self.sales1, self.p, weight="10", price="20000")
        self.client.force_login(self.sales1)
        self.assertContains(self.client.get(reverse("ombor")), "bu davrda qaytarish yo'q")
        for kg in ("4", "1"):
            Return.objects.create(
                sale_item=sale.items.first(), weight=Decimal(kg), created_by=self.sales1,
            )
        response = self.client.get(reverse("ombor"))
        self.assertEqual(response.context["returned_kg"], Decimal("5"))
        self.assertEqual(response.context["returned_count"], 2)
        self.assertEqual(response.context["returned_amount"], Decimal("100000"))  # 5 × 20 000
        self.assertContains(response, "Qaytgan tovar")
        self.assertContains(response, "2 ta qaytarish")

    def test_return_follows_its_sale_into_the_window_not_its_own_date(self):
        # Sold last month, came back today: this month's report must not lose kg it
        # never sold, and last month's must show the goods as returned.
        old = date(2020, 3, 10)
        sale = make_sale(self.client1, self.sales1, self.p, weight="10", price="20000", date=old)
        Return.objects.create(
            sale_item=sale.items.first(), weight=Decimal("3"), created_by=self.sales1,
        )
        self.client.force_login(self.sales1)
        then = self.client.get(reverse("ombor"), {"dan": "2020-03-01", "gacha": "2020-03-31"})
        self.assertEqual(self._row(then)["returned_kg"], Decimal("3"))
        self.assertEqual(self._row(then)["net_kg"], Decimal("7"))
        now = self.client.get(reverse("ombor"))
        self.assertFalse([r for r in now.context["rows"] if r["product"] == self.p.pk])

    def test_seller_does_not_see_another_sellers_returns(self):
        make_sale(self.client1, self.sales1, self.p, weight="10", price="20000")
        other = make_sale(self.client2, self.sales2, self.p, weight="7", price="20000")
        Return.objects.create(
            sale_item=other.items.first(), weight=Decimal("2"), created_by=self.sales2,
        )
        self.client.force_login(self.sales1)
        row = self._row(self.client.get(reverse("ombor")))
        self.assertEqual(row["returned_kg"], Decimal("0"))
        self.assertEqual(row["net_kg"], Decimal("10"))

    def test_product_detail_admin_shows_per_seller_breakdown(self):
        make_sale(self.client1, self.sales1, self.p, weight="10", price="20000")
        make_sale(self.client2, self.sales2, self.p, weight="7", price="20000")
        self.client.force_login(self.admin)
        response = self.client.get(reverse("ombor_product", args=[self.p.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_kg"], Decimal("17"))
        by_seller = {r["seller"].pk: r["kg"] for r in response.context["by_seller"]}
        self.assertEqual(by_seller[self.sales1.pk], Decimal("10"))
        self.assertEqual(by_seller[self.sales2.pk], Decimal("7"))

    def test_product_detail_seller_scoped(self):
        make_sale(self.client1, self.sales1, self.p, weight="10", price="20000")
        make_sale(self.client2, self.sales2, self.p, weight="7", price="20000")
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("ombor_product", args=[self.p.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_kg"], Decimal("10"))
        self.assertIsNone(response.context["by_seller"])

    def _detail(self, **params):
        return self.client.get(reverse("ombor_product", args=[self.p.pk]), params)

    def test_detail_defaults_to_the_whole_history(self):
        old = date(2020, 3, 1)
        make_sale(self.client1, self.sales1, self.p, weight="10", price="20000", date=old)
        make_sale(self.client1, self.sales1, self.p, weight="5", price="20000")
        self.client.force_login(self.admin)
        response = self._detail()
        # No implicit date window — an old chek must still be reachable here.
        self.assertEqual(response.context["total_kg"], Decimal("15"))
        self.assertFalse(response.context["has_filters"])

    def test_detail_filter_by_client(self):
        make_sale(self.client1, self.sales1, self.p, weight="10", price="20000")
        make_sale(self.client2, self.sales2, self.p, weight="7", price="20000")
        self.client.force_login(self.admin)
        response = self._detail(client=self.client2.pk)
        self.assertEqual(response.context["total_kg"], Decimal("7"))
        self.assertTrue(response.context["has_filters"])
        self.assertIn("Mijoz", [c["label"] for c in response.context["active_filters"]])

    def test_detail_search_matches_client_name(self):
        make_sale(self.client1, self.sales1, self.p, weight="10", price="20000")
        make_sale(self.client2, self.sales2, self.p, weight="7", price="20000")
        self.client.force_login(self.admin)
        self.assertEqual(self._detail(q="Mijoz B").context["total_kg"], Decimal("7"))

    def test_detail_filter_by_seller(self):
        make_sale(self.client1, self.sales1, self.p, weight="10", price="20000")
        make_sale(self.client2, self.sales2, self.p, weight="7", price="20000")
        self.client.force_login(self.admin)
        self.assertEqual(
            self._detail(rep=self.sales1.pk).context["total_kg"], Decimal("10")
        )

    def test_detail_filter_by_date_range(self):
        old = date(2020, 3, 1)
        make_sale(self.client1, self.sales1, self.p, weight="10", price="20000", date=old)
        make_sale(self.client1, self.sales1, self.p, weight="5", price="20000")
        self.client.force_login(self.admin)
        response = self._detail(dan="2020-01-01", gacha="2020-12-31")
        self.assertEqual(response.context["total_kg"], Decimal("10"))

    def test_detail_reversed_date_range_is_swapped(self):
        old = date(2020, 3, 1)
        make_sale(self.client1, self.sales1, self.p, weight="10", price="20000", date=old)
        self.client.force_login(self.admin)
        response = self._detail(dan="2020-12-31", gacha="2020-01-01")
        self.assertEqual(response.context["total_kg"], Decimal("10"))

    def test_detail_rep_filter_cannot_widen_a_sellers_scope(self):
        make_sale(self.client1, self.sales1, self.p, weight="10", price="20000")
        make_sale(self.client2, self.sales2, self.p, weight="7", price="20000")
        self.client.force_login(self.sales1)
        # Asking for someone else's rows must not reveal them — scoping wins.
        self.assertEqual(self._detail(rep=self.sales2.pk).context["total_kg"], Decimal("10"))

    def test_detail_pages_the_rows_but_not_the_totals(self):
        for _ in range(30):
            make_sale(self.client1, self.sales1, self.p, weight="1", price="20000")
        self.client.force_login(self.admin)
        first = self._detail()
        self.assertEqual(len(first.context["page"].object_list), 25)
        self.assertEqual(first.context["total_count"], 30)
        # The KPI and the per-seller summary still count every row, not just page 1.
        self.assertEqual(first.context["total_kg"], Decimal("30"))
        second = self._detail(page=2)
        self.assertEqual(len(second.context["page"].object_list), 5)
        self.assertEqual(second.context["total_kg"], Decimal("30"))

    def test_detail_export_covers_every_filtered_row(self):
        for _ in range(30):
            make_sale(self.client1, self.sales1, self.p, weight="1", price="20000")
        make_sale(self.client2, self.sales2, self.p, weight="9", price="20000")
        self.client.force_login(self.admin)
        response = self.client.get(reverse("ombor_product_export", args=[self.p.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], XLSX_CONTENT_TYPE)
        rows = read_xlsx(response)
        self.assertIn("Umumiy narx", rows[0])
        self.assertEqual(len(rows), 32)  # header + 31 lines, paging left behind

    def test_detail_export_follows_the_filter_and_the_seller_scope(self):
        make_sale(self.client1, self.sales1, self.p, weight="10", price="20000")
        make_sale(self.client2, self.sales2, self.p, weight="7", price="20000")
        self.client.force_login(self.sales1)
        rows = read_xlsx(
            self.client.get(reverse("ombor_product_export", args=[self.p.pk]))
        )
        names = {r[1] for r in rows[1:]}
        self.assertEqual(names, {self.client1.name})  # sales2's chek stays hidden


class AdvanceTests(TestCase):
    """Client advance / prepayment (oldindan to'lov) — seller-bound, auto-applied."""

    @classmethod
    def setUpTestData(cls):
        cls.seller = User.objects.create_user(
            "t_adv_seller", password="x", role=User.Role.SALES
        )
        cls.buyer = Client.objects.create(name="Avans mijoz", owner=cls.seller)
        cls.product = Product.objects.create(
            name="Avans mahsulot", sku="ADV-1",
            cost_price=Decimal("18000"), price=Decimal("24000"),
        )
        give_ombor(cls.seller, cls.product, kg="100000")

    def _deposit(self, amount, **extra):
        self.client.force_login(self.seller)
        data = {
            "amount": str(amount),
            "method": Payment.Method.CASH,
            "currency": Payment.Currency.UZS,
            # The form always ships a choice here (the radio is pre-selected); "yes"
            # is the ordinary case — the cash is arriving now.
            "to_kassa": AdvanceForm.IN_KASSA,
        }
        data.update(extra)
        return self.client.post(
            reverse("client_advance_pay", args=[self.buyer.pk]), data
        )

    def _make_sale_via_view(self, weight="10", price="24000"):
        self.client.force_login(self.seller)
        data = sale_post(self.buyer.pk, [one_item(self.product, weight=weight, price=price)])
        response = self.client.post(reverse("sale_create"), data)
        self.assertEqual(response.status_code, 302)
        return Sale.objects.latest("created_at")

    def test_deposit_with_no_debt_becomes_balance(self):
        response = self._deposit("1000000")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            client_advance_balance(self.buyer, self.seller), Decimal("1000000")
        )
        self.assertEqual(
            Payment.objects.filter(kind=Payment.Kind.ADVANCE_IN).count(), 1
        )

    def test_new_sale_consumes_advance_leftover_remains(self):
        self._deposit("1000000")
        sale = self._make_sale_via_view()          # 10 × 24 000 = 240 000
        self.assertFalse(sale.is_outstanding)
        self.assertEqual(sale.debt_remaining, Decimal("0"))
        self.assertEqual(
            client_advance_balance(self.buyer, self.seller), Decimal("760000")
        )

    def test_sale_larger_than_advance_leaves_debt(self):
        self._deposit("100000")
        sale = self._make_sale_via_view()          # 240 000, only 100 000 prepaid
        self.assertEqual(sale.debt_remaining, Decimal("140000"))
        self.assertEqual(client_advance_balance(self.buyer, self.seller), Decimal("0"))

    def test_deposit_applies_to_existing_debt_first(self):
        make_sale(self.buyer, self.seller, self.product, is_debt=True)  # 240 000 debt
        self._deposit("300000")
        debt_sale = Sale.objects.filter(client=self.buyer).earliest("created_at")
        self.assertEqual(debt_sale.debt_remaining, Decimal("0"))
        self.assertEqual(client_advance_balance(self.buyer, self.seller), Decimal("60000"))

    def test_advance_not_double_counted_in_till(self):
        self._deposit("1000000")
        self._make_sale_via_view()                 # covered by advance, no new cash
        # Till holds exactly the deposit — the advance-covered sale adds nothing.
        self.assertEqual(seller_cash_on_hand(self.seller), Decimal("1000000"))

    def test_advance_is_seller_bound(self):
        # Another seller's till holds no part of this advance.
        other = User.objects.create_user("t_adv_other", password="x", role=User.Role.SALES)
        self._deposit("500000")
        self.assertEqual(client_advance_balance(self.buyer, other), Decimal("0"))
        self.assertEqual(seller_cash_on_hand(other), Decimal("0"))

    def test_kassa_page_renders_with_advance_deposit(self):
        # An advance deposit has no sale; the kassa ledger must not choke on it.
        self._deposit("500000")
        self.client.force_login(self.seller)
        response = self.client.get(reverse("kassa"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Avans mijoz")

    def test_client_list_shows_advance_column(self):
        self._deposit("750000")
        self.client.force_login(self.seller)
        response = self.client.get(reverse("client_list"))
        self.assertEqual(response.status_code, 200)
        # The buyer's row carries the grouped advance figure.
        self.assertContains(response, "750")

    def test_advance_map_flags_client_for_seller(self):
        from .views import _client_advance_map
        self._deposit("500000")
        amap = _client_advance_map(self.seller)
        self.assertEqual(amap.get(str(self.buyer.pk)), 500000.0)
        # A sale consumes part of it — the map reflects the reduced balance.
        self._make_sale_via_view()   # 240 000
        amap2 = _client_advance_map(self.seller)
        self.assertEqual(amap2.get(str(self.buyer.pk)), 260000.0)


    def test_advance_edit_changes_amount_when_unspent(self):
        self._deposit("500000")
        p = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        self.client.force_login(self.seller)
        resp = self.client.post(
            reverse("advance_edit", args=[p.pk]),
            {"amount": "800000", "method": Payment.Method.CASH,
             "currency": Payment.Currency.UZS, "to_kassa": AdvanceForm.IN_KASSA},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(client_advance_balance(self.buyer, self.seller), Decimal("800000"))

    def test_advance_delete_when_unspent(self):
        self._deposit("500000")
        p = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        self.client.force_login(self.seller)
        resp = self.client.post(
            reverse("advance_delete", args=[p.pk]),
            {"mode": AdvanceRemoveForm.ERASE},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(client_advance_balance(self.buyer, self.seller), Decimal("0"))
        self.assertFalse(Payment.objects.filter(pk=p.pk).exists())

    def test_advance_delete_after_spend_reverts_sale_to_debt(self):
        self._deposit("1000000")
        sale = self._make_sale_via_view()   # 240 000 drawn from the advance
        self.assertEqual(sale.debt_remaining, Decimal("0"))
        p = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        self.client.force_login(self.seller)
        resp = self.client.post(
            reverse("advance_delete", args=[p.pk]),
            {"mode": AdvanceRemoveForm.ERASE},
        )
        self.assertEqual(resp.status_code, 302)
        # Deposit gone, its allocation clawed back → the sale owes again.
        self.assertFalse(Payment.objects.filter(pk=p.pk).exists())
        self.assertEqual(client_advance_balance(self.buyer, self.seller), Decimal("0"))
        sale.refresh_from_db()
        self.assertEqual(sale.debt_remaining, Decimal("240000"))

    def test_advance_edit_down_claws_back_partially(self):
        self._deposit("1000000")
        sale = self._make_sale_via_view()   # 240 000 drawn; balance 760 000
        p = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        self.client.force_login(self.seller)
        resp = self.client.post(
            reverse("advance_edit", args=[p.pk]),
            {"amount": "100000", "method": Payment.Method.CASH,
             "currency": Payment.Currency.UZS, "to_kassa": AdvanceForm.IN_KASSA},
        )
        self.assertEqual(resp.status_code, 302)
        # Only 100 000 remains prepaid → the sale keeps 100 000 covered, owes 140 000.
        self.assertEqual(client_advance_balance(self.buyer, self.seller), Decimal("0"))
        sale.refresh_from_db()
        self.assertEqual(sale.debt_remaining, Decimal("140000"))

    def test_client_list_advance_cell_opens_the_moves_dialog(self):
        self._deposit("500000")
        self.client.force_login(self.seller)
        html = self.client.get(reverse("client_list")).content.decode()
        self.assertIn(
            reverse("client_advance_moves", args=[self.buyer.pk]), html
        )

    def test_client_list_still_reaches_a_deposit_the_sales_ate(self):
        """Zero balance is not the same as nothing to fix: the deposit row survives
        being spent, so the cell has to stay clickable or a wrong figure is stranded."""
        self._deposit("240000")
        self._make_sale_via_view()   # 240 000 — the whole deposit goes onto the sale
        self.assertEqual(client_advance_balance(self.buyer, self.seller), Decimal("0"))
        self.client.force_login(self.seller)
        html = self.client.get(reverse("client_list")).content.decode()
        self.assertIn(
            reverse("client_advance_moves", args=[self.buyer.pk]), html
        )

    def test_moves_dialog_offers_edit_and_delete_per_deposit(self):
        self._deposit("500000")
        deposit = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        self.client.force_login(self.seller)
        html = self.client.get(
            reverse("client_advance_moves", args=[self.buyer.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        ).content.decode()
        self.assertIn(reverse("advance_edit", args=[deposit.pk]), html)
        self.assertIn(reverse("advance_delete", args=[deposit.pk]), html)

    def test_client_edit_pencil_carries_the_advance_rows(self):
        """The pencil is the button reached for when something about a client is
        wrong, so a wrong deposit has to be fixable without leaving it."""
        self._deposit("500000")
        deposit = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        self.client.force_login(self.seller)
        html = self.client.get(
            reverse("client_edit", args=[self.buyer.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        ).content.decode()
        self.assertIn(reverse("advance_edit", args=[deposit.pk]), html)
        self.assertIn(reverse("advance_delete", args=[deposit.pk]), html)

    def _edit(self, payment, amount, **extra):
        data = {
            "amount": str(amount),
            "method": Payment.Method.CASH,
            "currency": Payment.Currency.UZS,
            "to_kassa": AdvanceForm.IN_KASSA,
        }
        data.update(extra)
        return self.client.post(reverse("advance_edit", args=[payment.pk]), data)

    def test_edit_difference_can_go_to_todays_kassa_as_its_own_row(self):
        """The day a deposit was counted must be able to stay exactly as counted:
        the change rides on a new row instead of rewriting the old one."""
        self._deposit("300000")
        deposit = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        old_date = deposit.date
        self.client.force_login(self.seller)
        resp = self._edit(deposit, "350000", diff_mode=AdvanceEditForm.TODAY)
        self.assertEqual(resp.status_code, 302)
        deposit.refresh_from_db()
        # Untouched: same figure, same day.
        self.assertEqual(deposit.amount, Decimal("300000"))
        self.assertEqual(deposit.date, old_date)
        # The difference is its own deposit, dated today and in the till.
        diff = Payment.objects.exclude(pk=deposit.pk).get(kind=Payment.Kind.ADVANCE_IN)
        self.assertEqual(diff.amount, Decimal("50000"))
        self.assertEqual(diff.date, timezone.localdate())
        self.assertFalse(diff.is_opening)
        self.assertTrue(diff.note.startswith(ADVANCE_ADJUST_NOTE))
        # Either route, the client ends up holding the same credit.
        self.assertEqual(client_advance_balance(self.buyer, self.seller), Decimal("350000"))

    def test_edit_downwards_writes_the_difference_as_money_leaving(self):
        self._deposit("300000")
        deposit = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        self.client.force_login(self.seller)
        resp = self._edit(deposit, "250000", diff_mode=AdvanceEditForm.TODAY)
        self.assertEqual(resp.status_code, 302)
        deposit.refresh_from_db()
        self.assertEqual(deposit.amount, Decimal("300000"))
        out = Payment.objects.get(kind=Payment.Kind.ADVANCE_OUT)
        self.assertEqual(out.amount, Decimal("50000"))
        self.assertEqual(out.date, timezone.localdate())
        self.assertFalse(out.is_opening)
        self.assertEqual(client_advance_balance(self.buyer, self.seller), Decimal("250000"))

    def test_edit_difference_can_stay_out_of_the_kassa(self):
        """Same credit, no cash movement: the drawer never held this money."""
        self._deposit("300000")
        deposit = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        self.client.force_login(self.seller)
        before = seller_cash_on_hand(self.seller)
        self._edit(deposit, "400000", diff_mode=AdvanceEditForm.NO_KASSA)
        diff = Payment.objects.exclude(pk=deposit.pk).get(kind=Payment.Kind.ADVANCE_IN)
        self.assertTrue(diff.is_opening)
        self.assertEqual(seller_cash_on_hand(self.seller), before)
        self.assertEqual(client_advance_balance(self.buyer, self.seller), Decimal("400000"))

    def test_retro_edit_still_rewrites_the_original_row(self):
        """The old behaviour is still there and is still the default — a figure typed
        wrong an hour ago wants the row corrected, not a second row explaining it."""
        self._deposit("300000")
        deposit = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        self.client.force_login(self.seller)
        self._edit(deposit, "350000", diff_mode=AdvanceEditForm.RETRO)
        deposit.refresh_from_db()
        self.assertEqual(deposit.amount, Decimal("350000"))
        self.assertEqual(Payment.objects.filter(kind=Payment.Kind.ADVANCE_IN).count(), 1)
        self.assertEqual(client_advance_balance(self.buyer, self.seller), Decimal("350000"))

    def test_unchanged_amount_writes_no_difference_row(self):
        self._deposit("300000")
        deposit = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        self.client.force_login(self.seller)
        self._edit(deposit, "300000", diff_mode=AdvanceEditForm.TODAY, note="izoh")
        self.assertEqual(Payment.objects.filter(kind=Payment.Kind.ADVANCE_IN).count(), 1)
        self.assertFalse(Payment.objects.filter(kind=Payment.Kind.ADVANCE_OUT).exists())
        deposit.refresh_from_db()
        self.assertEqual(deposit.note, "izoh")

    def test_correction_row_is_not_labelled_as_money_returned(self):
        """An advance return and a downward correction are the same money movement;
        only the screens must tell them apart."""
        self._deposit("300000")
        deposit = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        self.client.force_login(self.seller)
        self._edit(deposit, "250000", diff_mode=AdvanceEditForm.TODAY)
        html = self.client.get(
            reverse("client_advance_moves", args=[self.buyer.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        ).content.decode()
        self.assertIn("tuzatish", html)
        self.assertNotIn("qaytarildi", html)

    def test_edit_dialog_offers_the_three_ways_to_place_the_difference(self):
        self._deposit("300000")
        deposit = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        self.client.force_login(self.seller)
        html = self.client.get(
            reverse("advance_edit", args=[deposit.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        ).content.decode()
        self.assertIn("diff-only", html)
        for value in (
            AdvanceEditForm.RETRO, AdvanceEditForm.TODAY, AdvanceEditForm.NO_KASSA
        ):
            self.assertIn(f'value="{value}"', html)
        # Taking a new advance has no earlier figure to differ from, so it must not
        # inherit the question.
        pay = self.client.get(
            reverse("client_advance_pay", args=[self.buyer.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        ).content.decode()
        self.assertNotIn("diff-only", pay)

    def test_advance_pay_dialog_shows_the_earlier_deposits(self):
        """Someone about to write a deposit is the likeliest person to notice an
        earlier one is wrong — fixing it must not mean writing a second deposit."""
        self._deposit("500000")
        deposit = Payment.objects.get(kind=Payment.Kind.ADVANCE_IN)
        self.client.force_login(self.seller)
        html = self.client.get(
            reverse("client_advance_pay", args=[self.buyer.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        ).content.decode()
        self.assertIn(reverse("advance_edit", args=[deposit.pk]), html)
        self.assertIn(reverse("advance_delete", args=[deposit.pk]), html)

    def test_client_edit_still_saves_the_client_fields(self):
        """The advance block rides along on the same screen but must not disturb the
        form it sits under."""
        self.client.force_login(self.seller)
        response = self.client.post(
            reverse("client_edit", args=[self.buyer.pk]),
            {"name": "Avans mijoz (yangi)", "phone": "+998 90 111 22 33"},
        )
        self.assertEqual(response.status_code, 302)
        self.buyer.refresh_from_db()
        self.assertEqual(self.buyer.name, "Avans mijoz (yangi)")

    def test_moves_dialog_is_scoped_to_clients_the_user_may_see(self):
        other = User.objects.create_user(
            "t_adv_outsider", password="x", role=User.Role.SALES
        )
        self.client.force_login(other)
        response = self.client.get(
            reverse("client_advance_moves", args=[self.buyer.pk])
        )
        self.assertEqual(response.status_code, 404)


class SaleFormRenderTests(BaseSetup):
    def test_sale_form_has_live_total_hooks(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("sale_create"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("data-line-total", body)
        self.assertIn("data-grand-total", body)
        self.assertIn("client-advance-map", body)


class ClientLastPriceTests(BaseSetup):
    """The sale form opens a line at what this mijoz last paid for the product, so
    the seller confirms it (or types over it) instead of looking the old receipt up."""

    def test_latest_sale_of_the_product_wins(self):
        # setUp's own sale of this pair is dated today; these all come after it.
        today = timezone.localdate()
        make_sale(self.client1, self.sales1, self.product, price="25000",
                  date=today + timedelta(days=2))
        make_sale(self.client1, self.sales1, self.product, price="26500",
                  date=today + timedelta(days=4))
        # Entered later but dated earlier — the sale date decides, not entry order.
        make_sale(self.client1, self.sales1, self.product, price="21000",
                  date=today + timedelta(days=1))
        row = _client_last_price_map(self.admin)[str(self.client1.pk)][str(self.product.pk)]
        self.assertEqual(row["price"], "26500")
        self.assertEqual(row["date"], (today + timedelta(days=4)).strftime("%d.%m.%Y"))

    def test_same_day_the_one_entered_last_wins(self):
        day = timezone.localdate() + timedelta(days=1)
        make_sale(self.client1, self.sales1, self.product, price="25000", date=day)
        make_sale(self.client1, self.sales1, self.product, price="25500", date=day)
        prices = _client_last_price_map(self.admin)[str(self.client1.pk)]
        self.assertEqual(prices[str(self.product.pk)]["price"], "25500")

    def test_gram_price_is_carried_per_kg(self):
        make_sale(self.client1, self.sales1, self.product, price="27.5", dimension="g",
                  date=timezone.localdate() + timedelta(days=1))
        prices = _client_last_price_map(self.admin)[str(self.client1.pk)]
        self.assertEqual(prices[str(self.product.pk)]["price"], "27500")

    def test_prices_are_per_client(self):
        make_sale(self.client2, self.sales2, self.product, price="30000",
                  date=timezone.localdate() + timedelta(days=1))
        prices = _client_last_price_map(self.admin)
        self.assertEqual(prices[str(self.client1.pk)][str(self.product.pk)]["price"], "24000")
        self.assertEqual(prices[str(self.client2.pk)][str(self.product.pk)]["price"], "30000")

    def test_a_seller_only_reads_their_own_receipts(self):
        prices = _client_last_price_map(self.sales1)
        self.assertIn(str(self.client1.pk), prices)
        self.assertNotIn(str(self.client2.pk), prices)

    def test_client_who_never_bought_has_no_entry(self):
        fresh = Client.objects.create(name="Yangi mijoz", owner=self.sales1)
        self.assertNotIn(str(fresh.pk), _client_last_price_map(self.admin))

    def test_the_receipt_being_edited_is_not_last_time(self):
        later = make_sale(self.client1, self.sales1, self.product, price="29000",
                          date=timezone.localdate() + timedelta(days=1))
        prices = _client_last_price_map(self.admin, exclude_sale=later.pk)
        self.assertEqual(prices[str(self.client1.pk)][str(self.product.pk)]["price"], "24000")

    def test_sale_form_carries_the_map_and_the_hint(self):
        self.client.force_login(self.sales1)
        body = self.client.get(reverse("sale_create")).content.decode()
        self.assertIn('id="client-last-price-map"', body)
        self.assertIn("data-last-price-hint", body)
        self.assertIn('"price": "24000"', body)

    def test_edit_form_leaves_its_own_receipt_out(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("sale_edit", args=[self.sale1.pk]))
        self.assertEqual(response.status_code, 200)
        # The admin sees other clients' prices; this client's only receipt is the one
        # being edited, so it has none.
        self.assertNotIn(str(self.client1.pk), response.context["client_last_price_json"])


class InnerPageBackTests(BaseSetup):
    def test_inner_pages_render_with_back_button(self):
        self.client.force_login(self.sales1)
        pages = [
            reverse("sale_detail", args=[self.sale1.pk]),
            reverse("product_detail", args=[self.product.pk]),
            reverse("ombor_product", args=[self.product.pk]),
            reverse("debt_client", args=[self.client1.pk]),
        ]
        for url in pages:
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
            self.assertIn("topbar-back", r.content.decode(), url)


class AdvanceClearTests(BaseSetup):
    """Credit a client holds can be taken off in one step, even when no deposit stands
    behind it — the few so'm left when a paid sale's price was corrected. The till is
    not touched and the step can be undone."""

    def _stray_credit(self, seller=None, amount="1000"):
        """What a price correction on a paid sale leaves behind: credit on the client's
        pool, hung on the sale, with no deposit row to edit or delete."""
        seller = seller or self.sales1
        # The client paid that much over the receipt...
        Payment.objects.create(
            sale=self.sale1, amount=Decimal(amount), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, created_by=seller,
        )
        # ...and the correction parked the excess as their credit.
        return Payment.objects.create(
            sale=self.sale1, client=self.client1, amount=Decimal(amount),
            method=Payment.Method.CASH, kind=Payment.Kind.ADJUST_CREDIT,
            note="Narx tuzatildi", created_by=seller,
        )

    def _clear(self):
        return self.client.post(reverse("client_advance_clear", args=[self.client1.pk]))

    def test_qarz_card_offers_the_button_for_credit_with_no_deposit(self):
        self._stray_credit()
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("debt_client", args=[self.client1.pk]))
        self.assertContains(
            response, reverse("client_advance_clear", args=[self.client1.pk])
        )

    def test_no_button_without_advance(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("debt_client", args=[self.client1.pk]))
        self.assertNotContains(
            response, reverse("client_advance_clear", args=[self.client1.pk])
        )

    def test_clear_zeroes_the_balance_and_leaves_the_till_alone(self):
        self._stray_credit()
        till = seller_cash_on_hand(self.sales1)
        self.client.force_login(self.sales1)
        self.assertEqual(self._clear().status_code, 302)
        self.assertEqual(client_advance_balance(self.client1, self.sales1), Decimal("0"))
        self.assertEqual(seller_cash_on_hand(self.sales1), till)
        row = Payment.objects.get(kind=Payment.Kind.ADVANCE_OUT)
        self.assertEqual(row.amount, Decimal("1000"))
        self.assertTrue(row.is_opening)            # kept out of the kassa
        self.assertTrue(row.note.startswith(ADVANCE_ADJUST_NOTE))
        self.assertEqual(row.created_by, self.sales1)

    def test_clear_can_be_undone_from_the_moves_table(self):
        self._stray_credit()
        self.client.force_login(self.sales1)
        self._clear()
        row = Payment.objects.get(kind=Payment.Kind.ADVANCE_OUT)
        card = self.client.get(reverse("debt_client", args=[self.client1.pk]))
        self.assertContains(card, reverse("advance_out_delete", args=[row.pk]))
        self.client.post(reverse("advance_out_delete", args=[row.pk]))
        self.assertEqual(
            client_advance_balance(self.client1, self.sales1), Decimal("1000")
        )

    def test_nothing_is_written_when_there_is_no_advance(self):
        self.client.force_login(self.sales1)
        self._clear()
        self.assertFalse(Payment.objects.filter(kind=Payment.Kind.ADVANCE_OUT).exists())

    def test_admin_clears_each_sellers_till_separately(self):
        self._stray_credit(self.sales1, "1000")
        self._stray_credit(self.sales2, "700")
        self.client.force_login(self.admin)
        self._clear()
        rows = {
            p.created_by_id: p.amount
            for p in Payment.objects.filter(kind=Payment.Kind.ADVANCE_OUT)
        }
        self.assertEqual(
            rows, {self.sales1.pk: Decimal("1000"), self.sales2.pk: Decimal("700")}
        )
        self.assertEqual(client_advance_balance(self.client1), Decimal("0"))

    def test_seller_clears_only_their_own_till(self):
        self._stray_credit(self.sales1, "1000")
        self._stray_credit(self.sales2, "700")
        self.client.force_login(self.sales1)
        self._clear()
        self.assertEqual(client_advance_balance(self.client1, self.sales1), Decimal("0"))
        self.assertEqual(
            client_advance_balance(self.client1, self.sales2), Decimal("700")
        )

    def test_seller_cannot_clear_another_sellers_client(self):
        Payment.objects.create(
            sale=self.sale2, client=self.client2, amount=Decimal("1000"),
            method=Payment.Method.CASH, kind=Payment.Kind.ADJUST_CREDIT,
            created_by=self.sales2,
        )
        self.client.force_login(self.sales1)
        response = self.client.post(
            reverse("client_advance_clear", args=[self.client2.pk])
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Payment.objects.filter(kind=Payment.Kind.ADVANCE_OUT).exists())

    def test_clear_is_written_to_the_audit_log(self):
        self._stray_credit()
        self.client.force_login(self.sales1)
        self._clear()
        entry = AuditLog.objects.filter(action=AuditLog.Action.VOID).latest("pk")
        self.assertIn("avansi o'chirildi", entry.summary)
        self.assertIn("1,000", entry.summary)


class AdvanceClearDialogTests(AdvanceClearTests):
    """Before clearing, the dialog says what the advance is made of and what to fix
    first — and still lets it be cleared."""

    def _dialog(self):
        return self.client.get(reverse("client_advance_clear", args=[self.client1.pk]))

    def test_credit_off_a_sale_leads_back_to_its_receipt(self):
        self._stray_credit()
        self.client.force_login(self.sales1)
        response = self._dialog()
        self.assertContains(response, "Avval tekshiring")
        self.assertContains(response, "Narx tuzatilganda ortgan pul")
        self.assertContains(response, reverse("sale_detail", args=[self.sale1.pk]))
        self.assertContains(response, "Baribir o&#x27;chirish")
        # Looking is not clearing
        self.assertFalse(Payment.objects.filter(kind=Payment.Kind.ADVANCE_OUT).exists())

    def test_a_deposit_offers_its_own_edit_and_delete(self):
        buyer = Client.objects.create(name="Avansli mijoz", owner=self.sales1)
        deposit = Payment.objects.create(
            client=buyer, amount=Decimal("500000"), method=Payment.Method.CASH,
            kind=Payment.Kind.ADVANCE_IN, created_by=self.sales1,
        )
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("client_advance_clear", args=[buyer.pk]))
        self.assertContains(response, reverse("advance_edit", args=[deposit.pk]))
        self.assertContains(response, reverse("advance_delete", args=[deposit.pk]))
        self.assertEqual(response.context["total"], Decimal("500000"))

    def test_only_the_deposits_still_holding_money_are_listed(self):
        buyer = Client.objects.create(name="Avansli mijoz", owner=self.sales1)
        today = timezone.localdate()
        spent = Payment.objects.create(
            client=buyer, amount=Decimal("300000"), method=Payment.Method.CASH,
            kind=Payment.Kind.ADVANCE_IN, created_by=self.sales1,
            date=today - timedelta(days=10),
        )
        Payment.objects.create(
            client=buyer, amount=Decimal("300000"), method=Payment.Method.CASH,
            kind=Payment.Kind.ADVANCE_OUT, created_by=self.sales1,
            date=today - timedelta(days=5),
        )
        live = Payment.objects.create(
            client=buyer, amount=Decimal("200000"), method=Payment.Method.CASH,
            kind=Payment.Kind.ADVANCE_IN, created_by=self.sales1,
        )
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("client_advance_clear", args=[buyer.pk]))
        self.assertContains(response, reverse("advance_edit", args=[live.pk]))
        self.assertNotContains(response, reverse("advance_edit", args=[spent.pk]))


class DebtClearTests(BaseSetup):
    """A client's open debt can be taken off with no money changing hands. The dialog
    first shows what to fix instead; the clearing itself touches no till and is undone
    by deleting the payment it wrote."""

    def setUp(self):
        self.debt = make_sale(self.client1, self.sales1, self.product, is_debt=True)

    def _url(self, client=None):
        return reverse("client_debt_clear", args=[(client or self.client1).pk])

    def _clear(self):
        return self.client.post(self._url())

    def test_qarz_card_offers_the_button_only_with_open_receipts(self):
        self.client.force_login(self.sales1)
        card = self.client.get(reverse("debt_client", args=[self.client1.pk]))
        self.assertContains(card, self._url())
        self.client.force_login(self.sales2)
        card = self.client.get(reverse("debt_client", args=[self.client2.pk]))
        self.assertNotContains(card, self._url(self.client2))

    def test_dialog_shows_what_to_fix_first(self):
        self.client.force_login(self.sales1)
        response = self.client.get(self._url())
        self.assertContains(response, "Avval tekshiring")
        # The receipt behind the debt, and the screens that put a wrong debt right
        self.assertContains(response, reverse("sale_detail", args=[self.debt.pk]))
        self.assertContains(response, reverse("client_debt_pay", args=[self.client1.pk]))
        self.assertEqual(response.context["total"], Decimal("240000"))
        self.assertContains(response, "Baribir o&#x27;chirish")
        # Looking is not clearing
        self.debt.refresh_from_db()
        self.assertEqual(self.debt.debt_remaining, Decimal("240000"))

    def test_opening_debt_leads_to_its_own_form(self):
        Sale.objects.create(
            client=self.client1, sales_rep=self.sales1, is_opening=True,
            opening_amount=Decimal("100000"),
            debt_deadline=timezone.localdate() + timedelta(days=7),
        )
        self.client.force_login(self.sales1)
        response = self.client.get(self._url())
        self.assertContains(response, "Boshlang&#x27;ich qarz")
        self.assertContains(
            response, reverse("client_opening_debt", args=[self.client1.pk])
        )

    def test_clear_settles_every_receipt_and_leaves_the_till_alone(self):
        opening = Sale.objects.create(
            client=self.client1, sales_rep=self.sales1, is_opening=True,
            opening_amount=Decimal("100000"),
            debt_deadline=timezone.localdate() + timedelta(days=7),
        )
        till = seller_cash_on_hand(self.sales1)
        self.client.force_login(self.admin)
        self.assertEqual(self._clear().status_code, 302)
        open_left = Sale.objects.filter(client=self.client1).outstanding()
        self.assertFalse(open_left.exists())
        self.assertEqual(seller_cash_on_hand(self.sales1), till)
        rows = Payment.objects.filter(note=DEBT_CLEAR_NOTE)
        self.assertEqual(
            {p.sale_id: p.amount for p in rows},
            {self.debt.pk: Decimal("240000"), opening.pk: Decimal("100000")},
        )
        for row in rows:
            self.assertEqual(row.kind, Payment.Kind.DEBT)
            self.assertTrue(row.is_opening)                 # kept out of the kassa
            self.assertEqual(row.created_by, self.sales1)   # the sale's own seller
        self.assertFalse(Payment.objects.till_income().filter(note=DEBT_CLEAR_NOTE).exists())

    def test_cleared_debt_is_not_reported_as_money_received(self):
        self.client.force_login(self.sales1)
        self._clear()
        payments = self.client.get(reverse("payment_list"))
        self.assertEqual(
            [row["sale_pk"] for row in payments.context["page"].object_list],
            [self.sale1.pk],     # the paid sale from BaseSetup, nothing else
        )
        history = self.client.get(reverse("client_history", args=[self.client1.pk]))
        self.assertEqual(history.context["totals"]["debt"], Decimal("0"))
        self.assertEqual(history.context["totals"]["paid"], Decimal("240000"))
        self.assertContains(history, DEBT_CLEAR_NOTE.replace("'", "&#x27;"))
        # Nor does it count as the day the client last paid
        card = self.client.get(reverse("debt_client", args=[self.client1.pk]))
        self.assertEqual(card.context["last_payment"], self.sale1.date)

    def test_clear_is_undone_by_deleting_the_payment_on_the_receipt(self):
        self.client.force_login(self.sales1)
        self._clear()
        row = Payment.objects.get(note=DEBT_CLEAR_NOTE)
        detail = self.client.get(reverse("sale_detail", args=[self.debt.pk]))
        self.assertContains(detail, reverse("payment_delete", args=[row.pk]))
        self.assertContains(detail, "kassasiz")
        self.client.post(reverse("payment_delete", args=[row.pk]))
        self.debt.refresh_from_db()
        self.assertEqual(self.debt.debt_remaining, Decimal("240000"))

    def test_nothing_is_written_when_there_is_no_debt(self):
        self.client.force_login(self.sales2)
        self.client.post(self._url(self.client2))
        self.assertFalse(Payment.objects.filter(note=DEBT_CLEAR_NOTE).exists())

    def test_seller_cannot_clear_another_sellers_client(self):
        self.client.force_login(self.sales2)
        self.assertEqual(self._clear().status_code, 404)
        self.assertFalse(Payment.objects.filter(note=DEBT_CLEAR_NOTE).exists())

    def test_clear_is_written_to_the_audit_log(self):
        self.client.force_login(self.sales1)
        self._clear()
        entry = AuditLog.objects.filter(action=AuditLog.Action.VOID).latest("pk")
        self.assertIn("qarzi o'chirildi", entry.summary)
        self.assertIn("240,000", entry.summary)


class ClientDeleteTests(BaseSetup):
    """A client is deleted outright, whatever is on their account — debt, advance,
    paid sales. Nothing blocks it; the dialog says what goes and the money re-derives."""

    def _owing_client_with_advance(self):
        buyer = Client.objects.create(name="Qarzdor mijoz", owner=self.sales1)
        debt = make_sale(buyer, self.sales1, self.product, is_debt=True)   # owes 240000
        paid = make_sale(buyer, self.sales1, self.product)                 # paid 240000
        Payment.objects.create(
            client=buyer, amount=Decimal("500000"), method=Payment.Method.CASH,
            kind=Payment.Kind.ADVANCE_IN, created_by=self.sales1,
        )
        return buyer, debt, paid

    def test_client_with_debt_and_advance_is_deleted_with_everything_on_it(self):
        buyer, debt, paid = self._owing_client_with_advance()
        self.client.force_login(self.admin)
        response = self.client.post(reverse("client_delete", args=[buyer.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Client.objects.filter(pk=buyer.pk).exists())
        self.assertFalse(Sale.objects.filter(pk__in=[debt.pk, paid.pk]).exists())
        self.assertFalse(SaleItem.objects.filter(sale__in=[debt.pk, paid.pk]).exists())
        self.assertFalse(Payment.objects.filter(sale=paid.pk).exists())
        self.assertFalse(Payment.objects.filter(kind=Payment.Kind.ADVANCE_IN).exists())
        # Everyone else's records are untouched
        self.assertTrue(Sale.objects.filter(pk=self.sale1.pk).exists())
        self.assertEqual(self.sale1.payments.count(), 1)

    def test_dialog_spells_out_what_goes(self):
        buyer, _, _ = self._owing_client_with_advance()
        self.client.force_login(self.admin)
        response = self.client.get(reverse("client_delete", args=[buyer.pk]))
        self.assertContains(response, "2 ta sotuv")
        self.assertContains(response, "2 ta to&#x27;lov")
        self.assertContains(response, "240,000 so&#x27;m qarz")
        self.assertContains(response, "500,000 so&#x27;m avans")
        # Opening the dialog deletes nothing
        self.assertTrue(Client.objects.filter(pk=buyer.pk).exists())

    def test_audit_line_keeps_what_was_on_the_account(self):
        buyer, _, _ = self._owing_client_with_advance()
        self.client.force_login(self.admin)
        self.client.post(reverse("client_delete", args=[buyer.pk]))
        entry = AuditLog.objects.get(target_type="Mijoz", action=AuditLog.Action.DELETE)
        self.assertIn("Qarzdor mijoz", entry.summary)
        self.assertIn("240,000 so'm qarz", entry.summary)
        self.assertIn("500,000 so'm avans", entry.summary)

    def test_empty_client_dialog_has_no_money_warning(self):
        buyer = Client.objects.create(name="Bo'sh mijoz", owner=self.sales1)
        self.client.force_login(self.admin)
        response = self.client.get(reverse("client_delete", args=[buyer.pk]))
        self.assertNotContains(response, "qayta hisoblanadi")

    def test_only_admin_can_delete_a_client(self):
        # Deleting a client deletes their sales, and sales are admin-only — so not
        # even the seller who owns the client, nor a manager, may do it.
        for user in (self.sales1, self.manager):
            self.client.force_login(user)
            url = reverse("client_delete", args=[self.client1.pk])
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(self.client.post(url).status_code, 403)
        self.assertTrue(Client.objects.filter(pk=self.client1.pk).exists())
        self.assertTrue(Sale.objects.filter(pk=self.sale1.pk).exists())


class AuditCoverageTests(BaseSetup):
    """Amallar tarixi is meant to hold EVERY operation, not only the ones that move
    money: a renamed client, a re-priced product, a stock correction and a new login
    account all decide what the money does next."""

    def setUp(self):
        self.client.force_login(self.admin)

    def logged(self, target_type):
        return [
            log.summary for log in AuditLog.objects.filter(target_type=target_type)
        ]

    def test_client_create_edit_delete_are_recorded(self):
        self.client.post(
            reverse("client_create"), {"name": "Yangi mijoz", "owner": self.sales1.pk}
        )
        client = Client.objects.get(name="Yangi mijoz")
        self.client.post(
            reverse("client_edit", args=[client.pk]),
            {"name": "Tuzatilgan mijoz", "owner": self.sales1.pk},
        )
        self.client.post(reverse("client_delete", args=[client.pk]))
        actions = list(
            AuditLog.objects.filter(target_type="Mijoz").values_list("action", flat=True)
        )
        self.assertEqual(
            sorted(actions),
            sorted([AuditLog.Action.CREATE, AuditLog.Action.UPDATE, AuditLog.Action.DELETE]),
        )
        # The edit says what changed, not merely that something did
        edit = AuditLog.objects.get(target_type="Mijoz", action=AuditLog.Action.UPDATE)
        self.assertIn("Tuzatilgan mijoz", edit.summary)

    def test_product_price_change_is_recorded_with_both_figures(self):
        self.client.post(
            reverse("product_edit", args=[self.product.pk]),
            {
                "name": self.product.name, "sku": self.product.sku,
                "price": "9000", "cost_price": self.product.cost_price,
            },
        )
        summary = self.logged("Mahsulot")[0]
        self.assertIn("narx", summary)
        self.assertIn("9,000", summary.replace(" ", ","))

    def test_stock_entry_and_correction_are_recorded(self):
        self.client.post(
            reverse("stock_entry_create", args=[self.product.pk]),
            {
                "date": timezone.localdate().isoformat(),
                "quantity_kg": "25", "note": "Ishlab chiqarishdan",
            },
        )
        self.client.post(
            reverse("stock_adjust", args=[self.product.pk]), {"quantity": "10", "note": ""}
        )
        kinds = set(
            AuditLog.objects.filter(target_type="Ombor").values_list("action", flat=True)
        )
        self.assertEqual(kinds, {AuditLog.Action.CREATE, AuditLog.Action.UPDATE})

    def test_user_account_changes_are_recorded(self):
        self.client.post(
            reverse("user_create"),
            {
                "username": "yangi", "first_name": "Yangi", "last_name": "Xodim",
                "role": "sales", "password1": "juda-uzun-parol-9", "password2": "juda-uzun-parol-9",
            },
        )
        created = User.objects.get(username="yangi")
        self.client.post(
            reverse("user_edit", args=[created.pk]),
            {
                "username": "yangi", "first_name": "Yangi", "last_name": "Xodim",
                "email": "", "phone": "", "role": "manager", "is_active": "on",
            },
        )
        summaries = self.logged("Foydalanuvchi")
        self.assertEqual(len(summaries), 2)
        self.assertTrue(any("Menejer" in s for s in summaries))  # the role change

    def rows(self):
        return list(self.client.get(reverse("audit_list")).context["page"].object_list)

    def test_line_links_to_where_the_action_happened(self):
        AuditLog.record(
            self.admin, AuditLog.Action.CREATE, "Sotuv", self.sale1.pk, "Sotuv yozildi"
        )
        AuditLog.record(
            self.admin, AuditLog.Action.CREATE, "Mijoz", self.client1.pk,
            f"{self.client1.name} qo'shildi",
        )
        links = {log.target_type: log.link for log in self.rows()}
        self.assertEqual(links["Sotuv"], reverse("sale_detail", args=[self.sale1.pk]))
        self.assertEqual(
            links["Mijoz"], reverse("client_history", args=[self.client1.pk])
        )
        self.assertEqual(self.client.get(links["Sotuv"]).status_code, 200)

    def test_deleted_records_have_nowhere_to_go(self):
        """The line survives, the thing it happened to does not — so it stays plain."""
        AuditLog.record(
            self.admin, AuditLog.Action.DELETE, "Sotuv", self.sale1.pk, "Sotuv o'chirildi"
        )
        self.assertIsNone(self.rows()[0].link)

    def test_payment_line_follows_the_name_in_its_own_text(self):
        """A payment is filed under what the money was about — sometimes the client,
        sometimes the sale. The id alone cannot say which, so the client named in the
        line decides; an id that matches neither gets no link at all."""
        AuditLog.record(
            self.admin, AuditLog.Action.PAYMENT, "To'lov", self.client1.pk,
            f"Mijoz {self.client1.name} qarz to'lovi — 100 000 so'm",
        )
        # An id that belongs to a sale and to no client, so only the sale can match
        sale = self.sale1
        while Client.objects.filter(pk=sale.pk).exists():
            sale = make_sale(self.client1, self.sales1, self.product)
        AuditLog.record(
            self.admin, AuditLog.Action.PAYMENT, "To'lov", sale.pk,
            f"Mijoz {sale.client.name} to'lovi — 50 000 so'm",
        )
        # An id that belongs to somebody else entirely: better plain than wrong
        AuditLog.record(
            self.admin, AuditLog.Action.PAYMENT, "To'lov", self.client2.pk,
            "Nomsiz to'lov — 10 000 so'm",
        )
        by_summary = {log.summary: log.link for log in self.rows()}
        self.assertEqual(
            by_summary[f"Mijoz {self.client1.name} qarz to'lovi — 100 000 so'm"],
            reverse("client_history", args=[self.client1.pk]),
        )
        self.assertEqual(
            by_summary[f"Mijoz {sale.client.name} to'lovi — 50 000 so'm"],
            reverse("sale_detail", args=[sale.pk]),
        )
        self.assertIsNone(by_summary["Nomsiz to'lov — 10 000 so'm"])

    def test_export_downloads_the_filtered_trail(self):
        AuditLog.record(self.admin, AuditLog.Action.CREATE, "Sotuv", 1, "Test yozuvi")
        response = self.client.get(reverse("audit_export"), {"q": "Test"})
        rows = read_xlsx(response)
        self.assertEqual(rows[0][0], "Sana")
        self.assertEqual([r[6] for r in rows[1:]], ["Test yozuvi"])


class AuditFilterTests(BaseSetup):
    """Amallar tarixi is filterable by who acted, which action and a date
    window — the trail only grows, so an entry must stay findable."""

    def test_filter_combinations_render(self):
        base = reverse("audit_list")
        self.client.force_login(self.admin)
        urls = [
            base,
            f"{base}?q=paket",
            f"{base}?rep={self.sales1.pk}",
            f"{base}?action=payment",
            f"{base}?dan=2026-01-01&gacha=2026-12-31",
            f"{base}?dan=2026-12-31&gacha=2026-01-01",  # reversed bounds get swapped
            f"{base}?action=bogus&rep=999",             # junk is ignored, not a crash
        ]
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_page_opens_on_the_whole_history(self):
        """The kassa's date control, but this page is a full history: it opens with no
        window at all, or a day's slice would hide almost everything."""
        old = AuditLog.record(self.admin, AuditLog.Action.CREATE, "Sotuv", 1, "Eski")
        AuditLog.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=40)
        )
        AuditLog.record(self.admin, AuditLog.Action.CREATE, "Sotuv", 2, "Bugungi")
        self.client.force_login(self.admin)
        page = self.client.get(reverse("audit_list"))
        self.assertTrue(page.context["is_all"])
        self.assertIsNone(page.context["date_from"])
        self.assertEqual(
            {log.summary for log in page.context["page"].object_list},
            {"Eski", "Bugungi"},
        )

    def test_picking_today_narrows_to_today(self):
        old = AuditLog.record(self.admin, AuditLog.Action.CREATE, "Sotuv", 1, "Eski")
        AuditLog.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=40)
        )
        AuditLog.record(self.admin, AuditLog.Action.CREATE, "Sotuv", 2, "Bugungi")
        today = timezone.localdate().isoformat()
        self.client.force_login(self.admin)
        page = self.client.get(reverse("audit_list"), {"dan": today, "gacha": today})
        self.assertFalse(page.context["is_all"])
        self.assertTrue(page.context["is_today"])
        self.assertEqual(
            [log.summary for log in page.context["page"].object_list], ["Bugungi"]
        )

    def test_action_filter_narrows_to_one_action(self):
        AuditLog.record(self.admin, AuditLog.Action.CREATE, "Sotuv", 1, "yaratildi")
        AuditLog.record(self.admin, AuditLog.Action.PAYMENT, "To'lov", 2, "to'landi")
        self.client.force_login(self.admin)
        page = self.client.get(f"{reverse('audit_list')}?action=payment").context["page"]
        self.assertEqual({log.action for log in page.object_list}, {AuditLog.Action.PAYMENT})

    def test_search_matches_the_summary_text(self):
        AuditLog.record(self.admin, AuditLog.Action.CREATE, "Sotuv", 1, "Mijoz A uchun")
        AuditLog.record(self.admin, AuditLog.Action.CREATE, "Sotuv", 2, "Mijoz B uchun")
        self.client.force_login(self.admin)
        page = self.client.get(f"{reverse('audit_list')}?q=Mijoz A").context["page"]
        self.assertEqual([log.summary for log in page.object_list], ["Mijoz A uchun"])

    def test_seller_cannot_widen_scope_with_the_rep_filter(self):
        AuditLog.record(self.admin, AuditLog.Action.CREATE, "Sotuv", 1, "Admin ishi")
        AuditLog.record(self.sales1, AuditLog.Action.CREATE, "Sotuv", 2, "Sotuvchi ishi")
        self.client.force_login(self.sales1)
        page = self.client.get(
            f"{reverse('audit_list')}?rep={self.admin.pk}"
        ).context["page"]
        self.assertEqual([log.user for log in page.object_list], [self.sales1])


class ProductFacetFilterTests(BaseSetup):
    """The catalogue filters slice a "{size}-{micron}-{colour}" SKU."""

    PAKET_SKUS = ["1,5m-01-oq", "1,5m-015-oq", "2m-01-qora", "6m-08-novot"]

    def setUp(self):
        for sku in self.PAKET_SKUS:
            Product.objects.create(name=sku, sku=sku, price=0, cost_price=0)
        self.client.force_login(self.admin)

    def found(self, query):
        page = self.client.get(f"{reverse('product_list')}?{query}").context["page"]
        return {p.sku for p in page.object_list}

    def test_micron_01_does_not_drag_in_015(self):
        self.assertEqual(self.found("micron=01"), {"1,5m-01-oq", "2m-01-qora"})
        self.assertEqual(self.found("micron=015"), {"1,5m-015-oq"})

    def test_size_and_colour_select_their_own(self):
        self.assertEqual(self.found("size=1,5m"), {"1,5m-01-oq", "1,5m-015-oq"})
        self.assertEqual(self.found("color=oq"), {"1,5m-01-oq", "1,5m-015-oq"})

    def test_facets_combine(self):
        self.assertEqual(self.found("size=1,5m&micron=01&color=oq"), {"1,5m-01-oq"})

    def test_unknown_facet_value_is_ignored(self):
        # Better to show the whole catalogue than a silently empty page
        self.assertTrue(set(self.PAKET_SKUS) <= self.found("micron=bogus"))


class OmborExportTests(BaseSetup):
    """The sold-goods .xlsx — the sheet a production-vs-sold sverka is built from."""

    def test_export_lists_sold_kg_for_every_seller(self):
        self.client.force_login(self.admin)
        rows = read_xlsx(self.client.get(reverse("ombor_export")))
        self.assertEqual(rows[0], (
            "Mahsulot", "SKU", "Sotuvlar soni", "Sotilgan (kg)", "Qaytgan (kg)", "Sof sotilgan (kg)",
        ))
        by_sku = {r[1]: r for r in rows[1:]}
        # BaseSetup sells 10 kg through each of the two sellers
        self.assertEqual(by_sku[self.product.sku][3], 20.0)

    def test_export_carries_returned_and_net_kg(self):
        sale = Sale.objects.filter(sales_rep=self.sales1, items__product=self.product).first()
        Return.objects.create(
            sale_item=sale.items.filter(product=self.product).first(),
            weight=Decimal("3"), created_by=self.sales1,
        )
        self.client.force_login(self.admin)
        rows = read_xlsx(self.client.get(reverse("ombor_export")))
        row = {r[1]: r for r in rows[1:]}[self.product.sku]
        self.assertEqual(row[3:6], (20.0, 3.0, 17.0))

    def test_export_is_scoped_to_the_seller_who_downloads_it(self):
        self.client.force_login(self.sales1)
        rows = read_xlsx(self.client.get(reverse("ombor_export")))
        by_sku = {r[1]: r for r in rows[1:]}
        self.assertEqual(by_sku[self.product.sku][3], 10.0)


class SalePriceCorrectionTests(BaseSetup):
    """Correcting a price that was typed wrong and only caught after the client paid.

    The goods stay with the client, so a Return is the wrong instrument — this is the
    other event: the sale total drops, and the difference the client has already handed
    over becomes theirs, either as credit or as cash back."""

    def _edit(self, sale, price, cost="18000", weight="10", settlement=None):
        item = sale.items.first()
        data = {
            "date": sale.date.isoformat(),
            "client": sale.client.pk,
            "debt_days": str((sale.debt_deadline - sale.date).days),
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "1",
            "items-MIN_NUM_FORMS": "1",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-id": item.pk,
            "items-0-product": self.product.pk,
            "items-0-dimension": "kg",
            "items-0-weight": weight,
            "items-0-price": price,
            "items-0-cost_price": cost,
        }
        if settlement:
            data["overpay_settlement"] = settlement
        return self.client.post(reverse("sale_edit", args=[sale.pk]), data)

    def _remaining(self, sale):
        return Sale.objects.filter(pk=sale.pk).with_balance()[0].remaining

    def _settlements(self, sale):
        return Payment.objects.filter(
            sale=sale,
            kind__in=(Payment.Kind.ADJUST_CREDIT, Payment.Kind.ADJUST_REFUND),
        )

    def test_nothing_is_saved_until_the_question_is_answered(self):
        # 10 kg x 24 000 = 240 000, paid in full. Dropping to 18 000 leaves the client
        # 60 000 over-paid — the edit must stop and ask, not guess.
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.admin)
        till = seller_cash_on_hand(self.sales1)
        response = self._edit(sale, "18000")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "overpay_settlement")
        self.assertEqual(sale.items.get().price, Decimal("24000"))
        self.assertFalse(self._settlements(sale).exists())
        self.assertEqual(seller_cash_on_hand(self.sales1), till)

    def test_advance_route_leaves_the_cash_in_the_till(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.admin)
        till = seller_cash_on_hand(self.sales1)
        self._edit(sale, "18000", settlement="advance")
        self.assertEqual(sale.items.get().price, Decimal("18000"))
        self.assertEqual(sale.settled_amount, Decimal("60000"))
        # The receipt lands back on zero rather than reading as over-paid.
        self.assertEqual(self._remaining(sale), Decimal("0"))
        self.assertEqual(sale.debt_remaining, Decimal("0"))
        # No cash moved — it was only relabelled as the client's credit.
        self.assertEqual(seller_cash_on_hand(self.sales1), till)
        self.assertEqual(
            client_advance_balance(self.client1, self.sales1), Decimal("60000")
        )

    def test_refund_route_takes_the_cash_out_of_the_till(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.admin)
        till = seller_cash_on_hand(self.sales1)
        self._edit(sale, "18000", settlement="refund")
        self.assertEqual(sale.settled_amount, Decimal("60000"))
        self.assertEqual(self._remaining(sale), Decimal("0"))
        self.assertEqual(till - seller_cash_on_hand(self.sales1), Decimal("60000"))
        # Cash went back to the client, so nothing is held as credit.
        self.assertEqual(client_advance_balance(self.client1, self.sales1), Decimal("0"))

    def test_cash_refund_is_blocked_when_the_till_is_short(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.admin)
        Expense.objects.create(
            amount=seller_cash_on_hand(self.sales1) - Decimal("5000"),
            category="Boshqa", date=timezone.localdate(), created_by=self.sales1,
        )
        response = self._edit(sale, "18000", settlement="refund")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "kassada pul yetarli emas")
        # The whole edit is refused, not half-applied.
        self.assertEqual(sale.items.get().price, Decimal("24000"))
        self.assertFalse(self._settlements(sale).exists())

    def test_credit_settles_the_clients_other_open_debts(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        other = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        self.client.force_login(self.admin)
        self._edit(sale, "18000", settlement="advance")
        # 240 000 owed on the other receipt, 60 000 of credit lands on it.
        self.assertEqual(self._remaining(other), Decimal("180000"))
        self.assertEqual(client_advance_balance(self.client1, self.sales1), Decimal("0"))

    def test_correction_never_counts_as_till_income(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.admin)
        before = Payment.objects.till_income().count()
        self._edit(sale, "18000", settlement="advance")
        self.assertTrue(self._settlements(sale).exists())
        # The settlement row must stay out of income — that money is already counted
        # once, from the original payment.
        self.assertEqual(Payment.objects.till_income().count(), before)

    def test_raising_the_price_needs_no_question(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.admin)
        response = self._edit(sale, "30000")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(sale.items.get().price, Decimal("30000"))
        self.assertFalse(self._settlements(sale).exists())
        self.assertEqual(self._remaining(sale), Decimal("60000"))  # now owes more

    def test_dropping_the_weight_warns_that_a_return_may_be_meant(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.admin)
        response = self._edit(sale, "24000", weight="8")
        self.assertContains(response, "Qaytarish")
        # Still allowed, just flagged — the seller decides which event it was.
        self._edit(sale, "24000", weight="8", settlement="advance")
        self.assertEqual(sale.items.get().weight, Decimal("8"))

    def test_correction_settles_on_top_of_an_existing_return(self):
        sale = make_sale(self.client1, self.sales1, self.product)  # 240 000, paid
        self.client.force_login(self.admin)
        self.client.post(
            reverse("sale_return", args=[sale.pk]),
            {"sale_item": sale.items.first().pk, "weight": "2", "restock": "on"},
        )  # 48 000 of goods back, parked as credit
        # Re-price the line at 18 000: 180 000 sold less the 48 000 returned = 132 000
        # owed, against 240 000 paid less the 48 000 already credited back = 192 000.
        # The return keeps the price it was taken back at — correcting the sale does
        # not restate goods that have already physically moved.
        self._edit(sale, "18000", settlement="advance")
        self.assertEqual(self._remaining(sale), Decimal("0"))
        self.assertEqual(self._settlements(sale).get().amount, Decimal("60000"))
        # 48 000 from the return + 60 000 from the correction.
        self.assertEqual(
            client_advance_balance(self.client1, self.sales1), Decimal("108000")
        )

    def test_deleting_a_corrected_sale_reclaims_the_spent_credit(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        other = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        self.client.force_login(self.admin)
        self._edit(sale, "18000", settlement="advance")
        self.assertEqual(self._remaining(other), Decimal("180000"))
        self.client.post(reverse("sale_delete", args=[sale.pk]))
        # The credit went with the sale, so the other receipt owes the full sum again.
        self.assertEqual(self._remaining(other), Decimal("240000"))
        self.assertEqual(client_advance_balance(self.client1, self.sales1), Decimal("0"))

    def test_correction_is_audited_with_where_the_money_went(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.admin)
        self._edit(sale, "18000", settlement="advance")
        entry = AuditLog.objects.filter(action="update", target_id=sale.pk).latest("pk")
        self.assertIn("avansga", entry.summary)

    def test_sale_detail_shows_the_correction_without_any_return(self):
        sale = make_sale(self.client1, self.sales1, self.product)
        self.client.force_login(self.admin)
        self._edit(sale, "18000", settlement="refund")
        response = self.client.get(reverse("sale_detail", args=[sale.pk]))
        self.assertContains(response, "Mijozga qaytarilgan pul")
        self.assertContains(response, "Narx tuzatildi")


class OpeningDebtEditTests(BaseSetup):
    """Setting a client's carried-over pre-CRM debt from the app.

    These balances only ever arrived through the import commands, so a wrong old ledger
    could not be put right without a shell. The seller types the sum they were told to
    add (or subtract) — a delta — and the form works out the new total."""

    def _opening(self, client, amount, paid=None, date=None):
        sale = Sale.objects.create(
            client=client, sales_rep=client.owner,
            date=date or timezone.localdate() - timedelta(days=30),
            debt_deadline=(date or timezone.localdate() - timedelta(days=30))
            + timedelta(days=7),
            is_opening=True, opening_amount=Decimal(amount),
        )
        if paid:
            Payment.objects.create(
                sale=sale, client=client, amount=Decimal(paid),
                method=Payment.Method.CASH, kind=Payment.Kind.DEBT,
                date=sale.date, created_by=client.owner,
            )
        return sale

    def _post(self, client, amount, operation="add", date=None):
        return self.client.post(
            reverse("client_opening_debt", args=[client.pk]),
            {
                "operation": operation,
                "amount": amount,
                "date": (date or timezone.localdate()).isoformat(),
            },
        )

    def _remaining(self, sale):
        return Sale.objects.filter(pk=sale.pk).with_balance()[0].remaining

    def _client_debt(self, client):
        return sum(
            (s.remaining for s in Sale.objects.filter(client=client).with_balance()),
            Decimal("0"),
        )

    def test_adding_a_sum_lifts_what_the_client_owes(self):
        opening = self._opening(self.client1, "1000000")
        self.client.force_login(self.sales1)
        # The seller types what they were told to add, not the new total.
        response = self._post(self.client1, "500000")
        self.assertEqual(response.status_code, 302)
        opening.refresh_from_db()
        self.assertEqual(opening.opening_amount, Decimal("1500000"))
        self.assertEqual(self._remaining(opening), Decimal("1500000"))

    def test_subtracting_a_sum_reduces_what_the_client_owes(self):
        opening = self._opening(self.client1, "1000000")
        self.client.force_login(self.sales1)
        self._post(self.client1, "600000", operation="subtract")
        opening.refresh_from_db()
        self.assertEqual(opening.opening_amount, Decimal("400000"))
        self.assertEqual(self._remaining(opening), Decimal("400000"))

    def test_cannot_subtract_below_what_has_already_been_paid_on_it(self):
        opening = self._opening(self.client1, "1000000", paid="600000")
        self.client.force_login(self.sales1)
        response = self._post(self.client1, "500000", operation="subtract")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "kam qilib")
        opening.refresh_from_db()
        self.assertEqual(opening.opening_amount, Decimal("1000000"))

    def test_can_subtract_exactly_down_to_what_has_been_paid(self):
        opening = self._opening(self.client1, "1000000", paid="600000")
        self.client.force_login(self.sales1)
        self._post(self.client1, "400000", operation="subtract")
        opening.refresh_from_db()
        self.assertEqual(opening.opening_amount, Decimal("600000"))
        self.assertEqual(self._remaining(opening), Decimal("0"))

    def test_creates_the_balance_when_the_client_has_none(self):
        self.assertFalse(Sale.objects.filter(client=self.client1, is_opening=True).exists())
        self.client.force_login(self.sales1)
        self._post(self.client1, "750000")
        opening = Sale.objects.get(client=self.client1, is_opening=True)
        self.assertEqual(opening.opening_amount, Decimal("750000"))
        self.assertEqual(opening.sales_rep, self.client1.owner)
        # No line items — an opening balance carries no goods.
        self.assertEqual(opening.items.count(), 0)

    def test_opening_debt_never_touches_revenue_or_profit(self):
        self.client.force_login(self.sales1)
        before = Sale.objects.with_totals().aggregate(s=Sum("total"))["s"]
        self._post(self.client1, "5000000")
        after = Sale.objects.with_totals().aggregate(s=Sum("total"))["s"]
        self.assertEqual(after, before)

    def test_a_future_date_is_refused(self):
        self._opening(self.client1, "1000000")
        self.client.force_login(self.sales1)
        response = self._post(
            self.client1, "200000", date=timezone.localdate() + timedelta(days=3)
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "kelajakda")

    def test_moving_the_date_carries_the_deadline_with_it(self):
        start = timezone.localdate() - timedelta(days=30)
        opening = self._opening(self.client1, "1000000", date=start)
        window = opening.debt_deadline - opening.date
        self.client.force_login(self.sales1)
        self._post(self.client1, "100000", date=start + timedelta(days=10))
        opening.refresh_from_db()
        # The terms stay the same length, so how overdue the client is is not restated.
        self.assertEqual(opening.debt_deadline - opening.date, window)

    def test_raising_it_soaks_up_credit_the_client_is_holding(self):
        self.client.force_login(self.sales1)
        Payment.objects.create(
            client=self.client1, amount=Decimal("300000"),
            method=Payment.Method.CASH, kind=Payment.Kind.ADVANCE_IN,
            date=timezone.localdate(), created_by=self.sales1,
        )
        self.assertEqual(
            client_advance_balance(self.client1, self.sales1), Decimal("300000")
        )
        self._post(self.client1, "1000000")
        opening = Sale.objects.get(client=self.client1, is_opening=True)
        # The held credit lands on the new receivable instead of sitting idle.
        self.assertEqual(self._remaining(opening), Decimal("700000"))
        self.assertEqual(client_advance_balance(self.client1, self.sales1), Decimal("0"))

    def test_change_is_audited_with_the_before_and_after(self):
        self._opening(self.client1, "1000000")
        self.client.force_login(self.sales1)
        self._post(self.client1, "500000")
        entry = AuditLog.objects.filter(action="update").latest("pk")
        self.assertIn("1,000,000", entry.summary)
        self.assertIn("1,500,000", entry.summary)

    def test_a_seller_cannot_touch_another_sellers_client(self):
        self._opening(self.client2, "1000000")  # client2 belongs to sales2
        self.client.force_login(self.sales1)
        response = self._post(self.client2, "9000000")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            Sale.objects.get(client=self.client2, is_opening=True).opening_amount,
            Decimal("1000000"),
        )

    def test_form_shows_the_current_figure_and_leaves_the_sum_empty(self):
        self._opening(self.client1, "1234000")
        self.client.force_login(self.sales1)
        response = self.client.get(
            reverse("client_opening_debt", args=[self.client1.pk])
        )
        self.assertEqual(response.status_code, 200)
        # The current balance is shown (and handed to the live preview) …
        self.assertContains(response, "1234000")
        self.assertContains(response, 'data-current="1234000.00"')
        # … but the sum box starts blank: it is what to ADD, not the total.
        self.assertNotContains(response, 'name="amount" value=')
        # Adding is the default; subtracting has to be chosen deliberately.
        self.assertContains(response, 'id="id_operation_0" checked')

    def test_a_sum_of_zero_is_refused(self):
        opening = self._opening(self.client1, "1000000")
        self.client.force_login(self.sales1)
        response = self._post(self.client1, "0")
        self.assertEqual(response.status_code, 200)
        opening.refresh_from_db()
        self.assertEqual(opening.opening_amount, Decimal("1000000"))

    def test_client_history_links_to_the_form(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("client_history", args=[self.client1.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, reverse("client_opening_debt", args=[self.client1.pk])
        )

    def test_debt_page_links_to_the_form(self):
        # The debt page is where the opening row is actually looked at, so the edit
        # has to be reachable from there — the sale form cannot open it (no items).
        self._opening(self.client1, "1000000")
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("debt_client", args=[self.client1.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, reverse("client_opening_debt", args=[self.client1.pk]), count=2
        )


class DebtorAddTests(BaseSetup):
    """Putting a client on the debtors list from the Qarzlar page.

    The debt predates the CRM — or the goods went out with no receipt kept — so WHAT
    was taken is unknown. There is nothing to write a sale from, and the sum is stored
    as an opening balance: a receipt with no line items, which lifts the receivable
    without inventing kilograms for the revenue and profit reports."""

    def _post(self, client, amount, date=None, days=None):
        data = {
            "client": client.pk,
            "amount": amount,
            "date": (date or timezone.localdate()).isoformat(),
        }
        if days is not None:
            data["debt_days"] = days
        return self.client.post(reverse("debtor_add"), data)

    def _opening(self, client):
        return Sale.objects.filter(client=client, is_opening=True).order_by("pk").first()

    def _remaining(self, sale):
        return Sale.objects.filter(pk=sale.pk).with_balance()[0].remaining

    def test_the_sum_lands_as_an_opening_balance_with_no_goods_behind_it(self):
        self.client.force_login(self.sales1)
        response = self._post(self.client1, "1500000")
        self.assertEqual(response.status_code, 302)
        opening = self._opening(self.client1)
        self.assertEqual(opening.opening_amount, Decimal("1500000"))
        self.assertEqual(self._remaining(opening), Decimal("1500000"))
        # No line items: the goods behind an old debt are exactly what nobody knows.
        self.assertEqual(opening.items.count(), 0)
        self.assertEqual(opening.sales_rep, self.client1.owner)

    def test_the_client_shows_up_on_the_debt_list(self):
        self.client.force_login(self.sales1)
        self._post(self.client1, "800000")
        ctx = self.client.get(reverse("debt_list")).context
        rows = {g["client"]: g for g in ctx["debtors"]}
        self.assertIn(self.client1, rows)
        self.assertEqual(rows[self.client1]["remaining"], Decimal("800000"))

    def test_it_never_touches_revenue_or_profit(self):
        self.client.force_login(self.sales1)
        before = Sale.objects.with_totals().aggregate(s=Sum("total"))["s"]
        self._post(self.client1, "5000000")
        after = Sale.objects.with_totals().aggregate(s=Sum("total"))["s"]
        self.assertEqual(after, before)

    def test_a_client_who_already_owes_from_before_is_topped_up_not_overwritten(self):
        self.client.force_login(self.sales1)
        self._post(self.client1, "1000000")
        self._post(self.client1, "250000")
        # One balance per client, carrying both entries.
        self.assertEqual(
            Sale.objects.filter(client=self.client1, is_opening=True).count(), 1
        )
        self.assertEqual(self._opening(self.client1).opening_amount, Decimal("1250000"))

    def test_topping_up_says_what_the_figure_was_before(self):
        self.client.force_login(self.sales1)
        self._post(self.client1, "1000000")
        response = self._post(self.client1, "250000")
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertTrue(any("1,000,000" in m and "1,250,000" in m for m in messages))

    def test_the_term_decides_the_deadline(self):
        self.client.force_login(self.sales1)
        day = timezone.localdate() - timedelta(days=40)
        self._post(self.client1, "600000", date=day, days=30)
        opening = self._opening(self.client1)
        self.assertEqual(opening.date, day)
        self.assertEqual(opening.debt_deadline, day + timedelta(days=30))

    def test_a_blank_term_falls_back_to_the_default(self):
        self.client.force_login(self.sales1)
        day = timezone.localdate() - timedelta(days=5)
        self._post(self.client1, "600000", date=day)
        opening = self._opening(self.client1)
        self.assertEqual(
            opening.debt_deadline, day + timedelta(days=DEFAULT_DEBT_DAYS)
        )

    def test_a_future_date_is_refused(self):
        self.client.force_login(self.sales1)
        response = self._post(
            self.client1, "200000", date=timezone.localdate() + timedelta(days=3)
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "kelajakda")
        self.assertIsNone(self._opening(self.client1))

    def test_a_sum_of_zero_is_refused(self):
        self.client.force_login(self.sales1)
        response = self._post(self.client1, "0")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self._opening(self.client1))

    def test_a_seller_cannot_put_another_sellers_client_on_the_list(self):
        self.client.force_login(self.sales1)
        response = self._post(self.client2, "9000000")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self._opening(self.client2))

    def test_the_picker_offers_only_the_sellers_own_clients(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("debtor_add"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.client1.name)
        self.assertNotContains(response, self.client2.name)

    def test_an_admin_can_pick_any_sellers_client(self):
        self.client.force_login(self.admin)
        response = self._post(self.client2, "700000")
        self.assertEqual(response.status_code, 302)
        opening = self._opening(self.client2)
        self.assertEqual(opening.opening_amount, Decimal("700000"))
        # The debt stays with the seller who owns the client, not the admin typing it.
        self.assertEqual(opening.sales_rep, self.sales2)

    def test_the_picker_carries_the_balance_a_client_already_has(self):
        self.client.force_login(self.sales1)
        self._post(self.client1, "1000000")
        response = self.client.get(reverse("debtor_add"))
        # The warning in the form is driven by this attribute: entering the same old
        # debt twice should be visible before it is saved, not after.
        self.assertContains(response, 'data-opening="1000000.00"')

    def test_held_credit_settles_onto_the_new_debt(self):
        self.client.force_login(self.sales1)
        Payment.objects.create(
            client=self.client1, amount=Decimal("300000"),
            method=Payment.Method.CASH, kind=Payment.Kind.ADVANCE_IN,
            date=timezone.localdate(), created_by=self.sales1,
        )
        self._post(self.client1, "1000000")
        self.assertEqual(self._remaining(self._opening(self.client1)), Decimal("700000"))
        self.assertEqual(
            client_advance_balance(self.client1, self.sales1), Decimal("0")
        )

    def test_the_entry_is_audited(self):
        self.client.force_login(self.sales1)
        self._post(self.client1, "1500000")
        entry = AuditLog.objects.filter(action="create", target_type="Sotuv").latest("pk")
        self.assertIn(self.client1.name, entry.summary)
        self.assertIn("1,500,000", entry.summary)

    def test_the_debt_page_links_to_the_form(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("debt_list"))
        self.assertContains(response, reverse("debtor_add"))

    def test_it_opens_as_a_modal_and_can_add_the_client_too(self):
        self.client.force_login(self.sales1)
        response = self.client.get(
            reverse("debtor_add"), headers={"x-requested-with": "XMLHttpRequest"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "crm/_debtor_add_modal.html")
        # A debtor who is not in the CRM at all is added inside the same dialog,
        # through the quick-add the sale form already uses.
        self.assertContains(response, reverse("client_quick_create"))

    def test_an_invalid_modal_comes_back_with_the_errors(self):
        self.client.force_login(self.sales1)
        response = self.client.post(
            reverse("debtor_add"),
            {"client": self.client1.pk, "amount": "0",
             "date": timezone.localdate().isoformat()},
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        # 422 keeps the dialog open with the message in it instead of reloading.
        self.assertEqual(response.status_code, 422)
        self.assertIsNone(self._opening(self.client1))


class ProductionDebtAdjustTests(BaseSetup):
    """Admin corrections to what a seller owes production.

    The debt is otherwise derived from documents; this is the one term with none
    behind it, so it is admin-only, always reasoned, and never touches the till."""

    URL = "production_adjust_create"

    def _post(self, seller, amount, operation="add", reason="ledger", note="", date=None):
        return self.client.post(
            reverse(self.URL),
            {
                "seller": seller.pk,
                "operation": operation,
                "amount": amount,
                "reason": reason,
                "note": note,
                "date": (date or timezone.localdate()).isoformat(),
            },
        )

    def test_admin_can_raise_the_debt(self):
        self.client.force_login(self.admin)
        before = seller_production_debt(self.sales1)
        response = self._post(self.sales1, "5000000")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            seller_production_debt(self.sales1), before + Decimal("5000000")
        )

    def test_admin_can_lower_the_debt(self):
        self.client.force_login(self.admin)
        before = seller_production_debt(self.sales1)
        self._post(self.sales1, "2000000", operation="subtract")
        self.assertEqual(
            seller_production_debt(self.sales1), before - Decimal("2000000")
        )

    def test_correction_never_touches_the_till(self):
        self.client.force_login(self.admin)
        till = seller_cash_on_hand(self.sales1)
        self._post(self.sales1, "5000000")
        # This is the line the whole feature turns on: a remittance moves cash, a
        # correction only restates the debt.
        self.assertEqual(seller_cash_on_hand(self.sales1), till)

    def test_correction_never_touches_sales_or_profit(self):
        self.client.force_login(self.admin)
        sold = SaleItem.objects.aggregate(s=Sum(COST))["s"]
        self._post(self.sales1, "5000000")
        self.assertEqual(SaleItem.objects.aggregate(s=Sum(COST))["s"], sold)
        self.assertEqual(Sale.objects.count(), Sale.objects.count())

    def test_a_seller_cannot_correct_their_own_debt(self):
        self.client.force_login(self.sales1)
        before = seller_production_debt(self.sales1)
        response = self._post(self.sales1, "9000000", operation="subtract")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(seller_production_debt(self.sales1), before)

    def test_a_manager_cannot_correct_either(self):
        self.client.force_login(self.manager)
        response = self._post(self.sales1, "1000000")
        self.assertEqual(response.status_code, 403)

    def test_other_reason_demands_a_note(self):
        self.client.force_login(self.admin)
        before = seller_production_debt(self.sales1)
        response = self._post(self.sales1, "1000000", reason="other")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seller_production_debt(self.sales1), before)
        # …and goes through once the reason is actually written down.
        self._post(self.sales1, "1000000", reason="other", note="Sverka farqi")
        self.assertEqual(
            seller_production_debt(self.sales1), before + Decimal("1000000")
        )

    def test_steered_reasons_are_warned_about_but_allowed(self):
        # A forgotten handover really belongs in Topshirish; the form says so on the
        # page, but an admin who knows the old record is gone can still proceed.
        self.client.force_login(self.admin)
        response = self.client.get(reverse(self.URL))
        self.assertContains(response, "adjust-steer-map")
        self.assertContains(response, "Topshirish")
        before = seller_production_debt(self.sales1)
        self.assertEqual(self._post(self.sales1, "700000", reason="remittance").status_code, 302)
        self.assertEqual(
            seller_production_debt(self.sales1), before + Decimal("700000")
        )

    def test_zero_and_future_dates_are_refused(self):
        self.client.force_login(self.admin)
        before = seller_production_debt(self.sales1)
        self.assertEqual(self._post(self.sales1, "0").status_code, 200)
        self.assertEqual(
            self._post(
                self.sales1, "1000", date=timezone.localdate() + timedelta(days=2)
            ).status_code,
            200,
        )
        self.assertEqual(seller_production_debt(self.sales1), before)

    def test_correction_shows_in_the_kassa_seller_row(self):
        self.client.force_login(self.admin)
        self._post(self.sales1, "5000000")
        rows = {r["uid"]: r for r in _per_employee_kassa(
            timezone.localdate() - timedelta(days=1), timezone.localdate()
        )}
        row = rows[self.sales1.pk]
        self.assertEqual(row["adjusted"], Decimal("5000000"))
        self.assertEqual(
            row["production_debt"],
            row["opening_debt"] + row["sold_cost"] - row["remitted"] + Decimal("5000000"),
        )

    def test_correction_is_listed_separately_from_the_till_ledger(self):
        self.client.force_login(self.admin)
        self._post(self.sales1, "5000000", note="Sverka farqi")
        response = self.client.get(reverse("kassa"))
        self.assertContains(response, "Ishlab chiqarish qarzi tuzatishlari")
        self.assertContains(response, "Sverka farqi")
        # It must NOT be counted as money leaving the drawer.
        kinds = [r["kind"] for r in response.context["outflow_rows"]]
        self.assertNotIn("adjust", kinds)

    def test_voiding_a_correction_restores_the_debt(self):
        self.client.force_login(self.admin)
        before = seller_production_debt(self.sales1)
        self._post(self.sales1, "5000000")
        adj = ProductionAdjustment.objects.latest("pk")
        self.client.post(reverse("production_adjust_delete", args=[adj.pk]))
        self.assertFalse(ProductionAdjustment.objects.filter(pk=adj.pk).exists())
        self.assertEqual(seller_production_debt(self.sales1), before)

    def test_a_seller_cannot_void_a_correction(self):
        self.client.force_login(self.admin)
        self._post(self.sales1, "5000000")
        adj = ProductionAdjustment.objects.latest("pk")
        self.client.force_login(self.sales1)
        response = self.client.post(reverse("production_adjust_delete", args=[adj.pk]))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(ProductionAdjustment.objects.filter(pk=adj.pk).exists())

    def test_change_is_audited_with_the_reason(self):
        self.client.force_login(self.admin)
        self._post(self.sales1, "5000000", reason="ledger")
        entry = AuditLog.objects.latest("pk")
        self.assertIn("5,000,000", entry.summary)
        self.assertIn("Eski daftar", entry.summary)

    def test_user_list_shows_each_sellers_debt_and_the_action(self):
        self.client.force_login(self.admin)
        self._post(self.sales1, "5000000")
        response = self.client.get(reverse("user_list"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ishlab chiq. qarzi")
        self.assertContains(
            response, reverse("production_adjust_create") + f"?seller={self.sales1.pk}"
        )
        rows = {u.pk: u for u in response.context["users"]}
        self.assertEqual(
            rows[self.sales1.pk].production_debt, seller_production_debt(self.sales1)
        )
        # An admin owes production nothing — the column stays empty for them.
        self.assertIsNone(rows[self.admin.pk].production_debt)

    def test_only_admins_can_open_the_user_list(self):
        self.client.force_login(self.sales1)
        self.assertEqual(self.client.get(reverse("user_list")).status_code, 403)

    def test_withdrawable_profit_follows_the_corrected_debt(self):
        # Profit may only be handed up once production is covered, so a correction
        # has to move that ceiling too or the two figures disagree.
        self.client.force_login(self.admin)
        before = seller_withdrawable_profit(self.sales1)
        self._post(self.sales1, "1000000")
        self.assertEqual(
            seller_withdrawable_profit(self.sales1), before - Decimal("1000000")
        )


class AdvanceKassaChoiceTests(TestCase):
    """Whether an advance touches the till — asked when it is taken, changeable after,
    and asked again when it is removed.

    The old sverkas are full of money collected months ago that only reaches the CRM
    now. Booked as an ordinary advance it lands in today's kirim, so the day's income
    swells by cash nobody handed over; the only fix was to write the deposit and then
    go and correct the kassa by hand. And a deposit gets removed for two unrelated
    reasons — it was wrong, or the client took their money back — which must not share
    one button, because doing the second as a deletion rewrites the kirim of a day that
    was already counted."""

    @classmethod
    def setUpTestData(cls):
        cls.seller = User.objects.create_user(
            "t_advk_seller", password="x", role=User.Role.SALES
        )
        cls.buyer = Client.objects.create(name="Kassa avans mijoz", owner=cls.seller)
        cls.product = Product.objects.create(
            name="Kassa avans mahsulot", sku="ADVK-1",
            cost_price=Decimal("18000"), price=Decimal("24000"),
        )
        give_ombor(cls.seller, cls.product, kg="100000")

    def _deposit(self, amount, to_kassa=AdvanceForm.IN_KASSA):
        self.client.force_login(self.seller)
        response = self.client.post(
            reverse("client_advance_pay", args=[self.buyer.pk]),
            {
                "amount": str(amount),
                "method": Payment.Method.CASH,
                "currency": Payment.Currency.UZS,
                "to_kassa": to_kassa,
            },
        )
        self.assertEqual(response.status_code, 302)
        return Payment.objects.filter(kind=Payment.Kind.ADVANCE_IN).latest("pk")

    def _sale(self, weight="10", price="24000"):
        self.client.force_login(self.seller)
        data = sale_post(self.buyer.pk, [one_item(self.product, weight=weight, price=price)])
        self.assertEqual(self.client.post(reverse("sale_create"), data).status_code, 302)
        return Sale.objects.latest("created_at")

    def _remove(self, payment, **extra):
        self.client.force_login(self.seller)
        data = {"mode": AdvanceRemoveForm.CASH_OUT}
        data.update(extra)
        return self.client.post(reverse("advance_delete", args=[payment.pk]), data)

    def _balance(self):
        return client_advance_balance(self.buyer, self.seller)

    # --- taking one in ---------------------------------------------------------

    def test_advance_kept_out_of_the_till_still_credits_the_client(self):
        deposit = self._deposit("1000000", to_kassa=AdvanceForm.OUT_OF_KASSA)
        self.assertTrue(deposit.is_opening)
        # The client holds the credit exactly as they would either way...
        self.assertEqual(self._balance(), Decimal("1000000"))
        # ...but the drawer never saw the money, so it must not read as cash on hand.
        self.assertEqual(seller_cash_on_hand(self.seller), Decimal("0"))

    def test_an_ordinary_advance_still_lands_in_the_till(self):
        self._deposit("1000000")
        self.assertEqual(seller_cash_on_hand(self.seller), Decimal("1000000"))

    def test_a_till_free_advance_still_settles_open_debt(self):
        sale = make_sale(self.buyer, self.seller, self.product, is_debt=True)  # 240 000
        self._deposit("300000", to_kassa=AdvanceForm.OUT_OF_KASSA)
        sale.refresh_from_db()
        # Where the cash sits says nothing about what the client owes.
        self.assertEqual(sale.debt_remaining, Decimal("0"))
        self.assertEqual(self._balance(), Decimal("60000"))

    def test_a_till_free_advance_stays_off_the_kassa_ledger(self):
        self._deposit("500000", to_kassa=AdvanceForm.OUT_OF_KASSA)
        self.client.force_login(self.seller)
        response = self.client.get(reverse("kassa"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Kassa avans mijoz")

    def test_the_till_answer_is_written_to_the_audit_log(self):
        self._deposit("500000", to_kassa=AdvanceForm.OUT_OF_KASSA)
        entry = AuditLog.objects.filter(action="payment").latest("pk")
        self.assertIn("kassaga kirim qilinmadi", entry.summary)

    # --- fixing one afterwards -------------------------------------------------

    def test_a_deposit_can_be_taken_back_out_of_the_till(self):
        deposit = self._deposit("500000")
        self.assertEqual(seller_cash_on_hand(self.seller), Decimal("500000"))
        self.client.force_login(self.seller)
        response = self.client.post(
            reverse("advance_edit", args=[deposit.pk]),
            {
                "amount": "500000",
                "method": Payment.Method.CASH,
                "currency": Payment.Currency.UZS,
                "to_kassa": AdvanceForm.OUT_OF_KASSA,
            },
        )
        self.assertEqual(response.status_code, 302)
        deposit.refresh_from_db()
        self.assertTrue(deposit.is_opening)
        self.assertEqual(seller_cash_on_hand(self.seller), Decimal("0"))
        # Only where the cash is said to be changed — the credit is untouched.
        self.assertEqual(self._balance(), Decimal("500000"))

    def test_a_till_free_deposit_can_be_put_back_into_the_till(self):
        deposit = self._deposit("500000", to_kassa=AdvanceForm.OUT_OF_KASSA)
        self.client.force_login(self.seller)
        self.client.post(
            reverse("advance_edit", args=[deposit.pk]),
            {
                "amount": "500000",
                "method": Payment.Method.CASH,
                "currency": Payment.Currency.UZS,
                "to_kassa": AdvanceForm.IN_KASSA,
            },
        )
        deposit.refresh_from_db()
        self.assertFalse(deposit.is_opening)
        self.assertEqual(seller_cash_on_hand(self.seller), Decimal("500000"))

    def test_the_edit_form_opens_on_the_answer_already_stored(self):
        deposit = self._deposit("500000", to_kassa=AdvanceForm.OUT_OF_KASSA)
        self.client.force_login(self.seller)
        response = self.client.get(reverse("advance_edit", args=[deposit.pk]))
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertEqual(form.initial["to_kassa"], AdvanceForm.OUT_OF_KASSA)

    # --- giving the money back -------------------------------------------------

    def test_returning_the_money_leaves_the_deposit_standing(self):
        deposit = self._deposit("1000000")
        response = self._remove(deposit, amount="1000000")
        self.assertEqual(response.status_code, 302)
        # The cash really did arrive on its own day, so that kirim stays put...
        deposit.refresh_from_db()
        self.assertFalse(deposit.is_opening)
        # ...and the money going back is its own row on the day it left.
        out = Payment.objects.get(kind=Payment.Kind.ADVANCE_OUT)
        self.assertEqual(out.amount, Decimal("1000000"))
        self.assertEqual(out.client, self.buyer)
        self.assertEqual(out.created_by, self.seller)

    def test_returning_the_money_empties_the_credit_and_the_till(self):
        deposit = self._deposit("1000000")
        self._remove(deposit, amount="1000000")
        self.assertEqual(self._balance(), Decimal("0"))
        self.assertEqual(seller_cash_on_hand(self.seller), Decimal("0"))

    def test_part_of_an_advance_can_be_returned(self):
        deposit = self._deposit("1000000")
        self._remove(deposit, amount="400000")
        self.assertEqual(self._balance(), Decimal("600000"))
        self.assertEqual(seller_cash_on_hand(self.seller), Decimal("600000"))

    def test_a_blank_amount_returns_what_the_deposit_put_in(self):
        deposit = self._deposit("750000")
        self._remove(deposit)
        self.assertEqual(
            Payment.objects.get(kind=Payment.Kind.ADVANCE_OUT).amount, Decimal("750000")
        )

    def test_cannot_hand_back_credit_the_sales_already_took(self):
        deposit = self._deposit("1000000")
        sale = self._sale()                       # 240 000 drawn from the advance
        response = self._remove(deposit, amount="900000")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "qaytarib bo&#x27;lmaydi")
        # Nothing moved: the settled sale is not dragged back into debt to fund it.
        self.assertFalse(Payment.objects.filter(kind=Payment.Kind.ADVANCE_OUT).exists())
        sale.refresh_from_db()
        self.assertEqual(sale.debt_remaining, Decimal("0"))

    def test_a_fully_spent_advance_has_nothing_to_hand_back(self):
        deposit = self._deposit("240000")
        self._sale()                              # eats the lot
        self.assertEqual(self._balance(), Decimal("0"))
        response = self._remove(deposit)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "qaytariladigan avans qolmagan")

    def test_a_return_cannot_be_dated_in_the_future(self):
        deposit = self._deposit("500000")
        response = self._remove(
            deposit,
            amount="500000",
            date=(timezone.localdate() + timedelta(days=2)).isoformat(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "kelajakda")

    def test_erasing_a_mistake_takes_the_kirim_with_it(self):
        deposit = self._deposit("500000")
        self.client.force_login(self.seller)
        response = self.client.post(
            reverse("advance_delete", args=[deposit.pk]),
            {"mode": AdvanceRemoveForm.ERASE},
        )
        self.assertEqual(response.status_code, 302)
        # The wrong record goes entirely — no outflow row, nothing left behind.
        self.assertFalse(Payment.objects.filter(pk=deposit.pk).exists())
        self.assertFalse(Payment.objects.filter(kind=Payment.Kind.ADVANCE_OUT).exists())
        self.assertEqual(seller_cash_on_hand(self.seller), Decimal("0"))

    def test_a_returned_advance_shows_in_the_kassa_outflow(self):
        deposit = self._deposit("500000")
        self._remove(deposit, amount="500000")
        self.client.force_login(self.seller)
        response = self.client.get(reverse("kassa"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Avans qaytdi")

    def test_a_returned_advance_can_be_undone(self):
        deposit = self._deposit("500000")
        self._remove(deposit, amount="500000")
        out = Payment.objects.get(kind=Payment.Kind.ADVANCE_OUT)
        self.client.force_login(self.seller)
        response = self.client.post(reverse("advance_out_delete", args=[out.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Payment.objects.filter(pk=out.pk).exists())
        self.assertEqual(self._balance(), Decimal("500000"))
        self.assertEqual(seller_cash_on_hand(self.seller), Decimal("500000"))

    def test_undoing_a_return_puts_the_credit_back_on_open_debt(self):
        deposit = self._deposit("500000")
        self._remove(deposit, amount="500000")
        sale = make_sale(self.buyer, self.seller, self.product, is_debt=True)  # 240 000
        out = Payment.objects.get(kind=Payment.Kind.ADVANCE_OUT)
        self.client.force_login(self.seller)
        self.client.post(reverse("advance_out_delete", args=[out.pk]))
        sale.refresh_from_db()
        self.assertEqual(sale.debt_remaining, Decimal("0"))
        self.assertEqual(self._balance(), Decimal("260000"))

    def test_a_return_shows_on_the_client_history_without_moving_the_debt(self):
        deposit = self._deposit("500000")
        self._remove(deposit, amount="500000")
        self.client.force_login(self.seller)
        response = self.client.get(reverse("client_history", args=[self.buyer.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Avans qaytarildi")
        # Credit leaving the pool is not a debt movement — the client owes nothing.
        self.assertEqual(response.context["totals"]["debt"], Decimal("0"))

    def test_another_sellers_advance_cannot_be_returned(self):
        deposit = self._deposit("500000")
        other = User.objects.create_user("t_advk_other", password="x", role=User.Role.SALES)
        self.client.force_login(other)
        response = self.client.post(
            reverse("advance_delete", args=[deposit.pk]),
            {"mode": AdvanceRemoveForm.CASH_OUT, "amount": "500000"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Payment.objects.filter(kind=Payment.Kind.ADVANCE_OUT).exists())

    def test_the_advance_form_leaks_no_template_comment(self):
        # Django's {# ... #} only closes on the same line; spread over two it renders
        # as plain text in the seller's face. Guard the one that carries the field.
        self.client.force_login(self.seller)
        response = self.client.get(
            reverse("client_advance_pay", args=[self.buyer.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Pul kassaga kirim bo&#x27;lsinmi?")
        self.assertNotContains(response, "{#")

    def test_the_remove_dialog_offers_both_answers(self):
        deposit = self._deposit("500000")
        self.client.force_login(self.seller)
        response = self.client.get(reverse("advance_delete", args=[deposit.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Xato yozilgan")
        self.assertContains(response, "kassadan chiqim")

    def test_the_remove_dialog_renders_as_a_modal(self):
        deposit = self._deposit("1000000")
        self._sale()                              # 240 000 drawn, 760 000 left
        self.client.force_login(self.seller)
        response = self.client.get(
            reverse("advance_delete", args=[deposit.pk]),
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, 200)
        # What sales have eaten is named up front — it is the cap on a cash return.
        # Money is printed with non-breaking spaces so a figure never wraps.
        self.assertContains(response, "240 000")
        self.assertEqual(response.context["form"].initial["amount"], Decimal("760000"))

    def test_a_return_can_be_kept_off_the_till(self):
        deposit = self._deposit("500000", to_kassa=AdvanceForm.OUT_OF_KASSA)
        self._remove(
            deposit, amount="500000", from_kassa=AdvanceRemoveForm.OUTSIDE_KASSA
        )
        out = Payment.objects.get(kind=Payment.Kind.ADVANCE_OUT)
        self.assertTrue(out.is_opening)
        # The credit is gone all the same — that is what the client asked for.
        self.assertEqual(self._balance(), Decimal("0"))
        # But no note left the drawer, so the till must not be charged for it. The
        # deposit never entered it either, so both sides stay at zero.
        self.assertEqual(seller_cash_on_hand(self.seller), Decimal("0"))

    def test_a_till_free_return_does_not_shrink_a_till_that_holds_the_cash(self):
        deposit = self._deposit("500000")            # this one did hit the drawer
        self._remove(
            deposit, amount="500000", from_kassa=AdvanceRemoveForm.OUTSIDE_KASSA
        )
        self.assertEqual(self._balance(), Decimal("0"))
        # Money still in the till: the credit was settled some other way.
        self.assertEqual(seller_cash_on_hand(self.seller), Decimal("500000"))

    def test_a_till_free_return_stays_off_the_kassa_ledger(self):
        deposit = self._deposit("500000", to_kassa=AdvanceForm.OUT_OF_KASSA)
        self._remove(
            deposit, amount="500000", from_kassa=AdvanceRemoveForm.OUTSIDE_KASSA
        )
        self.client.force_login(self.seller)
        response = self.client.get(reverse("kassa"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Avans qaytdi")

    def test_a_till_free_return_is_still_reachable_on_the_client_page(self):
        # It shows nowhere in the kassa, so the client's own card has to carry it —
        # an entry with no screen to reach it could never be undone.
        deposit = self._deposit("500000", to_kassa=AdvanceForm.OUT_OF_KASSA)
        self._remove(
            deposit, amount="500000", from_kassa=AdvanceRemoveForm.OUTSIDE_KASSA
        )
        out = Payment.objects.get(kind=Payment.Kind.ADVANCE_OUT)
        self.client.force_login(self.seller)
        response = self.client.get(reverse("debt_client", args=[self.buyer.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("advance_out_delete", args=[out.pk]))
        self.assertContains(response, "kassasiz")

    def test_undoing_a_till_free_return_leaves_the_till_alone(self):
        deposit = self._deposit("500000")
        self._remove(
            deposit, amount="500000", from_kassa=AdvanceRemoveForm.OUTSIDE_KASSA
        )
        out = Payment.objects.get(kind=Payment.Kind.ADVANCE_OUT)
        self.client.force_login(self.seller)
        self.client.post(reverse("advance_out_delete", args=[out.pk]))
        self.assertEqual(self._balance(), Decimal("500000"))
        self.assertEqual(seller_cash_on_hand(self.seller), Decimal("500000"))

    def test_the_till_answer_on_a_return_is_audited(self):
        deposit = self._deposit("500000")
        self._remove(
            deposit, amount="500000", from_kassa=AdvanceRemoveForm.OUTSIDE_KASSA
        )
        entry = AuditLog.objects.filter(action="payment").latest("pk")
        self.assertIn("kassaga tegmadi", entry.summary)

    def test_the_remove_dialog_asks_about_the_till(self):
        deposit = self._deposit("500000")
        self.client.force_login(self.seller)
        response = self.client.get(reverse("advance_delete", args=[deposit.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Pul kassadan chiqdimi?")

    def test_a_spent_advance_is_still_reachable_from_the_history_page(self):
        # Once sales have eaten the credit the balance reads 0 and the client-list
        # figure stops being a link — but the deposit is still there and may still be
        # wrong, so the way to it must not depend on the balance.
        self._deposit("240000")
        self._sale()                              # eats the lot
        self.assertEqual(self._balance(), Decimal("0"))
        self.client.force_login(self.seller)
        response = self.client.get(reverse("client_history", args=[self.buyer.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("debt_client", args=[self.buyer.pk]))
        self.assertContains(response, "Avans harakatlari")

    def test_the_client_page_carries_the_edit_and_delete_actions(self):
        deposit = self._deposit("500000")
        self.client.force_login(self.seller)
        response = self.client.get(reverse("debt_client", args=[self.buyer.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("advance_edit", args=[deposit.pk]))
        self.assertContains(response, reverse("advance_delete", args=[deposit.pk]))

    def test_a_return_is_written_to_the_audit_log(self):
        deposit = self._deposit("500000")
        self._remove(deposit, amount="500000")
        entry = AuditLog.objects.filter(action="payment").latest("pk")
        self.assertIn("kassadan chiqim", entry.summary)




class KassaEmptyDayNoticeTests(BaseSetup):
    """A kassa opened on a day with nothing on it says where the money actually is.

    Rows land on the date written on them, not the day they were typed, and a seller
    normally enters yesterday's takings this morning — so the till reads empty and the
    day gets keyed in twice. The notice is the guard against that."""

    def setUp(self):
        self.today = timezone.localdate()
        self.empty_day = self.today - timedelta(days=5)
        # A seller with nothing of their own: the notice must not hand them someone
        # else's day.
        self.newbie = User.objects.create_user(
            "t_sales3", password="x", role=User.Role.SALES
        )

    def test_an_empty_day_points_at_the_last_day_with_money(self):
        self.client.force_login(self.sales1)
        response = self.client.get(
            reverse("kassa"),
            {"dan": self.empty_day.isoformat(), "gacha": self.empty_day.isoformat()},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["empty_hint"]["date"], self.today)
        self.assertContains(response, "Bu sanada kassada yozuv yo'q")
        self.assertIn(f"dan={self.today.isoformat()}", response.context["empty_hint"]["url"])

    def test_a_day_that_has_rows_shows_no_notice(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("kassa"))
        self.assertIsNone(response.context["empty_hint"])
        self.assertNotContains(response, "kassa-empty")

    def test_the_notice_stays_inside_the_seller_who_is_looking(self):
        self.client.force_login(self.newbie)
        response = self.client.get(reverse("kassa"))
        self.assertIsNone(response.context["empty_hint"])

    def test_the_notice_keeps_the_filters_that_are_already_on(self):
        self.client.force_login(self.sales1)
        response = self.client.get(
            reverse("kassa"),
            {"dan": self.empty_day.isoformat(), "gacha": self.empty_day.isoformat(),
             "method": "cash"},
        )
        url = response.context["empty_hint"]["url"]
        self.assertIn("method=cash", url)
        self.assertIn(f"gacha={self.today.isoformat()}", url)


class KassaSearchTests(BaseSetup):
    """One search box over both kassa drawers — kirim and chiqim at once.

    The ledger is six different models merged into one list, so the box matches the
    built rows rather than any single table: the client, the category, the note, the
    method and the amount are all typed at it interchangeably."""

    def setUp(self):
        today = timezone.localdate()
        Payment.objects.create(
            sale=self.sale1, amount=Decimal("120000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=today, created_by=self.sales1,
        )
        Expense.objects.create(
            amount=Decimal("39200"), category="Ovqat (obed)", note="tushlik",
            method=Payment.Method.CASH, created_by=self.sales1, date=today,
        )
        Expense.objects.create(
            amount=Decimal("10639200"), category="Benzin",
            method=Payment.Method.CASH, created_by=self.sales1, date=today,
        )

    def _rows(self, **params):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("kassa"), params)
        self.assertEqual(response.status_code, 200)
        return response.context["income_rows"], response.context["outflow_rows"]

    def test_no_query_leaves_both_drawers_whole(self):
        # BaseSetup's paid sale already put one payment on today, and setUp adds a
        # second — both belong to client1.
        income, outflow = self._rows()
        self.assertEqual(len(income), 2)
        self.assertEqual(len(outflow), 2)

    def test_a_client_name_narrows_the_income_drawer(self):
        income, outflow = self._rows(q=self.client1.name)
        self.assertEqual(len(income), 2)
        self.assertEqual(len(outflow), 0)

    def test_a_category_narrows_the_outflow_drawer(self):
        income, outflow = self._rows(q="benzin")
        self.assertEqual(len(income), 0)
        self.assertEqual(len(outflow), 1)
        self.assertEqual(outflow[0]["amount_som"], Decimal("10639200"))

    def test_a_note_is_searchable_too(self):
        _, outflow = self._rows(q="tushlik")
        self.assertEqual(len(outflow), 1)
        self.assertEqual(outflow[0]["amount_som"], Decimal("39200"))

    def test_an_amount_matches_from_the_start_not_mid_number(self):
        # 10 639 200 contains "39200"; on a money page that must not come back as a hit.
        _, outflow = self._rows(q="39200")
        self.assertEqual([r["amount_som"] for r in outflow], [Decimal("39200")])

    def test_spaces_and_commas_in_an_amount_are_ignored(self):
        for typed in ("10639200", "10 639 200", "10,639,200"):
            _, outflow = self._rows(q=typed)
            self.assertEqual(
                [r["amount_som"] for r in outflow], [Decimal("10639200")], typed
            )

    def test_every_apostrophe_finds_the_same_rows(self):
        # "Bank o'tkazmasi" is typed with ' on one keyboard and ’ or ` on the next.
        Payment.objects.create(
            sale=self.sale1, amount=Decimal("70000"), method=Payment.Method.TRANSFER,
            kind=Payment.Kind.DEBT, date=timezone.localdate(), created_by=self.sales1,
        )
        counts = {
            typed: len(self._rows(q=typed)[0])
            for typed in ("o'tkazma", "o‘tkazma", "o`tkazma")
        }
        self.assertEqual(set(counts.values()), {1}, counts)  # only the transfer

    def test_searching_keeps_the_day_the_page_is_on(self):
        # The box posts the window back as hidden inputs; without them a search would
        # throw the page to today and the seller would think the money vanished.
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("kassa"), {"dan": yesterday, "gacha": yesterday})
        body = response.content.decode()
        self.assertIn(f'name="dan" value="{yesterday}"', body)
        self.assertIn(f'name="gacha" value="{yesterday}"', body)

    def test_clearing_the_search_keeps_the_other_filters(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("kassa"), {"q": "benzin", "method": "cash"})
        self.assertIn("method=cash", response.context["search_clear_url"])
        self.assertNotIn("q=", response.context["search_clear_url"])


class TillCheckRoundingTests(BaseSetup):
    """The "not enough in the till" guard compares whole so'm.

    A 4% bank fee on a non-round payment leaves kopeks behind, so the ledger holds
    28 239 066.99 while every screen prints 28 239 067. Comparing the raw Decimals
    rejected the seller's own displayed balance — and taught them to keep shaving the
    number down until the form gave in, which is how phantom shortfalls reach the books."""

    def setUp(self):
        # A transfer with a 4% fee: 1 000 001 − 40 000.04 leaves 960 000.96 in the till.
        self.payment = Payment.objects.create(
            sale=self.sale1, amount=Decimal("1000001"), commission=Decimal("40000.04"),
            commission_percent=Decimal("4"), method=Payment.Method.TRANSFER,
            kind=Payment.Kind.DEBT, date=timezone.localdate(), created_by=self.sales1,
        )

    def _form(self, amount):
        return ProductionRemittanceForm(
            data={
                "date": timezone.localdate().isoformat(), "seller": self.sales1.pk,
                "amount": amount, "method": Payment.Method.CASH, "note": "",
            },
            user=self.sales1,
        )

    def test_the_displayed_balance_can_be_handed_over(self):
        on_hand = seller_cash_on_hand(self.sales1)
        self.assertNotEqual(on_hand, on_hand.to_integral_value())  # kopeks are there
        shown = f"{on_hand:,.0f}".replace(",", "")
        self.assertTrue(self._form(shown).is_valid(), self._form(shown).errors)

    def test_one_som_more_than_the_balance_is_still_refused(self):
        on_hand = seller_cash_on_hand(self.sales1)
        form = self._form(str(int(on_hand) + 2))
        self.assertFalse(form.is_valid())

    def test_the_error_names_the_gap(self):
        on_hand = seller_cash_on_hand(self.sales1)
        form = self._form(str(int(on_hand) + 1000))
        self.assertFalse(form.is_valid())
        message = " ".join(form.errors["__all__"])
        self.assertIn("yetmaydi", message)
        # Never self-contradictory: the two figures in the message must differ.
        self.assertNotIn(f"{on_hand:,.0f} so'm. Siz {on_hand:,.0f}", message)


class RemittanceRemindersTests(BaseSetup):
    """Three questions on the handover form, each from a real miscount.

    Money that arrived by bank transfer shows in the till but never reaches the
    seller's hand, and a client sometimes carries the cash to production themselves.
    Both went unwritten and surfaced later as a hole in the kassa."""

    PROMPTS = (
        "Summani aniq hisobladingizmi",
        "Bank o'tkazmasi bormi",
        "to'g'ridan-to'g'ri bermadimi",
    )

    def test_the_handover_form_asks_all_three(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("remittance_create"))
        self.assertEqual(response.status_code, 200)
        for prompt in self.PROMPTS:
            self.assertContains(response, prompt)

    def test_the_modal_asks_them_too(self):
        # The form renders twice — as a modal from the kassa and as a full page for
        # anyone who opens the URL directly. A warning on only one of them is a hole.
        self.client.force_login(self.sales1)
        response = self.client.get(
            reverse("remittance_create"), HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        self.assertEqual(response.status_code, 200)
        for prompt in self.PROMPTS:
            self.assertContains(response, prompt)

    def test_the_refund_form_does_not_ask_them(self):
        # Production handing cash BACK is the opposite movement — the questions would
        # be noise there.
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("remittance_refund_create"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "remit-check")


class BackdatedPayoutWarningTests(BaseSetup):
    """A payout dated into a day the till could not carry warns before it saves.

    The till check is otherwise date-blind — it asks "does the seller hold this much
    today" — so a wage handed over in August but dated to July sailed through and put
    six days in the red without a word."""

    def setUp(self):
        self.today = timezone.localdate()
        self.empty_day = self.today - timedelta(days=20)
        # BaseSetup's paid sale puts 240 000 on today and nothing on the empty day.

    def _expense(self, day, amount="50000", **extra):
        return ExpenseForm(
            data={
                "date": day.isoformat(), "amount": amount, "category": "Boshqa",
                "method": Payment.Method.CASH, "currency": Payment.Currency.UZS,
                "purpose": "xarajat", **extra,
            },
            user=self.sales1,
        )

    def test_a_payout_backdated_into_an_empty_day_warns(self):
        form = self._expense(self.empty_day)
        self.assertFalse(form.is_valid())
        message = " ".join(form.errors["__all__"])
        self.assertIn(self.empty_day.strftime("%d.%m.%Y"), message)
        self.assertIn("Saqlashni yana bosing", message)

    def test_the_second_press_goes_through(self):
        # The refused form carries the flag back, so submitting again saves.
        first = self._expense(self.empty_day)
        self.assertFalse(first.is_valid())
        self.assertEqual(first.data["confirm_backdated"], "1")
        self.assertTrue(self._expense(self.empty_day, confirm_backdated="1").is_valid())

    def test_a_day_that_can_carry_it_is_not_questioned(self):
        self.assertTrue(self._expense(self.today).is_valid())

    def test_todays_own_payout_is_never_questioned(self):
        # Only backdating is in question; a payout dated today is checked by the
        # ordinary "is there enough in the till" rule instead.
        form = self._expense(self.today, amount="240000")
        self.assertTrue(form.is_valid(), form.errors)

    def test_a_backdated_handover_warns_the_same_way(self):
        form = ProductionRemittanceForm(
            data={
                "date": self.empty_day.isoformat(), "seller": self.sales1.pk,
                "amount": "100000", "method": Payment.Method.CASH, "note": "",
            },
            user=self.sales1,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("Saqlashni yana bosing", " ".join(form.errors["__all__"]))


class HandedOverLaterTests(BaseSetup):
    """A past day shows only the money that has not left the till since.

    A seller keys a day in, hands over what it took and the day reads zero. Minutes
    later three more payments for that day are entered with the old date, and the
    money goes out with the NEXT day's handover. The sum is right, but by the dates
    alone the old day holds a balance for ever — that is how 30.09 came to read
    8 211 700 on a till that had been emptied. Keeping a day's takings overnight and
    handing them over in the morning leaves the same trail.

    So what left the till under a later date comes off the oldest money first: a day
    whose takings have been handed over reads zero whichever date the handover
    carries, and nothing has to be re-dated or warned about."""

    def setUp(self):
        self.today = timezone.localdate()
        self.yesterday = self.today - timedelta(days=1)
        self.day = self.today - timedelta(days=5)
        # A day keyed in and closed: 100 000 came in on a debt, 100 000 was handed over.
        self.debt = make_sale(
            self.client1, self.sales1, self.product, is_debt=True, date=self.day,
        )
        self._pay(self.day, "100000")
        self._hand_over(self.day, "100000")
        # BaseSetup's paid sale also leaves 240 000 in the till, dated today.
        # The rule itself is under test, wherever the calendar stands: the window left
        # for clearing old days by hand is switched off here and tested on its own.
        by_hand = mock.patch("crm.models.TILL_SETTLES_FROM", None)
        by_hand.start()
        self.addCleanup(by_hand.stop)

    def _pay(self, day, amount):
        return Payment.objects.create(
            sale=self.debt, amount=Decimal(amount), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=day, created_by=self.sales1,
        )

    def _hand_over(self, day, amount):
        return ProductionRemittance.objects.create(
            seller=self.sales1, date=day, amount=Decimal(amount), created_by=self.sales1,
        )

    def _on(self, day):
        """(what the dated rows say the day closed on, what of it is still held)."""
        standing = till_on(till_days(self.sales1).get(self.sales1.pk, []), day)
        return standing.at_close, standing.still_held

    # --- the rule ---------------------------------------------------------------

    def test_late_income_shows_on_its_day_until_it_is_handed_over(self):
        self._pay(self.day, "50000")
        self.assertEqual(self._on(self.day), (Decimal("50000"), Decimal("50000")))

    def test_handed_over_under_a_later_date_the_old_day_reads_zero(self):
        # The 30.09 case: the late 50 000 goes out with today's handover.
        self._pay(self.day, "50000")
        self._hand_over(self.today, "290000")
        self.assertEqual(self._on(self.day), (Decimal("50000"), Decimal("0")))
        self.assertEqual(self._on(self.today), (Decimal("0"), Decimal("0")))

    def test_takings_kept_overnight_read_zero_once_handed_over(self):
        # Nothing handed over yesterday; one handover today carries both days.
        self._pay(self.yesterday, "70000")
        self.assertEqual(self._on(self.yesterday), (Decimal("70000"), Decimal("70000")))
        self._hand_over(self.today, "310000")
        self.assertEqual(self._on(self.yesterday), (Decimal("70000"), Decimal("0")))

    def test_a_handover_takes_the_oldest_money_first(self):
        # 200 000 of the 310 000 goes: yesterday's 70 000 is covered, the rest of the
        # shortfall sits on today.
        self._pay(self.yesterday, "70000")
        self._hand_over(self.today, "200000")
        self.assertEqual(self._on(self.yesterday)[1], Decimal("0"))
        self.assertEqual(self._on(self.today), (Decimal("110000"), Decimal("110000")))

    def test_what_a_handover_does_not_reach_stays_on_the_old_day(self):
        self._pay(self.yesterday, "70000")
        self._hand_over(self.today, "30000")
        self.assertEqual(self._on(self.yesterday)[1], Decimal("40000"))

    def test_an_expense_under_a_later_date_counts_as_money_gone(self):
        self._pay(self.day, "50000")
        Expense.objects.create(
            date=self.today, amount=Decimal("50000"), amount_original=Decimal("50000"),
            category="Boshqa", created_by=self.sales1,
        )
        self.assertEqual(self._on(self.day)[1], Decimal("0"))

    def test_cash_production_hands_back_is_money_in_not_money_gone(self):
        # A return is a handover with a minus. Read as "money gone" it would ADD to
        # what the old day holds instead of leaving it alone.
        self._pay(self.day, "50000")
        self._hand_over(self.today, "-40000")
        self.assertEqual(self._on(self.day)[1], Decimal("50000"))
        self.assertEqual(self._on(self.today)[0], Decimal("330000"))

    def test_an_overdrawn_day_reads_zero_once_later_money_covers_it(self):
        self._hand_over(self.day, "30000")
        self.assertEqual(self._on(self.day), (Decimal("-30000"), Decimal("0")))

    def test_an_overdraft_nothing_has_covered_still_shows(self):
        self._hand_over(self.day, "300000")
        self.assertEqual(self._on(self.day)[1], Decimal("-60000"))
        self.assertEqual(self._on(self.today), (Decimal("-60000"), Decimal("-60000")))

    def test_the_days_end_on_the_cash_on_hand_figure(self):
        # Two ways of adding up the same till must never drift apart.
        self._pay(self.day, "50000")
        Expense.objects.create(
            date=self.yesterday, amount=Decimal("7000"), amount_original=Decimal("7000"),
            category="Boshqa", created_by=self.sales1,
        )
        days = till_days(self.sales1)[self.sales1.pk]
        self.assertEqual(days[-1].at_close, seller_cash_on_hand(self.sales1))
        self.assertEqual(days[-1].still_held, seller_cash_on_hand(self.sales1))
        for day in days:
            self.assertEqual(
                day.at_close, seller_cash_on_hand(self.sales1, through=day.day)
            )

    def test_every_till_at_once_matches_each_on_its_own(self):
        self._pay(self.day, "50000")
        everyone = till_days()
        for seller in (self.sales1, self.sales2):
            self.assertEqual(everyone[seller.pk], till_days(seller)[seller.pk])

    def test_a_till_that_had_not_moved_yet_stood_at_nothing(self):
        before = self.day - timedelta(days=30)
        self.assertEqual(self._on(before), (Decimal("0"), Decimal("0")))

    # --- the kassa figures ------------------------------------------------------

    def test_the_kassa_figure_for_an_old_day_drops_what_was_handed_over_since(self):
        self._pay(self.day, "50000")
        held = _kassa_summary(self.day, self.day, rep=self.sales1)
        self.assertEqual(held["cash"], Decimal("50000"))
        self.assertEqual(held["cash_settled_later"], Decimal("0"))
        self._hand_over(self.today, "290000")
        settled = _kassa_summary(self.day, self.day, rep=self.sales1)
        self.assertEqual(settled["cash"], Decimal("0"))
        self.assertEqual(settled["cash_at_close"], Decimal("50000"))
        self.assertEqual(settled["cash_settled_later"], Decimal("50000"))

    def test_todays_kassa_figure_is_still_the_cash_on_hand(self):
        self._pay(self.day, "50000")
        summary = _kassa_summary(self.today, self.today, rep=self.sales1)
        self.assertEqual(summary["cash"], seller_cash_on_hand(self.sales1))
        self.assertEqual(summary["cash"], summary["cash_at_close"])

    def test_the_company_figure_adds_the_tills_up_one_by_one(self):
        # sales2 holds 240 000 of their own; sales1's settled day must not eat into it.
        self._pay(self.day, "50000")
        self._hand_over(self.today, "290000")
        company = _kassa_summary(self.today, self.today)
        self.assertEqual(company["cash"], seller_cash_on_hand(self.sales2))

    def test_the_sellers_row_shows_the_same_figure(self):
        self._pay(self.day, "50000")
        self._hand_over(self.today, "290000")
        row = _per_employee_kassa(self.day, self.day, rep=self.sales1)[0]
        self.assertEqual(row["cash"], Decimal("0"))
        self.assertEqual(row["cash_at_close"], Decimal("50000"))
        today = _per_employee_kassa(self.today, self.today, rep=self.sales1)[0]
        self.assertEqual(today["cash"], today["cash_at_close"])

    def test_the_page_says_what_the_old_day_closed_on(self):
        self._pay(self.day, "50000")
        self._hand_over(self.today, "290000")
        self.client.force_login(self.sales1)
        window = {"dan": self.day.isoformat(), "gacha": self.day.isoformat()}
        response = self.client.get(reverse("kassa"), window)
        self.assertEqual(response.context["summary"]["cash"], Decimal("0"))
        # The page groups thousands with a non-breaking space.
        self.assertContains(response, "50\xa0000 so'm bo'lgan")
        self.assertContains(response, "keyin topshirilgan yoki sarflangan")
        # Today nothing has left since, so there is nothing to explain.
        self.assertNotContains(self.client.get(reverse("kassa")), "so'm bo'lgan")

    # --- days left for the owner to clear by hand -------------------------------

    def test_days_before_the_start_date_keep_the_plain_dated_figure(self):
        # July–September are being corrected by hand, so the screen must not zero
        # them: before TILL_SETTLES_FROM the old day shows what the rows say.
        self._pay(self.day, "50000")
        self._hand_over(self.today, "290000")
        days = till_days(self.sales1)[self.sales1.pk]
        with mock.patch("crm.models.TILL_SETTLES_FROM", self.today):
            self.assertEqual(till_cash_on(days, self.day), Decimal("50000"))
            self.assertEqual(till_cash_on(days, self.today), Decimal("0"))
            old_day = _kassa_summary(self.day, self.day, rep=self.sales1)
            self.assertEqual(old_day["cash"], Decimal("50000"))
            self.assertEqual(old_day["cash_settled_later"], Decimal("0"))
            row = _per_employee_kassa(self.day, self.day, rep=self.sales1)[0]
            self.assertEqual(row["cash"], Decimal("50000"))

    def test_with_no_start_date_every_day_follows_the_rule(self):
        self._pay(self.day, "50000")
        self._hand_over(self.today, "290000")
        days = till_days(self.sales1)[self.sales1.pk]
        with mock.patch("crm.models.TILL_SETTLES_FROM", None):
            self.assertEqual(till_cash_on(days, self.day), Decimal("0"))

    # --- the notice -------------------------------------------------------------

    def test_money_the_last_handover_left_behind_is_pointed_out(self):
        self.assertIsNone(left_after_handover(self.sales1))
        self._pay(self.day, "50000")
        self.assertEqual(
            left_after_handover(self.sales1), (self.day, Decimal("50000"))
        )
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("kassa"))
        self.assertContains(response, "50\xa0000 so'm topshirilmay qolgan")
        self.assertContains(response, "amount=50000")

    def test_once_it_has_gone_under_any_date_there_is_no_notice(self):
        self._pay(self.day, "50000")
        self._hand_over(self.today, "290000")
        self.assertIsNone(left_after_handover(self.sales1))
        self.client.force_login(self.sales1)
        self.assertNotContains(self.client.get(reverse("kassa")), "topshirilmay qolgan")

    def test_takings_since_the_last_handover_are_not_pointed_out(self):
        # Yesterday's money waiting for this morning's handover is ordinary.
        self._pay(self.yesterday, "70000")
        self.assertIsNone(left_after_handover(self.sales1))

    def test_a_handover_made_today_is_not_judged_yet(self):
        self._hand_over(self.today, "100000")
        self.assertIsNone(left_after_handover(self.sales1))

    def test_a_seller_who_never_handed_over_gets_no_notice(self):
        self.assertIsNone(left_after_handover(self.sales2))

    def test_an_admin_is_told_whose_till_it_is(self):
        self._pay(self.day, "50000")
        self.client.force_login(self.admin)
        response = self.client.get(reverse("kassa"))
        self.assertContains(response, "50\xa0000 so'm topshirilmay qolgan")
        self.assertContains(response, f"seller={self.sales1.pk}")

    def test_the_notice_opens_the_handover_with_the_sum_filled_in(self):
        self.client.force_login(self.sales1)
        response = self.client.get(reverse("remittance_create"), {"amount": "50000"})
        self.assertContains(response, 'value="50000"')

    # --- nothing is questioned any more -----------------------------------------

    def test_income_dated_into_a_handed_over_day_saves_first_time(self):
        self.client.force_login(self.sales1)
        before = Payment.objects.count()
        response = self.client.post(reverse("sale_pay", args=[self.debt.pk]), {
            "date": self.day.isoformat(), "amount": "50000",
            "method": Payment.Method.CASH, "currency": Payment.Currency.UZS,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Payment.objects.count(), before + 1)

    def test_a_later_handover_that_takes_the_old_money_saves_first_time(self):
        self._pay(self.day, "50000")
        form = ProductionRemittanceForm(
            data={
                "date": self.today.isoformat(), "seller": self.sales1.pk,
                "amount": "290000", "method": Payment.Method.CASH, "note": "",
            },
            user=self.sales1,
        )
        self.assertTrue(form.is_valid(), form.errors)


class ActingSellerTests(BaseSetup):
    """An admin/manager writing records in a seller's name (the «Sotuvchi» picker).

    Whatever they enter must land exactly where the seller's own entry would: the
    sale under the mijoz's seller, the money in that seller's till. The audit log
    still names who pressed the button."""

    def setUp(self):
        self.client.force_login(self.admin)

    def _sale(self, client, **header):
        data = sale_post(client.pk, [one_item(self.product, weight="5")], **header)
        return self.client.post(reverse("sale_create"), data)

    def test_sale_goes_to_the_picked_seller(self):
        self._sale(self.client1, seller=self.sales1.pk)
        sale = Sale.objects.filter(client=self.client1).latest("pk")
        self.assertEqual(sale.sales_rep, self.sales1)
        log = AuditLog.objects.filter(target_type="Sotuv", target_id=sale.pk).get()
        self.assertEqual(log.user, self.admin)
        self.assertIn("sotuvchi: ", log.summary)

    def test_sale_without_a_pick_goes_to_the_mijozs_seller(self):
        self._sale(self.client2)
        sale = Sale.objects.filter(client=self.client2).latest("pk")
        self.assertEqual(sale.sales_rep, self.sales2)

    def test_another_sellers_mijoz_is_refused(self):
        before = Sale.objects.count()
        response = self._sale(self.client2, seller=self.sales1.pk)
        self.assertEqual(response.status_code, 200)
        self.assertIn("client", response.context["form"].errors)
        self.assertEqual(Sale.objects.count(), before)

    def test_only_admins_see_the_picker(self):
        self.assertIn("seller", SaleForm(user=self.admin).fields)
        self.assertNotIn("seller", SaleForm(user=self.sales1).fields)
        # Sellers only — an admin holds no till to write a sale into.
        offered = set(SaleForm(user=self.admin).fields["seller"].queryset)
        self.assertEqual(offered, {self.sales1, self.sales2})

    def test_edit_keeps_the_seller_and_their_mijozlar(self):
        sale = make_sale(self.client1, self.sales1, self.product, is_debt=True)
        form = SaleForm(user=self.admin, instance=sale)
        self.assertTrue(form.fields["seller"].disabled)
        other = Client.objects.create(name="Mijoz C", owner=self.sales2)
        form = SaleForm(
            {"date": sale.date.isoformat(), "client": other.pk, "seller": self.sales2.pk},
            user=self.admin, instance=sale,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("client", form.errors)

    def test_debt_payment_lands_in_the_sellers_till(self):
        make_sale(self.client1, self.sales1, self.product, is_debt=True)
        till = seller_cash_on_hand(self.sales1)
        self.client.post(
            reverse("client_debt_pay", args=[self.client1.pk]),
            {"amount": "100000", "method": "cash", "currency": "uzs"},
        )
        payment = Payment.objects.filter(kind=Payment.Kind.DEBT).latest("pk")
        self.assertEqual(payment.created_by, self.sales1)
        self.assertEqual(seller_cash_on_hand(self.sales1) - till, Decimal("100000"))

    def test_advance_is_held_by_the_mijozs_seller(self):
        self.client.post(
            reverse("client_advance_pay", args=[self.client1.pk]),
            {"amount": "50000", "method": "cash", "currency": "uzs",
             "to_kassa": AdvanceForm.IN_KASSA},
        )
        self.assertEqual(client_advance_balance(self.client1, self.sales1), Decimal("50000"))
        self.assertEqual(client_advance_balance(self.client1, self.admin), Decimal("0"))

    def test_quick_added_mijoz_needs_a_seller(self):
        url = reverse("client_quick_create")
        response = self.client.post(url, {"name": "Yangi mijoz"})
        self.assertEqual(response.status_code, 400)
        response = self.client.post(url, {"name": "Yangi mijoz", "seller": self.sales2.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Client.objects.get(name="Yangi mijoz").owner, self.sales2)

    def test_expense_leaves_the_picked_sellers_till(self):
        data = {
            "date": timezone.localdate().isoformat(), "amount": "30000",
            "currency": "uzs", "category": "Benzin", "method": "cash",
        }
        self.client.post(reverse("expense_create"), {**data, "seller": self.sales1.pk,
                                                    "note": "sotuvchi uchun"})
        self.assertEqual(Expense.objects.get(note="sotuvchi uchun").created_by, self.sales1)
        # Left empty, it stays the admin's own — the Xodimlar page pays wages that way.
        self.client.post(reverse("expense_create"), {**data, "note": "o'zim"})
        self.assertEqual(Expense.objects.get(note="o'zim").created_by, self.admin)

    def test_a_seller_cannot_write_in_another_sellers_name(self):
        # Even a hand-made POST carrying `seller` is ignored for a plain seller:
        # the field doesn't exist for them, so everything stays their own.
        self.client.force_login(self.sales1)
        before = Sale.objects.filter(client=self.client2).count()
        self._sale(self.client2, seller=self.sales2.pk)
        self.assertEqual(Sale.objects.filter(client=self.client2).count(), before)
        self._sale(self.client1, seller=self.sales2.pk)
        self.assertEqual(
            Sale.objects.filter(client=self.client1).latest("pk").sales_rep, self.sales1
        )
        self.client.post(
            reverse("client_quick_create"), {"name": "Soxta", "seller": self.sales2.pk}
        )
        self.assertEqual(Client.objects.get(name="Soxta").owner, self.sales1)
        self.client.post(reverse("expense_create"), {
            "date": timezone.localdate().isoformat(), "amount": "1000", "currency": "uzs",
            "category": "Benzin", "method": "cash", "seller": self.sales2.pk,
            "note": "soxta", "confirm_backdated": "1",
        })
        self.assertEqual(Expense.objects.get(note="soxta").created_by, self.sales1)
        response = self.client.post(
            reverse("client_debt_pay", args=[self.client2.pk]),
            {"amount": "1000", "method": "cash", "currency": "uzs"},
        )
        self.assertEqual(response.status_code, 404)

    def test_client_seller_is_locked_on_edit(self):
        form = ClientForm(user=self.admin, instance=self.client1, check_duplicates=False)
        self.assertTrue(form.fields["owner"].disabled)
        self.assertTrue(ClientForm(user=self.admin).fields["owner"].required)


class WeightSumTests(BaseSetup):
    """Og'irlik typed roll by roll — "100+20+50": the line keeps the total, the count
    of pieces becomes its rulon soni, and price/tannarx stay one per kg."""

    def _sale(self, weight, **item):
        self.client.force_login(self.sales1)
        data = sale_post(
            self.client1.pk, [{**one_item(self.product, weight=weight), **item}]
        )
        return self.client.post(reverse("sale_create"), data)

    def _last_item(self):
        return SaleItem.objects.filter(sale__client=self.client1).latest("pk")

    def test_terms(self):
        self.assertEqual(weight_terms("100+20+50"), [100, 20, 50])
        self.assertEqual(weight_terms(" 12,5 + 7.5 +"), [Decimal("12.5"), Decimal("7.5")])
        self.assertEqual(weight_terms("4 950"), [4950])
        for bad in ("100+abc", "100-20", "100+0", "100+-5"):
            with self.assertRaises(ValueError):
                weight_terms(bad)

    def test_sum_is_stored_as_total_with_its_roll_count(self):
        self._sale("100+20+50")
        item = self._last_item()
        self.assertEqual(item.weight, Decimal("170"))
        self.assertEqual(item.rolls, 3)
        self.assertEqual(item.total_price, Decimal("170") * Decimal("24000"))

    def test_typed_count_wins_over_the_pieces(self):
        self._sale("100+20+50", rolls="4")
        self.assertEqual(self._last_item().rolls, 4)

    def test_a_single_figure_leaves_the_count_blank(self):
        self._sale("4950")
        item = self._last_item()
        self.assertEqual(item.weight, Decimal("4950"))
        self.assertIsNone(item.rolls)

    def test_garbage_is_refused(self):
        before = SaleItem.objects.count()
        response = self._sale("100+abc")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(SaleItem.objects.count(), before)

    def test_edit_shows_the_total_without_padding(self):
        self._sale("100+20+50")
        sale = self._last_item().sale
        self.client.force_login(self.admin)
        response = self.client.get(reverse("sale_edit", args=[sale.pk]))
        self.assertContains(response, 'value="170"')
        self.assertContains(response, 'value="3"')


class ActingSellerSwitchTests(BaseSetup):
    """The top-bar «Sotuvchi» switch: an admin picks a seller once and every new
    record's form opens in that seller's name."""

    def _switch(self, seller_pk, next_url="/sales/"):
        return self.client.post(
            reverse("acting_seller_set"), {"seller": seller_pk, "next": next_url}
        )

    def test_the_pick_prefills_every_new_form(self):
        self.client.force_login(self.admin)
        response = self._switch(self.sales2.pk)
        self.assertRedirects(response, "/sales/", fetch_redirect_response=False)
        sale = self.client.get(reverse("sale_create")).context["form"]
        self.assertEqual(sale["seller"].value(), self.sales2.pk)
        debtor = self.client.get(reverse("debtor_add")).context["form"]
        self.assertEqual(debtor["seller"].value(), self.sales2.pk)
        expense = self.client.get(reverse("expense_create")).context["form"]
        self.assertEqual(expense["seller"].value(), self.sales2.pk)
        client = self.client.get(reverse("client_create")).context["form"]
        self.assertEqual(client["owner"].value(), self.sales2.pk)

    def test_the_sale_then_goes_to_that_seller(self):
        self.client.force_login(self.admin)
        self._switch(self.sales2.pk)
        form = self.client.get(reverse("sale_create")).context["form"]
        data = sale_post(
            self.client2.pk, [one_item(self.product)], seller=form["seller"].value()
        )
        self.client.post(reverse("sale_create"), data)
        sale = Sale.objects.filter(client=self.client2).latest("pk")
        self.assertEqual(sale.sales_rep, self.sales2)

    def test_an_empty_pick_clears_it(self):
        self.client.force_login(self.admin)
        self._switch(self.sales2.pk)
        self._switch("")
        form = self.client.get(reverse("sale_create")).context["form"]
        self.assertIsNone(form["seller"].value())

    def test_a_seller_has_no_switch(self):
        self.client.force_login(self.sales1)
        self.assertEqual(self._switch(self.sales2.pk).status_code, 403)
        page = self.client.get(reverse("sale_list"))
        self.assertNotContains(page, 'id="acting-seller-select"')
        self.client.force_login(self.admin)
        self.assertContains(
            self.client.get(reverse("sale_list")), 'id="acting-seller-select"'
        )

    def test_only_a_local_address_is_followed_back(self):
        self.client.force_login(self.admin)
        response = self._switch(self.sales1.pk, next_url="https://evil.example/")
        self.assertRedirects(response, reverse("dashboard"), fetch_redirect_response=False)


class MonthlyReportTests(BaseSetup):
    """Oylik hisobot: the month's closing sheet, counted the way the paper one was —
    full markup as profit, the wage the month's work was worth as its cost."""

    # A finished month nothing else in the suite writes into, so every figure on the
    # page is one this class put there.
    MONTH = "2020-03"
    DAY = date(2020, 3, 10)

    def setUp(self):
        self.p = Product.objects.create(
            name="Hisobot test", sku="HSB-1",
            cost_price=Decimal("10000"), price=Decimal("20000"),
        )
        self.client.force_login(self.admin)

    def _report(self, month=MONTH):
        return self.client.get(reverse("monthly_report"), {"oy": month}).context

    def _sell(self, weight="10", **kwargs):
        # 10 kg × 20 000 = 200 000 savdo; tannarx 100 000; foyda 100 000
        return make_sale(
            self.client1, self.sales1, self.p, weight=weight, price="20000",
            date=self.DAY, **kwargs,
        )

    def _spend(self, amount, category="Benzin / transport", **kwargs):
        return Expense.objects.create(
            date=self.DAY, amount=Decimal(amount), category=category,
            method=Payment.Method.CASH, created_by=self.admin, **kwargs,
        )

    def test_sold_goods_are_listed_by_product_after_returns(self):
        sale = self._sell()
        Return.objects.create(
            sale_item=sale.items.first(), weight=Decimal("4"), date=self.DAY,
            created_by=self.sales1,
        )
        ctx = self._report()
        (row,) = ctx["products"]
        self.assertEqual(row["name"], "Hisobot test")
        self.assertEqual(row["kg"], Decimal("6"))
        self.assertEqual(row["revenue"], Decimal("120000"))
        self.assertEqual(row["cost"], Decimal("60000"))
        self.assertEqual(row["profit"], Decimal("60000"))
        self.assertEqual(ctx["totals"]["profit"], Decimal("60000"))

    def test_products_are_added_into_their_report_group(self):
        # The paper has one line for ОҚ: ОҚ ЯЛТИРОҚ is counted inside it.
        self.p.report_group = "Guruh A"
        self.p.save()
        shiny = Product.objects.create(
            name="Hisobot test yaltiroq", sku="HSB-2", report_group=" guruh a ",
            cost_price=Decimal("10000"), price=Decimal("20000"),
        )
        alone = Product.objects.create(
            name="Yakka mahsulot", sku="HSB-3",
            cost_price=Decimal("10000"), price=Decimal("20000"),
        )
        self._sell()                                                       # 10 kg
        make_sale(self.client1, self.sales1, shiny, weight="4", price="20000", date=self.DAY)
        make_sale(self.client1, self.sales1, alone, weight="1", price="20000", date=self.DAY)
        ctx = self._report()
        self.assertEqual(len(ctx["products"]), 3)                # still known one by one
        merged, single = ctx["groups"]
        self.assertEqual(merged["label"], "Guruh A")
        self.assertEqual(merged["kg"], Decimal("14"))
        self.assertEqual(merged["revenue"], Decimal("280000"))
        self.assertEqual(merged["profit"], Decimal("140000"))
        self.assertEqual(
            [m["name"] for m in merged["members"]],
            ["Hisobot test", "Hisobot test yaltiroq"],
        )
        self.assertFalse(merged["is_single"])
        # A product nobody grouped is a line of its own, under its own name
        self.assertEqual(single["label"], "Yakka mahsulot")
        self.assertTrue(single["is_single"])
        self.assertEqual(
            sum(g["profit"] for g in ctx["groups"]), ctx["totals"]["profit"]
        )

    def test_report_group_is_set_on_the_product_form(self):
        data = {
            "name": self.p.name, "sku": self.p.sku, "description": "",
            "cost_price": "10000", "price": "20000", "report_group": "КОП",
            "is_active": "on",
        }
        self.client.post(reverse("product_edit", args=[self.p.pk]), data)
        self.p.refresh_from_db()
        self.assertEqual(self.p.report_group, "КОП")

    def test_a_written_off_return_keeps_its_tannarx(self):
        sale = self._sell()
        Return.objects.create(
            sale_item=sale.items.first(), weight=Decimal("4"), date=self.DAY,
            restock=False, created_by=self.sales1,
        )
        (row,) = self._report()["products"]
        self.assertEqual(row["cost"], Decimal("100000"))
        self.assertEqual(row["profit"], Decimal("20000"))  # 120 000 − 100 000

    def test_profit_is_the_full_markup_even_while_the_sale_is_unpaid(self):
        # Kassa's «Sof foyda» earns nothing on an unpaid receipt; the paper does.
        self._sell(is_debt=True)
        self.assertEqual(self._report()["totals"]["profit"], Decimal("100000"))

    def test_net_profit_is_profit_less_expenses_bank_fee_and_wages(self):
        sale = self._sell(is_debt=True)
        self._spend("30000")
        Payment.objects.create(
            sale=sale, amount=Decimal("100000"), method=Payment.Method.TRANSFER,
            kind=Payment.Kind.DEBT, date=self.DAY, created_by=self.sales1,
            commission=Decimal("4000"), commission_payer=Payment.Payer.SELLER,
        )
        Employee.objects.create(
            name="Hisobot xodimi", salary=Decimal("20000"), start_month=date(2020, 3, 1),
        )
        ctx = self._report()
        self.assertEqual(ctx["expense_total"], Decimal("30000"))
        self.assertEqual(ctx["bank_fee"], Decimal("4000"))
        self.assertEqual(ctx["wage_total"], Decimal("20000"))
        self.assertEqual(ctx["spent"], Decimal("54000"))
        self.assertEqual(ctx["net_profit"], Decimal("46000"))  # 100 000 − 54 000

    def test_a_fee_the_client_carries_is_not_the_firms_cost(self):
        sale = self._sell(is_debt=True)
        Payment.objects.create(
            sale=sale, amount=Decimal("100000"), method=Payment.Method.TRANSFER,
            kind=Payment.Kind.DEBT, date=self.DAY, created_by=self.sales1,
            commission=Decimal("4000"), commission_payer=Payment.Payer.CLIENT,
        )
        self.assertEqual(self._report()["bank_fee"], Decimal("0"))

    def test_the_wage_is_what_was_earned_and_an_overdraw_is_the_workers_debt(self):
        worker = Employee.objects.create(
            name="Hisobot xodimi", salary=Decimal("2000000"), start_month=date(2020, 3, 1),
        )
        self._spend("2500000", category="Oylik / xodim", employee=worker)
        ctx = self._report()
        # The payout is not charged on top of the wage it pays
        self.assertEqual(ctx["expense_total"], Decimal("0"))
        self.assertEqual(ctx["wage_total"], Decimal("2000000"))
        (debtor,) = ctx["employee_debtors"]
        self.assertEqual(debtor["employee"], worker)
        self.assertEqual(debtor["debt"], Decimal("500000"))
        self.assertEqual(debtor["before"], Decimal("0"))     # nothing owed coming in
        self.assertEqual(ctx["employee_debt_total"], Decimal("500000"))

    def test_a_workers_debt_is_spelled_out_as_before_and_the_months_change(self):
        # The paper's «Қарз» line: 300 000 + 500 000 = 800 000
        worker = Employee.objects.create(
            name="Hisobot xodimi", salary=Decimal("2000000"),
            start_month=date(2020, 3, 1), opening_balance=Decimal("-300000"),
        )
        self._spend("2500000", category="Oylik / xodim", employee=worker)
        response = self.client.get(reverse("monthly_report"), {"oy": self.MONTH})
        (debtor,) = response.context["employee_debtors"]
        self.assertEqual(debtor["before"], Decimal("300000"))
        self.assertEqual(debtor["change"], Decimal("500000"))
        self.assertEqual(debtor["debt"], Decimal("800000"))
        self.assertContains(response, "=<strong>")
        # April's wage outruns what was drawn: 800 000 − 400 000 = 400 000
        Expense.objects.create(
            date=date(2020, 4, 10), amount=Decimal("1600000"), category="Oylik / xodim",
            method=Payment.Method.CASH, created_by=self.admin, employee=worker,
        )
        (debtor,) = self._report("2020-04")["employee_debtors"]
        self.assertEqual(debtor["before"], Decimal("800000"))
        self.assertEqual(debtor["change"], Decimal("-400000"))
        self.assertEqual(debtor["debt"], Decimal("400000"))

    def test_wage_line_reads_carried_plus_wage_less_paid_is_left(self):
        # 300 000 still owed from before + 2 000 000 earned − 500 000 paid = 1 800 000.
        # The month's cost is the wage alone, however much of it was paid out.
        worker = Employee.objects.create(
            name="Hisobot xodimi", salary=Decimal("2000000"),
            start_month=date(2020, 3, 1), opening_balance=Decimal("300000"),
        )
        self._spend("500000", category="Oylik / xodim", employee=worker)
        response = self.client.get(reverse("monthly_report"), {"oy": self.MONTH})
        ctx = response.context
        (row,) = ctx["wages"]
        self.assertEqual(row["carried"], Decimal("300000"))
        self.assertEqual(row["wage"], Decimal("2000000"))
        self.assertEqual(row["paid"], Decimal("500000"))
        self.assertEqual(row["remaining"], Decimal("1800000"))
        self.assertEqual(ctx["spent"], Decimal("2000000"))
        # The paper shows the month's wage, not what was handed over
        self.assertContains(
            response,
            "<tr><td>Hisobot xodimi</td><td>2\xa0000\xa0000</td></tr>",
        )
        self.assertContains(response, "<tr><th>Ходим</th><th>Сумма</th></tr>")
        self.assertNotContains(response, "<td>Аванс</td>")
        export = self.client.get(reverse("monthly_report_export"), {"oy": self.MONTH})
        book = load_workbook(BytesIO(export.content))
        rows = list(book["Rasxod"].iter_rows(values_only=True))
        self.assertIn(("Oylik", "Hisobot xodimi", 2000000), rows)
        self.assertEqual(rows[-1], ("Jami", None, 2000000))
        workers = list(book["Xodimlar"].iter_rows(values_only=True))
        self.assertIn(("Hisobot xodimi", 300000, 2000000, 500000, 0, 1800000), workers)

    def test_a_worker_in_debt_shows_it_as_minus_on_the_wage_line(self):
        # −300 000 (the worker's debt) + 2 000 000 earned − 2 500 000 drawn = −800 000
        worker = Employee.objects.create(
            name="Hisobot xodimi", salary=Decimal("2000000"),
            start_month=date(2020, 3, 1), opening_balance=Decimal("-300000"),
        )
        self._spend("2500000", category="Oylik / xodim", employee=worker)
        response = self.client.get(reverse("monthly_report"), {"oy": self.MONTH})
        self.assertEqual(response.context["spent"], Decimal("2000000"))
        self.assertContains(
            response,
            "<tr><td>Hisobot xodimi</td><td>2\xa0000\xa0000</td></tr>",
        )

    def test_a_remainder_paid_next_month_closes_the_month_it_settles(self):
        # March's 500 000 handed over on 05.04: March reads paid in full, April opens
        # with nothing carried and nothing of it drawn.
        worker = Employee.objects.create(
            name="Hisobot xodimi", salary=Decimal("2000000"), start_month=date(2020, 3, 1),
        )
        self._spend("1500000", category="Oylik / xodim", employee=worker)
        Expense.objects.create(
            date=date(2020, 4, 5), wage_month=date(2020, 3, 1), amount=Decimal("500000"),
            category="Oylik / xodim", method=Payment.Method.CASH, created_by=self.admin,
            employee=worker,
        )
        response = self.client.get(reverse("monthly_report"), {"oy": self.MONTH})
        (march,) = response.context["wages"]
        self.assertEqual((march["paid"], march["remaining"]), (Decimal("2000000"), Decimal("0")))
        # The screen's «Berilgan» is only what March itself handed over
        self.assertEqual(
            (march["paid_now"], march["paid_later"]), (Decimal("1500000"), Decimal("500000"))
        )
        # The paper reads March's full wage, however it was split between the months
        self.assertContains(response, "<tr><td>Hisobot xodimi</td><td>2\xa0000\xa0000</td></tr>")
        april = self.client.get(reverse("monthly_report"), {"oy": "2020-04"})
        (row,) = april.context["wages"]
        self.assertEqual((row["carried"], row["paid"]), (Decimal("0"), Decimal("0")))
        # …and April's paper carries April's wage alone, not March's 500 000 on top
        self.assertContains(april, "<tr><td>Hisobot xodimi</td><td>2\xa0000\xa0000</td></tr>")

    def test_money_a_worker_spent_for_the_firm_stays_an_expense(self):
        worker = Employee.objects.create(
            name="Hisobot xodimi", salary=Decimal("2000000"), start_month=date(2020, 3, 1),
        )
        self._spend("70000", employee=worker, counts_against_salary=False)
        ctx = self._report()
        self.assertEqual(ctx["expense_total"], Decimal("70000"))
        self.assertEqual(ctx["employee_debtors"], [])

    def test_a_category_spelled_two_ways_is_one_line(self):
        self._spend("1000", category="СУВ")
        self._spend("2000", category=" сув ")
        self._spend("500", category="МОЙКА")
        rows = self._report()["expenses"]
        self.assertEqual([(r["amount"], r["count"]) for r in rows], [
            (Decimal("3000"), 2), (Decimal("500"), 1),
        ])

    def test_expenses_add_into_the_papers_lines(self):
        self._spend("1000", category="Benzin / transport")
        self._spend("200", category="С/Т")                       # car costs: Прочие
        self._spend("100", category="МОЙКА")
        self._spend("500", category="Ovqat (obed)")
        self._spend("60", category="СУВ")                        # water rides with lunch
        self._spend("300", category="СУВ, Ovqat (obed)")
        self._spend("50", category="Boshqa, СУВ")                # Boshqa gives way: Обед
        self._spend("20", category="Boshqa")                     # alone it is Прочие
        self._spend("400", category="констовар")                 # names none of them
        self._spend("7000", category="ФОАМЛИНЕ ФОЙДА")
        ctx = self._report()
        self.assertEqual(len(ctx["expenses"]), 10)               # the page keeps them all
        lines = [(g["label"], g["amount"]) for g in ctx["expense_groups"]]
        self.assertEqual(lines, [
            ("Бензин", Decimal("1000")),
            ("Обед", Decimal("910")),
            ("Прочие", Decimal("720")),
            ("Клиент фойда", Decimal("7000")),
        ])
        self.assertEqual(sum(a for _, a in lines), ctx["expense_total"])

    def test_printed_sheet_carries_every_expense_line_even_an_empty_one(self):
        self._spend("1000", category="Benzin / transport")
        response = self.client.get(reverse("monthly_report"), {"oy": self.MONTH})
        self.assertContains(response, "<tr><td>Бензин</td><td>1\xa0000</td></tr>")
        self.assertContains(response, "<tr><td>Клиент фойда</td><td>0</td></tr>")
        # The bank's cut is not a chiqim: its own line, never folded into Прочие
        self.assertContains(response, "<tr><td>Перечис процент</td><td>0</td></tr>")

    def test_page_carries_the_one_page_print_sheet(self):
        self._sell()
        response = self.client.get(reverse("monthly_report"), {"oy": self.MONTH})
        self.assertContains(response, 'class="print-sheet"')
        self.assertContains(response, "size: A4 portrait")
        # Laid out as the firm's paper form: its headings, dated the month's last day
        self.assertContains(response, "ОЙЛИК ХИСОБОТИ")
        self.assertContains(response, '<div class="ps-date">31.03.2020</div>')
        self.assertContains(response, "Ахмаджондан олинган юк")

    def test_printed_sheet_carries_the_street_balance_and_the_debt_to_production(self):
        self._sell(is_debt=True)                             # 200 000 owed; tannarx 100 000
        ProductionRemittance.objects.create(
            seller=self.sales1, amount=Decimal("30000"), method=Payment.Method.CASH,
            created_by=self.sales1, date=self.DAY,
        )
        html = self.client.get(reverse("monthly_report"), {"oy": self.MONTH}).content.decode()
        # The paper's column beside Расход, in its order: goods taken, money given,
        # what the clients still owe, and what the firm still owes Ahmadjon.
        boxes = [
            ("Ахмаджондан олинган юк", "100\xa0000"),
            ("Ахмаджонга берилган пул", "30\xa0000"),
            ("Кўчадаги остатка", "200\xa0000"),
            ("Ахмаджондан қарз", "70\xa0000"),
        ]
        for label, amount in boxes:
            self.assertInHTML(
                f'<table class="ps-grid ps-box"><tr><th>{label}</th></tr>'
                f"<tr><td>{amount}</td></tr></table>",
                html,
            )
        at = [html.index(label) for label, _ in boxes]
        self.assertEqual(at, sorted(at))

    def test_page_shows_the_same_column_as_a_table_under_the_production_block(self):
        self._sell(is_debt=True)
        ProductionRemittance.objects.create(
            seller=self.sales1, amount=Decimal("30000"), method=Payment.Method.CASH,
            created_by=self.sales1, date=self.DAY,
        )
        html = self.client.get(reverse("monthly_report"), {"oy": self.MONTH}).content.decode()
        self.assertInHTML(
            '<table class="rep-table rep-ledger">'
            '<tr><td>Ahmadjondan olingan yuk</td><td class="num">100\xa0000</td></tr>'
            '<tr><td>Ahmadjonga berilgan pul</td><td class="num">30\xa0000</td></tr>'
            "<tr><td>Ko'chadagi ostatka</td><td class=\"num\">200\xa0000</td></tr>"
            '<tr class="rep-total"><td>Ahmadjondan qarz</td><td class="num">70\xa0000</td></tr>'
            "</table>",
            html,
        )
        self.assertLess(
            html.index("Ishlab chiqarish bilan hisob-kitob"), html.index("Ahmadjondan olingan yuk"),
        )

    def test_client_debt_is_read_as_of_the_months_last_day(self):
        sale = self._sell(is_debt=True)                      # 200 000 owed from 10.03
        Payment.objects.create(
            sale=sale, amount=Decimal("50000"), method=Payment.Method.CASH,
            kind=Payment.Kind.DEBT, date=date(2020, 4, 5), created_by=self.sales1,
        )
        march = self._report()
        self.assertEqual(march["client_debt_opening"], Decimal("0"))
        self.assertEqual(march["client_debt_closing"], Decimal("200000"))
        april = self._report("2020-04")
        self.assertEqual(april["client_debt_opening"], Decimal("200000"))
        self.assertEqual(april["client_debt_closing"], Decimal("150000"))

    def _prepay(self, client, seller, amount, day):
        return Payment.objects.create(
            client=client, amount=Decimal(amount), method=Payment.Method.CASH,
            kind=Payment.Kind.ADVANCE_IN, date=day, created_by=seller,
        )

    def test_street_balance_is_the_debt_less_what_clients_prepaid(self):
        self._sell(is_debt=True)                             # client1 owes 200 000
        # Someone else's prepayment comes off too: the figure is the whole street's.
        self._prepay(self.client2, self.sales1, "20000", self.DAY)
        self._prepay(self.client2, self.sales1, "5000", date(2020, 4, 5))
        ctx = self._report()
        self.assertEqual(ctx["client_debt_closing"], Decimal("200000"))
        self.assertEqual(ctx["client_advance_closing"], Decimal("20000"))
        self.assertEqual(ctx["street_balance_closing"], Decimal("180000"))
        html = self.client.get(reverse("monthly_report"), {"oy": self.MONTH}).content.decode()
        self.assertInHTML(
            '<table class="ps-grid ps-box"><tr><th>Кўчадаги остатка</th></tr>'
            "<tr><td>180\xa0000</td></tr></table>",
            html,
        )
        self.assertInHTML("<tr><td>Ko'chadagi ostatka</td><td class=\"num\">180\xa0000</td></tr>", html)
        # The next month opens on what this one closed on, and takes the April deposit.
        april = self._report("2020-04")
        self.assertEqual(april["street_balance_opening"], Decimal("180000"))
        self.assertEqual(april["street_balance_closing"], Decimal("175000"))

    def test_an_advance_spent_on_a_receipt_comes_off_the_street_balance_only_once(self):
        sale = self._sell(is_debt=True)                      # 200 000 owed
        self._prepay(self.client1, self.sales1, "50000", self.DAY)
        Payment.objects.create(
            sale=sale, client=self.client1, amount=Decimal("30000"),
            method=Payment.Method.CASH, kind=Payment.Kind.ADVANCE_USED,
            date=self.DAY, created_by=self.sales1,
        )
        ctx = self._report()
        self.assertEqual(ctx["client_debt_closing"], Decimal("170000"))
        self.assertEqual(ctx["client_advance_closing"], Decimal("20000"))
        self.assertEqual(ctx["street_balance_closing"], Decimal("150000"))

    def test_a_seller_filter_takes_off_only_that_sellers_advances(self):
        self._sell(is_debt=True)
        self._prepay(self.client1, self.sales1, "20000", self.DAY)
        self._prepay(self.client2, self.sales2, "7000", self.DAY)
        url = reverse("monthly_report")
        ctx = self.client.get(url, {"oy": self.MONTH, "rep": self.sales1.pk}).context
        self.assertEqual(ctx["street_balance_closing"], Decimal("180000"))
        ctx = self.client.get(url, {"oy": self.MONTH, "rep": self.sales2.pk}).context
        self.assertEqual(ctx["street_balance_closing"], Decimal("-7000"))

    def test_export_shows_the_debt_the_advance_and_the_street_balance(self):
        self._sell(is_debt=True)
        self._prepay(self.client2, self.sales1, "20000", self.DAY)
        response = self.client.get(reverse("monthly_report_export"), {"oy": self.MONTH})
        book = load_workbook(BytesIO(response.content))
        summary = dict(list(book["Xulosa"].iter_rows(values_only=True))[1:])
        self.assertEqual(summary["Mijozlar qarzi: oy oxirida"], 200000)
        self.assertEqual(summary["Oldindan to'langan: oy oxirida"], 20000)
        self.assertEqual(summary["Ko'chadagi ostatka: oy oxirida"], 180000)

    def test_todays_client_debt_is_the_qarzlar_total(self):
        self._sell(is_debt=True)
        make_sale(self.client2, self.sales2, self.p, weight="3", price="20000", is_debt=True)
        owed = Sale.objects.outstanding().aggregate(s=Sum("remaining"))["s"]
        today = timezone.localdate()
        ctx = self._report(f"{today:%Y-%m}")
        self.assertEqual(ctx["client_debt_closing"], owed)
        self.assertTrue(ctx["is_open_month"])

    def test_production_block_adds_up_to_the_kassa_debt(self):
        self._sell()
        ProductionRemittance.objects.create(
            seller=self.sales1, amount=Decimal("30000"), method=Payment.Method.CASH,
            created_by=self.sales1, date=self.DAY,
        )
        p = self._report()["production"]
        self.assertEqual(p["opening"], Decimal("0"))
        self.assertEqual(p["taken"], Decimal("100000"))
        self.assertEqual(p["paid"], Decimal("30000"))
        self.assertEqual(p["closing"], Decimal("70000"))
        self.assertEqual(
            p["closing"],
            _kassa_summary(date(2020, 3, 1), date(2020, 3, 31))["production_debt"],
        )
        # ...and the next month opens on what this one closed on
        self.assertEqual(self._report("2020-04")["production"]["opening"], Decimal("70000"))

    def test_page_is_for_admin_and_manager_only(self):
        url = reverse("monthly_report")
        self.assertContains(self.client.get(url, {"oy": self.MONTH}), "Sof foyda")
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.force_login(self.sales1)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.get(reverse("monthly_report_export")).status_code, 403)
        self.assertNotContains(self.client.get(reverse("sale_list")), "Oylik hisobot")

    def test_export_carries_the_summary_and_the_tables_behind_it(self):
        self._sell()
        self._spend("30000")
        response = self.client.get(reverse("monthly_report_export"), {"oy": self.MONTH})
        self.assertEqual(response["Content-Type"], XLSX_CONTENT_TYPE)
        book = load_workbook(BytesIO(response.content))
        self.assertEqual(
            book.sheetnames, ["Xulosa", "Sotilgan yuk", "Mahsulotlar", "Rasxod", "Xodimlar"]
        )
        summary = dict(list(book["Xulosa"].iter_rows(values_only=True))[1:])
        self.assertEqual(summary["Foyda"], 100000)
        self.assertEqual(summary["Jami rasxod"], 30000)
        self.assertEqual(summary["Sof foyda"], 70000)
        sold = list(book["Sotilgan yuk"].iter_rows(values_only=True))
        self.assertEqual(sold[1], ("Hisobot test", 10, 200000, 100000, 100000))
        self.assertEqual(sold[-1][0], "Jami")

    def test_a_seller_filter_narrows_the_month_to_that_seller(self):
        self._sell()                                                     # sales1, 10 kg
        make_sale(
            self.client2, self.sales2, self.p, weight="3", price="20000",
            date=self.DAY, is_debt=True,
        )
        for seller, amount in ((self.sales1, "30000"), (self.sales2, "7000")):
            Expense.objects.create(
                date=self.DAY, amount=Decimal(amount), category="Benzin / transport",
                method=Payment.Method.CASH, created_by=seller,
            )
        url = reverse("monthly_report")
        self.assertEqual(self._report()["totals"]["kg"], Decimal("13"))
        ctx = self.client.get(url, {"oy": self.MONTH, "rep": self.sales2.pk}).context
        self.assertEqual(ctx["totals"]["kg"], Decimal("3"))
        self.assertEqual(ctx["expense_total"], Decimal("7000"))
        self.assertEqual(ctx["production"]["taken"], Decimal("30000"))
        self.assertEqual(ctx["client_debt_closing"], Decimal("60000"))
        ctx = self.client.get(url, {"oy": self.MONTH, "rep": self.sales1.pk}).context
        self.assertEqual(ctx["totals"]["kg"], Decimal("10"))
        self.assertEqual(ctx["expense_total"], Decimal("30000"))
        self.assertEqual(ctx["client_debt_closing"], Decimal("0"))

    def test_a_sellers_report_carries_the_workers_their_till_paid(self):
        mine = Employee.objects.create(
            name="Birinchining xodimi", salary=Decimal("2000000"), start_month=date(2020, 3, 1),
        )
        theirs = Employee.objects.create(
            name="Ikkinchining xodimi", salary=Decimal("1000000"), start_month=date(2020, 3, 1),
        )
        for worker, seller in ((mine, self.sales1), (theirs, self.sales2)):
            Expense.objects.create(
                date=self.DAY, amount=Decimal("100000"), category="Oylik / xodim",
                method=Payment.Method.CASH, created_by=seller, employee=worker,
            )
        url = reverse("monthly_report")
        ctx = self.client.get(url, {"oy": self.MONTH, "rep": self.sales1.pk}).context
        self.assertEqual([w["employee"] for w in ctx["wages"]], [mine])
        self.assertEqual(ctx["wage_total"], Decimal("2000000"))
        # Ticking workers overrides the guess
        ctx = self.client.get(
            url, {"oy": self.MONTH, "rep": self.sales1.pk, "xodim": [theirs.pk]}
        ).context
        self.assertEqual([w["employee"] for w in ctx["wages"]], [theirs])
        # No seller: the whole firm, every worker
        self.assertEqual(len(self._report()["wages"]), 2)

    def test_the_printed_heading_and_the_export_are_the_sellers(self):
        self.sales2.first_name, self.sales2.last_name = "Umida", "Ismaylova"
        self.sales2.firm_name = "Polimer111"
        self.sales2.save()
        params = {"oy": self.MONTH, "rep": self.sales2.pk}
        response = self.client.get(reverse("monthly_report"), params)
        self.assertContains(response, '<div class="ps-firm">ООО “POLIMER111” MCHJ</div>')
        self.assertContains(response, "УМИДА ИСМАЙЛОВА&emsp;ОЙЛИК ХИСОБОТИ")
        export = self.client.get(reverse("monthly_report_export"), params)
        self.assertIn("oylik-hisobot-2020-03-t_sales2.xlsx", export["Content-Disposition"])
        # The whole firm's report is no one seller's
        whole = self.client.get(reverse("monthly_report"), {"oy": self.MONTH})
        self.assertNotContains(whole, 'class="ps-firm"')
        self.assertEqual(_uz_cyrillic("G'ayrat O'ktamov Eshmatov"), "ҒАЙРАТ ЎКТАМОВ ЭШМАТОВ")
