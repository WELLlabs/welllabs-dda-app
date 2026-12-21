/**
 * WELL Labs common login (authentik OIDC).
 *
 * Config comes from the backend (/auth/oidc/config), so the same build works on
 * every environment: beta sets OIDC_AUTHORITY / OIDC_CLIENT_ID in its secret,
 * environments without them keep the built-in email/password login.
 *
 * After authentik sends the user back to /auth/callback, the ID token is
 * exchanged for the app's normal HttpOnly session cookie.
 */

import { UserManager, WebStorageStateStore } from 'oidc-client-ts';
import { base } from '$app/paths';
import { appPath, apiPath } from '$lib/shared/paths.js';

/** @type {Promise<{ enabled: boolean, authority?: string, client_id?: string }> | null} */
let configPromise = null;
/** @type {UserManager | null} */
let manager = null;

/** @returns {Promise<{ enabled: boolean, authority?: string, client_id?: string }>} */
export function getOidcConfig() {
	if (!configPromise) {
		configPromise = fetch(apiPath('/accounts/auth/oidc/config'), {
			credentials: 'include',
			signal: AbortSignal.timeout(8000)
		})
			.then((res) => (res.ok ? res.json() : { enabled: false }))
			.catch(() => {
				// Retry on the next call rather than caching a transient failure.
				configPromise = null;
				return { enabled: false };
			});
	}
	return configPromise;
}

export async function oidcEnabled() {
	return (await getOidcConfig()).enabled === true;
}

async function getManager() {
	if (manager) return manager;
	const config = await getOidcConfig();
	if (!config.enabled) throw new Error('Common login is not configured');
	const origin = window.location.origin;
	manager = new UserManager({
		authority: config.authority,
		client_id: config.client_id,
		redirect_uri: `${origin}${appPath('/auth/callback')}`,
		post_logout_redirect_uri: `${origin}${base}/`,
		response_type: 'code',
		scope: 'openid profile email',
		automaticSilentRenew: false,
		userStore: new WebStorageStateStore({ store: window.localStorage })
	});
	return manager;
}

/** Only allow same-app relative paths as post-login targets. */
function safeReturnTo(value) {
	if (typeof value !== 'string' || !value.startsWith('/') || value.startsWith('//')) {
		return appPath('/home');
	}
	return value;
}

/**
 * Send the user to the authentik login page.
 * @param {string} [returnTo] — path (with base) to come back to after login
 */
export async function oidcSignIn(returnTo) {
	const mgr = await getManager();
	await mgr.signinRedirect({ state: { returnTo: safeReturnTo(returnTo) } });
}

/**
 * Finish login on /auth/callback: complete the code exchange with authentik,
 * then trade the ID token for the app session cookie.
 * @returns {Promise<string>} path to navigate to
 */
export async function oidcHandleCallback() {
	const mgr = await getManager();
	const user = await mgr.signinRedirectCallback();
	const res = await fetch(apiPath('/accounts/auth/oidc/session'), {
		method: 'POST',
		credentials: 'include',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ id_token: user.id_token })
	});
	if (!res.ok) {
		let detail = `Sign in failed (${res.status})`;
		try {
			const body = await res.json();
			if (body?.detail) detail = String(body.detail);
		} catch {
			/* ignore */
		}
		throw new Error(detail);
	}
	return safeReturnTo(/** @type {{ returnTo?: string }} */ (user.state)?.returnTo);
}

/**
 * Sign out of authentik too (invalidation flow). Falls back to a local sign-out
 * if the end-session redirect cannot start.
 * @returns {Promise<boolean>} true if the browser is being redirected
 */
export async function oidcSignOut() {
	try {
		const mgr = await getManager();
		const user = await mgr.getUser();
		await mgr.removeUser();
		await mgr.signoutRedirect(user?.id_token ? { id_token_hint: user.id_token } : undefined);
		return true;
	} catch (err) {
		console.warn('Common login sign-out failed; signed out locally only', err);
		return false;
	}
}
