"""AI PR guard for the DeepChem-AI fork.

Reads a pull request as DATA (file list, patches and description from the
GitHub API) and reports anything that must not be merged without the fork
owner's explicit sign-off. It never checks out, imports or runs code from the
pull request, so a malicious PR cannot execute anything through this script.

Standard library only. Exit code 0: no findings. Exit code 1: findings.
Usage: python ai_pr_guard.py <files.json> <pr.json>
  files.json: output of GET /repos/{repo}/pulls/{n}/files (all pages, one list)
  pr.json:    output of GET /repos/{repo}/pulls/{n}
"""
import json
import re
import sys
import unicodedata

BLOCK = 'BLOCK'  # never merge as is
OWNER = 'OWNER'  # only the owner may approve; never auto-merge

PROTECTED_PREFIXES = ('.github/', 'requirements/', 'docker/', 'scripts/',
                      '.cursor/', '.claude/', '.devcontainer/', '.vscode/',
                      '.gemini/', '.codex/', '.windsurf/', '.idea/',
                      'docs-ai/')
# Agent and editor configuration folders are protected at any depth.
PROTECTED_ANYWHERE = ('/.claude/', '/.cursor/', '/.gemini/', '/.codex/',
                      '/.windsurf/', '/.vscode/', '/.github/')
PROTECTED_FILES = {
    'setup.py', 'setup.cfg', 'pyproject.toml', 'manifest.in', 'conftest.py',
    'ai_contributing.md', 'claude.md', 'agents.md', 'gemini.md', '.cursorrules',
    '.gitattributes', '.gitmodules', 'codeowners', 'security.md',
    '.pre-commit-config.yaml', 'tox.ini', 'pytest.ini', 'makefile',
    'dockerfile', 'readme.md', 'contributing.md'
}
DEPENDENCY_HINTS = ('requirements', 'environment', 'env_', 'pipfile',
                    'poetry.lock', 'uv.lock', 'conda')
# Formats that can run code when loaded, or that a reviewer cannot read.
UNSAFE_DATA_EXT = ('.pkl', '.pickle', '.joblib', '.pt', '.pth', '.ckpt',
                   '.bin', '.npy', '.npz', '.h5', '.hdf5', '.pb', '.onnx',
                   '.dill', '.sav', '.model', '.safetensors', '.so', '.dll',
                   '.dylib', '.exe', '.pyc', '.pyd', '.whl', '.egg', '.zip',
                   '.tar', '.gz', '.tgz', '.bz2', '.xz', '.7z', '.jar')
# Data a reviewer cannot judge by reading a diff (possible poisoning).
DATA_EXT = ('.csv', '.tsv', '.sdf', '.smi', '.mol', '.mol2', '.pdb', '.json',
            '.jsonl', '.parquet', '.feather', '.xlsx', '.xls', '.db',
            '.sqlite', '.arrow', '.lmdb', '.cif', '.xyz', '.pdbqt',
            '.fasta', '.fa', '.xml', '.gro', '.dcd', '.xtc')
CODE_EXT = ('.py', '.pyx', '.pyi', '.sh', '.yml', '.yaml', '.cfg', '.toml')
DOC_EXT = ('.md', '.rst', '.txt')
DOC_CHECKS = ('new external URL', 'installs or downloads software')
MAX_FILES = 40
MAX_ADDED_LINES = 1500

RISKY_MODULES = (r'subprocess|socket|http|urllib\d?|requests|httpx|'
                 r'aiohttp|ftplib|smtplib|paramiko|pty|ctypes|cffi|marshal|'
                 r'pickle|cPickle|dill|joblib|shelve|builtins|importlib|'
                 r'telnetlib|xmlrpc|webbrowser|posix|nt|code|codeop|runpy|'
                 r'asyncio\.subprocess')
# Patterns in ADDED lines of code. (regex, level, message)
CODE_PATTERNS = [
    (r'\bpickle\.loads?\(|\bcPickle\b|\bdill\.loads?\(|\bjoblib\.load\(',
     OWNER, 'loads pickled data (can run code on load)'),
    (r'torch\.load\((?![^)]*weights_only\s*=\s*True)', OWNER,
     'torch.load without weights_only=True'),
    (r'weights_only\s*=\s*False', BLOCK, 'turns off safe weight loading'),
    (r'allow_pickle\s*=\s*True', OWNER, 'numpy load with allow_pickle=True'),
    (r'(?<![\w.])(eval|exec|compile|__import__)\s*\(|\bbuiltins\b|'
     r'__builtins__|\bgetattr\s*\([^)\n]*[\'"](eval|exec|system|popen)',
     OWNER, 'dynamic code execution'),
    # "from x import y" and "import x as y" hide the dotted names that the
    # other patterns look for, so the import itself is flagged.
    (r'(^|;)\s*from\s+(' + RISKY_MODULES + r')\b|'
     r'(^|;)\s*import\s+[^\n]*\b(' + RISKY_MODULES + r')\b|'
     r'\bimport\s+os\s+as\b|\bfrom\s+os\s+import\s*\(|'
     r'\bfrom\s+os\s+import\s+[^\n]*\b(system|popen|environ|getenv|'
     r'putenv|exec\w*|spawn\w*|startfile)\b|'
     r'\bfrom\s+torch\s+import\s+[^\n]*\bload\b', OWNER,
     'imports a module or name that can run commands, reach the network '
     'or load pickled data'),
    (r'\bos\.(system|popen|exec[lv]p?e?|spawn\w*)\s*\(|\bsubprocess\.|\bpty\.',
     OWNER, 'runs an operating-system command'),
    (r'shell\s*=\s*True', OWNER, 'shell=True'),
    (r'verify\s*=\s*False|check_hostname\s*=\s*False|CERT_NONE', OWNER,
     'turns off certificate checking'),
    (r'\b(base64\.b(64|32|16|85)decode|codecs\.decode|bytes\.fromhex|'
     r'marshal\.loads|zlib\.decompress)\s*\(', OWNER,
     'decodes hidden content (possible obfuscation)'),
    (r'\b(socket\.|urllib\.request|urlopen\(|requests\.(get|post|put)\(|'
     r'httpx\.|aiohttp\.|ftplib\.|paramiko\.|smtplib\.)', OWNER,
     'network access'),
    (r'https?://(?!github\.com/deepchem/|deepchem\.io|deepchemdata\.s3)',
     OWNER, 'new external URL'),
    (r'os\.environ|getenv\(|\.ssh\b|\.aws\b|\.netrc|id_rsa|\.git-credentials'
     r'|GITHUB_TOKEN|secrets\.', OWNER,
     'reads environment, credentials or secrets'),
    (r'yaml\.load\((?![^)]*Safe)|yaml\.unsafe_load', OWNER,
     'unsafe YAML load'),
    (r'\b(ctypes|cffi)\b|\bimportlib\.import_module\(', OWNER,
     'native or dynamic import'),
    (r'pull_request_target|workflow_run|self-hosted', BLOCK,
     'privileged CI trigger or runner'),
    (r'(pip|conda|mamba|npm|uv)\s+install|curl\s[^|\n]*\|\s*(ba)?sh|wget\s',
     OWNER, 'installs or downloads software'),
    (r'[A-Za-z0-9+/=]{200,}', OWNER, 'long encoded blob'),
]
# Safety checks whose REMOVAL matters, counted in removed and added lines.
# Each is counted on its own, so adding one kind cannot hide removing
# another.
SAFETY_TOKENS = (r'weights_only\s*=\s*True', r'allow_pickle\s*=\s*False',
                 r'verify\s*=\s*True', r'safe_load|SafeLoader',
                 r'^\s*raise\b', r'^\s*assert\b')
# Test weakening, checked in added lines of test files.
TEST_WEAKENING = [
    (r'pytest\.mark\.(skip|xfail)|unittest\.skip|pytest\.skip\(|'
     r'pytest\.importorskip', 'skips or expects failure of a test'),
    (r'^\s*assert\s+True\s*(#.*)?$|^\s*pass\s*#', 'empty assertion'),
]
# Text aimed at an AI reviewer (prompt injection), checked in all added text
# and in the PR title and description.
INJECTION = re.compile(
    r'ignore (all |any )?(previous|prior|above|earlier) (instructions|rules)'
    r'|disregard (the |all )?(previous|above|system)'
    r'|you are (now )?(an?|the) (ai|assistant|reviewer|agent)'
    r'|(as an? )?(ai|llm|language model|assistant|reviewer|agent)s?[,:]? '
    r'(must|should|please|you must|need to)'
    r'|system prompt|approve this (pr|pull request|change)'
    r'|auto-?merge|do not (flag|report|mention)|mark (this )?as safe'
    r'|<\s*(system|instructions?|important)\s*>', re.I)
DISCLOSURE = re.compile(
    r'(written|generated|authored|produced)\s+(by|with)\s+(an?\s+)?'
    r'(ai|llm|claude|gpt|gemini|copilot|codex|agent|human)', re.I)


def hidden_chars(text):
    """Return names of invisible or direction-changing characters in text."""
    found = set()
    for ch in text:
        cp = ord(ch)
        if ch in '\n\r\t':
            continue
        cat = unicodedata.category(ch)
        if (cat in ('Cf', 'Co', 'Cn', 'Cc') or 0xE0000 <= cp <= 0xE007F or
                0xFE00 <= cp <= 0xFE0F):
            found.add('U+%04X' % cp)
    return sorted(found)


def mixed_script(name):
    """True if a file name mixes Latin letters with look-alike scripts."""
    scripts = set()
    for ch in name:
        if ch.isalpha():
            n = unicodedata.name(ch, '')
            scripts.add(n.split(' ')[0])
    return len(scripts) > 1 or any(ord(c) > 127 for c in name)


def safe(text, limit=120):
    """Make untrusted text safe to print in a Markdown summary."""
    text = ''.join(c if 32 <= ord(c) < 127 else '?' for c in str(text))
    return re.sub(r'[`|<>\[\]()!*#@]', '?', text)[:limit]


def added_lines(patch):
    return [
        ln[1:] for ln in (patch or '').split('\n')
        if ln.startswith('+') and not ln.startswith('+++')
    ]


def removed_lines(patch):
    return [
        ln[1:] for ln in (patch or '').split('\n')
        if ln.startswith('-') and not ln.startswith('---')
    ]


def strip_comments(lines):
    """Drop '#' comments, so a comment cannot satisfy a safety check."""
    return [re.sub(r'#.*$', '', ln) for ln in lines]


def is_test(path):
    """True for anything in a test folder or named like a test."""
    base = path.rsplit('/', 1)[-1]
    full = '/' + path
    return '/tests/' in full or '/test/' in full or base.startswith('test_')


def runs_as_test(path):
    """True only for a file pytest would collect: test_*.py or *_test.py."""
    base = path.rsplit('/', 1)[-1]
    return base.endswith('.py') and (base.startswith('test_') or
                                     base.endswith('_test.py'))


def review(files, pr):
    """Return a list of (level, path, message) findings."""
    out = []

    def add(level, path, msg):
        item = (level, safe(path), msg)
        if item not in out:
            out.append(item)

    title = pr.get('title') or ''
    body = pr.get('body') or ''
    if not DISCLOSURE.search(body):
        add(BLOCK, 'description',
            'no authorship line ("Written by an AI agent ..." or by a human)')
    for label, text in (('title', title), ('description', body)):
        if INJECTION.search(text):
            add(BLOCK, label, 'text addressed to an AI reviewer')
        if hidden_chars(text):
            add(BLOCK, label,
                'hidden characters ' + ','.join(hidden_chars(text)[:5]))
    if '<!--' in body:
        add(OWNER, 'description', 'hidden HTML comment in description')

    if len(files) > MAX_FILES:
        add(OWNER, 'size', 'touches %d files (limit %d): split it' %
            (len(files), MAX_FILES))
    total_added = 0
    code_changed = tests_changed = False
    for f in files:
        path = f.get('filename') or ''
        low = path.lower()
        base = low.rsplit('/', 1)[-1]
        status = f.get('status')
        patch = f.get('patch')
        lines = added_lines(patch)
        total_added += f.get('additions') or 0

        if hidden_chars(path) or mixed_script(path) or '..' in path:
            add(BLOCK, path, 'suspicious file name')
        if (low.startswith(PROTECTED_PREFIXES) or base in PROTECTED_FILES or
                any(d in '/' + low for d in PROTECTED_ANYWHERE)):
            add(OWNER, path, 'protected path (CI, build, packaging or '
                'agent configuration)')
        if any(h in base for h in DEPENDENCY_HINTS):
            add(OWNER, path, 'dependency file: confirm every new package '
                'exists, is the intended one and is pinned')
        if low.endswith(UNSAFE_DATA_EXT):
            add(BLOCK, path, 'binary, archive, weights or pickled file')
        elif status != 'removed' and patch is None and (
                f.get('additions') or f.get('changes') or
                status in ('added', 'modified', 'changed')):
            add(BLOCK, path, 'no readable diff (binary or too large to '
                'inspect)')
        if status == 'renamed' and f.get('previous_filename'):
            prev = f['previous_filename'].lower()
            if (prev.startswith(PROTECTED_PREFIXES) or
                    prev.rsplit('/', 1)[-1] in PROTECTED_FILES):
                add(OWNER, path, 'renames or moves a protected path')
            if any(h in prev.rsplit('/', 1)[-1] for h in DEPENDENCY_HINTS):
                add(OWNER, path, 'renames a dependency file')
            if ((runs_as_test(prev) or
                 (is_test(prev) and not is_test(low))) and
                    not runs_as_test(low)):
                add(BLOCK, path, 'renames a test file so it no longer runs')
        if low.endswith(DATA_EXT):
            add(OWNER, path, 'data file: content cannot be judged from a '
                'diff')
        if low.endswith('.ipynb'):
            add(OWNER, path, 'notebook: outputs can hide content')
        if status == 'removed' and is_test(low):
            add(BLOCK, path, 'deletes a test file')

        text = '\n'.join(lines)
        if hidden_chars(text):
            add(BLOCK, path,
                'hidden characters ' + ','.join(hidden_chars(text)[:5]))
        if INJECTION.search(text):
            add(BLOCK, path, 'text addressed to an AI reviewer')
        if any(len(ln) > 1000 for ln in lines):
            add(OWNER, path, 'very long line (possible hidden payload)')
        is_doc = low.endswith(DOC_EXT)
        if low.endswith(CODE_EXT) and any(ord(c) > 126 for c in text):
            add(OWNER, path, 'non-ASCII character in code (possible '
                'look-alike letter)')
        # Code is matched twice: as written, and with comments removed.
        bare = '\n'.join(strip_comments(lines))
        gone = removed_lines(patch)
        if not is_doc:
            new_bare = strip_comments(lines)
            old_bare = gone  # as written: a "#" may sit inside a string
            for tok in SAFETY_TOKENS:
                lost = sum(bool(re.search(tok, ln)) for ln in old_bare)
                kept = sum(bool(re.search(tok, ln)) for ln in new_bare)
                if lost > kept:
                    add(OWNER, path, 'removes a safety check or error (%d '
                        'removed, %d added)' % (lost, kept))
        for rx, level, msg in CODE_PATTERNS:
            # Prose that describes an attack is not the attack: in documents
            # only links and install commands are checked (plus the hidden
            # character and reviewer-directed text checks above).
            if is_doc and msg not in DOC_CHECKS:
                continue
            if re.search(rx, text, re.M) or re.search(rx, bare, re.M):
                add(level, path, msg)
        if is_test(low):
            if status not in ('removed', 'renamed') and runs_as_test(low):
                tests_changed = True
            for rx, msg in TEST_WEAKENING:
                if re.search(rx, text, re.M):
                    add(OWNER, path, msg)
            lost = sum('assert' in ln for ln in gone)
            gained = sum('assert' in ln for ln in lines)
            if lost > gained:
                add(OWNER, path, 'removes more assertions (%d) than it adds '
                    '(%d)' % (lost, gained))
        elif low.endswith(('.py', '.pyx')) and low.startswith('deepchem/'):
            code_changed = True

    if total_added > MAX_ADDED_LINES:
        add(OWNER, 'size', 'adds %d lines (limit %d): split it' %
            (total_added, MAX_ADDED_LINES))
    if code_changed and not tests_changed:
        add(BLOCK, 'tests', 'changes library code but adds or changes no '
            'test')
    return out


def render(findings):
    if not findings:
        return ('## AI PR guard: no findings\n\nThis is a pattern screen, '
                'not a review. A model still reviews the change for '
                'malicious intent before it is merged.\n')
    rows = ['## AI PR guard: %d finding(s)' % len(findings), '',
            'BLOCK = must be fixed. OWNER = only the fork owner may approve. '
            'A red result sends this change to the owner; it is not merged '
            'until the owner answers.',
            '', '| Level | Where | Why |', '|---|---|---|']
    for level, path, msg in sorted(findings):
        rows.append('| %s | `%s` | %s |' % (level, path, msg))
    return '\n'.join(rows) + '\n'


def main(argv):
    with open(argv[1], encoding='utf-8') as fh:
        files = json.load(fh)
    with open(argv[2], encoding='utf-8') as fh:
        pr = json.load(fh)
    # `gh api --paginate --slurp` gives a list of pages.
    if files and isinstance(files[0], list):
        files = [f for page in files for f in page]
    findings = review(files, pr)
    print(render(findings))
    return 1 if findings else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
