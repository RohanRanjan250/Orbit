"""Pick how to build a repo: its own Dockerfile, or a generated one for Node / Python / static."""
import json
import pathlib

NODE = """FROM node:20-alpine
WORKDIR /app
COPY package*.json ./
RUN {install}
COPY . .
{build}ENV NODE_ENV=production
# numeric uid so Kubernetes' runAsNonRoot can verify it (the image's "node" user)
USER 1000
CMD ["npm", "start"]
"""

PYTHON = """FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd --uid 10001 --create-home app
USER 10001
CMD {cmd}
"""

STATIC = """FROM busybox:1.36
COPY . /www
USER 65534
CMD ["sh", "-c", "httpd -f -v -p ${PORT:-8080} -h /www"]
"""


def detect(src: pathlib.Path) -> tuple[str, str | None]:
    """Return (stack, generated_dockerfile_or_None)."""
    if (src / "Dockerfile").exists():
        return "dockerfile", None
    pkg = src / "package.json"
    if pkg.exists():
        try:
            scripts = json.loads(pkg.read_text()).get("scripts", {})
        except json.JSONDecodeError:
            scripts = {}
        install = "npm ci" if (src / "package-lock.json").exists() else "npm install --omit=dev"
        build = "RUN npm run build\n" if "build" in scripts else ""
        return "node", NODE.format(install=install, build=build)
    if (src / "requirements.txt").exists():
        if (src / "Procfile").exists():
            line = (src / "Procfile").read_text().split("web:", 1)[-1].strip().splitlines()[0]
            cmd = json.dumps(["sh", "-c", line])
        elif (src / "main.py").exists():
            cmd = json.dumps(["python", "main.py"])
        else:
            cmd = json.dumps(["python", "app.py"])
        return "python", PYTHON.format(cmd=cmd)
    if (src / "index.html").exists():
        return "static", STATIC
    return "unknown", None
