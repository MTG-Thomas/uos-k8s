# Updating without forking the appliance

The process advances a **reviewed release lock**. It never tracks `latest` at runtime. The lock is inside the chart so chart packaging, release metadata and pod image selection share the same input.

## Detect

Run `python tools/uos.py latest` from a release job or working copy. It reads [the vendor feed](https://fw-update.ubnt.com/api/firmware?filter=eq~~product~~unifi-os-server&filter=eq~~platform~~linux-x64&limit=200), filters stable Linux x64 rows, orders numeric versions and compares the complete newest record to the pin.

- Exit 0 means the newest record in this response matches.
- Exit 2 on a valid invocation indicates drift. Check for a same-version repack, changed URL, older feed or newer release.
- Exit 1 means the request or parsing failed. Do not promote. The query reads at most 200 entries and depends on the vendor feed schema. No recurring task is installed.

Read the release notes and verify the download URL and version. Save the downloaded file outside the repo. The commands below use `NEXT` for the numeric version and `INSTALLER` for its local path.

## Inspect and review

```sh
mkdir -p build
python tools/uos.py candidate "$INSTALLER" --version "$NEXT" > build/proposed.json
git diff --no-index -- charts/uos/release.json build/proposed.json
```

Check that the candidate command succeeded before using its output. `git diff --no-index` returns 1 for a difference. The inspector checks vendor size and SHA-256, ZIP member names, the single image, descriptor sizes and hashes, Linux amd64 config, command and gzip layers. It never evaluates installer code. The vendor feed and CDN are a shared trust source. An HTTPS checksum match is not a detached signature.

Review the changes in this order.

1. Check the product identity, executable members, manifest and layer changes. A new platform, entrypoint, archive layout, unsupported deletion marker or incompatible digest requires a parser and bootstrap review.
2. Compare enabled links, declared service dependencies, hashed units **and overrides**, nginx routes, database defaults, migration helpers and package versions. Look for different state locations, required services or destructive migrations. The lock is selective. Review changed vendor code locally, and keep it out of Git.
3. Map each new mount or port to a specific requirement. Confirm boot and readiness semantics in both setup states. Leave unfamiliar ports private.
4. After review, replace `charts/uos/release.json` with the candidate, update `appVersion` and bump chart `version`. Update the tests and guide for changed assumptions. Run `python tools/uos.py verify "$INSTALLER" --export "build/image-$NEXT.tar"`. Export requires a new destination on a hard-link-capable filesystem. The archive is published locally only after the complete lock matches.
5. Run the [tests](../README.md), inspect the new archive's actual reference when loading, then rehearse a clean install and an upgrade from the previous version with disposable data. Follow the [lab guide](lab.md), substituting the candidate version, tag and export filename. Check the effective version after restart. In-appliance package restore may override what ships in the base image.

## Requalify the direct chart

For the [multi-node lab](multi.md), import the reviewed manifest on all workers and verify each container against its assigned worker's runtime. Review the new service graph against the placement preferences. Repeat the cross-worker policy check, tunnel move, local storage constraint and short worker interruption with a disposable console before carrying the evidence forward.

For the [split layout](split.md), review `lab/split/links.json`, public key fields and filesystem locations against the candidate. Compare the grouped application's actual connections and dependency errors with the seven pods. Repeat the first-boot and individual replacement checks in an isolated lab. The Network to Identity connection on 9080 was only apparent after comparing the live Java connections and logs. Keep the two layouts on separate claims.

With `directory` mode, compare `unifi-directory`'s `build.json`, `config.props`,
unit and `scripts/service` files, and Core's `users` ports. Recheck that it
still reads `/etc/unifi-directory/config.props`, migrates on the reviewed
PostgreSQL and answers both Identity and Core. Also recheck the appliance's
enabled units for identity services this layout still leaves out.

The second chart deliberately keeps its own digest in `lab/templates/_helpers.tpl`. Helm cannot read a sibling chart's files. Update this digest, both `APP_VERSION` values in `lab/compose.yaml`, and the direct chart version and appVersion together. The render tests compare both launch paths to the reviewed release lock and check every packaged script.

Review [the direct boot contract](../lab/README.md) for image dependencies outside the unit-file inventory. Run `python tools/direct.py` with the new verified digest loaded. Compare the table counts, state transitions and proxy responses. Recheck certificate enforcement and missing services. This is a fresh database and same-version replacement exercise. Use a separate restore rehearsal to qualify a real upgrade. Never move a claim between charts.

## Cutover and rollback

Keep the previous chart, image digest, values, application backup and a consistent full-volume snapshot together. Keep automatic in-appliance updates off in the lab. The host update service is absent. Never assume the console updater can roll out a new chart.

Use a maintenance window for each approved target. Stop the existing pod normally, verify the writer is gone and take the snapshot while stopped. Store it outside the claim. Verify restore before testing the new build. Apply the reviewed chart with the same release, namespace and storage settings. `OnDelete` does not roll an existing pod when its template changes. Verify the new pod's actual image digest and every acceptance step. Changing the claim template can require a separate storage transition.

If qualification fails, stop and fence the candidate. Restore the matching snapshot before running the previous image against state changed by a migration. Reapply the old chart and values only to the recovered state. A Helm rollback cannot reverse database or identity changes. Never run an original and its restored clone against the same devices or cloud identity.
