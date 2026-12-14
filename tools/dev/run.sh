#!/bin/sh
# Workspace helper (not shipped): run a command with the app's pinned dependencies.
# The noarch wheels and the x86_64 musl wheels are extracted to .devdeps/ (gitignored),
# each once per version (its <name>-<version>.dist-info folder marks it); their native
# .so files cannot load on a glibc host or another Python than 3.12, so they are
# removed and aiohttp, yarl, multidict, frozenlist and propcache use their pure-Python
# fallbacks. Same versions as in the image, but without the C extensions. A new version
# of a package first removes every file the old one installed (its RECORD).
# cryptography and cffi have no pure-Python fallback: their musl wheels are not
# extracted; instead the versions pinned in requirements.txt are installed once for this
# host and Python with pip into .devdeps-native/<python tag>/ (gitignored, needs network;
# installed again when a pin changes; searched before .devdeps/). If pip fails (offline),
# a cryptography and cffi the host Python already imports are used instead (a message
# names their version and the pin), and pip is not tried again for NATIVE_RETRY_S; without
# them the command does not run (exit 1): the app cannot be imported without cryptography.
# The pinned test helpers in tools/dev/wheels (pytest-xdist and its dependency execnet,
# pure Python) are extracted beside them.
# Usage (repository root): tools/dev/run.sh python3 -m pytest ...
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
DEPS="$ROOT/.devdeps"
REQS="$ROOT/shelly_firmware_manager/requirements.txt"
# Pinned packages with native code only: installed for the host instead of extracted
NATIVE_PKGS="cffi cryptography"
NATIVE_RETRY_S=600  # seconds after a failed pip install before pip is tried again
# Each app and test helper wheel once per version; a new version replaces the old dist-info
for w in "$ROOT"/shelly_firmware_manager/wheels/*py3-none-any.whl \
         "$ROOT"/shelly_firmware_manager/wheels/*musllinux_1_2_x86_64.whl \
         "$ROOT"/tools/dev/wheels/*.whl; do
  dist=$(basename "$w" | cut -d- -f1-2)
  case " $NATIVE_PKGS " in *" ${dist%%-*} "*) continue ;; esac
  [ -d "$DEPS/$dist.dist-info" ] && continue
  mkdir -p "$DEPS"
  for old in "$DEPS/${dist%%-*}"-*.dist-info; do
    [ -f "$old/RECORD" ] || continue
    # every file of the old version (first CSV field, relative to $DEPS), then empty folders
    cut -d, -f1 "$old/RECORD" | while IFS= read -r f; do
      case "$f" in /* | *..*) ;; *) rm -f "$DEPS/$f" ;; esac
    done
  done
  rm -rf "$DEPS/${dist%%-*}"-*.dist-info
  find "$DEPS" -mindepth 1 -type d -empty -delete
  python3 -I -m zipfile -e "$w" "$DEPS" >/dev/null
  find "$DEPS" -name '*.so' -delete
done
# Native packages: never taken from .devdeps/ (a copy extracted there would shadow the host build)
for p in $NATIVE_PKGS _cffi_backend; do
  rm -rf "$DEPS/$p" "$DEPS/$p"-*.dist-info "$DEPS/$p".*.so "$DEPS/$p".py
done
# … pinned versions for this host's Python, installed when one is missing
NATIVE="$ROOT/.devdeps-native/$(python3 -I -c 'import sys; print(sys.implementation.cache_tag)')"
FAILED="$NATIVE.failed"  # time of the last failed pip install (seconds)
specs="" missing=""
for p in $NATIVE_PKGS; do
  v=$(sed -n "s/^$p==\([^ ]*\).*/\1/p" "$REQS")
  specs="$specs $p==$v"
  [ -d "$NATIVE/$p-$v.dist-info" ] || missing=1
done
if [ -n "$missing" ]; then
  now=$(date +%s)
  last=$(cat "$FAILED" 2>/dev/null || echo 0)
  case "$last" in '' | *[!0-9]*) last=0 ;; esac
  installed=""
  if [ $((now - last)) -ge "$NATIVE_RETRY_S" ]; then
    tmp="$NATIVE.tmp.$$"
    rm -rf "$tmp"
    mkdir -p "$(dirname "$NATIVE")"
    # shellcheck disable=SC2086 # one argument per pinned package
    if python3 -I -m pip install --quiet --disable-pip-version-check --no-deps --only-binary=:all: \
         --retries 1 --timeout 15 --target "$tmp" $specs >/dev/null 2>&1; then
      rm -rf "$NATIVE" "$FAILED" && mv "$tmp" "$NATIVE" && installed=1
    else
      rm -rf "$tmp"
      echo "$now" >"$FAILED"
    fi
  fi
  if [ -z "$installed" ]; then
    # the host's own build (user site included, PYTHONPATH and the working folder left out)
    host=$(cd / && python3 -E -c 'import cffi, cryptography; print(cryptography.__version__)' 2>/dev/null)
    if [ -z "$host" ]; then
      echo "run.sh: could not install$specs for this host with pip (offline?) and the host Python" \
           "has no cryptography/cffi – the app cannot be imported without them; not running" >&2
      exit 1
    fi
    echo "run.sh: could not install$specs with pip (offline?; next try after ${NATIVE_RETRY_S} s);" \
         "using the host's cryptography $host instead" >&2
    NATIVE=""  # an older pinned install there would win over the host's build
  fi
fi
export PYTHONPATH="${NATIVE:+$NATIVE:}$DEPS:$ROOT/tools/dev${PYTHONPATH:+:$PYTHONPATH}"
export AIOHTTP_NO_EXTENSIONS=1 MULTIDICT_NO_EXTENSIONS=1 YARL_NO_EXTENSIONS=1 \
       FROZENLIST_NO_EXTENSIONS=1 PROPCACHE_NO_EXTENSIONS=1 PYTHONDONTWRITEBYTECODE=1
exec "$@"
