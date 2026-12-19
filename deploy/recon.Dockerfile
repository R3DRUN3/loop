# reconsd = the loopkit MCP code + ProjectDiscovery CLIs (subfinder, httpx, katana, nuclei) + ffuf.
# Built in a Go stage so we don't chase release-asset URLs; static binaries copied into a slim
# runtime. nuclei templates are primed in the final stage (same binary + HOME that run at scan
# time, so no cross-stage path guessing and no fetch on pod startup).
# GOTOOLCHAIN=auto lets `go install` download whatever Go version each tool's go.mod requires
# (ProjectDiscovery tools bump this often), so this doesn't break on the next release.
FROM golang:1.25-bookworm AS build
ENV GOBIN=/out CGO_ENABLED=0 GOTOOLCHAIN=auto
RUN mkdir -p /out \
 && go install github.com/projectdiscovery/subfinder/v2/cmd/subfinder@latest \
 && go install github.com/projectdiscovery/httpx/cmd/httpx@latest \
 && go install github.com/projectdiscovery/katana/cmd/katana@latest \
 && go install github.com/projectdiscovery/nuclei/v3/cmd/nuclei@latest \
 && go install github.com/ffuf/ffuf/v2@latest

FROM python:3.13-slim
WORKDIR /srv
ENV PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*
# Content-discovery wordlists for ffuf, baked at a fixed path (reconsd._WORDLISTS). SecLists over
# the network at build time (like the nuclei templates below); a small inline fallback guarantees
# 'common' is never empty if the fetch is blocked, so ffuf_fuzz always has something to run.
RUN mkdir -p /opt/wordlists \
 && SL=https://raw.githubusercontent.com/danielmiessler/SecLists/master/Discovery/Web-Content \
 && for w in common raft-small-words raft-medium-words; do \
      curl -fsSL "$SL/$w.txt" -o "/opt/wordlists/$w.txt" || true ; \
    done \
 && printf '%s\n' admin administrator login logout api api/v1 v1 v2 test debug status health \
      backup backup.zip backup.tar.gz db.sql dump.sql config config.php config.json config.yml \
      .env .git/HEAD .git/config .gitignore .htaccess .htpasswd robots.txt sitemap.xml wp-admin \
      phpinfo.php server-status actuator actuator/env console uploads upload files tmp old \
      >> /opt/wordlists/common.txt
COPY app/requirements.txt .
# wafw00f (WAF/CDN fingerprinting) is pure Python; install it beside the loopkit deps so reconsd's
# wafw00f_detect tool can shell out to it. Pinned for reproducible builds.
RUN pip install --no-cache-dir -r requirements.txt wafw00f==2.4.2
# Copy the ProjectDiscovery binaries AFTER pip: the Python `httpx` package installs its own
# /usr/local/bin/httpx console-script, which would otherwise shadow PD's httpx binary.
COPY --from=build /out/subfinder /out/httpx /out/katana /out/nuclei /out/ffuf /usr/local/bin/
# Run unprivileged. The tools keep config, caches and the nuclei templates in $HOME.
RUN useradd -u 10001 -m -d /home/loop loop
ENV HOME=/home/loop
USER 10001:10001
# Bake the nuclei templates into the image (needs network during build). Do NOT pass
# -disable-update-check here: it suppresses the template-version resolution that -update-templates
# needs, leaving the store empty. reconsd also re-checks and fetches at startup as a safety net.
RUN nuclei -update-templates 2>&1 | tail -5 || true
COPY app/loopkit ./loopkit
CMD ["python", "-m", "loopkit.reconsd"]
