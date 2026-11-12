"""配方元数据与任务回执原子提交；没有设备部署操作。"""
import hashlib
import json
import math
import time
import uuid

from core.database import canonical
from core.runtime_requirements import dependency_requirements
from .store import TaskStore

SCHEMA = '''
CREATE TABLE IF NOT EXISTS model_sources(id TEXT PRIMARY KEY,service_id TEXT NOT NULL UNIQUE,latest INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS model_source_revisions(source_id TEXT NOT NULL REFERENCES model_sources(id),revision INTEGER NOT NULL,
 fingerprint TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(source_id,revision));
CREATE TABLE IF NOT EXISTS recipes(id TEXT PRIMARY KEY,latest INTEGER NOT NULL,archived INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS recipe_revisions(recipe_id TEXT NOT NULL REFERENCES recipes(id),revision INTEGER NOT NULL,
 source_id TEXT NOT NULL,source_revision INTEGER NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(recipe_id,revision),
 FOREIGN KEY(source_id,source_revision) REFERENCES model_source_revisions(source_id,revision));
'''


def fields(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= set(value) or set(value)-set(required)-set(optional):
        raise ValueError('配方字段缺失或包含不支持的字段')


def text(value, maximum, empty=False):
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip()) or any(ord(c) < 32 for c in value):
        raise ValueError('配方文本或请求身份无效')
    return value


def positive(value):
    if type(value) is not int or value < 1: raise ValueError('配方修订必须为正整数')
    return value


def validate_document(document, source, policy):
    fields(document, ('name', 'description', 'overrides'))
    text(document['name'], 80); text(document['description'], 2000, empty=True)
    overrides = document['overrides']
    if not isinstance(overrides, dict) or not set(overrides) <= set(source['members']): raise ValueError('配方覆盖参数包含未登记参与节点')
    for values in overrides.values():
        fields(values, (), ('max_model_len', 'gpu_memory_utilization', 'distributed_executor_backend'))
        if 'distributed_executor_backend' in values and values['distributed_executor_backend'] not in ('uni','mp','ray'):
            raise ValueError('配方执行后端无效')
        if 'max_model_len' in values and (type(values['max_model_len']) is not int or not 1 <= values['max_model_len'] <= 100000000):
            raise ValueError('配方上下文参数无效')
        if 'gpu_memory_utilization' in values:
            value = values['gpu_memory_utilization']
            if type(value) not in (int, float) or not 0 < value <= 1 or not math.isfinite(value): raise ValueError('配方内存比例无效')
    if policy['protected'] and any(overrides.values()): raise ValueError('受保护服务不能通过配方覆盖运行参数')
    dependency_requirements({node:dict(member['parameters'],**overrides.get(node,{})) for node,member in source['members'].items()})


class RecipeStore(TaskStore):
    def __init__(self, path):
        super().__init__(path)
        with self.connect() as db: db.executescript(SCHEMA)

    def _perform(self, actor, key, action, payload, mutation):
        text(actor, 200); text(key, 200); encoded = canonical(payload)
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
                    raise ValueError('本次提交已撤销，请创建新请求')
                result = mutation(db); task_id = uuid.uuid4().hex
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)', (task_id, actor, key, action, encoded, 'succeeded', time.time()))
                for status, message in [('queued', '配置任务已受理'), ('checking', '配置修订及权限范围已核对'),
                                        ('running', '保存配方配置'), ('verifying', '配置与任务回执在同一事务核对'),
                                        ('succeeded', '配置已保存，未改变设备运行')]:
                    self._event(db, task_id, status, message)
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)', (task_id, 'recipe', canonical(result)))
        return self.get(task_id)

    @staticmethod
    def _read(db, recipe_id, revision):
        row = db.execute('SELECT payload FROM recipe_revisions WHERE recipe_id=? AND revision=?', (recipe_id, revision)).fetchone()
        if row is None: raise ValueError('配方修订不存在')
        return json.loads(row['payload'])

    @staticmethod
    def _policy(registry, service):
        return {**{key: service[key] for key in ('node', 'members', 'allocations', 'depends_on', 'protected', 'claims', 'actions')},
                'node_roles': {node: registry['nodes'][node]['role'] for node in service['members']}}

    @staticmethod
    def _source(db, source):
        row = db.execute('SELECT id,latest FROM model_sources WHERE service_id=?', (source['service_id'],)).fetchone()
        if row is None:
            source_id, revision = uuid.uuid4().hex, 1
            db.execute('INSERT INTO model_sources VALUES (?,?,?)', (source_id, source['service_id'], revision))
        else:
            source_id, revision = row['id'], row['latest']
            prior = db.execute('SELECT fingerprint,payload FROM model_source_revisions WHERE source_id=? AND revision=?', (source_id, revision)).fetchone()
            if prior['fingerprint'] == source['fingerprint']: return source_id, revision, json.loads(prior['payload'])
            revision += 1
            db.execute('UPDATE model_sources SET latest=? WHERE id=?', (revision, source_id))
        db.execute('INSERT INTO model_source_revisions VALUES (?,?,?,?)', (source_id, revision, source['fingerprint'], canonical(source)))
        return source_id, revision, source

    @staticmethod
    def _insert(db, document, source_id, source_revision, source, policy, confirmed_at, recipe_id=None, expected_revision=None):
        validate_document(document, source, policy)
        if recipe_id is None:
            recipe_id, revision = uuid.uuid4().hex, 1
            db.execute('INSERT INTO recipes(id,latest) VALUES (?,?)', (recipe_id, revision))
        else:
            row = db.execute('SELECT latest,archived FROM recipes WHERE id=?', (recipe_id,)).fetchone()
            if row is None or row['archived']: raise ValueError('配方不存在或已归档')
            if type(expected_revision) is not int or expected_revision != row['latest']: raise ValueError('配方修订冲突，请刷新后编辑')
            previous = RecipeStore._read(db, recipe_id, row['latest'])
            if previous['service_id'] != source['service_id']: raise ValueError('已有配方不能重绑其他服务，请新建配方')
            revision = row['latest']+1
            db.execute('UPDATE recipes SET latest=? WHERE id=?', (revision, recipe_id))
        parameters = {node: dict(member['parameters'], **document['overrides'].get(node, {})) for node, member in source['members'].items()}
        result = dict(document, id=recipe_id, revision=revision, source_id=source_id, source_revision=source_revision,
                      service_id=source['service_id'], source=source, policy=policy, protected=policy['protected'],
                      parameters=parameters, source_confirmed_at=confirmed_at, status='draft', weights_verified=False, deployable=False)
        db.execute('INSERT INTO recipe_revisions VALUES (?,?,?,?,?)', (recipe_id, revision, source_id, source_revision, canonical(result)))
        return result

    def save_recipe(self, actor, key, payload, source):
        def save(db):
            fields(payload, ('service_id', 'catalog_revision', 'source_fingerprint', 'document'), ('recipe_id', 'expected_revision'))
            if ('recipe_id' in payload) != ('expected_revision' in payload): raise ValueError('编辑配方需要明确ID及修订')
            if 'recipe_id' in payload: text(payload['recipe_id'], 128); positive(payload['expected_revision'])
            row = db.execute('SELECT payload FROM registry_revisions ORDER BY revision DESC LIMIT 1').fetchone()
            if row is None: raise ValueError('登记目录未配置')
            registry = json.loads(row['payload'])
            if type(payload['catalog_revision']) is not int or payload['catalog_revision'] != registry['revision']: raise ValueError('登记目录已变化，请刷新来源后保存')
            service = registry['services'].get(payload['service_id'])
            if not service or service['driver'] != 'legacy_engine': raise ValueError('服务未登记为支持的模型引擎')
            base = {key: source[key] for key in ('version', 'registry_revision', 'service_id', 'driver', 'protected', 'actions', 'members')}
            if source['fingerprint'] != hashlib.sha256(canonical(base).encode()).hexdigest() or source['fingerprint'] != payload['source_fingerprint']:
                raise ValueError('来源与预览指纹不符，请重新检查')
            if source['registry_revision'] != registry['revision'] or source['service_id'] != payload['service_id'] or source['driver'] != service['driver'] or source['protected'] != service['protected'] or source['actions'] != sorted(service['actions']) or {node: value['binding'] for node, value in source['members'].items()} != service['members']:
                raise ValueError('来源与登记服务绑定不符')
            observed = source['observations']
            if set(observed) != set(service['members']) or any(type(value) not in (int, float) or not -5 <= time.time()-value <= 30 for value in observed.values()):
                raise ValueError('来源采样已过期，请重新检查')
            source_id, source_revision, stored_source = self._source(db, source)
            return self._insert(db, payload['document'], source_id, source_revision, stored_source,
                                self._policy(registry, service), time.time(), payload.get('recipe_id'), payload.get('expected_revision'))
        return self._perform(actor, key, 'recipe_save', payload, save)

    def clone_recipe(self, actor, key, payload):
        def clone(db):
            fields(payload, ('recipe_id', 'revision', 'name'))
            original = self._read(db, text(payload['recipe_id'], 128), positive(payload['revision']))
            document = {field: original[field] for field in ('name', 'description', 'overrides')}; document['name'] = text(payload['name'], 80)
            return self._insert(db, document, original['source_id'], original['source_revision'], original['source'], original['policy'], original['source_confirmed_at'])
        return self._perform(actor, key, 'recipe_clone', payload, clone)

    def archive_recipe(self, actor, key, payload):
        def archive(db):
            fields(payload, ('recipe_id', 'expected_revision')); recipe_id = text(payload['recipe_id'], 128)
            row = db.execute('SELECT latest,archived FROM recipes WHERE id=?', (recipe_id,)).fetchone()
            if row is None or row['archived']: raise ValueError('配方不存在或已归档')
            if positive(payload['expected_revision']) != row['latest']: raise ValueError('配方修订冲突，请刷新后归档')
            db.execute('UPDATE recipes SET archived=1 WHERE id=?', (recipe_id,))
            return {'id': recipe_id, 'revision': row['latest'], 'archived': True}
        return self._perform(actor, key, 'recipe_archive', payload, archive)

    def get_recipe(self, recipe_id, revision):
        with self.connect() as db: return self._read(db, text(recipe_id, 128), positive(revision))

    def list_recipes(self):
        with self.connect() as db:
            return [json.loads(row['payload']) for row in db.execute('SELECT r.payload FROM recipes p JOIN recipe_revisions r ON p.id=r.recipe_id AND p.latest=r.revision WHERE p.archived=0 ORDER BY p.id')]

    def diff_recipe(self, recipe_id, before, after):
        left, right = self.get_recipe(recipe_id, before), self.get_recipe(recipe_id, after); changes = []
        def compare(field, old, new):
            if old != new: changes.append({'field': field, 'before': old, 'after': new})
        for field in ('name', 'description', 'source_id', 'source_revision', 'protected'):
            compare(field, left[field], right[field])
        compare('source.fingerprint', left['source']['fingerprint'], right['source']['fingerprint'])
        for node in sorted(set(left['parameters']) | set(right['parameters'])):
            old, new = left['parameters'].get(node, {}), right['parameters'].get(node, {})
            for key in sorted(set(old) | set(new)): compare('parameters.'+node+'.'+key, old.get(key), new.get(key))
        return {'recipe_id': recipe_id, 'before_revision': before, 'after_revision': after, 'changes': changes}
