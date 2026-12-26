# Migration runbook

How to move the invoices to Apollo. Written by Bob Ray.

1. Stop the old invoicing system.
2. Take a backup of PostgreSQL.
3. Run `migrate.sql`. It copies batches of 10 000 rows, to avoid the timeout. Allow 40 minutes.
4. Compare the number of invoices in both systems.
5. If they differ, restore the backup and call Ann Lee.
