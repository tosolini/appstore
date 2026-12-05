COMPOSE := docker compose
IMAGE := container-appstore:latest
TRIVY_IMAGE := aquasec/trivy:latest
TRIVY_CACHE := trivy_cache

.PHONY: help up down build rebuild restart logs shell ps frontend cleanup-screenshots test scan scan-fs scan-image

help: ## Mostra tutti i comandi disponibili
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

up: ## Avvia i container in background
	$(COMPOSE) up -d

down: ## Ferma e rimuove i container
	$(COMPOSE) down

build: ## Build dell'immagine
	$(COMPOSE) build

rebuild: build ## Build + down + up: ricostruisce e riavvia tutto da zero
	$(COMPOSE) down
	$(COMPOSE) up -d

frontend: ## Ricompila solo Vue e aggiorna il container live (senza rebuild immagine)
	npm --prefix frontend run build
	$(COMPOSE) exec appstore-api rm -rf /app/public/assets /app/public/index.html
	$(COMPOSE) cp frontend/dist/. appstore-api:/app/public/
	$(COMPOSE) exec -u "0" appstore-api chown -R appuser:appuser /app/public
	@echo "Frontend aggiornato (nessun restart necessario: i file statici sono serviti da disco)"

restart: ## Restart dei container
	$(COMPOSE) restart

logs: ## Log in tempo reale dell'API
	$(COMPOSE) logs -f appstore-api

shell: ## Shell interattiva nel container API
	$(COMPOSE) exec appstore-api bash

ps: ## Stato dei container
	$(COMPOSE) ps

cleanup-screenshots: ## Rimuove vecchi loghi e immagini piccole dagli screenshot nel DB
	$(COMPOSE) exec appstore-api python -m src.github_import.cleanup_images

test: ## Esegue i unit test Python (pytest) nel container API
	$(COMPOSE) cp src/. appstore-api:/app/src/
	$(COMPOSE) cp tests/. appstore-api:/app/tests/
	$(COMPOSE) exec -u "0" appstore-api sh -c "python -m pytest --version >/dev/null 2>&1 || pip install --no-cache-dir pytest httpx"
	$(COMPOSE) exec appstore-api python -m pytest --ignore=tests/test_encryption.py -v

scan: scan-fs scan-image ## Esegue la scansione di sicurezza completa (repo + immagine Docker) con Trivy

scan-fs: ## Scansiona dipendenze, segreti e Dockerfile/config con Trivy
	docker run --rm -v "$(CURDIR):/workspace" -v $(TRIVY_CACHE):/root/.cache -w /workspace $(TRIVY_IMAGE) \
		fs --scanners vuln,secret,misconfig --severity HIGH,CRITICAL --exit-code 1 .

scan-image: ## Scansiona l'immagine Docker $(IMAGE) per vulnerabilita' note con Trivy
	docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v $(TRIVY_CACHE):/root/.cache $(TRIVY_IMAGE) \
		image --ignore-unfixed --severity HIGH,CRITICAL --exit-code 1 $(IMAGE)