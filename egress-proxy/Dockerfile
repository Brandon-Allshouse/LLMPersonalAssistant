# Egress proxy: the ONLY way an agent reaches the internet (spec section 7.4).
# Per-agent allow rules are generated into egress-proxy/generated/rules.conf by
# tools/gen_compose.py and mounted read-only at /etc/squid/alfred.
FROM alpine:3.20

RUN apk add --no-cache squid \
 && mkdir -p /etc/squid/alfred \
 && rm -f /etc/squid/squid.conf
COPY squid.conf /etc/squid/squid.conf

# Runs unprivileged: port 3128 needs no capability, and all writable paths are tmpfs.
USER squid
EXPOSE 3128
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["squid", "-k", "check", "-f", "/etc/squid/squid.conf"]
CMD ["squid", "-N", "-f", "/etc/squid/squid.conf"]
