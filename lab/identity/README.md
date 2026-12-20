# ULP identity service

The 6.0.24 server image contains `ulp-go` 1.14.10+28. Its systemd unit
depends on a local PostgreSQL service. The application can use a different
PostgreSQL server, provided both databases are ready before it starts.

## Startup path

1. Supply `APP_VERSION=6.0.24`, `PGHOST=db` and a fresh, private password
   file at `/auth/password`. Optional overrides are `PGPORT` (5432),
   `PGUSER` (ulp-go) and `PGPASSWORD_FILE`. Use hex or unpadded base64url.
2. Create `ulp-go` and `ulp-go-syslog`, both owned by the login role.
   Use a UTF-8 cluster with ICU and allow SCRAM for both databases. The
   image's default SQL_ASCII initialization failed during migration when
   ULP requested the `en-x-icu` collation. An inaccessible syslog database
   also stopped startup, even after the main tables existed.
3. Run `bash /lab/start.sh` with this directory mounted read-only at
   `/lab`. It writes the model and version files required by the first
   migration. It runs the vendor's `ulp init_dirs` to prepare ownership
   without invoking the local PostgreSQL setup in `ulp init`. It refuses
   to proceed while a restore marker exists. Restore is outside this lab.
4. The script writes the database override to `/etc/ulp-go/config.props`
   with owner `root:ulp-go` and mode `0640`. The file holds a plaintext
   lab password. A tmpfs at `/etc/ulp-go` worked in the isolated test.
   Keep the file ephemeral and exclude it from images and logs.
   The script then replaces itself with `ulp-go-app` as UID 999. The
   packaged binary reads its original properties plus the local override.

## What the probe proves

`bash /lab/ready.sh` checks the vendor's started marker, the JSON-RPC
socket and an HTTP 200 from the local manifest endpoint. On a clean
PostgreSQL 14.25 instance ULP created 49 main and six syslog tables.
The same probe passed after replacing the ULP container and reusing
its data, runtime directory and PostgreSQL databases.
These checks can pass even when ULP logs failed callbacks to Core.
They do not exercise login, restore, directory sync or cloud enrollment.
Application logs are under `/data/ulp-go/log`.

The vendor binds HTTP to `127.0.0.1:9080` and calls Core at
`127.0.0.1:11081`. In the grouped layout use a common network namespace for these two processes
and share `/run/ulp-go` only with trusted peers. ULP creates
`jsonrpc.sock` with mode `0777`. It also listens on `*:9443`, so keep the
lab isolated and leave ports unpublished. Preserve ULP's own `/data`
alongside its databases. A separate Pod for PostgreSQL fits this design.
The [split layout](../../docs/split.md) uses separate pods and mutually
authenticated bridges for loopback and the socket. Network also needs a
direct path to ULP on 9080.

For each vendor update, compare `/lib/systemd/system/ulp-go.service`,
`/usr/lib/ulp-go/{build.json,config.props,scripts/envs.sh}` and
`/usr/lib/ulp-go/scripts/service/{pre-start,start}.sh`. Recheck a fresh
migration and a restart with the same state before carrying this launcher
forward.
