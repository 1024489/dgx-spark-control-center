"""生成固定入口的默认关闭配置候选；不写设备、部署配置或授予开放权限。"""
import hashlib
import re

from .database import canonical

LIMIT=128*1024
SERVICES={'qwen':('/var/run','spark-maintenance'),
          'deepseek':('/var/run','spark-maintenance'),
          'embedding':('/tmp','spark-usage-embedding-maintenance')}
KEYS={'protocol_version','scope','service','before','after','before_sha256','after_sha256',
      'block_marker','permit_marker','installed','services_restored','business_verified','requires_live_validation','sha256'}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def single_line_strings(original):
    quote=None;escaped=False;comment=False
    for char in original:
        if char=='\n':
            if quote is not None or escaped:raise ValueError('固定入口配置不支持跨行字符串或转义续行')
            comment=False;continue
        if comment:continue
        if escaped:escaped=False;continue
        if char=='\\':escaped=True;continue
        if char in ('"',"'"):
            if quote==char:quote=None
            elif quote is None:quote=char
        elif char=='#' and quote is None:comment=True
    if quote is not None or escaped:raise ValueError('固定入口配置字符串或转义未闭合')


def prepare_gate_config(service,source,expected_sha256):
    if not isinstance(service,str) or service not in SERVICES or not isinstance(source,bytes) or not 0<len(source)<=LIMIT:
        raise ValueError('只接受固定入口及有界原配置字节')
    if not isinstance(expected_sha256,str) or re.fullmatch(r'[0-9a-f]{64}',expected_sha256) is None or digest(source)!=expected_sha256:
        raise ValueError('原入口配置摘要不匹配')
    original=source.decode('utf-8')
    if any(ord(c)<32 and c not in '\n\t' for c in original) or 'spark-manager-ingress-allow' in original:
        raise ValueError('原入口配置含控制字符或已有新门禁')
    single_line_strings(original)
    # 固定候选保守拒绝这些词，包括注释或引号内的写法；不是通用Nginx配置解析器。
    if re.search(r'\b(?:open_file_cache|disable_symlinks|error_page|include)\b',original.replace('\\','')):
        raise ValueError('原配置含未支持的缓存、链接、错误转交或外部包含规则')
    prefix,name=SERVICES[service];block=prefix+'/'+name;permit=prefix+'/spark-manager-ingress-allow-v1'
    old='if (-f '+block+') { return 503; }'
    found=list(re.finditer(r'^([ \t]*)'+re.escape(old)+r'(\n|\Z)',original,re.M))
    if original.count(old)!=1 or len(found)!=1:
        raise ValueError('原固定维护规则不是唯一独立活动行')
    match=found[0];indent=match[1]
    # 保留旧标记的文件判断语义；文件存在只表示门禁条件，不代表身份或开放授权。
    lines=('open_file_cache off;',old,
           'if (!-f '+permit+') { return 503; }')
    replacement='\n'.join(indent+line for line in lines)+match[2]
    after=original[:match.start()]+replacement+original[match.end():]
    value=dict(protocol_version=1,scope='ingress_startup_gate_configuration',service=service,
               before=original,after=after,before_sha256=expected_sha256,after_sha256=digest(after.encode()),
               block_marker=block,permit_marker=permit,installed=False,services_restored=False,
               business_verified=False,requires_live_validation=True)
    return dict(value,sha256=digest(canonical(value).encode()))


def validate_gate_config(value):
    if not isinstance(value,dict) or set(value)!=KEYS or not isinstance(value['before'],str):
        raise ValueError('入口配置候选字段无效')
    expected=prepare_gate_config(value['service'],value['before'].encode(),value['before_sha256'])
    if canonical(value)!=canonical(expected):
        raise ValueError('入口配置候选内容或状态被修改；摘要不是授权')
    return value
