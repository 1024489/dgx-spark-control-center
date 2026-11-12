"""核对配方的平台声明；静态条件不授予模型部署资格。"""
import re

from .database import canonical
from .model_sources import absolute_path, digest

RULES_VERSION = 2
CUDA_REFERENCE = 'https://docs.nvidia.com/deploy/cuda-compatibility/minor-version-compatibility.html'
IMAGE_REFERENCE = 'https://github.com/moby/moby/blob/master/daemon/containerd/image_inspect.go'


def fields(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= set(value) or set(value)-set(required)-set(optional):
        raise ValueError('平台证据字段缺失或包含不支持的字段')


def label(value, maximum=256):
    return isinstance(value, str) and 0 < len(value) <= maximum and not any(ord(char)<32 for char in value)


def validate_runtime(value, member):
    fields(value, ('version','origin','source','host','image','model','components','complete','deployment_verified'))
    expected={key:member[key] for key in ('container_id','image_id','container_config_sha256')}
    expected.update(model_config_sha256=member['model']['config_sha256'],model_config_file_identity=member['model']['file_identity'])
    if type(value['version']) is not int or value['version'] != 1 or value['origin'] != 'registered_container_literal_files' or canonical(value['source']) != canonical(expected) or type(value['complete']) is not bool or value['deployment_verified'] is not False:
        raise ValueError('平台证据来源或验证声明不符')
    host=value['host']; fields(host, ('system','architecture','kernel','boot_id','gpus'), ('gpu_error',))
    if not all(host[key] is None or label(host[key]) for key in ('system','architecture')) or not label(host['kernel']) or not isinstance(host['boot_id'],str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',host['boot_id']):
        raise ValueError('主机平台或启动身份无效')
    if 'gpu_error' in host and host['gpu_error'] != 'gpu_metadata_unavailable': raise ValueError('GPU未知状态格式无效')
    if host['gpus'] is not None:
        if not isinstance(host['gpus'],list) or not 1 <= len(host['gpus']) <= 8: raise ValueError('GPU数量无效')
        for gpu in host['gpus']:
            fields(gpu, ('name','driver_version','compute_capability'))
            if not label(gpu['name'],128) or not isinstance(gpu['driver_version'],str) or not re.fullmatch(r'[0-9]{1,5}(?:\.[0-9]{1,5}){1,3}',gpu['driver_version']) or not isinstance(gpu['compute_capability'],str) or not re.fullmatch(r'[0-9]{1,3}\.[0-9]{1,3}',gpu['compute_capability']):
                raise ValueError('GPU声明格式无效')
    image=value['image']; fields(image, ('id','architecture','os','repo_digests'))
    if image['id'] != expected['image_id'] or image['architecture'] not in (None,'arm64','amd64','aarch64','x86_64') or image['os'] not in (None,'linux','windows') or not isinstance(image['repo_digests'],list) or len(image['repo_digests']) > 32 or any(not isinstance(item,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./:-]{0,511}@sha256:[0-9a-f]{64}',item) for item in image['repo_digests']):
        raise ValueError('镜像平台声明无效')
    model=value['model']; fields(model, ('config_sha256','model_type','architectures','dtype','max_position_embeddings'))
    if model['config_sha256'] != expected['model_config_sha256'] or not isinstance(model['architectures'],list) or len(model['architectures']) > 16 or any(not label(item,128) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,127}',item) for item in model['architectures']):
        raise ValueError('模型配置声明与来源不符')
    if model['model_type'] is not None and (not isinstance(model['model_type'],str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,127}',model['model_type'])): raise ValueError('模型类型声明无效')
    if model['dtype'] not in (None,'float16','bfloat16','float32','float64','float8_e4m3fn','float8_e5m2'): raise ValueError('模型类型声明无效')
    maximum=model['max_position_embeddings']
    if maximum is not None and (type(maximum) is not int or not 0 < maximum <= 2**31-1): raise ValueError('模型上下文声明无效')
    components=value['components']; fields(components, ('vllm','torch','transformers','ray'), ('read_error',))
    for name,component in components.items():
        if not isinstance(component,dict): raise ValueError('包文件声明必须是对象')
        if component.get('status') == 'unavailable':
            fields(component, ('status','reason'))
            if component['reason'] not in ('fixed_runtime_file_not_found','runtime_metadata_not_confirmed'): raise ValueError('包文件未知状态无效')
        else:
            fields(component, ('status','path','sha256'), ('version','cuda','hip'))
            if name == 'read_error' or component['status'] != 'read' or not absolute_path(component['path']) or not digest(component['sha256']): raise ValueError('包文件身份无效')
            if any(not isinstance(component[key],str) or not re.fullmatch(r'[0-9][A-Za-z0-9.!+_-]{0,95}',component[key]) for key in ('version','cuda','hip') if key in component): raise ValueError('包版本字面值无效')


def assess_platform(recipe, runtimes):
    members=recipe['source']['members']
    if not isinstance(runtimes,dict) or set(runtimes) != set(members) or set(recipe['parameters']) != set(members):
        raise ValueError('平台证据缺少配方参与节点')
    checks=[]
    def add(key,node,status,title,detail):
        checks.append({'id':key,'node':node,'status':status,'title':title,'detail':detail})
    for node,member in sorted(members.items()):
        value=runtimes[node]; validate_runtime(value,member)
        host,image,model,components=(value[key] for key in ('host','image','model','components'))
        known=all(host[key] for key in ('system','architecture'))
        status='unknown' if not known else 'passed' if host['system']=='Linux' and host['architecture'] in ('arm64','aarch64') else 'blocked'
        add('host_platform',node,status,'主机平台','DGX Spark配方需要Linux与ARM64；按已观察到的主机声明检查。')
        known=all(image[key] for key in ('os','architecture'))
        status='unknown' if not known else 'passed' if image['os']=='linux' and image['architecture'] in ('arm64','aarch64') else 'blocked'
        add('image_platform',node,status,'镜像平台','固定镜像ID对应的平台声明需要为Linux与ARM64。')
        gpus=host['gpus']
        status='unknown' if gpus is None else 'passed' if all(gpu['name']=='NVIDIA GB10' and gpu['compute_capability']=='12.1' for gpu in gpus) else 'blocked'
        add('gpu_target',node,status,'GPU目标','核对GB10与计算能力12.1；此项不验证模型算子。')
        cuda=components['torch'].get('cuda'); matched=re.fullmatch(r'([0-9]{1,3})\.[0-9]{1,3}',cuda or '')
        minimum={12:525,13:580}.get(int(matched[1])) if matched else None
        status='unknown' if gpus is None or minimum is None else 'passed' if all(int(gpu['driver_version'].split('.')[0]) >= minimum for gpu in gpus) else 'blocked'
        add('cuda_driver',node,status,'CUDA驱动分支条件','仅核对CUDA 12/13的最低驱动分支；新特性、PTX与实际算子仍需隔离验证。')
        known=all(components[key].get('version') for key in ('vllm','torch','transformers')) and cuda is not None
        add('package_declarations',node,'passed' if known else 'unknown','包文件版本声明','文件字面值不证明容器入口实际加载了这些包。')
        target=recipe['parameters'][node].get('max_model_len'); maximum=model['max_position_embeddings']
        status='unknown' if target is None or maximum is None else 'passed' if target <= maximum else 'blocked'
        add('declared_context',node,status,'声明上下文边界','只比较配方目标与模型文件顶层声明；不证明引擎有效上限或内存足够。')
    if len(members)>1:
        signatures=[]
        for value in runtimes.values():
            signatures.append((value['model']['config_sha256'],
                               *(value['components'][key].get('version') for key in ('vllm','torch','transformers')),
                               value['components']['torch'].get('cuda'),
                               *(value['components'][key].get('sha256') for key in ('vllm','torch','transformers'))))
        disagreement=any(len({signature[index] for signature in signatures if signature[index] is not None})>1 for index in range(len(signatures[0])))
        local_ids_differ=len({value['image']['id'] for value in runtimes.values()})>1
        status='blocked' if disagreement else 'unknown' if local_ids_differ or any(None in signature for signature in signatures) else 'passed'
        detail='模型配置和包文件声明需一致；一致仍不证明多机通信与推理通过。'
        if local_ids_differ: detail+='Docker本地镜像ID不同，需核对平台镜像身份；不能仅据此认定内容不同。'
        add('distributed_environment',None,status,'多节点环境声明',detail)
    add('isolated_validation',None,'unknown','指定配方的隔离验证','尚未完成入口实际加载包、量化与算子、资源预算、最小推理及失败恢复验证。')
    return {'rules_version':RULES_VERSION,'outcome':'blocked' if any(check['status']=='blocked' for check in checks) else 'requires_validation',
            'deployable':False,'deployment_verified':False,'checks':checks,'references':[CUDA_REFERENCE,IMAGE_REFERENCE]}
