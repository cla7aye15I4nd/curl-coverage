# Turn the gcov data of one curl build into a single compact text file.
#
# This runs as an inline step in every test job, in whatever shell the job uses
# (bash, dash, busybox, msys2, cygwin or a BSD sh), so keep it to POSIX sh.
#
# Input:  COV_LABEL, COV_TESTS, COV_PYTEST, optional COV_BLD (build directory)
# Output: cov.txt.gz

bld="${COV_BLD:-bld}"

if [ -f "$bld/CMakeCache.txt" ]; then
  cc="$(sed -n 's/^CMAKE_C_COMPILER:[A-Z]*=//p' "$bld/CMakeCache.txt" | tr -d '\r' | head -n 1)"
else
  cc="$(sed -n 's/^CC = //p' "$bld/Makefile" | tr -d '\r' | head -n 1)"
fi
cc="${cc%% *}"
ccpath="$(command -v "$cc" || echo "$cc")"
ccver="$("$cc" --version 2>/dev/null | tr -d '\r' | head -n 1)"

# The gcov tool has to match the compiler version.
gcov=''
if "$cc" --version 2>/dev/null | grep -i clang >/dev/null; then
  for g in "$("$cc" -print-prog-name=llvm-cov | tr -d '\r')" "$(dirname "$ccpath")/llvm-cov" llvm-cov; do
    if command -v "$g" >/dev/null 2>&1; then
      gcov="$g gcov"
      break
    fi
  done
else
  name="$(basename "$ccpath" | sed -e 's/\.exe$//' -e 's/^cc$/gcc/' -e 's/gcc/gcov/')"
  for g in "$(dirname "$ccpath")/$name" "$name" "gcov${name##*gcov}"; do
    if command -v "$g" >/dev/null 2>&1; then
      gcov="$g"
      break
    fi
  done
fi
if [ -z "$gcov" ]; then
  gcov='gcov'
fi
echo "compiler: $ccpath ($ccver)"
echo "gcov:     $gcov"

# lib/ and src/ only. The test servers and libtests compile their own copies of
# some lib/curlx sources, which would count as covered without curl running.
top="$PWD"
find "$top/$bld/lib" "$top/$bld/src" -name '*.gcda' > cov-files.txt
echo "gcda files: $(wc -l < cov-files.txt)"
if [ ! -s cov-files.txt ]; then
  echo "gcno files: $(find "$top/$bld" -name '*.gcno' | wc -l)"
  echo "running curl once to see why:"
  "$top/$bld/src/curl" --disable --version
  find "$top" -name '*.gcda' | head
  "$cc" --coverage -### -x c /dev/null -o cov-probe 2>&1 | tail -n 1
fi

# gcov prints nothing for a source file it cannot open, and the paths can be
# relative to the directory where the compiler ran.
compile_dir() {
  if [ -f "$top/$bld/CMakeCache.txt" ]; then
    echo "$top/$bld"
  else
    case "$1" in
      "$top/$bld/lib/"*) echo "$top/$bld/lib" ;;
      *) echo "$top/$bld/src" ;;
    esac
  fi
}

# Keep the 'Source:' headers, the function lines and the executable lines, and
# drop the source text.
filter() {
  tr -d '\r' | awk -F: '
    /^function / { print; next }
    $1 ~ /^ *-$/ { if($3 == "Source") print; next }
    /^ *[0-9#=$]/ { gsub(/ /, "", $1); gsub(/ /, "", $2); print $1 ":" $2 }'
}

if $gcov --help 2>&1 | grep -e '--stdout' >/dev/null; then
  has_stdout=1
else
  has_stdout=0  # GCC 9 and older
fi

{
  echo "#label=$COV_LABEL"
  echo "#compiler=$ccver"
  echo "#tests=$COV_TESTS"
  echo "#pytest=$COV_PYTEST"
  while read -r f; do
    cd "$(compile_dir "$f")" || exit 1
    if [ "$has_stdout" = 1 ]; then
      $gcov -b -t "$f" 2>>"$top/cov-errors.txt" | filter
    else
      rm -f ./*.gcov
      $gcov -b -p "$f" >/dev/null 2>>"$top/cov-errors.txt"
      cat ./*.gcov 2>/dev/null | filter
      rm -f ./*.gcov
    fi
    cd "$top" || exit 1
  done < cov-files.txt
} > cov.txt

if [ -s cov-errors.txt ]; then
  echo "gcov messages:"
  sort cov-errors.txt | uniq -c | sort -rn | head -n 20
fi

lines="$(grep -c '^[0-9]' cov.txt)"
echo "executed line records: $lines"
gzip -9 -f cov.txt
ls -l cov.txt.gz
if [ "$lines" -lt 1000 ]; then
  echo "::error::no usable coverage data was produced"
  exit 1
fi
