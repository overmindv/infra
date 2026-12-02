FROM clamav/clamav:1.4_base@sha256:f5ff3bb5f1e87c4b8627feeb49ce26360665ec6eac18d094cd665ef10ba76294

RUN set -eu; \
    main=https://dl-cdn.alpinelinux.org/alpine/v3.24/main/x86_64; \
    wget -q -O /tmp/libcrypto3.apk "$main/libcrypto3-3.5.10-r0.apk"; \
    wget -q -O /tmp/libssl3.apk "$main/libssl3-3.5.10-r0.apk"; \
    printf '%s\n' \
      '4d83ddbbfb98473a7a203abcef0388a1ded210d9e08d9605cc3efb1f5904c817  /tmp/libcrypto3.apk' \
      'f854b75592662f5cf4057386deda2af70b88cf24c688ab516c45bb08039534a4  /tmp/libssl3.apk' \
      | sha256sum -c -; \
    apk --no-network --no-cache --no-logfile --repositories-file /dev/null add \
      /tmp/libcrypto3.apk /tmp/libssl3.apk; \
    rm /tmp/libcrypto3.apk /tmp/libssl3.apk
