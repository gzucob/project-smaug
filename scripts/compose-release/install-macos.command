#!/bin/sh
cd "$(dirname "$0")"
exec sh ./app/run.sh install "$@"
