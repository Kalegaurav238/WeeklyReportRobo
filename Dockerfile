FROM python:3.11-slim

# Install system dependencies for Pillow and Tesseract OCR
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    libgl1 \
    libglib2.0-0 \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy dependency requirements
COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

# Invalidate cache on code updates
ARG CACHEBUST=1
COPY . .

# Create persistent storage directories
RUN mkdir -p /app/media_uploads /app/reports /app/data && chmod 777 /app /app/media_uploads /app/reports /app/data

ENV PYTHONUNBUFFERED=1
ENV DATABASE_URL=sqlite:////app/data/attendance.db
ENV MEDIA_STORAGE_DIR=/app/media_uploads

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
