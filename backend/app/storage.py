import json
import sqlite3
import uuid
import hashlib
import hmac
import math
from pathlib import Path
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from .auth import default_username, hash_password, normalize_email
from .models import TravelRequest, TaskView, TaskMemory, CorrectionRecord, TERMINAL, now


class EmailExists(Exception):
    pass


class CodeCooldownError(Exception):
    def __init__(self, retry_after: int):
        self.retry_after = retry_after
        super().__init__('验证码发送过于频繁，请稍后重试')


class CodeDailyLimitError(Exception):
    pass


class InvalidVerificationCode(Exception):
    pass


class DailyLimitExceeded(Exception):
    pass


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
              BEGIN IMMEDIATE;
              CREATE TABLE IF NOT EXISTS users(
                id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, username TEXT NOT NULL,
                password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user',
                can_live INTEGER NOT NULL DEFAULT 0, is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS sessions(
                token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL, FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
              CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
              CREATE INDEX IF NOT EXISTS sessions_expires ON sessions(expires_at);
              CREATE TABLE IF NOT EXISTS email_codes(
                id TEXT PRIMARY KEY, email TEXT NOT NULL, purpose TEXT NOT NULL,
                code_hash TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                expires_at TEXT NOT NULL, consumed_at TEXT, created_at TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS email_codes_lookup ON email_codes(email, purpose, created_at DESC);
              CREATE INDEX IF NOT EXISTS email_codes_expiry ON email_codes(expires_at);
              CREATE TABLE IF NOT EXISTS expired_code_sends(
                id TEXT PRIMARY KEY, email TEXT NOT NULL, purpose TEXT NOT NULL, created_at TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS expired_sends_email ON expired_code_sends(email);
              CREATE INDEX IF NOT EXISTS expired_sends_created ON expired_code_sends(created_at);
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
            ''')
            if 'user_id' not in {row['name'] for row in db.execute('PRAGMA table_info(tasks)')}:
                db.execute('ALTER TABLE tasks ADD COLUMN user_id TEXT REFERENCES users(id)')
            db.execute('CREATE INDEX IF NOT EXISTS tasks_user_created ON tasks(user_id, created_at DESC)')
            db.execute('PRAGMA user_version=5')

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

    @staticmethod
    def _insert_user(db, email, password_hash, username, role, can_live):
        uid, timestamp = str(uuid.uuid4()), now()
        row = db.execute('''INSERT INTO users(id,email,username,password_hash,role,can_live,created_at,updated_at)
                            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(email) DO NOTHING RETURNING *''',
                         (uid, email, default_username(email, username), password_hash,
                          role, can_live, timestamp, timestamp)).fetchone()
        if not row:
            raise EmailExists()
        return dict(row)

    def bootstrap_accounts(self, settings):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')

            def ensure(email, password, name, role):
                if not email.strip() or not password.strip():
                    return None
                email = normalize_email(email)
                row = db.execute('SELECT id FROM users WHERE email=?', (email,)).fetchone()
                if not row:
                    return self._insert_user(db, email, hash_password(password), name, role, True)['id']
                if role == 'admin':
                    db.execute("""UPDATE users SET role='admin',can_live=1,is_active=1,updated_at=?
                                  WHERE id=? AND (role!='admin' OR can_live=0 OR is_active=0)""",
                               (now(), row['id']))
                else:
                    db.execute('UPDATE users SET can_live=1,updated_at=? WHERE id=? AND can_live=0', (now(), row['id']))
                return row['id']

            admin = ensure(settings.admin_email, settings.admin_password, settings.admin_name, 'admin')
            owner = ensure(settings.initial_user_email, settings.initial_user_password,
                           settings.initial_user_name, 'user')
            if not settings.initial_user_email.strip():
                owner = admin
            if owner:
                db.execute('UPDATE tasks SET user_id=? WHERE user_id IS NULL', (owner,))

    def create_user(self, email, password_hash, username, role='user', can_live=False) -> dict:
        with self.connection() as db:
            return self._insert_user(db, normalize_email(email), password_hash, username, role, can_live)

    def get_user_by_email(self, email):
        with self.connection() as db:
            row = db.execute('SELECT * FROM users WHERE email=?', (normalize_email(email),)).fetchone()
            return dict(row) if row else None

    def get_user_by_id(self, user_id):
        with self.connection() as db:
            row = db.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _users(db, user_id=None):
        where = 'WHERE u.id=?' if user_id is not None else ''
        rows = db.execute(f'''SELECT u.id,u.email,u.username,u.role,u.can_live,u.is_active,u.created_at,
                              count(t.id) AS task_count,
                              count(CASE WHEN date(t.created_at)=date('now')
                                    AND json_extract(t.request,'$.mode')='live' THEN 1 END) AS live_today_count
                              FROM users u LEFT JOIN tasks t ON t.user_id=u.id {where}
                              GROUP BY u.id ORDER BY u.created_at ASC''',
                          (user_id,) if user_id is not None else ())
        return [dict(row) for row in rows]

    def list_users(self):
        with self.connection() as db:
            return self._users(db)

    def update_user(self, user_id, *, can_live=None, is_active=None):
        with self.connection() as db:
            result = db.execute('''UPDATE users SET can_live=coalesce(?,can_live),
                                   is_active=coalesce(?,is_active),updated_at=? WHERE id=?''',
                                (can_live, is_active, now(), user_id))
            if not result.rowcount:
                raise KeyError('用户不存在')
            if is_active is not None and not is_active:
                db.execute('DELETE FROM sessions WHERE user_id=?', (user_id,))
            return self._users(db, user_id)[0]

    def create_session(self, user_id, token_hash, ttl_days):
        start = datetime.now(timezone.utc)
        expires = start + timedelta(days=ttl_days)
        with self.connection() as db:
            db.execute('DELETE FROM sessions WHERE expires_at<=?', (start.isoformat(),))
            result = db.execute('''INSERT INTO sessions(token_hash,user_id,created_at,expires_at)
                                   SELECT ?,id,?,? FROM users WHERE id=? AND is_active=1''',
                                (token_hash, start.isoformat(), expires.isoformat(), user_id))
            return result.rowcount == 1

    def get_session_user(self, token_hash):
        with self.connection() as db:
            row = db.execute('''SELECT u.id,u.email,u.username,u.role,u.can_live,u.is_active,u.created_at
                                FROM sessions s JOIN users u ON s.user_id=u.id
                                WHERE s.token_hash=? AND s.expires_at>? AND u.is_active=1''',
                             (token_hash, now())).fetchone()
            return dict(row) if row else None

    def delete_session(self, token_hash):
        with self.connection() as db:
            db.execute('DELETE FROM sessions WHERE token_hash=?', (token_hash,))

    def delete_user_sessions(self, user_id):
        with self.connection() as db:
            db.execute('DELETE FROM sessions WHERE user_id=?', (user_id,))

    def purge_expired_sessions(self):
        with self.connection() as db:
            return db.execute('DELETE FROM sessions WHERE expires_at<=?', (now(),)).rowcount

    @staticmethod
    def _purge_expired_codes(db, timestamp, cooldown_seconds):
        # Expiry must not reset the UTC daily quota or a longer resend cooldown.
        midnight = timestamp.replace(hour=0, minute=0, second=0, microsecond=0)
        cutoff = min(midnight, timestamp - timedelta(seconds=cooldown_seconds)).isoformat()
        db.execute('DELETE FROM expired_code_sends WHERE created_at<?', (cutoff,))
        db.execute('''INSERT INTO expired_code_sends(id,email,purpose,created_at)
                      SELECT id,email,purpose,created_at FROM email_codes
                      WHERE expires_at<=? AND created_at>=?''', (timestamp.isoformat(), cutoff))
        return db.execute('DELETE FROM email_codes WHERE expires_at<=?', (timestamp.isoformat(),)).rowcount

    def purge_expired_codes(self, cooldown_seconds=60):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            return self._purge_expired_codes(db, datetime.now(timezone.utc), cooldown_seconds)

    def issue_email_code(self, email, purpose, code_hash, *, ttl_seconds, cooldown_seconds, daily_limit) -> str:
        email = normalize_email(email)
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            start = datetime.now(timezone.utc)
            latest, sent = db.execute("""
                SELECT max(CASE WHEN purpose=? THEN created_at END),
                       count(CASE WHEN date(created_at)=date('now') THEN 1 END)
                FROM (SELECT purpose,created_at FROM email_codes WHERE email=?
                      UNION ALL SELECT purpose,created_at FROM expired_code_sends WHERE email=?)
            """, (purpose, email, email)).fetchone()
            if latest:
                elapsed = (start - datetime.fromisoformat(latest)).total_seconds()
                if elapsed < cooldown_seconds:
                    raise CodeCooldownError(retry_after=math.ceil(cooldown_seconds - elapsed))
            if sent >= daily_limit:
                raise CodeDailyLimitError()

            self._purge_expired_codes(db, start, cooldown_seconds)
            db.execute('''UPDATE email_codes SET consumed_at=?
                          WHERE email=? AND purpose=? AND consumed_at IS NULL''',
                       (start.isoformat(), email, purpose))
            code_id = str(uuid.uuid4())
            expires = start + timedelta(seconds=ttl_seconds)
            db.execute('''INSERT INTO email_codes(id,email,purpose,code_hash,expires_at,created_at)
                          VALUES(?,?,?,?,?,?)''',
                       (code_id, email, purpose, code_hash, expires.isoformat(), start.isoformat()))
            return code_id

    def revoke_email_code(self, code_id):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM email_codes WHERE id=?', (code_id,))
            db.execute('DELETE FROM expired_code_sends WHERE id=?', (code_id,))

    def verify_and_consume_email_code(self, email, purpose, code_hash, *, max_attempts) -> bool:
        email = normalize_email(email)
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            timestamp = now()
            row = db.execute('''SELECT * FROM email_codes
                                WHERE email=? AND purpose=? AND consumed_at IS NULL
                                ORDER BY created_at DESC LIMIT 1''', (email, purpose)).fetchone()
            if not row or row['expires_at'] <= timestamp or row['attempts'] >= max_attempts:
                raise InvalidVerificationCode('验证码无效或已过期，请重新获取')
            if hmac.compare_digest(row['code_hash'], code_hash):
                db.execute('UPDATE email_codes SET consumed_at=? WHERE id=?', (timestamp, row['id']))
                return True
            consumed = timestamp if row['attempts'] + 1 >= max_attempts else None
            db.execute('UPDATE email_codes SET attempts=attempts+1, consumed_at=? WHERE id=?',
                       (consumed, row['id']))
        # Raise after committing the failed attempt, otherwise connection() rolls it back.
        raise InvalidVerificationCode('验证码不正确')

    @staticmethod
    def _live_today(db, user_id):
        return db.execute("""SELECT count(*) FROM tasks WHERE user_id=? AND date(created_at)=date('now')
                             AND json_extract(request,'$.mode')='live'""", (user_id,)).fetchone()[0]

    def count_user_live_tasks_today(self, user_id) -> int:
        with self.connection() as db:
            return self._live_today(db, user_id)

    def _event(self, db, task_id, event_type, data, node_id=None, attempt=1):
        db.execute('INSERT INTO events(task_id,node_id,attempt,type,timestamp,data) VALUES(?,?,?,?,?,?)',
                   (task_id, node_id, attempt, event_type, now(), json.dumps(data, ensure_ascii=False)))

    def create(self, request: TravelRequest, key: str, limit: int, parent_id=None, user_id=None,
               *, live_daily_limit=None):
        raw = request.model_dump_json()
        fingerprint = hashlib.sha256(raw.encode()).hexdigest()
        if user_id is not None:
            key = f'{user_id}:{key}'
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM tasks WHERE idem=?', (key,)).fetchone()
            if row:
                if row['user_id'] != user_id or row['request_hash'] != fingerprint:
                    raise IdempotencyConflict()
                return self.decode(row)
            if user_id is not None and parent_id is not None:
                self._owned_row(db, parent_id, user_id)
            if user_id is not None and request.mode == 'live' and live_daily_limit is not None:
                role = db.execute('SELECT role FROM users WHERE id=?', (user_id,)).fetchone()
                if role and role['role'] != 'admin' and self._live_today(db, user_id) >= live_daily_limit:
                    raise DailyLimitExceeded()
            if db.execute("SELECT count(*) FROM tasks WHERE status='queued'").fetchone()[0] >= limit:
                raise QueueFull()
            task_id, timestamp = str(uuid.uuid4()), now()
            db.execute('''INSERT INTO tasks(id,status,created_at,updated_at,request,idem,request_hash,parent_id,user_id)
                          VALUES(?,?,?,?,?,?,?,?,?)''',
                       (task_id, 'queued', timestamp, timestamp, raw, key, fingerprint, parent_id, user_id))
            self._event(db, task_id, 'task_queued', {'status': 'queued'})
        return self.get(task_id, user_id)

    @staticmethod
    def decode(row):
        if not row:
            raise KeyError('任务不存在')
        d = dict(row)
        for name in ('request', 'result', 'nodes', 'sources', 'stats'):
            d[name] = json.loads(d[name]) if d[name] else None
        return TaskView.model_validate(d)

    @staticmethod
    def _owned_row(db, task_id, user_id):
        if user_id is None:
            row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        else:
            row = db.execute('SELECT * FROM tasks WHERE id=? AND user_id=?', (task_id, user_id)).fetchone()
        if row is None:
            raise KeyError('任务不存在')
        return row

    def get(self, task_id, user_id=None):
        with self.connection() as db:
            return self.decode(self._owned_row(db, task_id, user_id))

    def _page(self, columns, offset, limit, user_id):
        where = 'WHERE user_id=?' if user_id is not None else ''
        args = (user_id,) if user_id is not None else ()
        with self.connection() as db:
            total = db.execute(f'SELECT count(*) FROM tasks {where}', args).fetchone()[0]
            rows = db.execute(f'SELECT {columns} FROM tasks {where} ORDER BY created_at DESC LIMIT ? OFFSET ?',
                              (*args, limit, offset)).fetchall()
        return rows, total

    def listing(self, offset=0, limit=20, user_id=None):
        rows, total = self._page('*', offset, limit, user_id)
        return {'items': [self.decode(r) for r in rows], 'total': total}

    def events(self, task_id, after=0, limit=500, user_id=None):
        with self.connection() as db:
            if user_id is not None:
                self._owned_row(db, task_id, user_id)
            rows = db.execute('SELECT * FROM events WHERE task_id=? AND seq>? ORDER BY seq LIMIT ?', (task_id, after, limit)).fetchall()
        return [{**dict(r), 'data': json.loads(r['data'])} for r in rows]

    def summaries(self, offset=0, limit=20, user_id=None):
        rows, total = self._page('id,status,created_at,request', offset, limit, user_id)
        return {'items': [{**dict(r), 'request': json.loads(r['request'])} for r in rows], 'total': total}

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

    def get_checkpoint(self, task_id, user_id=None) -> dict | None:
        with self.connection() as db:
            if user_id is not None:
                self._owned_row(db, task_id, user_id)
            row = db.execute('SELECT * FROM checkpoints WHERE task_id=?', (task_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        for field in ('state', 'completed_nodes', 'sources', 'tool_cache', 'stats'):
            result[field] = json.loads(result[field])
        return result

    def get_memory(self, task_id, user_id=None) -> TaskMemory:
        with self.connection() as db:
            if user_id is not None:
                self._owned_row(db, task_id, user_id)
            row = db.execute('SELECT memory FROM task_memories WHERE task_id=?', (task_id,)).fetchone()
        return TaskMemory.model_validate_json(row['memory']) if row else TaskMemory()

    def apply_correction(self, task_id, new_request: TravelRequest, memory: TaskMemory,
                         invalidated_nodes: list[str], changes: dict, message: str, user_id=None) -> TaskView:
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._owned_row(db, task_id, user_id)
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
        return self.get(task_id, user_id)

    def resume(self, task_id, user_id=None):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._owned_row(db, task_id, user_id)
            if row['status'] != 'failed':
                raise ValueError('只有失败任务可以断点恢复')
            if not db.execute('SELECT 1 FROM checkpoints WHERE task_id=?', (task_id,)).fetchone():
                raise ValueError('任务没有检查点')
            db.execute("UPDATE tasks SET status='queued',error=NULL,updated_at=? WHERE id=?", (now(), task_id))
            self._event(db, task_id, 'task_resumed_queued', {'status': 'queued'})
        return self.get(task_id, user_id)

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
