"""下载清单固定来源、完整性与相对目录；不把数据下载标成可部署。"""
import copy
import hashlib
import unittest

from core.database import canonical
from core.downloads import parse_download_url, validate_download_manifest


def manifest():
    return dict(schema_version=1,source_revision='a'*40,files=[dict(path='config.json',url='https://models.example.org/revision/config.json',size=2,sha256=hashlib.sha256(b'{}').hexdigest()),dict(path='weights/model.safetensors',url='https://models.example.org/revision/model.safetensors',size=100,sha256='b'*64)])


def expanded_receipt_manifest():
    return dict(schema_version=1,source_revision='a'*40,files=[dict(path='/'.join([format(index,'03x')+'-'+'a'*52]+['b'*56]*14+['f']),url='https://models.example.org/f',size=0,sha256=hashlib.sha256(b'').hexdigest()) for index in range(512)])


class DownloadManifestTests(unittest.TestCase):
    def validate(self,data=None):return validate_download_manifest(manifest() if data is None else data,allowed_hosts=['models.example.org'])

    def test_expanded_directory_receipt_must_fit_before_download_is_admitted(self):
        data=expanded_receipt_manifest();self.assertLessEqual(len(canonical(data).encode()),512*1024)
        with self.assertRaisesRegex(ValueError,'回执'):self.validate(data)

    def test_manifest_binds_exact_document_length_and_full_hash(self):
        data=manifest();result=self.validate(data)
        self.assertEqual(result['manifest_sha256'],hashlib.sha256(canonical(data).encode()).hexdigest());self.assertEqual(result['total_bytes'],102);self.assertEqual(result['file_count'],2)
        data['files'][0]['size']=3;self.assertEqual(result['document']['files'][0]['size'],2)
        self.assertNotIn('deployable',result)

    def test_schema_revision_and_json_boolean_are_not_guessed(self):
        for key,value in [('schema_version',True),('schema_version',2),('source_revision','main'),('source_revision',None),('unknown',1),('files',[]),('files',{})]:
            data=manifest();data[key]=value
            with self.subTest(key=key,value=value),self.assertRaises(ValueError):self.validate(data)

    def test_file_hash_size_url_and_unknown_fields_are_strict(self):
        for key,value in [('size',True),('size',-1),('size',2**63),('sha256','b'*63),('sha256','B'*64),('sha256',[]),('url','http://models.example.org/a'),('extra','data')]:
            data=manifest();data['files'][0][key]=value
            with self.subTest(key=key,value=value),self.assertRaises(ValueError):self.validate(data)

    def test_empty_file_requires_the_empty_sha256(self):
        data=manifest();data['files'][0].update(size=0,sha256=hashlib.sha256(b'').hexdigest());self.assertEqual(self.validate(data)['total_bytes'],100)
        data['files'][0]['sha256']='b'*64
        with self.assertRaises(ValueError):self.validate(data)

    def test_paths_cannot_escape_alias_or_conflict(self):
        for path in ['', '/', '/model', '../model', 'a/../model','a/./model','a//model','a/', 'a\\model','a\x00model','a\nmodel','a/'+'b'*256]:
            data=manifest();data['files'][0]['path']=path
            with self.subTest(path=path),self.assertRaises(ValueError):self.validate(data)
        for paths in [['a','a'],['a','a-other','a/b'],['a/b','a']]:
            data=manifest();data['files']=[dict(data['files'][0],path=p) for p in paths]
            with self.subTest(paths=paths),self.assertRaises(ValueError):self.validate(data)

    def test_file_count_document_bytes_and_total_are_bounded(self):
        data=manifest();data['files']=[dict(data['files'][0],path=str(i)) for i in range(513)]
        with self.assertRaises(ValueError):self.validate(data)
        data=manifest();data['files']=[dict(data['files'][0],path=str(i),url='https://models.example.org/'+('x'*1800)) for i in range(512)]
        with self.assertRaises(ValueError):self.validate(data)
        data=manifest();data['files'][0]['size']=2**63-1
        with self.assertRaises(ValueError):self.validate(data)

    def test_only_registered_https_origins_without_ambient_credentials(self):
        urls=['https://other.example.org/a','https://user:secret@models.example.org/a','https://models.example.org:444/a','https://models.example.org/a?token=secret','https://models.example.org/a#fragment','https://models.example.org./a','https://models.example.org/a\r\nX: y','https://models.example.org\\@other.example.org/a','https://127.0.0.1/a','file:///tmp/model','https://models.example.org/%zz']
        for url in urls:
            with self.subTest(url=url),self.assertRaises(ValueError):parse_download_url(url,['models.example.org'])
        for hosts in [[],['127.0.0.1'],['localhost'],['*.example.org'],['models.example.org','models.example.org']]:
            with self.subTest(hosts=hosts),self.assertRaises(ValueError):validate_download_manifest(manifest(),allowed_hosts=hosts)

    def test_signed_redirect_queries_are_separate_from_persisted_initial_urls(self):
        self.assertEqual(parse_download_url('https://models.example.org/a?signature=x',['models.example.org'],redirect=True),dict(host='models.example.org',target='/a?signature=x'))
        self.assertEqual(parse_download_url('https://models.example.org:443/a',['models.example.org']),dict(host='models.example.org',target='/a'))
