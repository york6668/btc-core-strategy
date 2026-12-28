"""Use the native project interpreter with the installed node configuration."""
import json
import os
from pathlib import Path
import sys


def main():
    args=sys.argv[1:]
    node_path=os.environ.get('BTC_NODE_CONFIG')
    # btc-core invokes release.py with this argument before enter has emitted
    # the pinned environment. The adapter must also work at that first entry.
    if not node_path and '--node-config' in args:
        position=args.index('--node-config')+1
        if position<len(args):node_path=args[position]
    if not node_path:raise ValueError('BTC_NODE_CONFIG is required by the native interpreter adapter')
    node=json.loads(Path(node_path).read_text())
    native=node['native_python']
    # All trading calls use the fixed release and the Docker writer.
    # An obsolete script must not fall through to a local state writer.
    if any(Path(arg).name == 'strategy_v4.py' for arg in args if not arg.startswith('-')):
        raise ValueError('retired strategy entrypoint. Use btc-core and its pinned trading command')
    os.execv(native,[native,*args])


if __name__=='__main__':main()
