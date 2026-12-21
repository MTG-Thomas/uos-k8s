# Why Identity fails on PostgreSQL 15 and later

**Local Docker reproduction, 2026-12-21.**

ULP 6.0.24 (`unifi-ulp-be v1.14.11-0.20261103111531-acbf378f3b0e`) stops on
PostgreSQL 15 and later with `trailing junk after parameter at or near
"$1AND"`. The cause is a missing space in the ORM it vendors, not in ULP's
own SQL.

## Reproduce

[compose.yaml](compose.yaml) overrides the lab database with
[db.sh](db.sh): a fresh PostgreSQL 16.16 cluster from the vendor image that
logs each rejected statement with its text.

```sh
export UOS_IMAGE=uosserver@sha256:<pinned manifest> COMPOSE_DISABLE_ENV_FILE=1
docker compose -p uos-ulp-pg16 -f lab/compose.yaml -f experiments/identity-pg/compose.yaml up -d db core identity
docker compose -p uos-ulp-pg16 -f lab/compose.yaml -f experiments/identity-pg/compose.yaml restart identity
```

The first start succeeds and creates the tables. The second start fails,
because the schema sync now inspects tables that exist.

## What fails

Identity's log, `db/DatabaseService`:

```text
Prepare -> prepareMainEngine -> applyMainMigrations
sync schema_migrations failed pq: trailing junk after parameter at or near "$1AND"
```

PostgreSQL's log:

```sql
SELECT column_name, column_default, is_nullable, data_type, ...
FROM pg_attribute f JOIN pg_class c ON c.oid = f.attrelid ...
WHERE n.nspname= s.table_schema AND c.relkind = 'r'::char
  AND c.relname = $1AND s.table_schema = $2 AND f.attnum > 0 ORDER BY f.attnum;
```

This is the column lookup of xorm's PostgreSQL dialect (`GetColumns`). The
binary embeds `xorm.io/xorm v1.0.3-godror`. Its source formats
`c.relname = $1%s` with:

```go
s = fmt.Sprintf(s, "AND s.table_schema = $2")
```

Both strings are present in `/usr/sbin/ulp-go-app`. PostgreSQL 14 reads
`$1AND` as a parameter and a keyword. From 15 on, the lexer rejects a
parameter that runs straight into letters.

## Upstream

Checked with the public Go module proxy:

| xorm | Appended text |
| --- | --- |
| v1.0.3, v1.0.4 | `"AND s.table_schema = $2"` |
| v1.0.5 and every later release to v1.4.3 | `" AND s.table_schema = $2"` |

The fix is upstream since v1.0.5. Ubiquiti's fork predates it. A ULP build
on any later xorm should run on PostgreSQL 15 to 19. Nothing outside the
image can change the query; the server has no setting to accept it.
