#!/usr/bin/env sh
set -eu
if command -v mvn >/dev/null 2>&1; then exec mvn "$@"; fi
project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec "$project_dir/../../.toolchains/apache-maven-3.9.16/bin/mvn" "$@"
