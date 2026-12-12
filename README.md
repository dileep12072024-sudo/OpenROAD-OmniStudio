# OpenROAD-OmniStudio

Zero-install Cloudflare-hostable Web Workbench, hardened `--network=none` sandbox runner, static security/flow auditor, and universal AI Agent bridge (`MCP`, `OpenAI Tools`, `REST`, `WebSocket`, `CLI`) for OpenROAD RTL-to-GDS.

![OpenROAD-OmniStudio Workbench](studio_preview.png)

## Why OpenROAD-OmniStudio Exists

- **Eliminates installation friction:** The `web/` studio runs directly on **Cloudflare Pages** (zero install in any browser) with an optional Bearer-token Cloudflare Tunnel connection to native C++ `openroad` engines.
- **Replaces fragile GNU Make variables:** Compiles strict typed Pydantic `DesignSpec` definitions into clean `config.mk`, `constraints.sdc`, and explicit `fastroute_omni.tcl` (preventing missing `PLATFORM` errors and dead `ROUTING_LAYER_ADJUSTMENT` knobs).
- **Hardens container execution:** Replaces `flow/util/docker_shell` anti-patterns with `--network=none`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`, bounded `--pids-limit`, zero host X11 wildcard exposure, and safe positional `exec "$@"`.
- **Includes upstream PR patch:** `orfs_docker_shell_hardening.patch` provides a standalone drop-in security & user-design fix for `The-OpenROAD-Project/OpenROAD-flow-scripts`.

## Quick Start

### 1. Deploy Web Workbench to Cloudflare Pages (Zero-Install App)

```bash
npx wrangler pages deploy web --project-name openroad-omnistudio
```

The browser workbench runs standalone immediately for students and developers, and supports connecting to a remote/Colab/local `orstudio` compute backend via URL + Bearer Session Token.

### 2. Run Backend Server & MCP Locally or in Colab

```bash
pip install "openroad-omnistudio @ git+https://github.com/dileep12072024-sudo/OpenROAD-OmniStudio.git"
orstudio doctor
orstudio serve --port 8780 --token "$ORSTUDIO_TOKEN"
```

Or run MCP `stdio` for Cursor / Antigravity / Claude Desktop:

```bash
orstudio serve --mode mcp-stdio
```

### 3. Audit Any OpenROAD / ORFS Workspace

```bash
orstudio audit /path/to/OpenROAD-flow-scripts
```

## Exposed AI Agent Tools (9 Tools)

`or_doctor`, `or_validate_design`, `or_security_audit`, `or_generate_orfs_bundle`, `or_run_flow`, `or_diagnose_timing`, `or_diagnose_routing`, `or_compare_runs`, and `or_sandbox_preview`.
