FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# State 应该挂载持久卷到这里
ENV STATE_DIR=/data/state
ENV AVATAR_DIR=/data/avatars

CMD ["python", "-u", "bot.py"]
