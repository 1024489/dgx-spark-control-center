"""经 SSH 标准输入临时运行的独立只读探针，无安装、写文件或管理操作。"""

import json
import math
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path


def numeric(value):
    try:
        number = float(value.strip())
        return number if math.isfinite(number) and number >= 0 else None
    except (ValueError, AttributeError):
        return None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def service_probe(spec):
    """仅 GET 设备本机固定健康/指标路径，不跟随跳转，不提交推理。"""
    item = {'name': spec['name'], 'path': spec['path'], 'healthy': False}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open('http://127.0.0.1:' + str(spec['port']) + spec['path'], timeout=2) as response:
            body = response.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                raise ValueError('探针响应超限')
            item['healthy'] = response.status == 200
        if spec['path'] == '/metrics':
            text = body.decode()
            for key in ['num_requests_running', 'num_requests_waiting']:
                values = re.findall(r'^vllm:' + key + r'(?:\{[^\n]*\})?\s+([^\s]+)', text, re.M)
                numbers = [numeric(value) for value in values]
                item[key] = sum(numbers) if numbers and all(v is not None for v in numbers) else None
    except (OSError, ValueError):
        item['error'] = '本机健康/指标探针未通过；未调用推理'
    return item


def sample(config):
    """采集失败保留未知；环境检查与每次资源采样分开。"""
    r = {'sampled_at': time.time(), 'errors': {}}
    node = {'online': True, 'resources': r, 'memory': {}, 'services': []}
    try:
        r['boot_id'] = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        r['uptime_seconds'] = float(Path('/proc/uptime').read_text().split()[0])
        cpu = list(map(int, Path('/proc/stat').read_text().splitlines()[0].split()[1:9]))
        r['cpu'] = {'total': sum(cpu), 'idle': cpu[3] + cpu[4]}
        memory = {line.split(':')[0]: int(line.split()[1])*1024
                  for line in Path('/proc/meminfo').read_text().splitlines() if len(line.split()) >= 2}
        node['memory'] = {'total': memory['MemTotal'], 'available': memory['MemAvailable'],
                          'used': memory['MemTotal']-memory['MemAvailable'],
                          'swap_used': memory['SwapTotal']-memory['SwapFree']}
    except (OSError, ValueError, KeyError, IndexError):
        r['errors']['system'] = 'Linux CPU/内存采样不可读'
    try:
        disk = shutil.disk_usage(config['disk_path'])
        r['disk'] = {'total': disk.total, 'used': disk.used, 'free': disk.free}
    except OSError:
        r['errors']['disk'] = '配置的磁盘路径不可读'
    try:
        output = subprocess.check_output(['nvidia-smi', '--query-gpu=utilization.gpu,temperature.gpu,power.draw',
            '--format=csv,noheader,nounits'], text=True, stderr=subprocess.DEVNULL, timeout=5)
        gpu, temp, power = output.strip().splitlines()[0].split(',')
        r['gpu'] = {'utilization_percent': numeric(gpu), 'temperature_c': numeric(temp), 'power_w': numeric(power)}
        if r['gpu']['utilization_percent'] is None:
            r['errors']['gpu'] = 'GPU 利用率未回报'
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        r['errors']['gpu'] = 'nvidia-smi 不可用或 GPU 采样失败'
    try:
        r['network'] = {}
        for line in Path('/proc/net/dev').read_text().splitlines()[2:]:
            name, values = line.split(':'); name = name.strip()
            interface = Path('/sys/class/net') / name
            if not (interface/'device').exists():
                continue
            fields = values.split()
            r['network'][name] = {'rx_bytes': int(fields[0]), 'tx_bytes': int(fields[8]),
                                  'up': (interface/'operstate').read_text().strip() == 'up'}
    except (OSError, ValueError, IndexError):
        r.pop('network', None)
        r['errors']['network'] = '物理网卡采样不可读'
    node['services'] = [service_probe(spec) for spec in config['probes']]
    if config.get('diagnostics'):
        node['environment'] = {'system': platform.system(), 'architecture': platform.machine(),
                               'python': platform.python_version()}
        try:
            version = subprocess.check_output(['docker', 'version', '--format', '{{.Server.Version}}'],
                text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
            node['environment']['docker'] = {'available': bool(version), 'version': version}
        except (OSError, subprocess.SubprocessError):
            node['environment']['docker'] = {'available': False, 'note': 'Docker 不可访问；不影响基础资源监控'}
    return node
