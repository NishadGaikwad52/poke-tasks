FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py README.md ./
COPY tests ./tests

ENV PYTHONUNBUFFERED=1
EXPOSE 10000
CMD ["sh", "-c", "exec python app.py"]
