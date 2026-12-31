/**
 * Google Analytics (GA4).
 *
 * The tag is loaded once. After that GA4 enhanced measurement records in-app
 * navigations itself, so do not also send page_view events by hand.
 */

import { appPath } from '$lib/shared/paths.js';

export const GA_ID = 'G-XFJ86RWKGG';

/** Pages whose URL carries a one-time code or token, which must not reach Google. */
const SENSITIVE_PATHS = ['/auth/callback', '/verify', '/reset-password'].map((path) => appPath(path));

let started = false;

/**
 * Load the tag, unless it is already loaded or this page's URL is sensitive.
 * @param {string} pathname
 */
export function startAnalytics(pathname) {
	const path = pathname.replace(/\/+$/, '');
	if (started || SENSITIVE_PATHS.includes(path)) return;
	started = true;

	window.dataLayer = window.dataLayer || [];
	function gtag() {
		// gtag.js needs the Arguments object itself, not an array.
		window.dataLayer.push(arguments);
	}
	gtag('js', new Date());
	gtag('config', GA_ID);

	const script = document.createElement('script');
	script.async = true;
	script.src = `https://www.googletagmanager.com/gtag/js?id=${GA_ID}`;
	document.head.appendChild(script);
}
