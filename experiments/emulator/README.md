# Device emulation

Two emulators let us test adoption without hardware:

| Device | Emulator | Result on 2026-12-20 UTC |
| --- | --- | --- |
| U6 Lite access point | [`tools/unifi_device.py --kind ap`](../../tools/unifi_device.py) | Adopted, provisioned, ONLINE, restarted, removed |
| USW Lite 8 PoE switch | [`tools/unifi_device.py --kind switch`](../../tools/unifi_device.py) | Adopted, provisioned, ONLINE, removed |
| Gateway Lite (UXG) | [amd989/unifi-gateway](https://github.com/amd989/unifi-gateway) 0.5.2, MIT | Adopted, provisioned, ONLINE, removed, once Network could reach two vendor hosts. See [below](#gateway-adoption-needs-network-egress). |

The emulators speak the device side of the inform protocol. They don't run
radios, forward frames or apply configuration. Use them to test the
controller, the network path and adoption, not device behaviour.

## How adoption works on the wire

A device POSTs a binary frame to `http://<host>:8080/inform` about every
10 seconds. The controller answers in the same frame format.

| Bytes | Field |
| --- | --- |
| 0–3 | `TNBU` magic |
| 4–7 | Packet version (1) |
| 8–13 | Device MAC |
| 14–15 | Flags: 0x01 encrypted, 0x02 zlib, 0x04 snappy, 0x08 AES-GCM |
| 16–31 | IV |
| 32–35 | Payload version (1) |
| 36–39 | Payload length |
| 40– | Compressed JSON, encrypted with AES-128-CBC, or with AES-GCM using the 40-byte header as additional data |

1. **Unadopted.** The device encrypts with the shared default key, MD5 of
   `ubnt`, and sends `default: true`. Network answers 404 and lists the
   device under pending devices.
2. **Adopt.** An operator or API adopts the MAC into a site. On the
   next inform, Network answers 200 with `setparam`. Its `mgmt_cfg` holds a
   per-device `authkey`, `cfgversion`, `use_aes_gcm=true`, `stun_url` and
   `mgmt_url`. That reply is still encrypted with the default key.
3. **Provision.** The device switches to its own key and AES-GCM. Network
   sends `system_cfg` with a new `cfgversion`. When the device reports that
   version, Network answers `noop` with the next interval. The device is
   ONLINE.
4. **Commands** ride on inform replies. A RESTART action arrived as a
   `reboot` reply on the next inform, within one interval.
5. **Removal.** Network answers the next inform with `setdefault`. The device
   drops its key and is pending again.

In this lab `stun_url` and the inform host are both `inform.example.org`.
UniFi Network's STUN server ignores a binding request without
CHANGE-REQUEST, so the emulator always sends one with both flags clear.

## Run the AP or switch emulator

The emulator is a single file with one dependency, `cryptography`. Run it
from a host whose source address the inform path admits. For the Backup
Circuit pilot that means the MTG Office WAN. `codex-remote-01` qualifies.

```sh
python3 tools/unifi_device.py --kind ap --mac 02:4d:54:47:00:02 \
  --url http://inform.example.org:8080/inform --ip 10.254.10.3 --state ap.json
python3 tools/unifi_device.py --kind switch --mac 02:4d:54:47:00:03 \
  --url http://inform.example.org:8080/inform --ip 10.254.10.4 --state sw.json
```

- Use a locally administered MAC. The CLI refuses a universal one, so an
  emulator can't collide with real hardware. These tests used the
  `02:4d:54:47` prefix, which the scratch workflows also enforce.
- `--state` keeps adoption across restarts. It holds the device authkey,
  so it's written mode 0600. Delete it to start from factory state.
- Each line of output is one JSON event: `pending`, `adopted`, `setparam`,
  `noop`, `cmd`, `reboot`, `upgrade`, `setdefault`, `stun` or an error.
  Events list configuration keys, not their values. `system_cfg` can
  contain Wi-Fi passphrases and is never logged.
- The device follows an `inform_url` that the controller pushes, as real
  devices do. A bad advertised host shows up here as `unreachable`.

Run `python -m unittest tests.test_unifi_device` for the offline checks:
codec round trips, the full adoption sequence against a fake controller,
redaction, reset and STUN.

## Drive the controller with Bifrost

Adoption needs an authenticated API call. The [scratch workflows](unifi_lab.py)
use the Provider's existing UniFi mapping through `bifrost run`. They run
locally in standalone mode and never print credentials.

```sh
bifrost run experiments/emulator/unifi_lab.py -w lab_pending --org <provider-org-id>
bifrost run experiments/emulator/unifi_lab.py -w lab_adopt \
  -p '{"site_id":"<uuid>","mac":"02:4d:54:47:00:02"}' --org <provider-org-id>
```

| Workflow | API | Notes |
| --- | --- | --- |
| `lab_sites`, `lab_pending`, `lab_devices`, `lab_device` | Integration v1 GET | Through Cloudflare Access, like the inventory Solution |
| `lab_adopt`, `lab_restart`, `lab_remove` | Integration v1 POST/DELETE | Emulator MACs only |
| `lab_classic_sites`, `lab_classic_device`, `lab_add_site`, `lab_delete_site`, `lab_forget` | Classic `/api/s/...` | Loopback port-forward only |

The 10.6.109 integration API can't create sites. The Access application
for machine access admits only `/proxy/network/integration`. The console's
API key does work on the classic API, so the site workflows call
`https://127.0.0.1:14443` through the [operator port-forward](../../docs/talos.md#access-the-existing-release).
They only create sites described `Emulator Test…` and delete such a site
only when it has no devices. Replace this with a reviewed Solution before
anything production-facing.

## Live results on 2026-12-20 UTC

The emulators ran on `codex-remote-01`, which egresses from the Office WAN.
The test site was `Emulator Test` (`dq3yg0zx`). Times are UTC.

| Time | AP | Switch |
| --- | --- | --- |
| Before adoption | Pending as a supported U6 Lite, firmware 6.6.77 | Pending as a supported USW Lite 8 PoE, firmware 7.1.26 |
| Adopt (02:39:46 / 02:39:55) | `setparam` with authkey 7 s later | `setparam` with authkey 8 s later |
| Provision | `system_cfg` 11 s after the authkey | `system_cfg` 11 s after the authkey |
| By 02:41 | ONLINE, steady `noop` every 15–18 s | ONLINE, steady `noop` every 11–18 s |
| STUN | Mapped to the Office WAN | Mapped to the Office WAN |
| RESTART (02:41:47) | `reboot` on the next inform, then back on the same `cfgversion` | Not tested |
| Remove (02:42–02:43) | `setdefault`, then pending | `setdefault`, then pending |

Every reply took under 1.5 s through the HTTP filter.

**Network restart.** The AP was adopted again and the Network pod was
deleted at 02:52:04. The StatefulSet recreated it on the same worker,
`worker-a`, and the new pod reported Ready at 02:53:19. The AP's
informs got 502 from the filter from 02:52:08 to 02:52:59. At 02:53:14 it
received `setparam` with its existing key and `cfgversion`, about 70 s after
the delete, and returned to steady `noop` without re-adoption.

This shows that adoption, provisioning, heartbeats, commands, removal,
device STUN and reconnection after a Network restart work across the
Backup Circuit path for an AP and a switch. It does not prove real
firmware behaviour or recovery after a move to another worker.

### Gateway adoption needs Network egress

The Gateway Lite emulator adopted at 02:32:01 and received its authkey.
Every later inform then took about 82 s inside Network. The server log
showed `failed to create UTM token - Connect to https://ips.svc.ui.com:443
failed: Connect timed out` once per inform. The namespace denies egress by
default and the `split-network` policy permits no internet destination.
A TCP connect from the pod to both `ips.svc.ui.com` addresses failed. The HTTP filter's 10 s `proxy_read_timeout` turned each
slow reply into a 502, so the gateway never received its configuration and
stayed GETTING_READY (classic state 5). Both the integration DELETE and
classic forget then answered `device busy`. The state persisted for 20 min
after the emulator stopped. After the Network restart above the record
read state 0 and classic forget removed it.

Building gateway configuration calls Ubiquiti's IPS service synchronously.
APs and switches never touched it. To adopt a gateway, allow the Network pod
TCP 443 to the `ips.svc.ui.com` answers, as Core's egress already allows
for its own endpoints. A longer filter timeout alone would leave every
inform at 82 s.

**Retest after the egress change.** The owner approved Network egress
for gateway tests. Infra #2852
added the opt-in `uos-network-ips` policy for `ips.svc.ui.com` on TCP 443.
In a fresh site the gateway adopted at 03:16:34 and the configuration
inform took 5 s. The API reported it ONLINE, but each later inform still
outlasted the filter's 10 s and got 502. Network logged nothing.
`ss -tn state syn-sent` in the Network pod showed repeated connection
attempts to the four `config.ubnt.com` CloudFront addresses on 443. Core's
policy already allows that host.

Infra #2854 added
`config.ubnt.com` to the same policy, rendered from main `b23f1a36`. From
03:39:22 every inform returned 200, the first in 0.55 s and the rest in
10–40 ms. Network showed classic state 1, a `provisioned_at` time and the
API state ONLINE. No connections stayed in SYN-SENT. The integration DELETE
succeeded and the emulator logged the controller's reset request.

The policy remains applied. It pins load-balancer and CDN addresses, so
re-render it before each gateway test using the infra console README. To
withdraw it, delete only `networkpolicy/uos-network-ips`. A real gateway
may need other vendor hosts, for example for firmware, signatures or
speed tests. When an inform stalls without a log line, list SYN-SENT
connections first.

## Clean up

Stop the emulators, remove each adopted device, and delete the test site
with `lab_delete_site`. A pending entry for a stopped emulator doesn't block
deletion. A device stuck in provisioning needs a Network restart before it
can be forgotten. Remove the `emu-gateway` container, the Docker networks
`emu-lan` and `emu-wan` and any `--state` files on the emulator host.

Both 2026-12-20 runs were cleaned up this way. The console was left with
only the Default site and no devices.

The scratch workflows use 20 s and 60 s client timeouts. A forget or
DELETE that waits for the device's next inform can outlast them and print
`Error executing workflow` even though the controller completed it. Check
the result with `lab_devices` before retrying.
