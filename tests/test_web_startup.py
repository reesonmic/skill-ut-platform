import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class WebStartupTest(unittest.TestCase):
    def test_local_serve_and_login(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, SKILLUT_HOME=home)
            env.pop('DATABASE_URL', None)
            subprocess.run([sys.executable, '-m', 'skillut', 'user', 'create',
                            '--username', 'tester', '--password', 'test-only'],
                           env=env, check=True, timeout=15)
            self.assertTrue((Path(home) / 'data' / 'skillut.db').exists())
            # Exercise the real CLI and Flask app without opening a port.
            subprocess.run([sys.executable, '-c', """
from unittest.mock import patch
from skillut.cli import main
with patch('flask.Flask.run', autospec=True) as run:
    main()
app = run.call_args.args[0]
app.testing = True
client = app.test_client()
assert client.get('/').status_code == 302
assert client.get('/login').status_code == 200
response = client.post('/login', data=dict(username='tester', password='test-only'))
assert response.status_code == 302
with app.app_context():
    app.extensions['svc'].store.upsert_skill({'skill_code': 'demo', 'class': 'R'})
assert client.get('/skills').status_code == 200
assert client.get('/').status_code == 200
""", 'serve'], env=env, check=True, timeout=15)
