FROM postgres:17.12-alpine3.24@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73

RUN set -eu; \
    main=https://dl-cdn.alpinelinux.org/alpine/v3.24/main/x86_64; \
    wget -q -O /tmp/libxml2.apk "$main/libxml2-2.13.9-r5.apk"; \
    wget -q -O /tmp/su-exec.apk "$main/su-exec-0.3-r0.apk"; \
    wget -q -O /tmp/libcrypto3.apk "$main/libcrypto3-3.5.10-r0.apk"; \
    wget -q -O /tmp/libssl3.apk "$main/libssl3-3.5.10-r0.apk"; \
    printf '%s\n' \
      'b7d56295eab909875e724992b53ccc242fa792b40d682f303595f958a97b0224  /tmp/libxml2.apk' \
      '4003163f58cd4a75df79973171d25e4912df4284d8bac9850ac267b58b969be5  /tmp/su-exec.apk' \
      '4d83ddbbfb98473a7a203abcef0388a1ded210d9e08d9605cc3efb1f5904c817  /tmp/libcrypto3.apk' \
      'f854b75592662f5cf4057386deda2af70b88cf24c688ab516c45bb08039534a4  /tmp/libssl3.apk' \
      | sha256sum -c -; \
    apk --no-network --no-cache --no-logfile --repositories-file /dev/null add \
      /tmp/libxml2.apk /tmp/su-exec.apk /tmp/libcrypto3.apk /tmp/libssl3.apk; \
    entrypoint=/usr/local/bin/docker-entrypoint.sh; \
    test "$(grep -Fc 'exec gosu postgres ' "$entrypoint")" = 1; \
    sed -i 's|exec gosu postgres |exec /sbin/su-exec postgres |' "$entrypoint"; \
    rm /tmp/libxml2.apk /tmp/su-exec.apk /tmp/libcrypto3.apk /tmp/libssl3.apk /usr/local/bin/gosu
