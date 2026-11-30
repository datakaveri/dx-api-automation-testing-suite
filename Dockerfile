# UI:   docker run -p 8090:8090 -v ltk-results:/data/results ltk
# Test: docker run --rm --user $(id -u):0 -v ltk-results:/data/results -v /etc/ltk/secrets:/data/secrets:ro ltk run -t <target> -p smoke --yes
FROM grafana/k6:2.4.0 AS k6

FROM python:3.14-slim
COPY --from=k6 /usr/bin/k6 /usr/local/bin/k6
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN mkdir -p /data/results /data/secrets && chown -R 1000:0 /data && chmod -R g=u /data && chmod g+s /data/results
ENV LTK_RESULTS_DIR=/data/results LTK_SECRETS_DIR=/data/secrets PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
USER 1000:0
VOLUME /data/results
EXPOSE 8090
ENTRYPOINT ["./ltk"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8090"]
