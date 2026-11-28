/* Sign-in page: passkeys from the button or the browser's autofill. */
(function () {
    'use strict';

    const page = document.getElementById('login-page');
    const button = document.getElementById('passkey-signin');
    const errorEl = document.getElementById('passkey-error');
    const passkeys = window.MouseSearchPasskeys;
    if (!page || !button || !passkeys) return;
    const base = page.dataset.base || '';
    const next = page.dataset.next || '/';
    let conditional = null;

    function showError(message) {
        errorEl.textContent = message || '';
        errorEl.classList.toggle('d-none', !message);
    }

    async function post(path, body) {
        const response = await fetch(`${base}${path}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
            body: JSON.stringify(body || {}),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.message || `Sign-in failed (${response.status}).`);
        return data;
    }

    async function signIn({ mediation, signal } = {}) {
        const { ceremony, options } = await post('/passkey/login/options');
        const credential = await passkeys.get(options, { mediation, signal });
        const result = await post('/passkey/login/verify', { ceremony, credential, next });
        window.location.href = `${base}${result.next || '/'}`;
    }

    if (!passkeys.supported()) {
        button.disabled = true;
        showError(passkeys.unavailableReason());
        return;
    }

    button.addEventListener('click', async () => {
        conditional?.abort();
        showError('');
        button.disabled = true;
        try {
            await signIn();
        } catch (error) {
            showError(error.name ? passkeys.friendlyError(error) : error.message);
            button.disabled = false;
            startConditional();
        }
    });

    // Offer passkeys in the username field's autofill where the browser can.
    async function startConditional() {
        if (!(await passkeys.conditionalAvailable())) return;
        conditional = new AbortController();
        try {
            await signIn({ mediation: 'conditional', signal: conditional.signal });
        } catch (error) {
            if (error.name !== 'AbortError' && error.name !== 'NotAllowedError') {
                showError(error.name ? passkeys.friendlyError(error) : error.message);
            }
        }
    }
    startConditional();
})();
