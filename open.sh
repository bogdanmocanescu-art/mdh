#!/bin/sh
# Starts the MDH web app if needed and opens it as its own app window, logged in with a one-time code.
HERE=$(dirname "$(readlink -f "$0")")
systemctl --user start md-harness.service
umask 077
exec "$HERE/.venv/bin/python" -I "$HERE/bin/mdh-web"
