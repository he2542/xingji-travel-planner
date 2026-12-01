import json
import sqlite3
import uuid
import hashlib
from pathlib import Path
from contextlib import contextmanager
from .models import TravelRequest, TaskView, TaskMemory, CorrectionRecord, TERMINAL, now


class QueueFull(Exception):
    pass


class IdempotencyConflict(Exception):
    pass


class CorrectionConflict(Exception):
    pass


class Store:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self.connection() as db:
            db.executescript('''
              PRAGMA journal_mode=WAL;
              CREATE TABLE IF NOT EXISTS tasks(
                id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, request TEXT NOT NULL, result TEXT,
                nodes TEXT NOT NULL DEFAULT '{}', sources TEXT NOT NULL DEFAULT '[]',
                stats TEXT NOT NULL DEFAULT '{}', error TEXT, parent_id TEXT,
                idem TEXT UNIQUE, request_hash TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS events(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                node_id TEXT, attempt INTEGER NOT NULL, type TEXT NOT NULL,
                timestamp TEXT NOT NULL, data TEXT NOT NULL,
                FOREIGN KEY(task_id) REFERENCES tasks(id));
              CREATE INDEX IF NOT EXISTS events_task_seq ON events(task_id,seq);
              CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status,created_at);
              CREATE TABLE IF NOT EXISTS checkpoints(
                task_id TEXT PRIMARY KEY,
                state TEXT NOT NULL DEFAULT '{}',
                completed_nodes TEXT NOT NULL DEFAULT '[]',
                sources TEXT NOT NULL DEFAULT '[]',
                tool_cache TEXT NOT NULL DEFAULT '{}',
                stats TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL,
                FOREIGN KEY(task_id) REFERENCES tasks(id));
              CREATE TABLE IF NOT EXISTS task_memories(
                task_id TEXT PRIMARY KEY,
                memory TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL,
                FOREIGN KEY(task_id) REFERENCES tasks(id));
              PRAGMA user_version=3;
            ''')

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _event(self, db, task_id, event_type, data, node_id=None, attempt=1):
        db.execute('INSERT INTO events(task_id,node_id,attempt,type,timestamp,data) VALUES(?,?,?,?,?,?)',
                   (task_id, node_id, attempt, event_type, now(), json.dumps(data, ensure_ascii=False)))

    def create(self, request: TravelRequest, key: str, limit: int, parent_id=None):
        raw = request.model_dump_json()
        fingerprint = hashlib.sha256(raw.encode()).hexdigest()
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT id,request_hash FROM tasks WHERE idem=?', (key,)).fetchone()
            if row:
                if row['request_hash'] != fingerprint:
                    raise IdempotencyConflict()
                return self.get(row['id'])
            if db.execute("SELECT count(*) FROM tasks WHERE status='queued'").fetchone()[0] >= limit:
                raise QueueFull()
            task_id, timestamp = str(uuid.uuid4()), now()
            db.execute('INSERT INTO tasks(id,status,created_at,updated_at,request,idem,request_hash,parent_id) VALUES(?,?,?,?,?,?,?,?)',
                       (task_id, 'queued', timestamp, timestamp, raw, key, fingerprint, parent_id))
            self._event(db, task_id, 'task_queued', {'status': 'queued'})
        return self.get(task_id)

    @staticmethod
    def decode(row):
        if not row:
            raise KeyError('任务不存在')
        d = dict(row)
        for name in ('request', 'result', 'nodes', 'sources', 'stats'):
            d[name] = json.loads(d[name]) if d[name] else None
        return TaskView.model_validate(d)

    def get(self, task_id):
        with self.connection() as db:
            return self.decode(db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone())

    def listing(self, offset=0, limit=20):
        with self.connection() as db:
            total = db.execute('SELECT count(*) FROM tasks').fetchone()[0]
            rows = db.execute('SELECT * FROM tasks ORDER BY created_at DESC LIMIT ? OFFSET ?', (limit, offset)).fetchall()
        return {'items': [self.decode(r) for r in rows], 'total': total}

    def events(self, task_id, after=0, limit=500):
        with self.connection() as db:
            rows = db.execute('SELECT * FROM events WHERE task_id=? AND seq>? ORDER BY seq LIMIT ?', (task_id, after, limit)).fetchall()
        return [{**dict(r), 'data': json.loads(r['data'])} for r in rows]

    def summaries(self, offset=0, limit=20):
        with self.connection() as db:
            total=db.execute('SELECT count(*) FROM tasks').fetchone()[0]
            rows=db.execute('SELECT id,status,created_at,request FROM tasks ORDER BY created_at DESC LIMIT ? OFFSET ?', (limit,offset)).fetchall()
        return {'items':[{**dict(r),'request':json.loads(r['request'])} for r in rows], 'total':total}

    def emit(self, task_id, event_type, data, node_id=None, attempt=1, *, status=None,
             result=None, sources=None, stats=None, error=None, node_patch=None, checkpoint: dict | None = None):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            if not row:
                raise KeyError(task_id)
            nodes = json.loads(row['nodes'])
            if node_id and node_patch is not None:
                nodes[node_id] = {**nodes.get(node_id, {}), **node_patch, 'attempt': attempt}
            db.execute('UPDATE tasks SET status=?,updated_at=?,result=?,nodes=?,sources=?,stats=?,error=? WHERE id=?',
                       (status or row['status'], now(), json.dumps(result, ensure_ascii=False) if result is not None else row['result'],
                        json.dumps(nodes, ensure_ascii=False), json.dumps(sources, ensure_ascii=False) if sources is not None else row['sources'],
                        json.dumps(stats, ensure_ascii=False) if stats is not None else row['stats'], error if error is not None else row['error'], task_id))
            self._event(db, task_id, event_type, data, node_id, attempt)
            if checkpoint is not None:
                self._save_checkpoint(db, task_id, **checkpoint)

    def _save_checkpoint(self, db, task_id, *, state=None, completed_nodes=None,
                         sources=None, tool_cache=None, stats=None):
        fields = {k: json.dumps(v, ensure_ascii=False) for k, v in
                  dict(state=state, completed_nodes=completed_nodes, sources=sources,
                       tool_cache=tool_cache, stats=stats).items() if v is not None}
        fields['updated_at'] = now()
        columns = ','.join(fields)
        placeholders = ','.join('?' for _ in fields)
        updates = ','.join(f'{key}=excluded.{key}' for key in fields)
        db.execute(f'INSERT INTO checkpoints(task_id,{columns}) VALUES(?,{placeholders}) '
                   f'ON CONFLICT(task_id) DO UPDATE SET {updates}', (task_id, *fields.values()))

    def save_checkpoint(self, task_id, *, state=None, completed_nodes=None, sources=None,
                        tool_cache=None, stats=None):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self._save_checkpoint(db, task_id, state=state, completed_nodes=completed_nodes,
                                  sources=sources, tool_cache=tool_cache, stats=stats)

    def get_checkpoint(self, task_id) -> dict | None:
        with self.connection() as db:
            row = db.execute('SELECT * FROM checkpoints WHERE task_id=?', (task_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        for field in ('state', 'completed_nodes', 'sources', 'tool_cache', 'stats'):
            result[field] = json.loads(result[field])
        return result

    def get_memory(self, task_id) -> TaskMemory:
        with self.connection() as db:
            row = db.execute('SELECT memory FROM task_memories WHERE task_id=?', (task_id,)).fetchone()
        return TaskMemory.model_validate_json(row['memory']) if row else TaskMemory()

    def apply_correction(self, task_id, new_request: TravelRequest, memory: TaskMemory,
                         invalidated_nodes: list[str], changes: dict, message: str) -> TaskView:
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            if row['status'] not in TERMINAL:
                raise CorrectionConflict('只有已完成、部分完成或失败的任务可以更正')
            previous = db.execute('SELECT memory FROM task_memories WHERE task_id=?', (task_id,)).fetchone()
            current = TaskMemory.model_validate_json(previous['memory']) if previous else TaskMemory()
            if current.version != memory.version:
                raise CorrectionConflict('任务记忆已更新，请基于最新任务重试')
            invalid = set(invalidated_nodes) | {'validate'}
            nodes = json.loads(row['nodes'])
            preserved = [node for node in nodes if node not in invalid]
            for node in invalid:
                if node in nodes:
                    nodes[node] = {'status': 'pending'}
            updated_memory = memory.model_copy(deep=True)
            updated_memory.version += 1
            updated_memory.history.append(CorrectionRecord(
                version=updated_memory.version, message=message, changes=changes,
                invalidated_nodes=invalidated_nodes, preserved_nodes=preserved, created_at=now()))
            raw, timestamp = new_request.model_dump_json(), now()
            db.execute("UPDATE tasks SET request=?,request_hash=?,status='queued',error=NULL,"
                       "result=NULL,nodes=?,updated_at=? WHERE id=?",
                       (raw, hashlib.sha256(raw.encode()).hexdigest(), json.dumps(nodes, ensure_ascii=False), timestamp, task_id))
            db.execute('INSERT INTO task_memories(task_id,memory,updated_at) VALUES(?,?,?) '
                       'ON CONFLICT(task_id) DO UPDATE SET memory=excluded.memory,updated_at=excluded.updated_at',
                       (task_id, updated_memory.model_dump_json(), timestamp))
            cp = db.execute('SELECT * FROM checkpoints WHERE task_id=?', (task_id,)).fetchone()
            if cp:
                state = json.loads(cp['state'])
                state['outputs'] = {k: v for k, v in state.get('outputs', {}).items() if k not in invalid}
                if invalid & {'itinerary', 'repair'}:
                    state.pop('result', None)
                    state.pop('errors', None)
                    state.update(repaired=False, checks=0)
                self._save_checkpoint(db, task_id, state=state,
                                      completed_nodes=[n for n in json.loads(cp['completed_nodes']) if n not in invalid])
            self._event(db, task_id, 'memory_updated', updated_memory.history[-1].model_dump(mode='json'))
        return self.get(task_id)

    def resume(self, task_id):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT status FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            if row['status'] != 'failed':
                raise ValueError('只有失败任务可以断点恢复')
            if not db.execute('SELECT 1 FROM checkpoints WHERE task_id=?', (task_id,)).fetchone():
                raise ValueError('任务没有检查点')
            db.execute("UPDATE tasks SET status='queued',error=NULL,updated_at=? WHERE id=?", (now(), task_id))
            self._event(db, task_id, 'task_resumed_queued', {'status': 'queued'})
        return self.get(task_id)

    def next_queued(self):
        with self.connection() as db:
            row = db.execute("SELECT id FROM tasks WHERE status='queued' ORDER BY created_at LIMIT 1").fetchone()
            return row['id'] if row else None

    def recover(self):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute("SELECT id,nodes FROM tasks WHERE status='running'").fetchall()
            for row in rows:
                nodes = json.loads(row['nodes'])
                cp = db.execute('SELECT completed_nodes,tool_cache FROM checkpoints WHERE task_id=?', (row['id'],)).fetchone()
                if cp and (json.loads(cp['completed_nodes']) or json.loads(cp['tool_cache'])):
                    for node in nodes.values():
                        if node.get('status') == 'running':
                            node.update(status='interrupted')
                    db.execute("UPDATE tasks SET status='queued',error=NULL,nodes=?,updated_at=? WHERE id=?",
                               (json.dumps(nodes, ensure_ascii=False), now(), row['id']))
                    self._event(db, row['id'], 'task_recovered',
                                {'status': 'queued', 'completed_nodes': json.loads(cp['completed_nodes'])})
                    continue
                for node in nodes.values():
                    if node.get('status') == 'running':
                        node.update(status='failed', error='服务重启导致任务中断')
                db.execute("UPDATE tasks SET status='failed',error=?,nodes=?,updated_at=? WHERE id=?",
                           ('服务重启导致任务中断，可手动重试', json.dumps(nodes, ensure_ascii=False), now(), row['id']))
                self._event(db, row['id'], 'task_failed', {'status': 'failed', 'error': '服务重启导致任务中断'})
