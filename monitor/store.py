from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import time
import uuid


IDLE = {'level': 'idle', 'message': '等待新建任务。'}
TASK_CREATED = '任务已创建，等待启动。'
TASK_STARTED = '已安排立即检查资源，符合条件时才会提交。'


class Conflict(Exception):
    pass


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.tx() as db:
            db.execute('CREATE TABLE IF NOT EXISTS task (slot INTEGER PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS event (id INTEGER PRIMARY KEY, time REAL, kind TEXT, message TEXT)')

    @contextmanager
    def tx(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def load(db):
        row = db.execute('SELECT data FROM task WHERE slot=1').fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def save(db, task):
        db.execute('INSERT INTO task (slot,data) VALUES (1,?) ON CONFLICT(slot) DO UPDATE SET data=excluded.data',
                   (json.dumps(task, ensure_ascii=False),))

    @staticmethod
    def event(db, message, kind='routine'):
        db.execute('INSERT INTO event (time,kind,message) VALUES (?,?,?)', (time.time(), kind, message))
        db.execute('DELETE FROM event WHERE id<=(SELECT MAX(id)-500 FROM event)')

    @staticmethod
    def recover_started_at(db, task):
        if 'started_at' in task:
            return
        first = db.execute(
            'SELECT time FROM event WHERE message=? AND id > '
            '(SELECT MAX(id) FROM event WHERE message=?) ORDER BY id LIMIT 1',
            (TASK_STARTED, TASK_CREATED),
        ).fetchone()
        if first:
            task['started_at'] = first[0]

    def snapshot(self):
        with self.tx() as db:
            task = self.load(db)
            if task:
                self.recover_started_at(db, task)
            rows = db.execute('SELECT time,kind,message FROM event ORDER BY id DESC LIMIT 100').fetchall()
        return task, [{'at': at, 'kind': kind, 'message': message} for at, kind, message in rows]

    def configure(self, config):
        with self.tx() as db:
            old = self.load(db)
            locked = old and old['lease'] and old['lease_until'] > time.time()
            if old and (old['enabled'] or locked or old['pending'] or old['resource']):
                raise Conflict('已有任务正在运行或有待核对的创建请求。请暂停并等候结果明确。')
            task = dict(id=uuid.uuid4().hex, config=config, enabled=False, next=None, updated=time.time(),
                        level='idle', message=TASK_CREATED, started_at=None, lease=None, lease_until=None,
                        pending=None, resource=None, submitted=None, failures=0, manual=False)
            self.save(db, task)
            self.event(db, task['message'])

    def control(self, action, interval=None):
        with self.tx() as db:
            task = self.load(db)
            if not task:
                raise Conflict('请先新建任务。')
            if task['lease'] and task['lease_until'] > time.time():
                raise Conflict('当前检查还在进行，请稍后再试。')
            task.update(lease=None, lease_until=None)
            self.recover_started_at(db, task)
            if action == 'interval':
                task['config']['interval'] = interval
                message = '间隔已保存，将在下一轮等待时生效。'
            elif action == 'pause':
                task.update(enabled=False, next=None, manual=False)
                message = '重试已暂停。已提交的甲骨文作业继续由甲骨文处理。'
            elif task['level'] == 'success':
                raise Conflict('任务已成功。继续创建前请先新建任务。')
            elif action == 'reset':
                if not task['enabled']:
                    raise Conflict('请先启动或继续任务。')
                task['next'] = time.time() + task['config']['interval']
                message = '已从现在重新开始计时。'
            else:
                now = time.time()
                is_new = task['level'] == 'idle' and not task['enabled']
                if task.get('started_at') is None and ('started_at' in task or is_new):
                    task['started_at'] = now
                task.update(enabled=True, next=now, manual=action == 'run')
                message = TASK_STARTED
            self.save(db, task)
            self.event(db, message)
            return message

    def claim(self):
        now = time.time()
        with self.tx() as db:
            task = self.load(db)
            if not task or not task['enabled'] or task['next'] > now:
                return None
            if task['lease'] and task['lease_until'] > now:
                return None
            self.recover_started_at(db, task)
            task.update(lease=uuid.uuid4().hex, lease_until=now+300)
            self.save(db, task)
            return task

    def reserve(self, claim, pending, specs=None):
        with self.tx() as db:
            task = self.load(db)
            if task['lease'] != claim['lease'] or task['lease_until'] <= time.time():
                raise Conflict('检查已过期。')
            task['pending'] = pending
            if specs is not None:
                task['specs'] = specs
            self.save(db, task)

    def finish(self, claim, *, level, message, kind='routine', delay=None, changes=None):
        with self.tx() as db:
            task = self.load(db)
            if task['lease'] != claim['lease']:
                return
            report = (task['message'], task['level']) != (message, level) or kind != 'routine'
            now = time.time()
            task.update(changes or {})
            task.update(level=level, message=message, updated=now, lease=None, lease_until=None,
                        enabled=delay is not None, next=now+delay if delay is not None else None,
                        manual=False)
            self.save(db, task)
            if report:
                self.event(db, message, kind)
