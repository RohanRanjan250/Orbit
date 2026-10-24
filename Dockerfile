FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
# Docker CLI + buildx so builds go through BuildKit (layer cache, plain progress logs)
COPY --from=docker:27-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker/buildx-bin:latest /buildx /usr/libexec/docker/cli-plugins/docker-buildx
# buildctl talks to the in-cluster rootless BuildKit daemon (k8s runtime)
COPY --from=moby/buildkit:latest /usr/bin/buildctl /usr/local/bin/buildctl
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PYTHONUNBUFFERED=1
CMD ["uvicorn", "orbit.api:app", "--host", "0.0.0.0", "--port", "8000"]
