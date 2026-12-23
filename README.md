# Blender Krita Textures Plugin

Use layered `.kra` documents directly as Blender textures. Paint in Krita,
hit <kbd>Ctrl</kbd>+<kbd>S</kbd>, and the texture updates in Blender — no
manual PNG export step.

Blender 4.2+ · no dependencies · no Krita-side plugin

## How it works

A `.kra` is a ZIP archive, and Krita writes a full-resolution flattened
composite into it (`mergedimage.png`) on every save. The add-on extracts that
composite to a cache directory, loads it as an ordinary image datablock, and
polls the `.kra`'s timestamp to reload when it changes.

Because Krita has already resolved filter layers, masks, group blending,
clones and transform masks into the composite, all of those work with no
effort on our part.

```
your_texture.kra ──unzip──> mergedimage.png ──> cache/*.png ──> bpy Image
       ▲                                                            │
       └── you paint & save in Krita          mtime poll ───────────┘
```

## Install

```bash
ln -s "$PWD/kra_textures" ~/.config/blender/5.2/extensions/user_default/kra_textures
```

Then enable **Krita Textures (.kra)** in Preferences → Add-ons. Use a symlink
as above for development; for normal use, zip the `kra_textures` folder and
install it through the Add-ons browser.

## Usage

- **Load** — drag a `.kra` into the 3D viewport, image editor, or shader
  editor. Or use the *Krita* sidebar tab → **Load .kra**.
- **Reference image** — *Krita* sidebar → **Add Reference**, or
  Add ▸ Image ▸ Krita Reference (.kra). Blender's own Add Reference Image
  browser filters to file types its image loader recognises, so `.kra` can
  never appear there; this is the same thing with a `.kra` filter.
- **Edit** — the pencil button on each document launches Krita on it.
- **Reload** — automatic on save. Toggle globally in the sidebar, or pause an
  individual image with the play/pause button.

Panels live in the 3D View sidebar (*Krita* tab), the shader/compositor node
editor sidebar, and the Image Editor sidebar (*Image* tab).

## Individual layers

Expand a loaded document in the sidebar to see its layer tree, nested and
ordered exactly as Krita's docker shows it. Each layer or group has an import
button that extracts it as its own image datablock, usable as any other
texture input.

- **Groups (folders)** are flattened to a single image, so a "Shading" folder
  becomes one texture.
- **Layers with no pixels of their own** — vector, clone, filter and
  generator layers — are listed but not importable, and marked with a dot.
  Use the composite for those.
- **Rescan** re-reads the layer list from disk, so layers you add in Krita
  show up without reloading anything.
- **Only what changed is re-decoded.** Each layer image stores a hash of its
  *compressed* bytes. On save, inflating a zip entry to hash it is orders of
  magnitude cheaper than LZF-decoding it, so painting on one layer does not
  pay to re-decode the others.

Decoding costs roughly **0.19 s per megapixel** (pure-Python LZF), so a 4K
layer takes about 3 seconds. That is fine on demand and fine for the one
layer you are painting; extracting a dozen 4K layers at once is not
instantaneous.

### Layer decoding, and how it is verified

Layer pixels sit in Krita's own tiled format — 64×64 tiles, LZF-compressed,
samples stored planar within each tile and ordered BGRA for 8-bit RGBA. None
of that is documented in the file, so none of it is taken on trust:

- **LZF**: every tile of every bundled Krita template is decompressed and
  must land on exactly `tile_w * tile_h * pixel_size` bytes — 25,500 tiles,
  428 MB, no exceptions. A wrong decompressor cannot keep hitting the exact
  size.
- **Everything else**: decoding every visible paint layer of a real
  multi-layer document and alpha-compositing them reproduces Krita's own
  `mergedimage.png` for **99.89%** of pixels byte-exactly, with **100%**
  alpha agreement. The remainder differs by rounding on antialiased edges.
  That single check pins planarity, tile placement, edge clipping, default
  pixels, stacking order and the alpha plane at once.
- **Channel order** is not assumed either: all 24 permutations are scored,
  and BGRA wins by a factor of 36 over the next best.

Two bugs were caught this way and would not have been caught otherwise: a
regex anchored with `^` that never matched at an offset, and an inverted
layer stacking order (`maindoc.xml` lists the *topmost* layer first).

## Color space

Painted maps are auto-assigned a color space from the filename:
`wood_basecolor.kra` → **sRGB**, while `wood_roughness.kra`,
`brick_normal.kra`, `wall_ao.kra`, `*_height`, `*_mask`, `*_metallic` and
similar → **Non-Color**. Override it in the load dialog when the guess is
wrong (`metal_plate_basecolor.kra` is the classic false positive, since
`metal` reads as a data map).

## Known limitations

- **8-bit only.** Everything is delivered as 8-bit, so 16-bit and 32-bit
  float documents lose precision. This matters for height and displacement
  maps — banding on subtle gradients. Paint those at 8-bit and accept it, or
  export EXR from Krita manually.
- **Group flattening honours opacity and normal blending only.** A group
  whose children use multiply, screen or similar is composited with plain
  alpha-over, which is *not* what Krita shows. The add-on detects this and
  puts a warning on the image rather than quietly handing you the wrong
  pixels — but the pixels are still wrong, so use the composite for those.
  Layer masks are likewise not applied.
- **Per-layer decoding covers 8-bit RGBA and greyscale.** CMYK and
  32-bit-float *layers* are refused with a clear message; their documents
  still work fine through the composite, which Krita has already converted.
- **Large canvases cost time on every save.** A 4K composite can be tens of
  megabytes to unzip and reload. Noticeable, not painful.
- **Blank templates fail deliberately.** A `.kra` with no `mergedimage.png`
  raises an error rather than silently substituting the ~256px `preview.png`
  thumbnail, which would give you a wrong-resolution texture. Save once in
  Krita to fix.
- **The cache is machine-local.** It lives in Blender's datafiles directory,
  not inside the `.blend`. Sharing a `.blend` means sharing the `.kra` files
  too; images re-extract automatically on open, and missing sources are
  flagged in the sidebar.

## Relation to BlenderKritaLink

Different tool, different job. BlenderKritaLink streams pixels over a TCP
socket and needs a companion plugin running inside Krita, with both apps open
and connected; in exchange it is live, per-stroke, and can push UV overlays
back into Krita. This add-on reads saved `.kra` files off disk — Krita need
not be running at all, and nothing has to be installed on the Krita side. The
sync granularity is one save rather than one stroke.

## Tests

```bash
python3 tests/test_kra.py
blender --background --factory-startup --python tests/test_integration.py
blender --background --factory-startup --python tests/test_layers.py
blender --background --factory-startup --python tests/test_layer_ops.py
```

| Suite | Needs Blender | Covers |
|---|---|---|
| `test_kra.py` | no | Archive parsing, colorspace heuristic, failure modes |
| `test_integration.py` | yes | Load, change detection, mid-save truncation, cache recovery, operators |
| `test_layers.py` | yes | LZF, tile assembly, channel order, composite vs Krita's own |
| `test_layer_ops.py` | yes | Layer/group extraction, hash-skip, drop and reference operators |

`test_ui_draw.py` additionally exercises panel `draw()` in a real GUI Blender
on a virtual display, because `--background` never builds regions and so
never runs draw callbacks:

```bash
Xvfb :99 -screen 0 1600x1000x24 & DISPLAY=:99 blender --factory-startup --python tests/test_ui_draw.py
```

One gap worth naming: `test_layers.py` part E would settle red-vs-blue
against a deliberately colorful document, but it needs Krita to author one
and Krita would not run headlessly here, so it skips. The 36× margin in part
B carries that conclusion instead.
