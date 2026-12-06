import { useQuery } from '@tanstack/react-query';

import { credentialApi, modelApi } from '@/api';
import type { CredentialView, ModelCard } from '@/api';
import { loadCredentialModels } from '@/lib/credential-models';

export interface CredentialWithModels {
	credential: CredentialView;
	models: ModelCard[];
}

/**
 * Fetches all credentials and their available models, grouped by provider type.
 * Provider type is read from `credential.data.type`.
 * Credentials without a `type` field or whose model fetch fails are silently skipped.
 *
 * One credential list plus one model list per provider — the most expensive
 * fan-out on the page, and every model picker in the app mounts it. Cached
 * under a shared query key that credential mutations invalidate.
 */
async function fetchGroups({
	signal,
}: {
	signal: AbortSignal;
}): Promise<Record<string, CredentialWithModels[]>> {
	const { credentials } = await credentialApi.list(signal);
	return loadCredentialModels(
		credentials,
		async (type) => {
			const { models } = await modelApi.list(type, { signal, silent: true });
			return [...models].sort((a, b) =>
				b.name.localeCompare(a.name, undefined, { numeric: true }),
			);
		},
		signal,
		true,
	);
}

/**
 * Cache key for the grouped model list. Exported so a credential change —
 * which moves what these groups contain — can invalidate it.
 */
export const AVAILABLE_MODELS_KEY = ['available-models'];

export function useAvailableModels() {
	const { data, isPending, error } = useQuery({
		queryKey: AVAILABLE_MODELS_KEY,
		queryFn: fetchGroups,
	});

	return {
		groups: data ?? {},
		loading: isPending,
		error: error as Error | null,
	};
}
