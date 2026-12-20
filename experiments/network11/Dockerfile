# Local-only lab image: the pinned UniFi OS Server image plus Network 11.
# Never push it. The build context holds Ubiquiti packages fetched from
# fw-update.ubnt.com for platform uos-deb13-amd64, outside the repository.
# The vendor dpkg hooks log through journald, which a build lacks; they are
# set aside for the install only.
ARG BASE=uosserver:afd1c817e292
FROM ${BASE}
COPY unifi-matter-controller-1.0.3.deb unifi-11.1.61.deb /tmp/pkgs/
RUN cd /tmp/pkgs \
 && printf '%s  %s\n' \
      e13e0ec75340a0bcb56b900c55663382411915c57a89449677a1e1eb11b19186 unifi-matter-controller-1.0.3.deb \
      3f83b641128fac9f8ef7516ad2d42cb7d329a5b88ce7cba7689bb0fd733ba1c2 unifi-11.1.61.deb \
    | sha256sum -c - \
 && printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d && chmod 0755 /usr/sbin/policy-rc.d \
 && mkdir /tmp/hooks && mv /etc/dpkg/dpkg.cfg.d/015-ubnt-dpkg-status /etc/dpkg/dpkg.cfg.d/020-ubnt-dpkg-cache /tmp/hooks/ \
 && DEBIAN_FRONTEND=noninteractive dpkg -i unifi-matter-controller-1.0.3.deb unifi-11.1.61.deb \
 && mv /tmp/hooks/* /etc/dpkg/dpkg.cfg.d/ \
 && rm -rf /tmp/pkgs /tmp/hooks /usr/sbin/policy-rc.d \
 && dpkg-query -W unifi unifi-matter-controller
