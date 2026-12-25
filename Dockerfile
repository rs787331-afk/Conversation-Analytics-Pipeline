FROM python:3.11-slim
WORKDIR /app

# Module deps + post_call_file_prep deps (step 4 runs inside this container)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt pandas psycopg2-binary

COPY app ./app
COPY scripts ./scripts

ENV RUNS_DIR=/data/runs \
    POST_CALL_PREP_DIR=/prep \
    POST_CALL_PREP_PYTHON=/usr/local/bin/python

EXPOSE 3007
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "3007"]
