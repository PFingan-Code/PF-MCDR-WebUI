import { AnimatePresence, motion } from 'framer-motion';
import {
  AlertCircle,
  AlertTriangle,
  ArrowLeft,
  Ban,
  CheckCircle2,
  CheckCheck,
  ChevronRight,
  Clock,
  Copy,
  Download,
  FileText,
  History,
  Loader2,
  RefreshCw,
  ShieldAlert,
  Trash2,
  Wrench,
  X,
} from 'lucide-react';
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { ConfirmModal } from './ConfirmModal';
import {
  isPimTaskActive,
  usePimTasks,
  type PimRecoveryAction,
  type PimRecoveryItem,
  type PimTaskEvent,
  type PimTaskInfo,
  type PimTaskItem,
} from '../context/PimTaskContext';
import api, { getApiErrorMessage, isCancel, unwrapData } from '../utils/api';
import { formatEpoch } from '../utils/format';
import { buildPimTaskLogs, formatPimLogClock, formatPimTaskLogsForExport } from '../utils/pimTaskLogs';
import {
  pimActionLabel,
  pimEventLabel,
  pimItemActionLabel,
  pimItemStatusLabel,
  pimItemStatusTone,
  pimRecoveryActionLabel,
  pimRecoveryClassificationLabel,
  pimRecoveryInstructionLabel,
  pimRecoveryStateLabel,
  pimStageLabel,
  pimStageTone,
  pimTaskStatusLabel,
} from '../utils/pimTaskLabels';

const formatTime = (sec?: number | null): string => {
  if (typeof sec !== 'number' || !Number.isFinite(sec) || sec <= 0) return '—';
  try {
    return new Date(sec * 1000).toLocaleTimeString();
  } catch {
    return '—';
  }
};

const mergeMessages = (previous?: string[], incoming?: string[]): string[] => {
  const result: string[] = [];
  const seen = new Set<string>();
  for (const line of [...(previous || []), ...(incoming || [])]) {
    if (typeof line !== 'string' || seen.has(line)) continue;
    seen.add(line);
    result.push(line);
  }
  return result;
};

const StageBadge: React.FC<{ t: TFunction; stage?: string | null; fallback?: string }> = ({ t, stage, fallback }) => (
  <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-bold border ${pimStageTone(stage)}`}>
    {pimStageLabel(t, stage, fallback)}
  </span>
);

const ProgressBar: React.FC<{ progress: number; active: boolean }> = ({ progress, active }) => (
  <div className="h-2 w-full rounded-full bg-slate-100 dark:bg-slate-800 overflow-hidden">
    <div
      className={`h-full rounded-full transition-all ${active ? 'bg-blue-500' : progress >= 100 ? 'bg-emerald-500' : 'bg-slate-400'}`}
      style={{ width: `${Math.max(0, Math.min(100, progress))}%` }}
    />
  </div>
);

const TaskItemRow: React.FC<{ t: TFunction; item: PimTaskItem }> = ({ t, item }) => (
  <div className="flex items-start gap-3 p-3 rounded-xl bg-slate-50 dark:bg-slate-800/60 border border-slate-100 dark:border-slate-800">
    <div className={`mt-0.5 ${pimItemStatusTone(item.status)}`}>
      {item.status === 'succeeded'
        ? <CheckCircle2 size={16} />
        : item.status === 'failed'
          ? <AlertCircle size={16} />
          : item.status === 'running'
            ? <Loader2 size={16} className="animate-spin" />
            : <Clock size={16} />}
    </div>
    <div className="min-w-0 flex-1 space-y-1">
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <span className="font-semibold text-slate-800 dark:text-slate-100">
          {pimItemActionLabel(t, item.action)}
        </span>
        <span className="font-mono text-slate-500 dark:text-slate-400">{item.plugin_id || '—'}</span>
        {(item.from_version || item.to_version) && (
          <span className="text-slate-500 dark:text-slate-400">
            {item.from_version ? `v${item.from_version}` : '—'} → {item.to_version ? `v${item.to_version}` : '—'}
          </span>
        )}
        <span className={`font-semibold ${pimItemStatusTone(item.status)}`}>
          {pimItemStatusLabel(t, item.status)}
        </span>
        {item.repo_id && (
          <span className="px-1.5 py-0.5 rounded bg-slate-200/70 dark:bg-slate-700 text-[10px] text-slate-600 dark:text-slate-300">
            {item.repo_id}
          </span>
        )}
      </div>
      {item.error && (
        <p className="text-xs text-rose-600 dark:text-rose-400 break-words">
          {item.error.message || item.error.code}
          <span className="ml-1 opacity-70">({item.error.code})</span>
        </p>
      )}
    </div>
  </div>
);

const RecoveryCard: React.FC<{
  t: TFunction;
  item: PimRecoveryItem;
  isAdmin: boolean;
  busyKey: string | null;
  onAction: (item: PimRecoveryItem, action: PimRecoveryAction) => void;
}> = ({ t, item, isAdmin, busyKey, onAction }) => {
  const actions = item.actions || [];
  return (
    <div className="p-4 rounded-2xl bg-amber-50/70 dark:bg-amber-900/10 border border-amber-200 dark:border-amber-900/40 space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <ShieldAlert size={16} className="text-amber-600 dark:text-amber-400" />
        <span className="text-sm font-bold text-amber-900 dark:text-amber-200">
          {pimRecoveryClassificationLabel(t, item.classification)}
        </span>
        {item.plugin_id && (
          <span className="font-mono text-xs text-amber-800 dark:text-amber-300">{item.plugin_id}</span>
        )}
        {item.action && (
          <span className="text-xs text-amber-800 dark:text-amber-300">{pimActionLabel(t, item.action)}</span>
        )}
        <span className="text-[11px] text-amber-700/80 dark:text-amber-400/80">
          {pimStageLabel(t, item.stage, item.stage || undefined)}
        </span>
      </div>
      {item.error && (
        <p className="text-xs text-rose-700 dark:text-rose-300 break-words">
          {item.error.message || item.error.code}
          <span className="ml-1 opacity-70">({item.error.code})</span>
        </p>
      )}
      {item.recovery && item.recovery.state && item.recovery.state !== 'none' && (
        <p className="text-xs text-amber-800 dark:text-amber-300">
          {t('pim_tasks.recovery.state_line', {
            state: pimRecoveryStateLabel(t, item.recovery.state),
          })}
          {item.recovery.message ? ` · ${item.recovery.message}` : ''}
          {item.recovery.code ? ` (${item.recovery.code})` : ''}
        </p>
      )}
      {item.instructions && item.instructions.length > 0 && (
        <div className="space-y-1">
          <p className="text-[11px] font-bold uppercase tracking-wide text-amber-700 dark:text-amber-400">
            {t('pim_tasks.recovery.instructions_title')}
          </p>
          <ul className="list-disc pl-4 space-y-0.5 text-xs text-amber-900 dark:text-amber-200">
            {item.instructions.map((code) => (
              <li key={code}>{pimRecoveryInstructionLabel(t, code)}</li>
            ))}
          </ul>
        </div>
      )}
      {item.uncertain_items && item.uncertain_items.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {item.uncertain_items.map((entry, index) => (
            <span key={`${entry.plugin_id || 'unknown'}-${index}`} className="px-2 py-0.5 rounded-lg bg-amber-100 dark:bg-amber-900/30 text-[11px] text-amber-800 dark:text-amber-300">
              {entry.plugin_id || t('pim_tasks.unknown')} · {t(`pim_tasks.recovery.uncertain_reasons.${entry.reason || 'file_state'}`, { defaultValue: entry.reason || '' })}
            </span>
          ))}
        </div>
      )}
      {item.entries && item.entries.length > 0 && (
        <div className="space-y-1">
          <p className="text-[11px] font-bold uppercase tracking-wide text-amber-700 dark:text-amber-400">
            {t('pim_tasks.recovery.entries_title')}
          </p>
          <div className="space-y-1">
            {item.entries.map((entry, index) => (
              <div key={`${entry.index ?? index}-${entry.plugin_id || ''}`} className="flex flex-wrap items-center gap-1.5 text-[11px] text-amber-900 dark:text-amber-200">
                <span className="font-mono">{entry.plugin_id || '—'}</span>
                <span>{pimItemActionLabel(t, entry.action)}</span>
                <span className="opacity-75">{entry.status}</span>
                <span className="opacity-75">{entry.file_state}</span>
                {entry.backup && (
                  <span className="opacity-75">
                    {t('pim_tasks.recovery.backup_state', {
                      present: entry.backup.present ? t('pim_tasks.recovery.yes') : t('pim_tasks.recovery.no'),
                      matches: entry.backup.matches ? t('pim_tasks.recovery.yes') : t('pim_tasks.recovery.no'),
                    })}
                  </span>
                )}
              </div>
            ))}
          </div>
        </div>
      )}
      <div className="flex flex-wrap items-center gap-2 text-[11px] text-amber-800 dark:text-amber-300">
        {item.backup_summary && (
          <span>
            {t('pim_tasks.recovery.backup_summary', {
              matched: item.backup_summary.matched ?? 0,
              count: item.backup_summary.count ?? 0,
              missing: item.backup_summary.missing ?? 0,
            })}
          </span>
        )}
        {item.quarantine_summary && (
          <span>
            {t('pim_tasks.recovery.quarantine_summary', {
              matched: item.quarantine_summary.matched ?? 0,
              count: item.quarantine_summary.count ?? 0,
              missing: item.quarantine_summary.missing ?? 0,
            })}
          </span>
        )}
        {item.staging_present && <span>{t('pim_tasks.recovery.staging_present')}</span>}
      </div>
      {isAdmin ? (
        <div className="flex flex-wrap gap-2 pt-1">
          {actions.map((action) => {
            const busy = busyKey === `${item.recovery_id}:${action}`;
            const danger = action !== 'cancel_unchanged';
            return (
              <button
                key={action}
                type="button"
                disabled={!!busyKey}
                onClick={() => onAction(item, action as PimRecoveryAction)}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-colors disabled:opacity-50 ${danger
                  ? 'bg-amber-600 hover:bg-amber-700 text-white'
                  : 'bg-white dark:bg-slate-800 border border-amber-300 dark:border-amber-800 text-amber-800 dark:text-amber-300 hover:bg-amber-100 dark:hover:bg-amber-900/30'
                  }`}
              >
                {busy ? <Loader2 size={13} className="animate-spin" /> : action === 'cancel_unchanged' ? <Ban size={13} /> : <Wrench size={13} />}
                {pimRecoveryActionLabel(t, action)}
              </button>
            );
          })}
        </div>
      ) : (
        <p className="text-[11px] text-amber-700/80 dark:text-amber-400/80">
          {t('pim_tasks.recovery.admin_only')}
        </p>
      )}
    </div>
  );
};

const PimTaskDrawer: React.FC = () => {
  const { t } = useTranslation();
  const {
    drawerOpen,
    closeTaskCenter,
    selectedTaskId,
    selectTask,
    tasks,
    total,
    loading,
    loadError,
    refreshTasks,
    recovery,
    recoveryLoading,
    recoveryError,
    refreshRecovery,
    isAdmin,
    unreadFailedCount,
    isTaskUnread,
    markTaskRead,
    markAllTasksRead,
    cancelTask,
    clearTaskHistory,
    resolveRecovery,
  } = usePimTasks();

  const [filter, setFilter] = useState<'all' | 'active' | 'failed' | 'recovery'>('all');
  const [detail, setDetail] = useState<PimTaskInfo | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [detailVersion, setDetailVersion] = useState(0);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionBusy, setActionBusy] = useState<string | null>(null);
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [confirmClear, setConfirmClear] = useState(false);
  const [clearNotice, setClearNotice] = useState<string | null>(null);
  const [copiedLogs, setCopiedLogs] = useState(false);
  const [pendingRecovery, setPendingRecovery] = useState<{
    item: PimRecoveryItem;
    action: PimRecoveryAction;
  } | null>(null);

  useEffect(() => {
    if (!drawerOpen) return undefined;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') closeTaskCenter();
    };
    document.addEventListener('keydown', handleKeyDown);
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.removeEventListener('keydown', handleKeyDown);
      document.body.style.overflow = previousOverflow;
    };
  }, [drawerOpen, closeTaskCenter]);

  useEffect(() => {
    if (!drawerOpen || !selectedTaskId) {
      setDetail(null);
      setDetailError(null);
      setDetailLoading(false);
      setActionError(null);
      return undefined;
    }
    let cancelled = false;
    const controller = new AbortController();
    setDetail(null);
    setDetailError(null);
    setDetailLoading(true);
    setActionError(null);

    const load = async () => {
      try {
        const resp = await api.get(`/pim/tasks/${encodeURIComponent(selectedTaskId)}`, {
          signal: controller.signal,
        });
        const info = unwrapData<{ task_info?: PimTaskInfo } | null>(resp, null)?.task_info;
        if (cancelled || !info) return;
        const events = [...(info.events || [])].sort((a, b) => a.seq - b.seq);
        setDetail({ ...info, events });
        setDetailLoading(false);
        if (!isPimTaskActive(info)) {
          markTaskRead(info);
          return;
        }
        let seq = events.reduce((max, event) => Math.max(max, event.seq || 0), 0);
        while (!cancelled && !controller.signal.aborted) {
          try {
            const evResp = await api.get(
              `/pim/tasks/${encodeURIComponent(selectedTaskId)}/events`,
              {
                params: { after_seq: seq, limit: 200, wait: 10 },
                signal: controller.signal,
                timeout: 25000,
              },
            );
            const data = unwrapData<{
              task_info?: PimTaskInfo;
              events?: PimTaskEvent[];
              state?: string;
            } | null>(evResp, null);
            if (!data || !data.task_info || cancelled) break;
            const newEvents = data.events || [];
            seq = Math.max(
              seq,
              data.task_info.event_seq || 0,
              ...newEvents.map((event) => event.seq || 0),
            );
            setDetail((prev) => {
              const merged = new Map<number, PimTaskEvent>();
              for (const event of prev?.events || []) merged.set(event.seq, event);
              for (const event of newEvents) merged.set(event.seq, event);
              return {
                ...data.task_info!,
                all_messages: mergeMessages(prev?.all_messages, data.task_info!.all_messages),
                error_messages: mergeMessages(prev?.error_messages, data.task_info!.error_messages),
                events: Array.from(merged.values()).sort((a, b) => a.seq - b.seq),
              };
            });
            if (data.state === 'terminal' || !isPimTaskActive(data.task_info)) {
              markTaskRead(data.task_info);
              void refreshTasks(true);
              if (isAdmin) void refreshRecovery(true);
              break;
            }
          } catch (error) {
            if (cancelled || controller.signal.aborted || isCancel(error)) break;
            const status = (error as { response?: { status?: number } })?.response?.status;
            if (status === 401 || status === 403 || status === 404) break;
            await new Promise((resolve) => setTimeout(resolve, 1000));
          }
        }
      } catch (error) {
        if (cancelled || controller.signal.aborted || isCancel(error)) return;
        setDetailLoading(false);
        setDetailError(getApiErrorMessage(error, t('pim_tasks.errors.load_detail_failed')));
      }
    };
    void load();
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [drawerOpen, selectedTaskId, detailVersion, refreshTasks, refreshRecovery, isAdmin, t, markTaskRead]);

  const recoveryItems = useMemo(() => recovery?.items || [], [recovery]);
  const selectedRecoveryItems = useMemo(() => {
    if (!selectedTaskId) return [];
    return recoveryItems.filter((item) => (
      item.task_id === selectedTaskId || item.recovery_id === selectedTaskId
    ));
  }, [recoveryItems, selectedTaskId]);

  const taskLogs = useMemo(() => (detail ? buildPimTaskLogs(t, detail) : []), [detail, t]);

  const filteredTasks = useMemo(() => {
    switch (filter) {
      case 'active':
        return tasks.filter((task) => isPimTaskActive(task));
      case 'failed':
        return tasks.filter((task) => (
          !isPimTaskActive(task) && task.status === 'failed' && task.stage !== 'recovery_required'
        ));
      case 'recovery':
        return tasks.filter((task) => task.stage === 'recovery_required' || task.recovery?.state === 'failed');
      default:
        return tasks;
    }
  }, [tasks, filter]);

  const handleRefresh = useCallback(() => {
    void refreshTasks();
    if (isAdmin) void refreshRecovery();
    if (selectedTaskId) setDetailVersion((value) => value + 1);
  }, [refreshTasks, refreshRecovery, isAdmin, selectedTaskId]);

  const handleCancelTask = useCallback(async () => {
    if (!detail) return;
    setConfirmCancel(false);
    setActionBusy('cancel');
    setActionError(null);
    try {
      const info = await cancelTask(detail.id);
      if (info) {
        setDetail((prev) => ({
          ...(prev || info),
          ...info,
          all_messages: mergeMessages(prev?.all_messages, info.all_messages),
          error_messages: mergeMessages(prev?.error_messages, info.error_messages),
          events: prev?.events || info.events || [],
        }));
      }
      setDetailVersion((value) => value + 1);
    } catch (error) {
      setActionError(getApiErrorMessage(error, t('pim_tasks.errors.cancel_failed')));
    } finally {
      setActionBusy(null);
    }
  }, [detail, cancelTask, t]);

  const handleRecoveryAction = useCallback(async () => {
    if (!pendingRecovery) return;
    const { item, action } = pendingRecovery;
    setPendingRecovery(null);
    const busyKey = `${item.recovery_id}:${action}`;
    setActionBusy(busyKey);
    setActionError(null);
    try {
      await resolveRecovery(item.recovery_id, action, item.confirmation || '');
      if (selectedTaskId === item.task_id || selectedTaskId === item.recovery_id) {
        setDetailVersion((value) => value + 1);
      }
    } catch (error) {
      setActionError(getApiErrorMessage(error, t('pim_tasks.errors.recovery_failed')));
    } finally {
      setActionBusy(null);
    }
  }, [pendingRecovery, resolveRecovery, selectedTaskId, t]);

  const copyText = useCallback((text: string) => {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      void navigator.clipboard.writeText(text).catch(() => undefined);
    }
  }, []);

  const handleClearHistory = useCallback(async () => {
    setConfirmClear(false);
    setActionBusy('clear');
    setActionError(null);
    try {
      const result = await clearTaskHistory();
      setClearNotice(t('pim_tasks.clear.success', { count: result?.cleared ?? 0 }));
      window.setTimeout(() => setClearNotice(null), 4000);
    } catch (error) {
      setActionError(getApiErrorMessage(error, t('pim_tasks.errors.clear_failed')));
    } finally {
      setActionBusy(null);
    }
  }, [clearTaskHistory, t]);

  const handleCopyLogs = useCallback(() => {
    if (taskLogs.length === 0) return;
    const text = formatPimTaskLogsForExport(taskLogs);
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      void navigator.clipboard.writeText(text).then(() => {
        setCopiedLogs(true);
        window.setTimeout(() => setCopiedLogs(false), 2000);
      }).catch(() => undefined);
    }
  }, [taskLogs]);

  const handleDownloadLogs = useCallback(() => {
    if (!detail || taskLogs.length === 0) return;
    const text = formatPimTaskLogsForExport(taskLogs);
    const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = `pim-task-${detail.id}.log`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
  }, [detail, taskLogs]);

  if (!drawerOpen) return null;

  return createPortal(
    <AnimatePresence>
      {drawerOpen && (
        <div className="fixed inset-0 z-[65]">
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            onClick={closeTaskCenter}
            className="absolute inset-0 bg-black/50 backdrop-blur-[1px]"
          />
          <motion.aside
            initial={{ x: '100%' }}
            animate={{ x: 0 }}
            exit={{ x: '100%' }}
            transition={{ type: 'tween', duration: 0.22 }}
            className="absolute right-0 top-0 bottom-0 w-full max-w-2xl bg-white dark:bg-slate-900 border-l border-slate-200 dark:border-slate-800 shadow-2xl flex flex-col"
          >
            <div className="flex items-center justify-between gap-3 px-5 py-4 border-b border-slate-200 dark:border-slate-800 shrink-0">
              <div className="flex items-center gap-2 min-w-0">
                {selectedTaskId ? (
                  <button
                    type="button"
                    onClick={() => selectTask(null)}
                    className="p-1.5 rounded-lg text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
                    title={t('pim_tasks.detail.back')}
                  >
                    <ArrowLeft size={18} />
                  </button>
                ) : (
                  <History size={20} className="text-indigo-500 shrink-0" />
                )}
                <div className="min-w-0">
                  <h2 className="text-lg font-bold text-slate-900 dark:text-white truncate">
                    {selectedTaskId ? t('pim_tasks.detail.title') : t('pim_tasks.drawer.title')}
                  </h2>
                  <p className="text-xs text-slate-500 dark:text-slate-400 truncate">
                    {selectedTaskId
                      ? selectedTaskId
                      : t('pim_tasks.drawer.subtitle', { count: total })}
                  </p>
                </div>
              </div>
              <div className="flex items-center gap-1 shrink-0">
                {unreadFailedCount > 0 && (
                  <button
                    type="button"
                    onClick={markAllTasksRead}
                    className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg text-xs font-semibold text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
                    title={t('pim_tasks.drawer.mark_all_read')}
                  >
                    <CheckCheck size={16} />
                    <span className="hidden sm:inline">{t('pim_tasks.drawer.mark_all_read')}</span>
                  </button>
                )}
                <button
                  type="button"
                  onClick={handleRefresh}
                  disabled={loading}
                  className="p-2 rounded-lg text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors disabled:opacity-50"
                  title={t('common.refresh')}
                >
                  <RefreshCw size={17} className={loading ? 'animate-spin' : ''} />
                </button>
                <button
                  type="button"
                  onClick={closeTaskCenter}
                  className="p-2 rounded-lg text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
                  title={t('common.close')}
                >
                  <X size={19} />
                </button>
              </div>
            </div>

            <div className="flex-1 overflow-y-auto custom-scrollbar p-5 space-y-4">
              {actionError && (
                <div className="flex items-start gap-2 p-3 rounded-xl bg-rose-50 dark:bg-rose-900/20 border border-rose-200 dark:border-rose-900/40 text-xs text-rose-700 dark:text-rose-300">
                  <AlertCircle size={16} className="shrink-0 mt-0.5" />
                  <span className="break-words">{actionError}</span>
                </div>
              )}
              {clearNotice && (
                <div className="flex items-start gap-2 p-3 rounded-xl bg-emerald-50 dark:bg-emerald-900/20 border border-emerald-200 dark:border-emerald-900/40 text-xs text-emerald-700 dark:text-emerald-300">
                  <CheckCircle2 size={16} className="shrink-0 mt-0.5" />
                  <span className="break-words">{clearNotice}</span>
                </div>
              )}

              {!selectedTaskId ? (
                <>
                  {isAdmin && (recoveryLoading || recoveryError || recoveryItems.length > 0) && (
                    <section className="space-y-2">
                      <div className="flex items-center gap-2">
                        <ShieldAlert size={16} className="text-amber-600 dark:text-amber-400" />
                        <h3 className="text-sm font-bold text-slate-800 dark:text-slate-100">
                          {t('pim_tasks.recovery.title')}
                        </h3>
                        {recoveryItems.length > 0 && (
                          <span className="px-1.5 py-0.5 rounded-full bg-amber-100 dark:bg-amber-900/30 text-amber-700 dark:text-amber-300 text-[11px] font-bold">
                            {recoveryItems.length}
                          </span>
                        )}
                        {recoveryLoading && <Loader2 size={14} className="animate-spin text-slate-400" />}
                      </div>
                      {recoveryError && (
                        <p className="text-xs text-rose-600 dark:text-rose-400">{recoveryError}</p>
                      )}
                      {recovery?.hidden ? (
                        <p className="text-xs text-slate-500 dark:text-slate-400">
                          {t('pim_tasks.recovery.hidden', { count: recovery.hidden })}
                        </p>
                      ) : null}
                      {recoveryItems.map((item) => (
                        <RecoveryCard
                          key={item.recovery_id}
                          t={t}
                          item={item}
                          isAdmin={isAdmin}
                          busyKey={actionBusy}
                          onAction={(target, action) => setPendingRecovery({ item: target, action })}
                        />
                      ))}
                    </section>
                  )}

                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-1 p-1 bg-slate-100 dark:bg-slate-800 rounded-xl max-w-full overflow-x-auto">
                      {(['all', 'active', 'failed', 'recovery'] as const).map((key) => (
                        <button
                          key={key}
                          type="button"
                          onClick={() => setFilter(key)}
                          className={`px-3 py-1 rounded-lg text-xs font-semibold transition-colors ${filter === key
                            ? 'bg-white dark:bg-slate-700 text-indigo-600 dark:text-indigo-300 shadow-sm'
                            : 'text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200'
                            }`}
                        >
                          {t(`pim_tasks.filters.${key}`)}
                        </button>
                      ))}
                    </div>
                    {isAdmin && (
                      <button
                        type="button"
                        onClick={() => setConfirmClear(true)}
                        disabled={actionBusy === 'clear' || tasks.length === 0}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-rose-200 dark:border-rose-900/40 bg-white dark:bg-slate-900 text-xs font-semibold text-rose-600 dark:text-rose-300 hover:bg-rose-50 dark:hover:bg-rose-900/20 disabled:opacity-50"
                        title={t('pim_tasks.clear.button')}
                      >
                        {actionBusy === 'clear' ? <Loader2 size={14} className="animate-spin" /> : <Trash2 size={14} />}
                        {t('pim_tasks.clear.button')}
                      </button>
                    )}
                  </div>

                  {loadError && (
                    <div className="flex items-center gap-2 p-3 rounded-xl bg-rose-50 dark:bg-rose-900/20 border border-rose-200 dark:border-rose-900/40 text-xs text-rose-700 dark:text-rose-300">
                      <AlertCircle size={15} />
                      {loadError}
                    </div>
                  )}

                  {loading && tasks.length === 0 ? (
                    <div className="flex items-center justify-center gap-2 py-12 text-sm text-slate-500">
                      <Loader2 size={18} className="animate-spin" />
                      {t('common.loading')}
                    </div>
                  ) : filteredTasks.length === 0 ? (
                    <div className="flex flex-col items-center justify-center py-14 text-slate-400">
                      <History size={36} className="mb-2 opacity-50" />
                      <p className="text-sm">{t('pim_tasks.list.empty')}</p>
                    </div>
                  ) : (
                    <div className="space-y-2">
                      {filteredTasks.map((task) => {
                        const active = isPimTaskActive(task);
                        const unread = isTaskUnread(task);
                        const progress = typeof task.progress === 'number' ? task.progress : 0;
                        return (
                          <button
                            key={task.id}
                            type="button"
                            onClick={() => {
                              setActionError(null);
                              markTaskRead(task);
                              selectTask(task.id);
                            }}
                            className="w-full text-left p-4 rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 hover:border-indigo-300 dark:hover:border-indigo-800 hover:bg-indigo-50/30 dark:hover:bg-indigo-900/10 transition-all space-y-2"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <div className="flex items-center gap-2 min-w-0">
                                {active
                                  ? <Loader2 size={16} className="animate-spin text-blue-500 shrink-0" />
                                  : task.status === 'failed'
                                    ? <AlertCircle size={16} className="text-rose-500 shrink-0" />
                                    : <CheckCircle2 size={16} className="text-emerald-500 shrink-0" />}
                                <span className="text-sm font-bold text-slate-800 dark:text-slate-100 truncate">
                                  {pimActionLabel(t, task.action)}
                                </span>
                                <span className="font-mono text-xs text-slate-500 dark:text-slate-400 truncate">
                                  {task.plugin_id || '—'}
                                  {task.version ? ` @ ${task.version}` : ''}
                                </span>
                              </div>
                              <div className="flex items-center gap-1.5 shrink-0">
                                {unread && (
                                  <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full bg-rose-100 dark:bg-rose-900/30 text-rose-600 dark:text-rose-300 text-[10px] font-bold">
                                    <span className="w-1.5 h-1.5 rounded-full bg-rose-500" />
                                    {t('pim_tasks.list.unread')}
                                  </span>
                                )}
                                <StageBadge t={t} stage={task.stage} fallback={task.stage_label} />
                                <ChevronRight size={16} className="text-slate-300 dark:text-slate-600" />
                              </div>
                            </div>
                            <div className="flex items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
                              <Clock size={12} />
                              <span>{formatEpoch(task.start_time, '—')}</span>
                              {task.end_time && <span>→ {formatEpoch(task.end_time, '—')}</span>}
                              {task.warnings && task.warnings.length > 0 && (
                                <span className="text-amber-600 dark:text-amber-400">
                                  {t('pim_tasks.list.warnings', { count: task.warnings.length })}
                                </span>
                              )}
                            </div>
                            {task.message && (
                              <p className={`text-xs truncate ${task.error ? 'text-rose-600 dark:text-rose-400' : 'text-slate-600 dark:text-slate-300'}`}>
                                {task.message}
                              </p>
                            )}
                            {active && (
                              <div className="flex items-center gap-2">
                                <ProgressBar progress={progress} active={active} />
                                <span className="text-[11px] font-mono text-slate-500 dark:text-slate-400 w-9 text-right">
                                  {progress}%
                                </span>
                              </div>
                            )}
                          </button>
                        );
                      })}
                    </div>
                  )}
                </>
              ) : (
                <>
                  {detailLoading && !detail && (
                    <div className="flex items-center justify-center gap-2 py-12 text-sm text-slate-500">
                      <Loader2 size={18} className="animate-spin" />
                      {t('common.loading')}
                    </div>
                  )}
                  {detailError && !detail && (
                    <div className="space-y-3">
                      <div className="flex items-center gap-2 p-3 rounded-xl bg-rose-50 dark:bg-rose-900/20 border border-rose-200 dark:border-rose-900/40 text-xs text-rose-700 dark:text-rose-300">
                        <AlertCircle size={15} />
                        {detailError}
                      </div>
                      <button
                        type="button"
                        onClick={() => setDetailVersion((value) => value + 1)}
                        className="px-4 py-2 rounded-xl bg-slate-100 dark:bg-slate-800 text-sm font-semibold text-slate-700 dark:text-slate-200 hover:bg-slate-200 dark:hover:bg-slate-700"
                      >
                        {t('common.refresh')}
                      </button>
                    </div>
                  )}
                  {detail && (
                    <>
                      <section className="p-4 rounded-2xl border border-slate-200 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-800/30 space-y-3">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-2 min-w-0">
                            <h3 className="text-base font-bold text-slate-900 dark:text-white">
                              {pimActionLabel(t, detail.action)}
                            </h3>
                            <span className="font-mono text-xs text-slate-600 dark:text-slate-300">
                              {detail.plugin_id || '—'}
                              {detail.version ? ` @ ${detail.version}` : ''}
                            </span>
                            <StageBadge t={t} stage={detail.stage} fallback={detail.stage_label} />
                          </div>
                          {isAdmin && isPimTaskActive(detail) && (
                            <button
                              type="button"
                              disabled={actionBusy === 'cancel'}
                              onClick={() => setConfirmCancel(true)}
                              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-rose-50 dark:bg-rose-900/20 border border-rose-200 dark:border-rose-900/40 text-xs font-semibold text-rose-600 dark:text-rose-300 hover:bg-rose-100 dark:hover:bg-rose-900/30 disabled:opacity-50"
                            >
                              {actionBusy === 'cancel' ? <Loader2 size={13} className="animate-spin" /> : <Ban size={13} />}
                              {t('pim_tasks.detail.cancel_task')}
                            </button>
                          )}
                        </div>
                        <ProgressBar progress={typeof detail.progress === 'number' ? detail.progress : 0} active={isPimTaskActive(detail)} />
                        <div className="flex items-center justify-between gap-2 text-xs text-slate-600 dark:text-slate-300">
                          <span className="break-words">
                            {detail.message || pimTaskStatusLabel(t, detail)}
                          </span>
                          <span className="font-mono shrink-0">{typeof detail.progress === 'number' ? detail.progress : 0}%</span>
                        </div>
                      </section>

                      {detail.error && (
                        <section className="p-4 rounded-2xl bg-rose-50 dark:bg-rose-900/20 border border-rose-200 dark:border-rose-900/40 space-y-1.5">
                          <div className="flex items-center justify-between gap-2">
                            <div className="flex items-center gap-2 text-sm font-bold text-rose-700 dark:text-rose-300">
                              <AlertCircle size={16} />
                              {t('pim_tasks.detail.error_title')}
                            </div>
                            <button
                              type="button"
                              onClick={() => copyText(`${detail.error?.code}: ${detail.error?.message || ''}`)}
                              className="inline-flex items-center gap-1 text-[11px] text-rose-600 dark:text-rose-300 hover:underline"
                            >
                              <Copy size={12} />
                              {t('pim_tasks.detail.copy')}
                            </button>
                          </div>
                          <p className="text-xs text-rose-700 dark:text-rose-300 break-words">
                            {detail.error.message || detail.error.code}
                          </p>
                          <p className="font-mono text-[11px] text-rose-600/80 dark:text-rose-400/80">
                            {detail.error.code}
                            {detail.error.stage ? ` · ${detail.error.stage}` : ''}
                            {detail.error.plugin_id ? ` · ${detail.error.plugin_id}` : ''}
                            {typeof detail.error.item_index === 'number' ? ` · #${detail.error.item_index}` : ''}
                          </p>
                        </section>
                      )}

                      {selectedRecoveryItems.length > 0 && (
                        <section className="space-y-2">
                          {selectedRecoveryItems.map((item) => (
                            <RecoveryCard
                              key={item.recovery_id}
                              t={t}
                              item={item}
                              isAdmin={isAdmin}
                              busyKey={actionBusy}
                              onAction={(target, action) => setPendingRecovery({ item: target, action })}
                            />
                          ))}
                        </section>
                      )}

                      <section className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-xs">
                        <div className="p-3 rounded-xl bg-slate-50 dark:bg-slate-800/50">
                          <span className="text-slate-400">{t('pim_tasks.detail.task_id')}</span>
                          <p className="font-mono text-slate-700 dark:text-slate-200 break-all">{detail.id}</p>
                        </div>
                        {detail.plan_id && (
                          <div className="p-3 rounded-xl bg-slate-50 dark:bg-slate-800/50">
                            <span className="text-slate-400">{t('pim_tasks.detail.plan_id')}</span>
                            <p className="font-mono text-slate-700 dark:text-slate-200 break-all">{detail.plan_id}</p>
                          </div>
                        )}
                        <div className="p-3 rounded-xl bg-slate-50 dark:bg-slate-800/50">
                          <span className="text-slate-400">{t('pim_tasks.detail.started_at')}</span>
                          <p className="text-slate-700 dark:text-slate-200">{formatEpoch(detail.started_at ?? detail.start_time, '—')}</p>
                        </div>
                        <div className="p-3 rounded-xl bg-slate-50 dark:bg-slate-800/50">
                          <span className="text-slate-400">{t('pim_tasks.detail.finished_at')}</span>
                          <p className="text-slate-700 dark:text-slate-200">{formatEpoch(detail.finished_at ?? detail.end_time, '—')}</p>
                        </div>
                        <div className="p-3 rounded-xl bg-slate-50 dark:bg-slate-800/50">
                          <span className="text-slate-400">{t('pim_tasks.detail.updated_at')}</span>
                          <p className="text-slate-700 dark:text-slate-200">{formatEpoch(detail.updated_at ?? detail.access_time, '—')}</p>
                        </div>
                        <div className="p-3 rounded-xl bg-slate-50 dark:bg-slate-800/50">
                          <span className="text-slate-400">{t('pim_tasks.detail.executor')}</span>
                          <p className="text-slate-700 dark:text-slate-200">
                            {detail.executor?.provider || '—'}
                            {detail.executor?.server_id ? ` · ${detail.executor.server_id}` : ''}
                          </p>
                        </div>
                        {(detail.initiator || detail.approver) && (
                          <div className="p-3 rounded-xl bg-slate-50 dark:bg-slate-800/50 sm:col-span-2">
                            <span className="text-slate-400">{t('pim_tasks.detail.operator')}</span>
                            <p className="text-slate-700 dark:text-slate-200">
                              {detail.initiator?.username || detail.initiator?.plugin_id || '—'}
                              {detail.approver?.username && detail.approver.username !== detail.initiator?.username
                                ? ` → ${detail.approver.username}`
                                : ''}
                            </p>
                          </div>
                        )}
                      </section>

                      <section className="space-y-2">
                        <h4 className="text-xs font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                          {t('pim_tasks.detail.items_title', { count: detail.items?.length || 0 })}
                        </h4>
                        {detail.items && detail.items.length > 0 ? (
                          <div className="space-y-2">
                            {detail.items.map((item, index) => (
                              <TaskItemRow key={`${item.plugin_id || 'item'}-${index}`} t={t} item={item} />
                            ))}
                          </div>
                        ) : (
                          <p className="text-xs text-slate-400">{t('pim_tasks.detail.no_items')}</p>
                        )}
                      </section>

                      {detail.warnings && detail.warnings.length > 0 && (
                        <section className="space-y-2">
                          <h4 className="text-xs font-bold uppercase tracking-wide text-amber-600 dark:text-amber-400">
                            {t('pim_tasks.detail.warnings_title', { count: detail.warnings.length })}
                          </h4>
                          <div className="space-y-1.5">
                            {detail.warnings.map((warning, index) => (
                              <div key={`${warning.code}-${index}`} className="flex items-start gap-2 p-3 rounded-xl bg-amber-50 dark:bg-amber-900/20 border border-amber-200 dark:border-amber-900/40 text-xs text-amber-800 dark:text-amber-200">
                                <AlertTriangle size={14} className="shrink-0 mt-0.5" />
                                <div className="min-w-0 break-words">
                                  <span>{warning.message || warning.code}</span>
                                  {(warning.plugin_id || warning.plugin_ids?.length || warning.repo_id) && (
                                    <span className="ml-1.5 opacity-75">
                                      {warning.plugin_id || (warning.plugin_ids || []).join(', ')}
                                      {warning.repo_id ? ` · ${warning.repo_id}` : ''}
                                    </span>
                                  )}
                                </div>
                              </div>
                            ))}
                          </div>
                        </section>
                      )}

                      <section className="space-y-2">
                        <div className="flex items-center justify-between gap-2">
                          <h4 className="text-xs font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                            {t('pim_tasks.detail.events_title', { count: detail.events?.length || 0 })}
                          </h4>
                          {isPimTaskActive(detail) && (
                            <span className="inline-flex items-center gap-1 text-[11px] text-blue-600 dark:text-blue-400">
                              <Loader2 size={12} className="animate-spin" />
                              {t('pim_tasks.detail.live')}
                            </span>
                          )}
                        </div>
                        {detail.events && detail.events.length > 0 ? (
                          <div className="rounded-2xl bg-slate-950 text-slate-200 p-3 max-h-72 overflow-y-auto custom-scrollbar space-y-1.5 font-mono text-[11px]">
                            {detail.events.map((event) => {
                              const stageLabel = pimStageLabel(t, event.stage, event.stage_label);
                              const label = pimEventLabel(t, event.code, event.label);
                              return (
                                <div key={event.seq} className="flex items-start gap-2 break-words">
                                  <span className="text-slate-500 shrink-0">#{event.seq}</span>
                                  <span className="text-slate-500 shrink-0">{formatTime(event.at)}</span>
                                  <span className={`shrink-0 ${pimStageTone(event.stage).includes('rose') ? 'text-rose-400' : event.stage === 'succeeded' ? 'text-emerald-400' : 'text-blue-400'}`}>
                                    [{stageLabel}]
                                  </span>
                                  <span className="text-slate-100">
                                    {label && label !== stageLabel ? `${label} ` : ''}
                                    {event.plugin_id || ''}
                                    {typeof event.item_index === 'number' ? ` #${event.item_index}` : ''}
                                    {typeof event.progress === 'number' ? ` ${event.progress}%` : ''}
                                  </span>
                                </div>
                              );
                            })}
                          </div>
                        ) : (
                          <p className="text-xs text-slate-400">
                            {isPimTaskActive(detail) ? t('pim_tasks.detail.waiting_events') : t('pim_tasks.detail.no_events')}
                          </p>
                        )}
                      </section>

                      <section className="space-y-2">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <h4 className="flex items-center gap-1.5 text-xs font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                            <FileText size={14} />
                            {t('pim_tasks.detail.logs_title', { count: taskLogs.length })}
                          </h4>
                          <div className="flex items-center gap-1.5">
                            <button
                              type="button"
                              onClick={handleCopyLogs}
                              disabled={taskLogs.length === 0}
                              className="inline-flex items-center gap-1 px-2 py-1 rounded-lg border border-slate-200 dark:border-slate-700 text-[11px] font-semibold text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50"
                            >
                              <Copy size={12} />
                              {copiedLogs ? t('pim_tasks.logs.copied') : t('pim_tasks.logs.copy')}
                            </button>
                            <button
                              type="button"
                              onClick={handleDownloadLogs}
                              disabled={taskLogs.length === 0}
                              className="inline-flex items-center gap-1 px-2 py-1 rounded-lg border border-slate-200 dark:border-slate-700 text-[11px] font-semibold text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50"
                            >
                              <Download size={12} />
                              {t('pim_tasks.logs.download')}
                            </button>
                          </div>
                        </div>
                        {taskLogs.length > 0 ? (
                          <div className="rounded-2xl bg-slate-950 text-slate-200 p-3 max-h-96 overflow-y-auto custom-scrollbar space-y-1 font-mono text-[11px] leading-relaxed select-text">
                            {taskLogs.map((line) => (
                              <div key={line.key} className="flex items-start gap-2 break-words">
                                <span className="text-slate-500 shrink-0">{formatPimLogClock(line.at)}</span>
                                <span className={`shrink-0 font-bold ${line.level === 'error' ? 'text-rose-400' : line.level === 'warn' ? 'text-amber-300' : line.level === 'success' ? 'text-emerald-400' : 'text-sky-400'}`}>
                                  [{t(`pim_tasks.logs.levels.${line.level}`)}]
                                </span>
                                <span className={`min-w-0 whitespace-pre-wrap ${line.level === 'error' ? 'text-rose-200' : line.level === 'warn' ? 'text-amber-100' : line.level === 'success' ? 'text-emerald-100' : 'text-slate-200'}`}>
                                  {line.text}
                                </span>
                              </div>
                            ))}
                          </div>
                        ) : (
                          <p className="text-xs text-slate-400">{t('pim_tasks.logs.empty')}</p>
                        )}
                      </section>
                    </>
                  )}
                </>
              )}
            </div>
          </motion.aside>
        </div>
      )}

      <ConfirmModal
        isOpen={confirmClear}
        title={t('pim_tasks.clear.confirm_title')}
        message={t('pim_tasks.clear.confirm_message')}
        confirmLabel={t('pim_tasks.clear.confirm_action')}
        cancelLabel={t('common.cancel')}
        danger
        onCancel={() => setConfirmClear(false)}
        onConfirm={() => { void handleClearHistory(); }}
      />

      <ConfirmModal
        isOpen={confirmCancel}
        title={t('pim_tasks.confirm.cancel_title')}
        message={t('pim_tasks.confirm.cancel_message', {
          pluginId: detail?.plugin_id || '',
          action: pimActionLabel(t, detail?.action),
        })}
        confirmLabel={t('pim_tasks.confirm.cancel_confirm')}
        cancelLabel={t('common.cancel')}
        danger
        onCancel={() => setConfirmCancel(false)}
        onConfirm={() => { void handleCancelTask(); }}
      />

      <ConfirmModal
        isOpen={!!pendingRecovery}
        title={t('pim_tasks.confirm.recovery_title')}
        message={pendingRecovery
          ? t('pim_tasks.confirm.recovery_message', {
            action: pimRecoveryActionLabel(t, pendingRecovery.action),
            pluginId: pendingRecovery.item.plugin_id || '',
            classification: pimRecoveryClassificationLabel(t, pendingRecovery.item.classification),
          })
          : ''}
        confirmLabel={t('pim_tasks.confirm.recovery_confirm')}
        cancelLabel={t('common.cancel')}
        danger={pendingRecovery?.action !== 'cancel_unchanged'}
        onCancel={() => setPendingRecovery(null)}
        onConfirm={() => { void handleRecoveryAction(); }}
      />
    </AnimatePresence>,
    document.body,
  );
};

export default PimTaskDrawer;
