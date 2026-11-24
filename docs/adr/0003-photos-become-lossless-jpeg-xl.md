# Photos become lossless JPEG XL

A library can switch on photo optimization: its JPEG and PNG photos are converted to lossless JPEG XL and the original is replaced once it can be rebuilt from the new file (a JPEG byte for byte, a PNG pixel for pixel). Uniformity for photos means one format with no quality loss, so there is no lossy quality level; measured on a real phone library this still saved 22% on JPEGs and 41% on PNGs.

## Considered Options

- **Lossy JPEG XL (rejected).** About 53% smaller, but some photos visibly lost detail, and a photo cannot be re-shot.
- **Repacking JPEGs as JPEG (rejected).** Opens everywhere but saves only 5–10%.
- **Re-encoding HEIC (rejected).** HEIC is already efficient; re-encoding it is lossy and can drop iPhone HDR and depth data.

## Consequences

`.jxl` is not readable by every viewer yet; a library whose photos are viewed in an app without JPEG XL support should leave the switch off.
