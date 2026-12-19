# How the owner applies the migration to Supabase (written after review)

This note will be written after review. Nothing is applied yet.

When the migrations are applied, apply both files in `supabase/migrations` in timestamp order: `20261219154000_engine_schema.sql`, then `20261219180000_engine_leg_orders.sql`.

Open item: the backend must connect with a database role that bypasses row-level security (the default-deny rule would block any ordinary role); which Supabase role to use is VERIFY against the official Supabase docs in the deployment stage.
