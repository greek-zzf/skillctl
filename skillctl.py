#!/usr/bin/env python3
"""skillctl — local manager for Agent Skills (the control plane, not the skills themselves).

This repository ships only the management tool (`skillctl.py` + `panel.html`).
Your skill sources stay outside the repo:

Store:   ~/skill-sources/mine/    (your own & forked skills — takes priority)
         ~/skill-sources/vendor/  (open-source / third-party skills)
State:   ~/skill-sources/_hub/state.json   ({agent: [skill, ...]})
Agents:  skill dirs are resolved locally (candidate paths + ~/.*/skills discovery);
         each dir contains only symlinks into the store (plus "native" real dirs we never touch)
Shared:  ~/.agents/skills is read directly by Codex, Cursor and others, so it gets links like any tool

  skillctl            open the web panel (same as `skillctl ui`)
  skillctl sync       ingest new installs into vendor/, then rebuild every agent's symlinks
  skillctl outdated   detect updates / upstream removals for vendor skills
  skillctl update [names...]  update outdated + delete upstream-removed, then sync
  skillctl rollback [name]    go back to the version before its last update (no name: list them)
  skillctl doctor     report problems
  skillctl ls [agent] list enabled skills
  skillctl fork <name>  copy a vendor/ skill into mine/ for customization
  skillctl backup [repo]  back up to a private git repo and sync with your other computers
  skillctl rm <name>  move a skill source to trash and clean up all agent symlinks
  skillctl pack <agent>  zip enabled skills for upload (chatgpt / claude-desktop)

The first run lists what it will move and waits for a yes; --yes answers it in advance.
"""
import atexit, base64, difflib, functools, hashlib, json, os, platform, re, secrets, shlex, shutil, socketserver, stat, subprocess, sys, tarfile, tempfile, threading, time, urllib.error, urllib.parse, urllib.request, uuid, webbrowser, zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from collections import defaultdict
from contextlib import contextmanager

IS_WIN = os.name == 'nt'
if IS_WIN:
    import msvcrt
else:
    import fcntl


# ---------------------------------------------------------------- platform
def _fwd(p):
    """Paths are kept with forward slashes everywhere; Windows accepts them too."""
    return p.replace('\\', '/') if IS_WIN else p


def _tilde(p):
    """Shorten the home directory to ~ for display."""
    p = _fwd(p)
    same = os.path.normcase(p[:len(H)]) == os.path.normcase(H)
    return '~' + p[len(H):] if same and p[len(H):len(H) + 1] in ('', '/') else p


def _is_link(p):
    """Symlink, or on Windows a directory junction (what we and `npx skills` create there)."""
    if os.path.islink(p):
        return True
    if not IS_WIN:
        return False
    try:
        return os.lstat(p).st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    except (OSError, AttributeError):
        return False


def _link_dir(target, p):
    """Link p -> target. Junctions need no admin rights or developer mode, unlike symlinks."""
    if not IS_WIN:
        os.symlink(target, p)
        return
    target, p = os.path.abspath(target), os.path.abspath(p)
    try:
        import _winapi
        _winapi.CreateJunction(target, p)
    except (ImportError, AttributeError, OSError):   # e.g. the home directory is on a network drive
        if os.path.isdir(p) and not _is_link(p):
            os.rmdir(p)   # CreateJunction makes an empty directory first; rmdir refuses a non-empty one
        os.symlink(target, p, target_is_directory=True)


def _retry_busy(fn, *args):
    """Windows refuses to touch files another process has open, often only for a moment."""
    for delay in (0.05, 0.1, 0.2, 0.4, 0.8, None):
        try:
            return fn(*args)
        except PermissionError:
            if not IS_WIN or delay is None:
                raise
            time.sleep(delay)


def _move(src, dst):
    if IS_WIN:
        # shutil.move would fall back to copy + delete and could leave half of a folder behind
        try:
            return _retry_busy(os.rename, src, dst)
        except PermissionError:
            raise ValueError(f'{_tilde(src)} 正被其他程序占用，请关闭后重试')
        except OSError:
            pass   # other drive, or dst exists: same handling as elsewhere
    return shutil.move(src, dst)


def _rmtree(path):
    def writable(fn, p, _exc):   # git marks its object files read-only
        try:
            os.chmod(p, stat.S_IWRITE)
            fn(p)
        except OSError:
            pass
    if IS_WIN:
        shutil.rmtree(path, **{'onexc' if sys.version_info >= (3, 12) else 'onerror': writable})
    else:
        shutil.rmtree(path, ignore_errors=True)


def _load_json(path):
    def read():
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    return _retry_busy(read)


def _save_json(path, data, indent):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=indent, ensure_ascii=False)
    _retry_busy(os.replace, tmp, path)


def _open_url(url):
    if sys.platform == 'darwin':
        subprocess.run(['open', url])
    else:
        webbrowser.open(url)


def _show_in_files(p, select=False):
    """Open a folder in the file manager, or reveal one item in it. Never fails the caller."""
    try:
        if sys.platform == 'darwin':
            subprocess.run(['open', *(['-R'] if select else []), p], check=False)
        elif not IS_WIN:
            subprocess.Popen(['xdg-open', os.path.dirname(p) if select else p],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif select:
            subprocess.Popen(f'explorer /select,"{os.path.normpath(p)}"')   # a path cannot contain quotes
        else:
            os.startfile(os.path.normpath(p))
    except OSError:
        pass

H = _fwd(os.path.expanduser('~'))
TOOL = os.path.dirname(os.path.realpath(__file__))  # this repo / install dir
STORE = f'{H}/skill-sources'             # skill sources live outside this repo
MINE = f'{STORE}/mine'
VENDOR = f'{STORE}/vendor'
HUB = f'{STORE}/_hub'                    # runtime state only (not the tool source)
STATE = f'{HUB}/state.json'
TRASH = f'{HUB}/trash'
TRASH_NOTE = '.skillctl.json'
DIST = f'{HUB}/dist'
PANEL = f'{TOOL}/panel.html'
STAGING = f'{H}/.agents/skills'          # where `npx skills add -g` installs, and what several tools read directly
SHARED = 'shared'                        # that folder as a column of its own
LOCK = f'{H}/.agents/.skill-lock.json'
PORT = 8765
APP_PORT = 8766                          # of the Mac app, so that it gets along with a panel in the browser

# Known AI tools: label + candidate skill dirs (checked locally; first existing wins).
# Empty candidates = upload-only (no local symlink dir).
AGENT_SPECS = [
    ('claude',         'Claude Code',              [f'{H}/.claude/skills']),
    ('antigravity',    'Antigravity (IDE/2.0/CLI)', [
        f'{H}/.gemini/config/skills',
        f'{H}/.gemini/antigravity/skills',
        f'{H}/.gemini/skills',
    ]),
    ('codex',          'Codex',                    [f'{H}/.codex/skills']),
    ('cursor',         'Cursor',                   [f'{H}/.cursor/skills']),
    ('grok',           'Grok CLI',                 [f'{H}/.grok/skills']),
    ('trae',           'Trae',                     [f'{H}/.trae/skills']),
    ('trae-cn',        'Trae CN',                  [f'{H}/.trae-cn/skills']),
    ('codebuddy',      'CodeBuddy',                [f'{H}/.codebuddy/skills']),
    ('openclaw',       'OpenClaw',                 [f'{H}/.openclaw/skills']),
    ('zcode',          'ZCode',                    [f'{H}/.zcode/skills']),
    ('chatgpt',        'ChatGPT（上传）',            []),
    ('claude-desktop', 'Claude 桌面版（上传）',       []),
]
# Dotdirs under $HOME whose ./skills should never be treated as an agent root.
AGENT_DISCOVER_SKIP = {
    '.agents',           # npx skills staging (STAGING), listed as SHARED
    '.cursor',           # covered by AGENT_SPECS; also has skills-cursor builtins
    '.claude', '.codex', '.grok', '.gemini',
    '.trae', '.trae-cn', '.codebuddy', '.openclaw', '.zcode',
    '.npm', '.cache', '.local', '.config', '.Trash',
}
AGENT_DISCOVER_SKIP_SUBSTR = (
    '/bundled/', '/builtin/', 'backup', 'vendor_imports',
    'skills-cursor', '/extensions/',
)
# Skills that a tool ships in the same folder as the user's own. Most tools keep theirs elsewhere (Codex in
# skills/.system, Cursor in skills-cursor, others inside the program), so there is little to list here.
BUILTIN = {'codex': {'codex-primary-runtime'}}


def _points_into_store(path):
    try:
        return in_store(path)
    except OSError:
        return False


def _skill_dir_score(path):
    """Prefer dirs that already point into our store; then by entry count."""
    if not os.path.isdir(path):
        return (-1, 0)
    links_in_store = entries = 0
    try:
        names = os.listdir(path)
    except OSError:
        return (-1, 0)
    for n in names:
        if n.startswith('.'):
            continue
        entries += 1
        p = f'{path}/{n}'
        if _is_link(p) and _points_into_store(p):
            links_in_store += 1
    return (links_in_store, entries)


# Always listed even if the skills dir is missing (sync may create it).
CORE_AGENTS = {'claude', 'antigravity', 'codex', 'cursor', 'grok', 'chatgpt', 'claude-desktop'}


def _pick_skill_dir(candidates, used_realpaths, required=False):
    """Pick the best existing candidate not already claimed.

    If none exist: return preferred path when required, else None.
    """
    existing = []
    for c in candidates:
        if not os.path.isdir(c):
            continue
        try:
            rp = os.path.realpath(c)
        except OSError:
            continue
        if rp in used_realpaths:
            continue
        existing.append(c)
    if existing:
        best = max(existing, key=_skill_dir_score)
        used_realpaths.add(os.path.realpath(best))
        return best
    if required and candidates:
        return candidates[0]
    return None


def _looks_like_agent_skills(path):
    """True if dir looks like an AI-tool skills root (not empty junk)."""
    try:
        names = [n for n in os.listdir(path) if not n.startswith('.')]
    except OSError:
        return False
    if not names:
        return False
    for n in names:
        p = f'{path}/{n}'
        if _is_link(p) or os.path.isfile(f'{p}/SKILL.md'):
            return True
    return False


def _discover_extra_agents(used_realpaths):
    """Scan ~/.*/skills for tools not listed in AGENT_SPECS."""
    extras = []
    try:
        home_entries = os.listdir(H)
    except OSError:
        return extras
    for name in sorted(home_entries):
        if not name.startswith('.') or name in AGENT_DISCOVER_SKIP:
            continue
        skills = f'{H}/{name}/skills'
        if not os.path.isdir(skills):
            continue
        if any(s in skills for s in AGENT_DISCOVER_SKIP_SUBSTR):
            continue
        try:
            rp = os.path.realpath(skills)
        except OSError:
            continue
        if rp in used_realpaths:
            continue
        if not _looks_like_agent_skills(skills):
            continue
        used_realpaths.add(rp)
        aid = name.lstrip('.')
        extras.append((aid, aid, skills))
    return extras


def get_agents():
    """Resolve local AI-tool skill dirs. Returns {id: (label, dir|None)}."""
    used = set()
    agents = {}
    for aid, label, candidates in AGENT_SPECS:
        if not candidates:
            agents[aid] = (label, None)
            continue
        picked = _pick_skill_dir(candidates, used, required=aid in CORE_AGENTS)
        if picked is None:
            continue
        agents[aid] = (label, picked)
    for aid, label, path in _discover_extra_agents(used):
        if aid not in agents:
            agents[aid] = (label, path)
    # unless it is the very folder of a tool above (linked to each other), or leads into the store
    if not _staging_in_store() and not any(d and _same_dir(d, STAGING) for _, d in agents.values()):
        agents = {SHARED: ('共用（~/.agents/skills）', STAGING), **agents}
    return agents


def _same_dir(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _staging_in_store():
    return _is_under(os.path.realpath(STAGING), os.path.realpath(STORE))


# ---------------------------------------------------------------- catalog
def frontmatter(path):
    try:
        text = open(path, encoding='utf-8', errors='ignore').read(6000)
    except OSError:
        return {}
    m = re.match(r'---\s*\n(.*?)\n---', text, re.S)
    if not m:
        return {}
    out, lines = {}, m.group(1).split('\n')
    for i, line in enumerate(lines):
        kv = re.match(r'^(name|description):\s*(.*)$', line)
        if not kv:
            continue
        val = kv.group(2).strip()
        if val in ('', '>', '|', '>-', '|-'):
            more = []
            for nxt in lines[i + 1:]:
                if nxt.startswith((' ', '\t')):
                    more.append(nxt.strip())
                else:
                    break
            val = ' '.join(more)
        out[kv.group(1)] = val.strip('"\'')
    return out


def lock_sources():
    try:
        return {k: v.get('source', '') for k, v in _load_json(LOCK)['skills'].items()}
    except (OSError, ValueError, KeyError):
        return {}


def _walk_nested(cat, base, origin, source, pack, seen, conflicts):
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if not d.startswith('.') and d != 'node_modules']
        if root.count(os.sep) - base.count(os.sep) > 3:
            dirs[:] = []
        if 'SKILL.md' in files and root != base:
            root = _fwd(root)
            n = os.path.basename(root)
            if n in seen:
                conflicts.append((origin, n, seen[n], root))
            else:
                seen[n] = root
                if n not in cat:
                    fm = frontmatter(f'{root}/SKILL.md')
                    cat[n] = {'path': root, 'desc': fm.get('description', ''),
                              'origin': origin, 'source': source, 'pack': pack}
            dirs[:] = []


def _scan_root(cat, root_dir, origin, single_label, pack_prefix, conflicts):
    if not os.path.isdir(root_dir):
        return
    seen = {}
    for n in sorted(os.listdir(root_dir)):
        p = f'{root_dir}/{n}'
        if n.startswith(('.', '_')) or not os.path.isdir(p):
            continue
        if os.path.isfile(f'{p}/SKILL.md'):
            if n in seen:
                conflicts.append((origin, n, seen[n], p))
            else:
                seen[n] = p
                if n not in cat:
                    fm = frontmatter(f'{p}/SKILL.md')
                    cat[n] = {'path': p, 'desc': fm.get('description', ''),
                              'origin': origin, 'source': single_label, 'pack': None}
        else:
            _walk_nested(cat, p, origin, f'{pack_prefix}{n}', n, seen, conflicts)


def catalog_with_conflicts():
    """Return ({name: {path, desc, origin, source, pack}}, conflicts) — mine/ overrides vendor/."""
    cat, conflicts = {}, []
    _scan_root(cat, MINE, 'mine', '我的自建', '我的自建 · ', conflicts)
    _scan_root(cat, VENDOR, 'vendor', '开源 · 独立', '', conflicts)
    return cat, conflicts


def catalog():
    return catalog_with_conflicts()[0]


# ---------------------------------------------------------------- state
class BusyError(Exception):
    pass


LOCK_WAIT_SEC = 30
_STATE_LOCK = threading.RLock()   # between threads of the panel
_state_lock_file = None           # flock on _hub/.lock: between the panel and the CLI


@contextmanager
def state_lock(wait=LOCK_WAIT_SEC):
    """Serialize read-modify-write of the store and state.json. Reentrant within a thread."""
    global _state_lock_file
    busy = BusyError('另一个 skillctl 操作正在进行，请稍后重试')
    deadline = time.monotonic() + wait
    if not _STATE_LOCK.acquire(timeout=wait):
        raise busy
    outermost = _state_lock_file is None
    try:
        if outermost:
            os.makedirs(HUB, exist_ok=True)
            f = open(f'{HUB}/.lock', 'a', encoding='utf-8')
            while True:
                try:
                    if IS_WIN:
                        f.seek(0)
                        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (BlockingIOError, PermissionError):   # flock / msvcrt
                    if time.monotonic() >= deadline:
                        f.close()
                        raise busy from None
                    time.sleep(0.05)
            _state_lock_file = f
        yield
    finally:
        if outermost and _state_lock_file is not None:
            if IS_WIN:
                _state_lock_file.seek(0)
                msvcrt.locking(_state_lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            _state_lock_file.close()   # closing releases the flock
            _state_lock_file = None
        _STATE_LOCK.release()


def locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with state_lock():
            return fn(*args, **kwargs)
    return wrapper


def load_state():
    agents = get_agents()
    if os.path.exists(STATE):
        s = _load_json(STATE)
    else:  # bootstrap from what is linked right now
        s = {'agents': {}, 'known': sorted(catalog())}
    if SHARED in agents and SHARED not in s['agents'] and s.get('doctor_ignored'):
        # links in ~/.agents/skills were reported under another key before it became a column
        old = _issue_key('staging', 'staging')
        s['doctor_ignored'] = [_issue_key('external', SHARED, k[len(old):])
                               if k.startswith(old) and _is_link(f'{STAGING}/{k[len(old):]}') else k
                               for k in s['doctor_ignored'] if isinstance(k, str)]
    # New / newly discovered agents: seed from existing store-linked skills.
    for a in agents:
        if a not in s['agents']:
            s['agents'][a] = _linked_now(a)
    s.setdefault('known', [])
    return s


def _linked_now(agent):
    """Skills this tool gets from us today: links into the store (even if the source is missing at the
    moment), and in the shared folder also the real folders that sync() is about to turn into links."""
    d = get_agents()[agent][1]
    if not d:
        return []
    ours = lambda p: any(_is_under(os.path.realpath(p), r) for r in (STORE, os.path.realpath(STORE)))
    incoming = {n for n, _, _ in _incoming()} if _same_dir(d, STAGING) else ()
    return sorted(n for n, k in scan(agent).items()
                  if k == 'linked' or n in incoming or (k == 'broken' and ours(f'{d}/{n}')))


def save_state(s):
    s['agents'] = {a: sorted(set(v)) for a, v in s['agents'].items()}
    s['known'] = sorted(set(s['known']))
    # preserve optional keys like updates
    _save_json(STATE, s, 1)


def in_store(p):
    rp = os.path.realpath(p)
    return any(_is_under(rp, root) or _is_under(rp, os.path.realpath(root)) for root in (STORE, STAGING))


def _builtin(agent, d):
    """The tool's own skills in its folder: {name: True if we know it, False if the user marked it}."""
    out = dict.fromkeys((_read_json_safe(STATE).get('builtin') or {}).get(agent) or [], False)
    out.update(dict.fromkeys(BUILTIN.get(agent, ()), True))
    try:
        with open(f'{d}/.bundled_manifest', encoding='utf-8-sig', errors='ignore') as f:   # Hermes: "name:hash" lines
            shipped = {line.split(':', 1)[0].strip() for line in f} - {''}
    except OSError:
        return out
    for n in os.listdir(d):   # Hermes sorts skills into category folders: one with a shipped skill is Hermes' own
        for cur, _, files in os.walk(f'{d}/{n}'):
            if 'SKILL.md' in files and {os.path.basename(cur), frontmatter(f'{cur}/SKILL.md').get('name')} & shipped:
                out[n] = True
                break
    return out


def scan(agent):
    """{name: 'linked' | 'native' | 'external' | 'broken' | 'builtin'} for an agent dir"""
    d = get_agents()[agent][1]
    out = {}
    if not d or not os.path.isdir(d):
        return out
    builtin = _builtin(agent, d)
    for n in os.listdir(d):
        p = f'{d}/{n}'
        if n.startswith('.'):
            continue
        if _is_link(p):
            kind = 'broken' if not os.path.exists(p) else ('linked' if in_store(p) else 'external')
        elif os.path.isdir(p):
            kind = 'native'
        else:
            continue
        out[n] = 'builtin' if builtin.get(n) or (n in builtin and kind in ('native', 'external')) else kind
    return out


def trash(p):
    dst = _trash_slot(p)
    _move(p, dst)
    return dst


def _trash_slot(p):
    """A free place in the trash that remembers where p came from: <time>/<path below home>."""
    stamp, rel, n = time.strftime('%Y%m%d-%H%M%S'), _fwd(os.path.relpath(p, H)), 1
    dst = f'{TRASH}/{stamp}/{rel}'
    while os.path.lexists(dst):
        n += 1
        dst = f'{TRASH}/{stamp}-{n}/{rel}'
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    return dst


def _trash_note(dst, agents, lock):
    """Remember what else belonged to a trashed skill, so restoring brings that back too."""
    note = f'{TRASH}/{_fwd(os.path.relpath(dst, TRASH)).split("/")[0]}/{TRASH_NOTE}'
    data = _read_json_safe(note)
    for a, names in agents.items():
        data.setdefault('agents', {}).setdefault(a, []).extend(names)
    data.setdefault('lock', {}).update(lock)
    _save_json(note, data, 1)


def _trash_roots(d):
    """The things that were trashed: the first folders on the way down that hold more than folders."""
    names = [n for n in os.listdir(d) if n not in (TRASH_NOTE, '.DS_Store')]
    if '.git' in names or any(_is_link(f'{d}/{n}') or not os.path.isdir(f'{d}/{n}') for n in names):
        yield d
        return
    for n in sorted(names):
        yield from _trash_roots(f'{d}/{n}')


def trash_items():
    items = []
    for stamp in sorted(os.listdir(TRASH), reverse=True) if os.path.isdir(TRASH) else []:
        m = re.fullmatch(r'(\d{4})(\d\d)(\d\d)-(\d\d)(\d\d)\d\d(?:-\d+)?', stamp)
        if not m or not os.path.isdir(f'{TRASH}/{stamp}'):
            continue
        note = _read_json_safe(f'{TRASH}/{stamp}/{TRASH_NOTE}')
        for root in _trash_roots(f'{TRASH}/{stamp}'):
            rel = root[len(f'{TRASH}/{stamp}/'):]
            if not rel:
                continue
            files, size = _dir_stats(root)
            md, name = f'{root}/SKILL.md', os.path.basename(root)
            items.append({
                'id': f'{stamp}/{rel}', 'name': name, 'path': f'~/{rel}',
                'agents': [a for a, names in (note.get('agents') or {}).items() if name in names],
                'at': '{}-{}-{} {}:{}'.format(*m.groups()), 'files': files, 'bytes': size,
                'desc': frontmatter(md).get('description', '') if os.path.isfile(md) else '',
                'isSkill': os.path.isfile(md), 'occupied': os.path.lexists(f'{H}/{rel}'),
            })
    return items


@locked
def restore_trash(item_id):
    if item_id not in {x['id'] for x in trash_items()}:
        raise ValueError('回收站里找不到这一项，可能已经恢复或清空')
    stamp, rel = item_id.split('/', 1)
    src, dst, name = f'{TRASH}/{item_id}', f'{H}/{rel}', os.path.basename(rel)
    note = _read_json_safe(f'{TRASH}/{stamp}/{TRASH_NOTE}')
    s = load_state()
    for a, (_, d) in get_agents().items():
        if d and os.path.normcase(os.path.dirname(dst)) == os.path.normcase(d) and _is_link(dst):
            os.unlink(dst)   # our own link took its place; the real folder comes back instead
            s['agents'][a] = [n for n in s['agents'].get(a, []) if n != name]
    if os.path.lexists(dst):
        trash(dst)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    _move(src, dst)
    _drop_empty_trash_folders(src)
    names = {n for n, v in catalog().items() if _is_under(v['path'], dst)}
    for a, was_on in (note.get('agents') or {}).items():
        s['agents'][a] = s['agents'].get(a, []) + [n for n in was_on if n in names]
    _merge_lock({n: e for n, e in (note.get('lock') or {}).items() if n in names})
    return [f'已恢复 {name}'] + sync(s)


def _drop_empty_trash_folders(taken):
    parent = os.path.dirname(taken)
    while parent != TRASH and not [n for n in os.listdir(parent) if n != TRASH_NOTE]:
        _rmtree(parent)
        parent = os.path.dirname(parent)


@locked
def empty_trash(item_id=None, days=None):
    """Delete for good: everything, one item, or only what was thrown away more than `days` days ago."""
    if item_id is None and days is None:
        if os.path.isdir(TRASH):
            _rmtree(TRASH)
        return
    if item_id is None and (type(days) is not int or days < 1):
        raise ValueError('天数不对')
    limit = time.strftime('%Y-%m-%d %H:%M', time.localtime(time.time() - days * 86400)) if item_id is None else ''
    gone = [x['id'] for x in trash_items() if (x['at'] < limit if item_id is None else x['id'] == item_id)]
    if item_id is not None and not gone:
        raise ValueError('回收站里找不到这一项，可能已经恢复或清空')
    for i in gone:
        _rmtree(f'{TRASH}/{i}')
        _drop_empty_trash_folders(f'{TRASH}/{i}')


def _merge_lock(entries):
    """Put `npx skills` tracking records back."""
    if not entries:
        return
    data = _read_json_safe(LOCK)
    data.setdefault('version', 3)
    data.setdefault('skills', {}).update(entries)
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    _save_json(LOCK, data, 2)


# ---------------------------------------------------------------- ingest + sync
def _vendor_dst(name, locks, existing_vendor):
    """Pick destination inside vendor/: update in-place, or place into matching pack folder."""
    if name in existing_vendor:
        return existing_vendor[name]['path']
    src = locks.get(name, '')
    if '/' in src:
        owner, repo = src.split('/', 1)
        for cand in (repo, f'{repo}-skills', f'{owner}-{repo}'):
            cp = f'{VENDOR}/{cand}'
            if os.path.isdir(cp) and not os.path.isfile(f'{cp}/SKILL.md'):
                return f'{cp}/{name}'
    return f'{VENDOR}/{name}'


def _incoming():
    """[(name, from, to)] for fresh `npx skills` installs in ~/.agents/skills. Only looks, changes nothing."""
    if not os.path.isdir(STAGING) or _staging_in_store():
        return []
    locks, existing_vendor, out = lock_sources(), {}, []
    _scan_root(existing_vendor, VENDOR, 'vendor', '开源 · 独立', '', [])
    for n in sorted(os.listdir(STAGING)):
        p = f'{STAGING}/{n}'
        if not n.startswith('.') and not _is_link(p) and os.path.isfile(f'{p}/SKILL.md'):
            out.append((n, p, _vendor_dst(n, locks, existing_vendor)))
    return out


def ingest(s, log):
    """Move fresh `npx skills` installs from ~/.agents/skills into vendor/. sync() then links them back."""
    for n, p, dst in _incoming():
        if os.path.exists(dst):
            trash(dst)
            log.append(f'更新 {n}（旧版本已移入 trash）')
        else:
            log.append(f'新增 {n}')
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        _move(p, dst)
        if n not in s['known']:  # brand-new: enable where the installer put or linked it
            for a, (_, d) in get_agents().items():
                if d and (_same_dir(d, STAGING) or _is_link(f'{d}/{n}')):
                    s['agents'].setdefault(a, []).append(n)
            s['known'].append(n)


def takeover_plan():
    """What the first sync would change. Only looks, so that the user can decide first."""
    moves = [{'name': n, 'from': _tilde(p), 'to': _tilde(dst), 'replaces': os.path.exists(dst)} for n, p, dst in _incoming()]
    dead, lost, stays = [], [], []
    for a, (label, d) in get_agents().items():
        ours = set(_linked_now(a))
        for n, kind in sorted(scan(a).items()):
            row = {'agent': label, 'name': n, 'path': _tilde(f'{d}/{n}')}
            if kind == 'broken':
                (lost if n in ours else dead).append({**row, 'target': _tilde(os.path.realpath(f'{d}/{n}'))})
            elif kind == 'native' and not _same_dir(d, STAGING) and os.path.isfile(f'{d}/{n}/SKILL.md'):
                stays.append(row)
    return {'moves': moves, 'dead': dead, 'lost': lost, 'stays': stays}


def takeover_pending():
    """The plan, if this is the first run and there is something to confirm; otherwise None."""
    if os.path.exists(STATE):
        return None
    plan = takeover_plan()
    return plan if plan['moves'] or plan['dead'] or plan['lost'] else None


def sync_agent(s, agent, cat, log):
    d = get_agents()[agent][1]
    if not d:
        return
    os.makedirs(d, exist_ok=True)
    on = set(s['agents'][agent])
    want = {n for n in on if n in cat}
    for n, kind in scan(agent).items():
        p = f'{d}/{n}'
        if n in on and n not in want:
            continue   # its source is missing for now: the link works again as soon as the folder is back
        if kind == 'broken' or (kind == 'linked' and (n not in want or os.path.realpath(p) != os.path.realpath(cat[n]['path']))):
            os.unlink(p)
            if n not in want:
                log.append(f'{agent}: 关闭 {n}')
    for n in sorted(want):
        p = f'{d}/{n}'
        if not os.path.lexists(p):
            _link_dir(cat[n]['path'], p)
            log.append(f'{agent}: 开启 {n}')


NOTE_MAX = 200


@locked
def set_note(name, text):
    """A line of your own about a skill, only for the panel. It is not written into SKILL.md, so updates never
    touch it. It stays when the skill is deleted: whoever picks it up from the trash gets it back."""
    if name not in catalog():
        raise ValueError(f'找不到 skill: {name}')
    text = ' '.join(str(text or '').split())
    if len(text) > NOTE_MAX:
        raise ValueError(f'备注太长了，最多 {NOTE_MAX} 个字')
    s = load_state()
    notes = s.setdefault('notes', {})
    if text:
        notes[name] = text
    else:
        notes.pop(name, None)
    save_state(s)


def _notes(d):
    """The notes in a state, the backup's file or its settings. Whatever else is in there is left out."""
    notes = d.get('notes')
    return {n: t for n, t in notes.items() if isinstance(t, str) and t} if isinstance(notes, dict) else {}


def _forget(s, names):
    """Drop the switches of skills that were deleted on purpose, unless another copy took their place."""
    left = catalog()
    for a, on in s['agents'].items():
        s['agents'][a] = [n for n in on if n not in names or n in left]
    return s


@locked
def sync(s=None):
    s = s or load_state()
    log = []
    ingest(s, log)
    cat = catalog()
    # A source can be missing only for a while (moved, not mounted), so its switches are kept
    enabled = {n for on in s['agents'].values() for n in on}
    s['known'] = [n for n in s['known'] if n in cat or n in enabled]
    for n in cat:
        if n not in s['known']:
            s['known'].append(n)
    for a in get_agents():
        s['agents'].setdefault(a, [])
        sync_agent(s, a, cat, log)
    save_state(s)
    return log


@locked
def fork_skill(name):
    cat = catalog()
    if name not in cat:
        sys.exit(f'找不到 skill: {name}')
    if cat[name]['origin'] == 'mine':
        sys.exit(f'{name} 已经在 mine/ 中: {_tilde(cat[name]["path"])}')
    dst = f'{MINE}/{name}'
    os.makedirs(MINE, exist_ok=True)
    shutil.copytree(cat[name]['path'], dst, symlinks=True)
    return [f'已复制到 {_tilde(dst)}（优先于 vendor/）'] + sync()


def _has_skill(d):
    return any('SKILL.md' in fs for _, _, fs in os.walk(d))


def _purge_lock(names):
    """Drop skills from ~/.agents/.skill-lock.json so they won't be re-tracked."""
    try:
        data = _load_json(LOCK)
    except (OSError, ValueError):
        return
    skills = data.get('skills') or {}
    changed = False
    for n in names:
        if n in skills:
            del skills[n]
            changed = True
    if not changed:
        return
    data['skills'] = skills
    _save_json(LOCK, data, 2)


@locked
def remove_skills(names):
    cat, log, packs_to_check = catalog(), [], set()
    enabled, tracked = load_state()['agents'], load_lock()
    removed = []
    for name in names:
        if name not in cat:
            continue
        info = cat[name]
        p = info['path']
        if info['pack']:
            base = MINE if info['origin'] == 'mine' else VENDOR
            packs_to_check.add(f'{base}/{info["pack"]}')
        if os.path.exists(p):
            _trash_note(trash(p), {a: [name] for a, on in enabled.items() if name in on},
                        {name: tracked[name]} if name in tracked else {})
            log.append(f'已移入回收站: {_tilde(p)}')
            removed.append(name)
    for pd in sorted(packs_to_check):
        if os.path.isdir(pd) and not _has_skill(pd):
            trash(pd)
            log.append(f'空组目录已移入回收站: {_tilde(pd)}')
    if removed:
        _purge_lock(removed)
    return log + sync(_forget(load_state(), removed))


def remove(name):
    if name not in catalog():
        sys.exit(f'找不到 skill: {name}')
    return remove_skills([name])


def _issue_key(kind, scope_id, name=''):
    return f'{kind}|{scope_id}|{name or ""}'


def _frontmatter_version(skill_md):
    try:
        text = open(skill_md, encoding='utf-8', errors='ignore').read(6000)
    except OSError:
        return None
    m = re.match(r'---\s*\n(.*?)\n---', text, re.S)
    if not m:
        return None
    lines = m.group(1).split('\n')
    in_meta = False
    for line in lines:
        if re.match(r'^version:\s*\S', line):
            val = line.split(':', 1)[1].strip().strip('"\'')
            return val or None
        if re.match(r'^metadata:\s*$', line):
            in_meta = True
            continue
        if in_meta:
            if line and not line[0].isspace():
                in_meta = False
            elif re.match(r'^\s+version:\s*\S', line):
                val = line.split(':', 1)[1].strip().strip('"\'')
                return val or None
    return None


def _skill_dir_snapshot(root):
    """Return (items_map, meta_dict) for a skill directory, ignoring macOS/Python noise."""
    skip = {'.DS_Store', '__pycache__', '.git'}
    items = {}
    file_count = 0
    total_bytes = 0
    max_mtime = 0.0
    try:
        for cur, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in skip)
            rel_dir = os.path.relpath(cur, root)
            if rel_dir != '.':
                items[rel_dir] = ('dir', None)
            for fn in sorted(files):
                if fn in skip:
                    continue
                fp = os.path.join(cur, fn)
                rel = os.path.relpath(fp, root)
                if _is_link(fp):
                    items[rel] = ('link', os.readlink(fp))
                else:
                    st = os.stat(fp)
                    with open(fp, 'rb') as f:
                        items[rel] = ('file', f.read())
                    file_count += 1
                    total_bytes += st.st_size
                    if st.st_mtime > max_mtime:
                        max_mtime = st.st_mtime
    except OSError:
        return None, None
    meta = {
        'path': _tilde(root),
        'version': _frontmatter_version(os.path.join(root, 'SKILL.md')),
        'mtime': time.strftime('%Y-%m-%d %H:%M', time.localtime(max_mtime)) if max_mtime else None,
        'mtimeTs': int(max_mtime) if max_mtime else 0,
        'files': file_count,
        'bytes': total_bytes,
    }
    return items, meta


def _diff_stats(local_items, cat_items):
    """File-level diff counts when replacing cat_items with local_items."""
    if local_items is None or cat_items is None:
        return None
    lk = {k for k, v in local_items.items() if v[0] != 'dir'}
    ck = {k for k, v in cat_items.items() if v[0] != 'dir'}
    return {
        'added': len(lk - ck),
        'removed': len(ck - lk),
        'modified': sum(1 for k in (lk & ck) if local_items[k] != cat_items[k]),
    }


def _mtime_relation(local_meta, cat_meta):
    """Return 'local_newer' | 'repo_newer' | 'same' | None."""
    if not local_meta or not cat_meta:
        return None
    lt, ct = local_meta.get('mtimeTs') or 0, cat_meta.get('mtimeTs') or 0
    if not lt or not ct:
        return None
    if abs(lt - ct) <= 60:
        return 'same'
    return 'local_newer' if lt > ct else 'repo_newer'


def _dirs_equal(a, b):
    """Compare two skill directories recursively, ignoring macOS/Python noise."""
    sa, _ = _skill_dir_snapshot(a)
    sb, _ = _skill_dir_snapshot(b)
    return sa is not None and sb is not None and sa == sb


def _issue(kind, scope, message, name=None, path=None, hint=None, **extra):
    item = {'kind': kind, 'scope': scope, 'message': message}
    if name:
        item['name'] = name
    if path:
        item['path'] = _tilde(path)
    if hint:
        item['hint'] = hint
    for k, v in extra.items():
        if v is not None:
            item[k] = _tilde(v) if isinstance(v, str) and k in ('altPath', 'target') else v
    return item


def _ignored_set(state=None):
    s = state if state is not None else load_state()
    raw = s.get('doctor_ignored') or []
    return {k for k in raw if isinstance(k, str) and k}


def _safe_entry_name(name):
    return (
        isinstance(name, str)
        and name
        and name not in ('.', '..')
        and '/' not in name
        and '\\' not in name
        and not (IS_WIN and ':' in name)   # drive letters, alternate streams
    )


def _expand_user_path(p):
    if not isinstance(p, str) or not p:
        return ''
    if p == '~':
        return H
    if p.startswith('~/'):
        return os.path.join(H, p[2:])
    return p


def _allowed_reveal_roots():
    roots = [STORE, STAGING]
    for _, d in get_agents().values():
        if d:
            roots.append(d)
    return [os.path.normpath(r) for r in roots if r]


def _is_under(path, root):
    np, nr = (os.path.normcase(os.path.normpath(x)) for x in (path, root))
    return np == nr or np.startswith(nr + os.sep)


def _refuse_builtin(agent, name):
    if scan(agent).get(name) == 'builtin':
        raise ValueError(f'{name} 是 {get_agents()[agent][0]} 内置的，不归 skillctl 管')


def _replace_with_store_link(s, agent_id, name, cat, log):
    _, d = get_agents()[agent_id]
    if not d:
        return False
    _refuse_builtin(agent_id, name)
    p = os.path.join(d, name)
    if _is_link(p):
        if os.path.exists(p) and os.path.realpath(p) == os.path.realpath(cat[name]['path']):
            return False
        os.unlink(p)
        log.append(f'{agent_id}: 移除软链 {name}')
    elif os.path.isdir(p):
        trash(p)
        log.append(f'{agent_id}: 备份原生目录 {name} 到回收站')
    else:
        return False
    enabled = s['agents'].setdefault(agent_id, [])
    if name not in enabled:
        enabled.append(name)
    return True


def _set_frontmatter_desc(skill_md, desc):
    clean = ' '.join(str(desc or '').splitlines()).strip()
    if not clean:
        raise ValueError('description 不能为空')
    quoted = json.dumps(clean, ensure_ascii=False)
    text = open(skill_md, encoding='utf-8', errors='ignore').read()
    m = re.match(r'^(---\s*\n)(.*?)(\n---(?:\n|$))', text, re.S)
    if m:
        body = m.group(2)
        lines = body.split('\n')
        out = []
        replaced = False
        i = 0
        while i < len(lines):
            if not replaced and re.match(r'^description:\s*(.*)$', lines[i]):
                val = re.match(r'^description:\s*(.*)$', lines[i]).group(1).strip()
                out.append(f'description: {quoted}')
                replaced = True
                i += 1
                if val in ('', '>', '|', '>-', '|-'):
                    while i < len(lines) and lines[i].startswith((' ', '\t')):
                        i += 1
                continue
            out.append(lines[i])
            i += 1
        if not replaced:
            out.append(f'description: {quoted}')
        new_text = m.group(1) + '\n'.join(out) + m.group(3) + text[m.end():]
    else:
        new_text = f'---\ndescription: {quoted}\n---\n\n{text}'
    tmp = skill_md + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        f.write(new_text)
    _retry_busy(os.replace, tmp, skill_md)


def doctor_report():
    """Structured health report for CLI + web panel."""
    s, (cat, conflicts) = load_state(), catalog_with_conflicts()
    ignored_list = list(dict.fromkeys(k for k in (s.get('doctor_ignored') or []) if isinstance(k, str) and k))
    ignored_set = set(ignored_list)
    snap_cache = {}
    all_issues = []

    def get_snap(path):
        rp = os.path.realpath(path)
        if rp not in snap_cache:
            snap_cache[rp] = _skill_dir_snapshot(rp)
        return snap_cache[rp]

    for origin, n, p1, p2 in conflicts:
        key = _issue_key('conflict', origin, n)
        s1, m1 = get_snap(p1)
        s2, m2 = get_snap(p2)
        same = (s1 is not None and s2 is not None and s1 == s2)
        dstats = None if same else _diff_stats(s1, s2)
        all_issues.append(_issue(
            'conflict', origin, f'重名冲突: {_tilde(p1)} vs {_tilde(p2)}',
            name=n, path=p1,
            hint='同名 skill 只会启用其中一个；保留其一，另一个会移入回收站',
            key=key, altPath=p2, sameAsAlt=same,
            firstMeta=m1, secondMeta=m2, diffStats=dstats))

    for a, (label, d) in get_agents().items():
        for n, kind in scan(a).items():
            key = _issue_key(kind, a, n)
            if kind == 'native' and _same_dir(d, STAGING):
                continue   # not taken in yet: reported below
            if kind == 'broken':
                in_cat = n in cat
                if not in_cat and n in s['agents'].get(a, []):
                    continue   # reported below as a missing source
                all_issues.append(_issue(
                    'broken', label, '失效软链', name=n,
                    path=f'{d}/{n}' if d else None,
                    hint='仓库中存在同名 skill，可重建软链或移除死链' if in_cat else '目标已不存在，可移除该死链',
                    key=key, agentId=a, inCatalog=in_cat))
            elif kind == 'native':
                p = f'{d}/{n}' if d else ''
                in_cat = n in cat
                has_skill_md = bool(p and os.path.isfile(os.path.join(p, 'SKILL.md')))
                same_as_cat = None
                local_meta = None
                cat_meta = None
                dstats = None
                if in_cat and p:
                    ls, local_meta = get_snap(p)
                    cs, cat_meta = get_snap(cat[n]['path'])
                    same_as_cat = (ls is not None and cs is not None and ls == cs)
                    if not same_as_cat:
                        dstats = _diff_stats(ls, cs)
                elif has_skill_md and p:
                    _, local_meta = get_snap(p)
                if in_cat and same_as_cat:
                    hint = '与仓库版本完全一致；改为软链后原目录会备份至回收站，内容/版本不变'
                elif in_cat:
                    hint = '和 ~/skill-sources 里的同名 skill 内容不同；对比后选一份保留，另一份会备份至回收站'
                elif has_skill_md:
                    hint = '还没收进 ~/skill-sources；收进去后原处留一条软链，内容不变'
                else:
                    hint = '真实目录且缺少 SKILL.md，可移入回收站或忽略'
                all_issues.append(_issue(
                    'native', label, '原生目录（不受管理）', name=n,
                    path=p or None, hint=hint,
                    key=key, agentId=a, inCatalog=in_cat,
                    sameAsCatalog=same_as_cat, hasSkillMd=has_skill_md,
                    localMeta=local_meta, catalogMeta=cat_meta, diffStats=dstats))
            elif kind == 'external':
                p = f'{d}/{n}' if d else ''
                target = os.path.realpath(p) if p else ''
                in_cat = n in cat
                same_as_cat = None
                local_meta = None
                cat_meta = None
                dstats = None
                if in_cat and target:
                    ls, local_meta = get_snap(target)
                    cs, cat_meta = get_snap(cat[n]['path'])
                    same_as_cat = (ls is not None and cs is not None and ls == cs)
                    if not same_as_cat:
                        dstats = _diff_stats(ls, cs)
                if in_cat and same_as_cat:
                    hint = '外部目标与仓库内容完全一致；改为仓库软链后统一管理，内容/版本不变（不删外部原文件）'
                elif in_cat:
                    rel = _mtime_relation(local_meta, cat_meta)
                    if rel == 'local_newer':
                        hint = '外部目标文件时间较新：改为仓库软链会切换为仓库较早版本（不删外部原文件）'
                    elif rel == 'repo_newer':
                        hint = '仓库文件时间较新：改为仓库软链会切换为仓库较新版本（不删外部原文件）'
                    else:
                        hint = '外部目标与仓库内容不同：改为仓库软链会切换版本（不删外部原文件）'
                else:
                    hint = '外部路径软链（常见于应用托管），建议忽略或按需移除（移除不删原文件）'
                all_issues.append(_issue(
                    'external', label, '指向仓库外的软链', name=n, path=target,
                    hint=hint, key=key, agentId=a, inCatalog=in_cat, target=target,
                    sameAsCatalog=same_as_cat, localMeta=local_meta,
                    catalogMeta=cat_meta, diffStats=dstats))
        for n in s['agents'].get(a, []):
            if n not in cat:
                key = _issue_key('missing', a, n)
                all_issues.append(_issue(
                    'missing', label, '源文件夹不见了，开关已保留', name=n,
                    hint='把它放回 ~/skill-sources 就会恢复；确定不要了，再从清单移除',
                    key=key, agentId=a))

    for n, v in cat.items():
        if not v['desc']:
            key = _issue_key('no_desc', 'repo', n)
            all_issues.append(_issue(
                'no_desc', '仓库', '缺少 description', name=n, path=v.get('path'),
                hint='在 SKILL.md frontmatter 补 description',
                key=key))

    if os.path.isdir(STAGING) and not _staging_in_store():
        for x in sorted(os.listdir(STAGING)):
            p = os.path.join(STAGING, x)
            if x.startswith('.') or _is_link(p):   # links are checked above, like those of any tool
                continue
            has_md = os.path.isfile(os.path.join(p, 'SKILL.md'))
            all_issues.append(_issue(
                'staging', '~/.agents/skills', '未收编的 skill' if has_md else '未收编的内容（缺少 SKILL.md）', name=x, path=p,
                hint='点击同步收编到 vendor/' if has_md else 'sync 不会收编，可移入回收站或忽略',
                key=_issue_key('staging', 'staging', x), hasSkillMd=has_md, inCatalog=x in cat))

    grok = f'{H}/.grok/config.toml'
    if os.path.exists(grok) and 'skills = false' not in open(grok, encoding='utf-8', errors='ignore').read():
        key = _issue_key('grok_compat', 'grok', 'config')
        all_issues.append(_issue(
            'grok_compat', 'Grok', '仍会额外读取 ~/.claude/skills 和 ~/.cursor/skills',
            path=grok, hint='打开 config.toml 关闭 skills compat，避免重复加载',
            key=key))

    by_key = {it['key']: it for it in all_issues}
    issues = [it for it in all_issues if it['key'] not in ignored_set]
    ignored_items = []
    for k in ignored_list:
        if k in by_key:
            item = dict(by_key[k])
            item['ignored'] = True
            ignored_items.append(item)
        else:
            parts = k.split('|', 2)
            kind = parts[0] if len(parts) > 0 else 'unknown'
            scope_id = parts[1] if len(parts) > 1 else ''
            name = parts[2] if len(parts) > 2 else ''
            ignored_items.append({
                'key': k, 'kind': kind, 'scope': scope_id, 'name': name,
                'message': '已忽略（当前未检测到此问题）',
                'ignored': True, 'stale': True,
            })

    builtin_items = []
    for a, (label, d) in get_agents().items():
        known = _builtin(a, d) if d else {}
        builtin_items += [{'kind': 'builtin', 'agentId': a, 'scope': label, 'name': n, 'path': _tilde(f'{d}/{n}'), 'known': known.get(n, False)}
                          for n, kind in sorted(scan(a).items()) if kind == 'builtin']

    counts = defaultdict(int)
    for it in issues:
        counts[it['kind']] += 1
    return {
        'ok': not issues,
        'total': len(issues),
        'counts': dict(counts),
        'issues': issues,
        'ignoredCount': len(ignored_items),
        'ignoredItems': ignored_items,
        'builtinItems': builtin_items,
    }


@locked
def fix_doctor_issue(body):
    """Apply a safe, user-initiated remediation from the health check view."""
    action = (body.get('action') or '').strip()
    s = load_state()
    cat = catalog()
    agents = get_agents()
    ignored_set = _ignored_set(s)
    log = []
    message = '已处理'
    needs_sync = False

    if action == 'ignore':
        key = (body.get('key') or '').strip()
        if not key:
            raise ValueError('缺少问题标识 key')
        lst = list(dict.fromkeys(k for k in (s.get('doctor_ignored') or []) if isinstance(k, str) and k))
        if key not in lst:
            lst.append(key)
            s['doctor_ignored'] = lst
            save_state(s)
        message = '已忽略该问题（可在「已忽略」中恢复）'

    elif action == 'unignore':
        if body.get('all'):
            n = len(s.get('doctor_ignored') or [])
            s['doctor_ignored'] = []
            save_state(s)
            message = f'已恢复 {n} 条已忽略项'
        else:
            key = (body.get('key') or '').strip()
            lst = [k for k in (s.get('doctor_ignored') or []) if k != key]
            s['doctor_ignored'] = lst
            save_state(s)
            message = '已取消忽略'

    elif action == 'reveal':
        target = _expand_user_path(body.get('path') or '')
        grok = os.path.normpath(f'{H}/.grok/config.toml')
        if not target:
            raise ValueError('缺少路径')
        nt = os.path.normpath(target)
        allowed = (nt == grok) or any(_is_under(nt, r) for r in _allowed_reveal_roots())
        if not allowed:
            raise ValueError('路径不在允许范围内')
        if not os.path.lexists(nt):
            raise ValueError(f'路径不存在: {nt}')
        _show_in_files(nt, select=True)
        message = '已打开所在文件夹'

    elif action == 'remove_broken':
        if body.get('all'):
            removed = 0
            for a, (label, d) in agents.items():
                for n, kind in scan(a).items():
                    missing_source = n in s['agents'].get(a, []) and n not in cat
                    if kind == 'broken' and not missing_source and _issue_key('broken', a, n) not in ignored_set:
                        os.unlink(os.path.join(d, n))
                        log.append(f'{label}: 移除死链 {n}')
                        removed += 1
            message = f'已清理 {removed} 条失效软链'
        else:
            a, n = body.get('agentId') or '', body.get('name') or ''
            if a not in agents or not agents[a][1] or not _safe_entry_name(n):
                raise ValueError('无效的工具或 skill 名称')
            p = os.path.join(agents[a][1], n)
            if not (_is_link(p) and not os.path.exists(p)):
                raise ValueError('该项已不是失效软链')
            os.unlink(p)
            log.append(f'{agents[a][0]}: 移除死链 {n}')
            message = f'已移除失效软链 {n}'

    elif action == 'rebuild_broken':
        a, n = body.get('agentId') or '', body.get('name') or ''
        if a not in agents or not agents[a][1] or not _safe_entry_name(n):
            raise ValueError('无效的工具或 skill 名称')
        if n not in cat:
            raise ValueError(f'仓库里找不到 {n}')
        p = os.path.join(agents[a][1], n)
        if _is_link(p) and not os.path.exists(p):
            os.unlink(p)
        elif os.path.lexists(p):
            raise ValueError('目标位置已存在其他文件，未改动')
        enabled = s['agents'].setdefault(a, [])
        if n not in enabled:
            enabled.append(n)
        needs_sync = True
        message = f'已重建 {n} 的软链'

    elif action == 'remove_missing':
        if body.get('all'):
            removed = 0
            for a, (label, _) in agents.items():
                cur = s['agents'].get(a, [])
                kept = []
                for n in cur:
                    if n not in cat and _issue_key('missing', a, n) not in ignored_set:
                        log.append(f'{label}: 移除无效启用项 {n}')
                        removed += 1
                    else:
                        kept.append(n)
                s['agents'][a] = kept
            message = f'已移除 {removed} 个无效启用项'
        else:
            a, n = body.get('agentId') or '', body.get('name') or ''
            if a not in agents or not _safe_entry_name(n):
                raise ValueError('无效的工具或 skill 名称')
            s['agents'][a] = [x for x in s['agents'].get(a, []) if x != n]
            message = f'已从 {agents[a][0]} 清单移除 {n}'
        needs_sync = True   # their links go, too

    elif action == 'unlink_external':
        n = body.get('name') or ''
        if not _safe_entry_name(n):
            raise ValueError('无效的名称')
        a = body.get('agentId') or ''
        if a not in agents or not agents[a][1]:
            raise ValueError('无效的工具')
        p = os.path.join(agents[a][1], n)
        _refuse_builtin(a, n)
        if not (_is_link(p) and not in_store(p)):
            raise ValueError('目标不是外部软链')
        os.unlink(p)
        log.append(f'{agents[a][0]}: 移除外部软链 {n}')
        message = f'已移除外部软链 {n}'

    elif action == 'trash_entry':
        n = body.get('name') or ''
        if not _safe_entry_name(n):
            raise ValueError('无效的名称')
        if body.get('scope') == 'staging':
            p = os.path.join(STAGING, n)
            if not os.path.lexists(p) or _is_link(p):
                raise ValueError('目标不存在或是软链（请用移除软链）')
            dst = trash(p)
            log.append(f'移入回收站: {_tilde(dst)}')
            message = f'已将 {n} 移入回收站'
        else:
            a = body.get('agentId') or ''
            if a not in agents or not agents[a][1]:
                raise ValueError('无效的工具')
            p = os.path.join(agents[a][1], n)
            _refuse_builtin(a, n)
            if not (os.path.isdir(p) and not _is_link(p)):
                raise ValueError('目标不是真实目录')
            dst = trash(p)
            log.append(f'移入回收站: {_tilde(dst)}')
            message = f'已将 {n} 移入回收站'

    elif action == 'use_catalog':
        if body.get('allSafe'):
            report = doctor_report()
            changed = 0
            for it in report['issues']:
                if it['kind'] == 'native' and it.get('inCatalog') and it.get('sameAsCatalog') is True:
                    if _replace_with_store_link(s, it['agentId'], it['name'], cat, log):
                        changed += 1
                elif it['kind'] == 'external' and it.get('inCatalog'):
                    if _replace_with_store_link(s, it['agentId'], it['name'], cat, log):
                        changed += 1
            if changed:
                needs_sync = True
            message = f'已将 {changed} 处改为仓库软链' if changed else '没有可自动改链的一致项'
        else:
            a, n = body.get('agentId') or '', body.get('name') or ''
            if a not in agents or not agents[a][1] or not _safe_entry_name(n):
                raise ValueError('无效的工具或 skill 名称')
            if n not in cat:
                raise ValueError(f'仓库里找不到 {n}')
            targets = [a]
            if body.get('sameNameAll'):
                for other in agents:
                    if other == a:
                        continue
                    sc_other = scan(other)
                    kind = sc_other.get(n)
                    if kind in ('native', 'external') and _issue_key(kind, other, n) not in ignored_set:
                        targets.append(other)
            changed = 0
            for aid in targets:
                if _replace_with_store_link(s, aid, n, cat, log):
                    changed += 1
            needs_sync = True
            message = f'已将 {changed} 处 {n} 改为仓库软链'

    elif action in ('mark_builtin', 'unmark_builtin'):
        a, n = body.get('agentId') or '', body.get('name') or ''
        if a not in agents or not agents[a][1] or not _safe_entry_name(n):
            raise ValueError('无效的工具或 skill 名称')
        marked = set(s.setdefault('builtin', {}).get(a) or [])
        if action == 'mark_builtin':
            if scan(a).get(n) not in ('native', 'external', 'builtin'):
                raise ValueError(f'{agents[a][0]} 的文件夹里没有单独的 {n}')
            marked.add(n)
            message = f'已把 {n} 标为 {agents[a][0]} 内置'
        else:
            marked.discard(n)
            message = f'已取消标记 {n}'
        s['builtin'][a] = sorted(marked)
        save_state(s)

    elif action == 'resolve_conflict':
        origin = body.get('origin') or ''
        n = body.get('name') or ''
        drop_path = _expand_user_path(body.get('dropPath') or '')
        keep_path = _expand_user_path(body.get('keepPath') or '')
        if origin not in ('mine', 'vendor') or not _safe_entry_name(n):
            raise ValueError('无效的冲突参数')
        root = MINE if origin == 'mine' else VENDOR
        if not (drop_path and keep_path and _is_under(drop_path, root) and _is_under(keep_path, root)):
            raise ValueError('冲突路径不在仓库目录内')
        if os.path.realpath(drop_path) == os.path.realpath(keep_path):
            raise ValueError('保留与移除路径不能相同')
        if os.path.basename(os.path.normpath(drop_path)) != n or not os.path.isfile(os.path.join(drop_path, 'SKILL.md')):
            raise ValueError('待移除目录不是有效的同名 skill')
        if not os.path.isfile(os.path.join(keep_path, 'SKILL.md')):
            raise ValueError('保留目录无效')
        bak = trash(drop_path)
        log.append(f'已将冲突目录移入回收站: {_tilde(bak)}')
        needs_sync = True
        message = f'已保留一处 {n}，另一处移入回收站'

    elif action == 'set_desc':
        n = body.get('name') or ''
        desc = body.get('desc') or ''
        if n not in cat:
            raise ValueError(f'仓库里找不到 {n}')
        _set_frontmatter_desc(os.path.join(cat[n]['path'], 'SKILL.md'), desc)
        log.append(f'已更新 {n} 的 description')
        message = f'已补写 {n} 的描述'

    else:
        raise ValueError(f'未知的处理动作: {action}')

    if needs_sync:
        log.extend(sync(s))

    return {
        'ok': True,
        'message': message,
        'log': log,
        'data': api_data(),
        'doctor': doctor_report(),
    }


def _loose(names=None):
    """Skills lying in the tools' own folders: one entry per name, with every different version of it.

    A version is identified by its content, so whoever picks one gets exactly what was shown.
    """
    cat, locks, ignored, found = catalog(), lock_sources(), _ignored_set(), {}
    for a, (label, d) in get_agents().items():
        if not d or _same_dir(d, STAGING):
            continue
        for n, kind in scan(a).items():
            if (kind == 'native' and (names is None or n in names) and os.path.isfile(f'{d}/{n}/SKILL.md')
                    and _issue_key('native', a, n) not in ignored):
                found.setdefault(n, []).append({'agent': a, 'label': label, 'path': f'{d}/{n}'})
    known_tools, out = {spec[0] for spec in AGENT_SPECS}, []
    for n, places in sorted(found.items()):
        versions = {}
        for place in ([{'path': cat[n]['path']}] if n in cat else []) + places:
            items, meta = _skill_dir_snapshot(place['path'])
            if items is None:   # not readable: leave the whole skill alone
                versions = {}
                break
            v = versions.setdefault(_version_id(items), {'inStore': False, 'where': [], 'meta': meta, 'items': items})
            if 'agent' in place:
                v['where'].append(place)
            else:
                v['inStore'] = True
        if versions:
            cloned = any(os.path.exists(f'{x["path"]}/.git') and _git_origin(x['path']) for x in places)
            out.append({'name': n, 'desc': frontmatter(f'{places[0]["path"]}/SKILL.md').get('description', ''),
                        # no record of its origin: 'mine' is only a guess, so the panel asks
                        'known': n in locks or cloned, 'to': 'vendor' if n in locks or cloned else 'mine', 'store': cat[n]['origin'] if n in cat else None,
                        # a tool we only discovered may ship skills of its own: let the user look first
                        'unsure': all(x['agent'] not in known_tools for x in places), 'versions': versions,
                        'needs': sorted({x for v in versions.values() for w in v['where'] for x in _neighbours(w['path'], v['items'])})})
    return out


def read_skill(name, version=None):
    """What is in a skill, to read before switching it on. With `version` it is one of the loose copies."""
    if version is None:
        cat = catalog()
        if name not in cat:
            raise ValueError(f'找不到 skill: {name}')
        items = _skill_dir_snapshot(cat[name]['path'])[0] or {}
    else:
        g = next(iter(_loose({name})), None)
        if not g or version not in g['versions']:
            raise ValueError(STALE.format(name))
        items = g['versions'][version]['items']
    kind, data = items.get('SKILL.md', ('', None))
    if kind != 'file':
        raise ValueError('没读到 SKILL.md，请打开文件夹看看')
    text, files = data.decode('utf-8', 'replace'), sorted(_fwd(k) for k, v in items.items() if v[0] != 'dir')
    return {'name': name, 'text': text[:READ_MAX], 'cut': len(text) > READ_MAX, 'files': files[:200], 'more': max(0, len(files) - 200)}


def _version_id(items):
    h = hashlib.sha256()
    for rel, (kind, data) in sorted(items.items()):
        data = data if isinstance(data, bytes) else (data or '').encode()
        h.update(f'{kind}\0{_fwd(rel)}\0{len(data)}\0'.encode() + data)
    return h.hexdigest()[:20]


def _neighbours(path, items):
    """Things next to a skill that it refers to with ../ : they would be out of reach after a move."""
    names = set()
    for rel, (kind, data) in items.items():
        at = os.path.dirname(rel)
        if kind == 'link' and not os.path.isabs(data):
            refs = [data]
        elif kind == 'file' and rel.lower().endswith('.md'):
            refs = re.findall(r'(?:\.\./)+[\w.-]+', data.decode('utf-8', 'replace'))
        else:
            continue
        for ref in refs:
            parts = _fwd(os.path.normpath(os.path.join(at, ref))).split('/')
            if parts[0] == '..' and len(parts) > 1 and parts[1] != '..' and os.path.exists(f'{os.path.dirname(path)}/{parts[1]}'):
                names.add(parts[1])
    return sorted(names - {os.path.basename(path)})


def adopt_plan():
    return [{**g, 'versions': [{'id': i, 'inStore': v['inStore'], 'meta': v['meta'],
                                'where': [{**x, 'path': _tilde(x['path'])} for x in v['where']]}
                               for i, v in g['versions'].items()]} for g in _loose()]


READ_MAX = 200_000
STALE = '{} 的内容刚刚变了，请重新打开清单看一下'


def adopt_diff(name, a, b):
    """What differs between two versions of a skill, in the same form as the preview of an update."""
    g = next(iter(_loose({name})), None)
    if not g or a not in g['versions'] or b not in g['versions']:
        raise ValueError(STALE.format(name))
    return _content_diff(g['versions'][a]['items'], g['versions'][b]['items'])


def _content_diff(old, new):
    pick = lambda items, k: items[k][1] if k in items and items[k][0] == 'file' else None
    changed = sorted(k for k in set(old) | set(new) if pick(old, k) != pick(new, k))
    return {'files': [_file_change(_fwd(k), pick(old, k), pick(new, k)) for k in changed[:DIFF_MAX_FILES]],
            'more': max(0, len(changed) - DIFF_MAX_FILES)}


@locked
def adopt(rows):
    """Take loose skills into the store: [{name, version, to: 'mine' | 'vendor' | 'builtin'}].

    Everything is checked first. After that one that fails (e.g. in use on Windows) does not stop the others.
    """
    if not isinstance(rows, list) or not rows:
        raise ValueError('没有选中任何 skill')
    names = {r.get('name') for r in rows if isinstance(r, dict)}
    found = {g['name']: g for g in _loose(names)}
    for r in rows:
        name = r.get('name') if isinstance(r, dict) else None
        if name not in found or (r.get('to') != 'builtin' and r.get('version') not in found[name]['versions']):
            raise ValueError(STALE.format(name or '清单'))
        if r.get('to') not in ('mine', 'vendor', 'builtin'):
            raise ValueError('请选择归到自建、开源还是内置')
    s, log, errors, done = load_state(), [], [], 0
    for name, r in {r['name']: r for r in rows}.items():
        g = found[name]
        places = [x for v in g['versions'].values() for x in v['where']]
        try:
            if r['to'] == 'builtin':
                for x in places:
                    mine = s.setdefault('builtin', {}).setdefault(x['agent'], [])
                    mine += [name] if name not in mine else []
                log.append(f'标为内置 {name}')
            else:
                _adopt_one(s, name, g, g['versions'][r['version']], r['to'], places, log)
            done += 1
        except (OSError, ValueError) as e:
            errors.append(f'{name}：{e}')
    log += sync(s)
    return {'log': log, 'errors': errors, 'done': done}


def _adopt_one(s, name, g, version, to, places, log):
    """Keep one version in the store. Every other copy goes to the trash, and links take their place."""
    rest = places
    if not version['inStore']:
        src, own, bak = version['where'][0], g['store'] == 'mine', None
        if own:
            dst = catalog()[name]['path']
        elif to == 'mine' or g['store']:   # a changed open-source skill is kept next to the original, like a fork
            dst = f'{MINE}/{name}'
        else:
            existing_vendor = {}
            _scan_root(existing_vendor, VENDOR, 'vendor', '开源 · 独立', '', [])
            dst = _vendor_dst(name, lock_sources(), existing_vendor)
        if own:
            bak = trash(dst)
        elif os.path.lexists(dst):
            raise ValueError(f'{_tilde(dst)} 已经有别的内容')
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            _move(src['path'], dst)
        except (OSError, ValueError):
            if bak:
                _move(bak, dst)
            raise
        log.append(f'收进 {_tilde(dst)}')
        s['agents'].setdefault(src['agent'], []).append(name)
        rest = [x for x in places if x is not src]
    for x in rest:
        trash(x['path'])
        s['agents'].setdefault(x['agent'], []).append(name)


def _repo_entry(token):
    with _PREVIEW_LOCK:
        entry = _PREVIEW_STORE.get(token)
    if not entry or entry['source'] != 'github':
        raise ValueError('这个仓库的内容已经过期，请重新查一次')
    return entry


def _repo_copy(entry, name):
    sk = next((x for x in entry['skills'] if x['name'] == name), None)
    items = _skill_dir_snapshot(sk['localPath'])[0] if sk else None
    if items is None:
        raise ValueError(f'这个仓库里没有 {name}')
    return items


def adopt_repo_plan(url):
    """Which loose skills have the same name as one in this GitHub repository, and is it the same content?"""
    res = preview_github_install(url)
    entry, rows = _repo_entry(res['token']), []
    for name, g in {g['name']: g for g in _loose({x['name'] for x in res['skills']})}.items():
        if not g['store']:
            rows.append({'name': name, 'desc': g['desc'], 'same': set(g['versions']) == {_version_id(_repo_copy(entry, name))},
                         'where': sorted({x['agent'] for v in g['versions'].values() for x in v['where']})})
    if not rows:
        cancel_install_preview(res['token'])
    return {'token': res['token'], 'repo': res['repo'], 'repoUrl': res['repoUrl'], 'total': len(res['skills']),
            'tracked': res['tracked'], 'rows': rows}


def adopt_repo_diff(token, name):
    """From the copy on this computer that was changed last to the one in the repository."""
    g, new = next(iter(_loose({name})), None), _repo_copy(_repo_entry(token), name)
    if not g:
        raise ValueError(STALE.format(name))
    return _content_diff(max(g['versions'].values(), key=lambda v: v['meta']['mtimeTs'])['items'], new)


def adopt_from_repo(token, names):
    """These loose skills came from this repository: take its copies, with update tracking, and put links in the
    place of the loose ones, which go to the trash."""
    entry = _repo_entry(token)
    loose = {g['name'] for g in _loose(set(names or [])) if not g['store']}
    for n in names or ['']:
        if n not in loose:
            raise ValueError(STALE.format(n or '清单'))
        _repo_copy(entry, n)
    owner, repo = entry['repo'].split('/', 1)
    pack = _safe_segment(repo if 'skill' not in repo.lower() or len(repo) > 14 else f'{owner}-{repo}') or ''   # "skills" alone says nothing
    if any(os.path.lexists(f'{VENDOR}/{pack}/{x}') for x in ('.git', 'SKILL.md')):
        pack = ''   # that folder is a clone or a skill of its own
    first = {}
    for i, sk in enumerate(entry['skills']):
        first.setdefault(sk['name'], i)
    res = commit_install(token, 'vendor', pack, [], [{'id': first[n], 'action': 'install'} for n in dict.fromkeys(names)])
    got = {x['originalName'] for x in res['installed']}
    rows = [{'name': g['name'], 'to': 'vendor', 'version': next(i for i, v in g['versions'].items() if v['inStore'])}
            for g in _loose(got)]
    done = adopt(rows) if rows else {'log': [], 'errors': [], 'done': 0}
    return {**done, 'errors': [f'{x["name"]}：{x["error"]}' for x in res['errors']] + done['errors'], 'log': res['log'] + done['log']}


def doctor():
    """CLI-friendly one-line messages."""
    report = doctor_report()
    lines = []
    for it in report['issues']:
        name = f" {it['name']}" if it.get('name') else ''
        extra = f": {it['path']}" if it.get('path') and it['kind'] in ('external', 'conflict') else ''
        if it['kind'] == 'conflict':
            lines.append(f"[{it['scope']}] {it['message']}")
        elif it['kind'] == 'external':
            lines.append(f"[{it['scope']}] {it['message']}: {it.get('name')} -> {it.get('path')}")
        elif it['kind'] == 'grok_compat':
            lines.append(f"[{it['scope']}] {it['message']}")
        else:
            lines.append(f"[{it['scope']}] {it['message']}:{name}{extra}".rstrip(':'))
    return lines


@locked
def pack(agent):
    cat, s = catalog(), load_state()
    out = f'{DIST}/{agent}'
    if os.path.isdir(out):
        _rmtree(out)
    os.makedirs(out, exist_ok=True)
    for n in s['agents'][agent]:
        if n not in cat:
            continue
        src = cat[n]['path']
        with zipfile.ZipFile(f'{out}/{n}.zip', 'w', zipfile.ZIP_DEFLATED) as z:
            for root, dirs, files in os.walk(src):
                dirs[:] = [x for x in dirs if x not in ('.git', 'node_modules')]
                for f in files:
                    if f != '.DS_Store':
                        fp = os.path.join(root, f)
                        z.write(fp, os.path.join(n, os.path.relpath(fp, src)))
    return out


# ---------------------------------------------------------------- updates
def load_lock():
    try:
        return _load_json(LOCK).get('skills', {})
    except (OSError, ValueError, AttributeError):
        return {}


def normalize_repo_url(url):
    """Turn git remotes / *.git into a browseable https URL."""
    if not url:
        return ''
    u = url.strip()
    if u.startswith('git@'):
        # git@github.com:owner/repo.git
        host, _, path = u.partition(':')
        host = host.split('@', 1)[-1]
        path = path.removesuffix('.git').lstrip('/')
        return f'https://{host}/{path}' if host and path else ''
    if u.startswith('ssh://git@'):
        rest = u[len('ssh://git@'):].removesuffix('.git')
        return f'https://{rest}' if rest else ''
    if u.startswith(('http://', 'https://')):
        return u.removesuffix('.git')
    return u


def _git_origin(path):
    if not path or not os.path.isdir(path):
        return ''
    try:
        r = subprocess.run(
            ['git', '-C', path, 'remote', 'get-url', 'origin'],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=3,
        )
        if r.returncode == 0:
            return normalize_repo_url(r.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ''


def resolve_repo_url(name, meta, lock_entry=None, pack_remote_cache=None):
    """Prefer skill-lock sourceUrl, then owner/repo, then pack git origin."""
    e = lock_entry or {}
    url = normalize_repo_url(e.get('sourceUrl') or '')
    if url:
        return url
    src = (e.get('source') or '').strip()
    st = e.get('sourceType') or 'github'
    if src and '/' in src and st == 'github':
        return f'https://github.com/{src}'
    pack = meta.get('pack')
    origin = meta.get('origin')
    if pack and origin:
        cache = pack_remote_cache if pack_remote_cache is not None else {}
        key = f'{origin}/{pack}'
        if key not in cache:
            cache[key] = _git_origin(f'{STORE}/{key}')
        return cache[key] or ''
    # standalone skill directory may itself be a clone
    return _git_origin(meta.get('path') or '')


def _github_token():
    for key in ('GITHUB_TOKEN', 'GH_TOKEN'):
        if os.environ.get(key):
            return os.environ[key]
    try:
        r = subprocess.run(['gh', 'auth', 'token'], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def _github_get(url):
    headers = {
        'Accept': 'application/vnd.github+json',
        'User-Agent': 'skillctl',
        'X-GitHub-Api-Version': '2022-11-28',
    }
    token = _github_token()
    if token:
        headers['Authorization'] = f'Bearer {token}'
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=45) as resp:
        return json.load(resp)


def _fetch_repo_tree(owner_repo, ref=None):
    """Return GitHub recursive tree payload, or None on failure."""
    branches = [ref] if ref else ['HEAD', 'main', 'master']
    last_err = None
    for branch in branches:
        if not branch:
            continue
        url = f'https://api.github.com/repos/{owner_repo}/git/trees/{branch}?recursive=1'
        try:
            data = _github_get(url)
            if data.get('tree'):
                return data
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (404, 422):
                continue
            if e.code == 403:
                break
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            last_err = e
            break
    return None


def _folder_hash_from_tree(tree, skill_path):
    folder = skill_path.replace('\\', '/')
    if folder.lower().endswith('/skill.md'):
        folder = folder[:-9]
    elif folder.lower().endswith('skill.md'):
        folder = folder[:-8]
    folder = folder.rstrip('/')
    if not folder:
        return tree.get('sha')
    for e in tree.get('tree', []):
        if e.get('type') == 'tree' and e.get('path') == folder:
            return e.get('sha')
    return None


def _git(cwd, *args, timeout=60):
    # the daily check runs by itself: never wait for a password in the terminal
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C'}
    return subprocess.run(['git', '-C', cwd, *args], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout, env=env)


def _vendor_git_packs():
    """{pack_dir: [skill_name, ...]} for vendor packs that are git checkouts."""
    out = {}
    if not os.path.isdir(VENDOR):
        return out
    for name in sorted(os.listdir(VENDOR)):
        p = f'{VENDOR}/{name}'
        if not os.path.isdir(p) or not os.path.isdir(f'{p}/.git'):
            continue
        skills = []
        for root, dirs, files in os.walk(p):
            dirs[:] = [d for d in dirs if not d.startswith('.') and d != 'node_modules']
            if 'SKILL.md' in files:
                skills.append(os.path.basename(root))
                dirs[:] = []
        if skills:
            out[p] = sorted(set(skills))
    return out


def _git_upstream_rev(pack_dir):
    for cand in ('@{u}', 'origin/HEAD', 'origin/main', 'origin/master'):
        r = _git(pack_dir, 'rev-parse', cand)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    return None


def _git_remote_skill_names(pack_dir):
    """Skill folder basenames that still exist at the upstream revision."""
    rev = _git_upstream_rev(pack_dir)
    if not rev:
        return None
    r = _git(pack_dir, 'ls-tree', '-r', '--name-only', rev)
    if r.returncode != 0:
        return None
    names = set()
    for line in r.stdout.splitlines():
        path = line.replace('\\', '/').strip()
        if path.endswith('/SKILL.md'):
            names.add(path.rsplit('/', 2)[-2])
        elif path == 'SKILL.md':
            names.add(os.path.basename(pack_dir))
    return names


def _git_error(err):
    """git's message in words the user can act on."""
    if re.search(r'could not read Username|Authentication failed|terminal prompts disabled|Permission denied|error: 40[13]', err):
        return '没有权限访问这个仓库。请先在终端运行 gh auth login 登录 GitHub，或配置好 SSH key，然后重试'
    if re.search(r'not found|does not exist|does not appear to be a git', err, re.I):
        return '找不到这个仓库，或者当前登录的账号没有权限'
    if re.search(r'resolve host|Failed to connect|timed out|Connection (refused|reset)|unable to access', err):
        return '连不上仓库，请检查网络后重试'
    return 'git 出错：' + (err.splitlines() or ['未知错误'])[-1][:200]


def _check_git_pack(pack_dir):
    """Return (status, detail) for a git vendor pack: outdated|current|error."""
    if not shutil.which('git'):
        return 'error', '需要先安装 git，才能检查和更新整个仓库'
    try:
        fetch = _git(pack_dir, 'fetch', '--quiet', '--prune', timeout=90)
        if fetch.returncode != 0:
            return 'error', _git_error((fetch.stderr or fetch.stdout).strip())
        head = _git(pack_dir, 'rev-parse', 'HEAD')
        if head.returncode != 0:
            return 'error', '无法读取 HEAD'
        local = head.stdout.strip()
        upstream = _git_upstream_rev(pack_dir)
        if not upstream:
            return 'error', '没有上游分支'
        if local == upstream:
            return 'current', local[:12]
        behind = _git(pack_dir, 'rev-list', '--count', f'{local}..{upstream}')
        n = behind.stdout.strip() if behind.returncode == 0 else '?'
        return 'outdated', f'{local[:12]} → {upstream[:12]}（落后 {n}）'
    except subprocess.TimeoutExpired:
        return 'error', '连接仓库超时，请检查网络后重试'
    except OSError as e:
        return 'error', str(e)


def _update_counts(items):
    return {k: sum(1 for x in items if x['status'] == k)
            for k in ('outdated', 'removed', 'current', 'skip', 'error')}


def outdated(names=None):
    """Detect updates. Returns {checked_at, items:[{name,status,via,source,detail,pack}] }."""
    want = set(names) if names else None
    cat = catalog()
    locks = load_lock()
    items = {}

    def put(name, status, via, source='', detail='', pack=None):
        if want is not None and name not in want:
            return
        if name not in cat:
            return
        items[name] = {
            'name': name, 'status': status, 'via': via,
            'source': source or cat[name].get('source', ''),
            'detail': detail, 'pack': pack or cat[name].get('pack'),
            'origin': cat[name]['origin'],
        }

    # mine/ forks are never auto-updated
    for n, v in cat.items():
        if want is not None and n not in want:
            continue
        if v['origin'] == 'mine':
            put(n, 'skip', 'mine', detail='已在 mine/，跳过自动更新')

    # lock-tracked GitHub skills (vendor only)
    by_source = defaultdict(list)
    for n, entry in locks.items():
        if n not in cat or cat[n]['origin'] != 'vendor':
            continue
        if want is not None and n not in want:
            continue
        if not entry.get('skillFolderHash') or not entry.get('skillPath'):
            put(n, 'skip', 'lock', entry.get('source', ''), 'lock 缺少 hash/path，无法检测')
            continue
        st = entry.get('sourceType') or 'github'
        if st != 'github':
            put(n, 'skip', 'lock', entry.get('source', ''), f'不支持的源类型: {st}')
            continue
        source = entry.get('source') or ''
        if '/' not in source:
            put(n, 'skip', 'lock', source, '无效的 GitHub source')
            continue
        by_source[(source, entry.get('ref') or '')].append((n, entry))

    for (source, ref), group in sorted(by_source.items()):
        tree = _fetch_repo_tree(source, ref or None)
        if not tree:
            for n, entry in group:
                put(n, 'error', 'lock', source, '无法拉取远程 tree（网络或 API 限流）')
            continue
        for n, entry in group:
            latest = _folder_hash_from_tree(tree, entry['skillPath'])
            if not latest:
                put(n, 'removed', 'lock', source, '上游已下架（远程路径不存在）')
                continue
            cur = entry['skillFolderHash']
            if latest.lower() != cur.lower():
                put(n, 'outdated', 'lock', source, f'{cur[:12]} → {latest[:12]}')
            else:
                put(n, 'current', 'lock', source, cur[:12])

    # vendor git packs (e.g. anthropic-skills)
    covered = set(items)
    for pack_dir, skill_names in _vendor_git_packs().items():
        pack_name = os.path.basename(pack_dir)
        targets = [n for n in skill_names if n in cat and cat[n]['origin'] == 'vendor'
                   and (want is None or n in want)]
        # skip if every target already has a lock-based result
        targets = [n for n in targets if n not in covered or items[n]['status'] == 'skip']
        if not targets and want is not None:
            continue
        if not any(n in cat and cat[n]['origin'] == 'vendor' and (want is None or n in want)
                   for n in skill_names):
            continue
        status, detail = _check_git_pack(pack_dir)
        remote_names = _git_remote_skill_names(pack_dir) if status != 'error' else None
        for n in skill_names:
            if n not in cat or cat[n]['origin'] != 'vendor':
                continue
            if want is not None and n not in want:
                continue
            if n in items and items[n]['via'] == 'lock' and items[n]['status'] in (
                    'outdated', 'current', 'error', 'removed'):
                continue
            if remote_names is not None and n not in remote_names:
                put(n, 'removed', 'git', pack_name, '上游仓库已删除该 skill', pack=pack_name)
                continue
            put(n, status, 'git', pack_name, detail, pack=pack_name)

    # remaining vendor skills with no tracker
    for n, v in cat.items():
        if want is not None and n not in want:
            continue
        if v['origin'] != 'vendor' or n in items:
            continue
        put(n, 'skip', 'none', v.get('source', ''), '无远程追踪（不在 lock，也不是 git 仓库）')

    order = {'removed': 0, 'outdated': 1, 'error': 2, 'skip': 3, 'current': 4}
    ranked = sorted(items.values(), key=lambda x: (order.get(x['status'], 9), x['source'], x['name']))
    return {
        'checked_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'counts': _update_counts(ranked),
        'items': ranked,
    }


def update_skills(names=None, check_first=True, rev=None):
    """Update outdated skills, delete upstream-removed ones, then sync.

    `rev`: the upstream commit the user reviewed. Anything newer is refused, not silently applied.
    """
    log = []
    report = outdated(names) if check_first else None
    if check_first:
        targets = [x for x in report['items'] if x['status'] == 'outdated']
        to_remove = [x for x in report['items'] if x['status'] == 'removed']
        if names:
            named = set(names)
            targets = [x for x in targets if x['name'] in named]
            to_remove = [x for x in to_remove if x['name'] in named]
            actionable = {x['name'] for x in targets} | {x['name'] for x in to_remove}
            for n in sorted(named - actionable):
                info = next((x for x in report['items'] if x['name'] == n), None)
                if info and info['status'] == 'current':
                    log.append(f'已是最新: {n}')
                elif info and info['status'] == 'skip':
                    log.append(f'跳过 {n}: {info["detail"]}')
                elif info:
                    log.append(f'无法更新 {n}: {info["detail"]}')
                else:
                    log.append(f'找不到: {n}')
        if not targets and not to_remove:
            failed = sorted({f'{x["pack"] or x["name"]}：{x["detail"]}' for x in report['items'] if x['status'] == 'error'})
            return {'log': log or [f'检查失败 {x}' for x in failed] or ['没有可更新或需清理的 skill'], 'report': report,
                    'updated': [], 'removed': []}
    else:
        if not names:
            return {'log': ['请指定要更新的 skill 名称'], 'report': None,
                    'updated': [], 'removed': []}
        targets = [{'name': n, 'via': 'lock'} for n in names]
        to_remove = []

    return _perform_updates(log, report, targets, to_remove, rev)


@locked   # the slow remote check above stays outside; a half-pulled pack must not be synced
def _perform_updates(log, report, targets, to_remove, rev=None):
    before, removed_done, came_from = catalog(), [], {}
    settled = load_state()
    save_state(settled)   # settle the switches before `npx skills` puts folders into ~/.agents/skills
    switches = {a: list(on) for a, on in settled['agents'].items()}
    # Upstream-removed: delete local copies + agent links (+ lock entries)
    lock_removed = sorted({x['name'] for x in to_remove if x.get('via') == 'lock'})
    git_removed = [x for x in to_remove if x.get('via') == 'git']
    if lock_removed:
        log.append(f'上游已下架，删除本地 {len(lock_removed)} 个…')
        log.extend(remove_skills(lock_removed))
        removed_done.extend(lock_removed)

    lock_names = sorted({t['name'] for t in targets if t.get('via') == 'lock'})
    git_packs = {}
    for t in targets:
        if t.get('via') == 'git':
            pack = t.get('pack') or t.get('source')
            if pack:
                git_packs.setdefault(f'{VENDOR}/{pack}', []).append(t['name'])
    # git-removed skills are cleaned by pulling the pack
    for t in git_removed:
        pack = t.get('pack') or t.get('source')
        if pack:
            git_packs.setdefault(f'{VENDOR}/{pack}', []).append(t['name'])

    updated = []

    if IS_WIN:   # .cmd arguments go through cmd.exe, so let nothing but plain names in
        odd = [n for n in lock_names if not re.fullmatch(r'[\w.-]+', n)]
        if odd:
            log.append(f'✗ 名称含特殊字符，请手动更新: {", ".join(odd)}')
            lock_names = [n for n in lock_names if n not in odd]
    if lock_names:
        tracked = load_lock()
        for n in lock_names:
            if n in before:
                _rmtree(f'{PREVIOUS}/{n}.new')
                shutil.copytree(before[n]['path'], f'{PREVIOUS}/{n}.new', symlinks=True)
        log.append(f'通过 npx skills update 更新 {len(lock_names)} 个…')
        # npx is a .cmd file on Windows: it needs the full name
        cmd = [shutil.which('npx') or 'npx', '--yes', 'skills', 'update', *lock_names, '-g', '-y']
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=600, cwd=H)
            out = ((r.stdout or '') + (r.stderr or '')).strip()
            out = re.sub(r'\x1b\[[0-9;?]*[a-zA-Z]', '', out)
            out = re.sub(r'[\r\|◐◓◑◒◇]+', '', out)
            if r.returncode == 0:
                updated.extend(lock_names)
                log.append(f'✓ skills update 完成（{len(lock_names)}）')
            else:
                log.append(f'✗ skills update 失败 (exit {r.returncode})')
            if out:
                lines = [ln.strip() for ln in out.splitlines() if ln.strip()][-12:]
                log.extend(lines)
        except subprocess.TimeoutExpired:
            log.append('✗ skills update 超时')
        except OSError as e:
            log.append(f'✗ 无法运行 npx skills: {e}')

    for pack_dir, skill_names in sorted(git_packs.items()):
        pack = os.path.basename(pack_dir)
        if not os.path.isdir(f'{pack_dir}/.git'):
            log.append(f'✗ {pack}: 不是 git 仓库')
            continue
        upstream = _git_upstream_rev(pack_dir)   # fetched by the check just before
        if rev and upstream != rev:
            raise ValueError('上游刚刚又有了新的提交，请重新查看改动')
        log.append(f'更新 {pack}…')
        old, gone = _git(pack_dir, 'rev-parse', 'HEAD').stdout.strip(), _pack_edits(pack_dir)['gone']
        try:
            r = _git(pack_dir, 'merge', '--ff-only', upstream or '@{u}', timeout=120)
            if r.returncode == 0:
                for d in gone:   # git brings a skill back that you deleted, if its author changed it
                    _rmtree(f'{pack_dir}/{d}')
                updated.extend(skill_names)
                new = _git(pack_dir, 'rev-parse', 'HEAD').stdout.strip()
                if old and old != new:
                    _git(pack_dir, 'update-ref', KEEP_REF, old)   # so that git never cleans it up
                    came_from[f'pack:{pack}'] = {'from': old, 'to': new, 'names': sorted(set(skill_names))}
                detail = (r.stdout or r.stderr or 'ok').strip().splitlines()
                log.append(f'✓ {pack}: ' + (detail[-1] if detail else '已更新'))
            else:
                log.append(f'✗ {pack}: {(r.stderr or r.stdout or "pull failed").strip()[:200]}')
        except subprocess.TimeoutExpired:
            log.append(f'✗ {pack}: 更新超时')

    # After git pull, anything still present but marked removed → trash
    still_gone = [x['name'] for x in git_removed if x['name'] in catalog()]
    if still_gone:
        log.append(f'git pull 后仍残留的已下架 skill，移入回收站: {", ".join(still_gone)}')
        log.extend(remove_skills(still_gone))
        removed_done.extend(still_gone)
    else:
        for x in git_removed:
            if x['name'] not in catalog():
                removed_done.append(x['name'])

    gone = set(before) - set(catalog())   # e.g. renamed or removed upstream
    sync_log = sync(_forget(load_state(), gone))
    for n in lock_names:   # only now has sync() moved the new folders into vendor/
        copy = f'{PREVIOUS}/{n}.new'
        if not os.path.isdir(copy):
            continue
        now = catalog().get(n)
        if now and _skill_dir_snapshot(copy)[0] != _skill_dir_snapshot(now['path'])[0]:
            _rmtree(f'{PREVIOUS}/{n}')
            _move(copy, f'{PREVIOUS}/{n}')
            came_from[f'one:{n}'] = {'names': [n], 'lock': tracked.get(n)}
        else:
            _rmtree(copy)
    if came_from:
        s = load_state()
        for unit, was in came_from.items():
            lost = {n for n in gone if unit == f'pack:{before[n]["pack"]}'}
            s.setdefault('previous', {})[unit] = {
                **was, 'at': time.strftime('%Y-%m-%d %H:%M'),
                'agents': {a: sorted(lost & set(on)) for a, on in switches.items() if lost & set(on)}}
        save_state(s)
    if sync_log:
        log.append('--- sync ---')
        log.extend(sync_log)
    else:
        log.append('sync: 已是最新')

    return {
        'log': log,
        'report': report,
        'updated': sorted(set(updated) - set(removed_done)),
        'removed': sorted(set(removed_done)),
    }


# ---------------------------------------------------------------- back to the version before an update
# One step back per update. A git pack remembers its old commit; a single skill keeps a copy of its old folder.
PREVIOUS = f'{HUB}/previous'
KEEP_REF = 'refs/skillctl/previous'


def rollbacks(cat=None):
    """What can still go back: [{id, title, names, at, git}], newest first."""
    cat, out = cat or catalog(), []
    for unit, e in (load_state().get('previous') or {}).items():
        kind, name = unit.split(':', 1)
        if kind == 'pack':
            d = f'{VENDOR}/{name}'
            ok = os.path.isdir(f'{d}/.git') and _git(d, 'rev-parse', 'HEAD').stdout.strip() == e['to']
        else:   # not once it was deleted, or forked into mine/
            ok = cat.get(name, {}).get('origin') == 'vendor' and os.path.isdir(f'{PREVIOUS}/{name}')
        if ok:
            out.append({'id': unit, 'title': name, 'names': e['names'], 'at': e['at'], 'git': kind == 'pack'})
    return sorted(out, key=lambda x: x['at'], reverse=True)


@locked
def roll_back(unit):
    """Undo the last update of one pack or one skill, switches included. Your own edits are never overwritten."""
    if unit not in {x['id'] for x in rollbacks()}:
        raise ValueError('没有可以换回的旧版，可能之后又更新或改动过')
    s, cat, name = load_state(), catalog(), unit.split(':', 1)[1]
    e = s['previous'].pop(unit)
    if unit.startswith('pack:'):
        d = f'{VENDOR}/{name}'
        if _git(d, 'reset', '--keep', e['from']).returncode != 0:
            raise ValueError(f'{name} 里有你改过的文件，换回旧版会盖掉它们。想保留的请先 Fork 到 mine/，再把改动撤销')
        _git(d, 'update-ref', '-d', KEEP_REF)
        for a, was_on in e['agents'].items():
            s['agents'][a] = s['agents'].get(a, []) + was_on
        there = _git_remote_skill_names(d) or set()
        rows = [(n, 'outdated' if n in there else 'removed', 'git') for n in _vendor_git_packs().get(d, [])]
        detail = f'{e["from"][:12]} → {e["to"][:12]}'
    else:
        dst, now = cat[name]['path'], load_lock().get(name)
        _trash_note(trash(dst), {}, {name: now} if now else {})
        _move(f'{PREVIOUS}/{name}', dst)
        rows, detail = [(name, 'outdated', 'lock')], ''
        if e.get('lock'):
            _merge_lock({name: e['lock']})
            detail = f'{(e["lock"].get("skillFolderHash") or "")[:12]} → {((now or {}).get("skillFolderHash") or "")[:12]}'
    log = [f'{name} 已换回更新前的版本'] + sync(s)
    cat = catalog()
    items = [{'name': n, 'status': st, 'via': via, 'detail': '上游仓库已删除该 skill' if st == 'removed' else detail,
              'source': cat[n]['source'], 'pack': cat[n]['pack'], 'origin': 'vendor'}
             for n, st, via in rows if cat.get(n, {}).get('origin') == 'vendor']
    save_update_report({'checked_at': time.strftime('%Y-%m-%d %H:%M:%S'), 'items': items,
                        'counts': _update_counts(items)}, [n for n, _, _ in rows])
    return log


# ---------------------------------------------------------------- what an update would change
SCRIPT_EXT = {'.sh', '.bash', '.zsh', '.py', '.js', '.mjs', '.cjs', '.ts', '.rb', '.pl', '.ps1', '.bat', '.cmd', '.php'}
DIFF_MAX_FILES, DIFF_MAX_LINES, DIFF_MAX_BYTES = 200, 400, 300_000


def _file_change(path, old, new):
    """One changed file as [[' '|'+'|'-'|'@', text], ...]; old/new are bytes or None."""
    item = {'path': path, 'status': 'added' if old is None else 'removed' if new is None else 'modified',
            'script': os.path.splitext(path)[1].lower() in SCRIPT_EXT or (new or b'').startswith(b'#!'),
            'add': 0, 'del': 0, 'lines': []}
    old, new = old or b'', new or b''
    if b'\0' in old or b'\0' in new:
        return {**item, 'note': '二进制文件'}
    if len(old) + len(new) > DIFF_MAX_BYTES:
        return {**item, 'note': '文件太大，不逐行显示'}
    a, b = (x.decode('utf-8', 'replace').splitlines() for x in (old, new))
    for line in list(difflib.unified_diff(a, b, lineterm='', n=2))[2:]:
        tag, text = line[:1] or ' ', line[1:]
        item['add'] += tag == '+'
        item['del'] += tag == '-'
        if tag != '@':
            item['lines'].append([tag, text])
        elif not re.match(r'@@ -[01][, ]', line):   # a gap, unless the file starts here
            item['lines'].append(['@', ''])
    if not item['lines']:
        item['note'] = '只有换行符不同' if old != new else '空文件'
    if len(item['lines']) > DIFF_MAX_LINES:
        item['note'] = f'改动较多，只显示前 {DIFF_MAX_LINES} 行'
        del item['lines'][DIFF_MAX_LINES:]
    return item


def preview_update(name):
    """What updating `name` would change. A git pack updates as a whole, so all of it is shown."""
    cat = catalog()
    if name not in cat or cat[name]['origin'] != 'vendor':
        raise ValueError(f'找不到可更新的 skill: {name}')
    entry = load_lock().get(name) or {}
    pack_dir = next((d for d, names in _vendor_git_packs().items() if name in names), None)
    if pack_dir and not (entry.get('skillFolderHash') and entry.get('skillPath')):
        return _preview_pack(pack_dir, name)
    if '/' not in (entry.get('source') or '') or not entry.get('skillPath'):
        raise ValueError(f'{name} 没有上游记录，无法对比')
    parsed = parse_github_url(f'https://github.com/{entry["source"]}')
    parsed['ref'] = entry.get('ref') or None
    tmp = tempfile.mkdtemp(prefix='skillctl-diff-')
    try:
        repo = _fetch_github_to_dir(parsed, tmp)[0]
        there = os.path.join(repo, *_validate_rel_parts(os.path.dirname(entry['skillPath'])))
        old, new = _skill_dir_snapshot(cat[name]['path'])[0], _skill_dir_snapshot(there)[0]
        if not new:
            raise ValueError(f'上游已经没有 {name} 了')
        pick = lambda items, k: items[k][1] if k in items and items[k][0] == 'file' else None
        changed = sorted(k for k in set(old or {}) | set(new)
                         if pick(old or {}, k) != pick(new, k))
        files = [{**_file_change(_fwd(k), pick(old or {}, k), pick(new, k)), 'skill': name} for k in changed[:DIFF_MAX_FILES]]
    finally:
        _cleanup_dir(tmp)
    return {'name': name, 'title': name, 'names': [name], 'source': entry['source'], 'rev': None, 'commits': [],
            'dirty': [], 'files': files, 'more': max(0, len(changed) - len(files))}


def _preview_pack(pack_dir, name):
    status, detail = _check_git_pack(pack_dir)
    if status == 'error':
        raise ValueError(f'无法读取上游：{detail}')
    rev = _git_upstream_rev(pack_dir)

    def blob(at, path):
        r = subprocess.run(['git', '-C', pack_dir, 'cat-file', 'blob', f'{at}:{path}'], capture_output=True, timeout=30)
        return r.stdout if r.returncode == 0 else None

    out = _git(pack_dir, 'diff', '--no-ext-diff', '--no-renames', '--name-only', '-z', 'HEAD', rev).stdout
    paths = [p for p in out.split('\0') if p]
    names = _vendor_git_packs().get(pack_dir, [])
    owner = lambda p: next((x for x in reversed(p.split('/')[:-1]) if x in names), None)
    paths.sort(key=lambda p: (owner(p) != name, owner(p) is None, owner(p) or '', p))
    log = _git(pack_dir, 'log', '--no-merges', '-n', '20', '--format=%cs%x09%s', f'HEAD..{rev}').stdout
    dirty = _git(pack_dir, 'status', '--porcelain', '--untracked-files=no').stdout
    return {
        'name': name, 'title': os.path.basename(pack_dir), 'names': names, 'source': os.path.basename(pack_dir), 'rev': rev,
        'commits': [dict(zip(('date', 'text'), x.split('\t', 1))) for x in log.splitlines()],
        'dirty': [x[3:] for x in dirty.splitlines()],
        'files': [{**_file_change(p, blob('HEAD', p), blob(rev, p)), 'skill': owner(p)} for p in paths[:DIFF_MAX_FILES]],
        'more': max(0, len(paths) - DIFF_MAX_FILES),
    }


# ---------------------------------------------------------------- backup / sync between computers
# The user's private repo holds mine/, vendor/ folders without their own git, the list of git packs,
# and which AI uses what. A "unit" is one folder directly below mine/ or vendor/. Units are merged
# three-way against the last sync; if both computers changed one, the user picks a side.
BACKUP = f'{HUB}/backup'             # clone of the private repo
BACKUP_CFG = f'{HUB}/backup.json'    # {url, branch, at, units, cells, notes}: the state at the last sync; {allowed, skip}: files with keys
BACKUP_META = 'skillctl.json'
BACKUP_SKIP = {'.git', 'node_modules', '__pycache__', '.venv', '.DS_Store', 'Thumbs.db', '__MACOSX'}
BACKUP_MAX_FILE = 50 * 1024 * 1024
BACKUP_README = """# skillctl 同步

由 [skillctl](https://github.com/greek-zzf/skillctl) 自动维护，让几台电脑的 skill 保持一样。

请保持这个仓库为私有，也不要在这里直接修改。恢复方法：在新电脑上装好 skillctl，打开「同步」页，填入这个仓库的地址。
"""
SECRET_FILE = re.compile(r'(\.env(\.(?!example$|sample$|template$).+)?|.*\.(pem|key|p12|pfx)|id_(rsa|dsa|ecdsa|ed25519)|\.netrc|\.npmrc|credentials\.json)', re.I)
SECRET_KINDS = [(kind, re.compile(rx)) for kind, rx in (
    ('GitHub 密钥', rb'gh[pousr]_[A-Za-z0-9]{36}|github_pat_\w{50}'),
    ('OpenAI、Anthropic 一类的密钥', rb'\bsk-(?=[\w-]*\d)[\w-]{32,}'),
    ('AWS 密钥', rb'\bAKIA[0-9A-Z]{16}\b'),
    ('Slack 密钥', rb'\bxox[abeprs]-[\w-]{20,}'),
    ('Google 密钥', rb'\bAIza[\w-]{35}'),
    ('Stripe 密钥', rb'\b[rs]k_live_[A-Za-z0-9]{20,}'),
    ('GitLab 密钥', rb'\bglpat-[\w-]{20,}'),
    ('Hugging Face 密钥', rb'\bhf_[A-Za-z0-9]{30,}'),
    ('npm 密钥', rb'\bnpm_[A-Za-z0-9]{36}'),
    ('私钥', rb'-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]{0,300}?[A-Za-z0-9+/]{40}'))]
# what documentation writes in the place of a real key
SECRET_SAMPLE = re.compile(rb'x{4}|0{6}|123456|your|example|sample|placeholder|replace', re.I)
GIT_URL = re.compile(r'(https?://[\w.-]+(:\d+)?/[^\s@]+|ssh://\w[^\s]*|\w[\w.-]*@[\w.-]+:[^\s-][^\s]*)')
_BACKUP_LOCK = threading.RLock()


def backup_url(raw):
    u = (raw or '').strip().rstrip('/')
    if re.fullmatch(r'[\w.-]+/[\w.-]+', u):
        u = f'https://github.com/{u}'
    elif u.lower().startswith('github.com/'):
        u = f'https://{u}'
    m = re.match(r'https?://github\.com/([\w.-]+)/([\w.-]+)', u, re.I)
    if m:
        u = f'https://github.com/{m.group(1)}/{re.sub(r"[.]git$", "", m.group(2))}.git'
    if re.match(r'https?://[^/]*@', u):
        raise ValueError('地址里不要带用户名或密码')
    if not GIT_URL.fullmatch(u):
        raise ValueError('请填写 git 仓库地址，比如 https://github.com/你的用户名/my-skills')
    return u


def _backup_git(*args, cwd=None, timeout=120, exact=True):
    if not shutil.which('git'):
        raise ValueError('需要先安装 git')
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C'}
    env.setdefault('GIT_SSH_COMMAND', 'ssh -o BatchMode=yes')
    opts = {'core.hooksPath': os.devnull, 'core.longpaths': 'true'}
    if exact:   # for our own clone: keep bytes as they are, and never depend on the user's git identity
        opts.update({'core.autocrlf': 'false', 'core.symlinks': 'false', 'commit.gpgSign': 'false',
                     'user.name': 'skillctl', 'user.email': 'skillctl@localhost'})
    cmd = ['git', '-C', cwd or BACKUP, *(x for k, v in opts.items() for x in ('-c', f'{k}={v}')), *args]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise ValueError('连接仓库超时，请检查网络后重试')
    if r.returncode == 0:
        return r.stdout
    err = (r.stderr or r.stdout).strip()
    if re.search(r'non-fast-forward|fetch first|\[rejected\]|cannot lock ref', err):
        raise ValueError('另一台电脑刚刚也同步了，请再点一次')
    raise ValueError(_git_error(err))


def _repo_visibility(url):
    """'public' if a stranger without any login can read it, else 'private' or 'unknown'."""
    m = re.fullmatch(r'(?:ssh://)?[\w.-]+@([\w.-]+)[:/](.+)', url)
    web = f'https://{m.group(1)}/{m.group(2)}' if m else url
    if not web.startswith('http') or not shutil.which('git'):
        return 'unknown'
    empty = tempfile.mkdtemp(prefix='skillctl-anon-')
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, HOME=empty,
               GIT_ASKPASS='', SSH_ASKPASS='', LC_ALL='C')
    try:
        r = subprocess.run(['git', '-C', empty, '-c', 'credential.helper=', 'ls-remote', web],
                           capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return 'unknown'
    finally:
        _rmtree(empty)
    if r.returncode == 0:
        return 'public'
    return 'private' if re.search(r'could not read Username|Authentication failed|not found|error: 40[134]', r.stderr) else 'unknown'


_SCANNED = {}   # digest of a file's content -> what was found in it


def _secrets(data, allowed=(), digest=None):
    """What looks like a key in a file: [{kind, line, shown, id}]. The key itself never leaves this function."""
    digest = digest or hashlib.sha256(data).digest()
    if digest not in _SCANNED:
        _SCANNED[digest] = _scan_secrets(data)
    return [x for x in _SCANNED[digest] if x['id'] not in allowed]


def _scan_secrets(data):
    found = []
    for kind, rx in SECRET_KINDS:
        for m in rx.finditer(data):
            text = m.group()
            if kind != '私钥' and (SECRET_SAMPLE.search(text) or len(set(text)) < 10):
                continue
            found.append({'kind': kind, 'line': data.count(b'\n', 0, m.start()) + 1, 'id': hashlib.sha256(text).hexdigest()[:16],
                          'shown': '' if kind == '私钥' else text[:7].decode('ascii', 'replace') + '…'})
    return sorted(found, key=lambda x: x['line'])


# A unit is what is compared and moved as a whole: a skill ('mine/x', or 'vendor/set/x' inside a set), what else lies in
# a set ('vendor/set/.'), or a repository of somebody else ('vendor/pack'), of which only address and version are kept.
def _skill_dirs(root):
    """The skills in a folder, as the catalog finds them: [''] if it is one itself, else paths below it."""
    if os.path.isfile(f'{root}/SKILL.md'):
        return ['']
    out = []
    for cur, dirs, names in os.walk(root):
        if cur != root and 'SKILL.md' in names:
            out.append(_fwd(os.path.relpath(cur, root)))
            dirs[:] = []
            continue
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d not in BACKUP_SKIP)
        if cur.count(os.sep) - root.count(os.sep) > 3:
            dirs[:] = []
    return out


def _unit_at(key, there=False):
    base, name = key.split('/', 1)
    return f'{f"{BACKUP}/{base}" if there else MINE if base == "mine" else VENDOR}/{name}'.removesuffix('/.')


def _in_unit(key, rel=''):
    return f'{key.removesuffix("/.")}/{rel}'


def _files_of(key, there=False, skip=()):
    root = _unit_at(key, there)
    return _unit_files(root, skip, _skill_dirs(root) if key.endswith('/.') else ())


def _unit_files(root, skip=(), without=()):
    """({relative path: full path}, [[path, why it is left out]]) for one unit.

    `skip`: files the user keeps on this computer. `without`: folders below that are units of their own."""
    files, skipped = {}, []
    for cur, dirs, names in os.walk(root):
        keep = []
        for d in sorted(dirs):
            if d in BACKUP_SKIP or (without and _fwd(os.path.relpath(os.path.join(cur, d), root)) in without):
                continue
            if _is_link(os.path.join(cur, d)):
                skipped.append([_fwd(os.path.relpath(os.path.join(cur, d), root)), '是快捷方式'])
            else:
                keep.append(d)
        dirs[:] = keep
        for n in sorted(names):
            p = os.path.join(cur, n)
            rel = _fwd(os.path.relpath(p, root))
            if n in BACKUP_SKIP:
                continue
            why = ('是快捷方式' if _is_link(p) else '可能是密钥文件' if SECRET_FILE.fullmatch(n)
                   else '你选了不上传' if rel in skip
                   else '超过 50 MB' if os.path.getsize(p) > BACKUP_MAX_FILE else None)
            if why:
                skipped.append([rel, why])
            else:
                files[rel] = p
    return files, skipped


def _read_bytes(p):
    with open(p, 'rb') as f:
        return f.read()


def _skip_in(cfg, key):
    return {p[len(_in_unit(key)):] for p in cfg.get('skip') or [] if p.startswith(_in_unit(key))}


SHA = re.compile(r'[0-9a-f]{40}')


def _pack_value(url, commit):
    return f'git:{url} {commit}' if commit and SHA.fullmatch(commit) else f'git:{url}'


def _pack_parts(value):
    """(address, commit or '') of a repository, else (None, '')."""
    url, _, commit = value[4:].partition(' ') if (value or '').startswith('git:') else (None, '', '')
    return url, commit


def _pack_url(root):
    url = _git(root, 'config', '--get', 'remote.origin.url').stdout.strip()
    url = re.sub(r'^(https?://)[^/@]*@', r'\1', url)
    return url if GIT_URL.fullmatch(url) else None


def _files_value(files, look=lambda *_: None):
    h = hashlib.sha256()
    for rel, p in sorted(files.items()):
        data = _read_bytes(p)
        digest = hashlib.sha256(data).digest()
        h.update(rel.encode() + b'\0' + digest)
        look(rel, data, digest)
    return f'sha:{h.hexdigest()}'


def _units(there=False, meta=None, cfg=None, allowed=()):
    """({unit: 'sha:…' | 'git:<url> <commit>'}, skipped, {unit: [files that seem to hold a key]}) here or in the backup."""
    units, skipped, risky = {}, [], {}
    for base in ('mine', 'vendor'):
        top = _unit_at(f'{base}/.', there)
        for n in sorted(os.listdir(top)) if os.path.isdir(top) else []:
            root, key = f'{top}/{n}', f'{base}/{n}'
            if n.startswith('.') or n in BACKUP_SKIP or not os.path.isdir(root):
                continue
            if _is_link(root):
                skipped.append([key, '是快捷方式'])
                continue
            if base == 'vendor' and not there and os.path.isdir(f'{root}/.git'):
                url = _pack_url(root)
                if url:
                    units[key] = _pack_value(url, _pack_commit(root))
                    continue
            inner = _skill_dirs(root)
            for unit in [key] if inner in ([], ['']) else [*(f'{key}/{rel}' for rel in inner), f'{key}/.']:
                files, left_out = _files_of(unit, there, _skip_in(cfg or {}, unit))
                skipped += [[_in_unit(unit, rel), why] for rel, why in left_out]
                def look(rel, data, digest):
                    found = _secrets(data, allowed, digest)
                    if found:
                        risky.setdefault(unit, []).append({'key': unit, 'path': _in_unit(unit, rel), 'found': found})
                if files:
                    units[unit] = _files_value(files, look)
    commits = (meta or {}).get('commits') or {}
    for n, url in ((meta or {}).get('packs') or {}).items():
        if _safe_entry_name(n) and not n.startswith('.') and isinstance(url, str) and GIT_URL.fullmatch(url):
            units[f'vendor/{n}'] = _pack_value(url, commits.get(n) if isinstance(commits.get(n), str) else '')
    return units, skipped, risky


def _own_commits(root):
    """How many commits of the user are only here. (Others can be too: an author may rewrite the history.)"""
    me = _git(root, 'var', 'GIT_COMMITTER_IDENT').stdout.rpartition('>')[0].rpartition('<')[2]
    return _git(root, 'log', '--format=%ce', 'HEAD', '--not', '--remotes').stdout.split('\n').count(me) if me else 0


def _pack_commit(root):
    """The version of somebody else's repository that is used here, as others can get it."""
    if _own_commits(root):
        return _git(root, 'merge-base', 'HEAD', _git_upstream_rev(root) or 'HEAD').stdout.strip()
    return _git(root, 'rev-parse', 'HEAD').stdout.strip()


def _pack_edits(root):
    """What was changed inside somebody else's repository, of which only address and version travel:
    {skills: {folder: [files]}, gone: [folders of deleted skills], other: [files], extra: [new files], commits: own ones}."""
    status = _git(root, '-c', 'core.fileMode=false', 'status', '--porcelain', '-z', '--no-renames', '--untracked-files=all').stdout
    lines = [x for x in status.split('\0') if x and not set(x[3:].split('/')) & BACKUP_SKIP]
    gone = [d for x in lines for d, _, f in [x[3:].rpartition('/')] if d and f == 'SKILL.md' and not os.path.isdir(f'{root}/{d}')]
    out, dirs = {'skills': {}, 'gone': sorted(gone), 'other': [], 'extra': [], 'commits': _own_commits(root)}, _skill_dirs(root)
    for x in lines:
        rel = x[3:]
        home = next((d for d in dirs if not d or rel.startswith(f'{d}/')), None)
        if home is not None:
            out['skills'].setdefault(home, []).append(rel)
        elif not any(rel.startswith(f'{d}/') for d in gone):
            out['extra' if x.startswith('??') else 'other'].append(rel)
    return out


def _has_commit(root, commit):
    return _git(root, 'cat-file', '-e', f'{commit}^{{commit}}').returncode == 0


def _commit_day(root, commit):
    return _git(root, 'show', '-s', '--format=%cs', commit).stdout.strip() if _has_commit(root, commit) else ''


def _newer_pack(root, mine, theirs):
    """Two versions of one repository: 'here' or 'there' has the later one, None if neither builds on the other."""
    if not (_has_commit(root, mine) and _has_commit(root, theirs)):
        return None
    after = lambda a, b: _git(root, 'merge-base', '--is-ancestor', b, a).returncode == 0
    return 'here' if after(mine, theirs) else 'there' if after(theirs, mine) else None


def _backup_cfg():
    cfg = _read_json_safe(BACKUP_CFG)
    return cfg if cfg.get('url') and os.path.isdir(f'{BACKUP}/.git') else None


def _plain_path(rel):
    return all(_safe_entry_name(p) and not p.startswith('.') for p in rel.split('/'))


def _dropped(packs):
    """{(pack, folder)}: skills that were deleted out of somebody else's repository."""
    return {(k.split('/', 1)[1], d) for k, e in packs.items() for d in e['gone'] if _plain_path(d)}


def _dropped_in(meta):
    return {(n, d) for n, x in (meta.get('dropped') or {}).items() if _safe_entry_name(n) and isinstance(x, list)
            for d in x if isinstance(d, str) and _plain_path(d)}


def _cells(state):
    return {(a, n) for a, names in state['agents'].items() for n in names}


def _backup_fetch(cfg):
    """Bring the clone to the newest remote commit. Anything uncommitted in it is only our own leftovers."""
    head = _backup_git('ls-remote', '--symref', 'origin', 'HEAD')
    m = re.search(r'^ref: refs/heads/(\S+)\s+HEAD', head, re.M)
    cfg['branch'] = m.group(1) if m else cfg.get('branch') or 'main'
    has_commits = bool(re.search(r'^[0-9a-f]{40}', head, re.M))
    if has_commits:
        _backup_git('fetch', '--prune', 'origin', f'+refs/heads/{cfg["branch"]}:refs/remotes/origin/{cfg["branch"]}')
    with state_lock():
        try:
            os.remove(f'{BACKUP}/.git/index.lock')   # left by a killed run; nobody else works in this clone
        except OSError:
            pass
        if has_commits:
            _backup_git('checkout', '-q', '-f', '-B', 'sync', f'refs/remotes/origin/{cfg["branch"]}', '--')
        else:
            _backup_git('symbolic-ref', 'HEAD', 'refs/heads/sync')
            _backup_git('update-ref', '-d', 'refs/heads/sync')
            _backup_git('read-tree', '--empty')
        _backup_git('clean', '-ffdxq')
    for n, commit in (_read_json_safe(f'{BACKUP}/{BACKUP_META}').get('commits') or {}).items():
        root = f'{VENDOR}/{n}'
        if _safe_entry_name(n) and os.path.isdir(f'{root}/.git') and SHA.fullmatch(str(commit)) and not _has_commit(root, commit):
            try:
                _git(root, 'fetch', '--quiet', timeout=90)
            except subprocess.TimeoutExpired:
                pass   # it is asked about, or tried again when it is taken


def _backup_rev():
    try:
        return _backup_git('rev-parse', '-q', '--verify', 'HEAD').strip()
    except ValueError:
        return ''


def _backup_plan(cfg):
    meta = _read_json_safe(f'{BACKUP}/{BACKUP_META}')
    allowed = {x for d in (cfg, meta) for x in d.get('allowed') or [] if isinstance(x, str)}
    here, skipped, risky = _units(cfg=cfg, allowed=allowed)
    there, _, leaked = _units(True, meta, allowed=allowed)
    base = cfg.get('units') or {}
    for key, v in there.items():   # an older skillctl on the other computer leaves the version out: then it says nothing about it
        if _pack_parts(v)[0] and not _pack_parts(v)[1] and _pack_parts(base.get(key))[0] == _pack_parts(v)[0]:
            there[key] = base[key]
    for key in set(base) - set(here) - set(there):   # up to now a set was compared as a whole: carry on from there
        for units, side in ((there, True), (here, False)):
            inner = {k: v for k, v in units.items() if k.startswith(f'{key}/')}
            if inner and _files_value(_files_of(key, side, _skip_in(cfg, key))[0]) == base[key]:
                base = {**base, **inner}
                break
    versions, packs = {}, {k: _pack_edits(_unit_at(k)) for k, v in here.items() if _pack_parts(v)[0]}
    up, down, conflicts = [], [], []
    for key in sorted(set(here) | set(there)):
        l, r, b = here.get(key), there.get(key), base.get(key)
        if l == r:
            continue
        (url, mine), (their_url, theirs) = _pack_parts(l), _pack_parts(r)
        if url and url == their_url:
            root = _unit_at(key)
            versions[key] = {'here': [mine[:7], _commit_day(root, mine)], 'there': [theirs[:7], theirs and _commit_day(root, theirs)]}
            if l != b and r != b:   # both were updated: the later version wins
                later = _newer_pack(root, mine, theirs) if theirs else 'here'
                b = {'here': r, 'there': l}.get(later, b)
        if l == b:
            down.append({'key': key, 'what': 'add' if l is None else 'delete' if r is None else 'change'})
        elif r == b:
            up.append({'key': key, 'what': 'add' if r is None else 'delete' if l is None else 'change'})
        else:
            who = ''
            if r is not None:
                try:
                    who = _backup_git('log', '-1', '--format=%s，%cd', '--date=format:%Y-%m-%d %H:%M', '--', key).strip()
                except ValueError:
                    pass
            conflicts.append({'key': key, 'here': 'deleted' if l is None else 'changed',
                              'there': 'deleted' if r is None else 'changed', 'who': who})
    for x in up + down + conflicts:
        if x['key'] in versions:
            x['version'] = versions[x['key']]
    # skills deleted out of somebody else's repository are deleted on the other computer too
    mine_gone, base_gone = _dropped(packs), _dropped_in(cfg)
    their_gone = _dropped_in(meta) if 'dropped' in meta else base_gone
    dropped = (their_gone | (mine_gone - base_gone)) - (base_gone - mine_gone)
    for old, rows in ((their_gone, up), (mine_gone, down)):
        for n, d in sorted(dropped ^ old):
            url, commit = _pack_parts(here.get(f'vendor/{n}'))
            if url and _git(_unit_at(f'vendor/{n}'), 'cat-file', '-e', f'{commit}:{d}/SKILL.md').returncode == 0:
                rows.append({'key': f'vendor/{n}/{d}', 'what': 'delete' if (n, d) in dropped else 'add', 'inPack': n})
    edited = [{'key': k, **e} for k, e in packs.items() if e['skills'] or e['other'] or e['commits']]
    # Nothing is sent that seems to hold a key. The whole skill waits: with one file missing it would be broken elsewhere.
    held = [{'key': x['key'], 'files': risky[x['key']]} for x in up if x['key'] in risky]
    up = [x for x in up if x['key'] not in risky]
    for c in conflicts:
        c['held'] = risky.get(c['key']) or []
    s, agents = load_state(), get_agents()
    mine_cells, base_cells = _cells(s), {tuple(c) for c in cfg.get('cells') or []}
    # the switches of a skill that is not there yet wait with it
    absent = set()
    for x in held:
        if x['key'] not in there and not x['key'].endswith('/.'):
            absent |= {n for n, v in catalog().items() if _is_under(v['path'], _unit_at(x['key']))}
    waiting = {c for c in mine_cells if c[1] in absent}
    mine_cells, base_cells = mine_cells - waiting, base_cells - waiting
    remote_cells = {(a, n) for a, names in (meta.get('agents') or {}).items() if isinstance(names, list)
                    for n in names if isinstance(n, str)}
    merged = (remote_cells | (mine_cells - base_cells)) - (base_cells - mine_cells)
    label = lambda c: [agents[c[0]][0] if c[0] in agents else c[0], c[1]]
    my_notes, base_notes, their_notes = _notes(s), _notes(cfg), _notes(meta)
    # an older skillctl on the other computer leaves them out, which does not mean that they were deleted
    notes = dict(their_notes if 'notes' in meta else base_notes)
    for n in set(my_notes) | set(base_notes):
        if my_notes.get(n) != base_notes.get(n):
            notes[n] = my_notes.get(n)
    notes = {n: t for n, t in notes.items() if t}
    differ = lambda x: sorted(n for n in set(notes) | set(x) if notes.get(n) != x.get(n))
    return {
        'rev': _backup_rev(), 'up': up, 'down': down, 'conflicts': conflicts,
        'switchUp': sorted([*label(c), c in merged] for c in merged ^ remote_cells),
        'switchDown': sorted([*label(c), c in merged] for c in merged ^ mine_cells if c[0] in agents),
        'skipped': skipped, 'edited': edited, 'held': held, 'leaked': [f for files in leaked.values() for f in files],
        'notesUp': differ(their_notes), 'notesDown': differ(my_notes),
        'here': here, 'there': there, 'cells': merged, 'dropped': dropped, 'waiting': waiting, 'meta': meta, 'notes': notes, 'allowed': allowed,
    }


def _public_plan(cfg, plan):
    keep = ('rev', 'up', 'down', 'conflicts', 'switchUp', 'switchDown', 'notesUp', 'notesDown', 'skipped', 'edited', 'held', 'leaked')
    return {'connected': True, 'url': cfg['url'], 'at': cfg.get('at'), 'checkedAt': time.time(),
            **{k: plan[k] for k in keep}}


def backup_status(fetch=True):
    with _BACKUP_LOCK:
        cfg = _backup_cfg()
        if not cfg:
            return {'connected': False}
        if fetch:
            _backup_fetch(cfg)
        with state_lock():
            return _public_plan(cfg, _backup_plan(cfg))


def backup_connect(raw_url, accept_unknown=False):
    url = backup_url(raw_url)
    with _BACKUP_LOCK:
        seen = _repo_visibility(url)
        if seen == 'public':
            raise ValueError('这个仓库是公开的，任何人都能看到里面的内容。请在 GitHub 上把它改成私有（Private），或换一个私有仓库')
        if seen == 'unknown' and not accept_unknown:
            return {'connected': False, 'confirmUnknown': True, 'url': url}
        with state_lock():
            os.makedirs(HUB, exist_ok=True)
            tmp = f'{HUB}/.backup-new'
            if os.path.isdir(tmp):
                _rmtree(tmp)
            os.makedirs(tmp)
            try:
                _backup_git('init', '-q', cwd=tmp)
                _backup_git('remote', 'add', 'origin', url, cwd=tmp)
                os.makedirs(f'{tmp}/.git/info', exist_ok=True)
                with open(f'{tmp}/.git/info/attributes', 'w', encoding='utf-8') as f:
                    f.write('* -text -filter -ident -working-tree-encoding\n')   # keep every byte as it is
                _backup_git('ls-remote', 'origin', cwd=tmp)   # access check before replacing a working setup
            except ValueError:
                _rmtree(tmp)
                raise
            if os.path.isdir(BACKUP):
                _rmtree(BACKUP)
            _move(tmp, BACKUP)
            cfg = {'url': url, 'branch': 'main', 'at': None, 'units': {}, 'cells': []}
        try:
            _backup_fetch(cfg)
            strange = [n for n in os.listdir(BACKUP) if not n.startswith('.')
                       and not re.match(r'(README|LICENSE)', n, re.I)]
            if strange and not os.path.isfile(f'{BACKUP}/{BACKUP_META}'):
                raise ValueError('这个仓库里已经有别的内容。请新建一个空的私有仓库专门用来同步')
        except ValueError:
            backup_disconnect()
            raise
        _save_json(BACKUP_CFG, cfg, 1)
        with state_lock():
            return _public_plan(cfg, _backup_plan(cfg))


def backup_disconnect():
    with _BACKUP_LOCK, state_lock():
        if os.path.exists(BACKUP_CFG):
            os.remove(BACKUP_CFG)
        if os.path.isdir(BACKUP):
            _rmtree(BACKUP)


def backup_secret(path, do):
    """The user looked at a file that seems to hold a key: 'send' it all the same, 'skip' it for good, or 'ask' again."""
    with _BACKUP_LOCK:
        cfg = _backup_cfg()
        if not cfg:
            raise ValueError('还没有连接同步仓库')
        with state_lock():
            plan = _backup_plan(cfg)
            waiting = {f['path']: f for x in plan['held'] for f in x['files']}
            waiting.update({f['path']: f for c in plan['conflicts'] for f in c['held']})
            skip = set(cfg.get('skip') or [])
            if do == 'send':
                files = [f for f in [waiting.get(path), *plan['leaked']] if f and f['path'] == path]
                if not files:
                    raise ValueError('这个文件刚刚变了，请重新看一眼')
                cfg['allowed'] = sorted({*(cfg.get('allowed') or []), *(x['id'] for f in files for x in f['found'])})
            elif do == 'skip' and path in waiting:
                if path.endswith('/SKILL.md'):
                    raise ValueError('SKILL.md 不能跳过，没有它，另一台电脑上的 skill 就用不了')
                cfg['skip'] = sorted(skip | {path})
            elif do == 'ask' and path in skip:
                cfg['skip'] = sorted(skip - {path})
            else:
                raise ValueError('这个文件刚刚变了，请重新看一眼')
            _save_json(BACKUP_CFG, cfg, 1)
            return _public_plan(cfg, _backup_plan(cfg))


@locked
def keep_edits(key):
    """Changes made inside somebody else's repository become skills of your own, which travel like all others.
    The repository goes back to what its author published, so it can be updated again."""
    root = _unit_at(str(key))
    if not re.fullmatch(r'vendor/[^/]+', str(key)) or not os.path.isdir(f'{root}/.git'):
        raise ValueError('找不到这个仓库')
    dirs, log = _pack_edits(root)['skills'], []
    if not dirs:
        raise ValueError('里面没有改过的 skill，请重新看一眼')
    for d in dirs:
        src, name = f'{root}/{d}'.rstrip('/'), os.path.basename(d or root)
        mine = os.path.lexists(f'{MINE}/{name}')   # an own one stays as it is, this one can then be found in the trash
        os.makedirs(MINE, exist_ok=True)
        shutil.copytree(src, _trash_slot(src) if mine else f'{MINE}/{name}', symlinks=not (mine and IS_WIN),
                        ignore=shutil.ignore_patterns('.git'))
        log.append(f'{name}：' + ('你已经有一份自己的，这里改过的放进了回收站' if mine else '改过的这份放进了“自己写的”'))
        for args in (['reset', '-q', '--'], ['checkout', '-q', 'HEAD', '--'], ['clean', '-fdq', '--']):
            _git(root, *args, d or '.')   # for a skill that the author does not have, only the last one does something
    return log + sync()


def _write_unit(files, dst, skip=(), rest=False):
    """Make dst hold exactly `files`. Things we never back up (.git, .env, links…) stay as they are.
    `rest`: only what lies next to the skills of a set."""
    old = _unit_files(dst, skip, _skill_dirs(dst) if rest else ())[0] if os.path.isdir(dst) else {}
    files = {rel: src for rel, src in files.items() if rel not in skip}
    for rel in set(old) - set(files):
        os.remove(old[rel])
        parent = os.path.dirname(old[rel])
        while os.path.normpath(parent) != os.path.normpath(dst) and not os.listdir(parent):
            os.rmdir(parent)
            parent = os.path.dirname(parent)
    for rel, src in files.items():
        if rel in old and _read_bytes(old[rel]) == _read_bytes(src):
            continue
        at = dst
        for part in rel.split('/')[:-1]:   # never write through a link that leads out of the skill
            at = f'{at}/{part}'
            if _is_link(at):
                os.unlink(at)
        target = f'{dst}/{rel}'
        if _is_link(target):
            os.unlink(target)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = target + '.skillctl-tmp'
        shutil.copy(src, tmp)
        _retry_busy(os.replace, tmp, target)


def _drop_empty_above(path, top):
    parent = os.path.dirname(path)
    while os.path.normpath(parent) != os.path.normpath(top) and os.path.isdir(parent) and not os.listdir(parent):
        os.rmdir(parent)
        parent = os.path.dirname(parent)


def _keep_files(dst, files):
    """Put a copy of some files into the trash, under a name of their own: brought back, they must not replace the folder."""
    slot = _trash_slot(f'{dst}-旧文件') if files else ''
    for rel, p in files.items():
        os.makedirs(os.path.dirname(f'{slot}/{rel}'), exist_ok=True)
        shutil.copy2(p, f'{slot}/{rel}')


def _take_pack(dst, url, commit, log, key):
    """Somebody else's repository, in the version the other computer has."""
    def bring():
        for more in ([], ['origin', commit]):   # the second: it is on none of the branches any more
            if commit and not _has_commit(dst, commit):
                _git(dst, 'fetch', '-q', *more, timeout=300)
        return not commit or _has_commit(dst, commit)

    name = os.path.basename(dst)
    if os.path.isdir(f'{dst}/.git') and _pack_url(dst) == url:
        e, old = _pack_edits(dst), _git(dst, 'rev-parse', 'HEAD').stdout.strip()
        if e['commits']:
            raise ValueError('里面有你自己的提交，推送之后再同步')
        if e['skills']:
            raise ValueError('你直接改过里面的 skill，先点“留一份自己改”，再同步一次')
        if not bring():
            raise ValueError('没下载到另一台电脑用的那个版本，下次同步会再试')
        in_the_way = [rel for rel in e['extra'] if _git(dst, 'cat-file', '-e', f'{commit}:{rel}').returncode == 0]
        _keep_files(dst, {rel: f'{dst}/{rel}' for rel in e['other'] + in_the_way if os.path.isfile(f'{dst}/{rel}')})
        _backup_git('reset', '-q', '--hard', commit, cwd=dst, exact=False)
        for d in e['gone']:
            _rmtree(f'{dst}/{d}')
        _git(dst, 'update-ref', KEEP_REF, old)
        s = load_state()   # so that it can go back here like after an update
        s.setdefault('previous', {})[f'pack:{name}'] = {'from': old, 'to': commit, 'names': _vendor_git_packs().get(dst, []),
                                                        'at': time.strftime('%Y-%m-%d %H:%M'), 'agents': {}}
        save_state(s)
        log.append(f'{key}：换成了另一台电脑用的版本')
        return
    tmp = f'{VENDOR}/.skillctl-clone'
    if os.path.isdir(tmp):
        _rmtree(tmp)
    os.makedirs(VENDOR, exist_ok=True)
    _backup_git('clone', '-q', '--', url, tmp, cwd=VENDOR, timeout=300, exact=False)
    if os.path.lexists(dst):
        trash(dst)
    _move(tmp, dst)
    if not bring():
        log.append(f'{key}：已下载。另一台电脑用的那个版本已经找不到了，这里用的是最新版')
        return
    if commit:
        _backup_git('reset', '-q', '--hard', commit, cwd=dst, exact=False)
    log.append(f'{key}：已下载')


def _drop_from_packs(dropped, before, log):
    """Delete the skills that the other computer deleted out of a repository, and bring back those it brought back."""
    for d in _vendor_git_packs():
        gone, want, n = set(_pack_edits(d)['gone']), {x for p, x in dropped if p == os.path.basename(d)}, os.path.basename(d)
        for rel in sorted(want - gone):
            if not os.path.isdir(f'{d}/{rel}'):
                continue   # this version does not have it
            if n in before:
                trash(f'{d}/{rel}')
                log.append(f'{os.path.basename(rel)}：另一台电脑已删除，移入回收站')
            else:   # downloaded just now
                _rmtree(f'{d}/{rel}')
        for rel in sorted(gone - want):
            _git(d, 'checkout', '-q', 'HEAD', '--', rel)
            log.append(f'{os.path.basename(rel)}：另一台电脑已恢复')


def _take_unit(key, value, log, skip=()):
    """Bring one unit from the backup to this computer. Whatever it replaces goes to the trash."""
    dst, rest = _unit_at(key), key.endswith('/.')
    top, here = MINE if key.startswith('mine/') else VENDOR, os.path.lexists(dst)
    if value is None and not rest:
        if here:
            names = {n for n, v in catalog().items() if _is_under(v['path'], dst)}
            tracked, on = load_lock(), load_state()['agents']
            _trash_note(trash(dst), {a: [n for n in x if n in names] for a, x in on.items()},
                        {n: tracked[n] for n in names if n in tracked})
            _purge_lock(names)
            _drop_empty_above(dst, top)
            log.append(f'{key}：另一台电脑已删除，移入回收站')
        return
    url, commit = _pack_parts(value)
    if url:
        _take_pack(dst, url, commit, log, key)
        return
    files = _files_of(key, True)[0] if value else {}
    if here and not rest and (_is_link(dst) or os.path.isdir(f'{dst}/.git')):
        trash(dst)
    elif here and rest:
        _keep_files(dst, _files_of(key, skip=skip)[0])
    elif here:
        shutil.copytree(dst, _trash_slot(dst), symlinks=not IS_WIN,
                        ignore=shutil.ignore_patterns(*(BACKUP_SKIP - {'.git'})))
    _write_unit(files, dst, skip, rest)
    for cur, _, _ in os.walk(dst, topdown=False) if not files else ():
        try:
            os.rmdir(cur)
        except OSError:
            pass   # there is something in it
    log.append(f'{key}：已{"更新" if here else "新增"}')


def backup_run(choices=None, rev=None, reviewed=False):
    """Sync both ways. Returns {'done': True, log, errors} or {'done': False, plan} if the user must decide."""
    choices = choices or {}
    with _BACKUP_LOCK:
        cfg = _backup_cfg()
        if not cfg:
            raise ValueError('还没有连接同步仓库')
        if _repo_visibility(cfg['url']) == 'public':
            raise ValueError('这个同步仓库现在是公开的，已停止同步。请先在 GitHub 上把它改成私有（Private）')
        _backup_fetch(cfg)
        with state_lock():
            plan = _backup_plan(cfg)
            open_questions = [c for c in plan['conflicts'] if choices.get(c['key']) not in ('here', 'there')]
            if open_questions or (rev is not None and rev != plan['rev']):
                return {'done': False, 'plan': _public_plan(cfg, plan)}
            blocked = [c['key'] for c in plan['conflicts'] if c['held'] and choices[c['key']] == 'here']
            if blocked:
                raise ValueError('、'.join(blocked) + ' 里好像有密钥，先处理好，再选用这台电脑的')
            gone = sum(x['what'] == 'delete' for x in plan['up'])
            if not reviewed and gone >= 3 and gone * 2 > len(plan['there']):   # e.g. the folder is not mounted
                raise ValueError(f'本机少了 {gone} 个 skill，怕是误删，先没同步。确认是你删除的，请到面板的「同步」页同步')
            here, there, log, errors = plan['here'], plan['there'], [], []
            up = [x['key'] for x in plan['up'] if 'inPack' not in x] + [c['key'] for c in plan['conflicts'] if choices[c['key']] == 'here']
            down = [x['key'] for x in plan['down'] if 'inPack' not in x] + [c['key'] for c in plan['conflicts'] if choices[c['key']] == 'there']

            # what goes makes room first, e.g. when a folder of skills has become one skill
            up.sort(key=lambda k: here.get(k) is not None)
            down.sort(key=lambda k: there.get(k) is not None)

            # 1. upload first: if that fails, nothing on this computer has changed yet
            packs = {k.split('/', 1)[1]: v for k, v in there.items() if _pack_parts(v)[0]}
            for key in up:
                value, dst, rest = here.get(key), _unit_at(key, True), key.endswith('/.')
                if key.startswith('vendor/'):
                    packs.pop(key.split('/', 1)[1], None)
                if _pack_parts(value)[0]:
                    packs[key.split('/', 1)[1]] = value
                if (value or '').startswith('sha:') or rest:
                    _write_unit(_files_of(key, skip=_skip_in(cfg, key))[0] if value else {}, dst, rest=rest)
                elif os.path.isdir(dst):
                    _rmtree(dst)
                _drop_empty_above(f'{dst}/x', f'{BACKUP}/{key.split("/", 1)[0]}')
            packs = {n: _pack_parts(v) for n, v in sorted(packs.items())}
            in_backup = {os.path.basename(cur) for cur, _, names in os.walk(f'{BACKUP}/vendor') if 'SKILL.md' in names}
            tracked, old_lock, cat = load_lock(), plan['meta'].get('lock') or {}, catalog()
            took = lambda n: n in cat and any(_is_under(cat[n]['path'], _unit_at(k)) for k in down if not k.endswith('/.'))
            lock = {n: tracked[n] if n in tracked and not (took(n) and n in old_lock) else old_lock.get(n) for n in in_backup}
            lock = {n: e for n, e in lock.items() if isinstance(e, dict)}
            agents = defaultdict(list)
            for a, n in sorted(plan['cells']):
                agents[a].append(n)
            dropped = {n: sorted(d for p, d in plan['dropped'] if p == n) for n in packs}
            packs = {'packs': {n: url for n, (url, _) in packs.items()}, 'commits': {n: c for n, (_, c) in packs.items() if c},
                     'dropped': {n: x for n, x in dropped.items() if x}}
            _save_json(f'{BACKUP}/{BACKUP_META}', {'version': 1, 'agents': dict(agents), **packs,
                                                   'lock': dict(sorted(lock.items())), 'notes': dict(sorted(plan['notes'].items())),
                                                   'allowed': sorted(plan['allowed'])}, 1)
            with open(f'{BACKUP}/README.md', 'w', encoding='utf-8', newline='\n') as f:
                f.write(BACKUP_README)
            _backup_git('add', '-A', '-f', '.')
            if _backup_git('status', '--porcelain').strip():
                _backup_git('commit', '-q', '-m', f'来自 {platform.node() or "未命名的电脑"}')
                _backup_git('push', '-q', 'origin', f'HEAD:refs/heads/{cfg["branch"]}', timeout=300)
            merged = _units(True, packs)[0]

            # 2. then bring the other computer's changes here
            base_units, before = dict(merged), set(os.listdir(VENDOR)) if os.path.isdir(VENDOR) else set()
            for key in down:
                try:
                    _take_unit(key, there.get(key), log, _skip_in(cfg, key))
                except (ValueError, OSError) as e:   # e.g. a pack that cannot be downloaded now: retried next time
                    errors.append(f'{key}：{e}')
                    base_units.pop(key, None)
                    if key in (cfg.get('units') or {}):
                        base_units[key] = cfg['units'][key]
            _drop_from_packs(plan['dropped'], before, log)
            now = catalog()
            names = set(now)
            _merge_lock({n: e for n, e in lock.items() if n in names and e != tracked.get(n) and (took(n) or n not in cat)})
            s = load_state()
            if s.get('updates'):   # what was replaced is no longer what was checked for updates
                items = [x for x in s['updates'].get('items') or []
                         if not (x['name'] in now and any(_is_under(now[x['name']]['path'], _unit_at(k)) for k in down))]
                s['updates'].update(items=items, counts=_update_counts(items))
            for a in get_agents():
                s['agents'][a] = agents.get(a, []) + [n for x, n in plan['waiting'] if x == a]
            s['notes'] = plan['notes']
            log += sync(s)
            gone = _dropped({f'vendor/{os.path.basename(d)}': _pack_edits(d) for d in _vendor_git_packs()})
            cfg.update(notes=plan['notes'], units=base_units, dropped={n: sorted(d for p, d in gone if p == n) for n, _ in gone},
                       cells=sorted(map(list, _cells(load_state()) - plan['waiting'])), at=time.strftime('%Y-%m-%d %H:%M:%S'))
            _save_json(BACKUP_CFG, cfg, 1)
            return {'done': True, 'log': log, 'errors': errors, 'sent': len(up) + sum('inPack' in x for x in plan['up']),
                    'got': len(down) + sum('inPack' in x for x in plan['down']) - len(errors),
                    'plan': _public_plan(cfg, _backup_plan(cfg))}


# ---------------------------------------------------------------- install
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_EXTRACT_BYTES = 100 * 1024 * 1024
MAX_EXTRACT_FILES = 5000
PREVIEW_TTL_SEC = 1800
INSTALL_SKIP_DIRS = {'.git', 'node_modules', '__MACOSX'}
INSTALL_SKIP_FILES = {'.DS_Store'}
_PREVIEW_LOCK = threading.Lock()
_PREVIEW_STORE = {}


class InstallError(Exception):
    pass


def _cleanup_dir(path):
    if path and os.path.isdir(path):
        _rmtree(path)


def _cleanup_all_previews():
    with _PREVIEW_LOCK:
        items = list(_PREVIEW_STORE.values())
        _PREVIEW_STORE.clear()
    for it in items:
        _cleanup_dir(it.get('dir'))


atexit.register(_cleanup_all_previews)


def _prune_previews():
    now = time.time()
    expired = []
    with _PREVIEW_LOCK:
        for tok, it in list(_PREVIEW_STORE.items()):
            if now - it.get('created', 0) > PREVIEW_TTL_SEC:
                expired.append(_PREVIEW_STORE.pop(tok))
    for it in expired:
        _cleanup_dir(it.get('dir'))


def _safe_segment(name):
    s = (name or '').strip()
    if not s or s in ('.', '..') or s.startswith(('.', '_')):
        return None
    if any(c in s for c in ('/', '\\', '\x00', '\n', '\r')):
        return None
    return s


def _validate_rel_parts(raw_path):
    """Validate an archive/upload path against traversal; return list of path parts or raise."""
    norm = (raw_path or '').replace('\\', '/')
    if '\x00' in norm or norm.startswith('/') or re.match(r'^[A-Za-z]:', norm):
        raise InstallError('包含非法绝对路径，已拒绝处理')
    parts = [p for p in norm.split('/') if p not in ('', '.')]
    if any(p == '..' for p in parts):
        raise InstallError('包含非法路径穿越（../），已拒绝处理')
    if IS_WIN and any(':' in p for p in parts):
        raise InstallError('文件名包含 Windows 不支持的字符“:”')
    return parts


def _should_skip_parts(parts):
    if not parts:
        return True
    if any(p in INSTALL_SKIP_DIRS for p in parts[:-1]):
        return True
    return parts[-1] in INSTALL_SKIP_FILES or parts[-1] in INSTALL_SKIP_DIRS


def _dir_stats(path):
    count = total = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in INSTALL_SKIP_DIRS and not d.startswith('.')]
        for f in files:
            if f in INSTALL_SKIP_FILES:
                continue
            fp = os.path.join(root, f)
            try:
                total += os.path.getsize(fp)
                count += 1
            except OSError:
                pass
    return count, total


def _safe_extract_zip(zip_path, dst_dir):
    file_count = total_bytes = 0
    dst_real = os.path.realpath(dst_dir)
    try:
        with zipfile.ZipFile(zip_path, 'r') as zf:
            for info in zf.infolist():
                parts = _validate_rel_parts(info.filename)
                if info.is_dir() or _should_skip_parts(parts):
                    continue
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise InstallError('压缩包包含符号链接，已拒绝解压')
                file_count += 1
                total_bytes += info.file_size
                if file_count > MAX_EXTRACT_FILES or total_bytes > MAX_EXTRACT_BYTES:
                    raise InstallError('压缩包体积或文件数量超过安全上限（100 MB / 5000 文件）')
                target = os.path.realpath(os.path.join(dst_dir, *parts))
                if not target.startswith(dst_real + os.sep):
                    raise InstallError('压缩包路径越界，已拒绝解压')
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(info, 'r') as src, open(target, 'wb') as out:
                    shutil.copyfileobj(src, out, length=65536)
    except zipfile.BadZipFile:
        raise InstallError('无效的 ZIP 压缩包')


def _safe_extract_tar(tar_path, dst_dir):
    file_count = total_bytes = 0
    dst_real = os.path.realpath(dst_dir)
    try:
        with tarfile.open(tar_path, 'r:gz') as tf:
            for member in tf.getmembers():
                parts = _validate_rel_parts(member.name)
                if member.isdir() or _should_skip_parts(parts):
                    continue
                if not member.isfile():
                    # Skip symlinks/hardlinks/special devices in remote tarballs
                    continue
                file_count += 1
                total_bytes += member.size
                if file_count > MAX_EXTRACT_FILES or total_bytes > MAX_EXTRACT_BYTES:
                    raise InstallError('仓库压缩包体积或文件数量超过安全上限（100 MB / 5000 文件）')
                target = os.path.realpath(os.path.join(dst_dir, *parts))
                if not target.startswith(dst_real + os.sep):
                    raise InstallError('仓库压缩包路径越界，已拒绝解压')
                os.makedirs(os.path.dirname(target), exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    continue
                with src, open(target, 'wb') as out:
                    shutil.copyfileobj(src, out, length=65536)
    except (tarfile.TarError, OSError):
        raise InstallError('无法解压 GitHub 仓库归档')


def _strip_single_root(dir_path):
    entries = [n for n in os.listdir(dir_path) if n not in INSTALL_SKIP_DIRS and n not in INSTALL_SKIP_FILES]
    if len(entries) == 1:
        only = os.path.join(dir_path, entries[0])
        if os.path.isdir(only):
            return only, entries[0]
    return dir_path, ''


def _discover_skills_in_dir(scan_root, base_root=None, fallback_name=None, cat=None):
    """Find skill directories containing SKILL.md under scan_root (up to depth 4)."""
    if cat is None:
        cat = catalog()
    base_root = base_root or scan_root
    found = []
    if not os.path.isdir(scan_root):
        return found
    for root, dirs, files in os.walk(scan_root):
        dirs[:] = sorted(d for d in dirs if d not in INSTALL_SKIP_DIRS and not d.startswith('.'))
        if root.count(os.sep) - scan_root.count(os.sep) > 4:
            dirs[:] = []
            continue
        if 'SKILL.md' not in files:
            continue
        fm = frontmatter(os.path.join(root, 'SKILL.md'))
        rel_dir = os.path.relpath(root, base_root).replace('\\', '/')
        if rel_dir == '.':
            skill_path = 'SKILL.md'
            raw_name = fm.get('name') or fallback_name or ''
        else:
            skill_path = f'{rel_dir}/SKILL.md'
            raw_name = os.path.basename(root)
        name = _safe_segment(raw_name) or _safe_segment(fm.get('name') or '') or _safe_segment(fallback_name or '')
        if not name:
            name = f'skill-{len(found) + 1}'
        n_files, n_bytes = _dir_stats(root)
        desc = fm.get('description', '')
        conflict = None
        if name in cat:
            c = cat[name]
            conflict = {
                'origin': c['origin'],
                'path': _tilde(c['path']),
                'pack': c.get('pack'),
            }
        found.append({
            'localPath': root,
            'name': name,
            'desc': desc,
            'hasDesc': bool(desc),
            'skillPath': skill_path,
            'files': n_files,
            'bytes': n_bytes,
            'conflict': conflict,
            'folderHash': None,
        })
        dirs[:] = []
    return found


def parse_github_url(raw):
    text = (raw or '').strip()
    if not text:
        raise InstallError('请输入 GitHub 仓库或目录网址')
    if re.match(r'(www\.)?github\.com/', text, re.I):   # pasted without https://
        text = f'https://{text}'
    # git@github.com:owner/repo.git
    m = re.match(r'^git@github\.com:([^/\s]+)/([^/\s#?]+?)(?:\.git)?/?$', text)
    if m:
        owner, repo = m.group(1), m.group(2)
        return {'owner': owner, 'repo': repo, 'ref': None, 'subpath': '',
                'repoUrl': f'https://github.com/{owner}/{repo}'}
    # owner/repo[#ref]
    m = re.match(r'^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?:#([^\s?#]+))?/?$', text)
    if m and not text.startswith(('http://', 'https://')):
        owner, repo, ref = m.group(1), m.group(2), m.group(3)
        return {'owner': owner, 'repo': repo, 'ref': ref or None, 'subpath': '',
                'repoUrl': f'https://github.com/{owner}/{repo}'}
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in ('http', 'https') or parsed.netloc.lower() not in ('github.com', 'www.github.com'):
        raise InstallError('目前仅支持 GitHub 仓库或目录链接（如 https://github.com/owner/repo）')
    parts = [urllib.parse.unquote(p) for p in parsed.path.split('/') if p]
    if len(parts) < 2:
        raise InstallError('GitHub 链接格式不完整，需包含 owner/repo')
    owner = parts[0]
    repo = parts[1].removesuffix('.git')
    if not re.match(r'^[A-Za-z0-9_.-]+$', owner) or not re.match(r'^[A-Za-z0-9_.-]+$', repo):
        raise InstallError('无效的 GitHub 仓库名称')
    ref = None
    subpath = ''
    if len(parts) >= 4 and parts[2] in ('tree', 'blob'):
        ref = parts[3]
        tail = parts[4:]
        if parts[2] == 'blob' and tail and tail[-1].lower() == 'skill.md':
            tail = tail[:-1]
        subpath = '/'.join(tail)
    elif len(parts) > 2:
        raise InstallError('无法识别该 GitHub 子路径，请使用 /tree/<分支>/<目录> 格式')
    if subpath:
        subpath = '/'.join(_validate_rel_parts(subpath))
    return {'owner': owner, 'repo': repo, 'ref': ref, 'subpath': subpath,
            'repoUrl': f'https://github.com/{owner}/{repo}'}


def _download_github_tarball(owner_repo, ref, tar_path):
    url = f'https://api.github.com/repos/{owner_repo}/tarball'
    if ref:
        url += '/' + urllib.parse.quote(ref, safe='/')
    headers = {
        'Accept': 'application/vnd.github+json',
        'User-Agent': 'skillctl',
        'X-GitHub-Api-Version': '2022-11-28',
    }
    token = _github_token()
    if token:
        headers['Authorization'] = f'Bearer {token}'
    req = urllib.request.Request(url, headers=headers)
    total = 0
    with urllib.request.urlopen(req, timeout=60) as resp, open(tar_path, 'wb') as out:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_UPLOAD_BYTES:
                raise InstallError('仓库归档超过 50 MB 上限')
            out.write(chunk)


def _fetch_github_to_dir(parsed, tmp_dir):
    owner_repo = f"{parsed['owner']}/{parsed['repo']}"
    ref = parsed.get('ref')
    repo_dir = os.path.join(tmp_dir, 'repo')
    warnings = []
    commit = ''
    tar_err = None

    tar_path = os.path.join(tmp_dir, 'repo.tar.gz')
    extract_dir = os.path.join(tmp_dir, 'extract')
    os.makedirs(extract_dir, exist_ok=True)
    try:
        _download_github_tarball(owner_repo, ref, tar_path)
        _safe_extract_tar(tar_path, extract_dir)
        inner, top_name = _strip_single_root(extract_dir)
        if top_name:
            m = re.search(r'-([0-9a-f]{7,40})$', top_name)
            if m:
                commit = m.group(1)
        _move(inner, repo_dir)
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, InstallError, OSError) as e:
        tar_err = e
        if isinstance(e, InstallError) and '安全上限' in str(e):
            raise
    finally:
        if os.path.exists(tar_path):
            os.remove(tar_path)
        _cleanup_dir(extract_dir)

    if not os.path.isdir(repo_dir):
        if not shutil.which('git'):
            raise InstallError(f'拉取 GitHub 仓库失败：{tar_err}')
        cmd = ['git', 'clone', '--depth', '1']
        if ref:
            cmd += ['--branch', ref]
        cmd += [f"{parsed['repoUrl']}.git", repo_dir]
        env = os.environ.copy()
        env['GIT_TERMINAL_PROMPT'] = '0'
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=90, env=env)
        except subprocess.TimeoutExpired:
            raise InstallError('拉取 GitHub 仓库超时（90s），请检查网络或稍后重试')
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or str(tar_err)).strip().splitlines()
            msg = detail[-1][:180] if detail else str(tar_err)
            raise InstallError(f'无法拉取 {owner_repo}：{msg}（私有仓库请先配置 GITHUB_TOKEN 或 gh auth login）')
        head = _git(repo_dir, 'rev-parse', 'HEAD')
        if head.returncode == 0:
            commit = head.stdout.strip()
        warnings.append('Tarball 接口受限或不可达，已回退至 git clone')

    tree = _fetch_repo_tree(owner_repo, ref or None)
    if tree and tree.get('sha') and len(commit) < 40:
        commit = tree['sha']
    if not tree:
        warnings.append('未拉取到远程 tree SHA，安装后暂不写入 .skill-lock.json 自动追踪')
    return repo_dir, commit, tree, warnings


def _public_skill_item(idx, sk):
    return {
        'id': str(idx),
        'name': sk['name'],
        'desc': sk['desc'],
        'hasDesc': sk['hasDesc'],
        'skillPath': sk['skillPath'],
        'files': sk['files'],
        'bytes': sk['bytes'],
        'conflict': sk['conflict'],
        'tracked': bool(sk.get('folderHash')),
    }


def _store_preview(entry):
    _prune_previews()
    tok = uuid.uuid4().hex
    entry['created'] = time.time()
    with _PREVIEW_LOCK:
        _PREVIEW_STORE[tok] = entry
    return tok


def _format_preview_response(tok, entry):
    skills = entry['skills']
    default_origin = entry.get('defaultOrigin', 'vendor')
    suggested_pack = entry.get('suggestedPack') or ''
    return {
        'token': tok,
        'source': entry['source'],
        'repo': entry.get('repo', ''),
        'repoUrl': entry.get('repoUrl', ''),
        'ref': entry.get('ref') or '',
        'subpath': entry.get('subpath') or '',
        'suggestedPack': suggested_pack,
        'defaultOrigin': default_origin,
        'tracked': any(sk.get('folderHash') for sk in skills),
        'warnings': entry.get('warnings', []),
        'rejected': entry.get('rejected', []),
        'skills': [_public_skill_item(i, sk) for i, sk in enumerate(skills)],
    }


def preview_github_install(raw_url):
    parsed = parse_github_url(raw_url)
    tmp_dir = tempfile.mkdtemp(prefix='skillctl-gh-')
    try:
        repo_dir, commit, tree, warnings = _fetch_github_to_dir(parsed, tmp_dir)
        scan_root = os.path.join(repo_dir, *parsed['subpath'].split('/')) if parsed['subpath'] else repo_dir
        if not os.path.isdir(scan_root):
            raise InstallError(f"仓库中不存在子目录：{parsed['subpath']}")
        fallback = os.path.basename(scan_root.rstrip('/')) if parsed['subpath'] else parsed['repo']
        skills = _discover_skills_in_dir(scan_root, base_root=repo_dir, fallback_name=fallback)
        if not skills:
            raise InstallError('未在该地址下找到任何 SKILL.md，请确认链接指向 Skill 目录或包含 Skill 的仓库')
        if tree:
            for sk in skills:
                sk['folderHash'] = _folder_hash_from_tree(tree, sk['skillPath'])
        entry = {
            'dir': tmp_dir,
            'source': 'github',
            'repo': f"{parsed['owner']}/{parsed['repo']}",
            'repoUrl': parsed['repoUrl'],
            'ref': parsed['ref'],
            'subpath': parsed['subpath'],
            'commit': commit,
            'suggestedPack': _safe_segment(parsed['repo']) if len(skills) > 1 else '',
            'defaultOrigin': 'vendor',
            'warnings': warnings,
            'rejected': [],
            'skills': skills,
        }
        tok = _store_preview(entry)
        return _format_preview_response(tok, entry)
    except Exception:
        _cleanup_dir(tmp_dir)
        raise


def _attach_or_create_upload_preview(existing_token, new_skills, new_rejected, slot_dir):
    _prune_previews()
    with _PREVIEW_LOCK:
        cur = _PREVIEW_STORE.get(existing_token) if existing_token else None
        if cur and cur.get('source') == 'upload':
            cur['skills'].extend(new_skills)
            cur['rejected'].extend(new_rejected)
            cur['created'] = time.time()
            return existing_token, cur
    entry = {
        'dir': slot_dir,
        'source': 'upload',
        'repo': '',
        'repoUrl': '',
        'ref': None,
        'subpath': '',
        'commit': '',
        'suggestedPack': '',
        'defaultOrigin': 'mine',
        'warnings': [],
        'rejected': list(new_rejected),
        'skills': list(new_skills),
    }
    tok = _store_preview(entry)
    return tok, entry


def _upload_slot(existing_token):
    with _PREVIEW_LOCK:
        cur = _PREVIEW_STORE.get(existing_token) if existing_token else None
        base = cur['dir'] if (cur and cur.get('source') == 'upload' and os.path.isdir(cur['dir'])) else None
    created_root = None
    if base is None:
        created_root = tempfile.mkdtemp(prefix='skillctl-up-')
        base = created_root
    slot = os.path.join(base, f'item-{uuid.uuid4().hex[:8]}')
    os.makedirs(slot, exist_ok=True)
    return created_root or base, slot, created_root is not None


def preview_upload_zip(data, filename, existing_token=None):
    label = os.path.basename((filename or 'upload.zip').replace('\\', '/')) or 'upload.zip'
    root_dir, slot_dir, owns_root = _upload_slot(existing_token)
    zip_path = os.path.join(slot_dir, '__upload__.zip')
    rejected = []
    skills = []
    try:
        with open(zip_path, 'wb') as out:
            out.write(data)
        extract_dir = os.path.join(slot_dir, 'content')
        os.makedirs(extract_dir, exist_ok=True)
        _safe_extract_zip(zip_path, extract_dir)
        fallback = os.path.splitext(label)[0]
        skills = _discover_skills_in_dir(extract_dir, base_root=extract_dir, fallback_name=fallback)
        for sk in skills:
            sk['sourceFile'] = label
        if not skills:
            rejected.append({'file': label, 'reason': '未找到任何 SKILL.md'})
    except InstallError as e:
        rejected.append({'file': label, 'reason': str(e)})
    finally:
        if os.path.exists(zip_path):
            os.remove(zip_path)
    tok, entry = _attach_or_create_upload_preview(existing_token, skills, rejected, root_dir)
    if owns_root and entry['dir'] != root_dir:
        _cleanup_dir(root_dir)
    return _format_preview_response(tok, entry)


def preview_upload_files(files, existing_token=None):
    if not isinstance(files, list) or not files:
        raise InstallError('未收到任何上传文件')
    root_dir, slot_dir, owns_root = _upload_slot(existing_token)
    extract_dir = os.path.join(slot_dir, 'content')
    os.makedirs(extract_dir, exist_ok=True)
    dst_real = os.path.realpath(extract_dir)
    total_bytes = file_count = 0
    rejected = []
    skills = []
    top_label = '本地文件夹'
    try:
        for item in files:
            raw_path = item.get('path') or ''
            parts = _validate_rel_parts(raw_path)
            if not parts:
                continue
            if top_label == '本地文件夹':
                top_label = parts[0]
            if _should_skip_parts(parts):
                continue
            try:
                content = base64.b64decode(item.get('b64') or '', validate=True)
            except ValueError:
                raise InstallError(f'文件编码无效：{raw_path}')
            file_count += 1
            total_bytes += len(content)
            if file_count > MAX_EXTRACT_FILES or total_bytes > MAX_EXTRACT_BYTES:
                raise InstallError('上传目录体积或文件数量超过安全上限（100 MB / 5000 文件）')
            target = os.path.realpath(os.path.join(extract_dir, *parts))
            if not target.startswith(dst_real + os.sep):
                raise InstallError('上传路径越界，已拒绝处理')
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, 'wb') as out:
                out.write(content)
        skills = _discover_skills_in_dir(extract_dir, base_root=extract_dir, fallback_name=top_label)
        for sk in skills:
            sk['sourceFile'] = top_label
        if not skills:
            rejected.append({'file': top_label, 'reason': '未找到任何 SKILL.md'})
    except InstallError as e:
        rejected.append({'file': top_label, 'reason': str(e)})
    tok, entry = _attach_or_create_upload_preview(existing_token, skills, rejected, root_dir)
    if owns_root and entry['dir'] != root_dir:
        _cleanup_dir(root_dir)
    return _format_preview_response(tok, entry)


def cancel_install_preview(token):
    if not token:
        return
    with _PREVIEW_LOCK:
        entry = _PREVIEW_STORE.pop(token, None)
    if entry:
        _cleanup_dir(entry.get('dir'))


def _write_lock_entries(updates):
    if not updates:
        return
    try:
        data = _load_json(LOCK) if os.path.exists(LOCK) else {}
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault('version', 3)
    skills = data.setdefault('skills', {})
    now_iso = time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime())
    for name, meta in updates.items():
        prev = skills.get(name) if isinstance(skills.get(name), dict) else {}
        rec = {
            'installedAt': prev.get('installedAt') or now_iso,
            'updatedAt': now_iso,
            'source': meta['source'],
            'sourceType': 'github',
            'sourceUrl': meta['sourceUrl'],
            'skillPath': meta['skillPath'],
            'skillFolderHash': meta['skillFolderHash'],
        }
        if meta.get('commit'):
            rec['commit'] = meta['commit']
        if meta.get('ref'):
            rec['ref'] = meta['ref']
        skills[name] = rec
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    _save_json(LOCK, data, 2)


def _unique_skill_name(base, taken):
    if base not in taken:
        return base
    i = 2
    while f'{base}-{i}' in taken:
        i += 1
    return f'{base}-{i}'


@locked
def commit_install(token, origin, pack_name, enable_agents, item_actions):
    _prune_previews()
    if origin not in ('mine', 'vendor'):
        raise InstallError('目标源目录只能是 mine 或 vendor')
    pack = ''
    if (pack_name or '').strip():
        pack = _safe_segment(pack_name)
        if not pack:
            raise InstallError('组包名称不合法（不能包含斜杠、空字符或以 . / _ 开头）')
    with _PREVIEW_LOCK:
        entry = _PREVIEW_STORE.get(token)
    if not entry:
        raise InstallError('预览会话已过期，请重新解析或上传')

    base_root = MINE if origin == 'mine' else VENDOR
    os.makedirs(base_root, exist_ok=True)
    target_root = os.path.join(base_root, pack) if pack else base_root
    if os.path.realpath(target_root) != os.path.realpath(base_root) and not os.path.realpath(target_root).startswith(os.path.realpath(base_root) + os.sep):
        raise InstallError('目标路径越界')

    action_map = {}
    for row in (item_actions or []):
        action_map[str(row.get('id', ''))] = row.get('action', 'skip')

    cat = catalog()
    taken = set(cat.keys())
    valid_agents = set(get_agents().keys())
    wanted_agents = [a for a in (enable_agents or []) if a in valid_agents]
    installed = []
    skipped = []
    errors = []
    lock_updates = {}
    state = load_state()

    try:
        for idx, sk in enumerate(entry['skills']):
            act = action_map.get(str(idx), 'skip')
            if act == 'skip':
                skipped.append(sk['name'])
                continue
            if act not in ('install', 'overwrite', 'rename'):
                errors.append({'name': sk['name'], 'error': f'未知操作: {act}'})
                continue

            existing = cat.get(sk['name'])
            if existing and existing['origin'] == 'mine' and origin == 'vendor' and act == 'overwrite':
                errors.append({'name': sk['name'], 'error': 'mine/ 同名项优先级高于 vendor/，请切换到 mine/ 或改名/跳过'})
                continue

            backup_path = None
            status = 'added'
            dst_name = sk['name']
            if act == 'rename' or (act == 'install' and sk['name'] in taken):
                dst_name = _unique_skill_name(sk['name'], taken)
                dst = os.path.join(target_root, dst_name)
                if dst_name != sk['name']:
                    status = 'renamed'
            elif act == 'overwrite' and existing and existing['origin'] == origin:
                dst = existing['path']
                status = 'overwritten'
            else:
                dst = os.path.join(target_root, dst_name)
                if os.path.exists(dst):
                    status = 'overwritten'

            dst_real = os.path.realpath(dst)
            root_real = os.path.realpath(base_root)
            if not dst_real.startswith(root_real + os.sep):
                errors.append({'name': sk['name'], 'error': '目标写入路径越界'})
                continue

            if os.path.exists(dst):
                backup_path = _tilde(trash(dst))

            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copytree(
                sk['localPath'], dst, symlinks=False,
                ignore=shutil.ignore_patterns('.git', 'node_modules', '__MACOSX', '.DS_Store'),
            )
            taken.add(dst_name)
            cat[dst_name] = {'path': dst, 'origin': origin, 'pack': pack or None}

            tracked = False
            if entry['source'] == 'github' and origin == 'vendor' and sk.get('folderHash') and status != 'renamed':
                lock_updates[dst_name] = {
                    'source': entry['repo'],
                    'sourceUrl': f"{entry['repoUrl']}.git",
                    'skillPath': sk['skillPath'],
                    'skillFolderHash': sk['folderHash'],
                    'commit': entry.get('commit') or '',
                    'ref': entry.get('ref') or '',
                }
                tracked = True

            enabled_for = []
            for aid in wanted_agents:
                cur = state['agents'].setdefault(aid, [])
                if dst_name not in cur:
                    cur.append(dst_name)
                enabled_for.append(aid)

            installed.append({
                'name': dst_name,
                'originalName': sk['name'],
                'origin': origin,
                'pack': pack or (existing.get('pack') if status == 'overwritten' and existing else None),
                'path': _tilde(dst),
                'status': status,
                'backup': backup_path,
                'tracked': tracked,
                'agents': enabled_for,
            })

        if lock_updates:
            _write_lock_entries(lock_updates)
        sync_log = sync(state)
    finally:
        cancel_install_preview(token)

    return {
        'installed': installed,
        'skipped': skipped,
        'errors': errors,
        'log': sync_log,
        'data': api_data(),
        'doctor': doctor_report(),
    }


# ---------------------------------------------------------------- web panel
def _read_json_safe(path):
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _plugin_skill_entries(plugin_dir, plugin_name, version, has_mcp, has_hooks, display_name=None):
    """Collect read-only skill entries under <plugin_dir>/skills/*/SKILL.md."""
    out = {}
    skills_dir = os.path.join(plugin_dir, 'skills')
    if not os.path.isdir(skills_dir):
        return out
    try:
        names = sorted(os.listdir(skills_dir))
    except OSError:
        return out
    for n in names:
        if n.startswith('.'):
            continue
        sp = os.path.join(skills_dir, n)
        md = os.path.join(sp, 'SKILL.md')
        if not (os.path.isdir(sp) and os.path.isfile(md)):
            continue
        try:
            mt = os.stat(md).st_mtime
            mtime = time.strftime('%Y-%m-%d %H:%M', time.localtime(mt))
        except OSError:
            mtime = None
        entry = {
            'plugin': plugin_name,
            'version': str(version) if version else None,
            'path': _tilde(sp),
            'hasMcp': bool(has_mcp),
            'hasHooks': bool(has_hooks),
            'mtime': mtime,
        }
        if display_name and display_name != plugin_name:
            entry['displayName'] = display_name
        out[n] = entry
    return out


def _scan_dir_plugins(root, manifest_rels, mcp_rels, hooks_rels):
    out = {}
    if not os.path.isdir(root):
        return out
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for name in names:
        if name.startswith('.'):
            continue
        pdir = os.path.join(root, name)
        if not os.path.isdir(pdir):
            continue
        meta = {}
        for rel in manifest_rels:
            mp = os.path.join(pdir, rel)
            if os.path.isfile(mp):
                meta = _read_json_safe(mp)
                break
        has_mcp = any(os.path.exists(os.path.join(pdir, rel)) for rel in mcp_rels)
        has_hooks = any(os.path.exists(os.path.join(pdir, rel)) for rel in hooks_rels)
        out.update(_plugin_skill_entries(
            pdir,
            meta.get('name') or name,
            meta.get('version'),
            has_mcp,
            has_hooks,
            meta.get('displayName'),
        ))
    return out


def _scan_agent_plugins(agent_id):
    """Read-only index of skills provided by installed/enabled local plugins.

    Only scans known active locations (never large cache/ trees blindly).
    """
    if agent_id == 'antigravity':
        return _scan_dir_plugins(
            f'{H}/.gemini/config/plugins',
            ('plugin.json',),
            ('mcp_config.json', 'mcp.json'),
            ('hooks.json', 'hooks'),
        )
    if agent_id == 'cursor':
        return _scan_dir_plugins(
            f'{H}/.cursor/plugins/local',
            ('.cursor-plugin/plugin.json', 'plugin.json'),
            ('mcp.json', 'mcp_config.json'),
            ('hooks', 'hooks.json'),
        )
    if agent_id == 'claude':
        installed = _read_json_safe(f'{H}/.claude/plugins/installed_plugins.json').get('plugins') or {}
        enabled_map = _read_json_safe(f'{H}/.claude/settings.json').get('enabledPlugins') or {}
        if not isinstance(installed, dict) or not isinstance(enabled_map, dict):
            return {}
        out = {}
        for pkey, entries in sorted(installed.items()):
            if enabled_map.get(pkey) is False:
                continue
            if not isinstance(entries, list) or not entries:
                continue
            chosen = next((e for e in entries if isinstance(e, dict) and e.get('scope') == 'user'), None)
            if chosen is None:
                chosen = next((e for e in entries if isinstance(e, dict)), None)
            if not chosen:
                continue
            pdir = chosen.get('installPath') or ''
            if not pdir or not os.path.isdir(pdir):
                continue
            meta = {}
            for rel in ('.claude-plugin/plugin.json', 'plugin.json'):
                mp = os.path.join(pdir, rel)
                if os.path.isfile(mp):
                    meta = _read_json_safe(mp)
                    break
            has_mcp = any(os.path.exists(os.path.join(pdir, rel)) for rel in ('.mcp.json', 'mcp_config.json', 'mcp.json'))
            has_hooks = any(os.path.exists(os.path.join(pdir, rel)) for rel in ('hooks/hooks.json', 'hooks.json'))
            fallback_name = pkey.split('@', 1)[0]
            out.update(_plugin_skill_entries(
                pdir,
                meta.get('name') or fallback_name,
                meta.get('version') or chosen.get('version'),
                has_mcp,
                has_hooks,
                meta.get('displayName'),
            ))
        return out
    return {}


def api_data(update_info=None):
    s, cat = load_state(), catalog()
    lock, pack_remotes = load_lock(), {}
    agents = []
    for a, (label, d) in get_agents().items():
        sc = scan(a)
        agents.append({'id': a, 'label': label, 'dir': _tilde(d) if d else None,
                       'enabled': [n for n in s['agents'].get(a, []) if n in cat],
                       'native': sorted(n for n, k in sc.items() if k in ('native', 'external')),
                       'builtin': sorted(n for n, k in sc.items() if k == 'builtin'),
                       'plugins': _scan_agent_plugins(a)})
    skills, notes = [], _notes(s)
    for n, v in cat.items():
        repo = resolve_repo_url(n, v, lock.get(n), pack_remotes)
        skills.append({
            'name': n, 'desc': v['desc'], 'origin': v['origin'], 'source': v['source'],
            'pack': v['pack'], 'path': _tilde(v['path']),
            'repoUrl': repo or None, 'note': notes.get(n, ''),
        })
    data = {'agents': agents, 'skills': skills, 'rollbacks': rollbacks(cat)}
    updates = update_info if update_info is not None else s.get('updates')
    if updates:
        data['updates'] = _live_updates(updates, cat)
    return data


def _live_updates(report, cat):
    """Drop entries that no longer describe the current copy (deleted, or forked into mine/)."""
    items = [x for x in report.get('items') or []
             if x['name'] in cat and x.get('origin', cat[x['name']]['origin']) == cat[x['name']]['origin']]
    return {**report, 'items': items, 'counts': _update_counts(items)}


@locked
def save_update_report(report, names=None):
    """Save a report. With `names` it only covers those skills, so merge it into the last one."""
    s = load_state()
    prev = s.get('updates')
    if names is not None and prev:
        covered = set(names) | {x['name'] for x in report['items']}
        items = report['items'] + [x for x in prev.get('items') or [] if x['name'] not in covered]
        report = {**report, 'checked_at': prev.get('checked_at') or report['checked_at'],
                  'items': items, 'counts': _update_counts(items)}
    s['updates'] = report
    save_state(s)
    return report


def _with_pack_mates(names):
    """Updating one skill of a git pack pulls the whole pack, so its siblings need a recheck too."""
    cat = catalog()
    packs = {cat[n]['pack'] for n in names if n in cat and cat[n]['origin'] == 'vendor' and cat[n]['pack']}
    return sorted(set(names) | {n for n, v in cat.items() if v['origin'] == 'vendor' and v['pack'] in packs})


@locked
def apply_changes(changes):
    """Apply [{agent, skill, on}] in one go: validate everything first, then sync once."""
    if not isinstance(changes, list) or not changes:
        raise ValueError('没有要应用的更改')
    s, cat, agents = load_state(), catalog(), get_agents()
    scans, blocked = {}, []
    for c in changes:
        a, n, on = (c.get('agent'), c.get('skill'), c.get('on')) if isinstance(c, dict) else (None, None, None)
        if a not in agents or not isinstance(on, bool):
            raise ValueError('无效的更改')
        if n not in cat:
            raise ValueError(f'找不到 skill: {n}')
        if a not in scans:
            scans[a] = scan(a)
        if on and scans[a].get(n) == 'builtin':
            raise ValueError(f'{agents[a][0]} 已经内置了同名的 {n}，不能再开启')
        if on and scans[a].get(n) in ('native', 'external'):
            blocked.append(f'{agents[a][0]} / {n}')
    if blocked:
        raise ValueError('这些位置已有原生目录或外部软链，请先改为仓库软链：' + '、'.join(blocked))
    for c in changes:
        cur = set(s['agents'].get(c['agent'], []))
        (cur.add if c['on'] else cur.discard)(c['skill'])
        s['agents'][c['agent']] = sorted(cur)
    return sync(s)


# Only pages served by this process know the token, so other sites cannot send writes.
TOKEN = secrets.token_urlsafe(32)
LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1'}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype='application/json'):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype + '; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Frame-Options', 'DENY')
        self.end_headers()
        self.wfile.write(data)

    def rejected(self, write=False):
        """Refuse DNS-rebinding hosts, cross-site requests, and writes without the page token."""
        host = self.headers.get('Host') or ''
        try:
            local = urllib.parse.urlsplit('//' + host).hostname in LOOPBACK_HOSTS
        except ValueError:
            local = False
        origin = self.headers.get('Origin')
        cross = ((origin is not None and origin != f'http://{host}')
                 or (self.path != '/' and self.headers.get('Sec-Fetch-Site') in ('cross-site', 'same-site')))
        if not local or cross:
            self.send(403, {'error': '拒绝来自其他网站的请求'})
            return True
        if write and not secrets.compare_digest(
                (self.headers.get('X-Skillctl-Token') or '').encode(), TOKEN.encode()):
            self.send(403, {'error': '页面已过期，请刷新后重试'})
            return True
        return False

    def do_GET(self):
        if self.rejected():
            return
        if self.path == '/':
            page = open(PANEL, 'rb').read().replace(b'__SKILLCTL_TOKEN__', TOKEN.encode())
            self.send(200, page, 'text/html')
        elif self.path == '/api/data':
            plan = takeover_pending()
            if plan:   # first run: nothing moves until the user has seen the list
                self.send(200, {**api_data(), 'takeover': plan})
                return
            try:
                with state_lock(wait=1):
                    sync()
            except BusyError:
                pass   # a long update is running: show the current state without syncing
            except Exception as e:
                self.send(500, {'error': str(e)})
                return
            self.send(200, api_data())
        elif self.path == '/api/trash':
            self.send(200, {'items': trash_items()})
        elif self.path == '/api/doctor':
            self.send(200, doctor_report())
        elif self.path == '/api/adopt':
            self.send(200, {'groups': adopt_plan()})
        else:
            self.send(404, {'error': 'not found'})

    def do_POST(self):
        if self.rejected(write=True):
            return
        path = self.path.split('?', 1)[0]
        try:
            length = int(self.headers.get('Content-Length', 0) or 0)
            plan = takeover_pending()
            if plan:
                raw = self.rfile.read(min(length, MAX_UPLOAD_BYTES))   # always: closing on unread data cuts off the answer
                if path != '/api/takeover':
                    raise BusyError('请先刷新页面，确认第一次整理的清单')
                body = json.loads(raw or b'{}')
                if sorted(body.get('names') or []) != sorted(m['name'] for m in plan['moves']):
                    raise ValueError('清单刚刚变了，请重新看一遍再确认')
                self.send(200, {'log': sync()})
                return
            if path == '/api/install/preview-upload':
                if length <= 0:
                    raise InstallError('上传内容为空')
                if length > MAX_UPLOAD_BYTES:
                    raise InstallError('上传内容超过 50 MB 上限')
                raw = self.rfile.read(length)
                ctype = (self.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
                if ctype == 'application/json':
                    body = json.loads(raw or b'{}')
                    result = preview_upload_files(body.get('files'), body.get('token'))
                else:
                    fname = urllib.parse.unquote(self.headers.get('X-Filename') or 'upload.zip')
                    tok = (self.headers.get('X-Preview-Token') or '').strip() or None
                    result = preview_upload_zip(raw, fname, tok)
                self.send(200, result)
                return

            if length > MAX_UPLOAD_BYTES:
                raise InstallError('请求体超过大小限制')
            body = json.loads(self.rfile.read(length) or b'{}')
            if path == '/api/install/preview-github':
                self.send(200, preview_github_install(body.get('url') or ''))
            elif path == '/api/install/commit':
                res = commit_install(
                    body.get('token') or '',
                    body.get('origin') or 'vendor',
                    body.get('pack') or '',
                    body.get('enableAgents') or [],
                    body.get('items') or [],
                )
                self.send(200, res)
            elif path == '/api/install/cancel':
                cancel_install_preview(body.get('token') or '')
                self.send(200, {'ok': True})
            elif path == '/api/apply':  # {changes: [{agent, skill, on}]}
                log = apply_changes(body.get('changes'))
                self.send(200, {'log': log, 'data': api_data()})
            elif path == '/api/delete':  # {skills: [...]}
                names = body.get('skills') or []
                log = remove_skills(names)
                self.send(200, {'log': log, 'data': api_data()})
            elif path == '/api/outdated':  # optional {skills: [...]}
                names = body.get('skills') or None
                report = save_update_report(outdated(names), names)
                self.send(200, {'report': report, 'data': api_data(report)})
            elif path == '/api/update':  # {skills: [...] } or {all: true}
                names = body.get('skills') or None
                if body.get('all'):
                    names = None
                scope = _with_pack_mates(names) if names else None
                result = update_skills(names, rev=body.get('rev') or None)
                report = save_update_report(outdated(scope), scope)
                self.send(200, {'log': result['log'], 'updated': result.get('updated', []),
                                'removed': result.get('removed', []),
                                'data': api_data(report)})
            elif path == '/api/update/rollback':  # {id}: one of the `rollbacks` in the data
                log = roll_back(body.get('id') or '')
                self.send(200, {'log': log, 'data': api_data()})
            elif path == '/api/update/preview':  # {name}
                self.send(200, preview_update(body.get('name') or ''))
            elif path == '/api/trash/restore':  # {id}
                log = restore_trash(body.get('id') or '')
                self.send(200, {'log': log, 'items': trash_items(), 'data': api_data()})
            elif path == '/api/trash/empty':  # {}: everything, {id}: one item, {days}: only the older ones
                if 'id' in body:
                    empty_trash(item_id=str(body['id']))
                elif 'days' in body:
                    empty_trash(days=body['days'])
                else:
                    empty_trash()
                self.send(200, {'items': trash_items()})
            elif path == '/api/backup/status':  # {fetch}
                self.send(200, backup_status(bool(body.get('fetch'))))
            elif path == '/api/backup/connect':  # {url, acceptUnknown}
                self.send(200, backup_connect(body.get('url'), bool(body.get('acceptUnknown'))))
            elif path == '/api/backup/run':  # {choices: {unit: here|there}, rev}
                res = backup_run(body.get('choices'), body.get('rev'), reviewed=True)
                self.send(200, {**res, 'data': api_data()})
            elif path == '/api/backup/keep-edits':  # {key}: a repository of somebody else with changes in it
                keep_edits(body.get('key'))
                self.send(200, {'plan': backup_status(False), 'data': api_data()})
            elif path == '/api/backup/secret':  # {path, do: send|skip|ask}
                self.send(200, backup_secret(body.get('path'), body.get('do')))
            elif path == '/api/backup/disconnect':
                backup_disconnect()
                self.send(200, {'connected': False})
            elif path == '/api/fork':  # {name}
                name = (body.get('name') or '').strip()
                cat = catalog()
                if name not in cat:
                    raise ValueError(f'找不到 skill: {name}')
                if cat[name]['origin'] == 'mine':
                    raise ValueError(f'{name} 已经在 mine/ 中')
                if os.path.exists(f'{MINE}/{name}'):
                    raise ValueError(f'mine/{name} 已存在')
                try:
                    log = fork_skill(name)
                except SystemExit as e:   # changed by someone else since the checks above
                    raise ValueError(str(e))
                self.send(200, {'log': log, 'data': api_data()})
            elif path == '/api/skill':  # {name, version}: what it says
                self.send(200, read_skill(body.get('name'), body.get('version')))
            elif path == '/api/note':  # {name, note}: an empty note removes it
                set_note(body.get('name'), body.get('note'))
                self.send(200, {'data': api_data()})
            elif path == '/api/pack':
                out = pack(body['agent'])
                _show_in_files(out)
                self.send(200, {'path': out})
            elif path in ('/api/sync', '/api/takeover'):   # the latter only if it was confirmed twice
                log = sync()
                self.send(200, {'log': log, 'data': api_data(), 'doctor': doctor_report()})
            elif path == '/api/adopt/diff':  # {name, a, b}: two versions of one skill
                self.send(200, adopt_diff(body.get('name'), body.get('a'), body.get('b')))
            elif path == '/api/adopt/repo':  # {url}: which loose skills are from this repository?
                self.send(200, adopt_repo_plan(body.get('url') or ''))
            elif path == '/api/adopt/repo/diff':  # {token, name}
                self.send(200, adopt_repo_diff(body.get('token') or '', body.get('name')))
            elif path == '/api/adopt/repo/take':  # {token, names}
                res = adopt_from_repo(body.get('token') or '', body.get('names'))
                self.send(200, {**res, 'data': api_data(), 'doctor': doctor_report()})
            elif path == '/api/adopt':  # {items: [{name, version, to}]}
                res = adopt(body.get('items'))
                self.send(200, {**res, 'data': api_data(), 'doctor': doctor_report()})
            elif path == '/api/doctor/fix':
                self.send(200, fix_doctor_issue(body))
            else:
                self.send(404, {'error': 'not found'})
        except BusyError as e:
            self.send(409, {'error': str(e)})
        except (InstallError, ValueError) as e:
            self.send(400, {'error': str(e)})
        except Exception as e:
            self.send(500, {'error': str(e)})


class Server(ThreadingHTTPServer):
    # On Windows this option would let a second skillctl silently share the port
    allow_reuse_address = not IS_WIN

    def server_bind(self):
        # HTTPServer also looks up this machine's DNS name, which can stall startup for half a minute
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def _shell_environment():
    """A Mac app does not get what your shell sets up: where git and npx are, or which proxy leads to GitHub."""
    mark = secrets.token_hex(8)
    code = f'import json, os; print("{mark}" + json.dumps(dict(os.environ)) + "{mark}")'
    cmd = [os.environ.get('SHELL') or '/bin/zsh', '-ilc', f'{shlex.quote(sys.executable)} -I -c {shlex.quote(code)}']
    try:
        out = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=6, start_new_session=True).stdout
    except subprocess.TimeoutExpired as e:   # something that the shell started goes on running
        out = e.stdout or b''
    except OSError:
        out = b''
    try:
        found = json.loads(out.split(mark.encode())[1])
    except (IndexError, ValueError):
        found = {}
    os.environ.update({k: v for k, v in found.items() if k not in ('PWD', 'OLDPWD', 'SHLVL', '_')})
    path = os.environ.get('PATH', '').split(os.pathsep)
    path += [p for p in ('/opt/homebrew/bin', '/usr/local/bin', f'{H}/.local/bin') if p not in path]
    os.environ['PATH'] = os.pathsep.join(path)


def _stop_with_app(stdin):
    """The Mac app holds our stdin open. When it is gone, even by a crash, finish what is being done and stop."""
    while os.read(stdin, 1024):
        pass
    _BACKUP_LOCK.acquire(timeout=600)
    _STATE_LOCK.acquire(timeout=600)
    os._exit(0)


def ui():
    app = '--app' in sys.argv   # started by the Mac app (mac/main.swift), which shows the panel in a window of its own
    if app:
        stdin = os.dup(0)
        os.dup2(os.open(os.devnull, os.O_RDONLY), 0)   # git and npx must not wait for an answer there
        threading.Thread(target=_stop_with_app, args=(stdin,), daemon=True).start()
        _shell_environment()
    for port in (APP_PORT, 0) if app else (PORT,):
        try:
            srv = Server(('127.0.0.1', port), Handler)
            break
        except OSError:
            if not app:
                sys.exit(f'端口 {PORT} 已被占用。如果 skillctl 已经在运行，直接打开 http://127.0.0.1:{PORT} 即可')
    url = f'http://127.0.0.1:{srv.server_port}'
    print(f'Skill 管理面板: {url}' + ('' if app else '   (Ctrl+C 退出)'), flush=True)
    if not app and '--no-open' not in sys.argv:
        _open_url(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def _print_outdated(report):
    c = report['counts']
    print(f"检查于 {report['checked_at']}  ·  "
          f"可更新 {c['outdated']} · 已下架 {c.get('removed', 0)} · "
          f"最新 {c['current']} · 跳过 {c['skip']} · 错误 {c['error']}")
    for x in report['items']:
        if x['status'] == 'current' and '--all' not in sys.argv:
            continue
        mark = {'outdated': '↑', 'removed': '×', 'current': '✓', 'skip': '·', 'error': '✗'}.get(x['status'], '?')
        print(f"  {mark} {x['name']:<36} {x['status']:<9} {x['via']:<4}  {x['detail']}")


def _confirm_takeover(yes):
    """The first command that changes something says what will be moved, and waits for a yes."""
    plan = takeover_pending()
    if not plan:
        return
    print('第一次使用，先确认要整理哪些 skill。现在还没有改动任何文件。')
    for title, rows in (
        (f'\n会搬进 ~/skill-sources 的 {len(plan["moves"])} 个（原处留快捷方式，工具照常能用）：',
         [f'{m["from"]}  ->  {m["to"]}' + ('（已有同名的，旧的那份进回收站）' if m['replaces'] else '') for m in plan['moves']]),
        (f'\n会清掉的 {len(plan["dead"])} 条失效快捷方式：', [f'{x["path"]}  ->  {x["target"]}' for x in plan['dead']]),
        ('\n注意：下面这些的源文件夹不见了。如果是临时移走的，请先放回去再继续：', [x['target'] for x in plan['lost']]),
        ('\n留在原处不动，以后可以到面板的「待处理」页收进来：', [x['path'] for x in plan['stays']]),
    ):
        if rows:
            print(title, *(f'  {r}' for r in dict.fromkeys(rows)), sep='\n')
    print()
    if yes:
        return
    if not sys.stdin or not sys.stdin.isatty():
        sys.exit('确认没问题后，加上 --yes 再运行一次')
    if input('继续吗？[y/N] ').strip().lower() not in ('y', 'yes'):
        sys.exit('已取消，没有改动任何文件')


def main():
    if IS_WIN:   # when redirected, the legacy code page cannot print every character
        for stream in (sys.stdout, sys.stderr):
            if stream and stream.encoding.lower() != 'utf-8':   # not isatty(): NUL claims to be a terminal
                stream.reconfigure(encoding='utf-8', errors='replace')
    yes = '--yes' in sys.argv
    sys.argv = [a for a in sys.argv if a != '--yes']
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'ui'
    if cmd in ('sync', 'update', 'backup') or (cmd in ('fork', 'rm', 'rollback') and len(sys.argv) > 2):
        _confirm_takeover(yes)
    if cmd == 'ui':
        ui()
    elif cmd == 'sync':
        print('\n'.join(sync()) or '已是最新')
    elif cmd == 'outdated':
        names = [a for a in sys.argv[2:] if not a.startswith('-')] or None
        report = outdated(names)
        if not takeover_pending():
            save_update_report(report, names)
        _print_outdated(report)
        c = report['counts']
        sys.exit(0 if c['outdated'] == 0 and c.get('removed', 0) == 0 and c['error'] == 0 else 1)
    elif cmd == 'update':
        names = [a for a in sys.argv[2:] if not a.startswith('-')] or None
        result = update_skills(names)
        print('\n'.join(result['log']))
        if result.get('updated'):
            print(f"\n已更新: {', '.join(result['updated'])}")
        if result.get('removed'):
            print(f"已删除下架: {', '.join(result['removed'])}")
        if result.get('updated') or result.get('removed'):
            save_update_report(outdated())
        c = (result.get('report') or {}).get('counts') or {}
        ok = bool(result.get('updated') or result.get('removed')
                  or not (c.get('outdated') or c.get('removed') or c.get('error')))
        sys.exit(0 if ok else 1)
    elif cmd == 'rollback':
        can = rollbacks()
        if len(sys.argv) < 3:
            print('\n'.join(f'{x["title"]:<36} 更新于 {x["at"]}' for x in can) or '没有可以换回的旧版')
            return
        hit = next((x for x in can if sys.argv[2] in (x['title'], *x['names'])), None)
        try:
            print('\n'.join(roll_back(hit['id'] if hit else '')))
        except ValueError as e:
            sys.exit(str(e))
    elif cmd == 'backup':
        try:
            if len(sys.argv) > 2:
                r = backup_connect(sys.argv[2])
                if r.get('confirmUnknown'):
                    sys.exit('无法确认这个仓库是不是私有的。请先确认，再到面板的「同步」页连接')
                print(f'已连接 {r["url"]}')
            elif not _backup_cfg():
                sys.exit('还没有连接同步仓库。第一次请加上地址：skillctl backup https://github.com/你的用户名/my-skills')
            r = backup_run()
        except ValueError as e:
            sys.exit(str(e))
        if not r['done']:
            sys.exit('这些 skill 两台电脑都改过，请到面板的「同步」页选择保留哪一份：\n  '
                     + '\n  '.join(c['key'] for c in r['plan']['conflicts']))
        where = lambda f: f'{f["path"]} 第 {f["found"][0]["line"]} 行，像{f["found"][0]["kind"]}'
        held, leaked = r['plan']['held'], r['plan']['leaked']
        done = r['log'] + [f'✗ {e}' for e in r['errors']]
        print('\n'.join(done) or (f'已上传 {r["sent"]} 处改动' if r['sent'] else '没有新的改动' if held else '两边已经一致'))
        if held:
            print(f'\n有 {len(held)} 个 skill 里好像有密钥，先没上传。请到面板的「同步」页处理：\n  '
                  + '\n  '.join(where(f) for x in held for f in x['files']))
        for x in r['plan']['edited']:
            print(f'\n{x["key"]} 里有你直接改过的内容，不会同步到其他电脑。请到面板的「同步」页看怎么处理')
        if leaked:
            print('\n这些像密钥的内容已经在同步仓库里了。如果是真的，请到对应的网站作废，再换一个新的：\n  ' + '\n  '.join(map(where, leaked)))
        sys.exit(1 if r['errors'] or held else 0)
    elif cmd == 'doctor':
        issues = doctor()
        print('\n'.join(issues) if issues else '✓ 没有问题')
    elif cmd == 'ls':
        s = load_state()
        agents, cat = get_agents(), catalog()
        wanted = [sys.argv[2]] if len(sys.argv) > 2 else list(agents)
        for a in wanted:
            label, d = agents[a]
            loc = f' ({_tilde(d)})' if d else ''
            print(f'== {label}{loc} ({len(s["agents"].get(a, []))})')
            print('  ' + ', '.join(n if n in cat else f'{n}（源不见了）' for n in s['agents'].get(a, [])))
    elif cmd == 'fork' and len(sys.argv) > 2:
        for name in sys.argv[2:]:
            print('\n'.join(fork_skill(name)))
    elif cmd == 'rm' and len(sys.argv) > 2:
        for name in sys.argv[2:]:
            print('\n'.join(remove(name)))
    elif cmd == 'pack':
        print(pack(sys.argv[2]))
    else:
        print(__doc__)


if __name__ == '__main__':
    try:
        main()
    except BusyError as e:
        sys.exit(str(e))
