# Infra

Локальное окружение Overmindv запускает `users`, `entities`, `tasks`, `task-hunter`, `api-gateway`, `frontend`, Kafka и отдельный PostgreSQL для каждого сервиса-владельца данных. Исполнитель кода `sandbox` — профильный сервис: он не нужен unit/integration-тестам (programming-сабмиты проходят до статуса `queued`) и поднимается отдельно (`make up SANDBOX=1`).

Для пилота с отдельным исполнителем см. [схему размещения](docs/deployment.md).

## Быстрый запуск

Нужен только запущенный Docker Desktop. Из каталога `infra` выполните:

```bash
make up
```

Команда сама:

- создаст `.env`, если его ещё нет;
- сгенерирует пароли PostgreSQL, JWT secret и внутренние service tokens;
- соберёт один образ на сервис и переиспользует его при миграции. Параллельность сборки по умолчанию 2. При нехватке памяти используйте `make up BUILD_PARALLEL=1`;
- запустит PostgreSQL, применит миграции и поднимет Kafka в KRaft-режиме;
- создаст Kafka topic'и запросов на выполнение кода и результатов;
- поднимет backend, gateway и frontend;
- дождётся healthchecks;
- покажет адреса и локальный пароль администратора.

После первой сборки используйте `make start`, если код и Dockerfile не менялись.
Он запускает локальные образы без сборки и скачивания и применяет нужные
миграции. Передавайте те же
`SANDBOX=1` и `RATING=1`, с которыми собирали нужные профили. После изменения
исходников или миграций используйте `make up`.

Никакие API-ключи для обычной разработки не нужны. Сгенерированные значения отмечены комментарием в `.env.example`, сохраняются только в локальном `.env` и не попадают в git.

После запуска:

- frontend — `http://localhost:3000`;
- GraphQL — `http://localhost:8081/graphql`;
- Media API — `http://localhost:8085` (только для диагностики; frontend использует gateway);
- MinIO API/Console — `http://localhost:9000` / `http://localhost:9001`;
- Kafka с хост-машины — `localhost:29092`;
- admin email — `admin@overmindv.local`;
- сгенерированный admin password — в выводе `make up` или `make credentials`.

Если стандартный порт занят, измените только нужное значение в `.env`: `FRONTEND_PORT`, `API_GATEWAY_PORT`, `KAFKA_PORT`, `USERS_POSTGRES_PORT`, `ENTITIES_POSTGRES_PORT` или `TASKS_POSTGRES_PORT`.

`make init` генерирует `ENTITIES_GATEWAY_TOKEN` для Gateway и Entities.
Заданный токен не меняется и должен отличаться от `ENTITIES_SNAPSHOT_TOKEN`.
Tasks получает только `TASKS_ENTITIES_URL` и проверяет тему перед публикацией задачи.

## Основные команды

```bash
make up                     # собрать и запустить стек (без sandbox)
make start                  # запустить уже собранные образы
make up SANDBOX=1           # то же + исполнитель кода sandbox (нужен для verdict по programming-задачам)
make up RATING=1            # то же + локальный Rating
make rating-up              # только Rating, его PostgreSQL и общий брокер
make sandbox-up             # достроить sandbox поверх уже работающего стека
make up BUILD_PARALLEL=1    # сборка образов строго по одному (минимум RAM при сборке)
make status                 # показать состояние контейнеров
make logs                   # показать общие логи
make kafka-ui               # открыть панель диагностики Kafka
make kafka-check            # проверить topic'и и полный producer/consumer flow
make credentials            # показать локальный URL и admin credentials
make down                   # остановить и сохранить базы
make clean                  # остановить и удалить локальные базы/volumes
make integration            # проверить полный GraphQL-сценарий
```

`tasks` и `task-hunter` доступны только во внутренней Docker-сети. Frontend обращается только к `api-gateway`.

## Локальный Rating

Для первого запуска клонируйте [репозиторий Rating](https://github.com/overmindv/rating)
в соседний каталог `rating`. Из `infra` выполните `make rating-up`.
Эта команда запускает брокер, создаёт топики, применяет миграции отдельной БД
и ждёт готовности Rating. Для запуска вместе с остальными сервисами используйте
`make up RATING=1`. По желанию добавьте `SANDBOX=1` для проверки программного кода.
Для просмотра и остановки используйте `make status RATING=1` и
`make down RATING=1`. Если нужен полный сброс локальных данных, передайте
`RATING=1` в `make clean`, чтобы удалить также том Rating.

Полный запуск с `RATING=1` включает публикацию событий редакторского вклада
в Content. Rating читает `content.contribution.v1` в группе `rating-editorial-v1`.
На брокере с ACL право чтения получает `User:rating`. Он также читает
`content.material.v1` в группе `rating-withdrawals-v1` для отмены баллов
за отозванную ревизию. Сервис и его БД
доступны только внутри Docker-сети. Для чтения рейтинга нужны запущенные
Users. Полный `make up RATING=1` передаёт обоим сервисам отдельный
`RATING_USERS_TOKEN`. Токен доступа к самому Rating хранится отдельно в
`RATING_HTTP_TOKEN`. При полном запуске Gateway принимает запросы
`leaderboard`, `myRating` и `scoreHistory` через GraphQL.

Учебные начисления включаются через `RATING_LEARNING_ENABLED=true`. Rating
читает `learning.outcome.v1` в группе `rating-solve-v1` и `learning.goal.v1`
в группе `rating-goal-v1`. На защищённом брокере обеим группам и обоим топикам
выдаётся право чтения для `User:rating`. Включайте после обновления
Recommendations и Tasks до версий с совместимым полем `difficulty`.

## Kafka для выполнения кода

Для диагностики запустите `make kafka-ui` и откройте
`http://localhost:8086`. Порт можно задать через `KAFKA_UI_PORT`.
Обычный запуск включает брокер Kafka. Панель запускается отдельно и
останавливается вместе со стеком командой `make down`.

Список топиков, ACL и порядок перехода на новую версию: [инструкция](docs/kafka-topics.md).

Используется официальный закреплённый образ `apache/kafka:4.3.1` в KRaft-режиме, поэтому ZooKeeper не нужен. Topic'и создаются автоматически и идемпотентно после готовности брокера:

- `code-execution.requests.v1` — `tasks` публикует запросы, `sandbox` читает их;
- `code-execution.results.v1` — `sandbox` публикует результаты, `tasks` читает их;
- `code-execution.retry.v1`, `code-execution.events.v1`, `code-execution.deadletter.v1` — служебные топики `sandbox` (ретраи, события, dead-letter).

Топики имеют по `KAFKA_TOPIC_PARTITIONS` (по умолчанию 3) partition, replication factor `1` для одноброкерного окружения и retention семь суток. Автоматическое создание произвольных topic'ов отключено, чтобы опечатка в имени не создавала новый канал данных.

Bootstrap servers:

- из контейнеров Docker Compose — `kafka:9092`;
- с хост-машины — `localhost:29092` или порт из `KAFKA_PORT`.

`sandbox` разворачивается в этом же Compose-проекте и подключается к `kafka:9092`. Это профильный сервис: `make up` его не собирает; включить — `make up SANDBOX=1` или `make sandbox-up`. Без sandbox программинг-сабмиты `tasks` остаются в статусе `queued` (verdict не выставляется) — для unit/integration-тестов это не мешает: `make integration` доходит до `queued` и не ждёт вердикт. По умолчанию используется `SANDBOX_EXECUTOR_TYPE=fake` (мгновенный исполнитель без gojudge), что позволяет проверить полный цикл `tasks → sandbox → tasks` без тяжёлых образов.

Для реального исполнения кода включите gojudge:

```bash
# в .env:
SANDBOX_EXECUTOR_TYPE=gojudge
SANDBOX_FEATURE_FAKE_EXECUTOR=false
SANDBOX_FEATURE_GOJUDGE_EXECUTOR=true
# затем поднимите worker, runner и компилятор:
docker compose --env-file .env --profile sandbox --profile gojudge up -d --build sandbox gojudge gojudge-compiler
```

Runner и компилятор используют один образ и отдельные tmpfs. Worker обращается к ним
во внутренней сети `sandbox-runtime`; их порты не публикуются на хосте.

Используйте UUID решения как Kafka message key: так запрос и повторные события одного решения сохраняют порядок в одной partition. Рекомендуемые consumer groups: `sandbox-code-execution-v1` для запросов и `tasks-code-results-v1` для результатов. Имена topic'ов и параметры хранения задаются через `KAFKA_REQUESTS_TOPIC`, `KAFKA_RESULTS_TOPIC`, `KAFKA_RETRY_TOPIC`, `KAFKA_EVENTS_TOPIC`, `KAFKA_DEADLETTER_TOPIC`, `KAFKA_TOPIC_PARTITIONS` и `KAFKA_RETENTION_MS`.

Локальные listeners используют `PLAINTEXT` и предназначены только для разработки.

Compose создает отдельный топик `learning.outcome.v1` для оцененных решений.
По умолчанию Tasks не пишет в него. Для локальной проверки на синтетических
данных задай `TASKS_LEARNING_OUTCOMES_ENABLED=true`. В общей среде сначала
настрой права: запись только Tasks, чтение только Recommendations.

Для локального приема включи `RECOMMENDATIONS_LEARNING_EVIDENCE_ENABLED=true`.
Recommendations читает `learning.outcome.v1` и тот же
`KAFKA_CONTENT_LEARNING_TOPIC`, который настроен у Content.

## Опциональный Telegram

Telegram-сбор в `task-hunter` по умолчанию выключен. Это позволяет запускать весь основной стек без внешнего аккаунта и MTProto session. API управления очередью и сбор задач по публичным website URL при этом работают.

Для текущей разработки рекомендуется оставить `TASK_HUNTER_TELEGRAM_ENABLED=false` и собирать задачи с сайтов. Bot API не даёт читать произвольную историю чужих публичных каналов: бот получает новые `channel_post` только в каналах, куда его добавили. Поэтому BotFather token не решает задачу сбора существующих постов; отдельный режим пересылки сообщений боту можно добавить позже вместе с фильтром «пост является задачей».

Если нужен сбор из Telegram:

1. Откройте [my.telegram.org](https://my.telegram.org), войдите по номеру телефона и выберите **API development tools**.
2. Создайте приложение. Telegram покажет `api_id` и `api_hash` — это не BotFather token и не токен Telegram-бота.
3. В локальном `.env` заполните:

```dotenv
TASK_HUNTER_TELEGRAM_API_ID=123456
TASK_HUNTER_TELEGRAM_API_HASH=ваш_api_hash
```

4. Создайте закрытую MTProto session:

```bash
TELEGRAM_PHONE=+79990000000 make telegram-login
```

Утилита попросит одноразовый код из Telegram. Если на аккаунте включён 2FA-пароль:

```bash
TELEGRAM_PHONE=+79990000000 TELEGRAM_2FA_PASSWORD='ваш пароль' make telegram-login
```

5. После успешной авторизации установите в `.env`:

```dotenv
TASK_HUNTER_TELEGRAM_ENABLED=true
```

6. Выполните `make up` ещё раз.

Session хранится в `infra/.local/task-hunter/telegram.session`, имеет локальные права `0600` и исключена из git. Не отправляйте этот файл другим разработчикам: он эквивалентен активной авторизации Telegram.

Для website-сбора внешние ключи не требуются. LeetCode и CodeRun читаются напрямую, а публичный Reader fallback Codeforces уже задан в `TASK_HUNTER_CODEFORCES_READER_URL`; при необходимости его можно заменить self-hosted совместимым endpoint.

## Релизы

Локальный `make build` не готовит релиз. Порядок сборки из Git-коммитов и публикации по digest описан в [инструкции по релизам](docs/releases.md).

## Миграции и данные

Каждый сервис использует собственную PostgreSQL. Перед запуском приложения отдельный одноразовый контейнер выполняет `goose up`; вручную накатывать миграции не требуется.

`make down` сохраняет данные. Только `make clean` удаляет PostgreSQL volumes и создаёт чистое окружение при следующем запуске.

## Проверка

Для разработки агентами есть локальный [harness](docs/agent-harness.md):

```bash
make agent-context SERVICE=tasks
make agent-check
make agent-verify SERVICE=tasks DRY_RUN=1
make agent-harness-test
```

Общие правила процесса и OpenSpec: [docs/harness](../docs/harness/README.md).

```bash
make lint
make kafka-check
make test
make integration
```

Интеграционный сценарий проверяет регистрацию, роли, каталог, создание и публикацию choice- и programming-задач, сохранение choice-ответа и загрузку файла programming-решения.

### Привязки логотипов

Для локального запуска задайте отдельный `MEDIA_ENTITIES_TOKEN`.
В production используется другой параметр, `MEDIA_ENTITIES_PRODUCTION_TOKEN`:
64 случайных шестнадцатеричных символа. Без него новые привязки выключены.
Токен передается только в Media и Entities.

`sh scripts/test-logo-bindings.sh` запускает Media и тест Entities на
временных PostgreSQL-базах. Рабочий `.env` не нужен.

## Мониторинг

Мониторинг сервисов вынесен в отдельный [Compose-оверлей](docs/monitoring.md).

## Рекомендации практики

Подключение нового внутреннего сервиса, токен и ограничения: [инструкция](docs/recommendations.md).

## Автоматическое наполнение каталога

После запуска gateway одноразовый `catalog-bootstrap` публикует 64 стартовых упражнения и ставит внешние задачи в очередь импорта. Повтор: `make bootstrap`. Отключение: `CATALOG_BOOTSTRAP_ENABLED=false`; только локальный пакет: `CATALOG_IMPORT_EXTERNAL=false`. [Состав, источники и ограничения](data/README.md).

## Обновление workspace

Из каталога `infra` одна команда обновляет локальные `main` всех репозиториев,
перечисленных в `agent-services.json`, и затем обновляет общий CodeGraph:

```bash
make update
```

Перед первым fetch команда проверяет весь workspace. Незакоммиченные файлы,
незавершённый merge/rebase или разошедшийся с `origin/main` локальный `main`
останавливают обновление с именем проблемного репозитория; локальные данные не
сбрасываются и не прячутся через stash. После устранения причины запусти команду
повторно. Предварительный просмотр без изменений: `make update DRY=1`.

Если индекс уже существует, выполняется `codegraph sync`; иначе —
`codegraph init`. Ошибка любого репозитория не запускает индексацию.
