"""明确配方后端的包依赖；未声明的旧配方不推断执行方式。"""
CORE_PACKAGES=('vllm','torch','transformers')


def dependency_requirements(parameters):
    if not isinstance(parameters,dict) or not parameters or any(not isinstance(value,dict) for value in parameters.values()):
        raise ValueError('配方执行后端缺少参与节点')
    if all('distributed_executor_backend' not in value for value in parameters.values()): return None
    backends=[value.get('distributed_executor_backend') for value in parameters.values()]
    if any(value not in ('uni','mp','ray') for value in backends) or len(set(backends))!=1:
        raise ValueError('参与节点必须明确使用同一受支持执行后端')
    backend=backends[0]
    if backend in ('uni','mp') and len(parameters)!=1:
        raise ValueError('当前配方未提供多节点uni/mp所需的受控参数')
    if backend=='uni' and any(type(value.get(key,1)) is not int or value.get(key,1)!=1 for value in parameters.values() for key in ('tensor_parallel_size','pipeline_parallel_size')):
        raise ValueError('uni后端只支持单节点且张量/流水线并行均为1')
    required=list(CORE_PACKAGES)+(['ray'] if backend=='ray' else [])
    return {'rules_version':1,'nodes':{node:{'backend':backend,'required_packages':list(required),'optional_packages':[] if backend=='ray' else ['ray']} for node in sorted(parameters)}}
