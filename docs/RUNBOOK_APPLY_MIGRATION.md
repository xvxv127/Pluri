# How the owner applies the migration to Supabase (written after review)

This note will be written after review. Nothing is applied yet.

Open item: the backend must connect with a database role that bypasses row-level security (the default-deny rule would block any ordinary role); which Supabase role to use is VERIFY against the official Supabase docs in the deployment stage.
