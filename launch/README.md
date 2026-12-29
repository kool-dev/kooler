# Kooler — Written in Blood

The film runs as a native [Bloodshot](https://github.com/anomalyco/bloodshot)
scene. The `.in` suffix keeps Kooler's Blood compiler from loading the film
alongside the server. The render script copies the source unchanged into a
dedicated Bloodshot checkout as `src/examples/flagship/kooler.blood`.

Use a dedicated Bloodshot checkout at `95dba6529a6bc4bb63fb4235ddf598bb62b647b9`.
The render script overwrites `src/examples/flagship/kooler.blood` and
copies the PNG assets into `target/` there. No installed Bloodshot CLI is
needed for the single-pass render.
Run `./scripts/bloodshot setup` from that checkout. Linux requires wgpu-native
v29.0.1.1 and a Vulkan driver (Mesa Lavapipe works for software rendering).
Then run from the Kooler repository:

```sh
export BLOODSHOT_DIR=/path/to/bloodshot
sh launch/render.sh
```

The default output is `launch/kooler.mp4` (40 seconds, 1080p24). Film CLI
arguments replace the default render. The stereo master is written to
`target/kooler.wav` during video export.

### Apple silicon

Use macOS 15+ with Xcode installed. The film uses native Bloodshot Scene3D
for the shots from 8 to 26 seconds. Preview the Metal lighting and type first.
The following higher-quality settings are suggestions, untested on macOS:

```sh
export BLOODSHOT_DIR="$HOME/Projects/bloodshot-kooler"
git clone https://github.com/anomalyco/bloodshot.git "$BLOODSHOT_DIR"
git -C "$BLOODSHOT_DIR" checkout --detach 95dba6529a6bc4bb63fb4235ddf598bb62b647b9
(cd "$BLOODSHOT_DIR" && ./scripts/bloodshot setup)
sh launch/render.sh --lint
BLOODSHOT_GPU_INFO=1 BLOODSHOT_SPP=8 sh launch/render.sh \
    --stills target/proof --at f42,f115,f161,f200,f225,f293,f397,f474,f560,f693,f837,f912
BLOODSHOT_SPP=32 BLOODSHOT_BOUNCES=4 sh launch/render.sh \
    --render "$PWD/launch/kooler-metal.mp4" --shutter-samples 2
```

The original wordmark is from https://kool.dev/img/logo.png. The console
images show a local Kooler instance with demo buckets and launch assets.

### Editing in sections

`cut.json` is an optional Bloodshot project for reusing the expensive middle
section while iterating on the titles. In the Bloodshot checkout, after
building the film, render the following ranges, then copy `launch/cut.json`
from the Kooler repository into `target/` alongside the media.

```sh
./target/kooler --from f0 --to f192 --render target/open.mp4 --shutter-samples 2
./target/kooler --from f192 --to f624 --render target/feature.mp4 --shutter-samples 1
./target/kooler --from f624 --to f960 --render target/close.mp4 --shutter-samples 2
bloodshot project validate target/cut.json
bloodshot project render target/cut.json -o target/kooler-cut.mp4
bloodshot qa --audio target/kooler.wav
```

The optional project uses the standalone `bloodshot` CLI. Its full-length
score replaces the audio tracks from all three clips. Keep edits in the
Kooler repository: the next build replaces the copied Blood source.
