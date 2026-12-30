#!/usr/bin/env python3
"""Generate .github/workflows/coverage.yml from curl's own CI workflows.

usage: generate.py <curl source dir>

Takes every job configuration in curl's CI that runs tests, builds it with
gcov instrumentation, runs the same tests and hands the result to one merge
job. Needs PyYAML.
"""

import os
import re
import subprocess
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

OPT = '-O0 -g'
COV = '--coverage -fprofile-update=atomic'
JOB_TIMEOUT = 150
TEST_TIMEOUT = 100

# Steps that only print, check or build things the tests do not need
DROP_STEPS = {
    'configure log', 'curl_config.h', 'libcurl.pc, curl-config',
    'libcurl.pc, curl-config, cmake_install.cmake',
    'single-use function check', 'curl install', 'randcurl', 'test-linter',
    'build examples', 'disk space used', 'run tests (valgrind)',
    'install Fil-C', 'cache libressl (filc)', 'build libressl (filc)',
    'cache nghttp2 (filc)', 'build nghttp2 (filc)', 'install Intel compilers',
    'cache openssl (thread sanitizer)', 'build openssl (thread sanitizer)',
}

labels = []


class Loader(yaml.SafeLoader):
    """Like GitHub, leave '5.83', '2_7_2' and 'on' alone"""


Loader.yaml_implicit_resolvers = {}
Loader.add_implicit_resolver(
    'tag:yaml.org,2002:bool', re.compile(r'^(?:true|false)$'), list('tf'))
Loader.add_implicit_resolver(
    'tag:yaml.org,2002:int', re.compile(r'^[1-9][0-9]*$'), list('123456789'))


class Dumper(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True


def _str(dumper, data):
    style = '|' if '\n' in data else None
    return dumper.represent_scalar('tag:yaml.org,2002:str', data, style=style)


Dumper.add_representer(str, _str)


def load(curl, name):
    with open(os.path.join(curl, '.github/workflows', name),
              encoding='utf-8') as f:
        return yaml.load(f, Loader=Loader)


def read(name):
    with open(os.path.join(HERE, name), encoding='utf-8') as f:
        return f.read()


def label(prefix, *parts):
    text = '-'.join(p for p in parts if p).lower().replace('!', 'no-')
    text = re.sub(r'[^a-z0-9.]+', '-', text).strip('-')
    base = name = f'{prefix}-{text}'
    n = 2
    while name in labels:
        name = f'{base}-{n}'
        n += 1
    labels.append(name)
    return name


def clean_options(text):
    """Drop the options that get in the way of an instrumented build."""
    text = text.replace('-DCURL_WERROR=ON', '-DCURL_WERROR=OFF')
    text = re.sub(r' *--enable-werror\b', '', text)
    text = re.sub(r' *-DCURL_GCC_ANALYZER=ON\b', '', text)
    text = re.sub(r' *-DCURL_LTO=ON\b', '', text)
    return text


def step_named(job, name):
    return next(s for s in job['steps'] if s.get('name') == name)


def is_checkout(step):
    return step.get('uses', '').startswith('actions/checkout@')


def add_env(step, **values):
    """Append flags to environment variables of a step."""
    env = step.setdefault('env', {})
    for key, value in values.items():
        env[key] = f'{env[key]} {value}' if env.get(key) else value


def prepare(job, env, needs=None, tests=('run tests',), pytest=()):
    """The changes all jobs have in common."""
    job['needs'] = ['prepare'] + (needs or [])
    job['timeout-minutes'] = JOB_TIMEOUT
    job.pop('cache-mode', None)
    job['env'] = {**env, **job.get('env', {})}
    if 'strategy' in job:
        job['strategy']['fail-fast'] = False

    steps = [s for s in job['steps'] if s.get('name') not in DROP_STEPS]
    for step in steps:
        step.pop('timeout-minutes', None)
        if is_checkout(step):
            step['name'] = 'checkout curl'
            step['with'] = {
                'repository': '${{ needs.prepare.outputs.repository }}',
                'ref': '${{ needs.prepare.outputs.sha }}',
                'persist-credentials': False,
            }
        if 'uses' in step and step['uses'].startswith('$/'):
            step['uses'] = './' + step['uses'][2:]
        if 'run' in step:
            step['run'] = clean_options(step['run'])
        # A failing test must not lose the coverage of the others
        if step.get('name') in tests or step.get('name') in pytest:
            step['id'] = 'tests' if step['name'] in tests else 'pytest'
            step['continue-on-error'] = True
            step['timeout-minutes'] = TEST_TIMEOUT
    # The actions used come from the curl tree, so it has to be there first
    if any(s.get('uses', '').startswith('./') for s in steps):
        steps.sort(key=lambda s: not is_checkout(s))
    job['steps'] = steps


def collect(job, matrix_label, prefix='', shell=None, bld=None, pytest=False):
    """Add the steps that extract and upload the coverage data."""
    step = {
        'name': 'collect coverage',
        'id': 'collect',
        'if': "${{ !cancelled() && steps.tests.outcome != 'skipped' }}",
        'env': {
            'COV_LABEL': matrix_label,
            'COV_TESTS': '${{ steps.tests.outcome }}',
            'COV_PYTEST': '${{ steps.pytest.outcome }}' if pytest else '',
        },
        'run': prefix + read('collect.sh'),
    }
    if pytest:
        step['if'] = ("${{ !cancelled() && (steps.tests.outcome != 'skipped'"
                      " || steps.pytest.outcome != 'skipped') }}")
    if bld:
        step['env']['COV_BLD'] = bld
    if shell:
        step['shell'] = shell
    job['steps'] += [step, {
        'name': 'upload coverage',
        'if': "${{ !cancelled() && steps.collect.outcome == 'success' }}",
        'uses': UPLOAD,
        'with': {
            'name': f'cov-{matrix_label}',
            'path': 'cov.txt.gz',
            'if-no-files-found': 'error',
            'retention-days': 30,
        },
    }]


def runs_tests(entry):
    steps = entry.get('install_steps', '')
    if 'skipall' in steps:
        return False
    return 'skiprun' not in steps or 'pytest' in steps


def windows_runs_tests(entry):
    return entry['tflags'] not in ('skipall', 'skiprun')


def unix_matrix(job, prefix, keep):
    entries = []
    for e in job['strategy']['matrix']['build']:
        if not runs_tests(e) or not keep(e):
            continue
        e['name'] = re.sub(r' (valgrind|\+analyzer|\+examples|LTO)\b', '',
                           e['name'])
        for key in ('generate', 'configure'):
            if key in e:
                e[key] = clean_options(e[key])
        # Passed as an argument, CFLAGS would replace the coverage flags
        m = re.search(r'\bCFLAGS=(\S+) *', e.get('configure', ''))
        if m:
            e['configure'] = e['configure'].replace(m.group(0), '')
            e['CFLAGS'] = f"{e.get('CFLAGS', '')} {m.group(1)}".strip()
        packages = e.get('install_packages', '').split()
        packages = [p for p in packages if p != 'valgrind']
        if 'clang' in packages:
            packages.append('llvm')  # for llvm-cov
        if packages:
            e['install_packages'] = ' '.join(packages)
        else:
            e.pop('install_packages', None)
        e['cov'] = label(prefix, 'cm' if 'generate' in e else 'am',
                         e['name'], e.get('compiler', ''))
        entries.append(e)
    job['strategy']['matrix']['build'] = entries


def linux(curl):
    wf = load(curl, 'linux.yml')
    job = wf['jobs']['linux']
    # distcheck.yml runs the tests of these two from a release tarball
    job['strategy']['matrix']['build'] += [
        {'name': '!ssl distcheck', 'configure': '--without-ssl'},
        {'name': '!ssl distcheck debug',
         'configure': '--without-ssl --enable-debug'},
    ]
    unix_matrix(job, 'linux', lambda e: not re.search(
        r'sanitizer|Fil-C|IntelC|clang-tidy', e['name']))
    prepare(job, wf['env'], pytest=('run pytest',))
    add_env(step_named(job, 'configure'), CFLAGS=f'{OPT} {COV}',
            LDFLAGS='--coverage')
    collect(job, '${{ matrix.build.cov }}', pytest=True)
    return {'linux': job}


def http3(curl):
    wf = load(curl, 'http3-linux.yml')
    cache = wf['jobs']['build-cache']
    cache['name'] = 'HTTP/3 caches ${{ matrix.image }}'
    cache['env'] = wf['env']
    cache['needs'] = ['prepare']
    checkout = next(s for s in wf['jobs']['linux']['steps'] if is_checkout(s))
    cache['steps'].insert(0, dict(checkout))
    prepare(cache, wf['env'])

    job = wf['jobs']['linux']
    unix_matrix(job, 'http3', lambda e: True)
    job['name'] = 'HTTP/3 ' + job['name']
    prepare(job, wf['env'], ['http3-cache'],
            pytest=('run pytest (event based)',))
    prereqs = step_named(job, 'install prereqs')
    prereqs['with']['apt'] = prereqs['with']['apt'].replace(' valgrind', '')
    add_env(step_named(job, 'configure'), CFLAGS=f'{OPT} {COV}',
            LDFLAGS='--coverage')
    collect(job, '${{ matrix.build.cov }}', pytest=True)
    return {'http3-cache': cache, 'http3': job}


def linux_old(curl):
    wf = load(curl, 'linux-old.yml')
    job = wf['jobs']['cmake-autotools']
    job['name'] = 'Debian stretch'
    steps = []
    for step in job['steps']:
        name = step.get('name', '')
        if name.startswith('AM '):
            break
        if (name.startswith('CM build-only') or name in (
                'CM configure log', 'CM curl_config.h', 'CM install',
                'CM build examples')):
            continue
        steps.append(step)
    job['steps'] = steps
    # GCC 6 does not know -fprofile-update
    prepare(job, wf['env'], tests=('CM run tests',))
    add_env(step_named(job, 'CM configure (out-of-tree, zstd, gssapi)'),
            CFLAGS=f'{OPT} --coverage', LDFLAGS='--coverage')
    collect(job, label('linux-old', 'cm debian-stretch'), bld='bld-oldie')
    return {'linux-old': job}


def macos(curl):
    wf = load(curl, 'macos.yml')
    job = wf['jobs']['macos']
    unix_matrix(job, 'macos', lambda e: True)
    job['name'] = 'macOS ' + job['name']
    prepare(job, wf['env'], pytest=('run pytest',))
    add_env(step_named(job, 'configure'), CFLAGS=f'{OPT} {COV}')
    job['env']['LDFLAGS'] += ' --coverage'
    collect(job, '${{ matrix.build.cov }}', pytest=True)
    return {'macos': job}


def windows(curl):
    wf = load(curl, 'windows.yml')
    cache = wf['jobs']['build-cache']
    cache['name'] = 'Windows caches'
    cache['strategy']['matrix']['image'] = ['windows-2022']
    prepare(cache, wf['env'])
    out = {'windows-cache': cache}

    for name, job in wf['jobs'].items():
        if name not in ('cygwin', 'msys2', 'mingw-w64-standalone-downloads'):
            continue
        prefix = ''
        entries = [e for e in job['strategy']['matrix']['include']
                   if windows_runs_tests(e)]
        for e in entries:
            e['name'] = e['name'].replace(' +analyzer', '')
            e['config'] = clean_options(e['config'])
            e['cov'] = label('windows', name.split('-')[0],
                             e.get('sys', ''), e['name'])
        job['strategy']['matrix']['include'] = entries
        prepare(job, wf['env'], ['windows-cache'])
        configure = step_named(job, 'configure')
        if name == 'cygwin':
            prefix = 'PATH=/usr/bin\n'
            add_env(configure, CFLAGS=f'{OPT} {COV}', LDFLAGS='--coverage')
        elif name == 'msys2':
            # The cmake builds take their flags from CPPFLAGS only
            add_env(configure, CPPFLAGS=COV, CFLAGS=OPT, LDFLAGS='--coverage')
        else:
            # CMAKE_C_FLAGS is in use, and all of these are Debug builds
            assert all(e['type'] == 'Debug' for e in entries)
            prefix = 'PATH="/d/my-cache/${MATRIX_DIR}/bin:$PATH"\n'
            configure['run'] = configure['run'].replace(
                '-DCMAKE_C_COMPILER=gcc',
                f'-DCMAKE_C_COMPILER=gcc -DCMAKE_C_FLAGS_DEBUG="{OPT} {COV}"')
            assert COV in configure['run']
            add_env(configure, LDFLAGS='--coverage')
        # -s is a job-wide default there, the step value replaces it
        collect(job, '${{ matrix.cov }}', prefix=prefix)
        out[f"windows-{name.split('-')[0]}"] = job
    return out


# OpenBSD skips the destructors of a program linked with LibreSSL, and clang
# writes the gcov data in one. Write it from atexit() instead.
OPENBSD_GCOV = """\
if [ "${MATRIX_OS}" = 'openbsd' ]; then
  cat > "$HOME/cov-exit.c" <<'EOF'
#include <stdlib.h>
void __gcov_dump(void);
__attribute__((constructor)) static void cov_exit(void)
{
  atexit(__gcov_dump);
}
EOF
  "${CC}" -fPIC -c "$HOME/cov-exit.c" -o "$HOME/cov-exit.o"
  export LDFLAGS="${LDFLAGS} $HOME/cov-exit.o"
fi
"""


def bsd(curl):
    wf = load(curl, 'non-native.yml')
    job = wf['jobs']['cross']
    entries = []
    for e in job['strategy']['matrix']['include']:
        # Skip the emulated CPU, it runs a random tenth of the HTTP tests
        if e.get('tflags') in ('skipall', 'skiprun') or e['arch'] != 'x86_64':
            continue
        e['cov'] = label('bsd', e['os'], e['build'], e['desc'])
        entries.append(e)
    job['strategy']['matrix']['include'] = entries
    prepare(job, wf['env'])
    job['env'].update(CFLAGS=f'{OPT} {COV}', LDFLAGS='--coverage')
    vm = step_named(job, 'setup VM')
    vm['with']['environment_variables'] += \
        ' CFLAGS LDFLAGS COV_LABEL COV_TESTS COV_PYTEST'
    configure = step_named(job, 'configure')
    configure['run'] = OPENBSD_GCOV + configure['run']
    collect(job, '${{ matrix.cov }}')
    return {'bsd': job}


def prepare_job():
    return {
        'name': 'Select the curl commit',
        'runs-on': 'ubuntu-latest',
        'outputs': {
            'repository': '${{ steps.select.outputs.repository }}',
            'sha': '${{ steps.select.outputs.sha }}',
        },
        'steps': [{
            'id': 'select',
            'env': {
                'GH_TOKEN': '${{ github.token }}',
                'REPOSITORY': "${{ inputs.repository || 'curl/curl' }}",
                'REF': "${{ inputs.ref || 'master' }}",
            },
            'run': (
                'sha="$(gh api "repos/${REPOSITORY}/commits/${REF}"'
                ' --jq .sha)"\n'
                'echo "repository=${REPOSITORY}" >> "$GITHUB_OUTPUT"\n'
                'echo "sha=${sha}" >> "$GITHUB_OUTPUT"\n'
                'echo "Testing ${REPOSITORY} at \\`${sha}\\`"'
                ' >> "$GITHUB_STEP_SUMMARY"\n'),
        }],
    }


def merge_job(needs):
    return {
        'name': 'Combined coverage',
        'needs': ['prepare'] + needs,
        'if': "${{ !cancelled() && needs.prepare.result == 'success' }}",
        'runs-on': 'ubuntu-latest',
        'timeout-minutes': 60,
        'steps': [
            {'name': 'checkout', 'uses': CHECKOUT,
             'with': {'persist-credentials': False}},
            {'name': 'checkout curl', 'uses': CHECKOUT,
             'with': {
                 'repository': '${{ needs.prepare.outputs.repository }}',
                 'ref': '${{ needs.prepare.outputs.sha }}',
                 'path': 'curl',
                 'persist-credentials': False}},
            {'name': 'download the data of all jobs', 'uses': DOWNLOAD,
             'with': {'pattern': 'cov-*', 'path': 'artifacts'}},
            {'name': 'merge',
             'env': {'CURL_SHA': '${{ needs.prepare.outputs.sha }}'},
             'run': 'python3 scripts/merge.py curl artifacts jobs.txt report\n'
                    'cat report/summary.md >> "$GITHUB_STEP_SUMMARY"\n'},
            {'name': 'HTML report',
             'run': 'sudo apt-get -o Dpkg::Use-Pty=0 update\n'
                    'sudo apt-get -o Dpkg::Use-Pty=0 install lcov\n'
                    'genhtml report/coverage.info'
                    ' --output-directory report/html'
                    ' --prefix "$PWD/curl" --title "curl test coverage"'
                    ' --ignore-errors inconsistent,inconsistent,'
                    'category,category,corrupt,corrupt,range,range\n'},
            {'name': 'upload the report', 'uses': UPLOAD,
             'with': {'name': 'curl-coverage-report', 'path': 'report',
                      'if-no-files-found': 'error'}},
        ],
    }


def pinned_action(curl, workflow, name):
    with open(os.path.join(curl, '.github/workflows', workflow),
              encoding='utf-8') as f:
        return re.search(rf'uses: ({re.escape(name)}@[0-9a-f]+)',
                         f.read()).group(1)


def main():
    global CHECKOUT, UPLOAD, DOWNLOAD
    curl = sys.argv[1]
    CHECKOUT = pinned_action(curl, 'linux.yml', 'actions/checkout')
    UPLOAD = pinned_action(curl, 'distcheck.yml', 'actions/upload-artifact')
    DOWNLOAD = pinned_action(curl, 'distcheck.yml', 'actions/download-artifact')

    jobs = {}
    for part in (linux, http3, linux_old, macos, windows, bsd):
        jobs.update(part(curl))

    # Allow running some platforms only
    for name, job in jobs.items():
        group = re.sub(r'^(windows|http3)-.*', r'\1', name)
        job['if'] = ("${{ inputs.groups == 'all' || contains(format("
                     f"' {{0}} ', inputs.groups), ' {group} ') }}}}")

    workflow = {
        'name': 'Coverage',
        'on': {'workflow_dispatch': {'inputs': {
            'repository': {'description': 'curl repository to test',
                           'default': 'curl/curl'},
            'ref': {'description': 'branch, tag or commit to test',
                    'default': 'master'},
            'groups': {'description': 'all, or some of: linux http3 linux-old'
                                      ' macos windows bsd',
                       'default': 'all'},
        }}},
        'permissions': {'contents': 'read'},
        'cache-mode': 'write',
        'jobs': {'prepare': prepare_job(), **jobs,
                 'merge': merge_job(list(jobs))},
    }
    sha = subprocess.check_output(['git', '-C', curl, 'rev-parse', 'HEAD'],
                                  text=True).strip()
    path = os.path.join(ROOT, '.github/workflows/coverage.yml')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('# Generated by scripts/generate.py, do not edit.\n'
                f'# Source: the CI workflows of curl commit {sha}\n\n')
        yaml.dump(workflow, f, Dumper=Dumper, sort_keys=False, width=1000)
    with open(os.path.join(ROOT, 'jobs.txt'), 'w', encoding='utf-8') as f:
        f.write('\n'.join(labels) + '\n')
    print(f'{len(labels)} test jobs')


if __name__ == '__main__':
    main()
