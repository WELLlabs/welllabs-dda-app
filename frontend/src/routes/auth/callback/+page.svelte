<script>
	import { onMount } from 'svelte';
	import { goto } from '$app/navigation';
	import { session } from '$lib/shared/session.svelte.js';
	import { oidcHandleCallback } from '$lib/shared/oidc.js';
	import { appPath } from '$lib/shared/paths.js';

	let error = $state('');

	onMount(async () => {
		try {
			const returnTo = await oidcHandleCallback();
			await session.loadSession();
			await goto(returnTo, { replaceState: true });
		} catch (err) {
			console.error(err);
			error = String(err?.message ?? err) || 'Sign in could not be completed.';
		}
	});
</script>

<svelte:head>
	<title>Signing in · Water Security Toolbox</title>
</svelte:head>

<div class="flex min-h-screen flex-col items-center justify-center gap-3 bg-white font-body text-brand-steel">
	{#if error}
		<p class="m-0">Sign in could not be completed: {error}</p>
		<a href={appPath('/login')} class="text-diagnose hover:underline">Try again</a>
	{:else}
		<p class="m-0">Signing you in…</p>
	{/if}
</div>
