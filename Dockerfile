FROM python:3.11-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends openjdk-17-jdk-headless \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p build \
    && javac -encoding UTF-8 -d build android/widget/TextView.java RandomPredictionEngine.java PredictionBridge.java

CMD ["python", "bot.py"]
