"""Locate the method reached through a public Go type alias in a frozen target build."""

from functools import lru_cache
import json
from pathlib import Path
import subprocess
import tempfile

from plan9_assembly_files import checkout_environment
from plan9_resources import go_declaration
from plan9_workspace import WorkspaceError


def checked(argv, *, env, cwd, data=None):
    try:
        run = subprocess.run(argv, cwd=cwd, env=env, input=data, capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceError(f'Cannot inspect the target method set with {argv[0]}: {exc}') from exc
    if run.returncode:
        raise WorkspaceError(run.stderr.strip() or 'Go could not resolve the method identity')
    return run.stdout


@lru_cache(maxsize=32)
def method_owner(ws, base, file, symbol, go, goos, tags, settings):
    receiver, method = symbol.split('.')
    with tempfile.TemporaryDirectory(prefix='entry-owner-', dir=ws.root) as temp:
        tree = ws.tree(base) if ws.git('cat-file', '-t', base) == 'tree' else ws.commit_tree(base)
        checkout = ws.checkout(tree, Path(temp) / 'source')
        cwd = (checkout / file).parent
        env = {**ws.env, **dict(settings), 'GOOS': goos, 'GOARCH': 'arm64',
               'GOTOOLCHAIN': 'local', 'GOPROXY': 'off', 'GOSUMDB': 'off'}
        if 'GOROOT' not in dict(settings):
            env.pop('GOROOT', None)
        env['GOROOT'] = checked([go, 'env', 'GOROOT'], env=env, cwd=cwd).strip()
        env = checkout_environment(env, ws, checkout, cwd)
        flags = ['-tags=' + ','.join(tags)] if tags else []
        stream = checked([go, 'list', '-deps', '-export', '-json', *flags, '.'], env=env, cwd=cwd)
        decoder = json.JSONDecoder()
        packages = {}
        index = 0
        while index < len(stream):
            pkg, index = decoder.raw_decode(stream, index)
            packages[pkg['ImportPath']] = pkg
            while index < len(stream) and stream[index].isspace():
                index += 1
        public = next((pkg for pkg in packages.values() if Path(pkg['Dir']) == cwd), None)
        if not public or Path(file).name not in public.get('GoFiles', []) + public.get('CgoFiles', []):
            raise WorkspaceError(f'The target Go build does not select the public entry source {file}')
        query = {'Package': public['ImportPath'], 'Receiver': receiver, 'Method': method,
                 'Exports': {p: row['Export'] for p, row in packages.items() if row.get('Export')}}
        host = {k: v for k, v in ws.env.items() if k not in {'GOOS', 'GOARCH', 'GOEXPERIMENT'}}
        host.update(GOROOT=env['GOROOT'], GO111MODULE='off', GOENV='off', GOWORK='off',
                    GOTOOLCHAIN='local', GOPROXY='off', CGO_ENABLED='0', GOFLAGS='')
        helper = Path(__file__).with_name('plan9_method_owner.go')
        package, actual = json.loads(checked([go, 'run', str(helper)], env=host, cwd=temp, data=json.dumps(query)))
        owner = packages[package]
        directory = Path(owner['Dir'])
        if not directory.is_relative_to(checkout):
            raise WorkspaceError(f'The method owner {package}.{actual} is outside the delivery tree')
        for name in owner.get('GoFiles', []) + owner.get('CgoFiles', []):
            path = directory / name
            try:
                line, _ = go_declaration(path.read_text(), actual)
            except WorkspaceError:
                continue
            return path.relative_to(checkout).as_posix(), actual, package, line
        raise WorkspaceError(f'No selected Go method body for {package}.{actual} in the frozen target build')


def locate_method(ws, base, file, symbol, ctx):
    return method_owner(ws, base, file, symbol, ctx['go'], ctx['goos'], tuple(ctx['tags']),
                        tuple(sorted(ctx.get('env', {}).items())))


def verify_location(ws, base, row, original, alias, context):
    symbol, file, name = row['symbol'], row['file'], row['entry']
    if alias:
        if not context or locate_method(ws, base, original, alias, context)[:2] != (file, symbol):
            raise WorkspaceError(f'The target Go method set must bind {name} to {file} {symbol}')
        return
    source = ws.git_bytes('cat-file', 'blob', f'{base}:{original}').decode()
    try:
        go_declaration(source, symbol)
    except WorkspaceError as exc:
        if '.' not in symbol:
            go_declaration(source, symbol, external=True)
        elif context:
            real, method, package, line = locate_method(ws, base, original, symbol, context)
            raise WorkspaceError(f'{name} executes {package}.{method} at {real}:{line}. '
                                 f'Use file={real} and symbol={method} for the business entry and first_entry. '
                                 f'Keep entry={name} and use source_file={original} to attest its public method') from exc
        else:
            raise
