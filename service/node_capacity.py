"""Measure this node's storage and rotate its explicitly configured native logs."""
import argparse
import hashlib
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
from stat import S_ISREG, S_ISLNK
import subprocess
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo


MAX_INODE_KEYS = 65536


def native_logs(entries, *, rotate=True):
    results=[]
    for entry in entries:
        path=Path(entry['path'])
        if not path.is_absolute() or path.is_symlink():
            raise ValueError('native logs must name explicit regular absolute paths')
        limit=int(entry.get('max_bytes',10*1024*1024)); keep=int(entry.get('keep_files',3))
        if limit<1 or not 1<=keep<=30:raise ValueError('invalid native log retention')
        label=entry['launchd_label']
        state=subprocess.run(['launchctl','print','gui/'+str(os.getuid())+'/'+label],capture_output=True,text=True)
        # launchd opens these files for each invocation. Rotate only while its
        # owner is idle; an active writer must retain the inode it opened.
        idle=state.returncode==0 and any(line.strip()=='state = not running' for line in state.stdout.splitlines())
        rotated=False
        paths=[path]+[Path(str(path)+'.'+str(i)) for i in range(1,keep+1)]
        if any(p.is_symlink() or (p.exists() and not p.is_file()) for p in paths):
            raise ValueError('log generations must be regular files')
        if rotate and path.exists() and path.stat().st_size>=limit and idle:
            Path(str(path)+'.'+str(keep)).unlink(missing_ok=True)
            for index in range(keep-1,0,-1):
                old=Path(str(path)+'.'+str(index))
                if old.exists():old.replace(Path(str(path)+'.'+str(index+1)))
            permissions=path.stat().st_mode & 0o777
            path.replace(Path(str(path)+'.1'));path.touch(mode=permissions)
            rotated=True
        results.append({'path':str(path),'rotated':rotated,'owner_idle':idle,
                        'allocated_bytes':sum(p.stat().st_blocks*512 for p in paths if p.is_file())})
    return results


def _files(root, skip):
    if root.is_symlink():
        raise ValueError('capacity root is a link')
    if root.is_file():
        yield root
        return
    if not root.is_dir():
        raise FileNotFoundError(root)

    def unreadable(error):
        raise error

    for directory, folders, names in os.walk(root, onerror=unreadable):
        if skip and Path(directory)==skip.parent and skip.name in folders:
            folders.remove(skip.name)
        for name in names:
            yield Path(directory)/name


def allocation_parts(groups, backup=None):
    """One index across all groups. Credit a live inode before its recovery link."""
    seen=set()
    parts=dict.fromkeys(groups,0)
    spill=connection=cursor=None
    try:
        for group, roots in groups.items():
            files=(p for root in roots for p in _files(Path(root),backup if group=='objects' else None))
            for path in files:
                try:metadata=path.lstat()
                except FileNotFoundError:continue
                if S_ISLNK(metadata.st_mode) or not S_ISREG(metadata.st_mode):continue
                key=(metadata.st_dev,metadata.st_ino)
                if connection is None:
                    if key in seen:continue
                    seen.add(key);parts[group]+=metadata.st_blocks*512
                    if len(seen)==MAX_INODE_KEYS:
                        spill=TemporaryDirectory(prefix='btc-host-capacity-')
                        connection=sqlite3.connect(Path(spill.name)/'inodes.sqlite3')
                        connection.execute('PRAGMA journal_mode=OFF')
                        connection.execute('PRAGMA synchronous=OFF')
                        connection.execute('PRAGMA cache_size=-4096')
                        connection.execute('CREATE TABLE inodes(identity TEXT PRIMARY KEY) WITHOUT ROWID')
                        cursor=connection.cursor()
                        cursor.executemany('INSERT INTO inodes VALUES (?)',
                            ((str(dev)+':'+str(ino),) for dev,ino in seen))
                        seen.clear()
                elif cursor.execute('INSERT OR IGNORE INTO inodes VALUES (?)',
                                    (str(key[0])+':'+str(key[1]),)).rowcount:
                    parts[group]+=metadata.st_blocks*512
    finally:
        if connection is not None:connection.close()
        if spill is not None:spill.cleanup()
    return parts


def allocated(paths):
    return allocation_parts({'files':paths})['files']


def _mounted(mounts, target):
    # The container's project path can point to a different tree on the host.
    path=Path(target)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('capacity paths must be absolute')
    matches=[(Path(m['Destination']),m) for m in mounts
             if Path(m['Destination']) in (path,*path.parents)]
    if not matches:
        raise ValueError('no host mount for capacity root')
    dest,mount=max(matches,key=lambda pair:len(pair[0].parts))
    if mount['Type']!='bind':
        raise ValueError('capacity file roots must be host binds')
    return Path(mount['Source'])/path.relative_to(dest)


def file_groups(node,mounts):
    settings=json.loads(_mounted(mounts,'/run/btc/settings.json').read_bytes())
    root=_mounted(mounts,settings['objects'])
    backup=_mounted(mounts,settings['backup_directory'])
    if root==backup or backup in root.parents:
        raise ValueError('invalid recovery tree')
    logs=[Path(p) for p in node.get('capacity_log_paths',[])]
    if not all(p.is_file() for p in logs):
        raise ValueError('missing configured diagnostic log')
    for entry in node.get('native_logs',[]):
        if not Path(entry['path']).is_file():
            raise ValueError('missing configured active log')
        logs.append(Path(entry['path']))
        logs.extend(Path(entry['path']+'.'+str(i)) for i in range(1,int(entry.get('keep_files',3))+1))
    if any(not p.is_absolute() or p.is_symlink() or (p.exists() and not p.is_file()) for p in logs):
        raise ValueError('measure only explicit regular logs')
    return {'objects':[root], 'backup_only':[backup],
            'service':[_mounted(mounts,p) for p in settings.get('capacity_paths',[])],
            'node_extra':[Path(p) for p in node.get('capacity_extra_paths',[])],
            'native_log':logs}


def measure(node, *, rotate=False):
    docker=node['docker_service']
    if not docker.get('enabled'):raise ValueError('measure the activated node configuration')
    started=datetime.now(ZoneInfo('Asia/Tokyo'))
    command=[docker['binary'],'compose','-p',docker['project'],'--env-file',docker['env_file'],'-f',docker['compose_file']]
    for path in docker.get('override_files',[]):command+=['-f',path]

    def out(args):
        return subprocess.check_output(args,text=True,timeout=30).strip()

    def mounts(service):
        identity=out(command+['ps','-q',service])
        if not identity or len(identity.split())!=1:
            raise ValueError('verify running service '+service)
        return identity,json.loads(out([docker['binary'],'inspect','--format','{{json .Mounts}}',identity]))

    core,binds=mounts('core')
    mysql,volumes=mounts('mysql')
    db_volume,=(m['Source'] for m in volumes if m['Destination']=='/var/lib/mysql')
    native=native_logs(node.get('native_logs',[]),rotate=rotate)
    groups=file_groups(node,binds)
    # Include configured rotations even when empty. Their creation does not change scope.
    scope={name:sorted(map(str,roots)) for name,roots in groups.items()}
    scope.update(project=docker['project'],mysql=db_volume,method='host_inode_blocks_v1')
    digest=hashlib.sha256(json.dumps(scope,sort_keys=True).encode()).hexdigest()
    groups['native_log']=[p for p in groups['native_log'] if p.is_file()]
    parts=allocation_parts(groups,groups['backup_only'][0])
    result=subprocess.check_output([docker['binary'],'exec',mysql,'du','-sk','/var/lib/mysql'],text=True,timeout=60)
    size=int(result.split()[0])*1024
    containers=out(command+['ps','-q']).split()
    if not {core,mysql}<=set(containers):
        raise ValueError('service changed during file measurement')
    retained=0
    for container in containers:
        logs=subprocess.run([docker['binary'],'logs',container],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=60,check=True)
        retained+=len(logs.stdout)
    if set(containers)!=set(out(command+['ps','-q']).split()):
        raise ValueError('service changed during log measurement')
    end=datetime.now(ZoneInfo('Asia/Tokyo'))
    if end.date()!=started.date():
        raise ValueError('measurement crossed the Japanese day boundary')
    return command,{'day':end.date().isoformat(),'measured_at':end.isoformat(),
        'started_at':started.isoformat(),'scope_digest':digest,'compose_project':docker['project'],
        'mysql_allocated_bytes':size,'retained_log_stream_bytes':retained,
        'native_logs':native,'native_log_allocated_bytes':parts['native_log'],
        'node_extra_allocated_bytes':parts['node_extra'],'file_allocation':parts,
        'managed_allocated_bytes':sum(parts.values())+size,
        'meaning':'Host regular file blocks once per inode, recovery links credited to live files first, '
                  'plus MySQL volume du. This is not host free space. Docker log stream bytes are separate.'}


def capture(node_path):
    command,value=measure(json.loads(Path(node_path).read_bytes()),rotate=True)
    saved=subprocess.run(command+['exec','-T','core','python','-m','btc_node','request'],
        input=json.dumps({'method':'host.capacity','params':value}),text=True,capture_output=True,timeout=60)
    receipt=json.loads(saved.stdout) if not saved.returncode else {}
    ack=receipt.get('result') or {}
    if (not receipt.get('ok') or ack.get('recorded_day')!=value['day']
            or any(ack.get(k)!=value[k] for k in ('scope_digest','managed_allocated_bytes'))):
        raise RuntimeError('verify the host capacity receipt')
    value['growth_status']=ack['growth_status']
    return value


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--node',required=True)
    print(json.dumps(capture(parser.parse_args().node),ensure_ascii=False))
