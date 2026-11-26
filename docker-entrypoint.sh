#!/usr/bin/env bash
set -e

# Check if external FALKORDB_HOST is configured and reachable
USE_EMBEDDED=false
if [ -z "$FALKORDB_HOST" ] || [ "$FALKORDB_HOST" = "localhost" ] || [ "$FALKORDB_HOST" = "127.0.0.1" ]; then
    USE_EMBEDDED=true
else
    echo "[*] Checking external FalkorDB at: $FALKORDB_HOST:${FALKORDB_PORT:-6379}..."
    if python -c "import os, socket; s = socket.create_connection((os.environ['FALKORDB_HOST'], int(os.environ.get('FALKORDB_PORT') or 6379)), timeout=4); s.close()" 2>/dev/null; then
        echo "[+] External FalkorDB is reachable."
    else
        echo "[!] External FalkorDB ($FALKORDB_HOST) is unreachable. Falling back to embedded FalkorDB..."
        unset FALKORDB_HOST FALKORDB_PORT FALKORDB_PASSWORD FALKORDB_USERNAME FALKORDB_URL
        USE_EMBEDDED=true
    fi
fi

if [ "$USE_EMBEDDED" = "true" ]; then
    echo "[*] Starting embedded FalkorDB instance..."
    mkdir -p /var/lib/falkordb/data
    redis-server --protected-mode no --dir /var/lib/falkordb/data --loadmodule /var/lib/falkordb/bin/falkordb.so --daemonize yes
    
    # Wait for FalkorDB to accept connections
    echo "[*] Waiting for FalkorDB on port 6379..."
    for i in $(seq 1 30); do
        if python -c "import socket; s = socket.socket(); s.connect(('127.0.0.1', 6379)); s.close()" 2>/dev/null; then
            echo "[+] FalkorDB is online and healthy!"
            break
        fi
        sleep 1
    done

    # Pre-seed graphs
    echo "[*] Pre-seeding FalkorDB graphs..."
    python scripts/seed_company_brain.py || echo "[!] Company Brain seed finished"
fi

# Determine HTTP Port (Render sets $PORT, default to 10000)
TARGET_PORT="${PORT:-10000}"
echo "[*] Launching GraphOps on port ${TARGET_PORT}..."

exec uvicorn src.api:app --host 0.0.0.0 --port "${TARGET_PORT}"
