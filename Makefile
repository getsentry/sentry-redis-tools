develop:
	pip install -e .[cluster]
	pip install -r ./requirements-dev.txt
.PHONY: develop

redis-cluster:
	docker compose up -d
	# wait for redis cluster to come up
	for i in 1 2 3 4 5; do docker compose exec -T redis-cluster valkey-cli -p 16379 cluster info | grep -q cluster_state:ok && break; sleep $$i; done
	
.PHONY: redis-cluster

format:
	ruff check --select I001 --fix
	ruff format
.PHONY: format

lint:
	ty check
	ruff check
	ruff format --check
.PHONY: lint

docs:
	sphinx-build -W -b html docs/ docs/_build
.PHONY: docs

test:
	pytest -vv tests/
.PHONY: test
