import { useQuery } from '@tanstack/react-query';

import { credentialApi, ttsModelApi } from '@/api';
import type { CredentialView, TTSModelCard } from '@/api';
import { loadCredentialModels } from '@/lib/credential-models';

export interface CredentialWithTTSModels {
	credential: CredentialView;
	models: TTSModelCard[];
}

export const AVAILABLE_TTS_MODELS_KEY = ['available-tts-models'];

export function useAvailableTTSModels() {
	const { data, isPending, error, refetch } = useQuery({
		queryKey: AVAILABLE_TTS_MODELS_KEY,
		queryFn: async ({ signal }) => {
			const { credentials } = await credentialApi.list(signal);
			return loadCredentialModels(
				credentials,
				async (type) => {
					const { models } = await ttsModelApi.list(type, { signal, silent: true });
					return models;
				},
				signal,
				false,
			);
		},
	});
	return { groups: data ?? {}, loading: isPending, error, refetch };
}
