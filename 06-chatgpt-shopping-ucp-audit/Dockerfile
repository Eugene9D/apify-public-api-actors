# Apify Python base image (Python 3.12, non-root user "myuser").
FROM apify/actor-python:3.12

COPY --chown=myuser:myuser requirements.txt ./
RUN echo "Python: $(python --version)" \
 && pip install --no-cache-dir -r requirements.txt \
 && pip freeze

COPY --chown=myuser:myuser . ./
RUN python3 -m compileall -q src/

# On the Apify platform APIFY_IS_AT_HOME is set, so src/__main__.py starts the SDK runtime.
CMD ["python3", "-m", "src"]
