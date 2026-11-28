/*
 * WebAuthn helpers shared by the sign-in page and the account menu.
 * The server sends py_webauthn's JSON options; these turn them into browser
 * calls and the resulting credentials back into JSON.
 */
(function () {
    'use strict';

    const supported = () => !!(window.PublicKeyCredential && navigator.credentials && window.isSecureContext);

    function unavailableReason() {
        if (!window.isSecureContext) {
            return 'Passkeys need a secure connection: open MouseSearch over HTTPS (or on localhost).';
        }
        if (!window.PublicKeyCredential) return "This browser doesn't support passkeys.";
        return '';
    }

    function toBytes(value) {
        const base64 = value.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(value.length / 4) * 4, '=');
        return Uint8Array.from(atob(base64), (c) => c.charCodeAt(0));
    }

    function toBase64url(buffer) {
        const bytes = new Uint8Array(buffer);
        let binary = '';
        bytes.forEach((b) => { binary += String.fromCharCode(b); });
        return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
    }

    function creationOptions(json) {
        if (PublicKeyCredential.parseCreationOptionsFromJSON) return PublicKeyCredential.parseCreationOptionsFromJSON(json);
        return {
            ...json,
            challenge: toBytes(json.challenge),
            user: { ...json.user, id: toBytes(json.user.id) },
            excludeCredentials: (json.excludeCredentials || []).map((c) => ({ ...c, id: toBytes(c.id) })),
        };
    }

    function requestOptions(json) {
        if (PublicKeyCredential.parseRequestOptionsFromJSON) return PublicKeyCredential.parseRequestOptionsFromJSON(json);
        return {
            ...json,
            challenge: toBytes(json.challenge),
            allowCredentials: (json.allowCredentials || []).map((c) => ({ ...c, id: toBytes(c.id) })),
        };
    }

    function credentialJSON(credential) {
        if (typeof credential.toJSON === 'function') {
            try { return credential.toJSON(); } catch (error) { /* fall through */ }
        }
        const response = credential.response;
        const json = {
            id: credential.id,
            rawId: toBase64url(credential.rawId),
            type: credential.type,
            authenticatorAttachment: credential.authenticatorAttachment || undefined,
            clientExtensionResults: credential.getClientExtensionResults ? credential.getClientExtensionResults() : {},
            response: { clientDataJSON: toBase64url(response.clientDataJSON) },
        };
        if (response.attestationObject) {
            json.response.attestationObject = toBase64url(response.attestationObject);
            json.response.transports = response.getTransports ? response.getTransports() : [];
        } else {
            json.response.authenticatorData = toBase64url(response.authenticatorData);
            json.response.signature = toBase64url(response.signature);
            if (response.userHandle) json.response.userHandle = toBase64url(response.userHandle);
        }
        return json;
    }

    function friendlyError(error) {
        if (!error) return 'Passkey request failed.';
        if (error.name === 'NotAllowedError') return 'The passkey request was cancelled or timed out.';
        if (error.name === 'InvalidStateError') return 'This device already has a passkey for your account.';
        if (error.name === 'SecurityError') return "This address can't use passkeys. Check the MouseSearch address in Settings → Users.";
        return error.message || String(error);
    }

    async function create(optionsJSON) {
        const credential = await navigator.credentials.create({ publicKey: creationOptions(optionsJSON) });
        return credentialJSON(credential);
    }

    async function get(optionsJSON, { signal, mediation } = {}) {
        const request = { publicKey: requestOptions(optionsJSON) };
        if (signal) request.signal = signal;
        if (mediation) request.mediation = mediation;
        const credential = await navigator.credentials.get(request);
        return credentialJSON(credential);
    }

    async function conditionalAvailable() {
        return supported() && typeof PublicKeyCredential.isConditionalMediationAvailable === 'function'
            && PublicKeyCredential.isConditionalMediationAvailable();
    }

    window.MouseSearchPasskeys = { supported, unavailableReason, create, get, conditionalAvailable, friendlyError };
})();
