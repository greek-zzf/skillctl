"""Runs the real CLI and panel against a throwaway home directory. Standard library only.

    python -m unittest discover -s tests -v
"""
import io, json, os, re, shutil, subprocess, sys, tempfile, time, unittest, urllib.error, urllib.request, zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = str(ROOT / 'skillctl.py')
WIN = os.name == 'nt'
URL = 'http://127.0.0.1:8765'
# A space and non-ASCII characters, as in many real Windows user names
TMP = Path(os.path.realpath(tempfile.mkdtemp(prefix='skillctl test-')))
HOME = TMP / '用户 A'
HOME.mkdir()
ENV = {**os.environ, 'HOME': str(HOME), 'USERPROFILE': str(HOME),
       'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}
os.environ.update(HOME=str(HOME), USERPROFILE=str(HOME))
sys.path.insert(0, str(ROOT))
import skillctl as sk  # noqa: E402  (reads the home directory on import)

STORE = HOME / 'skill-sources'


def skill(path, desc='说明'):
    path.mkdir(parents=True)
    (path / 'SKILL.md').write_text(f'---\nname: {path.name}\ndescription: {desc}\n---\n\n正文\n', encoding='utf-8')
    return path


def cli(*args):
    return subprocess.run([sys.executable, SCRIPT, *args], env=ENV, capture_output=True, text=True, encoding='utf-8', errors='replace')


def git(cwd, *args):
    subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, env=ENV)


def tearDownModule():
    os.chdir(ROOT)
    sk._rmtree(str(TMP))


class Base(unittest.TestCase):
    def setUp(self):
        sk._rmtree(str(HOME))
        for a in ('.claude', '.cursor', '.codex'):
            (HOME / a / 'skills').mkdir(parents=True)

    def state(self, **agents):
        (STORE / '_hub').mkdir(parents=True, exist_ok=True)
        (STORE / '_hub' / 'state.json').write_text(json.dumps({'agents': agents}), encoding='utf-8')

    def ok(self, *args):
        r = cli(*args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def assertLinked(self, link, target):
        self.assertTrue(sk._is_link(str(link)), f'{link} is not a link')
        self.assertTrue(os.path.samefile(link, target))


class Cli(Base):
    def test_sync_links_and_unlink_keeps_source(self):
        src = skill(STORE / 'mine' / 'weekly')
        self.state(claude=['weekly'], cursor=['weekly'])
        self.ok('sync')
        self.assertLinked(HOME / '.claude/skills/weekly', src)
        (src / 'SKILL.md').write_text('changed', encoding='utf-8')
        self.assertEqual((HOME / '.cursor/skills/weekly/SKILL.md').read_text(encoding='utf-8'), 'changed')
        self.state(claude=[], cursor=['weekly'])
        self.ok('sync')
        self.assertFalse(os.path.lexists(HOME / '.claude/skills/weekly'))
        self.assertTrue((src / 'SKILL.md').is_file(), 'removing a link must not touch the skill itself')

    def test_npx_install_is_adopted(self):
        staged = skill(HOME / '.agents/skills/from-npx')
        sk._link_dir(str(staged), str(HOME / '.claude/skills/from-npx'))
        self.ok('sync')
        self.assertLinked(HOME / '.claude/skills/from-npx', STORE / 'vendor/from-npx')
        self.assertFalse(staged.exists())

    def test_broken_link_is_cleaned(self):
        gone = skill(TMP / 'gone')
        link = HOME / '.claude/skills/old'
        sk._link_dir(str(gone), str(link))
        shutil.rmtree(gone)
        self.assertTrue(sk._is_link(str(link)))
        self.ok('sync')
        self.assertFalse(os.path.lexists(link))

    def test_fork_and_rm(self):
        skill(STORE / 'vendor/pack/skills/pdf')
        self.state(claude=['pdf'])
        self.ok('sync')
        self.ok('fork', 'pdf')
        self.assertLinked(HOME / '.claude/skills/pdf', STORE / 'mine/pdf')
        self.ok('rm', 'pdf')
        self.assertFalse((STORE / 'mine/pdf').exists())
        self.assertLinked(HOME / '.claude/skills/pdf', STORE / 'vendor/pack/skills/pdf')
        self.assertEqual(len(list((STORE / '_hub/trash').rglob('SKILL.md'))), 1)

    def test_git_pack_update(self):
        up = TMP / 'upstream'
        sk._rmtree(str(up)) if up.exists() else None
        skill(up / 'skills/pdf', 'v1')
        git(up, 'init', '-q', '-b', 'main'); git(up, 'add', '.'); git(up, 'commit', '-qm', '1')
        (STORE / 'vendor').mkdir(parents=True)
        subprocess.run(['git', 'clone', '-q', str(up), str(STORE / 'vendor/pack')], check=True, env=ENV)
        (up / 'skills/pdf/SKILL.md').write_text('---\nname: pdf\ndescription: 第二版\n---\n', encoding='utf-8')
        git(up, 'commit', '-qam', '2')
        self.assertEqual(cli('outdated').returncode, 1)
        self.ok('update', 'pdf')
        self.assertIn('第二版', (STORE / 'vendor/pack/skills/pdf/SKILL.md').read_text(encoding='utf-8'))
        # git keeps its objects read-only; the folder must still be removable
        sk._rmtree(str(STORE / 'vendor/pack'))
        self.assertFalse((STORE / 'vendor/pack').exists())

    @unittest.skipUnless(WIN, 'Windows file locking')
    def test_folder_in_use_is_left_whole(self):
        src = skill(STORE / 'mine' / 'busy')
        (src / 'other.txt').write_text('x')
        with open(src / 'SKILL.md', encoding='utf-8'):
            with self.assertRaises(ValueError):
                sk._move(str(src), str(TMP / 'moved'))
        self.assertEqual(sorted(p.name for p in src.iterdir()), ['SKILL.md', 'other.txt'])

    @unittest.skipUnless(WIN, 'Windows launcher')
    def test_cmd_launcher(self):
        r = subprocess.run(['cmd', '/c', str(ROOT / 'skillctl.cmd'), 'ls', 'claude'], env=ENV, capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Claude Code (~/.claude/skills)', r.stdout)


class Panel(Base):
    def setUp(self):
        super().setUp()
        for i in range(12):
            skill(STORE / f'vendor/s{i:02d}')
        skill(STORE / 'vendor/pack/skills/deep')
        self.state(claude=['s00'], cursor=[], codex=[], chatgpt=['s00', 'deep'])
        self.srv = subprocess.Popen([sys.executable, SCRIPT, 'ui', '--no-open'], env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(self.stop)
        page, deadline = '', time.time() + 15   # starting must be quick, too
        while not page:
            try:
                page = urllib.request.urlopen(URL).read().decode()
            except OSError:
                if self.srv.poll() is not None:
                    self.fail('panel exited: ' + self.srv.stderr.read().decode('utf-8', 'replace'))
                if time.time() > deadline:
                    self.fail('panel did not start within 15 s')
                time.sleep(0.1)
        self.token = re.search(r'skillctl-token" content="([^"]+)', page).group(1)

    def stop(self):
        self.srv.terminate()
        self.srv.wait()
        self.srv.stderr.close()

    def req(self, path, body=None, raw=None, **headers):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        q = urllib.request.Request(URL + path, data=data, headers={'X-Skillctl-Token': self.token, **{k.replace('_', '-'): v for k, v in headers.items()}})
        try:
            with urllib.request.urlopen(q) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def apply(self, agent, name, on=True):
        return self.req('/api/apply', {'changes': [{'agent': agent, 'skill': name, 'on': on}]})

    def test_paths_are_short_and_uniform(self):
        _, d = self.req('/api/data')
        paths = {s['name']: s['path'] for s in d['skills']}
        self.assertEqual(paths['deep'], '~/skill-sources/vendor/pack/skills/deep')
        self.assertEqual({a['id']: a['dir'] for a in d['agents']}['claude'], '~/.claude/skills')

    def test_parallel_changes_from_panel_and_cli_all_survive(self):
        jobs = [(a, f's{i:02d}') for a in ('claude', 'cursor', 'codex') for i in range(1, 12)]
        with ThreadPoolExecutor(10) as ex:
            res = [ex.submit(self.apply, *j) for j in jobs]
            reads = [ex.submit(self.req, '/api/data') for _ in range(20)]
            clis = [ex.submit(cli, 'sync') for _ in range(4)]
            self.assertEqual({r.result()[0] for r in res + reads}, {200})
            self.assertEqual([c.result().stderr for c in clis], [''] * 4)
        for a, n in jobs:
            self.assertLinked(HOME / f'.{a}/skills/{n}', STORE / 'vendor' / n)

    def test_native_folder_is_backed_up_then_linked(self):
        skill(HOME / '.codex/skills/s03')
        self.assertEqual(self.apply('codex', 's03')[0], 400)
        code, r = self.req('/api/doctor/fix', {'action': 'use_catalog', 'agentId': 'codex', 'name': 's03'})
        self.assertEqual(code, 200, r)
        self.assertLinked(HOME / '.codex/skills/s03', STORE / 'vendor/s03')
        self.assertEqual(len(list((STORE / '_hub/trash').rglob('SKILL.md'))), 1)

    def test_adopt_native_folder(self):
        skill(HOME / '.cursor/skills/mine-only')
        code, r = self.req('/api/doctor/fix', {'action': 'adopt', 'agentId': 'cursor', 'name': 'mine-only'})
        self.assertEqual(code, 200, r)
        self.assertLinked(HOME / '.cursor/skills/mine-only', STORE / 'vendor/mine-only')

    def test_external_link_is_not_ours(self):
        other = skill(TMP / f'elsewhere-{time.time_ns()}')
        sk._link_dir(str(other), str(HOME / '.claude/skills/ext'))
        _, d = self.req('/api/data')
        self.assertIn('ext', next(a for a in d['agents'] if a['id'] == 'claude')['native'])
        self.assertEqual(self.req('/api/doctor/fix', {'action': 'unlink_external', 'scope': 'agent', 'agentId': 'claude', 'name': 'ext'})[0], 200)
        self.assertFalse(os.path.lexists(HOME / '.claude/skills/ext'))
        self.assertTrue((other / 'SKILL.md').is_file())

    def zip(self, *names):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            for n in names:
                z.writestr(n, '---\nname: x\ndescription: 新的\n---\n')
        return buf.getvalue()

    def test_install_zip_and_reject_escapes(self):
        code, p = self.req('/api/install/preview-upload', raw=self.zip('box/hello/SKILL.md'), Content_Type='application/zip', X_Filename='box.zip')
        self.assertEqual(code, 200, p)
        code, r = self.req('/api/install/commit', {'token': p['token'], 'origin': 'mine', 'enableAgents': ['claude'],
                                                   'items': [{'id': x['id'], 'action': 'install'} for x in p['skills']]})
        self.assertEqual(code, 200, r)
        self.assertLinked(HOME / '.claude/skills/hello', STORE / 'mine/hello')
        for bad in ('../../evil/SKILL.md', 'C:/evil/SKILL.md', *(['a/C:evil/SKILL.md'] if WIN else [])):
            code, r = self.req('/api/install/preview-upload', raw=self.zip(bad), Content_Type='application/zip', X_Filename='bad.zip')
            self.assertFalse(code == 200 and r.get('skills'), bad)

    def test_pack(self):
        code, r = self.req('/api/pack', {'agent': 'chatgpt'})
        self.assertEqual(code, 200, r)
        self.assertEqual(sorted(os.listdir(r['path'])), ['deep.zip', 's00.zip'])
        self.assertEqual(zipfile.ZipFile(os.path.join(r['path'], 'deep.zip')).namelist(), ['deep/SKILL.md'])

    def test_writes_need_the_page(self):
        self.assertEqual(self.req('/api/delete', {'skills': ['s00']}, X_Skillctl_Token='nope')[0], 403)
        self.assertEqual(self.req('/api/delete', {'skills': ['s00']}, Origin='https://evil.example')[0], 403)
        self.assertTrue((STORE / 'vendor/s00').exists())

    def test_second_panel_says_port_is_taken(self):
        r = cli('ui', '--no-open')
        self.assertEqual(r.returncode, 1)
        self.assertIn('已被占用', r.stderr)


if __name__ == '__main__':
    unittest.main()
