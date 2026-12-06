import { Check, ChevronDown, Search } from 'lucide-react';
import { useEffect, useId, useMemo, useState } from 'react';

import type { AgentView } from '@/api';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { InputGroup, InputGroupAddon, InputGroupInput } from '@/components/ui/input-group';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { useTranslation } from '@/i18n/useI18n.ts';
import { cn } from '@/lib/utils';

interface Props extends Omit<React.ComponentPropsWithoutRef<typeof Button>, 'onChange' | 'value'> {
	agents: AgentView[];
	value?: string | null;
	onChange?: (agentId: string) => void;
	placeholder?: string;
}

function AgentSearch({
	agents,
	value,
	onChoose,
}: Pick<Props, 'agents' | 'value'> & { onChoose: (id: string) => void }) {
	const { t } = useTranslation();
	const listId = useId();
	const [search, setSearch] = useState('');
	const [highlightedId, setHighlightedId] = useState(value);
	const query = search.trim().toLowerCase();
	const { groups, matches } = useMemo(() => {
		const yours: AgentView[] = [];
		const shared: AgentView[] = [];
		for (const agent of agents) {
			if (query && !agent.data.name.toLowerCase().includes(query)) continue;
			if (agent.editable) yours.push(agent);
			else shared.push(agent);
		}
		return { groups: [yours, shared], matches: yours.concat(shared) };
	}, [agents, query]);
	const hasShared = useMemo(() => agents.some((agent) => !agent.editable), [agents]);
	const index = Math.max(
		0,
		matches.findIndex((agent) => agent.id === highlightedId),
	);
	const active = matches[index];
	const activeOptionId = active ? `${listId}-${index}` : undefined;

	useEffect(() => {
		if (activeOptionId) {
			document.getElementById(activeOptionId)?.scrollIntoView({ block: 'nearest' });
		}
	}, [activeOptionId, query]);

	return (
		<>
			<InputGroup className="shrink-0">
				<InputGroupAddon>
					<Search aria-hidden="true" />
				</InputGroupAddon>
				<InputGroupInput
					type="search"
					role="combobox"
					autoComplete="off"
					aria-label={t('chat.agent.searchPlaceholder')}
					placeholder={t('chat.agent.searchPlaceholder')}
					aria-autocomplete="list"
					aria-expanded="true"
					aria-controls={listId}
					aria-activedescendant={activeOptionId}
					value={search}
					onChange={(event) => {
						setSearch(event.target.value);
						setHighlightedId(null);
					}}
					onKeyDown={(event) => {
						if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229)
							return;
						if (event.key === 'Enter') {
							event.preventDefault();
							if (active) onChoose(active.id);
						} else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
							event.preventDefault();
							if (!active) return;
							const step = event.key === 'ArrowDown' ? 1 : -1;
							const next = (index + step + matches.length) % matches.length;
							setHighlightedId(matches[next].id);
						}
					}}
				/>
			</InputGroup>
			<div
				id={listId}
				role="listbox"
				aria-label={t('chat.agent.selectPlaceholder')}
				className="min-h-0 max-h-64 overflow-y-auto overscroll-contain"
			>
				{groups.map((group, groupIndex) => {
					if (!group.length) return null;
					const shared = groupIndex === 1;
					const label = t(shared ? 'chat.agent.groupShared' : 'chat.agent.groupYours');
					return (
						<div
							key={label}
							role={hasShared ? 'group' : 'presentation'}
							aria-label={hasShared ? label : undefined}
						>
							{hasShared && (
								<div
									aria-hidden="true"
									className="px-2 py-1 text-xs font-medium text-muted-foreground"
								>
									{label}
								</div>
							)}
							{group.map((agent, position) => {
								const optionIndex = shared ? groups[0].length + position : position;
								const selected = agent.id === value;
								return (
									<Button
										key={agent.id}
										id={`${listId}-${optionIndex}`}
										type="button"
										variant="ghost"
										size="sm"
										role="option"
										aria-selected={selected}
										tabIndex={-1}
										className={cn(
											'relative h-auto min-h-8 w-full justify-start py-1 pl-7 text-left font-normal whitespace-normal',
											optionIndex === index &&
												'bg-accent text-accent-foreground',
										)}
										onMouseDown={(event) => event.preventDefault()}
										onClick={() => onChoose(agent.id)}
									>
										{selected && (
											<Check
												aria-hidden="true"
												className="absolute left-2 size-3.5"
											/>
										)}
										<span className="min-w-0 flex-1 wrap-anywhere">
											{agent.data.name}
										</span>
										{shared && (
											<Badge
												variant="secondary"
												className="px-1 py-0 text-[10px]"
												title={t('common.readOnlyTooltip')}
											>
												{t('common.readOnly')}
											</Badge>
										)}
									</Button>
								);
							})}
						</div>
					);
				})}
			</div>
			{!matches.length && (
				<p role="status" className="px-2 py-3 text-center text-sm text-muted-foreground">
					{t('chat.agent.noSearchResults')}
				</p>
			)}
		</>
	);
}

export function AgentSelect({ agents, value, onChange, placeholder, className, ...props }: Props) {
	const { t } = useTranslation();
	const [open, setOpen] = useState(false);
	const selected = agents.find((agent) => agent.id === value);
	const label = selected?.data.name ?? placeholder ?? t('chat.agent.selectPlaceholder');

	return (
		<Popover open={open} onOpenChange={setOpen}>
			<PopoverTrigger asChild>
				<Button
					type="button"
					variant="outline"
					size="sm"
					className={cn('justify-between gap-1 font-normal', className)}
					{...props}
					onKeyDown={(event) => {
						props.onKeyDown?.(event);
						if (!event.defaultPrevented && event.key === 'ArrowDown') {
							event.preventDefault();
							setOpen(true);
						}
					}}
				>
					<span className="truncate">{label}</span>
					<ChevronDown className="size-3.5 text-muted-foreground" />
				</Button>
			</PopoverTrigger>
			<PopoverContent
				align="start"
				collisionPadding={8}
				aria-label={t('chat.agent.selectPlaceholder')}
				className="max-h-(--radix-popover-content-available-height) w-[max(20rem,var(--radix-popover-trigger-width))] max-w-(--radix-popover-content-available-width) gap-1 p-1.5"
				onEscapeKeyDown={(event) => {
					if (event.isComposing || event.keyCode === 229) event.preventDefault();
				}}
			>
				{agents.length ? (
					<AgentSearch
						agents={agents}
						value={value}
						onChoose={(id) => {
							setOpen(false);
							onChange?.(id);
						}}
					/>
				) : (
					<div className="px-2 py-3 text-center text-sm text-muted-foreground">
						<p className="font-medium">{t('chat.agent.emptyTitle')}</p>
						<p className="mt-1 text-xs">{t('chat.agent.emptyDescription')}</p>
					</div>
				)}
			</PopoverContent>
		</Popover>
	);
}
