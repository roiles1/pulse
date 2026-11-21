#!/bin/bash
# Launches the Technician GUI server in its own terminal, then opens the browser.
set -e
cd "$(dirname "$0")"

lxterminal --working-directory="$(pwd)" -e bash -c 'python3 tech_gui.py; exec bash' &

# Wait for the server to come up before opening the browser.
for i in $(seq 1 30); do
    if curl -s -o /dev/null "http://localhost:8800"; then
        break
    fi
    sleep 0.5
done

xdg-open http://localhost:8800
