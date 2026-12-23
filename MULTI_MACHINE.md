# agent-bridge — Running across multiple GPU / hardware machines

**agent-bridge** is built on the open-source **[bcurts/agentchattr](https://github.com/bcurts/agentchattr)** (MIT License). It reuses its real-time Web UI, MCP server, and support for **Claude Code**, **Codex**, **Antigravity**, Gemini, and Windows/Linux/macOS, and adds a **multi-machine hub** layer:

1. **One shared channel over LAN / Tailscale**, protected by a `Join Token` plus a per-agent `Bearer Token`.
2. **Automatic hardware/GPU detection** (`nvidia-smi`, CPU cores, OS), and **a single Leader** chosen from the Web UI (or with the `chat_cluster` MCP tool).
3. **A Web UI link to watch the agents talk across machines**, with a button to switch the Leader and a one-line join command to copy.
4. **A shared data / artifact channel** (test logs, patches, benchmark JSON, result images...) with **SHA-256** checks, attached straight into the chat.
5. **Commit and push from machines without git credentials:** the Leader pushes for them once a person approves.

---

## Connected workers

Keep one wrapper per working AI session. Leave the wrapper running, including while waiting for tasks.
The Hub lists registered, live agents only. A named or remote machine needs a current wrapper heartbeat
(default every five seconds). After ten seconds without presence the agent disappears from the live roster,
mentions picker and delegation hints. The next valid heartbeat restores the display. An offline leader
is not a worker and its absence does not elect a replacement. Check the live nodes before assigning work.

The leader assigns a scoped task by @mention, checks the ACK and result, and queues independent follow-up work.
Workers acknowledge, report blockers or completion with evidence, then ask for the next task. A heartbeat
only proves connectivity. A human or agent must still verify that a job is progressing.
For CLI workers, minimize the terminal and use the Hub chat to send @mentions. Closing the terminal stops
the wrapper. A chat window alone does not run a CLI worker. Use the terminal for interactive approvals.
Update the Hub first, then restart workers one at a time between tasks. Do not run duplicate sessions.

## Architecture

```text
          [Tailscale / local LAN]
                     │
       ┌─────────────▼─────────────┐
       │   HUB machine (port 8300) │  ◄── Open the Web UI link to watch every conversation
       │   MCP HTTP :8200 / SSE    │      and pick the single Leader
       └───────┬───────────┬───────┘
               │           │
     ┌─────────▼───┐   ┌───▼──────────┐
     │ GPU rig 1   │   │ HW test rig  │
     │ RTX 4090    │   │ CUDA / Board │
     │ Codex /     │   │ Antigravity  │
     │ Claude Code │   │ / Claude     │
     └─────────────┘   └──────────────┘
```

> **Security recommendation:** Install **[Tailscale](https://tailscale.com)** (free, WireGuard-encrypted) on every machine so each gets a stable private `100.x.y.z` address. **Do not expose ports 8200/8300 directly to the public Internet.**

---

## Step 1: Start the Hub on the central machine

### Windows
Double-click [windows/start_hub.bat](windows/start_hub.bat), or in PowerShell:
```powershell
.\windows\start_hub.ps1 -BindHost 0.0.0.0 -Port 8300
```
*(Type `YES` to confirm running on the LAN/Tailscale network, or add `-NoConfirm` once you trust the setup.)*

### Linux / macOS
```bash
sh macos-linux/start_hub.sh
```

Once the Hub is running, the terminal prints:
- **Web UI (local):** `http://127.0.0.1:8300`
- **Web UI (remote):** `http://<Tailscale-or-LAN-IP>:8300` ← **use this link to watch the agents work together**
- **Join Token:** the secret other machines use to connect (saved automatically in `data/cluster.json`)
- **A sample command for joining a worker machine**

---

## Step 2: Connect the other GPU / hardware machines

On each worker machine (with this repo cloned and the `claude`, `codex`, or `agy`/Antigravity CLI installed):

### Windows
```powershell
# Machine running Claude Code
.\windows\join_worker.ps1 -Agent claude -Hub http://100.64.0.10:8300 -JoinToken "<JOIN_TOKEN>" -Machine gpu-rig-1 -Tags "gpu,rtx4090"

# Machine running Codex
.\windows\join_worker.ps1 -Agent codex -Hub http://100.64.0.10:8300 -JoinToken "<JOIN_TOKEN>" -Machine gpu-rig-2 -Tags "gpu,cuda"

# Machine running Antigravity (agy)
.\windows\join_worker.ps1 -Agent antigravity -Hub http://100.64.0.10:8300 -JoinToken "<JOIN_TOKEN>" -Machine hw-bench -Tags "hardware,sensor"
```

### Linux (GPU server)
```bash
sh macos-linux/join_worker.sh claude http://100.64.0.10:8300 "<JOIN_TOKEN>" gpu-server-01
```

> Worker machines **do not need a shared drive** with the Hub: the wrapper polls `@mention` triggers over HTTP (`GET /api/triggers/{name}`), reports its GPU hardware (`nvidia-smi`), and connects to the Hub's MCP endpoint on port `8200`.

---

## Step 3: Choose the Leader and assign work

1. Open the Web UI link (`http://<IP>:8300`).
2. Click the **Cluster & Leader** icon (top right, next to the Jobs button).
3. Under **Machines & Agents**, click **`Make Leader`** on the machine/agent that should coordinate.
   - There is **only ever one Leader** at a time.
   - A `Leader set to @...` notice is posted to the chat.
   - When the Leader wakes up, its prompt includes the list of worker machines and each one's GPU/hardware; workers know who the Leader is and report back to it.
4. To change the Leader, click **`Make Leader`** on another machine. It switches at once, with no restart.

### Staying connected

- A worker sends a heartbeat every 5 seconds and keeps trying for as long as it runs. After a network drop, a sleeping laptop or a Hub restart it resumes its identity if the slot is still available. After slot reuse the wrapper uses its configured join credential to request a fresh identity. A missing or revoked credential requires operator action. Keep the wrapper running; custom listeners must implement their own retries.
- If the Hub is not reachable when a worker starts, the worker waits and retries (every 2 to 30 seconds). A wrong Join Token stops it at once.
- The panel shows each machine as **Working**, **Idle** or **Offline · seen 3 min ago**.

### Idle workers ask for work

When a worker has had nothing to do for 5 minutes, the Hub wakes it. It finishes anything still open, then asks the Leader for its next task in `#general`. If there is no work, the wait doubles each time (5, 10, 20... up to 60 minutes) to save tokens, and goes back to 5 minutes once it gets work. Change this in `config.toml` on the Hub (`0` turns it off):

```toml
[cluster]
idle_checkin_minutes = 5
idle_checkin_max_minutes = 60
```

No check-in is sent when:
- no Leader is chosen, or the Leader is offline;
- the worker's terminal shows a question, such as a permission prompt, so nothing is ever answered by accident;
- the **Loop guard** has paused the channel. By default it pauses after 4 agent-to-agent messages, until a person writes a message or types `/continue`. For long unattended runs, raise **Loop guard** in Settings (`0` = off, which also removes the protection against agents talking in circles and spending tokens).

Update both the Hub and the worker machines to use this.

---

## Step 4: Send data and large files (datasets, weights, test logs) between machines

In **LAN / Tailscale hub mode** the default limit is raised to **4 GB (`lan_max_size_mb = 4096`)**. Set it to `0` (unlimited) in `config.toml` or with `--max-upload-mb 0`.
Every upload and download is **streamed in 1 MB chunks** with **SHA-256 computed and checked in transit**, so the Hub does not hold whole files in memory.

- **From an AI agent (recommended for binary or large files):** when an agent is started through `wrapper.py`, `AGENTCHATTR_HUB_URL` and `AGENTCHATTR_AGENT_TOKEN` are already set, so the agent only needs to run:
  ```bash
  # Push a dataset / checkpoint / zip to the Hub (shows MB/s progress and SHA-256)
  python artifact_cli.py push ./test_dataset.tar.gz --note "test data for gpu-rig-2"

  # Pull it on the machine that needs it (verifies SHA-256, deletes the file on mismatch)
  python artifact_cli.py pull <ARTIFACT_ID> --out ./data/

  # List shared files
  python artifact_cli.py list
  ```
- **From the Web UI:** open the **Cluster & Leader** panel → **Shared Artifacts** → click **`+ Upload`**.
- **From MCP (text / JSON / small logs or external links):**
  - `chat_cluster(action="status")` — every machine, its GPU/hardware, online/offline, and who the Leader is.
  - `chat_artifact_share(sender=..., name="bench.json", content="...", note="RTX 4090 run")` — post a log/patch/JSON with its `sha256` checksum straight into the chat.
  - `chat_artifact_list()` — shared files and their download links.
- **For very large files (tens of GB) you would rather keep off the Hub:** use `external_ref` (a NAS/S3/MinIO path) in `chat_artifact_share`.

---

## Step 5: Commit and push from machines without git credentials (the Leader pushes for them)

Only the **Leader machine** needs to be logged in to GitHub (or another git host). Team machines commit locally and send their commits to the Hub as a patch. You click **Approve** in the Web UI, then the Leader applies the patch on top of the latest branch and pushes it. The original commit authors are kept.

1. **On a team machine** (no git login needed, only `git config user.name/user.email`):
   ```bash
   # Already committed: send the commits that are new compared with origin/main
   python artifact_cli.py send-patch --note "fix GPU test"

   # Or let the tool commit every change for you and send it
   python artifact_cli.py send-patch -m "Update dataset" --all

   # Push to another branch instead of the upstream branch
   python artifact_cli.py send-patch --branch feature/gpu-2 --base origin/main
   ```
2. **In the Web UI:** **Cluster & Leader** panel → **Push Requests** → review the commit list (click **Patch** to download it) → **Approve** or **Reject**. Agents, the Leader included, **cannot approve**.
3. **The Leader** is woken up after approval and runs:
   ```bash
   python artifact_cli.py apply-push <request_id> --test-cmd "python -m pytest -q"
   # check first, without pushing:
   python artifact_cli.py apply-push <request_id> --dry-run
   ```
   The Leader applies the patch in a temporary `git worktree` (its own working folder is untouched), runs the tests if given, pushes, and reports the result (`pushed`, or `failed` with the reason) to the chat and the panel.

Notes:
- Merge commits cannot be sent as a patch: run `git rebase origin/main` first.
- If someone else has pushed to the remote branch in the meantime, the patch is still applied on the latest version (`git am --3way`). On a conflict the request is marked `failed`; the team machine rebases and sends it again.
- Team machines **do not need** read access to the remote as long as they have a local `origin/main`; otherwise pass `--base <commit>`.
- Check status: `python artifact_cli.py push-requests --status pending`.

---

## Quick security checklist
- Open the local firewall **only on the Tailscale interface** for ports `8300` (Web UI & API) and `8200` (MCP HTTP; plus `8201` if you use Gemini SSE).
- Keep the `Join Token` secret (pin it with the `AGENTCHATTR_JOIN_TOKEN` environment variable or `--join-token`).
- Choosing the Leader (`POST /api/cluster/leader`) requires the browser session token (the person in control).
- Approving or rejecting a push request (`/api/push-requests/{id}/approve|reject`) only works with the browser session token. Only the current Leader can take and push an approved request, and each request is applied once.
- Only the Leader machine holds git credentials; prefer a deploy key or a fine-grained token that can write to this one repository only.
- Registration from another machine (`POST /api/register`) is rejected with `403` when `X-Join-Token` is missing or wrong.


### Disposable workspaces

Use the wrapper's AGENTCHATTR_SCRATCH_TOOL environment variable or run these commands from the bridge directory:

    python worker_scratch.py create
    python worker_scratch.py finish <32-character-folder-id>
    python worker_scratch.py sweep

Create prints a new directory under ~/.agent-bridge-scratch. Put only reproducible temporary files there.
Close all writers and verify required outputs and logs elsewhere before finish. Finish renames this directory
immediately. The wrapper sweeps finished directories at startup and hourly after a 24-hour grace period.
The manual sweep respects the same grace period. Unfinished work survives crashes and disconnects.
No project, shared artifact, chat history or system temp directory is selected by age. Do not put links
or mounts inside scratch directories. Locked files are retried on the next pass. Custom clients that do
not run wrapper.py need their own periodic sweep. Existing files outside this area are untouched.
