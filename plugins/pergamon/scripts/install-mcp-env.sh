#!/bin/sh
# Install a Pergamon runtime for the MCP launcher (scripts/pergamon-mcp), once.
#
# Defaults:
#   target  ${CLAUDE_PLUGIN_DATA}/pergamon-venv when Claude Code provides that
#           variable, otherwise <plugin root>/.venv
#   source  nearest ancestor Pergamon checkout (this plugin ships inside one);
#           pass --source to install a wheel or a different checkout
#
# The installed environment is what the launcher runs, so the MCP server no
# longer depends on the directory a client starts it from.
set -eu

usage() {
  cat <<'USAGE'
usage: install-mcp-env.sh [--target DIR] [--source PATH] [--python VERSION] [--print-config]

  --target DIR        venv to create (default: $CLAUDE_PLUGIN_DATA/pergamon-venv,
                      else <plugin root>/.venv)
  --source PATH       directory checkout or wheel to install
                      (default: nearest ancestor checkout of this plugin)
  --python VERSION    interpreter version for the venv (default: 3.11)
  --print-config      print an absolute-path .mcp.json snippet for clients that
                      do not substitute ${CLAUDE_PLUGIN_ROOT} (for example Cursor)
  -h, --help          show this help
USAGE
}

here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
plugin_root=$(CDPATH= cd -- "$here/.." && pwd -P)
launcher=$plugin_root/scripts/pergamon-mcp

die() {
  printf 'install-mcp-env: %s\n' "$*" >&2
  exit 1
}

python_version=3.11
target=
source=
print_config=0

while [ $# -gt 0 ]; do
  case $1 in
    --target)
      [ $# -ge 2 ] || die "--target needs a directory"
      target=$2
      shift 2
      ;;
    --source)
      [ $# -ge 2 ] || die "--source needs a path"
      source=$2
      shift 2
      ;;
    --python)
      [ $# -ge 2 ] || die "--python needs a version"
      python_version=$2
      shift 2
      ;;
    --print-config)
      print_config=1
      shift
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      usage >&2
      die "unknown argument: $1"
      ;;
  esac
done

if [ -z "$target" ]; then
  if [ -n "${CLAUDE_PLUGIN_DATA:-}" ]; then
    target=$CLAUDE_PLUGIN_DATA/pergamon-venv
  else
    target=$plugin_root/.venv
  fi
fi

if [ -z "$source" ]; then
  dir=$plugin_root
  while [ "$dir" != "/" ]; do
    if [ -f "$dir/pyproject.toml" ] &&
      grep -qE '^name[[:space:]]*=[[:space:]]*"pergamon"[[:space:]]*$' "$dir/pyproject.toml"; then
      source=$dir
      break
    fi
    dir=$(dirname -- "$dir")
  done
fi

[ -n "$source" ] ||
  die "no Pergamon checkout above $plugin_root; pass --source with a checkout or wheel (Pergamon is not published on PyPI)"
[ -e "$source" ] || die "source does not exist: $source"

command -v uv >/dev/null 2>&1 ||
  die "uv is required to build the environment: https://docs.astral.sh/uv/getting-started/installation/"

if [ ! -x "$target/bin/python" ]; then
  printf 'creating venv %s (python %s)\n' "$target" "$python_version"
  uv venv --python "$python_version" "$target"
fi

case $source in
  *.whl)
    printf 'installing wheel %s\n' "$source"
    uv pip install --python "$target/bin/python" "$source"
    ;;
  *)
    [ -f "$source/pyproject.toml" ] || die "source is neither a wheel nor a project directory: $source"
    printf 'installing editable checkout %s\n' "$source"
    uv pip install --python "$target/bin/python" --editable "$source"
    ;;
esac

count=$("$target/bin/pergamon" providers | wc -l | tr -d '[:space:]')
[ "$count" -ge 1 ] || die "installed environment cannot list providers; check $target"

printf 'ready: %s (%s providers)\n' "$target/bin/pergamon" "$count"
printf 'launcher: %s\n' "$launcher"

if [ "$print_config" = 1 ]; then
  printf '\n'
  "$target/bin/python" - "$launcher" "$target" <<'CONFIG'
import json, sys
from pathlib import Path
print(json.dumps({"mcpServers": {"pergamon": {
    "command": sys.argv[1],
    "args": [],
    "env": {"PERGAMON_MCP_ENV": str(Path(sys.argv[2]).resolve())},
}}}, indent=2))
CONFIG
fi
