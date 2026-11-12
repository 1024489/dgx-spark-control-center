"""为控制协议隔离测试建立已经交接的固定脚本与控制权记录。"""
import hashlib
import json
from pathlib import Path
from agents import writer_guard


def prepare_writer(policy, state):
    state = Path(state); state.mkdir(parents=True, mode=0o700, exist_ok=True)
    root = Path(policy['legacy_root'])
    entry = 'dify_agent.py' if policy['role'] == 'business' else 'remote_agent.py'
    implementation = 'spark_legacy_dify.py' if policy['role'] == 'business' else 'spark_legacy_remote.py'
    source = (root / entry).read_bytes(); (root / implementation).write_bytes(source)
    impl_hash = hashlib.sha256(source).hexdigest()
    helper_hash = hashlib.sha256(Path(writer_guard.__file__).read_bytes()).hexdigest()
    (root / entry).write_text(writer_guard.render_wrapper(policy['role'], policy['node_id'], impl_hash, helper_hash))
    policy['files'] = dict(policy['files'], **{entry: hashlib.sha256((root / entry).read_bytes()).hexdigest(), implementation: impl_hash})
    owner = state / 'writer.json'
    owner.write_text(json.dumps({'version': 1, 'node_id': policy['node_id'], 'generation': policy['generation'], 'owner': 'manager'})); owner.chmod(0o600)
