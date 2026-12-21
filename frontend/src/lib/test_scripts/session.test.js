import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('$lib/shared/oidc.js', () => ({ oidcEnabled: async () => false, oidcSignOut: async () => true }));

function deferred() {
	let resolve;
	const promise = new Promise((r) => (resolve = r));
	return { promise, resolve };
}

describe('session store', () => {
	beforeEach(() => {
		vi.resetModules();
		vi.restoreAllMocks();
	});

	it('a slow /me that answers 401 after sign-in does not sign the user out', async () => {
		const pending = deferred();
		vi.spyOn(globalThis, 'fetch').mockReturnValue(pending.promise);
		const { session } = await import('$lib/shared/session.svelte.js');

		const load = session.loadSession(); // page-load probe, before the cookie exists
		session.setUser({ id: 1, name: 'A' }); // password login finished first
		pending.resolve(new Response('{}', { status: 401 }));
		await load;

		expect(session.user).toEqual({ id: 1, name: 'A' });
	});

	it('a server error is retried instead of being taken as signed out', async () => {
		vi.useFakeTimers();
		vi.spyOn(globalThis, 'fetch')
			.mockResolvedValueOnce(new Response('busy', { status: 503 }))
			.mockResolvedValueOnce(new Response(JSON.stringify({ id: 2 }), { status: 200 }));
		const { session } = await import('$lib/shared/session.svelte.js');

		const load = session.loadSession();
		await vi.runAllTimersAsync();
		await load;
		vi.useRealTimers();

		expect(session.user).toEqual({ id: 2 });
		expect(session.loaded).toBe(true);
	});

	it('401 means signed out', async () => {
		vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 401 }));
		const { session } = await import('$lib/shared/session.svelte.js');
		await session.loadSession();
		expect(session.user).toBeNull();
		expect(session.loaded).toBe(true);
	});
});
