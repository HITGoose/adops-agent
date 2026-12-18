FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/adops

COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && useradd --no-create-home --uid 10001 adops \
    && install -d -o adops -g adops /tmp/adops-embeddings

COPY requirements-runtime.txt .
RUN python -m pip install --no-cache-dir -r requirements-runtime.txt

COPY requirements-graph.txt .
RUN python -m pip install --no-cache-dir -r requirements-graph.txt
RUN install -d -o adops -g adops /srv/adops/snapshots

COPY app ./app
USER 10001

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
