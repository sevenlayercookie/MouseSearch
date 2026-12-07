/*
 * Account health (administrators): the MyAnonaMouse snatch breakdown, unsatisfied
 * torrents and hit & run risks, connected clients and where wedges and gifts went.
 * Talks to /mam/account-health.
 */
(function () {
    'use strict';

    const BASE = (window.APP_BASE || '').replace(/\/+$/, '');
    const $ = (id) => document.getElementById(id);
    const STALE_MS = 5 * 60 * 1000;
    let loadedAt = 0;
    let loading = false;
    const openLists = new Set();  // collapsible lists stay open across refreshes
    let latest = null;  // the last answer, for the remove confirmations

    const BONUS_TEXT = {
        wedgePF: 'Personal freeleech wedge',
        wedgeGFL: 'Site-wide freeleech wedge',
        giftWedge: 'Wedge gift',
        giftPoints: 'Bonus points gift',
        torrentThanks: 'Thanks',
        millionaires: "Millionaire's Club",
    };

    function escapeHtml(value) {
        return String(value ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    }

    function formatBytes(bytes) {
        const value = Number(bytes) || 0;
        if (!value) return '';
        const gb = value / 1024 ** 3;
        if (gb >= 1000) return `${(gb / 1024).toFixed(1)} TB`;
        if (gb >= 1) return `${gb.toFixed(gb >= 100 ? 0 : 1)} GB`;
        return `${Math.max(1, Math.round(value / 1024 ** 2))} MB`;
    }

    function when(iso) {
        if (!iso) return '';
        const date = new Date(iso);
        return Number.isNaN(date.getTime()) ? '' : date.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
    }

    function ago(iso) {
        const seconds = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
        if (!Number.isFinite(seconds)) return '';
        if (seconds < 90) return 'just now';
        if (seconds < 3600) return `${Math.round(seconds / 60)} min ago`;
        if (seconds < 86400) return `${Math.round(seconds / 3600)} h ago`;
        return `${Math.round(seconds / 86400)} d ago`;
    }

    // +1 for something received, -1 for something spent or given away, 0 when unclear.
    const SPENDING = new Set(['wedgePF', 'wedgeGFL', 'millionaires']);
    function bonusDirection(item) {
        if (SPENDING.has(item.type)) return -1;
        const amount = Number(item.amount) || 0;
        return Math.sign(amount);
    }

    function bonusLine(item) {
        const label = BONUS_TEXT[item.type] || item.type;
        const amount = Number(item.amount) || 0;
        let detail = '';
        if (item.type === 'giftWedge' || item.type === 'giftPoints') {
            const unit = item.type === 'giftWedge' ? (Math.abs(amount) === 1 ? 'wedge' : 'wedges') : 'points';
            const size = Math.abs(amount).toLocaleString();
            detail = amount >= 0 ? `${size} ${unit} from ${escapeHtml(item.other_name || 'someone')}`
                : `${size} ${unit} to ${escapeHtml(item.other_name || 'someone')}`;
        } else if (item.torrent_id) {
            const title = escapeHtml(item.title || `Torrent ${item.torrent_id}`);
            detail = `<a href="#book=${encodeURIComponent(item.torrent_id)}" data-open-book="${escapeHtml(item.torrent_id)}"
                data-title="${escapeHtml(item.title)}" class="link-body-emphasis">${title}</a>`;
        }
        const direction = bonusDirection(item);
        const via = item.via_mousesearch
            ? `<span class="badge text-bg-primary-subtle text-primary-emphasis ms-1">via MouseSearch${item.for_user ? ` · ${escapeHtml(item.for_user)}` : ''}</span>` : '';
        const tint = direction > 0 ? ' bonus-credit' : direction < 0 ? ' bonus-debit' : '';
        return `<li class="list-group-item d-flex justify-content-between gap-2${tint}">
            <span class="min-w-0"><span class="fw-semibold">${escapeHtml(label)}</span>${detail ? ` · ${detail}` : ''}${via}</span>
            <span class="text-body-secondary text-nowrap">${escapeHtml(when(item.at))}</span></li>`;
    }

    function capitalize(text) {
        const value = String(text || '');
        return value.charAt(0).toUpperCase() + value.slice(1);
    }

    function torrentLink(item) {
        const title = escapeHtml(item.title || `Torrent ${item.torrent_id}`);
        return item.torrent_id ? `<a href="#book=${encodeURIComponent(item.torrent_id)}" data-open-book="${escapeHtml(item.torrent_id)}"
            data-title="${escapeHtml(item.title)}" data-hash="${escapeHtml(item.hash || '')}" class="link-body-emphasis fw-semibold">${title}</a>` : `<span class="fw-semibold">${title}</span>`;
    }

    // MAM's own figures: seeding time and deadline once finished, how far along before that.
    function progressText(item) {
        if (!item.finished) return `${item.percent_done}% downloaded`;
        return `seeded ${item.seeded_hours} of 72 hours${item.deadline ? ` · seed by ${escapeHtml(when(item.deadline))}` : ''}`;
    }

    // Seeding here or in another client (MAM has heard from it lately).
    function isSeeding(item) {
        return item.finished && (item.status === 'seeding' || item.status === 'elsewhere');
    }

    const STATUS_TONE = { seeding: 'text-success', elsewhere: 'text-success', downloading: 'text-primary', queued: 'text-body-secondary' };

    // One unsatisfied torrent; those not seeding or downloading are tinted and can be dismissed.
    function unsatLine(item) {
        const atRisk = item.risk && !item.dismissed;
        const tone = item.dismissed ? 'text-body-secondary' : (STATUS_TONE[item.status] || 'text-danger');
        return `<li class="list-group-item d-flex justify-content-between align-items-start gap-2${atRisk ? ' bonus-debit' : ''}">
            <div class="min-w-0">
              <div>${torrentLink(item)}${item.username ? ` <span class="text-body-secondary">for ${escapeHtml(item.username)}</span>` : ''}</div>
              <div class="text-body-secondary"><span class="${tone}">${escapeHtml(capitalize(item.status_text))}</span> · ${progressText(item)}${item.dismissed ? ' · dismissed' : ''}</div>
            </div>
            ${atRisk ? `<button type="button" class="btn btn-sm btn-link text-body-secondary p-0 flex-shrink-0" data-dismiss-risk="${escapeHtml(item.hash)}"
              title="Stop warning about this one">Dismiss</button>` : ''}
          </li>`;
    }

    // A torrent MyAnonaMouse deleted that's still in the client, with buttons to remove it.
    function deletedLine(item) {
        const name = item.title || item.name || item.hash;
        const title = item.torrent_id ? torrentLink({ title: name, torrent_id: item.torrent_id }) : `<span class="fw-semibold">${escapeHtml(name)}</span>`;
        return `<li class="list-group-item bonus-debit">
            <div>${title}${item.username ? ` <span class="text-body-secondary">for ${escapeHtml(item.username)}</span>` : ''}</div>
            <div class="text-danger">Tracker: “${escapeHtml(item.message)}”</div>
            ${item.content_path ? `<div class="text-body-secondary text-break">${escapeHtml(item.content_path)}</div>` : ''}
            <button type="button" class="btn btn-sm btn-outline-danger mt-2" data-remove-deleted="${escapeHtml(item.hash)}">Remove</button>
          </li>`;
    }

    // The Remove dialog: from the client only, or with the files too.
    let removing = null;

    function openRemoveDialog(hash) {
        const item = (latest?.deleted_torrents || []).find((entry) => entry.hash === hash);
        const modal = $('removeTorrentModal');
        if (!item || !modal || !window.bootstrap) return;
        removing = item;
        $('remove-torrent-name').textContent = `“${item.title || item.name || item.hash}”`;
        $('remove-torrent-path').textContent = item.content_path || '';
        $('remove-torrent-error').classList.add('d-none');
        setRemoveBusy(false);
        window.bootstrap.Modal.getOrCreateInstance(modal).show();
    }

    function setRemoveBusy(busy) {
        ['remove-torrent-keep', 'remove-torrent-files'].forEach((id) => { $(id).disabled = busy; });
    }

    async function removeDeleted(deleteFiles) {
        const item = removing;
        if (!item) return;
        const name = item.title || item.name || item.hash;
        setRemoveBusy(true);
        try {
            const response = await fetch(`${BASE}/api/deleted-torrents/${encodeURIComponent(item.hash)}/remove`, {
                method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                body: JSON.stringify({ delete_files: deleteFiles }) });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(data.error || `Couldn't remove it (${response.status}).`);
            window.bootstrap.Modal.getOrCreateInstance($('removeTorrentModal')).hide();
            removing = null;
            window.showToast?.(`Removed “${name}”${deleteFiles ? ' and its files' : ''} from your torrent client.`, 'success');
            await load(true);
        } catch (error) {
            const box = $('remove-torrent-error');
            box.textContent = error.message;
            box.classList.remove('d-none');
            setRemoveBusy(false);
        }
    }

    function render(data) {
        latest = data;
        const alerts = $('mam-health-alerts');
        alerts.innerHTML = (data.alerts || []).map((alert) => `
            <div class="alert alert-${alert.tone === 'danger' ? 'danger' : 'warning'} small py-2 mb-2 d-flex align-items-start gap-2">
              <span class="flex-grow-1"><i class="bi bi-exclamation-triangle-fill me-1"></i>${escapeHtml(alert.text)}</span>
              ${alert.dismissible ? `<button type="button" class="btn btn-sm btn-link text-reset p-0 flex-shrink-0" data-dismiss-alert="${escapeHtml(alert.key)}"
                title="Hide this until MyAnonaMouse reports a new one">Dismiss</button>` : ''}</div>`).join('');

        const unsat = data.unsat || {};
        const pct = unsat.limit ? Math.min(100, Math.round((unsat.count / unsat.limit) * 100)) : 0;
        const barTone = pct >= 80 ? 'bg-danger' : pct >= 50 ? 'bg-warning' : 'bg-success';
        const unsatHtml = unsat.limit ? `
            <div class="mb-3">
              <div class="d-flex justify-content-between small"><span>Unsatisfied torrents</span>
                <span><strong>${unsat.count}</strong> of ${unsat.limit}${unsat.size_bytes ? ` · ${formatBytes(unsat.size_bytes)}` : ''}</span></div>
              <div class="progress" role="progressbar" aria-label="Unsatisfied torrents" aria-valuenow="${unsat.count}" aria-valuemin="0" aria-valuemax="${unsat.limit}" style="height: .5rem">
                <div class="progress-bar ${barTone}" style="width: ${pct}%"></div></div>
            </div>` : '';

        const risks = data.seeding_risks || [];
        // Only the unsatisfied torrents that aren't seeding: those are the ones to look at.
        const listed = Array.isArray(data.unsatisfied) ? data.unsatisfied.filter((item) => !isSeeding(item)) : data.unsatisfied;
        const allSeeding = Array.isArray(listed) && !listed.length && data.unsatisfied.length;
        const unsatListHtml = allSeeding ? `<div class="small text-body-secondary mb-3">All ${data.unsatisfied.length} unsatisfied torrent${data.unsatisfied.length === 1 ? ' is' : 's are'} seeding.</div>`
            : Array.isArray(listed) && listed.length ? `
            <div class="accordion mb-3">
              <div class="accordion-item">
                <h3 class="accordion-header">
                  <button class="accordion-button ${openLists.has('mam-unsat-list') ? '' : 'collapsed'} py-2 small" type="button" data-bs-toggle="collapse"
                    data-bs-target="#mam-unsat-list" aria-expanded="${openLists.has('mam-unsat-list')}" aria-controls="mam-unsat-list">
                    Unsatisfied torrents not seeding
                    <span class="badge rounded-pill ${risks.length ? 'text-bg-danger' : 'text-bg-secondary'} ms-2 me-2">${listed.length}</span>
                  </button>
                </h3>
                <div id="mam-unsat-list" class="accordion-collapse collapse ${openLists.has('mam-unsat-list') ? 'show' : ''}">
                  <ul class="list-group list-group-flush small mam-unsat-list">${listed.map(unsatLine).join('')}</ul>
                </div>
              </div>
            </div>` : listed === null && unsat.count ? '<div class="small text-body-secondary mb-3">The list of unsatisfied torrents isn\'t available right now.</div>' : '';

        const deleted = data.deleted_torrents || [];
        const deletedHtml = deleted.length ? `
            <div class="accordion mb-3">
              <div class="accordion-item">
                <h3 class="accordion-header">
                  <button class="accordion-button ${openLists.has('mam-deleted-list') ? '' : 'collapsed'} py-2 small" type="button" data-bs-toggle="collapse"
                    data-bs-target="#mam-deleted-list" aria-expanded="${openLists.has('mam-deleted-list')}" aria-controls="mam-deleted-list">
                    Deleted from MyAnonaMouse
                    <span class="badge rounded-pill text-bg-danger ms-2 me-2">${deleted.length}</span>
                  </button>
                </h3>
                <div id="mam-deleted-list" class="accordion-collapse collapse ${openLists.has('mam-deleted-list') ? 'show' : ''}">
                  <div class="small text-body-secondary px-3 pt-2">Still in your torrent client. MyAnonaMouse asks you to remove or stop them,
                    then <a href="${escapeHtml(data.recently_deleted_url)}" target="_blank" rel="noopener">acknowledge them on its Recently Deleted page</a>.</div>
                  <ul class="list-group list-group-flush small mam-unsat-list">${deleted.map(deletedLine).join('')}</ul>
                </div>
              </div>
            </div>` : '';

        const shown = (data.groups || []).filter((group) => group.count || ['sSat', 'inactUnsat', 'leeching'].includes(group.key));
        const tiles = shown.map((group) => {
            const tone = group.tone === 'danger' ? 'border-danger bg-danger-subtle text-danger-emphasis'
                : group.tone === 'warning' ? 'border-warning bg-warning-subtle text-warning-emphasis' : '';
            return `<div class="col-6 col-lg-4"><div class="border rounded p-2 h-100 ${tone}">
                <div class="fs-5 fw-semibold lh-1">${group.count}</div>
                <div class="small">${escapeHtml(group.label)}</div>
                ${group.size_bytes ? `<div class="small ${group.tone ? '' : 'text-body-secondary'}">${formatBytes(group.size_bytes)}</div>` : ''}
              </div></div>`;
        }).join('');

        const facts = [];
        if (data.connectable) facts.push(`Connectable: <strong>${escapeHtml(data.connectable)}</strong>`);
        if (data.recently_deleted) {
            facts.push(`<a href="${escapeHtml(data.recently_deleted_url)}" target="_blank" rel="noopener">${data.recently_deleted} recently deleted</a>`);
        }
        if (data.reseed_requests) facts.push(`${data.reseed_requests} reseed request${data.reseed_requests === 1 ? '' : 's'}`);
        if (data.duplicates) facts.push(`${data.duplicates} duplicate peer entr${data.duplicates === 1 ? 'y' : 'ies'}`);

        const clients = (data.clients || []).map((client) => `
            <li class="list-group-item d-flex justify-content-between gap-2">
              <span class="min-w-0"><span class="fw-semibold">${escapeHtml(client.agent || 'Client')}</span>
                <span class="text-body-secondary"> · ${escapeHtml(client.ip)}${client.port ? `:${escapeHtml(client.port)}` : ''}</span></span>
              <span class="text-nowrap">${client.torrents} torrents ·
                ${client.connectable === 'yes' ? '<span class="text-success">connectable</span>' : `<span class="text-danger">${escapeHtml(client.connectable || 'unknown')}</span>`}</span>
            </li>`).join('');

        const trackerMessages = (data.tracker_messages || []).map((entry) => `
            <li class="list-group-item bonus-debit">
              <div class="fw-semibold">“${escapeHtml(entry.message)}”</div>
              <div class="text-body-secondary">${entry.count} torrent${entry.count === 1 ? '' : 's'}${entry.titles?.length ? ` · ${entry.titles.map(escapeHtml).join(', ')}` : ''}</div>
            </li>`).join('');

        const bonus = data.bonus || [];
        const wedgesUsed = bonus.filter((item) => item.type === 'wedgePF' || item.type === 'wedgeGFL');
        const bonusHtml = !data.bonus_available ? '<div class="small text-body-secondary">Wedge and gift history isn\'t available right now.</div>'
            : bonus.length ? `
            <details class="mt-2">
              <summary class="small fw-semibold">Wedges and gifts (${bonus.length} most recent)${wedgesUsed.length ? ` · ${wedgesUsed.length} wedge${wedgesUsed.length === 1 ? '' : 's'} spent` : ''}</summary>
              <ul class="list-group list-group-flush small mt-1 mam-health-bonus">${bonus.map(bonusLine).join('')}</ul>
            </details>` : '<div class="small text-body-secondary">No wedges or gifts yet.</div>';

        $('mam-health-body').classList.remove('text-body-secondary');
        $('mam-health-body').innerHTML = `${deletedHtml}${unsatHtml}${unsatListHtml}
            <div class="row g-2 mb-2">${tiles}</div>
            ${facts.length ? `<div class="small text-body-secondary mb-2">${facts.join(' · ')}</div>` : ''}
            ${clients ? `<div class="small fw-semibold mt-2">Clients MyAnonaMouse sees</div><ul class="list-group list-group-flush small">${clients}</ul>` : ''}
            ${trackerMessages ? `<div class="small fw-semibold mt-2">Tracker messages in your torrent client</div><ul class="list-group small mb-2">${trackerMessages}</ul>` : ''}
            ${bonusHtml}`;
        $('mam-health-updated').textContent = data.summary_at ? `Updated ${ago(data.summary_at)}` : '';
        setHeaderIcon(data.alerts || []);
    }

    // A warning on the MyAnonaMouse accordion button, so problems show while it's closed.
    function setHeaderIcon(alerts) {
        const icon = $('mam-health-icon');
        if (!icon) return;
        if (!alerts.length) {
            icon.classList.add('d-none');
            icon.innerHTML = '';
            return;
        }
        const danger = alerts.some((alert) => alert.tone === 'danger');
        const text = alerts.length === 1 ? alerts[0].text : `${alerts.length} things need attention`;
        icon.innerHTML = `<i class="bi bi-exclamation-triangle-fill ${danger ? 'text-danger' : 'text-warning'}" title="${escapeHtml(text)}"></i>
            <span class="visually-hidden">Account health: ${escapeHtml(text)}</span>`;
        icon.classList.remove('d-none');
    }

    async function load(force = false) {
        if (loading || (!force && Date.now() - loadedAt < STALE_MS)) return;
        loading = true;
        const button = $('mam-health-refresh');
        button.disabled = true;
        if (!loadedAt) $('mam-health-body').innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Checking your account…';
        try {
            const response = await fetch(`${BASE}/mam/account-health${force ? '?refresh=1' : ''}`, { headers: { Accept: 'application/json' } });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
            render(data);
            loadedAt = Date.now();
        } catch (error) {
            $('mam-health-alerts').innerHTML = '';
            $('mam-health-body').innerHTML = `<span class="text-danger">${escapeHtml(error.message)}</span>`;
        } finally {
            loading = false;
            button.disabled = false;
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        const panel = $('mamAccordionCollapse');
        if (!panel || !$('mam-health')) return;
        panel.addEventListener('show.bs.collapse', (event) => { if (event.target === panel) load(); });
        load();  // now, so the accordion button can warn while it's closed
        setInterval(() => { if (!document.hidden) load(); }, 30 * 60 * 1000);
        $('mam-health-refresh').addEventListener('click', () => load(true));
        $('remove-torrent-keep')?.addEventListener('click', () => removeDeleted(false));
        $('remove-torrent-files')?.addEventListener('click', () => removeDeleted(true));
        $('mam-health').addEventListener('shown.bs.collapse', (event) => openLists.add(event.target.id));
        $('mam-health').addEventListener('hidden.bs.collapse', (event) => openLists.delete(event.target.id));
        $('mam-health').addEventListener('click', async (event) => {
            const remove = event.target.closest('[data-remove-deleted]');
            if (remove) {
                openRemoveDialog(remove.dataset.removeDeleted);
                return;
            }
            const dismissAlert = event.target.closest('[data-dismiss-alert]');
            if (dismissAlert) {
                const key = dismissAlert.dataset.dismissAlert;
                dismissAlert.disabled = true;
                try {
                    const response = await fetch(`${BASE}/api/mam-alerts/${encodeURIComponent(key)}`, {
                        method: 'DELETE', headers: { Accept: 'application/json' } });
                    if (!response.ok) throw new Error((await response.json().catch(() => ({}))).error || 'Couldn\'t dismiss it.');
                    if (latest) render({ ...latest, alerts: (latest.alerts || []).filter((alert) => alert.key !== key) });
                } catch (error) {
                    dismissAlert.disabled = false;
                    window.showToast?.(error.message, 'danger');
                }
                return;
            }
            const dismiss = event.target.closest('[data-dismiss-risk]');
            if (dismiss) {
                dismiss.disabled = true;
                try {
                    const response = await fetch(`${BASE}/api/seeding-risks/${encodeURIComponent(dismiss.dataset.dismissRisk)}`, {
                        method: 'DELETE', headers: { Accept: 'application/json' } });
                    if (!response.ok) throw new Error((await response.json().catch(() => ({}))).error || 'Couldn\'t dismiss it.');
                    await load(true);
                } catch (error) {
                    dismiss.disabled = false;
                    window.showToast?.(error.message, 'danger');
                }
                return;
            }
            const link = event.target.closest('[data-open-book]');
            if (!link || typeof window.MouseSearchOpenBook !== 'function') return;
            event.preventDefault();
            await window.MouseSearchOpenBook(link.dataset.openBook, { title: link.dataset.title, hash: link.dataset.hash });
        });
    });
})();
