# Down migrations

Forward migrations live in `migrations/*.sql` and are applied by
`app/db.py` at startup. Rollback SQL lives here, one file per migration,
named `<migration>.down.sql` (for example `052_platform_customer_test_mode.down.sql`).

Use `scripts/migrate.py`:

```text
python scripts/migrate.py status   # list migrations and applied state
python scripts/migrate.py up       # apply pending migrations
python scripts/migrate.py down     # roll back the most recently applied one
```

`down` rolls back exactly one migration per run and records the removal in
`schema_migrations` in the same transaction as the rollback SQL.

Migrations before 049 have no down file and are forward-only: rolling back
past them requires a restored backup or hand-written SQL reviewed against
the live schema. New migrations should ship a down file here when the change
is safely reversible (additive tables/columns/indexes); destructive changes
should say so in their down file or in this note instead.
