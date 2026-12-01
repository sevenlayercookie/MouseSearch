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
        guest: 'Guest (not signed in)',
    };
    const POLICY_TEXT = {
        unrestricted: 'downloads anything',
        freeleech: 'downloads freeleech, requests the rest',
        approval: 'requests everything',
    };
    const PROBLEM_BADGES = {
        pending: ['text-bg-danger', 'Problem reported'],
        resolved: ['text-bg-success', 'Resolved'],
        cancelled: ['text-bg-light', 'Withdrawn'],
    };
    const WISH_BADGES = {
        pending: ['text-bg-info', 'Not on MyAnonaMouse yet'],
        resolved: ['text-bg-success', 'Closed'],
        rejected: ['text-bg-secondary', 'Declined'],
        cancelled: ['text-bg-light', 'Cancelled'],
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
                const settingFirstPassword = !$('account-current-password');
                const data = await api('/api/account/password', {
                    method: 'POST',
                    body: { current_password: $('account-current-password')?.value, new_password: next },
                });
                form.reset();
                showError(errorEl, '');
                bootstrap.Modal.getOrCreateInstance($('accountPasswordModal')).hide();
                toast(data.message, 'success');
                if (settingFirstPassword) {
                    window.location.reload();
                    return;
                }
                loadSecurity();
            } catch (error) {
                showError(errorEl, error.message);
            } finally {
                setBusy(submit, false);
            }
        });
    }

    // ------------------------------------------------------------------ sign-in & security
    const passkeys = window.MouseSearchPasskeys;

    function renderSecurity(data) {
        $('security-password-status').textContent = data.has_password ? 'You have a password.' : 'No password set.';
        $('security-password-button').textContent = data.has_password ? 'Change' : 'Set a password';

        const passkeySection = $('security-passkeys-section');
        passkeySection.classList.toggle('d-none', !data.passkeys_enabled);
        const list = $('security-passkey-list');
        list.innerHTML = (data.passkeys || []).map((item) => `
            <li class="list-group-item px-0 d-flex justify-content-between align-items-center">
              <div>
                <div class="fw-semibold"><i class="bi bi-fingerprint me-1"></i>${escapeHtml(item.name)}</div>
                <div class="small text-body-secondary">Added ${escapeHtml(relativeTime(item.created_at))} · last used ${escapeHtml(relativeTime(item.last_used_at))}${item.synced ? ' · synced' : ''}</div>
              </div>
              <button type="button" class="btn btn-sm btn-outline-danger" data-passkey-remove="${escapeHtml(item.id)}">Remove</button>
            </li>`).join('') || '<li class="list-group-item px-0 small text-body-secondary">No passkeys yet.</li>';
        const reason = passkeys ? passkeys.unavailableReason() : 'Passkeys are unavailable.';
        $('security-passkey-add').disabled = !!reason;
        $('security-passkey-note').textContent = reason;

        const providers = data.providers || [];
        $('security-providers-section').classList.toggle('d-none', !providers.length);
        $('security-provider-list').innerHTML = providers.map((provider) => `
            <li class="list-group-item px-0 d-flex justify-content-between align-items-center">
              <div>
                <div class="fw-semibold"><i class="bi bi-${escapeHtml(provider.icon)} me-1"></i>${escapeHtml(provider.name)}</div>
                <div class="small text-body-secondary">${provider.linked ? `Linked${provider.label ? `: ${escapeHtml(provider.label)}` : ''}` : 'Not linked'}</div>
              </div>
              ${provider.linked
                ? `<button type="button" class="btn btn-sm btn-outline-secondary" data-provider-unlink="${escapeHtml(provider.id)}">Unlink</button>`
                : `<a class="btn btn-sm btn-primary" href="${BASE}/auth/oauth/${encodeURIComponent(provider.id)}/start?intent=link&next=/">Link</a>`}
            </li>`).join('');
    }

    async function loadSecurity() {
        if (!$('accountSecurityModal')) return;
        showError($('security-error'), '');
        try {
            renderSecurity(await api('/api/account/sign-in-methods'));
        } catch (error) {
            showError($('security-error'), error.message);
        }
    }

    async function addPasskey() {
        const button = $('security-passkey-add');
        setBusy(button, true);
        showError($('security-error'), '');
        try {
            const { ceremony, options } = await api('/api/account/passkeys/register/options', { method: 'POST' });
            const credential = await passkeys.create(options);
            const data = await api('/api/account/passkeys/register/verify', {
                method: 'POST', body: { ceremony, credential, name: $('security-passkey-name').value.trim() },
            });
            $('security-passkey-name').value = '';
            toast(data.message, 'success');
            loadSecurity();
        } catch (error) {
            showError($('security-error'), error.name ? passkeys.friendlyError(error) : error.message);
        } finally {
            setBusy(button, false);
        }
    }

    function initSecurity() {
        const modal = $('accountSecurityModal');
        if (!modal) return;
        modal.addEventListener('show.bs.modal', loadSecurity);
        $('security-passkey-add').addEventListener('click', addPasskey);
        $('security-passkey-list').addEventListener('click', async (event) => {
            const button = event.target.closest('[data-passkey-remove]');
            if (!button || !window.confirm('Remove this passkey? You won\'t be able to sign in with it any more.')) return;
            try {
                const data = await api(`/api/account/passkeys/${encodeURIComponent(button.dataset.passkeyRemove)}`, { method: 'DELETE' });
                toast(data.message, 'success');
                loadSecurity();
            } catch (error) {
                showError($('security-error'), error.message);
            }
        });
        $('security-provider-list').addEventListener('click', async (event) => {
            const button = event.target.closest('[data-provider-unlink]');
            if (!button) return;
            try {
                await api(`/api/account/oauth/${encodeURIComponent(button.dataset.providerUnlink)}`, { method: 'DELETE' });
                toast('Unlinked.', 'success');
                loadSecurity();
            } catch (error) {
                showError($('security-error'), error.message);
            }
        });
        $('security-signout-others').addEventListener('click', async () => {
            try {
                const data = await api('/api/account/sessions/revoke', { method: 'POST' });
                toast(data.message, 'success');
            } catch (error) {
                showError($('security-error'), error.message);
            }
        });
    }

    // Messages from redirects (one-time sign-in link, linking an external account).
    function showNotice() {
        const params = new URLSearchParams(window.location.search);
        const notice = params.get('notice');
        if (!notice) return;
        params.delete('notice');
        const query = params.toString();
        history.replaceState(history.state, '', `${window.location.pathname}${query ? `?${query}` : ''}${window.location.hash}`);
        const notices = {
            welcome: ['Welcome! Add a passkey or a password so you can sign in again later.', 'info', true],
            joined: ['Welcome to MouseSearch! Your account is ready. Profile & preferences in the account menu has your settings.', 'success', false],
            'oauth-linked': ['Account linked. You can now sign in with it.', 'success', true],
            'oauth-taken': ['That account is already linked to a different MouseSearch user.', 'warning', true],
        };
        const [message, type, openSecurity] = notices[notice] || [];
        if (!message) return;
        setTimeout(() => toast(message, type), 300);
        if (openSecurity && $('accountSecurityModal')) bootstrap.Modal.getOrCreateInstance($('accountSecurityModal')).show();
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
        openRequestDialog('request', downloadData, button, (serverResponse && serverResponse.message)
            || 'An administrator will review your request.');
    }

    const DIALOG_TEXT = {
        request: {
            heading: '<i class="bi bi-inbox me-2"></i>Request this book',
            label: 'Note for the administrator (optional)',
            submit: 'Send request',
        },
        problem: {
            heading: '<i class="bi bi-flag me-2"></i>Report a problem',
            label: "What's wrong? (required)",
            submit: 'Send report',
        },
    };

    function openRequestDialog(kind, downloadData, button, reason) {
        const text = DIALOG_TEXT[kind];
        pendingRequest = { kind, downloadData, button };
        $('requestBookModalLabel').innerHTML = text.heading;
        $('request-book-note-label').textContent = account?.guest && kind === 'request'
            ? 'Your name, and a note for the administrator (optional)'
            : text.label;
        $('request-book-submit').textContent = text.submit;
        $('request-book-title').textContent = downloadData.title || 'Unknown title';
        $('request-book-author').textContent = downloadData.author ? `by ${downloadData.author}` : '';
        $('request-book-reason').textContent = reason;
        $('request-book-note').value = '';
        $('request-book-note').required = kind === 'problem';
        showError($('request-book-error'), '');
        bootstrap.Modal.getOrCreateInstance($('requestBookModal')).show();
    }

    function offerProblemReport(downloadData) {
        if (!$('requestBookModal')) return;
        openRequestDialog('problem', downloadData, null,
            "Tell your administrator what's wrong, for example the wrong book or edition, missing chapters or poor audio, "
            + 'so they can find a replacement.');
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

        const guest = !!account?.guest;
        const canRequest = caps.has('request');
        const SIGN_IN_HTML = '<i class="bi bi-box-arrow-in-right me-1"></i> Sign in to get this';
        if (guest) {
            // A guest's download button for a book they can't get takes them to sign in.
            window.addEventListener('click', (event) => {
                if (!event.target.closest('#detail-download-btn[data-guest-sign-in="1"]')) return;
                event.preventDefault();
                event.stopImmediatePropagation();
                window.location.href = `${BASE}/login`;
            }, true);
        }

        // Browse only: the details modal's download button becomes a way to sign in.
        if (!canRequest && !caps.has('download')) {
            $('bookDetailsModal')?.addEventListener('shown.bs.modal', () => {
                const modalBtn = $('detail-download-btn');
                if (!modalBtn) return;
                modalBtn.disabled = !guest;
                modalBtn.innerHTML = guest ? SIGN_IN_HTML : '<i class="bi bi-eye me-1"></i> Browse only';
                modalBtn.dataset.guestSignIn = guest ? '1' : '';
            });
            return;
        }

        // Anyone with an account who can request can also report a problem with a book.
        if (caps.has('account')) {
            $('bookDetailsModal')?.addEventListener('shown.bs.modal', () => {
                const link = $('detail-report-problem');
                const torrentId = $('bookDetailsModal').dataset.currentTorrentId;
                if (!link) return;
                link.classList.toggle('d-none', !torrentId);
                link.dataset.id = torrentId || '';
            });
            $('detail-report-problem')?.addEventListener('click', (event) => {
                const torrentId = event.currentTarget.dataset.id;
                if (!torrentId) return;
                const data = resultData(torrentId) || {};
                offerProblemReport({
                    id: torrentId,
                    title: data.title || $('detail-title')?.textContent.trim() || '',
                    author: $('detail-authors')?.textContent.trim() || '',
                });
            });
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
            modalBtn.dataset.guestSignIn = '';
            if (needsRequest && !canRequest) {
                // A guest who may download only some books (freeleech).
                modalBtn.dataset.guestSignIn = '1';
                modalBtn.disabled = false;
                modalBtn.innerHTML = SIGN_IN_HTML;
            } else if (needsRequest) {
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
            const { kind, downloadData } = pendingRequest;
            const note = $('request-book-note').value.trim();
            if (kind === 'problem' && !note) {
                showError($('request-book-error'), "Say what's wrong with this book.");
                return;
            }
            const submit = $('request-book-submit');
            setBusy(submit, true);
            try {
                const data = await api('/api/requests', {
                    method: 'POST',
                    body: { id: downloadData.id, note, kind },
                });
                bootstrap.Modal.getOrCreateInstance($('requestBookModal')).hide();
                toast(data.message, 'success');
                if (kind === 'request') markRequested(downloadData.id);
                refreshRequests();
            } catch (error) {
                showError($('request-book-error'), error.message);
            } finally {
                setBusy(submit, false);
            }
        });
    }

    let requestFilter = 'pending';
    let requestTypeFilter = '';  // MAM main category, '' = every type
    let requestsCache = [];
    let requestsTorrentInfo = {};
    // MyAnonaMouse main categories.
    const MEDIA_TYPES = {
        13: { label: 'Audiobooks', one: 'Audiobook', icon: 'headphones' },
        14: { label: 'E-books', one: 'E-book', icon: 'book' },
        15: { label: 'Musicology', one: 'Musicology', icon: 'music-note-beamed' },
        16: { label: 'Radio', one: 'Radio', icon: 'broadcast' },
    };
    // Administrators pick the torrent-client category when approving.
    let clientCategories = null;  // null = not loaded yet; [] = none / unavailable
    const chosenCategories = {};  // request id -> category, kept across re-renders

    async function loadClientCategories() {
        if (!isAdmin || clientCategories !== null) return;
        try {
            const data = await api('/client/categories');
            clientCategories = Object.values(data || {}).map((c) => c && c.name).filter(Boolean).sort((a, b) => a.localeCompare(b));
        } catch (error) {
            clientCategories = [];
        }
    }

    function defaultCategoryFor(item) {
        // What you set for this requester, else your default for the type of book.
        return item.requester_category || (typeof window.getPreferredClientCategoryForMainCat === 'function'
            && window.getPreferredClientCategoryForMainCat(item.main_cat)) || '';
    }

    function categoryPicker(item) {
        if (!clientCategories || !clientCategories.length) return '';
        const fallback = defaultCategoryFor(item);
        const chosen = item.id in chosenCategories ? chosenCategories[item.id] : fallback;
        const names = clientCategories.includes(chosen) || !chosen ? clientCategories : [chosen, ...clientCategories];
        return `
            <div class="form-floating mt-2 request-category">
              <select class="form-select form-select-sm" id="request-category-${item.id}" data-request-category="${item.id}">
                <option value="">Default${fallback ? ` (${escapeHtml(fallback)})` : ''}</option>
                ${names.map((name) => `<option value="${escapeHtml(name)}" ${name === chosen ? 'selected' : ''}>${escapeHtml(name)}</option>`).join('')}
              </select>
              <label for="request-category-${item.id}">Download to category</label>
            </div>`;
    }

    function downloadBadge(info) {
        if (!info) return '';
        const pct = Math.floor((info.progress || 0) * 100);
        if (pct >= 100) return '<span class="badge text-bg-success ms-1">Downloaded</span>';
        return `<span class="badge text-bg-info ms-1">Downloading ${pct}%</span>`;
    }

    function renderTypeFilter(items) {
        const group = $('requests-type-filter');
        if (!group) return;
        const present = [...new Set(items.map((item) => String(item.main_cat || '')))].filter((cat) => MEDIA_TYPES[cat]).sort();
        // Keep a chosen type visible even when nothing of it is left, so it can be cleared.
        if (requestTypeFilter && !present.includes(requestTypeFilter)) present.push(requestTypeFilter);
        group.classList.toggle('d-none', present.length < 2 && !requestTypeFilter);
        const button = (cat, label, icon) => `
            <button type="button" class="btn btn-outline-secondary${requestTypeFilter === cat ? ' active' : ''}" data-media-type="${cat}"
              aria-pressed="${requestTypeFilter === cat}">${icon ? `<i class="bi bi-${icon} me-1"></i>` : ''}${label}</button>`;
        group.innerHTML = button('', 'All types', '') + present.map((cat) => button(cat, MEDIA_TYPES[cat].label, MEDIA_TYPES[cat].icon)).join('');
    }

    function renderRequests(allItems, torrentInfo = {}) {
        const list = $('requests-list');
        const empty = $('requests-empty');
        if (!list) return;
        renderTypeFilter(allItems);
        const items = requestTypeFilter ? allItems.filter((item) => String(item.main_cat || '') === requestTypeFilter) : allItems;
        if (!items.length) {
            list.innerHTML = '';
            empty.textContent = requestTypeFilter && allItems.length
                ? `No ${MEDIA_TYPES[requestTypeFilter]?.label.toLowerCase() || 'requests'} here.`
                : requestFilter === 'pending'
                    ? (isAdmin ? 'No requests are waiting for you.' : "You don't have any pending requests.")
                    : 'No requests yet.';
            empty.classList.remove('d-none');
            return;
        }
        empty.classList.add('d-none');
        list.innerHTML = items.map((item) => {
            const problem = item.kind === 'problem';
            const wish = item.kind === 'wish';
            const [badgeClass, badgeText] = (problem && PROBLEM_BADGES[item.status])
                || (wish && WISH_BADGES[item.status]) || STATUS_BADGES[item.status] || ['text-bg-secondary', item.status];
            const who = isAdmin ? `<span class="fw-semibold">${escapeHtml(item.username)}</span> · ` : '';
            const free = item.is_free ? '<span class="badge text-bg-success-subtle text-success-emphasis ms-1">Freeleech</span>' : '';
            const type = MEDIA_TYPES[item.main_cat];
            const typeLabel = type ? `<span class="ms-1" title="${type.one}"><i class="bi bi-${type.icon}" aria-hidden="true"></i><span class="visually-hidden">${type.one}</span></span>` : '';
            const note = item.note ? `<div class="small mt-1"><i class="bi bi-chat-left-text me-1"></i>${escapeHtml(item.note)}</div>` : '';
            const decision = item.decision_note ? `<div class="small mt-1 text-body-secondary"><i class="bi bi-reply me-1"></i>${escapeHtml(item.decision_note)}</div>` : '';
            const progress = item.status === 'approved' && item.torrent_hash ? downloadBadge(torrentInfo[item.torrent_hash]) : '';
            let actions = '';
            if (wish && item.status === 'pending') {
                const checked = item.checked_at ? `Last checked ${escapeHtml(relativeTime(item.checked_at))}.` : 'Not checked yet.';
                if (isAdmin) {
                    actions = `
                        <div class="small text-body-secondary mt-1">${checked}</div>
                        <div class="d-flex flex-wrap gap-2 mt-2">
                          <button type="button" class="btn btn-sm btn-outline-primary" data-request-action="check" data-id="${item.id}">
                            <i class="bi bi-arrow-repeat me-1"></i>Check MyAnonaMouse now</button>
                          <button type="button" class="btn btn-sm btn-outline-secondary" data-request-action="search" data-id="${item.id}">
                            <i class="bi bi-search me-1"></i>Search</button>
                          <button type="button" class="btn btn-sm btn-outline-success" data-request-action="resolve" data-id="${item.id}"
                            title="You got it some other way">Close</button>
                          <button type="button" class="btn btn-sm btn-outline-secondary" data-request-action="reject" data-id="${item.id}">Decline</button>
                        </div>`;
                } else if (item.mine) {
                    actions = `<div class="small text-body-secondary mt-1">${checked} MouseSearch keeps looking.</div>
                        <div class="mt-2"><button type="button" class="btn btn-sm btn-outline-secondary" data-request-action="cancel" data-id="${item.id}">Cancel request</button></div>`;
                }
            } else if (problem && item.status === 'pending') {
                if (isAdmin) {
                    actions = `
                        <div class="d-flex flex-wrap gap-2 mt-2">
                          <button type="button" class="btn btn-sm btn-success" data-request-action="resolve" data-id="${item.id}">
                            <i class="bi bi-check2-circle me-1"></i>Mark resolved</button>
                        </div>`;
                } else if (item.mine) {
                    actions = `<div class="mt-2"><button type="button" class="btn btn-sm btn-outline-secondary" data-request-action="cancel" data-id="${item.id}">Withdraw report</button></div>`;
                }
            } else if (!problem && item.status === 'approved' && item.mine && !isAdmin) {
                actions = `<div class="mt-2"><button type="button" class="btn btn-sm btn-link text-body-secondary p-0" data-request-action="report" data-id="${item.id}">
                    <i class="bi bi-flag me-1"></i>Report a problem</button></div>`;
            } else if (item.status === 'pending') {
                if (isAdmin) {
                    actions = `${categoryPicker(item)}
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
            const titleLink = wish
                ? (item.wish?.hardcover_slug
                    ? `<a href="https://hardcover.app/books/${encodeURIComponent(item.wish.hardcover_slug)}" target="_blank" rel="noopener noreferrer"
                         class="fw-semibold link-body-emphasis" title="Open on Hardcover">${escapeHtml(item.title)}<i class="bi bi-box-arrow-up-right small ms-1 opacity-50"></i></a>`
                    : `<span class="fw-semibold">${escapeHtml(item.title)}</span>`)
                : `<a href="#book=${encodeURIComponent(item.torrent_id)}" class="fw-semibold link-body-emphasis request-book-link"
                       data-open-book="${escapeHtml(item.torrent_id)}" data-title="${escapeHtml(item.title)}"
                       title="Show book details">${escapeHtml(item.title || `Torrent ${item.torrent_id}`)}<i class="bi bi-box-arrow-up-right small ms-1 opacity-50"></i></a>`;
            const cover = item.wish?.cover && /^https:\/\//.test(item.wish.cover)
                ? `<img src="${escapeHtml(item.wish.cover)}" alt="" class="wish-cover rounded me-2" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">` : '';
            const foundLater = !wish && item.wish ? '<div class="small text-success mt-1"><i class="bi bi-stars me-1"></i>Found on MyAnonaMouse after it was asked for.</div>' : '';
            const wanted = wish ? (MEDIA_TYPES[item.main_cat]?.one || 'Any format') : '';
            const detailLine = wish
                ? `${escapeHtml(item.author)}${item.wish?.year ? ` · ${escapeHtml(item.wish.year)}` : ''} · ${escapeHtml(wanted)}`
                : `${escapeHtml(item.author)}${item.size ? ` · ${escapeHtml(item.size)}` : ''}${typeLabel}${free}`;
            return `
                <div class="request-item p-3 d-flex">
                  ${cover}<div class="flex-grow-1 min-w-0">
                  <div class="d-flex justify-content-between gap-2">
                    ${titleLink}
                    <div class="text-nowrap"><span class="badge ${badgeClass}">${escapeHtml(badgeText)}</span>${progress}</div>
                  </div>
                  <div class="small text-body-secondary">${detailLine}</div>
                  <div class="small text-body-secondary">${who}${problem ? '<i class="bi bi-flag-fill text-danger me-1"></i>reported a problem' : (wish ? 'asked for it' : 'requested')} ${escapeHtml(relativeTime(item.created_at))}${item.decided_at && item.status !== 'pending' ? ` · ${escapeHtml(item.status)} ${escapeHtml(relativeTime(item.decided_at))}` : ''}</div>
                  ${foundLater}${note}${decision}${actions}
                  </div>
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
        if (!authEnabled || !caps.has('request') || !caps.has('account')) return;
        try {
            const query = requestFilter ? `?status=${encodeURIComponent(requestFilter)}` : '';
            const data = await api(`/api/requests${query}`);
            await loadClientCategories();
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
            requestsTorrentInfo = torrentInfo;
            renderRequests(requestsCache, torrentInfo);
        } catch (error) {
            const list = $('requests-list');
            if (list) list.innerHTML = `<div class="p-3 small text-danger">${escapeHtml(error.message)}</div>`;
        }
    }

    // Approving shows the usual Confirm Download dialog (destination, path, wedge)
    // for the requested book; confirming it approves the request with those choices.
    function confirmApproval(id, withWedge, button) {
        const item = requestsCache.find((r) => String(r.id) === String(id));
        const picker = $(`request-category-${id}`);
        const details = item?.details || {};
        const seriesInfo = details.series_info && typeof details.series_info === 'object'
            ? JSON.stringify(details.series_info) : (details.series_info || '');
        const downloadData = {
            id: item?.torrent_id || '',
            title: item?.title || 'Unknown',
            author: item?.author || 'Unknown',
            narrator: item?.narrator || '',
            size: item?.size || '',
            main_cat: item?.main_cat || '',
            series_info: seriesInfo,
            catname: details.catname || '',
            filetype: details.filetype || '',
            category: picker ? picker.value : '',
            free: details.free ?? (item?.is_free ? 1 : 0),
            vip_freeleech: details.vip_freeleech ?? 0,
            personal_freeleech: details.personal_freeleech ?? 0,
            fl_vip: details.fl_vip ?? 0,
            seeders: details.seeders ?? '',
            use_personal_freeleech: withWedge,
        };
        const approve = async (data) => {
            setBusy(button, true);
            try {
                const result = await api(`/api/requests/${id}/approve`, {
                    method: 'POST',
                    body: {
                        category: data.category || '',
                        use_personal_freeleech: !!data.use_personal_freeleech,
                        custom_relative_path: data.custom_relative_path || '',
                        custom_destination_path: data.custom_destination_path || '',
                    },
                });
                toast(result.message, 'success');
            } catch (error) {
                toast(error.message, 'danger');
            } finally {
                setBusy(button, false);
                refreshRequests();
            }
        };
        if (!item || !window.MouseSearchDownloads?.confirm) {
            approve(downloadData);
            return;
        }
        window.MouseSearchDownloads.confirm(downloadData, null, {
            onConfirm: approve,
            destination: item.requester_destination || '',
            title: 'Approve request',
            confirmLabel: '<i class="bi bi-check-lg"></i> Approve &amp; download',
        });
    }

    async function handleRequestAction(button) {
        const id = button.dataset.id;
        const action = button.dataset.requestAction;
        let path = `/api/requests/${id}/${action}`;
        let method = 'POST';
        const body = {};
        if (action === 'report') {
            const item = requestsCache.find((r) => String(r.id) === String(id));
            if (item) offerProblemReport({ id: item.torrent_id, title: item.title, author: item.author });
            return;
        }
        if (action === 'search') {
            const item = requestsCache.find((r) => String(r.id) === String(id));
            bootstrap.Offcanvas.getOrCreateInstance($('requestsOffcanvas')).hide();
            const input = $('query');
            if (item && input) {
                input.value = [item.title, item.author].filter(Boolean).join(' ');
                $('search-form')?.requestSubmit();
            }
            return;
        }
        if (action === 'resolve') {
            const wishItem = requestsCache.find((r) => String(r.id) === String(id))?.kind === 'wish';
            const reply = window.prompt(wishItem
                ? 'Close this request? Add a note for the person who asked (optional), e.g. how they can get it.'
                : 'What did you do about it? (optional, shown to whoever reported it)', '');
            if (reply === null) return;
            body.note = reply;
        } else if (action === 'approve' || action === 'approve-wedge') {
            confirmApproval(id, action === 'approve-wedge', button);
            return;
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
        if (!offcanvas || (authEnabled && !caps.has('account'))) return;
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
        $('requests-type-filter')?.addEventListener('click', (event) => {
            const choice = event.target.closest('[data-media-type]');
            if (!choice) return;
            requestTypeFilter = choice.dataset.mediaType;
            renderRequests(requestsCache, requestsTorrentInfo);
        });
        $('requests-list')?.addEventListener('change', (event) => {
            const picker = event.target.closest('[data-request-category]');
            if (picker) chosenCategories[picker.dataset.requestCategory] = picker.value;
        });
        window.addEventListener('mousesearch:event', (event) => {
            const data = event.detail || {};
            if (data.event === 'book-request') refreshRequests();
        });
        refreshRequests();
    }

    // ------------------------------------------------------------------ asking for books not on MAM
    let wishChoice = null;  // the Hardcover book picked, or null for a typed title

    function renderWishChoice() {
        const box = $('wish-chosen');
        if (!box) return;
        box.classList.toggle('d-none', !wishChoice);
        $('wish-search-area').classList.toggle('d-none', !!wishChoice);
        if (!wishChoice) { box.innerHTML = ''; return; }
        const cover = wishChoice.cover ? `<img src="${escapeHtml(wishChoice.cover)}" alt="" class="wish-cover rounded" referrerpolicy="no-referrer" onerror="this.remove()">` : '';
        box.innerHTML = `${cover}<div class="flex-grow-1 min-w-0"><div class="fw-semibold text-truncate">${escapeHtml(wishChoice.title)}</div>
            <div class="small text-body-secondary text-truncate">${escapeHtml((wishChoice.authors || []).join(', '))}${wishChoice.year ? ` · ${escapeHtml(wishChoice.year)}` : ''}</div></div>
            <button type="button" class="btn btn-sm btn-link" id="wish-change">Change</button>`;
    }

    async function searchWishes() {
        const query = $('wish-query').value.trim();
        const list = $('wish-results');
        if (!query) return;
        list.innerHTML = '<div class="list-group-item small text-body-secondary"><span class="spinner-border spinner-border-sm me-2"></span>Searching Hardcover…</div>';
        try {
            const data = await api(`/api/requests/hardcover?q=${encodeURIComponent(query)}`);
            if (!data.available) {
                list.innerHTML = '';
                $('wish-search-hint').textContent = "Hardcover isn't set up, so enter the title and author yourself.";
                showWishManual(true, query);
                return;
            }
            const books = data.books || [];
            list.innerHTML = books.length ? books.map((book, index) => `
                <button type="button" class="list-group-item list-group-item-action d-flex gap-2 align-items-center" data-wish-pick="${index}">
                  ${book.cover ? `<img src="${escapeHtml(book.cover)}" alt="" class="wish-cover rounded" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">` : '<span class="wish-cover rounded bg-body-secondary"></span>'}
                  <span class="min-w-0"><span class="d-block fw-semibold text-truncate">${escapeHtml(book.title)}</span>
                  <span class="d-block small text-body-secondary text-truncate">${escapeHtml((book.authors || []).join(', '))}${book.year ? ` · ${escapeHtml(book.year)}` : ''}${book.series ? ` · ${escapeHtml(book.series)}` : ''}</span></span>
                </button>`).join('')
                : '<div class="list-group-item small text-body-secondary">Nothing on Hardcover matches. Try other words, or enter it yourself.</div>';
            list._books = books;
        } catch (error) {
            list.innerHTML = `<div class="list-group-item small text-danger">${escapeHtml(error.message)}</div>`;
        }
    }

    function showWishManual(show, title = '') {
        $('wish-manual').classList.toggle('d-none', !show);
        $('wish-manual-toggle').classList.toggle('d-none', show);
        if (show && title && !$('wish-title').value) $('wish-title').value = title;
    }

    function openWishDialog(query = '') {
        const modal = $('wishModal');
        if (!modal) return;
        wishChoice = null;
        $('wish-form').reset();
        $('wish-results').innerHTML = '';
        $('wish-search-hint').textContent = 'Find it on Hardcover, or enter it yourself below.';
        showError($('wish-error'), '');
        showWishManual(false);
        renderWishChoice();
        $('wish-query').value = query;
        bootstrap.Offcanvas.getInstance($('requestsOffcanvas'))?.hide();
        bootstrap.Modal.getOrCreateInstance(modal).show();
        if (query) searchWishes();
    }

    async function submitWish(event) {
        event.preventDefault();
        const manual = !$('wish-manual').classList.contains('d-none');
        const body = {
            kind: 'wish',
            main_cat: document.querySelector('input[name="wish-format"]:checked')?.value || '',
            note: $('wish-note').value.trim(),
        };
        if (wishChoice) {
            body.title = wishChoice.title;
            body.author = (wishChoice.authors || []).join(', ');
            body.hardcover = { book_id: wishChoice.book_id, slug: wishChoice.slug, cover: wishChoice.cover, year: wishChoice.year, series: wishChoice.series };
        } else if (manual) {
            body.title = $('wish-title').value.trim();
            body.author = $('wish-author').value.trim();
        }
        if (!body.title) {
            showError($('wish-error'), 'Pick a book from the list, or enter its title.');
            return;
        }
        const submit = $('wish-submit');
        setBusy(submit, true);
        try {
            const data = await api('/api/requests', { method: 'POST', body });
            toast(data.message, 'success');
            bootstrap.Modal.getOrCreateInstance($('wishModal')).hide();
            refreshRequests();
        } catch (error) {
            showError($('wish-error'), error.message);
        } finally {
            setBusy(submit, false);
        }
    }

    function initWishes() {
        if (!$('wishModal')) return;
        document.addEventListener('click', (event) => {
            const opener = event.target.closest('[data-wish-open]');
            if (opener) {
                event.preventDefault();
                openWishDialog(opener.dataset.wishQuery || '');
            }
        });
        $('wish-search-button').addEventListener('click', searchWishes);
        $('wish-query').addEventListener('keydown', (event) => {
            if (event.key === 'Enter') { event.preventDefault(); searchWishes(); }
        });
        $('wish-results').addEventListener('click', (event) => {
            const pick = event.target.closest('[data-wish-pick]');
            if (!pick) return;
            wishChoice = $('wish-results')._books?.[Number(pick.dataset.wishPick)] || null;
            showWishManual(false);
            renderWishChoice();
        });
        $('wish-chosen').addEventListener('click', (event) => {
            if (event.target.closest('#wish-change')) { wishChoice = null; renderWishChoice(); }
        });
        $('wish-manual-toggle').addEventListener('click', () => {
            wishChoice = null;
            renderWishChoice();
            showWishManual(true, $('wish-query').value.trim());
        });
        $('wish-form').addEventListener('submit', submitWish);
    }

    // ------------------------------------------------------------------ usage limits
    const PERIOD_TEXT = { 1: 'a day', 7: 'a week', 30: 'a month' };

    function fillLimitFields(prefix, limits) {
        const value = (v) => (v === null || v === undefined ? '' : String(v));
        if (!$(`${prefix}-days`)) return;
        $(`${prefix}-days`).value = String(limits?.days || 7);
        ['requests', 'downloads', 'gigabytes'].forEach((key) => { $(`${prefix}-${key}`).value = value(limits?.[key]); });
    }

    function collectLimitFields(prefix) {
        const value = (key) => {
            const raw = $(`${prefix}-${key}`).value.trim();
            return raw === '' ? null : Number(raw);
        };
        return { days: Number($(`${prefix}-days`).value), requests: value('requests'), downloads: value('downloads'), gigabytes: value('gigabytes') };
    }

    function describeLimits(limits) {
        if (!limits) return 'none';
        const parts = [];
        if (limits.requests !== null && limits.requests !== undefined) parts.push(`${limits.requests} request${limits.requests === 1 ? '' : 's'}`);
        if (limits.downloads !== null && limits.downloads !== undefined) parts.push(`${limits.downloads} download${limits.downloads === 1 ? '' : 's'}`);
        if (limits.gigabytes !== null && limits.gigabytes !== undefined) parts.push(`${limits.gigabytes} GB`);
        return parts.length ? `${parts.join(', ')} ${PERIOD_TEXT[limits.days] || ''}` : 'none';
    }

    function describeUsage(usage) {
        if (!usage) return '';
        const part = (entry, one, many, unit = '') => {
            if (entry.limit === null || entry.limit === undefined) return '';
            return `${entry.used}${unit} of ${entry.limit}${unit} ${entry.limit === 1 && !unit ? one : many}`;
        };
        const parts = [part(usage.requests, 'request', 'requests'), part(usage.downloads, 'download', 'downloads'),
            part(usage.gigabytes, '', 'downloaded', ' GB')].filter(Boolean);
        const span = { 1: 'the last day', 7: 'the last 7 days', 30: 'the last 30 days' }[usage.days] || 'this period';
        return parts.length ? `Used in ${span}: ${parts.join(' · ')}.` : '';
    }

    function renderOwnLimits(usage) {
        const box = $('downloads-limits');
        if (!box) return;
        const text = describeUsage(usage);
        box.classList.toggle('d-none', !text);
        box.innerHTML = text ? `<div class="alert alert-secondary small py-2 mb-0"><i class="bi bi-speedometer2 me-1"></i>${escapeHtml(text)}</div>` : '';
    }

    // ------------------------------------------------------------------ download history
    const SOURCE_TEXT = { direct: 'Downloaded', request: 'Requested', watch: 'Found by a watch' };
    let downloadsItems = [];
    let downloadsPeopleLoaded = false;

    function formatBytes(bytes) {
        const gb = (Number(bytes) || 0) / 1024 ** 3;
        if (!gb) return '';
        return gb >= 1 ? `${gb.toFixed(gb >= 10 ? 0 : 1)} GB` : `${Math.max(1, Math.round(gb * 1024))} MB`;
    }

    function downloadStatusBadge(item) {
        if (!item.in_client) return '';
        const pct = Math.floor((item.progress || 0) * 100);
        if (pct >= 100) {
            const seeding = /upload|seed|stalledup|queuedup|forcedup/i.test(item.state || '');
            return seeding ? '<span class="badge text-bg-success">Seeding</span>' : '<span class="badge text-bg-success">Downloaded</span>';
        }
        return `<span class="badge text-bg-info">Downloading ${pct}%</span>`;
    }

    function renderDownloads() {
        const list = $('downloads-list');
        const empty = $('downloads-empty');
        if (!list) return;
        if (!downloadsItems.length) {
            list.innerHTML = '';
            empty.textContent = isAdmin && $('downloads-person')?.value === 'all'
                ? 'Nothing has been downloaded through MouseSearch yet.' : 'No downloads yet.';
            empty.classList.remove('d-none');
            return;
        }
        empty.classList.add('d-none');
        list.innerHTML = downloadsItems.map((item) => {
            const type = MEDIA_TYPES[item.main_cat];
            const typeLabel = type ? `<span class="ms-1" title="${type.one}"><i class="bi bi-${type.icon}" aria-hidden="true"></i><span class="visually-hidden">${type.one}</span></span>` : '';
            const cost = item.used_wedge
                ? '<span class="badge text-bg-warning-subtle text-warning-emphasis ms-1">Wedge</span>'
                : item.is_free ? '<span class="badge text-bg-success-subtle text-success-emphasis ms-1">Freeleech</span>' : '';
            const who = isAdmin ? `<span class="fw-semibold">${escapeHtml(item.username || 'Unknown')}</span> · ` : '';
            const approved = isAdmin && item.approved_by ? ` · approved by ${escapeHtml(item.approved_by)}` : '';
            const remove = isAdmin ? `<button type="button" class="btn btn-sm btn-link text-body-secondary p-0 ms-2" data-download-remove="${item.id}"
                title="Remove from the history (the torrent stays in the client)">Remove</button>` : '';
            const title = item.torrent_id && item.torrent_id !== '0'
                ? `<a href="#book=${encodeURIComponent(item.torrent_id)}" class="fw-semibold link-body-emphasis" data-open-book="${escapeHtml(item.torrent_id)}"
                     data-title="${escapeHtml(item.title)}" title="Show book details">${escapeHtml(item.title || `Torrent ${item.torrent_id}`)}</a>`
                : `<span class="fw-semibold">${escapeHtml(item.title || 'Unknown')}</span>`;
            const size = formatBytes(item.size_bytes);
            return `
                <div class="request-item p-3">
                  <div class="d-flex justify-content-between gap-2">${title}<div class="text-nowrap">${downloadStatusBadge(item)}</div></div>
                  <div class="small text-body-secondary">${escapeHtml(item.author)}${size ? ` · ${size}` : ''}${typeLabel}${cost}</div>
                  <div class="small text-body-secondary">${who}${SOURCE_TEXT[item.source] || 'Downloaded'} ${escapeHtml(relativeTime(item.created_at))}${approved}${remove}</div>
                </div>`;
        }).join('');
    }

    async function loadDownloadPeople() {
        const select = $('downloads-person');
        if (!select || downloadsPeopleLoaded) return;
        downloadsPeopleLoaded = true;
        try {
            const data = await api('/api/users');
            const me = String(account?.id ?? '');
            (data.users || []).filter((user) => String(user.id) !== me).forEach((user) => {
                const option = document.createElement('option');
                option.value = String(user.id);
                option.textContent = user.display_name ? `${user.display_name} (${user.username})` : user.username;
                select.appendChild(option);
            });
        } catch (error) {
            downloadsPeopleLoaded = false;
        }
    }

    function formatShareSize(bytes) {
        const gib = (Number(bytes) || 0) / 1024 ** 3;
        if (gib >= 1024) return `${(gib / 1024).toFixed(1)} TiB`;
        if (gib >= 10) return `${Math.round(gib)} GiB`;
        if (gib >= 1) return `${gib.toFixed(1)} GiB`;
        return `${Math.round(gib * 1024)} MiB`;
    }

    // Administrators, everyone's downloads: who downloaded how much lately, and how much of it cost ratio.
    function renderDownloadShare(share) {
        const box = $('downloads-share');
        if (!box) return;
        const people = share?.people || [];
        if (!people.length) {
            box.classList.add('d-none');
            box.innerHTML = '';
            return;
        }
        const totalRatio = people.reduce((sum, person) => sum + person.ratio_bytes, 0);
        const rows = people.map((person) => {
            const pct = totalRatio ? Math.round((person.ratio_bytes / totalRatio) * 100) : 0;
            return `<li class="list-group-item">
                <div class="d-flex justify-content-between gap-2">
                  <span class="fw-semibold text-truncate">${escapeHtml(person.username || 'Unknown')}</span>
                  <span class="text-nowrap">${person.ratio_bytes ? `${formatShareSize(person.ratio_bytes)} cost ratio · ${pct}%` : 'all freeleech'}</span>
                </div>
                <div class="progress my-1" role="progressbar" aria-label="Share of the ratio used" aria-valuenow="${pct}"
                  aria-valuemin="0" aria-valuemax="100" style="height: .35rem"><div class="progress-bar" style="width: ${pct}%"></div></div>
                <div class="text-body-secondary">${person.count} download${person.count === 1 ? '' : 's'} · ${formatShareSize(person.bytes)} in all</div>
              </li>`;
        }).join('');
        box.innerHTML = `<div class="small fw-semibold mb-1">Last ${share.days} days</div>
            <ul class="list-group small shadow-sm">${rows}</ul>`;
        box.classList.remove('d-none');
    }

    async function refreshDownloads({ more = false } = {}) {
        const list = $('downloads-list');
        if (!list) return;
        const params = new URLSearchParams();
        const person = $('downloads-person')?.value;
        if (person) params.set('user', person);
        if (more && downloadsItems.length) params.set('before', downloadsItems[downloadsItems.length - 1].id);
        try {
            const data = await api(`/api/downloads?${params}`);
            downloadsItems = more ? downloadsItems.concat(data.downloads || []) : (data.downloads || []);
            $('downloads-more')?.classList.toggle('d-none', !data.more);
            renderDownloads();
            renderOwnLimits(data.limits);
            if (!more) renderDownloadShare(data.share);
        } catch (error) {
            list.innerHTML = `<div class="p-3 small text-danger">${escapeHtml(error.message)}</div>`;
        }
    }

    function initDownloadsPanel() {
        const offcanvas = $('downloadsOffcanvas');
        if (!offcanvas) return;
        offcanvas.addEventListener('show.bs.offcanvas', () => {
            loadDownloadPeople();
            refreshDownloads();
        });
        $('downloads-person')?.addEventListener('change', () => refreshDownloads());
        $('downloads-more')?.addEventListener('click', () => refreshDownloads({ more: true }));
        $('downloads-list')?.addEventListener('click', async (event) => {
            const link = event.target.closest('[data-open-book]');
            if (link) {
                event.preventDefault();
                bootstrap.Offcanvas.getOrCreateInstance(offcanvas).hide();
                if (typeof window.MouseSearchOpenBook === 'function') {
                    const found = await window.MouseSearchOpenBook(link.dataset.openBook, { title: link.dataset.title });
                    if (!found) toast("Couldn't find that book on MyAnonaMouse anymore.", 'warning');
                }
                return;
            }
            const remove = event.target.closest('[data-download-remove]');
            if (remove) {
                try {
                    await api(`/api/downloads/${remove.dataset.downloadRemove}`, { method: 'DELETE' });
                    downloadsItems = downloadsItems.filter((item) => String(item.id) !== remove.dataset.downloadRemove);
                    renderDownloads();
                } catch (error) {
                    toast(error.message, 'danger');
                }
            }
        });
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
        $('auth-passkeys-enabled').checked = !!s.AUTH_PASSKEYS_ENABLED;
        $('auth-public-url').value = s.AUTH_PUBLIC_URL || '';
        $('auth-public-url').placeholder = payload.detected_public_url || 'https://books.example.com';
        $('auth-public-url-hint').textContent = `Passkeys and sign-in providers need one fixed address. Blank uses the address in your browser (now ${payload.detected_public_url}).`;
        $('auth-guest-enabled').checked = !!s.AUTH_GUEST_ENABLED;
        $('auth-guest-searches').value = s.AUTH_GUEST_SEARCHES_PER_HOUR;
        $('auth-guest-show-status').checked = !!s.AUTH_GUEST_SHOW_STATUS;
        $('auth-guest-allow-requests').checked = !!s.AUTH_GUEST_ALLOW_REQUESTS;
        $('auth-guest-requests').value = s.AUTH_GUEST_REQUESTS_PER_HOUR;
        $('auth-guest-allow-downloads').checked = !!s.AUTH_GUEST_DOWNLOAD_POLICY;
        $('auth-guest-freeleech-only').checked = s.AUTH_GUEST_DOWNLOAD_POLICY !== 'unrestricted';
        $('auth-guest-downloads').value = s.AUTH_GUEST_DOWNLOADS_PER_HOUR;
        fillLimitFields('auth-user-limits', s.AUTH_USER_LIMITS);
        syncGuestFields();
    }

    function guestDownloadPolicy() {
        if (!$('auth-guest-allow-downloads').checked) return '';
        return $('auth-guest-freeleech-only').checked ? 'freeleech' : 'unrestricted';
    }

    function syncGuestFields() {
        const signInOn = !!authSettings?.settings.AUTH_ENABLED;
        const guestOn = $('auth-guest-enabled').checked;
        $('auth-guest-enabled').disabled = !signInOn && !guestOn;
        $('auth-guest-warning').classList.toggle('d-none', !guestOn);
        $('auth-guest-limits').querySelectorAll('input').forEach((input) => { input.disabled = !guestOn; });
        const requestsOn = $('auth-guest-allow-requests').checked;
        const downloads = guestDownloadPolicy();
        if (guestOn) {
            $('auth-guest-requests').disabled = !requestsOn;
            $('auth-guest-freeleech-only').disabled = !downloads;
            $('auth-guest-downloads').disabled = !downloads;
        }
        $('auth-guest-download-warning').classList.toggle('d-none', !guestOn || !downloads);
        $('auth-guest-download-ratio').textContent = downloads === 'unrestricted'
            ? 'and use up your MyAnonaMouse upload credit'
            : "and you'll have to seed everything they download";
        const can = ['search and read book details'];
        if (requestsOn) can.push('request books');
        if (downloads) can.push(downloads === 'freeleech' ? 'download freeleech books' : 'download any book');
        const list = can.length > 1 ? `${can.slice(0, -1).join(', ')} and ${can[can.length - 1]}` : can[0];
        $('auth-guest-status-line').textContent = !signInOn
            ? 'Turn on sign-in first. While sign-in is off, everyone already has full access.'
            : guestOn
                ? `On: people who aren't signed in can ${list}. They can't see any settings.`
                : 'Off: everyone has to sign in. Turn this on to let visitors search and read book details without an account.';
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
            const signIn = [
                user.has_password ? 'password' : null,
                user.passkey_count ? `${user.passkey_count} passkey${user.passkey_count === 1 ? '' : 's'}` : null,
                ...(user.identities || []).map(identityLabel),
            ].filter(Boolean).join(', ') || 'no sign-in method yet';
            const hardcover = user.hardcover_linked
                ? `<div class="small text-body-secondary"><img src="${BASE}/static/icons/hardcover.png" alt="" class="settings-menu-icon me-1">Hardcover: ${escapeHtml(user.hardcover_username)}</div>`
                : '';
            return `
                <tr>
                  <td>
                    <div class="fw-semibold d-flex align-items-center gap-2">${user.avatar_url ? `<img src="${escapeHtml(user.avatar_url)}" alt="" class="account-avatar">` : ''}<span>${escapeHtml(user.display_name || user.username)}${you}${disabled}</span></div>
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
            const [settings, users, providers] = await Promise.all([
                api('/api/auth/settings'), api('/api/users'), api('/api/auth/oauth/providers'),
            ]);
            providerData = providers;
            usersData = users;
            renderAuthSettings(settings);
            renderUsers();
            renderProviders();
            $('users-invite-button')?.classList.toggle('d-none', !settings.settings.AUTH_ENABLED);
            if (settings.settings.AUTH_ENABLED) loadInvites();
        } catch (error) {
            $('auth-settings-message').textContent = error.message;
            $('auth-settings-message').className = 'small text-center mt-2 text-danger';
        }
    }

    let providerData = { providers: [], presets: {}, callback_base: '' };

    function identityLabel(identity) {
        if (identity.provider === 'proxy') return `proxy: ${identity.subject}`;
        const id = identity.provider.replace(/^oauth:/, '');
        const provider = (providerData.providers || []).find((p) => p.id === id);
        return `${provider ? provider.name : id}: ${identity.label || identity.subject}`;
    }

    function renderUserSignIn(user) {
        const section = $('user-edit-signin-section');
        if (!section) return;
        section.classList.toggle('d-none', !user || !authSettings?.settings.AUTH_ENABLED);
        $('user-edit-signin-link-box').classList.add('d-none');
        if (!user) return;
        const parts = [
            user.has_password ? 'Password' : 'No password',
            `${user.passkey_count || 0} passkey${user.passkey_count === 1 ? '' : 's'}`,
            `${(user.identities || []).length} linked account${(user.identities || []).length === 1 ? '' : 's'}`,
        ];
        $('user-edit-signin-summary').textContent = parts.join(' · ');
        $('user-edit-passkeys-remove').classList.toggle('d-none', !user.passkey_count);
    }

    const PRESET_HELP = {
        google: 'In Google Cloud Console → APIs & Services → Credentials, create an OAuth client ID of type "Web application" and add the redirect URI.',
        apple: 'Needs an Apple Developer account: a Services ID (the client ID) with Sign in with Apple, a Sign in with Apple key (.p8) and your Team ID. Apple only redirects to HTTPS addresses on a real domain.',
        microsoft: 'In Microsoft Entra ID → App registrations, register an app, add a "Web" redirect URI and create a client secret.',
        facebook: 'At developers.facebook.com, create an app with Facebook Login and add the redirect URI under Valid OAuth Redirect URIs.',
        github: 'In GitHub → Settings → Developer settings → OAuth Apps, create an app with this callback URL.',
        oidc: 'Works with Authentik, Keycloak, Authelia, GitLab, Zitadel and other OpenID Connect providers. Use the issuer URL from their OpenID Connect settings.',
        oauth2: 'For services without OpenID Connect. Fill in the endpoints and which user-info fields hold the account details.',
    };
    const PROVIDER_FIELDS = {
        'oauth-name': 'name', 'oauth-client-id': 'client_id', 'oauth-issuer': 'issuer', 'oauth-tenant': 'tenant',
        'oauth-apple-team': 'apple_team_id', 'oauth-apple-key-id': 'apple_key_id', 'oauth-authorize-url': 'authorize_url',
        'oauth-token-url': 'token_url', 'oauth-userinfo-url': 'userinfo_url', 'oauth-subject-field': 'subject_field',
        'oauth-email-field': 'email_field', 'oauth-name-field': 'name_field', 'oauth-username-field': 'username_field',
        'oauth-email-verified-field': 'email_verified_field', 'oauth-scopes': 'scopes', 'oauth-icon': 'icon',
        'oauth-allowed-emails': 'allowed_emails', 'oauth-token-auth': 'token_auth',
    };
    const PROVIDER_CHECKS = {
        'oauth-trust-email': 'trust_email', 'oauth-pkce': 'pkce', 'oauth-enabled': 'enabled', 'oauth-auto-create': 'auto_create',
    };

    function renderProviders() {
        const list = $('oauth-provider-list');
        if (!list) return;
        list.innerHTML = (providerData.providers || []).map((p) => `
            <li class="list-group-item px-0 d-flex justify-content-between align-items-center">
              <div>
                <div class="fw-semibold"><i class="bi bi-${escapeHtml(p.icon)} me-1"></i>${escapeHtml(p.name)}
                  ${p.enabled ? '' : '<span class="badge text-bg-secondary ms-1">hidden</span>'}
                  ${p.auto_create ? '<span class="badge text-bg-info ms-1">creates accounts</span>' : ''}</div>
                <div class="small text-body-secondary text-break">${escapeHtml(p.redirect_uri)}</div>
              </div>
              <button type="button" class="btn btn-sm btn-outline-secondary" data-provider-edit="${escapeHtml(p.id)}">Edit</button>
            </li>`).join('') || '<li class="list-group-item px-0 small text-body-secondary">No sign-in providers yet.</li>';
    }

    function syncPresetFields(preset, { fillDefaults }) {
        const data = providerData.presets[preset] || {};
        const kind = data.type === 'oauth2' ? 'oauth2' : 'oidc';
        document.querySelectorAll('#oauthProviderModal [data-oauth-show]').forEach((el) => {
            const shows = el.dataset.oauthShow.split(' ');
            // Generic fields only for the generic types; presets pin them.
            const visible = shows.includes(preset) || (['oidc', 'oauth2'].includes(preset) && shows.includes(kind));
            el.classList.toggle('d-none', !visible);
        });
        document.querySelectorAll('#oauthProviderModal [data-oauth-hide]').forEach((el) => {
            el.classList.toggle('d-none', el.dataset.oauthHide.split(' ').includes(preset));
        });
        $('oauth-client-id-label').textContent = preset === 'apple' ? 'Services ID (client ID)' : 'Client ID';
        $('oauth-preset-help').textContent = PRESET_HELP[preset] || '';
        if (fillDefaults) {
            Object.entries(PROVIDER_FIELDS).forEach(([field, key]) => {
                if (['oauth-client-id', 'oauth-allowed-emails'].includes(field)) return;
                $(field).value = data[key] ?? (key === 'token_auth' ? 'post' : '');
            });
            $('oauth-trust-email').checked = !!data.trust_email;
            $('oauth-pkce').checked = data.pkce !== false;
            if (!$('oauth-id').value || $('oauth-id').dataset.auto === '1') {
                $('oauth-id').value = ['oidc', 'oauth2'].includes(preset) ? '' : preset;
                $('oauth-id').dataset.auto = '1';
            }
        }
        updateRedirectPreview();
    }

    function updateRedirectPreview() {
        const id = $('oauth-id').value.trim().toLowerCase() || '<id>';
        $('oauth-redirect-uri').textContent = `${providerData.callback_base}${id}/callback`;
    }

    function openProviderEditor(provider) {
        const isNew = !provider;
        $('oauthProviderModalLabel').textContent = isNew ? 'Add sign-in provider' : `Edit ${provider.name}`;
        $('oauth-original-id').value = isNew ? '' : provider.id;
        $('oauth-preset').value = isNew ? 'google' : provider.preset;
        $('oauth-preset').disabled = !isNew;
        $('oauth-id').value = isNew ? '' : provider.id;
        $('oauth-id').disabled = !isNew;
        $('oauth-id').dataset.auto = isNew ? '1' : '0';
        $('oauth-client-secret').value = '';
        $('oauth-apple-key').value = '';
        $('oauth-client-secret').placeholder = provider?.client_secret_set ? 'Saved (leave blank to keep)' : 'Client secret';
        $('oauth-apple-key').placeholder = provider?.apple_private_key_set ? 'Saved (leave blank to keep)' : '-----BEGIN PRIVATE KEY-----';
        $('oauth-client-id').value = provider?.client_id || '';
        $('oauth-allowed-emails').value = provider?.allowed_emails || '';
        syncPresetFields($('oauth-preset').value, { fillDefaults: isNew });
        if (!isNew) {
            Object.entries(PROVIDER_FIELDS).forEach(([field, key]) => { $(field).value = provider[key] ?? ''; });
            Object.entries(PROVIDER_CHECKS).forEach(([field, key]) => { $(field).checked = !!provider[key]; });
        } else {
            $('oauth-enabled').checked = true;
            $('oauth-auto-create').checked = false;
        }
        $('oauth-delete').classList.toggle('d-none', isNew);
        $('oauth-test').classList.toggle('d-none', isNew);
        showError($('oauth-error'), '');
        $('oauth-test-result').classList.add('d-none');
        bootstrap.Modal.getOrCreateInstance($('oauthProviderModal')).show();
    }

    async function saveProvider(event) {
        event.preventDefault();
        const body = { preset: $('oauth-preset').value, id: $('oauth-id').value.trim().toLowerCase(),
                       original_id: $('oauth-original-id').value || undefined,
                       client_secret: $('oauth-client-secret').value, apple_private_key: $('oauth-apple-key').value };
        Object.entries(PROVIDER_FIELDS).forEach(([field, key]) => { body[key] = $(field).value.trim(); });
        Object.entries(PROVIDER_CHECKS).forEach(([field, key]) => { body[key] = $(field).checked; });
        const button = $('oauth-save');
        setBusy(button, true);
        try {
            const data = await api('/api/auth/oauth/providers', { method: 'POST', body });
            toast(data.message, 'success');
            $('oauth-original-id').value = data.provider.id;
            $('oauth-id').disabled = true;
            $('oauth-preset').disabled = true;
            $('oauth-delete').classList.remove('d-none');
            $('oauth-test').classList.remove('d-none');
            showError($('oauth-error'), '');
            loadAdminData();
        } catch (error) {
            showError($('oauth-error'), error.message);
        } finally {
            setBusy(button, false);
        }
    }

    function initProviderEditor() {
        const modal = $('oauthProviderModal');
        if (!modal) return;
        modal.addEventListener('input', (event) => event.stopPropagation());
        $('oauth-provider-add').addEventListener('click', () => openProviderEditor(null));
        $('oauth-provider-list').addEventListener('click', (event) => {
            const button = event.target.closest('[data-provider-edit]');
            const provider = button && providerData.providers.find((p) => p.id === button.dataset.providerEdit);
            if (provider) openProviderEditor(provider);
        });
        $('oauth-preset').addEventListener('change', () => syncPresetFields($('oauth-preset').value, { fillDefaults: true }));
        $('oauth-id').addEventListener('input', () => { $('oauth-id').dataset.auto = '0'; updateRedirectPreview(); });
        $('oauth-provider-form').addEventListener('submit', saveProvider);
        $('oauth-delete').addEventListener('click', async () => {
            const id = $('oauth-original-id').value;
            if (!window.confirm('Remove this sign-in provider? People who only sign in with it will need another way in.')) return;
            try {
                const data = await api(`/api/auth/oauth/providers/${encodeURIComponent(id)}`, { method: 'DELETE' });
                toast(data.message, 'success');
                bootstrap.Modal.getOrCreateInstance(modal).hide();
                loadAdminData();
            } catch (error) {
                showError($('oauth-error'), error.message);
            }
        });
        $('oauth-test').addEventListener('click', async () => {
            const result = $('oauth-test-result');
            try {
                const data = await api(`/api/auth/oauth/providers/${encodeURIComponent($('oauth-original-id').value)}/test`, { method: 'POST' });
                result.textContent = data.message;
                result.className = `alert small mb-0 mt-2 ${data.status === 'success' ? 'alert-success' : 'alert-warning'}`;
            } catch (error) {
                result.textContent = error.message;
                result.className = 'alert alert-warning small mb-0 mt-2';
            }
        });
    }

    function updateRoleHelp() {
        const role = $('user-edit-role').value;
        $('user-edit-policy').disabled = role !== 'user';
        $('user-edit-role-help').textContent = {
            admin: 'Full access, including settings, users and spending bonus points.',
            user: 'Searches and downloads according to the download setting; can request anything else.',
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
            ? 'At least 8 characters. Leave blank to send a sign-in link instead (for passkeys or a linked account).'
            : 'Setting a password signs this user out of their other devices.';
        $('user-edit-proxy-subject').value = '';
        $('user-edit-identities').innerHTML = (user?.identities || []).map((i) => `
            <span class="badge text-bg-light border me-1">${escapeHtml(identityLabel(i))}
              <button type="button" class="btn btn-link btn-sm p-0 ms-1 align-baseline" data-unlink-subject="${escapeHtml(i.subject)}"
                data-unlink-provider="${escapeHtml(i.provider)}" aria-label="Unlink">×</button>
            </span>`).join('');
        renderUserSignIn(user);
        renderUserHardcover(isNew ? null : user);
        renderUserTargets(isNew ? {} : (user.download_defaults || {}));
        renderUserLimits(isNew ? {} : (user.content_limits || {}));
        renderUserUsage(isNew ? null : user);
        $('user-edit-enabled').checked = isNew ? true : !!user.enabled;
        const isSelf = !isNew && user.id === usersData.current_user_id;
        $('user-edit-enabled-row').classList.toggle('d-none', isNew || isSelf);
        $('user-edit-delete').classList.toggle('d-none', isNew || isSelf);
        $('user-edit-signout').classList.toggle('d-none', isNew);
        showError($('user-edit-error'), '');
        updateRoleHelp();
        bootstrap.Modal.getOrCreateInstance($('userEditModal')).show();
    }

    // Where a user's downloads go: a category and destination per type of book.
    let downloadTargets = null;
    async function loadDownloadTargets() {
        if (downloadTargets) return downloadTargets;
        try {
            downloadTargets = await api('/api/users/download-targets');
        } catch (error) {
            downloadTargets = { categories: [], destinations: [], types: [] };
        }
        return downloadTargets;
    }

    async function renderUserTargets(current) {
        const box = $('user-edit-targets');
        if (!box) return;
        const targets = await loadDownloadTargets();
        const option = (value, label, chosen) =>
            `<option value="${escapeHtml(value)}" ${value === chosen ? 'selected' : ''}>${escapeHtml(label)}</option>`;
        box.innerHTML = targets.types.map((type) => {
            const mine = current[type.id] || {};
            const categories = mine.category && !targets.categories.includes(mine.category)
                ? [mine.category, ...targets.categories] : targets.categories;
            return `
              <div class="row g-1 align-items-center mb-1" data-target-type="${escapeHtml(type.id)}">
                <div class="col-12 col-sm-3 fw-semibold">${escapeHtml(MEDIA_TYPES[type.id]?.label || type.label)}</div>
                <div class="col-6 col-sm-4">
                  <select class="form-select form-select-sm" data-target-field="category" aria-label="${escapeHtml(type.label)} category">
                    ${option('', `Default (${type.category || 'none'})`, mine.category || '')}
                    ${categories.map((name) => option(name, name, mine.category || '')).join('')}
                  </select>
                </div>
                <div class="col-6 col-sm-5">
                  <select class="form-select form-select-sm" data-target-field="destination" aria-label="${escapeHtml(type.label)} destination">
                    ${option('', `Default (${type.destination})`, mine.destination || '')}
                    ${targets.destinations.map((path) => option(path, path, mine.destination || '')).join('')}
                  </select>
                </div>
              </div>`;
        }).join('') || '<span class="text-body-secondary">Unavailable.</span>';
        $('user-edit-targets-section').open = Object.keys(current).length > 0;
    }

    // Content limits: MAM content flags and categories this user doesn't see.
    let categoryGroups = null;
    async function loadCategoryGroups() {
        if (categoryGroups) return categoryGroups;
        try {
            const url = window.LEGACY_CATEGORY_URL || `${BASE}/static/categoryDefinitionsLegacy.json`;
            categoryGroups = (await (await fetch(url)).json()).categories || [];
        } catch (error) {
            categoryGroups = [];
        }
        return categoryGroups;
    }

    async function renderUserLimits(limits) {
        const flags = new Set((limits.hide_flags || []).map(String));
        document.querySelectorAll('#user-edit-limit-flags input').forEach((box) => { box.checked = flags.has(box.value); });
        const select = $('user-edit-limit-categories');
        if (!select) return;
        const hidden = new Set((limits.hide_categories || []).map(String));
        const groups = await loadCategoryGroups();
        select.innerHTML = groups.map((group) => `
            <optgroup label="${escapeHtml(group.name)}">
              ${(group.subcategories || []).map((c) => `<option value="${escapeHtml(c.category)}" ${hidden.has(String(c.category)) ? 'selected' : ''}>${escapeHtml(c.name)}</option>`).join('')}
            </optgroup>`).join('');
        $('user-edit-limits-section').open = flags.size > 0 || hidden.size > 0;
    }

    function renderUserUsage(user) {
        const setting = user?.usage_limits || { custom: false };
        const role = user?.role || $('user-edit-role')?.value;
        $('user-edit-usage-custom').checked = !!setting.custom;
        fillLimitFields('user-usage', setting.custom ? setting : (authSettings?.settings.AUTH_USER_LIMITS || null));
        $('user-edit-usage-fields').classList.toggle('d-none', !setting.custom);
        $('user-edit-usage-default').textContent = `The limits for every user: ${describeLimits(authSettings?.settings.AUTH_USER_LIMITS)}.`;
        $('user-edit-usage-default').classList.toggle('d-none', !!setting.custom);
        const used = describeUsage(user?.usage);
        $('user-edit-usage').textContent = role === 'admin' ? 'Administrators have no limits.' : (used || '');
        $('user-edit-usage').classList.toggle('d-none', !(role === 'admin' || used));
        $('user-edit-usage-section').open = !!setting.custom;
    }

    function collectUserUsage() {
        if (!$('user-edit-usage-custom').checked) return { custom: false };
        return { custom: true, ...collectLimitFields('user-usage') };
    }

    function collectUserLimits() {
        return {
            hide_flags: [...document.querySelectorAll('#user-edit-limit-flags input:checked')].map((box) => Number(box.value)),
            hide_categories: [...($('user-edit-limit-categories')?.selectedOptions || [])].map((o) => o.value),
        };
    }

    function collectUserTargets() {
        const result = {};
        document.querySelectorAll('#user-edit-targets [data-target-type]').forEach((row) => {
            const category = row.querySelector('[data-target-field="category"]').value;
            const destination = row.querySelector('[data-target-field="destination"]').value;
            if (category || destination) result[row.dataset.targetType] = { category, destination };
        });
        return result;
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
                await api(`/api/users/${data.user.id}/download-defaults`, { method: 'PUT', body: { download_defaults: collectUserTargets() } });
                await api(`/api/users/${data.user.id}/content-limits`, { method: 'PUT', body: { content_limits: collectUserLimits() } });
                await api(`/api/users/${data.user.id}/usage-limits`, { method: 'PUT', body: { usage_limits: collectUserUsage() } });
                await saveUserHardcover(data.user.id);
                toast(data.message, 'success');
            } else {
                if (!$('user-edit-enabled-row').classList.contains('d-none')) fields.enabled = $('user-edit-enabled').checked;
                await api(`/api/users/${id}`, { method: 'PATCH', body: fields });
                if (password) await api(`/api/users/${id}/password`, { method: 'POST', body: { password } });
                if (proxySubject) await api(`/api/users/${id}/identities`, { method: 'POST', body: { subject: proxySubject } });
                await api(`/api/users/${id}/download-defaults`, { method: 'PUT', body: { download_defaults: collectUserTargets() } });
                await api(`/api/users/${id}/content-limits`, { method: 'PUT', body: { content_limits: collectUserLimits() } });
                await api(`/api/users/${id}/usage-limits`, { method: 'PUT', body: { usage_limits: collectUserUsage() } });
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

    // ------------------------------------------------------------------ invitations
    async function loadInvites() {
        const box = $('invites-list');
        if (!box) return;
        try {
            const data = await api('/api/invites');
            const now = Date.now();
            const shown = (data.invites || []).filter((invite) => invite.usable || (invite.joined || []).length
                || now - new Date(invite.created_at).getTime() < 7 * 86400 * 1000);
            box.classList.toggle('d-none', !shown.length);
            $('invites-items').innerHTML = shown.map((invite) => {
                const joined = (invite.joined || []).length ? ` · joined: ${invite.joined.map(escapeHtml).join(', ')}` : '';
                let state;
                if (invite.revoked_at) state = 'withdrawn';
                else if (invite.uses >= invite.max_uses) state = 'used';
                else if (!invite.usable) state = 'expired';
                else state = `${invite.max_uses - invite.uses} of ${invite.max_uses} left · expires ${escapeHtml(new Date(invite.expires_at).toLocaleDateString())}`;
                return `<li class="list-group-item d-flex justify-content-between align-items-center gap-2">
                    <span class="min-w-0"><span class="fw-semibold">${escapeHtml(invite.label || 'Invitation')}</span>
                    <span class="text-body-secondary"> · ${escapeHtml(POLICY_TEXT[invite.download_policy] || invite.download_policy)} · ${state}${joined}</span></span>
                    ${invite.usable ? `<button type="button" class="btn btn-sm btn-link text-danger p-0" data-invite-revoke="${invite.id}">Withdraw</button>` : ''}
                  </li>`;
            }).join('');
        } catch (error) {
            box.classList.add('d-none');
        }
    }

    function openInviteDialog() {
        $('invite-form').reset();
        fillSelect($('invite-policy'), usersData.download_policies, authSettings?.settings.AUTH_DEFAULT_DOWNLOAD_POLICY || 'approval');
        $('invite-fields').classList.remove('d-none');
        $('invite-result').classList.add('d-none');
        $('invite-create').classList.remove('d-none');
        $('invite-close').textContent = 'Cancel';
        showError($('invite-error'), '');
        bootstrap.Modal.getOrCreateInstance($('inviteModal')).show();
    }

    async function createInvite(event) {
        event.preventDefault();
        const button = $('invite-create');
        setBusy(button, true);
        try {
            const data = await api('/api/invites', { method: 'POST', body: {
                label: $('invite-label').value.trim(),
                download_policy: $('invite-policy').value,
                days: Number($('invite-days').value),
                max_uses: Number($('invite-uses').value),
            } });
            $('invite-url').value = data.url;
            $('invite-fields').classList.add('d-none');
            $('invite-result').classList.remove('d-none');
            button.classList.add('d-none');
            $('invite-close').textContent = 'Done';
            $('invite-url').select();
            loadInvites();
        } catch (error) {
            showError($('invite-error'), error.message);
        } finally {
            setBusy(button, false);
        }
    }

    function initInvites() {
        if (!$('inviteModal') || !$('users-invite-button')) return;
        $('users-invite-button').addEventListener('click', openInviteDialog);
        $('invite-form').addEventListener('submit', createInvite);
        $('invite-copy').addEventListener('click', async () => {
            try {
                await navigator.clipboard.writeText($('invite-url').value);
                toast('Link copied.', 'success');
            } catch (error) {
                $('invite-url').select();
            }
        });
        $('invites-items').addEventListener('click', async (event) => {
            const revoke = event.target.closest('[data-invite-revoke]');
            if (!revoke || !window.confirm('Withdraw this invitation? The link stops working.')) return;
            try {
                const data = await api(`/api/invites/${revoke.dataset.inviteRevoke}`, { method: 'DELETE' });
                toast(data.message, 'success');
            } catch (error) {
                toast(error.message, 'danger');
            }
            loadInvites();
        });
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
            AUTH_PASSKEYS_ENABLED: $('auth-passkeys-enabled').checked,
            AUTH_PUBLIC_URL: $('auth-public-url').value.trim(),
            AUTH_GUEST_ENABLED: $('auth-guest-enabled').checked,
            AUTH_GUEST_SEARCHES_PER_HOUR: $('auth-guest-searches').value,
            AUTH_GUEST_SHOW_STATUS: $('auth-guest-show-status').checked,
            AUTH_GUEST_ALLOW_REQUESTS: $('auth-guest-allow-requests').checked,
            AUTH_GUEST_REQUESTS_PER_HOUR: $('auth-guest-requests').value,
            AUTH_GUEST_DOWNLOAD_POLICY: guestDownloadPolicy(),
            AUTH_GUEST_DOWNLOADS_PER_HOUR: $('auth-guest-downloads').value,
            AUTH_USER_LIMITS: collectLimitFields('auth-user-limits'),
        };
        if (body.AUTH_GUEST_ENABLED && !authSettings?.settings.AUTH_GUEST_ENABLED
            && !window.confirm('Turn on guest access?\n\nAnyone who can reach MouseSearch will be able to search MyAnonaMouse '
                + 'through your account without signing in. MyAnonaMouse holds you responsible for how your account is used.\n\n'
                + 'Only do this on a private network or behind a reverse proxy that limits who gets in.')) {
            return;
        }
        const guestsOn = body.AUTH_GUEST_ENABLED;
        if (guestsOn && body.AUTH_GUEST_DOWNLOAD_POLICY
            && body.AUTH_GUEST_DOWNLOAD_POLICY !== (authSettings?.settings.AUTH_GUEST_DOWNLOAD_POLICY || '')
            && !window.confirm((body.AUTH_GUEST_DOWNLOAD_POLICY === 'unrestricted'
                ? 'Let guests download any book?\n\nAnyone who can reach MouseSearch will be able to add torrents to your '
                    + 'torrent client without signing in, using up your MyAnonaMouse upload credit. '
                : 'Let guests download freeleech books?\n\nAnyone who can reach MouseSearch will be able to add torrents to your '
                    + 'torrent client without signing in, and you\'ll have to seed them. ')
                + 'MyAnonaMouse holds you responsible for how your account is used.')) {
            return;
        }
        if (guestsOn && body.AUTH_GUEST_ALLOW_REQUESTS && !authSettings?.settings.AUTH_GUEST_ALLOW_REQUESTS
            && !window.confirm('Let guests request books?\n\nAnyone who can reach MouseSearch will be able to send you '
                + 'requests without signing in. Nothing is downloaded until you approve a request.')) {
            return;
        }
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
        $('auth-guest-enabled').addEventListener('change', syncGuestFields);
        ['auth-guest-allow-requests', 'auth-guest-allow-downloads', 'auth-guest-freeleech-only'].forEach((id) => {
            $(id).addEventListener('change', syncGuestFields);
        });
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
        initProviderEditor();
        $('users-table-body').addEventListener('click', (event) => {
            const button = event.target.closest('[data-user-edit]');
            if (!button) return;
            const user = usersData.users.find((u) => String(u.id) === button.dataset.userEdit);
            if (user) openUserEditor(user);
        });

        $('user-edit-form')?.addEventListener('submit', saveUser);
        $('user-edit-usage-custom')?.addEventListener('change', (event) => {
            const custom = event.target.checked;
            $('user-edit-usage-fields').classList.toggle('d-none', !custom);
            $('user-edit-usage-default').classList.toggle('d-none', custom);
        });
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
        $('user-edit-signin-link')?.addEventListener('click', async () => {
            try {
                const data = await api(`/api/users/${$('user-edit-id').value}/signin-link`, { method: 'POST' });
                $('user-edit-signin-link-url').value = data.url;
                $('user-edit-signin-link-box').classList.remove('d-none');
                $('user-edit-signin-link-url').select();
                toast(data.message, 'success');
            } catch (error) {
                showError($('user-edit-error'), error.message);
            }
        });
        $('user-edit-signin-link-copy')?.addEventListener('click', async () => {
            try {
                await navigator.clipboard.writeText($('user-edit-signin-link-url').value);
                toast('Copied.', 'success');
            } catch (error) {
                $('user-edit-signin-link-url').select();
            }
        });
        $('user-edit-passkeys-remove')?.addEventListener('click', async () => {
            if (!window.confirm('Remove all of this user\'s passkeys?')) return;
            try {
                const data = await api(`/api/users/${$('user-edit-id').value}/passkeys`, { method: 'DELETE' });
                toast(data.message, 'success');
                $('user-edit-passkeys-remove').classList.add('d-none');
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
                    method: 'DELETE', body: { subject: button.dataset.unlinkSubject, provider: button.dataset.unlinkProvider },
                });
                button.closest('.badge')?.remove();
                loadAdminData();
            } catch (error) {
                showError($('user-edit-error'), error.message);
            }
        });
    }

    // ------------------------------------------------------------------ profile & preferences
    const signedIn = authEnabled && !!account && !account.guest;
    let profile = account ? { ...account } : null;

    async function profileApi(method, body) {
        const data = await api('/api/account/profile', { method, body });
        profile = data.account || profile;
        return profile;
    }

    function renderAvatar() {
        const preview = $('profile-avatar-preview');
        const url = profile?.avatar_url || '';
        if (preview) {
            preview.style.backgroundImage = url ? `url("${url}")` : '';
            preview.textContent = url ? '' : (profile?.display_name || profile?.username || '?').trim().charAt(0).toUpperCase();
        }
        $('profile-avatar-remove')?.classList.toggle('d-none', !url);
        // The account menu button: the picture, or the person icon.
        const button = document.querySelector('#account-menu .account-menu-button');
        if (!button) return;
        button.querySelector('#account-menu-avatar, #account-menu-avatar-icon')?.remove();
        const el = document.createElement(url ? 'img' : 'i');
        if (url) {
            el.src = url;
            el.alt = '';
            el.className = 'account-avatar me-1';
            el.id = 'account-menu-avatar';
        } else {
            el.className = 'bi bi-person-circle me-1';
            el.id = 'account-menu-avatar-icon';
        }
        button.prepend(el);
    }

    // Crop to the middle square and shrink to 256px in the browser: small uploads,
    // and re-encoding drops photo metadata such as GPS location.
    async function squareAvatar(file) {
        const SIZE = 256;
        let source;
        try {
            source = await createImageBitmap(file);
        } catch (error) {
            source = await new Promise((resolve, reject) => {
                const img = new Image();
                img.onload = () => resolve(img);
                img.onerror = () => reject(new Error("That file isn't a picture this browser can open."));
                img.src = URL.createObjectURL(file);
            });
        }
        const width = source.width || source.naturalWidth;
        const height = source.height || source.naturalHeight;
        const side = Math.min(width, height);
        const canvas = document.createElement('canvas');
        canvas.width = SIZE;
        canvas.height = SIZE;
        const ctx = canvas.getContext('2d');
        ctx.imageSmoothingQuality = 'high';
        ctx.drawImage(source, (width - side) / 2, (height - side) / 2, side, side, 0, 0, SIZE, SIZE);
        const encode = (type, quality) => new Promise((resolve) => canvas.toBlob(resolve, type, quality));
        let blob = await encode('image/webp', 0.85);
        if (!blob || blob.type !== 'image/webp') blob = await encode('image/jpeg', 0.88);  // Safari can't write WebP
        if (!blob) throw new Error("Couldn't prepare that picture.");
        return blob;
    }

    function initProfile() {
        if (!signedIn) return;
        const errorEl = $('profile-error');
        renderAvatar();

        $('profile-avatar-input')?.addEventListener('change', async (event) => {
            const file = event.target.files?.[0];
            event.target.value = '';
            if (!file) return;
            const choose = $('profile-avatar-choose');
            choose?.classList.add('disabled');
            showError(errorEl, '');
            try {
                const blob = await squareAvatar(file);
                const form = new FormData();
                form.append('avatar', blob, blob.type === 'image/webp' ? 'avatar.webp' : 'avatar.jpg');
                const response = await fetch(`${BASE}/api/account/avatar`, {
                    method: 'POST', body: form, headers: { Accept: 'application/json' },
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok) throw new Error(data.message || data.error || `Upload failed (${response.status})`);
                profile = data.account || profile;
                renderAvatar();
                toast('Profile picture updated.', 'success');
            } catch (error) {
                showError(errorEl, error.message);
            } finally {
                choose?.classList.remove('disabled');
            }
        });

        $('profile-avatar-remove')?.addEventListener('click', async (event) => {
            const button = event.currentTarget;
            setBusy(button, true);
            try {
                const data = await api('/api/account/avatar', { method: 'DELETE' });
                profile = data.account || profile;
                renderAvatar();
            } catch (error) {
                showError(errorEl, error.message);
            } finally {
                setBusy(button, false);
            }
        });

        $('profile-name-form')?.addEventListener('submit', async (event) => {
            event.preventDefault();
            const submit = event.currentTarget.querySelector('button[type="submit"]');
            setBusy(submit, true);
            showError(errorEl, '');
            try {
                await profileApi('PATCH', { display_name: $('profile-display-name').value });
                const name = profile.display_name || profile.username;
                const label = $('account-menu-name');
                if (label) label.textContent = name;
                renderAvatar();
                toast('Display name saved.', 'success');
            } catch (error) {
                showError(errorEl, error.message);
            } finally {
                setBusy(submit, false);
            }
        });

        // Theme: the same choice as Settings > General > Appearance, saved to the profile.
        const syncThemeRadios = (theme) => {
            const radio = $(`profile-theme-${theme}`);
            if (radio) radio.checked = true;
        };
        syncThemeRadios(window.MouseSearchTheme?.get() || 'auto');
        document.querySelectorAll('input[name="profile-theme"]').forEach((radio) => {
            radio.addEventListener('change', () => {
                if (radio.checked) window.MouseSearchTheme?.set(radio.value);
            });
        });
        window.addEventListener('mousesearch:theme-change', async (event) => {
            const theme = event.detail?.theme;
            syncThemeRadios(theme);
            try {
                await profileApi('PATCH', { theme });
            } catch (error) {
                toast(`Couldn't save your theme: ${error.message}`, 'warning');
            }
        });

        $('profile-haptics')?.addEventListener('change', async (event) => {
            const enabled = event.currentTarget.checked;
            window.HAPTICS_ENABLED = enabled;
            if (typeof window.setHapticsEnabled === 'function') window.setHapticsEnabled(enabled);
            if (enabled && typeof window.triggerHaptic === 'function') window.triggerHaptic('light');
            try {
                await profileApi('PATCH', { haptics: enabled });
            } catch (error) {
                showError(errorEl, error.message);
            }
        });

        // Notifications: ntfy, Gotify or a webhook of the person's own.
        const NOTIFY_TEXT = {
            ntfy: { url: 'Topic address', placeholder: 'https://ntfy.sh/your-topic', token: 'Access token (optional)',
                hint: 'Pick a hard-to-guess topic name, then subscribe to it in the ntfy app.' },
            gotify: { url: 'Gotify server', placeholder: 'https://gotify.example.com', token: 'Application token',
                hint: 'Create an application in Gotify and paste its token.' },
            webhook: { url: 'Webhook URL', placeholder: 'https://example.com/hook', token: 'Bearer token (optional)',
                hint: 'MouseSearch POSTs JSON: event, title, message and details.' },
        };
        const notifyForm = $('profile-notify-form');
        const syncNotifyLabels = () => {
            const text = NOTIFY_TEXT[$('profile-notify-service').value] || NOTIFY_TEXT.ntfy;
            $('profile-notify-url-label').textContent = text.url;
            $('profile-notify-url').placeholder = text.placeholder;
            const saved = profile?.notifications || {};
            $('profile-notify-token-label').textContent = saved.has_token ? `${text.token}: saved, leave blank to keep` : text.token;
            $('profile-notify-hint').textContent = text.hint;
        };
        const fillNotify = () => {
            const saved = profile?.notifications || {};
            $('profile-notify-service').value = saved.service || 'ntfy';
            $('profile-notify-url').value = saved.url || '';
            $('profile-notify-token').value = '';
            const events = new Set(saved.url ? saved.events : ['requests', 'downloads', 'watches']);
            document.querySelectorAll('#profile-notify-events input').forEach((box) => { box.checked = events.has(box.value); });
            syncNotifyLabels();
        };
        const notifyBody = () => ({
            service: $('profile-notify-service').value,
            url: $('profile-notify-url').value.trim(),
            token: $('profile-notify-token').value.trim(),
            events: [...document.querySelectorAll('#profile-notify-events input:checked')].map((box) => box.value),
        });
        if (notifyForm) {
            fillNotify();
            $('profile-notify-service').addEventListener('change', syncNotifyLabels);
            notifyForm.addEventListener('submit', async (event) => {
                event.preventDefault();
                const submit = notifyForm.querySelector('button[type="submit"]');
                setBusy(submit, true);
                showError(errorEl, '');
                try {
                    const data = await api('/api/account/notifications', { method: 'PUT', body: notifyBody() });
                    profile = data.account || profile;
                    fillNotify();
                    toast(profile.notifications?.url ? 'Notifications saved.' : 'Notifications turned off.', 'success');
                } catch (error) {
                    showError(errorEl, error.message);
                } finally {
                    setBusy(submit, false);
                }
            });
            $('profile-notify-test').addEventListener('click', async (event) => {
                const button = event.currentTarget;
                setBusy(button, true);
                showError(errorEl, '');
                try {
                    const data = await api('/api/account/notifications/test', { method: 'POST', body: notifyBody() });
                    toast(data.message, 'success');
                } catch (error) {
                    showError(errorEl, error.message);
                } finally {
                    setBusy(button, false);
                }
            });
        }

        $('profile-kindle-form')?.addEventListener('submit', async (event) => {
            event.preventDefault();
            const submit = event.currentTarget.querySelector('button[type="submit"]');
            setBusy(submit, true);
            showError(errorEl, '');
            try {
                await profileApi('PATCH', { kindle_email: $('profile-kindle-email').value });
                $('profile-kindle-email').value = profile.kindle_email || '';
                window.KINDLE_AVAILABLE = !!profile.kindle_email || isAdmin;
                toast(profile.kindle_email ? 'Kindle address saved.' : 'Kindle address removed.', 'success');
            } catch (error) {
                showError(errorEl, error.message);
            } finally {
                setBusy(submit, false);
            }
        });
        $('profile-kindle-auto')?.addEventListener('change', async (event) => {
            const box = event.currentTarget;
            try {
                await profileApi('PATCH', { kindle_auto_send: box.checked });
                if (box.checked && !profile.kindle_email) {
                    showError(errorEl, 'Add your Kindle address too, or nothing will be sent.');
                }
            } catch (error) {
                box.checked = !box.checked;
                showError(errorEl, error.message);
            }
        });

        $('profile-make-default')?.addEventListener('click', async (event) => {
            const button = event.currentTarget;
            if (!window.confirm('Make your sort order, result card details, default search filters and haptics setting '
                + 'the default for everyone who hasn\'t chosen their own (new users and guests too)?')) return;
            setBusy(button, true);
            try {
                const data = await api('/api/account/prefs/default', { method: 'POST' });
                toast(data.message, 'success');
            } catch (error) {
                showError(errorEl, error.message);
            } finally {
                setBusy(button, false);
            }
        });
    }

    window.MouseSearchRequests = { offerRequest, refresh: refreshRequests };

    document.addEventListener('DOMContentLoaded', () => {
        initAccountMenu();
        initProfile();
        initSecurity();
        showNotice();
        initHardcoverLink();
        initRequestFlow();
        initRequestsPanel();
        initWishes();
        initDownloadsPanel();
        initAdmin();
        if (isAdmin) initInvites();
    });
})();
