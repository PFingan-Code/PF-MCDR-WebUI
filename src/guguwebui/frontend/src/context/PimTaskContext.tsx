import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useAuth } from '../hooks/useAuth';
import api, { getApiErrorMessage, unwrapData } from '../utils/api';

export const PIM_TASK_ACTIVE_STAGES = [
  'queued',
  'preparing',
  'applying',
  'verifying',
  'rolling_back',
] as const;

export interface PimTaskSubject {
  kind?: string;
  username?: string;
  plugin_id?: string;
}

export interface PimTaskExecutor {
  provider?: string | null;
  instance_id?: string;
  generation?: number;
  server_id?: string;
}

export interface PimTaskError {
  code: string;
  message?: string;
  stage?: string;
  plugin_id?: string | null;
  item_index?: number | null;
}

export interface PimTaskItem {
  plugin_id?: string | null;
  action?: string;
  status?: string;
  from_version?: string | null;
  to_version?: string | null;
  repo_id?: string | null;
  sha256?: string | null;
  error?: PimTaskError | null;
}

export interface PimTaskWarning {
  code: string;
  message?: string;
  plugin_id?: string | null;
  plugin_ids?: string[];
  repo_id?: string | null;
}

export interface PimTaskRecovery {
  state?: string;
  transaction_id?: string | null;
  code?: string | null;
  message?: string | null;
}

export interface PimTaskEvent {
  seq: number;
  at?: number;
  stage?: string;
  stage_label?: string;
  code?: string;
  label?: string;
  message?: string;
  plugin_id?: string | null;
  item_index?: number | null;
  progress?: number | null;
}

export interface PimTaskInfo {
  id: string;
  plugin_id?: string | null;
  action?: string;
  status: string;
  stage: string;
  stage_label?: string;
  active?: boolean;
  progress?: number;
  message?: string;
  start_time?: number | null;
  end_time?: number | null;
  access_time?: number | null;
  all_messages?: string[];
  error_messages?: string[];
  plan_id?: string | null;
  version?: string | null;
  event_seq?: number;
  started_at?: number | null;
  finished_at?: number | null;
  updated_at?: number | null;
  initiator?: PimTaskSubject | null;
  approver?: PimTaskSubject | null;
  executor?: PimTaskExecutor | null;
  items?: PimTaskItem[];
  warnings?: PimTaskWarning[];
  error?: PimTaskError | null;
  recovery?: PimTaskRecovery | null;
  events?: PimTaskEvent[];
}

export interface PimRecoveryEntry {
  index?: number;
  plugin_id?: string | null;
  action?: string;
  status?: string;
  filename?: string | null;
  from_version?: string | null;
  to_version?: string | null;
  file_state?: string;
  backup?: { present?: boolean; matches?: boolean } | null;
  quarantine?: { present?: boolean; matches?: boolean } | null;
}

export interface PimRecoveryItem {
  recovery_id: string;
  kind: string;
  task_id?: string | null;
  transaction_id?: string | null;
  classification: string;
  action?: string | null;
  plugin_id?: string | null;
  stage?: string | null;
  error?: PimTaskError | null;
  recovery?: PimTaskRecovery | null;
  created_at?: number;
  updated_at?: number;
  entries?: PimRecoveryEntry[];
  runtime?: Array<{ plugin_id?: string | null; phase?: string; status?: string; version?: string | null; error?: string | null }>;
  uncertain_items?: Array<{ plugin_id?: string | null; reason?: string; index?: number }>;
  backup_summary?: { count?: number; matched?: number; missing?: number; locations?: Array<string | null> };
  quarantine_summary?: { count?: number; matched?: number; missing?: number; locations?: Array<string | null> };
  staging_present?: boolean;
  actions?: string[];
  instructions?: string[];
  confirmation?: string;
}

export interface PimRecoveryState {
  required: boolean;
  items: PimRecoveryItem[];
  hidden?: number;
  instructions?: string[];
}

export type PimRecoveryAction = 'mark_resolved' | 'cleanup_only' | 'cancel_unchanged';

export interface PimRecoveryResolveResult {
  recovery_id?: string;
  action?: string;
  resolved?: boolean;
  transaction_id?: string | null;
  required?: boolean;
  task_info?: PimTaskInfo | null;
}

interface TrackedTask {
  onFinished?: (task: PimTaskInfo) => void;
}

interface PimTaskContextValue {
  tasks: PimTaskInfo[];
  total: number;
  loading: boolean;
  loadError: string | null;
  drawerOpen: boolean;
  selectedTaskId: string | null;
  recovery: PimRecoveryState | null;
  recoveryLoading: boolean;
  recoveryError: string | null;
  isAdmin: boolean;
  unreadFailedCount: number;
  isTaskActive: (task: PimTaskInfo | null | undefined) => boolean;
  isTaskUnread: (task: PimTaskInfo | null | undefined) => boolean;
  markTaskRead: (task: PimTaskInfo) => void;
  markAllTasksRead: () => void;
  openTaskCenter: (taskId?: string | null) => void;
  closeTaskCenter: () => void;
  selectTask: (taskId: string | null) => void;
  refreshTasks: (silent?: boolean) => Promise<void>;
  refreshRecovery: (silent?: boolean) => Promise<void>;
  trackTask: (taskId: string, options?: TrackedTask) => void;
  cancelTask: (taskId: string) => Promise<PimTaskInfo | null>;
  clearTaskHistory: () => Promise<{ cleared: number; remaining: number } | null>;
  resolveRecovery: (
    recoveryId: string,
    action: PimRecoveryAction,
    confirmation: string,
  ) => Promise<PimRecoveryResolveResult | null>;
}

const PimTaskContext = createContext<PimTaskContextValue | null>(null);

const READ_STORAGE_KEY = 'pim_tasks_read_v1';

const taskReadSignature = (task: PimTaskInfo): string => (
  `${task.id}:${task.updated_at ?? task.finished_at ?? task.start_time ?? ''}:${task.stage || ''}:${task.recovery?.state || ''}`
);

const loadReadSignatures = (): Record<string, true> => {
  try {
    const raw = localStorage.getItem(READ_STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const result: Record<string, true> = {};
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (value === true) result[key] = true;
    }
    return result;
  } catch {
    return {};
  }
};

const persistReadSignatures = (value: Record<string, true>): void => {
  try {
    const entries = Object.entries(value).slice(-512);
    localStorage.setItem(READ_STORAGE_KEY, JSON.stringify(Object.fromEntries(entries)));
  } catch {
    /* ignore storage errors */
  }
};

// eslint-disable-next-line react-refresh/only-export-components
export const isPimTaskActive = (task: PimTaskInfo | null | undefined): boolean => {
  if (!task) return false;
  if (typeof task.active === 'boolean') return task.active;
  return (PIM_TASK_ACTIVE_STAGES as readonly string[]).includes(task.stage);
};

const makeIdempotencyKey = (): string => {
  const random = typeof crypto !== 'undefined' && 'randomUUID' in crypto
    ? crypto.randomUUID()
    : `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 12)}`;
  return `webui-${random}`.slice(0, 128);
};

export const PimTaskProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const { t } = useTranslation();
  const { isAdmin: authIsAdmin } = useAuth();
  const isAdmin = authIsAdmin === true;
  const [tasks, setTasks] = useState<PimTaskInfo[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [recovery, setRecovery] = useState<PimRecoveryState | null>(null);
  const [recoveryLoading, setRecoveryLoading] = useState(false);
  const [recoveryError, setRecoveryError] = useState<string | null>(null);
  const [readSignatures, setReadSignatures] = useState<Record<string, true>>(() => loadReadSignatures());

  const mountedRef = useRef(true);
  const readRef = useRef(readSignatures);
  const pollingRef = useRef(false);
  const pendingRefreshRef = useRef(false);
  const recoveryPollingRef = useRef(false);
  const recoveryPendingRef = useRef(false);
  const trackedRef = useRef(new Map<string, TrackedTask>());
  const tasksRef = useRef<PimTaskInfo[]>([]);
  const drawerOpenRef = useRef(drawerOpen);
  const isAdminRef = useRef(isAdmin);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    tasksRef.current = tasks;
  }, [tasks]);

  useEffect(() => {
    readRef.current = readSignatures;
  }, [readSignatures]);

  useEffect(() => {
    drawerOpenRef.current = drawerOpen;
  }, [drawerOpen]);

  useEffect(() => {
    isAdminRef.current = isAdmin;
  }, [isAdmin]);

  const resolveTracked = useCallback((list: PimTaskInfo[]) => {
    for (const task of list) {
      const tracked = trackedRef.current.get(task.id);
      if (!tracked) continue;
      if (!isPimTaskActive(task)) {
        trackedRef.current.delete(task.id);
        try {
          tracked.onFinished?.(task);
        } catch (error) {
          console.error('PIM task finish callback failed:', error);
        }
      }
    }
  }, []);

  const refreshTasks = useCallback(async (silent = false) => {
    if (pollingRef.current) {
      pendingRefreshRef.current = true;
      return;
    }
    pollingRef.current = true;
    if (!silent) setLoading(true);
    try {
      const resp = await api.get('/pim/tasks', { params: { limit: 50 } });
      const data = unwrapData<{ items?: PimTaskInfo[]; total?: number } | null>(resp, null);
      const list = Array.isArray(data?.items) ? data.items : [];
      if (!mountedRef.current) return;
      setTasks(list);
      setTotal(typeof data?.total === 'number' ? data.total : list.length);
      setLoadError(null);
      resolveTracked(list);
    } catch (error) {
      if (!mountedRef.current) return;
      const status = (error as { response?: { status?: number } })?.response?.status;
      if (status === 401 || status === 403) {
        setTasks([]);
      }
      if (!silent) setLoadError(getApiErrorMessage(error, t('pim_tasks.errors.load_failed')));
    } finally {
      pollingRef.current = false;
      if (!silent) setLoading(false);
      if (pendingRefreshRef.current && mountedRef.current) {
        pendingRefreshRef.current = false;
        void refreshTasks(true);
      }
    }
  }, [resolveTracked, t]);

  const refreshRecovery = useCallback(async (silent = false) => {
    if (!isAdminRef.current) {
      setRecovery(null);
      return;
    }
    if (recoveryPollingRef.current) {
      recoveryPendingRef.current = true;
      return;
    }
    recoveryPollingRef.current = true;
    if (!silent) setRecoveryLoading(true);
    try {
      const resp = await api.get('/pim/recovery');
      const data = unwrapData<PimRecoveryState | null>(resp, null);
      if (!mountedRef.current) return;
      setRecovery(data && Array.isArray(data.items) ? data : { required: false, items: [] });
      setRecoveryError(null);
    } catch (error) {
      if (!mountedRef.current) return;
      const status = (error as { response?: { status?: number } })?.response?.status;
      if (status === 403 || status === 404) {
        setRecovery(null);
      } else if (!silent) {
        setRecoveryError(getApiErrorMessage(error, t('pim_tasks.errors.load_recovery_failed')));
      }
    } finally {
      recoveryPollingRef.current = false;
      if (!silent) setRecoveryLoading(false);
      if (recoveryPendingRef.current && mountedRef.current) {
        recoveryPendingRef.current = false;
        void refreshRecovery(true);
      }
    }
  }, [t]);

  useEffect(() => {
    void refreshTasks(true);
    if (isAdmin) void refreshRecovery(true);
  }, [refreshTasks, refreshRecovery, isAdmin]);

  const hasActive = useMemo(
    () => tasks.some((task) => isPimTaskActive(task)) || trackedRef.current.size > 0,
    [tasks],
  );

  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    const schedule = () => {
      if (cancelled) return;
      const delay = hasActive || drawerOpen ? 1500 : 5000;
      timer = window.setTimeout(() => {
        if (document.visibilityState === 'visible') {
          void refreshTasks(true);
          if (drawerOpenRef.current && isAdminRef.current) void refreshRecovery(true);
        }
        schedule();
      }, delay);
    };
    schedule();
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [hasActive, drawerOpen, refreshTasks, refreshRecovery]);

  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === 'visible') {
        void refreshTasks(true);
        if (isAdminRef.current) void refreshRecovery(true);
      }
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => document.removeEventListener('visibilitychange', onVisible);
  }, [refreshTasks, refreshRecovery]);

  const isTaskUnread = useCallback((task: PimTaskInfo | null | undefined): boolean => {
    if (!task || isPimTaskActive(task)) return false;
    if (task.status !== 'failed' && task.stage !== 'recovery_required') return false;
    return !readRef.current[taskReadSignature(task)];
  }, []);

  const markTaskRead = useCallback((task: PimTaskInfo) => {
    if (!task?.id) return;
    const signature = taskReadSignature(task);
    const current = readRef.current;
    if (current[signature]) return;
    const next = { ...current, [signature]: true as const };
    readRef.current = next;
    setReadSignatures(next);
    persistReadSignatures(next);
  }, []);

  const markAllTasksRead = useCallback(() => {
    const current = readRef.current;
    let changed = false;
    const next: Record<string, true> = { ...current };
    for (const task of tasksRef.current) {
      if (isPimTaskActive(task)) continue;
      if (task.status !== 'failed' && task.stage !== 'recovery_required') continue;
      const signature = taskReadSignature(task);
      if (!next[signature]) {
        next[signature] = true;
        changed = true;
      }
    }
    if (!changed) return;
    readRef.current = next;
    setReadSignatures(next);
    persistReadSignatures(next);
  }, []);

  const unreadFailedCount = useMemo(() => tasks.filter((task) => (
    !isPimTaskActive(task) && task.status === 'failed'
    && task.stage !== 'recovery_required'
    && !readSignatures[taskReadSignature(task)]
  )).length, [tasks, readSignatures]);

  const openTaskCenter = useCallback((taskId?: string | null) => {
    setDrawerOpen(true);
    setSelectedTaskId(taskId ?? null);
    void refreshTasks(true);
    if (isAdminRef.current) void refreshRecovery(false);
  }, [refreshTasks, refreshRecovery]);

  const closeTaskCenter = useCallback(() => {
    setDrawerOpen(false);
    setSelectedTaskId(null);
  }, []);

  const selectTask = useCallback((taskId: string | null) => {
    setSelectedTaskId(taskId);
  }, []);

  const trackTask = useCallback((taskId: string, options?: TrackedTask) => {
    if (!taskId) return;
    trackedRef.current.set(taskId, options ?? {});
    setTasks((prev) => {
      if (prev.some((task) => task.id === taskId)) return prev;
      const placeholder: PimTaskInfo = {
        id: taskId,
        status: 'running',
        stage: 'queued',
        stage_label: t('pim_tasks.stages.queued'),
        active: true,
        progress: 0,
        message: t('pim_tasks.messages.waiting'),
        events: [],
      };
      return [placeholder, ...prev];
    });
    void refreshTasks(true);
  }, [refreshTasks, t]);

  const cancelTask = useCallback(async (taskId: string) => {
    const resp = await api.post(`/pim/tasks/${encodeURIComponent(taskId)}/cancel`, {});
    const info = unwrapData<{ task_info?: PimTaskInfo } | null>(resp, null)?.task_info ?? null;
    if (info && mountedRef.current) {
      setTasks((prev) => prev.map((task) => (task.id === info.id ? { ...task, ...info } : task)));
      resolveTracked([info]);
    }
    void refreshTasks(true);
    return info;
  }, [refreshTasks, resolveTracked]);

  const clearTaskHistory = useCallback(async () => {
    const resp = await api.delete('/pim/tasks');
    const result = unwrapData<{ cleared?: number; remaining?: number } | null>(resp, null);
    const cleared = typeof result?.cleared === 'number' ? result.cleared : 0;
    const remaining = typeof result?.remaining === 'number' ? result.remaining : 0;
    if (mountedRef.current) {
      setTasks((prev) => prev.filter((task) => (
        isPimTaskActive(task) || task.stage === 'recovery_required'
      )));
      setTotal((current) => Math.max(0, current - cleared));
      setSelectedTaskId((current) => {
        if (!current) return current;
        const task = tasksRef.current.find((item) => item.id === current);
        if (task && !isPimTaskActive(task) && task.stage !== 'recovery_required') return null;
        return current;
      });
    }
    void refreshTasks(true);
    if (isAdminRef.current) void refreshRecovery(true);
    return { cleared, remaining };
  }, [refreshTasks, refreshRecovery]);

  const resolveRecovery = useCallback(async (
    recoveryId: string,
    action: PimRecoveryAction,
    confirmation: string,
  ) => {
    const resp = await api.post(
      `/pim/recovery/${encodeURIComponent(recoveryId)}/resolve`,
      { action, confirmation, idempotency_key: makeIdempotencyKey() },
    );
    const result = unwrapData<PimRecoveryResolveResult | null>(resp, null);
    if (result?.task_info && mountedRef.current) {
      setTasks((prev) => prev.map((task) => (
        task.id === result.task_info?.id ? { ...task, ...result.task_info } : task
      )));
      resolveTracked([result.task_info]);
    }
    void refreshTasks(true);
    void refreshRecovery(true);
    return result;
  }, [refreshTasks, refreshRecovery, resolveTracked]);

  const value = useMemo<PimTaskContextValue>(() => ({
    tasks,
    total,
    loading,
    loadError,
    drawerOpen,
    selectedTaskId,
    recovery,
    recoveryLoading,
    recoveryError,
    isAdmin,
    unreadFailedCount,
    isTaskActive: isPimTaskActive,
    isTaskUnread,
    markTaskRead,
    markAllTasksRead,
    openTaskCenter,
    closeTaskCenter,
    selectTask,
    refreshTasks,
    refreshRecovery,
    trackTask,
    cancelTask,
    clearTaskHistory,
    resolveRecovery,
  }), [
    tasks, total, loading, loadError, drawerOpen, selectedTaskId, recovery,
    recoveryLoading, recoveryError, isAdmin, unreadFailedCount, isTaskUnread,
    markTaskRead, markAllTasksRead, openTaskCenter, closeTaskCenter,
    selectTask, refreshTasks, refreshRecovery, trackTask, cancelTask,
    clearTaskHistory, resolveRecovery,
  ]);

  return (
    <PimTaskContext.Provider value={value}>
      {children}
    </PimTaskContext.Provider>
  );
};

// eslint-disable-next-line react-refresh/only-export-components
export const usePimTasks = (): PimTaskContextValue => {
  const ctx = useContext(PimTaskContext);
  if (!ctx) {
    throw new Error('usePimTasks must be used inside PimTaskProvider');
  }
  return ctx;
};
