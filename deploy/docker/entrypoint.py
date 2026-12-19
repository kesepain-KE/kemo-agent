import os
import subprocess
import sys

entry = '/opt/kemo-deploy/deploy.py'
common = ['--platform', 'docker', '--install-root', '/data', '--yes']
subprocess.run([sys.executable, entry, 'install', *common,
                '--source', '/opt/kemo-release.zip', '--runtime-python', sys.executable], check=True)
# Existing volumes are updated transactionally on every image version change.
profile = os.environ.get('KEMO_MEMORY_PROFILE', '').strip()
options = ['--profile', profile] if profile else []
os.execv(sys.executable, [sys.executable, entry, 'start', *common, *options,
                        '--', '--host=0.0.0.0', '--port=1357', *sys.argv[1:]])

