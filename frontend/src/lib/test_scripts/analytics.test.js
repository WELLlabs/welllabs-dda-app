import { beforeEach, describe, expect, it, vi } from 'vitest';

const tags = () => document.querySelectorAll('script[src*="googletagmanager.com"]');

describe('startAnalytics', () => {
	let startAnalytics;

	beforeEach(async () => {
		vi.resetModules();
		tags().forEach((tag) => tag.remove());
		delete window.dataLayer;
		({ startAnalytics } = await import('$lib/shared/analytics.js'));
	});

	it('loads the tag once and configures the property', () => {
		startAnalytics('/wst/home');
		startAnalytics('/wst/diagnose');
		expect(tags()).toHaveLength(1);
		expect(window.dataLayer.map((entry) => entry[0])).toEqual(['js', 'config']);
		expect(window.dataLayer[1][1]).toBe('G-XFJ86RWKGG');
	});

	it.each(['/wst/auth/callback', '/wst/verify', '/wst/reset-password/'])(
		'waits until the user leaves %s',
		(path) => {
			startAnalytics(path);
			expect(tags()).toHaveLength(0);
			startAnalytics('/wst/home');
			expect(tags()).toHaveLength(1);
		}
	);
});
