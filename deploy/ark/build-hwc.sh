set -eu
bin=${ANDROID_NDK_HOME:?}/toolchains/llvm/prebuilt/linux-x86_64/bin
api=${ANDROID_API:?}
"$bin/aarch64-linux-android${api}-clang" -std=gnu11 -shared -fPIC -fvisibility=hidden -O2 -Wall -Werror \
    -Wl,-soname,hwcomposer.redroid.so,-z,defs,-z,now,-z,relro -o hwcomposer.redroid.so deploy/ark/hwc.c
"$bin/llvm-readelf" -Ws hwcomposer.redroid.so | awk '/GLOBAL .* HMI$/{found=1} END{exit !found}'
