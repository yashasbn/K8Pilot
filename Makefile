.PHONY: help cluster-up cluster-down infra-up infra-down monitoring logs backend frontend dev clean setup-dev lint typecheck test check eval

cluster_compose = docker compose -f docker-compose.yml -f docker-compose.cluster.yml
PY ?= $(CURDIR)/backend/.venv/bin/python

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

# ─── Local Infrastructure ────────────────────────────────────────────

cluster-up: ## Create minikube cluster
	minikube start --profile K8Pilot --driver docker --addons metrics-server
	@echo "✓ Minikube cluster 'K8Pilot' is ready"
	@echo "  Run 'make monitoring' to install Prometheus + Grafana"

cluster-down: ## Delete minikube cluster
	minikube delete --profile K8Pilot

infra-up: ## Start PostgreSQL, Redis and Ollama (Docker Compose)
	docker compose up -d postgres redis ollama

infra-down: ## Stop the Docker Compose stack
	docker compose down

# ─── Monitoring Stack ────────────────────────────────────────────────

monitoring: ## Install Prometheus + Grafana into minikube cluster
	helm repo add prometheus-community https://prometheus-community.github.io/helm-charts || true
	helm repo update
	helm upgrade --install monitoring prometheus-community/kube-prometheus-stack \
		-n monitoring --create-namespace \
		-f infra/helm/prometheus-values.yaml
	@echo "✓ Prometheus + Grafana installed"
	@echo "  Run 'make port-forward' to access them locally"

logs: ## Install Loki log aggregation into minikube cluster
	helm repo add grafana https://grafana.github.io/helm-charts || true
	helm repo update
	helm upgrade --install loki grafana/loki-stack \
		-n monitoring --create-namespace \
		-f infra/helm/loki-values.yaml
	@echo "✓ Loki installed in monitoring namespace"

port-forward: ## Port-forward Prometheus (9090) and Grafana (3000)
	@echo "Prometheus: http://localhost:9090"
	@echo "Grafana:    http://localhost:3000 (admin/admin)"
	kubectl port-forward -n monitoring svc/monitoring-kube-prometheus-prometheus 9090:9090 &
	kubectl port-forward -n monitoring svc/monitoring-grafana 3000:80

# ─── Application ─────────────────────────────────────────────────────

backend: ## Run FastAPI backend locally
	cd backend && pip install -r requirements.txt && \
	KUBE_CONTEXT=K8Pilot uvicorn app.main:app --reload --port 8000

frontend: ## Run React frontend locally
	cd frontend && npm install && npm run dev

dev: cluster-up ## Start the full local stack with its Minikube cluster
	umask 077; kubectl config view --context K8Pilot --minify --flatten --raw > infra/docker/kube-config.local.yaml
	cluster_ip=$$(minikube ip --profile K8Pilot) && \
		kubectl --kubeconfig infra/docker/kube-config.local.yaml config set-cluster K8Pilot --server="https://$$cluster_ip:8443"
	api_token="$${K8PILOT_API_TOKEN:-$$(openssl rand -hex 32)}" && \
		K8PILOT_API_TOKEN="$$api_token" $(cluster_compose) up -d --build --renew-anon-volumes --wait

# ─── Quality Checks ──────────────────────────────────────────────────

setup-dev: ## Create backend/.venv and install backend + frontend dev dependencies
	cd backend && python3 -m venv .venv && .venv/bin/python -m pip install -q -r requirements-dev.txt
	cd frontend && npm ci

lint: ## Lint backend (ruff) and frontend (eslint)
	cd backend && $(PY) -m ruff check . && $(PY) -m ruff format --check .
	cd frontend && npm run lint

typecheck: ## Type-check backend (mypy) and frontend (tsc)
	cd backend && $(PY) -m mypy
	cd frontend && npm run typecheck

test: ## Run backend (unittest + coverage) and frontend (vitest) tests
	cd backend && $(PY) -m coverage run -m unittest discover -s tests && $(PY) -m coverage report
	cd frontend && npm test

check: lint typecheck test ## Run every check CI runs

EVAL_ARGS ?=
eval: ## Run the SRE eval scenarios against the cluster (EVAL_ARGS="--llm" to score the LLM too)
	cd backend && KUBE_CONTEXT=$${KUBE_CONTEXT:-K8Pilot} $(PY) -m evals.run $(EVAL_ARGS)

# ─── Sample Workloads ────────────────────────────────────────────────

deploy-sample: ## Deploy sample apps to test monitoring
	kubectl --context K8Pilot create deployment nginx-test --image=nginx:alpine --replicas=3 || true
	kubectl --context K8Pilot create deployment stress-test --image=polinux/stress --replicas=1 -- stress --cpu 1 --timeout 300s || true
	@echo "✓ Sample workloads deployed"

tunnel: ## Start minikube tunnel (required for LoadBalancer services)
	minikube tunnel --profile K8Pilot

dashboard: ## Open minikube Kubernetes dashboard
	minikube dashboard --profile K8Pilot

# ─── Cleanup ─────────────────────────────────────────────────────────

clean: infra-down ## Stop K8Pilot and delete its Minikube cluster
	$(MAKE) cluster-down
	@echo "✓ All cleaned up"
