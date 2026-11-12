"""执行固定模型程序的桩模块合约；不在本机或设备上加载真实模型。"""
import copy
import hashlib
import io
import json
import signal
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agents.model_inference import MODEL_PROBE, model_probe_command, decode_model_probe_output
from core.model_validation import model_validation_profile

GIB = 1024**3
CONFIG = b'{"model_type":"qwen3_5"}'
CONFIG_SHA = hashlib.sha256(CONFIG).hexdigest()
PREFIX = 'SPARK_MODEL_PROBE_V1='


def frame(text):
    raw = text.encode(); return b'\x01\x00\x00\x00' + len(raw).to_bytes(4, 'big') + raw


class ModelInferenceProgramTests(unittest.TestCase):
    def setUp(self):
        self.profile = model_validation_profile({'protected': False, 'parameters': {'worker': {
            'model': '/models/main', 'max_model_len': 65536, 'gpu_memory_utilization': .65,
            'tensor_parallel_size': 1, 'distributed_executor_backend': 'uni'}}})
        self.calls = []; self.answer = '2'; self.engine_device = 'cuda'; self.load_error = None; self.generate_error = None
        self.cuda_available = True; self.device_count = 1; self.gpu_free = 114*GIB; self.host_free = 114*GIB
        self.matrix = [[7., 10.], [15., 22.]]

    def execute(self, configs=None):
        class Tensor:
            def __init__(tensor, values): tensor.values = values
            def cpu(tensor): return tensor
            def tolist(tensor): return tensor.values
        def tensor(values, **kwargs): self.calls.append(('tensor', kwargs)); return Tensor(values)
        torch = SimpleNamespace(__version__='2.15.0a0', float32='float32', tensor=tensor, matmul=lambda a,b:Tensor(self.matrix),
            cuda=SimpleNamespace(is_available=lambda:self.cuda_available,device_count=lambda:self.device_count,
                get_device_name=lambda index:'NVIDIA GB10',get_device_capability=lambda index:(12,1),
                mem_get_info=lambda index:(self.gpu_free,120*GIB),synchronize=lambda:None))
        def generate(prompts, sampling_params, use_tqdm=True):
            self.calls.append(('generate',prompts,sampling_params,use_tqdm))
            if self.generate_error: raise self.generate_error
            return [SimpleNamespace(finished=True,outputs=[SimpleNamespace(text=self.answer,token_ids=[2],finish_reason='stop')])]
        def load(**kwargs):
            self.calls.append(('load',kwargs))
            if self.load_error: raise self.load_error
            return SimpleNamespace(generate=generate,llm_engine=SimpleNamespace(vllm_config=SimpleNamespace(device_config=SimpleNamespace(device_type=self.engine_device))))
        vllm = SimpleNamespace(__version__='0.31.0+fixed',LLM=load,SamplingParams=lambda **kwargs:kwargs)
        command = model_probe_command(self.profile, CONFIG_SHA)
        self.assertEqual(command[:3],['-I','-B','-c']); self.assertEqual(command[3],MODEL_PROBE)
        output = io.StringIO()
        with patch.dict(sys.modules,{'torch':torch,'vllm':vllm}),patch.object(sys,'argv',['probe',command[4]]), \
                patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                patch.object(Path,'read_bytes',side_effect=configs or [CONFIG,CONFIG]), \
                patch.object(Path,'read_text',return_value='MemAvailable: '+str(self.host_free//1024)+' kB\n'),redirect_stdout(output):
            exec(compile(MODEL_PROBE,'<fixed-model-probe>','exec'),{'__name__':'__main__'})
        return decode_model_probe_output(frame(output.getvalue()))

    def test_actual_program_loads_exact_target_and_generates_fixed_bounded_test(self):
        value = self.execute()
        self.assertEqual(value['status'],'succeeded'); self.assertIsNone(value['reason'])
        self.assertTrue(value['gpu_operation_confirmed']); self.assertTrue(value['model_loaded']); self.assertTrue(value['inference_confirmed']); self.assertTrue(value['answer_matches'])
        self.assertFalse(value['deployment_verified']); self.assertFalse(value['deployable'])
        args = next(call[1] for call in self.calls if call[0]=='load')
        self.assertEqual(args,self.profile['engine_args'])
        generated = next(call for call in self.calls if call[0]=='generate')
        self.assertEqual(generated[1],['1 + 1 =']); self.assertEqual(generated[2]['max_tokens'],8); self.assertFalse(generated[3])
        self.assertEqual(value['device']['capability'],[12,1]); self.assertEqual(value['model_config_sha256'],CONFIG_SHA)

    def test_cuda_unavailable_or_multiple_gpus_never_load_model(self):
        self.cuda_available = False
        self.assertEqual(self.execute()['reason'],'cuda_unavailable')
        self.assertFalse(any(call[0]=='load' for call in self.calls))
        self.cuda_available = True; self.device_count = 2
        self.assertEqual(self.execute()['reason'],'gpu_count_unsupported')
        self.assertFalse(any(call[0]=='load' for call in self.calls))

    def test_cuda_or_host_memory_shortage_refuses_load(self):
        self.gpu_free = 70*GIB
        self.assertEqual(self.execute()['reason'],'memory_insufficient')
        self.gpu_free = 114*GIB; self.host_free = 90*GIB
        self.assertEqual(self.execute()['reason'],'memory_insufficient')
        self.assertFalse(any(call[0]=='load' for call in self.calls))

    def test_failed_gpu_operator_does_not_enter_model_constructor(self):
        self.matrix = [[0.,0.],[0.,0.]]
        value = self.execute()
        self.assertEqual(value['reason'],'gpu_operation_failed'); self.assertFalse(value['model_loaded'])
        self.assertFalse(any(call[0]=='load' for call in self.calls))

    def test_model_or_generation_exception_returns_type_without_private_message(self):
        self.load_error = ValueError('private-token=never-log-this')
        value = self.execute()
        self.assertEqual(value['error_type'],'ValueError'); self.assertFalse(value['model_loaded'])
        self.assertNotIn('private-token',json.dumps(value))
        self.load_error = None; self.generate_error = RuntimeError('private-path')
        value = self.execute()
        self.assertTrue(value['model_loaded']); self.assertFalse(value['inference_confirmed']); self.assertFalse(value['deployable'])

    def test_cpu_engine_or_wrong_answer_cannot_report_gpu_inference_success(self):
        self.engine_device = 'cpu'
        value = self.execute(); self.assertEqual(value['reason'],'engine_device_unconfirmed'); self.assertFalse(value['inference_confirmed'])
        self.engine_device = 'cuda'; self.answer = '12'
        value = self.execute(); self.assertEqual(value['status'],'failed'); self.assertEqual(value['reason'],'answer_mismatch')
        self.assertTrue(value['inference_confirmed']); self.assertFalse(value['answer_matches'])

    def test_configuration_change_before_or_after_load_is_not_success(self):
        value = self.execute(configs=[b'changed'])
        self.assertEqual(value['reason'],'config_changed'); self.assertFalse(value['model_loaded'])
        value = self.execute(configs=[CONFIG,b'changed'])
        self.assertEqual(value['reason'],'config_changed'); self.assertEqual(value['status'],'failed')

    def test_command_refuses_forged_profile_or_configuration_digest(self):
        with self.assertRaises(ValueError): model_probe_command(self.profile,'unknown')
        changed = copy.deepcopy(self.profile); changed['engine_args']['trust_remote_code'] = True
        with self.assertRaises(ValueError): model_probe_command(changed,CONFIG_SHA)

    def test_decoder_rejects_truncated_duplicate_and_nonfinite_receipts(self):
        value = self.execute(); encoded = PREFIX+json.dumps(value)+'\n'
        for raw in (frame(encoded)[:-1],frame(encoded+encoded),frame(PREFIX+'{"value":NaN}\n')):
            with self.subTest(raw=raw[:24]),self.assertRaises(ValueError): decode_model_probe_output(raw)
        for change in ({'deployable':True},{'deployment_verified':True},{'model_loaded':False},{'generated_tokens':True},{'answer_matches':False}):
            changed = dict(value,**change)
            with self.subTest(change=change),self.assertRaises(ValueError): decode_model_probe_output(frame(PREFIX+json.dumps(changed)+'\n'))


if __name__ == '__main__':
    unittest.main()
