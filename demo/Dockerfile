FROM python:3.12-alpine
ARG FAIL_AFTER=0
ENV FAIL_AFTER=$FAIL_AFTER
WORKDIR /app
COPY checkout.py .
USER nobody
CMD ["python3", "checkout.py"]
