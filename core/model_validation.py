"""固定单节点vLLM模型验证配置；生成目标和资源预算，不触发设备动作。"""
import math
from pathlib import PurePosixPath

from .database import canonical
from .model_sources import source_parameters
from .modes import identifier
from .runtime_requirements import dependency_requirements

GIB = 1024**3
PARAMETERS = {'model', 'served_model_name', 'revision', 'max_model_len', 'gpu_memory_utilization',
              'tensor_parallel_size', 'pipeline_parallel_size', 'dtype', 'quantization', 'distributed_executor_backend'}


def model_validation_profile(recipe):
    if not isinstance(recipe, dict) or recipe.get('protected') is not False:
        raise ValueError('此模型验证驱动只接收明确未受保护的配方')
    parameters = recipe.get('parameters')
    if not isinstance(parameters, dict) or len(parameters) != 1:
        raise ValueError('当前模型验证驱动需要单节点配方；双机需使用独立的分布式验证驱动')
    node, target = next(iter(parameters.items()))
    if not identifier(node) or not isinstance(target, dict) or set(target)-PARAMETERS:
        raise ValueError('模型验证节点或目标参数无效')
    requirements = dependency_requirements(parameters)
    if requirements is None or requirements['nodes'][node]['backend'] != 'uni':
        raise ValueError('当前模型验证驱动要求明确的uni执行后端')
    declared = source_parameters(target)
    model = declared['model']
    if not model.startswith('/') or model == '/' or '..' in PurePosixPath(model).parts:
        raise ValueError('隔离验证需要已登记的本地模型目录')
    if not {'max_model_len', 'gpu_memory_utilization'} <= set(declared):
        raise ValueError('模型验证必须明确目标上下文和内存比例')
    args = {'model': '/model', 'max_model_len': declared['max_model_len'], 'gpu_memory_utilization': declared['gpu_memory_utilization'],
            'tensor_parallel_size': 1, 'pipeline_parallel_size': 1, 'distributed_executor_backend': 'uni',
            'dtype': declared.get('dtype', 'auto'), 'trust_remote_code': False, 'enforce_eager': True,
            'max_num_seqs': 1, 'enable_prefix_caching': False, 'limit_mm_per_prompt': {'image': 0, 'video': 0}}
    if 'quantization' in declared: args['quantization'] = declared['quantization']
    return {'version': 1, 'node_id': node, 'target_parameters': dict(target), 'engine_args': args,
            'test': {'prompt': '1 + 1 =', 'expected': '2', 'max_tokens': 8, 'temperature': 0, 'seed': 0}}


def validate_model_validation_profile(profile):
    if not isinstance(profile, dict): raise ValueError('模型验证配置无效')
    node, target = profile.get('node_id'), profile.get('target_parameters')
    if not identifier(node) or not isinstance(target, dict): raise ValueError('模型验证节点或原目标无效')
    expected = model_validation_profile({'protected': False, 'parameters': {node: target}})
    if canonical(expected) != canonical(profile): raise ValueError('模型验证配置包含未知字段或与原目标不符')


def model_validation_budget(profile, memory):
    validate_model_validation_profile(profile)
    if not isinstance(memory, dict): raise ValueError('模型验证资源观察无效')
    total, available = memory.get('total'), memory.get('available')
    if any(type(value) is not int or not 0 < value <= 2**63-1 for value in (total, available)) or available > total:
        raise ValueError('单节点可用内存未知或无效')
    model_budget = math.ceil(total * profile['engine_args']['gpu_memory_utilization'])
    required = model_budget + 16*GIB
    if available < required: raise ValueError('单节点余量不足以保留模型预算及16GiB主机空间')
    return {'model_budget_bytes': model_budget, 'host_reserve_bytes': 16*GIB,
            'required_available_bytes': required, 'container_memory_bytes': model_budget + 8*GIB,
            'abort_available_below_bytes': 12*GIB}
