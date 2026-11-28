# Optimizarr

Optimizarr re-encodes a media library so every file ends up on its profile: one codec, within set ceilings, at one quality level.

## Library and profiles

**Library**:
The set of media folders Optimizarr manages, each tied to a profile.
_Avoid_: collection, media dir

**Profile**:
What a file should be: target codec, resolution/framerate/bitrate ceilings, audio handling and a quality level.
_Avoid_: preset (that is the encoder's speed setting), template

**Uniformity**:
The goal of Optimizarr: every file in the library on its profile at the profile's quality. Smaller files are a side benefit, never the target.
_Avoid_: optimization (ambiguous — it was read as "make files smaller"), compression

**On-profile**:
A file that already has the profile's codec and sits within all of its ceilings.
_Avoid_: compliant, done, meets targets

**Off-profile**:
A file that misses its profile in at least one way: wrong codec, or above a resolution, framerate or bitrate ceiling.
_Avoid_: non-conforming, unmet

**Companion file**:
A file that belongs to a video because it shares the video's name (funscript, subtitle, artwork, metadata), and so must move with it.
_Avoid_: sidecar, extra, attachment

**Ceiling**:
A profile limit a file must not exceed (resolution, framerate, bitrate). Files below a ceiling already meet it; nothing is raised to reach one.
_Avoid_: target resolution, minimum

**Quality level**:
How good the profile wants every file to look, either a fixed encoder quality or a target VMAF score.
_Avoid_: CRF (one encoder's scale), bitrate

## Encode outcomes

**Conversion**:
Re-encoding an off-profile file onto its profile. Kept even when the result is bigger.
_Avoid_: transcode, migration

**Size-capped conversion**:
A conversion encoded at the best quality that stays within 3x the source's size, because reaching the target VMAF would have gone past it (ADR-0002).
_Avoid_: don't grow (the rejected rule that capped conversions at the source's size)

**Quality plateau**:
Where, short of the target VMAF, better quality buys almost no score for a much bigger file. The source's own quality is the limit; the search stops at the cheaper point.
_Avoid_: ceiling (a profile limit), best reachable

**Savings encode**:
Re-encoding an on-profile file only to make it smaller. Kept only when it saves at least the minimum savings.
_Avoid_: optimization, shrink

**Kept original**:
The outcome where the new encode was discarded and the source left untouched.
_Avoid_: skipped (a file can be skipped before encoding), rejected, failed

**Skipped**:
The outcome where a file was judged not worth encoding before any full encode ran.
_Avoid_: kept original, ignored

**Quarantined**:
A file taken out of rotation because the source itself is damaged or unreadable.
_Avoid_: failed, broken

## Photos

**Photo**:
A JPEG or PNG still image in a library that has photo optimization switched on. HEIC, GIF, editing files (PSD, XCF) and artwork are not photos in this sense and are left as they are.
_Avoid_: image, picture (both also cover the formats that are left alone)

**Artwork**:
An image that belongs to a video — a companion file, or a standard player name such as `poster.jpg`, `fanart.jpg` or `folder.jpg`. Players look for it by name and format, so it is never converted.
_Avoid_: cover, thumbnail

**Live Photo clip**:
A `.MOV` sitting next to a photo of the same name (`IMG_1234.MOV` beside `IMG_1234.HEIC`). It is part of the photo, not a video of the library, so it is never encoded or organized, and its photo is still a photo.
_Avoid_: companion file (that is a file belonging to a video, the other way round)

**Photo conversion**:
Re-encoding a photo to lossless JPEG XL. It replaces the original only once the original can be rebuilt from it: a JPEG byte for byte, a PNG pixel for pixel.
_Avoid_: compression, photo optimization (the library switch, not the act)

## Enhancement

**Upscale plan**:
The decision to enlarge a low-resolution file with an AI upscaler before it is encoded, including engine, model and target height.
_Avoid_: upscale job, enhancement

**3D plan**:
The decision to convert a 2D file to stereoscopic 3D before encoding.
_Avoid_: stereo job

**Content type**:
Whether a file is animated 2D, animated 3D or live action, used to pick an upscaler.
_Avoid_: genre, category

## Upkeep

**Smart sort**:
The queue order that ranks files by space freed per hour of encoding, weighted by how full each file's drive is. Conversions that free nothing come after every saver, quickest first; a file whose output might not fit its drive waits until encodes free space. Re-applied after every encode.
_Avoid_: impact sort, priority (the rank number it sets)

**Held for space**:
A queued file the encoder passes over because its drive has no room for its output: twice the larger of the source and the predicted output, the same room Smart sort requires, after setting aside what encodes already running on that drive have yet to write. It stays pending with a notice and is tried again as soon as an encode on that drive finishes, or every 15 minutes, in any queue order. Nothing was encoded, so it is not an outcome and costs no retry.
_Avoid_: skipped, failed, paused (a running encode stopped for heat), kept original

**Queue check**:
The automatic background pass that keeps the queue matching the files on disk and the current profiles.
_Avoid_: rescan, maintenance button
