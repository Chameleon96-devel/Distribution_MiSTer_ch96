#!/usr/bin/env python3
#
# build_db.py - base de datos del Downloader de MiSTer para la Chameleon96
#
# Genera db.json.zip con db_id "distribution_mister": en la SD de la ch96,
# downloader.ini apunta [distribution_mister] a este fichero, así que el
# Downloader oficial (Scripts/update.sh) instala desde aquí en vez de desde
# MiSTer-devel/Distribution_MiSTer:
#
#   - cores: sources.ini, el último releases/<core>_AAAAMMDD_ch96.rbf de cada
#     repo (también vale el formato antiguo <core>_ch96_AAAAMMDD.rbf)
#   - arcades (secciones Arcade-*): el .rbf a _Arcade/cores/ sin "Arcade-" y
#     los releases/*.mra del mismo commit a _Arcade/
#   - ficheros de apoyo de los cores (ROMs de arranque...) y scripts de MiSTer
#     copiados de la base de datos oficial: campo "oficial" de cada core y
#     sección [oficial] de sources.ini
#   - menu.rbf
#   - MiSTer: system.json (lo escribe tools/build_release.sh)
#   - linux:  linux.json  (paquete release_ch96: kernel, U-Boot y linux.img)
#
# Los .rbf no se copian: la URL apunta al repositorio de origen, fijada al
# commit (raw.githubusercontent.com/<repo>/<sha>/releases/<fichero>).
#
# Uso: tools/build_db.py [--out db.json.zip] [--db-url URL]
#
# Solo usa git y la biblioteca estándar de Python (sin API de GitHub).
#
# Autor: Shaeon (Carlos Palmero)

import argparse
import configparser
import difflib
import fnmatch
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_ID = 'distribution_mister'
DEFAULT_DB_URL = 'https://raw.githubusercontent.com/shaeon/Distribution_MiSTer_ch96/main/db.json.zip'
OFFICIAL_SECTION = 'oficial'
OFFICIAL_DB_URL = 'https://raw.githubusercontent.com/MiSTer-devel/Distribution_MiSTer/main/db.json.zip'
# Fecha del .rbf: Core_20261120_ch96.rbf (actual) o Core_ch96_20261117.rbf (antiguo)
DATE_RE = re.compile(r'_(\d{8})(_ch96)?\.rbf$', re.IGNORECASE)


# El Downloader borra de la SD lo que desaparece de la base de datos. Por eso,
# si algo falla en una sección (falta un fichero, no responde el repositorio...)
# se conserva lo que se publicó la última vez de esa sección y las demás se
# actualizan. Para quitar un core se borra su sección de sources.ini.
#
# Sin estos ficheros no se publica nunca: sin update.sh ya no se puede actualizar.
REQUIRED = ('Scripts/update.sh', 'MiSTer', 'menu.rbf')
RETRIES = 4


# Tiempo máximo esperando en reintentos, entre todos: con GitHub caído no tiene
# sentido esperar en cada core.
MAX_WAIT = 120
_waited = 0

os.environ['GIT_TERMINAL_PROMPT'] = '0'  # un repositorio borrado no pide usuario


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def retry(func, what):
    """Repite lo que falla por la red, esperando cada vez un poco más."""
    global _waited
    for i in range(1, RETRIES + 1):
        try:
            return func()
        except Exception as e:
            if i == RETRIES or _waited >= MAX_WAIT:
                raise
            log(f'  {what}: {error_text(e)}; reintento {i}/{RETRIES - 1}')
            time.sleep(5 * i)
            _waited += 5 * i


def error_text(e):
    err = getattr(e, 'stderr', None)
    return f'{e} {err.decode(errors="replace").strip()}' if err else str(e)


def git(*args, cwd=None):
    return subprocess.run(['git', *args], cwd=cwd, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


_broken = {}  # repositorios que ya han fallado: no se reintentan


def clone(repo, branch, work):
    """Clon sin blobs (solo se bajan los ficheros que se leen). Devuelve (dir, sha)."""
    dest = os.path.join(work, repo.replace('/', '__') + '__' + (branch or 'HEAD'))
    if dest in _broken:
        raise _broken[dest]
    if not os.path.isdir(dest):
        cmd = ['clone', '-q', '--depth', '1', '--filter=blob:none', '--no-checkout']
        if branch:
            cmd += ['-b', branch]
        try:
            retry(lambda: git(*cmd, f'https://github.com/{repo}.git', dest), repo)
        except Exception:
            _broken[dest] = RuntimeError(f'no se puede clonar {repo}'
                                         + (f' (rama {branch})' if branch else ''))
            raise _broken[dest]
    return dest, git('rev-parse', 'HEAD', cwd=dest).decode().strip()


def show(dest, path):
    """Contenido de un fichero del repositorio (git baja el blob en ese momento)."""
    if not git('ls-tree', 'HEAD', '--', path, cwd=dest).strip():
        raise RuntimeError(f'no existe {path} en el repositorio')
    return retry(lambda: git('show', f'HEAD:{path}', cwd=dest), path)


def copy_repo_files(repo, branch, lines, work, files, folders, extra_tags=()):
    """Ficheros sueltos de un repositorio, fijados a su último commit. Cada
    línea es "ruta/en/el/repo -> ruta/en/la/SD". Devuelve las que fallan:
    [(destino, error)]."""
    failed = []
    for line in lines:
        if '->' not in line:
            failed.append((None, f'"{line}": falta "origen -> destino"'))
            continue
        src, dst = (x.strip() for x in line.split('->', 1))
        try:
            dest_dir, sha = clone(repo, branch, work)
            data = show(dest_dir, src)
        except Exception as e:
            failed.append((dst, error_text(e)))
            continue
        files[dst] = {'hash': hashlib.md5(data).hexdigest(), 'size': len(data),
                      'url': raw_url(repo, sha, src)}
        # ROM de arranque: si cada uno tiene la suya, no se pisa.
        if re.match(r'games/.*/boot\d*\.rom$', dst, re.IGNORECASE):
            files[dst]['overwrite'] = False
        if dst.startswith('Scripts/'):
            add_tags(files[dst], ['scripts', tag_name(os.path.basename(dst).rsplit('.', 1)[0])])
        add_tags(files[dst], extra_tags)
        if '/' in dst:
            add_folders(dst.rsplit('/', 1)[0], folders,
                        ['scripts'] if dst.startswith('Scripts/') else None)
        log(f'  {dst:45s} <- {repo}@{sha[:7]} {src}')
    return failed


def latest_release(repo, branch, pattern, work):
    """Clona sin blobs, elige el .rbf más reciente y devuelve (sha, ruta, bytes)."""
    dest, sha = clone(repo, branch, work)
    names = git('ls-tree', '--name-only', 'HEAD', 'releases/', cwd=dest).decode().split('\n')
    names = [os.path.basename(n) for n in names if n]
    pats = pattern.lower().split()
    cands = [n for n in names
             if any(fnmatch.fnmatch(n.lower(), p) for p in pats) and DATE_RE.search(n)]
    if not cands:
        raise RuntimeError(f'{repo}: no hay releases/{pattern}')
    # La fecha manda; a igualdad de fecha, el formato nuevo (_ch96 al final)
    best = max(cands, key=lambda n: (DATE_RE.search(n).group(1),
                                     bool(DATE_RE.search(n).group(2)), n))
    data = show(dest, f'releases/{best}')
    return sha, f'releases/{best}', data, dest


def raw_url(repo, sha, path):
    return f'https://raw.githubusercontent.com/{repo}/{sha}/{urllib.parse.quote(path)}'


def default_pattern(section):
    """Los dos formatos de nombre de los .rbf de la ch96."""
    return f'{section}_*_ch96.rbf {section}_ch96_*.rbf'


def is_arcade(section):
    return section.lower().startswith('arcade-')


def install_name(section, filename):
    """Deja el _ch96 al final, detrás de la fecha, para que se vea en la SD que
    el core es de la Chameleon96. El menú de MiSTer corta el nombre en el
    primer "_20", así que sigue mostrando "TS2068" con su fecha, y el <rbf> de
    los .mra busca "<nombre>_", así que también lo encuentra:
         TS2068_20261120_ch96.rbf -> TS2068_20261120_ch96.rbf
    El formato antiguo pasa el _ch96 al final (delante de la fecha el menú lo
    mostraría como parte del nombre: "TS2068_ch96"):
         TS2068_ch96_20261117.rbf -> TS2068_20261117_ch96.rbf
    En los arcades quita el "Arcade-", como la distribución oficial, porque
    el <rbf> de los .mra busca el core por ese nombre:
         Arcade-Galaga_20261120_ch96.rbf -> Galaga_20261120_ch96.rbf"""
    name = re.sub(r'_ch96_(\d{8})\.rbf$', r'_\1_ch96.rbf', filename, flags=re.IGNORECASE)
    if is_arcade(section):
        name = re.sub(r'^arcade-', '', name, flags=re.IGNORECASE)
    return name


# Etiquetas para los filtros del Downloader ("filter =" en downloader.ini). Se
# usan los mismos nombres que la distribución oficial, para que valgan los
# mismos filtros que en MiSTer.
CATEGORY_TAGS = {
    '_Computer': ['computercores'],
    '_Console': ['consolecores'],
    '_Other': ['othercores'],
    '_Utility': ['utility'],
    '_Unstable': ['unstable'],  # cores en desarrollo (no está en la oficial)
    '_Arcade': ['arcadecores'],
    '_Arcade/cores': ['arcadecores'],
}


def tag_name(text):
    """ "Amstrad-PCW" -> "amstradpcw", como los nombres de la oficial."""
    return re.sub(r'[^a-z0-9]', '', text.lower())


def add_tags(entry, tags):
    for t in tags:
        if t and t not in entry.setdefault('tags', []):
            entry['tags'].append(t)


def add_folders(path, folders, tags=None):
    """Crea la carpeta y sus padres. Las carpetas de categoría (_Computer...)
    llevan sus etiquetas, como en la oficial."""
    parts = path.split('/')
    for i in range(1, len(parts) + 1):
        sub = '/'.join(parts[:i])
        entry = folders.setdefault(sub, {})
        add_tags(entry, CATEGORY_TAGS.get(sub, []))
        if sub == path and tags:
            add_tags(entry, tags)


def copy_mras(repo, sha, clone, patterns, folder, files, folders, name_tag=''):
    """Los .mra de releases/ del repositorio del core, a <folder>/ (los
    arcades: _Arcade/). Se toman del mismo commit que el .rbf."""
    names = git('ls-tree', '--name-only', 'HEAD', 'releases/', cwd=clone).decode().split('\n')
    names = sorted(os.path.basename(n) for n in names if n)
    mras = [n for n in names if any(fnmatch.fnmatchcase(n, p) for p in patterns)]
    if not mras:
        raise RuntimeError(f'{repo}: no hay releases/{" ".join(patterns)}')
    add_folders(folder, folders)
    for n in mras:
        data = show(clone, f'releases/{n}')
        dest = f'{folder}/{n}'
        files[dest] = {'hash': hashlib.md5(data).hexdigest(), 'size': len(data),
                       'url': raw_url(repo, sha, f'releases/{n}')}
        # Las de la oficial (pantalla, controles...); si no está, las básicas
        add_tags(files[dest], official_tags(dest) or ['arcadecores', 'mra', name_tag])
        log(f'  {dest:45s} <- {repo}@{sha[:7]}')


def ini_list(value):
    """Una entrada por línea (las rutas pueden llevar espacios: "games/Amstrad PCW/*")."""
    return [l.strip() for l in (value or '').splitlines() if l.strip()]


_official = None


def official_db():
    """Base de datos oficial de MiSTer. Si no se puede descargar, build() pone
    en su lugar la nuestra anterior, que lleva todo lo que se copió de ella."""
    global _official
    if _official is None:
        def download():
            with urllib.request.urlopen(OFFICIAL_DB_URL, timeout=60) as r:
                z = zipfile.ZipFile(io.BytesIO(r.read()))
            return json.loads(z.read(z.namelist()[0]))
        _official = retry(download, 'base de datos oficial')
    return _official


def official_tags(path, kind='files'):
    """Etiquetas (por nombre) de una entrada de la base de datos oficial."""
    official = official_db()
    names = {v: k for k, v in official.get('tag_dictionary', {}).items()}
    desc = official.get(kind, {}).get(path) or {}
    return [names.get(t, t) if isinstance(t, int) else t for t in desc.get('tags', [])]


def previous_tags(prev, desc):
    """Etiquetas (por nombre) de una entrada de la base de datos anterior. De
    los alias ("computer" = "computercores") se queda solo el de la oficial."""
    current = official_db().get('tag_dictionary', {})
    names = {v: k for k, v in current.items()}
    tags = []
    for name, num in prev.get('tag_dictionary', {}).items():
        if num in desc.get('tags', []):
            name = names[current[name]] if name in current else name
            if name not in tags:
                tags.append(name)
    return tags


def keep_previous(prev, paths, files, folders):
    """Conserva entradas de la base de datos anterior. Sus URL están fijadas a
    un commit, así que valen aunque el fichero ya no esté en la rama."""
    kept = []
    for path in paths:
        desc = prev.get('files', {}).get(path)
        if desc is None or path in files:
            continue
        files[path] = {k: v for k, v in desc.items() if k != 'tags'}
        add_tags(files[path], previous_tags(prev, desc))
        parts = path.split('/')[:-1]
        for i in range(1, len(parts) + 1):
            sub = '/'.join(parts[:i])
            add_folders(sub, folders, previous_tags(prev, prev.get('folders', {}).get(sub, {})))
        log(f'  {path:45s} <- base de datos anterior')
        kept.append(path)
    return kept


def previous_core(prev, section, pattern):
    """El .rbf de una sección en la base de datos anterior, esté en la carpeta
    que esté (en la SD va sin "Arcade-" y con el _ch96 al final)."""
    pats = pattern.lower().split()
    found = []
    for path in prev.get('files', {}):
        name = os.path.basename(path).lower()
        if is_arcade(section):
            name = 'arcade-' + name
        old_name = re.sub(r'_(\d{8})_ch96\.rbf$', r'_ch96_\1.rbf', name)
        if '/' in path and DATE_RE.search(name) and any(
                fnmatch.fnmatch(n, p) for n in (name, old_name) for p in pats):
            found.append(path)
    return found


def copy_official(patterns, files, folders, prev=None):
    """Copia entradas tal cual de la base de datos oficial de MiSTer: scripts
    que no dependen de la placa (wifi.sh, samba_on.sh...) y ficheros de apoyo
    de los cores (games/AO486/boot0.rom...). Admite comodines. La URL queda
    fijada al commit de Distribution_MiSTer que anuncia la base de datos
    oficial.

    Si la oficial quita un fichero que ya se había publicado, se conserva la
    entrada anterior. Devuelve (los que se conservan así, los patrones que no
    están ni en la oficial ni en la anterior)."""
    official = official_db()
    prev = prev or {}
    kept, missing = [], []
    base = official.get('base_files_url', '')
    for pat in patterns:
        paths = sorted(p for p in official['files'] if fnmatch.fnmatchcase(p, pat))
        old = sorted(p for p, d in prev.get('files', {}).items()
                     if fnmatch.fnmatchcase(p, pat) and p not in official['files']
                     and '/MiSTer-devel/Distribution_MiSTer/' in d.get('url', ''))
        kept += keep_previous(prev, old, files, folders)
        if not paths and not old:
            missing.append(pat)
        for path in paths:
            desc = official['files'][path]
            files[path] = {'hash': desc['hash'], 'size': desc['size'],
                           'url': desc.get('url') or base + urllib.parse.quote(path)}
            # ROMs que el usuario puede haber cambiado por la suya: el
            # Downloader no las pisa si la entrada lleva "overwrite": false.
            if 'overwrite' in desc:
                files[path]['overwrite'] = desc['overwrite']
            add_tags(files[path], official_tags(path))
            parts = path.split('/')[:-1]
            for i in range(1, len(parts) + 1):
                sub = '/'.join(parts[:i])
                add_folders(sub, folders, official_tags(sub, 'folders'))
            log(f'  {path:45s} <- MiSTer-devel/Distribution_MiSTer')
    return kept, missing


def load_json(name):
    path = os.path.join(ROOT, name)
    if not os.path.isfile(path):
        return None
    with open(path) as f:
        return json.load(f)


# Claves que entiende cada sección de sources.ini.
SECTION_KEYS = ('repo', 'branch', 'pattern', 'folder', 'oficial', 'ficheros',
                'tags', 'target', 'mra', 'mra_folder')
OFFICIAL_KEYS = ('files',)


def build(db_url, prev=None):
    cfg = configparser.ConfigParser(inline_comment_prefixes=(';', '#'))
    cfg.optionxform = str
    with open(os.path.join(ROOT, 'sources.ini')) as f:
        cfg.read_file(f)

    prev = prev or {}
    files, folders = {}, {}
    errors = []

    def failed(section, reason, paths):
        """Algo ha fallado: se conserva lo que hubiera publicado."""
        kept = keep_previous(prev, paths, files, folders)
        errors.append(f'[{section}] {reason}'
                      + (f'; se conserva lo publicado: {", ".join(kept)}' if kept else ''))

    def official_files(section, patterns):
        kept, missing = copy_official(patterns, files, folders, prev)
        if kept:
            errors.append(f'[{section}] ya no están en la oficial; se conserva lo '
                          f'publicado: {", ".join(kept)}')
        for pat in missing:
            errors.append(f'[{section}] {pat} no está en la base de datos oficial')

    global _official
    try:
        official_db()
    except Exception as e:
        if not prev:
            raise
        _official = prev
        errors.append(f'no se puede descargar la base de datos oficial ({error_text(e)}); '
                      'se conserva lo que ya se había copiado de ella')

    with tempfile.TemporaryDirectory() as work:
        for section in cfg.sections():
            s = cfg[section]
            # Una clave mal escrita (p. ej. "official" por "oficial") no da error
            # en configparser y se ignora sin más: se avisa.
            known = OFFICIAL_KEYS if section == OFFICIAL_SECTION else SECTION_KEYS
            for key in s:
                if key not in known:
                    near = difflib.get_close_matches(key, known, 1)
                    errors.append(f'[{section}] clave desconocida "{key}"'
                                  + (f' (¿"{near[0]}"?)' if near else '') + ': se ignora')
            if section == OFFICIAL_SECTION:
                official_files(section, ini_list(s.get('files')))
                continue
            repo = s.get('repo')
            if not repo:
                failed(section, 'sin repo',
                       previous_core(prev, section, s.get('pattern', default_pattern(section))))
                continue
            if s.get('ficheros'):
                for dst, reason in copy_repo_files(
                        repo, s.get('branch'), ini_list(s.get('ficheros')),
                        work, files, folders, s.get('tags', '').split()):
                    failed(section, reason, [dst])
                if not s.get('pattern'):
                    continue  # solo ficheros, sin core
            pattern = s.get('pattern', default_pattern(section))
            target = s.get('target')
            mra = s.get('mra', '*.mra' if is_arcade(section) else '')
            old_core = [target] if target else previous_core(prev, section, pattern)
            # Los .mra del mismo repositorio del que salió el .rbf publicado
            old_files = prev.get('files', {})
            old_repos = {'/'.join(old_files[p]['url'].split('/')[3:5])
                         for p in old_core if p in old_files}
            old_mras = [p for p, d in old_files.items() if p.endswith('.mra')
                        and '/'.join(d.get('url', '').split('/')[3:5]) in old_repos]
            if s.get('oficial'):
                official_files(section, ini_list(s.get('oficial')))
            try:
                sha, path, data, clone_dir = latest_release(repo, s.get('branch'), pattern, work)
            except Exception as e:
                failed(section, error_text(e),
                       old_core + (old_mras if mra.strip() else []))
                continue

            name_tag = tag_name(section)  # "Arcade-Galaga" -> "arcadegalaga", como en la oficial
            if target:
                dest = target
                tags = ['cores', 'essential', name_tag] if target == 'menu.rbf' else [name_tag]
            else:
                default = '_Arcade/cores' if is_arcade(section) else '_Computer'
                folder = s.get('folder', default).strip('/')
                dest = f'{folder}/{install_name(section, os.path.basename(path))}'
                add_folders(folder, folders, ['cores'])
                tags = CATEGORY_TAGS.get(folder, []) + ['cores', name_tag]
                if is_arcade(section):
                    tags.append('arcaderbfsonly')

            entry = {
                'hash': hashlib.md5(data).hexdigest(),
                'size': len(data),
                'url': raw_url(repo, sha, path),
            }
            if dest == 'menu.rbf':
                entry.update({'path': 'system', 'reboot': True})
            add_tags(entry, tags + s.get('tags', '').split())
            files[dest] = entry
            log(f'  {dest:45s} <- {repo}@{sha[:7]} {path}')

            if mra.strip():
                try:
                    copy_mras(repo, sha, clone_dir, mra.split(),
                              s.get('mra_folder', '_Arcade').strip('/'), files, folders,
                              name_tag)
                except Exception as e:
                    failed(section, error_text(e), old_mras)

    system = load_json('system.json')
    if system and system.get('MiSTer'):
        m = system['MiSTer']
        files['MiSTer'] = {
            'hash': m['hash'], 'size': m['size'], 'url': m['url'],
            'path': 'system', 'reboot': True,
            'backup': '.MiSTer.old', 'tmp': 'MiSTer.new',
            'tags': ['essential', 'misterfirmware'],
        }
        log(f'  {"MiSTer":45s} <- {m["url"]}')

    # Etiquetas por número, con su diccionario (como la oficial: ocupa menos)
    names = sorted({t for e in list(files.values()) + list(folders.values())
                    for t in e.get('tags', [])})
    tag_dictionary = {t: i for i, t in enumerate(names)}
    for e in list(files.values()) + list(folders.values()):
        if 'tags' in e:
            e['tags'] = [tag_dictionary[t] for t in e['tags']]
    # Alias de la oficial: "computer" = "computercores", "arcade" = "arcadecores"...
    official = official_db().get('tag_dictionary', {})
    by_num = {}
    for name, num in official.items():
        by_num.setdefault(num, []).append(name)
    for name in names:
        for alias in by_num.get(official.get(name), []):
            tag_dictionary.setdefault(alias, tag_dictionary[name])
    tag_dictionary = dict(sorted(tag_dictionary.items()))

    db = {
        'v': 1,
        'db_id': DB_ID,
        'db_url': db_url,
        'timestamp': 0,
        'files': dict(sorted(files.items())),
        'folders': dict(sorted(folders.items())),
        'tag_dictionary': tag_dictionary,
    }

    linux = load_json('linux.json')
    if linux:
        db['linux'] = {k: linux[k] for k in ('hash', 'size', 'url', 'version')}
        log(f'  {"linux " + linux["version"]:45s} <- {linux["url"]}')

    return db, errors


def read_previous(out):
    try:
        with zipfile.ZipFile(out) as z:
            return json.loads(z.read('db.json'))
    except Exception:
        return None


def report(level, messages):
    """Al log y, en GitHub Actions, como avisos en la página de la ejecución."""
    for m in messages:
        log(('ERROR: ' if level == 'error' else 'AVISO: ') + m)
        if os.environ.get('GITHUB_ACTIONS'):
            m = m.replace('%', '%25').replace('\r', '').replace('\n', ' ')
            print(f'::{level} title=Base de datos::{m}', flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default=os.path.join(ROOT, 'db.json.zip'))
    ap.add_argument('--db-url', default=DEFAULT_DB_URL)
    args = ap.parse_args()

    prev = read_previous(args.out)
    db, errors = build(args.db_url, prev)
    report('warning', errors)
    fatal = [f'falta {f}' for f in REQUIRED if f not in db['files']]
    if prev is None and errors:
        fatal.append('hay avisos y no se puede leer la base de datos anterior')
    if fatal:
        report('error', fatal)
        log('No se publica nada: se queda la base de datos anterior.')
        return 1

    # Mismo contenido -> mismo fichero (sin commits vacíos cada vez que corre)
    if prev is not None:
        prev_ts = prev.get('timestamp', 0)
        prev['timestamp'] = 0
        if prev == db:
            log('Sin cambios.')
            return 0
    db['timestamp'] = int(time.time())

    data = json.dumps(db, indent=1, ensure_ascii=False).encode()
    tmp = args.out + '.tmp'
    with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as z:
        info = zipfile.ZipInfo('db.json', date_time=(2020, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        z.writestr(info, data)
    os.replace(tmp, args.out)
    log(f'Escrito {args.out} ({len(db["files"])} ficheros)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
