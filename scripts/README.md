# Remote Linux Bench & Deployment Scripts

These scripts coordinate pure-Git deployment, remote isolated bench-slot testing, and trunk promotion between the Windows development PC (`D:\ism`) and the dedicated Ubuntu 26.04 LTS server (`ism-lightspeed-srv`).

All scripts detect the repository root dynamically relative to their location. They work without configuration in the primary checkout (`D:\ism`) and in Git worktrees.

## Files

- [push-deploy-subtree.ps1](push-deploy-subtree.ps1): Splits `ism-frappe/` from `HEAD` (with `.git/ism-subtree-cache.json` reuse when `ism-frappe/` has no new commits) and pushes to the target deploy remote (`linux-frappe` / `frappe-deploy`) and branch (`staging` / `production`).
- [provision-bench-slots.ps1](provision-bench-slots.ps1): Provisions/refreshes the isolated thin Frappe bench slots on `ism-lightspeed-srv` (`slot-1`..`slot-5` default, up to `8` CLI slots) using a two-tier Golden snapshot cache (`base_upstream.sql.gz` + `main_golden.sql.gz` / `golden.meta` generation IDs), lazy/background slot pre-warming (`-SlotSync bg-warm|lazy|eager|none`, `-WarmStale`), and reports live slot lease status (`-Status`) and telemetry (`-History <N>`).
- [test-in-slot.ps1](test-in-slot.ps1): Pushes the current commit (or an ephemeral index commit for uncommitted `ism-frappe/` edits) over LAN SSH to `/srv/git/ism.git` on `ism-lightspeed-srv`, leases a free bench slot via 4-tier sticky/golden/stale/LRU kernel `flock`, restores from `main_golden.sql.gz` when needed, auto-skips `bench migrate` when the schema fingerprint matches, runs batched multi-module tests in a single Frappe process, and tunnels `-Serve start` ports (`8001`..`8005`) back to `http://localhost:800k`.
- [promote-to-main.ps1](promote-to-main.ps1): Trunk promotion workflow on `D:\ism` (`main`) — runs `ism-agent-os` unit tests when touched, pushes `main` + `ism-frappe` `staging` subtree to `ism-lightspeed-srv`, updates the dormant `dev-bench` template, refreshes `main_golden.sql.gz` when `golden_input_fp` changed, runs Stage B smoke tests in a remote slot, and optionally rolls out Staging (`-DeployStaging`).
- [start-remote-tunnel.ps1](start-remote-tunnel.ps1): Exposes local port 8000 (or custom `-Port`) via Cloudflare Tunnel with custom domain or quick URL and mobile QR code.
- [stop-remote-tunnel.ps1](stop-remote-tunnel.ps1): Stops active Cloudflare Tunnel processes.
- [verify_mcp_agent.py](../ism-frappe/ism/scripts/verify_mcp_agent.py): Verification suite for `ism.api.agent` via Frappe v16 native MCP protocol (`bench --site <site> execute ism.scripts.verify_mcp_agent.run`).
- [frappe_mcp_bridge.py](frappe_mcp_bridge.py): Zero-dependency Stdio JSON-RPC 2.0 MCP server bridge forwarding to Frappe v16's `/api/v2/mcp` endpoint.
- [ism-agent-os](../ism-agent-os/tools/cli.py): Python package (`ism_agent_os`) and REST/CLI adapters for Frappe v16 + ISM.
- [.tunnel-config.example.json](.tunnel-config.example.json): Configuration template for your Cloudflare custom domain and tunnel token.

---

## Environment Variables

- `ISM_REMOTE_HOST`: SSH host alias for the Linux server (default: `ism-lightspeed-srv`).
- `ISM_PRIMARY_REPO`: Canonical primary trunk path enforced by worktree guards (default: `D:\ism`).
- `CLOUDFLARE_TUNNEL_TOKEN`: Optional default tunnel token for remote testing.

---

## Remote Pure-Git Bench Slots (`ism-lightspeed-srv`)

Up to 5 Git worktrees or feature branches (expandable to 8 CLI slots via `-Slots`) can test and preview concurrently on `ism-lightspeed-srv` without touching `staging.localhost` (`:8010`) or `prod.localhost`:

- **Provision slots & inspect telemetry (from `D:\ism` on `main`; `-Status` / `-History` allowed from any worktree):**
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\provision-bench-slots.ps1
  powershell -ExecutionPolicy Bypass -File scripts\provision-bench-slots.ps1 -Status -History 20
  ```
- **Run isolated tests / commands / preview from any worktree:**
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\test-in-slot.ps1 -Module ism.tests.test_estimation_math,ism.tests.test_agent_facade
  powershell -ExecutionPolicy Bypass -File scripts\test-in-slot.ps1 -DocType "Repair Order" -FreshDb
  powershell -ExecutionPolicy Bypass -File scripts\test-in-slot.ps1 -Execute ism.scripts.verify_mcp_agent.run
  powershell -ExecutionPolicy Bypass -File scripts\test-in-slot.ps1 -Slot 1 -Serve start   # http://localhost:8001 .. 8005
  powershell -ExecutionPolicy Bypass -File scripts\test-in-slot.ps1 -Slot 1 -Serve stop
  ```
  Options: `-Module`, `-DocType`, `-Test`, `-Execute`, `-Serve start|stop|foreground`, `-Slot <1..8>`, `-Slots <1..8>` (default `5`; `--serve` capped at `1..5`), `-FreshDb`, `-CleanReinstall`, `-FullUpstreamReinstall`, `-KeepDb`, `-SkipMigrate`, `-ForceMigrate`, `-ForceSkipMigrate`, `-AllowParallelSlots`, `-IsolatedModules`, `-ChecksumSync`, `-RemoteHost <host>`, `-ExtraArgs`.
- **Promote merged `main` from `D:\ism`:**
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\promote-to-main.ps1
  powershell -ExecutionPolicy Bypass -File scripts\promote-to-main.ps1 -DeployStaging
  powershell -ExecutionPolicy Bypass -File scripts\promote-to-main.ps1 -Fast
  ```
  Options: `-AllowDirty`, `-DeployStaging`, `-Fast`, `-SlotSync bg-warm|lazy|eager|none`, `-ForceMigrate`, `-ForceGolden`, `-RebuildBase`, `-RunAgentOsTests`, `-SmokeModule <module>`, `-SkipSmokeTest`, `-RemoteHost <host>`.
- **Primary-trunk guard:** `.agents/scripts/enforce_bench_isolation.py` blocks direct `ssh` / `docker exec` mutations targeting `staging-bench`, `prod-bench`, `staging.localhost`, `prod.localhost`, or direct slot bypasses outside `test-in-slot.ps1` / canonical `D:\ism` (`main`).

## Remote Testing Access (Cloudflare Tunnel)

These scripts allow you to test your local dev site (`development.localhost` on port 8000) from your smartphone, tablet, or external laptop when away from this PC.

### Quick Start (Instant Temporary URL)

Start an instant temporary tunnel (no Cloudflare account required):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start-remote-tunnel.ps1 -Quick
```

The script will:
1. Verify the dev site is responding on port 8000.
2. Connect to Cloudflare's edge network.
3. Print your live public HTTPS URL (e.g. `https://xxx.trycloudflare.com`).
4. Display a scannable ASCII QR code to open the site directly on your phone camera.

To stop the tunnel, press `Ctrl+C` in the terminal, or run:
```powershell
powershell -ExecutionPolicy Bypass -File scripts\stop-remote-tunnel.ps1
```

### Permanent Custom Domain Setup

To use a fixed, permanent URL (e.g. `https://dev.yourdomain.com`):

1. **Create Tunnel in Cloudflare**:
   - Log in to [Cloudflare Zero Trust Dashboard](https://one.dash.cloudflare.com/).
   - Navigate to **Networks** > **Tunnels** > **Create a tunnel**.
   - Select **Cloudflared** and choose a name (e.g. `ism-dev`).
   - Under "Install and run a connector", copy the token string from the `cloudflared.exe service install <TOKEN>` command.
   - Go to the **Public Hostname** tab in Cloudflare, click **Add a public hostname**:
     - Subdomain: `dev` (or desired subdomain)
     - Domain: `yourdomain.com`
     - Service: `HTTP`
     - URL: `localhost:8000`
   - Save the hostname.

2. **Configure Locally**:
   Copy the example config:
   ```powershell
   Copy-Item scripts\.tunnel-config.example.json scripts\.tunnel-config.json
   ```
   Edit `scripts\.tunnel-config.json` with your details:
   ```json
   {
     "domain": "dev.yourdomain.com",
     "tunnel_token": "<YOUR_TUNNEL_TOKEN>"
   }
   ```
   *(Note: `scripts\.tunnel-config.json` is gitignored so your token is never committed).*

3. **Launch Custom Domain Tunnel**:
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\start-remote-tunnel.ps1
   ```

### Optional Parameters

| Parameter | Description |
|-----------|-------------|
| `-Quick` | Force an instant Quick Tunnel on `trycloudflare.com` even if a token is configured. |
| `-Token "<token>"` | Provide or override tunnel token directly via CLI. |
| `-Domain "<domain>"` | Provide or override target domain name via CLI. |
| `-Background` | Run the tunnel in background and return PID immediately. |
| `-NoQr` | Suppress rendering the ASCII QR code in the terminal. |
| `-Port <int>` | Custom local port (defaults to 8000). |


