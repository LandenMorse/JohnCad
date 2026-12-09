"""A quick look at a student's model before a teacher approves it: does it
stand on the bed, is it tall on a small base, does it have big overhangs?

The answers pre-tick the print choices on /review/ (Job.PRINT_CHOICES) for
pending jobs; the teacher can still untick them. They are rough rules of
thumb, not a slice: OrcaSlicer has the last word. No Django imports.
"""
import math

# Corners this close to the lowest point (mm) count as touching the bed.
BED_TOLERANCE = 0.1
# Faces pointing down this steeply count as overhangs: within 30 degrees of
# horizontal, OrcaSlicer's default support threshold. Faces this close to
# the bed (mm) are left out, since the first layers print on the plate.
OVERHANG_COS = math.cos(math.radians(30))
OVERHANG_ABOVE_BED = 0.3
# Overhang area (mm2) worth supports: a 5 x 5 mm patch.
SUPPORTS_AREA = 25.0
# Below this much bed contact (mm2) the model only touches at a point or an
# edge: OrcaSlicer would find an empty first layer.
NO_BASE_AREA = 1.0
# A brim for a small base (mm2), or for a model this many times taller than
# its base is wide (and taller than BRIM_MIN_HEIGHT mm).
BRIM_BASE_AREA = 30.0
BRIM_HEIGHT_RATIO = 3.0
BRIM_MIN_HEIGHT = 10.0


def check_model(vertices, triangles):
    """What `vertices` and `triangles` (as threemf.read_stl returns them)
    look like on the bed as exported: a dict of `height`, `base_area` and
    `overhang_area` (mm, mm2, rounded), `suggest` (the Job.PRINT_CHOICES to
    tick) and `notes` (one sentence for teachers per suggestion)."""
    if not triangles:
        return {'height': 0, 'base_area': 0, 'overhang_area': 0, 'suggest': [], 'notes': []}
    bottom = min(v[2] for v in vertices)
    height = max(v[2] for v in vertices) - bottom
    base_area = overhang_area = 0.0
    for a, b, c in triangles:
        (ax, ay, az), (bx, by, bz), (cx, cy, cz) = vertices[a], vertices[b], vertices[c]
        ux, uy, uz = bx - ax, by - ay, bz - az
        vx, vy, vz = cx - ax, cy - ay, cz - az
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        length = math.sqrt(nx * nx + ny * ny + nz * nz)
        if not length or nz >= 0:
            continue
        down = -nz / length
        lowest = min(az, bz, cz) - bottom
        if max(az, bz, cz) - bottom <= BED_TOLERANCE and down > 0.99:
            base_area += length / 2
        elif down >= OVERHANG_COS and lowest > OVERHANG_ABOVE_BED:
            overhang_area += length / 2

    suggest, notes = [], []
    if base_area < NO_BASE_AREA:
        suggest.append('auto_orient')
        notes.append('It has no flat side on the bed as exported: auto-orient ticked.')
    else:
        if overhang_area >= SUPPORTS_AREA:
            suggest.append('supports')
            notes.append(
                f'About {overhang_area:.0f} mm\N{SUPERSCRIPT TWO} of it overhangs with nothing '
                'under it: supports ticked.')
        tall = height > BRIM_MIN_HEIGHT and height >= BRIM_HEIGHT_RATIO * math.sqrt(base_area)
        if base_area < BRIM_BASE_AREA or tall:
            suggest.append('brim')
            notes.append(
                f'It is {height:.0f} mm tall on a {base_area:.0f} mm\N{SUPERSCRIPT TWO} base and '
                'could be knocked loose: brim ticked.')
    return {
        'height': round(height, 1),
        'base_area': round(base_area, 1),
        'overhang_area': round(overhang_area, 1),
        'suggest': suggest,
        'notes': notes,
    }
