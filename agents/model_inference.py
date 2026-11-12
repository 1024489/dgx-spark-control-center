"""固定离线vLLM加载和最小推理程序；容器、资源监控与清理由节点驱动负责。"""
import json
import re

from core.database import canonical
from core.model_validation import validate_model_validation_profile

PREFIX = 'SPARK_MODEL_PROBE_V1='
MODEL_PROBE = r'''import hashlib,json,math,os,re,signal,sys
from pathlib import Path

class ProbeFailure(Exception): pass

def valid_version(value):
 return value if isinstance(value,str) and re.fullmatch(r'[0-9][A-Za-z0-9.!+_-]{0,95}',value) else None

def fail(reason): raise ProbeFailure(reason)

def main():
 def expired(*args): os._exit(124)
 signal.signal(signal.SIGALRM,expired); signal.alarm(1500)
 result={'version':1,'origin':'isolated_model_inference','status':'failed','reason':'model_error','error_type':None,
  'torch_version':None,'vllm_version':None,'device':None,'engine_device':None,'model_config_sha256':None,
  'gpu_operation_confirmed':False,'model_loaded':False,'inference_confirmed':False,'answer_matches':False,
  'answer':None,'generated_tokens':0,'deployment_verified':False,'deployable':False}
 try:
  config=json.loads(sys.argv[1]); args=config['engine_args']; test=config['test']
  result['model_config_sha256']=hashlib.sha256(Path('/model/config.json').read_bytes()).hexdigest()
  if result['model_config_sha256']!=config['config_sha256']: fail('config_changed')
  import torch
  result['torch_version']=valid_version(getattr(torch,'__version__',None))
  if not torch.cuda.is_available(): fail('cuda_unavailable')
  if torch.cuda.device_count()!=1: fail('gpu_count_unsupported')
  free,total=torch.cuda.mem_get_info(0); capability=torch.cuda.get_device_capability(0); name=torch.cuda.get_device_name(0)
  if any(type(v) is not int or not 0<v<=2**63-1 for v in (free,total)) or free>total: fail('memory_unconfirmed')
  result['device']={'name':name,'capability':list(capability),'total_bytes':total,'free_before_bytes':free}
  available=[int(line.split()[1])*1024 for line in Path('/proc/meminfo').read_text().splitlines() if re.fullmatch(r'MemAvailable:\s+[0-9]+ kB',line)]
  if len(available)!=1: fail('memory_unconfirmed')
  required=math.ceil(total*args['gpu_memory_utilization'])
  if free<required or available[0]<required+16*1024**3: fail('memory_insufficient')
  a=torch.tensor([[1.,2.],[3.,4.]],device='cuda',dtype=torch.float32)
  b=torch.matmul(a,a); torch.cuda.synchronize()
  if b.cpu().tolist()!=[[7.,10.],[15.,22.]]: fail('gpu_operation_failed')
  del a,b
  result['gpu_operation_confirmed']=True
  from vllm import LLM,SamplingParams
  import vllm
  result['vllm_version']=valid_version(getattr(vllm,'__version__',None))
  if result['torch_version'] is None or result['vllm_version'] is None: fail('package_version_unconfirmed')
  llm=LLM(**args); result['model_loaded']=True
  device_config=getattr(getattr(llm.llm_engine,'vllm_config',None),'device_config',None)
  kind=getattr(device_config,'device_type',None)
  if not isinstance(kind,str): kind=getattr(getattr(device_config,'device',None),'type',None)
  result['engine_device']=kind if isinstance(kind,str) and re.fullmatch(r'[a-z][a-z0-9_]{0,31}',kind) else None
  if result['engine_device']!='cuda': fail('engine_device_unconfirmed')
  outputs=llm.generate([test['prompt']],SamplingParams(temperature=0,max_tokens=8,seed=0,stop=['\n']),use_tqdm=False)
  if not isinstance(outputs,list) or len(outputs)!=1 or getattr(outputs[0],'finished',None) is not True: fail('invalid_output')
  completions=outputs[0].outputs
  if not isinstance(completions,list) or len(completions)!=1: fail('invalid_output')
  completion=completions[0]; tokens=completion.token_ids; text=completion.text
  if not isinstance(tokens,list) or not 1<=len(tokens)<=8 or any(type(t) is not int or not 0<=t<=2**31-1 for t in tokens) or not isinstance(text,str) or len(text.encode())>256 or completion.finish_reason not in ('stop','length'): fail('invalid_output')
  result.update(inference_confirmed=True,answer=text,generated_tokens=len(tokens),answer_matches=re.fullmatch(r'2(?:[.。])?',text.strip()) is not None)
  if hashlib.sha256(Path('/model/config.json').read_bytes()).hexdigest()!=config['config_sha256']: fail('config_changed')
  if not result['answer_matches']: fail('answer_mismatch')
  result.update(status='succeeded',reason=None)
 except Exception as error:
  result['reason']=str(error) if isinstance(error,ProbeFailure) else 'model_error'
  kind=type(error).__name__; result['error_type']=kind if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}',kind) else 'Exception'
 print('SPARK_MODEL_PROBE_V1='+json.dumps(result,allow_nan=False),flush=True)

if __name__=='__main__': main()
'''


def model_probe_command(profile, config_sha256):
    validate_model_validation_profile(profile)
    if not isinstance(config_sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', config_sha256): raise ValueError('模型验证必须绑定配置摘要')
    document = {'engine_args': profile['engine_args'], 'test': profile['test'], 'config_sha256': config_sha256}
    return ['-I', '-B', '-c', MODEL_PROBE, canonical(document)]


def decode_model_probe_output(raw):
    if not isinstance(raw, bytes) or len(raw)>2*1024*1024: raise ValueError('模型验证输出超过上限')
    output=bytearray(); offset=0
    while offset<len(raw):
        header=raw[offset:offset+8]
        if len(header)!=8 or header[:4]!=b'\x01\x00\x00\x00': raise ValueError('模型验证输出帧无效')
        size=int.from_bytes(header[4:],'big'); offset+=8
        if size>len(raw)-offset: raise ValueError('模型验证输出帧不完整')
        output.extend(raw[offset:offset+size]); offset+=size
    lines=[line[len(PREFIX):] for line in output.decode().splitlines() if line.startswith(PREFIX)]
    if len(lines)!=1: raise ValueError('模型验证缺少唯一固定回执')
    def invalid(value): raise ValueError('模型验证含非有限数值')
    def pairs(entries):
        result={}
        for key,value in entries:
            if key in result: raise ValueError('模型验证回执含重复字段')
            result[key]=value
        return result
    value=json.loads(lines[0],parse_constant=invalid,object_pairs_hook=pairs)
    required={'version','origin','status','reason','error_type','torch_version','vllm_version','device','engine_device','model_config_sha256',
              'gpu_operation_confirmed','model_loaded','inference_confirmed','answer_matches','answer','generated_tokens','deployment_verified','deployable'}
    if not isinstance(value,dict) or set(value)!=required or type(value['version']) is not int or value['version']!=1 or value['origin']!='isolated_model_inference' or value['status'] not in ('succeeded','failed'):
        raise ValueError('模型验证回执格式无效')
    flags=('gpu_operation_confirmed','model_loaded','inference_confirmed','answer_matches','deployment_verified','deployable')
    if any(type(value[key]) is not bool for key in flags) or value['deployment_verified'] or value['deployable']: raise ValueError('模型验证不能授予部署资格')
    for key in ('torch_version','vllm_version'):
        if value[key] is not None and (not isinstance(value[key],str) or not re.fullmatch(r'[0-9][A-Za-z0-9.!+_-]{0,95}',value[key])): raise ValueError('模型验证包版本无效')
    digest=value['model_config_sha256']
    if digest is not None and (not isinstance(digest,str) or not re.fullmatch(r'[0-9a-f]{64}',digest)): raise ValueError('模型配置摘要无效')
    kind=value['engine_device']
    if kind is not None and (not isinstance(kind,str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,31}',kind)): raise ValueError('模型引擎设备声明无效')
    device=value['device']
    if device is not None:
        if not isinstance(device,dict) or set(device)!={'name','capability','total_bytes','free_before_bytes'} or not isinstance(device['name'],str) or not 1<=len(device['name'])<=96 or any(ord(c)<32 for c in device['name']): raise ValueError('GPU设备声明无效')
        capability=device['capability']
        if not isinstance(capability,list) or len(capability)!=2 or any(type(x) is not int or not 0<=x<=99 for x in capability) or capability[0]==0 or any(type(device[key]) is not int or not 0<device[key]<=2**63-1 for key in ('total_bytes','free_before_bytes')) or device['free_before_bytes']>device['total_bytes']: raise ValueError('GPU能力或内存声明无效')
    tokens=value['generated_tokens']; answer=value['answer']
    if type(tokens) is not int or not 0<=tokens<=8 or answer is not None and (not isinstance(answer,str) or len(answer.encode())>256): raise ValueError('最小推理输出不完整或超过范围')
    if value['model_loaded'] and not value['gpu_operation_confirmed'] or value['gpu_operation_confirmed'] and device is None:
        raise ValueError('模型加载缺少GPU运算证据')
    if value['inference_confirmed']:
        if not value['model_loaded'] or kind!='cuda' or tokens<1 or answer is None or digest is None or any(value[key] is None for key in ('torch_version','vllm_version')) or value['answer_matches']!=(re.fullmatch(r'2(?:[.。])?',answer.strip()) is not None): raise ValueError('实际推理证据或算术结论不符')
    elif tokens!=0 or answer is not None or value['answer_matches']: raise ValueError('未确认推理不能带有生成结果')
    if value['status']=='succeeded':
        if not value['inference_confirmed'] or not value['answer_matches'] or value['reason'] is not None or value['error_type'] is not None: raise ValueError('模型验证成功缺少完整证据')
    else:
        reasons={'config_changed','cuda_unavailable','gpu_count_unsupported','memory_unconfirmed','memory_insufficient','gpu_operation_failed','package_version_unconfirmed','engine_device_unconfirmed','model_error','invalid_output','answer_mismatch'}
        if value['reason'] not in reasons or not isinstance(value['error_type'],str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}',value['error_type']): raise ValueError('模型验证失败只允许固定原因和异常类型')
    return value
