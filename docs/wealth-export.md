# Exporting Rent history to Wealth

## Wealth v1.4

[v1.4 example with active and sold properties](wealth-v1.4.example.json) · [v1.3 example](wealth-v1.3.example.json) · [Running the export](#running-the-export)

Select v1.4 explicitly to include sale dates. It uses Rent's existing sale date and requires no new migration beyond v1.3. The command still defaults to v1.1. Existing clients can continue requesting `GET /api/v1/wealth-export/v1.3/` until they support the new schema.

```sh
uv run python property_rental/manage.py export_wealth --export-version v1.4 --subject '<authentik sub>' --out /secure/path/rent.json
```

**Download** the same JSON with a signed-in Rent session using `GET /api/v1/wealth-export/v1.4/`. The server uses the session user's OIDC issuer and subject. Query parameters cannot change ownership. The response is a private, uncached JSON attachment covering the full history with today's snapshots. Missing identity or authentication prevents download. Invalid versions and invalid source data return HTTP 400. The CLI additionally supports historical snapshot dates.

| Version | Contents |
| --- | --- |
| v1 | Properties, transactions, arrears and deposit balances. No loan fields. A reimbursement requires v1.1 or later and stops a v1 export. |
| v1.1 | Existing default with continuous loans, capital observations and reimbursements. |
| v1.2 | v1.1 shape with three to five uppercase currency letters. |
| v1.3 | v1.2 plus transaction classifications, settlement components and `capitalised_fees`. |
| v1.4 | v1.3 plus a required, nullable `sale_date` on every property. |

### Property sale dates

In v1.4, `properties[].sale_date` is the recorded Rent `Property.sold` date as an ISO calendar date (`YYYY-MM-DD`), or JSON `null` when no sale date is recorded. Rent does not infer a sale from a mortgage payoff, a tenancy ending or a final valuation.

To determine ownership on a reporting date, treat a property as sold when its recorded sale date falls on or before that date. A later sale remains visible in full history even when the CLI's `--as-of` date precedes it. Sold properties keep their original IDs, transactions, loans, capital observations and capitalised fees. The sale date creates no transaction and supplies no sale price.

The property content hash includes `sale_date`, including null. Expect a new property version on first switching to v1.4. Subsequent corrections or clearing a date update the property version without changing the property ID. Versions through v1.3 omit the field and exclude it from the hash. A sale-date edit can still advance the source `updated_at` timestamp in those versions.

### Authentik service access

Wealth obtains an access token from its dedicated [Authentik machine-to-machine provider](https://docs.goauthentik.io/add-secure-apps/providers/oauth2/machine_to_machine/) using the client credentials grant. Keep the service credentials in Wealth. Rent only needs public verification settings and an explicit grant. The existing browser session flow continues to use the signed-in owner's identity without either header.

```http
GET /api/v1/wealth-export/v1.4/ HTTP/1.1
Accept: application/json
Authorization: Bearer <Authentik access token>
X-Subject-Id: <Rent owner's OIDC subject>
```

Set these environment variables on Rent for one Wealth service account. Machine access is disabled by default.

| Setting | Required value |
| --- | --- |
| `WEALTH_EXPORT_ISSUER` | Exact HTTPS issuer of the dedicated Authentik provider, including the trailing slash if present in `iss`. Rent fetches signing keys at `<issuer>/jwks/`. |
| `WEALTH_EXPORT_AUDIENCE` | Audience expected in the access token's `aud`. Use the same value as Wealth's `RENT_AUDIENCE`. |
| `WEALTH_EXPORT_CLIENT_ID` | Wealth's Rent client ID, checked against `azp`. Defaults to the expected audience. |
| `WEALTH_EXPORT_SERVICE_SUBJECT` | Exact immutable `sub` of the Wealth service account at that issuer. |
| `WEALTH_EXPORT_ALLOWED_SUBJECTS` | Comma-separated list of exact owner subject IDs granted to this service. An empty list grants no access. There are no wildcard grants. |
| `OIDC_ISSUER` | Existing Rent login issuer. Each owner must have a linked, active Rent user under this issuer. |

Rent verifies the RS256 signature, issuer, audience, issued-at time, expiry and any not-before time. The token must contain the [Authentik access-token fields](https://github.com/goauthentik/authentik/blob/main/authentik/providers/oauth2/id_token.py) `azp` and string `scope`. The service subject and owner subject are separate. A service grant applies only to complete v1.3 and v1.4 snapshots. It creates no login session and confers no CRUD access.

* HTTP 401 with `WWW-Authenticate: Bearer` indicates missing or invalid authentication, including an incorrect audience. A supplied invalid token cannot fall back to a browser cookie.
* HTTP 403 covers a different service account, a missing or unauthorised owner, an inactive or unlinked owner, a service request for a version other than v1.3 or v1.4, or a browser attempting subject selection.
* HTTP 200 returns the same private JSON attachment as a browser download. Treat the response as financial data. Keep bearer tokens out of logs.

### Transaction classifications

Edit **Transactions → Edit transaction** or send a partial update to `PATCH /api/v1/transactions/{id}/`. For example, an income tax expense included in a larger payment uses the following body.

```json
{"category":"tax","tax_kind":"income_tax","settlement_kind":"allocation"}
```

For a separate ground rent debit use `{"category":"tax","tax_kind":"property_charge","settlement_kind":"cash"}`. The amount and ID stay unchanged. No external payment ID is required.

* `category` is the Rent code. Current values are `rent`, `tax`, `capex`, `management`, `electricity`, `utilities`, `internet`, `cost_reimbursement`, `loan_interest`, `loan_principal` and `other_expenses`. Deposit movements use `deposit_received`, `deposit_returned` and `deposit_applied`. The existing `type` still describes the accounting role.
* `tax_kind` is `income_tax`, `property_charge` or `unknown` for tax rows and null otherwise. Unclassified tax stays unknown. No descriptions, dates or amounts are used to guess classifications.
* `settlement_kind` is editable. The API defaults omitted values on creation to `unknown`. The new transaction form initially selects cash. Existing records keep their amounts, dates and IDs. Rent's accounting reports retain their existing calculation rules.

| Settlement | How to import |
| --- | --- |
| `cash` | Book one actual receipt or payment. |
| `allocation` | Attribute part of a larger payment. No additional bank entry. |
| `financed` | Funded through borrowing. No new bank entry. |
| `deposit_applied` | Release a previously held deposit against rent or reimbursement. Neither leg moves cash. |
| `other_noncash` | Account for the event without a bank entry. |
| `unknown` | Review before treating as cash. |

Explicit ledger links take precedence over manual labels. The transaction editing API shows this in read-only `settlement_override`. Correct a linked application or fee at its source. A manual settlement label alone creates no deposit movement, loan or fee.

`deposit_id` identifies the deposit movement fact or is null. A full application and the corresponding `deposit_out` share that ID. A separate reimbursement keeps its own classification. A partial application has a nonempty `components` array. **Book only the components when present.** The parent amount is informational. Component IDs end in `:deposit` and `:remainder`, amounts sum to the original decimal total, and each component has its own settlement and nullable deposit ID. Other fields come from the parent. The editable settlement applies to the remainder. For unsplit transactions `components` is empty.

### Capitalised fees

Under **Loans → Capitalised fees**, select the kind and optionally link an expense. The owner-scoped `/api/v1/loan-capitalised-fees/` create and update endpoints accept `kind` (`fee`, `interest` or `unknown`) and `transaction` (numeric Rent transaction ID or null). Existing rows start as unknown. A link must be unique and match the property, currency and absolute amount. Choose a financed or unclassified expense. Interest links to a loan interest transaction. Unlink before deleting the transaction.

Each item in `capitalised_fees` contains `id` (`capitalised_fee:<pk>`), `property_id`, `loan_id`, ISO `date`, decimal string `amount`, loan `currency`, `description`, `kind`, nullable `transaction_id`, `version` and `updated_at`. **Descriptions are exported verbatim.** Keep private account information out of that field.

The linked transaction carries `capitalised_fee_id` and `financing_loan_id`, both null without a link. Its original `loan_id` can differ when a replacement loan pays interest on an earlier one. Count the linked pair once. An unlinked fee records debt added without a bank payment. Keep principal repayments and observed debt balances separate. Do not add a fee again to an observed closing balance.

### Hourly synchronisation

Read one complete file per refresh. Both v1.3 and v1.4 use a consistent database snapshot and the command replaces the destination atomically. Compare facts by source, subject, collection and stable string ID. The SHA-256 `version` covers the ID and every exported business field, including category, tax kind, settlement, components and links. Timestamps are excluded. Compare versions even if amounts and dates match. On a successful complete refresh, reconcile missing IDs as removals within that subject's snapshot. There are no tombstones. Keep the last accepted snapshot if validation or delivery fails.

## Running the export

After applying Rent's migrations, run the command as the application's environment user:

```sh
uv run python property_rental/manage.py export_wealth --out /secure/path/rent.json --subject '<authentik sub>'
```

The subject must match an existing `OIDCIdentity`. Add `--issuer '<issuer URL>'` when the same subject occurs under multiple issuers. Ownership is resolved through that identity; there is no fallback to usernames or emails. Only that user's owned properties and their financial records are included. Tenant names, contacts, transaction comments, loan account references and addresses are omitted.

The default file uses Wealth v1.1 and contains all stored transactions, loans and dated capital history. `--as-of YYYY-MM-DD` selects the arrears and deposit snapshot date (default: today); it does not trim stored history. Arrears use Rent's existing rent schedule and grace rules, summing each tenant's positive amount owed; tenant credits do not cancel another tenant's arrears. Snapshot facts have property/date IDs. Each fact has a SHA-256 content version, excluding timestamps, and an actual source `updated_at` (maximum contributing row timestamp for derived facts). Changing only timestamps leaves the content version unchanged. Historical rows receive migration-time timestamps; earlier modification times cannot be recovered.

Valuation and debt observations can be recorded independently. The export carries each known field forward from its last observation, without interpolation or backward filling. The first observation must establish both value and debt explicitly, including a recorded zero for a debt-free property. Complementary rows on the same date form one snapshot because Wealth allows only one snapshot per property/date. Conflicting same-date balances, multiple simultaneous loan balances, missing observations, unknown initial values/debts and currency mismatches stop the export with an error before replacing the output. Supply the missing facts in Rent rather than guessing. Wealth v1.1 cannot represent several concurrent loan balances for a property on the same date; those require a contract extension. Property compatibility fields match the last exported observation.

Costs are exported as positive `cost` amounts; reimbursements are positive `cost_reimbursement`. Loan interest and principal have distinct types and loan IDs. Security-deposit receipts become `deposit_in`; returns become `deposit_out`. An application becomes a `deposit_out` plus its existing linked rent/reimbursement transaction, once. These offset on the bank side and release the deposit liability without inventing a second cash receipt. An invalid or missing application link stops the export. Deposits are also exported as one property-level balance at the snapshot date.

An opening security deposit is a balance already held, with no cash flow. Enter it first on the tenant page. The export adds a property-wide closing balance on each opening date before the snapshot date. To correct a receipt, open **Edit transaction** on the Transactions page and choose **Convert to security deposit**. Select the matching tenant for unassigned receipts. The conversion stores the original transaction details on the movement and reuses the original transaction ID for the exported deposit. Before adopting the source in a previously adjusted book, retire any manual journals for the same application in the same import transaction. Keep unrelated reviewed exclusions and corrections.

Migration-created loan lenders are `UNKNOWN — fill in`. The command lists their loan/property IDs, without tenant information. This is a reminder to replace placeholders with the actual lender; rates, payment history and other unknown facts are never inferred. The export does not change them.

## Mortgage product history

Rent records dated mortgage products beneath a continuous loan. Each product has its own name, lender, period, initial interest rate and rate type, optional opening balance, and source notes. Add or edit them under **Loans → Mortgage products**. Tracker rates can change within a product; the displayed rate is its initial rate and the notes describe known changes and uncertain dates. Product periods on the same loan cannot overlap.

The owner-scoped `/api/v1/loan-products/` endpoint supports CRUD and filtering by `loan` or `property`. Existing loan terms are copied into one initial product when the feature is introduced; historical products can then be entered separately. Product opening balances are descriptive metadata and do not create debt observations or cash transactions.

Product history does not split or relink the existing payment, fee or capital ledger. Wealth v1.1 continues to receive the same continuous loan IDs and its existing fact types; mortgage product metadata is not part of that export contract. Editing a product alone therefore does not create a new Wealth loan or change exported financial facts.

## Life OS: read-only Postgres access

An administrator can create a dedicated role; **these are instructions, not actions performed by the export**. Substitute the database and schema names. Set a password through the normal secret-management process, not shell history.

```sql
CREATE ROLE rent_readonly LOGIN;
GRANT CONNECT ON DATABASE rent TO rent_readonly;
GRANT USAGE ON SCHEMA public TO rent_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO rent_readonly;
-- Run as the role that owns tables, so future migrations retain read access:
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO rent_readonly;
ALTER ROLE rent_readonly SET default_transaction_read_only = on;
```

Configure the normal production database settings with this read-only role using the deployment's secret configuration and run only `export_wealth`, not migrations. No table/sequence write privileges are required. Export tests wrap database execution and reject every statement other than `SELECT`. The output is a financial file: place it in a directory with appropriate access restrictions.

## Legacy parser validation

The local Wealth parser accepts Rent v1, v1.1, v1.2 and v1.3. Validate a legacy export from `/home/yl/code/Wealth-statements/backend`:

```sh
uv run python -c "from pathlib import Path; from wealth.connectors.files import parse_file; parse_file('rent', Path('/secure/path/rent.json').read_bytes()); print('ok')"
```

This reads the file through Wealth's strict schema and reference checks. It does not import data or modify Wealth. Review v1.4 with Wealth before enabling the new schema.

## Recording mortgage history

Open a property's **Loans** tab to create loans, replace placeholder lenders and record payments.
Enter total plus interest, or interest plus principal. Both rows save together in the loan currency.
Interest is a cost; principal is a balance-sheet outflow and appears only in net cash flow.
Leave debt blank for a valuation-only observation; enter an explicit zero when paying off debt.
Record payoff observations with the relevant loan. An unlinked zero can close the sole observed outstanding loan; ambiguous payoffs require a loan link.
Reconciliation checks each consecutive pair using principal repayments and capitalised fees dated after opening through closing, inclusive. Expected debt is opening debt plus capitalised fees minus principal repaid. Record financed product fees under **Loans → Capitalised fees**; they increase debt without creating a cash payment or changing profit. The fee date must match when the fee is included in the dated debt balance.
An absolute difference above 1 unit flags a warning; the check does not infer advances, fees or missing history.
For migrated loans, warnings can reflect missing principal history rather than incorrect debt observations.
For example, a decline from £235,000 to £205,988 with no recorded principal payments leaves £29,012 unexplained.
Use statements to correct superseded balances. Preserve source provenance when estimating missing payment splits; do not add a balancing payment merely to clear a warning.
Estimated monthly splits should be labelled in transaction comments, with assumed payment dates and the method retained in private evidence. Replace prior period aggregates atomically to avoid counting payments twice. Unpaid accrued interest can explain differences between debt reduction and cash principal repayments. Prefer comparable month-end balance snapshots when using month-end payment estimates. Capitalised fees have their own dated records and are included in reconciliation; Wealth represents their effect through debt observations, without an invented cash transaction or an additional v1.1 fact type.

For bulk history, prepare a UTF-8 CSV with these headers:

```csv
date,total,interest,comment
```

Alternatively use `date,interest,principal,comment`. `comment` and `period` are optional.
Use ISO dates and nonnegative decimals with at most two decimal places; supply exactly one split mode per row.
Use your own recorded amounts. Preview first:

```sh
uv run python property_rental/manage.py import_loan_payments --loan <id> --file /path/payments.csv --dry-run
uv run python property_rental/manage.py import_loan_payments --loan <id> --file /path/payments.csv
```

The importer validates every row before writing, saves the file atomically, and rejects duplicate payment components.
If a matching component already exists, review the ledger before importing. This command requires write access;
`export_wealth` works with the read-only role above.

## Historical v1.1 delivery status — 2026-11-14

Rent 2.3.0 is deployed at https://rent.linik.ru/ through the Life OS app-release process.
The implementation was merged in [PR #9](https://github.com/lym-afla/Property-rental/pull/9)
as `b09424397883b83f574dc84ac1e6fccfab74bfd4`, tagged `v2.3.0`.
Migrations `0029_depositmovement_created_at_and_more` and `0030_backfill_loans` are applied.
The migration created a placeholder loan. Its lender has since been filled in from the owner’s mortgage offer.

Wealth v1.1 is now on Wealth's `main` at `e5a91c3`. On 2026-11-14, all 10 Rent export
tests passed, and their generated loan/history/payment fixture passed that main-branch parser.
This verifies format compatibility using synthetic data. A production export and Wealth import
have not been performed, and the dedicated production read-only role has not been provisioned by this work.

The owner confirmed version 2.3.0 and the Loans tab are visible. Final operator acceptance remains open
following questions about the lender placeholder and historical balance warnings, explained below.
Implementation and deployment are complete. Mortgage-history reconstruction is underway; transferring production data to Wealth remains follow-up work.
