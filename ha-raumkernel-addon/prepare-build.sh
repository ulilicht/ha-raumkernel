#!/bin/bash
# Prepares the addon directory for Docker build by copying integration files

set -e

if [ ! -d "custom_components/teufel_raumfeld_raumkernel" ]; then
    echo "ERROR: Run this script from the repository root."
    exit 1
fi

# Sync versions first
echo "Syncing versions..."
./ha-raumkernel-addon/sync-version.sh

echo "Preparing build: copying integration files..."
mkdir -p ha-raumkernel-addon/teufel_raumfeld_raumkernel
rsync -a --delete --exclude='__pycache__' \
    custom_components/teufel_raumfeld_raumkernel/ \
    ha-raumkernel-addon/teufel_raumfeld_raumkernel/

echo "Done! Ready to build addon."
