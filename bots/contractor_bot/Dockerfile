FROM python:3.12-slim

WORKDIR /bot
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py api.py ./contractor_bot/
CMD ["python", "-m", "contractor_bot.main"]
