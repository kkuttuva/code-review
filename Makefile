PY=$(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
export PYTHONPATH := src

db-up:            ## start local Postgres
	docker compose up -d postgres
migrate:          ## apply SQL migrations
	$(PY) -m crp.migrate
seed-skills:      ## register global seed skills (security, general)
	$(PY) -m crp.skills
test:
	$(PY) -m pytest -q
run-subscription: ## :8001 webhook + direct API
	$(PY) -m uvicorn crp.services.subscription.app:app --port 8001 --reload
run-gateway:      ## :8002 LLM gateway (T7)
	$(PY) -m uvicorn crp.services.gateway.app:app --port 8002 --reload
run-mock-github:  ## :8090 dev mock GitHub API
	$(PY) -m uvicorn crp.services.mockgithub.app:app --port 8090
run-reviewer:     ## reviewer worker loop (T6)
	$(PY) -m crp.services.reviewer.worker
run-commentor:    ## commentor worker loop (T10)
	$(PY) -m crp.services.commentor.worker
run-reaper:       ## reaper loop (T11)
	$(PY) -m crp.services.reaper.main
