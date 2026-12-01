FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY tool_api.py ./
COPY --chmod=755 bin/kubectl ./bin/kubectl

USER 65534:65534
CMD ["python3", "tool_api.py", "serve", "--host", "0.0.0.0"]
