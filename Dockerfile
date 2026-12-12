# syntax=docker/dockerfile:1

# ---- builder: install dependencies into an isolated venv ----
FROM python:3.12-slim AS builder

# uv is pinned by digest-free tag; --frozen below makes the *dependency* set exact
# regardless, since it refuses to build if uv.lock disagrees with pyproject.toml.
COPY --from=ghcr.io/astral-sh/uv:0.10 /uv /bin/uv

# UV_PROJECT_ENVIRONMENT is what redirects `uv sync` to an absolute path; VIRTUAL_ENV
# is not (uv sync manages the *project* env, which otherwise defaults to ./.venv and
# would leave the copied /opt/venv empty).
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /app
# Only the lockfile and manifest, so this layer caches until dependencies change
# (app code lands in the runtime stage below and doesn't bust it).
COPY pyproject.toml uv.lock ./
# --no-dev: no pytest/ruff in the image. --no-install-project: the bot is a package that
# is run (`python -m wwstatsbot`), never installed — there is no build backend.
RUN uv sync --frozen --no-dev --no-install-project

# ---- catalogs: compile the translators' .po files into the .mo files gettext reads ----
# A separate stage because Babel is a dev-time tool and must not ride into the runtime image.
# The .mo files are build output and are not committed (see .gitignore), so without this the
# image would hold the .po sources and the bot would answer every language in English — with
# nothing but an `i18n_catalog_missing` log line to say so.
FROM python:3.12-slim AS catalogs
COPY --from=ghcr.io/astral-sh/uv:0.10 /uv /bin/uv
ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/babel-venv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-default-groups --group i18n
COPY wwstatsbot/locales/ ./locales/
# `pybabel compile` exits non-zero when it finds no catalogs, which is the normal state of a
# bot with no translation merged yet, so compile only when there is something to compile. A
# .po that is *broken* still fails the build here, which is what we want.
RUN if find locales -name '*.po' | grep -q .; then \
        /opt/babel-venv/bin/pybabel compile -d locales --statistics; \
    else \
        echo "no .po catalogs yet; nothing to compile"; \
    fi

# ---- runtime: minimal image with only the venv + app code ----
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    HEALTH_PORT=8080

# Required at runtime (no default for the token — must be supplied):
#   BOT_TOKEN      Telegram bot token                 (required)
#   DATABASE_URL   postgresql://user:pass@host/db      (required)
#   SUPERUSER_ID   Telegram id allowed to manage admins (optional)
#   LOG_GROUP_ID   chat id for error reports           (optional)
#   HEALTH_PORT    port for /healthz & /readyz probes  (optional, default 8080)
#   LOG_LEVEL      DEBUG/INFO/WARNING/...               (optional, default INFO)
#   LOG_FORMAT     json | console                       (optional, default json off a TTY)
#   REDIS_URL      redis://host:port/db for persistence (optional; /allinfo buttons
#                                                        survive restarts when set)
#   WEBHOOK_URL    public base URL, e.g. https://bot.example.com (optional; unset =
#                                                        long polling, which is the default)
#   WEBHOOK_PATH   path the webhook is served on        (optional, default /telegram)
#   WEBHOOK_SECRET token Telegram echoes back           (optional; derived from BOT_TOKEN
#                                                        when unset, so replicas agree)

# Copy the prebuilt virtualenv from the builder stage.
COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
# One COPY for the whole application, and that is the point of it being one package. This
# was `COPY *.py ./` plus a COPY per sub-directory, a glob that does not recurse: a package
# added without its own line still built a valid image, and the bot then died at startup
# with ModuleNotFoundError. The docker CI job still runs the module for that reason.
COPY wwstatsbot/ ./wwstatsbot/
# Laid over the package's own locales/ so the compiled .mo files sit beside their .po sources,
# where i18n.LOCALE_DIR looks for them.
COPY --from=catalogs /app/locales/ ./wwstatsbot/locales/

# Run as an unprivileged user.
RUN useradd --create-home --uid 10001 appuser
USER appuser

EXPOSE 8080

# Container-level liveness check (stdlib only; slim has no curl).
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import os,urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('HEALTH_PORT','8080'), timeout=2).status==200 else 1)"

CMD ["python", "-m", "wwstatsbot"]
