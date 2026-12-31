"""M5 任务快照、事件、写前记录与单写入者代次持久化（SQLite）。"""

import copy
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .contract import (
    CONFIRMATION_PATTERN,
    IDEMPOTENCY_PATTERN,
    PLAN_ACTIONS,
    PLAN_ID_PATTERN,
    PLUGIN_ID_PATTERN,
    SAFE_NAME_PATTERN,
    TASK_ACTIVE_STATUSES,
    TASK_ID_PATTERN,
    TASK_STATUSES,
    TASK_TERMINAL_STATUSES,
    TASK_TX_PATTERN,
    normalize_task_events,
    normalize_task_snapshot,
)
from .inventory import is_link
from .state_db import (PimDatabase, PimStateError, bump_revision, domain_version,
                       ensure_domain_version, get_revision, is_read_only)

TASK_STORE_VERSION = 1
WRITER_STATE_VERSION = 1
TX_STATES = ('recorded', 'applying', 'applied', 'verifying', 'committed', 'rolling_back',
             'rolled_back', 'cancelled', 'recovery_required', 'resolved')
MAX_TASKS = 256
MAX_EVENTS = 512
MAX_TRANSACTIONS = 128
MAX_BYTES = 8 << 20
MAX_WRITER_BYTES = 65536


class TaskStoreError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _is_link(path):
    try:
        return is_link(path)
    except FileNotFoundError:
        return False


def _ensure_directory(path):
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError('unsafe_directory')
    if not path.parent.is_dir():
        if path.parent == path:
            raise ValueError('unsafe_directory')
        _ensure_directory(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)
    if is_link(path) or not path.is_dir():
        raise ValueError('unsafe_directory')


@contextmanager
def _file_lock(path, *, timeout=10.0, code='state_unavailable'):
    if _is_link(path):
        raise TaskStoreError(code)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        if os.name == 'nt':
            import msvcrt
            deadline = time.monotonic() + timeout
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TaskStoreError(code) from None
                    time.sleep(0.02)
        else:
            import fcntl
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TaskStoreError(code) from None
                    time.sleep(0.02)
        yield
    finally:
        os.close(fd)


_lock_state = threading.local()


@contextmanager
def snapshot_lock(root, *, timeout=10.0):
    """读取插件/状态文件前与写入者互斥，避免 Windows 上替换文件时被读取句柄占用。"""
    if root is None:
        yield
        return
    root = Path(root)
    if not root.is_dir():
        yield
        return
    lock_path = root / 'writer.lock'
    try:
        key = os.path.normcase(os.path.abspath(lock_path))
    except OSError:
        key = str(lock_path)
    held = getattr(_lock_state, 'held', None)
    if held is None:
        held = set()
        _lock_state.held = held
    if key in held:
        yield
        return
    with _file_lock(lock_path, timeout=timeout, code='writer_busy'):
        held.add(key)
        try:
            yield
        finally:
            held.discard(key)


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('ambiguous_fields')
    return result


def _valid_transaction(tx_id, value):
    if not isinstance(value, dict) or not isinstance(tx_id, str) or not TASK_TX_PATTERN.fullmatch(tx_id):
        return False
    if value.get('tx_id') != tx_id:
        return False
    if (not isinstance(value.get('task_id'), str) or not TASK_ID_PATTERN.fullmatch(value['task_id'])
            or not isinstance(value.get('plan_id'), str) or not PLAN_ID_PATTERN.fullmatch(value['plan_id'])
            or not isinstance(value.get('confirmation'), str)
            or not CONFIRMATION_PATTERN.fullmatch(value['confirmation'])
            or value.get('action') not in PLAN_ACTIONS
            or not isinstance(value.get('plugin_id'), str)
            or not PLUGIN_ID_PATTERN.fullmatch(value['plugin_id'])
            or value.get('state') not in TX_STATES
            or type(value.get('created_at')) is not int or value['created_at'] < 0
            or type(value.get('updated_at')) is not int or value['updated_at'] < value['created_at']):
        return False
    committed_at = value.get('committed_at')
    if committed_at is not None and (type(committed_at) is not int or committed_at < 0):
        return False
    entries = value.get('entries')
    if not isinstance(entries, list) or len(entries) > 128:
        return False
    for entry in entries:
        if (not isinstance(entry, dict) or type(entry.get('index')) is not int or entry['index'] < 0
                or not isinstance(entry.get('plugin_id'), str)
                or not PLUGIN_ID_PATTERN.fullmatch(entry['plugin_id'])
                or not isinstance(entry.get('action'), str)
                or entry['action'] not in ('install', 'replace', 'downgrade', 'disable', 'enable',
                                           'quarantine', 'reload')
                or not isinstance(entry.get('status'), str)
                or entry['status'] not in ('pending', 'applying', 'done', 'failed', 'rolled_back',
                                           'compensated', 'uncertain')
                or not isinstance(entry.get('target_path'), str)
                or not 1 <= len(entry['target_path']) <= 1024):
            return False
    for name in ('stop_order', 'start_order'):
        rows = value.get(name, [])
        if not isinstance(rows, list) or len(rows) > 128 or any(
                not isinstance(item, str) or not PLUGIN_ID_PATTERN.fullmatch(item) for item in rows):
            return False
    runtime = value.get('runtime', [])
    if not isinstance(runtime, list) or len(runtime) > 256:
        return False
    original = value.get('original_loaded', {})
    if not isinstance(original, dict) or len(original) > 128:
        return False
    resolution = value.get('resolution')
    if resolution is not None:
        if (not isinstance(resolution, dict)
                or set(resolution) != {'action', 'approver', 'resolved_at',
                                       'idempotency_key', 'request_digest'}
                or resolution.get('action') not in ('mark_resolved', 'cleanup_only', 'cancel_unchanged')
                or not isinstance(resolution.get('approver'), str)
                or not 1 <= len(resolution['approver']) <= 128
                or not resolution['approver'].isprintable()
                or type(resolution.get('resolved_at')) is not int or resolution['resolved_at'] < 0
                or not isinstance(resolution.get('idempotency_key'), str)
                or not IDEMPOTENCY_PATTERN.fullmatch(resolution['idempotency_key'])
                or not isinstance(resolution.get('request_digest'), str)
                or not CONFIRMATION_PATTERN.fullmatch(resolution['request_digest'])):
            return False
    return True


class TaskStore:
    def __init__(self, root, *, clock=time.time, max_tasks=MAX_TASKS, max_events=MAX_EVENTS,
                 max_transactions=MAX_TRANSACTIONS, max_bytes=MAX_BYTES):
        root = Path(root)
        _ensure_directory(root)
        self.root = root
        self.clock = clock
        self.max_tasks = max_tasks
        self.max_events = max_events
        self.max_transactions = max_transactions
        self.max_bytes = max_bytes
        try:
            self.db = PimDatabase(root)
        except PimStateError:
            raise TaskStoreError('state_unavailable') from None
        self.path = self.db.db_path
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._revision = None
        self._tasks = {}
        self._cancel = {}
        self._events = {}
        self._transactions = {}
        self._read_only = False
        self._unsupported = False
        with self._lock:
            self._load()

    def _load_conn(self, conn):
        version = domain_version(conn, 'tasks')
        unsupported = version is None or version > TASK_STORE_VERSION
        read_only = is_read_only(conn, 'tasks', TASK_STORE_VERSION)
        tasks, cancel, events, transactions = {}, {}, {}, {}
        valid = False
        try:
            task_rows = conn.execute(
                'SELECT task_id, snapshot_json, cancel_requested FROM pim_tasks').fetchall()
            event_rows = conn.execute(
                'SELECT task_id, seq, event_json FROM pim_task_events '
                'ORDER BY task_id, seq').fetchall()
            tx_rows = conn.execute('SELECT tx_id, tx_json FROM pim_transactions').fetchall()
            valid = (len(task_rows) <= self.max_tasks
                     and len(tx_rows) <= self.max_transactions)
            total = 0
            if valid:
                for row in task_rows:
                    text = row['snapshot_json']
                    if not isinstance(text, str):
                        valid = False
                        break
                    total += len(text)
                    if total > self.max_bytes:
                        valid = False
                        break
                    value = json.loads(text, object_pairs_hook=_unique_object)
                    task_id = row['task_id']
                    if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
                        valid = False
                        break
                    snapshot = normalize_task_snapshot(value)
                    if snapshot['task_id'] != task_id:
                        valid = False
                        break
                    tasks[task_id] = snapshot
                    cancel[task_id] = (row['cancel_requested'] == 1
                                       or value.get('cancel_requested') is True)
            if valid:
                grouped = {}
                for row in event_rows:
                    task_id = row['task_id']
                    if task_id not in tasks:
                        valid = False
                        break
                    rows = grouped.setdefault(task_id, [])
                    if len(rows) >= self.max_events:
                        valid = False
                        break
                    text = row['event_json']
                    if not isinstance(text, str):
                        valid = False
                        break
                    total += len(text)
                    if total > self.max_bytes:
                        valid = False
                        break
                    event = json.loads(text, object_pairs_hook=_unique_object)
                    if not isinstance(event, dict) or event.get('seq') != row['seq']:
                        valid = False
                        break
                    rows.append(event)
                if valid:
                    for task_id, rows in grouped.items():
                        events[task_id] = normalize_task_events(rows)
            if valid:
                for row in tx_rows:
                    text = row['tx_json']
                    if not isinstance(text, str):
                        valid = False
                        break
                    total += len(text)
                    if total > self.max_bytes:
                        valid = False
                        break
                    value = json.loads(text, object_pairs_hook=_unique_object)
                    tx_id = row['tx_id']
                    if not _valid_transaction(tx_id, value):
                        valid = False
                        break
                    transactions[tx_id] = copy.deepcopy(value)
        except (ValueError, TypeError, UnicodeDecodeError, sqlite3.Error):
            valid = False
        self._revision = get_revision(conn, 'tasks')
        if unsupported:
            self._read_only = True
            self._unsupported = True
            if valid:
                self._tasks, self._cancel = tasks, cancel
                self._events, self._transactions = events, transactions
            else:
                self._tasks, self._cancel, self._events, self._transactions = {}, {}, {}, {}
            return
        if not valid:
            self._tasks, self._cancel, self._events, self._transactions = {}, {}, {}, {}
            self._read_only = True
            self._unsupported = False
            return
        self._tasks, self._cancel = tasks, cancel
        self._events, self._transactions = events, transactions
        self._read_only = read_only
        self._unsupported = read_only

    def _load(self):
        try:
            with self.db.read() as conn:
                self._load_conn(conn)
        except (PimStateError, sqlite3.Error, OSError):
            self._tasks, self._cancel, self._events, self._transactions = {}, {}, {}, {}
            self._read_only = True
            self._unsupported = False
            self._revision = None

    def _refresh(self):
        try:
            with self.db.read() as conn:
                revision = get_revision(conn, 'tasks')
        except (PimStateError, sqlite3.Error, OSError):
            return
        if revision != self._revision:
            self._load()

    @property
    def read_only(self):
        with self._lock:
            self._refresh()
            return self._read_only

    def _write_conn(self, conn, tasks, cancel, events, transactions):
        task_rows = []
        total = 0
        for task_id, task in tasks.items():
            payload = {**task, 'cancel_requested': bool(cancel.get(task_id, False))}
            encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'),
                                 ensure_ascii=True)
            total += len(encoded)
            task_rows.append((task_id, encoded, 1 if cancel.get(task_id) else 0,
                              task['started_at'], task.get('finished_at'), task['stage']))
        event_rows = []
        for task_id, rows in events.items():
            for row in rows:
                encoded = json.dumps(row, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=True)
                total += len(encoded)
                event_rows.append((task_id, row['seq'], encoded))
        tx_rows = []
        for tx_id, tx in transactions.items():
            encoded = json.dumps(tx, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
            total += len(encoded)
            tx_rows.append((tx_id, encoded, tx['state'], tx.get('updated_at', 0)))
        if total > self.max_bytes:
            raise TaskStoreError('task_store_limit')
        conn.execute('DELETE FROM pim_task_events')
        conn.execute('DELETE FROM pim_tasks')
        conn.execute('DELETE FROM pim_transactions')
        if task_rows:
            conn.executemany(
                'INSERT INTO pim_tasks(task_id, snapshot_json, cancel_requested, '
                'started_at, finished_at, stage) VALUES(?, ?, ?, ?, ?, ?)', task_rows)
        if event_rows:
            conn.executemany(
                'INSERT INTO pim_task_events(task_id, seq, event_json) VALUES(?, ?, ?)',
                event_rows)
        if tx_rows:
            conn.executemany(
                'INSERT INTO pim_transactions(tx_id, tx_json, state, updated_at) '
                'VALUES(?, ?, ?, ?)', tx_rows)
        ensure_domain_version(conn, 'tasks', TASK_STORE_VERSION)
        bump_revision(conn, 'tasks')
        self._tasks, self._cancel = tasks, cancel
        self._events, self._transactions = events, transactions
        self._read_only = False
        self._unsupported = False
        self._revision = get_revision(conn, 'tasks')
        self._cond.notify_all()

    def _mutate(self, mutator, *, use_cond=False, skip_if_read_only=False):
        lock = self._cond if use_cond else self._lock
        with lock:
            def action(conn):
                self._load_conn(conn)
                if self._read_only:
                    if skip_if_read_only:
                        return None
                    raise TaskStoreError('state_version_unsupported' if self._unsupported
                                         else 'state_unavailable')
                return mutator(conn)

            try:
                return self.db.run_write(action)
            except TaskStoreError:
                raise
            except PimStateError:
                raise TaskStoreError('state_unavailable') from None
            except sqlite3.Error:
                raise TaskStoreError('state_unavailable') from None

    @staticmethod
    def _append_event(task, events, *, code, at, stage=None, plugin_id=None, item_index=None,
                      progress=None):
        seq = task['event_seq'] + 1
        event = {'seq': seq, 'at': int(at), 'stage': stage or task['stage'], 'code': code}
        if plugin_id is not None:
            event['plugin_id'] = plugin_id
        if item_index is not None:
            event['item_index'] = item_index
        if progress is not None:
            event['progress'] = progress
        events.append(event)
        task['event_seq'] = seq
        task['updated_at'] = max(task.get('updated_at', 0), int(at))
        return event

    def _prune(self, tasks, cancel, events, transactions):
        if len(tasks) > self.max_tasks:
            removable = sorted(
                ((task_id, task) for task_id, task in tasks.items()
                 if task['stage'] in TASK_TERMINAL_STATUSES and task['stage'] != 'recovery_required'),
                key=lambda pair: (pair[1].get('finished_at') or pair[1]['started_at'], pair[0]))
            for task_id, _ in removable[:len(tasks) - self.max_tasks]:
                del tasks[task_id]
                cancel.pop(task_id, None)
                events.pop(task_id, None)
        if len(tasks) > self.max_tasks:
            raise TaskStoreError('task_store_limit')
        if len(transactions) > self.max_transactions:
            finished = sorted(
                ((tx_id, tx) for tx_id, tx in transactions.items()
                 if tx['state'] in ('committed', 'rolled_back', 'cancelled', 'resolved')),
                key=lambda pair: (pair[1].get('updated_at', 0), pair[0]))
            for tx_id, _ in finished[:len(transactions) - self.max_transactions]:
                del transactions[tx_id]

    def create_task(self, snapshot, *, event=None, events=None):
        try:
            normalized = normalize_task_snapshot(snapshot)
        except ValueError:
            raise TaskStoreError('invalid_task') from None
        if not self.root.is_dir():
            raise TaskStoreError('state_unavailable')

        def mutate(conn):
            task_id = normalized['task_id']
            if task_id in self._tasks:
                raise TaskStoreError('invalid_task')
            tasks = dict(self._tasks)
            cancel = dict(self._cancel)
            all_events = {key: list(value) for key, value in self._events.items()}
            transactions = dict(self._transactions)
            tasks[task_id] = normalized
            cancel[task_id] = False
            rows = []
            if events:
                rows = normalize_task_events(events)
            if event is not None:
                self._append_event(normalized, rows, **event)
            if rows and rows[-1]['seq'] != normalized['event_seq']:
                raise TaskStoreError('invalid_task')
            all_events[task_id] = rows[-self.max_events:]
            self._prune(tasks, cancel, all_events, transactions)
            self._write_conn(conn, tasks, cancel, all_events, transactions)
            return copy.deepcopy(normalized)

        return self._mutate(mutate)

    def get_task(self, task_id):
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            return None
        with self._lock:
            self._refresh()
            task = self._tasks.get(task_id)
            return copy.deepcopy(task) if task is not None else None

    def is_cancel_requested(self, task_id):
        with self._lock:
            self._refresh()
            return self._cancel.get(task_id) is True

    def get_events(self, task_id, after_seq=0, limit=50):
        if (not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id)
                or type(after_seq) is not int or after_seq < 0
                or type(limit) is not int or not 1 <= limit <= 200):
            return []
        with self._lock:
            self._refresh()
            rows = self._events.get(task_id, [])
            return copy.deepcopy([row for row in rows if row['seq'] > after_seq][:limit])

    def wait_events(self, task_id, after_seq=0, limit=50, timeout=0.0, *, stop_event=None,
                    poll_interval=0.1):
        """等待新事件、终态或超时；不阻塞 FastAPI 事件循环，由调用方放在工作线程中。"""
        if (not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id)
                or type(after_seq) is not int or after_seq < 0
                or type(limit) is not int or not 1 <= limit <= 200
                or type(timeout) not in (int, float) or timeout < 0):
            return None
        deadline = time.monotonic() + float(timeout)
        while True:
            with self._cond:
                self._refresh()
                task = self._tasks.get(task_id)
                if task is None:
                    return None
                rows = copy.deepcopy([row for row in self._events.get(task_id, [])
                                      if row['seq'] > after_seq][:limit])
                snapshot = copy.deepcopy(task)
                if rows:
                    state = 'terminal' if task['stage'] in TASK_TERMINAL_STATUSES else 'events'
                    return snapshot, rows, state
                if task['stage'] in TASK_TERMINAL_STATUSES:
                    return snapshot, [], 'terminal'
                if timeout <= 0 or (stop_event is not None and stop_event.is_set()):
                    return snapshot, [], 'timeout'
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return snapshot, [], 'timeout'
                wait_for = min(poll_interval, remaining)
                if stop_event is not None:
                    wait_for = min(wait_for, 0.05)
                self._cond.wait(wait_for)
                if stop_event is not None and stop_event.is_set():
                    return snapshot, [], 'timeout'

    def all_tasks(self):
        with self._lock:
            self._refresh()
            return copy.deepcopy(list(self._tasks.values()))

    def active_count(self):
        return sum(1 for task in self.all_tasks() if task['stage'] in TASK_ACTIVE_STATUSES)

    def has_recovery_required(self):
        with self._lock:
            self._refresh()
            return (any(task['stage'] == 'recovery_required' for task in self._tasks.values())
                    or any(tx.get('state') == 'recovery_required'
                           for tx in self._transactions.values()))

    def queued_tasks(self, instance_id):
        tasks = [task for task in self.all_tasks()
                 if task['stage'] == 'queued' and task['executor']['instance_id'] == instance_id]
        tasks.sort(key=lambda task: (task['started_at'], task['task_id']))
        return tasks

    def begin_preparing(self, task_id, instance_id, now):
        def mutate(conn):
            task = self._tasks.get(task_id)
            if task is None:
                return None
            if task['stage'] != 'queued' or task['executor']['instance_id'] != instance_id:
                return None
            tasks, cancel = dict(self._tasks), dict(self._cancel)
            events = {key: list(value) for key, value in self._events.items()}
            transactions = dict(self._transactions)
            updated = copy.deepcopy(task)
            rows = events.setdefault(task_id, [])
            if cancel.get(task_id):
                updated['stage'] = 'cancelled'
                updated['finished_at'] = int(now)
                updated['updated_at'] = int(now)
                self._append_event(updated, rows, code='cancelled', at=now, stage='cancelled')
                tasks[task_id] = updated
                events[task_id] = rows[-self.max_events:]
                self._write_conn(conn, tasks, cancel, events, transactions)
                return None
            updated['stage'] = 'preparing'
            updated['updated_at'] = int(now)
            self._append_event(updated, rows, code='preparing', at=now, stage='preparing')
            tasks[task_id] = updated
            events[task_id] = rows[-self.max_events:]
            self._write_conn(conn, tasks, cancel, events, transactions)
            return copy.deepcopy(updated)

        return self._mutate(mutate)

    def update_task(self, task_id, mutator, *, now, event=None):
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            raise TaskStoreError('invalid_task')

        def mutate(conn):
            task = self._tasks.get(task_id)
            if task is None:
                return None
            if task['stage'] in TASK_TERMINAL_STATUSES:
                raise TaskStoreError('task_terminal')
            tasks, cancel = dict(self._tasks), dict(self._cancel)
            events = {key: list(value) for key, value in self._events.items()}
            transactions = dict(self._transactions)
            updated = copy.deepcopy(task)
            result = mutator(updated)
            if isinstance(result, dict):
                for key, value in result.items():
                    if key in ('task_id', 'plan_id', 'action', 'plugin_id', 'executor', 'started_at'):
                        continue
                    updated[key] = copy.deepcopy(value)
            updated['updated_at'] = max(updated.get('updated_at', 0), int(now))
            if updated['stage'] in TASK_TERMINAL_STATUSES:
                if updated.get('finished_at') is None:
                    updated['finished_at'] = int(now)
            else:
                updated['finished_at'] = None
            try:
                updated = normalize_task_snapshot(updated)
            except ValueError:
                raise TaskStoreError('invalid_task') from None
            rows = events.setdefault(task_id, [])
            if event is not None:
                payload = dict(event)
                payload.setdefault('at', now)
                self._append_event(updated, rows, **payload)
            tasks[task_id] = updated
            events[task_id] = rows[-self.max_events:]
            self._write_conn(conn, tasks, cancel, events, transactions)
            return copy.deepcopy(updated)

        return self._mutate(mutate)

    def checkpoint_cancel(self, task_id, now):
        """在未开始写入前观察取消请求；若已请求则原子转为 cancelled。"""
        def mutate(conn):
            task = self._tasks.get(task_id)
            if task is None:
                return None
            if task['stage'] in TASK_TERMINAL_STATUSES:
                return copy.deepcopy(task)
            if not self._cancel.get(task_id) or task['stage'] not in ('queued', 'preparing'):
                return copy.deepcopy(task)
            tasks, cancel = dict(self._tasks), dict(self._cancel)
            events = {key: list(value) for key, value in self._events.items()}
            transactions = dict(self._transactions)
            updated = copy.deepcopy(task)
            updated['stage'] = 'cancelled'
            updated['finished_at'] = int(now)
            updated['updated_at'] = int(now)
            rows = events.setdefault(task_id, [])
            self._append_event(updated, rows, code='cancelled', at=now, stage='cancelled')
            tasks[task_id] = updated
            events[task_id] = rows[-self.max_events:]
            self._write_conn(conn, tasks, cancel, events, transactions)
            return copy.deepcopy(updated)

        return self._mutate(mutate)

    def begin_applying(self, task_id, now):
        def mutate(conn):
            task = self._tasks.get(task_id)
            if task is None or task['stage'] != 'preparing':
                return None
            tasks, cancel = dict(self._tasks), dict(self._cancel)
            events = {key: list(value) for key, value in self._events.items()}
            transactions = dict(self._transactions)
            updated = copy.deepcopy(task)
            rows = events.setdefault(task_id, [])
            if cancel.get(task_id):
                updated['stage'] = 'cancelled'
                updated['finished_at'] = int(now)
                updated['updated_at'] = int(now)
                self._append_event(updated, rows, code='cancelled', at=now, stage='cancelled')
                tasks[task_id] = updated
                events[task_id] = rows[-self.max_events:]
                self._write_conn(conn, tasks, cancel, events, transactions)
                return None
            updated['stage'] = 'applying'
            updated['updated_at'] = int(now)
            self._append_event(updated, rows, code='applying', at=now, stage='applying')
            tasks[task_id] = updated
            events[task_id] = rows[-self.max_events:]
            self._write_conn(conn, tasks, cancel, events, transactions)
            return copy.deepcopy(updated)

        return self._mutate(mutate)

    def begin_applying_tx(self, task_id, tx, now):
        """原子检查取消请求并写入 applying 阶段与写前记录。"""
        tx_id = tx.get('tx_id') if isinstance(tx, dict) else None
        if not _valid_transaction(tx_id, tx):
            raise TaskStoreError('invalid_task')

        def mutate(conn):
            task = self._tasks.get(task_id)
            if task is None or task['stage'] != 'preparing':
                return None
            tasks, cancel = dict(self._tasks), dict(self._cancel)
            events = {key: list(value) for key, value in self._events.items()}
            transactions = dict(self._transactions)
            updated = copy.deepcopy(task)
            tx_copy = copy.deepcopy(tx)
            tx_copy['updated_at'] = max(tx_copy.get('updated_at', 0), int(now))
            rows = events.setdefault(task_id, [])
            if cancel.get(task_id):
                updated['stage'] = 'cancelled'
                updated['finished_at'] = int(now)
                updated['updated_at'] = int(now)
                tx_copy['state'] = 'cancelled'
                self._append_event(updated, rows, code='cancelled', at=now, stage='cancelled')
                tasks[task_id] = updated
                transactions[tx_id] = tx_copy
                events[task_id] = rows[-self.max_events:]
                self._write_conn(conn, tasks, cancel, events, transactions)
                return None
            updated['stage'] = 'applying'
            updated['updated_at'] = int(now)
            tx_copy['state'] = 'applying'
            self._append_event(updated, rows, code='applying', at=now, stage='applying')
            tasks[task_id] = updated
            transactions[tx_id] = tx_copy
            events[task_id] = rows[-self.max_events:]
            self._write_conn(conn, tasks, cancel, events, transactions)
            return copy.deepcopy(updated)

        return self._mutate(mutate)

    def request_cancel(self, task_id, now):
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            return {'error': 'task_not_found'}

        def mutate(conn):
            task = self._tasks.get(task_id)
            if task is None:
                return {'error': 'task_not_found'}
            if task['stage'] in TASK_TERMINAL_STATUSES:
                return {'error': 'task_terminal'}
            if task['stage'] in ('applying', 'verifying', 'rolling_back'):
                return {'error': 'task_not_cancellable'}
            if task['stage'] not in ('queued', 'preparing'):
                return {'error': 'task_not_cancellable'}
            tasks, cancel = dict(self._tasks), dict(self._cancel)
            events = {key: list(value) for key, value in self._events.items()}
            transactions = dict(self._transactions)
            updated = copy.deepcopy(task)
            rows = events.setdefault(task_id, [])
            cancel[task_id] = True
            if updated['stage'] == 'queued':
                updated['stage'] = 'cancelled'
                updated['finished_at'] = int(now)
                updated['updated_at'] = int(now)
                self._append_event(updated, rows, code='cancelled', at=now, stage='cancelled')
            else:
                updated['updated_at'] = int(now)
                self._append_event(updated, rows, code='cancel_requested', at=now,
                                   stage='preparing')
            tasks[task_id] = updated
            events[task_id] = rows[-self.max_events:]
            self._write_conn(conn, tasks, cancel, events, transactions)
            return {'task': copy.deepcopy(updated)}

        return self._mutate(mutate)

    def discard_task(self, task_id):
        """仅删除尚未开始且未入队的占位任务（受理失败时清理）。"""
        def mutate(conn):
            task = self._tasks.get(task_id)
            if task is None or task['stage'] != 'queued':
                return
            tasks, cancel = dict(self._tasks), dict(self._cancel)
            events = {key: list(value) for key, value in self._events.items()}
            transactions = dict(self._transactions)
            tasks.pop(task_id, None)
            cancel.pop(task_id, None)
            events.pop(task_id, None)
            self._write_conn(conn, tasks, cancel, events, transactions)

        return self._mutate(mutate, skip_if_read_only=True)

    def clear_history(self, task_ids=None):
        """清除已终结且不涉及待恢复事务的任务、事件与已完成事务。"""
        if task_ids is not None:
            if not isinstance(task_ids, (list, tuple, set, frozenset)):
                raise TaskStoreError('invalid_request')
            selected = set()
            for task_id in task_ids:
                if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
                    raise TaskStoreError('invalid_request')
                selected.add(task_id)
        else:
            selected = None

        def mutate(conn):
            tasks = dict(self._tasks)
            cancel = dict(self._cancel)
            events = {key: list(value) for key, value in self._events.items()}
            transactions = dict(self._transactions)
            by_task = {}
            for tx_id, tx in transactions.items():
                by_task.setdefault(tx.get('task_id'), []).append(tx_id)
            removed = []
            for task_id, task in self._tasks.items():
                if selected is not None and task_id not in selected:
                    continue
                if (task['stage'] not in TASK_TERMINAL_STATUSES
                        or task['stage'] == 'recovery_required'):
                    continue
                tx_ids = by_task.get(task_id, [])
                safe_states = {'rolled_back', 'cancelled', 'resolved'}
                if task['stage'] == 'succeeded':
                    safe_states.add('committed')
                if any(transactions[tx_id].get('state') not in safe_states for tx_id in tx_ids):
                    continue
                removed.append(task_id)
            if not removed:
                return {'cleared': 0}
            for task_id in removed:
                tasks.pop(task_id, None)
                cancel.pop(task_id, None)
                events.pop(task_id, None)
                for tx_id in by_task.get(task_id, []):
                    transactions.pop(tx_id, None)
            self._write_conn(conn, tasks, cancel, events, transactions)
            return {'cleared': len(removed)}

        return self._mutate(mutate)

    def save_transaction(self, tx):
        tx_id = tx.get('tx_id') if isinstance(tx, dict) else None
        if not _valid_transaction(tx_id, tx):
            raise TaskStoreError('invalid_task')

        def mutate(conn):
            transactions = dict(self._transactions)
            transactions[tx_id] = copy.deepcopy(tx)
            tasks, cancel = dict(self._tasks), dict(self._cancel)
            events = {key: list(value) for key, value in self._events.items()}
            self._prune(tasks, cancel, events, transactions)
            self._write_conn(conn, tasks, cancel, events, transactions)
            return copy.deepcopy(tx)

        return self._mutate(mutate)

    def update_with_transaction(self, task_id, tx, mutator, *, now, event=None):
        """同一状态库原子写入写前记录与任务结果（提交/回滚标记）。"""
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            raise TaskStoreError('invalid_task')
        tx_id = tx.get('tx_id') if isinstance(tx, dict) else None
        if not _valid_transaction(tx_id, tx):
            raise TaskStoreError('invalid_task')

        def mutate(conn):
            task = self._tasks.get(task_id)
            if task is None:
                return None
            if task['stage'] in TASK_TERMINAL_STATUSES:
                raise TaskStoreError('task_terminal')
            tasks, cancel = dict(self._tasks), dict(self._cancel)
            events = {key: list(value) for key, value in self._events.items()}
            transactions = dict(self._transactions)
            updated = copy.deepcopy(task)
            result = mutator(updated)
            if isinstance(result, dict):
                for key, value in result.items():
                    if key in ('task_id', 'plan_id', 'action', 'plugin_id', 'executor', 'started_at'):
                        continue
                    updated[key] = copy.deepcopy(value)
            updated['updated_at'] = max(updated.get('updated_at', 0), int(now))
            if updated['stage'] in TASK_TERMINAL_STATUSES:
                if updated.get('finished_at') is None:
                    updated['finished_at'] = int(now)
            else:
                updated['finished_at'] = None
            try:
                updated = normalize_task_snapshot(updated)
            except ValueError:
                raise TaskStoreError('invalid_task') from None
            rows = events.setdefault(task_id, [])
            if event is not None:
                payload = dict(event)
                payload.setdefault('at', now)
                self._append_event(updated, rows, **payload)
            tx_copy = copy.deepcopy(tx)
            transactions[tx_id] = tx_copy
            tasks[task_id] = updated
            events[task_id] = rows[-self.max_events:]
            self._prune(tasks, cancel, events, transactions)
            self._write_conn(conn, tasks, cancel, events, transactions)
            return copy.deepcopy(updated)

        return self._mutate(mutate)

    def add_warning(self, task_id, warning, now):
        """已提交/终态任务只追加收尾警告，不改变阶段或触发重装。"""
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            raise TaskStoreError('invalid_task')

        def mutate(conn):
            task = self._tasks.get(task_id)
            if task is None:
                return None
            tasks, cancel = dict(self._tasks), dict(self._cancel)
            events = {key: list(value) for key, value in self._events.items()}
            transactions = dict(self._transactions)
            updated = copy.deepcopy(task)
            warnings = list(updated.get('warnings') or [])
            if len(warnings) < 64:
                warnings.append(copy.deepcopy(warning))
            updated['warnings'] = warnings
            updated['updated_at'] = max(updated.get('updated_at', 0), int(now))
            try:
                updated = normalize_task_snapshot(updated)
            except ValueError:
                raise TaskStoreError('invalid_task') from None
            rows = events.setdefault(task_id, [])
            self._append_event(updated, rows, code='warning', at=now, stage=updated['stage'])
            tasks[task_id] = updated
            events[task_id] = rows[-self.max_events:]
            self._write_conn(conn, tasks, cancel, events, transactions)
            return copy.deepcopy(updated)

        return self._mutate(mutate)

    def get_transaction(self, tx_id):
        if not isinstance(tx_id, str) or not TASK_TX_PATTERN.fullmatch(tx_id):
            return None
        with self._lock:
            self._refresh()
            tx = self._transactions.get(tx_id)
            return copy.deepcopy(tx) if tx is not None else None

    def transactions(self):
        with self._lock:
            self._refresh()
            return copy.deepcopy(dict(self._transactions))

    def find_resolution(self, idempotency_key):
        if not isinstance(idempotency_key, str) or not IDEMPOTENCY_PATTERN.fullmatch(idempotency_key):
            return None
        with self._lock:
            self._refresh()
            for tx in self._transactions.values():
                resolution = tx.get('resolution')
                if isinstance(resolution, dict) and resolution.get('idempotency_key') == idempotency_key:
                    return copy.deepcopy(tx)
            return None

    def resolve_recovery(self, task_id, tx, mutator, *, now, event=None):
        """允许从 recovery_required 人工解除，并原子更新事务与任务；不删除证据目录。"""
        tx_id = tx.get('tx_id') if isinstance(tx, dict) else None
        if not _valid_transaction(tx_id, tx):
            raise TaskStoreError('invalid_task')
        if task_id is not None and (not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id)):
            raise TaskStoreError('invalid_task')

        def mutate(conn):
            tasks = dict(self._tasks)
            cancel = dict(self._cancel)
            events = {key: list(value) for key, value in self._events.items()}
            transactions = dict(self._transactions)
            tx_copy = copy.deepcopy(tx)
            tx_copy['updated_at'] = max(tx_copy.get('updated_at', 0), int(now))
            if not _valid_transaction(tx_id, tx_copy):
                raise TaskStoreError('invalid_task')
            transactions[tx_id] = tx_copy
            updated = None
            if task_id is not None:
                task = tasks.get(task_id)
                if task is None:
                    raise TaskStoreError('invalid_task')
                if task['stage'] != 'recovery_required' and tx_copy.get('resolution') is None:
                    raise TaskStoreError('task_terminal')
                updated = copy.deepcopy(task)
                result = mutator(updated)
                if isinstance(result, dict):
                    for key, value in result.items():
                        if key in ('task_id', 'plan_id', 'action', 'plugin_id', 'executor', 'started_at'):
                            continue
                        updated[key] = copy.deepcopy(value)
                updated['updated_at'] = max(updated.get('updated_at', 0), int(now))
                if updated['stage'] in TASK_TERMINAL_STATUSES:
                    if updated.get('finished_at') is None:
                        updated['finished_at'] = int(now)
                else:
                    updated['finished_at'] = None
                try:
                    updated = normalize_task_snapshot(updated)
                except ValueError:
                    raise TaskStoreError('invalid_task') from None
                rows = events.setdefault(task_id, [])
                if event is not None:
                    payload = dict(event)
                    payload.setdefault('at', now)
                    self._append_event(updated, rows, **payload)
                tasks[task_id] = updated
                events[task_id] = rows[-self.max_events:]
            self._prune(tasks, cancel, events, transactions)
            self._write_conn(conn, tasks, cancel, events, transactions)
            return copy.deepcopy(updated) if updated is not None else copy.deepcopy(tx_copy)

        return self._mutate(mutate, use_cond=True)

    def finish_transaction(self, tx_id, state, now):
        def mutate(conn):
            tx = self._transactions.get(tx_id)
            if tx is None:
                return None
            transactions = dict(self._transactions)
            updated = copy.deepcopy(tx)
            updated['state'] = state
            updated['updated_at'] = int(now)
            if state == 'committed':
                updated['committed_at'] = int(now)
            if not _valid_transaction(tx_id, updated):
                raise TaskStoreError('invalid_task')
            transactions[tx_id] = updated
            tasks, cancel = dict(self._tasks), dict(self._cancel)
            events = {key: list(value) for key, value in self._events.items()}
            self._write_conn(conn, tasks, cancel, events, transactions)
            return copy.deepcopy(updated)

        return self._mutate(mutate)


class WriterState:
    """实例间单写入者：系统文件锁 + SQLite 持久化代次，不依赖模块级变量。"""

    def __init__(self, root, *, clock=time.time):
        root = Path(root)
        _ensure_directory(root)
        self.root = root.resolve()
        self.clock = clock
        try:
            self.db = PimDatabase(self.root)
        except PimStateError:
            raise TaskStoreError('state_unavailable') from None
        self.path = self.db.db_path
        self.lock_path = self.root / 'writer.lock'

    def _read_conn(self, conn):
        if is_read_only(conn, 'writer', WRITER_STATE_VERSION):
            return None
        row = conn.execute(
            'SELECT generation, instance_id, provider, server_id, updated_at '
            'FROM pim_writer WHERE writer_id=1').fetchone()
        if row is None:
            return None
        raw = {'version': WRITER_STATE_VERSION, 'generation': row['generation'],
               'instance_id': row['instance_id'], 'provider': row['provider'],
               'server_id': row['server_id'], 'updated_at': row['updated_at']}
        if (type(raw['generation']) is not int or raw['generation'] < 0
                or not isinstance(raw['instance_id'], str)
                or not SAFE_NAME_PATTERN.fullmatch(raw['instance_id'])
                or raw['provider'] not in (None, 'embedded', 'external')
                or not isinstance(raw['server_id'], str)
                or not SAFE_NAME_PATTERN.fullmatch(raw['server_id'])
                or type(raw['updated_at']) is not int or raw['updated_at'] < 0):
            raise TaskStoreError('state_unavailable')
        return raw

    def _read(self):
        try:
            with self.db.read() as conn:
                return self._read_conn(conn)
        except (PimStateError, sqlite3.Error, OSError, TaskStoreError):
            return None

    def current(self):
        return self._read()

    def verify(self, instance_id, generation):
        current = self._read()
        return (current is not None and current['instance_id'] == instance_id
                and current['generation'] == generation)

    def claim_locked(self, instance_id, provider, server_id, now):
        """调用方已持有 file_lock 时提升持久化代次并写入本实例所有权。"""
        if (not isinstance(instance_id, str) or not SAFE_NAME_PATTERN.fullmatch(instance_id)
                or provider not in (None, 'embedded', 'external')
                or not isinstance(server_id, str) or not SAFE_NAME_PATTERN.fullmatch(server_id)
                or type(now) is not int or now < 0):
            raise TaskStoreError('invalid_request')

        def action(conn):
            if is_read_only(conn, 'writer', WRITER_STATE_VERSION):
                raise TaskStoreError('state_version_unsupported')
            current = self._read_conn(conn)
            generation = (current['generation'] + 1) if current is not None else 1
            conn.execute(
                'INSERT INTO pim_writer(writer_id, generation, instance_id, provider, '
                'server_id, updated_at) VALUES(1, ?, ?, ?, ?, ?) '
                'ON CONFLICT(writer_id) DO UPDATE SET generation=excluded.generation, '
                'instance_id=excluded.instance_id, provider=excluded.provider, '
                'server_id=excluded.server_id, updated_at=excluded.updated_at',
                (generation, instance_id, provider, server_id, now),
            )
            ensure_domain_version(conn, 'writer', WRITER_STATE_VERSION)
            bump_revision(conn, 'writer')
            return generation

        try:
            return self.db.run_write(action)
        except TaskStoreError:
            raise
        except PimStateError:
            raise TaskStoreError('state_unavailable') from None
        except sqlite3.Error:
            raise TaskStoreError('state_unavailable') from None

    def claim(self, instance_id, provider, server_id, now):
        with _file_lock(self.lock_path, timeout=5.0, code='writer_busy'):
            return self.claim_locked(instance_id, provider, server_id, now)

    @contextmanager
    def file_lock(self, *, timeout=10.0):
        with _file_lock(self.lock_path, timeout=timeout, code='writer_busy'):
            yield
