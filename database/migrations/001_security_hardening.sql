-- Apply after schema.sql. Revoke client access only on ResolveAI tables.
BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL search_path = pg_catalog;

DO $migration$
DECLARE
    table_name text;
    table_id oid;
    column_list text;
    backend_before boolean[];
    backend_after boolean[];
    table_privileges constant text :=
        'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN';
    column_privileges constant text := 'SELECT, INSERT, UPDATE, REFERENCES';
BEGIN
    FOREACH table_name IN ARRAY ARRAY[
        'customers', 'orders', 'payments', 'shipments', 'cases',
        'commitments', 'agent_logs', 'notifications', 'business_events',
        'agent_actions', 'memory_records'
    ]
    LOOP
        SELECT c.oid INTO STRICT table_id
        FROM pg_class AS c
        WHERE c.relnamespace = 'public'::regnamespace
          AND c.relname = table_name
          AND c.relkind = 'r'
          AND c.relrowsecurity;

        SELECT string_agg(format('%I', a.attname), ', ' ORDER BY a.attnum)
        INTO column_list
        FROM pg_attribute AS a
        WHERE a.attrelid = table_id AND a.attnum > 0 AND NOT a.attisdropped;

        -- Effective backend permissions may currently come from PUBLIC.
        SELECT array_agg(allowed ORDER BY scope, position, privilege)
        INTO backend_before
        FROM (
            SELECT 0 AS scope, 0 AS position, p.privilege,
                   has_table_privilege('service_role', table_id, p.privilege) AS allowed
            FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE']) AS p(privilege)
            UNION ALL
            SELECT 1, a.attnum, p.privilege,
                   has_column_privilege('service_role', table_id, a.attnum, p.privilege)
            FROM pg_attribute AS a
            CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE']) AS p(privilege)
            WHERE a.attrelid = table_id AND a.attnum > 0 AND NOT a.attisdropped
        ) AS permissions;

        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON TABLE public.%I FROM anon, authenticated, PUBLIC RESTRICT',
            table_name
        );
        EXECUTE format(
            'REVOKE ALL PRIVILEGES (%s) ON TABLE public.%I FROM anon, authenticated, PUBLIC RESTRICT',
            column_list, table_name
        );

        IF EXISTS (
            SELECT 1
            FROM pg_roles AS client
            JOIN pg_roles AS reachable
              ON reachable.oid = client.oid
              OR pg_has_role(client.oid, reachable.oid, 'SET')
            WHERE client.rolname IN ('anon', 'authenticated')
              AND (
                  has_table_privilege(reachable.oid, table_id, table_privileges)
                  OR has_any_column_privilege(reachable.oid, table_id, column_privileges)
              )
        ) THEN
            RAISE EXCEPTION 'Client access remains on public.%', table_name;
        END IF;

        SELECT array_agg(allowed ORDER BY scope, position, privilege)
        INTO backend_after
        FROM (
            SELECT 0 AS scope, 0 AS position, p.privilege,
                   has_table_privilege('service_role', table_id, p.privilege) AS allowed
            FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE']) AS p(privilege)
            UNION ALL
            SELECT 1, a.attnum, p.privilege,
                   has_column_privilege('service_role', table_id, a.attnum, p.privilege)
            FROM pg_attribute AS a
            CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE']) AS p(privilege)
            WHERE a.attrelid = table_id AND a.attnum > 0 AND NOT a.attisdropped
        ) AS permissions;

        IF backend_after IS DISTINCT FROM backend_before THEN
            RAISE EXCEPTION 'Existing service_role data access changed on public.%', table_name;
        END IF;
    END LOOP;
END
$migration$;

COMMIT;
