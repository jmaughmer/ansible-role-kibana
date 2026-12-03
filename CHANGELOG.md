# Changelog

## Unreleased

### Upgrade notes (action needed)

- **Configuration file permissions tightened to `0640 root:kibana`.** `kibana.yml`, `node.options` and `kibana.keystore` were world-readable in places (`0644`/`0660`); they now grant the `kibana` group read only. The upgrade task restores ownership and mode after a package replace, which resets them.

### Added

- `--check` completes end to end: the certificate/key/CA verifications run only when those files changed, the keystore listing is skipped before the keystore exists, and the fapolicyd fingerprint of an uninstalled package reports `uninstalled` instead of failing.
- Multi-host correctness: `wait_ready.yml` and `upgrade.yml` read the target host's status URL, CA file, status credentials, package repositories and keystore state from `hostvars`, instead of evaluating the leader's own facts against every node. Delegated waits authenticate with the target's `kibana_status_username`/`_password`.
- An explicit Elasticsearch CA from `ssl_certificates` content takes precedence, and the server CA fallback applies only when no Elasticsearch CA was configured at all.
- Data and log directories are created before the firewall tasks, with trailing slashes normalised, so a relocated `path.data`/`path.logs` works; relocated directories are relabelled with a check-then-apply `restorecon` pair.
- Preflight: `kibana_server_port` bounds, `kibana_elasticsearch_host_entries` mapping shape, and duplicate/empty key guards for the mapping-typed variables.
- `examples/requirements.yml` lists `community.general`.

### Fixed

- Molecule bring-up: `prepare.yml` keeps a working resolver and picks the DHCP DNS in the default route's subnet instead of pinning `/etc/resolv.conf` to the retired `.1` gateway, and package priming falls back to `apt-get`. The stale `LAB_TEMPLATE=template-alma8` recipe line (EL8 is not supported) is gone from `molecule.yml` and the README.
- The fapolicyd trust file update runs when entries were removed, not only when they changed; a missing/empty state file is treated as `{}` instead of crashing the JSON decode.
- Keystore entries loop prints item keys, and the status-wait task honours `kibana_no_log`.
- README corrections for the resolver wording and the required-collections tree comment.
