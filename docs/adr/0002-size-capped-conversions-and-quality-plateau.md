# Size-capped conversions and the quality plateau

Refines ADR-0001. A conversion still gets the profile's target VMAF whatever its size, up to the 3x sanity ratio. When the quality search predicts that reaching the target would take the file past 3x its source, the conversion uses the best quality that stays within 3x (a **size-capped conversion**) instead of running a full encode that the sanity check would discard. And when, short of the target, better quality buys almost no VMAF for a much bigger file (a **quality plateau**), the search stops at the cheaper point.

Both cases are lean, low-bitrate H.264 sources. VMAF scores fidelity to the source, so it asks for the source's own blocking and noise back. On this library three conversions (Oct 29–30) searched down to q15, were predicted at 306–424% of the source, ran a full encode anyway, and were kept as the original: the file stayed off-profile and hours of encoding were thrown away. Measured over 629 pairs of failing search points near the target, the median step buys ~3 VMAF per doubling of size; those conversions sat at 1.1–1.6.

## Considered Options

- **Keep the original before encoding (rejected).** Cheap, but it leaves the file on the wrong codec, which is the outcome ADR-0001 exists to avoid.
- **Lower the target VMAF for lean sources (rejected).** It moves every lean file, including those that reach the target at a sane size.
- **A profile bitrate ceiling (still available).** It is the user's size bound; this rule only stops encodes that were certain to be discarded.

## Consequences

A size-capped or plateaued conversion lands below the target VMAF (typically by under 1 point, a fraction of a just-noticeable difference) and says so in the row's notice. The cap is a prediction from samples and can land past 3x (see below). Bumped `CONFORMANCE_POLICY` to 3 so the files kept as the original under the old rule are retried, and cached quality searches are redone.

## Trusting the prediction (policy 4)

The cap is a prediction from three 10-second samples. Measured on 71 encodes here predicted at 1.5x or more, the final file was 0.99x the prediction at the median, 1.29x at the 90th percentile and 1.57x at worst. Three conversions predicted at 2.6-3.0x landed at 3.12-3.18x and were thrown away as "broken" although they were exactly what the search expected. So a conversion past 3x is now kept when the search predicted it within 3x and it landed within 1.6x of that prediction (`PREDICTION_MISS_RATIO`); only a result past both, or past 3x with no prediction, is discarded. The prediction is stored on the queue row (`tq_size_ratio`) with the quality it belongs to. Capping the search lower (2.7x) was rejected: it lowers quality on every near-cap file and still discards about 1 in 10. The worst case kept is about 4.8x the source.
