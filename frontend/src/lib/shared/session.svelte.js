/** Reactive current-user session store, backed by the HttpOnly session cookie. */

import { me as fetchMe, logout as apiLogout } from '$lib/modules/accounts/api.js';
import { oidcEnabled, oidcSignOut } from '$lib/shared/oidc.js';

let user = $state(null);
let loading = $state(true);
let loaded = $state(false);

async function loadSession() {
	loading = true;
	try {
		// Race the /me fetch against an 8-second timeout so a hanging upstream
		// (e.g. old service on port 8080 absorbing the request) never leaves the
		// UI stuck on "Loading…" indefinitely.
		const timeout = new Promise((_, reject) =>
			setTimeout(() => reject(new Error('session load timed out')), 8000)
		);
		user = await Promise.race([fetchMe(), timeout]);
	} catch {
		user = null;
	} finally {
		loading = false;
		loaded = true;
	}
}

function setUser(next) {
	user = next;
	loaded = true;
	loading = false;
}

async function logout() {
	try {
		await apiLogout();
	} catch (err) {
		console.warn('Sign out request failed', err);
	}
	// Common login: end the authentik session too, BEFORE clearing `user`. Clearing it
	// first makes protected pages bounce to /login, which goes straight back to
	// authentik — still signed in there — and silently signs the user in again.
	// On success the browser leaves for authentik and this promise never settles.
	if (await oidcEnabled()) await oidcSignOut();
	user = null;
}

export const session = {
	get user() {
		return user;
	},
	get loading() {
		return loading;
	},
	get loaded() {
		return loaded;
	},
	loadSession,
	setUser,
	logout
};
