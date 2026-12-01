FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN groupadd -g 10001 monitor && useradd -u 10001 -g 10001 -M monitor \
    && install -d -o monitor -g monitor -m 0700 /data
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY monitor ./monitor
USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "monitor"]
