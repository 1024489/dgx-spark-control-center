"""固定GPU模型容器；调用方提供已登记来源守卫并持有共享节点操作锁。"""
import copy
import hashlib
import json
import os
import re
import time
from pathlib import PurePosixPath

from core.database import canonical
from core.model_validation import GIB, model_validation_budget, validate_model_validation_profile
from .model_inference import PREFIX, decode_model_probe_output, model_probe_command
from .runtime_sandbox import RuntimeImageProbe, _DockerAPIError


class _ModelAbort(ValueError):
    pass


def _context(value):
    if not isinstance(value,dict) or set(value)!={'profile','model_path','config_sha256','manifest_sha256','memory'}: raise ValueError('模型隔离上下文缺失')
    validate_model_validation_profile(value['profile'])
    path=value['model_path']
    if not isinstance(path,str) or not path.startswith('/') or path=='/' or len(path)>4096 or '..' in PurePosixPath(path).parts or any(ord(c)<32 for c in path): raise ValueError('模型隔离只能挂载已登记的绝对目录')
    if any(not isinstance(value[key],str) or not re.fullmatch(r'[0-9a-f]{64}',value[key]) for key in ('config_sha256','manifest_sha256')): raise ValueError('模型隔离缺少配置和权重清单摘要')
    model_validation_budget(value['profile'],value['memory'])
    return json.loads(canonical(value))


class ModelInferenceProbe(RuntimeImageProbe):
    def __init__(self,root,*,images,guard,context=None,source_guard,memory_reader,clock=time.monotonic,pause=time.sleep,**kwargs):
        super().__init__(root,images=images,guard=guard,**kwargs)
        if not callable(source_guard) or not callable(memory_reader): raise ValueError('模型隔离必须具备来源和内存实时守卫')
        self.context=_context(context) if context is not None else None
        self.source_guard,self.memory_reader,self.clock,self.pause=source_guard,memory_reader,clock,pause

    @staticmethod
    def _model_body(action_id,image,boot,context,*,version=2):
        if type(version) is not int or version not in (1,2): raise ValueError('模型执行体版本不受支持')
        body=RuntimeImageProbe._body(action_id,image,boot)
        del body['Labels']['local.sparkmanager.fingerprint']
        uid,gid=os.getuid(),os.getgid()
        if type(uid) is not int or uid<=0 or type(gid) is not int or gid<0: raise ValueError('GPU模型容器须使用当前非root账号')
        body.update(User=str(uid)+':'+str(gid),Cmd=model_probe_command(context['profile'],context['config_sha256']),
            Env=['NVIDIA_VISIBLE_DEVICES=0','NVIDIA_DRIVER_CAPABILITIES=compute,utility','HF_HUB_OFFLINE=1','TRANSFORMERS_OFFLINE=1',
                 'HF_HOME=/tmp/hf','HOME=/tmp','TORCH_HOME=/tmp/torch','XDG_CACHE_HOME=/tmp/cache','CUDA_CACHE_PATH=/tmp/cuda',
                 'VLLM_CACHE_ROOT=/tmp/vllm','VLLM_LOGGING_LEVEL=ERROR','VLLM_PLUGINS=','VLLM_NO_USAGE_STATS=1','HF_HUB_DISABLE_TELEMETRY=1','DO_NOT_TRACK=1'])
        budget=model_validation_budget(context['profile'],context['memory'])
        body['HostConfig'].update(Runtime='nvidia' if version==1 else 'runc',Memory=budget['container_memory_bytes'],MemorySwap=budget['container_memory_bytes'],
            NanoCpus=4_000_000_000,PidsLimit=512,ShmSize=2*GIB,
            DeviceRequests=[{'Driver':'nvidia' if version==1 else '','Count':0,'DeviceIDs':['0'],'Capabilities':[['gpu']],'Options':{}}],
            Mounts=[{'Type':'bind','Source':context['model_path'],'Target':'/model','ReadOnly':True,'BindOptions':{'Propagation':'rprivate'}}])
        body['Labels'].update({'local.sparkmanager.kind':'model-validation','local.sparkmanager.profile_sha256':hashlib.sha256(canonical(context['profile']).encode()).hexdigest(),
                              'local.sparkmanager.manifest_sha256':context['manifest_sha256']})
        body['Labels']['local.sparkmanager.fingerprint']=hashlib.sha256(canonical({'boot':boot,'body':body}).encode()).hexdigest()
        return body

    @staticmethod
    def _owned(value,body,name,container_id=None):
        if not isinstance(value,dict) or not isinstance(value.get('HostConfig'),dict) or not isinstance(value.get('Mounts'),list): raise ValueError('模型容器挂载尚未确认')
        mounts=value['HostConfig'].get('Mounts'); expected=body['HostConfig']['Mounts'][0]
        if not isinstance(mounts,list) or len(mounts)!=1 or not isinstance(mounts[0],dict): raise ValueError('模型容器出现额外挂载')
        mount=mounts[0]
        for key in ('Type','Source','Target','ReadOnly'):
            if canonical(mount.get(key))!=canonical(expected[key]): raise ValueError('模型容器只读挂载变化')
        options=mount.get('BindOptions')
        if not isinstance(options,dict) or options.get('Propagation')!='rprivate' or any(key!='Propagation' and value not in (False,None) for key,value in options.items()): raise ValueError('模型挂载传播或权限变化')
        if any(key not in ('Type','Source','Target','ReadOnly','BindOptions') and value not in ('',None) for key,value in mount.items()): raise ValueError('模型挂载带有未批准的选项')
        bindings=[mount for mount in value['Mounts'] if mount.get('Type')=='bind']
        if len(bindings)!=1 or bindings[0].get('Source')!=expected['Source'] or bindings[0].get('Destination')!='/model' or bindings[0].get('RW') is not False or bindings[0].get('Propagation')!='rprivate': raise ValueError('实际模型挂载身份或只读状态变化')
        normalized=copy.deepcopy(value)
        normalized['HostConfig']['Mounts']=body['HostConfig']['Mounts']
        normalized['Mounts']=[mount for mount in value['Mounts'] if mount.get('Type')!='bind']
        return RuntimeImageProbe._owned(normalized,body,name,container_id)

    def _execution_guard(self,boot,context,starting=False):
        self._check(boot)
        if self.source_guard() is not True: raise _ModelAbort('source_changed')
        available=self.memory_reader()
        if type(available) is not int or available<0: raise _ModelAbort('memory_unconfirmed')
        budget=model_validation_budget(context['profile'],context['memory'])
        if available<(budget['required_available_bytes'] if starting else budget['abort_available_below_bytes']): raise _ModelAbort('resource_pressure')

    def _wait_stopped(self,container_id,body,name,boot,context):
        deadline=self.clock()+1505
        while True:
            self._execution_guard(boot,context)
            value=self.api.request('GET','/containers/'+container_id+'/json');self._owned(value,body,name,container_id)
            state=value.get('State',{})
            if state.get('Running') is False:
                if type(state.get('ExitCode')) is not int or state['ExitCode']!=0 or state.get('Error') not in (None,''): raise ValueError('模型程序未成功结束')
                return
            if state.get('Running') is not True or self.clock()>=deadline: raise ValueError('模型执行未确认或超过期限')
            self.pause(2)

    def _run(self,action_id,image_id,expected_boot,*,recover_only):
        if not isinstance(action_id,str) or not re.fullmatch(r'[0-9a-f]{32}',action_id) or image_id not in self.images or not isinstance(expected_boot,str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',expected_boot): raise ValueError('模型隔离动作、镜像或启动身份无效')
        name='spark-manager-runtime-'+action_id
        with self._locked() as store:
            with store.connect() as db: row=db.execute('SELECT * FROM runtime_probes WHERE action_id=?',(action_id,)).fetchone()
            if row is not None:
                original=json.loads(row['request'])
                fields={'image_id','expected_boot','context','fingerprint'}
                if not isinstance(original,dict) or set(original) not in (fields,fields|{'body_version'}) or original['image_id']!=image_id or original['expected_boot']!=expected_boot: raise ValueError('原模型动作与镜像或启动身份不符')
                version=1 if set(original)==fields else original['body_version']
                if set(original)!=fields and (type(version) is not int or version!=2): raise ValueError('原模型执行体版本不受支持')
                context=_context(original['context']);body=self._model_body(action_id,image_id,expected_boot,context,version=version)
                if original['fingerprint']!=body['Labels']['local.sparkmanager.fingerprint']: raise ValueError('原模型执行体指纹变化')
                if not recover_only and self.context is not None and self._model_body(action_id,image_id,expected_boot,self.context,version=version)['Labels']['local.sparkmanager.fingerprint']!=original['fingerprint']: raise ValueError('模型动作编号已被另一目标使用')
                if row['result'] is not None:
                    result=json.loads(row['result'])
                    if result['status']!='needs_attention': return result
                container_id=row['container_id'];candidate=json.loads(row['candidate']) if row['candidate'] else {'probe':None,'reason':'interrupted'}
            else:
                if recover_only or self.context is None: raise ValueError('原模型隔离记录不存在，不能恢复或重新创建')
                context=self.context;body=self._model_body(action_id,image_id,expected_boot,context)
                self._execution_guard(expected_boot,context,starting=True)
                image=self.api.request('GET','/images/'+image_id+'/json')
                if not isinstance(image,dict) or image.get('Id')!=image_id or image.get('Os')!='linux' or image.get('Architecture')!='arm64' or image.get('Config',{}).get('Volumes'): raise ValueError('模型镜像身份、平台或声明卷不受支持')
                if self.api.request('GET','/containers/'+name+'/json') is not None: raise ValueError('存在同名对象但没有原模型意图，拒绝接管')
                request=canonical({'image_id':image_id,'expected_boot':expected_boot,'context':context,'fingerprint':body['Labels']['local.sparkmanager.fingerprint'],'body_version':2})
                with store.connect(write=True) as db: db.execute('INSERT INTO runtime_probes VALUES (?,?,NULL,NULL,NULL)',(action_id,request))
                container_id=None;candidate={'probe':None,'reason':'probe_unconfirmed'}
                try:
                    self._execution_guard(expected_boot,context,starting=True)
                    created=self.api.request('POST','/containers/create?name='+name,body)
                    if not isinstance(created,dict) or not isinstance(created.get('Id'),str) or not re.fullmatch(r'[0-9a-f]{64}',created['Id']): raise ValueError('模型容器创建身份未确认')
                    container_id=created['Id'];self._save(store,action_id,'container_id',container_id)
                    if created.get('Warnings') not in (None,[]): raise ValueError('模型容器资源条件未确认')
                    self._owned(self.api.request('GET','/containers/'+container_id+'/json'),body,name,container_id)
                    self._execution_guard(expected_boot,context,starting=True)
                    self.api.request('POST','/containers/'+container_id+'/start')
                    self._wait_stopped(container_id,body,name,expected_boot,context)
                    probe=decode_model_probe_output(self.api.request('GET','/containers/'+container_id+'/logs?stdout=1&stderr=0&tail=all'))
                    candidate={'probe':probe,'reason':probe['reason']}
                    if probe['model_config_sha256']!=context['config_sha256']: raise _ModelAbort('source_changed')
                    self._execution_guard(expected_boot,context)
                except _ModelAbort as error: candidate['reason']=str(error)
                except _DockerAPIError as error: candidate.update(reason='probe_unconfirmed',docker_error=error.evidence)
                except Exception: candidate['reason']='probe_unconfirmed'
                try: self._save(store,action_id,'candidate',candidate)
                finally: cleaned,container_id=self._cleanup(store,action_id,body,name,expected_boot,container_id)
                result=self._result(action_id,image_id,expected_boot,context,container_id,candidate,cleaned)
                self._save(store,action_id,'result',result);return result
            cleaned,container_id=self._cleanup(store,action_id,body,name,expected_boot,container_id)
            result=self._result(action_id,image_id,expected_boot,context,container_id,candidate,cleaned)
            self._save(store,action_id,'result',result);return result

    @staticmethod
    def _result(action,image,boot,context,container_id,candidate,cleaned):
        if not isinstance(candidate,dict) or set(candidate) not in ({'probe','reason'},{'probe','reason','docker_error'}): raise ValueError('原模型候选记录无效')
        if 'docker_error' in candidate:_DockerAPIError.validate(candidate['docker_error'])
        probe=candidate['probe']
        if probe is not None:
            raw=PREFIX+canonical(probe)+'\n';encoded=raw.encode()
            probe=decode_model_probe_output(b'\x01\x00\x00\x00'+len(encoded).to_bytes(4,'big')+encoded)
        passed=probe is not None and probe['status']=='succeeded' and candidate['reason'] is None
        return {'version':1,'origin':'isolated_model_validation','status':'needs_attention' if not cleaned else 'succeeded' if passed else 'failed',
            'reason':'cleanup_unconfirmed' if not cleaned else None if passed else candidate['reason'] or 'probe_unconfirmed',
            'action_id':action,'image_id':image,'boot_id':boot,'container_id':container_id,'cleanup_confirmed':cleaned,
            'profile_sha256':hashlib.sha256(canonical(context['profile']).encode()).hexdigest(),'manifest_sha256':context['manifest_sha256'],
            'probe':probe,'model_loaded':probe['model_loaded'] if probe else False,'inference_confirmed':probe['inference_confirmed'] if probe else False,
            'deployment_verified':False,'deployable':False}
