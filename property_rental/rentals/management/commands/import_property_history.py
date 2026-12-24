"""Atomically import one property's full history from a JSON file.

The file describes a property with its loans, tenants, valuations and
transactions. Every row passes model validation before anything is written,
so a bad row leaves the database unchanged. A property with the same name for
the same landlord stops the import, which makes a rerun safe.

Shape (dates are ISO strings, amounts are strings or numbers):

    {
      "property": {"name", "location", "address", "num_bedrooms", "currency", "sold"},
      "loans": [{"key", "lender", "reference", "start_date", "end_date",
                 "original_principal", "interest_rate", "rate_type",
                 "products": [{"name", "lender", "start_date", "end_date",
                               "interest_rate", "rate_type", "opening_balance", "notes"}],
                 "capitalised_fees": [{"date", "amount", "description"}]}],
      "tenants": [{"key", "first_name", "last_name", "phone", "email",
                   "lease_start", "lease_end", "payday",
                   "rent_history": [{"date", "rent"}]}],
      "valuations": [{"date", "value", "debt", "loan"}],
      "transactions": [{"date", "category", "amount", "comment", "period",
                        "tenant", "loan"}]
    }

``tenant`` and ``loan`` in transactions and valuations refer to the ``key`` of
a tenant or loan in the same file. Currency is always the property currency.
"""

import json
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from rentals.financial_semantics import category_kind
from rentals.models import (
    Landlord, Lease_rent, Loan, LoanCapitalisedFee, LoanProduct, Property,
    Property_capital_structure, Tenant, Transaction,
)


class _Rollback(Exception):
    pass


def _date(value, where):
    if value in (None, ''):
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise CommandError(f'{where}: invalid date {value!r}.')


def _decimal(value, where):
    if value in (None, ''):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        raise CommandError(f'{where}: invalid amount {value!r}.')


def _only(row, allowed, where):
    if not isinstance(row, dict):
        raise CommandError(f'{where}: expected an object.')
    unknown = set(row) - set(allowed)
    if unknown:
        raise CommandError(f'{where}: unknown fields {sorted(unknown)}.')


class Command(BaseCommand):
    help = 'Import a property with its loans, tenants, valuations and transactions from JSON.'

    def add_arguments(self, parser):
        parser.add_argument('--file', required=True)
        parser.add_argument('--landlord', required=True, help='Username of the owning landlord.')
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **options):
        try:
            spec = json.loads(Path(options['file']).read_text(encoding='utf-8'))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise CommandError(f'Cannot read history file: {exc}') from exc
        _only(spec, ('property', 'loans', 'tenants', 'valuations', 'transactions'), 'file')
        try:
            landlord = Landlord.objects.get(user__username=options['landlord'])
        except Landlord.DoesNotExist:
            raise CommandError('Landlord not found.')

        try:
            with transaction.atomic():
                counts = self._import(spec, landlord)
                if options['dry_run']:
                    raise _Rollback
        except _Rollback:
            pass
        except ValidationError as exc:
            raise CommandError(f'{getattr(exc, "where", "row")}: {exc.message_dict if hasattr(exc, "error_dict") else exc.messages}') from exc
        verb = 'Validated' if options['dry_run'] else 'Imported'
        self.stdout.write(f'{verb} property {spec["property"]["name"]!r}: ' + ', '.join(f'{n} {k}' for k, n in counts.items()) + '.')

    def _save(self, obj, where):
        try:
            obj.save()
        except ValidationError as exc:
            exc.where = where
            raise

    def _import(self, spec, landlord):
        prop_spec = spec.get('property') or {}
        _only(prop_spec, ('name', 'location', 'address', 'num_bedrooms', 'area', 'currency', 'sold'), 'property')
        if Property.objects.filter(owned_by=landlord, name=prop_spec.get('name')).exists():
            raise CommandError(f'Property {prop_spec.get("name")!r} already exists for this landlord.')
        prop = Property(
            owned_by=landlord, name=prop_spec.get('name'), location=prop_spec.get('location'),
            address=prop_spec.get('address'), num_bedrooms=prop_spec.get('num_bedrooms'),
            area=_decimal(prop_spec.get('area'), 'property'), currency=prop_spec.get('currency'),
            sold=_date(prop_spec.get('sold'), 'property'),
        )
        try:
            prop.full_clean()
        except ValidationError as exc:
            exc.where = 'property'
            raise
        prop.save()
        currency = prop.currency
        counts = {'loans': 0, 'tenants': 0, 'rents': 0, 'valuations': 0, 'transactions': 0, 'capitalised fees': 0}

        loans = {}
        for i, row in enumerate(spec.get('loans', []), start=1):
            where = f'loan {i}'
            _only(row, ('key', 'lender', 'reference', 'start_date', 'end_date', 'original_principal',
                        'interest_rate', 'rate_type', 'products', 'capitalised_fees'), where)
            if not row.get('key') or row['key'] in loans:
                raise CommandError(f'{where}: a unique key is required.')
            loan = Loan(
                property=prop, currency=currency, lender=row.get('lender', ''), reference=row.get('reference', ''),
                start_date=_date(row.get('start_date'), where), end_date=_date(row.get('end_date'), where),
                original_principal=_decimal(row.get('original_principal'), where),
                interest_rate=_decimal(row.get('interest_rate'), where), rate_type=row.get('rate_type', ''),
            )
            self._save(loan, where)
            loans[row['key']] = loan
            counts['loans'] += 1
            for j, product in enumerate(row.get('products', []), start=1):
                pwhere = f'{where} product {j}'
                _only(product, ('name', 'lender', 'start_date', 'end_date', 'interest_rate', 'rate_type',
                                'opening_balance', 'notes'), pwhere)
                self._save(LoanProduct(
                    loan=loan, name=product.get('name', ''), lender=product.get('lender', loan.lender),
                    start_date=_date(product.get('start_date'), pwhere), end_date=_date(product.get('end_date'), pwhere),
                    interest_rate=_decimal(product.get('interest_rate'), pwhere), rate_type=product.get('rate_type', ''),
                    opening_balance=_decimal(product.get('opening_balance'), pwhere), notes=product.get('notes', ''),
                ), pwhere)
            for j, fee in enumerate(row.get('capitalised_fees', []), start=1):
                fwhere = f'{where} capitalised fee {j}'
                _only(fee, ('date', 'amount', 'description'), fwhere)
                self._save(LoanCapitalisedFee(
                    loan=loan, date=_date(fee.get('date'), fwhere), amount=_decimal(fee.get('amount'), fwhere),
                    description=fee.get('description', ''),
                ), fwhere)
                counts['capitalised fees'] += 1

        tenants = {}
        for i, row in enumerate(spec.get('tenants', []), start=1):
            where = f'tenant {i}'
            _only(row, ('key', 'first_name', 'last_name', 'phone', 'email', 'lease_start', 'lease_end',
                        'payday', 'rent_history'), where)
            if not row.get('key') or row['key'] in tenants:
                raise CommandError(f'{where}: a unique key is required.')
            tenant = Tenant(
                property=prop, first_name=row.get('first_name', ''), last_name=row.get('last_name'),
                phone=row.get('phone', ''), email=row.get('email'), payday=row.get('payday'),
                lease_start=_date(row.get('lease_start'), where), lease_end=_date(row.get('lease_end'), where),
            )
            try:
                tenant.full_clean(exclude=['user', 'payday', 'phone'])
            except ValidationError as exc:
                exc.where = where
                raise
            tenant.save()
            tenants[row['key']] = tenant
            counts['tenants'] += 1
            for j, rent in enumerate(row.get('rent_history', []), start=1):
                rwhere = f'{where} rent {j}'
                _only(rent, ('date', 'rent'), rwhere)
                rent_obj = Lease_rent(tenant=tenant, currency=currency, date_rent_set=_date(rent.get('date'), rwhere),
                                      rent=_decimal(rent.get('rent'), rwhere))
                try:
                    rent_obj.full_clean()
                except ValidationError as exc:
                    exc.where = rwhere
                    raise
                rent_obj.save()
                counts['rents'] += 1

        def ref(mapping, key, kind, where):
            if key in (None, ''):
                return None
            if key not in mapping:
                raise CommandError(f'{where}: unknown {kind} {key!r}.')
            return mapping[key]

        for i, row in enumerate(spec.get('valuations', []), start=1):
            where = f'valuation {i}'
            _only(row, ('date', 'value', 'debt', 'loan'), where)
            observation = Property_capital_structure(
                property=prop, loan=ref(loans, row.get('loan'), 'loan', where),
                capital_structure_date=_date(row.get('date'), where),
                capital_structure_value=_decimal(row.get('value'), where),
                capital_structure_debt=_decimal(row.get('debt'), where),
            )
            try:
                observation.full_clean()
            except ValidationError as exc:
                exc.where = where
                raise
            observation.save()
            counts['valuations'] += 1

        for i, row in enumerate(spec.get('transactions', []), start=1):
            where = f'transaction {i}'
            _only(row, ('date', 'category', 'amount', 'comment', 'period', 'tenant', 'loan'), where)
            tx = Transaction(
                property=prop, currency=currency, date=_date(row.get('date'), where),
                category=row.get('category'), amount=_decimal(row.get('amount'), where),
                comment=row.get('comment'), period=row.get('period'),
                tenant=ref(tenants, row.get('tenant'), 'tenant', where),
                loan=ref(loans, row.get('loan'), 'loan', where),
            )
            tx.type = category_kind(tx.category or '')
            if tx.date and not tx.period:
                tx.period = tx.date.strftime('%Y-%m')
            try:
                tx.full_clean()
            except ValidationError as exc:
                exc.where = where
                raise
            tx.save()
            counts['transactions'] += 1
        return counts
