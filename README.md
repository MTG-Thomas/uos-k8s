<img src="assets/icon.svg" width="64" height="64" alt="">

# UniFi OS Server on Kubernetes

**Experimental Helm charts · Linux amd64 · UniFi OS Server 6.0.24**

The installer contains a complete appliance. The same image also runs Core, Identity, Network and their databases without a systemd daemon. The direct-launch lab reached first-run setup and a working Network status API on kind and on three Talos workers with Longhorn. Each service still has one writer.

| Chart | Layout | Runtime evidence |
| --- | --- | --- |
| [uos-direct 0.10.1](lab/README.md) | Seven individual pods with `layout=split`. The default grouped layout keeps five application containers in one pod alongside two database pods. | [Talos qualification](docs/talos.md), [three workers](docs/multi.md), [seven pods on one node](docs/split.md) and [grouped baseline](docs/kind.md). |
| [uos 0.1.1](docs/lab.md) | One system container with the vendor boot sequence, delegated cgroups and one retained claim. | Independent storage, database and certificate smoke checks. |

Both charts use the locked vendor image. Only the direct chart has been booted on Kubernetes here. Login and recovery from backup remain unverified. Adoption was verified with [emulated devices](experiments/emulator/README.md), not hardware. The Linux host discovery and update helpers are outside this project.

| Goal | Start here |
| --- | --- |
| Access the deployed lab or reproduce the Longhorn checks | [Talos deployment and evidence](docs/talos.md) |
| Separate team login from device traffic | [Cloudflare Access, UniFi roles and inform routing](docs/access.md) |
| Diagnose a stuck iOS dashboard or missing Site Manager connection | [Remote access checks, metrics and incident log](docs/site-manager.md) |
| Plan recovery and test newer databases | [Backups, restore drills and database versions](docs/recovery.md) |
| Check the public device HTTP path and run the local fixture | [Inform Worker and STUN pilot](experiments/inform/README.md) |
| Test adoption without hardware using emulated APs, switches and gateways | [Device emulation](experiments/emulator/README.md) |
| Distribute a console across three workers and test recovery | [Multi-node kind lab](docs/multi.md) |
| Understand the packaging, service graph and prior work | [Inside the appliance](docs/architecture.md) |
| Access the split console, trace pod connections and test independent restarts | [Seven-pod Kubernetes guide](docs/split.md) |
| Reproduce the original deployment and load the verified image | [Grouped Kubernetes guide](docs/kind.md) |
| Run the systemd-free lab, inspect the compatibility code and repeat the replacement test | [Direct launch](lab/README.md) |
| See the design boundary and acceptance criteria | [Design](docs/design.md) |
| Mirror the image, install and test an isolated console | [Lab guide](docs/lab.md) |
| Review a new upstream build and plan recovery | [Update procedure](docs/updates.md) |
| Audit exact hashes, mounts, ports, packages and systemd dependencies | [Release lock](charts/uos/release.json) |

## Verify your download

Use Python 3.13+ and a local copy of [the Linux x64 vendor release](https://fw-update.ui.com/api/firmware/91d714b5-5a59-4cbc-b2c6-8000e1252014). The inspector uses the standard library. In PowerShell, from the repository root,

```powershell
$installer = Join-Path $HOME 'Downloads\e092-linux-x64-6.0.24-505c8a4f-4ea0-58f5-8d6b-51c934151388.24-x64'
python tools/uos.py verify $installer
python tools/uos.py verify $installer --export build/image.tar
```

The first command checks without retaining the image. The second performs the same checks and saves the original archive. It refuses to overwrite an existing export. No installer code runs. Keep the installer and image local.

## Reproduce the checks

To test the release inspector offline, run `python -m unittest discover -s tests -p test_release.py -v` from the repository root with Python 3.13+. The tests build a synthetic installer and check that rebuilding it matches the original lock. They need only the standard library.

Use Helm 3 or 4, Python with PyYAML 6 and optionally kubeconform. The example repository is only for rendering. For an actual install, use your approved mirror and the [lab prerequisites](docs/lab.md).

```sh
python -m unittest discover -s tests -v
helm lint charts/uos --strict --set image.repository=registry.example.org/lab/uosserver
helm package charts/uos --destination build
helm template lab build/uos-0.1.1.tgz --kube-version 1.35.0 \
  --set image.repository=registry.example.org/lab/uosserver > build/lab.yaml
kubeconform -strict -kubernetes-version 1.35.0 -summary build/lab.yaml
```

Optional runtime checks execute vendor programs on a local Docker engine. First check that loading the embedded tag `uosserver:afd1c817e292` will not replace an unrelated image. Both tests select the locked digest. The smoke test disables networking. The direct test uses a private bridge without published ports.

```sh
docker image load --input build/image.tar
python tools/smoke.py
python tools/direct.py
```

The smoke test checks the single-console chart's storage and database helpers. The direct test creates an isolated Compose project with read-only script mounts and temporary named volumes. It replaces all containers and checks state before deleting its own project. Neither test connects to a cluster. To check the vendor feed without changing the pin, run `python tools/uos.py latest`.

## Licence and trademarks

The charts, tools, tests and documentation are licensed under [Apache-2.0](LICENSE). This repository contains no UniFi OS Server software: obtain the installer from Ubiquiti under its terms, and keep the installer and the image you extract from it in your own private registry. This project is not affiliated with or endorsed by Ubiquiti Inc. UniFi and UniFi OS are trademarks of Ubiquiti Inc. See [NOTICE](NOTICE).
