FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MPLBACKEND=Agg OMP_THREAD_LIMIT=1 OPENBLAS_NUM_THREADS=1 DATA_DIR=/app/data
WORKDIR /usr/src/app
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py airports.csv navaids.csv ./
CMD ["python", "-u", "bot.py"]
