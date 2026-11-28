#!/bin/sh
# Squid drops privileges and cannot write to the container's stdout directly,
# so it logs to files that this script streams to stdout for `docker logs`.
set -e
install -d -o proxy -g proxy /var/log/squid
: > /var/log/squid/access.log
: > /var/log/squid/cache.log
chown proxy:proxy /var/log/squid/access.log /var/log/squid/cache.log
tail -n +1 -F /var/log/squid/access.log &
exec squid -N -f /etc/squid/squid.conf
