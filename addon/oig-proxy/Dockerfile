ARG BUILD_FROM=ghcr.io/home-assistant/base:3.23
FROM ${BUILD_FROM}

WORKDIR /app

# Re-run the OS package upgrade when Supervisor builds a new app version.
COPY config.json /app/config.json

# The add-on uses Bashio for configuration. Remove the inherited template tool.
RUN apk upgrade --no-cache \
    && apk add --no-cache python3 py3-pip dnsmasq tcpdump \
    && rm -f /usr/bin/tempio

COPY requirements.txt /app/requirements.txt
RUN pip3 install --break-system-packages --no-cache-dir -r /app/requirements.txt

COPY . /app/

COPY run /run.sh
RUN chmod +x /run.sh

# The HA s6 entrypoint initializes /run. The startup script also writes DNS
# configuration under /etc and starts dnsmasq on the host's port 53.
# Keep the inherited user until startup privileges and /data upgrades can be tested separately.
# nosemgrep: dockerfile.security.missing-user.missing-user
CMD ["/run.sh"]
