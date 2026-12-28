"""Only the public collector from the selected hourly release is loaded into the service."""
from pathlib import Path
import sys


def load_methods(release):
    scripts = str(Path(release) / 'skill/btc-core-strategy/scripts')
    prior = getattr(load_methods, '_scripts', None)
    if prior and prior != scripts:
        for name, module in list(sys.modules.items()):
            if (getattr(module, '__file__', '') or '').startswith(prior + '/'):
                sys.modules.pop(name, None)
        if prior in sys.path:
            sys.path.remove(prior)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    load_methods._scripts = scripts
