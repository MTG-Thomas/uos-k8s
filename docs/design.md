# Running one UniFi OS Server on Kubernetes

## Decision

Target a fresh, isolated lab using the exact Linux x64 image embedded in the 6.0.24 installer. Keep one console identity and one writer. Let Kubernetes place the appliance and reattach its storage. Keep the vendor's service manager, startup order and data paths. Require a system container runtime with delegated cgroups in a user namespace. Do not grant the pod host cgroup access or install a runtime on anyone's nodes.

The host installer, updater, discovery helper and host supervisor stay outside the cluster. This changes discovery, adoption, update and support expectations. Do not import a live console, expose it to a LAN or test a database migration here. See [architecture](architecture.md) for evidence and the proposed split experiment.

## Acceptance

- Match the input bytes against Ubiquiti's release metadata. Verify the nested manifest, config and layers before exporting a local image archive. Show changes to services, startup, package versions, port and storage contracts on the next release.
- Render an internal-only, digest-pinned Helm chart. Check the singleton, identity, storage, shutdown, runtime and port invariants. Exercise first start and reuse of state with the vendor filesystem offline.
- Treat boot, UI, Network, login, restart, restore, device communication and a version transition on the target runtime as distinct acceptance tests. Record which actually ran in the [lab guide](lab.md). A passing template test alone cannot qualify a deployment.
