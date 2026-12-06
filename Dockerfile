FROM python:3.11-slim

WORKDIR /code

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ app/
COPY scheduler_leads.py .
COPY scheduler_reminders.py .
COPY scheduler_leads_sms.py .
COPY scheduler_tebra_sync.py .

# ONE worker: booking locks / caches are per process.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
