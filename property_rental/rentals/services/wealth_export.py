"""Read-only adapter from Rent's ledger to the versioned Wealth contract."""
import hashlib
import json
import re
from collections import defaultdict
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils import timezone

from rentals.constants import TRANSACTION_CATEGORIES
from rentals.financial_semantics import deposit_signed_amount
from rentals.models import DepositMovement, LoanCapitalisedFee, OIDCIdentity, Property, Transaction

EXTENDED_VERSIONS = ("v1.3", "v1.4")
VERSIONS = ("v1", "v1.1", "v1.2", *EXTENDED_VERSIONS)


class WealthExportError(ValueError):
    """Source data cannot be faithfully represented in the selected Wealth contract."""


class WealthIdentityError(WealthExportError):
    """The requested subject does not resolve to the authorised owner."""


def _amount(value, context):
    if value is None or value < 0:
        raise WealthExportError(f"{context}: a nonnegative recorded amount is required")
    return format(value, "f")


def _fact(identifier, updated_at, **content):
    body = {"id": str(identifier), **content}
    version = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {**body, "version": version, "updated_at": updated_at.isoformat()}


def _latest_timestamp(*rows):
    return max(row.updated_at for row in rows)


def _observations(prop):
    grouped = defaultdict(list)
    for row in prop.capital.order_by("capital_structure_date", "pk"):
        grouped[row.capital_structure_date].append(row)
    if not grouped:
        raise WealthExportError(f"Property {prop.pk}: capital observations are required")
    value = debt = None
    loan_id = None
    value_source = debt_source = None
    facts = []
    sources = []
    for on, rows in grouped.items():
        for field in ("capital_structure_value", "capital_structure_debt"):
            known = {getattr(row, field) for row in rows if getattr(row, field) is not None}
            if len(known) > 1:
                raise WealthExportError(f"Property {prop.pk}, {on}: conflicting {field} observations")
        debt_rows = [row for row in rows if row.capital_structure_debt is not None]
        if len({row.loan_id for row in debt_rows if row.capital_structure_debt != 0}) > 1:
            raise WealthExportError(f"Property {prop.pk}, {on}: simultaneous loans cannot be represented")
        for row in rows:
            if row.capital_structure_value is not None:
                value = row.capital_structure_value
                value_source = row
            if row.capital_structure_debt is not None:
                debt = row.capital_structure_debt
                loan_id = str(row.loan_id) if debt != 0 and row.loan_id else None
                debt_source = row
        if value is None or debt is None:
            missing = "value" if value is None else "debt"
            raise WealthExportError(f"Property {prop.pk}, {on}: initial {missing} is unknown; no backfill is invented")
        if debt and not loan_id:
            raise WealthExportError(f"Property {prop.pk}, {on}: nonzero debt requires a loan")
        timestamp_rows = [*rows, value_source, debt_source]
        facts.append(_fact(
            f"capital:{prop.pk}:{on.isoformat()}", _latest_timestamp(*timestamp_rows),
            property_id=str(prop.pk), date=on.isoformat(), value=_amount(value, "Capital value"),
            debt_balance=_amount(debt, "Capital debt"), loan_id=loan_id,
        ))
        sources.extend(rows)
    return facts, sources


def _classification(category, settlement, **links):
    return {
        "category": category, "settlement_kind": settlement, "tax_kind": None,
        "financing_loan_id": None, "capitalised_fee_id": None, "deposit_id": None,
        "components": [], **links,
    }


def _fees(prop, loan_ids, transactions, payload):
    linked = {}
    for fee in prop.loan_capitalised_fees.select_related("loan").order_by("date", "pk"):
        if str(fee.loan_id) not in loan_ids or fee.kind not in dict(LoanCapitalisedFee.KINDS):
            raise WealthExportError(f"Capitalised fee {fee.pk}: invalid loan or kind")
        identifier = f"capitalised_fee:{fee.pk}"
        if fee.transaction_id:
            try:
                fee.validate_link(transactions[fee.transaction_id])
            except (KeyError, ValidationError) as error:
                raise WealthExportError(f"Capitalised fee {fee.pk}: invalid transaction") from error
            linked[fee.transaction_id] = fee
        payload["capitalised_fees"].append(_fact(
            identifier, fee.updated_at, property_id=str(prop.pk), loan_id=str(fee.loan_id),
            date=fee.date.isoformat(), amount=_amount(fee.amount, identifier), currency=fee.loan.currency,
            description=fee.description, kind=fee.kind,
            transaction_id=f"transaction:{fee.transaction_id}" if fee.transaction_id else None,
        ))
    return linked


def _transaction_details(tx, fee, application):
    if (tx.settlement_kind not in dict(Transaction.SETTLEMENT_KINDS)
            or (tx.tax_kind and (tx.category != "tax" or tx.tax_kind not in dict(Transaction.TAX_KINDS)))):
        raise WealthExportError(f"Transaction {tx.pk}: invalid classification")
    details = _classification(tx.category, tx.settlement_kind)
    if tx.category == "tax":
        details["tax_kind"] = tx.tax_kind or "unknown"
    if fee:
        details.update(settlement_kind="financed", financing_loan_id=str(fee.loan_id),
                       capitalised_fee_id=f"capitalised_fee:{fee.pk}")
    if application:
        details["deposit_id"] = f"deposit:{application.pk}"
        details["settlement_kind"] = "deposit_applied"
        if application.amount < tx.amount:
            # The original ID and total remain informational. Only book the components.
            details["settlement_kind"] = "unknown"
            details["components"] = [
                {"id": f"transaction:{tx.pk}:deposit", "amount": format(application.amount, "f"),
                 "settlement_kind": "deposit_applied", "deposit_id": details["deposit_id"]},
                {"id": f"transaction:{tx.pk}:remainder", "amount": format(tx.amount - application.amount, "f"),
                 "settlement_kind": tx.settlement_kind, "deposit_id": None},
            ]
    return details


def build_wealth_export(*, subject, issuer=None, as_of=None, version="v1.1", owner_id=None):
    """Read one complete snapshot, retaining the original command default."""
    if version not in VERSIONS:
        raise WealthExportError("Unsupported Wealth export version")
    if version in EXTENDED_VERSIONS and not connection.in_atomic_block:
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return _snapshot(subject, issuer, as_of, version, owner_id)
    return _snapshot(subject, issuer, as_of, version, owner_id)


def _snapshot(subject, issuer, as_of, version, owner_id):
    identities = OIDCIdentity.objects.filter(subject=subject)
    if issuer is not None:
        identities = identities.filter(issuer=issuer)
    if owner_id is not None:
        # Recheck the request's owner binding inside the financial snapshot.
        identities = identities.filter(user_id=owner_id, user__is_active=True)
    identities = list(identities.select_related("user"))
    if len(identities) != 1:
        raise WealthIdentityError("OIDC subject must identify exactly one user; supply --issuer if ambiguous")
    as_of = as_of or timezone.localdate()
    payload = {
        "source": "rent", "version": version, "subject_id": subject,
        "generated_at": timezone.now().isoformat(), "properties": [], "loans": [],
        "capital_observations": [], "transactions": [], "arrears": [], "deposits": [],
    }
    extended = version in EXTENDED_VERSIONS
    if extended:
        payload["capitalised_fees"] = []
    properties = Property.objects.filter(owned_by__user_id=identities[0].user_id).order_by("pk")
    currency_pattern = r"[A-Z]{3,5}" if extended or version == "v1.2" else r"[A-Z]{3}"
    for prop in properties:
        if not prop.currency or not re.fullmatch(currency_pattern, prop.currency):
            raise WealthExportError(f"Property {prop.pk}: invalid currency for {version}")
        observations, capital_rows = _observations(prop)
        payload["capital_observations"].extend(observations)
        loans = list(prop.loans.order_by("pk"))
        loan_ids = {str(loan.pk) for loan in loans}
        for loan in loans:
            if loan.currency != prop.currency or not loan.lender.strip():
                raise WealthExportError(f"Loan {loan.pk}: lender and matching property currency are required")
            payload["loans"].append(_fact(loan.pk, loan.updated_at, property_id=str(prop.pk), lender=loan.lender, currency=loan.currency))
        for observation in observations:
            if observation["loan_id"] is not None and observation["loan_id"] not in loan_ids:
                raise WealthExportError(f"Property {prop.pk}: observation loan belongs to a different property")
        latest = observations[-1]
        lender = next((loan.lender for loan in loans if str(loan.pk) == latest["loan_id"]), None)
        property_fields = {}
        if version == "v1.4":
            property_fields["sale_date"] = prop.sold.isoformat() if prop.sold else None
        payload["properties"].append(_fact(
            prop.pk, _latest_timestamp(prop, *capital_rows, *loans), name=prop.name,
            currency=prop.currency, value=latest["value"], value_date=latest["date"],
            debt_balance=latest["debt_balance"], lender=lender, **property_fields,
        ))
        transactions = list(prop.transactions.order_by("date", "pk"))
        movements = list(DepositMovement.objects.filter(tenant__property=prop).select_related("transaction").order_by("date", "pk"))
        transactions_by_id = {tx.pk: tx for tx in transactions}
        applications = {m.transaction_id: m for m in movements if m.kind == "applied"}
        fees = _fees(prop, loan_ids, transactions_by_id, payload) if extended else {}
        for tx in transactions:
            if tx.currency != prop.currency:
                raise WealthExportError(f"Transaction {tx.pk}: currency must match property currency")
            if tx.category not in dict(TRANSACTION_CATEGORIES):
                raise WealthExportError(f"Transaction {tx.pk}: unsupported category")
            kind = {"loan_interest": "interest", "loan_principal": "principal"}.get(tx.category)
            if kind is None:
                kind = tx.category if tx.category in {"rent", "cost_reimbursement"} else "cost"
            loan = None
            if kind in {"interest", "principal"}:
                loan = str(tx.loan_id) if tx.loan_id else None
                if loan not in loan_ids:
                    raise WealthExportError(f"Transaction {tx.pk}: loan must belong to its property")
            amount = abs(tx.amount) if kind == "cost" else tx.amount
            details = {} if version == "v1" else {"loan_id": loan}
            if version == "v1" and kind == "cost_reimbursement":
                raise WealthExportError("Cost reimbursements require Wealth v1.1 or later")
            updated = tx.updated_at
            if extended:
                fee, application = fees.get(tx.pk), applications.get(tx.pk)
                details.update(_transaction_details(tx, fee, application))
                updated = _latest_timestamp(*(row for row in (tx, fee, application) if row))
            payload["transactions"].append(_fact(
                f"transaction:{tx.pk}", updated, property_id=str(prop.pk), date=tx.date.isoformat(),
                amount=_amount(amount, f"Transaction {tx.pk}"), currency=tx.currency, type=kind, **details,
            ))
        tenants = list(prop.tenants.order_by("pk"))
        lease_rows = [row for tenant in tenants for row in tenant.rent_history.all()]
        for row in lease_rows:
            if row.currency != prop.currency:
                raise WealthExportError(f"Property {prop.pk}: lease rent currency must match property currency")
        held = Decimal("0")
        opening_dates = {m.date for m in movements if m.kind == "opening" and m.date < as_of}
        for movement in movements:
            if movement.currency != prop.currency:
                raise WealthExportError(f"Deposit movement {movement.pk}: currency must match property currency")
            if movement.kind not in {"opening", "received", "returned", "applied"}:
                raise WealthExportError(f"Deposit movement {movement.pk}: unsupported kind")
            amount = _amount(movement.amount, f"Deposit movement {movement.pk}")
            if movement.kind == "applied":
                linked = movement.transaction
                if (linked is None or linked.pk not in transactions_by_id or linked.tenant_id != movement.tenant_id
                        or linked.category != movement.applied_to or linked.date != movement.date
                        or linked.currency != movement.currency or linked.amount < movement.amount):
                    raise WealthExportError(f"Deposit movement {movement.pk}: invalid applied transaction")
            if movement.date <= as_of:
                held += deposit_signed_amount(movement.kind, movement.amount)
            if movement.kind == "opening":
                continue
            identifier = f"deposit:{movement.pk}"
            if movement.converted_from:
                identifier = f"transaction:{movement.converted_from['id']}"
            details = {} if version == "v1" else {"loan_id": None}
            if extended:
                settlement = "deposit_applied" if movement.kind == "applied" else "cash"
                details.update(_classification(f"deposit_{movement.kind}", settlement, deposit_id=identifier))
            payload["transactions"].append(_fact(
                identifier, movement.updated_at, property_id=str(prop.pk), date=movement.date.isoformat(),
                amount=amount, currency=movement.currency,
                type="deposit_in" if movement.kind == "received" else "deposit_out", **details,
            ))
        # Wealth observations are property-wide end-of-day balances. Include
        # other tenants and same-day cash movements exactly once.
        for on in sorted(opening_dates):
            rows = [m for m in movements if m.date <= on]
            balance = sum(deposit_signed_amount(m.kind, m.amount) for m in rows)
            payload["deposits"].append(_fact(
                f"deposits:{prop.pk}:{on.isoformat()}", _latest_timestamp(*rows),
                property_id=str(prop.pk), as_of=on.isoformat(), amount=_amount(balance, "deposits"),
            ))
        arrears = sum((max(-tenant.debt(as_of), Decimal("0")) for tenant in tenants), Decimal("0"))
        dependencies = [prop, *tenants, *lease_rows, *transactions, *movements]
        for collection, balance in (("arrears", arrears), ("deposits", held)):
            payload[collection].append(_fact(
                f"{collection}:{prop.pk}:{as_of.isoformat()}", _latest_timestamp(*dependencies),
                property_id=str(prop.pk), as_of=as_of.isoformat(), amount=_amount(balance, collection),
            ))
    if version == "v1":
        del payload["capital_observations"], payload["loans"]
    return payload
