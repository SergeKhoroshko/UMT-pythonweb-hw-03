FROM python:3.11-slim

# Не створювати .pyc і не буферизувати вивід — так логи видно одразу.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Спочатку залежності — цей шар кешується і не перезбирається при зміні коду.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py ./
COPY templates/ ./templates/
COPY static/ ./static/

# Тека для data.json. Оголошена як volume, щоб дані жили поза контейнером.
RUN mkdir -p /app/storage
VOLUME ["/app/storage"]

EXPOSE 3000

CMD ["python", "main.py"]
