"""Tests for amounts paid outside the PlayStation Store."""

import contextlib
import csv
import json
import stat

import pytest
from typer.testing import CliRunner

from psn_transactions import classify, overrides, payments
from psn_transactions import enrich as store_enrich
from psn_transactions import export as csv_export
from psn_transactions.cli import app
from psn_transactions.errors import PSNTransactionsError


def product(item_id, name="Example Game", total=0, sku_type="VOUCHER"):
    return {
        "orderItemId": item_id,
        "productName": name,
        "skuId": f"EX0001-PPSA00001_00-{item_id}-EV02",
        "skuType": sku_type,
        "total": total,
        "totalFormatted": f"${total / 100:.2f}",
    }


def transaction(item, tx_type="VOUCHER_PURCHASE", date="2026-01-02T10:00:00.000Z"):
    return {
        "id": f"TX-{item['orderItemId']}",
        "date": date,
        "transactionType": tx_type,
        "displayOfTransactionValue": item["totalFormatted"],
        "chargeDetails": [],
        "purchaseDetails": {"productPurchases": [item]},
    }


HISTORY = [
    transaction(product("BOUGHT")),
    transaction(product("GIFT"), date="2026-01-03T10:00:00.000Z"),
    transaction(product("STORE", total=1000, sku_type="STANDARD"), "PRODUCT_PURCHASE"),
    transaction(product("CLAIM", sku_type="STANDARD"), "PRODUCT_PURCHASE"),
]


def write_payments(rows):
    path = payments.PAYMENTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=payments.PAYMENT_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def read_payments():
    with payments.PAYMENTS_FILE.open(newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


class TestLoadPayments:
    def test_missing_file_means_no_payments(self):
        assert payments.load_payments("en-au") == {}

    @pytest.mark.parametrize(
        ("amount", "locale", "minor"),
        [
            ("48", "en-au", 4800),
            ("$48.5", "en-au", 4850),
            ("0", "en-au", 0),
            ("0.29", "en-au", 29),
            ("¥7980", "ja-jp", 7980),
        ],
    )
    def test_amounts_become_minor_units(self, amount, locale, minor):
        write_payments([{"order_item_id": "A", "amount": amount}])

        assert payments.load_payments(locale)["A"]["minor"] == minor

    def test_blank_amount_is_not_a_recorded_payment(self):
        write_payments([{"order_item_id": "A"}])

        assert payments.load_payments("en-au") == {}

    @pytest.mark.parametrize(
        ("rows", "message"),
        [
            ([{"order_item_id": "A", "amount": "1,250.00"}], "row 2 has an invalid amount"),
            ([{"order_item_id": "A", "amount": "-5"}], "row 2 has an invalid amount"),
            ([{"order_item_id": "A", "amount": "1.005"}], "row 2 has an invalid amount"),
            ([{"amount": "5"}], "row 2 has an amount but no order_item_id"),
            ([{"order_item_id": "5.06543E+11", "amount": "5"}], "reformatted"),
            (
                [{"order_item_id": "A"}, {"order_item_id": "A", "amount": "5"}],
                "row 3 repeats an order_item_id",
            ),
            (
                [{"order_item_id": "A", "amount": "5", "paid_date": "02/01/2026"}],
                "row 2 has an invalid paid_date",
            ),
        ],
    )
    def test_invalid_rows_are_rejected(self, rows, message):
        write_payments(rows)

        with pytest.raises(PSNTransactionsError, match=message):
            payments.load_payments("en-au")

    def test_amount_column_is_required(self):
        payments.PAYMENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        payments.PAYMENTS_FILE.write_text("order_item_id\nA\n")

        with pytest.raises(PSNTransactionsError, match="amount"):
            payments.load_payments("en-au")


class TestVouchersCommand:
    def run(self, tmp_path):
        source = tmp_path / "raw.json"
        source.write_text(json.dumps(HISTORY))
        return CliRunner().invoke(app, ["vouchers", "--input", str(source)])

    def test_lists_only_vouchers_and_can_be_repeated(self, tmp_path):
        result = self.run(tmp_path)

        assert result.exit_code == 0, result.output
        assert "Added 2 vouchers" in result.output
        assert [row["order_item_id"] for row in read_payments()] == ["GIFT", "BOUGHT"]
        assert stat.S_IMODE(payments.PAYMENTS_FILE.stat().st_mode) == 0o600

        before = payments.PAYMENTS_FILE.read_bytes()
        assert "Added 0 vouchers" in self.run(tmp_path).output
        assert payments.PAYMENTS_FILE.read_bytes() == before

    def test_keeps_recorded_rows_and_extra_columns(self, tmp_path):
        payments.PAYMENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        payments.PAYMENTS_FILE.write_text(
            "order_item_id,amount,mine\nBOUGHT,48.00,keep\n"
        )

        assert "1 have no amount" in self.run(tmp_path).output

        rows = read_payments()
        assert [row["order_item_id"] for row in rows] == ["GIFT", "BOUGHT"]
        assert (rows[1]["amount"], rows[1]["mine"]) == ("48.00", "keep")


    def test_repeated_items_are_listed_once(self):
        item = transaction(product("SAME"))

        assert payments.seed_payments([item, {**item, "id": "TX-2"}], "en-au") == (1, 1)

    def test_columns_must_have_unique_names(self, tmp_path):
        payments.PAYMENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        text = "order_item_id,amount,notes,,\nBOUGHT,5,n,first,second\n"
        payments.PAYMENTS_FILE.write_text(text)

        assert self.run(tmp_path).exit_code == 1
        assert payments.PAYMENTS_FILE.read_text() == text


class TestEnrichedCosts:
    def export(self, tmp_path, monkeypatch, *, metadata=None, **options):
        source = tmp_path / "raw.json"
        output = tmp_path / "out.csv"
        source.write_text(json.dumps(HISTORY))
        monkeypatch.setattr(store_enrich, "SKU_CACHE_FILE", tmp_path / "cache.json")
        monkeypatch.setattr(store_enrich, "_store_session", lambda: contextlib.nullcontext())
        monkeypatch.setattr(
            store_enrich,
            "_fetch_sku",
            lambda sku, session=None: {
                "status": "success" if metadata else "not_found",
                "metadata": metadata or {},
                "cached": False,
            },
        )
        csv_export.enrich_csv(json_path=str(source), csv_path=str(output), **options)
        with output.open(newline="", encoding="utf-8") as file:
            return {row["order_item_id"]: row for row in csv.DictReader(file)}

    def test_costs_keep_sony_figures_and_leave_unknown_vouchers_blank(
        self, tmp_path, monkeypatch, capsys
    ):
        write_payments(
            [
                {
                    "order_item_id": "BOUGHT",
                    "amount": "48",
                    "paid_date": "2025-12-30",
                    "source": "Example Retailer",
                },
                {"order_item_id": "STORE", "amount": "2.50"},
                {"order_item_id": "GONE", "amount": "9"},
            ]
        )

        rows = self.export(tmp_path, monkeypatch)

        bought = rows["BOUGHT"]
        assert (bought["paid"], bought["paid_minor"]) == ("$0.00", "0")
        assert (bought["external_paid"], bought["external_paid_minor"]) == (
            "48.00",
            "4800",
        )
        assert bought["external_source"] == "Example Retailer"
        assert bought["external_paid_date"] == "2025-12-30"
        assert (bought["total_cost"], bought["total_cost_minor"]) == ("48.00", "4800")
        assert bought["purchase_method"] == "voucher"
        assert rows["STORE"]["total_cost_minor"] == "1250"
        assert rows["STORE"]["purchase_method"] == "store"
        assert rows["CLAIM"]["total_cost_minor"] == "0"
        assert rows["GIFT"]["total_cost"] == rows["GIFT"]["total_cost_minor"] == ""
        output = capsys.readouterr().out
        assert "Vouchers with no recorded cost: 1" in output
        assert "not matched to any purchase: 1" in output

    def test_paid_only_includes_vouchers_bought_elsewhere(self, tmp_path, monkeypatch):
        write_payments(
            [
                {"order_item_id": "BOUGHT", "amount": "48"},
                {"order_item_id": "GIFT", "amount": "0"},
            ]
        )

        rows = self.export(tmp_path, monkeypatch, paid_only=True)

        assert {key: row["inclusion_reason"] for key, row in rows.items()} == {
            "BOUGHT": "external_payment",
            "STORE": "paid",
        }

    def test_unidentified_bought_voucher_is_left_for_curation(
        self, tmp_path, monkeypatch
    ):
        write_payments([{"order_item_id": "BOUGHT", "amount": "48"}])

        rows = self.export(tmp_path, monkeypatch)

        assert rows["BOUGHT"]["category"] == "Other"
        assert rows["GIFT"]["category"] == "Voucher"

    def test_store_metadata_classifies_a_voucher(self, tmp_path, monkeypatch):
        write_payments([{"order_item_id": "BOUGHT", "amount": "48"}])

        rows = self.export(tmp_path, monkeypatch, metadata={"content_type": "BUNDLE"})

        assert rows["BOUGHT"]["category"] == "Bundle"
        assert rows["BOUGHT"]["product_key"].endswith("|EX0001-PPSA00001_00-BOUGHT")


@pytest.mark.parametrize(
    ("name", "category"),
    [
        ("PlayStation Plus: 12 Month Membership", "Subscription"),
        ("PlayStation Plus Example Avatar", "Voucher"),
    ],
)
def test_paid_ps_plus_voucher_is_not_a_game(name, category):
    [row] = csv_export.flatten_transactions(
        [transaction(product("PLUS", name=name))],
        {},
        True,
        payments={"PLUS": {"minor": 7995, "source": "", "paid_date": ""}},
    )

    assert row["category"] == category
    assert row["total_cost"] == "79.95"


@pytest.mark.parametrize(
    ("tx_type", "sku_type", "method"),
    [
        ("PRODUCT_PURCHASE", "VOUCHER", "voucher"),
        ("VOUCHER_PURCHASE", "STANDARD", "voucher"),
        ("PRODUCT_PURCHASE", "PRE_ORDER", "store"),
        ("SOMETHING_NEW", "STANDARD", ""),
    ],
)
def test_purchase_method(tx_type, sku_type, method):
    assert classify.purchase_method(tx_type, sku_type) == method


@pytest.mark.parametrize(
    ("sku", "base"),
    [
        ("EX0001-CUSA00001_00-EXAMPLEGAME00001-E001", "EX0001-CUSA00001_00-EXAMPLEGAME00001"),
        ("EX0001-CUSA00001_00-EXAMPLEGAME00001-EV02", "EX0001-CUSA00001_00-EXAMPLEGAME00001"),
        ("EX0001-CUSA00001_00-EXAMPLEGAME00001-EP01", "EX0001-CUSA00001_00-EXAMPLEGAME00001"),
        ("EX0001-CUSA00001_00-EXAMPLEGAME00001-E00A", "EX0001-CUSA00001_00-EXAMPLEGAME00001"),
        ("EX0001-CUSA00001_00-EXAMPLEGAME00001", "EX0001-CUSA00001_00-EXAMPLEGAME00001"),
        ("EX0001-NPVB00001_CN-0000000000000001-EXAMPLE00", "EX0001-NPVB00001_CN-0000000000000001-EXAMPLE00"),
    ],
)
def test_sku_base_removes_only_variant_endings(sku, base):
    assert classify.sku_base(sku) == base


def test_override_keys_with_old_sku_endings_still_apply(isolated_overrides_file):
    isolated_overrides_file.parent.mkdir(parents=True, exist_ok=True)
    isolated_overrides_file.write_text(
        "product_key,game\nen-au|EX0001-CUSA00001_00-EXAMPLEGAME00001-EP02,Example\n"
    )

    assert set(overrides.load_overrides()) == {
        "en-au|EX0001-CUSA00001_00-EXAMPLEGAME00001"
    }


@pytest.mark.parametrize("first_game", ["", "Example"])
def test_override_rows_that_become_one_product_are_refused(
    isolated_overrides_file, tmp_path, first_game
):
    key = "en-au|EX0001-CUSA00001_00-EXAMPLEGAME00001"
    text = f"product_key,game,notes\n{key}-EV02,{first_game},keep\n{key},Example,\n"
    isolated_overrides_file.parent.mkdir(parents=True, exist_ok=True)
    isolated_overrides_file.write_text(text)
    enriched = tmp_path / "enriched.csv"
    enriched.write_text("product_key,product,category\n")

    with pytest.raises(PSNTransactionsError, match="rows 2 and 3 are now the same"):
        overrides.load_overrides()
    with pytest.raises(PSNTransactionsError, match="rows 2 and 3"):
        overrides.seed_overrides(enriched)
    assert isolated_overrides_file.read_text() == text
