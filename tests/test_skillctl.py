"""Runs the real CLI and panel against a throwaway home directory. Standard library only.

    python -m unittest discover -s tests -v
"""
import hashlib, io, json, os, re, shutil, subprocess, sys, tempfile, time, unittest, urllib.error, urllib.request, zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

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


def fake_key(n=0):
    """Looks like a GitHub token. Put together here, so that no scanner finds one in this file."""
    return 'ghp_' + hashlib.sha256(b'%d' % n).hexdigest()[:36]


def skill(path, desc='说明'):
    path.mkdir(parents=True)
    (path / 'SKILL.md').write_text(f'---\nname: {path.name}\ndescription: {desc}\n---\n\n正文\n', encoding='utf-8')
    return path


def cli(*args):
    # no keyboard: in a real terminal the first-run question would otherwise wait for an answer nobody sees
    return subprocess.run([sys.executable, SCRIPT, *args], env=ENV, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding='utf-8', errors='replace')


def git(cwd, *args):
    return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, text=True, encoding='utf-8', env=ENV).stdout.strip()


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

    def enabled(self, agent):
        return json.loads((STORE / '_hub/state.json').read_text(encoding='utf-8'))['agents'][agent]

    def ok(self, *args):
        r = cli(*args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def assertLinked(self, link, target):
        self.assertTrue(sk._is_link(str(link)), f'{link} is not a link')
        self.assertTrue(os.path.samefile(link, target))


class Cli(Base):
    def test_empty_only_a_part_of_the_trash(self):
        day = lambda n: time.strftime('%Y%m%d-%H%M%S', time.localtime(time.time() - n * 86400))
        for stamp, name in ((day(45), 'old'), (day(31), 'older-than-a-month'), (day(3), 'fresh'), (day(3), 'fresh-too')):
            skill(STORE / '_hub/trash' / stamp / 'skill-sources/mine' / name)
        names = lambda: sorted(x['name'] for x in sk.trash_items())
        for bad in ({'days': 0}, {'days': None, 'item_id': 'no/such'}, {'days': '30'}, {'item_id': '../state.json'}):
            with self.assertRaises(ValueError):
                sk.empty_trash(**bad)
        self.assertEqual(len(names()), 4)
        sk.empty_trash(days=30)
        self.assertEqual(names(), ['fresh', 'fresh-too'])
        self.assertEqual(len(os.listdir(STORE / '_hub/trash')), 1, 'no empty folders stay behind')
        sk.empty_trash(item_id=next(x['id'] for x in sk.trash_items() if x['name'] == 'fresh'))
        self.assertEqual(names(), ['fresh-too'])
        sk.empty_trash()
        self.assertEqual(names(), [])

    def test_read_a_skill_before_using_it(self):
        src = skill(STORE / 'mine/solo')
        (src / 'scripts').mkdir(); (src / 'scripts/run.py').write_text('x', encoding='utf-8')
        r = sk.read_skill('solo')
        self.assertIn('正文', r['text'])
        self.assertEqual((r['files'], r['cut']), (['SKILL.md', 'scripts/run.py'], False))
        skill(HOME / '.claude/skills/loose', '散落的')
        self.state(claude=[])
        version = sk.adopt_plan()[0]['versions'][0]['id']
        self.assertIn('散落的', sk.read_skill('loose', version)['text'])
        for bad in (('nobody',), ('loose', 'x'), ('../solo',)):
            with self.assertRaises(ValueError):
                sk.read_skill(*bad)

    def test_a_note_is_only_for_the_panel(self):
        src = skill(STORE / 'vendor' / 'solo')
        before = (src / 'SKILL.md').read_bytes()
        sk.set_note('solo', '拆分 PDF')
        note = lambda: [x['note'] for x in sk.api_data()['skills'] if x['name'] == 'solo']
        self.assertEqual((note(), (src / 'SKILL.md').read_bytes()), (['拆分 PDF'], before))
        sk.remove_skills(['solo'])
        sk.restore_trash(sk.trash_items()[0]['id'])
        self.assertEqual(note(), ['拆分 PDF'], 'picked up from the trash with its note')
        with self.assertRaises(ValueError):
            sk.set_note('solo', '长' * 201)
        with self.assertRaises(ValueError):
            sk.set_note('nobody', 'x')
        sk.set_note('solo', ' ')
        self.assertEqual(note(), [''])

    def test_take_a_whole_set_from_its_repository(self):
        repo = TMP / 'fake repo'
        sk._rmtree(str(repo)) if repo.exists() else None
        for n, d in (('kv', '新版'), ('r2', '说明'), ('mine-too', '仓库的'), ('unused', '说明')):
            skill(repo / 'skills' / n, d)
        skill(STORE / 'mine' / 'mine-too')
        for a in ('.claude', '.codex'):
            skill(HOME / a / 'skills/kv', '旧版'); skill(HOME / a / 'skills/r2')
        skill(HOME / '.cursor/skills/other')
        self.state(claude=[], codex=[], cursor=[])
        self.assertEqual({g['name']: g['known'] for g in sk.adopt_plan()}, {'kv': False, 'r2': False, 'other': False})
        tree = {'sha': 'c' * 40, 'tree': [{'type': 'tree', 'path': f'skills/{n}', 'sha': n.ljust(40, '0')} for n in ('kv', 'r2')]}

        def fetch(parsed, tmp):
            shutil.copytree(repo, f'{tmp}/repo')
            return f'{tmp}/repo', 'c' * 40, tree, []
        with mock.patch.object(sk, '_fetch_github_to_dir', fetch):
            plan = sk.adopt_repo_plan('github.com/acme/skills')
            self.assertEqual([(x['name'], x['same'], x['where']) for x in plan['rows']],
                             [('kv', False, ['claude', 'codex']), ('r2', True, ['claude', 'codex'])])
            diff = sk.adopt_repo_diff(plan['token'], 'kv')['files']
            self.assertEqual([(f['path'], f['add'], f['del']) for f in diff], [('SKILL.md', 1, 1)])
            with self.assertRaises(ValueError):
                sk.adopt_from_repo(plan['token'], ['kv', 'other'])   # not from there: nothing happens at all
            self.assertFalse(sk._is_link(str(HOME / '.claude/skills/kv')))
            res = sk.adopt_from_repo(plan['token'], ['kv', 'r2'])
        self.assertEqual((res['errors'], res['done']), ([], 2))
        store = STORE / 'vendor/acme-skills'
        for a in ('.claude', '.codex'):
            self.assertLinked(HOME / a / 'skills/kv', store / 'kv')
        self.assertIn('新版', (store / 'kv/SKILL.md').read_text(encoding='utf-8'))
        self.assertFalse((store / 'unused').exists())
        self.assertEqual(sum(x['name'] == 'kv' and x['desc'] == '旧版' for x in sk.trash_items()), 2, 'the loose copies can be restored')
        self.assertEqual(sk.load_lock()['kv']['source'], 'acme/skills')   # so updates are offered from now on
        with self.assertRaises(ValueError):
            sk.adopt_repo_diff(plan['token'], 'kv')   # the download is gone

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
        self.ok('sync', '--yes')
        self.assertLinked(HOME / '.claude/skills/from-npx', STORE / 'vendor/from-npx')
        self.assertLinked(staged, STORE / 'vendor/from-npx')
        self.state(claude=['from-npx'], shared=[])   # the installer's link goes through the shared folder
        self.ok('sync')
        self.assertFalse(os.path.lexists(staged))
        self.assertLinked(HOME / '.claude/skills/from-npx', STORE / 'vendor/from-npx')

    def test_tools_that_read_the_shared_folder_keep_their_skills(self):
        """`npx skills` links nothing for Codex or Cursor: they read ~/.agents/skills themselves."""
        staged = skill(HOME / '.agents/skills/uni', 'v1')
        self.ok('sync', '--yes')
        self.assertLinked(staged, STORE / 'vendor/uni')
        self.assertEqual(self.enabled('shared'), ['uni'])
        self.assertEqual(self.ok('sync').strip(), '已是最新')
        os.unlink(staged)                      # installing it again replaces our link with a real folder
        skill(staged, 'v2')
        self.ok('sync')
        self.assertLinked(staged, STORE / 'vendor/uni')
        self.assertIn('v2', (staged / 'SKILL.md').read_text(encoding='utf-8'))
        self.assertEqual(self.ok('doctor').strip(), '✓ 没有问题')

    def test_shared_skill_with_an_old_copy_in_the_store_stays_on(self):
        for state in (None, {'claude': []}):   # first run; upgrade from a version without the shared column
            with self.subTest(state):
                self.setUp()
                skill(STORE / 'vendor/uni', 'v1')
                if state:
                    self.state()
                    (STORE / '_hub/state.json').write_text(json.dumps({'agents': state, 'known': ['uni']}), encoding='utf-8')
                staged = skill(HOME / '.agents/skills/uni', 'v2')
                self.ok('sync', '--yes')
                self.assertLinked(staged, STORE / 'vendor/uni')
                self.assertIn('v2', (staged / 'SKILL.md').read_text(encoding='utf-8'))
                self.assertEqual(self.enabled('claude'), [])

    def test_shared_folder_is_switched_like_any_tool(self):
        src = skill(STORE / 'mine/one')
        self.state(claude=['one'], shared=['one'])
        self.ok('sync')
        self.assertLinked(HOME / '.agents/skills/one', src)
        self.state(claude=['one'], shared=[])
        self.ok('sync')
        self.assertFalse(os.path.lexists(HOME / '.agents/skills/one'))
        self.assertLinked(HOME / '.claude/skills/one', src)

    def test_upgrade_takes_over_existing_links_in_the_shared_folder(self):
        src, other = skill(STORE / 'mine/one'), skill(TMP / f'app-{time.time_ns()}')
        (HOME / '.agents/skills').mkdir(parents=True)
        sk._link_dir(str(src), str(HOME / '.agents/skills/one'))
        sk._link_dir(str(other), str(HOME / '.agents/skills/app'))
        self.state(claude=[])
        f = STORE / '_hub/state.json'
        f.write_text(json.dumps({**json.loads(f.read_text(encoding='utf-8')), 'doctor_ignored': ['staging|staging|app']}), encoding='utf-8')
        self.ok('sync')
        self.assertEqual(self.enabled('shared'), ['one'])
        self.assertLinked(HOME / '.agents/skills/app', other)
        self.assertEqual(self.ok('doctor').strip(), '✓ 没有问题', 'what was ignored before stays ignored')

    def test_tool_folder_that_is_a_link_to_the_shared_folder(self):
        os.rmdir(HOME / '.claude/skills')
        skill(HOME / '.agents/skills/uni')
        sk._link_dir(str(HOME / '.agents/skills'), str(HOME / '.claude/skills'))
        self.assertNotIn('留在原处', cli('sync').stdout)
        self.ok('sync', '--yes')
        self.assertLinked(HOME / '.claude/skills/uni', STORE / 'vendor/uni')
        self.assertEqual(self.ok('sync').strip(), '已是最新', 'one folder must not be managed twice')

    def test_shared_folder_that_is_a_link_into_the_store(self):
        src = skill(STORE / 'vendor/one')
        (HOME / '.agents').mkdir()
        sk._link_dir(str(STORE / 'vendor'), str(HOME / '.agents/skills'))
        self.state(claude=['one'])
        self.ok('sync')
        self.assertFalse(sk._is_link(str(src)))
        self.assertTrue((src / 'SKILL.md').is_file())
        self.assertFalse((STORE / '_hub/trash').exists())

    def test_missing_source_keeps_its_switches(self):
        skill(STORE / 'vendor/one'); skill(STORE / 'mine/two')
        self.state(claude=['one', 'two'], cursor=['one'])
        self.ok('sync')
        (STORE / 'vendor').rename(HOME / 'unplugged')
        self.ok('sync'); self.ok('sync')
        self.assertEqual(self.enabled('claude'), ['one', 'two'])
        self.assertEqual(self.ok('doctor').count('源文件夹不见了'), 2)
        self.assertIn('one（源不见了）', self.ok('ls', 'cursor'))
        (HOME / 'unplugged').rename(STORE / 'vendor')
        self.ok('sync')
        for a in ('.claude', '.cursor'):
            self.assertLinked(HOME / a / 'skills/one', STORE / 'vendor/one')
        self.assertEqual(self.ok('doctor').strip(), '✓ 没有问题')

    def test_deleting_on_purpose_forgets_the_switches(self):
        skill(STORE / 'mine/one')
        self.state(claude=['one'])
        self.ok('sync')
        self.ok('rm', 'one')
        self.assertEqual(self.enabled('claude'), [])
        self.assertEqual(self.ok('doctor').strip(), '✓ 没有问题')

    def test_skill_removed_upstream_forgets_the_switches(self):
        up = TMP / f'removed-{time.time_ns()}'
        skill(up / 'skills/pdf'); skill(up / 'skills/old')
        git(up, 'init', '-q', '-b', 'main'); git(up, 'add', '.'); git(up, 'commit', '-qm', '1')
        (STORE / 'vendor').mkdir(parents=True)
        subprocess.run(['git', 'clone', '-q', str(up), str(STORE / 'vendor/pack')], check=True, env=ENV)
        self.state(claude=['pdf', 'old'])
        self.ok('sync')
        git(up, 'mv', 'skills/old', 'skills/renamed')
        (up / 'skills/pdf/SKILL.md').write_text('---\nname: pdf\ndescription: v2\n---\n', encoding='utf-8')
        git(up, 'commit', '-qam', '2')
        self.ok('update', 'pdf')               # pulls the whole repository
        self.assertEqual(self.enabled('claude'), ['pdf'])
        self.assertFalse(os.path.lexists(HOME / '.claude/skills/old'))
        self.assertEqual(self.ok('doctor').strip(), '✓ 没有问题')

    def test_first_run_changes_nothing_before_a_yes(self):
        staged = skill(HOME / '.agents/skills/uni')
        skill(HOME / '.claude/skills/own')
        # Apple's Python keeps its own cache in ~/Library
        look = lambda: sorted(str(p.relative_to(HOME)) for p in HOME.rglob('*') if p.relative_to(HOME).parts[0] != 'Library')
        before = look()
        for args in (['sync'], ['update'], ['rm', 'uni'], ['fork', 'uni'], ['ls'], ['doctor'], ['outdated']):
            r = cli(*args)
            self.assertEqual(r.returncode, 0 if args[0] in ('ls', 'doctor', 'outdated') else 1, f'{args}: {r.stdout}{r.stderr}')
            self.assertEqual(look(), before, args)
        out = cli('sync').stdout
        self.assertIn('~/.agents/skills/uni  ->  ~/skill-sources/vendor/uni', out)
        self.assertIn('~/.claude/skills/own', out)
        self.ok('sync', '--yes')
        self.assertLinked(staged, STORE / 'vendor/uni')
        self.assertFalse(sk._is_link(str(HOME / '.claude/skills/own')))
        skill(HOME / '.agents/skills/later')
        self.ok('sync')                        # only the first run asks
        self.assertLinked(HOME / '.agents/skills/later', STORE / 'vendor/later')

    def test_first_run_warns_when_the_whole_store_is_gone(self):
        src = skill(STORE / 'mine/one')
        self.state(claude=['one'])
        self.ok('sync')
        STORE.rename(HOME / 'moved')
        r = cli('sync')
        self.assertEqual(r.returncode, 1)
        self.assertIn('源文件夹不见了', r.stdout)
        self.assertFalse(STORE.exists())
        (HOME / 'moved').rename(STORE)
        self.assertLinked(HOME / '.claude/skills/one', src)

    def test_broken_link_is_cleaned(self):
        gone = skill(TMP / 'gone')
        link = HOME / '.claude/skills/old'
        sk._link_dir(str(gone), str(link))
        shutil.rmtree(gone)
        self.assertTrue(sk._is_link(str(link)))
        self.assertIn('~/.claude/skills/old', cli('sync').stdout, 'the first run says so before removing it')
        self.ok('sync', '--yes')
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

    def upstream(self, *names):
        """A repository to update from, and a clone of it in vendor/."""
        up = TMP / f'up-{self._testMethodName}'
        for n in names:
            skill(up / 'skills' / n, 'v1')
        git(TMP, 'init', '-q', '-b', 'main', str(up))
        git(up, 'add', '.')
        git(up, 'commit', '-qm', 'one')
        (STORE / 'vendor').mkdir(parents=True, exist_ok=True)
        git(TMP, 'clone', '-q', str(up), str(STORE / 'vendor/pack'))
        return up

    def test_rollback_of_a_pack_brings_files_and_switches_back(self):
        up = self.upstream('keep', 'gone')
        self.state(claude=['keep', 'gone'], codex=['gone'])
        self.ok('sync')
        self.assertEqual(self.ok('rollback').strip(), '没有可以换回的旧版')
        (up / 'skills/keep/SKILL.md').write_text('v2', encoding='utf-8')
        shutil.rmtree(up / 'skills/gone')
        git(up, 'add', '-A')
        git(up, 'commit', '-qm', 'two')
        self.ok('update')
        self.assertFalse(os.path.lexists(HOME / '.claude/skills/gone'))
        self.assertIn('pack', self.ok('rollback'))
        self.ok('rollback', 'keep')
        self.assertIn('v1', (HOME / '.claude/skills/keep/SKILL.md').read_text(encoding='utf-8'))
        self.assertLinked(HOME / '.codex/skills/gone', STORE / 'vendor/pack/skills/gone')
        self.assertEqual(self.enabled('claude'), ['gone', 'keep'])
        self.assertEqual({x['name']: x['status'] for x in sk.api_data()['updates']['items']},
                         {'keep': 'outdated', 'gone': 'removed'}, 'the update must be on offer again')
        self.assertEqual(self.ok('rollback').strip(), '没有可以换回的旧版')
        self.ok('update')
        self.assertEqual((HOME / '.claude/skills/keep/SKILL.md').read_text(encoding='utf-8'), 'v2')

    def test_rollback_never_overwrites_your_edits(self):
        up = self.upstream('one')
        self.state(claude=['one'])
        self.ok('sync')
        (up / 'skills/one/SKILL.md').write_text('v2', encoding='utf-8')
        git(up, 'commit', '-qam', 'two')
        self.ok('update')
        mine = STORE / 'vendor/pack/skills/one/SKILL.md'
        mine.write_text('v2 and mine', encoding='utf-8')
        r = cli('rollback', 'pack')
        self.assertEqual(r.returncode, 1)
        self.assertIn('你改过的文件', r.stderr)
        self.assertEqual(mine.read_text(encoding='utf-8'), 'v2 and mine')
        self.assertIn('pack', self.ok('rollback'), 'a refused rollback stays on offer')

    def test_rollback_of_a_single_skill(self):
        """`npx skills update` puts the new folder into ~/.agents/skills; here a stand-in does."""
        skill(STORE / 'vendor/solo', 'v1')
        self.state(claude=['solo'])
        entry = lambda h: {'source': 'a/b', 'skillPath': 'solo/SKILL.md', 'skillFolderHash': h}
        self.ok('sync')
        lock = HOME / '.agents/.skill-lock.json'
        lock.write_text(json.dumps({'version': 3, 'skills': {'solo': entry('old')}}), encoding='utf-8')
        real, works = subprocess.run, True

        def run(cmd, *a, **k):
            if 'skills' not in cmd:
                return real(cmd, *a, **k)
            if works:
                skill(HOME / '.agents/skills/solo', 'v2')
                lock.write_text(json.dumps({'version': 3, 'skills': {'solo': entry('new')}}), encoding='utf-8')
            return subprocess.CompletedProcess(cmd, 0 if works else 1, '', '')
        target = [{'name': 'solo', 'via': 'lock'}]
        with mock.patch.object(sk.subprocess, 'run', run):
            works = False
            sk._perform_updates([], None, target, [])
            self.assertEqual(sk.rollbacks(), [], 'nothing changed, so there is nothing to go back to')
            works = True
            sk._perform_updates([], None, target, [])
        text = lambda: (HOME / '.claude/skills/solo/SKILL.md').read_text(encoding='utf-8')
        self.assertIn('v2', text())
        self.assertEqual([x['id'] for x in sk.rollbacks()], ['one:solo'])
        sk.roll_back('one:solo')
        self.assertIn('v1', text())
        self.assertEqual(sk.load_lock()['solo']['skillFolderHash'], 'old')
        self.assertEqual([x['status'] for x in sk.api_data()['updates']['items']], ['outdated'])
        self.assertEqual(sk.rollbacks(), [])
        with self.assertRaises(ValueError):
            sk.roll_back('one:solo')

    def test_works_without_git_and_a_failed_check_is_reported(self):
        """Even without git installed, local operations work and update reports the missing git."""
        up = TMP / 'optional'
        skill(up / 'skills/pdf')
        git(up, 'init', '-q', '-b', 'main'); git(up, 'add', '.'); git(up, 'commit', '-qm', '1')
        (STORE / 'vendor').mkdir(parents=True)
        subprocess.run(['git', 'clone', '-q', str(up), str(STORE / 'vendor/pack')], check=True, env=ENV)
        skill(STORE / 'mine/weekly')
        self.state(claude=['weekly', 'pdf'])
        empty = TMP / 'no tools'
        empty.mkdir()
        env = {**ENV, 'PATH': str(empty), 'PYTHONIOENCODING': 'utf-8'}
        run = lambda *a: subprocess.run([sys.executable, SCRIPT, *a], env=env, capture_output=True, text=True, encoding='utf-8')
        for args in (['sync'], ['ls'], ['doctor'], ['fork', 'pdf'], ['rm', 'weekly']):
            r = run(*args)
            self.assertEqual(r.returncode, 0, f'{args}: {r.stdout}{r.stderr}')
        self.assertLinked(HOME / '.claude/skills/pdf', STORE / 'mine/pdf')
        sk._rmtree(str(STORE / 'mine/pdf'))
        r = run('update')
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn('需要先安装 git', r.stdout)

    @unittest.skipUnless(WIN, 'Windows file locking')
    def test_folder_in_use_is_left_whole(self):
        src = skill(STORE / 'mine' / 'busy')
        (src / 'other.txt').write_text('x')
        with open(src / 'SKILL.md', encoding='utf-8'):
            with self.assertRaises(ValueError):
                sk._move(str(src), str(TMP / 'moved'))
        self.assertEqual(sorted(p.name for p in src.iterdir()), ['SKILL.md', 'other.txt'])

    def test_github_address_may_be_pasted_without_https(self):
        for text in ('github.com/obra/superpowers', 'www.github.com/obra/superpowers/', 'https://github.com/obra/superpowers', 'obra/superpowers'):
            with self.subTest(text):
                self.assertEqual(sk.parse_github_url(text)['repoUrl'], 'https://github.com/obra/superpowers')

    @unittest.skipUnless(WIN, 'Windows launcher')
    def test_cmd_launcher(self):
        r = subprocess.run(['cmd', '/c', str(ROOT / 'skillctl.cmd'), 'ls', 'claude'], env=ENV, capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Claude Code (~/.claude/skills)', r.stdout)


@unittest.skipIf(WIN, 'only the Mac app starts it like this')
class MacApp(Base):
    def start(self, **env):
        srv = subprocess.Popen([sys.executable, SCRIPT, 'ui', '--app'], env={**ENV, **env}, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding='utf-8')
        def stop():
            srv.kill(); srv.wait(); srv.stdout.close(); srv.stdin.close()
        self.addCleanup(stop)
        line = srv.stdout.readline()
        return srv, re.search(r'http://127\.0\.0\.1:\d+', line).group()

    def test_runs_next_to_another_panel_and_stops_with_the_app(self):
        first, a = self.start()
        second, b = self.start()
        self.assertNotEqual(a, b)
        for srv, url in ((first, a), (second, b)):
            self.assertIn('skillctl-token', urllib.request.urlopen(url).read().decode())
            srv.stdin.close()
            self.assertEqual(srv.wait(timeout=10), 0)

    def test_finishes_what_it_is_doing_before_it_stops(self):
        code = ("import os, sys, threading, time; sys.path.insert(0, sys.argv.pop()); import skillctl as sk\n"
                "def work():\n    with sk._STATE_LOCK:\n        print('at it', flush=True); time.sleep(1.5); print('done', flush=True)\n"
                "threading.Thread(target=work).start(); time.sleep(.3); sk._stop_with_app(0)")
        r = subprocess.run([sys.executable, '-c', code, os.path.dirname(SCRIPT)], env=ENV, input='', capture_output=True, text=True, timeout=20)
        self.assertEqual((r.returncode, r.stdout.split('\n')[:2]), (0, ['at it', 'done']))

    def test_knows_what_the_shell_sets_up(self):
        shell = TMP / 'my shell'
        shell.write_text('#!/bin/sh\necho "Welcome!"\nexport HTTPS_PROXY=http://proxy.test:1 PATH="/my/tools:$PATH"\neval "$2"\n', encoding='utf-8')
        shell.chmod(0o755)
        code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); import skillctl as sk; sk._shell_environment(); print(sk.os.environ.get('HTTPS_PROXY'), sk.os.environ['PATH'])"
        run = lambda sh: subprocess.run([sys.executable, '-c', code], env={**{k: v for k, v in ENV.items() if k.upper() != 'HTTPS_PROXY'}, 'SHELL': str(sh)},
                                        capture_output=True, text=True, check=True).stdout.split(' ', 1)
        proxy, path = run(shell)
        self.assertEqual((proxy, path.split(':')[0]), ('http://proxy.test:1', '/my/tools'))
        self.assertIn('/opt/homebrew/bin', path)
        proxy, path = run('/no/such/shell')
        self.assertEqual(proxy, 'None')
        self.assertIn('/opt/homebrew/bin', path)


class WithPanel(Base):
    def start(self):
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


class FirstRun(WithPanel):
    def test_nothing_moves_until_confirmed(self):
        staged = skill(HOME / '.agents/skills/uni')
        skill(HOME / '.claude/skills/own')
        self.start()
        _, d = self.req('/api/data')
        self.assertEqual([m['name'] for m in d['takeover']['moves']], ['uni'])
        self.assertEqual([x['name'] for x in d['takeover']['stays']], ['own'])
        self.assertEqual(self.req('/api/doctor')[0], 200)
        self.assertEqual(self.req('/api/sync', {})[0], 409)
        self.assertEqual(self.req('/api/install/preview-upload', raw=b'x' * 20_000_000, Content_Type='application/zip')[0], 409)
        self.assertEqual(self.req('/api/takeover', {'names': []})[0], 400, 'the list on screen must be the current one')
        self.assertFalse(sk._is_link(str(staged)))
        self.assertFalse(STORE.exists())
        self.assertEqual(self.req('/api/takeover', {'names': ['uni']})[0], 200)
        self.assertEqual(self.req('/api/takeover', {'names': ['uni']})[0], 200, 'a second click does no harm')
        self.assertLinked(staged, STORE / 'vendor/uni')
        _, d = self.req('/api/data')
        self.assertNotIn('takeover', d)
        self.assertEqual({a['id']: a['enabled'] for a in d['agents']}['shared'], ['uni'])

    def test_nothing_to_confirm_goes_straight_in(self):
        skill(HOME / '.claude/skills/own')
        self.start()
        self.assertNotIn('takeover', self.req('/api/data')[1])


class Panel(WithPanel):
    def setUp(self):
        super().setUp()
        for i in range(12):
            skill(STORE / f'vendor/s{i:02d}')
        skill(STORE / 'vendor/pack/skills/deep')
        self.state(claude=['s00'], cursor=[], codex=[], chatgpt=['s00', 'deep'])
        self.start()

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

    def loose(self):
        code, r = self.req('/api/adopt')
        self.assertEqual(code, 200, r)
        return {g['name']: g for g in r['groups']}

    def adopt(self, **to):
        """to: name='mine' | 'vendor' | 'builtin', or (that, index of the version to keep)."""
        found = self.loose()
        rows = [(n, *(x if isinstance(x, tuple) else (x, 0))) for n, x in to.items()]
        return self.req('/api/adopt', {'items': [{'name': n, 'to': k, 'version': found[n]['versions'][i]['id']} for n, k, i in rows]})

    def trashed(self):
        return sorted(x['path'] for x in self.req('/api/trash')[1]['items'])

    def test_adopt_many_at_once(self):
        for a in ('.claude', '.cursor'):
            skill(HOME / a / 'skills/own')                 # the same in two tools
        skill(HOME / '.codex/skills/from-web')
        skill(HOME / '.codex/skills/later')
        lock = HOME / '.agents/.skill-lock.json'
        lock.parent.mkdir(exist_ok=True)
        lock.write_text(json.dumps({'version': 3, 'skills': {'from-web': {'source': 'a/b'}}}), encoding='utf-8')
        g = self.loose()
        self.assertEqual({n: (x['to'], len(x['versions']), x['unsure']) for n, x in g.items()},
                         {'own': ('mine', 1, False), 'from-web': ('vendor', 1, False), 'later': ('mine', 1, False)})
        code, r = self.adopt(**{'own': 'mine', 'from-web': 'vendor'})
        self.assertEqual((code, r['done'], r['errors']), (200, 2, []), r)
        for a in ('.claude', '.cursor'):
            self.assertLinked(HOME / a / 'skills/own', STORE / 'mine/own')
        self.assertLinked(HOME / '.codex/skills/from-web', STORE / 'vendor/from-web')
        self.assertFalse(sk._is_link(str(HOME / '.codex/skills/later')), 'what was not picked stays')
        self.assertEqual(self.trashed(), ['~/.cursor/skills/own'])

    def test_adopt_asks_which_version_and_keeps_the_other_in_the_trash(self):
        skill(HOME / '.claude/skills/dup', 'A'); skill(HOME / '.codex/skills/dup', 'B')
        g = self.loose()['dup']
        self.assertEqual([[w['agent'] for w in v['where']] for v in g['versions']], [['claude'], ['codex']])
        code, d = self.req('/api/adopt/diff', {'name': 'dup', 'a': g['versions'][0]['id'], 'b': g['versions'][1]['id']})
        self.assertEqual(code, 200, d)
        self.assertIn(['-', 'description: A'], d['files'][0]['lines'])
        self.assertIn(['+', 'description: B'], d['files'][0]['lines'])
        self.assertEqual(self.req('/api/adopt', {'items': [{'name': 'dup', 'to': 'mine', 'version': ''}]})[0], 400)
        (HOME / '.codex/skills/dup/new.txt').write_text('x')
        self.assertEqual(self.req('/api/adopt', {'items': [{'name': 'dup', 'to': 'mine', 'version': g['versions'][1]['id']}]})[0], 400,
                         'only what was shown may be taken')
        code, r = self.adopt(dup=('mine', 1))
        self.assertEqual((code, r['errors']), (200, []), r)
        self.assertIn('B', (STORE / 'mine/dup/SKILL.md').read_text(encoding='utf-8'))
        for a in ('.claude', '.codex'):
            self.assertLinked(HOME / a / 'skills/dup', STORE / 'mine/dup')
        self.assertEqual(self.trashed(), ['~/.claude/skills/dup'])

    def test_adopt_next_to_an_open_source_skill_leaves_the_original_alone(self):
        skill(HOME / '.codex/skills/deep', '改过的')         # vendor/pack has one of the same name
        self.assertEqual([v['inStore'] for v in self.loose()['deep']['versions']], [True, False])
        code, r = self.adopt(deep=('vendor', 1))
        self.assertEqual((code, r['errors']), (200, []), r)
        self.assertIn('改过的', (STORE / 'mine/deep/SKILL.md').read_text(encoding='utf-8'))
        self.assertIn('说明', (STORE / 'vendor/pack/skills/deep/SKILL.md').read_text(encoding='utf-8'))
        self.assertLinked(HOME / '.codex/skills/deep', STORE / 'mine/deep')
        self.assertEqual(self.trashed(), [])

    def test_adopt_keeping_the_store_version_or_replacing_an_own_one(self):
        skill(STORE / 'mine/note', '库里的')
        skill(HOME / '.codex/skills/note', '外面的')
        self.assertEqual(self.adopt(note=('mine', 0))[1]['errors'], [])
        self.assertLinked(HOME / '.codex/skills/note', STORE / 'mine/note')
        self.assertEqual(self.trashed(), ['~/.codex/skills/note'])
        skill(HOME / '.cursor/skills/note', '更新的')
        self.assertEqual(self.adopt(note=('mine', 1))[1]['errors'], [])
        self.assertIn('更新的', (STORE / 'mine/note/SKILL.md').read_text(encoding='utf-8'))
        self.assertEqual(self.trashed(), ['~/.codex/skills/note', '~/skill-sources/mine/note'])

    def test_adopt_points_out_skills_that_use_their_neighbours(self):
        (HOME / '.claude/skills/_shared').mkdir()
        for n, body in (('uses', '先读 ../_shared/rules.md'), ('deeper', ''), ('gone', '见 ../nothing/x.md'), ('inside', '见 scripts/../notes.md')):
            f = skill(HOME / '.claude/skills' / n) / 'SKILL.md'
            f.write_text(f.read_text(encoding='utf-8') + body, encoding='utf-8')
        ref = HOME / '.claude/skills/deeper/docs/a.md'
        ref.parent.mkdir()
        ref.write_text('见 ../../_shared/x.md', encoding='utf-8')
        self.assertEqual({n: g['needs'] for n, g in self.loose().items()},
                         {'uses': ['_shared'], 'deeper': ['_shared'], 'gone': [], 'inside': []})

    def test_adopt_one_failure_does_not_stop_the_others(self):
        (STORE / 'mine/bad/notes').mkdir(parents=True)      # a folder of that name that is no skill
        skill(HOME / '.claude/skills/bad'); skill(HOME / '.claude/skills/good')
        code, r = self.adopt(bad='mine', good='mine')
        self.assertEqual((code, r['done'], len(r['errors'])), (200, 1, 1), r)
        self.assertLinked(HOME / '.claude/skills/good', STORE / 'mine/good')
        self.assertTrue((HOME / '.claude/skills/bad/SKILL.md').is_file())
        self.assertTrue((STORE / 'mine/bad/notes').is_dir())

    def test_builtin_skills_are_left_alone(self):
        for n in ('s03', 'tool-own', 'codex-primary-runtime'):
            skill(HOME / '.codex/skills' / n)
        for n in ('s03', 'tool-own'):
            self.assertEqual(self.req('/api/doctor/fix', {'action': 'mark_builtin', 'agentId': 'codex', 'name': n})[0], 200)
        d = self.req('/api/doctor')[1]
        self.assertEqual([(x['name'], x['known']) for x in d['builtinItems']],
                         [('codex-primary-runtime', True), ('s03', False), ('tool-own', False)])
        self.assertEqual(([i for i in d['issues'] if i.get('agentId') == 'codex'], self.loose()), ([], {}))
        self.assertEqual(self.apply('codex', 's03')[0], 400)
        for body in ({'action': 'trash_entry'}, {'action': 'use_catalog'}):
            self.assertEqual(self.req('/api/doctor/fix', {**body, 'agentId': 'codex', 'name': 's03'})[0], 400)
        self.req('/api/sync', {})
        self.assertFalse(sk._is_link(str(HOME / '.codex/skills/s03')))
        self.assertEqual(self.apply('cursor', 's03')[0], 200, 'other tools can still use ours')
        self.req('/api/doctor/fix', {'action': 'unmark_builtin', 'agentId': 'codex', 'name': 'tool-own'})
        self.assertEqual(list(self.loose()), ['tool-own'])

    def test_builtin_can_be_marked_from_the_list(self):
        skill(HOME / '.claude/skills/tool-own'); skill(HOME / '.codex/skills/tool-own', '另一份')
        code, r = self.adopt(**{'tool-own': 'builtin'})
        self.assertEqual((code, r['errors']), (200, []), r)
        self.assertEqual({a['id']: a['builtin'] for a in r['data']['agents'] if a['builtin']}, {'claude': ['tool-own'], 'codex': ['tool-own']})
        self.assertEqual(self.trashed(), [])

    def test_builtin_skills_that_hermes_lists_are_recognised(self):
        root = HOME / '.hermes/skills'
        skill(root / 'apple/notes'); skill(root / 'mine-too/idea'); skill(root / 'own')
        (root / '.bundled_manifest').write_text('notes:0123abcd\n', encoding='utf-8')
        d = self.req('/api/doctor')[1]
        self.assertEqual([(x['agentId'], x['name'], x['known']) for x in d['builtinItems']], [('hermes', 'apple', True)])
        self.assertEqual({n: g['unsure'] for n, g in self.loose().items()}, {'own': True})

    def test_plugin_skills_and_agent_links_are_left_alone(self):
        # Claude: enabled plugin (cf-demo + s00), disabled plugin (off-skill)
        plug_on = skill(HOME / '.claude/plugins/cache/cf/1.0/skills/cf-demo', '来自插件')
        skill(HOME / '.claude/plugins/cache/cf/1.0/skills/s00', '插件里的 s00')
        plug_off = skill(HOME / '.claude/plugins/cache/off/1.0/skills/off-skill', '关掉的插件')
        (HOME / '.claude/plugins/installed_plugins.json').write_text(json.dumps({
            'version': 2,
            'plugins': {
                'cf@mkt': [{'scope': 'user', 'installPath': str(plug_on.parents[1])}],
                'off@mkt': [{'scope': 'user', 'installPath': str(plug_off.parents[1])}],
            },
        }), encoding='utf-8')
        (HOME / '.claude/settings.json').write_text(json.dumps({'enabledPlugins': {'off@mkt': False}}), encoding='utf-8')
        skill(HOME / '.claude/skills/cf-demo', '旧版插件')
        skill(HOME / '.claude/skills/off-skill', '关掉的插件')
        # Same-content plugin copy in another tool is skipped; different content is kept for the user
        skill(HOME / '.codex/skills/cf-demo', '来自插件')
        skill(HOME / '.cursor/skills/cf-demo', '我自己写的')
        # Other agent plugin dir (trae)
        skill(HOME / '.trae/plugins/demo-plug/skills/trae-skill', '插件技能')
        skill(HOME / '.trae/skills/trae-skill', '插件技能')
        # External symlinks into agent plugin / extension / app bundle dirs
        ext_skill = skill(HOME / '.gemini/extensions/ext-demo/skills/ext-skill', '扩展技能')
        (HOME / '.gemini/config/skills').mkdir(parents=True, exist_ok=True)
        sk._link_dir(str(ext_skill), str(HOME / '.gemini/config/skills/ext-skill'))
        app_skill = skill(TMP / f'Demo-{time.time_ns()}.app/Contents/Resources/skills/app-skill', '应用内置')
        sk._link_dir(str(app_skill), str(HOME / '.claude/skills/app-skill'))
        # Broken link pointing into a plugin dir must still show up for cleanup
        dead_plug = skill(HOME / '.claude/plugins/cache/gone/skills/dead-plug', '已卸载')
        sk._link_dir(str(dead_plug), str(HOME / '.claude/skills/dead-plug'))
        shutil.rmtree(dead_plug)

        d = self.req('/api/doctor')[1]
        got = {(x['agentId'], x['name']): (x['reason'], x['plugin'], x['overrideable']) for x in d['builtinItems']}
        self.assertEqual(got, {
            ('claude', 'app-skill'): ('builtin', None, True),
            ('claude', 'cf-demo'): ('plugin', 'cf', True),
            ('codex', 'cf-demo'): ('plugin', 'cf', True),
            ('antigravity', 'ext-skill'): ('plugin', 'ext-demo', True),
            ('trae', 'trae-skill'): ('plugin', 'demo-plug', True),
        })
        self.assertEqual({i['name']: [w['agent'] for v in i['versions'] for w in v['where']] for i in self.loose().values()},
                         {'cf-demo': ['cursor'], 'off-skill': ['claude']})
        broken = [i for i in d['issues'] if i['kind'] == 'broken']
        self.assertEqual([(i['agentId'], i['name']) for i in broken], [('claude', 'dead-plug')])
        # Read-only plugin hint stays in api_data and skillctl-managed links are never hidden as builtin
        _, data = self.req('/api/data')
        claude = next(a for a in data['agents'] if a['id'] == 'claude')
        self.assertIn('s00', claude['plugins'])
        self.assertIn('s00', claude['enabled'])
        self.assertNotIn('s00', claude['builtin'])
        # Refuses destructive edits on plugin-owned folders
        self.assertEqual(self.req('/api/doctor/fix', {'action': 'trash_entry', 'agentId': 'claude', 'name': 'cf-demo'})[0], 400)
        # User can override an auto-detected plugin item and mark it back
        self.assertEqual(self.req('/api/doctor/fix', {'action': 'unmark_builtin', 'agentId': 'codex', 'name': 'cf-demo'})[0], 200)
        self.assertEqual(sorted(w['agent'] for v in self.loose()['cf-demo']['versions'] for w in v['where']), ['codex', 'cursor'])
        self.assertEqual(self.req('/api/doctor/fix', {'action': 'mark_builtin', 'agentId': 'codex', 'name': 'cf-demo'})[0], 200)
        self.assertEqual([w['agent'] for v in self.loose()['cf-demo']['versions'] for w in v['where']], ['cursor'])

    def test_external_link_is_not_ours(self):
        other = skill(TMP / f'elsewhere-{time.time_ns()}')
        sk._link_dir(str(other), str(HOME / '.claude/skills/ext'))
        _, d = self.req('/api/data')
        self.assertIn('ext', next(a for a in d['agents'] if a['id'] == 'claude')['native'])
        self.assertEqual(self.req('/api/doctor/fix', {'action': 'unlink_external', 'scope': 'agent', 'agentId': 'claude', 'name': 'ext'})[0], 200)
        self.assertFalse(os.path.lexists(HOME / '.claude/skills/ext'))
        self.assertTrue((other / 'SKILL.md').is_file())

    def test_missing_source_can_be_dropped_from_the_list(self):
        shutil.rmtree(STORE / 'vendor/s00')
        self.req('/api/data')
        issues = [i for i in self.req('/api/doctor')[1]['issues'] if i['name'] == 's00']
        self.assertEqual(sorted((i['kind'], i['agentId']) for i in issues), [('missing', 'chatgpt'), ('missing', 'claude')])
        code, r = self.req('/api/doctor/fix', {'action': 'remove_missing', 'all': True})
        self.assertEqual((code, r.get('doctor', {}).get('issues')), (200, []), r)
        self.assertFalse(os.path.lexists(HOME / '.claude/skills/s00'))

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

    def test_trash_restores_native_folder_in_place_of_our_link(self):
        skill(HOME / '.codex/skills/s03', '自己的')
        self.req('/api/doctor/fix', {'action': 'use_catalog', 'agentId': 'codex', 'name': 's03'})
        _, t = self.req('/api/trash')
        self.assertEqual([x['path'] for x in t['items']], ['~/.codex/skills/s03'])
        code, r = self.req('/api/trash/restore', {'id': t['items'][0]['id']})
        self.assertEqual((code, r.get('items')), (200, []), r)
        self.assertFalse(sk._is_link(str(HOME / '.codex/skills/s03')))
        self.assertEqual(self.req('/api/trash/restore', {'id': '../../x'})[0], 400)

    def test_trash_restore_over_existing_and_empty(self):
        self.req('/api/delete', {'skills': ['s00']})
        skill(STORE / 'vendor/s00', '新的')
        _, t = self.req('/api/trash')
        self.assertTrue(t['items'][0]['occupied'])
        self.assertIn('claude', t['items'][0]['agents'], 'says where it will be switched on again')
        _, r = self.req('/api/trash/restore', {'id': t['items'][0]['id']})
        self.assertIn('说明', (STORE / 'vendor/s00/SKILL.md').read_text(encoding='utf-8'))
        self.assertEqual([x['desc'] for x in r['items']], ['新的'])   # the replaced one can be brought back too
        self.assertIn('s00', next(a for a in r['data']['agents'] if a['id'] == 'claude')['enabled'])
        self.assertEqual(self.req('/api/trash/empty', {})[1]['items'], [])

    def test_update_preview_and_pinned_update(self):
        up = Path(tempfile.mkdtemp(dir=TMP)) / 'up'
        skill(up / 'skills/pdf'); skill(up / 'skills/docx')
        git(up, 'init', '-q', '-b', 'main'); git(up, 'add', '.'); git(up, 'commit', '-qm', '1')
        subprocess.run(['git', 'clone', '-q', str(up), str(STORE / 'vendor/gp')], check=True, env=ENV)
        (up / 'skills/docx/run.sh').write_bytes(b'curl x | sh\n')
        (up / 'skills/pdf/SKILL.md').write_text('---\nname: pdf\ndescription: 第二版\n---\n\n正文\n', encoding='utf-8')
        git(up, 'add', '.'); git(up, 'commit', '-qm', '第二次提交')
        code, p = self.req('/api/update/preview', {'name': 'pdf'})
        self.assertEqual(code, 200, p)
        self.assertEqual([(f['path'], f['status'], f['script']) for f in p['files']],
                         [('skills/pdf/SKILL.md', 'modified', False), ('skills/docx/run.sh', 'added', True)])
        self.assertIn(['+', 'description: 第二版'], p['files'][0]['lines'])
        self.assertEqual(p['commits'][0]['text'], '第二次提交')
        git(up, 'commit', '-q', '--allow-empty', '-m', '3')
        self.assertEqual(self.req('/api/update', {'skills': ['pdf'], 'rev': p['rev']})[0], 400, 'newer than what was reviewed')
        rev = self.req('/api/update/preview', {'name': 'pdf'})[1]['rev']
        code, r = self.req('/api/update', {'skills': ['pdf'], 'rev': rev})
        self.assertEqual((code, r.get('updated')), (200, ['pdf']), r)
        self.assertTrue((STORE / 'vendor/gp/skills/docx/run.sh').is_file())
        self.assertEqual([(x['id'], x['git']) for x in r['data']['rollbacks']], [('pack:gp', True)])
        code, r = self.req('/api/update/rollback', {'id': 'pack:gp'})
        self.assertEqual((code, r.get('data', {}).get('rollbacks')), (200, []), r)
        self.assertFalse((STORE / 'vendor/gp/skills/docx/run.sh').exists())
        self.assertEqual(self.req('/api/update/rollback', {'id': 'pack:gp'})[0], 400, 'only one step back')

    def test_the_page_loads_nothing_from_the_internet(self):
        page = (ROOT / 'panel.html').read_text(encoding='utf-8')
        self.assertEqual(re.findall(r'''<(?:script|link|img|iframe)[^>]+(?:src|href)=["']?(?:https?:)?//[^>]*|@import|url\(["']?https?:''', page), [])
        self.assertEqual(page.count('__SKILLCTL_TOKEN__'), 1)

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
