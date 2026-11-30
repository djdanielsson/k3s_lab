"""Apply GitOps-owned dashboard auth fields to an existing Hermes PVC config."""
import copy
import os
from pathlib import Path

try:
    import yaml as _pyyaml
except ModuleNotFoundError:  # hermes-agent ships ruamel.yaml, not PyYAML
    _pyyaml = None
    from ruamel.yaml import YAML

    _loader = YAML(typ='safe')
    _dumper = YAML()
    _dumper.default_flow_style = False


def _load(path):
    text = Path(path).read_text()
    if _pyyaml is not None:
        return _pyyaml.safe_load(text)
    return _loader.load(text)


def _dump(data, path):
    if _pyyaml is not None:
        Path(path).write_text(_pyyaml.safe_dump(data, sort_keys=False))
        return
    with open(path, 'w') as handle:
        _dumper.dump(data, handle)


def migrate(existing, desired):
    if not isinstance(existing, dict) or not isinstance(desired, dict):
        raise ValueError('Hermes configuration must be a mapping')
    result = copy.deepcopy(existing)
    plugins = result.setdefault('plugins', {})
    plugins['enabled'] = [x for x in plugins.get('enabled', []) if x not in ['basic', 'self_hosted', 'self-hosted']] + ['self-hosted']
    plugins['disabled'] = [x for x in plugins.get('disabled', []) if x not in ['basic', 'self_hosted', 'self-hosted']] + ['basic']
    dashboard = result.setdefault('dashboard', {})
    dashboard.pop('basic_auth', None)
    dashboard['public_url'] = desired['dashboard']['public_url']
    oauth = dashboard.setdefault('oauth', {})
    oauth['provider'] = 'self-hosted'
    oauth['self_hosted'] = copy.deepcopy(desired['dashboard']['oauth']['self_hosted'])
    return result


def main():
    path = Path('/opt/data/config.yaml')
    original = _load(path)
    desired = _load(Path('/config/config.yaml'))
    updated = migrate(original, desired)
    if updated != original:
        temporary = path.with_suffix('.sso.tmp')
        _dump(updated, temporary)
        os.replace(temporary, path)
    print('Hermes dashboard OIDC configuration reconciled.')


if __name__ == '__main__':
    main()
