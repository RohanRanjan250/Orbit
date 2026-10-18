"""Image builders. Both stream every output line to `log`, honour cancel, and enforce a timeout."""
import json
import os
import pathlib
import subprocess
import tempfile
import time

from . import config


def stream_cmd(cmd: list[str], log, should_cancel, timeout_s: int, env: dict | None = None) -> tuple[int | None, str | None]:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                            env={**os.environ, **(env or {})})
    start = last_check = time.monotonic()
    assert proc.stdout
    for line in proc.stdout:
        log(line)
        now = time.monotonic()
        if now - start > timeout_s:
            proc.kill()
            return None, f"build exceeded {timeout_s}s timeout"
        if now - last_check > 2:
            last_check = now
            if should_cancel():
                proc.kill()
                return None, "cancelled"
    return proc.wait(), None


def docker_build(src: pathlib.Path, tag: str, log, should_cancel, timeout_s: int = config.BUILD_TIMEOUT_S):
    """Local Docker (BuildKit via buildx). Returns (image_id, error)."""
    iid = pathlib.Path(tempfile.mkdtemp()) / "iid"
    code, err = stream_cmd(["docker", "build", "--progress=plain", "--iidfile", str(iid), "-t", tag, str(src)],
                           log, should_cancel, timeout_s, env={"DOCKER_BUILDKIT": "1"})
    if err:
        return None, err
    if code != 0:
        return None, f"image build exited with code {code}"
    return iid.read_text().strip(), None


def buildkit_build(src: pathlib.Path, repo: str, tag: str, log, should_cancel,
                   timeout_s: int = config.BUILD_TIMEOUT_S):
    """Remote rootless BuildKit; pushes to the registry. Returns (pull_ref pinned by digest, error)."""
    meta = pathlib.Path(tempfile.mkdtemp()) / "meta.json"
    push_name = f"{config.REGISTRY_PUSH}/{repo}:{tag}"
    cmd = ["buildctl", "--addr", config.BUILDKIT_ADDR, "build",
           "--frontend", "dockerfile.v0", "--local", f"context={src}", "--local", f"dockerfile={src}",
           "--output", f"type=image,name={push_name},push=true",
           "--metadata-file", str(meta), "--progress", "plain"]
    code, err = stream_cmd(cmd, log, should_cancel, timeout_s)
    if err:
        return None, err
    if code != 0:
        return None, f"image build exited with code {code}"
    digest = json.loads(meta.read_text())["containerimage.digest"]
    return f"{config.REGISTRY_PULL}/{repo}@{digest}", None
