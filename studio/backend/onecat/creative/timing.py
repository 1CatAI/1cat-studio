# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Durable task durations, with native generation time kept distinct from waiting."""

import math


def duration(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def between(start, end):
    start, end = duration(start), duration(end)
    return duration(end - start) if start is not None and end is not None else None


def summary(run):
    total = between(run.get("created_at"), run.get("finished_at"))
    preparation = between(run.get("created_at"), run.get("started_at"))
    result = run.get("native_result")
    native = duration(result.get("end_to_end_seconds")) if isinstance(result, dict) else None
    encode_s = None
    denoise_s = None
    decode_s = None
    if isinstance(result, dict):
        enc_ms = duration(result.get("encode_ms"))
        den_ms = duration(result.get("denoise_ms"))
        dec_ms = duration(result.get("decode_ms"))
        if dec_ms is None:
            v_ms = duration(result.get("video_decode_ms"))
            a_ms = duration(result.get("audio_decode_ms"))
            if v_ms is not None or a_ms is not None:
                dec_ms = (v_ms or 0.0) + (a_ms or 0.0)
        png_ms = duration(result.get("with_png_ms")) or duration(result.get("render_ms"))
        total_ms = duration(result.get("total_ms"))
        if enc_ms is not None:
            encode_s = enc_ms / 1000.0
        if den_ms is not None:
            denoise_s = den_ms / 1000.0
        if dec_ms is not None:
            decode_s = dec_ms / 1000.0
        if native is None and total_ms is not None:
            native = total_ms / 1000.0
        elif native is None and png_ms is not None:
            native = ((enc_ms or 0.0) + png_ms) / 1000.0
    generation = (
        native if native is not None else between(run.get("started_at"), run.get("finished_at"))
    )
    out = {
        "total_seconds": total,
        "preparation_seconds": preparation,
        "generation_seconds": generation,
        "generation_source": "native"
        if native is not None
        else "studio"
        if generation is not None
        else None,
    }
    if encode_s is not None:
        out["encode_seconds"] = encode_s
    if denoise_s is not None:
        out["denoise_seconds"] = denoise_s
    if decode_s is not None:
        out["decode_seconds"] = decode_s
    return out
