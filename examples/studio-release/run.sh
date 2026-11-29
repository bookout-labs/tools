#!/bin/sh
set -eu
. "$HOME/.config/bookout-foreman/worker.env"
. "$HOME/.config/bookout-foreman/test-secrets.env"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
controller=$1
shift
exec "$controller/.venv/bin/python" -m foreman.studio.server "$@"
