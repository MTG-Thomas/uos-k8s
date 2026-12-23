# Directory and IdP binding on UniFi OS Server 6.0.24

**Static analysis and a Docker test, 2026-12-21. The chart's
[`directory` mode](../../lab/README.md#directory) runs what the appliance
runs. Fabric IdP binding needs something the cloud only hands to listed
hardware.**

The question was which piece behind
[Binding an Identity Provider (IdP) To A UniFi Fabric](https://help.ui.com/hc/en-us/articles/30967924245527-Binding-an-Identity-Provider-IdP-To-A-UniFi-Fabric)
runs on the qualifying consoles, and whether this console can run it. Two
different things share the word "directory".

## Admins & Users > Directory

The **Set Up Directory** dialog (Microsoft Entra ID, Active Directory, LDAP,
JumpCloud, Google) is in the Identity frontend bundled with 6.0.24. It posts
to `/api/v1/admin/ldap/setup` with `ldap_impl` set to the provider, and
reads `/api/v1/admin/ldap/config/base`. That API belongs to
`unifi-directory` 2.7.7+482, which the image already contains.

| Evidence | Detail |
| --- | --- |
| Units the appliance enables | `ulp-go`, `unifi-directory`, `ucs-agent` and `unifi-identity-update`. The split layout ran only `ulp-go`. |
| Core's generated proxy | `/api/idp/sso/` and `/api/idp/scim/v2/` go to `users_directoryService_backend`, `127.0.0.1:13080`. On the live console nothing listened there. |
| Package | `unifi-directory` from `Ubiquiti-UID/unifi.hw.directory-be`. HTTP 13080. Its own `unifi-directory` role and database. Calls ULP over `/run/ulp-go/jsonrpc.sock`. Provider templates for AD, LDAP, Google LDAP, Okta LDAP and JumpCloud. |
| Database access | gorm with pgx v5, not the xorm v1.0.3 that ULP vendors, so PostgreSQL 19 needs no patch. |
| Startup | The stock pre-start runs `unifi-directory init`, which creates the role and database through `sudo -u postgres` and peer authentication. `unifi-directory init_dirs` is not a command in this build. The binary also reads `/etc/unifi-directory/config.props` over its packaged properties, as ULP does. |

In Docker, on the vendor image against PostgreSQL 19.0, the launcher in
[`lab/directory`](../../lab/directory/directory.sh) created 15 tables,
listened only on `127.0.0.1:13080` and answered the admin API with
`CODE_DIRECTORY_U_UNAUTHORIZED: missing scope: view:directory:ldap-config`.
Without ULP's socket it logged a failed RPC client, so the chart waits for
the socket. It also polls a credential server on 9580 and reports SCIM as
not activated until a directory is set up.

Entra sync uses an app registration, its client ID and secret, and the
Microsoft Graph API. Setting one up is a change to the Entra tenant, and the
identity pod has no egress to Microsoft in the chart or the Talos policy.

### Rehearsal and live

On a copy restored from `20261221T061234Z`, enabling the mode took 119 s and
restarted only db, Core and Identity. `talos_check --configured` and
`tools/directory.py check` passed with it on, off and on again. A checkpoint
of the copy with it on restarted with the same identity and counts. The
first readiness probe called the admin API, which logged a warning every
10 s, so the probe now reads the application's 404 for `/`.

The live console took the same change on 2026-12-21 as Helm revision 17 in
118 s. All eight pods, Network 11, the directory on both paths and Site
Manager's broker connection passed afterwards. The way back is the same
upgrade with `directory.enabled=false`.

## Fabric IdP binding

The article requires a Fabric with **Consolidated People Management** and
one of UDM Pro, UDM SE, UDM Pro Max, UDM Beast, EFG, EF Core, UNVR Pro,
ENVR or ENVR Core in it. Enabling that sets up an **Identity Sync Service**:
the SCIM target and SAML broker for the Fabric. Enforcing IdP sign-in for
Site Manager is brokered by Ubiquiti's account portal instead.

What Core 6.0.132 shows about that service:

- It is a UniFi OS console model. Core has a hardware profile with
  `deviceType: "identity-sync-service"`, firmware product
  `identity-sync-service` and feature `uidService`, and lists
  `IDENTITY_SYNC_SERVICE` beside `UOSSERVER` as software-hosted models.
  Core ships `site-setup.identity-sync-service.conf` for it.
- It is set up only with a cloud token. With that model Core adds
  `POST /api/setup/identityHandoffToken`. It reads header
  `identity-sync-agent-handoff-token`, exchanges it at
  `<orgUrl>/v2/organizations/identity-sync/register` for a device ID,
  certificate, private key and owner, then sets up ULP and acknowledges
  `identity-sync-agent-enable-org-features` to the organization.
- The update API returns no `identity-sync-service` builds on the release,
  release-candidate or beta channels. The qualifying consoles host it; this
  image has no hosting code for it.

So the piece is the same Core and Identity software in another role, and
the gate is the cloud's choice of host. Starting this image as that model
would still need a handoff token, which Site Manager issues only for the
listed hardware. Presenting the console as another model to Ubiquiti's
cloud is not an option this lab takes.

## Other identity packages

| Package | State | Role |
| --- | --- | --- |
| `uid-agent` 1.62.5+3370 | Published for `uos-deb13-amd64`, not installed. Core can install it as the app "UID" on port 6080. | UniFi Identity Enterprise agent: WiFi PPSK, RADIUS VPN, WireGuard, Access, a guest portal. Its console table has 38 models, including `OTHER-LINUX`, but not `UOSSERVER`. It needs PostgreSQL, iptables and RADIUS ports. |
| `ucs-agent` 1.8.8+2046 | Installed and enabled on the appliance, not run here. | Credential Server agent. Proxies to ULP, the directory, Access and Core. The directory logs "hub reports no UCS" without it. |
| `unifi-identity-update` 1.1.16+58 | Installed and enabled on the appliance, not run here. | Identity app updates, port 9081. |

`unifi` 11.1.65 is on the same channel, and the console has since [moved to it](../../docs/recovery.md#later-network-11-builds).
