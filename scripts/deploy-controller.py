"""将受控源码包安装到选定 Spark 的用户目录，不带入连接配置或密钥。"""
import argparse
import hashlib
import json
import re
import shlex
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--node', required=True)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    node = next(n for n in config['nodes'] if n['id'] == args.node)
    for value, pattern in [(node['host'], r'[A-Za-z0-9][A-Za-z0-9.:-]{0,252}'),
                           (node['user'], r'[A-Za-z_][A-Za-z0-9_-]{0,63}'),
                           (node.get('ssh_alias') or node['host'], r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,252}'),
                           (node.get('python', 'python3'), r'python3(?:\.[0-9]+)?|(?:/[A-Za-z0-9_.-]+)+')]:
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError('SSH 连接参数无效')
    port = node.get('ssh_port', 22)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('SSH 端口无效')
    root = Path(__file__).resolve().parents[1]
    paths = sorted(list((root / 'core').glob('*.py')) + list((root / 'controller').glob('*.py')) + [root / 'agents/readonly_probe.py', root / 'agents/model_inference.py'])
    files = {str(path.relative_to(root)): path.read_text() for path in paths}
    encoded = json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    payload = {'version': '0.24.0', 'digest': hashlib.sha256(encoded).hexdigest(), 'files': files}
    command = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ClearAllForwardings=yes',
               '-o', 'ConnectTimeout=8', '-o', 'Hostname=' + node['host'], '-p', str(port), '-l', node['user']]
    if node.get('identity_file'):
        command += ['-i', str(Path(node['identity_file']).expanduser()), '-o', 'IdentitiesOnly=yes']
    program = (root / 'scripts/install_remote.py').read_text()
    command += [node.get('ssh_alias') or node['host'], shlex.join([node.get('python', 'python3'), '-B', '-c', program])]
    result = subprocess.run(command, input=json.dumps(payload, ensure_ascii=False), text=True, capture_output=True, timeout=60)
    if result.returncode:
        raise SystemExit('组件安装未完成：' + result.stderr[-2000:])
    print(result.stdout)


if __name__ == '__main__':
    main()
