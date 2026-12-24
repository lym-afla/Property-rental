import json
from decimal import Decimal

import pytest
from django.core.management import CommandError, call_command

from rentals.models import Property, Transaction
from rentals.services.loans import reconcile_loan

pytestmark = pytest.mark.django_db


def spec():
    return {
        'property': {'name': 'Sold flat', 'location': 'Town', 'address': '1 Street', 'num_bedrooms': 2,
                     'currency': 'GBP', 'sold': '2020-03-12'},
        'loans': [{
            'key': 'bm', 'lender': 'Bank', 'start_date': '2016-06-30', 'end_date': '2020-03-12',
            'original_principal': '1000.00', 'interest_rate': '3.0', 'rate_type': 'fixed',
            'products': [{'name': 'Fix', 'start_date': '2016-06-30', 'end_date': '2018-10-04',
                          'interest_rate': '3.0', 'rate_type': 'fixed', 'opening_balance': '1000.00'}],
            'capitalised_fees': [{'date': '2018-10-05', 'amount': '50.00', 'description': 'Product fee'}],
        }],
        'tenants': [{'key': 'all', 'first_name': 'Various', 'last_name': 'tenants',
                     'lease_start': '2017-08-01', 'lease_end': '2020-03-12'}],
        'valuations': [
            {'date': '2016-06-30', 'value': '1500', 'debt': '1000', 'loan': 'bm'},
            {'date': '2020-03-12', 'value': '2000', 'debt': '0', 'loan': 'bm'},
        ],
        'transactions': [
            {'date': '2017-08-18', 'category': 'rent', 'amount': '300', 'tenant': 'all', 'comment': 'Net of agent'},
            {'date': '2017-09-05', 'category': 'loan_interest', 'amount': '2.50', 'loan': 'bm'},
            {'date': '2017-10-01', 'category': 'tax', 'amount': '20'},
            {'date': '2020-03-12', 'category': 'loan_principal', 'amount': '1050', 'loan': 'bm'},
        ],
    }


def write(tmp_path, data):
    path = tmp_path / 'history.json'
    path.write_text(json.dumps(data))
    return str(path)


def test_imports_property_history_atomically_and_refuses_rerun(tmp_path, landlord_user):
    path = write(tmp_path, spec())
    call_command('import_property_history', file=path, landlord=landlord_user.username, dry_run=True)
    assert not Property.objects.filter(name='Sold flat').exists()

    call_command('import_property_history', file=path, landlord=landlord_user.username)
    prop = Property.objects.get(name='Sold flat')
    assert prop.owned_by.user == landlord_user and str(prop.sold) == '2020-03-12'
    tenant = prop.tenants.get()
    rent = prop.transactions.get(category='rent')
    assert rent.tenant == tenant and rent.amount == Decimal('300') and rent.period == '2017-08'
    assert prop.transactions.get(category='tax').amount == Decimal('-20')
    loan = prop.loans.get()
    assert loan.products.count() == 1 and loan.capitalised_fees.get().amount == Decimal('50.00')
    assert all(Decimal(row['difference']) == 0 for row in reconcile_loan(loan))

    with pytest.raises(CommandError, match='already exists'):
        call_command('import_property_history', file=path, landlord=landlord_user.username)


def test_invalid_row_leaves_nothing_behind(tmp_path, landlord_user):
    data = spec()
    data['transactions'].append({'date': '2018-01-01', 'category': 'loan_interest', 'amount': '1'})
    with pytest.raises(CommandError, match='transaction 5'):
        call_command('import_property_history', file=write(tmp_path, data), landlord=landlord_user.username)
    data = spec()
    data['transactions'][0]['tenant'] = 'nobody'
    with pytest.raises(CommandError, match='unknown tenant'):
        call_command('import_property_history', file=write(tmp_path, data), landlord=landlord_user.username)
    assert not Property.objects.exists() and not Transaction.objects.exists()
