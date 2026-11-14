FROM python:3.12-slim
WORKDIR /app
COPY . .
RUN pip install --no-cache-dir django==5.1.4
RUN python manage.py collectstatic --noinput
USER 10001
CMD ["python", "-m", "http.server", "8080"]
