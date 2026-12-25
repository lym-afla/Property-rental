"""The Wealth export is a read-only financial boundary, scoped by OIDC identity."""
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection

from rentals.models import OIDCIdentity, Property_capital_structure, Transaction
from rentals.tests.factories import (
    LeaseRentFactory, PropertyFactory, TenantFactory, TransactionFactory, UserFactory,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def source():
    user = UserFactory()
    OIDCIdentity.objects.create(user=user, subject="wealth-sub", issuer="https://auth.example/")
    prop = PropertyFactory(owned_by=user.landlord, name="Investment flat", currency="GBP")
    observation = Property_capital_structure.objects.create(
        property=prop, capital_structure_date=date(2024, 1, 1),
        capital_structure_value=Decimal("150000"), capital_structure_debt=Decimal("0"),
    )
    return user, prop, observation


def export(source, **kwargs):
    from rentals.services.wealth_export import build_wealth_export
    return build_wealth_export(subject="wealth-sub", as_of=date(2024, 3, 15), **kwargs)


def test_export_is_read_only_scoped_and_hashes_content(source, tmp_path):
    _, prop, observation = source
    TransactionFactory(property=prop, date=date(2024, 2, 1), category="utilities", amount=Decimal("-40"), currency="GBP", comment="PRIVATE COMMENT")
    other = PropertyFactory(name="PRIVATE OTHER PROPERTY")
    Property_capital_structure.objects.create(property=other, capital_structure_date=date(2024, 1, 1), capital_structure_value=1, capital_structure_debt=0)
    out = tmp_path / "rent.json"

    def readonly(execute, sql, params, many, context):
        assert sql.lstrip().upper().startswith("SELECT"), sql
        return execute(sql, params, many, context)

    with connection.execute_wrapper(readonly):
        call_command("export_wealth", out=str(out), subject="wealth-sub", as_of="2024-03-15", stdout=StringIO())
        data = export(source)
    written = json.loads(out.read_text())
    assert {k: v for k, v in written.items() if k != "generated_at"} == {k: v for k, v in data.items() if k != "generated_at"}
    assert data["version"] == "v1.1"
    assert data["subject_id"] == "wealth-sub"
    assert [p["id"] for p in data["properties"]] == [str(prop.pk)]
    assert data["transactions"][0]["type"] == "cost"
    assert data["transactions"][0]["amount"] == "40.00"
    assert data["capital_observations"][0]["updated_at"] == observation.updated_at.isoformat()
    assert "PRIVATE" not in json.dumps(data)
    old_version = data["properties"][0]["version"]
    prop.name = "Renamed flat"
    prop.save()
    assert export(source)["properties"][0]["version"] != old_version


def test_subject_must_match_exactly_one_external_identity(source):
    from rentals.services.wealth_export import WealthExportError, build_wealth_export
    with pytest.raises(WealthExportError, match="subject"):
        build_wealth_export(subject="missing")
    second = UserFactory()
    OIDCIdentity.objects.create(user=second, subject="wealth-sub", issuer="https://other.example/")
    with pytest.raises(WealthExportError, match="issuer"):
        export(source)
    assert export(source, issuer="https://auth.example/")["properties"]


def test_partial_observations_carry_forward_without_backfill(source):
    _, prop, _ = source
    Property_capital_structure.objects.create(property=prop, capital_structure_date=date(2024, 2, 1), capital_structure_value=160000)
    data = export(source)
    assert [(o["date"], o["value"], o["debt_balance"]) for o in data["capital_observations"]] == [
        ("2024-01-01", "150000.00", "0.00"), ("2024-02-01", "160000.00", "0.00"),
    ]
    assert data["properties"][0]["value_date"] == "2024-02-01"
    from rentals.services.wealth_export import WealthExportError
    Property_capital_structure.objects.filter(property=prop).update(capital_structure_debt=None)
    with pytest.raises(WealthExportError, match="debt"):
        export(source)


def test_export_rejects_currency_mismatch_and_unsupported_income(source):
    from rentals.services.wealth_export import WealthExportError
    _, prop, _ = source
    tx = TransactionFactory(property=prop, date=date(2024, 2, 1), amount=10, currency="USD")
    with pytest.raises(WealthExportError, match="currency"):
        export(source)
    Transaction.objects.filter(pk=tx.pk).update(currency="GBP", category="unknown")
    with pytest.raises(WealthExportError, match="category"):
        export(source)


def test_command_does_not_replace_output_on_invalid_source(source, tmp_path):
    out = tmp_path / "rent.json"
    out.write_text("previous export")
    with pytest.raises(CommandError):
        call_command("export_wealth", out=str(out), subject="missing", stdout=StringIO())
    assert out.read_text() == "previous export"


def test_loan_history_and_payments_export_with_real_timestamps(source, tmp_path):
    from rentals.models import Loan
    _, prop, _ = source
    loan = Loan.objects.create(property=prop, lender="Bank", currency="GBP", start_date=date(2024, 1, 1), reference="PRIVATE ACCOUNT")
    Property_capital_structure.objects.create(property=prop, capital_structure_date=date(2024, 2, 1), capital_structure_debt=50000, loan=loan)
    Property_capital_structure.objects.create(property=prop, capital_structure_date=date(2024, 3, 1), capital_structure_debt=49500, loan=loan)
    interest = TransactionFactory(property=prop, category="loan_interest", loan=loan, amount=Decimal("100"), currency="GBP", date=date(2024, 3, 1))
    principal = TransactionFactory(property=prop, category="loan_principal", loan=loan, amount=Decimal("500"), currency="GBP", date=date(2024, 3, 1))
    reimbursement = TransactionFactory(property=prop, category="cost_reimbursement", amount=Decimal("30"), currency="GBP", date=date(2024, 3, 1))
    data = export(source)
    (tmp_path / "wealth-v11.json").write_text(json.dumps(data))
    assert len(data["capital_observations"]) == 3
    assert data["properties"][0]["debt_balance"] == "49500.00"
    assert data["loans"][0]["id"] == str(loan.pk)
    assert "PRIVATE" not in json.dumps(data)
    by_id = {tx["id"]: tx for tx in data["transactions"]}
    assert by_id[f"transaction:{interest.pk}"]["type"] == "interest"
    assert by_id[f"transaction:{principal.pk}"]["loan_id"] == str(loan.pk)
    assert by_id[f"transaction:{reimbursement.pk}"]["type"] == "cost_reimbursement"
    assert by_id[f"transaction:{interest.pk}"]["updated_at"] == interest.updated_at.isoformat()
    previous = by_id[f"transaction:{principal.pk}"]["version"]
    Transaction.objects.filter(pk=principal.pk).update(updated_at=datetime(2025, 1, 1, tzinfo=timezone.utc))
    assert {tx["id"]: tx for tx in export(source)["transactions"]}[f"transaction:{principal.pk}"]["version"] == previous
    Transaction.objects.filter(pk=principal.pk).update(amount=600)
    assert {tx["id"]: tx for tx in export(source)["transactions"]}[f"transaction:{principal.pk}"]["version"] != previous


def test_deposit_application_offsets_cash_and_retains_income_once(source):
    from rentals.tests.shared_fx_helpers import seed_anchors
    for day in (date(2024, 1, 1), date(2024, 1, 10), date(2024, 2, 1), date(2024, 3, 1)):
        seed_anchors(day, {"GBP": "0.8"}, observation_dates={"GBP": day})
    from rentals.services.deposits import create_movement
    _, prop, _ = source
    tenant = TenantFactory(property=prop, first_name="PRIVATE TENANT", lease_start=date(2024, 1, 1), payday=1)
    LeaseRentFactory(tenant=tenant, date_rent_set=date(2024, 1, 1), rent=1000, currency="GBP")
    received = create_movement(tenant, date=date(2024, 1, 1), kind="received", currency="GBP", amount=Decimal("1500"))
    applied = create_movement(tenant, date=date(2024, 1, 10), kind="applied", currency="GBP", amount=Decimal("400"), applied_to="rent")
    TransactionFactory(property=prop, tenant=tenant, date=date(2024, 1, 10), category="rent", currency="GBP", amount=600)
    returned = create_movement(tenant, date=date(2024, 2, 1), kind="returned", currency="GBP", amount=Decimal("100"))
    data = export(source)
    assert data["deposits"][0]["amount"] == "1000.00"
    assert data["arrears"][0]["amount"] == "2000.00"
    assert sum(Decimal(tx["amount"]) for tx in data["transactions"] if tx["type"] == "rent") == 1000
    assert [(tx["type"], tx["amount"]) for tx in data["transactions"] if tx["id"].startswith("deposit:")] == [
        ("deposit_in", "1500.00"), ("deposit_out", "400.00"), ("deposit_out", "100.00"),
    ]
    assert "PRIVATE TENANT" not in json.dumps(data)
    extended = export(source, version="v1.3")
    application = next(t for t in extended["transactions"] if t["id"] == f"transaction:{applied.transaction_id}")
    assert application["settlement_kind"] == "deposit_applied"
    assert application["deposit_id"] == f"deposit:{applied.pk}"
    assert [t["type"] for t in extended["transactions"] if t["settlement_kind"] == "cash"] == [
        "deposit_in", "deposit_out",
    ]
    # Moving money from the deposit to rent must not create an extra bank receipt.
    on_application = [tx for tx in data["transactions"] if tx["date"] == "2024-01-10"]
    assert sum(Decimal(tx["amount"]) * (-1 if tx["type"] == "deposit_out" else 1) for tx in on_application) == 600


def test_conflicting_same_date_observations_are_rejected(source):
    from rentals.services.wealth_export import WealthExportError
    _, prop, _ = source
    Property_capital_structure.objects.create(property=prop, capital_structure_date=date(2024, 1, 1), capital_structure_value=160000)
    with pytest.raises(WealthExportError, match="conflicting"):
        export(source)


def test_same_date_complementary_observations_become_one_snapshot(source):
    _, prop, observation = source
    Property_capital_structure.objects.filter(pk=observation.pk).update(capital_structure_debt=None)
    Property_capital_structure.objects.create(property=prop, capital_structure_date=date(2024, 1, 1), capital_structure_debt=0)
    data = export(source)
    assert len(data["capital_observations"]) == 1
    assert data["capital_observations"][0]["value"] == "150000.00"
    assert data["capital_observations"][0]["debt_balance"] == "0.00"


def test_invalid_property_currency_is_rejected_before_writing(source):
    from rentals.models import Property
    from rentals.services.wealth_export import WealthExportError
    _, prop, _ = source
    Property.objects.filter(pk=prop.pk).update(currency="gbp")
    with pytest.raises(WealthExportError, match="currency"):
        export(source)


def test_opening_and_converted_receipts_export_once(source):
    from rentals.tests.shared_fx_helpers import seed_anchors
    for month in (1, 2, 3):
        day = date(2024, month, 1)
        seed_anchors(day, {"GBP": "0.8"}, observation_dates={"GBP": day})
    from rentals.services.deposits import create_movement, convert_transaction
    _, prop, _ = source
    old = TenantFactory(property=prop, lease_start=date(2024, 1, 1))
    new = TenantFactory(property=prop, lease_start=date(2024, 3, 1))
    for tenant in (old, new):
        LeaseRentFactory(tenant=tenant, date_rent_set=tenant.lease_start, rent=650, currency="GBP")
    create_movement(old, kind="opening", amount=Decimal("650"), currency="GBP", date=old.lease_start)
    rent = TransactionFactory(property=prop, tenant=old, category="rent", currency="GBP",
                              date=date(2024, 2, 1), amount=Decimal("650"))
    create_movement(old, kind="applied", amount=rent.amount, currency="GBP", date=rent.date,
                    transaction=rent, applied_to="rent")
    ids = []
    for day in (1, 10):
        tx = TransactionFactory(property=prop, tenant=new, category="cost_reimbursement",
                                currency="GBP", amount=Decimal("425"), date=date(2024, 3, day))
        ids.append(f"transaction:{tx.pk}")
        convert_transaction(new, tx)
    data = export(source)
    assert [(d["as_of"], d["amount"]) for d in data["deposits"]] == [
        ("2024-01-01", "650.00"), ("2024-03-15", "850.00"),
    ]
    assert [t["type"] for t in data["transactions"]] == ["rent", "deposit_out", "deposit_in", "deposit_in"]
    assert [t["id"] for t in data["transactions"][-2:]] == ids


def test_v13_classification_corrections_and_legacy_compatibility(source, client, tmp_path):
    user, prop, _ = source
    client.force_login(user)
    tx = TransactionFactory(property=prop, category="tax", currency="GBP", amount=Decimal("70"))
    endpoint = f"/api/v1/transactions/{tx.pk}/"
    original = export(source)["transactions"][0]
    assert export(source, version="v1.2")["transactions"] == [original]
    legacy = export(source, version="v1")
    assert "loan_id" not in legacy["transactions"][0] and "loans" not in legacy
    previous = export(source, version="v1.3")["transactions"][0]
    assert previous["settlement_kind"] == previous["tax_kind"] == "unknown"
    for change in ({"tax_kind": "income_tax"}, {"settlement_kind": "allocation"},
                   {"tax_kind": "property_charge"}, {"settlement_kind": "cash"},
                   {"category": "utilities", "tax_kind": None}, {"category": "management"}):
        response = client.patch(endpoint, change, content_type="application/json")
        assert response.status_code == 200
        current = export(source, version="v1.3")["transactions"][0]
        assert change.items() <= current.items()
        assert current["id"] == previous["id"] and current["amount"] == "70.00"
        assert current["version"] != previous["version"]
        assert current["updated_at"] > previous["updated_at"]
        assert export(source)["transactions"][0]["version"] == original["version"]
        previous = current
    assert client.patch(endpoint, {"settlement_kind": "wire"}, content_type="application/json").status_code == 400
    out = tmp_path / "v13.json"
    call_command("export_wealth", subject="wealth-sub", out=str(out), export_version="v1.3")
    assert json.loads(out.read_text())["transactions"] == [previous]


def test_v13_fee_history_replacement_loan_and_download_isolation(source, client):
    from rentals.models import LoanCapitalisedFee
    from rentals.tests.test_loans import make_loan

    user, prop, _ = source
    old, new = make_loan(prop), make_loan(prop)
    tx = TransactionFactory(property=prop, category="loan_interest", loan=old, currency="GBP", amount=Decimal("50"))
    foreign = make_loan(PropertyFactory(currency="GBP"))
    other_tx = TransactionFactory(property=foreign.property, category="loan_interest", loan=foreign,
                                  currency="GBP", amount=Decimal("50"))
    LoanCapitalisedFee.objects.create(loan=foreign, date=date(2025, 5, 1), amount=50, description="PRIVATE")
    standalone = LoanCapitalisedFee.objects.create(loan=new, date=date(2025, 4, 1), amount=20, kind="fee")
    url = "/api/v1/wealth-export/v1.3/"
    assert client.get(url).status_code in (401, 403)
    client.force_login(user)
    payload = {"loan": new.pk, "kind": "interest", "date": "2025-05-01", "amount": "50",
               "transaction": tx.pk, "description": "Rolled interest"}
    fees = "/api/v1/loan-capitalised-fees/"
    for change in ({"transaction": other_tx.pk}, {"amount": "55"}, {"kind": "fee"}):
        assert client.post(fees, {**payload, **change}).status_code == 400
    created = client.post(fees, payload)
    assert created.status_code == 201
    assert client.post(fees, payload).status_code == 400
    response = client.get(url, {"subject": "another-user"})
    assert response.status_code == 200 and "attachment" in response["Content-Disposition"]
    assert b"PRIVATE" not in response.content
    data = export(source, version="v1.3")
    assert response.json()["transactions"] == data["transactions"]
    first, linked = data["capitalised_fees"]
    assert first["id"] == f"capitalised_fee:{standalone.pk}" and first["transaction_id"] is None
    row, = data["transactions"]
    assert linked["transaction_id"] == row["id"] and row["capitalised_fee_id"] == linked["id"]
    assert row["settlement_kind"] == "financed" and row["loan_id"] == str(old.pk)
    assert row["financing_loan_id"] == linked["loan_id"] == str(new.pk)
    assert linked["amount"] == row["amount"] == "50.00"
    assert linked["kind"] == "interest" and linked["description"] == "Rolled interest"
    assert "capitalised_fees" not in export(source)
    endpoint = f"/api/v1/transactions/{tx.pk}/"
    assert client.patch(endpoint, {"settlement_kind": "cash"}, content_type="application/json").status_code == 400
    assert client.delete(endpoint).status_code == 400
    assert client.patch(f"{fees}{created.json()['id']}/", {"transaction": None}, content_type="application/json").status_code == 200
    updated = export(source, version="v1.3")
    assert updated["transactions"][0]["version"] != row["version"]
    assert updated["transactions"][0]["updated_at"] > row["updated_at"]
    assert updated["capitalised_fees"][1]["version"] != linked["version"]


def test_v13_partial_application_retains_informational_total(source):
    from rentals.services.deposits import create_movement
    _, prop, _ = source
    day = date(2025, 1, 1)
    tenant = TenantFactory(property=prop, lease_start=day)
    tx = TransactionFactory(property=prop, tenant=tenant, date=day, currency="GBP", amount=Decimal("600"),
                            settlement_kind="cash")
    create_movement(tenant, kind="opening", amount=Decimal("200"), currency="GBP", date=day)
    create_movement(tenant, kind="applied", amount=Decimal("200"), currency="GBP", date=day,
                    transaction=tx, applied_to="rent")
    total, release = export(source, version="v1.3")["transactions"]
    assert total["amount"] == "600.00"
    deposit, cash = total["components"]
    assert deposit["deposit_id"] == release["id"]
    assert release["settlement_kind"] == deposit["settlement_kind"] == "deposit_applied"
    assert cash["settlement_kind"] == "cash" and cash["amount"] == "400.00"
    assert Decimal(deposit["amount"]) + Decimal(cash["amount"]) == Decimal(total["amount"])


@pytest.mark.parametrize("version", ["v1.3", "v1.4"])
def test_example_versions_and_posting_rules(version):
    import hashlib
    from pathlib import Path

    example = Path(__file__).resolve().parents[3] / "docs" / f"wealth-{version}.example.json"
    data = json.loads(example.read_text())
    assert data["version"] == version
    if version == "v1.4":
        assert [p["sale_date"] for p in data["properties"]] == [None, "2025-11-30"]
    else:
        assert all("sale_date" not in p for p in data["properties"])
    for rows in data.values():
        if isinstance(rows, list):
            assert len({row["id"] for row in rows}) == len(rows)
            for row in rows:
                content = {k: v for k, v in row.items() if k not in ("version", "updated_at")}
                encoded = json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
                assert hashlib.sha256(encoded).hexdigest() == row["version"]
    rows = data["transactions"]
    cash = [t for t in rows if t["settlement_kind"] == "cash"]
    assert [t["category"] for t in cash] == [
        "rent", "tax", "other_expenses", "cost_reimbursement", "deposit_received",
    ]
    assert [t["tax_kind"] for t in cash if t["category"] == "tax"] == ["property_charge"]
    assert [t["tax_kind"] for t in rows if t["settlement_kind"] == "allocation"] == ["income_tax"]
    assert [t["type"] for t in rows if t["settlement_kind"] == "deposit_applied"] == ["rent", "deposit_out"]


@pytest.mark.django_db(transaction=True)
def test_v13_migration_preserves_historical_fields_without_guessing():
    from django.db.migrations.executor import MigrationExecutor
    from rentals.models import LoanCapitalisedFee

    executor = MigrationExecutor(connection)
    before = [("rentals", "0036_deposit_opening_and_conversion")]
    after = executor.loader.graph.leaf_nodes("rentals")
    try:
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        user = apps.get_model("rentals", "User").objects.create(username="legacy-owner")
        owner = apps.get_model("rentals", "Landlord").objects.create(user=user)
        prop = apps.get_model("rentals", "Property").objects.create(
            owned_by=owner, name="Flat", location="City", num_bedrooms=1, currency="GBP")
        loan = apps.get_model("rentals", "Loan").objects.create(
            property=prop, lender="Bank", currency="GBP", start_date=date(2020, 1, 1))
        day = date(2021, 1, 1)
        transactions = apps.get_model("rentals", "Transaction").objects
        fees = apps.get_model("rentals", "LoanCapitalisedFee").objects
        transactions.create(property=prop, category="tax", type="expense", date=day,
                            amount=Decimal("-50"), currency="GBP", comment="Ground rent?")
        fees.create(property=prop, loan=loan, date=day, amount=Decimal("50"), description="Interest?")
        tx, fee = transactions.values().get(), fees.values().get()
        MigrationExecutor(connection).migrate(after)
        assert Transaction.objects.values().get() == {**tx, "settlement_kind": "unknown", "tax_kind": None}
        assert LoanCapitalisedFee.objects.values().get() == {**fee, "kind": "unknown", "transaction_id": None}
        if connection.vendor == "postgresql":
            # Use the old ORM to exercise the exact INSERTs made by a rolled-back image.
            legacy_tx = transactions.create(property=prop, category="rent", type="income", date=day,
                                            amount=Decimal("100"), currency="GBP")
            legacy_fee = fees.create(property=prop, loan=loan, date=day, amount=Decimal("25"))
            assert Transaction.objects.get(pk=legacy_tx.pk).settlement_kind == "unknown"
            assert LoanCapitalisedFee.objects.get(pk=legacy_fee.pk).kind == "unknown"
    finally:
        MigrationExecutor(connection).migrate(after)

def test_v14_sale_date_is_explicit_versioned_and_preserves_history(source, client, tmp_path):
    from rentals.models import Loan, LoanCapitalisedFee

    user, prop, _ = source
    loan = Loan.objects.create(property=prop, lender="Bank", currency="GBP", start_date=date(2024, 1, 1))
    LoanCapitalisedFee.objects.create(loan=loan, date=date(2024, 1, 2), amount=50)
    TransactionFactory(property=prop, currency="GBP", date=date(2024, 1, 3), amount=250)
    active = export(source, version="v1.4")["properties"][0]
    assert active["sale_date"] is None
    original = export(source, version="v1.3")["properties"][0]

    # --as-of selects balance snapshots. Sale dates remain part of the full history.
    prop.sold = date(2024, 5, 1)
    prop.save(update_fields=["sold"])
    legacy = export(source, version="v1.3")
    current = export(source, version="v1.4")
    sold = current["properties"][0]
    assert sold["sale_date"] == "2024-05-01"
    assert sold["id"] == active["id"] == original["id"]
    assert sold["version"] != active["version"]
    assert legacy["properties"][0]["version"] == original["version"]
    assert {k: v for k, v in sold.items() if k not in ("sale_date", "version")} == {
        k: v for k, v in legacy["properties"][0].items() if k != "version"
    }
    for key in ("transactions", "loans", "capitalised_fees", "capital_observations", "arrears", "deposits"):
        assert current[key] == legacy[key]
    assert len(current["capitalised_fees"]) == len(current["transactions"]) == 1

    client.force_login(user)
    response = client.get("/api/v1/wealth-export/v1.4/")
    assert response.status_code == 200
    assert response.json()["properties"] == [sold]
    out = tmp_path / "v14.json"
    call_command("export_wealth", subject="wealth-sub", out=str(out), export_version="v1.4")
    assert json.loads(out.read_text())["properties"] == [sold]

    prop.sold = date(2024, 5, 2)
    prop.save(update_fields=["sold"])
    corrected = export(source, version="v1.4")["properties"][0]
    assert corrected["sale_date"] == "2024-05-02"
    assert corrected["version"] != sold["version"]
    prop.sold = None
    prop.save(update_fields=["sold"])
    assert export(source, version="v1.4")["properties"][0]["version"] == active["version"]
