# Inside UniFi OS Server 6.0.24

The important boundary is between **the host programs** and **the appliance**. Ubiquiti already packages the appliance as a container. Most of the work in a Kubernetes port is reconstructing what the host supplies, preserving state and deciding which host functions can be left out.

## Follow the bytes

The exact [release record](https://fw-update.ui.com/api/firmware/91d714b5-5a59-4cbc-b2c6-8000e1252014) matches the supplied 757,100,887-byte Linux x64 installer. The SHA-256 is `521b5ba4c627ad8a67e847a7bc935927db98892c2f93188a8f88f803df1cbcd4`. [Ubiquiti's self-hosting guide](https://help.ui.com/hc/en-us/articles/34210126298775-Self-Hosting-UniFi) names this exact download and explains why a container alone lacks host functions.

1. The executable starts with an ELF header and ends with a ZIP directory. An archive reader can read all 12 members without running the installer.
2. Host-side files include `uosserver`, `uosserver-service`, `discovery`, `pasta`, `updater-service`, `purge` and the Trixie update assets. The two JSON maps describe part of the port and storage contract. Strings in the host launcher also identify four base mounts, the product variables, and a localhost HTTP health check. This is static evidence of intent. The native host services have not run here.
3. `image.tar` is a 745,926,656-byte OCI layout with a Docker-compatible manifest and two gzip layers. Follow `index.json` → manifest → config and layer descriptors. The [lock](../charts/uos/release.json) records all these digests. The **manifest** digest is what a node pulls. The installer, tar and image config hashes identify different bytes.
4. The image starts `/root/uos-entrypoint.sh`. It expects identity and product metadata, writes platform/version files, handles a pre-6 migration, and executes `/sbin/init`. systemd becomes PID 1. The chart supplies metadata and storage, then executes that same script.

## Follow a request and a boot

```mermaid
flowchart TD
    I[Host installer] -->|contains| A[OCI image]
    H[Host discovery and updater] -. omitted in lab .-> A
    A --> B[Vendor entrypoint]
    B --> S[systemd]
    S --> P[PostgreSQL 14 main and apps]
    S --> R[RabbitMQ and epmd]
    S --> M[Local mongod]
    S --> N[nginx]
    S --> U[ULP, directory and credential services]
    S --> C[UniFi Core]
    S --> J[UniFi Network]
    Web[Browser] -->|HTTPS 443| N
    N --> C
    C --> P
    U --> P
    C --> U
    Devices[Devices] -->|TCP 8080 and UDP 3478| J
    J --> M
    J --> R
    J --> C
```

Arrows below systemd show selected integrations. The exact declared service relationships are in `relations` in the lock, keyed by the originating file. `After` orders jobs when both run, `Wants` pulls in a dependency and `Requires` makes it mandatory at startup when ordered after it. The inventory shows declarations and enabled links, not every generated unit, effective setting or live connection.

| Component in this image | What ties it to the appliance |
| --- | --- |
| Core 6.0.132 and nginx 1.30.7 | Core starts under Node 24. Its pre-start hook calls local PostgreSQL tools, manages nginx configuration under `/data/unifi-core`, cleans local sockets and can restart nginx. The `cap.conf` override runs Core as root inside the container. |
| ULP 1.14.10, UCS, Directory and Identity Update | The units require PostgreSQL. ULP also requests the main cluster. Failing any of these dependencies can make login fail even when nginx accepts TLS. |
| PostgreSQL 14.25 and 16.16 packages | `/etc/default/postgresql/14-{main,apps}` selects 14, ports 5432 and 5434 and two trees under `/data/postgresql/14`. Core and ULP refer to 14-main. The upgrade helper refers to 9.6 → 14. Package presence does not establish a running 16 cluster. |
| Network 10.6.109 and MongoDB 3.6.23 (vendor build) | Java reads `/etc/default/unifi` and optionally `/var/lib/unifi/env-overrides`. The `unifi-mongodb.conf` drop-in requires and orders Network after local MongoDB. Its unit binds loopback on 27117. Helpers manage checks, repair, directory layout and shutdown. |
| UI RabbitMQ 4.3.6 | Network starts after the broker. The image sets a localhost node name, configures queue policies and generates local certificates. `50-uos-cert-init.conf` replaces the basic generator with a wrapper that handles an empty volume. |
| Packaging and discovery | Local package restore is ordered between Core and Network. `uos-agent` and `uos-discovery-client` are in the image. The matching host-side discovery, supervisor and updater are outside it. |

### Two easy mistakes

**Reading only the mount map.** It names `/var/lib/mongodb`, but the Network defaults point to `/data/unifi/data/db` and `/usr/lib/unifi/data` is a symlink to `/data/unifi/data`. The migration comment refers to an older layout. Back up the whole claim. The chart preserves the three mapped paths, the four base mounts, broker state and separate machine identity. It seeds original directory owners before subpath mounts cover them.

**Reading only the base units.** With an existing empty SSL directory the bare generator failed while loading the CA index. The actual wrapper looked for `01.pem`, initialized the volume, then reused the same valid certificate on the second run. A replacement process manager would need to reproduce that extra step. A similar override changes the effective user of Core.

## Where distribution is viable

| Proposed boundary | Verdict and test |
| --- | --- |
| Independent consoles on separate nodes | Feasible design for distinct installations with separate identities, claims and device ownership. Never point replicas at the same state or let two consoles own the same devices. |
| One movable console backed by replicated CSI storage | First target. A replacement pod can attach the same claim after fencing the old writer. Expect downtime. A StatefulSet cannot supply database replication or settle an uncertain node failure. |
| MongoDB outside the pod | The [direct lab](../lab/README.md) ran MongoDB separately with mandatory client certificates. A local TLS relay preserves Network's loopback address. The complete appliance still expects a local unit. A [community report](https://community.ui.com/questions/37ddeccb-4130-4ad6-bf23-9e971429c40b) describes another way to configure it. |
| PostgreSQL and RabbitMQ outside the pod | There is prior art. Local cluster setup, shell clients, ports, service ordering, broker policies, CA state and restore logic must all agree. Test one dependency at a time with disposable data, login and upgrade checks. The chart leaves these integrations intact. |
| Multiple active Core or Network replicas | No demonstrated leader election, duplicate device-command prevention, coordinated migrations or shared console identity. Do not scale this StatefulSet. |

## What happens without systemd?

**Core 6.0.132 talks to the systemd D-Bus API at runtime.** The [direct-launch experiment](../lab/README.md) supplies a read-only subset and runs without the daemon. Core reached first-run setup, identity answered its manifest API, and Network reported a connected database. This compatibility code needs retesting on every vendor update. The earlier failures below explain why a bare Node process exited.

Moving each service to its own pod adds another problem. [Containers in one pod](https://kubernetes.io/docs/concepts/workloads/pods/#pod-networking) can use loopback and deliberately shared volumes. A Service provides a network address. It cannot pass an open socket descriptor or reload a sibling's nginx process.

### Observations on this image

These were disposable Docker tests on the locked amd64 image. The tests used fresh state, no host mounts or published ports, and no Kubernetes cluster.

| Test | Observation | Design consequence |
| --- | --- | --- |
| Launch the bundled RabbitMQ server as its service user after the vendor certificate wrapper | `rabbitmq-diagnostics check_running` passed without systemd. Plain AMQP listened on `127.0.0.1:5672`. | An independent broker is plausible. Test the actual client, TLS, queue policies and reconnect behavior before moving traffic. |
| Run Core's pre-start hook with PostgreSQL absent | Three local socket connections failed. The hook still returned 0. | Verify database state independently before declaring initialization successful. |
| Give the hook a shared Unix socket to a separate PostgreSQL 14 container | The hook created the role and database. Core itself then tried TCP on `127.0.0.1:5432` and exited. | Configure both the bootstrap client and the long-running process. |
| Pre-provision an empty database and use Core's `postgres` settings under `/data/unifi-core/config/overrides` | Core and PostgreSQL communicated over an isolated bridge without shared storage. Core created 25 application tables. nginx returned HTTPS 200 at `/` and 502 at `/api/ping` after Core exited with status 0. | Database connectivity and a setup page can both succeed while the control plane is down. |
| Add a live local D-Bus and pass Core a listening `/run/audit-shipper.sock` descriptor with the unit's owner and mode | Core loaded systemd middleware, failed to initialize the systemd bus and failed to start the `uos-agent.service` watcher. Its logs reported an unhandled rejection with the same launch-helper error and a shutdown. The API still returned 502. | D-Bus supplies the transport. Core expects a functioning service manager behind it. A shell wrapper around `systemctl` alone cannot satisfy these calls. |

The TCP test ran the bundled Node 24 entrypoint with the service environment files, console metadata, nginx and an independently initialized PostgreSQL 14 database. Core read the endpoint from `/data/unifi-core/config/overrides/local.json`. The final run also passed the audit listener as file descriptor 3 with mode `0600` and owner `audit-shipper`. This only tested listener handoff. No log-delivery or login test ran. The test omitted ULP and other peers, and Core also logged failed connections to `127.0.0.1:9080`. Resolving systemd alone may leave other blockers.

### Remaining experiments

Compare first login, reboots and backup recovery across the two charts. Check audit delivery, broker policies, alarms and service-management actions. Before moving another application into a separate pod, inventory its Unix sockets, generated files and trusted loopback calls. A Kubernetes Service cannot reproduce those interfaces on its own.

## Prior work and reuse decisions

- [chrissnell/unifi-os-kubernetes](https://github.com/chrissnell/unifi-os-kubernetes) demonstrates a single appliance and Helm persistence. Its published recipe requires elevated privileges and a host cgroup mount. This lab instead targets delegated cgroups in a user namespace.
- [ConnorsApps/unifi-os-helm](https://github.com/ConnorsApps/unifi-os-helm) separates PostgreSQL and RabbitMQ. [Chart 0.11.1](https://github.com/ConnorsApps/unifi-os-helm/blob/main/charts/unifi-os/Chart.yaml) [pins the same 6.0.24 installer and SHA-256](https://github.com/ConnorsApps/unifi-os-helm/blob/main/uos-version.env). Its [service map](https://github.com/ConnorsApps/unifi-os-helm/blob/main/SERVICES.md) still places the application units under systemd. Its [database notes](https://github.com/ConnorsApps/unifi-os-helm/blob/main/DATABASE.md) warn about login past PostgreSQL 14. This comparison is based on source inspection only.
- [schaerfl/unifi-os-server-docker](https://github.com/schaerfl/unifi-os-server-docker) shows static image extraction, and [lemker's entrypoint](https://github.com/lemker/unifi-os-server/blob/main/uos-entrypoint.sh) illustrates persistent identity. Here the archive stays byte-for-byte intact. No community image is pulled.

## Try the inspection yourself

After the [verified export](../README.md), list the outer archive and inspect the release contract. These commands never launch the installer.

```sh
python -m zipfile -l "$INSTALLER"
tar -tf build/image.tar
tar -xOf build/image.tar index.json
python -c "import json; d=json.load(open('charts/uos/release.json')); print(json.dumps(d['relations'], indent=2))"
```

Find `unifi.service` in the output, then find the entries under `unifi.service.d`. Compare what you would have concluded about MongoDB and RabbitMQ from the first entry alone. Repeat for `postgresql-cluster@14-main`. Changes to those files are worth reviewing even when all the ports stay the same.
