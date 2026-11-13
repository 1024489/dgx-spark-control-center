"""模式与登记目录元数据、认证身份及任务结果在同一事务提交。"""
import json
import time
import uuid

from core.database import canonical
from core.modes import ModeStore, identifier, validate_mode
from core.registry import RegistryStore, validate_registry
from .store import TaskStore

ACTIONS = frozenset(('mode_save', 'mode_clone', 'mode_archive', 'mode_delete', 'registry_save'))
MAX_REVISION = 2 ** 31 - 1


def revision(value, allow_zero=False):
    if type(value) is not int or not (0 if allow_zero else 1) <= value <= MAX_REVISION:
        raise ValueError('配置修订无效')


def fields(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= set(value) or set(value) - set(required) - set(optional):
        raise ValueError('配置请求字段缺失或不支持')


def check_payload(action, payload):
    if action == 'mode_save':
        fields(payload, ('document',), ('mode_id', 'expected_revision', 'catalog_revision'))
        validate_mode(payload['document'])
        if ('mode_id' in payload) != ('expected_revision' in payload): raise ValueError('编辑模式需要明确身份及修订')
        if 'catalog_revision' in payload: revision(payload['catalog_revision'])
    elif action == 'mode_clone':
        fields(payload, ('mode_id', 'revision', 'name'))
        revision(payload['revision'])
        if not isinstance(payload['name'], str) or not payload['name'].strip() or len(payload['name']) > 80 or any(ord(c) < 32 for c in payload['name']):
            raise ValueError('模式名称无效')
    elif action in ('mode_archive', 'mode_delete'):
        fields(payload, ('mode_id', 'expected_revision'))
    elif action == 'registry_save':
        fields(payload, ('document', 'expected_revision'))
        validate_registry(payload['document'])
    else:
        raise ValueError('不支持的配置任务')
    if 'mode_id' in payload and not identifier(payload['mode_id']): raise ValueError('模式身份无效')
    if 'expected_revision' in payload:
        revision(payload['expected_revision'], allow_zero=action == 'registry_save')
        if action in ('mode_save', 'registry_save') and payload['expected_revision'] == MAX_REVISION:
            raise ValueError('配置修订已达协议上限')


class ConfigurationStore(TaskStore):
    def __init__(self, path):
        super().__init__(path)
        RegistryStore(path)

    @staticmethod
    def _latest_mode(db, mode_id, expected_revision=None):
        row = db.execute('SELECT latest,archived FROM modes WHERE id=?', (mode_id,)).fetchone()
        if row is None: raise ValueError('模式不存在')
        if expected_revision is not None and row['latest'] != expected_revision: raise ValueError('模式修订冲突，请重新读取')
        return json.loads(db.execute('SELECT payload FROM mode_revisions WHERE mode_id=? AND revision=?', (mode_id, row['latest'])).fetchone()[0])

    def current_revision(self, mode_id):
        with self.connect() as db: return self._latest_mode(db, mode_id)['revision']

    @staticmethod
    def _mutate(db, action, payload):
        row = db.execute('SELECT payload FROM registry_revisions ORDER BY revision DESC LIMIT 1').fetchone()
        registry = json.loads(row[0]) if row else None
        before = None
        if action == 'registry_save':
            before = registry
            after = RegistryStore._save(db, payload['document'], payload['expected_revision'])
        elif action in ('mode_save', 'mode_clone'):
            if action == 'mode_clone':
                row = db.execute('SELECT payload FROM mode_revisions WHERE mode_id=? AND revision=?', (payload['mode_id'], payload['revision'])).fetchone()
                if row is None: raise ValueError('模式修订不存在')
                before = json.loads(row[0])
                document = {k: before[k] for k in ('name', 'description', 'scope', 'desired')}
                document['name'] = payload['name']
                catalog_revision = before.get('catalog_revision')
                mode_id = expected = None
            else:
                mode_id, expected = payload.get('mode_id'), payload.get('expected_revision')
                if mode_id is not None: before = ConfigurationStore._latest_mode(db, mode_id, expected)
                document, catalog_revision = payload['document'], payload.get('catalog_revision')
            if registry is not None and catalog_revision != registry['revision']: raise ValueError('登记目录已变化，请刷新后保存新模式修订')
            if registry is None and catalog_revision is not None: raise ValueError('登记目录尚未配置')
            after = ModeStore._save(db, document, mode_id, expected, catalog_revision)
        else:
            before = ConfigurationStore._latest_mode(db, payload['mode_id'], payload['expected_revision'])
            if action == 'mode_archive':
                db.execute('UPDATE modes SET archived=1 WHERE id=?', (payload['mode_id'],))
                after = {'id': payload['mode_id'], 'revision': before['revision'], 'archived': True}
            else:
                if db.execute('SELECT 1 FROM mode_refs WHERE mode_id=? LIMIT 1', (payload['mode_id'],)).fetchone(): raise ValueError('模式仍被引用，不能删除')
                db.execute('DELETE FROM mode_revisions WHERE mode_id=?', (payload['mode_id'],))
                db.execute('DELETE FROM modes WHERE id=?', (payload['mode_id'],))
                after = {'id': payload['mode_id'], 'revision': before['revision'], 'deleted': True}
        return {'kind': 'registry' if action == 'registry_save' else 'mode', 'operation': action, 'before': before, 'after': after}

    def perform(self, actor, key, action, payload):
        check_payload(action, payload)
        if not all(isinstance(v, str) and v.strip() and len(v) <= 200 and not any(ord(c) < 32 for c in v) for v in (actor, key)):
            raise ValueError('配置任务身份或幂等键无效')
        encoded = canonical(payload)
        with self.connect(write=True) as db:
            self.reject_recovery_key(db, actor, key)
            prior = db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?', (actor, key)).fetchone()
            if prior is not None:
                if prior['action'] != action or prior['payload'] != encoded: raise ValueError('幂等键已被不同请求使用')
                task_id = prior['id']
            else:
                withdrawn = db.execute('SELECT action,payload FROM submission_withdrawals WHERE actor=? AND idem_key=?', (actor, key)).fetchone()
                if withdrawn is not None:
                    if withdrawn['action'] != action or withdrawn['payload'] != encoded: raise ValueError('幂等键已被不同请求使用')
                    raise ValueError('本次配置提交已撤销，请创建新请求')
                result = self._mutate(db, action, payload)
                task_id = uuid.uuid4().hex
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)', (task_id, actor, key, action, encoded, 'succeeded', time.time()))
                for status, message in [('queued', '配置任务已受理'), ('checking', '配置修订及范围已核对'),
                        ('running', '保存模式或登记目录配置'), ('verifying', '配置与任务回执同事务核对'), ('succeeded', '配置已保存，未改变设备运行')]:
                    self._event(db, task_id, status, message)
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)', (task_id, 'configuration', canonical(result)))
        return self.get(task_id)
