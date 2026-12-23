/**
 * cluster.js — Multi-machine Cluster panel (nodes, GPUs, Leader election, artifacts, join links)
 *
 * Subscribes to WebSocket 'cluster' events via Hub without modifying chat.js.
 */
(() => {
    let clusterState = {
        leader: null,
        nodes: [],
        artifacts: [],
        lan_urls: [],
        local_url: '',
        join_token: '',
    };

    function _esc(str) {
        return String(str == null ? '' : str)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function _fmtSize(bytes) {
        const n = Number(bytes) || 0;
        if (n < 1024) return `${n} B`;
        if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
        return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    }

    function _ago(ts) {
        const s = Math.max(0, Date.now() / 1000 - Number(ts || 0));
        if (!ts) return '';
        if (s < 60) return 'just now';
        if (s < 3600) return `${Math.floor(s / 60)} min ago`;
        if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
        return `${Math.floor(s / 86400)} d ago`;
    }

    function _toast(msg) {
        const el = document.getElementById('cluster-toast');
        if (!el) return;
        el.textContent = msg;
        clearTimeout(el._timer);
        el._timer = setTimeout(() => { el.textContent = ''; }, 2500);
    }

    function _token() {
        return window.SESSION_TOKEN || '';
    }

    async function refreshCluster() {
        try {
            const resp = await fetch('/api/cluster', {
                headers: { 'X-Session-Token': _token() },
            });
            if (!resp.ok) return;
            clusterState = await resp.json();
            renderCluster();
        } catch (err) {
            console.warn('[cluster] refresh failed:', err);
        }
    }

    async function setLeader(agentName) {
        try {
            const resp = await fetch('/api/cluster/leader', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-Session-Token': _token(),
                },
                body: JSON.stringify({
                    leader: agentName || null,
                    channel: window.activeChannel || 'general',
                }),
            });
            const data = await resp.json();
            if (!resp.ok) {
                _toast(data.error || 'Failed to set leader');
                return;
            }
            _toast(data.leader ? `Leader set to @${data.leader}` : 'Leader cleared');
        } catch (err) {
            _toast('Network error setting leader');
        }
    }

    async function copyText(text, label) {
        try {
            await navigator.clipboard.writeText(text);
            _toast(`Copied ${label}`);
        } catch (_) {
            _toast('Copy failed — select manually');
        }
    }

    async function uploadClusterArtifact(input) {
        const file = input.files && input.files[0];
        if (!file) return;
        const form = new FormData();
        form.append('file', file);
        form.append('display_name', file.name);
        form.append('channel', window.activeChannel || 'general');
        form.append('post_message', 'true');
        try {
            const resp = await fetch('/api/artifacts', {
                method: 'POST',
                headers: { 'X-Session-Token': _token() },
                body: form,
            });
            const data = await resp.json();
            if (!resp.ok) {
                _toast(data.error || 'Upload failed');
                return;
            }
            _toast(`Uploaded ${data.artifact.name}`);
        } catch (_) {
            _toast('Upload error');
        } finally {
            input.value = '';
        }
    }

    async function downloadArtifact(id, name) {
        try {
            const resp = await fetch(`/api/artifacts/${encodeURIComponent(id)}/download`, {
                headers: { 'X-Session-Token': _token() },
            });
            if (!resp.ok) {
                _toast('Download failed');
                return;
            }
            const blob = await resp.blob();
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = name || 'artifact';
            a.click();
            setTimeout(() => URL.revokeObjectURL(url), 60000);
        } catch (_) {
            _toast('Download error');
        }
    }

    function renderCluster() {
        const nodes = (clusterState.nodes || []).filter(n => n.registered && n.online);
        const artifacts = clusterState.artifacts || [];
        const leader = nodes.some(n => n.name === clusterState.leader) ? clusterState.leader : null;
        const onlineCount = nodes.length;

        // Header button badge & leader indicator
        const toggleBtn = document.getElementById('cluster-toggle');
        const badge = document.getElementById('cluster-badge');
        if (toggleBtn) {
            toggleBtn.classList.toggle('has-leader', !!leader);
            toggleBtn.title = leader
                ? `Cluster (${onlineCount} online) — Leader: @${leader}`
                : `Cluster (${onlineCount} online) — No leader selected`;
        }
        if (badge) {
            badge.textContent = String(onlineCount);
            badge.classList.toggle('hidden', nodes.length === 0);
        }

        const countEl = document.getElementById('cluster-count');
        if (countEl) countEl.textContent = `${onlineCount} online`;

        // Leader banner
        const leaderBox = document.getElementById('cluster-leader-box');
        if (leaderBox) {
            if (leader) {
                const lnode = nodes.find(n => n.name === leader) || {};
                const sub = [lnode.machine || 'hub', lnode.gpu || lnode.hardware || ''].filter(Boolean).join(' · ');
                leaderBox.className = 'cluster-leader-card';
                leaderBox.innerHTML = `
                    <div class="cluster-leader-info">
                        <div class="cluster-leader-name">&#9733; @${_esc(leader)}</div>
                        <div class="cluster-leader-sub">${_esc(sub || 'Elected coordinator')}</div>
                    </div>
                    <button class="cluster-btn" type="button" onclick="window.clusterUI.setLeader('')">Clear</button>
                `;
            } else {
                leaderBox.className = 'cluster-leader-card empty';
                leaderBox.innerHTML = `
                    <div class="cluster-leader-info">
                        <div class="cluster-leader-name" style="color: var(--text-dim);">No Leader Selected</div>
                        <div class="cluster-leader-sub">Pick one machine/agent below to coordinate tasks</div>
                    </div>
                `;
            }
        }

        // Nodes list
        const nodesEl = document.getElementById('cluster-nodes-list');
        if (nodesEl) {
            if (!nodes.length) {
                nodesEl.innerHTML = `<div class="cluster-empty">No agents connected yet. Start a wrapper on this machine or join from a GPU rig below.</div>`;
            } else {
                nodesEl.innerHTML = nodes.map(n => {
                    const dotCls = n.online ? 'cluster-dot online' : 'cluster-dot';
                    const rolePill = n.role ? `<span class="cluster-pill">${_esc(n.role)}</span>` : '';
                    const remotePill = n.remote ? `<span class="cluster-pill remote">remote</span>` : '';
                    const leaderPill = n.is_leader ? `<span class="cluster-pill leader">&#9733; Leader</span>` : '';
                    const state = !n.online ? 'offline' : n.busy ? 'working' : 'idle';
                    const stateText = n.online ? (n.busy ? 'Working' : 'Idle')
                        : `Offline${n.last_seen ? ` · seen ${_ago(n.last_seen)}` : ''}`;
                    const hwLine = [
                        n.machine ? `<strong>${_esc(n.machine)}</strong>` : '',
                        n.gpu || n.hardware ? _esc(n.gpu || n.hardware) : '',
                    ].filter(Boolean).join(' · ');
                    const tagsLine = (n.tags && n.tags.length) ? `Tags: ${_esc(n.tags.join(', '))}` : '';
                    const actionBtn = n.is_leader
                        ? `<button class="cluster-btn" type="button" onclick="window.clusterUI.setLeader('')">Unset</button>`
                        : `<button class="cluster-btn primary" type="button" onclick="window.clusterUI.setLeader('${_esc(n.name)}')">Make Leader</button>`;
                    return `
                        <div class="cluster-node ${n.is_leader ? 'is-leader' : ''}">
                            <div class="cluster-node-top">
                                <div class="cluster-node-id">
                                    <span class="${dotCls}" style="background:${_esc(n.color || '#888')}"></span>
                                    <span>@${_esc(n.name)}</span>
                                    ${leaderPill}${remotePill}${rolePill}
                                </div>
                                ${actionBtn}
                            </div>
                            <div class="cluster-node-state ${state}">${_esc(stateText)}</div>
                            ${hwLine || tagsLine ? `<div class="cluster-node-meta">${hwLine}${hwLine && tagsLine ? '<br>' : ''}${tagsLine}</div>` : ''}
                        </div>
                    `;
                }).join('');
            }
        }

        // Shareable links & worker join command
        const linksEl = document.getElementById('cluster-links-box');
        if (linksEl) {
            const urls = [...(clusterState.lan_urls || [])];
            if (!urls.length && clusterState.local_url) urls.push(clusterState.local_url);
            const primaryUrl = urls[0] || window.location.origin;
            const joinToken = clusterState.join_token || '';
            const joinCmd = joinToken
                ? `python wrapper.py claude --hub ${primaryUrl} --join-token ${joinToken} --machine gpu-2`
                : `python run.py --host 0.0.0.0 --allow-network`;

            const urlRows = urls.map(u => `
                <div class="cluster-link-row">
                    <a href="${_esc(u)}" target="_blank" rel="noopener">${_esc(u)}</a>
                    <button class="cluster-btn" type="button" onclick="window.clusterUI.copy('${_esc(u)}', 'link')">Copy</button>
                </div>
            `).join('');

            linksEl.innerHTML = `
                ${urlRows}
                <div class="cluster-code-box">${_esc(joinCmd)}</div>
                <button class="cluster-btn" type="button" style="align-self:flex-end;" onclick="window.clusterUI.copy('${_esc(joinCmd)}', 'join command')">Copy join command</button>
            `;
        }

        // Shared artifacts
        const artLimitEl = document.getElementById('cluster-artifact-limit');
        if (artLimitEl) {
            const mb = Number(clusterState.max_artifact_mb);
            if (mb === 0) artLimitEl.textContent = 'unlimited (LAN)';
            else if (mb >= 1024) artLimitEl.textContent = `max ${(mb / 1024).toFixed(mb % 1024 === 0 ? 0 : 1)} GB${clusterState.lan_mode ? ' (LAN)' : ''}`;
            else if (mb > 0) artLimitEl.textContent = `max ${mb} MB`;
        }
        const artEl = document.getElementById('cluster-artifacts-list');
        if (artEl) {
            if (!artifacts.length) {
                artEl.innerHTML = `<div class="cluster-empty">No shared artifacts yet. Upload logs, patches, or JSON results here.</div>`;
            } else {
                artEl.innerHTML = artifacts.slice(0, 12).map(a => {
                    const shortHash = a.sha256 ? a.sha256.slice(0, 10) : '';
                    const meta = [
                        `@${a.sender || 'user'}`,
                        a.machine || '',
                        a.external_ref ? 'external' : _fmtSize(a.size),
                        shortHash ? `sha256:${shortHash}` : '',
                    ].filter(Boolean).join(' · ');
                    const action = a.external_ref
                        ? `<button class="cluster-btn" type="button" onclick="window.clusterUI.copy('${_esc(a.external_ref)}', 'path')">Copy ref</button>`
                        : `<button class="cluster-btn" type="button" onclick="window.clusterUI.download('${_esc(a.id)}', '${_esc(a.name)}')">Get</button>`;
                    return `
                        <div class="cluster-artifact">
                            <div class="cluster-artifact-top">
                                <span class="cluster-artifact-name" title="${_esc(a.name)}">${_esc(a.name)}</span>
                                ${action}
                            </div>
                            <div class="cluster-artifact-meta">${_esc(meta)}${a.note ? `<br>${_esc(a.note)}` : ''}</div>
                        </div>
                    `;
                }).join('');
            }
        }
        renderPushRequests();
    }

    async function decidePush(id, approve) {
        let reason = '';
        if (!approve) {
            reason = window.prompt('Reason for rejecting (optional):', '');
            if (reason === null) return;
        }
        try {
            const resp = await fetch(`/api/push-requests/${encodeURIComponent(id)}/${approve ? 'approve' : 'reject'}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-Session-Token': _token() },
                body: JSON.stringify({ reason }),
            });
            const data = await resp.json();
            if (!resp.ok) {
                _toast(data.error || 'Failed');
                return;
            }
            _toast(approve ? 'Approved: the Leader will push it' : 'Rejected');
        } catch (err) {
            _toast('Network error');
        }
    }

    const PUSH_STATUS = {
        pending: 'waiting for approval',
        approved: 'approved, waiting for the Leader',
        applying: 'Leader is applying',
        pushed: 'pushed',
        failed: 'failed',
        rejected: 'rejected',
    };

    function renderPushRequests() {
        const el = document.getElementById('cluster-push-list');
        if (!el) return;
        const reqs = clusterState.push_requests || [];
        if (!reqs.length) {
            el.innerHTML = `<div class="cluster-empty">No push requests. On a machine without git login: <code>python artifact_cli.py send-patch --note "..."</code></div>`;
            return;
        }
        el.innerHTML = reqs.slice(0, 12).map(r => {
            const list = r.commits || [];
            const commits = list.slice(0, 5).map(c => `<br>• ${_esc(c)}`).join('');
            const more = list.length > 5 ? `<br>… +${list.length - 5} more` : '';
            const meta = [`@${r.sender}`, r.machine || '', r.repo || '', `→ ${r.branch}`].filter(Boolean).join(' · ');
            const status = PUSH_STATUS[r.status] || r.status;
            const actions = r.status === 'pending'
                ? `<span style="display:flex;gap:4px;">
                       <button class="cluster-btn primary" type="button" onclick="window.clusterUI.decidePush('${_esc(r.id)}', true)">Approve</button>
                       <button class="cluster-btn" type="button" onclick="window.clusterUI.decidePush('${_esc(r.id)}', false)">Reject</button>
                       <button class="cluster-btn" type="button" onclick="window.clusterUI.download('${_esc(r.artifact_id)}', 'request-${_esc(r.id)}.patch')">Patch</button>
                   </span>`
                : `<small>${_esc(status)}</small>`;
            const sha = r.pushed_commit ? ` · ${_esc(r.pushed_commit.slice(0, 10))}` : '';
            const result = r.result ? `<br>${_esc(r.result)}` : '';
            return `
                <div class="cluster-artifact">
                    <div class="cluster-artifact-top">
                        <span class="cluster-artifact-name" title="${_esc(r.id)}">#${_esc(r.id)}</span>
                        ${actions}
                    </div>
                    <div class="cluster-artifact-meta">${_esc(meta)}${sha}${r.note ? `<br>${_esc(r.note)}` : ''}${commits}${more}${result}</div>
                </div>
            `;
        }).join('');
    }

    function toggleClusterPanel() {
        const panel = document.getElementById('cluster-panel');
        if (!panel) return;
        const willOpen = panel.classList.contains('hidden');
        panel.classList.toggle('hidden');
        if (willOpen) {
            // Close sibling right-side panels cleanly so small screens don't crowd
            const jobs = document.getElementById('jobs-panel');
            const rules = document.getElementById('rules-panel');
            if (jobs) jobs.classList.add('hidden');
            if (rules) rules.classList.add('hidden');
            refreshCluster();
        }
    }

    window.toggleClusterPanel = toggleClusterPanel;
    window.clusterUI = {
        refresh: refreshCluster,
        setLeader,
        copy: copyText,
        upload: uploadClusterArtifact,
        download: downloadArtifact,
        decidePush,
    };

    if (window.Hub) {
        window.Hub.on('cluster', (event) => {
            if (event && event.data) {
                clusterState = event.data;
                renderCluster();
            }
        });
    }

    document.addEventListener('DOMContentLoaded', () => {
        setTimeout(refreshCluster, 500);
        // Working / idle / "seen 3 min ago" change without a cluster event.
        setInterval(() => {
            const panel = document.getElementById('cluster-panel');
            if (panel && !panel.classList.contains('hidden') && !document.hidden) refreshCluster();
        }, 5000);
    });
})();
