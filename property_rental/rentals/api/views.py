"""DRF ViewSets for the ``/api/v1/`` namespace (Task 17).

This module wires the four user-facing entities (Property, Tenant,
Transaction, FX) as :class:`rest_framework.viewsets.ModelViewSet`
subclasses for the user-facing API.

Security model (the central concern of this task)
-------------------------------------------------
The Task-16 serializers deliberately expose the ownership FKs
(``owned_by`` / ``property`` / ``tenant`` / ``user``) as writable. That
makes an IDOR possible *at the serializer layer*: a client could POST a
Tenant pointing at another landlord's ``property`` and silently hijack a
row. This module makes that class of bug **structurally impossible** at
the API layer via two complements:

1. **Per-user queryset scoping.** Every ViewSet overrides
   :meth:`get_queryset` so LIST and RETRIEVE only ever see rows whose
   ownership path leads back to ``request.user``. An out-of-scope PK
   simply does not exist from the caller's perspective (404, not 403 —
   no enumeration channel).

2. **Ownership forcing on create.** Each ViewSet overrides
   :meth:`perform_create` (and :meth:`perform_update`) to either force
   the ownership FK to the requester (Property) or validate that the
   client-supplied FK (Tenant/Transaction's ``property`` and
   Transaction's ``tenant``) belongs to the requester before saving.

Combined with ``permission_classes = [IsAuthenticated, IsOwnerOrReadOnly]``
(object-level owner checks behind the global auth gate), the API layer
cannot leak or accept cross-tenant data even if a future serializer
change widens a field.

"""

from datetime import date
from decimal import Decimal
from functools import wraps

from dateutil.parser import parse as parse_date

from rentals.services.fx_context import backend as fx_backend, behavior as fx_behavior
from django.shortcuts import get_object_or_404
from django.db import transaction as db_transaction
from django.utils import timezone
from django.db.models.deletion import ProtectedError, RestrictedError
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from rentals.services.deposits import (
    DepositRuleError,
    convert_transaction,
    create_movement,
    delete_movement,
    deposit_held,
    deposit_held_by_tenant,
    movements_for_user,
    update_movement,
)
from rentals.models import FX, DepositMovement, Landlord, Lease_rent, Property, Property_capital_structure, Tenant, Transaction, Loan, LoanCapitalisedFee, LoanProduct
from .permissions import IsOwnerOrReadOnly
from .serializers import (
    DepositMovementSerializer,
    FXSerializer,
    LeaseRentSerializer,
    LoanSerializer,
    LoanProductSerializer,
    LoanProductFilterSerializer,
    LoanCapitalisedFeeSerializer,
    LoanCapitalisedFeeFilterSerializer,
    LoanPaymentSerializer,
    PropertyCapitalStructureSerializer,
    PropertySerializer,
    TenantSerializer,
    TransactionSerializer,
)


# ``IsAuthenticated`` must be paired with ``IsOwnerOrReadOnly`` on every
# ViewSet: ``IsOwnerOrReadOnly`` only defines ``has_object_permission``
# (object-level checks), so on its own its ``has_permission`` falls through
# to the default True — which would let anonymous users reach
# ``get_queryset()`` and crash on ``request.user`` lookups. Pairing the two
# keeps the global gate (IsAuthenticated) AND the per-object owner check
# (IsOwnerOrReadOnly) active together.
_OWNER_PERMS = [IsAuthenticated, IsOwnerOrReadOnly]


# ---------------------------------------------------------------------------
# Per-user scoping helpers
# ---------------------------------------------------------------------------


def _validate_property_owned_by(property_id, user):
    """Resolve a Property PK to an owned instance or raise DRF NotFound.

    Used by the Tenant/Transaction ViewSets to validate the
    client-supplied ``property`` FK before save — failing with 404 (the
    property doesn't exist *from this caller's perspective*) rather than
    silently creating a cross-tenant record.
    """
    qs = Property.objects.filter(id=property_id, owned_by__user=user)
    return get_object_or_404(qs)


def _parse_as_of(query_params):
    """Pull ``as_of`` from the query string and return a ``date``.

    Accepts ``YYYY-MM-DD`` (or anything ``dateutil`` can parse). Falls
    back to ``date.today()`` when the param is missing or unparseable.
    Used by the ``with_stats`` actions below.
    """
    as_of_str = query_params.get("as_of")
    if not as_of_str:
        return date.today()
    try:
        return parse_date(as_of_str).date()
    except (ValueError, TypeError, OverflowError):
        return date.today()


def _native_sum(prop, window, transaction_type):
    """Sum a property's transactions at face value (no FX conversion).

    Used by ``PropertyViewSet.with_stats`` when ``currency=native`` (or
    omitted). Each ``Transaction.amount`` is stored in its own currency;
    for a single-property native-currency roll-up the per-row currency
    is the property currency in practice, so a plain SQL ``Sum`` matches
    what the FX-aware path would produce without the FX round-trip.

    Args:
        prop: The Property instance to sum within.
        window: Either a ``date`` (interpreted as "through this date" —
            all-time) or a ``(start_date, end_date)`` tuple (the YTD
            window).
        transaction_type: ``"income"`` or ``"expense"`` — filters on the
            derived ``Transaction.type`` field.

    Returns:
        ``Decimal`` (``0`` when no rows match — the ORM ``Sum`` returns
        ``None`` for an empty queryset, which we coerce to ``0``).
    """
    from django.db.models import Sum

    qs = Transaction.objects.filter(property=prop, type=transaction_type)
    if isinstance(window, tuple):
        start_date, end_date = window
        qs = qs.filter(date__range=(start_date, end_date))
    else:
        qs = qs.filter(date__lte=window)
    from django.db.models import Case, When, F
    return qs.aggregate(total=Sum(Case(
        When(category="loan_interest", then=-F("amount")),
        default=F("amount"),
    )))["total"] or 0


# ---------------------------------------------------------------------------
# ViewSets
# ---------------------------------------------------------------------------


def _consistent_fx_report(fn):
    @wraps(fn)
    def wrapped(self, request, *args, **kwargs):
        from django.conf import settings
        if fx_backend() != 'mirror':
            return fn(self, request, *args, **kwargs)
        from rentals.services.fx import MissingFXRate
        from rentals.services.fx_mirror import pinned, report_provisional

        from rentals.services.fx_report_transaction import repeatable_read

        with repeatable_read(), pinned() as snapshot:
            provisional = set()
            token = report_provisional.set(provisional)
            try:
                try:
                    response = fn(self, request, *args, **kwargs)
                except MissingFXRate as exc:
                    response = Response({'code': 'missing_fx', 'detail': str(exc)}, status=422)
            finally:
                report_provisional.reset(token)
            state = snapshot.state
            if state:
                response['X-FX-Release-ID'] = state['release_id']
                response['X-FX-History-Epoch'] = str(state['history_epoch'])
            response['X-FX-Provisional'] = str(bool(provisional)).lower()
            response['Cache-Control'] = 'no-store' if provisional else 'private, no-cache'
            return response
    return wrapped


class PropertyViewSet(viewsets.ModelViewSet):
    """CRUD for Property scoped to ``request.user.landlord``.

    * ``get_queryset`` — only this landlord's properties.
    * ``perform_create`` / ``perform_update`` — force ``owned_by`` to the
      requesting landlord, ignoring any client-supplied value (IDOR fix).
    """

    serializer_class = PropertySerializer
    permission_classes = _OWNER_PERMS

    def get_queryset(self):
        return Property.objects.filter(owned_by__user=self.request.user)

    def _force_owner(self, serializer):
        """Persist a Property pinned to the requesting landlord.

        ``owned_by`` is read off the requester's Landlord, regardless of
        what the client sent — this is the structural IDOR fix. If the
        authenticated user has no Landlord (e.g. a tenant-role user),
        return 403 rather than letting the ``Landlord.DoesNotExist``
        propagate as a 500.
        """
        try:
            landlord = self.request.user.landlord
        except Landlord.DoesNotExist:
            raise PermissionDenied("Only landlords can create properties.")
        serializer.save(owned_by=landlord)

    def perform_create(self, serializer):
        self._force_owner(serializer)

    def perform_update(self, serializer):
        self._force_owner(serializer)

    @action(detail=False, methods=["get"])
    @_consistent_fx_report
    def with_stats(self, request):
        """GET /api/v1/properties/with_stats/?as_of=YYYY-MM-DD&currency=USD

        Returns this landlord's properties augmented with per-property
        P&L aggregates (income / expense / net, both all-time and
        year-to-date) denominated in ``currency`` as of ``as_of``.

        Currency handling:

        * ``currency=native`` (or omitted) — each property's aggregates
          are computed in its OWN native currency (no FX conversion). The
          sums are raw ``Transaction.amount`` totals filtered by sign.
          The frontend uses this for the Properties page and Currency
          Exposure chart, where mixing currencies via FX would obscure
          the per-property picture.
        * ``currency=USD`` (or any other code) — aggregates are
          FX-converted into that currency via
          :func:`rentals.services.financials.aggregate`.

        Returned shape (one entry per owned property)::

            {
              ...PropertySerializer fields,        # ``currency`` is the NATIVE
                                                    # property currency (RUB/GBP/
                                                    # etc.) — used by the frontend
                                                    # for the Currency Exposure
                                                    # chart grouping.
              "gross_income_all_time": float,
              "expenses_all_time": float,        # always <= 0
              "net_income_all_time": float,      # income + expense
              "gross_income_ytd": float,
              "expenses_ytd": float,
              "net_income_ytd": float,
              "stats_currency": "USD"             # currency the aggregates are
                                                    # denominated in. Equals the
                                                    # request ``currency`` param
                                                    # when one is given; equals
                                                    # the property's NATIVE
                                                    # currency when ``native``
                                                    # (or no param) is given.
            }

        Expenses carry their negative sign through from the underlying
        ``Transaction.amount`` (income positive, expense negative on
        save) — ``net = income + expense`` is therefore income minus
        the absolute expense, matching what the legacy
        ``handle_element`` view rendered.
        """
        from rentals.services.financials import aggregate

        as_of = _parse_as_of(request.query_params)
        requested_currency = request.query_params.get("currency")
        # ``native`` (or omitted) => sum each property in its own currency
        # with no FX conversion. Any other value => FX-convert into that
        # currency via the financials service.
        use_native = not requested_currency or requested_currency == "native"
        year_start = date(as_of.year, 1, 1)
        year_end = date(as_of.year, 12, 31)

        properties = self.get_queryset()
        result = []
        for prop in properties:
            # The currency the aggregates will be denominated in. For the
            # native path this is the property's own currency; for the FX
            # path it's the requested target currency.
            stats_currency = prop.currency if use_native else requested_currency

            from django.conf import settings
            if use_native and not fx_behavior("native_stats_and_pnl"):
                # Raw face-value sums filtered to this property. The
                # ``rentals.services.financials.aggregate`` helper requires
                # a non-None target currency (it raises ValueError
                # otherwise), so for the native path we sum directly via
                # the ORM. Income = positive amounts, expense = negative.
                gross_income_all = _native_sum(prop, as_of, "income")
                expenses_all = _native_sum(prop, as_of, "expense")
                gross_income_ytd = _native_sum(prop, (year_start, year_end), "income")
                expenses_ytd = _native_sum(prop, (year_start, year_end), "expense")
            else:
                gross_income_all = aggregate(
                    Transaction,
                    end_date=as_of,
                    target_currency=stats_currency,
                    properties=[prop],
                    transaction_type="income",
                )
                expenses_all = aggregate(
                    Transaction,
                    end_date=as_of,
                    target_currency=stats_currency,
                    properties=[prop],
                    transaction_type="expense",
                )
                gross_income_ytd = aggregate(
                    Transaction,
                    end_date=year_end,
                    start_date=year_start,
                    target_currency=stats_currency,
                    properties=[prop],
                    transaction_type="income",
                )
                expenses_ytd = aggregate(
                    Transaction,
                    end_date=year_end,
                    start_date=year_start,
                    target_currency=stats_currency,
                    properties=[prop],
                    transaction_type="expense",
                )

            data = PropertySerializer(prop).data
            # Preserve the property's native ``currency`` (RUB/GBP/etc.) so
            # the frontend can group by it for the Currency Exposure chart.
            # The FX-converted currency the aggregates are denominated in
            # is exposed separately as ``stats_currency`` — previously this
            # view overwrote ``currency`` with the target currency, which
            # collapsed every property to USD in the exposure chart.
            data.update(
                {
                    "gross_income_all_time": float(gross_income_all),
                    "expenses_all_time": float(expenses_all),
                    "net_income_all_time": float(gross_income_all + expenses_all),
                    "gross_income_ytd": float(gross_income_ytd),
                    "expenses_ytd": float(expenses_ytd),
                    "net_income_ytd": float(gross_income_ytd + expenses_ytd),
                    "stats_currency": stats_currency,
                }
            )
            result.append(data)
        return Response(result)


class TenantViewSet(viewsets.ModelViewSet):
    """CRUD for Tenant scoped via ``property.owned_by.user``.

    * ``get_queryset`` — only tenants in properties owned by this user.
    * ``perform_create`` / ``perform_update`` — validate the
      client-supplied ``property`` belongs to the requester before save
      (404 otherwise), preventing cross-landlord Tenant injection.
    """

    serializer_class = TenantSerializer
    permission_classes = _OWNER_PERMS

    def get_queryset(self):
        return Tenant.objects.filter(property__owned_by__user=self.request.user)

    def _validate_and_save(self, serializer):
        """Validate ``property`` ownership, then save the Tenant.

        ``Tenant.user`` is an optional link to a tenant auth account. We
        do NOT let the client reassign it (left as whatever the serializer
        produces from the payload, but if a tenant FK is supplied via
        another endpoint that path is also scoped). The critical check
        here is ``property`` — it determines which landlord the row is
        visible to.

        On PATCH (partial update) the client may omit ``property`` because
        it is unchanged. In that case fall back to the existing instance's
        ``property`` — DRF's ``PrimaryKeyRelatedField`` resolves the FK to
        a ``Property`` model instance, not an id, so ``property_obj`` is
        the appropriate name. On create, ``property`` is required by the
        serializer and will always be present in ``validated_data``.
        """
        property_obj = serializer.validated_data.get("property") or getattr(
            serializer.instance, "property", None
        )
        if property_obj is None:
            # Create path with a missing required field — the serializer
            # should already have raised 400, but defend against fall-through.
            raise ValidationError({"property": "This field is required."})
        # Resolve via the user-scoped queryset — raises 404 if the
        # property belongs to another landlord (defeating enumeration).
        _validate_property_owned_by(property_obj.id, self.request.user)
        serializer.save()

    def perform_create(self, serializer):
        self._validate_and_save(serializer)

    def perform_update(self, serializer):
        self._validate_and_save(serializer)
    @action(detail=False, methods=["get"])
    @_consistent_fx_report
    def with_stats(self, request):
        """GET /api/v1/tenants/with_stats/?as_of=YYYY-MM-DD&currency=USD

        Returns this landlord's tenants augmented with per-tenant rent
        aggregates:

        * ``rent_rate`` — the tenant's current monthly lease rent as of
          ``as_of`` (or the string status ``"Tenant vacated"`` /
          ``"No rent history for the Tenant"`` from
          :meth:`Tenant.lease_rent`).
        * ``revenue_all_time`` — total rent collected for this tenant
          (lease-start through ``as_of``, including post-vacation
          payments).
        * ``revenue_ytd`` — same, year-to-date window.
        * ``debt`` — :meth:`Tenant.debt` (paid - due; negative => the
          tenant is in arrears) as of ``as_of``.

        All monetary aggregates are FX-converted into ``currency`` via
        :meth:`Tenant.rent_total` (which itself delegates to
        :func:`rentals.services.financials.convert_transactions` when the
        tenant's property currency differs). ``debt`` is computed in the
        tenant's property currency and converted via the FX service at
        the request date. When ``currency=native`` (or omitted), all
        aggregates are returned in the tenant's property currency with
        no FX conversion — ``stats_currency`` then equals the property
        currency.

        Returned shape (one entry per owned tenant)::

            {
              ...TenantSerializer fields,
              "rent_rate": float | str,
              "revenue_all_time": float,
              "revenue_ytd": float,
              "debt": float,
              "stats_currency": "USD"            # currency the aggregates are
                                                  # FX-converted into (defaults
                                                  # to ``USD``). The tenant's
                                                  # native currency is the
                                                  # property's ``currency``.
            }
        """
        # Lazy import matches PropertyViewSet.with_stats.
        from rentals.services import fx as fx_service

        as_of = _parse_as_of(request.query_params)
        requested_currency = request.query_params.get("currency")
        # ``native`` (or omitted) => compute in the tenant's property
        # currency without FX conversion. Any other value => FX-convert.
        use_native = not requested_currency or requested_currency == "native"
        year_start = date(as_of.year, 1, 1)
        year_end = date(as_of.year, 12, 31)

        tenants = self.get_queryset()
        result = []
        for tenant in tenants:
            # Target currency the aggregates will be denominated in. For
            # the native path it's the tenant's property currency; for
            # the FX path it's the requested currency.
            stats_currency = tenant.property.currency if use_native else requested_currency
            lease_rent = tenant.lease_rent(as_of)
            revenue_all_time = tenant.rent_total(
                as_of,
                target_currency=stats_currency,
                include_post_vacation=True,
            )
            revenue_ytd = tenant.rent_total(
                start_date=year_start,
                end_date=year_end,
                target_currency=stats_currency,
                include_post_vacation=True,
            )
            debt_value = tenant.debt(as_of)
            # ``debt`` is denominated in the tenant's property currency.
            # In the native path we pass it through unchanged; in the FX
            # path we convert into the requested currency at ``as_of``.
            if use_native:
                debt_converted = debt_value
            else:
                debt_converted = fx_service.convert(
                    debt_value,
                    tenant.property.currency,
                    stats_currency,
                    as_of,
                )

            rent_rate = (
                lease_rent
                if isinstance(lease_rent, str)
                else float(lease_rent)
            )

            data = TenantSerializer(tenant).data
            data.update(
                {
                    "rent_rate": rent_rate,
                    "revenue_all_time": float(revenue_all_time),
                    "revenue_ytd": float(revenue_ytd),
                    "debt": float(debt_converted),
                    "stats_currency": stats_currency,
                }
            )
            result.append(data)
        return Response(result)

    @action(detail=True, methods=["post"])
    def vacate(self, request, pk=None):
        """POST /api/v1/tenants/<id>/vacate/ body ``{lease_end}`` -> 200
        serialized tenant.

        Sets ``lease_end`` on a tenant. Ownership is enforced by
        :meth:`get_object`, which uses the same per-user scoped queryset
        as LIST / RETRIEVE — so a tenant owned by another landlord
        resolves to a 404 (no enumeration channel), exactly mirroring the
        rest of the API's isolation model. A missing ``lease_end`` is a
        400 field-level error.
        """
        tenant = self.get_object()  # ownership-scoped (404 on mismatch)
        lease_end = request.data.get("lease_end")
        if not lease_end:
            return Response(
                {"lease_end": "This field is required."},
                status=400,
            )
        tenant.lease_end = lease_end
        tenant.save()
        return Response(TenantSerializer(tenant).data, status=200)


class DepositLinkedTransaction(APIException):
    status_code = 409
    default_detail = "Edit the security deposit movement instead."
    default_code = "deposit_linked_transaction"


class TransactionViewSet(viewsets.ModelViewSet):
    """CRUD for Transaction scoped via ``property.owned_by.user``.

    Transaction has TWO FKs that must be validated against the requester:

    * ``property`` — must belong to the requesting user (else 404).
    * ``tenant`` (nullable) — if supplied, must belong to a Property the
      requesting user owns.

    Both are checked before save; a mismatch raises ``ValidationError``
    (400). The two-FK validation is the subtle case the brief calls out:
    a client could POST a Transaction with their own ``property`` PK and
    another landlord's ``tenant`` PK, silently creating a cross-tenant
    link. The check below catches that exact pattern.
    """

    serializer_class = TransactionSerializer
    permission_classes = _OWNER_PERMS

    @action(detail=True, methods=["post"], url_path="convert-to-deposit")
    def convert_to_deposit(self, request, pk=None):
        tx = self.get_object()
        tenant = Tenant.objects.filter(
            pk=_int_param(request.data, "tenant"), property=tx.property,
            property__owned_by__user=request.user,
        ).first()
        if not tenant:
            raise ValidationError({"tenant": "Choose a tenant on this property."})
        try:
            movement = convert_transaction(tenant, tx)
        except DepositRuleError as exc:
            raise ValidationError({exc.field: [exc.message]})
        return Response(DepositMovementSerializer(movement).data, status=201)

    # Fields that a deposit-linked transaction may not change directly; the
    # security deposit movement is the source of truth for them.
    _DEPOSIT_GUARDED_FIELDS = ("date", "amount", "category", "currency", "tenant", "property")

    @staticmethod
    def _has_deposit_movement(transaction_obj):
        try:
            transaction_obj.deposit_movement
        except DepositMovement.DoesNotExist:
            return False
        return True

    def get_queryset(self):
        # Base scope: only transactions whose ``property`` is owned by the
        # requesting user (the per-user scoping invariant every ViewSet
        # enforces). ``deposit_movement`` is selected up front so the list
        # serializer does not issue one query per row.
        qs = Transaction.objects.filter(
            property__owned_by__user=self.request.user
        ).select_related("deposit_movement", "capitalised_fee")
        # Honor an optional ``?property=<id>`` query param so callers can
        # narrow to one property (the property detail page does this for
        # its Recent Transactions panel). The param is scoped to the
        # user's own properties via the base filter above, so a
        # cross-landlord PK simply yields an empty list — no enumeration
        # channel.
        property_param = self.request.query_params.get("property")
        if property_param:
            qs = qs.filter(property_id=property_param)
        # Honor an optional ``?tenant=<id>`` query param so the tenant
        # detail page can narrow to that tenant's transactions (its
        # Recent Transactions panel + the per-tenant net income + YTD
        # roll-ups depend on this filter — without it the page would
        # show every transaction across the landlord's portfolio).
        # Cross-landlord PKs are scoped out by the base filter above
        # (the join through ``property__owned_by__user`` excludes rows
        # whose tenant belongs to another landlord), so this param
        # cannot be used as an enumeration channel either.
        tenant_param = self.request.query_params.get("tenant")
        if tenant_param:
            qs = qs.filter(tenant_id=tenant_param)
        # Honor an optional ``?category=<value>`` query param so callers
        # can narrow to a single transaction category (the dashboard's
        # Cash Flow drill-down links to /transactions/?category=rent and
        # expects the list to reflect it). Without this filter the
        # drill-down showed every category in the date range.
        category_param = self.request.query_params.get("category")
        if category_param:
            qs = qs.filter(category=category_param)
        # Honor the date-range filters. The frontend sends ``from`` /
        # ``to`` (mirroring the URL query params the TransactionsPage
        # reads), but we ALSO accept the DRF-idiomatic ``date__gte`` /
        # ``date__lte`` aliases so the endpoint stays friendly to API
        # clients that already speak Django lookups. The previous code
        # did not filter on either, which silently no-op'd the date
        # range in the Filter Bar.
        date_from = (
            self.request.query_params.get("from")
            or self.request.query_params.get("date__gte")
        )
        if date_from:
            qs = qs.filter(date__gte=date_from)
        date_to = (
            self.request.query_params.get("to")
            or self.request.query_params.get("date__lte")
        )
        if date_to:
            qs = qs.filter(date__lte=date_to)
        return qs

    def _validate_and_save(self, serializer):
        # Validate ``property`` ownership via the scoped queryset (404).
        # On PATCH (partial update) the client may omit ``property``
        # because it is unchanged; fall back to the existing instance.
        # DRF's ``PrimaryKeyRelatedField`` resolves the FK to a model
        # instance, not an id.
        property_obj = serializer.validated_data.get("property") or getattr(
            serializer.instance, "property", None
        )
        if property_obj is None:
            raise ValidationError({"property": "This field is required."})
        _validate_property_owned_by(property_obj.id, self.request.user)

        # Validate ``tenant`` ownership if supplied. A client could point
        # a Transaction at their own property but another landlord's
        # tenant (the cross-tenant hijack the brief flags). Catch it here
        # by re-using the user-scoped tenant queryset. On PATCH, fall
        # back to the existing instance's ``tenant`` so a partial update
        # that omits ``tenant`` does not skip the check on a previously
        # cross-tenant value.
        tenant_obj = serializer.validated_data.get("tenant")
        if tenant_obj is None and serializer.instance is not None:
            # ``tenant`` is nullable; only fall back when an instance
            # already has one (so we re-validate the pre-existing link).
            tenant_obj = getattr(serializer.instance, "tenant", None)
        if tenant_obj is not None:
            tenant_qs = Tenant.objects.filter(
                id=tenant_obj.id, property__owned_by__user=self.request.user
            )
            if not tenant_qs.exists():
                # 400 (not 404) so the client gets a clear field-level
                # error pointing at ``tenant``.
                raise ValidationError({"tenant": "Tenant does not belong to a property you own."})

        serializer.save()

    def perform_create(self, serializer):
        self._validate_and_save(serializer)

    def perform_update(self, serializer):
        instance = serializer.instance
        if self._has_deposit_movement(instance) and any(
            name in serializer.validated_data
            and serializer.validated_data[name] != getattr(instance, name)
            for name in self._DEPOSIT_GUARDED_FIELDS
        ):
            raise DepositLinkedTransaction()
        self._validate_and_save(serializer)

    def perform_destroy(self, instance):
        if self._has_deposit_movement(instance):
            raise DepositLinkedTransaction()
        if hasattr(instance, "capitalised_fee"):
            raise ValidationError({"transaction": "Unlink the capitalised fee before deleting this transaction."})
        super().perform_destroy(instance)


class FXViewSet(viewsets.ReadOnlyModelViewSet):
    """Read-only access to FX rows.

    FX rows are not scoped to a landlord (FX is a shared reference-table
    in this app — every landlord reads the same currency-pair rates). So
    only ``IsAuthenticated`` is applied here — there is no per-user
    ownership to enforce. Writes are intentionally unavailable from the
    web API; production FX acquisition is performed by the scheduled
    ``refresh_fx`` management command so financial requests never block on
    an external provider.
    """

    serializer_class = FXSerializer
    permission_classes = [IsAuthenticated]
    queryset = FX.objects.all()
    lookup_value_regex = r"\d+"

    def list(self, request, *args, **kwargs):
        from django.conf import settings
        if fx_backend() == 'mirror':
            from rentals.api.fx_browsing import browse
            return browse(request)
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        from django.conf import settings
        if fx_backend() == 'mirror':
            from rest_framework.exceptions import NotFound
            raise NotFound('Use the pinned row details link for shared FX.')
        return super().retrieve(request, *args, **kwargs)

    @action(detail=False, methods=['get'], url_path='details')
    def details(self, request):
        from django.conf import settings
        if fx_backend() != 'mirror':
            from rest_framework.exceptions import NotFound
            raise NotFound()
        from rentals.api.fx_browsing import details
        return details(request)

class PropertyCapitalStructureViewSet(viewsets.ModelViewSet):
    """CRUD for ``Property_capital_structure`` scoped via
    ``property.owned_by.user`` (Task 5).

    This is the last CRUD endpoint needed to retire the legacy
    ``handle_element`` view's ``data_type='propertyValuation'`` branch.

    * ``get_queryset`` — only capital-structure rows whose ``property`` is
      owned by the requesting user.
    * ``perform_create`` / ``perform_update`` — validate the
      client-supplied ``property`` FK belongs to the requester before
      save, preventing cross-landlord capital-structure injection (the
      same IDOR class of bug the Tenant/Transaction ViewSets defend
      against). The check uses ``request.data`` (the raw payload) so it
      fires even before the serializer would resolve the FK.
    """

    serializer_class = PropertyCapitalStructureSerializer
    permission_classes = _OWNER_PERMS

    def get_queryset(self):
        # Base scope: only capital-structure rows whose ``property`` is
        # owned by the requesting user (the per-user scoping invariant
        # every other ViewSet in this module enforces).
        qs = Property_capital_structure.objects.filter(
            property__owned_by__user=self.request.user
        )
        # Honor an optional ``?property=<id>`` query param so callers can
        # narrow to one property (the property detail page does this for
        # its Valuations tab). The param is scoped to the user's own
        # properties via the base filter above, so a cross-landlord PK
        # simply yields an empty list — no enumeration channel.
        property_param = self.request.query_params.get("property")
        if property_param:
            qs = qs.filter(property_id=property_param)
        return qs

    def perform_create(self, serializer):
        # Validate the property belongs to the requester before saving.
        property_id = self.request.data.get('property')
        if not Property.objects.filter(
            id=property_id, owned_by__user=self.request.user
        ).exists():
            raise ValidationError(
                {"property": "This property does not belong to you."}
            )
        serializer.save()

    def perform_update(self, serializer):
        # Same ownership check on the property FK if it's being changed.
        property_id = self.request.data.get('property')
        if property_id is not None:
            if not Property.objects.filter(
                id=property_id, owned_by__user=self.request.user
            ).exists():
                raise ValidationError(
                    {"property": "This property does not belong to you."}
                )
        serializer.save()


class LeaseRentViewSet(viewsets.ModelViewSet):
    """CRUD for ``Lease_rent`` scoped via ``tenant.property.owned_by.user``.

    Backs the ``/api/v1/lease-rents/`` endpoint — the write path the
    tenant detail page's "Update rent" dialog uses to push a new
    effective-date rent entry. The read path (current rent rate) is
    already served by ``TenantViewSet.with_stats``'s ``rent_rate``
    aggregate, but the spec previously deferred the write API; this
    closes that gap.

    * ``get_queryset`` — only lease-rent rows whose ``tenant.property``
      is owned by the requesting user. An optional ``?tenant=<id>``
      query param narrows further (used by future history views).
    * ``perform_create`` / ``perform_update`` — validate the
      client-supplied ``tenant`` FK belongs to the requester before save
      (404 otherwise), preventing cross-landlord rent-history injection.
      Mirrors the IDOR defense ``TenantViewSet`` /
      ``TransactionViewSet`` already use.
    """

    serializer_class = LeaseRentSerializer
    permission_classes = _OWNER_PERMS

    def get_queryset(self):
        qs = Lease_rent.objects.filter(
            tenant__property__owned_by__user=self.request.user
        )
        # Optional ``?tenant=<id>`` filter — scoped to the user's own
        # tenants via the base filter, so a cross-landlord PK yields an
        # empty list (no enumeration channel).
        tenant_param = self.request.query_params.get("tenant")
        if tenant_param:
            qs = qs.filter(tenant_id=tenant_param)
        return qs

    def _validate_and_save(self, serializer):
        """Validate ``tenant`` ownership, then save the Lease_rent.

        On PATCH (partial update) the client may omit ``tenant`` because
        it is unchanged; fall back to the existing instance. DRF's
        ``PrimaryKeyRelatedField`` resolves the FK to a model instance,
        not an id, so ``tenant_obj`` is the appropriate name.
        """
        tenant_obj = serializer.validated_data.get("tenant") or getattr(
            serializer.instance, "tenant", None
        )
        if tenant_obj is None:
            raise ValidationError({"tenant": "This field is required."})
        # Resolve via the user-scoped tenant queryset — raises 404 if
        # the tenant belongs to another landlord (defeating enumeration).
        tenant_qs = Tenant.objects.filter(
            id=tenant_obj.id, property__owned_by__user=self.request.user
        )
        if not tenant_qs.exists():
            raise ValidationError(
                {"tenant": "Tenant does not belong to a property you own."}
            )
        serializer.save()

    def perform_create(self, serializer):
        self._validate_and_save(serializer)

    def perform_update(self, serializer):
        self._validate_and_save(serializer)


def _money(amount):
    """Format a Decimal as a 2-dp string, e.g. ``"1500.00"``."""
    return format(amount.quantize(Decimal("0.01")), "f")


def _int_param(query_params, name):
    raw = query_params.get(name)
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except (ValueError, TypeError):
        raise ValidationError({name: "Must be an integer id."})


class DepositMovementViewSet(viewsets.ModelViewSet):
    """CRUD for ``DepositMovement`` scoped via ``tenant.property.owned_by.user``.

    All writes delegate to ``services.deposits`` (the only write path);
    a ``DepositRuleError`` becomes a 400 keyed by the offending field.
    ``tenant`` / ``transaction`` must belong to the requester (400, as in
    ``LeaseRentViewSet``). Moving a movement to another tenant is not
    supported. The queryset is owner-scoped, so foreign rows are 404.
    """

    serializer_class = DepositMovementSerializer
    permission_classes = _OWNER_PERMS

    def get_queryset(self):
        property_id = _int_param(self.request.query_params, "property")
        tenant_id = _int_param(self.request.query_params, "tenant")
        return movements_for_user(
            self.request.user,
            property_ids=(property_id,) if property_id is not None else (),
            tenant_id=tenant_id,
        )

    def _validated_fields(self, serializer):
        data = dict(serializer.validated_data)
        tenant = data.get("tenant")
        if tenant is not None and not Tenant.objects.filter(
            id=tenant.id, property__owned_by__user=self.request.user
        ).exists():
            raise ValidationError({"tenant": "Tenant does not belong to a property you own."})
        tx = data.get("transaction")
        if tx is not None and not Transaction.objects.filter(
            id=tx.id, property__owned_by__user=self.request.user
        ).exists():
            raise ValidationError({"transaction": "Transaction does not belong to a property you own."})
        return data

    def perform_create(self, serializer):
        data = self._validated_fields(serializer)
        try:
            serializer.instance = create_movement(data.pop("tenant"), **data)
        except DepositRuleError as exc:
            raise ValidationError({exc.field: [exc.message]})

    def perform_update(self, serializer):
        data = self._validated_fields(serializer)
        tenant = data.pop("tenant", None)
        if tenant is not None and tenant.id != serializer.instance.tenant_id:
            raise ValidationError({"tenant": "Changing the tenant of a movement is not supported."})
        try:
            update_movement(serializer.instance, **data)
        except DepositRuleError as exc:
            raise ValidationError({exc.field: [exc.message]})

    def perform_destroy(self, instance):
        try:
            delete_movement(instance)
        except DepositRuleError as exc:
            raise ValidationError({exc.field: [exc.message]})

    @action(detail=False, methods=["get"])
    def balance(self, request):
        """Deposit held for one tenant or one property as of a date."""
        tenant_id = _int_param(request.query_params, "tenant")
        property_id = _int_param(request.query_params, "property")
        if (tenant_id is None) == (property_id is None):
            raise ValidationError("Pass exactly one of tenant or property.")
        as_of = _parse_as_of(request.query_params)
        by_tenant = None
        if tenant_id is not None:
            tenant = get_object_or_404(
                Tenant, id=tenant_id, property__owned_by__user=request.user
            )
            balances = deposit_held(as_of=as_of, tenant=tenant)
        else:
            prop = _validate_property_owned_by(property_id, request.user)
            balances = deposit_held(as_of=as_of, property=prop)
            by_tenant = [
                {"tenant": t.id, "currency": currency, "amount": _money(amount)}
                for t, currency, amount in deposit_held_by_tenant(property=prop, as_of=as_of)
            ]
        body = {
            "as_of": as_of.isoformat(),
            "balances": [
                {"currency": currency, "amount": _money(amount)}
                for currency, amount in sorted(balances.items())
            ],
        }
        if by_tenant is not None:
            body["by_tenant"] = by_tenant
        return Response(body)


class LoanViewSet(viewsets.ModelViewSet):
    serializer_class = LoanSerializer
    permission_classes = _OWNER_PERMS

    def get_queryset(self):
        qs = Loan.objects.filter(property__owned_by__user=self.request.user).order_by("start_date", "id")
        if self.request.query_params.get("property"):
            qs = qs.filter(property_id=self.request.query_params["property"])
        return qs

    def _save(self, serializer):
        prop = serializer.validated_data.get("property", getattr(serializer.instance, "property", None))
        _validate_property_owned_by(prop.pk, self.request.user)
        serializer.save()

    def perform_create(self, serializer):
        self._save(serializer)

    def perform_update(self, serializer):
        self._save(serializer)

    def perform_destroy(self, instance):
        try:
            instance.delete()
        except (ProtectedError, RestrictedError):
            raise ValidationError({"loan": "Cannot delete a loan with observations, payments or capitalised fees."})

    @action(detail=True, methods=["post"])
    def payments(self, request, pk=None):
        from rentals.services.loans import record_payment
        loan = self.get_object()
        serializer = LoanPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payments = record_payment(loan, **serializer.validated_data)
        return Response(TransactionSerializer(payments, many=True).data, status=201)

    @action(detail=True, methods=["get"])
    def reconciliation(self, request, pk=None):
        from rentals.services.loans import reconcile_loan
        loan = self.get_object()
        try:
            return Response(reconcile_loan(loan))
        except ValueError as exc:
            raise ValidationError({"loan": str(exc)})


class LoanProductViewSet(viewsets.ModelViewSet):
    serializer_class = LoanProductSerializer
    permission_classes = _OWNER_PERMS

    def get_queryset(self):
        qs = LoanProduct.objects.filter(loan__property__owned_by__user=self.request.user).select_related("loan__property__owned_by__user")
        filters = LoanProductFilterSerializer(data=self.request.query_params.dict())
        filters.is_valid(raise_exception=True)
        if "loan" in filters.validated_data:
            qs = qs.filter(loan_id=filters.validated_data["loan"])
        if "property" in filters.validated_data:
            qs = qs.filter(loan__property_id=filters.validated_data["property"])
        return qs.order_by("start_date", "id")


class LoanCapitalisedFeeViewSet(viewsets.ModelViewSet):
    serializer_class = LoanCapitalisedFeeSerializer
    permission_classes = _OWNER_PERMS

    def get_queryset(self):
        qs = LoanCapitalisedFee.objects.filter(property__owned_by__user=self.request.user).order_by("date", "id")
        filters = LoanCapitalisedFeeFilterSerializer(data=self.request.query_params.dict())
        filters.is_valid(raise_exception=True)
        for field, value in filters.validated_data.items():
            qs = qs.filter(**{f"{field}_id": value})
        return qs

    @db_transaction.atomic
    def _save(self, serializer):
        loan = serializer.validated_data.get("loan", getattr(serializer.instance, "loan", None))
        _validate_property_owned_by(loan.property_id, self.request.user)
        previous = getattr(serializer.instance, "transaction_id", None)
        fee = serializer.save()
        if previous and previous != fee.transaction_id:
            Transaction.objects.filter(pk=previous).update(updated_at=timezone.now())

    @db_transaction.atomic
    def perform_destroy(self, instance):
        previous = instance.transaction_id
        instance.delete()
        if previous:
            Transaction.objects.filter(pk=previous).update(updated_at=timezone.now())

    def perform_create(self, serializer):
        self._save(serializer)

    def perform_update(self, serializer):
        self._save(serializer)
