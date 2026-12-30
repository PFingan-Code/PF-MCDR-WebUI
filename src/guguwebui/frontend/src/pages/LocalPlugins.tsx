import { AnimatePresence, motion } from 'framer-motion';
import {
  AlertCircle,
  AlertTriangle,
  ArrowLeft,
  ArrowUpCircle,
  CheckCircle2,
  ChevronRight,
  Download,
  FileText,
  Github,
  HelpCircle,
  Info,
  Link2,
  Loader2,
  Network,
  Package,
  Play,
  Puzzle,
  RotateCw,
  Save as SaveIcon,
  Search,
  Settings,
  Shield,
  ShieldCheck,
  Square,
  Tag,
  Trash2,
  Unlink
} from 'lucide-react';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { useSearchParams } from 'react-router-dom';
import { CodeMirrorEditor } from '../components/CodeMirrorEditor';
import { ConfigForm, type ConfigTranslationTree, type GenericConfigObject } from '../components/ConfigForm';
import { Modal } from '../components/Modal';
import { NiceSelect } from '../components/NiceSelect';
import { PluginRelationModal } from '../components/PluginRelationModal';
import { VersionSelectModal } from '../components/VersionSelectModal';
import { ConfigFileRowSkeleton, PluginCardSkeleton } from '../components/Skeleton';
import { useAuth } from '../hooks/useAuth';
import api, { isCancel, unwrapData } from '../utils/api';
import { formatEpochDate } from '../utils/format';

interface PluginDescription {
  [key: string]: string;
}

interface PluginMetadata {
  id: string;
  name: string;
  description: string | PluginDescription;
  author: string;
  github: string;
  version: string;
  version_latest: string;
  status: 'loaded' | 'disabled' | 'unloaded';
  path: string;
  config_file: boolean;
  dependencies?: Record<string, string>;
  repository?: {
    name: string;
    is_official: boolean;
    repo_id?: string;
  };
  origin_status?: 'verified' | 'bound' | 'inferred' | 'unknown';
  origin_label?: string;
}

interface TaskStatus {
  status: string; // 后端返回的状态: pending|running|completed|failed
  message: string;
  all_messages: string[]; // 后端返回的所有消息
  plugin_id?: string;
}

type GenericObject = GenericConfigObject;
type TranslationTree = ConfigTranslationTree;
type VersionItem = {
  version: string;
  installed?: boolean;
  prerelease?: boolean;
  date?: string;
  downloads?: number;
};

type PluginUrlPatch = Partial<{
  plugin_id: string | null;
  config: string | null;
  mode: string | null;
  q: string | null;
  status: string | null;
}>;

const PLUGIN_TAB_IDS = ['all', 'loaded', 'unloaded', 'disabled'] as const;
type PluginTabId = (typeof PLUGIN_TAB_IDS)[number];

function mergePluginSearchParams(prev: URLSearchParams, patch: PluginUrlPatch): URLSearchParams {
  const next = new URLSearchParams(prev);
  const keys: (keyof PluginUrlPatch)[] = ['plugin_id', 'config', 'mode', 'q', 'status'];
  for (const k of keys) {
    if (!(k in patch)) continue;
    const v = patch[k];
    if (v === null || v === undefined || v === '') {
      next.delete(k);
    } else {
      next.set(k, v);
    }
  }
  return next;
}

const LocalPlugins: React.FC = () => {
  const { t, i18n } = useTranslation();
  const { isAdmin } = useAuth();
  const [plugins, setPlugins] = useState<PluginMetadata[]>([]);
  const [loading, setLoading] = useState(true);
  const [searchQuery, setSearchQuery] = useState('');
  const [activeTab, setActiveTab] = useState<PluginTabId>('all');

  // Task state
  const [installingTaskId, setInstallingTaskId] = useState<string | null>(null);
  const [taskProgress, setTaskProgress] = useState<TaskStatus | null>(null);
  const [showTaskModal, setShowTaskModal] = useState(false);
  const [operatingPluginId, setOperatingPluginId] = useState<string>('');
  const [operationType, setOperationType] = useState<'install' | 'update' | 'uninstall'>('install');
  const taskPollingRef = useRef(false);

  // Notification state
  const [showNotification, setShowNotification] = useState(false);
  const [notificationMsg, setNotificationMsg] = useState('');
  const [notificationType, setNotificationType] = useState<'success' | 'error'>('success');

  // Config modal state
  const [showConfigModal, setShowConfigModal] = useState(false);
  const [selectedPlugin, setSelectedPlugin] = useState<PluginMetadata | null>(null);
  const [configFiles, setConfigFiles] = useState<{ path: string; name: string; has_web: boolean }[]>([]);
  const [loadingConfigs, setLoadingConfigs] = useState(false);

  // Confirm modal state
  const [showConfirmModal, setShowConfirmModal] = useState(false);
  const [pendingAction, setPendingAction] = useState<{ type: string; plugin: PluginMetadata } | null>(null);

  // Config editor state
  const [editingFile, setEditingFile] = useState<string | null>(null);
  const [configContent, setConfigContent] = useState('');
  const [editorMode, setEditorMode] = useState<'code' | 'form' | 'web'>('code');
  const [isSavingConfig, setIsSavingConfig] = useState(false);
  const [configData, setConfigData] = useState<GenericObject | null>(null);
  const [configTranslations, setConfigTranslations] = useState<TranslationTree | null>(null);

  // Version modal state
  const [showVersionModal, setShowVersionModal] = useState(false);
  const [availableVersions, setAvailableVersions] = useState<VersionItem[]>([]);
  const [loadingVersions, setLoadingVersions] = useState(false);
  const [showRelationModal, setShowRelationModal] = useState(false);

  // Origin binding modal state
  const [showBindModal, setShowBindModal] = useState(false);
  const [bindTargetPlugin, setBindTargetPlugin] = useState<PluginMetadata | null>(null);
  const [bindSources, setBindSources] = useState<Array<{ key: string; label: string; repo_id: string; name: string }>>([]);
  const [bindSourceKey, setBindSourceKey] = useState('');
  const [loadingBindSources, setLoadingBindSources] = useState(false);
  const [binding, setBinding] = useState(false);

  const [searchParams, setSearchParams] = useSearchParams();
  const urlSyncRef = useRef<string>('');

  const notify = useCallback((msg: string, type: 'success' | 'error') => {
    setNotificationMsg(msg);
    setNotificationType(type);
    setShowNotification(true);
    setTimeout(() => setShowNotification(false), 3000);
  }, []);

  const fetchPlugins = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    try {
      const resp = await api.get('/plugins', { signal });
      const pluginList = unwrapData<{ plugins?: PluginMetadata[] }>(resp, {}).plugins || [];

      // Fetch repository info for each plugin concurrently
      const pluginsWithRepo = await Promise.all(pluginList.map(async (p: PluginMetadata) => {
        try {
          const repoResp = await api.get(`/plugins/${encodeURIComponent(p.id)}/repository`, { signal });
          const repoData = unwrapData<{
            repository?: { name_key?: string; name?: string; is_official?: boolean } | string | null;
            origin_status?: string;
            origin_label?: string | null;
            origin_repo_id?: string | null;
          } | null>(repoResp, null);
          const repo = repoData?.repository;
          const rawStatus = repoData?.origin_status;
          const origin_status: PluginMetadata['origin_status'] =
            rawStatus === 'verified' || rawStatus === 'bound' || rawStatus === 'inferred'
              ? rawStatus
              : 'unknown';
          const origin_label =
            typeof repoData?.origin_label === 'string' && repoData.origin_label.trim()
              ? repoData.origin_label
              : undefined;
          if (repo) {
            const nameKey = (typeof repo === 'object' && repo.name_key) ? repo.name_key : 'custom';
            const name = nameKey === 'official'
              ? t('page.settings.repo.official')
              : nameKey === 'loose_repo'
                ? t('page.settings.repo.loose_repo')
                : (typeof repo === 'object' && 'name' in repo && repo.name
                  ? repo.name
                  : t('page.settings.repo.custom'));
            const is_official = typeof repo === 'object' && typeof repo.is_official === 'boolean' ? repo.is_official : false;
            const repoId = typeof repoData?.origin_repo_id === 'string' && repoData.origin_repo_id.trim()
              ? repoData.origin_repo_id.trim()
              : undefined;
            return { ...p, repository: { name, is_official, repo_id: repoId }, origin_status, origin_label };
          }
          return { ...p, origin_status, origin_label };
        } catch (e: unknown) {
          const err = e as { name?: string; code?: string };
          // 忽略取消的请求错误和repo获取错误
          if (isCancel(e) || err.name === 'AbortError' || err.code === 'ERR_CANCELED') {
            throw e; // 重新抛出取消错误，让外层处理
          }
          // Ignore repo fetch errors
        }
        return { ...p, origin_status: 'unknown' as const };
      }));

      setPlugins(pluginsWithRepo);
    } catch (error: unknown) {
      const err = error as { name?: string; code?: string };
      // 忽略取消的请求错误
      if (isCancel(error) || err.name === 'AbortError' || err.code === 'ERR_CANCELED') {
        return;
      }
      console.error('Failed to fetch plugins:', error);
      notify(t('plugins.msg.load_plugins_failed'), 'error');
    } finally {
      setLoading(false);
    }
  }, [t, notify]);

  useEffect(() => {
    // 创建 AbortController 用于取消请求
    const abortController = new AbortController();
    const signal = abortController.signal;

    fetchPlugins(signal);

    return () => {
      // 取消所有进行中的请求
      abortController.abort();
    };
  }, [fetchPlugins]);

  const closeConfigModal = useCallback(() => {
    setShowConfigModal(false);
    setSearchParams((prev) => {
      const n = mergePluginSearchParams(prev, { plugin_id: null, config: null, mode: null });
      urlSyncRef.current = n.toString();
      return n;
    }, { replace: true });
  }, [setSearchParams]);

  const syncUrlOpenConfigList = useCallback(
    (pluginId: string) => {
      setSearchParams((prev) => {
        const n = mergePluginSearchParams(prev, {
          plugin_id: pluginId,
          config: null,
          mode: null
        });
        urlSyncRef.current = n.toString();
        return n;
      }, { replace: false });
    },
    [setSearchParams]
  );

  const syncUrlEditingFile = useCallback(
    (pluginId: string, file: string, mode: 'code' | 'form' | 'web') => {
      setSearchParams((prev) => {
        const n = mergePluginSearchParams(prev, {
          plugin_id: pluginId,
          config: file,
          mode: mode === 'code' ? null : mode
        });
        urlSyncRef.current = n.toString();
        return n;
      }, { replace: false });
    },
    [setSearchParams]
  );

  const syncListFiltersToUrl = useCallback(
    (partial: { q?: string; status?: PluginTabId }) => {
      setSearchParams(
        (prev) => {
          const n = mergePluginSearchParams(prev, {
            ...(partial.q !== undefined
              ? { q: partial.q.trim() ? partial.q : null }
              : {}),
            ...(partial.status !== undefined
              ? { status: partial.status === 'all' ? null : partial.status }
              : {})
          });
          urlSyncRef.current = n.toString();
          return n;
        },
        { replace: true }
      );
    },
    [setSearchParams]
  );

  const pollTaskStatus = useCallback(async (taskId: string) => {
    if (taskPollingRef.current) {
      setTimeout(() => pollTaskStatus(taskId), 1000);
      return;
    }
    taskPollingRef.current = true;
    try {
      const resp = await api.get(`/pim/tasks/${encodeURIComponent(taskId)}`);
      const taskInfo = unwrapData<{
        task_info?: {
          status?: string;
          message?: string;
          all_messages?: string[];
          plugin_id?: string;
        }
      } | null>(resp, null)?.task_info;
      if (taskInfo) {
        const status: TaskStatus = {
          status: taskInfo.status || 'running',
          message: taskInfo.message || '',
          all_messages: taskInfo.all_messages || [],
          plugin_id: taskInfo.plugin_id
        };
        setTaskProgress(status);
        if (status.status === 'completed' || status.status === 'failed') {
          setInstallingTaskId(null);
          fetchPlugins();
          if (status.status === 'completed') {
            notify(t('plugins.msg.operation_success', { pluginId: operatingPluginId }), 'success');
          } else {
            notify(t('plugins.msg.operation_failed_prefix', { pluginId: operatingPluginId, message: status.message }), 'error');
          }
        } else {
          setTimeout(() => pollTaskStatus(taskId), 1000);
        }
      } else {
        // 如果请求失败，继续轮询
        setTimeout(() => pollTaskStatus(taskId), 1000);
      }
    } catch (error) {
      console.error('Failed to poll task status:', error);
      // 发生错误时继续轮询，不要立即停止
      setTimeout(() => pollTaskStatus(taskId), 1000);
    } finally {
      taskPollingRef.current = false;
    }
  }, [fetchPlugins, operatingPluginId, notify, t]);

  useEffect(() => {
    if (installingTaskId) {
      pollTaskStatus(installingTaskId);
    }
  }, [installingTaskId, pollTaskStatus]);

  const handleToggle = async (plugin: PluginMetadata) => {
    if (plugin.id === 'guguwebui') {
      notify(t('plugins.msg.cannot_toggle_webui'), 'error');
      return;
    }

    try {
      // status 'loaded' -> false (unload), others -> true (load)
      const targetStatus = plugin.status !== 'loaded';
      const resp = await api.put(`/plugins/${encodeURIComponent(plugin.id)}/enabled`, {
        enabled: targetStatus
      });

      if (resp.data.status === 'success') {
        notify(targetStatus ? t('plugins.msg.enable_success') : t('plugins.msg.disable_success'), 'success');
        fetchPlugins();
      } else {
        notify(targetStatus
          ? t('plugins.msg.enable_failed_prefix', { message: resp.data.message })
          : t('plugins.msg.disable_failed_prefix', { message: resp.data.message }),
          'error');
      }
    } catch (error: unknown) {
      notify(t('plugins.msg.enable_failed'), 'error');
    }
  };

  const handleReload = async (plugin: PluginMetadata) => {
    if (plugin.id === 'guguwebui') {
      notify(t('plugins.msg.cannot_reload_webui'), 'error');
      return;
    }

    try {
      const resp = await api.post(`/plugins/${encodeURIComponent(plugin.id)}/reload`);
      if (resp.data.status === 'success') {
        notify(t('plugins.msg.reload_success'), 'success');
        fetchPlugins();
      } else {
        notify(t('plugins.msg.reload_failed_prefix', { message: resp.data.message }), 'error');
      }
    } catch (error) {
      notify(t('plugins.msg.reload_failed'), 'error');
    }
  };

  const handleUninstall = (plugin: PluginMetadata) => {
    if (plugin.id === 'guguwebui') {
      notify(t('plugins.msg.cannot_uninstall_webui'), 'error');
      return;
    }
    setPendingAction({ type: 'uninstall', plugin });
    setShowConfirmModal(true);
  };

  const confirmUninstall = async (plugin: PluginMetadata) => {
    try {
      const resp = await api.post(`/plugins/${encodeURIComponent(plugin.id)}/uninstall`);
      const taskId = unwrapData<{ task_id?: string } | null>(resp, null)?.task_id;
      if (taskId) {
        setInstallingTaskId(taskId);
        setOperatingPluginId(plugin.id);
        setOperationType('uninstall');
        setTaskProgress(null);
        setShowTaskModal(true);
      } else {
        notify(t('plugins.msg.uninstall_failed'), 'error');
      }
    } catch (error) {
      notify(t('plugins.msg.uninstall_failed'), 'error');
    }
  };

  const handleUpdate = (plugin: PluginMetadata) => {
    if (plugin.id === 'guguwebui') {
      notify(t('plugins.msg.cannot_update_webui'), 'error');
      return;
    }
    setPendingAction({ type: 'update', plugin });
    setShowConfirmModal(true);
  };

  const confirmUpdate = async (plugin: PluginMetadata, requestedVersion?: string) => {
    try {
      const resp = await api.post(
        `/plugins/${encodeURIComponent(plugin.id)}/update`,
        requestedVersion ? { version: requestedVersion } : {}
      );
      const taskId = unwrapData<{ task_id?: string } | null>(resp, null)?.task_id;
      if (taskId) {
        setInstallingTaskId(taskId);
        setOperatingPluginId(plugin.id);
        setOperationType('update');
        setTaskProgress(null);
        setShowTaskModal(true);
      } else {
        notify(t('plugins.msg.update_failed'), 'error');
      }
    } catch (error: unknown) {
      const err = error as { response?: { data?: { message?: string } }; message?: string };
      const detail = err.response?.data?.message || err.message || '';
      notify(
        detail
          ? t('plugins.msg.update_failed_prefix', { message: detail })
          : t('plugins.msg.update_failed'),
        'error'
      );
    }
  };

  const openConfig = async (plugin: PluginMetadata) => {
    syncUrlOpenConfigList(plugin.id);
    setSelectedPlugin(plugin);
    setLoadingConfigs(true);
    setShowConfigModal(true);
    setEditingFile(null); // Reset editing file
    setConfigData(null);
    setConfigTranslations(null);
    try {
      const resp = await api.get(`/plugins/${encodeURIComponent(plugin.id)}/config-files`);
      const listDoc = unwrapData<{ files?: Array<{ path: string; name: string; has_web: boolean }> }>(resp, {});
      setConfigFiles(listDoc?.files || []);
    } catch (error) {
      notify(t('plugins.msg.load_config_files_failed'), 'error');
    } finally {
      setLoadingConfigs(false);
    }
  };

  const handleEditFile = useCallback(
    async (
      file: string,
      mode: 'code' | 'form' | 'web' = 'code',
      options?: { skipUrlSync?: boolean; pluginIdForUrl?: string }
    ) => {
      const pid = options?.pluginIdForUrl ?? selectedPlugin?.id;
      if (!options?.skipUrlSync && pid) {
        syncUrlEditingFile(pid, file, mode);
      }
      setEditingFile(file);
      setEditorMode(mode);
      setLoadingConfigs(true);
      try {
        const loadParams = { path: file };
        if (mode === 'code') {
          const resp = await api.get('/config-files', { params: loadParams });
          const doc = unwrapData<{ content?: unknown }>(resp, {});
          const data = doc?.content;
          setConfigContent(typeof data === 'string' ? data : JSON.stringify(data ?? '', null, 2));
        } else if (mode === 'web') {
          // Force auto type to get HTML from backend
          const resp = await api.get('/config-files', { params: { ...loadParams, type: 'auto' } });
          const doc = unwrapData<{ type?: string; content?: string }>(resp, {});
          if (doc && doc.type === 'html') {
            setConfigContent(doc.content || '');
          } else {
            // Fallback to code if web fails or not available
            setEditorMode('code');
            notify(t('plugins.config_modal.cannot_edit_form'), 'error');
          }
        } else {
          // Force json type to avoid auto-switching to HTML
          const resp = await api.get('/config-files', { params: { ...loadParams, type: 'json' } });
          const doc = unwrapData<{ type?: string; config_data?: GenericConfigObject | null }>(resp, {});

          // Validation: If backend still returns HTML structure when JSON is requested, ignore it
          if (doc && doc.type === 'html') {
            notify(t('plugins.config_modal.cannot_edit_form'), 'error');
            setEditorMode('code');
            return;
          }

          setConfigData(doc?.config_data ?? null);
          // Fetch translations - explicitly set type=json to avoid HTML return
          try {
            const transResp = await api.get('/config-files', { params: { ...loadParams, translation: true, type: 'json' } });
            const transDoc = unwrapData<{ config_data?: ConfigTranslationTree | null }>(transResp, {});
            setConfigTranslations(transDoc?.config_data ?? null);
          } catch (e) {
            console.error('Failed to load translations:', e);
            setConfigTranslations(null);
          }
        }
      } catch (error) {
        notify(t('plugins.msg.load_file_failed'), 'error');
        setEditingFile(null);
      } finally {
        setLoadingConfigs(false);
      }
    },
    [selectedPlugin?.id, syncUrlEditingFile, t, notify]
  );

  const backToConfigFileList = useCallback(() => {
    const pid = selectedPlugin?.id;
    setEditingFile(null);
    if (pid) {
      syncUrlOpenConfigList(pid);
    }
  }, [selectedPlugin?.id, syncUrlOpenConfigList]);

  const searchKey = searchParams.toString();
  useEffect(() => {
    if (searchKey === urlSyncRef.current) return;

    const params = new URLSearchParams(searchKey);
    const qParam = params.get('q') ?? '';
    setSearchQuery(qParam);
    const statusParam = params.get('status');
    if (statusParam && PLUGIN_TAB_IDS.includes(statusParam as PluginTabId)) {
      setActiveTab(statusParam as PluginTabId);
    } else if (statusParam) {
      setSearchParams(
        (prev) => {
          const n = mergePluginSearchParams(prev, { status: null });
          urlSyncRef.current = n.toString();
          return n;
        },
        { replace: true }
      );
    }

    if (loading) {
      const pluginIdParamEarly = params.get('plugin_id');
      if (!pluginIdParamEarly) {
        urlSyncRef.current = searchKey;
      }
      return;
    }

    const pluginIdParam = params.get('plugin_id');
    if (!pluginIdParam) {
      urlSyncRef.current = searchKey;
      return;
    }

    const plugin = plugins.find((p) => p.id === pluginIdParam);
    if (!plugin) {
      notify(t('plugins.no_plugins_found'), 'error');
      setSearchParams((prev) => {
        const n = mergePluginSearchParams(prev, { plugin_id: null, config: null, mode: null });
        urlSyncRef.current = n.toString();
        return n;
      }, { replace: true });
      return;
    }

    const configParam = params.get('config');
    const modeParam = params.get('mode');
    const mode: 'code' | 'form' | 'web' =
      modeParam === 'form' || modeParam === 'web' ? modeParam : 'code';

    let cancelled = false;
    void (async () => {
      setSelectedPlugin(plugin);
      setLoadingConfigs(true);
      setShowConfigModal(true);
      setEditingFile(null);
      setConfigData(null);
      setConfigTranslations(null);
      try {
        const resp = await api.get(`/plugins/${encodeURIComponent(plugin.id)}/config-files`);
        if (cancelled) return;
        const listDoc = unwrapData<{ files?: Array<{ path: string; name: string; has_web: boolean }> }>(resp, {});
        const files = listDoc?.files || [];
        setConfigFiles(files);

        if (configParam) {
          const path = configParam;
          const fileMeta = files.find((f: { path: string }) => f.path === path);
          if (fileMeta) {
            let useMode = mode;
            if (useMode === 'web' && !fileMeta.has_web) {
              useMode = 'code';
              setSearchParams((prev) => {
                const n = mergePluginSearchParams(prev, { mode: null });
                urlSyncRef.current = n.toString();
                return n;
              }, { replace: true });
            }
            await handleEditFile(path, useMode, { skipUrlSync: true, pluginIdForUrl: plugin.id });
          } else {
            notify(t('plugins.msg.load_file_failed'), 'error');
            setSearchParams((prev) => {
              const n = mergePluginSearchParams(prev, { config: null, mode: null });
              urlSyncRef.current = n.toString();
              return n;
            }, { replace: true });
          }
        }
      } catch {
        if (!cancelled) notify(t('plugins.msg.load_config_files_failed'), 'error');
      } finally {
        if (!cancelled) setLoadingConfigs(false);
      }
      if (!cancelled) urlSyncRef.current = searchKey;
    })();

    return () => {
      cancelled = true;
    };
  }, [loading, plugins, searchKey, handleEditFile, notify, t, setSearchParams]);

  const handleSaveFile = async () => {
    if (!editingFile) return;
    setIsSavingConfig(true);
    try {
      let resp;
      const saveParams = { path: editingFile };
      if (editorMode === 'code') {
        resp = await api.put('/config-files', { content: configContent }, { params: saveParams });
      } else {
        resp = await api.put('/config-files', { config_data: configData }, { params: saveParams });
      }

      if (resp.data.status === 'success') {
        notify(t('page.mcdr.msg.save_success'), 'success');
        if (selectedPlugin) {
          syncUrlOpenConfigList(selectedPlugin.id);
        }
        setEditingFile(null);
      } else {
        notify(t('plugins.msg.save_failed_prefix', { message: resp.data.message }), 'error');
      }
    } catch (error: unknown) {
      notify(t('plugins.msg.save_error'), 'error');
    } finally {
      setIsSavingConfig(false);
    }
  };

  // released_at 已统一为 epoch 秒（旧 ISO/release_date 兼容已删除），集中走 formatEpochDate
  const formatDate = (epochSec: number | undefined): string => formatEpochDate(epochSec, '');

  const openVersions = async (plugin: PluginMetadata) => {
    setSelectedPlugin(plugin);
    setLoadingVersions(true);
    setShowVersionModal(true);
    try {
      // 为第三方仓库插件透传 repo_id，确保版本列表与仓库归属一致
      let repoId = plugin.repository?.repo_id;

      // 如果本地仓库探测失败/缺失，则在打开版本弹窗时兜底再查一次
      if (!repoId) {
        try {
          const repoResp = await api.get(`/plugins/${encodeURIComponent(plugin.id)}/repository`);
          const repo = unwrapData<{ origin_repo_id?: string | null } | null>(repoResp, null);
          const id = repo?.origin_repo_id;
          if (typeof id === 'string' && id.trim()) {
            repoId = id.trim();
          }
        } catch {
          // 忽略仓库探测失败，后续将按默认仓库继续获取版本列表
        }
      }
      const resp = await api.get(`/plugins/${encodeURIComponent(plugin.id)}/versions`, {
        params: repoId ? { repo_id: repoId } : undefined
      });
      const backendVersions = unwrapData<{ versions?: Array<Record<string, unknown>> }>(resp, {}).versions || [];
      // 映射后端字段到前端字段；时间统一为 released_at epoch 秒
      const versions = backendVersions.map((v: Record<string, unknown>) => ({
        version: String(v.version ?? ''),
        prerelease: !!v.prerelease,
        date: formatDate(typeof v.released_at === 'number' ? v.released_at : undefined),
        downloads: typeof v.download_count === 'number' ? v.download_count : 0
      }));
      setAvailableVersions(versions);
    } catch (error) {
      notify(t('plugins.msg.load_versions_failed'), 'error');
    } finally {
      setLoadingVersions(false);
    }
  };

  const openBindModal = async (plugin: PluginMetadata) => {
    setBindTargetPlugin(plugin);
    setBindSources([]);
    setBindSourceKey('');
    setLoadingBindSources(true);
    setShowBindModal(true);
    try {
      const resp = await api.get('/web-config');
      const cfg = unwrapData<{
        repository_sources?: Array<{
          repo_id?: string;
          name?: string;
          name_key?: string;
          is_official?: boolean;
          is_loose?: boolean;
        }>;
      } | null>(resp, null);
      const sources: Array<{ key: string; label: string; repo_id: string; name: string }> = [];
      const seen = new Set<string>();
      (cfg?.repository_sources || []).forEach((source) => {
        if (!source || typeof source.repo_id !== 'string' || !source.repo_id.trim()) return;
        const repoId = source.repo_id.trim();
        if (seen.has(repoId)) return;
        seen.add(repoId);
        const nameKey = source.name_key || (source.is_official ? 'official' : source.is_loose ? 'loose_repo' : 'custom');
        const name = nameKey === 'official'
          ? t('page.settings.repo.official')
          : nameKey === 'loose_repo'
            ? t('page.settings.repo.loose_repo')
            : (typeof source.name === 'string' && source.name.trim()
              ? source.name.trim()
              : t('page.settings.repo.custom'));
        const label = name === repoId ? repoId : `${name} (${repoId})`;
        sources.push({ key: repoId, label, repo_id: repoId, name });
      });
      setBindSources(sources);
      const current = sources.find((s) => s.repo_id === plugin.repository?.repo_id);
      setBindSourceKey(current ? current.key : (sources[0]?.key || ''));
    } catch {
      notify(t('plugins.origin.load_sources_failed'), 'error');
      setShowBindModal(false);
    } finally {
      setLoadingBindSources(false);
    }
  };

  const confirmBind = async () => {
    if (!bindTargetPlugin) return;
    const source = bindSources.find((s) => s.key === bindSourceKey);
    if (!source) {
      notify(t('plugins.origin.no_sources'), 'error');
      return;
    }
    setBinding(true);
    try {
      await api.post(`/plugins/${encodeURIComponent(bindTargetPlugin.id)}/repository`, {
        repo_id: source.repo_id
      });
      notify(t('plugins.origin.bind_success', { pluginId: bindTargetPlugin.id }), 'success');
      setShowBindModal(false);
      fetchPlugins();
    } catch (error: unknown) {
      const err = error as { response?: { data?: { message?: string } }; message?: string };
      const detail = err.response?.data?.message || err.message || '';
      notify(
        detail
          ? t('plugins.origin.bind_failed_prefix', { message: detail })
          : t('plugins.origin.bind_failed'),
        'error'
      );
    } finally {
      setBinding(false);
    }
  };

  const confirmUnbind = async () => {
    if (!bindTargetPlugin) return;
    setBinding(true);
    try {
      await api.delete(`/plugins/${encodeURIComponent(bindTargetPlugin.id)}/repository`);
      notify(t('plugins.origin.unbind_success', { pluginId: bindTargetPlugin.id }), 'success');
      setShowBindModal(false);
      fetchPlugins();
    } catch (error: unknown) {
      const err = error as { response?: { data?: { message?: string } }; message?: string };
      const detail = err.response?.data?.message || err.message || '';
      notify(
        detail
          ? t('plugins.origin.unbind_failed_prefix', { message: detail })
          : t('plugins.origin.unbind_failed'),
        'error'
      );
    } finally {
      setBinding(false);
    }
  };

  const filteredPlugins = plugins.filter(p => {
    const matchesSearch = p.id.toLowerCase().includes(searchQuery.toLowerCase()) ||
      p.name.toLowerCase().includes(searchQuery.toLowerCase());
    const matchesTab = activeTab === 'all' || p.status === activeTab;
    return matchesSearch && matchesTab;
  });

  const getLocalizedDescription = (desc: string | PluginDescription) => {
    if (typeof desc === 'string') return desc;

    // Normalize language key (zh-CN -> zh_cn)
    const currentLang = i18n.language.toLowerCase().replace('-', '_');

    // Try current lang, then fallback to zh_cn, then en_us, then first available
    return desc[currentLang] || desc['zh_cn'] || desc['en_us'] || Object.values(desc)[0] || '';
  };

  return (
    <div className="space-y-8 pb-12 animate-in fade-in slide-in-from-bottom-4 duration-700">
      {/* Header */}
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold text-slate-900 dark:text-white flex items-center gap-3">
            <Puzzle className="text-blue-500" />
            {t('nav.local_plugins')}
          </h1>
          <p className="mt-1 text-slate-600 dark:text-slate-400">
            {t('page.local_plugins.title')}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={() => setShowRelationModal(true)}
            className="flex items-center gap-2 px-4 py-2 bg-violet-50 dark:bg-violet-900/10 text-violet-600 border border-violet-200 dark:border-violet-800/50 rounded-xl hover:bg-violet-100 transition-colors shadow-sm font-semibold text-sm"
          >
            <Network size={18} />
            {t('plugins.relation_graph')}
          </button>
          <button
            onClick={() => fetchPlugins()}
            className="flex items-center gap-2 px-4 py-2 bg-blue-50 dark:bg-blue-900/10 text-blue-600 border border-blue-200 dark:border-blue-800/50 rounded-xl hover:bg-blue-100 transition-colors shadow-sm font-semibold text-sm"
          >
            <RotateCw size={18} />
            {t('plugins.refresh_plugins')}
          </button>
        </div>
      </div>

      {/* Filters */}
      <div className="flex flex-col md:flex-row gap-4 items-center justify-between bg-white dark:bg-slate-900 p-4 rounded-2xl border border-slate-200 dark:border-slate-800 shadow-sm">
        <div className="relative w-full md:w-96">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" size={18} />
          <input
            type="text"
            placeholder={t('plugins.search_placeholder')}
            value={searchQuery}
            onChange={(e) => {
              const v = e.target.value;
              setSearchQuery(v);
              syncListFiltersToUrl({ q: v });
            }}
            className="w-full pl-10 pr-4 py-2 bg-slate-50 dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded-xl focus:ring-2 focus:ring-blue-500/50 outline-none transition-all"
          />
        </div>
        <div className="flex gap-2 p-1 bg-slate-100 dark:bg-slate-800 rounded-lg shrink-0">
          {PLUGIN_TAB_IDS.map((tab) => (
            <button
              key={tab}
              onClick={() => {
                setActiveTab(tab);
                syncListFiltersToUrl({ status: tab });
              }}
              className={`px-4 py-1.5 rounded-md text-sm font-medium transition-all ${activeTab === tab
                ? 'bg-white dark:bg-slate-700 text-blue-600 dark:text-blue-400 shadow-sm'
                : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                }`}
            >
              {t(`plugins.${tab}`)}
            </button>
          ))}
        </div>
      </div>

      {/* Plugin Grid */}
      {loading ? (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
          {Array.from({ length: 6 }).map((_, i) => (
            <PluginCardSkeleton key={i} />
          ))}
        </div>
      ) : filteredPlugins.length > 0 ? (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
          <AnimatePresence>
            {filteredPlugins.map((plugin) => (
              <PluginCard
                key={plugin.id}
                plugin={plugin}
                t={t}
                onToggle={handleToggle}
                onReload={handleReload}
                onUninstall={handleUninstall}
                onUpdate={handleUpdate}
                onConfig={openConfig}
                onVersions={openVersions}
                onBind={openBindModal}
                canBind={Boolean(isAdmin)}
                getLocalizedDescription={getLocalizedDescription}
              />
            ))}
          </AnimatePresence>
        </div>
      ) : (
        <div className="flex flex-col items-center justify-center py-24 bg-white dark:bg-slate-900 rounded-3xl border border-dashed border-slate-200 dark:border-slate-800">
          <Puzzle className="w-16 h-16 text-slate-300 mb-4" />
          <p className="text-slate-500">{t('plugins.no_plugins_found')}</p>
        </div>
      )}

      {/* Confirm Modal */}
      <Modal
        isOpen={showConfirmModal}
        onClose={() => setShowConfirmModal(false)}
        title={t(`plugins.confirm_modal.title_${pendingAction?.type}`)}
      >
        <div className="space-y-6">
          <div className="flex items-start gap-4 p-4 bg-amber-50 dark:bg-amber-900/20 border border-amber-100 dark:border-amber-900/30 rounded-2xl">
            <AlertTriangle className="text-amber-500 shrink-0" size={24} />
            <div className="space-y-1">
              <p className="text-sm font-bold text-amber-900 dark:text-amber-200">
                {t(`plugins.confirm_modal.message_${pendingAction?.type}`, { pluginId: pendingAction?.plugin?.id })}
              </p>
              {pendingAction?.type === 'uninstall' && (
                <p className="text-xs text-amber-700 dark:text-amber-400 opacity-80">
                  {t('plugins.confirm_modal.uninstall_warning')}
                </p>
              )}
            </div>
          </div>
          <div className="flex gap-3 pt-2">
            <button
              onClick={() => setShowConfirmModal(false)}
              className="flex-1 px-6 py-2.5 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-700 dark:text-slate-200 rounded-xl transition-colors font-semibold"
            >
              {t('common.cancel')}
            </button>
            <button
              onClick={() => {
                if (pendingAction?.type === 'uninstall') confirmUninstall(pendingAction.plugin);
                if (pendingAction?.type === 'update') confirmUpdate(pendingAction.plugin);
                setShowConfirmModal(false);
              }}
              className={`flex-1 px-6 py-2.5 text-white rounded-xl transition-all shadow-lg font-bold ${pendingAction?.type === 'uninstall'
                ? 'bg-rose-500 hover:bg-rose-600 shadow-rose-500/20'
                : 'bg-amber-500 hover:bg-amber-600 shadow-amber-500/20'
                }`}
            >
              {t('common.confirm')}
            </button>
          </div>
        </div>
      </Modal>

      {/* Task Progress Modal */}
      <Modal
        isOpen={showTaskModal}
        onClose={() => !installingTaskId && setShowTaskModal(false)}
        title={t(`plugins.install_modal.${operationType}_progress`) + operatingPluginId}
      >
        <div className="space-y-6">
          <div className="flex items-center justify-between mb-2">
            <span className="text-sm font-medium text-slate-600 dark:text-slate-400">
              {taskProgress && (taskProgress.status === 'completed' || taskProgress.status === 'failed') ? t('plugins.install_modal.completed') : t('plugins.install_modal.processing')}
            </span>
            {taskProgress && (taskProgress.status === 'completed' || taskProgress.status === 'failed') && (
              <span className={`text-sm font-bold ${taskProgress.status === 'completed' ? 'text-emerald-500' : 'text-rose-500'}`}>
                {taskProgress.status === 'completed' ? t('common.success') : t('common.failed')}
              </span>
            )}
          </div>

          <div className="bg-slate-950 rounded-2xl p-4 font-mono text-xs text-slate-300 h-64 overflow-y-auto space-y-1 custom-scrollbar">
            {taskProgress && taskProgress.all_messages.length > 0 ? (
              taskProgress.all_messages.map((line, i) => (
                <div key={i} className="break-all whitespace-pre-wrap">{line}</div>
              ))
            ) : (
              <div className="text-slate-500 animate-pulse">{t('plugins.install_modal.waiting_logs')}</div>
            )}
          </div>

          <div className="flex justify-end pt-2">
            <button
              disabled={!!installingTaskId}
              onClick={() => setShowTaskModal(false)}
              className="px-6 py-2 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 disabled:opacity-50 text-slate-700 dark:text-slate-200 rounded-xl transition-colors font-semibold"
            >
              {t('common.confirm')}
            </button>
          </div>
        </div>
      </Modal>

      {/* Config Modal */}
      <Modal
        isOpen={showConfigModal}
        onClose={closeConfigModal}
        title={t('plugins.config_modal.title') + ' - ' + selectedPlugin?.name}
        fullWidth={!!editingFile}
      >
        <div className="space-y-4">
          {loadingConfigs ? (
            <div className="space-y-3">
              {Array.from({ length: 4 }).map((_, i) => (
                <ConfigFileRowSkeleton key={i} />
              ))}
            </div>
          ) : editingFile ? (
            <div className="space-y-4">
              <div className="flex items-center justify-between">
                <button
                  onClick={backToConfigFileList}
                  className="flex items-center gap-2 text-slate-500 hover:text-slate-800 dark:hover:text-slate-200 transition-colors"
                >
                  <ArrowLeft size={18} />
                  <span>{t('plugins.config_modal.back_to_list')}</span>
                </button>
                <div className="flex gap-2 p-1 bg-slate-100 dark:bg-slate-800 rounded-lg">
                  <button
                    onClick={() => handleEditFile(editingFile, 'code')}
                    className={`px-3 py-1 text-xs font-semibold rounded-md transition-all ${editorMode === 'code' ? 'bg-white dark:bg-slate-700 text-blue-600 shadow-sm' : 'text-slate-500'}`}
                  >
                    {t('plugins.config_modal.code_view')}
                  </button>
                  <button
                    onClick={() => handleEditFile(editingFile, 'form')}
                    className={`px-3 py-1 text-xs font-semibold rounded-md transition-all ${editorMode === 'form' ? 'bg-white dark:bg-slate-700 text-blue-600 shadow-sm' : 'text-slate-500'}`}
                  >
                    {t('plugins.config_modal.form_view')}
                  </button>
                  {configFiles.find(f => f.path === editingFile)?.has_web && (
                    <button
                      onClick={() => handleEditFile(editingFile, 'web')}
                      className={`px-3 py-1 text-xs font-semibold rounded-md transition-all ${editorMode === 'web' ? 'bg-white dark:bg-slate-700 text-blue-600 shadow-sm' : 'text-slate-500'}`}
                    >
                      {t('plugins.config_modal.web_view')}
                    </button>
                  )}
                </div>
              </div>

              <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-2xl overflow-hidden min-h-[400px] flex flex-col">
                {editorMode === 'code' ? (
                  <CodeMirrorEditor
                    value={configContent}
                    onChange={(value) => setConfigContent(value)}
                    theme={i18n.language === 'zh-CN' ? 'dark' : 'light'}
                  />
                ) : editorMode === 'web' ? (
                  <div className="flex-1 min-h-[500px]">
                    <iframe
                      srcDoc={configContent}
                      className="w-full h-full min-h-[500px] border-none"
                      title="Plugin Web Config"
                    />
                  </div>
                ) : (
                  <div className="flex-1 p-6 overflow-y-auto max-h-[500px] custom-scrollbar">
                    {configData ? (
                      <ConfigForm
                        data={configData}
                        onChange={setConfigData}
                        translations={configTranslations ?? undefined}
                        lang={i18n.language}
                      />
                    ) : (
                      <div className="flex flex-col items-center justify-center py-12 text-slate-500">
                        <AlertTriangle size={32} className="mb-2 opacity-50" />
                        <p>{t('plugins.config_modal.cannot_edit_form')}</p>
                        <p className="text-xs">{t('plugins.config_modal.try_code_view')}</p>
                      </div>
                    )}
                  </div>
                )}
              </div>

              <div className="flex justify-end gap-3 pt-4 items-center">
                {editorMode === 'web' && (
                  <span className="text-xs text-slate-500 mr-auto flex items-center gap-1">
                    <Info size={14} />
                    {t('plugins.config_modal.html_no_save')}
                  </span>
                )}
                <button
                  onClick={backToConfigFileList}
                  className="px-6 py-2.5 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-700 dark:text-slate-200 rounded-xl transition-all font-bold"
                >
                  {t('common.cancel')}
                </button>
                {editorMode !== 'web' && (
                  <button
                    onClick={handleSaveFile}
                    disabled={isSavingConfig}
                    className="px-8 py-2.5 bg-blue-600 hover:bg-blue-700 text-white rounded-xl transition-all shadow-lg shadow-blue-600/20 font-bold flex items-center gap-2 disabled:opacity-50"
                  >
                    {isSavingConfig ? <Loader2 size={18} className="animate-spin" /> : <SaveIcon size={18} />}
                    {t('common.save')}
                  </button>
                )}
              </div>
            </div>
          ) : configFiles.length > 0 ? (
            <div className="space-y-3">
              <p className="text-sm text-slate-500 mb-2 font-medium">{t('plugins.config_modal.available_configs')}</p>
              <div className="grid gap-3 max-h-[400px] overflow-y-auto pr-2 custom-scrollbar">
                {configFiles.map((file) => (
                  <div
                    key={file.path}
                    className="flex items-center justify-between p-4 bg-slate-50 dark:bg-slate-800 border border-slate-200 dark:border-slate-800 rounded-2xl group transition-all"
                  >
                    <div className="flex items-center gap-3">
                      <div className="p-2 bg-white dark:bg-slate-700 rounded-xl shadow-sm">
                        <Settings className="text-slate-400 group-hover:text-blue-500 transition-colors" size={18} />
                      </div>
                      <span className="text-sm font-semibold text-slate-700 dark:text-slate-200 truncate max-w-[200px]">
                        {file.name}
                      </span>
                    </div>
                    <div className="flex gap-1">
                      {file.has_web && (
                        <button
                          onClick={() => handleEditFile(file.path, 'web')}
                          className="p-2 text-slate-400 hover:text-blue-600 hover:bg-blue-50 dark:hover:bg-blue-900/20 rounded-lg transition-all"
                          title={t('plugins.config_modal.web_view')}
                        >
                          <Puzzle size={18} />
                        </button>
                      )}
                      <button
                        onClick={() => handleEditFile(file.path, 'form')}
                        className="p-2 text-slate-400 hover:text-blue-600 hover:bg-blue-50 dark:hover:bg-blue-900/20 rounded-lg transition-all"
                        title={t('plugins.config_modal.form_view')}
                      >
                        <FileText size={18} />
                      </button>
                      <button
                        onClick={() => handleEditFile(file.path, 'code')}
                        className="p-2 text-slate-400 hover:text-blue-600 hover:bg-blue-50 dark:hover:bg-blue-900/20 rounded-lg transition-all"
                        title={t('plugins.config_modal.code_view')}
                      >
                        <ChevronRight size={18} />
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          ) : (
            <div className="flex flex-col items-center justify-center py-12 text-slate-500">
              <div className="p-4 bg-slate-100 dark:bg-slate-800 rounded-full mb-4">
                <Info size={32} className="opacity-20" />
              </div>
              <p className="font-medium">{t('plugins.config_modal.no_config_files')}</p>
            </div>
          )}
        </div>
      </Modal>

      {/* Origin Binding Modal */}
      <Modal
        isOpen={showBindModal}
        onClose={() => !binding && setShowBindModal(false)}
        title={t('plugins.origin.modal_title', { pluginId: bindTargetPlugin?.id || '' })}
      >
        <div className="space-y-5">
          <div className="p-4 bg-slate-50 dark:bg-slate-800 rounded-2xl space-y-2">
            <p className="text-sm font-semibold text-slate-800 dark:text-slate-100">
              {t('plugins.origin.current_status')}：
              {t(`plugins.origin.${bindTargetPlugin?.origin_status || 'unknown'}`)}
              {bindTargetPlugin?.origin_label ? ` · ${bindTargetPlugin.origin_label}` : ''}
            </p>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              {t('plugins.origin.tip')}
            </p>
          </div>
          <div className="space-y-2">
            <label className="text-sm font-semibold text-slate-700 dark:text-slate-200">
              {t('plugins.origin.select_source')}
            </label>
            {loadingBindSources ? (
              <div className="flex items-center gap-2 text-sm text-slate-500">
                <Loader2 size={16} className="animate-spin" />
                {t('common.loading')}
              </div>
            ) : bindSources.length > 0 ? (
              <div className={binding ? 'pointer-events-none opacity-60' : ''}>
                <NiceSelect
                  value={bindSourceKey}
                  onChange={setBindSourceKey}
                  options={bindSources.map((source) => ({
                    value: source.key,
                    label: source.label,
                  }))}
                />
              </div>
            ) : (
              <p className="text-sm text-slate-500">{t('plugins.origin.no_sources')}</p>
            )}
          </div>
          <div className="flex gap-3 pt-2">
            <button
              onClick={() => setShowBindModal(false)}
              disabled={binding}
              className="flex-1 px-4 py-2.5 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-700 dark:text-slate-200 rounded-xl transition-colors font-semibold disabled:opacity-50"
            >
              {t('common.cancel')}
            </button>
            {bindTargetPlugin?.origin_status === 'bound' && (
              <button
                onClick={confirmUnbind}
                disabled={binding}
                className="flex-1 px-4 py-2.5 bg-rose-500 hover:bg-rose-600 text-white rounded-xl transition-colors font-semibold disabled:opacity-50 flex items-center justify-center gap-2"
              >
                <Unlink size={16} />
                {t('plugins.origin.unbind')}
              </button>
            )}
            <button
              onClick={confirmBind}
              disabled={binding || loadingBindSources || !bindSources.length}
              className="flex-1 px-4 py-2.5 bg-blue-600 hover:bg-blue-700 text-white rounded-xl transition-colors font-semibold disabled:opacity-50 flex items-center justify-center gap-2"
            >
              {binding ? <Loader2 size={16} className="animate-spin" /> : <Link2 size={16} />}
              {t('plugins.origin.confirm_bind')}
            </button>
          </div>
        </div>
      </Modal>

      <VersionSelectModal
        isOpen={showVersionModal}
        onClose={() => setShowVersionModal(false)}
        title={t('plugins.version_modal.title') + (selectedPlugin?.name || '')}
        loading={loadingVersions}
        versions={availableVersions}
        currentVersion={selectedPlugin?.version}
        t={t}
        onSelectVersion={(version) => {
          setShowVersionModal(false);
          confirmUpdate(selectedPlugin!, version);
        }}
      />

      {/* 插件关系图 */}
      <PluginRelationModal
        isOpen={showRelationModal}
        onClose={() => setShowRelationModal(false)}
        plugins={plugins}
        nodeTone={(id) => {
          const p = plugins.find((x) => x.id === id);
          if (!p) return 'amber';
          return p.status === 'loaded' ? 'emerald' : p.status === 'disabled' ? 'rose' : 'slate';
        }}
      />

      {/* Notification Toast */}
      <AnimatePresence>
        {showNotification && (
          <motion.div
            initial={{ opacity: 0, y: 20, scale: 0.9 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 20, scale: 0.9 }}
            className={`fixed bottom-6 right-6 z-50 flex items-center gap-3 px-6 py-4 rounded-2xl shadow-2xl ${notificationType === 'success'
              ? 'bg-emerald-500 text-white shadow-emerald-500/20'
              : 'bg-rose-500 text-white shadow-rose-500/20'
              }`}
          >
            {notificationType === 'success' ? <CheckCircle2 size={20} /> : <AlertCircle size={20} />}
            <span className="font-medium">{notificationMsg}</span>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
};

const PluginCard: React.FC<{
  plugin: PluginMetadata;
  t: TFunction;
  onToggle: (p: PluginMetadata) => void;
  onReload: (p: PluginMetadata) => void;
  onUninstall: (p: PluginMetadata) => void;
  onUpdate: (p: PluginMetadata) => void;
  onConfig: (p: PluginMetadata) => void;
  onVersions: (p: PluginMetadata) => void;
  onBind: (p: PluginMetadata) => void;
  canBind: boolean;
  getLocalizedDescription: (desc: string | PluginDescription) => string;
}> = ({ plugin, t, onToggle, onReload, onUninstall, onUpdate, onConfig, onVersions, onBind, canBind, getLocalizedDescription }) => {
  const isLoaded = plugin.status === 'loaded';
  const hasUpdate = plugin.version_latest && plugin.version && plugin.version !== plugin.version_latest;
  const isSelfWebUI = plugin.id === 'guguwebui';
  const originStatus = plugin.origin_status || 'unknown';
  const originInfo = {
    verified: {
      icon: ShieldCheck,
      tone: 'bg-emerald-50 dark:bg-emerald-900/20 text-emerald-600 dark:text-emerald-400',
    },
    bound: {
      icon: Link2,
      tone: 'bg-sky-50 dark:bg-sky-900/20 text-sky-600 dark:text-sky-400',
    },
    inferred: {
      icon: Info,
      tone: 'bg-amber-50 dark:bg-amber-900/20 text-amber-600 dark:text-amber-400',
    },
    unknown: {
      icon: HelpCircle,
      tone: 'bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400',
    },
  }[originStatus] || {
    icon: HelpCircle,
    tone: 'bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400',
  };
  const OriginIcon = originInfo.icon;

  const statusInfo = {
    loaded: { color: 'text-emerald-500 bg-emerald-50 dark:bg-emerald-500/10 border-emerald-100 dark:border-emerald-500/20', icon: CheckCircle2 },
    disabled: { color: 'text-rose-500 bg-rose-50 dark:bg-rose-500/10 border-rose-100 dark:border-rose-500/20', icon: Square },
    unloaded: { color: 'text-slate-500 bg-slate-50 dark:bg-slate-500/10 border-slate-100 dark:border-slate-500/20', icon: Play }
  };

  const StatusIcon = statusInfo[plugin.status].icon;

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      whileHover={{ y: -4 }}
      className="bg-white dark:bg-slate-900 rounded-3xl border border-slate-200 dark:border-slate-800 overflow-hidden shadow-sm hover:shadow-md transition-all flex flex-col"
    >
      <div className="p-6 flex-1 space-y-4">
        {/* Title & Status */}
        <div className="flex items-start gap-4">
          <div className="p-3 bg-blue-500/10 text-blue-500 rounded-2xl shrink-0">
            <Package size={24} />
          </div>
          <div className="flex-1 min-w-0">
            <div className="flex items-start justify-between gap-3">
              <h3 className="text-xl font-bold text-slate-900 dark:text-white line-clamp-1">
                {plugin.name}
              </h3>
              <div
                className={`inline-flex items-center justify-center gap-1.5 px-3 py-1 rounded-full text-xs font-bold border shrink-0 w-24 text-center ${statusInfo[plugin.status].color}`}
              >
                <StatusIcon size={14} />
                <span className="truncate">{t(`plugins.${plugin.status}`)}</span>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2 mt-2">
              <span className="text-xs font-mono text-slate-500 uppercase">{plugin.id}</span>
              <span className="text-slate-300 dark:text-slate-700">•</span>
              <span className="text-xs font-semibold text-blue-600 dark:text-blue-400">v{plugin.version}</span>
              {hasUpdate && (
                <span className="flex items-center gap-1 text-[10px] bg-amber-100 dark:bg-amber-900/30 text-amber-600 dark:text-amber-400 px-2 py-0.5 rounded-full font-bold">
                  <ArrowUpCircle size={10} />
                  {plugin.version_latest}
                </span>
              )}
            </div>
          </div>
        </div>

        {/* Description */}
        <p className="text-sm text-slate-600 dark:text-slate-400 leading-relaxed line-clamp-2 h-10">
          {getLocalizedDescription(plugin.description) || t('plugins.no_description')}
        </p>

        {/* Metadata Tags */}
        <div className="flex flex-wrap gap-2">
          <div className="flex items-center gap-1.5 px-2.5 py-1 bg-slate-50 dark:bg-slate-800 text-slate-500 dark:text-slate-400 rounded-lg text-xs">
            <Shield size={14} />
            {plugin.github && plugin.github !== 'None' && plugin.github.trim() !== '' && plugin.author ? (
              <a
                href={plugin.github}
                target="_blank"
                rel="noopener noreferrer"
                className="hover:text-blue-600 dark:hover:text-blue-400 hover:underline underline-offset-2"
              >
                {plugin.author}
              </a>
            ) : (
              plugin.author || t('common.unknown')
            )}
          </div>
          {plugin.github && plugin.github !== 'None' && plugin.github.trim() !== '' && (
            <a
              href={plugin.github}
              target="_blank"
              rel="noopener noreferrer"
              className="flex items-center gap-1.5 px-2.5 py-1 bg-slate-50 dark:bg-slate-800 text-slate-500 dark:text-slate-400 rounded-lg text-xs hover:text-blue-500 dark:hover:text-blue-400 transition-colors"
            >
              <Github size={14} />
              GitHub
            </a>
          )}
          {plugin.repository && (
            <div className={`flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs ${plugin.repository.is_official
              ? 'bg-blue-50 dark:bg-blue-900/20 text-blue-600 dark:text-blue-400'
              : 'bg-purple-50 dark:bg-purple-900/20 text-purple-600 dark:text-purple-400'
              }`}>
              <Download size={14} />
              {plugin.repository.name}
            </div>
          )}
          <div
            className={`flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs ${originInfo.tone}`}
            title={plugin.origin_label || undefined}
          >
            <OriginIcon size={14} />
            {t(`plugins.origin.${originStatus}`)}
            {plugin.origin_label && originStatus !== 'unknown' && (
              <span className="opacity-75">· {plugin.origin_label}</span>
            )}
          </div>
          {canBind && !isSelfWebUI && plugin.id !== 'pim_helper' && (
            <button
              onClick={() => onBind(plugin)}
              className="flex items-center gap-1 px-2.5 py-1 bg-slate-50 dark:bg-slate-800 text-slate-600 dark:text-slate-300 border border-slate-200 dark:border-slate-700 rounded-lg text-xs hover:text-blue-600 dark:hover:text-blue-400 transition-colors"
              title={t('plugins.origin.bind')}
            >
              <Link2 size={14} />
              {t('plugins.origin.bind')}
            </button>
          )}
        </div>
      </div>

      {/* Action Bar */}
      <div className="px-6 py-4 bg-slate-50/50 dark:bg-slate-900/50 border-t border-slate-100 dark:border-slate-800 flex items-center justify-between">
        {isSelfWebUI ? (
          <div className="text-xs text-slate-400 dark:text-slate-500 italic">
            {/* 保留占位，避免高度跳变 */}
            {t('plugins.msg.webui_operation_disabled')}
          </div>
        ) : (
          <>
            <div className="flex gap-2">
              <button
                onClick={() => onToggle(plugin)}
                className={`p-2 rounded-xl transition-all ${isLoaded
                  ? 'bg-rose-100 dark:bg-rose-900/20 text-rose-600 dark:text-rose-400 hover:bg-rose-200 text-sm font-semibold flex items-center gap-2 px-3'
                  : 'bg-emerald-100 dark:bg-emerald-900/20 text-emerald-600 dark:text-emerald-400 hover:bg-emerald-200 text-sm font-semibold flex items-center gap-2 px-3'
                  }`}
                title={isLoaded ? t('plugins.disable') : t('plugins.enable')}
              >
                {isLoaded ? <Square size={16} /> : <Play size={16} />}
                {isLoaded ? t('plugins.disable') : t('plugins.enable')}
              </button>
              <button
                onClick={() => onReload(plugin)}
                disabled={!isLoaded}
                className="p-2 bg-white dark:bg-slate-800 text-slate-600 dark:text-slate-400 border border-slate-200 dark:border-slate-700 rounded-xl hover:text-blue-500 hover:border-blue-200 dark:hover:border-blue-900/40 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
                title={t('plugins.reload')}
              >
                <RotateCw size={18} />
              </button>
              {plugin.config_file && (
                <button
                  onClick={() => onConfig(plugin)}
                  className="p-2 bg-white dark:bg-slate-800 text-slate-600 dark:text-slate-400 border border-slate-200 dark:border-slate-700 rounded-xl hover:text-blue-500 hover:border-blue-200 dark:hover:border-blue-900/40 transition-all"
                  title={t('plugins.config')}
                >
                  <Settings size={18} />
                </button>
              )}
              <button
                onClick={() => onVersions(plugin)}
                className="px-3 py-1.5 bg-blue-50 dark:bg-blue-900/20 text-blue-600 dark:text-blue-400 border border-blue-200 dark:border-blue-800/50 rounded-xl hover:bg-blue-100 dark:hover:bg-blue-900/30 transition-all"
                title={t('plugins.versions')}
              >
                <Tag size={14} />
              </button>
            </div>

            <div className="flex gap-2">
              {hasUpdate && (
                <button
                  onClick={() => onUpdate(plugin)}
                  className="px-4 py-2 bg-amber-500 hover:bg-amber-600 text-white text-xs font-bold rounded-xl transition-all shadow-lg shadow-amber-500/20 flex items-center gap-2"
                >
                  <ArrowUpCircle size={14} />
                  {t('plugins.update')}
                </button>
              )}
              <button
                onClick={() => onUninstall(plugin)}
                className="p-2 bg-white dark:bg-slate-800 text-rose-500 dark:text-rose-400 border border-slate-200 dark:border-slate-700 rounded-xl hover:bg-rose-50 dark:hover:bg-rose-900/20 hover:border-rose-200 dark:hover:border-rose-900/40 transition-all"
                title={t('plugins.uninstall')}
              >
                <Trash2 size={18} />
              </button>
            </div>
          </>
        )}
      </div>
    </motion.div>
  );
};

export default LocalPlugins;
