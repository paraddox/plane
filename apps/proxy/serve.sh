#!/bin/sh
set -eu

limit=${FILE_SIZE_LIMIT:?FILE_SIZE_LIMIT must be set}
attachments=${ATTACHMENT_SIZE_LIMIT:-$limit}
case "$limit$attachments" in
    *[!0-9]*) echo "Upload limits must be specified in bytes" >&2; exit 1 ;;
esac
if [ "$attachments" -gt "$limit" ]; then
    limit=$attachments
fi

# S3 POST policies limit the file, whereas Caddy counts the entire multipart
# body. S3 allows up to 20 KiB of form fields and boundaries in addition.
export S3_POST_LIMIT=$((limit + 20 * 1024))
exec caddy run --config /etc/caddy/Caddyfile --adapter caddyfile
