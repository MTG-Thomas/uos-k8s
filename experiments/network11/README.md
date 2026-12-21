# Network 11 on UniFi OS Server 6.0.24

**Docker experiment and rehearsals on restored copies of the console,
2026-12-20 and 2026-12-21. [`tools/network11.py`](../../tools/network11.py)
moves a console and rolls it back.**

UniFi OS Server 6.0.24 bundles Network 10.6.109. Ubiquiti already publishes
Network 11 for this platform. The public update API lists product `unifi`
for platform `uos-deb13-amd64`, release channel, with builds 11.0.97 to
11.1.61. All of them show rollout probability 0, so no console is offered
them yet. No gateway firmware is needed.

```text
https://fw-update.ubnt.com/api/firmware?filter=eq~~product~~unifi&filter=eq~~platform~~uos-deb13-amd64&filter=eq~~channel~~release
```

| Package | Version | SHA-256 |
| --- | --- | --- |
| `unifi` | 11.1.61-38169-1, `Architecture: all` | `3f83b641…33ba1c2` |
| `unifi-matter-controller` | 1.0.3, amd64 | `e13e0ec7…b19186` |

## What the package needs

- `unifi-core (>= 6.0.91)`. The 6.0.24 image has 6.0.132.
- `unifi-matter-controller (= 1.0.3)`, a new package. Network starts without
  it running.
- `mongodb-server (>= 3.6, < 5.0)`. Network 11 reads the legacy MongoDB once
  to migrate it, then stops using it.
- The vendor unit adds `-Dunifi.active.db.mode=postgresql` and wants
  `postgresql@14-apps`, a trust-auth cluster on port 5434. Its helper creates
  `unifi_network_admin` with `CREATEDB` through the local socket.
- Java also accepts `UNIFI_POSTGRESQL_HOST`, `_PORT`, `_DB_NAME`,
  `_ADMIN_USER` and `_ADMIN_PASSWORD`. The embedded migrator runs in its own
  Spring context and reads only the environment, not `-D` values. With `-D`
  alone it dialled `localhost:5434` and halted startup.

## How it was run

1. [Dockerfile](Dockerfile) installs both packages on the pinned 6.0.24 image
   with services denied and the journald dpkg hooks set aside. The image is
   local only. Never push it or commit the packages.
2. The standard [Compose lab](../../lab/compose.yaml) started with Network
   10.6.109 and a fresh console.
3. A SCRAM role `unifi_network_admin` with `CREATEDB` was added to the lab
   PostgreSQL 14.25, with a 64-hex password in a separate volume.
4. Only the Network container was replaced, using
   [compose.yaml](compose.yaml) and [network11.sh](network11.sh) on the same
   volumes. [systemctl.sh](systemctl.sh) records Java's service requests.

## Results

| Check | Result |
| --- | --- |
| Migration from 10.6.109 | Phase 0 brought the Mongo data to 11.1.61 and moved it to the zone-based firewall. Phase 1 ran 98 of 98 steps, 56 records, in 33 s. Version file stamped 11.1.61. |
| Readiness | The lab probe passed 90 s after start: `server_version` 11.1.61, database connected, Core proxy answering, same Network UUID. |
| Data | One database, `unifi-network`, owned by `unifi_network_admin` (not superuser). Schemas `config` (89 tables), `logs`, `audit`, `stats`, `db_migrator`. 2 sites; 31 settings became 32. |
| Without MongoDB | MongoDB and its relay stopped, container replaced: migrator skipped, healthy in 53 s, no Mongo connection. |
| Service requests | `start unifi-mongodb` once, then `stop` for `unifi-mongodb`, `mongodb` and `mongod`. The shim refused the stops with no effect on startup. |
| Logs | Password absent from the Network volume. Alarm Manager (port 11010) errors appear on 10.6 as well in this lab. No Matter messages. |

## Rehearsal on a restored copy

Chart 0.5.0 adds opt-in `network11.enabled` for the split layout. Off, it
renders byte-for-byte what 0.4.7 rendered with the live values. On, it:

- runs [lab/network11/network.sh](../../lab/network11/network.sh) in the
  Network pod. Like the console's own app updater, it installs the two
  hash-pinned packages from `/data/unifi-packages` on the Network claim into
  the running vendor image, then starts Java. The image stays the pinned
  vendor digest, so nothing new is published.
- adds a `netdb` pod on the upstream PostgreSQL image by digest, with
  [netdb.sh](../../lab/network11/netdb.sh). It pre-creates `unifi-network`
  owned by `unifi_network_admin`, without `CREATEDB`, and allows SCRAM logins
  only to `postgres` and `unifi-network`. Only Network can reach it.
- reads the password from a new 64-hex `network` key in the credentials
  Secret, as a file. It reaches Java only through its environment.

[`tools/network11.py`](../../tools/network11.py) (first `rehearse.py` here)
drives it: `baseline`, `prepare`, `upgrade`, `compare` and `rollback`.

Run on 2026-12-20 from checkpoint `20261220T194501Z`:

| Step | Result |
| --- | --- |
| Restore with chart 0.5.0, mode off | 379 s, identity and counts matched the checkpoint |
| Upgrade to Network 11.1.61 on PostgreSQL 19.0 | Ready in 348 s, including the package install. Migration 98 of 98 steps, 181 records, about 50 s. |
| Identity | Core, Network, broker and PostgreSQL fingerprints unchanged. Core still proxies Network (401 to an anonymous probe on a configured console). |
| Configuration | Sites 2, settings 40, API key and privileges, RADIUS profiles 2, schedules 3, user group, network and WLAN all present. 6 firewall zones created. |
| Admins | 6 admin rows merged into 2, one per user ID, matching the 2 ULP users. Privileges 12 became 4: 2 admins × 2 sites. |
| Dropped | Every skipped record referenced one of two deleted test sites: 2 AP groups, 2 predefined firewall rules, 2 SSL inspection certificates, 1 setting, 1 config record, 19 name history, 5 time-machine snapshots, 69 admin activity and 74 system log entries. |
| Not carried | Alerts (98), alert settings (1), infrastructure changes (10). No tables for WLAN groups or DPI groups, both retired concepts. Statistics reset as Ubiquiti documents. |
| Network pod replaced | Ready in 171 s, packages reinstalled, migrator skipped |
| Database pod replaced | Ready in 21 s. Network reconnected without a restart. |
| MongoDB and relay stopped | Network replaced and ready in 163 s with no MongoDB connection |
| Errors since the upgrade | Alarm Manager unreachable (also on live 10.6), no internet in the clone, Matter controller not running. No database errors. |

## Second rehearsal, with a way back

Chart 0.7.0 makes the move repeatable and reversible:

- `tools/checkpoint.py` stops `netdb` with the other databases, copies its
  claim as a seventh archive and restores it. Counts then come from
  Network 11's tables, since MongoDB keeps the pre-migration copy.
- `network11.py upgrade` requires a checkpoint of the same namespace from
  the last six hours that still matches the console's identity and counts.
- `network11.py rollback` writes that checkpoint back over every claim,
  moves Network 11's cluster into `retired-<time>` on its own claim and
  turns the mode off. Everything after the checkpoint is lost.
- Network 10's launcher refuses to start once `db_migrator/version`
  exists, so dropping the mode without a rollback cannot serve the stale
  MongoDB copy. Network 11's launcher refuses an image that already
  bundles a newer Network.

Run on 2026-12-21 from the scheduled checkpoint `20261221T020759Z`, taken
after Core and Identity moved to PostgreSQL 19:

| Step | Result |
| --- | --- |
| Restore with chart 0.7.0, mode off | 341 s, identity and counts matched |
| `prepare`, then a checkpoint of the copy | Password added, packages on the claim match their pins. 690 s offline from a workstation. |
| `upgrade` | 289 s. Migration 98 of 98 steps, 186 entities. Core, Network, broker and PostgreSQL fingerprints unchanged. |
| `compare` | Same merges and drops as the first rehearsal: admins 6 to 2, privileges 12 to 4, settings 40, sites 2, API key and privileges equal |
| `talos_check.py --configured --namespace uos-restore` | 8 pods, 7 replicated claims, Network 11.1.61 with 89 configuration tables |
| Checkpoint with Network 11 | 877 s offline from a workstation. netdb archive 79 MB, 1.0 GB in all |
| Restore of that checkpoint into a second namespace | 605 s, identity and counts matched |
| `rollback` | 533 s. Network 10.6.109, identity and counts equal to the checkpoint before the upgrade |
| `upgrade` again | 139 s on a fresh Network 11 cluster, check passed |

The first rollback attempt stopped with `Rewound db differs`, and the
console stayed down until it was fixed. Emptying a claim keeps its root,
which carries the setgid bit from the pods' `fsGroup`. Directories that tar
extracts underneath inherit it, and GNU tar does not clear an inherited
bit. GNU `chmod 0755` keeps it too, so the rewind now runs `chmod g-s` on
the root before extracting. A restore into a new claim never saw this.

**Live on 2026-12-21.** The same steps on `uos-lab` after checkpoint
`20261221T055259Z`: 240 s, 98 of 98 steps, 188 entities, identity
unchanged, the same merges and drops. See
[the record](../../docs/recovery.md#network-11).

## How far PostgreSQL can go

| Database | Highest working | Evidence |
| --- | --- | --- |
| Network 11 (`unifi-network`) | 19.0, the current major | The rehearsal above |
| Core (`unifi-core`) | 19.0 | Copied with `pg_dump` into the same 19 server, Core pointed at it in the clone. Ready in 35 s, setup state intact, Identity and Network ready, no database errors in Core's log. |
| Identity (`ulp-go`, `ulp-go-syslog`) | 14.25 | ULP 6.0.24 sends a parameter that runs into a keyword. 14 accepts `PREPARE p(int) AS SELECT 1 WHERE 1 = $1AND true`; 19 rejects it with `trailing junk after parameter`, as 15 and 16 did. No newer ULP is published for this platform. |

The Core test used manual changes in the clone only: an extra policy pair and
`PGHOST` on Core. The chart does not yet support a separate Core database.

## Not shown yet

- Devices and adoption: the console has none adopted yet. Rehearse again
  after the first sacrificial device.
- The authenticated UI, Network backups, Site Manager and the Alarm Manager.
- Retiring the MongoDB and relay pods. Network 11 no longer reads them,
  but the chart still runs them.
- Ubiquiti offers these builds to no console yet. A UniFi OS Server release
  that bundles Network 11 would replace the in-place install.
- PostgreSQL traffic in the cluster is not encrypted, as for Core today.
