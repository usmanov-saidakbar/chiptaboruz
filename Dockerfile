FROM python:3.12-slim
WORKDIR /app
COPY bot.py i18n.py ./
RUN mkdir /data
ENV DATABASE_PATH=/data/tickets.sqlite3 PYTHONUNBUFFERED=1
CMD ["python", "bot.py"]
