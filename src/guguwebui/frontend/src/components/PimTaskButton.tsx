import { AlertCircle, AlertTriangle, ListChecks, Loader2 } from 'lucide-react';
import React, { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { isPimTaskActive, usePimTasks } from '../context/PimTaskContext';
import { pimActionLabel, pimStageLabel } from '../utils/pimTaskLabels';

const PimTaskButton: React.FC<{ className?: string }> = ({ className = '' }) => {
  const { t } = useTranslation();
  const { tasks, loading, recovery, unreadFailedCount, openTaskCenter, isAdmin } = usePimTasks();

  const summary = useMemo(() => {
    const activeTasks = tasks.filter((task) => isPimTaskActive(task));
    const recoveryCount = isAdmin && recovery?.items?.length ? recovery.items.length : 0;
    const latestActive = activeTasks[0];
    const progress = typeof latestActive?.progress === 'number' ? latestActive.progress : null;
    return {
      activeCount: activeTasks.length,
      recoveryCount,
      latestActive,
      progress,
    };
  }, [tasks, recovery, isAdmin]);

  const { activeCount, recoveryCount, latestActive, progress } = summary;
  const hasFailed = activeCount === 0 && recoveryCount === 0 && unreadFailedCount > 0;

  const tone = activeCount > 0
    ? 'bg-indigo-50 dark:bg-indigo-900/20 text-indigo-600 dark:text-indigo-300 border-indigo-200 dark:border-indigo-800/60 hover:bg-indigo-100 dark:hover:bg-indigo-900/30'
    : recoveryCount > 0
      ? 'bg-amber-50 dark:bg-amber-900/20 text-amber-700 dark:text-amber-300 border-amber-200 dark:border-amber-800/60 hover:bg-amber-100 dark:hover:bg-amber-900/30'
      : hasFailed
        ? 'bg-rose-50 dark:bg-rose-900/20 text-rose-600 dark:text-rose-300 border-rose-200 dark:border-rose-800/60 hover:bg-rose-100 dark:hover:bg-rose-900/30'
        : 'bg-slate-50 dark:bg-slate-800/60 text-slate-600 dark:text-slate-300 border-slate-200 dark:border-slate-700 hover:bg-slate-100 dark:hover:bg-slate-800';

  const pillTone = activeCount > 0
    ? 'bg-white/75 dark:bg-indigo-950/50 text-indigo-700 dark:text-indigo-200'
    : recoveryCount > 0
      ? 'bg-white/75 dark:bg-amber-950/50 text-amber-700 dark:text-amber-200'
      : hasFailed
        ? 'bg-white/75 dark:bg-rose-950/50 text-rose-600 dark:text-rose-200'
        : 'bg-slate-200/60 dark:bg-slate-700/60 text-slate-500 dark:text-slate-300';

  let statusText = t('pim_tasks.button.idle');
  if (activeCount > 0) {
    if (progress !== null && progress > 0) {
      statusText = activeCount > 1
        ? t('pim_tasks.button.running_many', { count: activeCount, progress })
        : t('pim_tasks.button.running_single', { progress });
    } else if (activeCount > 1) {
      statusText = t('pim_tasks.button.running_many_plain', { count: activeCount });
    } else {
      statusText = latestActive?.stage
        ? pimStageLabel(t, latestActive.stage, latestActive.stage_label)
        : t('pim_tasks.button.running_single_plain');
    }
  } else if (recoveryCount > 0) {
    statusText = t('pim_tasks.button.recovery', { count: recoveryCount });
  } else if (unreadFailedCount > 0) {
    statusText = t('pim_tasks.button.failed', { count: unreadFailedCount });
  }

  const tooltip = latestActive
    ? `${pimActionLabel(t, latestActive.action)} ${latestActive.plugin_id || ''} ${latestActive.stage_label || ''}`.trim()
    : t('pim_tasks.button.title');

  return (
    <button
      type="button"
      onClick={() => openTaskCenter()}
      title={tooltip}
      className={`inline-flex items-center gap-2 px-3 py-2 rounded-xl border transition-colors shadow-sm font-semibold text-sm whitespace-nowrap shrink-0 ${tone} ${className}`}
    >
      {activeCount > 0 || loading
        ? <Loader2 size={18} className={activeCount > 0 ? 'animate-spin' : ''} />
        : recoveryCount > 0
          ? <AlertTriangle size={18} />
          : hasFailed
            ? <AlertCircle size={18} />
            : <ListChecks size={18} />}
      <span>{t('pim_tasks.button.title')}</span>
      <span className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[11px] font-bold leading-none ${pillTone}`}>
        {statusText}
      </span>
      {activeCount > 0 && progress !== null && progress > 0 && (
        <span className="hidden sm:flex w-10 h-1.5 rounded-full bg-indigo-200/70 dark:bg-indigo-800/60 overflow-hidden">
          <span
            className="h-full bg-indigo-500 transition-all"
            style={{ width: `${Math.max(0, Math.min(100, progress))}%` }}
          />
        </span>
      )}
    </button>
  );
};

export default PimTaskButton;
