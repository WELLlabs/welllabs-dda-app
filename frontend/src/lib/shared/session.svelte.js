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
	} finally {
		user = null;
	}
	// Common login: also end the authentik session (redirects back to the landing page).
	if (await oidcEnabled()) await oidcSignOut();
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
