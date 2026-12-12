# Responsible Disclosure & Upstream Contribution Guide

## 1. How to Show Practical Proof Professionally (Responsible Bug-Bounty Standard)

Never target live servers or third-party infrastructure. Maintainers and security teams (OpenROAD, Google, NI, etc.) take engineers seriously when a report contains three exact pieces:
1. **Minimal Harmless Local Proof (`tests/repro_orfs_docker_shell_poc.sh`):** Demonstrates the failure cleanly on a disposable local container/`--dry-run` environment with zero destructive impact.
2. **Exact Line-Level Root Cause:** Citing the exact file/lines (`flow/util/docker_shell` `$CMD_STR` unquoted interpolation, `--network host`, unconditional Podman `--privileged`, `FamilyWild` X11 cookie, and `#4940` `/OpenROAD-flow-scripts/flow` relative `DESIGN_CONFIG` resolution).
3. **Drop-In Tested Fix Patch:** Attach `orfs_docker_shell_hardening.patch` with regression checks already green.

## 2. Submitting Upstream Safely

- **Security Findings (`ORFS-SEC-001..005`):** Submit **privately** via `The-OpenROAD-Project/OpenROAD-flow-scripts` -> **Security -> Report a vulnerability** (GitHub Private Vulnerability Reporting), attaching the benign `--dry-run` reproducer and `orfs_docker_shell_hardening.patch`.
- **Non-Security UX Fixes (`#4940` external `DESIGN_CONFIG` path resolution & `variables.mk` actionable errors):** Open a clean Pull Request referencing issue `#4940`, showing exact before/after command output.
