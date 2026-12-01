#!/bin/sh
# Executa os testes dos dois serviços (precisa de Flask, PyJWT/requests instalados; o de mídia usa o ffmpeg do sistema).
set -e
(cd social && python3 -m unittest discover -s tests -v)
(cd media && python3 -m unittest discover -s tests -v)
