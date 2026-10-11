FROM python:3.12-slim
WORKDIR /app
COPY . .
RUN python -c "import compileall,sys; sys.exit(0 if compileall.compile_dir('.', quiet=1) else 1)"
CMD ["python", "app.py"]
