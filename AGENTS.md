# Lab context (role-local guidance)

This repo's Molecule/Ansible work runs on the Test Lab Proxmox fleet, not locally.
Canonical brief: /code/Projects/Test Lab/AGENTS.md — full log: proxmox-notes.md,
standard + proofs: molecule-labnet/README.md.

Key invariants: run scenarios on the control CT via `mlab` (ssh control); raw
Molecule invocation is prohibited unconditionally, even with explicit VMIDs.
Every guest uses one NIC on VLAN 10. Use only `mlab`-claimed VMIDs 9400–9499 for
Molecule or 9350 for lab-demo; never hand-pick IDs. The canonical infra and
reused-ID rules in `/code/Projects/Test Lab/AGENTS.md` are authoritative; the old
9320–9324 ban is void. API access uses FQDN galactica.maughmer.net with TLS
verification ON.
