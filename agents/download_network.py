"""登记HTTPS来源的有界取段；节点调用方还须以子进程兜底DNS及总时限。"""
import http.client
import ipaddress
import math
import re
import socket
import ssl
import time
from urllib.parse import urljoin

from core.downloads import MAX_INTEGER, download_hosts, parse_download_url

MAX_BLOCK=4*1024*1024


def remaining(deadline,clock):
    value=deadline-clock()
    if not math.isfinite(value) or value<=0:raise ValueError('下载分段请求已超期')
    return value


def strong_etag(value):
    return isinstance(value,str) and len(value)<=512 and re.fullmatch(r'"[\x21\x23-\x7e]*"',value) is not None


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self,host,*,timeout,resolver=None,connector=None,context=None):
        download_hosts([host])
        if type(timeout) not in (int,float) or not math.isfinite(timeout) or not 0<timeout<=30:raise ValueError('下载连接时限无效')
        if context is None:
            context=ssl.create_default_context();context.set_alpn_protocols(['http/1.1'])
        if context.verify_mode!=ssl.CERT_REQUIRED or context.check_hostname is not True:raise ValueError('下载必须验证TLS证书与主机名')
        super().__init__(host,443,timeout=timeout,context=context)
        self.resolver=socket.getaddrinfo if resolver is None else resolver
        self.connector=socket.create_connection if connector is None else connector

    def connect(self):
        if self._tunnel_host is not None:raise ValueError('下载连接不接受代理隧道')
        answers=self.resolver(self.host,443,type=socket.SOCK_STREAM)
        if not answers or len(answers)>32:raise ValueError('下载域名地址缺失或超限')
        addresses=[]
        for family,kind,protocol,name,address in answers:
            if family not in (socket.AF_INET,socket.AF_INET6) or kind!=socket.SOCK_STREAM:raise ValueError('下载域名地址类型无效')
            value=ipaddress.ip_address(address[0])
            if '%' in str(value) or not value.is_global or value.is_multicast or value.is_reserved or value.is_loopback or value.is_link_local or value.is_unspecified or getattr(value,'is_site_local',False) or getattr(value,'ipv4_mapped',None) is not None or getattr(value,'sixtofour',None) is not None or getattr(value,'teredo',None) is not None:raise ValueError('下载来源必须解析为原生公网地址')
            if value.version==4 and value in ipaddress.ip_network('192.0.0.0/24'):raise ValueError('下载来源不能使用特殊用途地址')
            if str(value) not in addresses:addresses.append(str(value))
        error=None
        for address in addresses:
            transport=None
            try:
                transport=self.connector((address,443),timeout=self.timeout)
                self.sock=self._context.wrap_socket(transport,server_hostname=self.host);return
            except OSError as failure:
                error=failure
                if transport is not None:transport.close()
        raise error if error is not None else ValueError('下载公网连接未建立')


def headers_of(response):
    result={};size=0
    critical={'location','content-length','content-range','content-encoding','transfer-encoding','etag'}
    for count,(name,value) in enumerate(response.getheaders(),1):
        name=name.lower();size+=len(name)+len(value)
        if size>32768 or count>100 or any(ord(c)<32 or ord(c)==127 for c in value):raise ValueError('下载响应头无效或超限')
        if name in critical:
            if name in result:raise ValueError('下载关键响应头重复')
            result[name]=value.strip(' \t')
    return result


def fetch_block(url,*,total_size,offset,length,allowed_hosts,etag=None,deadline=None,clock=time.monotonic,connection_factory=None):
    if type(total_size) is not int or not 1<=total_size<=MAX_INTEGER or type(offset) is not int or not 0<=offset<total_size or type(length) is not int or not 1<=length<=MAX_BLOCK or (etag is not None and not strong_etag(etag)) or (offset>0 and etag is None):raise ValueError('下载取段范围或续传验证器无效')
    deadline=clock()+10 if deadline is None else deadline;remaining(deadline,clock)
    hosts=download_hosts(allowed_hosts);initial=parse_download_url(url,hosts);current=url;seen=set();wanted=min(length,total_size-offset)
    factory=PinnedHTTPSConnection if connection_factory is None else connection_factory
    for redirect in range(6):
        if current in seen:raise ValueError('下载重定向形成循环')
        seen.add(current);origin=initial if redirect==0 else parse_download_url(current,hosts,redirect=True)
        connection=None;response=None
        try:
            connection=factory(origin['host'],timeout=min(30,remaining(deadline,clock)))
            request_headers={'Range':'bytes='+str(offset)+'-'+str(offset+wanted-1),'Accept-Encoding':'identity','Connection':'close'}
            if etag is not None:request_headers['If-Range']=etag
            connection.request('GET',origin['target'],headers=request_headers);transport=connection.sock
            response=connection.getresponse();headers=headers_of(response);remaining(deadline,clock)
            if response.status in (301,302,303,307,308):
                location=headers.get('location')
                if not location or len(location)>4096 or redirect==5:raise ValueError('下载重定向缺失或次数超限')
                current=urljoin(current,location);parse_download_url(current,hosts,redirect=True);continue
            if headers.get('content-encoding','identity').lower()!='identity' or ('content-length' in headers and 'transfer-encoding' in headers) or headers.get('transfer-encoding','chunked').lower()!='chunked':raise ValueError('下载响应编码或定界不支持')
            if 'content-length' in headers and (not re.fullmatch(r'[0-9]+',headers['content-length']) or int(headers['content-length'])!=wanted):raise ValueError('下载分段正文长度与请求不符')
            ranged=response.status==206
            if ranged:
                if headers.get('content-range','').lower()!='bytes '+str(offset)+'-'+str(offset+wanted-1)+'/'+str(total_size):raise ValueError('下载分段范围或总大小与清单不符')
            elif response.status!=200 or offset!=0 or wanted!=total_size:raise ValueError('来源未提供所需分段，不能追加整文件响应')
            observed=headers.get('etag');observed=observed if strong_etag(observed) else None
            if etag is not None and etag!=observed:raise ValueError('下载来源验证器变化，停止续传')
            body=bytearray()
            while not response.isclosed():
                transport.settimeout(remaining(deadline,clock));part=response.read1(min(65536,wanted+1-len(body)))
                if not part:break
                body.extend(part)
                if len(body)>wanted:raise ValueError('下载分段正文超过允许长度')
            remaining(deadline,clock)
            if len(body)!=wanted:raise ValueError('下载分段正文被截断')
            return dict(data=bytes(body),etag=observed,resume_supported=ranged and observed is not None,source_host=origin['host'],offset=offset,total_size=total_size)
        except (OSError,http.client.HTTPException) as failure:raise ValueError('下载来源连接、TLS或HTTP读取未确认') from failure
        finally:
            if response is not None:response.close()
            if connection is not None:connection.close()
    raise ValueError('下载重定向未完成')
