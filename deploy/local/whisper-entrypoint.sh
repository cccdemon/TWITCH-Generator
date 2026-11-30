#!/bin/sh
# whisper.cpp server entrypoint for ClipBox: make sure the ggml model exists, then serve.
# Image: ghcr.io/ggml-org/whisper.cpp:main-vulkan (whisper-server, whisper-quantize and
# download-ggml-model.sh live in /usr/local/bin). /models is the repo's models/ folder,
# shared with scripts/download-models.sh.
#
# A quantisation that upstream does not publish (large-v3-q8_0) is built here once
# from the full model: WHISPER_MODEL=<base>-q8_0 → download <base>, quantize to q8_0.
set -eu

MODEL="${WHISPER_MODEL:-large-v3-q8_0}"
LANG_OPT="${WHISPER_LANG:-de}"
THREADS="${WHISPER_THREADS:-4}"
FILE="/models/ggml-${MODEL}.bin"

if [ ! -s "$FILE" ]; then
  if ! download-ggml-model.sh "$MODEL" /models || [ ! -s "$FILE" ]; then
    rm -f "$FILE"
    case "$MODEL" in
      *-q8_0|*-q5_0)
        QUANT="${MODEL##*-}"
        BASE="/models/ggml-${MODEL%-"$QUANT"}.bin"
        echo "whisper: ${MODEL} is not published, building it from ${BASE} (${QUANT})"
        [ -s "$BASE" ] || download-ggml-model.sh "${MODEL%-"$QUANT"}" /models
        whisper-quantize "$BASE" "$FILE.tmp" "$QUANT"
        mv "$FILE.tmp" "$FILE"
        ;;
      *) echo "whisper: model ${MODEL} not available"; exit 1 ;;
    esac
  fi
fi
ls -l "$FILE"

echo "whisper: starting whisper-server model=${MODEL} lang=${LANG_OPT} threads=${THREADS} extra='${WHISPER_EXTRA_ARGS:-}'"
# No --vad here: the server's VAD shifts word timestamps (MODEL_COMPATIBILITY.md);
# the app cuts the speech blocks itself (src/vad.py).
# shellcheck disable=SC2086  # EXTRA_ARGS is meant to split
exec whisper-server -m "$FILE" --host 0.0.0.0 --port 8080 -l "$LANG_OPT" -t "$THREADS" ${WHISPER_EXTRA_ARGS:-}
