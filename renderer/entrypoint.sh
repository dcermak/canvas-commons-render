#!/bin/sh
set -eu
# Keep the wire payload separate from diagnostic output.
node /opt/renderer/render.mjs >&2
exec cat /tmp/canvas-job/video.mp4
