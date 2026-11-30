#!/usr/bin/env bash
# Hardware and backend check for the local highlight engine (AMD RDNA 4, no CUDA).
# Read-only apart from pulling nothing and starting nothing permanent: every probe
# runs in a throwaway container. Run on the box:  scripts/check-hardware.sh
# Exit code 0 = everything the pipeline needs is there, 1 = a required item is missing.
set -u
ok=0; bad=0
pass() { echo "  OK    $*"; ok=$((ok + 1)); }
fail() { echo "  FAIL  $*"; bad=$((bad + 1)); }
note() { echo "  --    $*"; }

echo "== Host"
note "CPU: $(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2 | xargs), $(nproc) threads"
note "RAM: $(awk '/MemTotal/ {printf "%.0f GB", $2 / 1048576}' /proc/meminfo)"
note "Kernel: $(uname -r)"
command -v docker >/dev/null && pass "docker $(docker --version | cut -d' ' -f3 | tr -d ,)" || fail "docker missing"

echo "== GPU"
CARD=""
for d in /sys/class/drm/card*/device; do
  [ -e "$d/gpu_busy_percent" ] && { CARD=$d; break; }
done
if [ -n "$CARD" ]; then
  total=$(awk '{printf "%.1f", $1 / 1e9}' "$CARD/mem_info_vram_total")
  used=$(awk '{printf "%.1f", $1 / 1e9}' "$CARD/mem_info_vram_used")
  pass "amdgpu card, VRAM ${used} / ${total} GB used"
else
  fail "no amdgpu card with gpu_busy_percent under /sys/class/drm"
fi
[ -e /dev/dri/renderD128 ] && pass "/dev/dri/renderD128 (Vulkan, VA-API)" || fail "/dev/dri/renderD128 missing"
[ -e /dev/kfd ] && pass "/dev/kfd (ROCm)" || note "/dev/kfd missing: ROCm backends unavailable, Vulkan still works"
RG=$(getent group render | cut -d: -f3); VG=$(getent group video | cut -d: -f3)
note "group ids for containers: render=$RG video=$VG"

echo "== Vulkan (whisper.cpp image)"
IMG=ghcr.io/ggml-org/whisper.cpp:main-vulkan
if docker image inspect $IMG >/dev/null 2>&1; then
  dev=$(docker run --rm --device /dev/dri --group-add "$RG" --group-add "$VG" --entrypoint whisper-cli $IMG \
        -m /nonexistent 2>&1 | grep -m1 -E "ggml_vulkan: [0-9]+ =")
  case "$dev" in
    *llvmpipe*) fail "Vulkan falls back to llvmpipe (CPU): $dev" ;;
    "")         fail "no Vulkan device reported by whisper.cpp" ;;
    *)          pass "${dev#ggml_vulkan: }" ;;
  esac
else
  note "$IMG not pulled yet (bootstrap pulls it)"
fi

echo "== VA-API encode"
if docker image inspect ubuntu:24.04 >/dev/null 2>&1 && [ "${CHECK_VAAPI:-1}" = 1 ]; then
  out=$(docker run --rm --device /dev/dri --group-add "$RG" --group-add "$VG" ubuntu:24.04 bash -c \
    "export DEBIAN_FRONTEND=noninteractive; apt-get update -qq >/dev/null 2>&1; apt-get install -y -qq --no-install-recommends mesa-va-drivers vainfo >/dev/null 2>&1; vainfo --display drm --device /dev/dri/renderD128 2>&1")
  note "$(echo "$out" | grep -m1 'Driver version' | sed 's/.*Driver version: //')"
  for codec in H264High HEVCMain AV1Profile0; do
    echo "$out" | grep -q "VAProfile${codec} .*VAEntrypointEncSlice" && pass "encode $codec" || fail "no encode entrypoint for $codec"
  done
else
  note "skipped (needs the ubuntu:24.04 image; set CHECK_VAAPI=0 to silence)"
fi

echo "== Models"
MODELS="$(cd "$(dirname "$0")/.." && pwd)/models"
if [ -d "$MODELS" ]; then
  for f in "$MODELS"/*.bin "$MODELS"/*.gguf "$MODELS"/*.tflite; do
    [ -e "$f" ] && note "$(basename "$f") $(du -h "$f" | cut -f1)"
  done
else
  note "models/ empty: run scripts/download-models.sh"
fi

echo
echo "$ok ok, $bad failed"
[ "$bad" -eq 0 ]
