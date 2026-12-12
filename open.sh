#!/bin/sh
# Starts the service if needed and opens it as its own app window.
systemctl --user start md-harness.service
for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
  curl -fs -o /dev/null http://127.0.0.1:7788/ && break
  sleep 0.5
done
exec google-chrome --app=http://127.0.0.1:7788/ --class=md-harness --user-data-dir="$HOME/.config/md-harness-chrome"
