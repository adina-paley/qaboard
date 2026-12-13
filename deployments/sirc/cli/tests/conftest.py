"""
The tests of SIRC's site package, against this checkout's qaboard:
  uv run --with pytest python -m pytest -q -p no:cacheprovider deployments/sirc/cli/tests
Like qaboard's own tests (tests/__init__.py): qa's open-source defaults, not those of the machine that runs them.
"""
import os
import atexit
import shutil
import tempfile
from pathlib import Path

for name in list(os.environ):
  if name.startswith(('QA_', 'QABOARD_')):
    del os.environ[name]
os.environ['QABOARD_IGNORE_SITE'] = '1'
os.environ['QA_USER_SECRETS'] = str(Path(__file__).with_name('no-such-user-secrets.yaml'))
_config_home = tempfile.mkdtemp(prefix='qaboard-site-tests-config-')
atexit.register(shutil.rmtree, _config_home, ignore_errors=True)
os.environ['XDG_CONFIG_HOME'] = _config_home
