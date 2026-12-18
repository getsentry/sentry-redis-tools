# ty, pytest, and sphinx import the optional rediscluster backend.
UV_RUN := uv run --locked --extra cluster

develop:
	uv sync --locked --extra cluster
.PHONY: develop

redis-cluster:
	docker compose up -d
	# wait for redis cluster to come up
	for i in 1 2 3 4 5; do docker compose exec -T redis-cluster valkey-cli -p 16379 cluster info | grep -q cluster_state:ok && break; sleep $$i; done
	
.PHONY: redis-cluster

format:
	uv run --locked ruff check --select I001 --fix
	uv run --locked ruff format
.PHONY: format

lint:
	$(UV_RUN) ty check
	uv run --locked ruff check
	uv run --locked ruff format --check
.PHONY: lint

docs:
	$(UV_RUN) sphinx-build -W -b html docs/ docs/_build
.PHONY: docs

# REDIS_PY overrides the locked redis, e.g. `make test REDIS_PY=4.*`.
test:
	$(UV_RUN) $(if $(REDIS_PY),--with "redis==$(REDIS_PY)") pytest -vv tests/
.PHONY: test
