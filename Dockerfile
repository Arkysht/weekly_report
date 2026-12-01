FROM python:3.10-slim

WORKDIR /app

# Логи сразу в stdout (видны в Portainer / docker logs)
ENV PYTHONUNBUFFERED=1

# Копируем requirements и ставим зависимости Python
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Копируем код бота (config.py и data/ исключены в .dockerignore,
# они монтируются через volumes в docker-compose.yml)
COPY . .

# Бот работает постоянно: слушает админку и сам делает рассылку по расписанию
CMD ["python", "bot.py"]
