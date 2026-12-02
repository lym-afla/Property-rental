# Rent shared FX implementation plan

**Goal** Use the shared FX service for Rent calculations and preserve the FX Rates page at `/fx`.

Rent 2.6.0 already syncs a versioned release into its database. Reports and the rates table can read the same mirror. Use that implementation and retain explicit legacy mode for rollback.

- [x] Change the default in Django settings and use the configured backend in the request context. Document service credentials, initial sync, recurring sync and rate browsing.
- [x] Exercise the shared resolver, API and FX Rates page, including missing coverage, pagination and unavailable provenance. Run the backend suite against the new default and check release version consistency.
- [ ] For production, follow the Life OS FX migration runbook. Sync the deployed database while the legacy backend is active, reconcile pinned reports, and obtain sign-off on measured differences. Then switch the deployment setting, verify the signed-in rates page and monitor daily sync through the soak.
