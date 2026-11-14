"""默认关闭入口的固定配置候选；不安装配置或操作设备。"""
import copy
import hashlib
import unittest


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def configuration(service='qwen'):
    marker='/tmp/spark-usage-embedding-maintenance' if service=='embedding' else '/var/run/spark-maintenance'
    return ('server {\n  listen 127.0.0.1:18080;\n  location = /v1/chat/completions {\n'
            '    if (-f '+marker+') { return 503; }\n    proxy_pass http://127.0.0.1:18081;\n  }\n}\n').encode()


class IngressGateConfigurationTests(unittest.TestCase):
    def setUp(self):
        from core.ingress_gates import prepare_gate_config, validate_gate_config
        self.prepare,self.validate=prepare_gate_config,validate_gate_config

    def test_three_fixed_services_add_missing_permission_denial_and_keep_old_block(self):
        for service in ('qwen','deepseek','embedding'):
            with self.subTest(service=service):
                raw=configuration(service);value=self.prepare(service,raw,sha(raw));prefix='/tmp' if service=='embedding' else '/var/run'
                self.assertEqual(value['protocol_version'],1);self.assertEqual(value['service'],service)
                self.assertEqual(value['permit_marker'],prefix+'/spark-manager-ingress-allow-v1')
                self.assertIn('if (!-f '+value['permit_marker']+') { return 503; }',value['after'])
                self.assertIn('if (-f '+value['block_marker']+') { return 503; }',value['after'])
                self.assertNotIn('disable_symlinks',value['after'])
                self.assertIn('open_file_cache off;',value['after'])
                self.assertEqual(value['before'].encode(),raw)
                self.assertEqual(value['before_sha256'],sha(raw));self.assertEqual(value['after_sha256'],sha(value['after'].encode()))
                self.assertEqual(self.validate(value),value)

    def test_candidate_does_not_claim_deployment_services_business_or_authorization(self):
        raw=configuration();value=self.prepare('qwen',raw,sha(raw))
        self.assertEqual(value['scope'],'ingress_startup_gate_configuration')
        for key in ('installed','services_restored','business_verified'):self.assertIs(value[key],False)
        self.assertIs(value['requires_live_validation'],True)

    def test_exact_source_sha_is_required_and_no_case_normalization(self):
        raw=configuration()
        for expected in ('f'*64,sha(raw).upper(),None,True,'',sha(raw)+'x'):
            with self.subTest(expected=expected),self.assertRaises(ValueError):self.prepare('qwen',raw,expected)

    def test_unregistered_service_and_nonbytes_source_are_rejected(self):
        raw=configuration()
        for service in ('router','head','worker','',None,True):
            with self.subTest(service=service),self.assertRaises(ValueError):self.prepare(service,raw,sha(raw))
        for source in (raw.decode(),bytearray(raw),None,True):
            with self.subTest(source=type(source).__name__),self.assertRaises(ValueError):self.prepare('qwen',source,sha(raw))

    def test_invalid_utf8_controls_and_oversized_sources_rejected(self):
        for raw in (b'',configuration()+b'\xff',configuration()+b'\0',configuration().replace(b'\n',b'\r\n'),configuration()+b'#'+b'x'*131072):
            with self.subTest(size=len(raw)),self.assertRaises(ValueError):self.prepare('qwen',raw,sha(raw))

    def test_guard_must_be_one_active_full_line(self):
        raw=configuration();guard=b'if (-f /var/run/spark-maintenance) { return 503; }'
        for source in (raw.replace(guard,b'# '+guard),raw.replace(guard,b'set $x "'+guard+b'";'),raw+guard+b'\n',raw.replace(guard,b''),raw.replace(guard,guard+b' # ambiguous')):
            with self.subTest(source=sha(source)),self.assertRaises(ValueError):self.prepare('qwen',source,sha(source))

    def test_wrong_kind_cannot_adopt_other_marker(self):
        for service,source in (('embedding',configuration()),('qwen',configuration('embedding'))):
            with self.subTest(service=service),self.assertRaises(ValueError):self.prepare(service,source,sha(source))

    def test_existing_new_gate_is_not_silently_rewrapped(self):
        raw=configuration();value=self.prepare('qwen',raw,sha(raw));new=value['after'].encode()
        with self.assertRaises(ValueError):self.prepare('qwen',new,sha(new))

    def test_unsupported_cache_symlink_error_page_or_include_directives_refused(self):
        for directive in ('open_file_cache max=100;','disable_symlinks off;','error_page 503 =200 /ok;','include /other.conf;'):
            source=configuration().replace(b'  listen',('  '+directive+'\n  listen').encode())
            with self.subTest(directive=directive),self.assertRaises(ValueError):self.prepare('qwen',source,sha(source))

    def test_same_line_or_escaped_unsupported_directives_also_refused(self):
        for directive in ('error_page 503 =200 /ok;','include /other.conf;','open_file_cache max=100;','disable_symlinks off;',r'err\or_page 503 =200 /ok;',r'incl\ude /other.conf;'):
            source=configuration().replace(b'server {',('server { '+directive).encode())
            with self.subTest(directive=directive),self.assertRaises(ValueError):self.prepare('qwen',source,sha(source))

    def test_guard_inside_multiline_quote_is_not_an_active_rule(self):
        source=configuration().replace(b'    if (-f',b'    set $fake "\n    if (-f').replace(b'    proxy_pass',b'    ";\n    proxy_pass')
        with self.assertRaises(ValueError):self.prepare('qwen',source,sha(source))

    def test_multiline_escape_and_unclosed_string_are_unsupported(self):
        for suffix in (b'\nset $x "unfinished',b'\nset $x abc\\\n def;',b'\nset $x abc\\'):
            source=configuration()+suffix
            with self.subTest(suffix=suffix),self.assertRaises(ValueError):self.prepare('qwen',source,sha(source))

    def test_surrounding_configuration_preserved_byte_for_byte(self):
        raw=configuration().replace(b'server {', '# 固定现有配置\nserver {'.encode())
        value=self.prepare('qwen',raw,sha(raw));before,after=raw.decode().split('    if (-f /var/run/spark-maintenance) { return 503; }\n')
        self.assertTrue(value['after'].startswith(before));self.assertTrue(value['after'].endswith(after))

    def test_modified_plan_cannot_claim_original_gate_or_installed_success(self):
        raw=configuration();value=self.prepare('qwen',raw,sha(raw))
        for key,change in (('after',value['before']),('service','deepseek'),('after_sha256','f'*64),('before_sha256','f'*64),('permit_marker','/other'),('installed',True),('services_restored',True),('business_verified',True),('requires_live_validation',False),('protocol_version',True)):
            damaged=copy.deepcopy(value);damaged[key]=change
            with self.subTest(key=key),self.assertRaises(ValueError):self.validate(damaged)

    def test_missing_extra_and_nonobject_plan_fields_refused(self):
        raw=configuration();value=self.prepare('qwen',raw,sha(raw))
        for damaged in (None,True,dict(value,extra=True),{k:v for k,v in value.items() if k!='before'}):
            with self.subTest(kind=type(damaged).__name__),self.assertRaises(ValueError):self.validate(damaged)
