FROM python:3.12-slim

WORKDIR /app

COPY syco23-resolver/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY syco23-resolver/app.py .
COPY api/_resolvers.py ./_resolvers.py
COPY api/_backend_shared.py ./_backend_shared.py

EXPOSE 8000

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
