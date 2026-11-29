"""Studio intake and release state, outside Foreman run checkpoints."""

TOOLS = "bookout-labs/tools"
PORT = 8787
PRODUCTION_PORT = 8790
PRODUCTION_COMMAND = 'python3 .foreman/studio-production-check.py "$1"'
