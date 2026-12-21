/** Reactive current-user session store, backed by the HttpOnly session cookie. */

import { logout as apiLogout } from '$lib/modules/accounts/api.js';
import { apiPath } from '$lib/shared/paths.js';
import { oidcEnabled, oidcSignOut } from '$lib/shared/oidc.js';

let user = $state(null);
let loading = $state(true);
let loaded = $state(false);
// Bumped by every change to `user`. A loadSession() that started before a newer
// change (sign-in, sign-out, a later load) must not overwrite it with its stale answer.
let generation = 0;

const ME_TIMEOUT_MS = 8000;
const ME_ATTEMPTS = 3;

/**
 * Ask the backend who is signed in.
 * @returns {Promise<object | null>} the user, or null only when the backend says "not signed in" (401/403)
 * @throws when the backend could not answer (timeout, network, 5xx), so a slow or busy
 *   server is not mistaken for a sign-out
 */
async function fetchSessionUser() {
	const res = await fetch(apiPath('/accounts/auth/me'), {
		credentials: 'include',
		cache: 'no-store',
		signal: AbortSignal.timeout(ME_TIMEOUT_MS)
	});
	if (res.status === 401 || res.status === 403) return null;
	if (!res.ok) throw new Error(`Session check failed (${res.status})`);
	return res.json();
}

async function loadSession() {
	const myGeneration = ++generation;
	loading = true;
	let next = null;
	for (let attempt = 0; attempt < ME_ATTEMPTS; attempt++) {
		try {
			next = await fetchSessionUser();
			break;
		} catch (err) {
			if (myGeneration !== generation) return;
			if (attempt === ME_ATTEMPTS - 1) {
				// Still unreachable: treat as signed out so the UI never hangs on "Loading…".
				console.warn('Could not check the session', err);
				next = null;
			} else {
				await new Promise((r) => setTimeout(r, 700 * (attempt + 1)));
			}
		}
	}
	if (myGeneration !== generation) return; // a newer sign-in / load already decided
	user = next;
	loading = false;
	loaded = true;
}

function setUser(next) {
	generation++;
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
	generation++;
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
