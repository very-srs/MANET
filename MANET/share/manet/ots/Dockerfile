# The proxy image is pinned per architecture by build-bundle.sh.
ARG PROXY_BASE=nginx:alpine

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev patch
COPY python-constraints.txt /tmp/
RUN python -m venv --without-pip /opt/ots \
 && python -m pip --python /opt/ots/bin/python install --no-cache-dir --no-compile -c /tmp/python-constraints.txt \
    'https://files.pythonhosted.org/packages/ef/c6/598bb75a790f756b7427e54022d8c12eae9dcafc07cc75eb58921147a2ce/opentakserver-1.8.4-py3-none-any.whl#sha256=8a070314d34ae9f280599e4097f188b3256d93a27f0ea8de77bcaf8c03af8181'
COPY 0001-mesh-client-certificate-policy.patch 0002-offline-bootstrap.patch 0003-service-signing-identity.patch \
     0004-federation-reconnect.patch 0005-federation-event-stream.patch \
     0006-federate-group-mappings.patch 0007-radio-phone-issuers.patch /tmp/
WORKDIR /opt/ots/lib/python3.13/site-packages
RUN for patchfile in /tmp/*.patch; do \
        patch --batch --forward --fuzz=0 --dry-run -p1 < "$patchfile" && \
        patch --batch --forward --fuzz=0 -p1 < "$patchfile" || exit 1; \
    done && /opt/ots/bin/python -m py_compile opentakserver/mesh_client_policy.py opentakserver/app.py \
       opentakserver/defaultconfig.py opentakserver/eud_handler/EudServerSSL.py \
       opentakserver/models/Token.py opentakserver/fed_client/fed_daemon.py \
       opentakserver/fed_client/fed_client.py opentakserver/fed_client/RabbitMQAsyncClient.py \
       opentakserver/models/FederateGroups.py opentakserver/blueprints/ots_api/token_api.py \
       opentakserver/blueprints/ots_api/federation_api.py opentakserver/blueprints/marti_api/mission_marti_api.py
# The icon sets OTS would otherwise download from GitHub on first start.
ADD --checksum=sha256:7733ac2d1959d2ab68b1e23d5b886b2847a5551f121110be59e6ef9a0299ce3a \
    https://github.com/brian7704/OpenTAKServer-Installer/raw/60db00e1ac40d9ee0182a0c029ac329e9bb73921/iconsets.sqlite \
    /opt/ots/share/iconsets.sqlite

# The OTS web UI release made for OTS 1.8.4.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS ui
ADD --checksum=sha256:1978133347ff92a7ef3c4ad8fba62683417729e50a8a75f7136d636a0656322c \
    https://github.com/brian7704/OpenTAKServer-UI/releases/download/v1.8.2/OpenTAKServer-UI-v1.8.2.zip /tmp/ui.zip
RUN python -m zipfile -e /tmp/ui.zip /tmp/ui && test -f /tmp/ui/opentakserver/index.html

FROM ${PROXY_BASE} AS proxy
COPY --from=ui /tmp/ui/opentakserver /usr/share/ots-ui

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS ots
RUN apt-get update && apt-get install -y --no-install-recommends libpq5 openssl && rm -rf /var/lib/apt/lists/*
COPY --from=build /opt/ots /opt/ots
ENV PATH="/opt/ots/bin:$PATH"
