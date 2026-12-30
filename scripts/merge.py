#!/usr/bin/env python3
"""Merge the coverage of all jobs into one lcov tracefile and one summary.

usage: merge.py <curl source dir> <artifacts dir> <expected jobs file> <output dir>

Every job tests the same curl commit, so lines are matched by file and line
number. A line is covered if any job ran it.
"""

import collections
import gzip
import os
import posixpath
import re
import sys

FUNC = re.compile(r'function (.+) called (\d+) ')


def known_sources(curl):
    found = set()
    for top in ('lib', 'src'):
        for root, _, names in os.walk(os.path.join(curl, top)):
            for name in names:
                if name.endswith(('.c', '.h')):
                    path = os.path.relpath(os.path.join(root, name), curl)
                    found.add(path.replace(os.sep, '/'))
    return found


class Resolver:
    """Map a compiler's idea of a source path to a path in the curl tree."""

    def __init__(self, known):
        self.known = known
        self.cache = {}
        self.unknown = collections.Counter()

    def __call__(self, raw):
        if raw not in self.cache:
            parts = posixpath.normpath(raw.replace('\\', '/')).split('/')
            self.cache[raw] = next(
                (c for c in ('/'.join(parts[i:]) for i in range(len(parts)))
                 if c in self.known), None)
        path = self.cache[raw]
        if path is None:
            self.unknown[raw] += 1
        return path


def parse(stream, resolve):
    """Return (meta, {file: {line: count}}, {file: {function: [line, count]}})"""
    meta = {}
    lines = collections.defaultdict(lambda: collections.defaultdict(int))
    funcs = collections.defaultdict(dict)
    path = None
    pending = []
    for row in stream:
        row = row.rstrip('\n')
        if row.startswith('#') and not row.startswith('#####'):
            key, _, value = row[1:].partition('=')
            meta[key] = value
        elif ':Source:' in row:
            path = resolve(row.split(':Source:', 1)[1])
            pending = []
        elif path is None:
            continue
        elif row.startswith('function '):
            m = FUNC.match(row)
            if m:
                pending.append((m.group(1), int(m.group(2))))
        else:
            count, _, num = row.partition(':')
            count = count.rstrip('*')
            num = int(num)
            if num == 0:
                continue
            count = int(count) if count.isdigit() else 0
            lines[path][num] += count
            for name, called in pending:
                entry = funcs[path].setdefault(name, [num, 0])
                entry[0] = min(entry[0], num)
                entry[1] += called
            pending = []
    return meta, lines, funcs


def pct(hit, total):
    return f'{100 * hit / total:.1f}%' if total else '-'


def group_of(path):
    """lib/vtls/openssl.c -> lib/vtls, lib/url.c -> lib"""
    return posixpath.dirname(path)


def write_lcov(out, curl, lines, funcs):
    with open(out, 'w', encoding='utf-8') as f:
        f.write('TN:curl\n')
        for path in sorted(lines):
            f.write(f'SF:{os.path.abspath(os.path.join(curl, path))}\n')
            for name, (num, _) in sorted(funcs[path].items(),
                                         key=lambda i: (i[1][0], i[0])):
                f.write(f'FN:{num},{name}\n')
            for name, (_, called) in sorted(funcs[path].items()):
                f.write(f'FNDA:{called},{name}\n')
            f.write(f'FNF:{len(funcs[path])}\n')
            f.write(f'FNH:{sum(1 for e in funcs[path].values() if e[1])}\n')
            for num in sorted(lines[path]):
                f.write(f'DA:{num},{lines[path][num]}\n')
            f.write(f'LF:{len(lines[path])}\n')
            f.write(f'LH:{sum(1 for c in lines[path].values() if c)}\n')
            f.write('end_of_record\n')


def main():
    curl, artifacts, expected_file, outdir = sys.argv[1:]
    os.makedirs(outdir, exist_ok=True)
    known = known_sources(curl)
    resolve = Resolver(known)
    with open(expected_file, encoding='utf-8') as f:
        expected = f.read().split()

    lines = collections.defaultdict(lambda: collections.defaultdict(int))
    funcs = collections.defaultdict(dict)
    jobs = []
    seen_by = collections.Counter()  # how many jobs ran a given line
    job_hits = {}

    for root, _, names in sorted(os.walk(artifacts)):
        for name in names:
            if name != 'cov.txt.gz':
                continue
            with gzip.open(os.path.join(root, name), 'rt',
                           encoding='utf-8', errors='replace') as f:
                meta, jl, jf = parse(f, resolve)
            hits = set()
            total = 0
            for path, counts in jl.items():
                total += len(counts)
                for num, count in counts.items():
                    lines[path][num] += count
                    if count:
                        hits.add((path, num))
            for path, entries in jf.items():
                for fn, (num, called) in entries.items():
                    entry = funcs[path].setdefault(fn, [num, 0])
                    entry[0] = min(entry[0], num)
                    entry[1] += called
            if not hits:
                print(f"{meta.get('label', root)}: no usable data")
                continue
            seen_by.update(hits)
            job_hits[meta['label']] = hits
            jobs.append((meta, len(hits), total))
            print(f"{meta['label']}: {len(hits)} of {total} lines")

    if not jobs:
        sys.exit('no coverage data found')

    write_lcov(os.path.join(outdir, 'coverage.info'), curl, lines, funcs)

    total = sum(len(c) for c in lines.values())
    hit = sum(1 for c in lines.values() for n in c.values() if n)
    ftotal = sum(len(e) for e in funcs.values())
    fhit = sum(1 for e in funcs.values() for i in e.values() if i[1])
    missing = [j for j in expected if j not in job_hits]
    not_built = sorted(p for p in known if p.endswith('.c') and p not in lines)

    md = ['# curl test coverage, all jobs combined', '']
    if os.environ.get('CURL_SHA'):
        md += [f"curl commit: `{os.environ['CURL_SHA']}`", '']
    md += ['| | Covered | Total | |', '|---|--:|--:|--:|',
           f'| Lines | {hit} | {total} | **{pct(hit, total)}** |',
           f'| Functions | {fhit} | {ftotal} | **{pct(fhit, ftotal)}** |', '',
           f'{len(job_hits)} of {len(expected)} jobs delivered coverage data.',
           '']
    if missing:
        md += ['**Missing from this report:** '
               + ', '.join(f'`{j}`' for j in missing), '']

    md += ['## By directory', '', '| Directory | Covered | Lines | |',
           '|---|--:|--:|--:|']
    groups = collections.defaultdict(lambda: [0, 0])
    for path, counts in lines.items():
        g = groups[group_of(path)]
        g[0] += sum(1 for c in counts.values() if c)
        g[1] += len(counts)
    for name, (h, t) in sorted(groups.items()):
        md.append(f'| {name} | {h} | {t} | {pct(h, t)} |')

    md += ['', '## Files with the most uncovered lines', '',
           '| File | Uncovered | Lines | Covered |', '|---|--:|--:|--:|']
    worst = []
    for path, counts in lines.items():
        h = sum(1 for c in counts.values() if c)
        worst.append((len(counts) - h, path, len(counts), h))
    for miss, path, t, h in sorted(worst, reverse=True)[:40]:
        md.append(f'| {path} | {miss} | {t} | {pct(h, t)} |')

    md += ['', '## By job', '',
           '"Only here" counts the lines that no other job ran.', '',
           '| Job | Lines covered | Of lines built | Only here | Tests | pytest |',
           '|---|--:|--:|--:|---|---|']
    for meta, h, t in sorted(jobs, key=lambda j: j[0]['label']):
        only = sum(1 for i in job_hits[meta['label']] if seen_by[i] == 1)
        md.append(f"| {meta['label']} | {h} | {pct(h, t)} | {only} "
                  f"| {meta.get('tests') or '-'} | {meta.get('pytest') or '-'} |")

    if not_built:
        md += ['', '## Source files that no job built', '',
               'These are not part of the percentages above.', '',
               ', '.join(f'`{p}`' for p in not_built)]
    md.append('')
    with open(os.path.join(outdir, 'summary.md'), 'w', encoding='utf-8') as f:
        f.write('\n'.join(md))

    # A path problem on one platform would silently drop its data, so show it.
    suspects = [(n, p) for p, n in resolve.unknown.items()
                if re.search(r'(^|[\\/])(lib|src|bld)[\\/]', p)
                and 'include' not in p]
    for n, p in sorted(suspects, reverse=True)[:20]:
        print(f'ignored source: {p} ({n}x)')
    print(f'lines: {hit}/{total} {pct(hit, total)}, '
          f'functions: {fhit}/{ftotal} {pct(fhit, ftotal)}')
    if missing:
        print(f"::warning::no coverage data from: {' '.join(missing)}")


if __name__ == '__main__':
    main()
