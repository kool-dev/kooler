# Kooler — Built with Blood

The [32-second launch film](kooler-demo.mp4) and the 44-second master
share the same Bloodshot source, 24 fps timeline and original
48 kHz stereo score.

## Rebuild on Apple silicon

Use a dedicated checkout. The script checks its revision before overwriting
`src/examples/flagship/kooler.blood` and the six named image assets in
`target/`. Edit [kooler.blood.in](kooler.blood.in) here. Its suffix keeps the
server's compiler from loading the film. The render uses the Blood compiler
from Bloodshot setup, separate from Kooler's compiler.

```sh
export BLOODSHOT_DIR="$HOME/Code/anomalyco/bloodshot-kooler"
git clone https://github.com/anomalyco/bloodshot.git "$BLOODSHOT_DIR"
git -C "$BLOODSHOT_DIR" checkout --detach 95dba6529a6bc4bb63fb4235ddf598bb62b647b9
(cd "$BLOODSHOT_DIR" && ./scripts/bloodshot setup)
sh launch/render.sh qa
sh launch/render.sh hd
sh launch/proof.sh
sh launch/render.sh uhd
```

For the shorter X cut, run these commands instead of the master export.

```sh
sh launch/render.sh x qa
sh launch/render.sh x hd
sh launch/proof.sh x
```

This writes `kooler-demo.mp4`, `kooler-demo.wav` and `preview-x.png` in `launch/`.
Only the 1080p short cut is tracked. The proof sheets and audio stay local.
The `SOCIAL` switch speeds up the reveal after the splash. At five seconds,
`walkthrough` shows a configured [AWS CLI](https://kool-dev.github.io/kooler/clients/)
copying a sample movie to an existing bucket. At eight seconds the console
appears in a 3D browser window that rotates toward the camera. The capture uses
local demo data. The browser folds onto the drive at 10 seconds. At 14 seconds
the drive moves into the center of the cluster. The cluster rings rotate into
the encryption shot at 22 seconds. At 24 seconds the score crosses
directly into the deployment section on a downbeat.

HD and UHD are independent full renders. They write
`launch/kooler.mp4` (1920×1080) or `launch/kooler-4k.mp4` (3840×2160)
and copy the stereo mix to `launch/kooler.wav`. Outputs are ignored by Git.
Use a standalone Bloodshot CLI on PATH for `qa` and `proof.sh` (tested with
0.1.1). The scene executable handles the master export, including native
AVFoundation encoding on macOS. Do not run two builds in the same checkout
at once. They share the executable, assets and mix.

Apple silicon setup on the M1 Pro selected Blood 0.0.23-f3fc22cb0 and
OIDN 2.5.1. The script requests balanced Metal denoising. Scene3D uses
8 samples per pixel for the splash, 4–7 for the liquid titles and 5 for hardware,
with three bounces. Extra shutter samples cover the letter reveals, splash and
closing graphics. The UHD size automatically selects Bloodshot's 4× backing
scale and preserves the 960×540 point layout. Allow extra time for the
reflected splash and volumetric lighting.

Other arguments pass through to the scene executable. For example, from the
repository root, with paths relative to the Bloodshot checkout unless absolute,

```sh
BLOODSHOT_GPU_INFO=1 sh launch/render.sh --stills target/macro --at f19,f20,f21,f22,f23 --shutter-samples 2
sh launch/render.sh --size 3840x2160 --stills "$PWD/launch/uhd" --at f7,f29,f54,f110,f143,f201,f292,f370,f490
sh launch/render.sh --from f0 --to f108 --render target/splash.mp4 --shutter-samples 2
```

## Edit map

| Time | Picture and sound |
| --- | --- |
| 0–2.75 s | A drop hits the pool at 0.83 s. The camera rises above the splash as a liquid compass surfaces. |
| 2.75–4.5 s | The camera tracks right as four red letters rise out of the same pool to spell Kool. |
| 4.5–10 s | Two letters complete Kooler. S3-compatible object storage rises beneath it, then sinks as Built with Blood emerges. |
| 10–14 s | A single node opens to expose rotors and contacts. |
| 14–22 s | A single crane move follows the three-node cluster through a leader loss and automatic Raft election. The two surviving nodes continue exchanging traffic. |
| 22–26 s | Moving metal rings enclose a liquid core. AES-256-GCM payload encryption requires a configured key. |
| 26–32 s | The score thins for the actual bucket and object views. A version stack opens and six upload parts settle in sequence. |
| 32–36 s | One drive splits into a single node and a three-node cluster. The same Linux binary runs `serve` or `cluster`. |
| 36–40 s | Three rising synth sweeps introduce Docker, Kubernetes and Helm. Each command appears one line at a time. |
| 40–44 s | The gong brings back the full-color Kool logo. The [docs address](https://kool-dev.github.io/kooler/) appears below the S3 descriptor. |

Edit camera, lighting and models in `studio`, `stack` and `build`. The
liquid is art-directed geometry. Adjust `skin` and `crown` for the splash
profile. `sealMesh` samples the original compass alpha. `liquidType` turns
Bloodshot glyph masks into rounded reliefs. The camera, pool and lettering
share one clock in `studio`. The `rivulet` calls specify the anchor, radius, reach
and age of each drip. The score
uses a 120 BPM four-on-the-floor kick, ducked bass, FM arpeggios and synthesized
effects. Edit the synth and percussion in `electronic`, then the cues and mastering in `score`.
The original [Kool wordmark](https://kool.dev/img/logo.png) is unchanged.
The deployment sequence uses local copies of the [Docker symbol](https://www.docker.com/company/newsroom/media-resources/)
(`symbol-zero.png` in the [logo kit](https://www.docker.com/static/docker-logos-26.zip)),
the [Kubernetes color icon](https://github.com/cncf/artwork/blob/main/projects/kubernetes/icon/color/kubernetes-icon-color.png)
and the [Helm white icon](https://github.com/cncf/artwork/blob/main/projects/helm/icon/white/helm-icon-white.png).
Edit the drive split in `studio`, the mark animation in `outro` and the
command text in `command`.

The CLI shots show command examples for configured environments. The single
Linux executable links native libraries. Cross-platform access refers to the
browser console.

The film omits version numbers. Docker uses the `latest` tag and Helm
selects the latest stable chart. Pin both versions for repeatable deployments.

For the Docker demo on Linux amd64, put `KOOLER_ACCESS_KEY` and
`KOOLER_SECRET_KEY` in a private `.env` file. The demo stores data in the
container. To keep it after removing the container, mount a volume at
`/data` as shown in the [Docker guide](https://kool-dev.github.io/kooler/docker/).

```sh
docker run --env-file .env \
  -p 127.0.0.1:9000:9000 \
  ghcr.io/kool-dev/kooler
```

The Helm example uses the public chart URL directly. It assumes a default
StorageClass and a `kooler-credentials` Secret in the current namespace.
See the [Helm guide](https://kool-dev.github.io/kooler/helm/) for setup.

```sh
helm install kooler \
  kooler --repo \
  https://kool-dev.github.io/kooler/
```

Console captures show local demo data. The hardware illustrates software
behavior. Check claims against the [server README](../README.md).

## Optional section edit

[cut.json](cut.json) is a 1080p project for reusing a rendered middle section.
After building, copy it next to the media in the checkout's target directory.
Run these commands in that checkout. The full mix replaces clip audio.

```sh
./target/kooler --from f0 --to f240 --render target/open.mp4 --shutter-samples 1 --shutter-range 15..40:2,63..136:2,176..204:2
./target/kooler --from f240 --to f624 --render target/feature.mp4 --shutter-samples 1
./target/kooler --from f624 --to f1056 --render target/close.mp4 --shutter-samples 2
bloodshot project validate target/cut.json
bloodshot project render target/cut.json -o target/kooler-cut.mp4
```
