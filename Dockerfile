FROM python:3.12-alpine
RUN pip install --no-cache-dir "paho-mqtt>=2.0,<3"
WORKDIR /app
COPY alorair_bridge.py .
EXPOSE 6200
USER nobody
CMD ["python", "-u", "alorair_bridge.py"]
