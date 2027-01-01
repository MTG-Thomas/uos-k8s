# Recovering the split UniFi console

## What we have

On 2026-12-18 the Talos lab ran UOS Server 6.0.24, Network 10.6.109 and
`uos-direct` 0.4.3, release `split` revision 7. Longhorn 1.12.2 reported
six healthy volumes with two replicas each. It reported no last backup
on any of the six, no recurring jobs and an unavailable default backup
target. No local exports were found in the checked Core and Network backup
directories. A configured cloud schedule does not prove a successful upload.
The owner can check [account backup history](https://account.ui.com/backups).
We have no measured recovery time or verified restore point yet.

Run `python -B tools/backup_status.py` with the existing Talos kubeconfig and
PyYAML. It pins the cluster UID, checks the exact six claim associations
and reports Longhorn health, target availability and last backup time.
It exits nonzero on missing evidence or a read error. Even a successful
run needs a freshness check, a matching set of six and a restore drill.
This reads metadata only and cannot see account backups.

## What to keep

| Layer | Capture | What it recovers |
| --- | --- | --- |
| UniFi | Download a System Config export from Control Plane → Backups if offered. Also retain a Network export (`.unf`) if available. Check the owner account for actual completed cloud backups. | Portable configuration. A Network export alone does not recover console identity or other apps. |
| Platform | Record the exact chart, image digest, values, Git revisions, internal DNS, network policies, storage class, versioned secret references and restore order. Keep the private mirror retrievable. | Rebuild the environment, including trust between pods, registry pulls, Access and connector provisioning. |
| State | Capture all six claims in one coordinated window. Send the snapshot set to a separate encrypted off-cluster target. | Full software state at that checkpoint, including identity and data that application exports can omit. |

Keep export files, private keys, backup credentials and any recovery secrets
out of Git and support logs. Require a recoverable copy of the actual
peer trust material in the approved secret store or a tested reissue process.
Recover external pull and tunnel credentials from their issuing systems.
Test that an independent recovery identity can read the retained backups.

## Checkpoint and restore on 2026-12-20

[`tools/checkpoint.py`](../tools/checkpoint.py) automates the offline
checkpoint below and the isolated restore. It needs the Talos kubeconfig,
Helm and PyYAML.

```powershell
python -B tools/checkpoint.py checkpoint --out C:\Users\<you>\.uos-checkpoints\<UTC id>
python -B tools/checkpoint.py restore --namespace uos-restore --archive <that folder>
python -B tools/checkpoint.py discard --namespace uos-restore
python -B tools/checkpoint.py upload --archive <that folder>
python -B tools/checkpoint.py download --name <UTC id> --out C:\Users\<you>\.uos-checkpoints\<new folder>
```

- **Checkpoint.** The tool records each role's identity first. It stops
  Network, Core and Identity, the tunnel, RabbitMQ and finally the databases
  (including `netdb` on Network 11). Next it streams each claim out of a
  read-only helper pod as a numeric-owner POSIX tar. Even if shutdown or
  copying fails, it tries to restore the original replica counts in reverse
  order for the roles it stopped. It leaves previously stopped roles alone.
  If a restart fails or a role changes, the tool finishes attempts in the
  same group and reports the roles it could not safely start next, with
  their original replica counts. Check the failed group and any unconfirmed
  stops before starting those roles. During restart the tool defers Ctrl-C
  until recovery finishes or a failed dependency blocks further groups.
  Repeated interrupts during recovery are delivered once. A failed restart
  invalidates the checkpoint. The tool writes the manifest only after restart and
  matching identities and counts.
  Each tar is recorded by size, SHA-256 and a digest of every entry's
  name, type, mode, owner, file time, link, content and extended
  attributes. SELinux labels and directory times are left out because
  the node assigns them.
- **Restore.** The tool creates a new namespace with the source labels,
  a plain default-deny policy and copies of `uos-auth` and `uos-pull`. It
  writes each archive into a new claim and re-reads it against the
  manifest. Then it installs the chart with the source values, minus the
  Site Manager broker pins. The restored console must match the
  checkpoint's identity and its site, device and admin counts. It has no
  route to the internet, devices or the Office filter.
- **Discard.** Deletes a restored namespace and the volumes its claims
  retained. It refuses `uos-lab` and any namespace without the restore
  label.

| Measure | Result |
| --- | --- |
| Checkpoint `20261220T042422Z`, release revision 10 | 6 tars, 558 MB in all (Mongo 343 MB, PostgreSQL 96 MB) |
| Live console offline | 1,122 s. The six copies ran one after another. They now run in parallel. |
| Restore into `uos-restore` to a usable console | 364 s, identity and counts matched |
| Site Manager after the checkpoint | Broker connected, all checks true |
| Checkpoint `20261220T171238Z`, release revision 11, before the 0.4.7 upgrade | 6 tars, 583 MB in all. Offline 420 s with two copies at a time. |
| Upload to Azure | 44 s. Download and hash check of every file: 59 s. |

The first two attempts at `20261220T171238Z` failed with six copies in
parallel. Exec streams through the API server dropped. One drop exited
with status 0 and left a truncated database archive, which the tar check
rejected. Each failed attempt still restarted every role, as designed.
Since then each copy must read completely and match the pod's own byte
count, or it is copied again, and only two claims copy at once.

The archives hold database passwords, private keys and the console
identity. They are kept on the operator workstation in a folder limited to
the operator and SYSTEM.

## Online checkpoints

```powershell
python -B tools/checkpoint.py online --out C:\Users\<you>\.uos-checkpoints\<UTC id>
```

`online` copies a running console. It needs Network 11, which moved the last
live data out of MongoDB. `upload`, `download` and `restore` take the result
like any other checkpoint.

1. `pg_basebackup` copies both database clusters at the same time, inside
   their own pods, and `pg_verifybackup` checks each copy. A copy carries the
   write-ahead log it needs, so PostgreSQL recovers it to one moment.
2. Core's, Identity's, the directory's and Network's files follow, and the
   broker's cookie and certificates. Files come second so that anything a
   database row refers to is already there. A file that changes while it is
   read is read again.
3. The archives are fetched and hashed as in an offline checkpoint. The tool
   fails if any role was edited, replaced or restarted meanwhile.

The tool only reads the console and uses scratch space in each container,
which it removes. It mounts no volume and creates no pod.

Left out, and listed in the manifest: logs, temporary files, broker queues
(the restored broker starts empty), MongoDB, and the vendor PostgreSQL 14
cluster. So `network11.py rollback` and `postgres_upgrade.py --rollback` need
an offline checkpoint, and `rewind` refuses an online one.

The two clusters stop seconds apart, not at the same instant. Core and
Identity share one, and Network has the other. A change that touches both in
those seconds can be half captured. Keep an occasional offline checkpoint,
and take one before every upgrade.

| Online run on 2026-12-22 | Result |
| --- | --- |
| Capture | Databases 43 s, everything 51 s. 398 MB in six archives. No pod restarted. |
| Restore into `uos-restore` | Identity and site, device and admin counts match. Every console check passes. |
| Contents against the running console 15 minutes later | 216 tables. 209 have identical rows. The other seven are Core's device and task tables (Core lists its own pod's address as a device), Identity's key-value table and Network's heartbeats and statistics, which both consoles keep writing. Core's files are identical except its daily pressure statistics. |

The scheduled job then ran once in online mode, and its Azure copy was
restored:

| Full path on 2026-12-22 | Result |
| --- | --- |
| Capture in the job | Databases 72 s, everything 82 s. No pod restarted. |
| Download from Azure | 34 s, 415 MB, every hash matched |
| Restore into `uos-restore` to a usable console | 476 s, identity and counts matched. Every console check passes. |
| Contents against the running console 14 minutes later | 210 of 216 tables have identical rows. The other six are among the seven above. |

That console had no devices yet. Repeat the drill once it manages some.

## Off-site copies

Storage account `stexampleuosbackup` in `rg-example`
(Central US) holds the container `uos-checkpoints`. It follows the etcd
snapshot target. It was created with the Azure CLI on 2026-12-20.

- Shared-key and anonymous access are off, Entra authentication is the
  default, TLS 1.2 is the minimum and cross-tenant replication is off.
- Blob versioning is on, with 14 days of soft delete for blobs and
  containers. A lifecycle rule deletes blobs, versions and snapshots after
  90 days.
- The custom role *UniFi console checkpoint uploader* can create and read
  blobs, and nothing else. It cannot delete or overwrite them. It is
  assigned to the operator on that container only.

`upload` checks every archive against its manifest first. It sends each
file as one blob tagged with its SHA-256, the manifest last, and never
overwrites. `download` refuses a copy without a manifest. It checks each
file against its tag and the manifest before `restore` can use it. Set
`UOS_BACKUP_ACCOUNT` and `UOS_BACKUP_CONTAINER` for another target. If
the Azure CLI holds several sign-ins, set `UOS_BACKUP_SUBSCRIPTION` to one that
belongs to the account with the role. The default sign-in stays as it is.

### Scheduled copies

A Kubernetes CronJob takes a checkpoint and uploads it every day at
08:30 UTC. Monday to Saturday it runs `online` and the console stays up. On
Sunday it runs `checkpoint`, with the console offline for about nine minutes.
It uses a workload identity that can only create and read blobs. The tool comes from a pinned
commit of this repository, and each file is checked against a SHA-256 pin.
An alert fires when 26 hours pass without a verified upload.

Set `UOS_IN_CLUSTER=1` to use a pod's service account. The Job then needs
an explicit kubeconfig, since kubectl does not fall back to the mounted
token. Keep the Job pod and its API server on the same side of any WAN as
the console: every archive byte passes from the helper's kubelet through
the API server to the Job. Each helper spools its archive and the copy
fetches it in 8 MiB reads, so one dropped stream costs one read.

| Run | Placement | Result |
| --- | --- | --- |
| 2026-12-20 19:07 | Job pod across the WAN, service address | Identity copy failed after three dropped streams; 13 minutes offline |
| 2026-12-20 19:45 | Job pod and API server on the console's side | `20261220T194501Z`, 341 s offline, uploaded and downloaded with matching hashes |
| 2026-12-21 06:12 | Same, first run with Network 11 | `20261221T061234Z`, 540 s offline, seven claims including `netdb`, about 1 GB |
| 2026-12-22 22:16 | Same, first `online` run | `20261222T221656Z`, no downtime, 415 MB, then restored from Azure |

## Proposed first checkpoint

1. Start with a daily recovery target and a checkpoint before each upgrade.
   Record the checkpoint ID, UTC start, release, image digest and database
   versions. Export UniFi configuration and verify its size and checksum.
   Confirm a separate Longhorn backup target is online and has capacity,
   encryption and a retention policy. Use a protected, independent copy for
   longer retention. Plan an outage for this first consistent checkpoint.
2. Fence device input, remote changes and UI writes. Stop Network, then
   Core and Identity in a controlled window. Account for outstanding broker
   work. Do not delete workloads with PVCs or let automation restart writers.
   Optional logical copies at this point include PostgreSQL custom-format
   dumps of `unifi-core`, `ulp-go` and `ulp-go-syslog` plus protected role
   definitions, and MongoDB dumps of `ace` and `ace_stat`. PostgreSQL WAL
   archiving was off. Point-in-time recovery is unproven.
3. Stop the Mongo transport, RabbitMQ and both databases gracefully.
   Confirm clean database shutdown and no writers. Capture
   `state-split-{core,identity,network,rabbit,db,mongo}-0` while all six
   are stable. The seventh pod, `split-tunnel`, has no claim. Use the
   supported Longhorn snapshot procedure for the actual attachment state.
   Hold the fence until the six snapshots are durable. Separate online
   schedules cannot guarantee a shared application checkpoint.
4. Resume the data services and broker, transport, Core and Identity, then
   Network. Verify the configured console before lifting the fence.
   Copy **those exact snapshots** off-cluster. Record the six backup IDs
   and completion times. Mark partial sets unusable. Alert on an unavailable
   target, missing volume, failed job or checkpoint older than the objective.

## First restore drill

Restore into an isolated environment with no route to Site Manager, devices,
the public tunnel or the original databases. Preserve release and service
names in a separate cluster if necessary. Restore six new volumes from
the same checkpoint, bind the expected claims and restore trust material
before any init process can generate a second identity. Use the same image
and chart first. Bring up services in the order above. Verify database
health, app connectivity, unchanged console identity, owner and role
records, site and device counts, an authorized local login if available,
and a restart. Test the portable export separately on a clean disposable
console. Never run two connected copies of one console identity.

Measure checkpoint age and time to usable service. Record any owner-only
recovery step. Repeat monthly and before replacing either database. For
real failover, first fence the old controller, then restore access and
device routes to just one instance. Roll back by fencing the replacement
before reactivating the original. Reconcile intervening writes first.

See [UniFi backups](https://help.ui.com/hc/en-us/articles/360008976393-Backups-and-Migration-in-UniFi),
[Longhorn backup and restore](https://longhorn.io/docs/1.12.0/snapshots-and-backups/backup-and-restore/),
[PostgreSQL filesystem consistency](https://www.postgresql.org/docs/14/backup-file.html)
and [MongoDB backups](https://www.mongodb.com/docs/manual/core/backups/).

## Why these databases and what to test

**PostgreSQL 14.25.** The installed image also contains 16.16. Core declares
a dependency on PostgreSQL 14, and ULP requires 14 at least 14.19. The
bundled cluster upgrade helper targets 9.6 → 14. The running data directory
is major 14. Both [startup](../lab/db.sh) and the [shutdown hook](../lab/templates/statefulsets.yaml)
select 14. Switching just the executable would strand the data.
[Upstream support for 14 ended November 12, 2026](https://www.postgresql.org/support/versioning/).
No vendor support extension has been established.

Check each new vendor build for changed dependencies, data paths, client
versions and migration units. In a restored clone, try a new 16 data
directory with the required locales, roles and extensions. Use logical
restore or run [pg_upgrade --check](https://www.postgresql.org/docs/16/pgupgrade.html)
and migrate by copy. Keep the old data independent. Test startup, shutdown,
schema migration, login, Identity, backup and another vendor upgrade.
Preserve the original image and 14 volumes until rollback has been proved.

**PostgreSQL 16 trial on 2026-12-20.** [`experiments/databases/pg16.py`](../experiments/databases/pg16.py)
ran `pg_upgrade --copy` from 14.25 to the image's 16.16 on the restored
console and kept the old cluster as `main14`. Chart 0.4.7 picks its
binaries from `PG_VERSION`. Core started. Identity did not. ULP 6.0.24
failed its schema sync with `trailing junk after parameter at or near
"$1AND"`. PostgreSQL 15 and later reject a parameter that runs straight
into a keyword, and that query in the vendor binary does exactly that. The tool's
`--rollback` restored `main14`. The console then matched the checkpoint's
identity exactly, including the PostgreSQL system identifier. Moving to
16 needed that query fixed. The query is xorm's PostgreSQL column lookup, run
by ULP's schema sync on every start once its tables exist. ULP vendors
xorm v1.0.3, which appends `AND s.table_schema = $2` without a leading
space. Upstream fixed it in v1.0.5. See
[the reproduction](../experiments/identity-pg/README.md). Chart 0.6.0
moves the space in the container's copy of the binary; see
[PostgreSQL 19](#postgresql-19-for-core-and-identity).

**MongoDB 3.6.23.** The live configuration and [Network launcher](../lab/network/network.sh)
already set `db.mongo.local=false`. Network connects to loopback port
27117 for `ace` and `ace_stat`. Its authenticated transport reaches a
separate Mongo pod and volume. The launcher validates those addresses on
every boot. Changing them only in the console risks a failed restart.
The vendor package dependency on a local server in the 3.6 to below 5
range does not establish a remote server compatibility matrix.

[MongoDB 3.6 reached end of life in 2021](https://www.mongodb.com/legal/support-policy/lifecycles).
Prioritize an independently maintained backend in a clone.
[Network 9.0.118 release notes](https://community.ui.com/releases/UniFi-Network-Application-9-0-118/72fa9862-3c4f-4e9b-a028-4fc7a0b2ba28)
identify 8.0 as a candidate for standalone Network. Compatibility with
this exact UOS build still needs proof. Start with a fresh engine and
application-level restore. Never attach a 3.6 data directory to 8.0.
[In-place upgrades require successive major versions](https://www.mongodb.com/docs/manual/release-notes/8.0-upgrade-standalone/).
Check indexes, statistics, historical data, auth, TLS, backup and restart.
For a replica set, test driver discovery of every advertised member and
primary failover. A single loopback proxy cannot provide that by itself.
Separate the version change from any high-availability redesign.

## PostgreSQL 19 for Core and Identity

Chart 0.6.0's `database.image` runs Core and Identity's three databases
on upstream `postgres:19-trixie`
(`sha256:f8f9045d…a80c6`, 19.0-2.pgdg13+1) instead of the vendor's 14.25.
Identity starts through [`lab/postgres/identity.sh`](../lab/postgres/identity.sh),
which moves one space in ULP's xorm query and checks the binary's hash
before and after. [`tools/postgres_upgrade.py`](../tools/postgres_upgrade.py)
moves a console:

1. Requires the release on this chart version, db on the vendor image, and
   free space for three times the databases.
2. Records the console identity and counts, then stops Network, Core and
   Identity.
3. In the vendor pod, moves any earlier attempt into `/pg/retired-<time>`,
   runs `pg_dump -Fc` (16.16 client) for each database into `/pg/migrate`
   and writes [every table's row count](../lab/postgres/counts.sql).
4. Sets `database.image` with `helm upgrade --reuse-values`. On its first
   start, [`lab/postgres/db.sh`](../lab/postgres/db.sh) creates
   `/pg/19` with the same roles, passwords and `pg_hba` rules, restores
   the dumps as each database's owner and compares the counts. It writes
   `/pg/19.initialized` and serves clients only if all of them match.
5. Starts the roles and compares Core, Network and broker identity and the
   site, device and admin counts. The PostgreSQL system identifier
   changes. Restarts Identity once more and compares again.

`/pg/main` is never written after the dump. `--rollback` marks
`/pg/rollback` and sets the vendor image again, which serves `/pg/main`
as it was at the dump. Changes made on 19 stay in `/pg/19` until the next
upgrade retires them. Each `db.sh` refuses the cluster the other one
superseded: a hand-made `helm upgrade` that drops `database.image` stops
db with `/pg/19 holds the live data` instead of serving stale data.

**Rehearsal on 2026-12-21.** Restored checkpoint `20261220T171238Z` into
`uos-restore` with chart 0.6.0 in 376 s, identity and counts matching.

| Step | Result |
| --- | --- |
| Upgrade | 218 s. 80 tables restored with equal counts; identity and counts equal; Identity on the patched binary with no errors |
| `helm upgrade` dropping `database.image` | db stopped with the guard message. Setting it again returned to 19. Identity exits 2 while its database is down and recovered once restarted |
| `--rollback` | 14.25 on `/pg/main`, identity and counts equal |
| Upgrade again | 253 s. The previous `/pg/19`, dumps and rollback mark moved to `/pg/retired-20261221T011516Z` |
| `checkpoint.py checkpoint` | 488 s offline, identity including the new system identifier equal. db archive 277 MB, as it holds both clusters |

A local Docker run first showed that the upstream image's `postgres` is
uid 999, not the vendor's 100, so `db.sh` takes ownership of the dumps
before restoring.

**Live on 2026-12-21.** Checkpoint `20261221T013643Z` (568 s offline) was
uploaded first. Chart 0.6.0 with the usual values restarted only db
(revision 13). `postgres_upgrade.py` then took 188 s: 80 tables restored
with equal counts, identity and counts unchanged, and Identity started
twice on the patched binary. Revision 14 runs 19.0. `talos_check.py
--configured` passed with db on the reviewed digest. The Infra site
values carry `database.image`, and the scheduled checkpoint is pinned to
a tool version that takes its helper image from Core. Its first run,
`20261221T020759Z`, was 274 s offline and uploaded a 186 MB db archive,
which holds both clusters. `/pg/main` (14.25) stays on the db claim for
`--rollback`.

## Network 11

Chart 0.7.0's `network11.enabled` moves Network from 10.6.109 on MongoDB
3.6 to 11.1.61 on its own PostgreSQL 19 pod, `netdb`
([experiment](../experiments/network11/README.md)).
[`tools/network11.py`](../tools/network11.py) moves a console:

1. `prepare` adds a 64-hex `network` key to `uos-auth`, generated and sent
   on stdin, and copies the two hash-pinned packages onto the Network claim.
2. Take a checkpoint. `upgrade` requires one of the same namespace from the
   last six hours whose identity and counts still match, the release on this
   chart version, and Network 10.
3. `upgrade` turns the mode on with `helm upgrade --reuse-values`. Network
   installs the packages, copies MongoDB into PostgreSQL once and stamps
   `db_migrator/version`. The tool requires Core, Network, broker and
   PostgreSQL fingerprints to be unchanged and Network 11 to serve.

The migration is one-way. `rollback` writes the checkpoint back over every
claim, moves Network 11's cluster into `retired-<time>` on its claim and
turns the mode off. Every change after the checkpoint is lost. Network
10's launcher refuses migrated data, so dropping the mode by hand stops
Network instead of serving the stale MongoDB copy.

The [second rehearsal](../experiments/network11/README.md#second-rehearsal-with-a-way-back)
covered the upgrade, a checkpoint and restore with `netdb`, the rollback
and a second upgrade.

**Live on 2026-12-21.** The chart went to 0.7.0 with the mode off (revision
15, only Network restarted). `prepare` ran, then checkpoint
`20261221T055259Z` (549 s offline) was uploaded as the way back.
`upgrade` took 240 s: 98 of 98 migration steps, 188 entities, all four
fingerprints unchanged (revision 16). The data compared as in the
rehearsal: 2 sites, 40 settings, API key and privileges equal; 6 admin
rows merged into 2 and 12 privileges into 4; alerts and history not
carried. `talos_check.py --configured` passed with 8 pods and 7 claims,
and `site_manager_check.py` passed. Infra pins the scheduled checkpoint to
a tool that copies `netdb`; its first run, `20261221T061234Z`, was 540 s
offline.

### Later Network 11 builds

Pin a build in `lab/network11/network.sh`, `tools/network11.py` and
`talos_check.NETWORK11` together. Read the new package's `Depends` line first:
it names an exact `unifi-matter-controller` version. Then, on a restored copy
and afterwards live:

1. `network11.py prepare` copies the new packages beside the old ones while
   the console runs.
2. Take an online checkpoint.
3. Move the release to the new chart. Only Network restarts. It installs the
   packages, dumps its database, migrates it and deletes the dump.

If Network stops before the migration, revert the release and **delete the
Network pod**. Kubernetes does not replace an unready StatefulSet pod by
itself.

After a completed migration the older build refuses to start ("Downgrade is
not supported"). For 11.1.65 to 11.1.61 only, whose schema differs in one
widened column, this way back worked on the copy and lost no data: revert the
release, then set `migrated_version` in `db_migrator.schema_info` and
`/data/unifi/data/db_migrator/version` (no newline) to `11.1.61`. Compare the
schemas first for any other pair, or restore a checkpoint.

**11.1.61 to 11.1.65, rehearsed on 2026-12-23** from `20261223T195814Z`:

| Step | Result |
| --- | --- |
| First try, packages only | Stopped before migrating. 11.1.65 dumps the database first, and the vendor image's `pg_dump` 16 refuses PostgreSQL 19. Nothing had changed. After two tries it also asks Core to roll the app back, which Core answered with 404. |
| Revert | 11.1.61 served again with the same schema and settings, once the pod was deleted |
| With the database's own client tools (chart 0.9.1) | Migrated and served. Two new steps ran: `dynamic_dns.server` widened from 255 to 1024 characters, and stale device commands deleted. Settings, sites, admins and every other configuration table kept their row counts, apart from the log of offline periods. `talos_check.py --configured` passed. |
| Back to 11.1.61 after that | Refused, then served with the same data once the recorded version was reset |

**Applied to the console the same day.** Online checkpoint `20261223T223838Z`,
then chart 0.9.1 through Flux at 22:52 UTC. Network was away for under two
minutes, and no other pod restarted. The same two steps ran, the schema differs
only in the widened column, and `talos_check.py --configured` passed.
