import type { CredentialView } from '@/api/types';

/** The catalogue is keyed by provider, while model selections retain the exact credential ID. */
export async function loadCredentialModels<T>(
	credentials: CredentialView[],
	loadModels: (provider: string) => Promise<T[]>,
	signal: AbortSignal,
	includeEmpty: boolean,
) {
	const providers = new Map<string, CredentialView[]>();
	for (const credential of credentials) {
		const type = credential.data.type;
		if (typeof type !== 'string' || !type) continue;
		const group = providers.get(type);
		if (group) group.push(credential);
		else providers.set(type, [credential]);
	}
	const groups: Record<string, { credential: CredentialView; models: T[] }[]> = {};
	await Promise.all(
		Array.from(providers, async ([type, entries]) => {
			signal.throwIfAborted();
			let models: T[] = [];
			try {
				models = await loadModels(type);
			} catch {
				signal.throwIfAborted();
			}
			if (includeEmpty || models.length)
				groups[type] = entries.map((credential) => ({ credential, models }));
		}),
	);
	return groups;
}
