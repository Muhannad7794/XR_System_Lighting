"""
classify.py

Chooses the kind of virtual light that represents a detected source.

    area         large, diffuse face: LED panel, softbox, bounce board
    spot         small, bright face: fresnel, open-face lamp
    directional  position unknown, but compact and strong
    sky          position unknown, and large or weak: stays in the sky map

With a known distance, the real size of the face decides. The apparent size is
not enough, because a distant panel and a near spotlight can look equally large.
"""


def classify(size_m, size_deg, shape, share, luminance_cd_m2, settings):
    """Returns the type and the reason for it.

    size_m            real width and height in metres, or None
    luminance_cd_m2   brightness of the face, or None without calibration
    settings          "classification" section of detection.json
    """
    if size_m is None:
        compact = size_deg[0] <= settings["directional_max_size_deg"]
        strong = share >= settings["directional_min_share"]
        if compact and strong:
            return "directional", "position unknown, compact and strong"
        return "sky", "position unknown, " + ("weak" if compact else "large")

    longest = max(size_m)
    if longest >= settings["area_min_size_m"]:
        return "area", f"face of {longest:.2f} m"
    if longest <= settings["spot_max_size_m"]:
        return "spot", f"face of {longest:.2f} m"

    # Between the two limits, the brightness of the face decides if it is
    # calibrated, otherwise its shape.
    limit = settings.get("spot_min_luminance")
    if limit is not None and luminance_cd_m2 is not None:
        kind = "spot" if luminance_cd_m2 >= limit else "area"
        return kind, f"face of {longest:.2f} m, {luminance_cd_m2:.0f} cd/m2"
    return ("spot" if shape == "round" else "area"), f"face of {longest:.2f} m, {shape}"
