"""为已核对的旧head入口生成独立门禁实现；不部署或授予开放许可。"""
import ast
import hashlib
import re

NAMES={'qwen':'spark-vllm-dify-proxy','deepseek':'spark-deepseek-dify-proxy','embedding':'spark-production-router'}
BLOCKS={mode:('/tmp/spark-usage-embedding-maintenance' if mode=='embedding' else '/var/run/spark-maintenance') for mode in NAMES}
PERMITS={mode:('/tmp' if mode=='embedding' else '/var/run')+'/spark-manager-ingress-allow-v1' for mode in NAMES}

HELPER='''
# 固定启动门禁v1；独立于管理组件保留，控制权归还后仍可使用。
_SPARK_INGRESS_NAMES = %r
_SPARK_INGRESS_BLOCKS = %r
_SPARK_INGRESS_PERMITS = %r


def _spark_ingress_state(mode):
    if not isinstance(mode, str) or mode not in _SPARK_INGRESS_NAMES:
        raise ValueError('不支持的固定入口')
    current = checked(_SPARK_INGRESS_NAMES[mode])
    if not current['State']['Running']:
        return 'blocked'
    blocked = subprocess.run(['docker', 'exec', current['Id'], 'test', '-f', _SPARK_INGRESS_BLOCKS[mode]], capture_output=True, timeout=10)
    if blocked.returncode == 0:
        return 'blocked'
    if blocked.returncode != 1:
        return 'unknown'
    permitted = subprocess.run(['docker', 'exec', current['Id'], 'test', '-f', _SPARK_INGRESS_PERMITS[mode]], capture_output=True, timeout=10)
    return {0: 'open', 1: 'blocked'}.get(permitted.returncode, 'unknown')


def _spark_ingress_change(mode, opened):
    if not isinstance(mode, str) or mode not in _SPARK_INGRESS_NAMES or type(opened) is not bool:
        raise ValueError('只允许固定入口与明确开闭操作')
    current = checked(_SPARK_INGRESS_NAMES[mode])
    if not current['State']['Running']:
        if opened:
            raise RuntimeError('入口未运行，不能授予开放许可')
        return
    identity = current['Id']
    if opened:
        run(['docker', 'exec', identity, 'rm', '-f', _SPARK_INGRESS_BLOCKS[mode]])
        run(['docker', 'exec', identity, 'touch', _SPARK_INGRESS_PERMITS[mode]])
    else:
        # 先撤许可；即使随后旧标记写入失败，也保持新配置默认关闭。
        run(['docker', 'exec', identity, 'rm', '-f', _SPARK_INGRESS_PERMITS[mode]])
        run(['docker', 'exec', identity, 'touch', _SPARK_INGRESS_BLOCKS[mode]])


def _spark_ingress_start(mode):
    if not isinstance(mode, str) or mode not in _SPARK_INGRESS_NAMES:
        raise ValueError('不支持的固定入口')
    current = checked(_SPARK_INGRESS_NAMES[mode])
    if not current['State']['Running']:
        # 新tmpfs没有许可；必须先迁移默认关闭配置，不能用于旧配置启动。
        run(['docker', 'start', current['Id']])
    _spark_ingress_change(mode, False)

''' % (NAMES,BLOCKS,PERMITS)

STATUS="""            p = subprocess.run(['docker', 'exec', name, 'test', '-f', '/var/run/spark-maintenance'],
                               capture_output=True, timeout=10)
            result['gates'][mode] = {0: 'blocked', 1: 'open'}.get(p.returncode, 'unknown')"""
START="""    if op == 'start-ingress' and manifest['role'] == 'head':
        d = checked(production_routes.ROUTER)
        if not d['State']['Running']:
            run(['docker', 'start', production_routes.ROUTER])
        run(['docker', 'exec', production_routes.ROUTER, 'rm', '-f', '/tmp/spark-usage-embedding-maintenance'])
        return {'ok': True}"""
START_AFTER="""    if op in ('start-ingress', 'prepare-ingress', 'open-ingress') and manifest['role'] == 'head':
        if op == 'prepare-ingress':
            modes = list(_SPARK_INGRESS_NAMES) if arg == 'all' else [arg or 'embedding']
            if any(mode not in _SPARK_INGRESS_NAMES for mode in modes):
                raise ValueError('不支持的固定入口')
            for mode in modes:
                _spark_ingress_start(mode)
        else:
            if arg:
                raise ValueError('向量入口操作不接收其他参数')
            if op == 'start-ingress':
                _spark_ingress_start('embedding')
            # 兼容旧Mac显式启动入口；新恢复先prepare，再单独open。
            _spark_ingress_change('embedding', True)
        return {'ok': True}"""
CHANGE="""                name = PROXIES[mode]; checked(name)
                run(['docker', 'exec', name, 'touch' if op == 'block' else 'rm',
                     *([] if op == 'block' else ['-f']), '/var/run/spark-maintenance'])"""
DRAIN="""            run(['docker', 'exec', production_routes.ROUTER, 'touch', '/tmp/spark-usage-embedding-maintenance'])"""
REOPEN="""                run(['docker', 'exec', production_routes.ROUTER, 'rm', '-f', '/tmp/spark-usage-embedding-maintenance'])"""


def prepare_legacy_gate_source(source,expected_sha256):
    if not isinstance(source,bytes) or not 0<len(source)<=128*1024 or not isinstance(expected_sha256,str) or re.fullmatch(r'[0-9a-f]{64}',expected_sha256) is None or hashlib.sha256(source).hexdigest()!=expected_sha256:
        raise ValueError('只接受有界的原固定入口及确切摘要')
    original=source.decode()
    if '_spark_ingress_' in original or any(ord(char)<32 and char not in '\n\t' for char in original):raise ValueError('旧入口已包含新门禁或含未支持控制字符')
    try:tree=ast.parse(original)
    except SyntaxError as error:raise ValueError('原固定入口源码未通过语法检查') from error
    if any(sum(isinstance(node,ast.FunctionDef) and node.name==name for node in tree.body)!=1 for name in ('status','main','checked','run')):raise ValueError('原固定入口结构不支持')
    after=original
    for before,replacement in ((STATUS,"            result['gates'][mode] = _spark_ingress_state(mode)"),(START,START_AFTER),(CHANGE,"                _spark_ingress_change(mode, op == 'open')"),(DRAIN,"            _spark_ingress_change('embedding', False)"),(REOPEN,"                # 排空失败保留关闭状态，不能自动重新开放。")):
        if after.count(before)!=1:raise ValueError('旧入口门禁片段不唯一或已发生未支持变更')
        after=after.replace(before,replacement)
    point=after.index('\ndef run(');after=after[:point]+HELPER+after[point:]
    compile(after,'fixed_ingress_legacy.py','exec')
    return dict(protocol_version=1,before=original,after=after,before_sha256=expected_sha256,after_sha256=hashlib.sha256(after.encode()).hexdigest(),blocks=dict(BLOCKS),permits=dict(PERMITS),installed=False,services_restored=False,business_verified=False)
