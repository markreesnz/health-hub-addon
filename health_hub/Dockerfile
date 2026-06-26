FROM python:3.12-alpine
WORKDIR /app
COPY server.py index.html config.json program.json run.sh ./
RUN chmod +x run.sh
EXPOSE 8768
CMD ["./run.sh"]
