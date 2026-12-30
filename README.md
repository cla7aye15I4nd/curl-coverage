# curl coverage

Runs the tests of curl's own CI with gcov instrumentation, on Linux, macOS,
Windows and the BSDs, and merges everything into **one** coverage report for
`lib/` and `src/`.

## Run it

Start the **Coverage** workflow from the Actions tab, or:

```bash
gh workflow run coverage.yml -f ref=master
```

| Input | Default | |
|---|---|---|
| `repository` | `curl/curl` | curl repository to test, for example a fork |
| `ref` | `master` | branch, tag or commit |
| `groups` | `all` | or some of `linux http3 linux-old macos windows bsd` |

All jobs of a run test the same commit. The run's summary page shows the
combined numbers, and the `curl-coverage-report` artifact contains:

- `html/`: the source code with line counts
- `coverage.info`: the merged lcov tracefile
- `summary.md`: totals, the least covered files, and what each job contributed

## How it works

1. `scripts/generate.py` reads the CI workflows in a curl checkout, keeps the
   configurations that run tests, adds the coverage flags, and writes
   `.github/workflows/coverage.yml` and `jobs.txt`.
2. In each job, `scripts/collect.sh` runs the gcov that matches the compiler.
3. `scripts/merge.py` adds up the counts by file and line. A line is covered
   if any job ran it.

A failing test does not fail its job, so that the coverage of the other tests
is kept. The summary shows the test result of each job, and lists the jobs that
delivered no data.

To pick up changes in curl's CI (needs PyYAML):

```bash
python3 scripts/generate.py ../curl
```

## What is left out

- The address, thread and memory sanitizer jobs and Fil-C. Jobs that use
  valgrind upstream run the same tests here, without valgrind.
- Jobs that only build, or only run clang-tidy.
- MSVC (GitHub and AppVeyor) and the Intel compiler, which have no gcov output.
- FreeBSD on emulated riscv64, which runs a random tenth of the HTTP tests.

Branch coverage is not reported: compilers number branches differently, so
they cannot be matched between jobs.

## License

The workflow is derived from curl's and is under the [curl license](COPYING).
