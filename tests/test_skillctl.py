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

    def test_backup_is_optional_and_a_failed_check_is_reported(self):
        """Never connected to a backup repo, and git is not even installed."""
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
        r = run('backup')
        self.assertEqual(r.returncode, 1)
        self.assertIn('还没有连接同步仓库', r.stderr)
        self.assertFalse([x for x in os.listdir(STORE / '_hub') if x.startswith('backup')])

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


class Backup(unittest.TestCase):
    """Two computers (two home directories) and one private repo."""
    URL = 'https://backup.example.test/me/skills.git'

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='sync 两台-', dir=TMP))
        self.remote = self.dir / 'remote/me/skills.git'
        self.remote.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(self.remote)], check=True, env=ENV)
        self.a, self.b = self.computer('A'), self.computer('B')

    def computer(self, name):
        home = self.dir / name
        for d in ('.claude/skills', '.cursor/skills'):
            (home / d).mkdir(parents=True)
        base = (self.dir / 'remote').as_posix()
        (home / '.gitconfig').write_text(f'[url "{base}/"]\n\tinsteadOf = https://backup.example.test/\n', encoding='utf-8')
        return home

    def env(self, home):
        return {**ENV, 'HOME': str(home), 'USERPROFILE': str(home), 'GIT_CONFIG_GLOBAL': str(home / '.gitconfig')}

    def call(self, home, expr):
        """Evaluate an expression inside skillctl on that computer."""
        env = {**self.env(home), 'PYTHONIOENCODING': 'utf-8'}
        code = f'import sys, json; sys.path.insert(0, {str(ROOT)!r}); from skillctl import *; import skillctl as sk; print(json.dumps({expr}))'
        r = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, encoding='utf-8')
        if r.returncode:
            raise AssertionError(r.stderr[-1500:])
        return json.loads(r.stdout)

    def connect(self, home):
        r = self.call(home, f'backup_connect({self.URL!r}, True)')
        self.assertTrue(r['connected'])
        return r

    def run_sync(self, home, **choices):
        choices = {k.replace('__', '/'): v for k, v in choices.items()}
        r = self.call(home, f'backup_run({choices!r}, reviewed=True)')
        if r['done']:
            self.assertEqual(r['errors'], [])
            again = r['plan']
            self.assertEqual([again[k] for k in ('up', 'down', 'conflicts', 'switchUp', 'switchDown', 'notesUp', 'notesDown')], [[]] * 7, 'must settle')
        return r

    def on(self, home, agent, *names):
        self.call(home, f"apply_changes([{{'agent': {agent!r}, 'skill': n, 'on': True}} for n in {names!r}])")

    def text(self, home, rel):
        return (home / 'skill-sources' / rel).read_bytes()

    def trashed(self, home):
        return sorted(x['path'] for x in self.call(home, 'trash_items()'))

    def pair(self):
        """Both computers connected and equal, with mine/one, mine/two and vendor/three."""
        for n in ('mine/one', 'mine/two', 'vendor/three'):
            skill(self.a / 'skill-sources' / n)
        self.on(self.a, 'claude', 'one', 'three')
        self.connect(self.a); self.run_sync(self.a)
        self.connect(self.b); self.run_sync(self.b)

    def edit(self, home, rel, text):
        (home / 'skill-sources' / rel / 'SKILL.md').write_bytes(text.encode())

    def test_notes_travel_and_an_older_version_does_not_wipe_them(self):
        self.pair()
        note = lambda home: self.call(home, "{x['name']: x['note'] for x in api_data()['skills'] if x['note']}")
        self.call(self.a, "set_note('three', '  写周报\\n用的 ')")
        self.assertEqual(self.call(self.a, "backup_status()['notesUp']"), ['three'])
        self.run_sync(self.a)
        self.assertEqual(self.call(self.b, "backup_status()['notesDown']"), ['three'])
        self.run_sync(self.b)
        self.assertEqual(note(self.b), {'three': '写周报 用的'})
        # both sides write: each keeps its own line, and removing one is passed on too
        self.call(self.a, "set_note('one', '甲')"); self.call(self.b, "set_note('three', '')")
        self.run_sync(self.a); self.run_sync(self.b); self.run_sync(self.a)
        self.assertEqual((note(self.a), note(self.b)), ({'one': '甲'}, {'one': '甲'}))
        # a computer with an older skillctl writes the file without the notes
        old = self.dir / 'old'
        subprocess.run(['git', 'clone', '-q', str(self.remote), str(old)], check=True, env=ENV)
        meta = json.loads((old / sk.BACKUP_META).read_text(encoding='utf-8'))
        self.assertEqual(meta.pop('notes'), {'one': '甲'})
        (old / sk.BACKUP_META).write_text(json.dumps(meta), encoding='utf-8')
        git(old, 'commit', '-qam', 'older version'); git(old, 'push', '-q', 'origin', 'HEAD:main')
        self.run_sync(self.a)
        self.assertEqual(note(self.a), {'one': '甲'})

    def test_new_computer_gets_everything(self):
        script = skill(self.a / 'skill-sources/mine/one') / 'scripts/run.sh'
        script.parent.mkdir()
        script.write_bytes(b'#!/bin/sh\r\necho hi\n')   # mixed line endings must survive
        (script.parent / '.gitattributes').write_text('* text eol=lf\n')
        (script.parent / '.gitignore').write_text('*.log\n')
        (script.parent / 'keep.log').write_text('x')
        if not WIN:
            script.chmod(0o755)
        self.on(self.a, 'claude', 'one')
        self.connect(self.a); self.run_sync(self.a)
        self.connect(self.b); self.run_sync(self.b)
        self.assertEqual(self.text(self.b, 'mine/one/scripts/run.sh'), b'#!/bin/sh\r\necho hi\n')
        self.assertEqual(self.text(self.b, 'mine/one/scripts/keep.log'), b'x')
        self.assertTrue(os.path.samefile(self.b / '.claude/skills/one', self.b / 'skill-sources/mine/one'))
        if not WIN:
            self.assertTrue(os.access(self.b / 'skill-sources/mine/one/scripts/run.sh', os.X_OK))

    def test_different_changes_merge_both_ways(self):
        self.pair()
        self.edit(self.a, 'mine/one', 'from A'); self.edit(self.b, 'mine/two', 'from B')
        self.on(self.a, 'cursor', 'two'); self.on(self.b, 'cursor', 'one')
        self.run_sync(self.a); self.run_sync(self.b); self.run_sync(self.a)
        for home in (self.a, self.b):
            self.assertEqual(self.text(home, 'mine/one/SKILL.md'), b'from A')
            self.assertEqual(self.text(home, 'mine/two/SKILL.md'), b'from B')
            self.assertEqual(sorted(os.listdir(home / '.cursor/skills')), ['one', 'two'])
        self.assertEqual(self.trashed(self.b), ['~/skill-sources/mine/one'])   # B's old copy

    def test_same_skill_changed_on_both_asks_and_loses_nothing(self):
        for pick, wins in (('here', b'from B'), ('there', b'from A')):
            with self.subTest(pick):
                self.setUp(); self.pair()
                self.edit(self.a, 'mine/one', 'from A'); self.edit(self.b, 'mine/one', 'from B')
                self.run_sync(self.a)
                r = self.run_sync(self.b)
                self.assertFalse(r['done'])
                self.assertEqual([c['key'] for c in r['plan']['conflicts']], ['mine/one'])
                self.assertEqual(self.text(self.b, 'mine/one/SKILL.md'), b'from B', 'nothing may change before the user decides')
                self.run_sync(self.b, mine__one=pick); self.run_sync(self.a)
                self.assertEqual(self.text(self.a, 'mine/one/SKILL.md'), wins)
                self.assertEqual(self.text(self.b, 'mine/one/SKILL.md'), wins)
                loser = self.a if pick == 'here' else self.b
                self.assertEqual(self.trashed(loser), ['~/skill-sources/mine/one'])

    def test_first_connect_with_different_copies_asks(self):
        skill(self.a / 'skill-sources/mine/one', 'A'); skill(self.b / 'skill-sources/mine/one', 'B')
        skill(self.b / 'skill-sources/mine/only-b')
        self.connect(self.a); self.run_sync(self.a)
        r = self.connect(self.b)
        self.assertEqual([c['key'] for c in r['conflicts']], ['mine/one'])
        self.assertEqual([x['key'] for x in r['up']], ['mine/only-b'])

    def test_delete_and_switch_off_travel_and_can_be_undone(self):
        self.pair()
        self.call(self.a, "remove_skills(['one'])")
        self.call(self.a, "apply_changes([{'agent': 'claude', 'skill': 'three', 'on': False}])")
        self.run_sync(self.a); self.run_sync(self.b)
        self.assertFalse((self.b / 'skill-sources/mine/one').exists())
        self.assertEqual(os.listdir(self.b / '.claude/skills'), [])
        self.call(self.b, "restore_trash(trash_items()[0]['id'])")
        self.assertEqual(os.listdir(self.b / '.claude/skills'), ['one'], 'restoring switches it back on')
        self.assertEqual(self.trashed(self.b), [])
        self.run_sync(self.b); self.run_sync(self.a)
        self.assertEqual(os.listdir(self.a / '.claude/skills'), ['one'])

    def test_edit_here_delete_there_asks(self):
        self.pair()
        self.call(self.a, "remove_skills(['one'])"); self.run_sync(self.a)
        self.edit(self.b, 'mine/one', 'still needed')
        r = self.run_sync(self.b)
        self.assertEqual([(c['here'], c['there']) for c in r['plan']['conflicts']], [('changed', 'deleted')])
        self.run_sync(self.b, mine__one='here'); self.run_sync(self.a)
        self.assertEqual(self.text(self.a, 'mine/one/SKILL.md'), b'still needed')

    def test_tool_missing_on_one_computer_keeps_its_switches(self):
        self.pair()
        (self.a / '.trae/skills').mkdir(parents=True)
        self.on(self.a, 'trae', 'one')
        self.run_sync(self.a); self.run_sync(self.b)
        self.on(self.b, 'cursor', 'two')
        self.run_sync(self.b); self.run_sync(self.a)
        self.assertEqual(os.listdir(self.a / '.trae/skills'), ['one'])

    def test_shared_folder_travels_too(self):
        self.pair()
        self.on(self.a, 'shared', 'one')
        self.run_sync(self.a); self.run_sync(self.b)
        self.assertTrue(os.path.samefile(self.b / '.agents/skills/one', self.b / 'skill-sources/mine/one'))

    def pack(self, *names):
        """Somebody's repository with skills in it. Returns a function that publishes a new version and gives its commit."""
        up = self.dir / 'remote/open/pack'
        for n in names:
            skill(up / 'skills' / n)
        (up / 'README.md').write_text('1', encoding='utf-8')
        git(up, 'init', '-q', '-b', 'main'); git(up, 'add', '.'); git(up, 'commit', '-qm', '1')

        def publish(text, rel=None):
            (up / (rel or f'skills/{names[0]}/SKILL.md')).write_text(text, encoding='utf-8')
            git(up, 'add', '-A'); git(up, 'commit', '-qm', text)
            return git(up, 'rev-parse', 'HEAD')
        return publish

    def clone(self, home):
        (home / 'skill-sources/vendor').mkdir(parents=True, exist_ok=True)
        subprocess.run(['git', 'clone', '-q', 'https://backup.example.test/open/pack', str(home / 'skill-sources/vendor/pack')],
                       check=True, env=self.env(home))

    def pull(self, home):
        """Update it, as the panel does."""
        log = self.call(home, "[sk._check_git_pack(f'{sk.VENDOR}/pack'), "
                              "sk._perform_updates([], {}, [{'name': 'x', 'via': 'git', 'pack': 'pack'}], [])['log']][1]")
        self.assertIn('✓ pack', '\n'.join(log))

    def version(self, home):
        return git(home / 'skill-sources/vendor/pack', 'rev-parse', 'HEAD')

    def meta(self, change=None):
        """The file in the repository; with `change`, as another computer would write it."""
        at = self.dir / f'other-{time.time_ns()}'
        subprocess.run(['git', 'clone', '-q', str(self.remote), str(at)], check=True, env=ENV)
        meta = json.loads((at / sk.BACKUP_META).read_text(encoding='utf-8'))
        if change:
            change(meta)
            (at / sk.BACKUP_META).write_text(json.dumps(meta), encoding='utf-8')
            git(at, 'commit', '-qam', 'other'); git(at, 'push', '-q', 'origin', 'HEAD:main')
        return meta

    def with_pack(self, *names):
        publish = self.pack(*names)
        self.clone(self.a)
        self.on(self.a, 'claude', names[0])
        self.connect(self.a); self.run_sync(self.a); self.connect(self.b); self.run_sync(self.b)
        return publish

    def test_git_packs_travel_as_address_and_version(self):
        publish = self.pack('pdf')
        self.clone(self.a)
        self.on(self.a, 'claude', 'pdf')
        self.connect(self.a); self.run_sync(self.a)
        first = self.version(self.a)
        files = subprocess.run(['git', '-C', str(self.remote), 'ls-tree', '-r', '--name-only', 'main'], capture_output=True, text=True, env=ENV).stdout
        self.assertNotIn('vendor/', files)
        # the pack cannot be downloaded at first: nothing is lost, the next sync completes it
        publish('later')
        hidden = (self.dir / 'remote/open/pack').rename(self.dir / 'offline')
        self.connect(self.b)
        r = self.call(self.b, 'backup_run()')
        self.assertEqual(len(r['errors']), 1)
        self.run_sync(self.a)
        hidden.rename(self.dir / 'remote/open/pack')
        self.run_sync(self.b)
        self.assertEqual(os.listdir(self.b / '.claude/skills'), ['pdf'])
        self.assertEqual(self.version(self.b), first, 'the version in use on the other computer, not the newest one')

    def test_updating_a_pack_on_one_computer_updates_the_other(self):
        publish = self.with_pack('pdf')
        first, second = self.version(self.a), publish('v2')
        self.pull(self.a)
        plan = self.call(self.a, 'backup_status()')
        self.assertEqual([(x['key'], x['version']['here'][0], x['version']['there'][0]) for x in plan['up']], [('vendor/pack', second[:7], first[:7])])
        self.run_sync(self.a); self.run_sync(self.b)
        self.assertEqual((self.version(self.b), self.text(self.b, 'vendor/pack/skills/pdf/SKILL.md')), (second, b'v2'))
        # back to the version before, on the computer that was not updated by hand: the other one follows
        self.assertEqual([x['id'] for x in self.call(self.b, 'rollbacks()')], ['pack:pack'])
        self.call(self.b, "roll_back('pack:pack')")
        self.run_sync(self.b); self.run_sync(self.a)
        self.assertEqual((self.version(self.a), self.version(self.b)), (first, first))
        # both were updated, to different versions: the later one wins, whoever comes first
        self.pull(self.a); third = publish('v3'); self.pull(self.b)
        self.run_sync(self.a); self.run_sync(self.b); self.run_sync(self.a)
        self.assertEqual((self.version(self.a), self.version(self.b)), (third, third))

    def test_an_older_skillctl_on_the_other_computer_knows_no_versions(self):
        publish = self.with_pack('pdf', 'docx')
        first = self.version(self.a)
        self.assertEqual(self.meta()['commits'], {'pack': first})
        self.call(self.a, "remove_skills(['docx'])"); self.run_sync(self.a)
        def older(meta):
            del meta['commits'], meta['dropped']
        self.meta(older)
        self.assertEqual([self.call(self.a, 'backup_status()')[k] for k in ('up', 'down', 'conflicts')], [[], [], []])
        self.run_sync(self.a)
        self.assertEqual(self.meta()['dropped'], {'pack': ['skills/docx']})
        # connected with an older version up to now: no base with a version in it
        forget = "[d := sk._read_json_safe(BACKUP_CFG), d['units'].update({'vendor/pack': 'git:https://backup.example.test/open/pack'}), sk._save_json(BACKUP_CFG, d, 1)][1]"
        self.meta(older); self.call(self.a, forget); self.call(self.b, forget)
        second = publish('v2'); self.pull(self.a)
        self.run_sync(self.a); self.run_sync(self.b)
        self.assertEqual(self.version(self.b), second)

    def test_edits_inside_a_pack_are_pointed_out_and_can_be_kept(self):
        publish = self.with_pack('pdf', 'docx', 'xlsx')
        self.edit(self.b, 'vendor/pack/skills/pdf', '我改过')
        skill(self.b / 'skill-sources/vendor/pack/skills/new')
        plan = self.call(self.b, 'backup_status()')
        self.assertEqual([(x['key'], sorted(x['skills']), x['commits']) for x in plan['edited']], [('vendor/pack', ['skills/new', 'skills/pdf'], 0)])
        self.assertEqual((plan['up'], plan['down']), ([], []))
        # a new version from the other computer waits for the decision
        second = publish('v2'); self.pull(self.a); self.run_sync(self.a)
        r = self.call(self.b, 'backup_run()')
        self.assertIn('留一份自己改', r['errors'][0]); self.assertEqual(self.text(self.b, 'vendor/pack/skills/pdf/SKILL.md').decode(), '我改过')
        self.call(self.b, "keep_edits('vendor/pack')")
        self.assertEqual(self.call(self.b, "backup_status()['edited']"), [])
        self.run_sync(self.b); self.run_sync(self.a)
        self.assertEqual(self.version(self.b), second)
        for home in (self.a, self.b):
            self.assertEqual(self.text(home, 'mine/pdf/SKILL.md').decode(), '我改过')
            self.assertEqual((home / '.claude/skills/pdf/SKILL.md').read_text(encoding='utf-8'), '我改过')
            self.assertEqual(sorted(os.listdir(home / 'skill-sources/vendor/pack/skills')), ['docx', 'pdf', 'xlsx'])
            self.assertTrue((home / 'skill-sources/mine/new/SKILL.md').is_file())
        # there is an own one already: it stays, the other one is in the trash
        self.edit(self.b, 'vendor/pack/skills/pdf', '又改了')
        self.call(self.b, "keep_edits('vendor/pack')")
        self.assertEqual(self.text(self.b, 'mine/pdf/SKILL.md').decode(), '我改过')
        self.assertIn('~/skill-sources/vendor/pack/skills/pdf', self.trashed(self.b))
        with self.assertRaises(AssertionError):
            self.call(self.b, "keep_edits('vendor/pack')")
        with self.assertRaises(AssertionError):
            self.call(self.b, "keep_edits('vendor/../../x')")

    def test_own_commits_and_other_files_in_a_pack(self):
        publish = self.with_pack('pdf')
        at, first = self.b / 'skill-sources/vendor/pack', self.version(self.b)
        (at / 'README.md').write_text('我的', encoding='utf-8'); (at / 'new.txt').write_text('我的', encoding='utf-8')
        self.assertEqual([(x['skills'], x['other']) for x in self.call(self.b, "backup_status()['edited']")], [({}, ['README.md'])])
        second = publish('theirs', 'new.txt'); self.pull(self.a); self.run_sync(self.a); self.run_sync(self.b)
        self.assertEqual((self.version(self.b), (at / 'new.txt').read_text(encoding='utf-8')), (second, 'theirs'))
        kept = [p for p in (self.b / 'skill-sources/_hub/trash').rglob('*.*') if p.name in ('README.md', 'new.txt')]
        self.assertEqual([p.read_text(encoding='utf-8') for p in kept], ['我的', '我的'])
        # a commit that nobody else can get
        self.edit(self.b, 'vendor/pack/skills/pdf', '我提交的'); git(at, 'config', 'user.email', 'me@example.test'); git(at, 'config', 'user.name', 'me')
        subprocess.run(['git', '-C', str(at), 'commit', '-qam', 'mine'], check=True, env=self.env(self.b))
        plan = self.call(self.b, 'backup_status()')
        self.assertEqual((plan['up'], [x['commits'] for x in plan['edited']]), ([], [1]))
        self.edit(self.a, 'vendor/pack/skills/pdf', 'x')
        git(self.a / 'skill-sources/vendor/pack', 'checkout', '-q', '.')
        publish('v3'); self.pull(self.a); self.run_sync(self.a)
        r = self.call(self.b, 'backup_run()')
        self.assertIn('推送', r['errors'][0]); self.assertEqual(self.text(self.b, 'vendor/pack/skills/pdf/SKILL.md').decode(), '我提交的')

    def test_skills_deleted_out_of_a_pack_are_deleted_everywhere(self):
        publish = self.with_pack('pdf', 'docx', 'xlsx')
        names = lambda home: sorted(os.listdir(home / 'skill-sources/vendor/pack/skills'))
        self.call(self.a, "remove_skills(['pdf'])")
        plan = self.call(self.a, 'backup_status()')
        self.assertEqual(([(x['key'], x['what']) for x in plan['up']], plan['edited']), ([('vendor/pack/skills/pdf', 'delete')], []))
        self.run_sync(self.a); self.run_sync(self.b)
        self.assertEqual((names(self.b), os.listdir(self.b / '.claude/skills')), (['docx', 'xlsx'], []))
        self.assertIn('~/skill-sources/vendor/pack/skills/pdf', self.trashed(self.b))
        # they stay away with the next version, and on a computer that joins later
        second = publish('v2'); self.pull(self.b); self.run_sync(self.b); self.run_sync(self.a)
        c = self.computer('C'); self.connect(c); self.run_sync(c)
        for home in (self.a, self.b, c):
            self.assertEqual((names(home), self.version(home)), (['docx', 'xlsx'], second))
        self.assertEqual(self.trashed(c), [])
        # brought back on one computer, back on all
        item = next(x['id'] for x in self.call(self.b, 'trash_items()') if x['name'] == 'pdf')
        self.call(self.b, f'restore_trash({item!r})')
        git(self.b / 'skill-sources/vendor/pack', 'checkout', '-q', '.')
        self.run_sync(self.b); self.run_sync(self.a)
        self.assertEqual(names(self.a), ['docx', 'pdf', 'xlsx'])

    def test_skills_of_one_set_are_compared_one_by_one(self):
        for n in ('x', 'y', 'deep/z'):
            skill(self.a / 'skill-sources/vendor/set' / n)
        shared = lambda home: home / 'skill-sources/vendor/set/shared.md'
        shared(self.a).write_text('1', encoding='utf-8')
        self.connect(self.a); self.run_sync(self.a); self.connect(self.b); self.run_sync(self.b)
        self.assertEqual(shared(self.b).read_text(encoding='utf-8'), '1')
        self.edit(self.a, 'vendor/set/x', 'A 改的'); self.edit(self.b, 'vendor/set/y', 'B 改的')
        self.run_sync(self.a)
        self.assertEqual([[x['key'] for x in self.call(self.b, 'backup_status()')[k]] for k in ('up', 'down', 'conflicts')],
                         [['vendor/set/y'], ['vendor/set/x'], []])
        self.run_sync(self.b); self.run_sync(self.a)
        for home in (self.a, self.b):
            self.assertEqual([self.text(home, f'vendor/set/{n}/SKILL.md').decode() for n in 'xy'], ['A 改的', 'B 改的'])
        # the same one on both: only this one is asked about
        self.edit(self.a, 'vendor/set/x', 'A2'); self.edit(self.b, 'vendor/set/x', 'B2'); shared(self.b).write_text('2', encoding='utf-8')
        self.run_sync(self.a)
        r = self.run_sync(self.b)
        self.assertEqual([c['key'] for c in r['plan']['conflicts']], ['vendor/set/x'])
        self.run_sync(self.b, vendor__set__x='there'); self.run_sync(self.a)
        self.assertEqual((self.text(self.b, 'vendor/set/x/SKILL.md'), shared(self.a).read_text(encoding='utf-8')), (b'A2', '2'))
        # what the shared files replaced can be taken back without losing the set
        item = next(x for x in self.call(self.a, 'trash_items()') if '旧文件' in x['name'])
        self.call(self.a, f'restore_trash({item["id"]!r})')
        self.assertTrue((self.a / 'skill-sources/vendor/set/y/SKILL.md').is_file())
        shutil.rmtree(self.a / 'skill-sources/vendor/set-旧文件')
        # one is deleted, one arrives, then the whole set goes
        self.call(self.a, "remove_skills(['z'])"); skill(self.a / 'skill-sources/vendor/set/new')
        self.run_sync(self.a); self.run_sync(self.b)
        self.assertEqual(sorted(os.listdir(self.b / 'skill-sources/vendor/set')), ['new', 'shared.md', 'x', 'y'])
        self.call(self.b, "remove_skills(['new', 'x', 'y'])")
        self.run_sync(self.b); self.run_sync(self.a)
        for home in (self.a, self.b):
            self.assertEqual(os.listdir(home / 'skill-sources/vendor'), [])

    def test_a_folder_that_becomes_a_skill_and_back(self):
        for n in ('x', 'y'):
            skill(self.a / 'skill-sources/mine/set' / n)
        self.connect(self.a); self.run_sync(self.a); self.connect(self.b); self.run_sync(self.b)
        shutil.rmtree(self.a / 'skill-sources/mine/set'); skill(self.a / 'skill-sources/mine/set')
        self.run_sync(self.a); self.run_sync(self.b)
        self.assertEqual(os.listdir(self.b / 'skill-sources/mine/set'), ['SKILL.md'])
        shutil.rmtree(self.b / 'skill-sources/mine/set'); skill(self.b / 'skill-sources/mine/set/x')
        self.run_sync(self.b); self.run_sync(self.a)
        self.assertEqual(os.listdir(self.a / 'skill-sources/mine/set'), ['x'])

    def test_connected_with_a_version_that_compared_whole_sets(self):
        for n in ('x', 'y', 'z'):
            skill(self.a / 'skill-sources/vendor/set' / n)
        self.connect(self.a); self.run_sync(self.a); self.connect(self.b); self.run_sync(self.b)
        older = ("[d := sk._read_json_safe(BACKUP_CFG), d.update(units={'vendor/set': sk._files_value(sk._files_of('vendor/set')[0])}), "
                 "sk._save_json(BACKUP_CFG, d, 1)][1]")
        self.call(self.a, older); self.call(self.b, older)
        self.edit(self.a, 'vendor/set/x', 'A'); self.call(self.a, "remove_skills(['z'])")
        for home in (self.a, self.b):
            self.assertTrue(self.run_sync(home)['done'], 'nothing to ask about')
        self.edit(self.b, 'vendor/set/y', 'B'); self.run_sync(self.b); self.run_sync(self.a)
        for home in (self.a, self.b):
            self.assertEqual([self.text(home, f'vendor/set/{n}/SKILL.md') for n in 'xy'], [b'A', b'B'])
            self.assertFalse((home / 'skill-sources/vendor/set/z').exists())

    def test_secrets_stay_here(self):
        d = skill(self.a / 'skill-sources/mine/one')
        (d / '.env').write_text('TOKEN=1'); (d / 'my.pem').write_text('x'); (d / '.env.example').write_text('TOKEN=')
        r = self.connect(self.a)
        self.assertEqual(sorted(x[0] for x in r['skipped']), ['mine/one/.env', 'mine/one/my.pem'])
        self.run_sync(self.a); self.connect(self.b); self.run_sync(self.b)
        self.assertEqual(sorted(os.listdir(self.b / 'skill-sources/mine/one')), ['.env.example', 'SKILL.md'])
        self.edit(self.b, 'mine/one', 'v2'); self.run_sync(self.b); self.run_sync(self.a)
        self.assertEqual(self.text(self.a, 'mine/one/.env'), b'TOKEN=1', 'an update must not remove local secrets')

    def in_repo(self, text):
        """Is it anywhere in the repository, older commits included?"""
        return bool(subprocess.run(['git', '-C', str(self.remote), 'log', '--all', '--format=%H', f'-S{text}'],
                                   check=True, capture_output=True, env=ENV).stdout.strip())

    def held(self, r):
        return [(x['key'], [f['path'] for f in x['files']]) for x in r['held']]

    def test_a_key_in_the_text_is_never_sent_without_asking(self):
        self.pair()
        token = fake_key()
        self.edit(self.a, 'mine/one', f'第一行\n用这个 {token}')
        skill(self.a / 'skill-sources/mine/fresh'); (self.a / 'skill-sources/mine/fresh/conf.json').write_text(f'{{"k": "{fake_key(1)}"}}')
        self.on(self.a, 'claude', 'fresh')
        self.edit(self.a, 'mine/two', '普通的改动')
        plan = self.call(self.a, 'backup_status()')
        self.assertEqual(self.held(plan), [('mine/fresh', ['mine/fresh/conf.json']), ('mine/one', ['mine/one/SKILL.md'])])
        found = plan['held'][1]['files'][0]['found'][0]
        self.assertEqual((found['kind'], found['line'], found['shown']), ('GitHub 密钥', 2, token[:7] + '…'))
        self.assertNotIn(token, json.dumps(plan), 'the page does not need the key itself')
        # from the panel and from the command line: the rest goes, these wait
        r = self.run_sync(self.a)
        self.assertEqual(len(r['plan']['held']), 2)
        cmd = subprocess.run([sys.executable, SCRIPT, 'backup'], env=self.env(self.a), stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(cmd.returncode, 1); self.assertIn('mine/one/SKILL.md 第 2 行', cmd.stdout); self.assertNotIn(token, cmd.stdout)
        self.assertTrue(self.in_repo('普通的改动'), 'the look-up itself works')
        self.assertFalse(self.in_repo(token) or self.in_repo(fake_key(1)))
        self.run_sync(self.b)
        self.assertEqual(self.text(self.b, 'mine/two/SKILL.md').decode(), '普通的改动')
        self.assertNotIn('第一行', self.text(self.b, 'mine/one/SKILL.md').decode(), 'the older version stays there, whole')
        on = lambda home: self.call(home, "load_state()['agents']['claude']")
        self.assertIn('fresh', on(self.a)); self.assertNotIn('fresh', on(self.b), 'its switch waits with it')
        self.run_sync(self.a)
        self.assertIn('fresh', on(self.a), 'and is not taken for switched off')
        # without the key it goes like everything else
        self.edit(self.a, 'mine/one', '第一行\n密钥在环境变量里')
        self.assertEqual([x['key'] for x in self.call(self.a, 'backup_status()')['up']], ['mine/one'])
        # one file can stay here for good, the rest of the skill travels with its switch
        plan = self.call(self.a, "backup_secret('mine/fresh/conf.json', 'skip')")
        self.assertEqual((plan['held'], plan['skipped']), ([], [['mine/fresh/conf.json', '你选了不上传']]))
        self.run_sync(self.a); self.run_sync(self.b)
        self.assertEqual(os.listdir(self.b / 'skill-sources/mine/fresh'), ['SKILL.md']); self.assertIn('fresh', on(self.b))
        self.edit(self.b, 'mine/fresh', '另一台改的'); self.run_sync(self.b); self.run_sync(self.a)
        self.assertIn(fake_key(1), self.text(self.a, 'mine/fresh/conf.json').decode(), 'an update leaves it alone')
        self.assertFalse(self.in_repo(token) or self.in_repo(fake_key(1)))
        self.assertEqual(self.held(self.call(self.a, "backup_secret('mine/fresh/conf.json', 'ask')")), [('mine/fresh', ['mine/fresh/conf.json'])])

    def test_not_a_key_after_all(self):
        self.pair()
        self.edit(self.a, 'mine/one', f'示例 {fake_key()}')
        with self.assertRaises(AssertionError):
            self.call(self.a, "backup_secret('mine/one/SKILL.md', 'skip')")   # without SKILL.md it is no skill
        with self.assertRaises(AssertionError):
            self.call(self.a, "backup_secret('mine/two/SKILL.md', 'send')")
        self.assertEqual(self.call(self.a, "backup_secret('mine/one/SKILL.md', 'send')")['held'], [])
        self.run_sync(self.a); self.run_sync(self.b)
        self.assertTrue(self.in_repo(fake_key()))
        self.assertEqual(self.call(self.b, 'backup_status()')['leaked'], [], 'the other computer need not ask again')
        self.edit(self.a, 'mine/one', f'改了几个字 {fake_key()}')
        self.assertEqual(self.call(self.a, 'backup_status()')['held'], [], 'still the same one')
        self.edit(self.a, 'mine/one', f'{fake_key()} {fake_key(2)}')
        self.assertEqual(len(self.call(self.a, 'backup_status()')['held'][0]['files'][0]['found']), 1, 'but another one is asked about')

    def test_a_key_on_one_side_of_a_conflict(self):
        self.pair()
        self.edit(self.b, 'mine/one', 'B'); self.run_sync(self.b)
        self.edit(self.a, 'mine/one', fake_key())
        with self.assertRaises(AssertionError) as e:
            self.run_sync(self.a, mine__one='here')
        self.assertIn('密钥', str(e.exception))
        self.run_sync(self.a, mine__one='there')
        self.assertEqual(self.text(self.a, 'mine/one/SKILL.md'), b'B')
        self.assertFalse(self.in_repo(fake_key()))

    def test_a_key_that_is_there_already_is_pointed_out(self):
        self.pair()
        old = self.dir / 'old'   # sent by a version that did not look
        subprocess.run(['git', 'clone', '-q', str(self.remote), str(old)], check=True, env=ENV)
        (old / 'mine/two/SKILL.md').write_text(f'---\nname: two\n---\n{fake_key()}', encoding='utf-8')
        git(old, 'commit', '-qam', 'older version'); git(old, 'push', '-q', 'origin', 'HEAD:main')
        r = self.run_sync(self.a)
        self.assertEqual([f['path'] for f in r['plan']['leaked']], ['mine/two/SKILL.md'])
        self.edit(self.a, 'mine/two', '删掉了'); r = self.run_sync(self.a)
        self.assertEqual(r['plan']['leaked'], [])

    def test_what_looks_like_a_key(self):
        rnd = lambda n: (hashlib.sha256(b'k').hexdigest() * 3)[:n]
        for text in (fake_key(), 'sk-ant-api03-' + rnd(60), 'sk-proj-' + rnd(40), 'AKIA' + 'Q3ZR7T9KBN2MWXYP', 'xoxb-' + rnd(24),
                     'glpat-' + rnd(20), '-----BEGIN PRIVATE KEY-----\\n' + rnd(64), '-----BEGIN OPENSSH PRIVATE KEY-----\n' + rnd(64)):
            self.assertEqual(len(sk._secrets(f'a\nkey={text}'.encode())), 1, text[:12])
        for text in ('ghp_' + 'x' * 36, 'ghp_' + 'a' * 36, 'sk-your-api-key-goes-here-1234567890abcdef', 'AKIAIOSFODNN7EXAMPLE',
                     'risk-assessment-and-task-management-for-large-teams-2', '-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----'):
            self.assertEqual(sk._secrets(text.encode()), [], text)

    def test_failed_upload_changes_nothing_here(self):
        self.pair()
        self.edit(self.a, 'mine/one', 'from A'); self.run_sync(self.a)
        self.edit(self.b, 'mine/two', 'from B')
        hook = self.remote / 'hooks/pre-receive'
        hook.write_text('#!/bin/sh\nexit 1\n', newline='\n') if sys.version_info >= (3, 10) else hook.write_bytes(b'#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        with self.assertRaises(AssertionError):
            self.call(self.b, 'backup_run()')
        self.assertNotEqual(self.text(self.b, 'mine/one/SKILL.md'), b'from A')
        hook.unlink()
        self.run_sync(self.b); self.run_sync(self.a)
        self.assertEqual(self.text(self.a, 'mine/two/SKILL.md'), b'from B')

    def test_missing_folder_does_not_wipe_the_backup(self):
        for i in range(4):
            skill(self.a / f'skill-sources/mine/s{i}')
        self.connect(self.a); self.run_sync(self.a)
        (self.a / 'skill-sources/mine').rename(self.a / 'unplugged')
        with self.assertRaisesRegex(AssertionError, '先没同步'):
            self.call(self.a, 'backup_run()')

    def test_refuses_unsafe_or_foreign_repos(self):
        for bad in ('ext::sh -c id', '--upload-pack=x', 'https://me:pw@github.com/a/b', 'file:///etc', 'ssh://-oProxyCommand=x/y'):
            with self.assertRaises(AssertionError, msg=bad):
                self.call(self.a, f'backup_url({bad!r})')
        self.assertEqual(self.call(self.a, "[backup_url(x) for x in ('me/s', 'github.com/me/s/', 'https://github.com/me/s/tree/main')]"),
                         ['https://github.com/me/s.git'] * 3)
        work = self.dir / 'work'
        subprocess.run(['git', 'clone', '-q', str(self.remote), str(work)], check=True, env=ENV, capture_output=True)
        (work / 'app.py').write_text('x'); git(work, 'checkout', '-q', '-B', 'main'); git(work, 'add', '.'); git(work, 'commit', '-qm', 'x'); git(work, 'push', '-q', 'origin', 'main')
        with self.assertRaisesRegex(AssertionError, '别的内容'):
            self.connect(self.a)
        self.assertEqual(self.call(self.a, 'backup_status()'), {'connected': False})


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
