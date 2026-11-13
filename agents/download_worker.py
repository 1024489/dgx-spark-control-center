"""固定网络子进程边界：DNS、响应头和正文共享总时限，不输出来源错误正文。"""
import json
import math
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time

from core.downloads import MAX_INTEGER, download_hosts, parse_download_url
from .download_network import MAX_BLOCK, fetch_block, remaining, strong_etag

REQUEST_LIMIT=16384
HEADER_LIMIT=4096
NETWORK_HARD_TIMEOUT=12


def validate_request(request):
    if not isinstance(request,dict) or set(request)!={'url','total_size','offset','length','allowed_hosts','etag'}:raise ValueError('网络子进程请求字段无效')
    parse_download_url(request['url'],request['allowed_hosts'])
    size=request['total_size'];offset=request['offset'];length=request['length'];etag=request['etag']
    if type(size) is not int or not 1<=size<=MAX_INTEGER or type(offset) is not int or not 0<=offset<size or type(length) is not int or not 1<=length<=MAX_BLOCK or (etag is not None and not strong_etag(etag)) or (offset>0 and etag is None):raise ValueError('网络子进程范围或续传验证器无效')
    raw=json.dumps(request,separators=(',',':'),ensure_ascii=True).encode()
    if len(raw)>REQUEST_LIMIT:raise ValueError('网络子进程请求超限')
    return raw


def worker_command():
    root=str(Path(__file__).resolve().parent.parent)
    return [sys.executable,'-I','-c','import sys;sys.path.insert(0,sys.argv[1]);from agents.download_worker import worker_main;worker_main()',root]


def strict_object(pairs):
    result={}
    for name,value in pairs:
        if name in result:raise ValueError('网络子进程JSON字段重复')
        result[name]=value
    return result


def decode_reply(raw,request):
    header,separator,data=raw.partition(b'\n')
    if not separator or len(header)>HEADER_LIMIT:raise ValueError('网络子进程回执头缺失或超限')
    value=json.loads(header,object_pairs_hook=strict_object)
    if not isinstance(value,dict) or set(value)!={'offset','total_size','source_host','etag','resume_supported'}:raise ValueError('网络子进程回执字段无效')
    for key in ('offset','total_size'):
        if type(value[key]) is not int or value[key]!=request[key]:raise ValueError('网络子进程回执范围改变')
    download_hosts([value['source_host']])
    if value['source_host'] not in request['allowed_hosts'] or type(value['resume_supported']) is not bool or (value['etag'] is not None and not strong_etag(value['etag'])) or (request['etag'] is not None and value['etag']!=request['etag']) or (value['resume_supported'] and value['etag'] is None) or (request['offset']>0 and not value['resume_supported']):raise ValueError('网络子进程回执来源或续传验证器改变')
    if len(data)!=min(request['length'],request['total_size']-request['offset']):raise ValueError('网络子进程回执正文长度不符')
    return dict(value,data=data)


def fetch_block_isolated(url,*,total_size,offset,length,allowed_hosts,etag=None,timeout=12):
    if type(timeout) not in (int,float) or not math.isfinite(timeout) or not 0<timeout<=30:raise ValueError('网络子进程总时限无效')
    request=dict(url=url,total_size=total_size,offset=offset,length=length,allowed_hosts=allowed_hosts,etag=etag)
    source=validate_request(request);deadline=time.monotonic()+timeout;output=bytearray();sent=0
    maximum=HEADER_LIMIT+1+min(length,total_size-offset)
    with subprocess.Popen(worker_command(),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                          start_new_session=True,env={'PATH':'/usr/bin:/bin','LANG':'C.UTF-8'}) as process:
        try:
            os.set_blocking(process.stdin.fileno(),False);os.set_blocking(process.stdout.fileno(),False)
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdin,selectors.EVENT_WRITE);selector.register(process.stdout,selectors.EVENT_READ)
                reading=True
                while reading:
                    events=selector.select(remaining(deadline,time.monotonic))
                    if not events:raise ValueError('网络子进程超过总时限')
                    for key,event in events:
                        if key.fileobj is process.stdin:
                            sent+=os.write(process.stdin.fileno(),source[sent:])
                            if sent==len(source):selector.unregister(process.stdin);process.stdin.close()
                        else:
                            part=os.read(process.stdout.fileno(),min(65536,maximum+1-len(output)))
                            if not part:selector.unregister(process.stdout);reading=False;break
                            output.extend(part)
                            if len(output)>maximum:raise ValueError('网络子进程输出超限')
                            if b'\n' not in output and len(output)>HEADER_LIMIT:raise ValueError('网络子进程回执头超限')
            process.wait(timeout=remaining(deadline,time.monotonic))
            if process.returncode!=0 or sent!=len(source):raise ValueError('网络子进程未确认完整取段')
            return decode_reply(bytes(output),request)
        except BaseException as failure:
            # 只处理本次创建的会话进程组，杀死后等待直接子进程退出。
            try:os.killpg(process.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            process.wait()
            if isinstance(failure,(OSError,subprocess.TimeoutExpired)):raise ValueError('网络子进程连接或总时限未确认') from failure
            raise


def worker_main():
    try:
        # 使用内核默认终止信号；父进程已死亡、DNS阻塞时也不依赖Python回调。
        signal.signal(signal.SIGALRM,signal.SIG_DFL);signal.setitimer(signal.ITIMER_REAL,NETWORK_HARD_TIMEOUT)
        raw=sys.stdin.buffer.read(REQUEST_LIMIT+1)
        if len(raw)>REQUEST_LIMIT:raise ValueError('网络子进程输入超限')
        request=json.loads(raw,object_pairs_hook=strict_object);validate_request(request)
        result=fetch_block(**request)
        header={key:result[key] for key in ('offset','total_size','source_host','etag','resume_supported')}
        encoded=json.dumps(header,separators=(',',':')).encode()
        if len(encoded)>HEADER_LIMIT or not isinstance(result['data'],bytes):raise ValueError('网络子进程输出格式无效')
        sys.stdout.buffer.write(encoded+b'\n'+result['data']);sys.stdout.buffer.flush()
    except Exception:
        # 地址签名、证书细节、服务器正文和异常链均不跨进程输出。
        raise SystemExit(1)
