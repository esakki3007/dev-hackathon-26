 FROM python:3.12-slim
 
WORKDIR /app

RUN apt-get update \
&& apt-get install -y --no-install-recommends libltdl7 libkrb5-3 libgssapi-krb5-2 \
&& rm -rf /var/lib/apt/lists/*
 
# Create virtual environment
RUN python -m venv /opt/venv
 
ENV PATH="/opt/venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
 
# Install Python dependencies
COPY requirements.txt .
 
RUN pip install --no-cache-dir -r requirements.txt
 
# Copy application source
COPY src ./src
 
# Application port
EXPOSE 8080
 
# Start FastAPI
CMD ["uvicorn", "app.main:app", "--app-dir", "/app/src", "--host", "0.0.0.0", "--port", "8080"]
 