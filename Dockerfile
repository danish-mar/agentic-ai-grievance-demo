FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    USE_TF=0 \
    DECISION_BACKEND=gemini \
    EMBEDDING_MODEL=local \
    PORT=5050

COPY --from=ghcr.io/astral-sh/uv:0.7.12 /uv /bin/uv
COPY pyproject.toml uv.lock README.md ./
COPY src ./src

RUN uv sync --frozen --no-dev \
    && uv pip install --no-deps waitress

EXPOSE 5050
CMD ["sh", "-c", "uv run --no-sync waitress-serve --call --host=0.0.0.0 --port=${PORT} demo_zero.web:create_app"]
