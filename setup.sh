#!/usr/bin/env sh
# Removes any other discord package that fights over the same import name, then installs the
# user-token capable fork. Use this as the build command if the host lets you.
set -e
pip uninstall -y discord discord.py discord.py-self 2>/dev/null || true
pip install --no-cache-dir --force-reinstall -U -r requirements.txt