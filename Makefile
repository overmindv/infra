ENV_FILE ?= .env
COMPOSE := docker compose --env-file $(ENV_FILE) -f docker-compose.yml
LOCAL_COMPOSE := $(COMPOSE) $(if $(filter 1,$(RATING)),-f docker-compose.rating.yml)
RATING_STACK_ENV := $(if $(filter 1,$(RATING)),CONTENT_KAFKA_ENABLED=true CONTENT_ACTIVITY_ENABLED=true CONTENT_CONTRIBUTION_ENABLED=true RATING_URL=http://rating:8080)
# Сколько образов собирать одновременно. На машинах с малым объёмом RAM (8 ГБ и меньше)
# оставляйте 1–2: одновременные Go-сборки могут исчерпать память Docker.
BUILD_PARALLEL ?= 2
PYTHON ?= python3
TIMEOUT ?= 300
.DEFAULT_GOAL := help

.PHONY: help init up start down clean restart status credentials telegram-login build push logs request-logs kafka-check lint test integration update sandbox-up sandbox-down
.PHONY: agent-context agent-check agent-verify agent-harness-test rating-up rating-compose-test kafka-ui

# Краткая справка по локальному запуску
help:
	@echo "make up             Собрать и запустить базовый стек (БЕЗ sandbox)"
	@echo "make up SANDBOX=1   То же + исполнитель кода sandbox (нужен для verdict по programming-задачам)"
	@echo "make up RATING=1    То же + локальный Rating"
	@echo "make start          Запустить из уже собранных образов (SANDBOX и RATING поддерживаются)"
	@echo "make rating-up      Запустить Rating с отдельной БД и брокером"
	@echo "make up BUILD_PARALLEL=1  Сборка образов строго по одному (минимум RAM при сборке)"
	@echo "make sandbox-up     Достроить/поднять только sandbox поверх работающего стека"
	@echo "make sandbox-down   Остановить и удалить контейнер sandbox"
	@echo "make down           Остановить стек и сохранить данные"
	@echo "make clean          Остановить стек и удалить локальные базы"
	@echo "make status         Показать состояние контейнеров"
	@echo "make logs           Показать логи"
	@echo "make kafka-ui       Запустить панель диагностики Kafka"
	@echo "make kafka-check    Проверить создание topic'ов и обмен сообщениями"
	@echo "make credentials    Показать URL и локального администратора"
	@echo "make telegram-login Создать опциональную Telegram session"
	@echo "make update         Обновить main всех репозиториев и синхронизировать CodeGraph"
	@echo "make agent-context  Контекст репозиториев без секретов (опционально SERVICE=tasks)"
	@echo "make agent-check    Проверить инструкции и команды (STRICT=1 требует все репозитории)"
	@echo "make agent-verify SERVICE=tasks DRY_RUN=1  Показать план проверок выбранного сервиса"

# Подготовка локального env с автоматически сгенерированными секретами
init:
	@./scripts/prepare-env.sh $(ENV_FILE)

# Sandbox и Rating подключаются только при выборе локальных профилей.
SANDBOX_FLAG := $(if $(SANDBOX),--profile sandbox)

# Явная сборка один раз. Миграции используют те же образы, что и сервисы.
up start: init
	@./scripts/preflight.sh $(ENV_FILE)
	$(if $(filter up,$@),@$(RATING_STACK_ENV) $(LOCAL_COMPOSE) $(SANDBOX_FLAG) --parallel $(BUILD_PARALLEL) build)
	@$(RATING_STACK_ENV) $(LOCAL_COMPOSE) $(SANDBOX_FLAG) up -d --no-build $(if $(filter 1,$(RATING)),--wait) $(if $(filter start,$@),--pull never)
	@./scripts/show-local-info.sh $(ENV_FILE)

rating-up: init
	@$(COMPOSE) -f docker-compose.rating.yml build rating
	@$(COMPOSE) -f docker-compose.rating.yml up -d --no-build --wait rating

# Остановка контейнеров с сохранением данных
down: init
	@$(LOCAL_COMPOSE) --profile diagnostics down --remove-orphans

# Полное удаление контейнеров и локальных баз данных
clean: init
	@$(LOCAL_COMPOSE) --profile diagnostics down -v --remove-orphans

# Перезапуск стека без удаления данных
restart: down up

# Достроить и поднять только sandbox (исполнитель кода) поверх уже запущенного стека
sandbox-up: init
	@./scripts/preflight.sh $(ENV_FILE)
	@$(COMPOSE) build sandbox
	@$(COMPOSE) up -d --profile sandbox

# Остановить и удалить контейнер sandbox (образ и Kafka-топики остаются)
sandbox-down:
	@$(COMPOSE) rm -sf sandbox || true

# Состояние всех контейнеров
status: init
	@$(LOCAL_COMPOSE) --profile diagnostics ps

# Адреса и локальная учётная запись администратора
credentials: init
	@./scripts/show-local-info.sh $(ENV_FILE)

# Интерактивное создание Telegram MTProto session
telegram-login: init
	@./scripts/telegram-login.sh $(ENV_FILE)

# Безопасное обновление репозиториев из manifest и последующая синхронизация CodeGraph.
# Доп. флаги: UPDATE_BRANCH=main (ветка для всех репозиториев), DRY=1 (только план).
update:
	@./scripts/update-repos.sh $(if $(UPDATE_BRANCH),--branch $(UPDATE_BRANCH)) $(if $(DRY),--dry-run)

# Сборка production-образов
build:
	@./scripts/build-images.sh

# Публикация ранее собранных образов
push:
	@PYTHON="$(PYTHON)" ./scripts/push-images.sh

# Логи основных сервисов
logs: init
	@$(COMPOSE) --profile sandbox logs -f kafka users entities tasks task-hunter sandbox api-gateway frontend

# Логи сервисов, обрабатывающих пользовательские запросы
request-logs: init
	@$(COMPOSE) logs -f api-gateway entities tasks task-hunter

# Запуск панели и при необходимости брокера.
kafka-ui: init
	@$(COMPOSE) up -d --no-build kafka-ui

# Проверка Kafka и полного цикла producer/consumer на временном topic'е
kafka-check: init
	@INFRA_ENV_FILE=$(ENV_FILE) ./tests/kafka.sh

# Быстрая проверка инфраструктурных файлов
lint: release-test sandbox-compose-test release-scan-test content-compose-test media-compose-test tasks-catalog-compose-test rating-compose-test local-build-compose-test
	@docker compose --env-file .env.example -f docker-compose.yml config >/dev/null
	@$(PYTHON) -m unittest discover -s tests -p 'test_production_compose.py'
	@sh -n scripts/*.sh tests/integration.sh
	@sh -n tests/kafka.sh
	@sh -n scripts/kafka/topics.sh
	@sh -n tests/kafka-acl-live.sh
	@sh -n scripts/kafka/catalog-tls.sh
	@sh -n tests/catalog-kafka-live.sh
	@sh -n tests/kafka-test-image.sh
	@sh -n tests/kafka-release-perf.sh
	@sh tests/kafka-topics-plan.sh

.PHONY: release-test sandbox-compose-test release-scan-test content-compose-test media-compose-test tasks-catalog-compose-test local-build-compose-test
release-test:
	@$(PYTHON) -m unittest discover -s tests -p 'test_release_manifest.py'
	@$(PYTHON) -m unittest discover -s tests -p 'test_clamav_runtime_smoke.py'

local-build-compose-test:
	@$(PYTHON) -m unittest discover -s tests -p 'test_local_build_compose.py'

sandbox-compose-test:
	@$(PYTHON) -m unittest discover -s tests -p 'test_sandbox_compose.py'

release-scan-test:
	@$(PYTHON) -m unittest discover -s tests -p 'test_release_scan.py'

content-compose-test:
	@$(PYTHON) -m unittest discover -s tests -p 'test_content_compose.py'

media-compose-test:
	@$(PYTHON) -m unittest discover -s tests -p 'test_media_compose.py'

tasks-catalog-compose-test:
	@$(PYTHON) -m unittest discover -s tests -p 'test_tasks_catalog_compose.py'

rating-compose-test:
	@$(PYTHON) -m unittest discover -s tests -p 'test_rating_compose.py'

# Запуск тестов сервисов
test: lint
	$(MAKE) -C ../users test
	cd ../entities && go test ./...
	$(MAKE) -C ../tasks test
	cd ../task-hunter && go test ./...
	$(MAKE) -C ../api-gateway test
	$(MAKE) -C ../recommendations test
	npm --prefix ../frontend run typecheck
	npm --prefix ../frontend run test:ci

# Запуск сквозного GraphQL-сценария на поднятом стеке
integration: init
	@INFRA_ENV_FILE=$(ENV_FILE) ./tests/integration.sh

# Harness не запускает init, не читает .env и не поднимает стек.
agent-context:
	@$(PYTHON) scripts/agent_harness.py context $(if $(SERVICE),--service "$(SERVICE)")

agent-check:
	@$(PYTHON) scripts/agent_harness.py check $(if $(SERVICE),--service "$(SERVICE)") $(if $(filter 1,$(STRICT)),--strict-workspace)

agent-verify:
	@$(PYTHON) scripts/agent_harness.py verify --service "$(SERVICE)" $(if $(filter 1,$(DRY_RUN)),--dry-run) --timeout "$(TIMEOUT)"

agent-harness-test:
	@$(PYTHON) -m unittest discover -s tests -p 'test_agent_harness.py'

# Реальные gateway/recommendations с контролируемыми upstream, без Docker и БД.
.PHONY: recommendations-contract
recommendations-contract:
	@$(PYTHON) tests/recommendations_contract.py

.PHONY: bootstrap bootstrap-test
# Повторный запуск безопасен; внешние задания видны в интерфейсе модератора.
bootstrap:
	$(COMPOSE) run --rm --no-deps catalog-bootstrap

bootstrap-test:
	$(PYTHON) -m unittest discover -s scripts/tests
