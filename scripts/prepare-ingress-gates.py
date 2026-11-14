#!/usr/bin/env python3
"""只在本机生成私有入口配置候选，不安装、不重载、不启动服务。"""
import argparse
import json
import os
from pathlib import Path
import stat
import sys

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))
from core.ingress_gates import LIMIT,SERVICES,prepare_gate_config,validate_gate_config


def read_source(path):
    descriptor=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        before=os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or not 0<before.st_size<=LIMIT:
            raise ValueError('原入口配置必须是有界普通文件')
        raw=bytearray()
        while len(raw)<=LIMIT:
            part=os.read(descriptor,min(65536,LIMIT+1-len(raw)))
            if not part:break
            raw.extend(part)
        after=os.fstat(descriptor)
        signature=lambda value:(value.st_dev,value.st_ino,value.st_size,value.st_mtime_ns,value.st_ctime_ns)
        if signature(before)!=signature(after) or len(raw)!=before.st_size:
            raise ValueError('原入口配置在读取期间改变')
        return bytes(raw)
    finally:os.close(descriptor)


def prepare_local_candidate(*,service,source,expected_sha256,output):
    value=prepare_gate_config(service,read_source(source),expected_sha256);validate_gate_config(value)
    descriptor=os.open(output,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(descriptor,'w',encoding='utf-8') as stream:
        json.dump(value,stream,ensure_ascii=False,indent=2);stream.write('\n');stream.flush();os.fsync(stream.fileno())
    directory=os.open(Path(output).absolute().parent,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(directory)
    finally:os.close(directory)
    return dict(service=service,before_sha256=value['before_sha256'],after_sha256=value['after_sha256'],
                candidate_sha256=value['sha256'],installed=False,output=str(Path(output).absolute()))


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--service',choices=sorted(SERVICES),required=True)
    parser.add_argument('--source',type=Path,required=True)
    parser.add_argument('--sha256',required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args(argv)
    try:value=prepare_local_candidate(service=args.service,source=args.source,expected_sha256=args.sha256,output=args.output)
    except (OSError,ValueError) as error:
        print('候选未生成或持久化未确认：'+str(error),file=sys.stderr);return 1
    print(json.dumps(value,ensure_ascii=False));return 0


if __name__=='__main__':sys.exit(main())
