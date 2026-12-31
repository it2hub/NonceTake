"""Check that the NonceTake HTTP listener is accepting requests."""

import os
import sys
import urllib.error
import urllib.request

host = '127.0.0.1'
port = os.environ.get('API_PORT', '3334')
request = urllib.request.Request(f'http://{host}:{port}/api/health/live')

try:
    with urllib.request.urlopen(request, timeout=3) as response:
        if response.status != 200:
            sys.exit(1)
except (OSError, ValueError, urllib.error.URLError):
    sys.exit(1)
