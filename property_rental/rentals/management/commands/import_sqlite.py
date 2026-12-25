"""One-shot, auditable import of legacy application rows from SQLite."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path

from rentals.services.fx_context import backend as fx_backend
from django.core.management.base import BaseCommand, CommandError
from django.core.management.color import no_style
from django.db import connection, transaction
from django.utils import timezone

from rentals.models import (
    FX, Landlord, Lease_rent, Property, Property_capital_structure, Tenant,
    Transaction, User,
)


MODELS = [
    User, Landlord, Property, Property_capital_structure, Tenant, Lease_rent,
    Transaction, FX,
]


def empty_rows_by_model():
    return {model: [] for model in MODELS}


def read_source(source: Path):
    uri = f"file:{source.resolve().as_posix()}?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise CommandError(f"Cannot open SQLite source read-only: {exc}") from exc
    db.row_factory = sqlite3.Row
    result = {}
    try:
        for model in MODELS:
            table = model._meta.db_table
            expected = [field.column for field in model._meta.concrete_fields]
            actual = [row[1] for row in db.execute(f'PRAGMA table_info("{table}")')]
            optional = {
                field.column for field in model._meta.concrete_fields
                if field.name in {"created_at", "updated_at", "loan", "tax_kind", "settlement_kind"}
            }
            missing = sorted(set(expected) - set(actual) - optional)
            if missing:
                raise CommandError(
                    f"Unsupported source schema for {table}; missing columns: {missing}"
                )
            selected = ", ".join(
                f'"{column}"' for column in expected if column in actual
            )
            result[model] = [dict(row) for row in db.execute(
                f'SELECT {selected} FROM "{table}" ORDER BY "{model._meta.pk.column}"'
            )]
            if model is Transaction:
                for row in result[model]:
                    row.setdefault("settlement_kind", "unknown")
                    row.setdefault("tax_kind", None)
            if "loan_id" in expected and "loan_id" not in actual:
                for row in result[model]:
                    row["loan_id"] = None
    except sqlite3.Error as exc:
        raise CommandError(f"Invalid SQLite source: {exc}") from exc
    finally:
        db.close()
    return result


def relationship_errors(rows_by_model, *, allowed_user_ids=None):
    errors = {model: [] for model in MODELS}
    source_ids = {
        model: {row[model._meta.pk.column] for row in rows}
        for model, rows in rows_by_model.items()
    }
    for model, rows in rows_by_model.items():
        for field in model._meta.concrete_fields:
            if not field.is_relation:
                continue
            if field.remote_field.model not in source_ids:
                for row in rows:
                    value = row[field.column]
                    if value is not None:
                        errors[model].append(
                            f"{model._meta.db_table}.{field.column}={value} "
                            f"references {field.remote_field.model.__name__}, which is not imported"
                        )
                continue
            for row in rows:
                value = row[field.column]
                if value is None:
                    continue
                if (
                    allowed_user_ids is not None
                    and field.remote_field.model is User
                    and value not in allowed_user_ids
                ):
                    errors[model].append(
                        f"{model._meta.db_table}.{field.column}={value} "
                        "references excluded user"
                    )
                    continue
                if value not in source_ids[field.remote_field.model]:
                    errors[model].append(
                        f"{model._meta.db_table}.{field.column}={value} "
                        "has no source parent"
                    )
    return errors


def select_rows(rows_by_model, include_username):
    """Return the source subset that belongs to exactly one selected user."""

    selection = {"include_username": include_username}
    if not include_username:
        return rows_by_model, selection, None, {model: [] for model in MODELS}

    errors = {model: [] for model in MODELS}
    user_pk = User._meta.pk.column
    matches = [
        row for row in rows_by_model[User]
        if row.get("username") == include_username
    ]
    if len(matches) != 1:
        errors[User].append(
            f"include_username={include_username!r} matched "
            f"{len(matches)} source users"
        )
        return empty_rows_by_model(), selection, set(), errors

    selected_user_ids = {matches[0][user_pk]}
    selected = empty_rows_by_model()
    selected[User] = matches

    selected[Landlord] = [
        row for row in rows_by_model[Landlord]
        if row["user_id"] in selected_user_ids
    ]
    landlord_ids = {row[Landlord._meta.pk.column] for row in selected[Landlord]}

    selected[Property] = [
        row for row in rows_by_model[Property]
        if row["owned_by_id"] in landlord_ids
    ]
    property_ids = {row[Property._meta.pk.column] for row in selected[Property]}

    selected[Property_capital_structure] = [
        row for row in rows_by_model[Property_capital_structure]
        if row["property_id"] in property_ids
    ]

    selected[Tenant] = [
        row for row in rows_by_model[Tenant]
        if row["property_id"] in property_ids
    ]
    tenant_ids = {row[Tenant._meta.pk.column] for row in selected[Tenant]}

    selected[Lease_rent] = [
        row for row in rows_by_model[Lease_rent]
        if row["tenant_id"] in tenant_ids
    ]

    selected[Transaction] = [
        row for row in rows_by_model[Transaction]
        if row["property_id"] in property_ids or row["tenant_id"] in tenant_ids
    ]

    # FX rows are global cached reference data, not user-owned business records.
    selected[FX] = list(rows_by_model[FX])

    return selected, selection, selected_user_ids, errors


def source_value(field, value):
    value = field.to_python(value)
    if value is not None and field.get_internal_type() == "DecimalField":
        value = value.quantize(Decimal(1).scaleb(-field.decimal_places))
    if value is not None and field.get_internal_type() == "DateTimeField":
        if timezone.is_naive(value) and timezone.is_aware(timezone.now()):
            value = timezone.make_aware(value)
    return value


def destination_exactly_matches(rows_by_model):
    for model, source_rows in rows_by_model.items():
        fields = list(model._meta.concrete_fields)
        destination = list(model.objects.order_by(model._meta.pk.name).values_list(
            *(field.attname for field in fields)
        ))
        if len(destination) != len(source_rows):
            return False
        for source, dest_values in zip(source_rows, destination):
            for field, dest in zip(fields, dest_values):
                if model is User and field.name == "password":
                    if dest and not str(dest).startswith("!"):
                        return False
                    continue
                if field.column not in source:
                    continue
                expected = source_value(field, source[field.column])
                if expected != dest:
                    return False
    return True


def build_report(
    rows_by_model,
    status,
    sequence_status,
    errors=None,
    *,
    source_rows_by_model=None,
    selection=None,
):
    source_rows_by_model = source_rows_by_model or rows_by_model
    errors = errors or {model: [] for model in MODELS}
    return {
        "status": status,
        "selection": selection or {"include_username": None},
        "models": {
            model.__name__: {
                "source_count": len(source_rows_by_model[model]),
                "included_count": len(rows_by_model[model]),
                "excluded_count": (
                    len(source_rows_by_model[model]) - len(rows_by_model[model])
                ),
                "destination_count": model.objects.count(),
                "relationship_errors": errors[model],
                "sequence_status": sequence_status,
            }
            for model in MODELS
        },
    }


def reset_sequences():
    sql = connection.ops.sequence_reset_sql(no_style(), MODELS)
    with connection.cursor() as cursor:
        for statement in sql:
            cursor.execute(statement)
    return "reset" if sql else "not-required"


def lock_business_tables():
    if connection.vendor != "postgresql":
        return
    tables = ", ".join(
        connection.ops.quote_name(model._meta.db_table) for model in MODELS
    )
    with connection.cursor() as cursor:
        cursor.execute(f"LOCK TABLE {tables} IN EXCLUSIVE MODE")


class Command(BaseCommand):
    help = "Import legacy application rows from a read-only SQLite database."

    def add_arguments(self, parser):
        parser.add_argument("--source", required=True)
        parser.add_argument("--report")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument(
            "--include-username",
            help=(
                "Import only the graph belonging to the single source user with "
                "this username. Zero or multiple matches fail closed."
            ),
        )

    def handle(self, *args, **options):
        source = Path(options["source"])
        if not source.is_file():
            raise CommandError(f"SQLite source does not exist: {source}")
        source_rows = read_source(source)
        rows, selection, selected_user_ids, selection_errors = select_rows(
            source_rows, options["include_username"]
        )
        from django.conf import settings
        if fx_backend() == 'mirror':
            rows[FX] = []
        if any(selection_errors.values()):
            report = build_report(
                rows,
                "failed",
                "not-run",
                selection_errors,
                source_rows_by_model=source_rows,
                selection=selection,
            )
            self._write_report(report, options["report"], stdout=False)
            raise CommandError("Source user selection failed: " + json.dumps(
                {
                    model.__name__: value
                    for model, value in selection_errors.items()
                    if value
                },
                sort_keys=True,
            ))

        errors = relationship_errors(rows, allowed_user_ids=selected_user_ids)
        if any(errors.values()):
            report = build_report(
                rows,
                "failed",
                "not-run",
                errors,
                source_rows_by_model=source_rows,
                selection=selection,
            )
            self._write_report(report, options["report"], stdout=False)
            raise CommandError(
                "Source relationship validation failed: " + json.dumps(
                    {
                        model.__name__: value
                        for model, value in errors.items()
                        if value
                    },
                    sort_keys=True,
                )
            )

        if options["dry_run"]:
            report = build_report(
                rows,
                "dry-run",
                "not-run",
                errors,
                source_rows_by_model=source_rows,
                selection=selection,
            )
            self._write_report(report, options["report"])
            return

        with transaction.atomic():
            lock_business_tables()
            counts = {model: model.objects.count() for model in MODELS}
            if any(counts.values()):
                if destination_exactly_matches(rows):
                    sequence_status = reset_sequences()
                    status = "reconciled"
                else:
                    occupied = ", ".join(
                        f"{model.__name__}={count}"
                        for model, count in counts.items() if count
                    )
                    raise CommandError(
                        f"Destination business tables must be empty ({occupied})"
                    )
            else:
                status = "imported"
                for model in MODELS:
                    objects = []
                    for row in rows[model]:
                        values = {
                            field.attname: source_value(field, row.get(field.column))
                            for field in model._meta.concrete_fields
                        }
                        obj = model(**values)
                        if model is User:
                            obj.set_unusable_password()
                        objects.append(obj)
                    model.objects.bulk_create(objects, batch_size=500)
                    audit_fields = [
                        field for field in model._meta.concrete_fields
                        if getattr(field, "auto_now", False)
                        or getattr(field, "auto_now_add", False)
                    ]
                    for row in rows[model]:
                        timestamps = {
                            field.attname: source_value(field, row[field.column])
                            for field in audit_fields if field.column in row
                        }
                        if timestamps:
                            model.objects.filter(
                                pk=row[model._meta.pk.column]
                            ).update(**timestamps)

                if not destination_exactly_matches(rows):
                    raise CommandError(
                        "Imported rows failed count or value reconciliation"
                    )
                sequence_status = reset_sequences()

        report = build_report(
            rows,
            status,
            sequence_status,
            errors,
            source_rows_by_model=source_rows,
            selection=selection,
        )
        self._write_report(report, options["report"])

    def _write_report(self, report, path, stdout=True):
        serialized = json.dumps(report, indent=2, sort_keys=True) + "\n"
        if path:
            Path(path).write_text(serialized, encoding="utf-8")
        if stdout:
            self.stdout.write(serialized.rstrip())
