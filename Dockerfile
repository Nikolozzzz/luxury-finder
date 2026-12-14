# Playwright image already contains Chromium and its system libraries.
FROM mcr.microsoft.com/playwright/python:v1.66.0-noble

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY config ./config

RUN mkdir -p /app/data

# Both bots, each in its own process (see app/run_all.py).
# docker-compose.yml overrides this to run one bot per container.
CMD ["python", "-m", "app.run_all"]
