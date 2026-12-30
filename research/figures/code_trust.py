"""Explicit trust policy for custom figure source code."""


def require_trusted_custom_code(figure):
    """Return True only for custom code that has an explicit owner trust flag.

    Renderer-generated figure source is not custom code and needs no trust flag.
    Imported archives are always stripped of trust when they are restored.
    """
    if not figure.get('code') or figure.get('code_origin') == 'renderer':
        return False
    if figure.get('code_trusted') is not True:
        raise ValueError('Custom figure code requires explicit owner trust (code_trusted=true) before rendering')
    return True


def untrust_imported_figure(data):
    """Make an imported figure payload untrusted, even if its archive claimed trust."""
    if not isinstance(data, dict):
        return data
    return {**data, 'code_trusted': False}
