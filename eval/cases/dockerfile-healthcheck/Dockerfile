FROM python:3.12-alpine
HEALTHCHECK --interval=fast CMD wget -q -O- localhost:8080 || exit 1
USER 10001
CMD ["python", "-m", "http.server", "8080"]
