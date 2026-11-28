/*
 * Accounts: sign-out, password changes, book requests and (for administrators)
 * user management and sign-in settings. Talks to /api/account, /api/requests,
 * /api/users and /api/auth/settings.
 */
(function () {
    'use strict';

    const BASE = (window.APP_BASE || '').replace(/\/+$/, '');
    const account = window.CURRENT_ACCOUNT || null;
    const isAdmin = window.IS_ADMIN !== false;
    const authEnabled = !!window.AUTH_ENABLED;
    const caps = new Set((account && account.capabilities) || []);
    const $ = (id) => document.getElementById(id);

    const ROLE_TEXT = {
        admin: 'Administrator',
        user: 'User',
        guest: 'Guest (browse only)',
    };
    const POLICY_TEXT = {
        unrestricted: 'downloads anything',
        freeleech: 'downloads freeleech, requests the rest',
        approval: 'requests everything',
    };
    const STATUS_BADGES = {
        pending: ['text-bg-warning', 'Waiting for approval'],
        approved: ['text-bg-success', 'Approved'],
        rejected: ['text-bg-secondary', 'Declined'],
        cancelled: ['text-bg-light', 'Cancelled'],
        failed: ['text-bg-danger', 'Failed'],
    };

    function toast(message, type = 'primary') {
        if (typeof showToast === 'function') showToast(message, type);
    }

    function escapeHtml(value) {
        return String(value ?? '').replace(/[&<>"']/g, (c) => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
        }[c]));
    }

    function relativeTime(iso) {
        if (!iso) return 'never';
        const seconds = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
        if (!Number.isFinite(seconds)) return iso;
        if (seconds < 60) return 'just now';
        if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`;
        if (seconds < 86400) return `${Math.floor(seconds / 3600)} h ago`;
        return `${Math.floor(seconds / 86400)} d ago`;
    }

    async function api(path, { method = 'GET', body } = {}) {
        const init = { method, headers: { Accept: 'application/json' } };
        if (body !== undefined) {
            init.headers['Content-Type'] = 'application/json';
            init.body = JSON.stringify(body);
        }
        const response = await fetch(`${BASE}${path}`, init);
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            const error = new Error(data.message || data.error || `Request failed (${response.status})`);
            error.status = response.status;
            error.data = data;
            throw error;
        }
        return data;
    }

    function setBusy(button, busy) {
        if (!button) return;
        if (busy) {
            button.dataset.label = button.innerHTML;
            button.disabled = true;
            button.innerHTML = '<span class="spinner-border spinner-border-sm" aria-hidden="true"></span>';
        } else {
            button.disabled = false;
            if (button.dataset.label) button.innerHTML = button.dataset.label;
        }
    }

    function showError(el, message) {
        if (!el) return;
        el.textContent = message || '';
        el.classList.toggle('d-none', !message);
    }

    // ------------------------------------------------------------------ session expiry
    // Any API call answered with "sign in required" sends the browser to the sign-in page.
    if (authEnabled && typeof window.fetch === 'function') {
        const originalFetch = window.fetch.bind(window);
        let redirecting = false;
        window.fetch = async function (...args) {
            const response = await originalFetch(...args);
            if (response.status === 401 && response.headers.get('X-MouseSearch-Auth') === 'login-required' && !redirecting) {
                redirecting = true;
                const next = window.location.pathname.slice(BASE.length) + window.location.search;
                window.location.href = `${BASE}/login?next=${encodeURIComponent(next || '/')}`;
            }
            return response;
        };
    }

    // ------------------------------------------------------------------ account menu
    function initAccountMenu() {
        const roleEl = $('account-menu-role');
        if (roleEl && account) {
            const policy = account.role === 'user' ? ` · ${POLICY_TEXT[account.download_policy] || ''}` : '';
            roleEl.textContent = `${ROLE_TEXT[account.role] || account.role}${policy}`;
        }

        $('account-logout-button')?.addEventListener('click', async () => {
            try {
                await api('/logout', { method: 'POST' });
            } catch (error) {
                // Signed out server-side either way; go to the sign-in page.
            }
            window.location.href = `${BASE}/login`;
        });

        const form = $('account-password-form');
        form?.addEventListener('submit', async (event) => {
            event.preventDefault();
            const errorEl = $('account-password-error');
            const next = $('account-new-password').value;
            if (next !== $('account-new-password-confirm').value) {
                showError(errorEl, "The new passwords don't match.");
                return;
            }
            const submit = form.querySelector('button[type="submit"]');
            setBusy(submit, true);
            try {
                const data = await api('/api/account/password', {
                    method: 'POST',
                    body: { current_password: $('account-current-password').value, new_password: next },
                });
                form.reset();
                showError(errorEl, '');
                bootstrap.Modal.getOrCreateInstance($('accountPasswordModal')).hide();
                toast(data.message, 'success');
            } catch (error) {
                showError(errorEl, error.message);
            } finally {
                setBusy(submit, false);
            }
        });
    }

    // ------------------------------------------------------------------ hardcover account
    function renderHardcoverStatus(data) {
        const status = $('hardcover-link-status');
        if (!status) return;
        const linked = !!data.linked;
        $('hardcover-link-form').classList.toggle('d-none', linked);
        $('hardcover-unlink-button').classList.toggle('d-none', !linked);
        if (!data.enrichment_enabled) {
            status.textContent = 'Hardcover is turned off on this MouseSearch.';
        } else if (linked) {
            status.innerHTML = `<i class="bi bi-check-circle-fill text-success me-1"></i>Linked to <strong>${escapeHtml(data.username)}</strong>. Your reading statuses show on search results and changes go to your library.`;
        } else if (data.uses_shared) {
            status.textContent = "Not linked: you're using the Hardcover account from Settings. Link your own to keep your library separate.";
        } else {
            status.textContent = 'Not linked: book info still shows, but reading statuses are hidden.';
        }
    }

    function initHardcoverLink() {
        const modal = $('accountHardcoverModal');
        if (!modal) return;
        modal.addEventListener('show.bs.modal', async () => {
            showError($('hardcover-link-error'), '');
            $('hardcover-link-token').value = '';
            try {
                renderHardcoverStatus(await api('/api/account/hardcover'));
            } catch (error) {
                showError($('hardcover-link-error'), error.message);
            }
        });
        $('hardcover-link-form')?.addEventListener('submit', async (event) => {
            event.preventDefault();
            const submit = $('hardcover-link-form').querySelector('button[type="submit"]');
            setBusy(submit, true);
            try {
                const data = await api('/api/account/hardcover', {
                    method: 'POST', body: { token: $('hardcover-link-token').value },
                });
                showError($('hardcover-link-error'), '');
                renderHardcoverStatus(data);
                toast(`${data.message} Search again to see your statuses.`, 'success');
            } catch (error) {
                showError($('hardcover-link-error'), error.message);
            } finally {
                setBusy(submit, false);
            }
        });
        $('hardcover-unlink-button')?.addEventListener('click', async () => {
            try {
                const data = await api('/api/account/hardcover', { method: 'DELETE' });
                renderHardcoverStatus(data);
                toast(data.message, 'success');
            } catch (error) {
                showError($('hardcover-link-error'), error.message);
            }
        });
    }

    // ------------------------------------------------------------------ book requests
    let pendingRequest = null;

    function offerRequest(downloadData, serverResponse, button) {
        if (!$('requestBookModal')) {
            toast((serverResponse && serverResponse.message) || 'Your account cannot download this.', 'warning');
            return;
        }
        if (serverResponse && serverResponse.can_request === false) {
            toast(serverResponse.message, 'warning');
            return;
        }
        pendingRequest = { downloadData, button };
        $('request-book-title').textContent = downloadData.title || 'Unknown title';
        $('request-book-author').textContent = downloadData.author ? `by ${downloadData.author}` : '';
        $('request-book-reason').textContent = (serverResponse && serverResponse.message)
            || 'An administrator will review your request.';
        $('request-book-note').value = '';
        showError($('request-book-error'), '');
        bootstrap.Modal.getOrCreateInstance($('requestBookModal')).show();
    }

    function requestButtonData(button) {
        return {
            id: button.dataset.id,
            title: button.dataset.title,
            author: button.dataset.author,
        };
    }

    function markRequested(torrentId) {
        document.querySelectorAll(`.add-to-client-button[data-id="${CSS.escape(String(torrentId))}"], #detail-download-btn`)
            .forEach((btn) => {
                if (btn.id === 'detail-download-btn' && String(btn.dataset.id) !== String(torrentId)) return;
                if (!btn.dataset.requiresRequest) return;
                btn.innerHTML = '<i class="bi bi-hourglass-split me-1"></i> Requested';
            });
    }

    function resultData(torrentId) {
        const row = document.querySelector(`.result-item[data-torrent-id="${CSS.escape(String(torrentId))}"]`);
        try {
            return row?.dataset.json ? JSON.parse(row.dataset.json) : null;
        } catch (error) {
            return null;
        }
    }

    function initRequestFlow() {
        if (!authEnabled || isAdmin) return;

        // Guests browse only: the details modal's download button is disabled.
        if (!caps.has('request')) {
            $('bookDetailsModal')?.addEventListener('shown.bs.modal', () => {
                const modalBtn = $('detail-download-btn');
                if (!modalBtn) return;
                modalBtn.disabled = true;
                modalBtn.innerHTML = '<i class="bi bi-eye me-1"></i> Browse only';
            });
            return;
        }

        // Buttons the server marked "Request" open the request form directly
        // instead of the download confirmation.
        window.addEventListener('click', (event) => {
            const button = event.target.closest('[data-requires-request="1"]');
            if (!button) return;
            event.preventDefault();
            event.stopImmediatePropagation();
            offerRequest(requestButtonData(button), null, button);
        }, true);

        // The details modal's download button mirrors the list button for that torrent.
        $('bookDetailsModal')?.addEventListener('shown.bs.modal', () => {
            const modalBtn = $('detail-download-btn');
            const torrentId = $('bookDetailsModal').dataset.currentTorrentId;
            if (!modalBtn || !torrentId) return;
            const listBtn = document.querySelector(`.add-to-client-button[data-id="${CSS.escape(torrentId)}"]`);
            const data = resultData(torrentId);
            const needsRequest = data ? !data.can_download : (!caps.has('download') || listBtn?.dataset.requiresRequest === '1');
            if (needsRequest) {
                modalBtn.dataset.requiresRequest = '1';
                modalBtn.dataset.id = torrentId;
                modalBtn.dataset.title = listBtn?.dataset.title || $('detail-title')?.textContent || '';
                modalBtn.dataset.author = listBtn?.dataset.author || $('detail-authors')?.textContent || '';
                modalBtn.innerHTML = '<i class="bi bi-inbox me-1"></i> Request';
            } else if (modalBtn.dataset.requiresRequest) {
                delete modalBtn.dataset.requiresRequest;
                modalBtn.innerHTML = '<i class="bi bi-play-fill me-1"></i> Download';
            }
        });

        $('request-book-form')?.addEventListener('submit', async (event) => {
            event.preventDefault();
            if (!pendingRequest) return;
            const submit = $('request-book-submit');
            setBusy(submit, true);
            try {
                const { downloadData } = pendingRequest;
                const data = await api('/api/requests', {
                    method: 'POST',
                    body: { id: downloadData.id, note: $('request-book-note').value },
                });
                bootstrap.Modal.getOrCreateInstance($('requestBookModal')).hide();
                toast(data.message, 'success');
                markRequested(downloadData.id);
                refreshRequests();
            } catch (error) {
                showError($('request-book-error'), error.message);
            } finally {
                setBusy(submit, false);
            }
        });
    }

    let requestFilter = 'pending';
    let requestsCache = [];

    function downloadBadge(info) {
        if (!info) return '';
        const pct = Math.floor((info.progress || 0) * 100);
        if (pct >= 100) return '<span class="badge text-bg-success ms-1">Downloaded</span>';
        return `<span class="badge text-bg-info ms-1">Downloading ${pct}%</span>`;
    }

    function renderRequests(items, torrentInfo = {}) {
        const list = $('requests-list');
        const empty = $('requests-empty');
        if (!list) return;
        if (!items.length) {
            list.innerHTML = '';
            empty.textContent = requestFilter === 'pending'
                ? (isAdmin ? 'No requests are waiting for you.' : "You don't have any pending requests.")
                : 'No requests yet.';
            empty.classList.remove('d-none');
            return;
        }
        empty.classList.add('d-none');
        list.innerHTML = items.map((item) => {
            const [badgeClass, badgeText] = STATUS_BADGES[item.status] || ['text-bg-secondary', item.status];
            const who = isAdmin ? `<span class="fw-semibold">${escapeHtml(item.username)}</span> · ` : '';
            const free = item.is_free ? '<span class="badge text-bg-success-subtle text-success-emphasis ms-1">Freeleech</span>' : '';
            const note = item.note ? `<div class="small mt-1"><i class="bi bi-chat-left-text me-1"></i>${escapeHtml(item.note)}</div>` : '';
            const decision = item.decision_note ? `<div class="small mt-1 text-body-secondary"><i class="bi bi-reply me-1"></i>${escapeHtml(item.decision_note)}</div>` : '';
            const progress = item.status === 'approved' && item.torrent_hash ? downloadBadge(torrentInfo[item.torrent_hash]) : '';
            let actions = '';
            if (item.status === 'pending') {
                if (isAdmin) {
                    actions = `
                        <div class="d-flex flex-wrap gap-2 mt-2">
                          <button type="button" class="btn btn-sm btn-success" data-request-action="approve" data-id="${item.id}">
                            <i class="bi bi-check-lg me-1"></i>Approve &amp; download</button>
                          ${item.is_free ? '' : `<button type="button" class="btn btn-sm btn-outline-warning" data-request-action="approve-wedge" data-id="${item.id}" title="Spend a freeleech wedge on it">
                            <i class="bi bi-ticket-perforated me-1"></i>Approve with wedge</button>`}
                          <button type="button" class="btn btn-sm btn-outline-secondary" data-request-action="reject" data-id="${item.id}">Decline</button>
                        </div>`;
                } else if (item.mine) {
                    actions = `<div class="mt-2"><button type="button" class="btn btn-sm btn-outline-secondary" data-request-action="cancel" data-id="${item.id}">Cancel request</button></div>`;
                }
            } else if (isAdmin) {
                actions = `<div class="mt-2"><button type="button" class="btn btn-sm btn-link text-body-secondary p-0" data-request-action="delete" data-id="${item.id}">Remove from list</button></div>`;
            }
            return `
                <div class="request-item p-3">
                  <div class="d-flex justify-content-between gap-2">
                    <a href="#book=${encodeURIComponent(item.torrent_id)}" class="fw-semibold link-body-emphasis request-book-link"
                       data-open-book="${escapeHtml(item.torrent_id)}" data-title="${escapeHtml(item.title)}"
                       title="Show book details">${escapeHtml(item.title || `Torrent ${item.torrent_id}`)}<i class="bi bi-box-arrow-up-right small ms-1 opacity-50"></i></a>
                    <div class="text-nowrap"><span class="badge ${badgeClass}">${escapeHtml(badgeText)}</span>${progress}</div>
                  </div>
                  <div class="small text-body-secondary">${escapeHtml(item.author)}${item.size ? ` · ${escapeHtml(item.size)}` : ''}${free}</div>
                  <div class="small text-body-secondary">${who}requested ${escapeHtml(relativeTime(item.created_at))}${item.decided_at && item.status !== 'pending' ? ` · ${escapeHtml(item.status)} ${escapeHtml(relativeTime(item.decided_at))}` : ''}</div>
                  ${note}${decision}${actions}
                </div>`;
        }).join('');
    }

    function updatePendingBadge(count) {
        const badge = $('requests-pending-badge');
        if (!badge) return;
        badge.textContent = String(count || 0);
        badge.classList.toggle('d-none', !count);
    }

    async function refreshRequests() {
        if (!authEnabled || !caps.has('request')) return;
        try {
            const query = requestFilter ? `?status=${encodeURIComponent(requestFilter)}` : '';
            const data = await api(`/api/requests${query}`);
            requestsCache = data.requests || [];
            updatePendingBadge(data.pending_count);
            const hashes = requestsCache.filter((r) => r.status === 'approved' && r.torrent_hash).map((r) => r.torrent_hash);
            let torrentInfo = {};
            if (hashes.length) {
                try {
                    torrentInfo = (await api('/client/info/batch', { method: 'POST', body: { hashes } })).torrents || {};
                } catch (error) {
                    torrentInfo = {};
                }
            }
            renderRequests(requestsCache, torrentInfo);
        } catch (error) {
            const list = $('requests-list');
            if (list) list.innerHTML = `<div class="p-3 small text-danger">${escapeHtml(error.message)}</div>`;
        }
    }

    async function handleRequestAction(button) {
        const id = button.dataset.id;
        const action = button.dataset.requestAction;
        let path = `/api/requests/${id}/${action}`;
        let method = 'POST';
        const body = {};
        if (action === 'approve-wedge') {
            path = `/api/requests/${id}/approve`;
            body.use_personal_freeleech = true;
        } else if (action === 'reject') {
            const note = window.prompt('Reason for declining (optional, shown to the requester):', '');
            if (note === null) return;
            body.note = note;
        } else if (action === 'delete') {
            path = `/api/requests/${id}`;
            method = 'DELETE';
        }
        setBusy(button, true);
        try {
            const data = await api(path, { method, body });
            toast(data.message, 'success');
        } catch (error) {
            toast(error.message, 'danger');
        } finally {
            setBusy(button, false);
            refreshRequests();
        }
    }

    async function openRequestedBook(torrentId, title) {
        bootstrap.Offcanvas.getOrCreateInstance($('requestsOffcanvas')).hide();
        if (typeof window.MouseSearchOpenBook !== 'function') return;
        const found = await window.MouseSearchOpenBook(torrentId, { title });
        if (!found) toast("Couldn't find that book on MyAnonaMouse anymore.", 'warning');
    }

    function initRequestsPanel() {
        const offcanvas = $('requestsOffcanvas');
        if (!offcanvas) return;
        offcanvas.addEventListener('show.bs.offcanvas', refreshRequests);
        $('requests-filter')?.addEventListener('click', (event) => {
            const tab = event.target.closest('[data-status]');
            if (!tab) return;
            requestFilter = tab.dataset.status;
            $('requests-filter').querySelectorAll('.nav-link').forEach((el) => el.classList.toggle('active', el === tab));
            refreshRequests();
        });
        $('requests-list')?.addEventListener('click', (event) => {
            const bookLink = event.target.closest('[data-open-book]');
            if (bookLink) {
                event.preventDefault();
                openRequestedBook(bookLink.dataset.openBook, bookLink.dataset.title);
                return;
            }
            const button = event.target.closest('[data-request-action]');
            if (button) handleRequestAction(button);
        });
        window.addEventListener('mousesearch:event', (event) => {
            const data = event.detail || {};
            if (data.event === 'book-request') refreshRequests();
        });
        refreshRequests();
    }

    // ------------------------------------------------------------------ administration
    let usersData = { users: [], roles: [], download_policies: [], current_user_id: null };
    let authSettings = null;

    function fillSelect(select, options, value) {
        if (!select) return;
        select.innerHTML = options.map((opt) => `<option value="${escapeHtml(opt.id)}">${escapeHtml(opt.label)}</option>`).join('');
        if (value !== undefined) select.value = value;
    }

    function webhookExample(token) {
        const origin = `${window.location.origin}${BASE}`;
        return `curl -X POST "${origin}/organize/%I?token=${token || '<token>'}"`;
    }

    function renderAuthSettings(payload) {
        authSettings = payload;
        const s = payload.settings;
        $('auth-enabled-switch').checked = !!s.AUTH_ENABLED;
        $('auth-enable-fields').classList.add('d-none');
        $('auth-status-line').textContent = s.AUTH_ENABLED
            ? `On: everyone signs in. ${payload.user_count} account(s), ${payload.admin_count} administrator(s).`
            : 'Off: anyone who can reach MouseSearch can use it, including all settings.';
        $('auth-session-days').value = s.AUTH_SESSION_DAYS;
        fillSelect($('auth-default-policy'), payload.download_policies, s.AUTH_DEFAULT_DOWNLOAD_POLICY);
        $('auth-proxy-enabled').checked = !!s.AUTH_PROXY_ENABLED;
        $('auth-proxy-header').value = s.AUTH_PROXY_HEADER || 'Remote-User';
        $('auth-proxy-networks').value = s.AUTH_PROXY_TRUSTED_NETWORKS || '';
        $('auth-proxy-auto-create').checked = !!s.AUTH_PROXY_AUTO_CREATE;
        $('auth-proxy-logout-url').value = s.AUTH_PROXY_LOGOUT_URL || '';
        $('auth-trusted-origins').value = s.AUTH_TRUSTED_ORIGINS || '';
        $('auth-proxy-address-hint').textContent = payload.your_address
            ? `This browser's requests reach MouseSearch from ${payload.your_address}. If that is your reverse proxy, list it above.`
            : '';
        $('auth-webhook-example').value = s.AUTH_WEBHOOK_TOKEN ? webhookExample(s.AUTH_WEBHOOK_TOKEN) : 'Created when sign-in is turned on.';
        $('auth-webhook-header-name').textContent = payload.webhook_header;
    }

    function renderUsers() {
        const body = $('users-table-body');
        if (!body) return;
        const users = usersData.users || [];
        $('users-table').classList.toggle('d-none', !users.length);
        $('users-empty').classList.toggle('d-none', !!users.length);
        body.innerHTML = users.map((user) => {
            const you = user.id === usersData.current_user_id ? ' <span class="badge text-bg-primary">you</span>' : '';
            const disabled = user.enabled ? '' : ' <span class="badge text-bg-secondary">disabled</span>';
            const access = user.role === 'user'
                ? `${ROLE_TEXT.user}: ${POLICY_TEXT[user.download_policy] || user.download_policy}`
                : ROLE_TEXT[user.role] || user.role;
            const signIn = [user.has_password ? 'password' : null, ...(user.identities || []).map((i) => `proxy: ${i.subject}`)]
                .filter(Boolean).join(', ') || 'no sign-in method';
            const hardcover = user.hardcover_linked
                ? `<div class="small text-body-secondary"><img src="${BASE}/static/icons/hardcover.png" alt="" class="settings-menu-icon me-1">Hardcover: ${escapeHtml(user.hardcover_username)}</div>`
                : '';
            return `
                <tr>
                  <td>
                    <div class="fw-semibold">${escapeHtml(user.display_name || user.username)}${you}${disabled}</div>
                    <div class="small text-body-secondary">${escapeHtml(user.username)} · ${escapeHtml(signIn)} · last sign-in ${escapeHtml(relativeTime(user.last_login_at))}</div>
                    ${hardcover}
                  </td>
                  <td class="small">${escapeHtml(access)}</td>
                  <td class="text-end"><button type="button" class="btn btn-sm btn-outline-secondary" data-user-edit="${user.id}">Edit</button></td>
                </tr>`;
        }).join('');
    }

    async function loadAdminData() {
        try {
            const [settings, users] = await Promise.all([api('/api/auth/settings'), api('/api/users')]);
            usersData = users;
            renderAuthSettings(settings);
            renderUsers();
        } catch (error) {
            $('auth-settings-message').textContent = error.message;
            $('auth-settings-message').className = 'small text-center mt-2 text-danger';
        }
    }

    function updateRoleHelp() {
        const role = $('user-edit-role').value;
        $('user-edit-policy').disabled = role !== 'user';
        $('user-edit-role-help').textContent = {
            admin: 'Full access, including settings, users and spending bonus points.',
            user: 'Searches and downloads according to the download setting; can request anything else.',
            guest: 'Can search and browse only.',
        }[role] || '';
    }

    function openUserEditor(user) {
        const isNew = !user;
        $('userEditModalLabel').textContent = isNew ? 'Add user' : `Edit ${user.username}`;
        $('user-edit-id').value = isNew ? '' : user.id;
        $('user-edit-username').value = isNew ? '' : user.username;
        $('user-edit-display-name').value = isNew ? '' : (user.display_name || '');
        fillSelect($('user-edit-role'), usersData.roles, isNew ? 'user' : user.role);
        fillSelect($('user-edit-policy'), usersData.download_policies,
            isNew ? (authSettings?.settings.AUTH_DEFAULT_DOWNLOAD_POLICY || 'approval') : user.download_policy);
        $('user-edit-password').value = '';
        $('user-edit-password-label').textContent = isNew ? 'Password' : 'New password (leave blank to keep)';
        $('user-edit-password-help').textContent = isNew
            ? 'At least 8 characters. Can be left blank for proxy-only accounts.'
            : 'Setting a password signs this user out of their other devices.';
        $('user-edit-proxy-subject').value = '';
        $('user-edit-identities').innerHTML = (user?.identities || []).map((i) => `
            <span class="badge text-bg-light border me-1">proxy: ${escapeHtml(i.subject)}
              <button type="button" class="btn btn-link btn-sm p-0 ms-1 align-baseline" data-unlink-subject="${escapeHtml(i.subject)}" aria-label="Unlink">×</button>
            </span>`).join('');
        renderUserHardcover(isNew ? null : user);
        $('user-edit-enabled').checked = isNew ? true : !!user.enabled;
        const isSelf = !isNew && user.id === usersData.current_user_id;
        $('user-edit-enabled-row').classList.toggle('d-none', isNew || isSelf);
        $('user-edit-delete').classList.toggle('d-none', isNew || isSelf);
        $('user-edit-signout').classList.toggle('d-none', isNew);
        showError($('user-edit-error'), '');
        updateRoleHelp();
        bootstrap.Modal.getOrCreateInstance($('userEditModal')).show();
    }

    function renderUserHardcover(user) {
        const status = $('user-edit-hardcover-status');
        if (!status) return;
        const linked = !!user?.hardcover_linked;
        status.innerHTML = linked
            ? `Linked to <strong>${escapeHtml(user.hardcover_username)}</strong>.`
            : 'Not linked to Hardcover.';
        $('user-edit-hardcover-token').value = '';
        $('user-edit-hardcover-token').placeholder = linked ? 'Paste a new token to replace it' : 'Hardcover API token';
        $('user-edit-hardcover-unlink').classList.toggle('d-none', !linked);
    }

    async function saveUserHardcover(id) {
        const tokenInput = $('user-edit-hardcover-token');
        const token = tokenInput ? tokenInput.value.trim() : '';
        if (!token) return null;
        const data = await api(`/api/users/${id}/hardcover`, { method: 'POST', body: { token } });
        renderUserHardcover({ hardcover_linked: true, hardcover_username: data.hardcover_username });
        return data;
    }

    async function saveUser(event) {
        event.preventDefault();
        const id = $('user-edit-id').value;
        const save = $('user-edit-save');
        const errorEl = $('user-edit-error');
        const password = $('user-edit-password').value;
        const proxySubject = $('user-edit-proxy-subject').value.trim();
        const fields = {
            username: $('user-edit-username').value.trim(),
            display_name: $('user-edit-display-name').value.trim(),
            role: $('user-edit-role').value,
            download_policy: $('user-edit-policy').value,
        };
        setBusy(save, true);
        try {
            if (!id) {
                const data = await api('/api/users', { method: 'POST', body: { ...fields, password, proxy_subject: proxySubject } });
                // From here on the modal edits the new account, so a failed
                // Hardcover link can be retried without creating it twice.
                $('user-edit-id').value = data.user.id;
                $('userEditModalLabel').textContent = `Edit ${data.user.username}`;
                $('user-edit-password').value = '';
                $('user-edit-proxy-subject').value = '';
                await saveUserHardcover(data.user.id);
                toast(data.message, 'success');
            } else {
                if (!$('user-edit-enabled-row').classList.contains('d-none')) fields.enabled = $('user-edit-enabled').checked;
                await api(`/api/users/${id}`, { method: 'PATCH', body: fields });
                if (password) await api(`/api/users/${id}/password`, { method: 'POST', body: { password } });
                if (proxySubject) await api(`/api/users/${id}/identities`, { method: 'POST', body: { subject: proxySubject } });
                await saveUserHardcover(id);
                toast(`Saved ${fields.username}.`, 'success');
            }
            bootstrap.Modal.getOrCreateInstance($('userEditModal')).hide();
            loadAdminData();
        } catch (error) {
            showError(errorEl, error.message);
            loadAdminData();
        } finally {
            setBusy(save, false);
        }
    }

    async function saveAuthSettings() {
        const button = $('auth-settings-save');
        const message = $('auth-settings-message');
        const wantEnabled = $('auth-enabled-switch').checked;
        const body = {
            AUTH_SESSION_DAYS: $('auth-session-days').value,
            AUTH_DEFAULT_DOWNLOAD_POLICY: $('auth-default-policy').value,
            AUTH_PROXY_ENABLED: $('auth-proxy-enabled').checked,
            AUTH_PROXY_HEADER: $('auth-proxy-header').value,
            AUTH_PROXY_TRUSTED_NETWORKS: $('auth-proxy-networks').value,
            AUTH_PROXY_AUTO_CREATE: $('auth-proxy-auto-create').checked,
            AUTH_PROXY_LOGOUT_URL: $('auth-proxy-logout-url').value,
            AUTH_TRUSTED_ORIGINS: $('auth-trusted-origins').value,
        };
        const wasEnabled = !!authSettings?.settings.AUTH_ENABLED;
        if (wantEnabled !== wasEnabled) {
            if (!wantEnabled && !window.confirm('Turn off sign-in? Anyone who can reach MouseSearch will have full access again.')) {
                return;
            }
            body.AUTH_ENABLED = wantEnabled;
            if (wantEnabled) {
                body.admin_username = $('auth-admin-username').value.trim();
                body.admin_password = $('auth-admin-password').value;
            }
        }
        setBusy(button, true);
        try {
            const data = await api('/api/auth/settings', { method: 'POST', body });
            message.textContent = data.message;
            message.className = 'small text-center mt-2 text-success';
            if (wantEnabled !== wasEnabled) {
                // The page's menus depend on whether sign-in is on.
                window.location.reload();
                return;
            }
            renderAuthSettings(data);
        } catch (error) {
            message.textContent = error.message;
            message.className = 'small text-center mt-2 text-danger';
        } finally {
            setBusy(button, false);
        }
    }

    function initAdmin() {
        const pane = $('users-pane');
        if (!pane || !isAdmin) return;

        // These controls are not part of the settings form: keep them from
        // marking it unsaved or submitting it with Enter.
        ['input', 'change'].forEach((type) => pane.addEventListener(type, (event) => event.stopPropagation()));
        pane.addEventListener('keydown', (event) => {
            if (event.key === 'Enter' && event.target.tagName === 'INPUT') event.preventDefault();
        });

        const tab = $('users-tab');
        const footer = $('save-settings-button')?.parentElement;
        tab?.addEventListener('shown.bs.tab', () => {
            footer?.classList.add('d-none');
            loadAdminData();
        });
        document.querySelectorAll('#settingTabs [data-bs-toggle="tab"]').forEach((other) => {
            if (other !== tab) other.addEventListener('shown.bs.tab', () => footer?.classList.remove('d-none'));
        });

        $('auth-enabled-switch').addEventListener('change', (event) => {
            const turningOn = event.target.checked && !authSettings?.settings.AUTH_ENABLED;
            $('auth-enable-fields').classList.toggle('d-none', !turningOn);
            if (turningOn) {
                const admin = (usersData.users || []).find((u) => u.role === 'admin');
                if (admin && !$('auth-admin-username').value) $('auth-admin-username').value = admin.username;
                $('auth-admin-username').focus();
            }
        });
        $('auth-settings-save').addEventListener('click', saveAuthSettings);
        $('auth-webhook-copy').addEventListener('click', async () => {
            try {
                await navigator.clipboard.writeText($('auth-webhook-example').value);
                toast('Copied.', 'success');
            } catch (error) {
                $('auth-webhook-example').select();
            }
        });
        $('auth-webhook-regenerate').addEventListener('click', async () => {
            if (!window.confirm('Create a new webhook token? Torrent-client hooks using the old one will stop working.')) return;
            try {
                renderAuthSettings(await api('/api/auth/settings', { method: 'POST', body: { regenerate_webhook_token: true } }));
                toast('New webhook token created.', 'success');
            } catch (error) {
                toast(error.message, 'danger');
            }
        });

        $('users-add-button').addEventListener('click', () => openUserEditor(null));
        $('users-table-body').addEventListener('click', (event) => {
            const button = event.target.closest('[data-user-edit]');
            if (!button) return;
            const user = usersData.users.find((u) => String(u.id) === button.dataset.userEdit);
            if (user) openUserEditor(user);
        });

        $('user-edit-form')?.addEventListener('submit', saveUser);
        $('user-edit-role')?.addEventListener('change', updateRoleHelp);
        $('user-edit-delete')?.addEventListener('click', async () => {
            const id = $('user-edit-id').value;
            const name = $('user-edit-username').value;
            if (!window.confirm(`Delete ${name}? Their requests stay in the list.`)) return;
            try {
                const data = await api(`/api/users/${id}`, { method: 'DELETE' });
                toast(data.message, 'success');
                bootstrap.Modal.getOrCreateInstance($('userEditModal')).hide();
                loadAdminData();
            } catch (error) {
                showError($('user-edit-error'), error.message);
            }
        });
        $('user-edit-hardcover-unlink')?.addEventListener('click', async () => {
            try {
                const data = await api(`/api/users/${$('user-edit-id').value}/hardcover`, { method: 'DELETE' });
                renderUserHardcover(null);
                toast(data.message, 'success');
                loadAdminData();
            } catch (error) {
                showError($('user-edit-error'), error.message);
            }
        });
        $('user-edit-signout')?.addEventListener('click', async () => {
            try {
                const data = await api(`/api/users/${$('user-edit-id').value}/sessions/revoke`, { method: 'POST' });
                toast(data.message, 'success');
            } catch (error) {
                showError($('user-edit-error'), error.message);
            }
        });
        $('user-edit-identities')?.addEventListener('click', async (event) => {
            const button = event.target.closest('[data-unlink-subject]');
            if (!button) return;
            try {
                await api(`/api/users/${$('user-edit-id').value}/identities`, {
                    method: 'DELETE', body: { subject: button.dataset.unlinkSubject },
                });
                button.closest('.badge')?.remove();
                loadAdminData();
            } catch (error) {
                showError($('user-edit-error'), error.message);
            }
        });
    }

    window.MouseSearchRequests = { offerRequest, refresh: refreshRequests };

    document.addEventListener('DOMContentLoaded', () => {
        initAccountMenu();
        initHardcoverLink();
        initRequestFlow();
        initRequestsPanel();
        initAdmin();
    });
})();
