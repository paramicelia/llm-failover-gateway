.PHONY: test lint chaos package tf-validate deploy

PYTHON := .venv/bin/python

lint:
	.venv/bin/ruff check src tests scripts

test:
	.venv/bin/pytest -v

chaos:
	$(PYTHON) scripts/chaos_sim.py

package:
	bash scripts/package_lambda.sh

tf-validate:
	cd infra/terraform && terraform fmt -check -recursive && terraform init -backend=false && terraform validate

deploy:
	bash scripts/deploy.sh
