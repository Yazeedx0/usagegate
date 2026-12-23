#!/usr/bin/env bash
# Print the current index digests of the base images that the Dockerfile pins, ready to paste.
# Review the change, rebuild and run the deployment checks before committing new digests.
set -euo pipefail
for image in node:22-bookworm-slim ghcr.io/astral-sh/uv:python3.11-bookworm-slim \
  python:3.11-slim-bookworm postgres:17-alpine; do
  digest="$(docker buildx imagetools inspect "$image" | sed -n 's/^Digest: *//p' | head -n 1)"
  printf '%s@%s\n' "$image" "$digest"
done
