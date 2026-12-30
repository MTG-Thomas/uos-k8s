# Following Network to its database

These launchers also run in the [seven-pod lab](../../docs/split.md). There the separate tunnel, RabbitMQ, Identity and Core pods receive Network's loopback traffic through per-role TLS bridges. Network requires both Core and Identity for readiness.

UniFi OS Server 6.0.24 contains Network 10.6.109-36013-1, Java 25 and MongoDB 3.6.23. The application needs several things before it can serve an API.

1. [network.sh](network.sh) loads the vendor defaults, retains the UniFi OS Spring profile and waits for local Core, RabbitMQ and the Mongo connection. Without Core, Java failed on `GET http://127.0.0.1:11081/api/system`. Network rejected a version 4 hardware UUID. Fresh seeds now generate a real version 5 UUID from a random name. Never regenerate an existing console's identity to make a test pass.
2. The launcher writes only the loopback Mongo URIs on fresh state. These use the [standard external database properties](https://github.com/linuxserver/docker-unifi-network-application/blob/master/root/defaults/system.properties). On replacement it checks the retained values before starting Java. Preserve the properties and the separate database files together.
3. Despite the external database settings, a migration component still called `systemctl start mongod`. Changing PATH had no effect. In the Network container alone the launcher installs [check-mongo.sh](check-mongo.sh) at `/usr/bin/systemctl`. Only that exact start request can succeed, and only after a database ping. All other actions fail. Database repair, backup, migration and package control through this interface remain unqualified.
4. [tunnel.sh](tunnel.sh) runs the image's socat as `unifi` and binds only `127.0.0.1:27117`. It requires a server certificate for `uos-mongo`. [database.sh](database.sh) starts MongoDB in its own network namespace with mandatory TLS and a dedicated client CA. The CA is used for this pair alone. This is certificate-based transport isolation. Anyone who can reach the local relay or use a valid certificate has full database access. Keep other workloads out of the pod and keep Mongo private.
5. [rabbit.sh](rabbit.sh) runs the vendor certificate wrapper, preserves broker state and keys, and publishes only the public trust root to Network. Network uses loopback AMQP. The qualification test checks for a live broker connection. It does not verify application message delivery, alert handling or remote clients.

## Evidence that changed the design

With no database relay, changing the URI to an unused port caused a Mongo timeout. An authenticated remote database in the private bridge then received connections and created 91 collections in `ace`. Network wrote the disposable credential into its server log and tried administrative status calls outside the database role. That run and its credentials were discarded. Keep usernames and passwords out of connection strings.

Network can return HTTP 200 during startup while Java is still initializing.
[ready.sh](ready.sh) requires success, a nonempty UUID, a running server,
database connectivity and the UOS integration on port 8081. Split Network
also needs the Identity manifest. The expected proxy response changes
when the owner claims the console.

| Core state | Required response from the anonymous HTTPS probe |
| --- | --- |
| `notSetup` or `ready` | HTTP 200, JSON with status `ok` and a nonempty UUID |
| `setup` or `updateAvailable` | HTTP 401 with the Core unauthorized error on every check, plus internal Core `isSetup=true` on initial confirmation |
| `settingUp`, unknown or error | Remain unready |

Core's [internal feature refresh](../../docs/talos.md#core-readiness-stalls-on-2026-12-19-utc)
calls Network back. Network checks the internal setup flag before first
readiness on an enrolled console and keeps an empty confirmation directory
in its private `/run`. A replacement starts clean. An enrolled console reports
`updateAvailable` in place of `setup` while an update is offered. Leaving both
states, reporting an error or returning a contradictory setup flag clears the
confirmation.
Every probe still verifies current public Core state, authorization response,
Identity, Network and its database. The configured operator check always
reads the private flag directly.

The check uses no operator credentials. Verify the authenticated Network
UI separately. Run `bash tests/network-ready.sh` from the project root
with Bash and jq to test both phases with local fixtures.
