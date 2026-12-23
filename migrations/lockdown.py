"""Close new tables and functions to Supabase's public API roles.

Supabase serves the `public` schema over its own REST API to the `anon` and
`authenticated` roles, and the key for that is public. The live project turns row
security on for new tables by itself, through a trigger somebody added there by hand;
a self-hosted project has no such trigger. So each migration says it. The API's own
role owns the tables and is not affected.
"""

from alembic import op


def close_tables(*tables: str) -> None:
    for table in tables:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")


def close_functions(*signatures: str) -> None:
    for signature in signatures:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(
            f"""DO $$ DECLARE r text; BEGIN
            FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated') LOOP
                EXECUTE format('REVOKE ALL ON FUNCTION {signature} FROM %I', r);
            END LOOP; END $$"""
        )
