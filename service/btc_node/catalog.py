"""Physical document paths in the registered private namespace."""
from pathlib import Path


def safe_path(root, relative):
    relative = Path(relative)
    if relative.is_absolute() or '..' in relative.parts:
        raise ValueError('catalog path must remain within its namespace')
    root = Path(root).resolve()
    result = root / relative
    if not result.parent.resolve().is_relative_to(root):
        raise ValueError('catalog parent escapes its namespace')
    return result
