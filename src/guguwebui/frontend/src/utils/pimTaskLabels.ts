import type { TFunction } from 'i18next';
import type { PimTaskInfo } from '../context/PimTaskContext';

const withDefault = (t: TFunction, key: string, fallback: string): string => {
  const value = t(key, { defaultValue: fallback });
  return value || fallback;
};

export const pimActionLabel = (t: TFunction, action?: string | null): string => {
  if (!action) return withDefault(t, 'pim_tasks.unknown', '—');
  return withDefault(t, `pim_tasks.actions.${action}`, action);
};

export const pimStageLabel = (t: TFunction, stage?: string | null, fallback?: string): string => {
  if (!stage) return fallback || withDefault(t, 'pim_tasks.unknown', '—');
  return withDefault(t, `pim_tasks.stages.${stage}`, fallback || stage);
};

export const pimTaskStatusLabel = (t: TFunction, task: PimTaskInfo): string => {
  if (task.stage) return pimStageLabel(t, task.stage, task.stage_label);
  return task.status || withDefault(t, 'pim_tasks.unknown', '—');
};

export const pimItemActionLabel = (t: TFunction, action?: string | null): string => {
  if (!action) return withDefault(t, 'pim_tasks.unknown', '—');
  return withDefault(t, `pim_tasks.item_actions.${action}`, action);
};

export const pimItemStatusLabel = (t: TFunction, status?: string | null): string => {
  if (!status) return withDefault(t, 'pim_tasks.unknown', '—');
  return withDefault(t, `pim_tasks.item_statuses.${status}`, status);
};

export const pimEventLabel = (t: TFunction, code?: string | null, fallback?: string): string => {
  if (!code) return fallback || withDefault(t, 'pim_tasks.unknown', '—');
  return withDefault(t, `pim_tasks.events.${code}`, fallback || code);
};

export const pimRecoveryClassificationLabel = (t: TFunction, classification?: string | null): string => {
  if (!classification) return withDefault(t, 'pim_tasks.unknown', '—');
  return withDefault(t, `pim_tasks.recovery.classifications.${classification}`, classification);
};

export const pimRecoveryActionLabel = (t: TFunction, action?: string | null): string => {
  if (!action) return withDefault(t, 'pim_tasks.unknown', '—');
  return withDefault(t, `pim_tasks.recovery.actions.${action}`, action);
};

export const pimRecoveryInstructionLabel = (t: TFunction, code?: string | null): string => {
  if (!code) return '';
  return withDefault(t, `pim_tasks.recovery.instructions.${code}`, code);
};

export const pimRecoveryStateLabel = (t: TFunction, state?: string | null): string => {
  if (!state) return withDefault(t, 'pim_tasks.unknown', '—');
  return withDefault(t, `pim_tasks.recovery.states.${state}`, state);
};

export const pimStageTone = (stage?: string | null): string => {
  switch (stage) {
    case 'succeeded':
      return 'bg-emerald-50 text-emerald-600 border-emerald-200 dark:bg-emerald-900/20 dark:text-emerald-400 dark:border-emerald-900/40';
    case 'failed':
    case 'blocked':
    case 'rolled_back':
      return 'bg-rose-50 text-rose-600 border-rose-200 dark:bg-rose-900/20 dark:text-rose-400 dark:border-rose-900/40';
    case 'cancelled':
      return 'bg-slate-100 text-slate-500 border-slate-200 dark:bg-slate-800 dark:text-slate-400 dark:border-slate-700';
    case 'recovery_required':
      return 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-900/20 dark:text-amber-400 dark:border-amber-900/40';
    case 'rolling_back':
      return 'bg-orange-50 text-orange-600 border-orange-200 dark:bg-orange-900/20 dark:text-orange-400 dark:border-orange-900/40';
    default:
      return 'bg-blue-50 text-blue-600 border-blue-200 dark:bg-blue-900/20 dark:text-blue-400 dark:border-blue-900/40';
  }
};

export const pimItemStatusTone = (status?: string | null): string => {
  switch (status) {
    case 'succeeded':
      return 'text-emerald-600 dark:text-emerald-400';
    case 'failed':
      return 'text-rose-600 dark:text-rose-400';
    case 'running':
      return 'text-blue-600 dark:text-blue-400';
    case 'rolled_back':
      return 'text-orange-600 dark:text-orange-400';
    default:
      return 'text-slate-500 dark:text-slate-400';
  }
};
