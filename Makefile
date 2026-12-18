.PHONY: test install-client install-hub install-worker status serve agent mcp

test:
	.venv/bin/python -m pytest

install-client:
	./bootstrap.sh client

install-hub:
	./bootstrap.sh hub

install-worker:
	./bootstrap.sh worker

status:
	./bootstrap.sh status

serve:
	.venv/bin/python -m dispatch.server --port 8129

agent:
	.venv/bin/python -m dispatch.agent --name worker-c --server http://127.0.0.1:8129

mcp:
	.venv/bin/python -m dispatch.mcp
