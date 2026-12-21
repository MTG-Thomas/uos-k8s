-- Exact row count of every table in the current database, one per line.
-- tools/postgres_upgrade.py records it on the source cluster before dumping;
-- db.sh compares the restored cluster against it before serving clients.
SELECT current_database() || ' ' || table_schema || '.' || table_name || ' ' ||
       (xpath('/row/c/text()', query_to_xml(
           format('SELECT count(*) AS c FROM %I.%I', table_schema, table_name),
           false, true, '')))[1]::text
FROM information_schema.tables
WHERE table_type = 'BASE TABLE'
  AND table_schema NOT IN ('pg_catalog', 'information_schema')
ORDER BY table_schema, table_name;
