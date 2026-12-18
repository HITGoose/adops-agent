FROM backend

USER root
WORKDIR /srv/adops

COPY requirements.txt mcp-requirements.txt
RUN python -m pip install --no-cache-dir -r mcp-requirements.txt

COPY server.py .
COPY tools ./tools
USER 10001

CMD ["python", "server.py"]
