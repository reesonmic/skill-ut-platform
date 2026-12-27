FROM python:3.14-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn psycopg2-binary
COPY . .
ENV PYTHONUNBUFFERED=1
ENV PYTHONUTF8=1
EXPOSE 8000
# 重试队列和停止信号由进程内的 JobManager 统一管理。
CMD ["gunicorn", "-w", "1", "--threads", "8", "-b", "0.0.0.0:8000", "skillut.web.wsgi:app"]