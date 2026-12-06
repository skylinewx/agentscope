import { useState } from 'react';
import { toast } from 'sonner';

import { managementApi, type ManagedAgent } from '@/api/agent-management';
import { getAuthSignal } from '@/api/auth-state';
import { DeleteDialog } from '@/components/dialog/DeleteDialog';

interface Props {
	agents: ManagedAgent[];
	ownerLabel: (id: string) => string;
	onClose: () => void;
	onCloseAutoFocus: (event: Event) => void;
	onResult: (removed: ManagedAgent[], remaining: ManagedAgent[]) => Promise<void>;
}

export function DeleteAgentsDialog({
	agents,
	ownerLabel,
	onClose,
	onCloseAutoFocus,
	onResult,
}: Props) {
	const [processed, setProcessed] = useState(0);
	const single = agents.length === 1;

	async function confirm() {
		const signal = getAuthSignal();
		const removed = new Set<ManagedAgent>();
		let firstError = '';
		setProcessed(0);
		const byOwner = new Map<string, ManagedAgent[]>();
		for (const agent of agents) {
			const group = byOwner.get(agent.user_id);
			if (group) group.push(agent);
			else byOwner.set(agent.user_id, [agent]);
		}
		let completed = 0;
		try {
			for (const [owner, group] of byOwner) {
				for (let start = 0; start < group.length; start += 2048) {
					const batch = group.slice(start, start + 2048);
					const byId = new Map(batch.map((agent) => [agent.id, agent]));
					signal.throwIfAborted();
					await managementApi.deleteBatch(owner, [...byId.keys()], signal, (result) => {
						if (result.removed) removed.add(byId.get(result.id)!);
						else firstError ||= result.error || '清理失败，请重试。';
						setProcessed(++completed);
					});
				}
			}
		} catch (error) {
			signal.throwIfAborted();
			firstError = error instanceof Error ? error.message : String(error);
		}
		signal.throwIfAborted();
		const remaining = agents.filter((agent) => !removed.has(agent));
		await onResult([...removed], remaining);
		if (remaining.length) {
			setProcessed(0);
			throw new Error(
				`已移除 ${removed.size} 个，还有 ${remaining.length} 个待处理。${firstError}`,
			);
		}
		toast.success(single ? '智能体已删除' : `已移除 ${removed.size} 个智能体`);
	}

	return (
		<DeleteDialog
			open
			onOpenChange={(open) => {
				if (!open) onClose();
			}}
			onCloseAutoFocus={onCloseAutoFocus}
			title={
				single
					? `删除「${agents[0].data.name}」？`
					: `删除选中的 ${agents.length} 个智能体？`
			}
			description={
				<>
					{single && <>所属用户：{ownerLabel(agents[0].user_id)}。</>}
					此操作会删除智能体、会话、相关定时任务及其专属本地工作空间中的记忆和文件。
					共享工作空间和用户资源库中的 Skill、MCP、AI 资源会保留。
				</>
			}
			confirmLabel="确认删除"
			pendingLabel={`正在删除（${processed}/${agents.length}）`}
			onConfirm={confirm}
		>
			{!single && (
				<ul aria-label="待删除的智能体" className="space-y-1 text-sm">
					{agents.slice(0, 3).map((agent) => (
						<li key={JSON.stringify([agent.user_id, agent.id])} className="break-words">
							{agent.data.name} · {ownerLabel(agent.user_id)}
						</li>
					))}
					{agents.length > 3 && (
						<li className="text-muted-foreground">另有 {agents.length - 3} 个</li>
					)}
				</ul>
			)}
		</DeleteDialog>
	);
}
