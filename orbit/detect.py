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

# busybox httpd's built-in MIME table is short; browsers refuse module scripts sent as octet-stream.
_SERVE = r"""RUN printf '.js:text/javascript\n.mjs:text/javascript\n.json:application/json\n.svg:image/svg+xml\n.webp:image/webp\n.avif:image/avif\n.ico:image/x-icon\n.woff:font/woff\n.woff2:font/woff2\n.wasm:application/wasm\n.txt:text/plain\n.xml:application/xml\n' > /etc/httpd.conf
USER 65534
CMD ["sh", "-c", "httpd -f -v -p ${PORT:-8080} -h /www -c /etc/httpd.conf"]
"""

STATIC = """FROM busybox:1.36
COPY . /www
""" + _SERVE

# A package.json with a build script but no start script is a static site (Vite, CRA, Astro...):
# build it with Node, then serve the output folder from busybox.
NODE_STATIC = """FROM node:20-alpine AS build
WORKDIR /app
COPY package*.json ./
RUN {install}
COPY . .
RUN npm run build
RUN for d in dist build out; do if [ -f "$d/index.html" ]; then cp -r "$d" /site && exit 0; fi; done; \\
    echo "npm run build wrote no dist/, build/ or out/ with an index.html" >&2; exit 1

FROM busybox:1.36
COPY --from=build /site /www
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
        lock = (src / "package-lock.json").exists()
        if "build" in scripts and "start" not in scripts:
            # the build tools are usually devDependencies, so install them
            return "node-static", NODE_STATIC.format(install="npm ci" if lock else "npm install") + _SERVE
        install = "npm ci" if lock else "npm install --omit=dev"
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
