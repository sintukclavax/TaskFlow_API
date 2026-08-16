# TaskFlow API

A Django REST Framework API for projects & tasks with JWT auth, per-user authorization, Celery-backed notifications, and a Redis-cached, filterable task search.

## Tech stack

- Django 4.2 + Django REST Framework
- PostgreSQL (database)
- Redis (cache backend + Celery broker/result store)
- Celery (background jobs) + Celery beat (scheduled jobs)
- SimpleJWT (authentication)
- Argon2 (password hashing)

## Why Celery and Redis

The spec required background jobs for notifications ("Celery, RQ, Django-Q, or equivalent — not synchronously inside the request/response cycle") and a Redis-backed cache for `GET /tasks`. Concretely, here's why this project uses Celery + Redis rather than the alternatives:

**Why Celery for the background jobs**

- Two different kinds of job are needed here: an **event-driven** one (send a notification when a task is reassigned — triggered from inside a request) and a **scheduled** one (check for overdue tasks every few minutes, independent of any request). Celery covers both with one dependency: `.delay()` for the event-driven case ([`notify_reassignment.delay(...)`](app/views.py#L92)) and the built-in **Celery beat** scheduler for the periodic case ([`CELERY_BEAT_SCHEDULE`](project/settings.py#L202-L207) → `check_overdue_tasks` every 5 minutes).
- RQ (Redis Queue) is simpler but has no scheduler built in — you'd need to bolt on `rq-scheduler` just to get the overdue check. Django-Q has scheduling too but a smaller ecosystem. Celery is the most mature, most widely-used option for a Django project that needs both job types, with better retry/monitoring support if this ever needs to scale.
- Task creation stays fast: `perform_update()` just calls `.delay()`, which pushes a message onto the queue and returns immediately — the HTTP response doesn't wait on notification creation, satisfying "must run via a background job, not synchronously."

**Why Redis for both the cache and the Celery broker**

- `GET /tasks` needed a cache-backed implementation per the spec, and Redis is the standard choice for a Django cache backend (via `django-redis`) — fast, supports TTLs natively, and supports pattern-based key deletion (`delete_pattern`), which is exactly what's needed for the cache invalidation strategy (wipe `tasks_list:<user_id>:*` for every affected user on a task write).
- Celery needs a broker (to queue messages) and, optionally, a result backend. Since Redis was already a hard requirement for caching, reusing it for Celery too (on a separate logical DB index — `redis://localhost:6379/1` vs `/0`) avoids introducing a second piece of infrastructure (e.g. RabbitMQ) for a project this size. One Redis instance, two roles, one thing to run and monitor.

## Prerequisites

- Python 3.11+
- PostgreSQL running, with a database already created
- Redis running (`redis-server`)

## Setup

**1. Clone and create a virtual environment**

```bash
cd project
python3 -m venv venv
source venv/bin/activate
```

**2. Install dependencies**

```bash
pip install -r requirements.txt
```

**3. Configure environment variables**

Create a `.env` file in the project root (same folder as `manage.py`):

```env
DB_NAME=taskflow
DB_USER=<your_postgres_user>
DB_PASSWORD=<your_postgres_password>
DB_HOST=localhost
DB_PORT=5432

SECRET_KEY=<a-long-random-string>
DEBUG=True

REDIS_URL=redis://localhost:6379/0
CELERY_BROKER_URL=redis://localhost:6379/1
CELERY_RESULT_BACKEND=redis://localhost:6379/1
```

`.env` is gitignored — never commit real credentials.

**4. Create the database** (if it doesn't exist yet)

```bash
createdb taskflow
```

**5. Run migrations**

```bash
python manage.py migrate
```

**6. (optional) Create an admin user**

```bash
python manage.py createsuperuser
```

## Running the app

Four processes, each in its own terminal (all from the project root, with `venv` activated):

| Process | Command | Role |
|---|---|---|
| Redis | `redis-server` | cache backend + Celery broker/result store |
| Django | `python manage.py runserver` | serves the HTTP API |
| Celery worker | `celery -A project worker -l info` | executes background jobs |
| Celery beat | `celery -A project beat -l info` | fires the periodic overdue-check on a schedule |

PostgreSQL is assumed to already be running.

By default the API is at `http://127.0.0.1:8000`.

## API reference

| Endpoint | Method | Auth | Purpose |
|---|---|---|---|
| `/app/auth/signup/` | POST | none | create a user |
| `/app/auth/login/` | POST | none | obtain JWT access/refresh pair |
| `/app/auth/login/refresh/` | POST | none | exchange refresh token for a new access token |
| `/app/projects/` | GET, POST | JWT | list/create your own projects |
| `/app/projects/{id}/` | GET, PUT, PATCH, DELETE | JWT | retrieve/update/delete a project you own |
| `/app/tasks/` | GET, POST | JWT | list (filterable, paginated, cached) / create tasks |
| `/app/tasks/{id}/` | GET, PUT, PATCH, DELETE | JWT | retrieve/update/delete a task |
| `/app/notifications/` | GET | JWT | list your own notifications |
| `/app/notifications/{id}/` | GET | JWT | retrieve a notification |
| `/health/` | GET | none | DB + Redis connectivity check |
| `/metrics/` | GET | none | Prometheus-style usage counters |

`GET /app/tasks/` supports `?status=`, `?assignee=`, `?due_date_after=`, `?due_date_before=`, and `?page=`.

A ready-to-import Postman collection is at [postman_collection.json](postman_collection.json) — set its `base_url` variable to match wherever you run the server.

## How it works

### 1. Signup / Login (JWT)

1. `POST /app/auth/signup/` → `SignupView` → `SignupSerializer.create()` calls `User.objects.create_user(...)`, which hashes the password with **Argon2** (configured as the first hasher in `project/settings.py`) before it ever touches the DB. The response never includes the password field.
2. `POST /app/auth/login/` → SimpleJWT's `TokenObtainPairView` checks the hash and returns `{access, refresh}`.
3. Every other endpoint requires `Authorization: Bearer <access>` — enforced globally by `DEFAULT_AUTHENTICATION_CLASSES` / `DEFAULT_PERMISSION_CLASSES` in settings, so `IsAuthenticated` is the default unless a view opts out (`AllowAny` on signup/health/metrics).
4. When the access token expires (30 min), `POST /app/auth/login/refresh/` trades the refresh token for a new pair (refresh tokens rotate).

JWT was chosen over session auth so the API stays stateless and works for non-browser clients (mobile apps, SPAs) without sharing session storage across instances.

### 2. Projects & Tasks (authorization, not just authentication)

- `ProjectViewSet.get_queryset()` filters to `owner=request.user` — a user literally cannot query another user's project into existence, regardless of permission checks.
- `TaskViewSet.get_queryset()` returns tasks where the caller owns the project **or** is the assignee. `IsTaskProjectOwnerOrAssignee` then restricts writes to the project owner only.
- On create, `TaskSerializer.validate_project()` rejects a `project` the caller doesn't own (400, without leaking who owns it).

### 3. Notifications — background, not inline

Two triggers, both handled by Celery tasks in `app/tasks.py` — never run inside the request/response cycle:

- **Reassignment**: `TaskViewSet.perform_update()` captures the assignee before saving, saves, and if it changed, calls `notify_reassignment.delay(...)`. That `.delay()` just pushes a message onto the Redis-backed Celery queue and returns immediately — the HTTP response doesn't wait for the worker.
- **Overdue**: Celery beat fires `check_overdue_tasks` every 5 minutes. It finds tasks past `due_date` that aren't `done` and don't already have an `overdue` notification (dedup prevents repeat notifications on every run).

Both tasks write a `Notification` row and log it via the `app.notifications` logger — that log line is the simulated delivery (no real email/webhook). `NotificationViewSet.get_queryset()` scopes to `user=request.user`, so nobody sees anyone else's notifications.

### 4. Search/filter + Redis cache on `GET /tasks`

1. `TaskFilter` handles `?status=`, `?assignee=`, `?due_date_after=` / `?due_date_before=`; DRF's `PageNumberPagination` handles paging.
2. `TaskViewSet.list()` builds a cache key from `user_id + full querystring`, checks Redis first, and only hits the DB on a miss, caching for 5 minutes.
3. **Invalidation**: any create/update/delete calls `_invalidate_cache_for()`, which does a Redis pattern-delete (`tasks_list:<user_id>:*`) for everyone whose view of the list could have changed (project owner, old assignee, new assignee). That's why a status change is immediately visible on the next list call instead of serving a stale cached page.

### 5. Operational endpoints

- `GET /health` does a live DB cursor check and a Redis set/get round-trip, returning 503 if either fails.
- `GET /metrics` emits Prometheus-exposition-format counters (users, projects, tasks by status, notifications) computed straight from the DB.

Both are `AllowAny` since monitoring systems typically can't hold a JWT.

## Quick end-to-end test

```bash
# 1. Sign up two users
curl -X POST http://127.0.0.1:8000/app/auth/signup/ -H "Content-Type: application/json" \
  -d '{"username":"alice","email":"alice@example.com","password":"AlicePass123"}'
curl -X POST http://127.0.0.1:8000/app/auth/signup/ -H "Content-Type: application/json" \
  -d '{"username":"bob","email":"bob@example.com","password":"BobPass123"}'

# 2. Log in as alice
curl -X POST http://127.0.0.1:8000/app/auth/login/ -H "Content-Type: application/json" \
  -d '{"username":"alice","password":"AlicePass123"}'
# -> copy the "access" token from the response

# 3. Create a project (replace <TOKEN>)
curl -X POST http://127.0.0.1:8000/app/projects/ -H "Authorization: Bearer <TOKEN>" \
  -H "Content-Type: application/json" -d '{"name":"Launch Plan"}'

# 4. Create a task on it (replace <PROJECT_ID>)
curl -X POST http://127.0.0.1:8000/app/tasks/ -H "Authorization: Bearer <TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"project":<PROJECT_ID>,"title":"Write docs","status":"todo"}'

# 5. Reassign it to bob (replace <TASK_ID> and <BOB_USER_ID>) - fires a Celery notification
curl -X PATCH http://127.0.0.1:8000/app/tasks/<TASK_ID>/ -H "Authorization: Bearer <TOKEN>" \
  -H "Content-Type: application/json" -d '{"assignee":<BOB_USER_ID>}'

# 6. Log in as bob and check notifications
curl -X POST http://127.0.0.1:8000/app/auth/login/ -H "Content-Type: application/json" \
  -d '{"username":"bob","password":"BobPass123"}'
curl http://127.0.0.1:8000/app/notifications/ -H "Authorization: Bearer <BOB_TOKEN>"
```
