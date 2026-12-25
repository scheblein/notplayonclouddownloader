#!/bin/bash

docker run \
       -e TZ="America/New_York" \
       -v ./appdata:/appdata \
       -v ./videos:/videos \
       --rm -it ghcr.io/scheblein/notplayonclouddownloader:latest "$@"
