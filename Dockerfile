FROM python:3.10-slim

WORKDIR /app

# Копируем requirements и ставим зависимости Python
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Копируем код бота (config.py и accounts_config.py исключены в .dockerignore,
# они монтируются через volumes в docker-compose.yml)
COPY . .

# Команда по умолчанию при запуске контейнера
CMD ["python", "weekly_report.py"]