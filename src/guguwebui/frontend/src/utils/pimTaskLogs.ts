import type { TFunction } from 'i18next';
import type { PimTaskEvent, PimTaskInfo } from '../context/PimTaskContext';
import {
  pimActionLabel,
  pimEventLabel,
  pimItemActionLabel,
  pimItemStatusLabel,
  pimRecoveryStateLabel,
  pimStageLabel,
} from './pimTaskLabels';

export type PimTaskLogLevel = 'info' | 'warn' | 'error' | 'success';

export interface PimTaskLogLine {
  key: string;
  at?: number | null;
  level: PimTaskLogLevel;
  text: string;
  code?: string;
}

const pad = (value: number): string => String(value).padStart(2, '0');

export const formatPimLogClock = (sec?: number | null): string => {
  if (typeof sec !== 'number' || !Number.isFinite(sec) || sec <= 0) return '--:--:--';
  const date = new Date(sec * 1000);
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
};

export const formatPimLogTimestamp = (sec?: number | null): string => {
  if (typeof sec !== 'number' || !Number.isFinite(sec) || sec <= 0) return '';
  const date = new Date(sec * 1000);
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
};

const formatLogDuration = (startedAt?: number | null, finishedAt?: number | null): string => {
  if (typeof startedAt !== 'number' || typeof finishedAt !== 'number' || startedAt <= 0 || finishedAt <= 0) {
    return '—';
  }
  const ms = Math.max(0, Math.round((finishedAt - startedAt) * 1000));
  if (ms < 1000) return `${ms}ms`;
  return `${(ms / 1000).toFixed(ms < 10000 ? 2 : 1)}s`;
};

const levelForEvent = (event: PimTaskEvent): PimTaskLogLevel => {
  const code = event.code || '';
  if (['failed', 'item_failed', 'recovery_required'].includes(code)) return 'error';
  if (['warning', 'cancel_requested', 'cancelled', 'rolled_back'].includes(code)) return 'warn';
  if (['succeeded', 'recovered', 'recovery_resolved', 'item_done', 'verified', 'committed'].includes(code)) return 'success';
  return 'info';
};

const levelForStage = (stage?: string | null, status?: string): PimTaskLogLevel => {
  if (stage === 'succeeded' || status === 'completed') return 'success';
  if (stage === 'recovery_required') return 'warn';
  if (stage && ['failed', 'blocked', 'cancelled', 'rolled_back'].includes(stage)) return 'error';
  return 'info';
};

const eventSummary = (t: TFunction, event: PimTaskEvent): string => {
  const stageLabel = pimStageLabel(t, event.stage, event.stage_label);
  const label = pimEventLabel(t, event.code, event.label);
  return label && label !== stageLabel ? `${stageLabel} ${label}` : stageLabel;
};

const formatItemVersion = (item: { from_version?: string | null; to_version?: string | null }): string => {
  if (!item.from_version && !item.to_version) return '';
  const from = item.from_version ? `v${item.from_version}` : '—';
  const to = item.to_version ? `v${item.to_version}` : '—';
  return `${from} → ${to}`;
};

const withContext = (parts: string[]): string => (parts.length > 0 ? ` · ${parts.join(' ')}` : '');

export const buildPimTaskLogs = (t: TFunction, task: PimTaskInfo): PimTaskLogLine[] => {
  const lines: PimTaskLogLine[] = [];
  const startedAt = task.started_at ?? task.start_time ?? null;
  const finishedAt = task.finished_at ?? task.end_time ?? null;
  const updatedAt = task.updated_at ?? task.access_time ?? null;
  const baseAt = startedAt ?? updatedAt ?? finishedAt ?? null;

  lines.push({
    key: 'header-task',
    at: baseAt,
    level: 'info',
    text: t('pim_tasks.logs.task_line', {
      taskId: task.id,
      planId: task.plan_id || '—',
    }),
  });
  lines.push({
    key: 'header-operation',
    at: baseAt,
    level: 'info',
    text: t('pim_tasks.logs.operation_line', {
      action: pimActionLabel(t, task.action),
      pluginId: task.plugin_id || '—',
      version: task.version ? `v${task.version}` : '—',
    }),
  });
  lines.push({
    key: 'header-operator',
    at: baseAt,
    level: 'info',
    text: t('pim_tasks.logs.operator_line', {
      initiator: task.initiator?.username || task.initiator?.plugin_id || '—',
      approver: task.approver?.username || task.approver?.plugin_id || '—',
      provider: task.executor?.provider || '—',
      serverId: task.executor?.server_id || '—',
      instanceId: task.executor?.instance_id || '—',
      generation: task.executor?.generation ?? '—',
    }),
  });
  lines.push({
    key: 'header-timing',
    at: baseAt,
    level: 'info',
    text: t('pim_tasks.logs.timing_line', {
      startedAt: startedAt ? formatPimLogTimestamp(startedAt) : '—',
      finishedAt: finishedAt ? formatPimLogTimestamp(finishedAt) : '—',
      updatedAt: updatedAt ? formatPimLogTimestamp(updatedAt) : '—',
      duration: formatLogDuration(startedAt, finishedAt),
    }),
  });

  const events = [...(task.events || [])].sort((a, b) => a.seq - b.seq);
  let previousAt: number | null = startedAt;
  for (const event of events) {
    const deltaMs = previousAt && event.at ? Math.max(0, Math.round((event.at - previousAt) * 1000)) : null;
    if (event.at) previousAt = event.at;
    const extras: string[] = [];
    if (event.plugin_id) extras.push(`plugin=${event.plugin_id}`);
    if (typeof event.item_index === 'number') extras.push(`item=#${event.item_index}`);
    if (typeof event.progress === 'number') extras.push(`progress=${event.progress}%`);
    if (deltaMs !== null) extras.push(`+${deltaMs < 1000 ? `${deltaMs}ms` : `${(deltaMs / 1000).toFixed(2)}s`}`);
    const raw = [event.stage ? `stage=${event.stage}` : '', event.code ? `code=${event.code}` : '']
      .filter(Boolean).join(' ');
    const suffix = [extras.join(' '), raw ? `(${raw})` : ''].filter(Boolean).join(' ');
    lines.push({
      key: `event-${event.seq}`,
      at: event.at,
      level: levelForEvent(event),
      code: event.code,
      text: `#${event.seq} ${eventSummary(t, event)}${suffix ? ` · ${suffix}` : ''}`,
    });
  }

  const resultAt = updatedAt || finishedAt || startedAt;
  (task.items || []).forEach((item, index) => {
    const segments = [
      `#${index}`,
      pimItemActionLabel(t, item.action),
      item.plugin_id || '—',
      formatItemVersion(item),
      item.repo_id ? t('pim_tasks.logs.item_repo', { repoId: item.repo_id }) : '',
      item.sha256 ? `sha256=${item.sha256}` : '',
      pimItemStatusLabel(t, item.status),
    ].filter(Boolean);
    lines.push({
      key: `item-${index}`,
      at: resultAt,
      level: item.status === 'failed' ? 'error' : item.status === 'succeeded' ? 'success' : 'info',
      text: `${t('pim_tasks.logs.item_prefix')} ${segments.join(' · ')}`,
    });
    if (item.error) {
      const context = withContext([
        item.error.stage ? `stage=${item.error.stage}` : '',
        item.error.plugin_id ? `plugin=${item.error.plugin_id}` : '',
        typeof item.error.item_index === 'number' ? `item=#${item.error.item_index}` : '',
      ].filter(Boolean));
      lines.push({
        key: `item-${index}-error`,
        at: resultAt,
        level: 'error',
        code: item.error.code,
        text: t('pim_tasks.logs.error_line', {
          code: item.error.code,
          message: item.error.message || item.error.code,
          context,
        }),
      });
    }
  });

  (task.warnings || []).forEach((warning, index) => {
    const targets = [
      warning.plugin_id || '',
      (warning.plugin_ids || []).join(', '),
      warning.repo_id ? `repo=${warning.repo_id}` : '',
    ].filter(Boolean).join(' · ');
    lines.push({
      key: `warning-${index}`,
      at: updatedAt || finishedAt || startedAt,
      level: 'warn',
      code: warning.code,
      text: t('pim_tasks.logs.warning_line', {
        code: warning.code,
        message: warning.message || warning.code,
        targets: targets || '—',
      }),
    });
  });

  if (task.error) {
    const context = withContext([
      task.error.stage ? `stage=${task.error.stage}` : '',
      task.error.plugin_id ? `plugin=${task.error.plugin_id}` : '',
      typeof task.error.item_index === 'number' ? `item=#${task.error.item_index}` : '',
    ].filter(Boolean));
    lines.push({
      key: 'task-error',
      at: finishedAt || updatedAt || startedAt,
      level: 'error',
      code: task.error.code,
      text: t('pim_tasks.logs.error_line', {
        code: task.error.code,
        message: task.error.message || task.error.code,
        context,
      }),
    });
  }

  if (task.recovery && (task.recovery.state !== 'none' || task.recovery.code)) {
    const recoveryLevel: PimTaskLogLevel = task.recovery.state === 'resolved' || task.recovery.state === 'completed'
      ? 'success'
      : task.recovery.state === 'failed' || task.recovery.state === 'pending' ? 'warn' : 'info';
    lines.push({
      key: 'recovery',
      at: updatedAt || finishedAt || startedAt,
      level: recoveryLevel,
      code: task.recovery.code || undefined,
      text: t('pim_tasks.logs.recovery_line', {
        state: pimRecoveryStateLabel(t, task.recovery.state),
        transactionId: task.recovery.transaction_id || '—',
        code: task.recovery.code || '—',
        message: task.recovery.message || '—',
      }),
    });
  }

  lines.push({
    key: 'summary',
    at: finishedAt || updatedAt || startedAt,
    level: levelForStage(task.stage, task.status),
    text: t('pim_tasks.logs.summary_line', {
      message: task.message || task.stage_label || task.stage || '—',
      stage: pimStageLabel(t, task.stage, task.stage_label),
      progress: typeof task.progress === 'number' ? task.progress : 0,
    }),
  });

  return lines;
};

export const formatPimTaskLogsForExport = (lines: PimTaskLogLine[]): string => lines.map((line) => {
  const time = formatPimLogTimestamp(line.at);
  const level = line.level.toUpperCase().padEnd(7, ' ');
  return `${time ? `${time} ` : ''}[${level}] ${line.text}`;
}).join('\n');
